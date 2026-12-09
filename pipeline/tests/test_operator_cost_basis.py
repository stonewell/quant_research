"""Phase B: the operator weighted cost basis becomes the LIVE lifecycle anchor.

WHY THIS FILE EXISTS (AGENTS Rule 11 -- backtest/live parity)
-------------------------------------------------------------
The backtest anchors its stop-loss ladder on the REAL fill price a position was
opened at. Live did not: `scripts/run_live_strategy.py` hydrated
`AssetLifecycleState.entry_price` from `account_state.entry_prices`, which is the
decision-day REFERENCE price kept by the engine -- not what the operator actually
paid. The 2026-11-30/145159 ticket shows the size of that gap:

| symbol      | reference | operator weighted cost | truth at the close |
|-------------|-----------|------------------------|--------------------|
| 601919.SH   | 16.67     | **17.996**             | looked +5.1%, was -2.6% |
| 601728.SH   | 6.91      | **5.113**              | looked losing, was a +34% winner |
| 300394.SZ   | 160.52    | **148.247**            | looked +0.3%, was +10% |

`--use-operator-cost-basis` re-anchors `entry_price` on the operator's persistent
weighted cost (`account_state.entry_cost_basis`). It is a PARITY repair, not a new
strategy. It is now **DEFAULT ON — mandatory** (2026-12-08): `BASE_VERSION 3.0.0` made the
same cost a mandatory MODEL input (`params["entry_cost_basis"]`, see
`test_live_cost_basis_injection.py`), so there is no reference-price arm left to fall back
to. Kill-switch: `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` now REFUSES TO ISSUE A
TICKET (it never re-anchors on the reference price).

WHAT IS PINNED HERE
-------------------
1. The DEFAULT run (no flag) substitutes the operator cost: the re-anchor no longer
   needs to be opted into, and the flag is accepted only for compatibility.
2. ON substitutes the cost per symbol, sets `entry_price_approx=False` and writes
   `entry_cost_basis_applied=True` (+ source / source date) on the state and ticket.
3. The anchor is what the hard-stop gate consumes: at the DEPLOYED -8% threshold,
   601919 at 17.52 flips from +5.10% to **-2.64%** (no order yet); with a 2.5%
   threshold the same bar turns into `last_exit_type=HARD_STOP` while the reference
   anchor does not -- the discriminating probe.
4. A real winner (601728) is NOT turned into an exit, and `peak_price` is never
   lifted to the cost (`peak_below_cost` records the peak-under-cost case instead).
5. Re-anchoring never rewrites history: `entry_streak` / `peak_price` / `held_bars`
   / `breakdown_streak` keep their values.
6. The env kill-switch now REFUSES TO ISSUE A TICKET instead of selecting the
   reference price (2026-12-08: "disabled" is the absence of a valid anchor, not an
   alternative anchor).
7. A HELD symbol with no recorded cost fails the round closed before any ticket is
   written (2026-12-08; the old "keep the reference price + approx flag" branch is
   deleted -- see `test_live_cost_basis_injection.py`).
8. STATE INHERITANCE: the cost is persistent. Only Day 1 has a sidecar; Days 2-3
   inherit the exact same numbers (`source="prior_state"`), because an unchanged
   operator number must not change on a deploy.
9. A full exit DROPS the symbol's cost from the state, so a same-day re-open cannot
   inherit the departed lot's basis (it waits for the operator and is re-anchored
   approximately, `entry_price_approx=True`).

100% offline: hand-written states plus the synthetic provider on pinned past
sessions, writing only under `tmp_path` (same harness as
`test_prior_state_applicability.py`).
"""

import json
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest

from common.position_lifecycle import (
    AssetLifecycleState,
    PositionLifecycleConfig,
    PositionState,
    cold_start_lifecycle_state,
    step_position_lifecycle,
)
from scripts.run_live_strategy import (
    ENTRY_COST_BASIS_FIELD,
    ENTRY_COST_BASIS_SOURCE_DATE_FIELD,
    ENTRY_COST_BASIS_SOURCE_FIELD,
    ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
    ENTRY_COST_BASIS_SOURCE_PRIOR_STATE,
    ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL,
    OperatorCostBasisRequiredError,
    annotate_lifecycle_state_with_cost_basis,
    apply_operator_cost_basis_to_entry_prices,
    operator_cost_basis_enabled,
    prune_operator_cost_basis,
    resolve_operator_cost_basis,
)

#: The 145159-shaped book: 5 positions, complete cost dictionary.
_REFERENCE = {
    "601919.SH": 16.67,
    "601728.SH": 6.91,
    "300394.SZ": 160.52,
    "600900.SH": 30.38,
    "601398.SH": 6.20,
}
_COST = {
    "601919.SH": 17.996,
    "601728.SH": 5.113,
    "300394.SZ": 148.247,
    "600900.SH": 27.825,
    "601398.SH": 6.05,
}
_PEAK = {
    "601919.SH": 17.937,
    "601728.SH": 7.05,
    "300394.SZ": 171.20,
    "600900.SH": 31.50,
    "601398.SH": 6.40,
}

#: The synthetic provider prices CN equities in the 80-110 range, so the literal
#: 145159 numbers would hard-stop a 148.247 "cost" against an 88.72 close. The
#: `main()` integration cases therefore scale the SAME shape by 0.5 (still away from
#: every synthetic close, so no stop fires and the whole book stays held); the literal
#: 17.996 / 5.113 / 148.247 numbers are exercised exactly in the anchor tests below.
_MAIN_SCALE = 0.5
_MAIN_REFERENCE = {symbol: price * _MAIN_SCALE for symbol, price in _REFERENCE.items()}
_MAIN_COST = {symbol: price * _MAIN_SCALE for symbol, price in _COST.items()}
_MAIN_PEAK = {symbol: price * _MAIN_SCALE for symbol, price in _PEAK.items()}
_STRAT = "equal_weight"
_UNIV = "custom_universe"
_AS_OF = "2024-05-10"
_ENTRY_DATE = "2024-05-09"


# --------------------------------------------------------------------------- #
# Fixtures / harness
# --------------------------------------------------------------------------- #
def _lifecycle_states(reference_map=None, peak_map=None):
    reference_map = reference_map or _REFERENCE
    peak_map = peak_map or _PEAK
    states = {}
    for symbol, reference in reference_map.items():
        states[symbol] = {
            "symbol": symbol,
            "state": "HELD_ACTIVE",
            "held_bars": 40,
            "entry_streak": 3,
            "exit_streak": 0,
            "cooldown_remaining": 0,
            "entry_price": reference,
            "peak_price": peak_map[symbol],
            "current_weight": 0.1,
            "broker_weight": 0.1,
            "last_exit_type": None,
            "expansion_streak": 0,
            "breakdown_streak": 2,
            "last_exit_price": 0.0,
            "cold_start": False,
            "entry_price_approx": False,
        }
    return states


def _account_state(reference=None, cost=None, peak=None, **overrides):
    reference = reference or _REFERENCE
    cost = cost or _COST
    state = {
        "as_of_date": _ENTRY_DATE,
        "current_nav": 100000.0,
        "entry_prices": dict(reference),
        "entry_cost_basis": dict(cost),
        "entry_cost_basis_source": ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        "entry_cost_basis_source_date": _ENTRY_DATE,
        "lifecycle_states": _lifecycle_states(reference, peak),
        "holding_bars": {symbol: 40 for symbol in reference},
        "entry_signal_streak": {symbol: 3 for symbol in reference},
        "zero_target_streak": {},
        "last_exit_date": {},
    }
    state.update(overrides)
    return state


def _main_state(**overrides):
    """`_account_state` scaled to the synthetic provider's price level (see `_MAIN_SCALE`)."""
    return _account_state(_MAIN_REFERENCE, _MAIN_COST, _MAIN_PEAK, **overrides)


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def _read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _archive_root(output_dir):
    """The dir whose dated SUBdirectories are the run archive (see the seed note below)."""
    absolute = os.path.abspath(str(output_dir))
    base = os.path.basename(absolute)
    is_date_dir = len(base) == 10 and base[4] == "-" and base[7] == "-"
    return os.path.dirname(absolute) if is_date_dir else absolute


def _run_main(
    tmp_path,
    output_dir,
    *,
    state=None,
    symbols=None,
    holdings=None,
    as_of_date=_AS_OF,
    extra_args=(),
    monkeypatch=None,
):
    """One REAL `run_live_strategy.main()`; returns `(state, ticket)` from disk."""
    from scripts.run_live_strategy import main

    symbols = list(symbols or _REFERENCE)
    holdings = dict(holdings if holdings is not None else {s: 100 for s in symbols})
    universe_file = os.path.join(str(tmp_path), "univ.txt")
    with open(universe_file, "w", encoding="utf-8") as f:
        f.write("\n".join(symbols) + "\n")
    holdings_file = os.path.join(str(tmp_path), "holdings.json")
    _write_json(holdings_file, holdings)
    state_file = os.path.join(output_dir, "account_state.json")
    os.makedirs(output_dir, exist_ok=True)
    if state is not None:
        _write_json(state_file, state)
    # (2026-12-08) The peak-window start is now resolved from the run archive and the run
    # refuses to ticket without it. This fixture pins the COST contract, so it declares the
    # book FLAT on an old session (`account_state.json` only -- a `post_holdings.json` here
    # would also change `holding_bars`): the batch visibly starts at `as_of`. The resolver's
    # own contract, including both fail-closed cases, is pinned in
    # `test_live_peak_window_batch_start.py`.
    _seed_dir = os.path.join(_archive_root(output_dir), "2000-01-03")
    os.makedirs(_seed_dir, exist_ok=True)
    with open(os.path.join(_seed_dir, "account_state.json"), "w", encoding="utf-8") as _f:
        json.dump({"as_of_date": "2000-01-03", "holdings": {}}, _f)

    argv = [
        "run_live_strategy.py",
        "--strategy", _STRAT,
        "--universe-file", universe_file,
        "--current-holdings-file", holdings_file,
        "--account-state-file", state_file,
        "--output-dir", output_dir,
        "--as-of-date", as_of_date,
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
    ]
    argv.extend(extra_args)
    if monkeypatch is not None:
        monkeypatch.setattr(sys, "argv", argv)
        main()
    else:
        main(argv)
    return (
        _read_json(state_file),
        _read_json(os.path.join(output_dir, "live_trading_ticket.json")),
    )


def _rows_by_symbol(ticket):
    rows = ticket["orders"] if isinstance(ticket, dict) else ticket
    return {row["symbol"]: row for row in rows}


# --------------------------------------------------------------------------- #
# 1. DEFAULT ON: the cost is the anchor without any flag; kill-switch REFUSES a ticket
# --------------------------------------------------------------------------- #
def test_default_run_anchors_on_the_operator_cost_without_the_flag(tmp_path, monkeypatch):
    """The re-anchor is no longer opt-in: omitting `--use-operator-cost-basis` uses it."""
    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)
    default_dir = str(tmp_path / "default")
    state, ticket = _run_main(
        tmp_path, default_dir, state=_main_state(), monkeypatch=monkeypatch
    )

    rows = _rows_by_symbol(ticket)
    block = rows["601919.SH"]["detail_reason"]["lifecycle_state"]
    assert block["entry_price"] == pytest.approx(_MAIN_COST["601919.SH"]), (
        "the default run must use the operator's weighted cost as the anchor"
    )
    assert block["entry_price_approx"] is False
    assert block["entry_cost_basis_applied"] is True
    # The persistent operator map survives the round unchanged.
    assert state[ENTRY_COST_BASIS_FIELD] == pytest.approx(_MAIN_COST)
    assert state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL


def test_env_kill_switch_refuses_to_issue_a_ticket(tmp_path, monkeypatch):
    """`LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` == "no ticket", never "reference price".

    (2026-12-08, `BASE_VERSION 3.0.0`) The anchor became a mandatory model input, so
    "disabled" can no longer mean "use the reference price": the run must abort.
    """
    killed_dir = str(tmp_path / "killed")
    monkeypatch.setenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", "1")
    with pytest.raises(OperatorCostBasisRequiredError) as excinfo:
        _run_main(
            tmp_path,
            killed_dir,
            state=_main_state(),
            extra_args=["--use-operator-cost-basis"],
            monkeypatch=monkeypatch,
        )
    assert "LIVETRADING_DISABLE_OPERATOR_COST_BASIS" in str(excinfo.value)
    assert not os.path.exists(os.path.join(killed_dir, "live_trading_ticket.json"))
    assert operator_cost_basis_enabled(True) is False


# --------------------------------------------------------------------------- #
# 2. ON: the anchor is replaced, provenance says so
# --------------------------------------------------------------------------- #
def test_on_replaces_anchor_with_operator_cost(tmp_path, monkeypatch):
    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)
    out_dir = str(tmp_path / "on")
    state, ticket = _run_main(
        tmp_path,
        out_dir,
        state=_main_state(),
        extra_args=["--use-operator-cost-basis"],
        monkeypatch=monkeypatch,
    )
    # Pure substitution of the LITERAL 145159 numbers, independent of synthetic prices.
    assert apply_operator_cost_basis_to_entry_prices(_REFERENCE, _COST) == pytest.approx(_COST)
    rows = _rows_by_symbol(ticket)
    for symbol, expected in _MAIN_COST.items():
        block = rows[symbol]["detail_reason"]["lifecycle_state"]
        assert block["entry_price"] == pytest.approx(expected)
        assert block["entry_price_approx"] is False
        assert block["entry_cost_basis_applied"] is True
        assert block["entry_cost_basis_source"] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
        assert block["entry_cost_basis_source_date"] == _ENTRY_DATE
        anchor = rows[symbol]["detail_reason"]["cost_basis_anchor"]
        assert anchor["entry_price"] == pytest.approx(expected)
        assert anchor["source"] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL

    # The state (not just the ticket) carries the substituted reference map.
    assert state["entry_prices"]["601919.SH"] == pytest.approx(_MAIN_COST["601919.SH"])
    assert state[ENTRY_COST_BASIS_FIELD] == pytest.approx(_MAIN_COST)
    assert state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL


# --------------------------------------------------------------------------- #
# 3. The anchor is what the stop gate consumes (601919 at 17.52)
# --------------------------------------------------------------------------- #
def _state_for(symbol, entry_price):
    return AssetLifecycleState(
        symbol=symbol,
        state=PositionState.HELD_ACTIVE,
        held_bars=40,
        entry_streak=3,
        entry_price=entry_price,
        peak_price=_PEAK[symbol],
        current_weight=0.10,
    )


def _step(state, price, hard_stop=0.08):
    cfg = PositionLifecycleConfig(hard_stop_loss_pct=hard_stop)
    return step_position_lifecycle(
        state=state,
        raw_target_weight=0.20,
        current_price=price,
        cfg=cfg,
        market="china",
        atr=None,
    )


def test_601919_flips_from_profit_to_minus_2_64pct_but_deployed_stop_holds():
    """DEPLOYED -8% stop: the JUDGMENT flips (+5.10% -> -2.64%); no order yet."""
    off_state = _state_for("601919.SH", _REFERENCE["601919.SH"])
    off_loss = 17.52 / _REFERENCE["601919.SH"] - 1.0
    assert off_loss == pytest.approx(0.051, abs=5e-4)

    on_state = _state_for("601919.SH", _REFERENCE["601919.SH"])
    annotate_lifecycle_state_with_cost_basis(
        on_state, _COST["601919.SH"], ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL, _ENTRY_DATE
    )
    on_loss = 17.52 / _COST["601919.SH"] - 1.0
    assert on_loss == pytest.approx(-0.0264, abs=1e-4)

    off_decision = _step(off_state, 17.52)
    on_decision = _step(on_state, 17.52)
    for decision in (off_decision, on_decision):
        assert decision.action != "SELL"  # -2.64% is above the deployed -8% stop
    assert on_state.entry_price == pytest.approx(_COST["601919.SH"])


def test_601919_stop_decision_field_flips_under_a_2_5pct_threshold():
    """DISCRIMINATING PROBE: at a 2.5% stop the same bar becomes a HARD_STOP.

    This is the field-level proof that the re-anchored `entry_price` really reaches
    the stop gate (not just the ticket's printed anchor): the reference arm is still
    +5.10% and holds, the cost arm is -2.64% <= -2.50% and exits.
    """
    off_state = _state_for("601919.SH", _REFERENCE["601919.SH"])
    off_decision = _step(off_state, 17.52, hard_stop=0.025)
    assert off_decision.action != "SELL"
    assert off_state.last_exit_type is None

    on_state = _state_for("601919.SH", _REFERENCE["601919.SH"])
    annotate_lifecycle_state_with_cost_basis(
        on_state, _COST["601919.SH"], ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL, _ENTRY_DATE
    )
    on_decision = _step(on_state, 17.52, hard_stop=0.025)
    assert on_decision.action == "SELL"
    assert on_state.last_exit_type == "HARD_STOP"
    assert on_decision.detail_reason["loss_pct"] == pytest.approx(-0.0264, abs=1e-4)
    assert "-2.6%" in on_decision.reason


# --------------------------------------------------------------------------- #
# 4. A winner is not turned into an exit; the peak is never fabricated
# --------------------------------------------------------------------------- #
def test_601728_winner_is_not_an_exit_and_peak_is_preserved():
    price = 6.85  # ~ +34% against the 5.113 cost, ~ -0.9% against the 6.91 reference
    state = _state_for("601728.SH", _REFERENCE["601728.SH"])
    original_peak = state.peak_price
    assert price / _COST["601728.SH"] - 1.0 == pytest.approx(0.34, abs=0.01)

    below = annotate_lifecycle_state_with_cost_basis(
        state, _COST["601728.SH"], ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL, _ENTRY_DATE
    )
    assert below is False
    assert state.peak_price == pytest.approx(original_peak)  # never lifted to the cost
    assert state.peak_below_cost is False

    decision = _step(state, price)
    assert decision.action != "SELL"
    assert state.last_exit_type is None


def test_peak_below_cost_is_recorded_without_lifting_the_peak():
    state = _state_for("601919.SH", _REFERENCE["601919.SH"])
    below = annotate_lifecycle_state_with_cost_basis(
        state, _COST["601919.SH"], ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL, _ENTRY_DATE
    )
    assert below is True
    assert state.peak_below_cost is True
    assert state.peak_price == pytest.approx(_PEAK["601919.SH"])  # 17.937 < 17.996


def test_reanchor_never_rewrites_history_counters():
    state = _state_for("601919.SH", _REFERENCE["601919.SH"])
    state.breakdown_streak = 2
    before = {
        "entry_streak": state.entry_streak,
        "held_bars": state.held_bars,
        "peak_price": state.peak_price,
        "breakdown_streak": state.breakdown_streak,
        "expansion_streak": state.expansion_streak,
    }
    annotate_lifecycle_state_with_cost_basis(
        state, _COST["601919.SH"], ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL, _ENTRY_DATE
    )
    assert state.entry_streak == before["entry_streak"]
    assert state.held_bars == before["held_bars"]
    assert state.peak_price == before["peak_price"]
    assert state.breakdown_streak == before["breakdown_streak"]
    assert state.expansion_streak == before["expansion_streak"]


# --------------------------------------------------------------------------- #
# 5. Cost missing for a HELD symbol -> the round refuses to ticket
# --------------------------------------------------------------------------- #
def test_missing_cost_for_a_held_symbol_aborts_the_round(tmp_path, monkeypatch):
    """(2026-12-08) The old "keep the reference price + approx flag" branch is GONE.

    `BASE_VERSION 3.0.0` makes the operator cost a mandatory model input, so a held
    symbol without one must stop the round instead of being anchored approximately.
    """
    partial = dict(_MAIN_COST)
    partial.pop("601919.SH")
    state_in = _account_state(_MAIN_REFERENCE, _MAIN_COST, _MAIN_PEAK, entry_cost_basis=partial)
    state_in["lifecycle_states"]["601919.SH"]["entry_price_approx"] = True
    entry_prices = dict(_MAIN_REFERENCE)
    entry_prices.pop("601919.SH")
    state_in["entry_prices"] = entry_prices

    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)
    out_dir = str(tmp_path / "missing")
    with pytest.raises(OperatorCostBasisRequiredError) as excinfo:
        _run_main(
            tmp_path,
            out_dir,
            state=state_in,
            extra_args=["--use-operator-cost-basis"],
            monkeypatch=monkeypatch,
        )
    message = str(excinfo.value)
    assert "601919.SH" in message
    # The funded symbols are not part of the complaint.
    assert "601728.SH" not in message
    assert "entry_cost_basis" in message
    assert not os.path.exists(os.path.join(out_dir, "live_trading_ticket.json"))


# --------------------------------------------------------------------------- #
# 6. State inheritance: an unchanged cost does not change on a deploy
# --------------------------------------------------------------------------- #
def test_three_day_inheritance_keeps_the_same_cost(tmp_path, monkeypatch):
    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)
    days = ["2024-05-08", "2024-05-09", "2024-05-10"]
    rendered = {}
    carried = _main_state(as_of_date=days[0])
    for index, day in enumerate(days):
        if index > 0:
            carried = dict(carried)
            carried["as_of_date"] = day
            carried["prior_state"] = rendered[days[index - 1]]
        _, ticket = _run_main(
            tmp_path,
            str(tmp_path / day),
            state=carried,
            as_of_date=day,
            extra_args=["--use-operator-cost-basis"],
            monkeypatch=monkeypatch,
        )
        rendered[day] = _read_json(os.path.join(str(tmp_path / day), "account_state.json"))
        assert rendered[day][ENTRY_COST_BASIS_FIELD] == pytest.approx(_MAIN_COST)
        expected_source = (
            ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
            if index == 0
            else ENTRY_COST_BASIS_SOURCE_PRIOR_STATE
        )
        assert rendered[day][ENTRY_COST_BASIS_SOURCE_FIELD] == expected_source
        assert rendered[day][ENTRY_COST_BASIS_SOURCE_DATE_FIELD] == _ENTRY_DATE
        assert rendered[day]["entry_prices"]["601919.SH"] == pytest.approx(
            _MAIN_COST["601919.SH"]
        )


def test_prior_state_is_used_when_the_top_level_key_is_absent():
    prior = _account_state()
    state = {"as_of_date": _AS_OF, "prior_state": prior}
    prices, source, source_date = resolve_operator_cost_basis(state)
    assert prices == pytest.approx(_COST)
    assert source == ENTRY_COST_BASIS_SOURCE_PRIOR_STATE
    assert source_date == _ENTRY_DATE


def test_sidecar_backfill_label_is_preserved():
    state = _account_state(entry_cost_basis_source=ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL)
    _, source, _ = resolve_operator_cost_basis(state)
    assert source == ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL


def test_identical_copied_label_is_relabelled_prior_state():
    """A seeded state copies yesterday's `operator_fill` label verbatim -- but a value
    nobody edited must be reported as INHERITED, not as a fresh fill."""
    prior = _account_state()
    today = _account_state(as_of_date=_AS_OF, prior_state=prior)
    _, source, source_date = resolve_operator_cost_basis(today)
    assert source == ENTRY_COST_BASIS_SOURCE_PRIOR_STATE
    assert source_date == _ENTRY_DATE


# --------------------------------------------------------------------------- #
# 7. A full exit drops the cost; a re-open does not inherit it
# --------------------------------------------------------------------------- #
def test_full_exit_drops_the_symbol_cost_from_state(tmp_path, monkeypatch):
    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)
    out_dir = str(tmp_path / "exit")
    survivors = [s for s in _MAIN_REFERENCE if s != "601919.SH"]
    state, _ = _run_main(
        tmp_path,
        out_dir,
        state=_main_state(),
        symbols=survivors,
        holdings={s: 100 for s in survivors},
        extra_args=["--use-operator-cost-basis"],
        monkeypatch=monkeypatch,
    )
    assert "601919.SH" not in state[ENTRY_COST_BASIS_FIELD]
    assert set(state[ENTRY_COST_BASIS_FIELD]) == set(survivors)
    assert state[ENTRY_COST_BASIS_FIELD]["601728.SH"] == pytest.approx(
        _MAIN_COST["601728.SH"]
    )


def test_reentry_after_full_exit_gets_no_old_cost_and_is_approximate():
    """The pruned state has no basis for the departed symbol; a re-entry falls back to
    the current price and records `entry_price_approx=True` -- never the old 17.996."""
    pruned = prune_operator_cost_basis(_COST, ["601728.SH", "300394.SZ"])
    assert "601919.SH" not in pruned

    state_after = {"as_of_date": _AS_OF, ENTRY_COST_BASIS_FIELD: pruned}
    prices, source, _ = resolve_operator_cost_basis(state_after)
    assert "601919.SH" not in prices
    assert source == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL  # a map still exists

    # A same-day re-open: the entry map has no cost for it, so the cold start must
    # approximate from the current price and must NOT resurrect 17.996.
    merged = apply_operator_cost_basis_to_entry_prices({}, prices)
    assert "601919.SH" not in merged
    reentry = cold_start_lifecycle_state(
        "601919.SH",
        is_held=True,
        held_bars=1,
        bars_since_exit=0,
        reentry_cooldown_bars=2,
        entry_price=float(merged.get("601919.SH", 0.0) or 0.0),
        price=17.52,
        current_weight=0.1,
    )
    assert reentry.entry_price == pytest.approx(17.52)
    assert reentry.entry_price_approx is True
    assert reentry.entry_price != pytest.approx(_COST["601919.SH"])


def test_prune_keeps_everything_when_the_book_is_unknown():
    assert prune_operator_cost_basis(_COST, None) == pytest.approx(_COST)


def test_resolver_never_falls_back_to_reference_prices():
    state = {"as_of_date": _AS_OF, "entry_prices": dict(_REFERENCE)}
    assert resolve_operator_cost_basis(state) == ({}, None, None)


# --------------------------------------------------------------------------- #
# 8. High #3 + Med #5 + High #4-CLI regressions
# --------------------------------------------------------------------------- #
def test_underwater_cold_start_never_lifts_peak_to_cost_and_keeps_anchor_on_hard_stop(
    tmp_path, monkeypatch
):
    """High #3 + Med #5:
    1) Underwater cold-start (`cost > close`, within -8% so held) sets `entry_price == cost`,
       `peak_price == close` (never lifted to `cost`), `peak_below_cost is True`, and does NOT
       trigger a spurious ATR trailing stop.
    2) Deeper underwater cold-start (`cost = 120.0 > close`, > -8% loss) fires `HARD_STOP`
       and STILL populates `detail_reason["cost_basis_anchor"]` (`peak_below_cost=True`,
       `would_hard_stop=True`) on the exit ticket row even though `_apply_kernel_state`
       cleared `state.entry_cost_basis_applied` on the closed `COOLDOWN` state.
    """
    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)
    sym = "601919.SH"

    # First run a cold-start probe to read the exact synthetic close on `_AS_OF`.
    # (2026-12-08, `BASE_VERSION 3.0.0`) the probe now HAS to carry a cost basis: a held
    # symbol without one refuses to ticket. `1.0` is far below every synthetic close, so
    # the probe position is deeply in profit and no stop can fire -- the probe only reads
    # the ticket's `price` column.
    probe_state = {
        "as_of_date": _ENTRY_DATE,
        "current_nav": 100000.0,
        "entry_prices": {},
        "entry_cost_basis": {sym: 1.0},
        "entry_cost_basis_source": ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        "entry_cost_basis_source_date": _ENTRY_DATE,
        "lifecycle_states": {},
        "holding_bars": {sym: 5},
    }
    _, probe_ticket = _run_main(
        tmp_path,
        str(tmp_path / "probe"),
        state=probe_state,
        symbols=[sym, "BIL"],
        holdings={sym: 100},
        monkeypatch=monkeypatch,
    )
    close_px = float(_rows_by_symbol(probe_ticket)[sym]["price"])
    assert close_px > 0.0

    # Case A: Mild underwater cost (+5% above close -> ~ -4.76% loss, inside -8% hard stop).
    # Cold-start with NO entry_prices and NO lifecycle_states must keep peak_price == close_px.
    mild_cost = round(close_px * 1.05, 4)
    cold_mild_in = {
        "as_of_date": _ENTRY_DATE,
        "current_nav": 100000.0,
        "entry_prices": {},
        "entry_cost_basis": {sym: mild_cost},
        "entry_cost_basis_source": ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        "entry_cost_basis_source_date": _ENTRY_DATE,
        "lifecycle_states": {},
        "holding_bars": {sym: 5},
    }
    _, mild_ticket = _run_main(
        tmp_path,
        str(tmp_path / "cold_mild"),
        state=cold_mild_in,
        symbols=[sym, "BIL"],
        holdings={sym: 100},
        extra_args=["--use-operator-cost-basis"],
        monkeypatch=monkeypatch,
    )
    mild_row = _rows_by_symbol(mild_ticket)[sym]
    assert mild_row["action"] != "SELL", f"spurious trailing stop fired: {mild_row['reason']}"
    mild_ls = mild_row["detail_reason"]["lifecycle_state"]
    assert mild_ls["entry_price"] == pytest.approx(mild_cost)
    assert mild_ls["peak_price"] == pytest.approx(close_px)
    assert mild_ls["peak_below_cost"] is True
    assert mild_row["detail_reason"]["cost_basis_anchor"]["peak_below_cost"] is True

    # Case B: Deep underwater cost (+20% above close, e.g. 120 vs 100 -> -16.67% <= -8% HARD_STOP).
    deep_cost = round(close_px * 1.20, 4)
    cold_deep_in = {
        "as_of_date": _ENTRY_DATE,
        "current_nav": 100000.0,
        "entry_prices": {},
        "entry_cost_basis": {sym: deep_cost},
        "entry_cost_basis_source": ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        "entry_cost_basis_source_date": _ENTRY_DATE,
        "lifecycle_states": {},
        "holding_bars": {sym: 5},
    }
    _, deep_ticket = _run_main(
        tmp_path,
        str(tmp_path / "cold_deep"),
        state=cold_deep_in,
        symbols=[sym, "BIL"],
        holdings={sym: 100},
        extra_args=["--use-operator-cost-basis"],
        monkeypatch=monkeypatch,
    )
    deep_row = _rows_by_symbol(deep_ticket)[sym]
    assert deep_row["action"] == "SELL"
    anchor = deep_row["detail_reason"].get("cost_basis_anchor")
    assert anchor is not None, "cost_basis_anchor must remain populated on the bar HARD_STOP fires"
    assert anchor["entry_price"] == pytest.approx(deep_cost)
    assert anchor["peak_below_cost"] is True
    assert anchor["would_hard_stop"] is True
    # Meanwhile the closed COOLDOWN lifecycle_state had its stale cost-basis flags cleared:
    deep_ls = deep_row["detail_reason"]["lifecycle_state"]
    assert "entry_cost_basis_applied" not in deep_ls


def test_hydrated_zero_entry_zero_peak_underwater_cost_sets_peak_to_close_and_skips_non_held(
    tmp_path, monkeypatch
):
    """High #3 + Med #5:
    - Hydrated `HELD_ACTIVE` state with `entry_price=0.0, peak_price=0.0` + underwater cost
      sets `peak_price == close` (not `0.0` and not lifted to `cost`), `peak_below_cost=True`.
    - Non-held (`FLAT` / `COOLDOWN`) symbols present in `operator_cost_basis` do NOT get
      re-anchored (`entry_price == 0.0`, no `entry_cost_basis_applied`, no `cost_basis_anchor`).
    """
    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)
    held_sym = "601919.SH"
    flat_sym = "601728.SH"
    cool_sym = "600900.SH"

    probe_state = {
        "as_of_date": _ENTRY_DATE,
        "current_nav": 100000.0,
        # (2026-12-08, `BASE_VERSION 3.0.0`) a held symbol must carry a cost or the round
        # refuses to ticket; `1.0` is far below every synthetic close, so the probe
        # position is deeply in profit and no stop can fire.
        "entry_cost_basis": {held_sym: 1.0},
        "entry_cost_basis_source": ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        "entry_cost_basis_source_date": _ENTRY_DATE,
    }
    _, probe_ticket = _run_main(
        tmp_path,
        str(tmp_path / "probe_hyd"),
        state=probe_state,
        symbols=[held_sym, flat_sym, cool_sym, "BIL"],
        holdings={held_sym: 100},
        monkeypatch=monkeypatch,
    )
    close_held = float(_rows_by_symbol(probe_ticket)[held_sym]["price"])
    underwater_cost = round(close_held * 1.05, 4)

    hyd_state_in = {
        "as_of_date": _ENTRY_DATE,
        "current_nav": 100000.0,
        "entry_prices": {},
        "entry_cost_basis": {
            held_sym: underwater_cost,
            flat_sym: 50.0,
            cool_sym: 60.0,
        },
        "entry_cost_basis_source": ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        "entry_cost_basis_source_date": _ENTRY_DATE,
        "lifecycle_states": {
            held_sym: {
                "symbol": held_sym,
                "state": "HELD_ACTIVE",
                "held_bars": 10,
                "entry_price": 0.0,
                "peak_price": 0.0,
                "current_weight": 0.1,
                "broker_weight": 0.1,
            },
            flat_sym: {
                "symbol": flat_sym,
                "state": "FLAT",
                "held_bars": 0,
                "entry_price": 0.0,
                "peak_price": 0.0,
                "current_weight": 0.0,
                "broker_weight": 0.0,
            },
            cool_sym: {
                "symbol": cool_sym,
                "state": "COOLDOWN",
                "held_bars": 0,
                "cooldown_remaining": 3,
                "entry_price": 0.0,
                "peak_price": 0.0,
                "current_weight": 0.0,
                "broker_weight": 0.0,
            },
        },
        "holding_bars": {held_sym: 10},
    }
    out_state, ticket = _run_main(
        tmp_path,
        str(tmp_path / "hyd_run"),
        state=hyd_state_in,
        symbols=[held_sym, flat_sym, cool_sym, "BIL"],
        holdings={held_sym: 100},
        extra_args=["--use-operator-cost-basis"],
        monkeypatch=monkeypatch,
    )
    rows = _rows_by_symbol(ticket)
    held_ls = rows[held_sym]["detail_reason"]["lifecycle_state"]
    assert held_ls["entry_price"] == pytest.approx(underwater_cost)
    assert held_ls["peak_price"] == pytest.approx(close_held)
    assert held_ls["peak_below_cost"] is True
    assert rows[held_sym]["detail_reason"]["cost_basis_anchor"]["peak_below_cost"] is True

    for non_held in (flat_sym, cool_sym):
        persisted_ls = out_state["lifecycle_states"][non_held]
        if persisted_ls["state"] in ("FLAT", "COOLDOWN", "PENDING_ENTRY"):
            assert persisted_ls["entry_price"] == pytest.approx(0.0)
            assert "entry_cost_basis_applied" not in persisted_ls
        if non_held in rows:
            assert "cost_basis_anchor" not in rows[non_held]["detail_reason"]


def test_off_run_prunes_liquidated_symbols_and_empty_dict_does_not_resurrect_prior_state(
    tmp_path, monkeypatch
):
    """High #4 (CLI part):
    1) Default-OFF run (`--use-operator-cost-basis` omitted) that drops 1 symbol from
       the delivered book prunes ONLY that symbol from `account_state["entry_cost_basis"]`
       and preserves held symbols + source metadata.
    2) Default-OFF run with an all-flat delivered book (`post_holdings == {}`) writes
       `entry_cost_basis == {}`, clears `entry_cost_basis_source*`, and
       `resolve_operator_cost_basis` on that state (even with `prior_state` present)
       returns `({}, None, None)` instead of resurrecting `prior_state`.
    """
    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)

    # 1. Partial drop on OFF run: 601919.SH absent from holdings/universe -> pruned.
    survivors = [s for s in _MAIN_REFERENCE if s != "601919.SH"]
    partial_state, _ = _run_main(
        tmp_path,
        str(tmp_path / "off_partial"),
        state=_main_state(),
        symbols=survivors,
        holdings={s: 100 for s in survivors},
        monkeypatch=monkeypatch,
    )
    assert "601919.SH" not in partial_state[ENTRY_COST_BASIS_FIELD]
    assert set(partial_state[ENTRY_COST_BASIS_FIELD]) == set(survivors)
    assert partial_state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
    assert partial_state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] == _ENTRY_DATE

    # 2. Full flat book (`post_holdings == {}` via Tier-3 circuit halt / empty holdings):
    prior_snapshot = _main_state()
    flat_in = _main_state(
        prior_state=prior_snapshot,
        lifecycle_states={},
        holding_bars={},
    )
    # Run with cash-only universe `["BIL"]` (`--market china`) and `{}` holdings so `post_holdings == {}`.
    flat_state, _ = _run_main(
        tmp_path,
        str(tmp_path / "off_all_flat"),
        state=flat_in,
        symbols=["BIL"],
        holdings={},
        extra_args=["--market", "china"],
        monkeypatch=monkeypatch,
    )
    assert flat_state[ENTRY_COST_BASIS_FIELD] == {}
    assert ENTRY_COST_BASIS_SOURCE_FIELD not in flat_state
    assert ENTRY_COST_BASIS_SOURCE_DATE_FIELD not in flat_state

    # Even with `prior_state` still carrying `_MAIN_COST`, explicit `{}` must NOT fall back!
    assert resolve_operator_cost_basis(flat_state) == ({}, None, None)
