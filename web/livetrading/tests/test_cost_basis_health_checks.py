"""D6' (2026-11-30): READ-ONLY health checks over the operator's weighted cost basis.

WHAT THIS PINS
--------------
Phase A records the operator's hand-maintained weighted cost (加权成交价) as
`account_state.entry_cost_basis` + `entry_cost_basis_source="operator_fill"`, and compares it
with the ticket's own `entry_prices` (`entry_cost_basis_mismatch`).  D6' adds THREE more
ADDITIVE round fields, all of which are OBSERVATION ONLY:

* ``cost_basis_outlier`` -- ``abs(entry_cost_basis / latest_close - 1) > 0.40`` reports
  ``{symbol: {cost_basis, latest_close, diff_pct}}`` where ``diff_pct`` is signed percent
  (``-7.4`` = the cost is 7.4% BELOW the close);
* ``cost_basis_stale`` -- ``entry_prices_input_at`` earlier than the round's trade date
  reports ``{symbol: {input_at, last_trade_date}}``;
* ``entry_basis_reset`` -- the ticket's own ``entry_prices`` reference is replaced by the
  operator's basis (>0.1%) and records ``{symbol: {old, new, source}}``.  It records the
  MOVE only: `entry_streak` / `peak_price` / `held_bars` are never reset.

HARD CONSTRAINTS PINNED HERE
----------------------------
* none of the three is a decision input -- nothing is re-sized, re-weighted, sold or
  re-baselined off them;
* each block appears ONLY when it has something to say, so an agreeing/clean round adds no
  key at all;
* "we could not measure" is ``checked=False`` + a reason, never a clean verdict;
* no cost basis in the sidecar -> none of the three keys appear and nothing raises.

100% OFFLINE: hermetic `StorageManager` under `tmp_path`, `subprocess.run` monkeypatched,
no market data, no network, nothing written under the real `data/`.
"""

import json
import os
import subprocess
import sys

import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_WEB_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_WEB_DIR))
for _p in (_WEB_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution_service  # noqa: E402
import storage  # noqa: E402

SYMBOL = "AAA"
ENTRY_COST_BASIS_FIELD = execution_service.ENTRY_COST_BASIS_FIELD
AS_OF = "2026-11-27"
PREV_SESSION = "2026-11-24"
INPUT_AT = "2026-11-25T02:15:00+00:00"
INPUT_AT_LATE = "2026-11-27T01:00:00+00:00"

#: Real numbers from the live book: 601919.SH cost 18.00 vs close 17.52 (+2.74%, NOT an
#: outlier) and 300394.SZ cost 148.25 vs close 163.27 (-9.20%, NOT an outlier).  Pinned so a
#: threshold change that starts flagging ordinary holdings fails here.
REAL_COSTS = {"601919.SH": 18.00, "300394.SZ": 148.25}
REAL_CLOSES = {"601919.SH": 17.52, "300394.SZ": 163.27}


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #
class _MockProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _patch_subprocess_writing(monkeypatch, artifacts=None):
    """Never launch a child; materialise its artifacts under `--output-dir` instead."""
    captured = []

    def _run(cmd, *args, **kwargs):
        cmd_list = list(cmd)
        captured.append(cmd_list)
        if "--output-dir" in cmd_list:
            run_dir = cmd_list[cmd_list.index("--output-dir") + 1]
            os.makedirs(run_dir, exist_ok=True)
            for name, payload in (artifacts or {}).items():
                with open(os.path.join(run_dir, name), "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
        return _MockProc(returncode=0, stdout="mocked", stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    return captured


def _flag(cmd, flag):
    return cmd[cmd.index(flag) + 1] if flag in cmd else None


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture
def workspace(tmp_path):
    dirs = {}
    for name in ("data", "runs", "cache", "settings"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        dirs[name] = d
    return {
        "tmp_path": tmp_path,
        "storage": storage.StorageManager(
            repo_root=_REPO_ROOT,
            data_dir=str(dirs["data"]),
            archive_dir=str(dirs["runs"]),
            cache_dir=str(dirs["cache"]),
            settings_dir=str(dirs["settings"]),
        ),
    }


def _strategy_file(workspace):
    path = str(workspace["tmp_path"] / "strat.json")
    workspace["storage"]._save_json(path, {"template_name": "dummy", "params": {}})
    return path


def _keys(workspace, strategy_file):
    strat_key, univ_key, _sn, _un = workspace["storage"].resolve_keys(
        strategy_file=strategy_file, custom_symbols=[SYMBOL]
    )
    return strat_key, univ_key


def _seed_previous_round(workspace, strategy_file, entry_prices):
    """One archived round whose `account_state.entry_prices` is the basis a rerun inherits."""
    st = workspace["storage"]
    strat_key, univ_key = _keys(workspace, strategy_file)
    run_dir = st.get_run_dir(strat_key, univ_key, PREV_SESSION, prefer_existing=False)
    os.makedirs(run_dir, exist_ok=True)
    st._save_json(
        os.path.join(run_dir, "summary.json"),
        {"date": PREV_SESSION, "health_status": "SUCCESS", "deploy_status": "SUCCESS"},
    )
    st._save_json(
        os.path.join(run_dir, "account_state.json"),
        {
            "as_of_date": PREV_SESSION,
            "entry_prices": dict(entry_prices),
            "strategy_version": "1.0.0",
            "base_version": "1.0.0",
        },
    )
    return run_dir


def _write_sidecar(workspace, strategy_file, entry_prices, input_at):
    """The manual-save sidecar Phase A writes, in the session's flat `<date>/` dir."""
    st = workspace["storage"]
    strat_key, univ_key = _keys(workspace, strategy_file)
    base_dir = st.get_run_dir(strat_key, univ_key, AS_OF, prefer_existing=True)
    os.makedirs(base_dir, exist_ok=True)
    st._save_json(
        os.path.join(base_dir, "operator_holdings.json"),
        {
            "holdings": {SYMBOL: 100},
            "entry_prices": dict(entry_prices),
            "entry_prices_source": "operator_fill",
            "entry_prices_semantics": "operator_weighted_cost",
            "entry_prices_input_at": input_at,
        },
    )
    return base_dir


def _nav_with_close(close):
    """A `_nav_payload`-shaped mark whose `per_symbol[*].raw_close` IS the latest close."""

    def _resolve_nav(self, holdings, **kwargs):
        return self._nav_payload(
            nav=100_000.0,
            nav_source="computed",
            nav_computed=100_000.0,
            equity=90_000.0,
            cash=10_000.0,
            cash_source="explicit",
            as_of=AS_OF,
            cash_as_of=AS_OF,
            cash_as_of_source=execution_service.CASH_AS_OF_SOURCE_OPERATOR_FORM,
            per_symbol={
                SYMBOL: {
                    "shares": 100,
                    "raw_close": close,
                    "value_raw": 100 * close,
                    "counted_as": "equity",
                    "stale": False,
                }
            },
        )

    return _resolve_nav


_TICKET = {
    "ticket_schema": "lv2",
    "execution_session": "next_open",
    "price_reference": "next_open",
    "execution_date": "2026-11-30",
    "orders": [
        {
            "symbol": SYMBOL,
            "name": SYMBOL,
            "action": "BUY",
            "current_shares": 0,
            "target_shares": 100,
            "price": 10.0,
        }
    ],
}


def _deploy(workspace, strategy_file, monkeypatch, *, close=10.0):
    monkeypatch.setattr(
        execution_service.ExecutionService, "_resolve_nav", _nav_with_close(close)
    )
    captured = _patch_subprocess_writing(
        monkeypatch, {"live_trading_ticket.json": _TICKET}
    )
    svc = execution_service.ExecutionService(storage=workspace["storage"])
    result = svc.run_live_deploy(
        strategy_file=strategy_file,
        custom_symbols=[SYMBOL],
        as_of_date=AS_OF,
        portfolio_value=100_000.0,
        current_holdings={SYMBOL: 100},
        data_provider="synthetic",
    )
    assert result["status"] == "success", result
    assert len(captured) == 1, captured
    run_dir = _flag(captured[0], "--output-dir")
    return _read_json(os.path.join(run_dir, "summary.json")), run_dir


# --------------------------------------------------------------------------- #
# 1. cost_basis_outlier
# --------------------------------------------------------------------------- #
def test_outlier_checks_the_real_book_without_flagging_it():
    """601919.SH +2.74% and 300394.SZ -9.20% are ordinary holdings, not outliers."""
    assert (
        execution_service.ExecutionService._cost_basis_health_checks(
            REAL_COSTS, latest_closes=REAL_CLOSES
        )
        .get("cost_basis_outlier")
        is None
    )
    # Pin the arithmetic the threshold is applied to.
    diff_601919 = (18.00 / 17.52 - 1.0) * 100.0
    diff_300394 = (148.25 / 163.27 - 1.0) * 100.0
    assert diff_601919 == pytest.approx(2.7397, abs=1e-3)
    assert diff_300394 == pytest.approx(-9.1995, abs=1e-3)
    assert abs(diff_601919) < 40.0 and abs(diff_300394) < 40.0


def test_outlier_is_reported_with_signed_percent_diff():
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 30.0},
        latest_closes={SYMBOL: 10.0},
        input_at=INPUT_AT_LATE,
        last_trade_dates={SYMBOL: AS_OF},
        prior_ticket_entry_prices={SYMBOL: 30.0},
    )
    assert blocks["cost_basis_outlier"] == {
        SYMBOL: {"cost_basis": 30.0, "latest_close": 10.0, "diff_pct": pytest.approx(200.0)}
    }


def test_outlier_degrades_to_checked_false_without_a_price():
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 30.0},
        latest_closes={},
        input_at=INPUT_AT_LATE,
        last_trade_dates={SYMBOL: AS_OF},
        prior_ticket_entry_prices={SYMBOL: 30.0},
    )
    assert blocks["cost_basis_outlier"] == {
        "checked": False,
        "reason": "price_unavailable",
    }
    # No close -> no invented outlier entry and no guessed price.
    assert SYMBOL not in blocks["cost_basis_outlier"]


def test_outlier_absent_when_close_matches_the_cost():
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 18.0},
        latest_closes={SYMBOL: 17.52},
        input_at=INPUT_AT_LATE,
        last_trade_dates={SYMBOL: AS_OF},
        prior_ticket_entry_prices={SYMBOL: 18.0},
    )
    assert "cost_basis_outlier" not in blocks


# --------------------------------------------------------------------------- #
# 2. cost_basis_stale
# --------------------------------------------------------------------------- #
def test_stale_is_reported_when_input_predates_the_last_trade():
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 10.0},
        latest_closes={SYMBOL: 10.0},
        input_at=INPUT_AT,
        last_trade_dates={SYMBOL: AS_OF},
        prior_ticket_entry_prices={SYMBOL: 10.0},
    )
    assert blocks["cost_basis_stale"] == {
        SYMBOL: {"input_at": INPUT_AT, "last_trade_date": AS_OF}
    }


def test_stale_absent_when_input_is_not_before_the_last_trade():
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 10.0},
        latest_closes={SYMBOL: 10.0},
        input_at=INPUT_AT_LATE,
        last_trade_dates={SYMBOL: AS_OF},
        prior_ticket_entry_prices={SYMBOL: 10.0},
    )
    assert "cost_basis_stale" not in blocks


def test_stale_degrades_to_checked_false_without_dates():
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 10.0},
        latest_closes={SYMBOL: 10.0},
        input_at=None,
        last_trade_dates={},
        prior_ticket_entry_prices={SYMBOL: 10.0},
    )
    assert blocks["cost_basis_stale"] == {
        "checked": False,
        "reason": "date_unavailable",
    }


def test_last_trade_dates_ignore_untraded_symbols_and_future_execution_dates():
    """`execution_date` is the PLANNED next open -- it must not make today's input stale."""
    dates = execution_service.ExecutionService._last_trade_dates_from_ticket(
        {"execution_date": "2026-11-30"},
        [{"symbol": SYMBOL, "action": "BUY"}],
        session_date=AS_OF,
    )
    assert dates == {SYMBOL: AS_OF}
    # A replay/backdated ticket whose execution date is not in the future DOES win.
    replayed = execution_service.ExecutionService._last_trade_dates_from_ticket(
        {"execution_date": "2026-11-20"},
        [{"symbol": SYMBOL, "action": "SELL"}],
        session_date=AS_OF,
    )
    assert replayed == {SYMBOL: "2026-11-20"}
    # No traded row -> nothing to be stale against.
    assert (
        execution_service.ExecutionService._last_trade_dates_from_ticket(
            {}, [{"symbol": SYMBOL, "action": "HOLD"}], session_date=AS_OF
        )
        == {}
    )


# --------------------------------------------------------------------------- #
# 3. entry_basis_reset
# --------------------------------------------------------------------------- #
def test_basis_reset_is_recorded_as_old_new_pair():
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 18.00},
        latest_closes={SYMBOL: 18.0},
        input_at=INPUT_AT_LATE,
        last_trade_dates={SYMBOL: AS_OF},
        prior_ticket_entry_prices={SYMBOL: 16.67},
    )
    assert blocks["entry_basis_reset"] == {
        SYMBOL: {"old": 16.67, "new": 18.0, "source": "operator_fill"}
    }


def test_basis_reset_ignores_a_change_under_one_tenth_percent():
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 18.01},
        latest_closes={SYMBOL: 18.0},
        input_at=INPUT_AT_LATE,
        last_trade_dates={SYMBOL: AS_OF},
        prior_ticket_entry_prices={SYMBOL: 18.00},
    )
    assert "entry_basis_reset" not in blocks


# --------------------------------------------------------------------------- #
# 4. idempotency + absent input
# --------------------------------------------------------------------------- #
def test_repeated_calls_are_idempotent():
    kwargs = dict(
        latest_closes={SYMBOL: 10.0},
        input_at=INPUT_AT,
        last_trade_dates={SYMBOL: AS_OF},
        prior_ticket_entry_prices={SYMBOL: 16.67},
    )
    first = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 30.0}, **kwargs
    )
    second = execution_service.ExecutionService._cost_basis_health_checks(
        {SYMBOL: 30.0}, **kwargs
    )
    assert first == second
    assert set(first) == {"cost_basis_outlier", "cost_basis_stale", "entry_basis_reset"}


def test_no_cost_basis_emits_nothing_at_all():
    assert (
        execution_service.ExecutionService._cost_basis_health_checks(
            None,
            latest_closes={SYMBOL: 10.0},
            input_at=INPUT_AT,
            last_trade_dates={SYMBOL: AS_OF},
            prior_ticket_entry_prices={SYMBOL: 1.0},
        )
        == {}
    )
    assert (
        execution_service.ExecutionService._cost_basis_health_checks(
            {}, latest_closes={}, input_at=None, last_trade_dates={}
        )
        == {}
    )


# --------------------------------------------------------------------------- #
# 5. Wiring: the deploy writes the blocks into `summary.json`
# --------------------------------------------------------------------------- #
def test_deploy_records_all_three_blocks(workspace, monkeypatch):
    strategy_file = _strategy_file(workspace)
    _seed_previous_round(workspace, strategy_file, {SYMBOL: 16.67})
    _write_sidecar(workspace, strategy_file, {SYMBOL: 18.00}, INPUT_AT)

    summary, _run_dir = _deploy(workspace, strategy_file, monkeypatch, close=10.0)

    assert summary["cost_basis_outlier"] == {
        SYMBOL: {"cost_basis": 18.0, "latest_close": 10.0, "diff_pct": pytest.approx(80.0)}
    }
    assert summary["cost_basis_stale"] == {
        SYMBOL: {"input_at": INPUT_AT, "last_trade_date": AS_OF}
    }
    assert summary["entry_basis_reset"] == {
        SYMBOL: {"old": 16.67, "new": 18.0, "source": "operator_fill"}
    }
    # Observation only: the ticket reference itself is NOT overwritten by the operator basis.
    assert summary["deploy_status"] == "SUCCESS"


def test_deploy_without_a_cost_basis_adds_no_block(workspace, monkeypatch):
    strategy_file = _strategy_file(workspace)
    _seed_previous_round(workspace, strategy_file, {SYMBOL: 16.67})

    summary, _run_dir = _deploy(workspace, strategy_file, monkeypatch, close=10.0)

    for key in ("cost_basis_outlier", "cost_basis_stale", "entry_basis_reset"):
        assert key not in summary
    assert summary["deploy_status"] == "SUCCESS"


def test_deploy_survives_a_broken_health_helper(workspace, monkeypatch):
    """A health-check failure is a WARNING: it must never cost the operator a round."""
    strategy_file = _strategy_file(workspace)
    _seed_previous_round(workspace, strategy_file, {SYMBOL: 16.67})
    _write_sidecar(workspace, strategy_file, {SYMBOL: 18.00}, INPUT_AT)

    def _boom(*_a, **_k):
        raise RuntimeError("health check exploded")

    monkeypatch.setattr(
        execution_service.ExecutionService, "_cost_basis_outliers", staticmethod(_boom)
    )
    monkeypatch.setattr(
        execution_service.ExecutionService, "_cost_basis_staleness", staticmethod(_boom)
    )
    monkeypatch.setattr(
        execution_service.ExecutionService, "_entry_basis_resets", staticmethod(_boom)
    )

    summary, _run_dir = _deploy(workspace, strategy_file, monkeypatch, close=10.0)

    assert summary["deploy_status"] == "SUCCESS"
    for key in ("cost_basis_outlier", "cost_basis_stale", "entry_basis_reset"):
        assert key not in summary


# --------------------------------------------------------------------------- #
# 6. (2026-11-30b) A symbol that LEFT the book this round is still audited
# --------------------------------------------------------------------------- #
#: Real 2026-11-30/145159 numbers.  The operator's weighted cost covered FIVE symbols,
#: but the ticket's post-round `entry_prices` named only four: 600900.SH had been force
#: exited on the vol ceiling, so the holdings-shaped reference map no longer carried it.
#: Both audit blocks iterated exactly the survivors and lost the one row that mattered --
#: the operator's 27.825 against the ticket's 30.38 (-8.4%).
_LEFT_BOOK_BASIS = {
    "300394.SZ": 148.247,
    "600660.SH": 53.834,
    "600900.SH": 27.825,
    "601728.SH": 5.113,
    "601919.SH": 17.996,
}
#: `prior_state.entry_prices` at 2026-11-27: the pre-round engine reference 600900.SH
#: still has, and the ONLY surviving copy of its ticket-side 30.38.
_LEFT_BOOK_PRIOR_ENTRY_PRICES = {
    "300394.SZ": 160.52,
    "600660.SH": 54.78,
    "600900.SH": 30.38,
    "601728.SH": 6.91,
    "601857.SH": 12.76,
    "601899.SH": 29.92,
    "601919.SH": 16.67,
}
#: Post-round `entry_prices` of the real round: 600900.SH is GONE.
_LEFT_BOOK_POST_ENTRY_PRICES = {
    "000938.SZ": 25.63,
    "300394.SZ": 160.52,
    "600660.SH": 54.78,
    "601728.SH": 6.91,
    "601857.SH": 12.76,
    "601899.SH": 29.92,
    "601919.SH": 16.67,
}
#: The round's ticket rows named all five of the operator's symbols; 600900.SH's row was
#: the full exit (`target_shares: 0`).
_LEFT_BOOK_ORDER_SYMBOLS = ["300394.SZ", "600660.SH", "600900.SH", "601728.SH", "601919.SH"]


def _left_book_state():
    return {
        ENTRY_COST_BASIS_FIELD: dict(_LEFT_BOOK_BASIS),
        "entry_prices": dict(_LEFT_BOOK_POST_ENTRY_PRICES),
        "prior_state": {"entry_prices": dict(_LEFT_BOOK_PRIOR_ENTRY_PRICES)},
    }


def test_mismatch_reports_the_symbol_sold_out_this_round():
    mismatch = execution_service.ExecutionService._entry_cost_basis_mismatch(
        _left_book_state(), round_symbols=_LEFT_BOOK_ORDER_SYMBOLS
    )
    assert set(mismatch) == set(_LEFT_BOOK_BASIS)
    assert mismatch["600900.SH"]["ticket"] == 30.38
    assert mismatch["600900.SH"]["operator"] == 27.825
    assert mismatch["600900.SH"]["diff_pct"] == pytest.approx(
        (27.825 - 30.38) / 30.38 * 100.0
    )
    assert mismatch["600900.SH"]["diff_pct"] == pytest.approx(-8.41, abs=0.01)


def test_reset_is_recorded_for_the_symbol_sold_out_this_round():
    prior_round_reference = execution_service.ExecutionService._merged_entry_prices(
        _LEFT_BOOK_PRIOR_ENTRY_PRICES
    )
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        dict(_LEFT_BOOK_BASIS), prior_ticket_entry_prices=prior_round_reference
    )
    assert blocks["entry_basis_reset"]["600900.SH"] == {
        "old": 30.38,
        "new": 27.825,
        "source": "operator_fill",
    }
    assert set(blocks["entry_basis_reset"]) == set(_LEFT_BOOK_BASIS)


def test_agreeing_basis_reports_neither_a_mismatch_nor_a_reset():
    agreed = {"600900.SH": 30.38, "601919.SH": 16.67}
    state = {
        ENTRY_COST_BASIS_FIELD: dict(agreed),
        "entry_prices": dict(agreed),
        "prior_state": {"entry_prices": dict(agreed)},
    }
    assert (
        execution_service.ExecutionService._entry_cost_basis_mismatch(
            state, round_symbols=sorted(agreed)
        )
        == {}
    )
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        dict(agreed),
        prior_ticket_entry_prices=execution_service.ExecutionService._merged_entry_prices(
            agreed
        ),
    )
    assert "entry_basis_reset" not in blocks


def test_one_sided_basis_is_neither_a_mismatch_nor_a_reset():
    """An operator-only cost has no ticket value; no provable `old` is not a switch."""
    state = {
        ENTRY_COST_BASIS_FIELD: {"ONLY_OPERATOR": 5.0},
        "entry_prices": dict(_LEFT_BOOK_POST_ENTRY_PRICES),
        "prior_state": {"entry_prices": dict(_LEFT_BOOK_PRIOR_ENTRY_PRICES)},
    }
    assert (
        execution_service.ExecutionService._entry_cost_basis_mismatch(
            state, round_symbols=["ONLY_OPERATOR", "600900.SH"]
        )
        == {}
    )
    blocks = execution_service.ExecutionService._cost_basis_health_checks(
        {"ONLY_OPERATOR": 5.0},
        prior_ticket_entry_prices=execution_service.ExecutionService._merged_entry_prices(
            _LEFT_BOOK_PRIOR_ENTRY_PRICES
        ),
    )
    assert "entry_basis_reset" not in blocks
    # The bare helper agrees: nothing to compare the new value against.
    assert (
        execution_service.ExecutionService._entry_basis_resets({"ONLY_OPERATOR": 5.0}, {})
        == {}
    )


def test_departed_symbol_block_absent_without_any_cost_basis():
    state = _left_book_state()
    state.pop(ENTRY_COST_BASIS_FIELD)
    assert (
        execution_service.ExecutionService._entry_cost_basis_mismatch(
            state, round_symbols=_LEFT_BOOK_ORDER_SYMBOLS
        )
        == {}
    )
    for empty in (None, {}):
        assert (
            execution_service.ExecutionService._cost_basis_health_checks(
                empty,
                latest_closes={"600900.SH": 29.5},
                input_at=INPUT_AT,
                last_trade_dates={"600900.SH": AS_OF},
                prior_ticket_entry_prices=_LEFT_BOOK_PRIOR_ENTRY_PRICES,
            )
            == {}
        )


def test_deploy_reports_a_departed_symbols_basis_through_the_summary(
    workspace, monkeypatch
):
    """End-to-end: the child drops the sold-out symbol from `entry_prices`; the audit
    still reports it, because the round's pre-trade reference is merged back in."""
    strategy_file = _strategy_file(workspace)
    _seed_previous_round(workspace, strategy_file, {SYMBOL: 30.38})
    _write_sidecar(workspace, strategy_file, {SYMBOL: 27.825}, INPUT_AT_LATE)
    monkeypatch.setattr(
        execution_service.ExecutionService, "_resolve_nav", _nav_with_close(29.5)
    )
    ticket = {
        "ticket_schema": "lv2",
        "execution_session": "next_open",
        "price_reference": "next_open",
        "execution_date": "2026-11-30",
        "orders": [
            {
                "symbol": SYMBOL,
                "name": SYMBOL,
                "action": "SELL",
                "current_shares": 100,
                "target_shares": 0,
                "price": 31.0,
            }
        ],
    }
    captured = []

    def _run(cmd, *args, **kwargs):
        cmd_list = list(cmd)
        captured.append(cmd_list)
        run_dir = cmd_list[cmd_list.index("--output-dir") + 1]
        state_path = cmd_list[cmd_list.index("--account-state-file") + 1]
        # Faithful child: the POST-trade book no longer holds the liquidated symbol, so its
        # reference disappears from the holdings-shaped `entry_prices`.
        state = _read_json(state_path)
        state.get("entry_prices", {}).pop(SYMBOL, None)
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.makedirs(run_dir, exist_ok=True)
        with open(
            os.path.join(run_dir, "live_trading_ticket.json"), "w", encoding="utf-8"
        ) as fh:
            json.dump(ticket, fh)
        return _MockProc(returncode=0, stdout="mocked", stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    svc = execution_service.ExecutionService(storage=workspace["storage"])
    result = svc.run_live_deploy(
        strategy_file=strategy_file,
        custom_symbols=[SYMBOL],
        as_of_date=AS_OF,
        portfolio_value=100_000.0,
        current_holdings={SYMBOL: 100},
        data_provider="synthetic",
    )
    assert result["status"] == "success", result
    assert len(captured) == 1, captured
    summary = _read_json(
        os.path.join(_flag(captured[0], "--output-dir"), "summary.json")
    )
    assert summary["deploy_status"] == "SUCCESS"
    assert summary["entry_cost_basis_mismatch"][SYMBOL] == {
        "ticket": 30.38,
        "operator": 27.825,
        "diff_pct": pytest.approx((27.825 - 30.38) / 30.38 * 100.0),
    }
    assert summary["entry_basis_reset"][SYMBOL] == {
        "old": 30.38,
        "new": 27.825,
        "source": "operator_fill",
    }


# ---------------------------------------------------------------------------
# Med #10 regressions: Day 2+ staleness, inherited reset source, 0-share orders
# ---------------------------------------------------------------------------
def test_zero_share_orders_are_ignored_by_ticket_order_symbols_and_last_trade_dates():
    """Med #10: `delta_shares: 0` / `shares: 0` / `current == target` rows did NOT execute."""
    svc = execution_service.ExecutionService
    rows = [
        {"symbol": "600519.SH", "action": "BUY", "delta_shares": 0, "shares": 0},
        {"symbol": "601318.SH", "action": "SELL", "current_shares": 200, "target_shares": 200},
        {"symbol": "300394.SZ", "action": "BUY", "delta_shares": 100, "current_shares": 0, "target_shares": 100},
    ]
    assert svc._ticket_order_symbols(rows) == ["300394.SZ"]
    assert svc._last_trade_dates_from_ticket(
        {"execution_date": "2026-11-30"}, rows, session_date="2026-11-30"
    ) == {"300394.SZ": "2026-11-30"}


def test_entry_basis_resets_reports_real_prior_state_source():
    """Med #10: inherited basis reset records `source='prior_state'` instead of hardcoding `operator_fill`."""
    svc = execution_service.ExecutionService
    checks = svc._cost_basis_health_checks(
        {"600900.SH": 27.825},
        latest_closes={"600900.SH": 28.0},
        input_at="2026-11-24",
        last_trade_dates={"600900.SH": "2026-11-30"},
        prior_ticket_entry_prices={"600900.SH": 30.38},
        source="prior_state",
    )
    assert checks["entry_basis_reset"]["600900.SH"] == {
        "old": 30.38,
        "new": 27.825,
        "source": "prior_state",
    }
    assert checks["cost_basis_stale"]["600900.SH"] == {
        "input_at": "2026-11-24",
        "last_trade_date": "2026-11-30",
    }


def test_day_two_deploy_detects_stale_inherited_cost_and_prior_state_reset(
    workspace, monkeypatch
):
    """Med #10 end-to-end: Day 2 has NO local sidecar; `input_at` falls back to Day 1 `source_date`."""
    day1 = PREV_SESSION
    day2 = AS_OF
    strategy_file = _strategy_file(workspace)
    strat_key, univ_key = _keys(workspace, strategy_file)
    d1_dir = workspace["storage"].get_run_dir(
        strat_key, univ_key, day1, prefer_existing=False
    )
    os.makedirs(d1_dir, exist_ok=True)
    # Day 1 has the operator sidecar, attested post_holdings, summary, and account_state with basis.
    workspace["storage"]._save_json(
        os.path.join(d1_dir, "operator_holdings.json"),
        {
            "saved_at": f"{day1}T16:00:00+00:00",
            "source": "operator_manual_correction",
            "holdings": {SYMBOL: 100},
            "entry_prices": {SYMBOL: 27.825},
            "entry_prices_source": "operator_fill",
            "entry_prices_semantics": "operator_weighted_cost",
            "entry_prices_input_at": f"{day1}T16:00:00+00:00",
        },
    )
    workspace["storage"].ensure_post_holdings_attestation(
        d1_dir, {SYMBOL: 100}, as_of=day1
    )
    workspace["storage"]._save_json(
        os.path.join(d1_dir, "summary.json"),
        {"date": day1, "health_status": "SUCCESS", "deploy_status": "SUCCESS"},
    )
    workspace["storage"]._save_json(
        os.path.join(d1_dir, "account_state.json"),
        {
            "as_of_date": day1,
            "entry_prices": {SYMBOL: 30.38},
            "entry_cost_basis": {SYMBOL: 27.825},
            "entry_cost_basis_source": "operator_fill",
            "strategy_version": "1.0.0",
            "base_version": "1.0.0",
        },
    )

    monkeypatch.setattr(
        execution_service.ExecutionService, "_resolve_nav", _nav_with_close(29.5)
    )
    ticket = {
        "ticket_schema": "lv2",
        "execution_session": "next_open",
        "price_reference": "next_open",
        "execution_date": day2,
        "orders": [
            {
                "symbol": SYMBOL,
                "name": SYMBOL,
                "action": "BUY",
                "delta_shares": 100,
                "current_shares": 100,
                "target_shares": 200,
                "price": 29.5,
            }
        ],
    }
    captured = _patch_subprocess_writing(
        monkeypatch, {"live_trading_ticket.json": ticket}
    )
    svc = execution_service.ExecutionService(storage=workspace["storage"])
    result = svc.run_live_deploy(
        strategy_file=strategy_file,
        custom_symbols=[SYMBOL],
        as_of_date=day2,
        portfolio_value=100_000.0,
        current_holdings={SYMBOL: 100},
        data_provider="synthetic",
    )
    assert result["status"] == "success", result
    summary = _read_json(
        os.path.join(_flag(captured[0], "--output-dir"), "summary.json")
    )
    # Day 1 cost (2026-11-24) predates Day 2 BUY add-on (2026-11-27) -> flagged stale!
    assert summary["cost_basis_stale"][SYMBOL] == {
        "input_at": day1,
        "last_trade_date": day2,
    }
    assert summary["entry_basis_reset"][SYMBOL] == {
        "old": 30.38,
        "new": 27.825,
        "source": "prior_state",
    }
