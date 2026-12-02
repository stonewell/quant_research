"""Phase A: operator-maintained WEIGHTED cost basis (加权成交价), provenance only.

WHAT THIS PINS
--------------
The holdings panel gained a 「加权成交价」 column.  The operator maintains that number by hand
(元/股, symbol -> weighted average fill cost); the script does NOT roll it forward after an
add/reduce.  Phase A only RECORDS it:

* ``holdings.json`` keeps its byte-identical ``{symbol: shares}`` shape (several readers
  depend on it), so prices can never be merged into that file;
* the MANUAL-save sidecar ``operator_holdings.json`` gains ``entry_prices`` plus
  ``entry_prices_source: operator_fill``, ``entry_prices_semantics:
  operator_weighted_cost`` and ``entry_prices_input_at``;
* a save with no prices writes NONE of those keys (byte-comparable to a pre-Phase-A file);
* malformed values are a 422 and leave the archive untouched;
* ``GET /api/holdings`` returns the key only when the sidecar has it;
* the DEPLOY path (``run_dir`` pinned) never writes the sidecar, so it can never carry a
  cost basis.

Phase B (feeding this into ``position_lifecycle`` exits) is deliberately NOT implemented
here: it changes trading behaviour and therefore needs its own Rule 9 ablation.

Everything is offline: ``temp_workspace`` keeps every writable path under the OS temp root
(the package-wide autouse fixture in ``conftest.py`` is defence in depth) and no test reads
real market data or touches the network.
"""

import json
import math
import os
import shutil
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

_WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(os.path.dirname(_WEB_DIR))
for _p in (_WEB_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from execution_service import ExecutionService
from server import create_app
from storage import (
    ENTRY_COST_BASIS_FIELD,
    ENTRY_COST_BASIS_SOURCE_DATE_FIELD,
    ENTRY_COST_BASIS_SOURCE_FIELD,
    ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
    ENTRY_PRICES_BACKFILL_MAX_SESSIONS,
    ENTRY_PRICES_FIELD,
    ENTRY_PRICES_INPUT_AT_FIELD,
    ENTRY_PRICES_SEMANTICS_FIELD,
    ENTRY_PRICES_SEMANTICS_OPERATOR_WEIGHTED_COST,
    ENTRY_PRICES_SOURCE_DATE_FIELD,
    ENTRY_PRICES_SOURCE_FIELD,
    ENTRY_PRICES_SOURCE_OPERATOR_FILL,
    OPERATOR_HOLDINGS_FILENAME,
    StorageManager,
)

_STRATEGY = "chan_four_state_blend"
_UNIVERSE = "china_a_shares"
_DATE = "2026-11-30"


@pytest.fixture
def temp_workspace():
    """Hermetic workspace (the package-wide autouse fixture is defence in depth)."""
    temp_dir = tempfile.mkdtemp()
    data_dir = os.path.join(temp_dir, "data")
    archive_dir = os.path.join(temp_dir, "runs")
    cache_dir = os.path.join(temp_dir, "duckdb_cache")
    settings_dir = os.path.join(temp_dir, "settings")
    for directory in (data_dir, archive_dir, cache_dir, settings_dir):
        os.makedirs(directory, exist_ok=True)

    storage = StorageManager(
        repo_root=_REPO_ROOT,
        data_dir=data_dir,
        archive_dir=archive_dir,
        cache_dir=cache_dir,
        settings_dir=settings_dir,
    )
    yield storage, temp_dir
    shutil.rmtree(temp_dir, ignore_errors=True)


@pytest.fixture
def client(temp_workspace):
    storage, _ = temp_workspace
    return TestClient(create_app(storage))


def _date_dir(storage: StorageManager) -> str:
    return storage.get_run_dir(
        _STRATEGY, _UNIVERSE, _DATE, prefer_existing=True
    )


def _read_json(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _sidecar_path(storage: StorageManager) -> str:
    return os.path.join(_date_dir(storage), OPERATOR_HOLDINGS_FILENAME)


# ---------------------------------------------------------------------------
# 1. POST with prices: sidecar gains provenance, holdings.json keeps its shape
# ---------------------------------------------------------------------------
def test_post_with_entry_prices_records_sidecar_and_keeps_holdings_shape(client, temp_workspace):
    storage, _ = temp_workspace
    book = {"600519.SH": 200, "601318.SH": 300}
    payload = {
        "holdings": book,
        "date": _DATE,
        "strategy_key": _STRATEGY,
        "universe_key": _UNIVERSE,
        "entry_prices": {"600519.SH": 1512.35, "601318.SH": 48.10},
    }

    res = client.post("/api/holdings", json=payload)
    assert res.status_code == 200, res.text

    # `holdings.json` is STILL the pure share map -- prices live nowhere near it.
    assert _read_json(os.path.join(_date_dir(storage), "holdings.json")) == book

    sidecar = _read_json(_sidecar_path(storage))
    assert sidecar["holdings"] == book
    assert sidecar[ENTRY_PRICES_FIELD] == {"600519.SH": 1512.35, "601318.SH": 48.10}
    assert sidecar[ENTRY_PRICES_SOURCE_FIELD] == ENTRY_PRICES_SOURCE_OPERATOR_FILL
    assert (
        sidecar[ENTRY_PRICES_SEMANTICS_FIELD]
        == ENTRY_PRICES_SEMANTICS_OPERATOR_WEIGHTED_COST
    )
    assert sidecar[ENTRY_PRICES_INPUT_AT_FIELD]  # ISO timestamp, present but not pinned


# ---------------------------------------------------------------------------
# 2. POST without prices: no empty dict, no provenance keys
# ---------------------------------------------------------------------------
def test_post_without_entry_prices_writes_no_provenance_keys(client, temp_workspace):
    storage, _ = temp_workspace
    res = client.post(
        "/api/holdings",
        json={
            "holdings": {"600519.SH": 200},
            "date": _DATE,
            "strategy_key": _STRATEGY,
            "universe_key": _UNIVERSE,
        },
    )
    assert res.status_code == 200, res.text

    sidecar = _read_json(_sidecar_path(storage))
    assert sidecar == {
        "saved_at": sidecar["saved_at"],
        "source": "operator_manual_correction",
        "holdings": {"600519.SH": 200},
    }
    for key in (
        ENTRY_PRICES_FIELD,
        ENTRY_PRICES_SOURCE_FIELD,
        ENTRY_PRICES_SEMANTICS_FIELD,
        ENTRY_PRICES_INPUT_AT_FIELD,
    ):
        assert key not in sidecar


# ---------------------------------------------------------------------------
# 3. Malformed values: 422 and nothing written
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_value",
    [-1.0, 0.0, math.nan, math.inf, "12.5", "abc", True, None],
    ids=["negative", "zero", "nan", "inf", "numeric_string", "text", "bool", "null"],
)
def test_invalid_entry_prices_are_rejected_without_writing(client, temp_workspace, bad_value):
    storage, _ = temp_workspace
    # Raw JSON on purpose: httpx refuses to serialise NaN/Infinity from a Python float, while
    # a real client can still send those literals -- and the server must reject them (422).
    body = json.dumps(
        {
            "holdings": {"600519.SH": 200},
            "date": _DATE,
            "strategy_key": _STRATEGY,
            "universe_key": _UNIVERSE,
            "entry_prices": {"600519.SH": bad_value},
        },
        allow_nan=True,
    )
    res = client.post(
        "/api/holdings", content=body, headers={"Content-Type": "application/json"}
    )
    assert res.status_code == 422, res.text
    assert not os.path.exists(_sidecar_path(storage))
    assert not os.path.exists(os.path.join(_date_dir(storage), "holdings.json"))


def test_non_mapping_entry_prices_are_rejected(client, temp_workspace):
    storage, _ = temp_workspace
    res = client.post(
        "/api/holdings",
        json={
            "holdings": {"600519.SH": 200},
            "date": _DATE,
            "strategy_key": _STRATEGY,
            "universe_key": _UNIVERSE,
            "entry_prices": [1512.35],
        },
    )
    assert res.status_code == 422, res.text
    assert not os.path.exists(_sidecar_path(storage))


# ---------------------------------------------------------------------------
# 4. GET fill-back: present only when the sidecar carries it
# ---------------------------------------------------------------------------
def test_get_holdings_returns_entry_prices_from_sidecar(client, temp_workspace):
    storage, _ = temp_workspace
    client.post(
        "/api/holdings",
        json={
            "holdings": {"600519.SH": 200},
            "date": _DATE,
            "strategy_key": _STRATEGY,
            "universe_key": _UNIVERSE,
            "entry_prices": {"600519.SH": 1512.35},
        },
    )

    res = client.get(
        f"/api/holdings?date={_DATE}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    )
    assert res.status_code == 200
    # (Phase A carry-over, 2026-11-30) The response now names WHERE the values came from.
    # A same-session sidecar is the honest answer here: the source date IS this date.
    assert res.json() == {
        "600519.SH": 200,
        "entry_prices": {"600519.SH": 1512.35},
        "entry_prices_source_date": _DATE,
    }


def test_get_holdings_omits_entry_prices_without_sidecar_key(client, temp_workspace):
    client.post(
        "/api/holdings",
        json={
            "holdings": {"600519.SH": 200},
            "date": _DATE,
            "strategy_key": _STRATEGY,
            "universe_key": _UNIVERSE,
        },
    )

    res = client.get(
        f"/api/holdings?date={_DATE}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    )
    assert res.status_code == 200
    assert res.json() == {"600519.SH": 200}
    assert "entry_prices" not in res.json()


# ---------------------------------------------------------------------------
# 5. Deploy path never writes the sidecar, so it can never carry a cost basis
# ---------------------------------------------------------------------------
def test_deploy_path_save_writes_no_sidecar_and_no_prices(temp_workspace):
    storage, _ = temp_workspace
    run_dir = os.path.join(
        storage.archive_dir, _STRATEGY, _UNIVERSE, _DATE, "093000"
    )
    os.makedirs(run_dir, exist_ok=True)

    storage.save_holdings(
        {"600519.SH": 200},
        date_str=_DATE,
        strategy_key=_STRATEGY,
        universe_key=_UNIVERSE,
        run_dir=run_dir,
        entry_prices={"600519.SH": 1512.35},
    )

    assert _read_json(os.path.join(run_dir, "holdings.json")) == {"600519.SH": 200}
    assert not os.path.exists(os.path.join(run_dir, OPERATOR_HOLDINGS_FILENAME))
    assert not os.path.exists(_sidecar_path(storage))


def test_deploy_path_reads_no_operator_cost_basis(temp_workspace):
    """The walk only ever sees a MANUAL sidecar; a deploy-only dir has none."""
    storage, _ = temp_workspace
    run_dir = os.path.join(
        storage.archive_dir, _STRATEGY, _UNIVERSE, _DATE, "093000"
    )
    os.makedirs(run_dir, exist_ok=True)
    storage.save_holdings(
        {"600519.SH": 200},
        date_str=_DATE,
        strategy_key=_STRATEGY,
        universe_key=_UNIVERSE,
        run_dir=run_dir,
        entry_prices={"600519.SH": 1512.35},
    )

    assert storage.operator_entry_prices_for_run_dir(run_dir) is None


# ---------------------------------------------------------------------------
# 6. Stage-2 account_state: additive `entry_cost_basis`, engine `entry_prices` intact
# ---------------------------------------------------------------------------
def test_install_entry_cost_basis_does_not_overwrite_engine_entry_prices(temp_workspace):
    storage, _ = temp_workspace
    run_dir = os.path.join(
        storage.archive_dir, _STRATEGY, _UNIVERSE, _DATE, "093000"
    )
    os.makedirs(run_dir, exist_ok=True)
    state_path = os.path.join(run_dir, "account_state.json")
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump({"entry_prices": {"600519.SH": 1500.00}}, fh, indent=2)

    ExecutionService(storage)._install_entry_cost_basis(
        state_path, {"600519.SH": 1512.35}
    )

    state = _read_json(state_path)
    # The engine's rolling reference price is NEVER overwritten by the operator's cost.
    assert state["entry_prices"] == {"600519.SH": 1500.00}
    assert state[ENTRY_COST_BASIS_FIELD] == {"600519.SH": 1512.35}
    assert state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL


def test_entry_cost_basis_mismatch_reports_only_diverging_shared_symbols():
    state = {
        ENTRY_COST_BASIS_FIELD: {"A": 10.0, "B": 20.0, "ONLY_OPERATOR": 5.0},
        # The ticket's face `entry_prices`: A agrees, B diverges, ONLY_TICKET is unshared.
        "entry_prices": {"A": 10.0, "B": 22.0, "ONLY_TICKET": 7.0},
    }

    mismatch = ExecutionService._entry_cost_basis_mismatch(state)
    assert set(mismatch) == {"B"}
    assert mismatch["B"]["ticket"] == 22.0
    assert mismatch["B"]["operator"] == 20.0
    assert mismatch["B"]["diff_pct"] == pytest.approx((20.0 - 22.0) / 22.0 * 100.0)


def test_entry_cost_basis_mismatch_absent_without_basis():
    assert ExecutionService._entry_cost_basis_mismatch(None) == {}
    assert ExecutionService._entry_cost_basis_mismatch({"entry_prices": {"A": 1.0}}) == {}


# ---------------------------------------------------------------------------
# 7. (Phase A carry-over, 2026-11-30) Bounded cross-session carry-over + source date
# ---------------------------------------------------------------------------
# What the operator hit in live use: the weighted cost is typed ONCE into the panel; Stage 2
# never writes `operator_holdings.json` (that is the iron rule -- a deploy seed must not
# masquerade as a human assertion), so the NEXT trading day's dated directory has no sidecar.
# A session-local read then returned None, which blanked the 加权成交价 column on screen and
# dropped `entry_cost_basis` from `account_state.json`.
#
# The fix is a BOUNDED walk back over earlier SESSION DIRECTORIES (ISO date names sort
# lexicographically -- no market calendar is consulted) with the winning date disclosed as
# `entry_prices_source_date`.  Bounded because a stale basis presented as current is worse than
# a blank column: blank is visibly "not filled in".
_LATER_DATE = "2026-11-30"
_MIDDLE_DATE = "2026-11-27"
_EARLIEST_DATE = "2026-11-26"

_CARRIED_BOOK = {
    "600519.SH": 200,
    "601318.SH": 300,
    "600036.SH": 400,
    "000001.SZ": 500,
    "300750.SZ": 600,
}
_CARRIED_PRICES = {
    "600519.SH": 1512.35,
    "601318.SH": 48.10,
    "600036.SH": 36.42,
    "000001.SZ": 11.85,
    "300750.SZ": 182.40,
}


def _session_dir(storage: StorageManager, date_str: str) -> str:
    return os.path.join(storage.archive_dir, _STRATEGY, _UNIVERSE, date_str)


def _write_session_book(storage: StorageManager, date_str: str, book: dict) -> None:
    """A dated dir that any reader recognises as a session (`holdings.json` present)."""
    date_dir = _session_dir(storage, date_str)
    os.makedirs(date_dir, exist_ok=True)
    with open(os.path.join(date_dir, "holdings.json"), "w", encoding="utf-8") as fh:
        json.dump(book, fh)


def _write_session_sidecar(storage: StorageManager, date_str: str, prices: dict) -> None:
    """The MANUAL-save sidecar, exactly the shape `save_holdings` writes for a cost basis."""
    date_dir = _session_dir(storage, date_str)
    os.makedirs(date_dir, exist_ok=True)
    with open(os.path.join(date_dir, OPERATOR_HOLDINGS_FILENAME), "w", encoding="utf-8") as fh:
        json.dump(
            {
                "saved_at": f"{date_str}T09:30:00",
                "source": "operator_manual_correction",
                "holdings": dict(_CARRIED_BOOK),
                ENTRY_PRICES_FIELD: dict(prices),
                ENTRY_PRICES_SOURCE_FIELD: ENTRY_PRICES_SOURCE_OPERATOR_FILL,
                ENTRY_PRICES_SEMANTICS_FIELD: ENTRY_PRICES_SEMANTICS_OPERATOR_WEIGHTED_COST,
                ENTRY_PRICES_INPUT_AT_FIELD: f"{date_str}T09:31:00",
            },
            fh,
        )


def test_entry_prices_carry_over_from_the_earliest_session_and_name_that_date(
    client, temp_workspace
):
    """PROBE: 3 dated dirs, only the OLDEST carries a sidecar.

    Before the fix `get_operator_entry_prices` only ever read the REQUESTED date, so the
    middle/ newest sessions returned None and `GET /api/holdings` had no `entry_prices` key at
    all.  After it, the target date returns the carried map AND says it came from
    `_EARLIEST_DATE` -- never from `_LATER_DATE`, which would disguise a carried value as a
    same-day entry.
    """
    storage, _ = temp_workspace
    _write_session_sidecar(storage, _EARLIEST_DATE, _CARRIED_PRICES)
    _write_session_book(storage, _MIDDLE_DATE, dict(_CARRIED_BOOK))
    _write_session_book(storage, _LATER_DATE, dict(_CARRIED_BOOK))

    prices, source_date = storage.get_operator_entry_prices_with_source(
        _LATER_DATE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert prices == _CARRIED_PRICES  # 5 symbols, not a truncated / empty map
    assert source_date == _EARLIEST_DATE

    # The legacy accessor (what Stage 2 and the book readers call) carries the same value.
    assert (
        storage.get_operator_entry_prices(
            _LATER_DATE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
        )
        == _CARRIED_PRICES
    )

    res = client.get(
        f"/api/holdings?date={_LATER_DATE}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    )
    assert res.status_code == 200
    body = res.json()
    assert body[ENTRY_PRICES_FIELD] == _CARRIED_PRICES
    # The carried value is ATTRIBUTED, not re-dated: this is the whole point of the field.
    assert body[ENTRY_PRICES_SOURCE_DATE_FIELD] == _EARLIEST_DATE
    assert body[ENTRY_PRICES_SOURCE_DATE_FIELD] != _LATER_DATE


def test_entry_prices_carry_over_works_before_the_new_session_dir_exists(
    client, temp_workspace
):
    """A fresh morning: today's dated dir does not exist yet, yesterday's sidecar does.

    The panel must still show the entered costs.  The addressing therefore synthesises the
    dated path when it is absent, then starts the same bounded walk from its session root.
    """
    storage, _ = temp_workspace
    _write_session_sidecar(storage, _MIDDLE_DATE, _CARRIED_PRICES)

    prices, source_date = storage.get_operator_entry_prices_with_source(
        _LATER_DATE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert prices == _CARRIED_PRICES
    assert source_date == _MIDDLE_DATE
    assert not os.path.isdir(_session_dir(storage, _LATER_DATE))


def test_entry_prices_stop_after_the_bounded_number_of_sessions(temp_workspace):
    """More than `ENTRY_PRICES_BACKFILL_MAX_SESSIONS` earlier sessions apart => empty.

    The walk examines at most that many earlier dated dirs; the sidecar (six sessions back) is
    beyond the bound, so nothing is returned.  An unbounded walk would resurrect a stale basis.
    """
    storage, _ = temp_workspace
    # Five sidecar-less sessions immediately before the target, then the sidecar one further
    # back (position 6 from the target) -- i.e. strictly outside the bound.
    gap_dates = ["2026-11-27", "2026-11-26", "2026-11-25", "2026-11-24", "2026-11-23"]
    for date_str in gap_dates:
        _write_session_book(storage, date_str, dict(_CARRIED_BOOK))
    _write_session_sidecar(storage, "2026-11-20", _CARRIED_PRICES)
    _write_session_book(storage, _LATER_DATE, dict(_CARRIED_BOOK))

    assert len(gap_dates) == ENTRY_PRICES_BACKFILL_MAX_SESSIONS

    prices, source_date = storage.get_operator_entry_prices_with_source(
        _LATER_DATE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert prices is None
    assert source_date is None
    assert (
        storage.get_operator_entry_prices(
            _LATER_DATE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
        )
        is None
    )

    res = TestClient(create_app(storage)).get(
        f"/api/holdings?date={_LATER_DATE}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    )
    assert res.status_code == 200
    assert ENTRY_PRICES_FIELD not in res.json()
    assert ENTRY_PRICES_SOURCE_DATE_FIELD not in res.json()


def test_entry_prices_inside_the_bound_are_found_with_the_exact_source_date(temp_workspace):
    """The same six-session fixture, one day closer: the sidecar is now WITHIN the bound."""
    storage, _ = temp_workspace
    for date_str in ["2026-11-27", "2026-11-26", "2026-11-25", "2026-11-24"]:
        _write_session_book(storage, date_str, dict(_CARRIED_BOOK))
    _write_session_sidecar(storage, "2026-11-23", _CARRIED_PRICES)
    _write_session_book(storage, _LATER_DATE, dict(_CARRIED_BOOK))

    prices, source_date = storage.get_operator_entry_prices_with_source(
        _LATER_DATE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert prices == _CARRIED_PRICES
    assert source_date == "2026-11-23"


def test_same_session_sidecar_wins_and_no_backfill_is_attempted(temp_workspace):
    """A same-day sidecar outranks the older one, and its source date IS this date."""
    storage, _ = temp_workspace
    _write_session_sidecar(storage, _MIDDLE_DATE, {"600519.SH": 999.99})
    _write_session_sidecar(storage, _LATER_DATE, {"600519.SH": 1512.35})
    _write_session_book(storage, _LATER_DATE, dict(_CARRIED_BOOK))

    prices, source_date = storage.get_operator_entry_prices_with_source(
        _LATER_DATE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert prices == {"600519.SH": 1512.35}
    assert source_date == _LATER_DATE

    # An explicit instance dir for the same session resolves to that session, not to the older
    # one (the walk is per-SESSION, and the requested session already has a sidecar).
    instance_dir = os.path.join(_session_dir(storage, _LATER_DATE), "093000")
    os.makedirs(instance_dir, exist_ok=True)
    assert storage.operator_entry_prices_with_source_for_run_dir(instance_dir) == (
        {"600519.SH": 1512.35},
        _LATER_DATE,
    )


def test_carried_basis_is_stamped_with_its_source_date_in_account_state(temp_workspace):
    """`entry_cost_basis_source_date` records the day the carried value was entered on.

    Three claims, in one round-trip:
      1. Stage 2's sidecar reader returns the carried prices AND their origin date;
      2. `_install_entry_cost_basis` writes `entry_cost_basis_source_date` beside the map;
      3. the engine's own `entry_prices` map is still never overwritten (pre-existing rule).
    """
    storage, _ = temp_workspace
    _write_session_sidecar(storage, _EARLIEST_DATE, _CARRIED_PRICES)
    _write_session_book(storage, _LATER_DATE, dict(_CARRIED_BOOK))
    run_dir = os.path.join(_session_dir(storage, _LATER_DATE), "093000")
    os.makedirs(run_dir, exist_ok=True)
    state_path = os.path.join(run_dir, "account_state.json")
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump({"entry_prices": {"600519.SH": 1500.00}}, fh, indent=2)

    service = ExecutionService(storage)
    prices, source_date = service._entry_cost_basis_and_source_from_sidecar(run_dir)
    assert prices == _CARRIED_PRICES
    assert source_date == _EARLIEST_DATE

    service._install_entry_cost_basis(state_path, prices, source_date=source_date)

    state = _read_json(state_path)
    assert state[ENTRY_COST_BASIS_FIELD] == _CARRIED_PRICES
    assert state[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
    assert state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] == _EARLIEST_DATE
    assert state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] != _LATER_DATE
    # Untouched engine reference: carry-over may never be confused with (or replace) it.
    assert state["entry_prices"] == {"600519.SH": 1500.00}


def test_install_entry_cost_basis_without_source_date_keeps_the_old_key_set(temp_workspace):
    """Omitting `source_date` writes exactly the pre-carry-over keys (no empty/new key)."""
    storage, _ = temp_workspace
    state_path = os.path.join(storage.archive_dir, "account_state.json")
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump({"entry_prices": {}}, fh, indent=2)

    ExecutionService(storage)._install_entry_cost_basis(state_path, {"600519.SH": 10.0})

    assert ENTRY_COST_BASIS_SOURCE_DATE_FIELD not in _read_json(state_path)


# ---------------------------------------------------------------------------
# 7. Med #9 & Med #11: explicit `{}` clear + atomic `_save_json`
# ---------------------------------------------------------------------------
def test_explicit_empty_entry_prices_marks_cleared_and_blocks_resurrection(
    client, temp_workspace
):
    """Posting `entry_prices: {}` writes `entry_prices_cleared: True` and stops cross-day resurrection."""
    from storage import ENTRY_PRICES_CLEARED_FIELD

    storage, _ = temp_workspace
    book = {"600519.SH": 200}
    # Day 1: operator enters cost and Stage 2 persists it into account_state.
    res1 = client.post(
        "/api/holdings",
        json={
            "holdings": book,
            "date": "2026-11-27",
            "strategy_key": _STRATEGY,
            "universe_key": _UNIVERSE,
            "entry_prices": {"600519.SH": 1512.35},
        },
    )
    assert res1.status_code == 200
    d1_dir = storage.get_run_dir(_STRATEGY, _UNIVERSE, "2026-11-27", prefer_existing=True)
    storage._save_json(
        os.path.join(d1_dir, "account_state.json"),
        {
            "as_of_date": "2026-11-27",
            "entry_prices": {"600519.SH": 1500.0},
            ENTRY_COST_BASIS_FIELD: {"600519.SH": 1512.35},
            ENTRY_COST_BASIS_SOURCE_FIELD: ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        },
    )

    # Day 2: operator explicitly clears all entry prices (`entry_prices: {}`).
    res2 = client.post(
        "/api/holdings",
        json={
            "holdings": book,
            "date": _DATE,
            "strategy_key": _STRATEGY,
            "universe_key": _UNIVERSE,
            "entry_prices": {},
        },
    )
    assert res2.status_code == 200
    sidecar = _read_json(_sidecar_path(storage))
    assert sidecar.get(ENTRY_PRICES_CLEARED_FIELD) is True
    assert ENTRY_PRICES_FIELD not in sidecar
    assert sidecar.get(ENTRY_PRICES_INPUT_AT_FIELD)

    # Same day AND next day must NOT resurrect Day 1's 1512.35!
    for check_date in (_DATE, "2026-12-01"):
        got = client.get(
            f"/api/holdings?date={check_date}&strategy={_STRATEGY}&universe={_UNIVERSE}"
        ).json()
        assert ENTRY_PRICES_FIELD not in got, check_date


def test_atomic_save_json_preserves_existing_file_on_write_error(temp_workspace, monkeypatch):
    """Med #9: a mid-write failure in `_save_json` leaves the existing target file intact and cleans `.tmp`."""
    storage, temp_dir = temp_workspace
    target = os.path.join(temp_dir, "atomic_target.json")
    original = {"holdings": {"600519.SH": 200}, "version": 1}
    storage._save_json(target, original)

    def _fail_dump(*args, **kwargs):
        raise OSError("simulated disk full during json.dump")

    monkeypatch.setattr(json, "dump", _fail_dump)
    with pytest.raises(OSError, match="simulated disk full"):
        storage._save_json(target, {"holdings": {"600519.SH": 999}, "version": 2})

    assert _read_json(target) == original
    leftover_tmps = [f for f in os.listdir(temp_dir) if f.endswith(".tmp")]
    assert leftover_tmps == []
