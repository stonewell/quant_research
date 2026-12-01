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
strategy, and it is **DEFAULT OFF**: flipping the default needs its own Rule 9
ablation. Kill-switch: `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` beats the flag.

WHAT IS PINNED HERE
-------------------
1. OFF is inert: no new key appears anywhere, the anchor stays the reference price,
   and `--use-operator-cost-basis` under the env kill-switch produces a ticket that
   is byte-identical to the plain default run.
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
6. The env kill-switch overrides the CLI flag.
7. A symbol with no recorded cost keeps its reference price and its
   `entry_price_approx` flag.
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
# 1. DEFAULT OFF: inert, and the kill-switch run is byte-identical
# --------------------------------------------------------------------------- #
def test_default_off_keeps_reference_anchor_and_adds_no_key(tmp_path, monkeypatch):
    off_dir = str(tmp_path / "off")
    state, ticket = _run_main(tmp_path, off_dir, state=_main_state(), monkeypatch=monkeypatch)

    raw = json.dumps(ticket, ensure_ascii=False)
    for forbidden in ("entry_cost_basis_applied", "cost_basis_anchor", "peak_below_cost"):
        assert forbidden not in raw, f"OFF ticket must not grow `{forbidden}`"

    rows = _rows_by_symbol(ticket)
    assert rows["601919.SH"]["detail_reason"]["lifecycle_state"]["entry_price"] == pytest.approx(
        _MAIN_REFERENCE["601919.SH"]
    )
    assert rows["601919.SH"]["detail_reason"]["lifecycle_state"]["entry_price_approx"] is False
    # The persistent operator map is untouched by an OFF round.
    assert state[ENTRY_COST_BASIS_FIELD] == pytest.approx(_MAIN_COST)
    assert state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL


def test_env_kill_switch_makes_the_on_flag_byte_identical_to_off(tmp_path, monkeypatch):
    """`--use-operator-cost-basis` + kill-switch == plain default, byte for byte."""
    off_dir = str(tmp_path / "off")
    _, off_ticket = _run_main(
        tmp_path, off_dir, state=_main_state(), monkeypatch=monkeypatch
    )

    monkeypatch.setenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", "1")
    killed_dir = str(tmp_path / "killed")
    _, killed_ticket = _run_main(
        tmp_path,
        killed_dir,
        state=_main_state(),
        extra_args=["--use-operator-cost-basis"],
        monkeypatch=monkeypatch,
    )
    assert json.dumps(killed_ticket, ensure_ascii=False, sort_keys=True) == json.dumps(
        off_ticket, ensure_ascii=False, sort_keys=True
    )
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
# 5. Cost missing -> reference fallback, approximation flag untouched
# --------------------------------------------------------------------------- #
def test_missing_cost_keeps_reference_and_approx_flag(tmp_path, monkeypatch):
    partial = dict(_MAIN_COST)
    partial.pop("601919.SH")
    state_in = _account_state(_MAIN_REFERENCE, _MAIN_COST, _MAIN_PEAK, entry_cost_basis=partial)
    # 601919's cold-start approximation must survive the round.
    # A symbol with a recorded approximation must keep it (no cost -> no re-anchor).
    state_in["lifecycle_states"]["601919.SH"]["entry_price_approx"] = True
    entry_prices = dict(_MAIN_REFERENCE)
    entry_prices.pop("601919.SH")

    monkeypatch.delenv("LIVETRADING_DISABLE_OPERATOR_COST_BASIS", raising=False)
    out_dir = str(tmp_path / "missing")
    state, ticket = _run_main(
        tmp_path,
        out_dir,
        state=state_in,
        extra_args=["--use-operator-cost-basis"],
        monkeypatch=monkeypatch,
    )
    rows = _rows_by_symbol(ticket)
    block = rows["601919.SH"]["detail_reason"]["lifecycle_state"]
    assert block["entry_price_approx"] is True
    assert "entry_cost_basis_applied" not in block
    assert block["entry_price"] == pytest.approx(_MAIN_REFERENCE["601919.SH"])
    assert state["entry_prices"]["601919.SH"] == pytest.approx(_MAIN_REFERENCE["601919.SH"])
    # A symbol with a cost is still re-anchored.
    assert rows["601728.SH"]["detail_reason"]["lifecycle_state"]["entry_price"] == pytest.approx(
        _MAIN_COST["601728.SH"]
    )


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
