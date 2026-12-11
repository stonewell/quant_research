"""Regression tests for the 2026-10-22 live-trading defect batch (six coupled fixes).

Forensics on the 2026-10-22 live `chan_four_state_blend` Stage-2 run produced six
defects, all fixed in `scripts/run_live_strategy.py`,
`scripts/check_live_portfolio_health.py`, `common/position_lifecycle.py` and the
new `common/freshness.py`. Each test below pins one of them:

FIX 1 (honesty of 5m reporting) -- an EMPTY 5m frame used to be reported as
    "成功加载并聚合 5m 日内特征", and the Stage-1 health gate turned the resulting
    all-NaN features into NaN-substituted defaults (breadth 1.0 = a PASSING
    value) so a gate that never ran looked like a comfortably-passing gate.
FIX 2 (stale price) -- mark-to-market closes were taken unconditionally from the
    last available bar, so six symbols whose cache ended on 2026-10-21 were
    priced at yesterday's close while `as_of_date` was 2026-10-22, silently
    corrupting NAV/weights/share counts.
FIX 3/4 (invisible PENDING_ENTRY cancellation) -- a PENDING_ENTRY asset whose
    entry signal vanished returned a bare HOLD, was reclassified NO_POSITION and
    then filtered out of the ticket entirely (601857.SH disappeared).
FIX 5 (invisible streak reset) -- `entry_signal_streak` is persisted sparsely
    (only streak > 0), so a reset to 0 became an ABSENT key in
    `account_state.json` and left no log line.
FIX 6 (thrust attribution measured against the post-lifecycle target) -- the
    macro breadth-thrust residual was computed from `tgt_w` AFTER
    `step_position_lifecycle()` had flattened it, so `macro_breadth_thrust`
    vanished from `detail_reason.dimension_signals` for exactly the symbols
    whose allocation had been suppressed.

100% offline: synthetic provider only, no network, no real market data, and no
writes outside pytest's `tmp_path`.
"""

import json
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pandas as pd
import pytest

from common.data import SyntheticDataProvider
from common.live_execution_timing import ticket_order_rows
from common.freshness import StalePriceError, is_stale_bar, last_bar_session, latest_close


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_AS_OF_FIRST = "2024-05-09"   # PENDING_ENTRY confirmation day 1
_AS_OF_SECOND = "2024-05-10"  # entry signal gone -> cancellation


@pytest.fixture(autouse=True)
def _synthetic_operator_cost_basis(monkeypatch):
    """(2026-12-08, `BASE_VERSION 3.0.0`) supply the mandatory stop anchor for held symbols.

    `main()` now REFUSES to issue a ticket when a HELD symbol has no operator weighted cost
    (`OperatorCostBasisRequiredError`), because the engine derives its stop anchor from
    `params["entry_cost_basis"]`. The fixtures here predate that contract: they hold lots
    (600000.SH, 601857.SH, ...) with no cost map, because this module pins the freshness /
    PENDING_ENTRY / stale-price / thrust-attribution paths, not the anchor.

    Rather than relaxing the gate, this harness supplies a SYNTHETIC basis equal to each
    held symbol's LAST CLOSE -- exactly the anchor the pre-3.0.0 reference-price path used --
    so every assertion below keeps its original meaning. The gate itself (refusal, the named
    missing symbols, the empty-book no-op) is pinned in `test_live_cost_basis_injection.py`,
    so bypassing it here cannot hide a regression in it.
    """
    import scripts.run_live_strategy as _rls

    def _fill(held, cost_basis, *, last_prices=None, portfolio_value=None):
        for symbol in list(held or {}):
            if symbol in (cost_basis or {}):
                continue
            price = (last_prices or {}).get(symbol)
            if price:
                cost_basis[symbol] = float(price)

    monkeypatch.setattr(_rls, "assert_operator_cost_basis_covers_held_book", _fill)


def _write_universe(tmp_path, symbols):
    path = str(tmp_path / "universe.txt")
    with open(path, "w") as f:
        f.write("\n".join(symbols) + "\n")
    return path


def _write_json(tmp_path, name, payload):
    path = str(tmp_path / name)
    with open(path, "w") as f:
        json.dump(payload, f)
    return path


def _seed_flat_prior_archive(output_dir, day="2000-01-03"):
    """Declare a FLAT prior session so the live run can resolve the peak-window start.

    (2026-12-08) `run_live_strategy` now cuts the trailing-stop `peak` window at the
    current batch's first session, read back from the run archive
    (`resolve_current_batch_start_dates`), and REFUSES to ticket when no boundary can be
    found. These fixtures pin unrelated behaviour (freshness / PENDING_ENTRY / stale price
    / thrust attribution), so they declare the book flat on an old date: the batch visibly
    starts at `as_of` and the archive is readable. Only `account_state.json` is written --
    a `post_holdings.json` here would also feed `resolve_holding_bars` and change
    `holding_bars`. The resolver's own contract (including both fail-closed cases) is
    pinned in `test_live_peak_window_batch_start.py`.
    """
    absolute = os.path.abspath(str(output_dir))
    base = os.path.basename(absolute)
    is_date_dir = len(base) == 10 and base[4] == "-" and base[7] == "-"
    root = os.path.dirname(absolute) if is_date_dir else absolute
    seed_dir = os.path.join(root, day)
    os.makedirs(seed_dir, exist_ok=True)
    with open(os.path.join(seed_dir, "account_state.json"), "w", encoding="utf-8") as f:
        json.dump({"as_of_date": day, "holdings": {}}, f)


def _live_args(
    tmp_path,
    universe_file,
    state_file,
    as_of_date,
    extra=None,
    strategy="equal_weight",
    out_dir=None,
):
    _seed_flat_prior_archive(str(out_dir if out_dir is not None else tmp_path))
    cmd = [
        "--strategy", strategy,
        "--universe-file", universe_file,
        "--account-state-file", state_file,
        "--output-dir", str(out_dir if out_dir is not None else tmp_path),
        "--as-of-date", as_of_date,
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
        "--no-cache",
    ]
    if extra:
        cmd.extend(extra)
    return cmd


@pytest.fixture
def patched_weights():
    """Patch EqualWeightAllocation.generate_weights with a caller-supplied mapping.

    Yields a setter `(weights, first_day_only=None)` so a test can give the
    universe a deterministic target and then change it for the second run.
    """
    from unittest.mock import patch

    from common.allocation_templates import EqualWeightAllocation

    orig_gen = EqualWeightAllocation.generate_weights
    state = {"weights": {}, "active": False}

    def mock_gen(self, universe, params=None):
        df = orig_gen(self, universe, params)
        if not state["active"]:
            return df
        for sym, w in state["weights"].items():
            if sym in df.columns:
                df[sym] = w
        return df

    def setter(weights):
        state["weights"] = dict(weights)
        state["active"] = True

    with patch.object(EqualWeightAllocation, "generate_weights", mock_gen):
        yield setter


def _run_pending_entry_day_one(tmp_path, patched_weights, health_report=None):
    """Run 1 of the 601857 regression: create a PENDING_ENTRY confirmation.

    Returns `(order_df, state_file)`; the symbol is queued at 1/2 confirmations.
    """
    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"BIL": 100000})
    state_file = str(tmp_path / "account_state.json")
    if health_report is not None:
        _write_json(tmp_path, "stage1_health_report.json", health_report)

    patched_weights({"600000.SH": 0.0, "601857.SH": 0.30, "BIL": 0.70})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_FIRST,
        extra=[
            "--current-holdings-file", holdings_file,
            "--entry-confirm-bars", "2",
            "--exit-confirm-bars", "1",
        ],
    )
    order_df = live_main(args)
    return order_df, state_file, universe_file, holdings_file


# ---------------------------------------------------------------------------
# FIX 2 / common/freshness.py -- single owner of freshness policy
# ---------------------------------------------------------------------------


def _stale_frame():
    """A deliberately ancient daily frame -- the 2026-10-22 incident shape."""
    idx = pd.bdate_range("2019-01-01", periods=40)
    return pd.DataFrame(
        {
            "Open": 10.0,
            "High": 10.5,
            "Low": 9.5,
            "Close": [10.0 + 0.01 * i for i in range(40)],
            "Volume": 1_000_000,
        },
        index=idx,
    )


def test_latest_close_without_expected_session_never_raises():
    """`expected_session=None` is the documented legacy never-raise path.

    This is the invariant that keeps backtests wall-clock independent: a
    historically-stale frame must still yield its last close when no session
    expectation is supplied. `strict=True` must NOT change that -- the session
    argument, not the strictness, decides whether anything can be stale.
    """
    df = _stale_frame()
    universe = {"AAA": df}
    for strict in (True, False):
        price = latest_close(universe, "AAA", None, strict)
        assert isinstance(price, float)
        assert price == pytest.approx(float(df["Close"].iloc[-1]))
    # And the comparison primitive agrees: no expectation => never stale.
    assert is_stale_bar(df, None) is False


def test_latest_close_strict_raises_on_stale_bar_and_loose_warns(capsys):
    """Strict => StalePriceError naming symbol / actual bar / expected session."""
    df = _stale_frame()
    universe = {"AAA": df}
    expected = "2024-05-10"
    real_bar = last_bar_session(df)
    assert real_bar is not None and real_bar < expected

    with pytest.raises(StalePriceError) as excinfo:
        latest_close(universe, "AAA", expected, strict=True)
    msg = str(excinfo.value)
    assert "AAA" in msg
    assert real_bar in msg
    assert expected in msg
    # StalePriceError subclasses ValueError so generic input-error handlers catch it.
    assert isinstance(excinfo.value, ValueError)

    # Non-strict: return the stale close, but be loud about it.
    price = latest_close(universe, "AAA", expected, strict=False)
    assert price == pytest.approx(float(df["Close"].iloc[-1]))
    out = capsys.readouterr().out
    assert "陈旧价格" in out or "STALE" in out


def test_latest_close_fresh_bar_is_returned_silently(capsys):
    """A bar ON the expected session is accepted with no warning at all."""
    idx = pd.bdate_range("2024-04-01", "2024-05-10")
    df = pd.DataFrame(
        {"Open": 10.0, "High": 10.5, "Low": 9.5, "Close": 10.0, "Volume": 1000},
        index=idx,
    )
    price = latest_close({"AAA": df}, "AAA", "2024-05-10", strict=True)
    assert price == pytest.approx(10.0)
    assert "STALE" not in capsys.readouterr().out
    assert is_stale_bar(df, "2024-05-10") is False


def _truncate_last_bar(symbol):
    """Patch helper: drop the `as_of_date` bar for one symbol only.

    This reproduces the incident exactly -- most symbols are fresh, ONE series
    ends a session early, and `has_market_bars` (which needs only one fresh
    symbol) therefore does not trip the closed-market path.
    """
    orig_fetch = SyntheticDataProvider.fetch_ohlcv

    def mock_fetch(self, sym, start, end, interval="1d"):
        df = orig_fetch(self, sym, start, end, interval)
        if sym == symbol and len(df) >= 2:
            df = df.iloc[:-1]
        return df

    return mock_fetch


def test_live_run_aborts_on_stale_price_by_default(tmp_path, patched_weights):
    """A stale mark-to-market close must ABORT Stage 2, not silently price the book."""
    from unittest.mock import patch

    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"600000.SH": 1000, "BIL": 50000})
    state_file = str(tmp_path / "account_state.json")

    patched_weights({"600000.SH": 0.0, "601857.SH": 0.50, "BIL": 0.50})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=["--current-holdings-file", holdings_file],
    )

    with patch.object(SyntheticDataProvider, "fetch_ohlcv", _truncate_last_bar("600000.SH")):
        with pytest.raises(StalePriceError) as excinfo:
            live_main(args)

    msg = str(excinfo.value)
    assert "600000.SH" in msg
    assert _AS_OF_SECOND in msg


def test_allow_stale_prices_downgrades_to_flagged_ticket_row(tmp_path, patched_weights, capsys):
    """`--allow-stale-prices` continues the run but tags every affected ticket row."""
    from unittest.mock import patch

    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"600000.SH": 1000, "BIL": 50000})
    state_file = str(tmp_path / "account_state.json")

    patched_weights({"600000.SH": 0.0, "601857.SH": 0.50, "BIL": 0.50})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=["--current-holdings-file", holdings_file, "--allow-stale-prices"],
    )

    with patch.object(SyntheticDataProvider, "fetch_ohlcv", _truncate_last_bar("600000.SH")):
        order_df = live_main(args)

    out = capsys.readouterr().out
    # Loud, operator-visible warning.
    assert "STALE PRICE WARNING" in out

    stale_row = order_df[order_df["symbol"] == "600000.SH"].iloc[0]
    assert bool(stale_row["price_stale"]) is True
    assert stale_row["price_bar_date"] == "2024-05-09"
    assert "PRICE_STALE" in stale_row["reason"]

    # Fresh symbols are NOT smeared with the stale flag.
    fresh_rows = order_df[order_df["symbol"] != "600000.SH"]
    assert not any(bool(v) for v in fresh_rows["price_stale"])

    # Machine-readable columns exist on every row so downstream consumers can filter.
    assert "price_stale" in order_df.columns
    assert "price_bar_date" in order_df.columns


# ---------------------------------------------------------------------------
# FIX 3/4 -- PENDING_ENTRY cancellation is a record, not a disappearing row
# ---------------------------------------------------------------------------


def test_pending_entry_cancellation_is_recorded_in_ticket(tmp_path, patched_weights, capsys):
    """601857 regression: the cancelled confirmation must survive into the ticket."""
    from scripts.run_live_strategy import main as live_main

    day_one, state_file, universe_file, holdings_file = _run_pending_entry_day_one(
        tmp_path, patched_weights
    )
    capsys.readouterr()

    # Day 1: the entry is queued and explicitly NOT executed.
    first_row = day_one[day_one["symbol"] == "601857.SH"].iloc[0]
    assert first_row["action"] == "HOLD_FILTERED"
    assert float(first_row["target_weight"]) == pytest.approx(0.0)

    # Day 2: the entry signal is gone -> cancellation.
    patched_weights({"600000.SH": 0.0, "601857.SH": 0.0, "BIL": 1.0})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=[
            "--current-holdings-file", holdings_file,
            "--entry-confirm-bars", "2",
            "--exit-confirm-bars", "1",
        ],
    )
    order_df = live_main(args)
    out = capsys.readouterr().out

    row = order_df[order_df["symbol"] == "601857.SH"]
    assert not row.empty, "cancelled PENDING_ENTRY row must not be filtered out of the ticket"
    row = row.iloc[0]
    assert row["action"] == "CANCEL_PENDING"
    # Economics unchanged: nothing is bought or sold.
    assert float(row["target_weight"]) == pytest.approx(0.0)
    assert int(row["shares"]) == 0
    assert int(row["delta_shares"]) == 0

    # The lost confirmation progress is preserved for the audit trail.
    lifecycle = row["detail_reason"]["lifecycle_decision"]
    assert lifecycle["cancelled_entry_streak"] == 1

    # And it is printed as a record block, not as a Phase 1/2 order.
    assert "PHASE 3b" in out
    assert "CANCEL_PENDING" in out


# ---------------------------------------------------------------------------
# FIX 5 -- a streak reset is persisted as an explicit 0 and logged
# ---------------------------------------------------------------------------


def test_entry_streak_reset_is_persisted_and_logged(tmp_path, patched_weights, capsys):
    from scripts.run_live_strategy import main as live_main

    day_one, state_file, universe_file, holdings_file = _run_pending_entry_day_one(
        tmp_path, patched_weights
    )
    capsys.readouterr()

    with open(state_file) as f:
        state_after_day_one = json.load(f)
    assert state_after_day_one["entry_signal_streak"]["601857.SH"] == 1

    patched_weights({"600000.SH": 0.0, "601857.SH": 0.0, "BIL": 1.0})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=[
            "--current-holdings-file", holdings_file,
            "--entry-confirm-bars", "2",
            "--exit-confirm-bars", "1",
        ],
    )
    live_main(args)
    out = capsys.readouterr().out

    # The reset is now an EXPLICIT 0 (was: key silently disappeared).
    with open(state_file) as f:
        state_after_day_two = json.load(f)
    assert "601857.SH" in state_after_day_two["entry_signal_streak"]
    assert state_after_day_two["entry_signal_streak"]["601857.SH"] == 0
    # ...and it is logged with the value it lost.
    assert "entry_signal_streak reset: 601857.SH (was 1)" in out

    # Day-one ticket still executed nothing for the queued symbol.
    assert int(day_one[day_one["symbol"] == "601857.SH"].iloc[0]["shares"]) == 0


# ---------------------------------------------------------------------------
# FIX 6 -- thrust attribution reads the PRE-lifecycle target
# ---------------------------------------------------------------------------


def test_thrust_attribution_survives_lifecycle_flattening(tmp_path, patched_weights):
    """`macro_breadth_thrust` must not vanish when the lifecycle flattens the target."""
    order_df, _state_file, _u, _h = _run_pending_entry_day_one(
        tmp_path,
        patched_weights,
        health_report={"market_macro": {"thrust": 0.70, "breadth": 0.50}},
    )

    row = order_df[order_df["symbol"] == "601857.SH"].iloc[0]
    # Lifecycle still suppressed the trade (PENDING_ENTRY, day 1 of 2).
    assert row["action"] == "HOLD_FILTERED"
    assert float(row["target_weight"]) == pytest.approx(0.0)
    assert int(row["shares"]) == 0
    assert int(row["delta_shares"]) == 0

    # ...but the audit block now explains WHERE the 30% allocation came from.
    dim = row["detail_reason"]["dimension_signals"]
    assert dim.get("macro_breadth_thrust") == pytest.approx(0.30, abs=1e-6)


# ---------------------------------------------------------------------------
# FIX 6b (2026-11-20 audit) -- a blend-only incumbent is NOT fresh thrust
# ---------------------------------------------------------------------------


def test_blend_only_incumbent_not_labelled_thrust(tmp_path, patched_weights):
    """A held symbol no sub-strategy owns must not be re-labelled as fresh thrust.

    The live archive made `600362.SH` look like it was bought by the macro
    breadth-thrust gate on EVERY thrust re-activation, although the blend model
    -- not the thrust bucket -- was holding it. Attribution used a plain
    subtraction (`raw_tgt_w - sub_total_w`), so a long-standing blend-only
    incumbent (positive `cur_w`, no sub-strategy key) was indistinguishable from
    a genuinely fresh pre-deployment. The discriminator is now the
    execution-layer ledger weight `cur_w`.

    Nothing economic may move: this is an audit/label change, so the thrust-ON
    ticket must carry bit-identical action / target / shares to the thrust-OFF
    ticket for the same book.
    """
    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    # 10% already held, no sub-strategy decomposition -> the blend-only incumbent shape.
    holdings_file = _write_json(tmp_path, "holdings.json", {"601857.SH": 0.10})
    patched_weights({"600000.SH": 0.0, "601857.SH": 0.30, "BIL": 0.70})

    def _run(tag, macro):
        out_dir = tmp_path / tag
        out_dir.mkdir()
        _write_json(out_dir, "stage1_health_report.json", {"market_macro": macro})
        state_file = str(out_dir / "account_state.json")
        return live_main(
            _live_args(
                tmp_path,
                universe_file,
                state_file,
                _AS_OF_SECOND,
                extra=[
                    "--current-holdings-file", holdings_file,
                    "--entry-confirm-bars", "1",
                    "--exit-confirm-bars", "1",
                ],
                out_dir=out_dir,
            )
        )

    # Thrust gate armed (thrust 0.70 >= 0.60); the second run only disarms the label.
    thrust_on = _run("thrust_on", {"thrust": 0.70, "breadth": 0.50})
    thrust_off = _run("thrust_off", {"thrust": 0.10, "breadth": 0.50})

    row = thrust_on[thrust_on["symbol"] == "601857.SH"].iloc[0]
    dim = row["detail_reason"]["dimension_signals"]

    # (1) The incumbent is attributed to the blend-only bucket, at the raw target.
    assert dim.get("blend_only_incumbent") == pytest.approx(0.30, abs=1e-6)
    # (2) ...and NOT to the thrust bucket.
    assert "macro_breadth_thrust" not in dim
    # (3) No operator-facing text may claim a thrust pre-deployment on this row.
    assert "宏观动量冲力" not in str(row["reason"])
    assert "macro_breadth_thrust" not in str(row["reason"])

    # (4) Behaviour-preserving guard: thrust attribution is audit-only, so every
    # economic field is identical with the gate armed and disarmed.
    off_row = thrust_off[thrust_off["symbol"] == "601857.SH"].iloc[0]
    for col in ("action", "target_weight", "target_shares", "delta_shares", "shares", "price"):
        assert row[col] == off_row[col], f"{col} moved when only the thrust label changed"
    # The unchanged path: the incumbent is topped up to the untouched model target.
    assert row["action"] == "BUY"
    assert float(row["target_weight"]) == pytest.approx(0.30, abs=1e-6)
    assert int(row["shares"]) > 0

    # (5) The CASH LEG (Phase-4 sweep) carries NEITHER bucket: no `macro_breadth_thrust`
    # (the 11-03 `BIL` row's 0.1192 mislabel) and no `blend_only_incumbent`. Kept in this
    # test because both runs already book the cash leg at cur_w > 0 with thrust armed.
    cash_row = thrust_on[thrust_on["symbol"] == "BIL"].iloc[0]
    cash_dim = cash_row["detail_reason"]["dimension_signals"]
    assert "macro_breadth_thrust" not in cash_dim
    assert "blend_only_incumbent" not in cash_dim
    # Nothing silently disappeared: the original `{strategy_key: ...}` entry survives.
    assert cash_dim, "cash leg lost its dimension_signals audit entry"
    # The sweep verdict itself is untouched, and so is its arithmetic.
    assert cash_row["action"] in ("SWEEP_CASH", "RELEASE_CASH")
    off_cash = thrust_off[thrust_off["symbol"] == "BIL"].iloc[0]
    for col in ("action", "target_weight", "target_shares", "delta_shares", "trade_value"):
        assert cash_row[col] == off_cash[col], f"{col} moved on the cash leg"
    assert cash_dim == off_cash["detail_reason"]["dimension_signals"]


# ---------------------------------------------------------------------------
# FIX 6c (2026-12-10 owner ruling) -- "a sub-strategy holds it" means REAL leg
# attribution, not dictionary membership
# ---------------------------------------------------------------------------


@pytest.fixture
def patched_blend_legs():
    """Give a static template the leg frames a blend would expose.

    `run_live_strategy` only populates `sub_strategy_weights_by_symbol` when the
    template has `get_sub_strategies` (`equal_weight` does not), so the fix's
    dictionary shapes are unreachable from `--strategy equal_weight` alone. Each
    stub leg writes ONE sparse rebalance row holding the caller's weights
    VERBATIM -- which is exactly how a real leg says "explicit 0.0": a present
    cell that is not NaN (`common/allocation_templates.py:819-828`, `:891-923`).
    The row is dated 1990-01-01 so the recorder's `ffill` to the instruction date
    reads it, like a leg that last rebalanced long ago.

    Yields a setter taking `{leg_name: {symbol: weight}}`.
    """
    from unittest.mock import patch

    from common.allocation_templates import EqualWeightAllocation

    state = {"legs": {}}

    class _StubLeg:
        def __init__(self, weights):
            self._weights = dict(weights)

        def generate_weights(self, universe, params=None):
            return pd.DataFrame(
                [self._weights], index=pd.DatetimeIndex([pd.Timestamp("1990-01-01")])
            )

    def _get_sub_strategies(self, universe, params=None):
        return {name: _StubLeg(w) for name, w in state["legs"].items()}

    def setter(legs):
        state["legs"] = {name: dict(w) for name, w in legs.items()}

    # `create=True`: the attribute does not exist on the static template, and that
    # absence is exactly what the shim supplies (removed again on fixture teardown).
    with patch.object(
        EqualWeightAllocation, "get_sub_strategies", _get_sub_strategies, create=True
    ):
        yield setter


def _run_thrust_pair(tmp_path, patched_weights, *, holdings, targets, tag):
    """Run the SAME book twice: thrust armed (0.70) then disarmed (0.10).

    Returns `(thrust_on_orders, thrust_off_orders)`. Only the attribution label
    may differ between the two: the thrust bucket is audit-only.
    """
    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, f"holdings_{tag}.json", holdings)
    patched_weights(targets)

    def _run(suffix, macro):
        out_dir = tmp_path / f"{tag}_{suffix}"
        out_dir.mkdir()
        _write_json(out_dir, "stage1_health_report.json", {"market_macro": macro})
        return live_main(
            _live_args(
                tmp_path,
                universe_file,
                str(out_dir / "account_state.json"),
                _AS_OF_SECOND,
                extra=[
                    "--current-holdings-file", holdings_file,
                    "--entry-confirm-bars", "1",
                    "--exit-confirm-bars", "1",
                ],
                out_dir=out_dir,
            )
        )

    on = _run("thrust_on", {"thrust": 0.70, "breadth": 0.50})
    off = _run("thrust_off", {"thrust": 0.10, "breadth": 0.50})
    return on, off


_LEG_ZERO_BOOK = {"600000.SH": 0.0, "601857.SH": 0.0, "BIL": 0.0}


def test_explicit_zero_leg_member_held_is_blend_only_incumbent(
    tmp_path, patched_weights, patched_blend_legs
):
    """(a) A HELD symbol whose legs all write explicit `0.0` is an incumbent.

    Regression for the owner-ruled defect: membership in
    `sub_strategy_weights_by_symbol` used to stand for "the legs hold it", but a
    blend leg commonly writes explicit zeros for names it has exited. Such a
    name then took the residual branch, so `macro_thrust_w = raw_tgt_w - 0.0`
    became the FULL model weight and the incumbent was relabelled as fresh macro
    breadth-thrust deployment -- and `blend_only_incumbent` was unreachable for
    any blend that zeroes its books explicitly.
    """
    patched_blend_legs(
        {"chan_four_state": _LEG_ZERO_BOOK, "chan_three_type": _LEG_ZERO_BOOK}
    )
    on, off = _run_thrust_pair(
        tmp_path,
        patched_weights,
        holdings={"601857.SH": 0.10},
        targets={"600000.SH": 0.0, "601857.SH": 0.30, "BIL": 0.70},
        tag="all_zero",
    )

    row = on[on["symbol"] == "601857.SH"].iloc[0]
    dim = row["detail_reason"]["dimension_signals"]

    # (1) The incumbent bucket fires at the RAW model target.
    assert dim.get("blend_only_incumbent") == pytest.approx(0.30, abs=1e-6)
    # (2) ...and the residual-thrust bucket does NOT. `macro_thrust_w == 0` is
    # observable as the absence of the key on a provably thrust-armed run: the
    # `cur_w == 0` control below emits it from the same health report.
    assert "macro_breadth_thrust" not in dim
    assert "宏观动量冲力" not in str(row["reason"])
    # (3) The raw leg zeros survive on the row -- "the legs say 0, the blend
    # still holds it" is the informative part -- plus the `{strategy_key: tgt_w}`
    # fallback every non-attributed row carries.
    assert dim.get("chan_four_state") == 0.0
    assert dim.get("chan_three_type") == 0.0
    assert dim.get("equal_weight") == pytest.approx(0.30, abs=1e-6)

    # (4) Audit-only: nothing economic moves when the label gate is disarmed.
    off_row = off[off["symbol"] == "601857.SH"].iloc[0]
    for col in ("action", "target_weight", "target_shares", "delta_shares", "shares", "price"):
        assert row[col] == off_row[col], f"{col} moved when only the thrust label changed"
    assert row["action"] == "BUY"
    assert int(row["shares"]) > 0


def test_explicit_zero_leg_member_flat_is_genuine_thrust(
    tmp_path, patched_weights, patched_blend_legs
):
    """(b) The same all-zero legs on a FLAT name keep the genuine thrust branch.

    Control for (a): only `cur_w` differs. With no position there is no
    incumbent to protect, so the residual (`raw_tgt_w - 0.0`) IS fresh thrust
    pre-deployment and must still be labelled -- and still carry no marker.
    """
    patched_blend_legs(
        {"chan_four_state": _LEG_ZERO_BOOK, "chan_three_type": _LEG_ZERO_BOOK}
    )
    on, off = _run_thrust_pair(
        tmp_path,
        patched_weights,
        holdings={"BIL": 100000},
        targets={"600000.SH": 0.0, "601857.SH": 0.30, "BIL": 0.70},
        tag="flat_member",
    )

    row = on[on["symbol"] == "601857.SH"].iloc[0]
    dim = row["detail_reason"]["dimension_signals"]
    assert dim.get("macro_breadth_thrust") == pytest.approx(0.30, abs=1e-6)
    assert "blend_only_incumbent" not in dim
    assert row["action"] == "BUY"
    assert int(row["shares"]) > 0

    off_row = off[off["symbol"] == "601857.SH"].iloc[0]
    assert "macro_breadth_thrust" not in off_row["detail_reason"]["dimension_signals"]
    for col in ("action", "target_weight", "target_shares", "delta_shares", "shares", "price"):
        assert row[col] == off_row[col], f"{col} moved when only the thrust label changed"


def test_partial_leg_attribution_keeps_residual_thrust(
    tmp_path, patched_weights, patched_blend_legs
):
    """(c) ONE non-zero leg is real attribution: residual thrust is preserved.

    `chan_three_type` holds 10% of the name while `chan_four_state` explicitly
    zeroes it. The blend targets 30%, so 10% is leg-attributed and the 20%
    residual stays a genuine thrust deployment -- and the incumbent marker must
    NOT fire.
    """
    patched_blend_legs(
        {
            "chan_four_state": _LEG_ZERO_BOOK,
            "chan_three_type": {"600000.SH": 0.0, "601857.SH": 0.10, "BIL": 0.0},
        }
    )
    on, off = _run_thrust_pair(
        tmp_path,
        patched_weights,
        holdings={"601857.SH": 0.10},
        targets={"600000.SH": 0.0, "601857.SH": 0.30, "BIL": 0.70},
        tag="partial",
    )

    row = on[on["symbol"] == "601857.SH"].iloc[0]
    dim = row["detail_reason"]["dimension_signals"]
    assert dim.get("macro_breadth_thrust") == pytest.approx(0.20, abs=1e-6)
    assert "blend_only_incumbent" not in dim
    # An attributed row keeps the LEG dict verbatim -- no fallback key is mixed in.
    assert dim.get("chan_three_type") == pytest.approx(0.10, abs=1e-6)
    assert dim.get("chan_four_state") == 0.0
    assert "equal_weight" not in dim

    off_row = off[off["symbol"] == "601857.SH"].iloc[0]
    assert "macro_breadth_thrust" not in off_row["detail_reason"]["dimension_signals"]
    for col in ("action", "target_weight", "target_shares", "delta_shares", "shares", "price"):
        assert row[col] == off_row[col], f"{col} moved when only the thrust label changed"


def test_cash_proxy_zero_leg_member_stays_out_of_both_buckets(
    tmp_path, patched_weights, patched_blend_legs
):
    """(d) The CASH LEG carries NEITHER bucket, even as an explicit-zero member.

    This is the 11-03 `BIL` mislabel (0.1192) reached through the leg dictionary:
    the cash proxy is a legitimately-held symbol with legs that zero it, and the
    blend holds it at its residual cash weight. Membership used to send it down
    the residual branch with `sub_total_w == 0.0`, i.e. `macro_thrust_w` = the
    full cash weight, labelled as a thrust buy.
    """
    patched_blend_legs(
        {"chan_four_state": _LEG_ZERO_BOOK, "chan_three_type": _LEG_ZERO_BOOK}
    )
    on, off = _run_thrust_pair(
        tmp_path,
        patched_weights,
        holdings={"601857.SH": 0.10},
        targets={"600000.SH": 0.0, "601857.SH": 0.30, "BIL": 0.70},
        tag="cash_leg",
    )

    cash_row = on[on["symbol"] == "BIL"].iloc[0]
    cash_dim = cash_row["detail_reason"]["dimension_signals"]
    assert "macro_breadth_thrust" not in cash_dim
    assert "blend_only_incumbent" not in cash_dim
    # The cash leg's book is untouched by the label: same sweep verdict and same
    # arithmetic either way, and its leg zeros are still carried for the auditor.
    assert cash_row["action"] in ("SWEEP_CASH", "RELEASE_CASH")
    off_cash = off[off["symbol"] == "BIL"].iloc[0]
    for col in ("action", "target_weight", "target_shares", "delta_shares", "trade_value"):
        assert cash_row[col] == off_cash[col], f"{col} moved on the cash leg"
    assert cash_dim == off_cash["detail_reason"]["dimension_signals"]
    assert cash_dim.get("chan_four_state") == 0.0


# ---------------------------------------------------------------------------
# FIX 7 (2026-11-20 audit, second iteration) -- forced-exit live side channel
# ---------------------------------------------------------------------------


def _forced_exit_weights_patch(forced: bool):
    """Patch `EqualWeightAllocation.generate_weights` to hand back a flat book.

    `forced=True` additionally publishes the blend engine's OPT-IN side channel
    (`_last_forced_exits`) for the LAST rebalance row, exactly as
    `BaseBlendAllocationStrategy.generate_weights` does when
    `enable_incumbent_requalification` is on. `forced=False` does not touch the
    attribute at all -- the shape every non-blend strategy has.
    """
    from unittest.mock import patch

    from common.allocation_templates import EqualWeightAllocation
    from pipeline.live_signal.lsig.signal import latest_rebalance_rows

    orig = EqualWeightAllocation.generate_weights

    def gen(self, universe, params=None):
        df = orig(self, universe, params)
        last = latest_rebalance_rows(df).index[-1]
        for sym, w in (("600000.SH", 0.0), ("601857.SH", 0.0), ("BIL", 1.0)):
            if sym in df.columns:
                df.loc[last, sym] = w
        if forced:
            self._last_forced_exits = {last: {"601857.SH"}}
        return df

    return patch.object(EqualWeightAllocation, "generate_weights", gen)


def test_live_forced_exit_side_channel(tmp_path):
    """The forced exit reaches the live ticket, and only when the channel exists.

    THE SWALLOW THIS PINS. A 4% position whose target goes to `0.0` never clears
    the 5% live inertia band, so `step_position_lifecycle` returns
    HOLD_FILTERED and the ticket keeps the stale weight. The blend engine now
    publishes `_last_forced_exits` for the rebalance bar it wrote the explicit
    `0.0` on; the runner forwards that bar's set into the lifecycle call.

    Both arms are asserted: the SAME inputs without the side channel must keep
    the position untouched (behaviour identical to every non-blend strategy and
    to a blend with `enable_incumbent_requalification=False`).
    """
    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    # 4% held: below the live 5% inertia band, so nothing but the channel can move it.
    holdings_file = _write_json(tmp_path, "holdings.json", {"601857.SH": 0.04})

    def _run(tag, forced):
        out_dir = tmp_path / tag
        out_dir.mkdir()
        with _forced_exit_weights_patch(forced):
            return live_main(
                _live_args(
                    tmp_path,
                    universe_file,
                    str(out_dir / "account_state.json"),
                    _AS_OF_SECOND,
                    extra=["--current-holdings-file", holdings_file],
                    out_dir=out_dir,
                )
            )

    forced_ticket = _run("forced_on", True)
    plain_ticket = _run("forced_off", False)

    forced_row = forced_ticket[forced_ticket["symbol"] == "601857.SH"].iloc[0]
    plain_row = plain_ticket[plain_ticket["symbol"] == "601857.SH"].iloc[0]

    # (1) The channel authorises the sell: target 0.0, action SELL.
    assert forced_row["action"] == "SELL"
    assert float(forced_row["target_weight"]) == 0.0
    assert int(forced_row["delta_shares"]) < 0

    # (2) Without the channel the SAME 4% position stays: unchanged target,
    # never a sell (the pre-change behaviour for every other strategy).
    assert plain_row["action"] != "SELL"
    assert float(plain_row["target_weight"]) == pytest.approx(0.04, abs=1e-9)

    # (3) Nothing else moved: the forced arm's ONLY sell is the released name,
    # and the cash leg grows by EXACTLY the freed weight.
    assert list(forced_ticket.loc[forced_ticket["action"] == "SELL", "symbol"]) == ["601857.SH"]
    assert not (plain_ticket["action"] == "SELL").any()
    cash_forced = float(forced_ticket[forced_ticket["symbol"] == "BIL"].iloc[0]["target_weight"])
    cash_plain = float(plain_ticket[plain_ticket["symbol"] == "BIL"].iloc[0]["target_weight"])
    assert cash_forced - cash_plain == pytest.approx(0.04, abs=1e-3)


# ---------------------------------------------------------------------------
# FIX 1 -- 5m reporting honesty (Stage 2 runner and Stage 1 health gate)
# ---------------------------------------------------------------------------


def test_live_runner_5m_logging_reports_absence_honestly(tmp_path, patched_weights, capsys):
    """An empty 5m universe must be reported as UNAVAILABLE, never as success."""
    from unittest.mock import patch

    import common.intraday_features as intraday_mod
    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"BIL": 100000})
    state_file = str(tmp_path / "account_state.json")

    patched_weights({"600000.SH": 0.5, "601857.SH": 0.0, "BIL": 0.5})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=[
            "--current-holdings-file", holdings_file,
            "--enable-intraday-5m",
            "--exit-confirm-bars", "1",
        ],
    )

    with patch.object(intraday_mod, "load_intraday_5m_universe", lambda *a, **k: {}):
        order_df = live_main(args)

    out = capsys.readouterr().out
    assert "5m 日内特征不可用" in out
    # (2026-11-11, `六` item 6) The discredited "provider does not support 5m" diagnosis is
    # gone: a 5m-capable provider also returns zero rows, and the real attribution is the
    # missing per-symbol coverage / fallback chain, which is what the line now names.
    assert "该 provider 无这批标的的 5m 行" in out
    assert "常见原因：provider does not support 5m" not in out
    # The old lie is gone.
    assert "成功加载并聚合 5m 日内特征" not in out
    # The run still produced a daily-signal ticket.
    assert not order_df.empty


def test_live_runner_tells_the_loader_which_session_the_cache_must_reach(
    tmp_path, patched_weights, capsys
):
    """(2026-11-11) Without `expected_last_session` a frozen 5m cache is invisible.

    The runner must hand the loader the session the cache is SUPPOSED to hold, and the
    `[INFO]` line must then report `provider` / `source` / `stale` / `lag_calendar_days`
    instead of only a timestamp.
    """
    from unittest.mock import patch

    import common.intraday_features as intraday_mod
    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"BIL": 100000})
    state_file = str(tmp_path / "account_state.json")

    patched_weights({"600000.SH": 0.5, "601857.SH": 0.0, "BIL": 0.5})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=[
            "--current-holdings-file", holdings_file,
            "--enable-intraday-5m",
            "--exit-confirm-bars", "1",
        ],
    )

    recorded = {}

    def _stale_loader(symbols, **kwargs):
        recorded["symbols"] = list(symbols)
        recorded["kwargs"] = dict(kwargs)
        frames = {}
        for sym in symbols:
            frame = pd.DataFrame(
                {"Close": [1.0]},
                index=pd.DatetimeIndex([f"{_AS_OF_SECOND} 09:35"]),
            )
            frame.attrs.update(
                {
                    "intraday_5m_available": True,
                    "intraday_5m_source": "duckdb_cache",
                    "intraday_5m_provider": "BaoStockDataProvider",
                    "intraday_5m_stale": True,
                    "intraday_5m_lag_calendar_days": 2,
                }
            )
            frames[sym] = frame
        return frames

    with patch.object(intraday_mod, "load_intraday_5m_universe", _stale_loader):
        order_df = live_main(args)

    out = capsys.readouterr().out
    # The loader was told WHICH session the cache has to reach.
    assert recorded["kwargs"].get("expected_last_session") is not None
    # ...and the report is no longer a bare timestamp.
    assert "provider=BaoStockDataProvider" in out
    assert "source=duckdb_cache" in out
    assert "stale=True" in out
    assert "lag_calendar_days=2" in out
    assert "5m 缓存陈旧" in out
    assert not order_df.empty


def test_health_report_marks_intraday_gate_skipped_not_passed(tmp_path, capsys):
    """Stage 1 must report SKIPPED/UNKNOWN (never a passing breadth) with no 5m data."""
    from unittest.mock import patch

    import common.intraday_features as intraday_mod

    health = _load_health_module()
    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    out_dir = str(tmp_path / "reports")

    args = [
        "--universe-file", universe_file,
        "--output-dir", out_dir,
        "--as-of-date", "2024-05-10",
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
        "--peak-nav", "100000",
        "--enable-intraday-5m",
    ]

    with patch.object(intraday_mod, "load_intraday_5m_universe", lambda *a, **k: {}):
        result = health["main"](args)

    out = capsys.readouterr().out
    info = result["intraday_5m_info"]

    # Nothing measured => nothing claimed.
    assert info["intraday_features_available"] is False
    assert info["distribution_gate_status"] == "SKIPPED"
    assert info["intraday_vwap_breadth"] is None
    assert info["afternoon_return_mean"] is None
    assert info["afternoon_vwap_breakdown_ratio"] is None
    assert info["distribution_alert"] is None
    # No scaling applied, and that must not be read as "gate passed".
    assert info["intraday_buy_scale"] == pytest.approx(1.0)
    assert "SKIPPED" in out

    # Persisted JSON carries the same truth (nulls, not fabricated numbers).
    with open(os.path.join(out_dir, "stage1_health_report.json")) as f:
        report = json.load(f)
    assert report["intraday_features_available"] is False
    assert report["intraday_5m_metrics"]["distribution_gate_status"] == "SKIPPED"
    assert report["intraday_5m_metrics"]["intraday_vwap_breadth"] is None

    # The dashboard must render N/A rather than a fabricated 100.0% breadth.
    assert "N/A" in out


# ---------------------------------------------------------------------------
# Stage-1 directive contract (cross-layer integration, 2026-10-22)
# ---------------------------------------------------------------------------


def _directive_fixtures():
    dd = {
        "tier": "NORMAL",
        "fast_recovery_nav": False,
        "freeze_remaining_bars": 0,
        "linear_equity_scale": 1.0,
        "dd_trough": 0.0,
        "drawdown_pct": 0.0,
        "peak_nav": 1e5,
        "current_nav": 1e5,
        "tier_label": "x",
        "tier1_counter": 0,
        "tier1_max": 15,
    }
    macro = {
        "thrust_active": False,
        "breadth_active": True,
        "thrust": 0.5,
        "thrust_thresh": 0.6,
        "breadth_thresh": 0.3,
        "breadth": 0.6,
        "target_exposure": 0.5,
    }
    vol = {
        "realized_vol_21d": 0.1,
        "target_vol": 0.12,
        "vol_scaling_factor": 1.0,
        "vol_elevated": False,
    }
    return dd, macro, vol


def test_coarse_directive_covers_every_gate_code():
    """`directive` stays the 3-value enum for EVERY granular `gate_code`.

    The web layer (`execution_service.py`, `storage.py`, `app.js`) and its tests
    only speak GO / CAUTION / NO_GO. Stage 1 emits granular codes, so the
    producer must map them -- otherwise the UI's final `else` branch paints a
    "buy budget halved" caution as a full emergency halt.
    """
    health = _load_health_module()
    coarse = health["coarse_directive"]

    assert coarse("GO") == "GO"
    assert coarse("NO_GO_EMERGENCY") == "NO_GO"
    for code in (
        "CAUTION_DAMPING",
        "CAUTION_DEFENSIVE",
        "CAUTION_RECOVERING",
        "CAUTION_INTRADAY_DISTRIBUTION",
        "CAUTION_INTRADAY_TROUGH",
    ):
        assert coarse(code) == "CAUTION", code
    # Fail safe: an unrecognised (future) code must never claim risk is normal.
    assert coarse("SOMETHING_NEW") == "CAUTION"
    assert coarse(None) == "CAUTION"


@pytest.mark.parametrize(
    "info, expected_code, expect_skipped_line, expect_unknown_line",
    [
        # Gate could not run at all: must NOT emit a CAUTION risk verdict, and
        # must say out loud that it was skipped (never a silent PASS).
        (
            {
                "intraday_features_available": False,
                "unavailable_reason": "no 5m",
                "distribution_alert": None,
            },
            "GO",
            True,
            False,
        ),
        # Partially measured: aggregate unknowable -> explicit UNKNOWN, no verdict.
        (
            {
                "intraday_features_available": True,
                "distribution_gate_status": "UNKNOWN",
                "distribution_alert": None,
            },
            "GO",
            False,
            True,
        ),
        # Genuinely measured alert: the ONLY path allowed to emit a CAUTION code.
        (
            {
                "intraday_features_available": True,
                "distribution_gate_status": "EVALUATED",
                "distribution_alert": True,
            },
            "CAUTION_INTRADAY_DISTRIBUTION",
            False,
            False,
        ),
        # No intraday block at all (flag off) -> plain GO.
        (None, "GO", False, False),
    ],
)
def test_intraday_absence_never_masquerades_as_risk_verdict(
    info, expected_code, expect_skipped_line, expect_unknown_line
):
    """FIX 1 integrity in BOTH directions.

    (a) A missing/unmeasured intraday feature must never produce a PASS.
    (b) It must also never be dressed up as a genuine risk finding -- the old
        NaN-default path did the opposite (it faked a PASS), and a naive "treat
        unmeasured as 0.0" fix would fake an ALERT. Both are lies; only a
        measured detection may emit CAUTION_INTRADAY_*.
    """
    health = _load_health_module()
    dd, macro, vol = _directive_fixtures()

    code, _headline, actions = health["resolve_gate_directive"](dd, macro, vol, info)
    assert code == expected_code
    blob = " ".join(actions)
    assert ("SKIPPED" in blob) is expect_skipped_line
    assert ("gate UNKNOWN" in blob) is expect_unknown_line
    if info is None or not info.get("distribution_alert"):
        assert not code.startswith("CAUTION"), "unmeasured data must not become a risk verdict"


def _load_health_module():
    """Import scripts/check_live_portfolio_health.py as a module (standalone script)."""
    import importlib.util

    path = os.path.join(_REPO_ROOT, "scripts", "check_live_portfolio_health.py")
    spec = importlib.util.spec_from_file_location("check_live_portfolio_health_hardening", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return {
        "main": mod.main,
        "resolve_gate_directive": mod.resolve_gate_directive,
        "coarse_directive": mod.coarse_directive,
    }


# ---------------------------------------------------------------------------
# Execution hierarchy -- SELLS must still be executable BEFORE BUYS
# ---------------------------------------------------------------------------


def test_execution_phase_ordering_sells_before_buys(tmp_path, patched_weights):
    """Phase order is a risk constraint: proceeds must exist before buys."""
    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601398.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"600000.SH": 5000, "BIL": 40000})
    state_file = str(tmp_path / "account_state.json")

    # 600000.SH is liquidated, 601398.SH is bought.
    patched_weights({"600000.SH": 0.0, "601398.SH": 0.50, "BIL": 0.50})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=["--current-holdings-file", holdings_file, "--exit-confirm-bars", "1"],
    )
    order_df = live_main(args)

    actions = list(order_df["action"])
    assert "SELL" in actions
    assert "BUY" in actions
    assert actions.index("SELL") < actions.index("BUY")


# ---------------------------------------------------------------------------
# resolve_exit_cooldown archive heuristic -- ONLY `SELL` may anchor a cooldown
# (2026-10-23 narrowing, development_plan.md L2.21; supersedes the 2026-10-22
# CANCEL_PENDING-only hotfix)
# ---------------------------------------------------------------------------


def _write_archive_ticket(parent, day, rows):
    """Write `parent/<day>/live_trading_ticket.csv` with the given rows.

    Mirrors the columns an archived ticket row carries (`action`,
    `target_weight`, optional `current_shares` / `target_shares` / `reason` /
    `blocking_reason`). Since L2.22 the anchor verdict reads `action` AND the
    post-fill share count, so a fixture that means "a real liquidation" should
    carry `target_shares: 0` and one that means "a trim" should carry the shares
    still held; omitting the column entirely is the legacy-tolerance shape.
    """
    day_dir = parent / day
    day_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(str(day_dir / "live_trading_ticket.csv"), index=False)
    return day_dir


def _resolve_with_calendar_recorder(monkeypatch, symbols, output_dir, as_of_date, default_bars=999):
    """Call `resolve_exit_cooldown` with `check_missing_trading_days` recorded.

    Offline proof of the resolved anchor date: the real
    `check_missing_trading_days(exit_d, as_of_d)` call touches the trading
    calendar, and its call site sits inside `try/except Exception: exit_bars[sym]
    = default_bars` -- a calendar failure would silently look like "no anchor at
    all" and mask the assertion. So we replace it with a recorder returning a
    fixed empty list and assert on the `exit_d` it was handed.
    """
    from scripts import run_live_strategy as rls

    seen = []

    def _recorder(exit_d, as_of_d):
        seen.append(exit_d)
        return []

    monkeypatch.setattr(rls, "check_missing_trading_days", _recorder)
    exit_bars = rls.resolve_exit_cooldown(
        symbols,
        account_state=None,  # exercise the `unresolved` archive-scan path
        output_dir=str(output_dir),
        as_of_date=as_of_date,
        default_bars=default_bars,
    )
    return exit_bars, seen


def test_cancel_pending_row_never_anchors_exit_cooldown(tmp_path, monkeypatch):
    """REGRESSION: a CANCEL_PENDING record must never SHADOW a genuine day-1 `SELL`.

    2026-10-22 incident side effect (found in review): CANCEL_PENDING rows are
    ARCHIVED (previously such rows were dropped as NO_POSITION) and carry
    `target_weight == 0.0`; the archive heuristic used to read that as a full exit
    for a symbol that was NEVER held and, being the newest matching date, it
    SHADOWED a genuine exit anchor, moving it one day forward.

    NOTE (2026-10-23, L2.21): the anchor condition is now `action == "SELL"` only,
    so the old shape of this test -- a day-1 `HOLD_FILTERED` with `tgt_w == 0.0`
    anchoring the cooldown -- is exactly the phantom anchor that got removed, and
    such a fixture would (correctly) anchor nothing. The regression intent is kept
    by anchoring day 1 with a REAL `SELL` instead: "cancel must not shadow a real
    exit". This one passes before AND after the narrowing by design (it pins
    CANCEL_PENDING transparency, not the phantom removal -- the phantom cases are
    covered by the parametrized `test_non_sell_zero_target_rows_never_anchor_cooldown`
    below, which DOES fail on the pre-narrowing implementation).
    """
    day1, day2, as_of = "2024-05-09", "2024-05-10", "2024-05-13"
    _write_archive_ticket(tmp_path, day1, [{"symbol": "AAA", "action": "SELL", "target_weight": 0.0}])
    _write_archive_ticket(tmp_path, day2, [{"symbol": "AAA", "action": "CANCEL_PENDING", "target_weight": 0.0}])

    exit_bars, seen = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], tmp_path / as_of, as_of
    )

    assert seen, "the day-1 anchor must reach the calendar call (else the check is vacuous)"
    assert seen == [pd.Timestamp(day1).date()], f"resolved anchor must be day1, got {seen}"
    assert exit_bars["AAA"] == 0


@pytest.mark.parametrize(
    "reason",
    [
        # 1) min-entry-threshold filter -- `common/position_lifecycle.py:458`
        #    returns HOLD_FILTERED with target_weight == 0.0 when the raw target
        #    is below `min_entry_threshold`, i.e. the symbol was never bought.
        "目标仓位未达最低建仓/调仓门槛 (目标 0.4% < 门槛 1%，防微量试错损耗)",
        # 2) PENDING_ENTRY confirmation window -- `position_lifecycle.py:543`
        #    holds 0% while the entry signal is still being confirmed.
        "开仓/再入场信号进入确认期 (第 1/2 日待确认，防脉冲假突破)",
        # 3) market-closed freeze while flat -- `position_lifecycle.py` freeze branch
        #    writes `target_weight = state.current_weight`, which is 0.0 when flat.
        #    (Text updated for L2.23: the freeze reason now says "未评估任何信号"
        #    instead of "冻结维持" -- the label-independence point is unchanged.)
        "非交易日/休市日：休市冻结，未评估任何信号(状态机、确认期、锁定期与冷却期计数器全部冻结，无任何交易指令)",
    ],
    ids=["min_entry_threshold", "pending_entry_confirm", "market_closed_flat"],
)
def test_non_sell_zero_target_rows_never_anchor_cooldown(tmp_path, monkeypatch, reason):
    """A non-`SELL`, zero-target archive row must never anchor the re-entry cooldown.

    HONEST SCOPE NOTE (L2.21) -- read this before counting the parametrization as
    extra coverage. The three `reason` strings are produced by three genuinely
    different upstream branches (min-entry threshold, PENDING_ENTRY confirmation,
    market-closed freeze while flat), but they all reach `resolve_exit_cooldown`
    as the SAME archived ticket shape -- `action == "HOLD_FILTERED"`,
    `target_weight == 0.0` -- and the narrowed anchor condition
    (`scripts/run_live_strategy.py:565`) reads `action` ONLY: never `reason`,
    never `target_weight`. This is therefore ONE code path exercised three times.
    The parametrization proves LABEL INDEPENDENCE (no `reason` text can
    resurrect a phantom anchor), NOT three distinct mechanisms; it is one
    regression guard, not three.

    Pre-2026-10-23 the heuristic anchored on `tgt_w == 0.0`, so every case here
    FAILED -- the symbol was pinned to COOLDOWN -> HOLD_FILTERED right before
    Phase 2 would buy it. Today the `default_bars` fallback (999 = cooling down
    is disabled) wins.
    """
    day1, as_of = "2024-05-09", "2024-05-13"
    _write_archive_ticket(
        tmp_path,
        day1,
        [{
            "symbol": "AAA",
            "action": "HOLD_FILTERED",
            "target_weight": 0.0,
            "reason": reason,
        }],
    )

    exit_bars, seen = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], tmp_path / as_of, as_of, default_bars=999
    )

    assert seen == [], f"a non-SELL zero-target row must not anchor, got {seen} (reason={reason})"
    assert exit_bars["AAA"] == 999


def test_sell_row_still_anchors_at_newest_date(tmp_path, monkeypatch):
    """NO REGRESSION: `SELL` keeps anchoring at the newest matching date (day 2)."""
    day1, day2, as_of = "2024-05-09", "2024-05-10", "2024-05-13"
    _write_archive_ticket(tmp_path, day1, [{"symbol": "AAA", "action": "HOLD_FILTERED", "target_weight": 0.0}])
    _write_archive_ticket(tmp_path, day2, [{"symbol": "AAA", "action": "SELL", "target_weight": 0.0}])

    exit_bars, seen = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], tmp_path / as_of, as_of
    )

    assert seen == [pd.Timestamp(day2).date()], f"SELL must anchor at day2, got {seen}"
    assert exit_bars["AAA"] == 0


def test_cancel_pending_only_archive_leaves_symbol_unanchored(tmp_path, monkeypatch):
    """A lone CANCEL_PENDING archive row anchors nothing -> `default_bars` fallback.

    Strengthened for L2.21 so it is not vacuous on the narrowed condition: the
    same archive also holds an OLDER `SELL`, so "anchors nothing" can only mean
    "the CANCEL_PENDING row was skipped", and the follow-up assertion pins that
    the older `SELL` is the one that wins. (The lone-CANCEL_PENDING half is the
    2026-10-22 hotfix guard -- it passed before this narrowing too, by design.)
    """
    day0, day1, as_of = "2024-05-08", "2024-05-09", "2024-05-13"
    _write_archive_ticket(tmp_path, day0, [{"symbol": "AAA", "action": "SELL", "target_weight": 0.0}])
    _write_archive_ticket(tmp_path, day1, [{"symbol": "AAA", "action": "CANCEL_PENDING", "target_weight": 0.0}])

    exit_bars, seen = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], tmp_path / as_of, as_of, default_bars=999
    )

    assert seen == [pd.Timestamp(day0).date()], (
        f"the CANCEL_PENDING row must be transparent and the older SELL must anchor, got {seen}"
    )
    assert exit_bars["AAA"] == 0

    # And with NO `SELL` anywhere: nothing anchors at all.
    only_cancel = tmp_path / "cancel_only"
    _write_archive_ticket(only_cancel, day1, [{"symbol": "AAA", "action": "CANCEL_PENDING", "target_weight": 0.0}])

    exit_bars2, seen2 = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], only_cancel / as_of, as_of, default_bars=999
    )

    assert seen2 == [], f"a never-held symbol must not produce an exit anchor, got {seen2}"
    assert exit_bars2["AAA"] == 999


# ---------------------------------------------------------------------------
# L2.22 (decided 2026-10-23) -- only a FULL liquidation anchors the re-entry
# cooldown; a partial trim, and a market-closed freeze, must never restart it.
#
# PRODUCT RULING (verbatim): "不锚定。只有持仓清零才算退出。部分减仓不重置冷却期。"
# So the anchor needs three independent facts at once:
#   (a) a real SELL executed            -- `is_liquidation_event`,
#   (b) the position is GONE afterwards -- post-trade shares == 0 (share truth),
#   (c) the row was EVALUATED           -- `blocking_reason != MARKET_CLOSED_FREEZE`.
# `target_weight == 0.0` may NEVER be reverse-read as a liquidation again.
# ---------------------------------------------------------------------------


def _synthetic_close(symbol, as_of="2024-05-10"):
    """Deterministic synthetic last close -- offline, no network."""
    df = SyntheticDataProvider().fetch_ohlcv(symbol, "2024-01-01", as_of)
    return float(df["Close"].iloc[-1])


def _l222_weight(symbol, shares, nav=100000.0, as_of="2024-05-10"):
    """Target weight that corresponds to holding exactly `shares` of `symbol`."""
    return (shares * _synthetic_close(symbol, as_of)) / nav


def _l222_run(
    tmp_path,
    patched_weights,
    as_of,
    weights,
    held_shares,
    state_file,
    extra=None,
    out_dir=None,
):
    """One offline live-runner invocation with a fixed brokerage holding."""
    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601398.SH", "BIL"])
    holdings_file = _write_json(
        tmp_path, f"holdings_{as_of}.json", {"600000.SH": held_shares}
    )
    patched_weights(weights)
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        as_of,
        extra=["--current-holdings-file", holdings_file] + list(extra or []),
        out_dir=out_dir,
    )
    return live_main(args)


def _l222_state(state_file):
    with open(state_file) as f:
        return json.load(f)


def test_partial_trim_does_not_anchor_reentry_cooldown(tmp_path, patched_weights):
    """L2.22 case 1: hold 1000 -> sell down to 600 (still held) => cooldown NOT reset.

    Two anchor paths are checked, because a partial trim can leak into either:

      1. the ticket-writing site (`last_exit_date` in `account_state.json`) --
         MUST stay empty;
      2. the ARCHIVE reconstruction on the next run (`resolve_exit_cooldown` scans
         day-1's `live_trading_ticket.csv`, which holds `action == "SELL"` with
         `target_shares == 600`). Under the pre-L2.22 reader that row anchored a
         cooldown dated day 1 and the day-2 ticket reported
         `bars_since_exit == 1`; the fix requires zero post-fill shares, so day 2
         must fall back to the "no known exit" sentinel (999).

    OLD IMPLEMENTATION: path 2 FAILED -- `bars_since_exit` was 1 (anchored on the
    day-1 PARTIAL trim), i.e. the still-held asset's cooldown clock was restarted.
    Path 1 could not fail on the old code because a partial trim carries
    `target_shares > 0` and therefore never entered the zero-target anchor branch;
    it is pinned here as the semantic guard the ruling actually asks for.
    """
    state_file = str(tmp_path / "account_state.json")
    _write_json(tmp_path, "account_state.json", {"holding_bars": {"600000.SH": 10}})
    day1, day2 = "2024-05-10", "2024-05-13"

    w1 = _l222_weight("600000.SH", 600, as_of=day1)
    order_df = _l222_run(
        tmp_path,
        patched_weights,
        day1,
        {"600000.SH": w1, "601398.SH": 0.0, "BIL": 1.0 - w1},
        1000,
        state_file,
        extra=["--exit-confirm-bars", "1"],
        out_dir=tmp_path / day1,
    )

    row = order_df[order_df["symbol"] == "600000.SH"].iloc[0]
    assert row["action"] == "SELL", f"expected a real trim SELL, got {row['action']}"
    assert int(row["current_shares"]) == 1000
    # The position did NOT go to zero: this is a partial de-risking, not an exit.
    assert int(row["delta_shares"]) == -400, f"expected -400 shares, got {row['delta_shares']}"
    assert int(row["target_shares"]) == 600
    assert float(row["target_weight"]) > 0.0

    st = _l222_state(state_file)
    assert st["last_exit_date"] == {}, (
        "a partial trim must NOT anchor the re-entry cooldown "
        f"(got {st['last_exit_date']})"
    )
    assert st["exit_bars_ago"] == {}, (
        "no exit anchor => nothing to resolve bars-since-exit for "
        f"(got {st['exit_bars_ago']})"
    )
    assert st["lifecycle_states"]["600000.SH"]["state"] != "COOLDOWN"

    # The day-1 archive really does hold the ambiguous shape this test is about --
    # otherwise the day-2 assertion below would be vacuous.
    archived = pd.read_csv(tmp_path / day1 / "live_trading_ticket.csv")
    arch_row = archived[archived["symbol"] == "600000.SH"].iloc[0]
    assert arch_row["action"] == "SELL"
    assert int(arch_row["target_shares"]) == 600

    # --- day 2: the archived partial trim must NOT be reconstructed as an exit ---
    w2 = _l222_weight("600000.SH", 600, as_of=day2)
    day2_df = _l222_run(
        tmp_path,
        patched_weights,
        day2,
        {"600000.SH": w2, "601398.SH": 0.0, "BIL": 1.0 - w2},
        600,
        state_file,
        extra=["--exit-confirm-bars", "1"],
        out_dir=tmp_path / day2,
    )
    day2_row = day2_df[day2_df["symbol"] == "600000.SH"].iloc[0]
    cooldown = day2_row["detail_reason"]["cooldown_status"]
    assert int(cooldown["bars_since_exit"]) == 999, (
        "the day-1 PARTIAL trim was reconstructed as an exit anchor: "
        f"bars_since_exit={cooldown['bars_since_exit']}"
    )
    assert bool(cooldown["in_cooldown"]) is False
    assert _l222_state(state_file)["last_exit_date"] == {}


def test_archived_partial_trim_never_anchors_cooldown(tmp_path, monkeypatch):
    """L2.22 (archive path): a `SELL` that still HOLDS shares must not anchor.

    An archived partial de-risking row is indistinguishable from a liquidation by
    `action` alone -- both are `SELL`. Only the recorded post-fill quantity
    (`target_shares`) separates them, so the archive reader must require zero.
    OLD IMPLEMENTATION: this anchored (the SELL-only verdict) -> `seen == [day1]`
    and `exit_bars == 0` instead of the "no known exit" fallback.
    """
    day1, as_of = "2024-05-09", "2024-05-13"
    _write_archive_ticket(
        tmp_path,
        day1,
        [{
            "symbol": "AAA",
            "action": "SELL",
            "current_shares": 1000,
            "target_shares": 600,   # 400 shares still held -> a trim, not an exit
            "target_weight": 0.28,
            "blocking_reason": "NONE",
        }],
    )

    exit_bars, seen = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], tmp_path / as_of, as_of, default_bars=999
    )

    assert seen == [], f"a partial trim must not anchor, got {seen}"
    assert exit_bars["AAA"] == 999


def test_archived_partial_trim_never_shadows_an_older_full_exit(tmp_path, monkeypatch):
    """L2.22 (archive path): a newer partial trim must not move the anchor forward.

    The scan is newest-first, so a trim that "anchored" would hide the genuine
    older liquidation and shorten the elapsed cooldown to one day.
    """
    day0, day1, as_of = "2024-05-08", "2024-05-09", "2024-05-13"
    _write_archive_ticket(
        tmp_path, day0,
        [{"symbol": "AAA", "action": "SELL", "current_shares": 1000, "target_shares": 0,
          "target_weight": 0.0}],
    )
    _write_archive_ticket(
        tmp_path, day1,
        [{"symbol": "AAA", "action": "SELL", "current_shares": 500, "target_shares": 300,
          "target_weight": 0.14}],
    )

    exit_bars, seen = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], tmp_path / as_of, as_of, default_bars=999
    )

    assert seen == [pd.Timestamp(day0).date()], (
        f"the FULL exit on {day0} must own the anchor, got {seen}"
    )
    assert exit_bars["AAA"] == 0


def test_archived_sell_without_share_columns_keeps_legacy_anchor(tmp_path, monkeypatch):
    """Legacy tolerance: an archive with no `target_shares` column still anchors.

    The column predates the heuristic, so this is a broken/partial-file tolerance
    path. Direction matters: an unverifiable row keeps the pre-L2.22 "SELL anchors"
    verdict -- silently dropping a genuine exit anchor would DISABLE a real
    cooldown, which is the riskier failure.
    """
    day0, as_of = "2024-05-08", "2024-05-13"
    _write_archive_ticket(
        tmp_path, day0,
        [{"symbol": "AAA", "action": "SELL", "target_weight": 0.0}],
    )

    exit_bars, seen = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], tmp_path / as_of, as_of, default_bars=999
    )

    assert seen == [pd.Timestamp(day0).date()]
    assert exit_bars["AAA"] == 0


def test_full_liquidation_still_anchors_reentry_cooldown(tmp_path, patched_weights):
    """L2.22 case 2 (NO REGRESSION): hold 1000 -> sell ALL => cooldown RESETS.

    The ruling must not disable the cooldown's actual purpose. `SELL` + shares
    after == 0 anchors exactly as before, so the anti-whipsaw brake still works.
    """
    state_file = str(tmp_path / "account_state.json")
    _write_json(tmp_path, "account_state.json", {"holding_bars": {"600000.SH": 10}})

    order_df = _l222_run(
        tmp_path,
        patched_weights,
        "2024-05-10",
        {"600000.SH": 0.0, "601398.SH": 0.0, "BIL": 1.0},
        1000,
        state_file,
        extra=["--guard-latency-bars", "1"],
    )

    row = order_df[order_df["symbol"] == "600000.SH"].iloc[0]
    assert row["action"] == "SELL"
    assert int(row["current_shares"]) == 1000
    assert int(row["target_shares"]) == 0  # the independent "position is gone" fact
    assert row["blocking_reason"] == "NONE"

    st = _l222_state(state_file)
    assert st["last_exit_date"] == {"600000.SH": "2024-05-10"}
    assert st["exit_bars_ago"] == {"600000.SH": 0}
    assert st["lifecycle_states"]["600000.SH"]["state"] == "COOLDOWN"


@pytest.mark.parametrize(
    "action, blocking_reason, shares_before, shares_after",
    [
        # Held symbol on a closed session: the freeze branch carries the current
        # weight, and for a flat symbol that is 0.0. NOT an exit.
        ("HOLD_FILTERED", "MARKET_CLOSED_FREEZE", 500, 0),
        # Flat symbol on a closed session -- nothing was evaluated at all.
        ("HOLD_FILTERED", "MARKET_CLOSED_FREEZE", 0, 0),
        # A gated row that happens to carry a zero target is not an exit either.
        ("HOLD_FILTERED", "MIN_ENTRY_THRESHOLD", 0, 0),
        ("HOLD_FILTERED", "EXIT_CONFIRMING", 500, 500),
        ("CANCEL_PENDING", "NONE", 0, 0),
    ],
    ids=["freeze-held", "freeze-flat", "min-entry", "exit-confirming", "cancel-pending"],
)
def test_zero_target_rows_never_anchor_reentry_cooldown(
    action, blocking_reason, shares_before, shares_after
):
    """L2.22 case 3: a freeze / gated / record row never anchors -- regardless of weight.

    The `freeze-held` case is the one with teeth: `(HOLD_FILTERED,
    MARKET_CLOSED_FREEZE, 500 shares -> 0)` satisfies the OLD inline anchor
    (`cur_sh > 0 and (act == "SELL" or tgt_sh == 0)`) purely through its
    `tgt_sh == 0` leg, i.e. it reverse-inferred "liquidated" from a zero target
    share count for a session in which NOTHING ran. It must be False.
    """
    from scripts.run_live_strategy import should_anchor_reentry_cooldown

    assert (
        should_anchor_reentry_cooldown(action, blocking_reason, shares_before, shares_after)
        is False
    ), f"({action}, {blocking_reason}) must never anchor a re-entry cooldown"


def test_market_closed_run_tickets_frozen_rows_without_anchoring_cooldown_l222(
    tmp_path, patched_weights, capsys
):
    """L2.22 case 3 (end-to-end): a closed session anchors nothing, held or flat.

    Same offline freeze fixture as L2.23's test, now with a HELD symbol too. The
    held row carries `target_shares == current_shares` (the freeze branch trades
    nothing), so the practical damage of the old code here was nil -- which is
    exactly why the row-level parametrization above, not this end-to-end run, is
    the one that fails on the old implementation. This still pins the contract at
    the ticket/account-state level: not one closed-session row may write
    `last_exit_date`.
    """
    from unittest.mock import patch

    state_file = str(tmp_path / "account_state.json")
    _write_json(tmp_path, "account_state.json", {"holding_bars": {"600000.SH": 10}})

    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601398.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings_freeze.json", {"600000.SH": 500})
    patched_weights({"600000.SH": 0.10, "601398.SH": 0.004, "BIL": 0.896})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        "2024-05-10",
        extra=["--current-holdings-file", holdings_file, "--allow-stale-prices"],
    )
    with patch.object(SyntheticDataProvider, "fetch_ohlcv", _truncate_every_bar()):
        order_df = live_main(args)
    capsys.readouterr()

    equity = order_df[order_df["symbol"] != "BIL"]
    assert set(equity["blocking_reason"]) == {"MARKET_CLOSED_FREEZE"}
    held_row = equity[equity["symbol"] == "600000.SH"].iloc[0]
    assert int(held_row["current_shares"]) == 500
    assert int(held_row["delta_shares"]) == 0  # frozen: no trade
    assert int(held_row["target_shares"]) == 500

    st = _l222_state(state_file)
    assert st["last_exit_date"] == {}, (
        f"a market-closed freeze must not anchor any exit (got {st['last_exit_date']})"
    )
    assert st["exit_bars_ago"] == {}


def test_repeated_partial_trims_anchor_only_on_the_final_full_exit(tmp_path, patched_weights):
    """L2.22 case 4: 1000 -> 800 -> 600 -> 0; ONLY the last trade anchors.

    Cumulative de-risking must not sneak an anchor in through the smaller trims
    either: the cooldown clock restarts on the day the position is finally gone,
    not on the last day the book was merely smaller. Each run writes its own
    date-named archive directory, so the following run reconstructs cooldowns from
    the real archived tickets: every partial-trim day must report the "no known
    exit" sentinel (`bars_since_exit == 999`), and only the final full exit may
    stamp `last_exit_date`.

    OLD IMPLEMENTATION: run 2 already reported `bars_since_exit == 1` (run 1's
    partial `SELL` row was reconstructed as an exit), so the cooldown restarted
    on the first trim.
    """
    state_file = str(tmp_path / "account_state.json")
    _write_json(tmp_path, "account_state.json", {"holding_bars": {"600000.SH": 10}})

    steps = [
        # (as_of, held before, target shares held after, expect anchor?)
        ("2024-05-10", 1000, 800, False),
        ("2024-05-13", 800, 600, False),
        ("2024-05-14", 600, 0, True),
    ]
    for as_of, held, target, anchors in steps:
        weight = _l222_weight("600000.SH", target, as_of=as_of)
        order_df = _l222_run(
            tmp_path,
            patched_weights,
            as_of,
            {"600000.SH": weight, "601398.SH": 0.0, "BIL": 1.0 - weight},
            held,
            state_file,
            extra=["--exit-confirm-bars", "1"],
            out_dir=tmp_path / as_of,
        )
        row = order_df[order_df["symbol"] == "600000.SH"].iloc[0]
        assert row["action"] == "SELL", f"{as_of}: expected SELL, got {row['action']}"
        assert int(row["current_shares"]) == held
        assert int(row["target_shares"]) == target

        # Pre-trade view: prior partial trims must not have been reconstructed as
        # exits (999 == "no known exit"; the cooldown is therefore not running).
        cooldown = row["detail_reason"]["cooldown_status"]
        assert int(cooldown["bars_since_exit"]) == 999, (
            f"{as_of}: an EARLIER partial trim anchored a cooldown, "
            f"bars_since_exit={cooldown['bars_since_exit']}"
        )
        if not anchors:
            # A trimmed-but-still-held asset must not be parked in COOLDOWN (the
            # final run legitimately enters it, having just liquidated).
            assert bool(cooldown["in_cooldown"]) is False

        st = _l222_state(state_file)
        if anchors:
            assert st["last_exit_date"] == {"600000.SH": as_of}, (
                f"{as_of}: the FINAL full exit must anchor, got {st['last_exit_date']}"
            )
            assert st["exit_bars_ago"] == {"600000.SH": 0}
        else:
            assert st["last_exit_date"] == {}, (
                f"{as_of}: the partial trim {held}->{target} must NOT anchor, "
                f"got {st['last_exit_date']}"
            )
            assert st["exit_bars_ago"] == {}, (
                f"{as_of}: a partial trim must leave no bars-since-exit anchor"
            )


# ---------------------------------------------------------------------------
# L2.23 / L2.24 -- market-closed freeze semantics + BlockingReason on the ticket
# ---------------------------------------------------------------------------


def _truncate_every_bar():
    """Patch helper: make EVERY symbol's series stop one session early.

    With no symbol holding an `as_of_date` bar, `has_market_bars` is False and the
    runner's `is_market_open` resolves to False -- i.e. this reproduces the
    non-trading-day path end-to-end (banner only, no early return). Prices are
    therefore stale by construction, which is what `--allow-stale-prices` exists
    for; the run must still produce a fully-formed ticket.
    """
    orig_fetch = SyntheticDataProvider.fetch_ohlcv

    def mock_fetch(self, sym, start, end, interval="1d"):
        df = orig_fetch(self, sym, start, end, interval)
        if len(df) >= 2:
            df = df.iloc[:-1]
        return df

    return mock_fetch


def test_market_closed_run_tickets_frozen_rows_without_anchoring_cooldown(
    tmp_path, patched_weights, capsys
):
    """L2.23 end-to-end: a closed session still archives the row -- as "not evaluated".

    Four defects this pins (all real, all verified by reading the prior code):

    1. the frozen row used to reach the archive at all (it does: the banner at
       `:1401` does not `return`, and NO_POSITION reclassification does not
       whitelist `HOLD_FILTERED`) -- so its WORDING is the only thing standing
       between "market was shut" and "the model decided to keep/flat this";
    2. the script-level min-entry relabel used to overwrite the freeze decision
       on a closed day with a SIGNAL-filter story for any symbol whose target sat
       below the threshold -- claiming a signal was evaluated when none was;
    3. the freeze row must not anchor the re-entry cooldown;
    4. Phase 3 must not render a flat frozen row as "⚪ HOLD ... 维持仓位 0.0%".
    """
    from unittest.mock import patch

    from scripts.run_live_strategy import main as live_main

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"600000.SH": 5000, "BIL": 50000})
    state_file = str(tmp_path / "account_state.json")

    # 601857.SH's target (0.4%) is deliberately BELOW the 5% min-entry threshold:
    # on a closed day the freeze must still win the label (nothing was evaluated).
    patched_weights({"600000.SH": 0.10, "601857.SH": 0.004, "BIL": 0.896})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=["--current-holdings-file", holdings_file, "--allow-stale-prices"],
    )

    with patch.object(SyntheticDataProvider, "fetch_ohlcv", _truncate_every_bar()):
        order_df = live_main(args)

    out = capsys.readouterr().out
    assert "MARKET CLOSED" in out  # the banner ran ...
    # ... and did NOT abort the run: every equity row survived into the ticket
    # (no NO_POSITION fold, no silent drop).
    equity = order_df[order_df["symbol"] != "BIL"]
    assert set(equity["symbol"]) == {"600000.SH", "601857.SH"}
    assert set(equity["action"]) == {"HOLD_FILTERED"}
    # (1)+(2): the exact label, for BOTH the held and the flat symbol.
    assert set(equity["blocking_reason"]) == {"MARKET_CLOSED_FREEZE"}
    flat_row = equity[equity["symbol"] == "601857.SH"].iloc[0]
    assert "未达最低建仓" not in flat_row["reason"]
    assert "未评估任何信号" in flat_row["reason"]
    # Freeze = carry the current weight, never a trade.
    held_row = equity[equity["symbol"] == "600000.SH"].iloc[0]
    assert float(held_row["target_weight"]) == pytest.approx(float(held_row["current_weight"]))
    assert int(held_row["delta_shares"]) == 0
    assert int(flat_row["delta_shares"]) == 0

    # (3) No cooldown anchor: nothing was sold, so `last_exit_date` stays empty and
    # the resolved "bars since exit" stays at the "no known exit" fallback.
    with open(state_file) as f:
        st = json.load(f)
    assert st["last_exit_date"] == {}
    # `resolve_exit_cooldown` is only consulted for symbols that DO have an
    # anchor, so an empty map here is the machine-readable proof that not a
    # single closed-session row armed a 2-trading-day cooldown.
    assert st["exit_bars_ago"] == {}

    # (4) Display: the frozen rows get their own "not evaluated" block, and a flat
    # frozen row is never printed as a maintained position.
    assert "PHASE 3a" in out
    assert "休市未评估" in out
    frozen_lines = [ln for ln in out.splitlines() if "601857.SH" in ln and "休市未评估" in ln]
    assert frozen_lines, "the flat frozen row must be printed with its own semantics"
    assert all("维持" not in ln for ln in frozen_lines)
    assert not any("⚪ HOLD" in ln and "601857.SH" in ln for ln in out.splitlines())

    # Archive on disk carries the structured verdict (trailing CSV column + JSON key).
    csv_df = pd.read_csv(tmp_path / "live_trading_ticket.csv")
    assert "blocking_reason" in csv_df.columns
    assert list(csv_df.columns)[-1] == "blocking_reason"
    assert set(csv_df[csv_df["symbol"] != "BIL"]["blocking_reason"]) == {"MARKET_CLOSED_FREEZE"}
    with open(tmp_path / "live_trading_ticket.json") as f:
        # (LV2) the ticket is a versioned envelope; `ticket_order_rows` also accepts the
        # pre-LV2 bare list, which is what every older archive holds.
        records = ticket_order_rows(json.load(f))
    assert records
    assert all("blocking_reason" in rec for rec in records)


def test_open_day_ticket_carries_blocking_reason_per_branch(tmp_path, patched_weights):
    """L2.24: an ordinary run labels each gated row with its own branch."""
    row = None
    order_df, _state_file, _u, _h = _run_pending_entry_day_one(tmp_path, patched_weights)
    row = order_df[order_df["symbol"] == "601857.SH"].iloc[0]

    # PENDING_ENTRY confirmation window (`position_lifecycle.py` branch), NOT a
    # market freeze and NOT a min-entry filter.
    assert row["action"] == "HOLD_FILTERED"
    assert row["blocking_reason"] == "PENDING_ENTRY_CONFIRM"
    # It is also mirrored inside the structured audit block, so a reader that only
    # keeps `detail_reason` sees the same verdict.
    assert row["detail_reason"]["blocking_reason"] == "PENDING_ENTRY_CONFIRM"

    csv_df = pd.read_csv(tmp_path / "live_trading_ticket.csv")
    assert list(csv_df.columns)[-1] == "blocking_reason"
    csv_row = csv_df[csv_df["symbol"] == "601857.SH"].iloc[0]
    assert csv_row["blocking_reason"] == "PENDING_ENTRY_CONFIRM"


def test_pre_l2_24_archive_without_blocking_reason_column_still_anchors(tmp_path, monkeypatch):
    """Legacy archive (no `blocking_reason` column) must read, and still anchor on SELL.

    A reader that indexed `row["blocking_reason"]` would raise `KeyError` on a
    pre-L2.24 ticket -- and because the scan site sits inside
    `try/except Exception: pass`, the failure would be SILENT: the symbol would
    simply lose its genuine anchor and the 2-day cooldown would not arm. This
    fixture mixes both formats in one archive to prove the tolerant read.
    """
    day0, day1, as_of = "2024-05-08", "2024-05-09", "2024-05-13"
    # Pre-L2.24 shape: 4 columns, no `blocking_reason`.
    _write_archive_ticket(
        tmp_path,
        day0,
        [{
            "symbol": "AAA",
            "action": "SELL",
            "target_weight": 0.0,
            "reason": "策略模型平仓信号持续 2 日确认生效",
        }],
    )
    # New shape: the freeze note carries an explicit label and a 0.0 target.
    _write_archive_ticket(
        tmp_path,
        day1,
        [{
            "symbol": "AAA",
            "action": "HOLD_FILTERED",
            "target_weight": 0.0,
            "reason": "非交易日/休市日：休市冻结，未评估任何信号",
            "blocking_reason": "MARKET_CLOSED_FREEZE",
        }],
    )

    exit_bars, seen = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], tmp_path / as_of, as_of, default_bars=999
    )

    # The legacy SELL still anchors (proves the missing column did not abort the read) ...
    assert seen == [pd.Timestamp(day0).date()], (
        f"a pre-L2.24 archive row must still anchor on SELL, got {seen}"
    )
    assert exit_bars["AAA"] == 0
    # ... and the explicit freeze label never promotes a HOLD_FILTERED row into an anchor.
    newer = tmp_path / "freeze_only"
    _write_archive_ticket(
        newer,
        day1,
        [{
            "symbol": "AAA",
            "action": "HOLD_FILTERED",
            "target_weight": 0.0,
            "blocking_reason": "MARKET_CLOSED_FREEZE",
        }],
    )
    exit_bars2, seen2 = _resolve_with_calendar_recorder(
        monkeypatch, ["AAA"], newer / as_of, as_of, default_bars=999
    )
    assert seen2 == [], f"a market-closed freeze row must not anchor, got {seen2}"
    assert exit_bars2["AAA"] == 999


# ---------------------------------------------------------------------------
# L2.25 -- consumers read `action` + `blocking_reason`, never `target_weight == 0`
# ---------------------------------------------------------------------------


def test_phase3_gated_row_renders_its_blocking_label_not_a_held_position(
    tmp_path, patched_weights, capsys
):
    """A gated row must not be painted as "⚪ HOLD 维持仓位" (display half of the bug).

    L2.23 removed the *frozen* rows from that wording. The other zero-target
    family is identical in shape: a PENDING_ENTRY confirmation row writes
    `target_weight = 0.0` having traded nothing, and a flat symbol then used to be
    printed as "维持仓位: 0.0%" -- i.e. "we still hold 0%". Phase 3 now renders the
    structured blocking label instead, and only claims "持仓不变" when shares are
    actually held.
    """
    order_df, _state, _u, _h = _run_pending_entry_day_one(tmp_path, patched_weights)
    out = capsys.readouterr().out

    row = order_df[order_df["symbol"] == "601857.SH"].iloc[0]
    assert row["action"] == "HOLD_FILTERED"
    assert float(row["target_weight"]) == pytest.approx(0.0)
    assert row["blocking_reason"] == "PENDING_ENTRY_CONFIRM"

    lines = out.splitlines()
    gated_lines = [ln for ln in lines if "601857.SH" in ln and "开仓信号确认中" in ln]
    assert gated_lines, "the gated row must be printed with its structured blocking label"
    for ln in gated_lines:
        assert "⚪ HOLD" not in ln
        assert "维持仓位" not in ln
        # Flat symbol: the honest wording is 未持仓, not "held at 0.0%".
        assert "未持仓" in ln
        assert "无交易指令" in ln


def test_detail_reason_is_liquidation_follows_action_not_target_weight(
    tmp_path, patched_weights, capsys
):
    """Audit attribution: `is_liquidation` == (action == "SELL"), for every row family.

    Pinned because the three families below all carry `target_weight == 0.0` yet
    only one of them actually sells. An auditor reading the weight instead of the
    verdict would count three liquidations where there is one (or, historically,
    arm a re-entry cooldown for positions that were never held).
    """
    from scripts.run_live_strategy import main as live_main

    # --- (a) gated, never traded: HOLD_FILTERED + target_weight 0.0 ------------
    day_one, state_file, universe_file, holdings_file = _run_pending_entry_day_one(
        tmp_path, patched_weights
    )
    capsys.readouterr()
    gated = day_one[day_one["symbol"] == "601857.SH"].iloc[0]
    assert float(gated["target_weight"]) == pytest.approx(0.0)
    assert gated["detail_reason"]["is_liquidation"] is False
    # JSON-safe Python bool (not a numpy.bool_ that would serialise as a string).
    assert type(gated["detail_reason"]["is_liquidation"]) is bool

    # --- (b) cancelled entry: CANCEL_PENDING + target_weight 0.0 --------------
    patched_weights({"600000.SH": 0.0, "601857.SH": 0.0, "BIL": 1.0})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=[
            "--current-holdings-file", holdings_file,
            "--entry-confirm-bars", "2",
            "--exit-confirm-bars", "1",
        ],
    )
    day_two = live_main(args)
    capsys.readouterr()
    cancelled = day_two[day_two["symbol"] == "601857.SH"].iloc[0]
    assert cancelled["action"] == "CANCEL_PENDING"
    assert float(cancelled["target_weight"]) == pytest.approx(0.0)
    assert cancelled["detail_reason"]["is_liquidation"] is False

    # --- (c) the ONE family that really sells --------------------------------
    sell_dir = tmp_path / "sell_case"
    sell_dir.mkdir()
    sell_universe = _write_universe(sell_dir, ["600000.SH", "BIL"])
    sell_holdings = _write_json(sell_dir, "holdings.json", {"600000.SH": 5000, "BIL": 50000})
    sell_state = str(sell_dir / "account_state.json")
    patched_weights({"600000.SH": 0.0, "BIL": 0.97})
    order_df = live_main(
        _live_args(
            sell_dir,
            sell_universe,
            sell_state,
            _AS_OF_SECOND,
            extra=[
                "--current-holdings-file", sell_holdings,
                "--exit-confirm-bars", "1",
            ],
        )
    )
    capsys.readouterr()
    sold = order_df[order_df["symbol"] == "600000.SH"].iloc[0]
    assert sold["action"] == "SELL"
    assert float(sold["target_weight"]) == pytest.approx(0.0)
    assert sold["detail_reason"]["is_liquidation"] is True
    # Same verdict on the persisted ticket. `detail_reason` is a dict inside a CSV
    # cell, so pandas writes its repr (single quotes) -- parse it as a literal.
    import ast as _ast

    csv_df = pd.read_csv(sell_dir / "live_trading_ticket.csv")
    detail = _ast.literal_eval(csv_df[csv_df["symbol"] == "600000.SH"].iloc[0]["detail_reason"])
    assert detail["is_liquidation"] is True


def test_live_linear_equity_scale_portfolio_deleverage(tmp_path, patched_weights, capsys):
    """L2.40: linear_equity_scale < 0.999 triggers is_portfolio_deleverage in Stage 2 runner.

    Verifies:
    1. Risky asset targets are scaled down by linear_equity_scale.
    2. Residual cash is swept to cash proxy (BIL).
    3. Partial trim bypasses inertia gate and tenure lock for held assets with held_bars >= 1.
    4. Order action is SELL with reason containing '组合级去杠杆风控减仓'.
    """
    from scripts.run_live_strategy import main as live_main

    del_dir = tmp_path / "live_deleverage"
    del_dir.mkdir()
    universe_file = _write_universe(del_dir, ["600000.SH", "BIL"])
    holdings_file = _write_json(del_dir, "holdings.json", {"600000.SH": 0.50, "BIL": 0.50})

    state_payload = {
        "linear_equity_scale": 0.95,
        "holding_bars": {"600000.SH": 1},
        "lifecycle_states": {
            "600000.SH": {
                "symbol": "600000.SH",
                "state": "HELD_GESTATION",
                "held_bars": 1,
                "current_weight": 0.50,
                "broker_weight": 0.50,
                "entry_price": 10.0,
                "peak_price": 10.0,
            }
        },
    }
    state_file = _write_json(del_dir, "account_state.json", state_payload)

    # Strategy model wants 50% in 600000.SH, 50% in BIL
    # linear_equity_scale=0.95 scales 600000.SH to 0.50 * 0.95 = 0.475, delta = -0.025 (< default inertia 0.05)
    # and held_bars=1 < min_holding_bars=2.
    # Normally both inertia (0.025 < 0.05) and tenure lock (1 < 2) would block partial trim.
    # Under is_portfolio_deleverage, both are bypassed, order emits SELL trim with reason containing '组合级去杠杆风控减仓'.
    patched_weights({"600000.SH": 0.50, "BIL": 0.50})

    order_df = live_main(
        _live_args(
            del_dir,
            universe_file,
            state_file,
            _AS_OF_SECOND,
            extra=[
                "--current-holdings-file", holdings_file,
                "--min-holding-bars", "2",
            ],
        )
    )
    capsys.readouterr()
    row = order_df[order_df["symbol"] == "600000.SH"].iloc[0]
    assert row["action"] == "SELL"
    assert float(row["target_weight"]) == pytest.approx(0.475)
    assert "组合级去杠杆风控减仓" in str(row["reason"])

    bil_row = order_df[order_df["symbol"] == "BIL"].iloc[0]
    assert bil_row["action"] == "SWEEP_CASH"
    assert float(bil_row["target_weight"]) >= 0.525


def test_live_tier3_halt_wins_over_stale_caution_recovering(tmp_path, patched_weights, capsys):
    """L2.42 (SUPERSEDED 2026-11-12 by the gate re-review, item 3).

    WHAT IT PINNED BEFORE: Stage 2 receiving `gate_code=CAUTION_RECOVERING` did NOT liquidate,
    even with `circuit_breaker_tier=TIER_3_HALT` and `freeze_remaining_bars > 0`; it scaled
    risky targets to 30% instead. That is exactly the defect: a STALE `gate_code` carried in
    `account_state.json` soft-laundered this round's own `TIER_3_HALT`, so a halted account
    went through the fast-recovery branch and kept a 30% book.

    WHAT IT PINS NOW: severity only ever ESCALATES across the two archives. A stale
    `CAUTION_RECOVERING` cannot outvote `TIER_3_HALT` / an active freeze, so the Tier-3 halt
    wins and the book is 100% cash (`is_recovering` is False).
    """
    from scripts.run_live_strategy import main as live_main

    rec_dir = tmp_path / "live_halt"
    rec_dir.mkdir()
    universe_file = _write_universe(rec_dir, ["600000.SH", "BIL"])
    holdings_file = _write_json(rec_dir, "holdings.json", {"600000.SH": 0.50, "BIL": 0.50})

    # Account state has TIER_3_HALT and freeze_remaining_bars=3, but gate_code=CAUTION_RECOVERING
    state_payload = {
        "current_nav": 100000.0,
        "peak_nav": 120000.0,
        "circuit_breaker_tier": "TIER_3_HALT",
        "freeze_remaining_bars": 3,
        "gate_code": "CAUTION_RECOVERING",
        "linear_equity_scale": 0.30,
        "lifecycle_states": {
            "600000.SH": {
                "symbol": "600000.SH",
                "state": "HELD_GESTATION",
                "held_bars": 1,
                "current_weight": 0.50,
                "broker_weight": 0.50,
                "entry_price": 10.0,
                "peak_price": 10.0,
            }
        },
    }
    state_file = _write_json(rec_dir, "account_state.json", state_payload)

    # Strategy model wants 50% in 600000.SH, 50% in BIL
    # Under CAUTION_RECOVERING, risky target scales to 0.50 * 0.30 = 0.15
    patched_weights({"600000.SH": 0.50, "BIL": 0.50})

    order_df = live_main(
        _live_args(
            rec_dir,
            universe_file,
            state_file,
            _AS_OF_SECOND,
            extra=[
                "--current-holdings-file", holdings_file,
                "--min-holding-bars", "2",
            ],
        )
    )
    capsys.readouterr()

    row = order_df[order_df["symbol"] == "600000.SH"].iloc[0]
    # MUST be a 0.0 liquidation: TIER_3_HALT + freeze > 0 beat the stale CAUTION_RECOVERING.
    assert row["action"] == "SELL"
    assert float(row["target_weight"]) == pytest.approx(0.0)

    bil_row = order_df[order_df["symbol"] == "BIL"].iloc[0]
    assert bil_row["action"] == "SWEEP_CASH"
    assert float(bil_row["target_weight"]) >= 0.999

    # The same verdict holds when the carried `linear_equity_scale` was a legacy 0.0: the halt
    # does not consult the damping scale at all.
    state_legacy = dict(state_payload)
    state_legacy["linear_equity_scale"] = 0.0
    state_legacy_file = _write_json(rec_dir, "account_state_legacy.json", state_legacy)

    order_df_legacy = live_main(
        _live_args(
            rec_dir,
            universe_file,
            state_legacy_file,
            _AS_OF_SECOND,
            extra=[
                "--current-holdings-file", holdings_file,
                "--min-holding-bars", "2",
            ],
        )
    )
    capsys.readouterr()

    row_legacy = order_df_legacy[order_df_legacy["symbol"] == "600000.SH"].iloc[0]
    assert row_legacy["action"] == "SELL"
    assert float(row_legacy["target_weight"]) == pytest.approx(0.0)




# ---------------------------------------------------------------------------
# (2026-11-15 incident, Stage-2 half) The 5m call site is CACHE-FIRST and BOUNDED
# ---------------------------------------------------------------------------
# The Stage-1 half of the same incident is pinned in
# `pipeline/tests/test_nav_source_parity.py::test_stage1_wires_the_5m_load_cache_first_and_bounded`.
# Stage 2 had the identical defect and it cost a live run: `--start-date 2024-01-01` reached
# `load_intraday_5m_universe` verbatim and `cache_dir` was never forwarded, so every invocation
# re-downloaded ~2 years x 20 symbols of BaoStock 5m bars (`py-spy`: `send_msg` <-
# `_fetch_ohlcv_internal`; 22+ minutes) while the warm `data/cache.duckdb` sat unused.
#
# Both tests are 100% offline: `--data-provider synthetic` for the daily bars, a stub
# `get_data_provider` for the 5m provider, and a `tmp_path` DuckDB for the "warm cache" case.


def _five_minute_session(day: str, base: float = 100.0) -> pd.DataFrame:
    """One synthetic A-share 5m session (48 bars: 09:35..11:30, 13:05..15:00)."""
    morning = pd.date_range(f"{day} 09:35", f"{day} 11:30", freq="5min")
    afternoon = pd.date_range(f"{day} 13:05", f"{day} 15:00", freq="5min")
    idx = morning.append(afternoon)
    closes = base + pd.Series(range(len(idx)), dtype="float64").to_numpy() * 0.01
    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes + 0.05,
            "Low": closes - 0.05,
            "Close": closes,
            "Volume": 1_000.0,
        },
        index=idx,
    )


class _FiveMinuteProviderStub:
    """5m provider stub shaped like a real one (`fetch_ohlcv(symbol, start, end, interval)`).

    Records every call so a test can prove the network was skipped entirely.
    """

    def __init__(self):
        self.calls = []

    def fetch_ohlcv(self, symbol, start=None, end=None, interval="1d", **kwargs):
        self.calls.append((symbol, start, end, interval))
        return pd.DataFrame()


def _five_minute_provider_stub() -> _FiveMinuteProviderStub:
    """Stub whose CLASS NAME is the DuckDB cache key the loader resolves from the provider.

    The loader queries the caller's provider first, keyed by `type(provider).__name__` (that is
    what the cache writers stamp). Naming it `BaoStockDataProvider` reproduces the live pin
    (`--intraday-5m-provider baostock`) without a cache written by any other provider.
    """

    class BaoStockDataProvider(_FiveMinuteProviderStub):
        pass

    return BaoStockDataProvider()


def test_stage2_wires_the_5m_load_cache_first_and_bounded(tmp_path, patched_weights, capsys):
    """The Stage-2 5m call site, as `main()` actually invokes it (2026-11-15 incident).

    A CALL-SITE defect, not a loader defect: the loader accepted `cache_dir`/`start` but Stage 2
    forwarded its raw two-year `--start-date` and no cache directory. Both are invisible to a
    stub that only inspects `end`, so this asserts the arguments the real call site produces:

      * `start` clamped by the loader's own PUBLIC `intraday_5m_bounded_start` (NOT
        `--start-date 2024-01-01`);
      * `cache_dir` = the run's resolved cache directory (the same value the DAILY load gets);
      * `verbose=True`, so the per-symbol progress lines are visible;
      * ONE `[INTRADAY 5M] loading ...` line printed BEFORE the call, naming the window;
      * `expected_last_session` still forwarded exactly as before (semantics unchanged);
      * the DAILY load is untouched -- it still receives `--start-date 2024-01-01`.
    """
    from unittest.mock import patch

    import common.intraday_features as intraday_mod
    import scripts.run_live_strategy as runner
    from common.intraday_features import INTRADAY_5M_MAX_LOOKBACK_DAYS

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"BIL": 100000})
    state_file = str(tmp_path / "account_state.json")
    cache_dir = str(tmp_path / "shared_data")
    os.makedirs(cache_dir, exist_ok=True)

    patched_weights({"600000.SH": 0.5, "601857.SH": 0.0, "BIL": 0.5})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=[
            "--current-holdings-file", holdings_file,
            "--enable-intraday-5m",
            "--intraday-5m-provider", "baostock",
            "--cache-dir", cache_dir,
        ],
    )

    recorded = {}
    daily = {}

    def _loader(symbols, **kwargs):
        recorded["symbols"] = list(symbols)
        recorded["kwargs"] = dict(kwargs)
        return {}

    orig_load_live_universe = runner.load_live_universe

    def _daily_loader(live_args, symbols, start, end, **kwargs):
        daily["start"] = start
        return orig_load_live_universe(live_args, symbols, start, end, **kwargs)

    with patch.object(intraday_mod, "load_intraday_5m_universe", _loader), patch.object(
        runner, "load_live_universe", _daily_loader
    ):
        order_df = runner.main(args)

    out = capsys.readouterr().out
    kwargs = recorded["kwargs"]

    # --- the 5m window is the loader's own bound, not the run's two-year daily start
    expected_start = intraday_mod.intraday_5m_bounded_start("2024-01-01", _AS_OF_SECOND)
    assert expected_start is not None
    assert kwargs["start"] == expected_start
    assert kwargs["start"] != "2024-01-01", "Stage 2 forwarded its wide --start-date to the 5m load"
    floor = pd.Timestamp(_AS_OF_SECOND) - pd.Timedelta(days=INTRADAY_5M_MAX_LOOKBACK_DAYS)
    assert pd.Timestamp(kwargs["start"]) >= floor
    assert kwargs["end"] == _AS_OF_SECOND

    # --- the cache directory reaches the loader (it used to stay `None`)
    assert kwargs["cache_dir"] == cache_dir
    assert kwargs["cache_dir"] is not None

    # --- per-symbol progress is requested, and the staleness stamp is unchanged
    assert kwargs["verbose"] is True
    assert kwargs["expected_last_session"] is not None
    assert kwargs["market"] is not None

    # --- the DAILY load keeps the operator's --start-date, byte for byte
    assert daily["start"] == "2024-01-01"

    # --- ONE banner line, naming the stage, the symbol count, the bounded window and the
    #     (unchanged) daily start; the provider pin stays a suffix on that same line.
    banner_lines = [ln for ln in out.splitlines() if "[INTRADAY 5M] loading" in ln]
    assert len(banner_lines) == 1, f"expected exactly one 5m banner, got:\n{banner_lines}"
    banner = banner_lines[0]
    assert f"{len(recorded['symbols'])} symbols" in banner
    assert expected_start in banner and _AS_OF_SECOND in banner
    assert "provider=baostock" in banner
    assert "cache-first" in banner
    assert "日线起点仍为 2024-01-01" in banner
    assert "5m 行情提供方已固定为 baostock" in banner
    # No duplicated status line: the pin message lives on the banner, not on a second print.
    assert "[INTRADAY 5M]" in banner

    assert not order_df.empty


def test_stage2_5m_load_never_touches_the_network_on_a_warm_cache(
    tmp_path, monkeypatch, patched_weights, capsys
):
    """Same call site, REAL loader: a warm `cache.duckdb` means ZERO provider calls.

    This is the quantified half of the incident. The 5m window is seeded in a `tmp_path` DuckDB
    under the pinned provider's cache key; the provider stub records every `fetch_ohlcv`. With
    `cache_dir` forwarded and the window bounded, the loader serves every symbol from the cache
    and the provider is never asked -- i.e. the 22+ minutes of re-downloading cannot happen.
    """
    from unittest.mock import patch

    import scripts.run_live_strategy as runner
    from common.duckdb_cache import DuckDBCache

    universe_file = _write_universe(tmp_path, ["600000.SH", "601857.SH", "BIL"])
    holdings_file = _write_json(tmp_path, "holdings.json", {"BIL": 100000})
    state_file = str(tmp_path / "account_state.json")
    cache_dir = tmp_path / "shared_data"
    cache_dir.mkdir()
    cache_db = DuckDBCache(str(cache_dir / "cache.duckdb"))
    # ALL THREE symbols the run loads, cash proxy included: `symbols_to_load` is the universe
    # plus any held symbols, and a cache that lacks one of them is not "warm" for that symbol.
    for sym in ("600000.SH", "601857.SH", "BIL"):
        cache_db.store_intraday_bars(
            "BaoStockDataProvider",
            sym,
            pd.concat(
                [_five_minute_session("2024-05-09"), _five_minute_session("2024-05-10")]
            ).sort_index(),
            interval="5m",
            adjustflag="qfq",
        )
    assert os.path.exists(str(cache_dir / "cache.duckdb"))

    # Repo-relative layers must not leak in: the loader's default `parquet_dir` and its
    # fallback `data/cache.duckdb` candidate are CWD-relative, so run from `tmp_path`.
    monkeypatch.chdir(tmp_path)

    provider = _five_minute_provider_stub()
    patched_weights({"600000.SH": 0.5, "601857.SH": 0.0, "BIL": 0.5})
    args = _live_args(
        tmp_path,
        universe_file,
        state_file,
        _AS_OF_SECOND,
        extra=[
            "--current-holdings-file", holdings_file,
            "--enable-intraday-5m",
            "--intraday-5m-provider", "baostock",
            "--cache-dir", str(cache_dir),
        ],
    )

    with patch.object(runner, "get_data_provider", lambda *a, **k: provider):
        order_df = runner.main(args)

    out = capsys.readouterr().out
    # THE assertion of the fix: not one 5m fetch reached the provider.
    assert provider.calls == [], f"warm cache still hit the network: {provider.calls}"
    # ...and the rows really came from the cache, not from an empty/unavailable path.
    assert "[INFO] 5m 日内特征已聚合" in out
    assert "source=duckdb_cache" in out
    assert "provider=BaoStockDataProvider" in out
    assert not order_df.empty


# ---------------------------------------------------------------------------
# (D4 / D9b / D8, 2026-11-30) audit-field batch on ONE offline deleverage round
# ---------------------------------------------------------------------------
#
# Same fixture as `test_live_linear_equity_scale_portfolio_deleverage` (linear damping
# sets `is_portfolio_deleverage`, so the tenure lock AND the inertia band are both
# bypassed on the 600000.SH trim, and the BIL cash proxy is reconciled): the three
# additive audit fields are read straight off the returned rows / `summary.json`.
#
# AUDIT ONLY: none of them touches an order, share count, price or `trade_value`.

def test_live_deleverage_round_carries_d4_d9b_d8_audit_fields(tmp_path, patched_weights, capsys):
    from scripts.run_live_strategy import main as live_main

    del_dir = tmp_path / "live_audit_fields"
    del_dir.mkdir()
    universe_file = _write_universe(del_dir, ["600000.SH", "BIL"])
    holdings_file = _write_json(del_dir, "holdings.json", {"600000.SH": 0.50, "BIL": 0.50})

    state_payload = {
        "linear_equity_scale": 0.95,
        # 0 + the gate-2 daily bump == 1 bar held, i.e. genuinely INSIDE the tenure lock
        # (min_holding_bars=2). The other deleverage test uses 1, which the bump takes to 2
        # -- already past the lock, so it can never exercise the override.
        "holding_bars": {"600000.SH": 0},
        # (D8) the operator FORM NAV Stage 1 archived; it must survive verbatim.
        "nav_form": 199935.46,
        "nav_source": "mtm",
        "lifecycle_states": {
            "600000.SH": {
                "symbol": "600000.SH",
                "state": "HELD_GESTATION",
                "held_bars": 0,
                "current_weight": 0.50,
                "broker_weight": 0.50,
                "entry_price": 10.0,
                "peak_price": 10.0,
            }
        },
    }
    state_file = _write_json(del_dir, "account_state.json", state_payload)

    # 0.50 -> 0.475 (x0.95): |Δw| = 0.025 < inertia 0.05, held_bars 1 < min_holding_bars 2.
    patched_weights({"600000.SH": 0.50, "BIL": 0.50})

    order_df = live_main(
        _live_args(
            del_dir,
            universe_file,
            state_file,
            _AS_OF_SECOND,
            extra=[
                "--current-holdings-file", holdings_file,
                "--min-holding-bars", "2",
            ],
        )
    )
    capsys.readouterr()

    # ---- D9b: the tenure lock is still `locked`, and the bypass is declared --------
    trim = order_df[order_df["symbol"] == "600000.SH"].iloc[0]
    assert trim["action"] == "SELL"
    trim_detail = trim["detail_reason"]
    assert trim_detail["holding_lock"]["locked"] is True
    assert trim_detail["holding_lock"]["overridden"] is True
    assert trim_detail["holding_lock"]["override_reason"] == "portfolio_deleverage"
    # gate 7's band was bypassed on the same row (|Δw| 0.025 < 0.05), and says so.
    assert trim_detail["inertia_check"]["triggered"] is False
    assert trim_detail["inertia_overridden"] is True
    # the LOCK never blocked anything that should have been allowed, and the risk trim
    # is NOT mislabelled as a vol-ceiling force exit (two different paths).
    assert "vol_ceiling_force_exit" not in trim_detail

    # ---- D4: the cash row's nested inertia block follows the RECONCILED delta ------
    cash_row = order_df[order_df["symbol"] == "BIL"].iloc[0]
    cash_inertia = cash_row["detail_reason"]["inertia_check"]
    assert cash_inertia["basis"] == "cash_residual"
    # written back at 4dp and equal to the frame's own reconciled delta
    assert cash_inertia["delta_weight"] == round(float(cash_row["delta_weight"]), 4)
    # THE PROBE: the block used to carry the MODEL delta (0.525 - 0.50 = 0.025); it now
    # carries the residual that was actually booked (~0.0944 on this fixture).
    _model_delta = round(
        float(cash_row["target_weight_model"]) - float(cash_row["current_weight"]), 4
    )
    assert _model_delta == pytest.approx(0.025)
    assert cash_inertia["delta_weight"] != pytest.approx(_model_delta)
    # `triggered` keeps the MODEL verdict (0.025 < 0.05 -> False) even though the residual
    # clears the band: the residual is arithmetic, not a signal, so the gate is not re-run.
    assert cash_inertia["triggered"] is False

    # ---- D8: NAV provenance beside the Stage-2 summary ----------------------------
    with open(os.path.join(str(del_dir), "summary.json"), "r", encoding="utf-8") as f:
        summary = json.load(f)
    assert summary["nav_form_original"] == 199935.46
    assert summary["nav_adopted_source"] == "mtm"
