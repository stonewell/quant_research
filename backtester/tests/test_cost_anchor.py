"""Phase C (2026-11-30) -- `--cost-anchor {fill,reference}` on the BACKTEST side.

WHY THIS FILE EXISTS
--------------------
The backtest measures a position's hard stop / ATR trailing ladder against
`AssetLifecycleState.entry_price`. Until Phase C that number was ALWAYS the
decision-day close, because the lifecycle simulator runs before the ledger and
was never told what the order actually paid -- under `--execution-price close`
those two prices are the same, so nothing looked wrong; under `next_open` (or
`next_vwap`) they differ by the overnight gap, and the stop was then measured
against a price the portfolio never paid.

`--cost-anchor reference` (DEFAULT pending `CA1` Rule 9 adjudication; parity
with live default `--use-operator-cost-basis=False`, AGENTS Rules 9 & 11) keeps
the decision-day close (`account_state.entry_prices`) so pre-Phase-C backtest
numbers stay unchanged until `CA1` adjudicates empirical value. `--cost-anchor
fill` is the OPT-IN arm that hands the simulator the price the queued entry
actually fills at, so the two anchors can be compared on one dataset.

WHAT IS PINNED HERE
-------------------
1. `fill` anchors a BUY on the price the LEDGER fills that same order at
   (`next_open`, next session), not on the decision-day close.
2. `reference` leaves the kernel's decision-day close in place and is byte-
   identical to the pre-Phase-C engine (same equity curve, same weights, same
   decision log modulo the two additive audit keys).
3. Under `--execution-price close` the two arms are identical BY CONSTRUCTION
   (anchor == fill == decision close). That is stated as an assertion, not as a
   claim of "harmlessness" -- the arm therefore has NO discriminating power in
   that mode (AGENTS Rule 10), which is why case 4 runs under `next_open`.
4. DISCRIMINATING POWER (Rule 10): under `next_open`, on the SAME bars and the
   SAME prices, the reference arm hard-stops a name the fill arm holds, and the
   quantity that differs is `loss_pct` itself -- the number the stop gate
   consumes -- quoted on both sides below.
5. LIVE PARITY (Rule 11): the `fill` anchor equals the value
   `scripts/run_live_strategy.apply_operator_cost_basis_to_entry_prices` puts in
   `entry_prices` when the operator's recorded cost IS that fill, and the
   `reference` anchor equals live's untouched decision-day `entry_prices`. Both
   sides then run the SAME kernel (`step_position_lifecycle`), so `loss_pct` and
   the stop verdict agree.

100% offline (AGENTS Rule 1): hand-built OHLCV frames, no DuckDB, no network.
"""

from __future__ import annotations

import os
import sys

import numpy as np
import pandas as pd
import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
for _grp in ("pipeline", "ml"):
    _gdir = os.path.join(_REPO_ROOT, _grp)
    if _gdir not in sys.path:
        sys.path.insert(0, _gdir)

from common.allocation_backtester import (  # noqa: E402
    COST_ANCHOR_MODES,
    build_entry_anchor_prices,
    run_allocation_backtest,
)
from common.position_lifecycle import (  # noqa: E402
    AssetLifecycleState,
    PositionLifecycleConfig,
    PositionState,
    resolve_position_lifecycle_config,
    step_position_lifecycle,
)

# --------------------------------------------------------------------------- #
# The fixture: one symbol, one entry, and a gap that separates the two anchors.
# --------------------------------------------------------------------------- #
_SYMBOL = "AAA"
_N_BARS = 30
_SIGNAL_BAR = 10        # the sparse weights row: "hold 50% of AAA from here"
_FILL_BAR = _SIGNAL_BAR + 1
_REFERENCE_ENTRY = 100.0   # close at the decision bar
_FILL_ENTRY = 80.0         # next session's OPEN -- a 20% overnight gap down
_AFTER_CLOSE = 85.0        # every close from the fill bar on

#: -15% against the decision-day close, +6.25% against what was actually paid.
#: That single number is the whole point: the reference arm is down 15% on a
#: position it never paid 100 for.
_LOSS_VS_REFERENCE = _AFTER_CLOSE / _REFERENCE_ENTRY - 1.0
_LOSS_VS_FILL = _AFTER_CLOSE / _FILL_ENTRY - 1.0


def _index(n: int = _N_BARS) -> pd.DatetimeIndex:
    return pd.bdate_range("2022-01-03", periods=n)


def _gap_universe() -> dict:
    """`AAA` flat at 100 up to the decision bar, then a gap-down open and 85 after.

    `Open[t] = Close[t-1]` everywhere except the fill bar, whose open is 80 --
    exactly the "queued at T's close, filled at T+1's open" divergence a
    `next_open` run has and a `close` run cannot have.
    """
    idx = _index()
    closes = np.full(len(idx), _REFERENCE_ENTRY, dtype=float)
    closes[_FILL_BAR:] = _AFTER_CLOSE
    opens = np.empty(len(idx), dtype=float)
    opens[0] = closes[0]
    opens[1:] = closes[:-1]
    opens[_FILL_BAR] = _FILL_ENTRY
    return {
        _SYMBOL: pd.DataFrame(
            {
                "Open": opens,
                "High": np.maximum(opens, closes) * 1.001,
                "Low": np.minimum(opens, closes) * 0.999,
                "Close": closes,
            },
            index=idx,
        )
    }


def _sparse_weights(universe: dict, weight: float = 0.5) -> pd.DataFrame:
    idx = next(iter(universe.values())).index
    frame = pd.DataFrame(np.nan, index=idx, columns=[_SYMBOL], dtype=float)
    frame.iloc[_SIGNAL_BAR] = weight
    return frame


def _cfg(**overrides) -> PositionLifecycleConfig:
    """A lifecycle config with the entry confirmation shortened to 1 bar.

    `atr_multiplier` is pushed far out of reach so ONLY the entry-anchor-driven
    hard stop can fire: this file measures the ANCHOR, not the ATR ladder, and a
    trailing stop based on a peak computed from the decision-day close would
    confound the two.
    """
    base = resolve_position_lifecycle_config()
    base.guard_latency_bars = 1
    base.min_holding_bars = 1
    base.hard_stop_loss_pct = 0.08
    base.atr_multiplier = 1000.0
    base.enable_market_breadth = False
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def _run(execution_price: str, cost_anchor: str, **kwargs) -> dict:
    universe = _gap_universe()
    return run_allocation_backtest(
        universe,
        _sparse_weights(universe),
        initial_capital=100_000.0,
        commission_pct=0.0,
        slippage_pct=0.0,
        min_shares=1,
        execution_price=execution_price,
        enable_position_lifecycle=True,
        lifecycle_config=_cfg(),
        enable_market_breadth=False,
        cost_anchor=cost_anchor,
        **kwargs,
    )


def _strip_anchor_audit(rec: dict) -> dict:
    """The record without the (Phase C) audit-only `entry_anchor_*` keys."""
    return {k: v for k, v in rec.items() if not str(k).startswith("entry_anchor_")}


def _buy_records(result: dict) -> list:
    return [r for r in (result.get("lifecycle_records") or []) if r.get("action") == "BUY"]


def _hard_stops(result: dict) -> list:
    return [
        r for r in (result.get("lifecycle_records") or [])
        if r.get("action") == "SELL"
        and str((r.get("detail_reason") or {}).get("last_exit_type")) == "HARD_STOP"
    ]


# --------------------------------------------------------------------------- #
# 1. The fill anchor IS the price the ledger fills at.
# --------------------------------------------------------------------------- #
def test_fill_anchor_equals_the_ledger_fill_price_in_next_open_mode():
    result = _run("next_open", "fill")
    assert result["cost_anchor"] == "fill"
    assert result["entry_anchor_source"] == "fill"

    buys = _buy_records(result)
    assert len(buys) == 1, f"expected exactly one entry, got {[b['date'] for b in buys]}"
    entry = buys[0]
    assert entry["entry_anchor_source"] == "fill"
    # The anchor is the NEXT session's open (the fill bar), never the decision close.
    assert entry["entry_anchor_price"] == pytest.approx(_FILL_ENTRY)
    assert entry["entry_anchor_price"] != pytest.approx(_REFERENCE_ENTRY)

    # ...and that same number is what the ledger booked the trade at.
    ledger_buys = [
        r for r in result["rebalance_report"].to_dict("records") if r["action"] == "BUY"
    ]
    assert len(ledger_buys) == 1
    assert ledger_buys[0]["price"] == pytest.approx(_FILL_ENTRY)
    assert ledger_buys[0]["price"] == pytest.approx(entry["entry_anchor_price"])
    assert ledger_buys[0]["date"] == str(_index()[_FILL_BAR].date())


# --------------------------------------------------------------------------- #
# 2. `reference` is the pre-Phase-C path: decision-day close, nothing else moves.
# --------------------------------------------------------------------------- #
def test_reference_arm_keeps_the_decision_day_close_and_the_pre_phase_c_numbers():
    result = _run("next_open", "reference")
    assert result["cost_anchor"] == "reference"

    buys = _buy_records(result)
    # The reference arm hard-stops this gap and later re-enters (the target is
    # still 0.5), so there is at least the one entry this test is about.
    assert len(buys) >= 1
    assert buys[0]["entry_anchor_source"] == "reference"
    assert buys[0]["entry_anchor_price"] == pytest.approx(_REFERENCE_ENTRY)

    # The PRE-Phase-C engine is "the simulator was never handed an anchor", i.e.
    # a bare `simulate_position_lifecycle` call whose records are then replayed
    # through the engine (the F4 pass-through). Reproduce it exactly and require
    # a cell-for-cell match of the equity curve and the ledger.
    from common.position_lifecycle import simulate_position_lifecycle

    universe = _gap_universe()
    raw_weights = _sparse_weights(universe)
    bare_weights, bare_records = simulate_position_lifecycle(
        universe=universe,
        target_weights=raw_weights,
        cfg=_cfg(),
        market="other",
        cash_proxy=None,
    )
    baseline = run_allocation_backtest(
        universe,
        bare_weights,
        initial_capital=100_000.0,
        commission_pct=0.0,
        slippage_pct=0.0,
        min_shares=1,
        execution_price="next_open",
        enable_position_lifecycle=True,
        lifecycle_config=_cfg(),
        lifecycle_records=bare_records,
        enable_market_breadth=False,
    )
    pd.testing.assert_frame_equal(
        result["equity_curve"], baseline["equity_curve"], check_exact=True
    )
    pd.testing.assert_frame_equal(
        result["actual_weights"], baseline["actual_weights"], check_exact=True
    )
    pd.testing.assert_frame_equal(
        result["rebalance_report"], baseline["rebalance_report"], check_exact=True
    )
    for got, want in zip(result["lifecycle_records"], baseline["lifecycle_records"]):
        assert _strip_anchor_audit(got) == _strip_anchor_audit(want)


# --------------------------------------------------------------------------- #
# 3. `close` mode: identical by construction -- and therefore NO discriminating
#    power. Pinned so nobody runs the ablation there and reports "no effect".
# --------------------------------------------------------------------------- #
def test_close_mode_arms_are_identical_by_construction_and_so_cannot_discriminate():
    fill = _run("close", "fill")
    ref = _run("close", "reference")
    assert fill["cost_anchor"] == "fill" and ref["cost_anchor"] == "reference"

    pd.testing.assert_frame_equal(fill["equity_curve"], ref["equity_curve"], check_exact=True)
    pd.testing.assert_frame_equal(fill["actual_weights"], ref["actual_weights"], check_exact=True)
    assert len(_hard_stops(fill)) == len(_hard_stops(ref))

    # Same ANCHOR VALUE on every entry (close == fill here); only the arm label
    # differs. A zero delta in this mode proves the experiment is blind, NOT that
    # the anchor is harmless -- see the `next_open` case below.
    assert [r["entry_anchor_price"] for r in _buy_records(fill)] == [
        r["entry_anchor_price"] for r in _buy_records(ref)
    ]
    assert [r["entry_anchor_source"] for r in _buy_records(fill)] == ["fill"] * len(_buy_records(fill))
    assert [r["entry_anchor_source"] for r in _buy_records(ref)] == ["reference"] * len(_buy_records(ref))


# --------------------------------------------------------------------------- #
# 4. DISCRIMINATING POWER (Rule 10): the two arms disagree, and the quantity
#    that disagrees is `loss_pct` itself -- the hard-stop gate's own input.
# --------------------------------------------------------------------------- #
def test_reference_vs_fill_have_discriminating_power_on_next_open_data():
    fill = _run("next_open", "fill")
    ref = _run("next_open", "reference")

    # (a) The probe: the anchor on the SAME entry.
    fill_anchor = _buy_records(fill)[0]["entry_anchor_price"]
    ref_anchor = _buy_records(ref)[0]["entry_anchor_price"]
    assert fill_anchor == pytest.approx(_FILL_ENTRY)
    assert ref_anchor == pytest.approx(_REFERENCE_ENTRY)
    assert fill_anchor != pytest.approx(ref_anchor)

    # (b) The stop verdict, on the SAME bar and the SAME current price.
    ref_stops = _hard_stops(ref)
    fill_stops = _hard_stops(fill)
    assert len(ref_stops) == 1, "the decision-close anchor must hard-stop this gap"
    assert fill_stops == [], "the fill anchor must not: the position is UP on cost"

    ref_stop = ref_stops[0]
    detail = ref_stop["detail_reason"]
    assert detail["entry_price"] == pytest.approx(_REFERENCE_ENTRY)
    assert detail["loss_pct"] == pytest.approx(_LOSS_VS_REFERENCE, abs=1e-9)
    assert detail["loss_pct"] <= -0.08

    # (c) The same bar under the fill arm: still held, and the loss the DEPLOYED
    #     gate would compute off the real fill is positive (never a stop).
    assert detail["current_price"] == pytest.approx(_AFTER_CLOSE)
    assert _LOSS_VS_FILL > 0.0
    fill_holds = [
        r for r in fill["lifecycle_records"]
        if r["symbol"] == _SYMBOL and r["date"].startswith(str(_index()[_FILL_BAR].date()))
    ]
    assert fill_holds, "the fill arm must still evaluate that bar"
    assert all(r["action"] != "SELL" for r in fill_holds), (
        "the fill arm must not sell on the bar the reference arm hard-stopped: "
        f"{[(r['action'], r['reason']) for r in fill_holds]}"
    )

    # (d) The portfolio consequence, so the probe is not just a log difference:
    #     the reference arm pays for a stop + a re-entry that the fill arm never
    #     trades (the flat post-gap prices make the final holding identical, so
    #     turnover -- not return -- is the honest discriminator here).
    assert ref["total_turnover"] > fill["total_turnover"]


# --------------------------------------------------------------------------- #
# 5. LIVE PARITY (Rule 11): same anchor, same loss_pct, same verdict.
# --------------------------------------------------------------------------- #
def test_live_parity_fill_anchor_and_reference_anchor_agree_with_the_live_path():
    from scripts.run_live_strategy import (  # noqa: E402 -- lazy: heavy module
        apply_operator_cost_basis_to_entry_prices,
        operator_cost_basis_enabled,
    )

    # The live default: `account_state.entry_prices` holds the DECISION-DAY price.
    live_reference_entry_prices = {_SYMBOL: _REFERENCE_ENTRY}
    # The operator's real weighted cost, i.e. what the broker says was paid --
    # in this fixture, the same open the backtest filled at.
    operator_cost = {_SYMBOL: _FILL_ENTRY}

    assert operator_cost_basis_enabled(True) is True
    live_fill_entry_prices = apply_operator_cost_basis_to_entry_prices(
        live_reference_entry_prices, operator_cost
    )
    # OFF is inert: the reference price survives untouched.
    live_off = apply_operator_cost_basis_to_entry_prices(live_reference_entry_prices, {})
    assert live_off[_SYMBOL] == pytest.approx(_REFERENCE_ENTRY)
    assert live_fill_entry_prices[_SYMBOL] == pytest.approx(_FILL_ENTRY)
    # ...and the seed map itself is never mutated in place.
    assert live_reference_entry_prices[_SYMBOL] == pytest.approx(_REFERENCE_ENTRY)

    bt_fill = _buy_records(_run("next_open", "fill"))[0]["entry_anchor_price"]
    bt_ref = _buy_records(_run("next_open", "reference"))[0]["entry_anchor_price"]
    assert bt_fill == pytest.approx(live_fill_entry_prices[_SYMBOL])
    assert bt_ref == pytest.approx(live_off[_SYMBOL])

    # Both sides dispatch the SAME kernel, so the stop gate's input agrees too.
    def _kernel_verdict(entry_price: float):
        state = AssetLifecycleState(
            symbol=_SYMBOL,
            state=PositionState.HELD_ACTIVE,
            held_bars=3,
            entry_price=entry_price,
            peak_price=max(entry_price, _REFERENCE_ENTRY),
            current_weight=0.5,
        )
        return step_position_lifecycle(
            state=state,
            raw_target_weight=0.5,
            current_price=_AFTER_CLOSE,
            cfg=_cfg(),
            market="us",
            atr=None,
        )

    live_verdict = _kernel_verdict(live_fill_entry_prices[_SYMBOL])
    ref_verdict = _kernel_verdict(live_off[_SYMBOL])
    assert live_verdict.action == "HOLD", live_verdict.reason
    assert ref_verdict.action == "SELL", ref_verdict.reason
    assert ref_verdict.detail_reason["loss_pct"] == pytest.approx(_LOSS_VS_REFERENCE, abs=1e-9)
    assert ref_verdict.detail_reason["last_exit_type"] == "HARD_STOP"

    # The backtest's own records carry the same loss_pct on the same verdict --
    # one kernel, two drivers, one number.
    ref_stop = _hard_stops(_run("next_open", "reference"))[0]
    assert ref_stop["detail_reason"]["loss_pct"] == pytest.approx(
        ref_verdict.detail_reason["loss_pct"], abs=1e-12
    )


# --------------------------------------------------------------------------- #
# 6. Plumbing: modes are validated, the builder shifts to the fill bar, and the
#    summary-level knob cannot be something else.
# --------------------------------------------------------------------------- #
def test_cost_anchor_mode_is_validated_and_default_is_reference():
    import backtester.run_backtest as rb

    assert COST_ANCHOR_MODES == ("fill", "reference")
    universe = _gap_universe()
    with pytest.raises(ValueError, match="cost_anchor must be one of"):
        run_allocation_backtest(
            universe, _sparse_weights(universe), cost_anchor="decision_close",
        )
    # Default arm == reference (pending CA1 Rule 9 adjudication; parity with
    # live default `--use-operator-cost-basis=False`).
    default = run_allocation_backtest(
        universe, _sparse_weights(universe), enable_position_lifecycle=False,
    )
    assert default["cost_anchor"] == "reference"
    assert default["entry_anchor_source"] == "reference"

    parsed = rb.build_arg_parser().parse_args(["--strategy-file", "dummy.json"])
    assert parsed.cost_anchor == "reference"


def test_build_entry_anchor_prices_shifts_to_the_fill_bar_for_next_open():
    universe = _gap_universe()
    idx = next(iter(universe.values())).index

    close_mode = build_entry_anchor_prices(universe, idx, [_SYMBOL], execution_price="close")
    assert close_mode.iloc[_SIGNAL_BAR, 0] == pytest.approx(_REFERENCE_ENTRY)

    next_open = build_entry_anchor_prices(universe, idx, [_SYMBOL], execution_price="next_open")
    assert next_open.iloc[_SIGNAL_BAR, 0] == pytest.approx(_FILL_ENTRY)
    # The last bar has no successor, so it has no fill price at all: NaN, never
    # a fabricated/forward-filled one.
    assert np.isnan(next_open.iloc[-1, 0])


def test_walkforward_warmup_anchor_matches_the_engine_anchor():
    """The warmed-fold path must use the same anchor as the engine (otherwise a
    fold measures its stops against the decision-day close while a standard run
    measures them against the fill -- silently different books).

    `_warmup_entry_anchor` is the single place that decision lives, and the
    `reference` arm must return `None` (a strict no-op), not a matrix.
    """
    from types import SimpleNamespace

    import backtester.run_backtest as rb

    universe = _gap_universe()
    weights = _sparse_weights(universe)

    fill_anchor = rb._warmup_entry_anchor(
        universe, weights, SimpleNamespace(cost_anchor="fill", execution_price="next_open")
    )
    assert fill_anchor is not None
    assert fill_anchor.iloc[_SIGNAL_BAR, 0] == pytest.approx(_FILL_ENTRY)

    assert rb._warmup_entry_anchor(
        universe, weights, SimpleNamespace(cost_anchor="reference", execution_price="next_open")
    ) is None
    # Bare namespace with no `cost_anchor` attribute also defaults to `reference` -> None.
    assert rb._warmup_entry_anchor(
        universe, weights, SimpleNamespace(execution_price="next_open")
    ) is None

    # `close` mode: the matrix is the close itself, so the warm-up and the
    # in-engine path agree by value as well as by code path.
    close_anchor = rb._warmup_entry_anchor(
        universe, weights, SimpleNamespace(cost_anchor="fill", execution_price="close")
    )
    assert close_anchor.iloc[_SIGNAL_BAR, 0] == pytest.approx(_REFERENCE_ENTRY)


def test_gap_down_fill_resets_phantom_peak_for_atr_trailing_stop_while_gap_up_never_lifts_peak():
    """High #2: Under `next_open` + `cost_anchor='fill'`, a gap-down fill (`80.0`
    after decision-day close `100.0`) was never owned at `100.0`, so `peak_price`
    must reset down to `80.0` -- preventing a spurious `TRAILING_STOP` on the
    winning bar `t+1` (`85.0`) under realistic `atr_multiplier=4.5`. Conversely,
    a gap-up fill (`120.0` after decision close `100.0`) must NOT lift `peak_price`
    above `100.0`, setting `peak_below_cost=True`.
    """
    from common.position_lifecycle import simulate_position_lifecycle

    # 1. Gap-down with realistic `atr_multiplier=4.5` and controlled tight ATR (~2.0)
    #    so phantom peak 100.0 would have stop 100 - 4.5*2 = 91.0 > 85.0 (spurious SELL),
    #    whereas reset peak 80.0 has stop 80 - 4.5*2 = 71.0 < 85.0 (HOLD).
    universe = _gap_universe()
    idx = next(iter(universe.values())).index
    df = universe[_SYMBOL].copy()
    df["High"] = df["Close"] + 1.0
    df["Low"] = df["Close"] - 1.0
    universe_tight_atr = {_SYMBOL: df}

    result_gap_down = run_allocation_backtest(
        universe_tight_atr,
        _sparse_weights(universe_tight_atr),
        initial_capital=100_000.0,
        commission_pct=0.0,
        slippage_pct=0.0,
        min_shares=1,
        execution_price="next_open",
        enable_position_lifecycle=True,
        lifecycle_config=_cfg(atr_multiplier=4.5),
        enable_market_breadth=False,
        cost_anchor="fill",
    )
    trailing_stops = [
        r for r in result_gap_down["lifecycle_records"]
        if r["action"] == "SELL"
        and str((r.get("detail_reason") or {}).get("last_exit_type")) == "TRAILING_STOP"
    ]
    assert trailing_stops == [], (
        f"gap-down fill should reset phantom peak to 80.0 and NOT fire TRAILING_STOP at 85.0: {trailing_stops}"
    )
    entry_rec = _buy_records(result_gap_down)[0]
    assert entry_rec["detail_reason"]["state_after"]["entry_price"] == pytest.approx(_FILL_ENTRY)
    assert entry_rec["detail_reason"]["state_after"]["peak_price"] == pytest.approx(_FILL_ENTRY)

    # 2. Gap-up fill (`120.0` vs decision close `100.0`): `peak_price` stays `100.0`
    #    (never lifted to an unprinted HWM) and `peak_below_cost` becomes `True`.
    gap_up_univ = _gap_universe()
    gap_up_df = gap_up_univ[_SYMBOL].copy()
    gap_up_df["Close"] = 100.0
    gap_up_df["Open"] = 100.0
    gap_up_df.iloc[_FILL_BAR, gap_up_df.columns.get_loc("Open")] = 120.0
    gap_up_df["High"] = np.maximum(gap_up_df["Open"], gap_up_df["Close"]) * 1.001
    gap_up_df["Low"] = np.minimum(gap_up_df["Open"], gap_up_df["Close"]) * 0.999

    # Stop simulation on the entry bar itself so we can inspect the opening state directly.
    single_weights = _sparse_weights({_SYMBOL: gap_up_df}).iloc[: _SIGNAL_BAR + 1]
    anchor_df = build_entry_anchor_prices(
        {_SYMBOL: gap_up_df}, idx, [_SYMBOL], execution_price="next_open"
    )
    _, gap_up_records = simulate_position_lifecycle(
        universe={_SYMBOL: gap_up_df.iloc[: _SIGNAL_BAR + 1]},
        target_weights=single_weights,
        cfg=_cfg(hard_stop_loss_pct=0.50, atr_multiplier=1000.0),
        market="other",
        entry_anchor_prices=anchor_df,
        entry_anchor_source="fill",
    )
    open_buy = [r for r in gap_up_records if r["action"] == "BUY"][0]
    assert open_buy["entry_anchor_price"] == pytest.approx(120.0)
    assert open_buy["entry_anchor_source"] == "fill"
    assert open_buy["detail_reason"]["state_after"]["entry_price"] == pytest.approx(120.0)
    assert open_buy["detail_reason"]["state_after"]["peak_price"] == pytest.approx(100.0)


def test_opening_buy_syncs_state_after_and_addon_buy_retains_fill_anchor_source():
    """High #5: Opening BUY syncs `detail_reason['state_after']['entry_price']` with
    `entry_anchor_price`, and a subsequent add-on BUY while holding keeps the mother
    position's `entry_anchor_price` AND `entry_anchor_source == 'fill'`.
    """
    universe = _gap_universe()
    weights = _sparse_weights(universe, weight=0.30)
    # Add-on BUY several bars later (+25pp clears the 5% inertia threshold).
    weights.iloc[_SIGNAL_BAR + 4] = 0.55

    result = run_allocation_backtest(
        universe,
        weights,
        initial_capital=100_000.0,
        commission_pct=0.0,
        slippage_pct=0.0,
        min_shares=1,
        execution_price="next_open",
        enable_position_lifecycle=True,
        lifecycle_config=_cfg(),
        enable_market_breadth=False,
        cost_anchor="fill",
    )
    buys = _buy_records(result)
    assert len(buys) == 2, f"expected opening BUY + add-on BUY, got {len(buys)}"

    opening, addon = buys[0], buys[1]
    assert opening["entry_anchor_price"] == pytest.approx(_FILL_ENTRY)
    assert opening["entry_anchor_source"] == "fill"
    assert opening["detail_reason"]["state_after"]["entry_price"] == pytest.approx(_FILL_ENTRY)

    # Add-on BUY preserves mother position's fill basis AND its 'fill' source provenance.
    assert addon["entry_anchor_price"] == pytest.approx(_FILL_ENTRY)
    assert addon["entry_anchor_source"] == "fill"


def test_warmup_entry_anchor_handles_calendar_hole_and_next_vwap_ignores_excluded_symbols():
    """Med #3: A non-trading calendar hole in `weights.index` must not shift into
    `NaN` when building the entry anchor, and `build_entry_anchor_prices(...,
    symbols=['AAA'], execution_price='next_vwap')` must succeed even when an
    unrelated symbol `'CASH'` in `universe` has no `VWAP`/`Amount` column.
    """
    from types import SimpleNamespace

    import backtester.run_backtest as rb

    universe = _gap_universe()
    idx = next(iter(universe.values())).index
    # Insert a Saturday non-trading hole right after `_SIGNAL_BAR` in `weights.index`.
    hole_day = idx[_SIGNAL_BAR] + pd.Timedelta(days=1)
    if hole_day in idx:
        hole_day = idx[_SIGNAL_BAR] + pd.Timedelta(hours=12)
    holed_idx = idx.insert(_SIGNAL_BAR + 1, hole_day)
    holed_weights = pd.DataFrame(np.nan, index=holed_idx, columns=[_SYMBOL], dtype=float)
    holed_weights.loc[idx[_SIGNAL_BAR], _SYMBOL] = 0.5

    warm_anchor = rb._warmup_entry_anchor(
        universe,
        holed_weights,
        SimpleNamespace(cost_anchor="fill", execution_price="next_open"),
    )
    assert warm_anchor is not None
    # Signal bar still shifts to the next trading session's open (`_FILL_ENTRY`), not NaN!
    assert warm_anchor.loc[idx[_SIGNAL_BAR], _SYMBOL] == pytest.approx(_FILL_ENTRY)
    assert np.isnan(warm_anchor.loc[hole_day, _SYMBOL])

    # `next_vwap` with an excluded `'CASH'` symbol lacking VWAP/Amount:
    aaa_df = universe[_SYMBOL].copy()
    aaa_df["Volume"] = 1_000.0
    aaa_df["Amount"] = aaa_df["Open"] * 1_000.0
    cash_df = pd.DataFrame({"Open": 100.0, "High": 100.0, "Low": 100.0, "Close": 100.0}, index=idx)
    vwap_univ = {_SYMBOL: aaa_df, "CASH": cash_df}

    vwap_anchor = build_entry_anchor_prices(
        vwap_univ, idx, symbols=[_SYMBOL], execution_price="next_vwap"
    )
    assert list(vwap_anchor.columns) == [_SYMBOL]
    assert vwap_anchor.iloc[_SIGNAL_BAR, 0] == pytest.approx(_FILL_ENTRY)


def test_cli_suppress_inertia_echo_default_is_none_so_strategy_json_false_is_honored():
    """Low #8: `--suppress-inertia-echo` / `--no-suppress-inertia-echo` default to
    `None` on the CLI parser so `"suppress_inertia_echo": false` in strategy JSON
    is honored when neither CLI flag is passed, while omitting both still resolves
    to `True`.
    """
    import backtester.run_backtest as rb

    args_default = rb.build_arg_parser().parse_args(["--strategy-file", "dummy.json"])
    assert args_default.suppress_inertia_echo is None
    assert (
        resolve_position_lifecycle_config({"suppress_inertia_echo": False}, args_default).suppress_inertia_echo
        is False
    )
    assert resolve_position_lifecycle_config({}, args_default).suppress_inertia_echo is True

    args_on = rb.build_arg_parser().parse_args(
        ["--strategy-file", "dummy.json", "--suppress-inertia-echo"]
    )
    assert (
        resolve_position_lifecycle_config({"suppress_inertia_echo": False}, args_on).suppress_inertia_echo
        is True
    )
    args_off = rb.build_arg_parser().parse_args(
        ["--strategy-file", "dummy.json", "--no-suppress-inertia-echo"]
    )
    assert (
        resolve_position_lifecycle_config({"suppress_inertia_echo": True}, args_off).suppress_inertia_echo
        is False
    )
