"""(2026-12-08, `BASE_VERSION 3.0.0`) Operator cost basis -> MODEL layer wiring.

WHY THIS FILE EXISTS
--------------------
`pipeline/research/blend/blend_base.py` stopped deriving a stop anchor from the bar's
close: a HELD symbol must arrive with a positive weighted fill cost in
`params["entry_cost_basis"]`, else `generate_weights` raises
`ValueError: no operator cost basis for held symbol ...`. The engine side landed
alone; `scripts/run_live_strategy.py` still treated the operator cost as an optional
lifecycle re-anchor and printed an `[INFO]` line when the numbers were missing.

WHAT IS PINNED HERE (the three live-side obligations of that change)
-------------------------------------------------------------------
1. INJECTION SCOPED TO THE BOOK -- `generate_weights` receives
   `params["risk_book_source"]="caller_book"` and `params["live_book"]` holding EXACTLY
   the actually-held, non-cash symbols with their `cost`/`peak`. A recorded cost for a
   symbol that is not held is NOT injected (the whole map / the whole universe is never
   handed over), and cash-proxy legs are never part of the population. `held_symbols`
   and `entry_cost_basis` are no longer written (BASE_VERSION 3.3.0).
2. FAIL CLOSED -- a held symbol with no positive finite cost aborts the round with
   :class:`OperatorCostBasisRequiredError` naming the symbol (and its book line), BEFORE
   any ticket artifact exists. There is no reference-price fallback branch left.
3. EMPTY BOOK -- no position means no anchor demand: no error, `live_book == {}` and
   `risk_book_source` is still written.
4. The env kill-switch `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` no longer restores
   the reference-price behaviour: it refuses to issue a ticket.

100% offline (AGENTS Rule 1): synthetic provider on a pinned past session, everything
written under `tmp_path` (same harness shape as `test_operator_cost_basis.py`).
"""

import json
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest

from scripts.run_live_strategy import (
    ENTRY_COST_BASIS_FIELD,
    ENTRY_COST_BASIS_SOURCE_FIELD,
    ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
    OperatorCostBasisRequiredError,
    assert_operator_cost_basis_covers_held_book,
    held_symbols_for_cost_basis,
    operator_cost_basis_enabled,
)

#: The synthetic provider prices CN equities in the 80-110 range; costs are therefore kept
#: far below the market (half the 145159-shaped numbers) so no hard stop fires and the book
#: stays held -- this file is about the `params` hand-off, not about stop verdicts.
_SYMBOLS = ["601919.SH", "601728.SH", "300394.SZ", "600900.SH", "601398.SH"]
_REFERENCE = {
    "601919.SH": 8.335,
    "601728.SH": 3.455,
    "300394.SZ": 80.26,
    "600900.SH": 15.19,
    "601398.SH": 3.10,
}
_COST = {
    "601919.SH": 8.998,
    "601728.SH": 2.5565,
    "300394.SZ": 74.1235,
    "600900.SH": 13.9125,
    "601398.SH": 3.025,
}
_PEAK = {
    "601919.SH": 8.9685,
    "601728.SH": 3.525,
    "300394.SZ": 85.60,
    "600900.SH": 15.75,
    "601398.SH": 3.20,
}
_STRAT = "equal_weight"
_AS_OF = "2024-05-10"
_ENTRY_DATE = "2024-05-09"
_KILL_SWITCH = "LIVETRADING_DISABLE_OPERATOR_COST_BASIS"


# --------------------------------------------------------------------------- #
# Fixtures / harness
# --------------------------------------------------------------------------- #
def _lifecycle_states():
    return {
        symbol: {
            "symbol": symbol,
            "state": "HELD_ACTIVE",
            "held_bars": 40,
            "entry_streak": 3,
            "exit_streak": 0,
            "cooldown_remaining": 0,
            "entry_price": _REFERENCE[symbol],
            "peak_price": _PEAK[symbol],
            "current_weight": 0.1,
            "broker_weight": 0.1,
            "last_exit_type": None,
            "expansion_streak": 0,
            "breakdown_streak": 2,
            "last_exit_price": 0.0,
            "cold_start": False,
            "entry_price_approx": False,
        }
        for symbol in _SYMBOLS
    }


def _account_state(cost=None, **overrides):
    state = {
        "as_of_date": _ENTRY_DATE,
        "current_nav": 100000.0,
        "entry_prices": dict(_REFERENCE),
        "lifecycle_states": _lifecycle_states(),
        "holding_bars": {symbol: 40 for symbol in _SYMBOLS},
        "entry_signal_streak": {symbol: 3 for symbol in _SYMBOLS},
        "zero_target_streak": {},
        "last_exit_date": {},
    }
    if cost is not None:
        state[ENTRY_COST_BASIS_FIELD] = dict(cost)
        state[ENTRY_COST_BASIS_SOURCE_FIELD] = ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
        state["entry_cost_basis_source_date"] = _ENTRY_DATE
    state.update(overrides)
    return state


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def _capture_generate_weights(monkeypatch):
    """Record every `params` dict handed to the strategy's `generate_weights`."""
    import scripts.run_live_strategy as rls

    captured = []
    real_get_template = rls.get_template

    def _get_template(**kwargs):
        template = real_get_template(**kwargs)
        original = template.generate_weights

        def _generate_weights(universe, params=None):
            captured.append(dict(params or {}))
            return original(universe, params)

        template.generate_weights = _generate_weights
        return template

    monkeypatch.setattr(rls, "get_template", _get_template)
    return captured


def _run_main(
    tmp_path,
    output_dir,
    *,
    state,
    holdings,
    symbols=None,
    extra_args=(),
):
    """One REAL `run_live_strategy.main(argv)`; the exception (if any) propagates."""
    from scripts.run_live_strategy import main

    symbols = list(symbols or _SYMBOLS)
    universe_file = os.path.join(str(tmp_path), "univ.txt")
    with open(universe_file, "w", encoding="utf-8") as f:
        f.write("\n".join(symbols) + "\n")
    holdings_file = os.path.join(str(tmp_path), "holdings.json")
    _write_json(holdings_file, holdings)
    state_file = os.path.join(output_dir, "account_state.json")
    os.makedirs(output_dir, exist_ok=True)
    _write_json(state_file, state)
    # (2026-12-08) The peak-window start is resolved from the run archive and the run
    # refuses to ticket without it. Declare the book FLAT on an old session
    # (`account_state.json` only -- a `post_holdings.json` would also move
    # `holding_bars`): the batch visibly starts at `as_of`. The resolver's own contract,
    # including both fail-closed cases, is pinned in
    # `test_live_peak_window_batch_start.py`.
    _absolute_out = os.path.abspath(output_dir)
    _base = os.path.basename(_absolute_out)
    _is_date_dir = len(_base) == 10 and _base[4] == "-" and _base[7] == "-"
    _seed_dir = os.path.join(
        os.path.dirname(_absolute_out) if _is_date_dir else _absolute_out, "2000-01-03"
    )
    os.makedirs(_seed_dir, exist_ok=True)
    with open(os.path.join(_seed_dir, "account_state.json"), "w", encoding="utf-8") as f:
        json.dump({"as_of_date": "2000-01-03", "holdings": {}}, f)

    argv = [
        "--strategy", _STRAT,
        "--universe-file", universe_file,
        "--current-holdings-file", holdings_file,
        "--account-state-file", state_file,
        "--output-dir", output_dir,
        "--as-of-date", _AS_OF,
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
    ]
    argv.extend(extra_args)
    main(argv)
    return output_dir


# --------------------------------------------------------------------------- #
# 0. The population helper: only positive, non-cash, genuinely held legs
# --------------------------------------------------------------------------- #
def test_held_population_excludes_cash_legs_and_zero_positions():
    raw = {
        "601919.SH": 100,
        "601728.SH": "200",
        "300394.SZ": 0,
        "BIL": 500,
        "511880.SH": 1000,
        "GC001": 1000,
        "CASH": 12.0,
        "600900.SH": None,
    }
    held = held_symbols_for_cost_basis(raw, "BIL")
    assert held == {"601919.SH": 100.0, "601728.SH": 200.0}
    # An empty / missing book is a valid state, not an error.
    assert held_symbols_for_cost_basis(None, "BIL") == {}
    assert held_symbols_for_cost_basis({}, "BIL") == {}


def test_gate_is_silent_when_every_held_symbol_has_a_cost():
    assert_operator_cost_basis_covers_held_book(
        {"601919.SH": 100}, {"601919.SH": 8.998}, portfolio_value=100000.0
    )
    # Nothing held => nothing demanded.
    assert_operator_cost_basis_covers_held_book({}, {}, portfolio_value=100000.0)


def test_gate_names_every_missing_symbol_and_the_remedy():
    with pytest.raises(OperatorCostBasisRequiredError) as excinfo:
        assert_operator_cost_basis_covers_held_book(
            {"601919.SH": 100, "601728.SH": 0.12},
            {"601398.SH": 3.025},
            last_prices={"601919.SH": 16.67},
            portfolio_value=100000.0,
        )
    message = str(excinfo.value)
    assert "601919.SH" in message and "601728.SH" in message
    # The non-held symbol that DOES have a cost is not part of the complaint.
    assert "601398.SH" not in message
    assert "100 股" in message
    # Remedy path, spelled out for the operator.
    assert "entry_cost_basis" in message


# --------------------------------------------------------------------------- #
# 1. INJECTION: exactly the held symbols, never the whole map
# --------------------------------------------------------------------------- #
def test_generate_weights_receives_only_the_held_symbols_cost(tmp_path, monkeypatch):
    monkeypatch.delenv(_KILL_SWITCH, raising=False)
    captured = _capture_generate_weights(monkeypatch)
    held = ["601919.SH", "601728.SH"]
    # The state records FIVE costs; only the two held symbols may be injected.
    cost = dict(_COST)
    _run_main(
        tmp_path,
        str(tmp_path / "on"),
        state=_account_state(cost=cost),
        holdings={symbol: 100 for symbol in held},
    )
    assert len(captured) == 1, captured
    assert captured[0].get("risk_book_source") == "caller_book"
    injected = captured[0].get("live_book")
    assert set(injected) == set(held), (
        "the live book must be restricted to the held book; got " f"{sorted(injected)}"
    )
    for symbol in held:
        assert injected[symbol]["cost"] == pytest.approx(cost[symbol])
        assert isinstance(injected[symbol]["peak"], float)
        assert injected[symbol]["peak"] > 0


# --------------------------------------------------------------------------- #
# 2. FAIL CLOSED: a held symbol without a cost aborts the round
# --------------------------------------------------------------------------- #
def test_held_symbol_without_cost_aborts_before_any_ticket(tmp_path, monkeypatch):
    monkeypatch.delenv(_KILL_SWITCH, raising=False)
    captured = _capture_generate_weights(monkeypatch)
    partial_cost = {symbol: _COST[symbol] for symbol in ("601919.SH", "601728.SH")}
    out_dir = str(tmp_path / "missing")
    with pytest.raises(OperatorCostBasisRequiredError) as excinfo:
        _run_main(
            tmp_path,
            out_dir,
            state=_account_state(cost=partial_cost),
            holdings={symbol: 100 for symbol in _SYMBOLS},
        )
    message = str(excinfo.value)
    for symbol in ("300394.SZ", "600900.SH", "601398.SH"):
        assert symbol in message, f"{symbol} must be named as missing: {message}"
    named_missing = {
        line.strip().lstrip("- ").split(":")[0].strip()
        for line in message.splitlines()
        if line.strip().startswith("- ")
    }
    assert named_missing == {"300394.SZ", "600900.SH", "601398.SH"}, (
        "a funded held symbol must not be reported as missing: " f"{sorted(named_missing)}"
    )
    assert "补救路径" in message and "entry_cost_basis" in message
    # Fail closed BEFORE the model runs: no ticket, no weights.
    assert captured == []
    assert not os.path.exists(os.path.join(out_dir, "live_trading_ticket.json"))


def test_kill_switch_refuses_to_ticket_instead_of_falling_back(tmp_path, monkeypatch):
    """`LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` == "no ticket", never "reference price"."""
    monkeypatch.setenv(_KILL_SWITCH, "1")
    assert operator_cost_basis_enabled(True) is False
    captured = _capture_generate_weights(monkeypatch)
    out_dir = str(tmp_path / "killed")
    with pytest.raises(OperatorCostBasisRequiredError) as excinfo:
        _run_main(
            tmp_path,
            out_dir,
            state=_account_state(cost=dict(_COST)),
            holdings={symbol: 100 for symbol in _SYMBOLS},
        )
    assert _KILL_SWITCH in str(excinfo.value)
    assert captured == []
    assert not os.path.exists(os.path.join(out_dir, "live_trading_ticket.json"))


# --------------------------------------------------------------------------- #
# 3. EMPTY BOOK: no error, and no key at all
# --------------------------------------------------------------------------- #
def test_empty_book_injects_no_key_and_raises_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv(_KILL_SWITCH, raising=False)
    captured = _capture_generate_weights(monkeypatch)
    # A recorded cost map exists in the state, but nothing is held: it must not be injected.
    _run_main(
        tmp_path,
        str(tmp_path / "flat"),
        state=_account_state(cost=dict(_COST)),
        holdings={},
    )
    assert len(captured) == 1, captured
    assert "entry_cost_basis" not in captured[0], (
        "an empty book must not carry a cost map into the engine; got "
        f"{captured[0].get('entry_cost_basis')!r}"
    )
    assert "held_symbols" not in captured[0], (
        "the live path no longer declares `held_symbols`; got "
        f"{captured[0].get('held_symbols')!r}"
    )
    assert captured[0].get("risk_book_source") == "caller_book"
    assert captured[0].get("live_book") == {}, (
        "an empty book must inject an empty live_book, not omit the key; got "
        f"{captured[0].get('live_book')!r}"
    )
