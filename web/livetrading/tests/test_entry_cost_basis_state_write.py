"""WRITE side of the operator's weighted cost basis (加权成交价) -- `account_state.json`.

The READ side is pinned by `test_entry_cost_basis_inheritance.py`: one entry point,
``StorageManager.resolve_entry_cost_basis(date, strategy, universe)``, whose precedence is
this session's sidecar -> INHERITED from the previous round's ``account_state.entry_cost_basis``
(UNBOUNDED in time) -> bounded ``sidecar_backfill``.

WHAT THIS FILE PINS (the write side, previously unwired)
-------------------------------------------------------
Before this change Stage 2 persisted only the SIDECAR's ``entry_prices`` as
``account_state.entry_cost_basis`` and stamped ``entry_cost_basis_source="operator_fill"``
unconditionally.  Two consequences, both closed here:

* a round with no sidecar of its own LOST the basis (the cross-round chain broke, and the
  next round had nothing left to inherit);
* the source label could not tell "typed this round" from "inherited" or "backfilled".

Both write sites now delegate to the SAME reader (``_resolve_round_entry_cost_basis`` ->
``storage.resolve_entry_cost_basis``) -- before the child (so its account_state read already
carries the provenance) and after it (the child rewrites the file):

* ``entry_cost_basis``             -- merged, scope-filtered map (inherited/backfilled values
                                     restricted to "held now AND held before");
* ``entry_cost_basis_source``      -- ``operator_fill`` / ``prior_state`` / ``sidecar_backfill``;
* ``entry_cost_basis_source_date`` -- ONLY for a basis that did NOT originate in this round;
* ``entry_prices``                 -- the engine's rolling reference: NEVER written by this block;
* ``lifecycle_states[sym].entry_price_approx`` -- True for a held symbol with no operator cost
                                     (the existing disclosed-approximation flag; no new field);
* ``summary.json`` ``entry_price_approx`` / ``entry_price_reference`` -- the same disclosure.

DISCRIMINATING PROBES (Rule 10), recorded rather than asserted as behaviour
--------------------------------------------------------------------------
``account_state.json["entry_cost_basis_source"]`` on ROUND 2 (no sidecar):

* BEFORE this change: ``"operator_fill"`` when a basis was written at all, and the basis was
  MISSING/EMPTY because the seed copy was never re-applied after the child -- so round 2 held
  no cost for any of its five held symbols;
* AFTER: ``"prior_state"`` with ``entry_cost_basis`` byte-equal to round 1's map (all five
  symbols), plus ``entry_cost_basis_source_date == round-1 date``.

The probe is the defect itself (the persisted label + the persisted map), not a proxy: a
divergent label is exactly what made an unchanged cost look like a fresh operator input.

100% OFFLINE: hermetic `StorageManager` under a temp root, `subprocess.run` and `_resolve_nav`
monkeypatched.  No network, no real market data.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_WEB_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_WEB_DIR))
for _p in (_WEB_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution_service  # noqa: E402
import storage  # noqa: E402
from storage import (  # noqa: E402
    ENTRY_COST_BASIS_FIELD,
    ENTRY_COST_BASIS_SOURCE_DATE_FIELD,
    ENTRY_COST_BASIS_SOURCE_FIELD,
    ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
    ENTRY_COST_BASIS_SOURCE_PRIOR_STATE,
    ENTRY_PRICE_APPROX_FIELD,
    ENTRY_PRICE_REFERENCE_FIELD,
    ENTRY_PRICES_FIELD,
)

_STRATEGY = "chan_four_state_blend"
_UNIVERSE = "custom_astock_entry_basis"

#: Tue / Wed / Thu / next Mon -- all sessions of the China calendar, so the deploy path's
#: explicit-as-of gate never fires for a reason unrelated to this file.
_DAY_ONE = "2026-11-24"
_DAY_TWO = "2026-11-25"
_DAY_THREE = "2026-11-26"
_LONE_DAY = "2026-11-30"

_SYMBOLS = ["300394.SZ", "600660.SH", "600900.SH", "601728.SH", "601919.SH"]
_COSTS = {
    "300394.SZ": 148.247,
    "600660.SH": 53.834,
    "600900.SH": 27.825,
    "601728.SH": 5.113,
    "601919.SH": 17.996,
}
_SHARES = {
    "300394.SZ": 200,
    "600660.SH": 600,
    "600900.SH": 400,
    "601728.SH": 400,
    "601919.SH": 2200,
}
#: Engine reference prices, deliberately NOT the costs: any leak of a cost into
#: `entry_prices` (or the reverse) is then visible as an exact-value mismatch.
_REFERENCE = {
    "300394.SZ": 151.0,
    "600660.SH": 55.5,
    "600900.SH": 30.38,
    "601728.SH": 5.2,
    "601919.SH": 17.52,
}


class _MockProc:
    def __init__(self, returncode=0, stdout="mocked", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def workspace():
    temp_dir = tempfile.mkdtemp()
    svc_storage = storage.StorageManager(
        repo_root=_REPO_ROOT,
        data_dir=os.path.join(temp_dir, "data"),
        archive_dir=os.path.join(temp_dir, "runs"),
        cache_dir=os.path.join(temp_dir, "cache"),
        settings_dir=os.path.join(temp_dir, "settings"),
    )
    yield {"storage": svc_storage, "tmp": temp_dir}
    shutil.rmtree(temp_dir, ignore_errors=True)


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _keys(workspace, symbols):
    strategy_file = os.path.join(workspace["tmp"], "strat.json")
    workspace["storage"]._save_json(
        strategy_file, {"template_name": "dummy", "params": {}}
    )
    strat_key, univ_key, _sn, _un = workspace["storage"].resolve_keys(
        strategy_file=strategy_file, custom_symbols=list(symbols)
    )
    return strategy_file, strat_key, univ_key


def _write_sidecar(workspace, strat_key, univ_key, date_str, prices, book):
    """The MANUAL save of a weighted cost -- lands in the session's flat `<date>/` dir."""
    workspace["storage"].save_holdings(
        dict(book),
        date_str=date_str,
        strategy_key=strat_key,
        universe_key=univ_key,
        entry_prices=dict(prices),
    )


def _rows(book, *, reference=None, current=None):
    """Ticket rows for a POST book: HOLD/BUY the survivors, SELL the liquidated symbols."""
    reference = dict(reference or _REFERENCE)
    current = dict(current if current is not None else book)
    rows = []
    for symbol in list(current) + [s for s in book if s not in current]:
        target = int(book.get(symbol, 0))
        held = int(current.get(symbol, 0))
        rows.append(
            {
                "symbol": symbol,
                "name": symbol,
                "action": (
                    "BUY" if target > 0 and held == 0
                    else ("HOLD" if target > 0 else "SELL")
                ),
                "current_shares": held,
                "target_shares": target,
                "price": float(reference.get(symbol, 1.0)),
            }
        )
    return rows


def _patch_child(monkeypatch, *, rows, reference):
    """A faithful Stage-2 child: writes the ticket, rewrites `account_state.json`.

    It owns exactly two things here -- the engine's rolling `entry_prices` for the POST book
    and one lifecycle state per held symbol -- and never touches a cost-basis key (that is the
    web layer's bookkeeping).  No process is ever launched.
    """
    captured = []

    def _run(cmd, *args, **kwargs):
        cmd_list = list(cmd)
        captured.append(cmd_list)
        run_dir = cmd_list[cmd_list.index("--output-dir") + 1]
        state_path = cmd_list[cmd_list.index("--account-state-file") + 1]
        os.makedirs(run_dir, exist_ok=True)
        held = [r["symbol"] for r in rows if int(r["target_shares"]) > 0]
        state = _read_json(state_path) if os.path.exists(state_path) else {}
        state[ENTRY_PRICES_FIELD] = {s: float(reference[s]) for s in held}
        lifecycle = dict(state.get("lifecycle_states") or {})
        for symbol in held:
            block = dict(lifecycle.get(symbol) or {})
            block.setdefault("state", "HELD_ACTIVE")
            block.setdefault("entry_price", float(reference[symbol]))
            block.setdefault(ENTRY_PRICE_APPROX_FIELD, False)
            lifecycle[symbol] = block
        state["lifecycle_states"] = lifecycle
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        with open(
            os.path.join(run_dir, "live_trading_ticket.json"), "w", encoding="utf-8"
        ) as fh:
            json.dump({"orders": rows}, fh)
        return _MockProc()

    monkeypatch.setattr(subprocess, "run", _run)
    return captured


def _patch_nav(monkeypatch, holdings, reference):
    """An offline mark built from the same reference prices the child recorded."""

    def _resolve_nav(self, book, **kwargs):
        per_symbol = {}
        equity = 0.0
        for symbol, shares in book.items():
            close = float(reference.get(symbol, 1.0))
            per_symbol[str(symbol)] = {
                "shares": shares,
                "raw_close": close,
                "value_raw": shares * close,
                "counted_as": "equity",
                "stale": False,
            }
            equity += shares * close
        return self._nav_payload(
            nav=equity + 10_000.0,
            nav_source="computed",
            nav_computed=equity + 10_000.0,
            equity=equity,
            cash=10_000.0,
            cash_source="explicit",
            as_of=kwargs.get("as_of"),
            cash_as_of=kwargs.get("as_of"),
            cash_as_of_source=execution_service.CASH_AS_OF_SOURCE_OPERATOR_FORM,
            per_symbol=per_symbol,
        )

    monkeypatch.setattr(execution_service.ExecutionService, "_resolve_nav", _resolve_nav)


def _deploy(workspace, monkeypatch, *, date_str, book, rows, reference=None,
            current=None):
    """Run one round end to end and return `(result, run_dir, state, summary)`."""
    reference = dict(reference or _REFERENCE)
    strategy_file, strat_key, univ_key = _keys(workspace, _SYMBOLS)
    captured = _patch_child(monkeypatch, rows=rows, reference=reference)
    _patch_nav(monkeypatch, book, reference)
    service = execution_service.ExecutionService(storage=workspace["storage"])
    result = service.run_live_deploy(
        strategy_file=strategy_file,
        custom_symbols=list(_SYMBOLS),
        as_of_date=date_str,
        portfolio_value=1_000_000.0,
        current_holdings=dict(current if current is not None else book),
        data_provider="synthetic",
    )
    assert captured, "the deploy must launch exactly one (mocked) child"
    run_dir = captured[0][captured[0].index("--output-dir") + 1]
    state = _read_json(os.path.join(run_dir, "account_state.json"))
    summary = _read_json(os.path.join(run_dir, "summary.json"))
    return result, run_dir, state, summary


# --------------------------------------------------------------------------- #
# 1. Round 1: the sidecar value is the operator's own assertion
# --------------------------------------------------------------------------- #
def test_round_one_sidecar_is_persisted_verbatim_as_operator_fill(workspace, monkeypatch):
    _strategy_file, strat_key, univ_key = _keys(workspace, _SYMBOLS)
    _write_sidecar(workspace, strat_key, univ_key, _DAY_ONE, _COSTS, _SHARES)

    result, _run_dir, state, summary = _deploy(
        workspace,
        monkeypatch,
        date_str=_DAY_ONE,
        book=dict(_SHARES),
        rows=_rows(_SHARES),
    )

    assert result["status"] == "success", result
    assert summary["deploy_status"] == "SUCCESS"
    assert state[ENTRY_COST_BASIS_FIELD] == _COSTS
    assert state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
    # A basis typed in THIS round carries NO source date: absence is what says "same session".
    assert ENTRY_COST_BASIS_SOURCE_DATE_FIELD not in state
    # The engine's reference map is the child's own map, never the operator's cost.
    assert state[ENTRY_PRICES_FIELD] == {s: _REFERENCE[s] for s in _SHARES}
    # Every held symbol has a cost -> nothing is approximated, so no disclosure key appears.
    assert ENTRY_PRICE_APPROX_FIELD not in summary
    assert ENTRY_PRICE_REFERENCE_FIELD not in summary


# --------------------------------------------------------------------------- #
# 2. Round 2 without a sidecar: the chain must NOT break
# --------------------------------------------------------------------------- #
# DISCRIMINATING PROBE (Rule 10): `account_state.json[entry_cost_basis_source]`.
#   BEFORE this change -- round 2 was seeded by copying round 1's state and the post-child
#   re-apply only ran `if operator_entry_cost_basis` (the SIDECAR value, absent on a deploy-only
#   day), so the persisted basis was the stale seeded copy at best and the label, when written,
#   was always `operator_fill`;
#   AFTER -- the same five costs, labelled `prior_state`, stamped with the day they were typed.
def test_round_two_without_a_sidecar_inherits_costs_and_keeps_entry_prices(
    workspace, monkeypatch
):
    _strategy_file, strat_key, univ_key = _keys(workspace, _SYMBOLS)
    _write_sidecar(workspace, strat_key, univ_key, _DAY_ONE, _COSTS, _SHARES)
    _deploy(
        workspace, monkeypatch, date_str=_DAY_ONE, book=dict(_SHARES), rows=_rows(_SHARES)
    )

    # No `operator_holdings.json` for round 2: a deploy never writes one.
    reference_two = dict(_REFERENCE)
    result, _run_dir, state, summary = _deploy(
        workspace,
        monkeypatch,
        date_str=_DAY_TWO,
        book=dict(_SHARES),
        rows=_rows(_SHARES, current=_SHARES),
    )

    assert result["status"] == "success", result
    assert state[ENTRY_COST_BASIS_FIELD] == _COSTS
    assert state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_PRIOR_STATE
    # The day the number was ACTUALLY typed, never today's date.
    assert state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] == _DAY_ONE
    assert state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] != _DAY_TWO
    # `entry_prices` is the child's engine reference, byte for byte: no cost leaked into it.
    assert state[ENTRY_PRICES_FIELD] == {
        s: reference_two[s] for s in _SHARES
    }
    assert set(state[ENTRY_PRICES_FIELD].values()).isdisjoint(set(_COSTS.values()))
    assert ENTRY_PRICE_APPROX_FIELD not in summary


# --------------------------------------------------------------------------- #
# 3. Round 3: a full exit clears the number, a same-day re-entry starts blank
# --------------------------------------------------------------------------- #
def test_round_three_clears_a_full_exit_and_never_reuses_a_closed_lot(workspace, monkeypatch):
    _strategy_file, strat_key, univ_key = _keys(workspace, _SYMBOLS)
    _write_sidecar(workspace, strat_key, univ_key, _DAY_ONE, _COSTS, _SHARES)
    _deploy(
        workspace, monkeypatch, date_str=_DAY_ONE, book=dict(_SHARES), rows=_rows(_SHARES)
    )

    # Round 2 liquidates 600900.SH: it leaves the book AND the cost map.
    book_two = {s: n for s, n in _SHARES.items() if s != "600900.SH"}
    _result, _run_dir, state_two, _summary = _deploy(
        workspace,
        monkeypatch,
        date_str=_DAY_TWO,
        book=book_two,
        rows=_rows(book_two, current=_SHARES),
    )
    assert "600900.SH" not in state_two[ENTRY_COST_BASIS_FIELD]
    assert state_two[ENTRY_COST_BASIS_FIELD] == {
        s: p for s, p in _COSTS.items() if s in book_two
    }

    # Round 3: 601919.SH is liquidated TODAY, 600900.SH is RE-OPENED today.
    book_three = {
        "300394.SZ": _SHARES["300394.SZ"],
        "600660.SH": _SHARES["600660.SH"],
        "601728.SH": _SHARES["601728.SH"],
        "600900.SH": _SHARES["600900.SH"],
    }
    result, _run_dir, state, summary = _deploy(
        workspace,
        monkeypatch,
        date_str=_DAY_THREE,
        book=book_three,
        rows=_rows(book_three, current=book_two),
    )

    assert result["status"] == "success", result
    basis = state[ENTRY_COST_BASIS_FIELD]
    # ONLY the symbols held both before and now keep their cost.
    assert basis == {
        "300394.SZ": _COSTS["300394.SZ"],
        "600660.SH": _COSTS["600660.SH"],
        "601728.SH": _COSTS["601728.SH"],
    }
    # Full exit today -> dropped.  Re-entry today -> the closed lot's cost is never reused.
    assert "601919.SH" not in basis
    assert "600900.SH" not in basis
    assert state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_PRIOR_STATE
    # Still the ORIGINAL entry day, carried through round 2's stamp.
    assert state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] == _DAY_ONE

    # DISCLOSED APPROXIMATION: the re-opened symbol is marked on its lifecycle state with the
    # EXISTING field (nothing invented), and the round names the reference price it used.
    block = state["lifecycle_states"]["600900.SH"]
    assert block[ENTRY_PRICE_APPROX_FIELD] is True
    # The engine's reference map for the whole post book is untouched -- and specifically does
    # NOT carry the operator cost of the re-opened symbol (27.825 vs the 30.38 reference).
    assert state[ENTRY_PRICES_FIELD] == {s: _REFERENCE[s] for s in book_three}
    assert _COSTS["600900.SH"] not in state[ENTRY_PRICES_FIELD].values()
    assert summary[ENTRY_PRICE_APPROX_FIELD] is True
    assert summary[ENTRY_PRICE_REFERENCE_FIELD] == {
        "600900.SH": _REFERENCE["600900.SH"]
    }


# --------------------------------------------------------------------------- #
# 4. Broken chain: no prior state, no sidecar in the bounded walk
# --------------------------------------------------------------------------- #
def test_broken_chain_yields_no_basis_and_never_raises(workspace, monkeypatch):
    result, _run_dir, state, summary = _deploy(
        workspace,
        monkeypatch,
        date_str=_LONE_DAY,
        book=dict(_SHARES),
        rows=_rows(_SHARES),
    )

    assert result["status"] == "success", result
    assert summary["deploy_status"] == "SUCCESS"
    # Nothing to inherit AND nothing to backfill -> no fabricated basis, no fabricated label.
    assert ENTRY_COST_BASIS_FIELD not in state
    assert ENTRY_COST_BASIS_SOURCE_FIELD not in state
    assert ENTRY_COST_BASIS_SOURCE_DATE_FIELD not in state
    # Every held symbol is therefore a DISCLOSED approximation, not a pretended fill.
    assert summary[ENTRY_PRICE_APPROX_FIELD] is True
    assert summary[ENTRY_PRICE_REFERENCE_FIELD] == {
        s: _REFERENCE[s] for s in _SHARES
    }


# --------------------------------------------------------------------------- #
# 5. A failing resolver is a WARNING, never a failed deployment
# --------------------------------------------------------------------------- #
def test_resolver_failure_only_warns_and_the_round_still_succeeds(
    workspace, monkeypatch, caplog
):
    _strategy_file, strat_key, univ_key = _keys(workspace, _SYMBOLS)

    def _boom(*args, **kwargs):
        raise RuntimeError("resolver exploded")

    monkeypatch.setattr(workspace["storage"], "resolve_entry_cost_basis", _boom)

    import logging as _logging

    with caplog.at_level(_logging.WARNING):
        result, _run_dir, state, summary = _deploy(
            workspace,
            monkeypatch,
            date_str=_LONE_DAY,
            book=dict(_SHARES),
            rows=_rows(_SHARES),
        )

    assert result["status"] == "success", result
    assert summary["deploy_status"] == "SUCCESS"
    assert any("解析成本基准失败" in record.getMessage() for record in caplog.records)
    # Nothing was written from a resolver that could not answer.
    assert ENTRY_COST_BASIS_FIELD not in state
    assert ENTRY_COST_BASIS_SOURCE_FIELD not in state


# --------------------------------------------------------------------------- #
# 6. High #4: same-day sidecar + Stage-2 full liquidation prunes liquidated lot
# --------------------------------------------------------------------------- #
def test_same_day_sidecar_plus_stage2_liquidation_does_not_reinject_liquidated_symbol(
    workspace, monkeypatch
):
    """Morning manual save has 600900.SH, afternoon Stage 2 sells 600900.SH to 0 -> pruned from state."""
    _strategy_file, strat_key, univ_key = _keys(workspace, _SYMBOLS)
    _write_sidecar(workspace, strat_key, univ_key, _DAY_ONE, _COSTS, _SHARES)

    post_book = {s: n for s, n in _SHARES.items() if s != "600900.SH"}
    result, _run_dir, state, summary = _deploy(
        workspace,
        monkeypatch,
        date_str=_DAY_ONE,
        book=post_book,
        current=_SHARES,
        rows=_rows(post_book, current=_SHARES),
    )

    assert result["status"] == "success", result
    assert summary["deploy_status"] == "SUCCESS"
    assert "600900.SH" not in state[ENTRY_COST_BASIS_FIELD]
    assert state[ENTRY_COST_BASIS_FIELD] == {
        s: p for s, p in _COSTS.items() if s in post_book
    }
    # Next session must also see 600900.SH as closed (not resurrected from Day 1's morning sidecar).
    resolved_day2 = workspace["storage"].resolve_entry_cost_basis(
        _DAY_TWO, strategy_key=strat_key, universe_key=univ_key
    )
    assert "600900.SH" not in (resolved_day2[ENTRY_PRICES_FIELD] or {})
