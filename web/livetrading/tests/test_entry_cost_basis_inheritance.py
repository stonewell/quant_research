"""State-inheritance contract for the operator's 加权成交价 (weighted cost basis).

OPERATOR RULE (2026-12-01): 「成本如果 operator 不改，就不应该发生变化」.  The weighted cost is
typed ONCE into the holdings panel; every later session must therefore READ it out of the
previous round's ``account_state.entry_cost_basis`` -- the same chain ``entry_prices`` /
``holding_bars`` / ``lifecycle_states`` already follow -- instead of depending on a bounded
sidecar walk that expires after ``ENTRY_PRICES_BACKFILL_MAX_SESSIONS`` sessions.

READ PRECEDENCE (``StorageManager.resolve_entry_cost_basis``):
1. this session's ``operator_holdings.json.entry_prices`` -> ``operator_fill`` (returned
   verbatim, merged OVER anything inherited);
2. the nearest EARLIER round whose ``account_state`` carries ``entry_cost_basis`` ->
   ``prior_state`` (UNBOUNDED in time -- no day boundary, holiday or deploy drops it);
3. the bounded sidecar walk -> ``sidecar_backfill`` (LAST RESORT, only when the state chain is
   missing or broken: a restored archive, or rounds that predate the basis keys).

Inherited values are restricted to symbols this session still holds AND held on the previous
session, which is what makes a full liquidation clear the number and a re-entry start blank
(the engine's reference price is then disclosed as ``entry_price_approx``).

ROOT CAUSE THIS FILE ALSO RECORDS (diagnosed first -- Rule 10 discriminating probes)
------------------------------------------------------------------------------------
The reported symptom (加权成交价 empty on the first screen while
``.../2026-11-30/operator_holdings.json`` carries the five entry prices) was NOT a backend
addressing failure:

* H1 "bare request": ``GET /api/holdings`` with no date/strategy/universe returns ``{}``
  because there is no session to address.  Pinned below: it must keep NOT inventing one.
* H2 "target date dir absent": the backend ALREADY synthesises ``<...>/2026-12-01`` and walks
  back to 11-30, source date disclosed.  Pinned below -- H2 does NOT hold.
* H3 "flat dir ordering": the flat ``<date>/`` dir is already the FIRST candidate when it is
  the addressed session.  Pinned below -- H3 does NOT hold.

The real cause was the FIRST-SCREEN PAINT PATH: ``handleDateSelected`` takes the
``/api/runs/previous`` carry-over arm when today's dated dir does not exist, and that arm
repainted the table from ``state.entryPrices`` -- ``{}``, because only ``loadHoldings`` used to
fill that cache and the arm returned before ever calling it.  ``app.js`` now seeds the cache
(``syncEntryPricesForPanel``) before every first-screen repaint; the contract test at the end
of this file pins that ordering.

100% offline: every path is under the OS temp root (the package-wide autouse fixture is
defence in depth); no network, no real market data.
"""

import json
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

from server import create_app  # noqa: E402
from storage import (  # noqa: E402
    ENTRY_COST_BASIS_FIELD,
    ENTRY_COST_BASIS_SOURCE_DATE_FIELD,
    ENTRY_COST_BASIS_SOURCE_FIELD,
    ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
    ENTRY_COST_BASIS_SOURCE_PRIOR_STATE,
    ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL,
    ENTRY_PRICE_APPROX_FIELD,
    ENTRY_PRICE_REFERENCE_FIELD,
    ENTRY_PRICES_BACKFILL_MAX_SESSIONS,
    ENTRY_PRICES_FIELD,
    ENTRY_PRICES_SOURCE_DATE_FIELD,
    OPERATOR_HOLDINGS_FILENAME,
    StorageManager,
)

_STRATEGY = "chan_four_state_blend"
_UNIVERSE = "custom_astock_202609_20_new"
_DAY_ONE = "2026-11-26"
_DAY_TWO = "2026-11-27"
_DAY_THREE = "2026-11-30"
_ABSENT_DAY = "2026-12-01"

_PRICES = {
    "300394.SZ": 148.247,
    "600660.SH": 53.834,
    "600900.SH": 27.825,
    "601728.SH": 5.113,
    "601919.SH": 17.996,
}
_BOOK = {
    "300394.SZ": 200,
    "600660.SH": 600,
    "600900.SH": 400,
    "601728.SH": 400,
    "601919.SH": 2200,
}


@pytest.fixture
def workspace():
    """Hermetic archive layout (the package-wide autouse fixture is defence in depth)."""
    temp_dir = tempfile.mkdtemp()
    storage = StorageManager(
        repo_root=_REPO_ROOT,
        data_dir=os.path.join(temp_dir, "data"),
        archive_dir=os.path.join(temp_dir, "runs"),
        cache_dir=os.path.join(temp_dir, "cache"),
        settings_dir=os.path.join(temp_dir, "settings"),
    )
    yield storage
    shutil.rmtree(temp_dir, ignore_errors=True)


def _session_dir(storage: StorageManager, date_str: str) -> str:
    return os.path.join(storage.archive_dir, _STRATEGY, _UNIVERSE, date_str)


def _write_json(path: str, payload) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)


def _write_book(storage: StorageManager, date_str: str, book: dict, instance=None) -> str:
    """A dated dir (or one instance dir of it) carrying the round's post-trade book."""
    base = _session_dir(storage, date_str)
    target = os.path.join(base, instance) if instance else base
    _write_json(os.path.join(target, "post_holdings.json"), book)
    _write_json(
        os.path.join(target, "post_holdings.meta.json"),
        {"as_of": date_str, "complete": True, "n_symbols": len(book), "source": "ticket"},
    )
    return target


def _write_sidecar(storage: StorageManager, date_str: str, prices: dict, book=None) -> None:
    """The MANUAL-save sidecar, exactly the shape `save_holdings` writes."""
    _write_json(
        os.path.join(_session_dir(storage, date_str), OPERATOR_HOLDINGS_FILENAME),
        {
            "saved_at": f"{date_str}T16:33:44",
            "source": "operator_manual_correction",
            "holdings": dict(book if book is not None else _BOOK),
            ENTRY_PRICES_FIELD: dict(prices),
            "entry_prices_source": ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
            "entry_prices_semantics": "operator_weighted_cost",
            "entry_prices_input_at": f"{date_str}T16:33:44",
        },
    )


def _write_round_state(
    storage: StorageManager,
    date_str: str,
    *,
    basis=None,
    source=None,
    source_date=None,
    reference=None,
    instance=None,
) -> str:
    """A round's `account_state.json` (what Stage 2 writes), optionally with the basis keys."""
    state = {
        "as_of_date": date_str,
        "entry_prices": dict(reference or {}),
        "holding_bars": {},
        "lifecycle_states": {},
    }
    if basis is not None:
        state[ENTRY_COST_BASIS_FIELD] = dict(basis)
        state[ENTRY_COST_BASIS_SOURCE_FIELD] = source or ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
        if source_date:
            state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] = source_date
    base = _session_dir(storage, date_str)
    target = os.path.join(base, instance) if instance else base
    _write_json(os.path.join(target, "account_state.json"), state)
    return target


# ---------------------------------------------------------------------------
# 1. H1 probe: a bare `GET /api/holdings` addresses NO session -- and says so
# ---------------------------------------------------------------------------
# Recorded behaviour, BEFORE and AFTER this change: the bare request returns `{}` and no
# `entry_prices` key.  That is deliberately NOT "fixed" on the backend: with no date, no
# strategy and no universe there is no book to attach a cost to, so inventing "the latest
# session somewhere in the archive" would report an operator basis for an unknown book.
# The actual fix on that arm is the frontend: it resolves the remembered strategy/universe/date
# first (`restoreSessionState` + `/api/config.default_date`) and only then requests.
def test_bare_holdings_request_returns_no_basis_and_invents_no_session(workspace):
    storage = workspace
    _write_book(storage, _DAY_THREE, _BOOK)
    _write_sidecar(storage, _DAY_THREE, _PRICES)
    client = TestClient(create_app(storage))

    res = client.get("/api/holdings")
    assert res.status_code == 200
    assert res.json() == {}
    assert ENTRY_PRICES_FIELD not in res.json()
    assert storage.get_operator_entry_prices_with_source(None, None, None) == (None, None)

    # Keys are what make the SAME archive resolvable -- and the source date is 11-30, never
    # "today", so a carried basis can never be read as a same-day entry.
    dated = client.get(
        f"/api/holdings?date={_ABSENT_DAY}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    ).json()
    assert dated[ENTRY_PRICES_FIELD] == _PRICES
    assert dated[ENTRY_PRICES_SOURCE_DATE_FIELD] == _DAY_THREE
    assert dated[ENTRY_PRICES_SOURCE_DATE_FIELD] != _ABSENT_DAY


# ---------------------------------------------------------------------------
# 2. H2 probe: the requested dated dir does not exist
# ---------------------------------------------------------------------------
# H2 claims the backend returns nothing for 2026-12-01 because that directory is missing.
# It does not: the path is synthesised and the walk starts from its session root.
def test_absent_target_date_dir_still_resolves_the_previous_session(workspace):
    storage = workspace
    _write_book(storage, _DAY_THREE, _BOOK)
    _write_sidecar(storage, _DAY_THREE, _PRICES)
    assert not os.path.isdir(_session_dir(storage, _ABSENT_DAY))

    prices, source_date = storage.get_operator_entry_prices_with_source(
        _ABSENT_DAY, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert prices == _PRICES
    assert source_date == _DAY_THREE

    body = TestClient(create_app(storage)).get(
        f"/api/holdings?date={_ABSENT_DAY}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    ).json()
    assert body[ENTRY_PRICES_FIELD] == _PRICES
    assert body[ENTRY_PRICES_SOURCE_DATE_FIELD] == _DAY_THREE


# ---------------------------------------------------------------------------
# 3. H3 probe: flat `<date>/` sidecar vs the session's instance dirs
# ---------------------------------------------------------------------------
# The operator's sidecar lives in the FLAT `2026-11-30/` dir while four `HHMMSS` instances sit
# beside it.  The walk must consult the flat dir for that session -- and it does; the flat dir
# is candidate #1 whenever the addressed dir IS the dated dir, and it stays reachable (last)
# when the addressed dir is an instance.
def test_flat_date_dir_sidecar_is_first_for_the_session_and_reachable_from_an_instance(workspace):
    storage = workspace
    flat = _write_book(storage, _DAY_THREE, _BOOK)
    for instance in ("130136", "144957", "145159", "163346"):
        _write_book(storage, _DAY_THREE, _BOOK, instance=instance)
    _write_sidecar(storage, _DAY_THREE, _PRICES)

    candidates = storage._operator_sidecar_candidate_dirs(flat)
    assert os.path.abspath(candidates[0]) == os.path.abspath(flat)

    instance_candidates = storage._operator_sidecar_candidate_dirs(
        os.path.join(flat, "163346")
    )
    assert os.path.abspath(instance_candidates[-1]) == os.path.abspath(flat)
    assert storage._entry_prices_in_session(os.path.join(flat, "163346")) == (
        _PRICES,
        _DAY_THREE,
    )


# ---------------------------------------------------------------------------
# 4. THE CONTRACT: three consecutive sessions, ONE operator entry, one unchanged cost
# ---------------------------------------------------------------------------
def test_three_consecutive_sessions_inherit_one_unchanged_basis(workspace):
    """Day 1 has the sidecar; days 2 and 3 have none -- all three report the same numbers.

    The PROBE is the `entry_cost_basis_source` label: `operator_fill` on day 1 (the sidecar is
    there) and `prior_state` on days 2/3 (read out of the previous round's `account_state`).
    Before the change days 2/3 only read sidecars, so they returned None as soon as the
    five-session bound expired; the source date is still day 1, so an inherited number can
    never be presented as a fresh entry.
    """
    storage = workspace
    _write_book(storage, _DAY_ONE, _BOOK)
    _write_sidecar(storage, _DAY_ONE, _PRICES)
    _write_round_state(
        storage,
        _DAY_ONE,
        basis=_PRICES,
        source=ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        source_date=_DAY_ONE,
        reference=_PRICES,
    )
    _write_book(storage, _DAY_TWO, _BOOK)
    _write_round_state(storage, _DAY_TWO, reference=_PRICES)  # no basis keys
    _write_book(storage, _DAY_THREE, _BOOK)
    _write_round_state(storage, _DAY_THREE, reference=_PRICES)

    client = TestClient(create_app(storage))
    for date_str, expected_source in (
        (_DAY_ONE, ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL),
        (_DAY_TWO, ENTRY_COST_BASIS_SOURCE_PRIOR_STATE),
        (_DAY_THREE, ENTRY_COST_BASIS_SOURCE_PRIOR_STATE),
    ):
        resolved = storage.resolve_entry_cost_basis(
            date_str, strategy_key=_STRATEGY, universe_key=_UNIVERSE
        )
        assert resolved[ENTRY_PRICES_FIELD] == _PRICES, date_str
        assert resolved[ENTRY_COST_BASIS_SOURCE_FIELD] == expected_source, date_str
        # The DAY THE NUMBER WAS TYPED, never the requested date.
        assert resolved[ENTRY_PRICES_SOURCE_DATE_FIELD] == _DAY_ONE, date_str

        body = client.get(
            f"/api/holdings?date={date_str}&strategy={_STRATEGY}&universe={_UNIVERSE}"
        ).json()
        assert body[ENTRY_PRICES_FIELD] == _PRICES, date_str
        assert body[ENTRY_PRICES_SOURCE_DATE_FIELD] == _DAY_ONE, date_str
        if expected_source == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL:
            # Same-session operator save keeps the route's historical key set.
            assert ENTRY_COST_BASIS_SOURCE_FIELD not in body
        else:
            assert body[ENTRY_COST_BASIS_SOURCE_FIELD] == expected_source, date_str


def test_inheritance_is_not_bounded_by_the_sidecar_backfill_window(workspace):
    """The basis survives far more than `ENTRY_PRICES_BACKFILL_MAX_SESSIONS` idle sessions.

    Discriminating probe: the SAME fixture read through the bounded sidecar walk returns None
    (`operator_entry_prices_with_source_for_run_dir`), while the state-inheritance read returns
    the full map -- so the assertion fails if the implementation ever falls back to the old
    five-session mechanism as the primary path.
    """
    storage = workspace
    _write_book(storage, _DAY_ONE, _BOOK)
    _write_sidecar(storage, _DAY_ONE, _PRICES)
    _write_round_state(
        storage, _DAY_ONE, basis=_PRICES, source_date=_DAY_ONE, reference=_PRICES
    )

    idle_days = [
        "2026-11-27", "2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01",
        "2026-12-02", "2026-12-03",
    ]
    assert len(idle_days) > ENTRY_PRICES_BACKFILL_MAX_SESSIONS
    for date_str in idle_days:
        _write_book(storage, date_str, _BOOK)
        _write_round_state(storage, date_str, reference=_PRICES)

    target = idle_days[-1]
    resolved = storage.resolve_entry_cost_basis(
        target, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert resolved[ENTRY_PRICES_FIELD] == _PRICES
    assert resolved[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_PRIOR_STATE
    assert resolved[ENTRY_PRICES_SOURCE_DATE_FIELD] == _DAY_ONE

    # CONTROL (same fixture, old mechanism): the bounded walk has expired.
    bounded_run_dir = storage.get_run_dir(
        _STRATEGY, _UNIVERSE, target, prefer_existing=False
    )
    assert storage.operator_entry_prices_with_source_for_run_dir(bounded_run_dir) == (
        None,
        None,
    )


def test_sidecar_backfill_is_only_the_last_resort_and_is_labelled(workspace):
    """No `account_state` basis anywhere + a sidecar inside the bound -> `sidecar_backfill`.

    This is the one arm the 5-session bound still governs: an archive whose rounds never wrote
    `entry_cost_basis` (pre-Phase-A history, or a restored copy).  Its label is distinct from
    `prior_state`, so a reader can tell the mechanisms apart.
    """
    storage = workspace
    _write_book(storage, _DAY_TWO, _BOOK)
    _write_sidecar(storage, _DAY_TWO, _PRICES)
    _write_round_state(storage, _DAY_TWO, reference=_PRICES)  # no basis keys
    _write_book(storage, _DAY_THREE, _BOOK)
    _write_round_state(storage, _DAY_THREE, reference=_PRICES)

    resolved = storage.resolve_entry_cost_basis(
        _DAY_THREE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert resolved[ENTRY_PRICES_FIELD] == _PRICES
    assert resolved[ENTRY_COST_BASIS_SOURCE_FIELD] == (
        ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL
    )
    assert resolved[ENTRY_PRICES_SOURCE_DATE_FIELD] == _DAY_TWO


# ---------------------------------------------------------------------------
# 5. Full liquidation on day 3 clears that symbol from the basis
# ---------------------------------------------------------------------------
def test_full_liquidation_clears_the_symbol_from_the_inherited_basis(workspace):
    """Day 3 sells 600900.SH to zero -> it must disappear from `entry_prices`.

    Discriminating probe: 11-27's `account_state.entry_cost_basis` still carries 600900.SH
    (the operator never re-typed it), and 11-30's book no longer holds it.  The read is
    restricted to symbols held NOW *and* held on the previous session, so the closed lot's
    cost cannot linger in the panel (or in a later seed).
    """
    storage = workspace
    basis_day_two = dict(_PRICES)
    _write_book(storage, _DAY_TWO, _BOOK)
    _write_round_state(
        storage, _DAY_TWO, basis=basis_day_two, source_date=_DAY_ONE, reference=_PRICES
    )

    surviving = {k: v for k, v in _BOOK.items() if k != "600900.SH"}
    _write_book(storage, _DAY_THREE, surviving)
    _write_round_state(storage, _DAY_THREE, reference=_PRICES)  # no basis of its own

    resolved = storage.resolve_entry_cost_basis(
        _DAY_THREE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert "600900.SH" not in resolved[ENTRY_PRICES_FIELD]
    assert set(resolved[ENTRY_PRICES_FIELD]) == set(surviving)
    assert resolved[ENTRY_COST_BASIS_SOURCE_FIELD] == ENTRY_COST_BASIS_SOURCE_PRIOR_STATE
    assert resolved[ENTRY_PRICES_SOURCE_DATE_FIELD] == _DAY_ONE

    body = TestClient(create_app(storage)).get(
        f"/api/holdings?date={_DAY_THREE}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    ).json()
    assert "600900.SH" not in body[ENTRY_PRICES_FIELD]


# ---------------------------------------------------------------------------
# 6. A re-entered symbol never reuses the closed lot's cost
# ---------------------------------------------------------------------------
def test_reentered_symbol_does_not_inherit_the_closed_lots_cost(workspace):
    """600900.SH is sold on day 2 and bought again on day 3 -> NO inherited cost.

    It is absent from day 2's book, so the old lot's 27.825 may never describe the new lot.
    The engine's reference price is returned SEPARATELY with `entry_price_approx = True`
    (DISCLOSED APPROXIMATION); it is never placed inside `entry_prices`, so it can never be
    read -- or re-saved -- as the operator's typed cost.
    """
    storage = workspace
    _write_book(storage, _DAY_TWO, _BOOK)
    _write_sidecar(storage, _DAY_TWO, _PRICES)
    _write_round_state(
        storage, _DAY_TWO, basis=_PRICES, source_date=_DAY_TWO, reference=_PRICES
    )

    # Day 3: 600900.SH was liquidated in between, then re-bought in this round.
    _write_book(storage, _DAY_THREE, _BOOK)
    reference_day_three = dict(_PRICES)
    reference_day_three["600900.SH"] = 30.38
    _write_round_state(storage, _DAY_THREE, reference=reference_day_three)
    # The intervening session's book proves the symbol was NOT held before this round.
    _write_book(storage, "2026-11-28", {k: v for k, v in _BOOK.items() if k != "600900.SH"})
    _write_round_state(
        storage, "2026-11-28", basis={k: v for k, v in _PRICES.items() if k != "600900.SH"}
    )

    resolved = storage.resolve_entry_cost_basis(
        _DAY_THREE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert "600900.SH" not in resolved[ENTRY_PRICES_FIELD]
    assert resolved[ENTRY_PRICE_APPROX_FIELD] is True
    assert resolved[ENTRY_PRICE_REFERENCE_FIELD] == {"600900.SH": 30.38}

    body = TestClient(create_app(storage)).get(
        f"/api/holdings?date={_DAY_THREE}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    ).json()
    assert "600900.SH" not in body[ENTRY_PRICES_FIELD]
    assert body[ENTRY_PRICE_APPROX_FIELD] is True
    assert body[ENTRY_PRICE_REFERENCE_FIELD] == {"600900.SH": 30.38}


# ---------------------------------------------------------------------------
# 7. FRONTEND CONTRACT: seed the costs BEFORE the first-screen repaint
# ---------------------------------------------------------------------------
# There is no JS test runner in this repository (same disclosure as
# `test_plan_book_ui_contract.py` / `test_holdings_entry_prices_ui_contract.py`), so this is a
# static contract test: it parses `app.js` as TEXT and asserts call SHAPE and ORDERING.
_APP_JS_PATH = os.path.join(_WEB_DIR, "static", "js", "app.js")
_INIT_SIGNATURE = "async function init()"
_DATE_SELECTED_SIGNATURE = "async function handleDateSelected(targetDate, updateUrl = true)"
_LATEST_SIGNATURE = "async function loadLatestRunForCurrentPair(silent = false)"
_SYNC_SIGNATURE = "async function syncEntryPricesForPanel(dateStr)"
_PREVIOUS_PAINT = "renderHoldingsTable(state.holdings, priceMap, state.entryPrices || {})"


def _read_app_js() -> str:
    with open(_APP_JS_PATH, encoding="utf-8") as fh:
        return fh.read()


def _function_body(source: str, signature: str) -> str:
    """`signature`'s body (braces included); string/template/comment aware shallow scanner."""
    start = source.find(signature)
    assert start != -1, f"`{signature}` not found in {_APP_JS_PATH} -- renamed?"
    open_brace = source.find("{", start)
    assert open_brace != -1, f"`{signature}` has no body in {_APP_JS_PATH}"

    depth = 0
    i = open_brace
    n = len(source)
    while i < n:
        ch = source[i]
        pair = source[i : i + 2]
        if pair == "//":
            newline = source.find("\n", i)
            i = n if newline == -1 else newline + 1
            continue
        if pair == "/*":
            end = source.find("*/", i)
            i = n if end == -1 else end + 2
            continue
        if ch in ("'", '"'):
            i += 1
            while i < n and source[i] != ch:
                i += 2 if source[i] == "\\" else 1
            i += 1
            continue
        if ch == "`":
            i += 1
            while i < n and source[i] != "`":
                i += 2 if source[i] == "\\" else 1
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace : i + 1]
        i += 1

    raise AssertionError(f"unbalanced braces: `{signature}` never closes in {_APP_JS_PATH}")


def test_init_resolves_the_session_keys_before_any_holdings_request():
    """First screen: restore the remembered strategy/universe/date FIRST, then request.

    H1's actual failure mode was a request with no keys.  `init` restores the session
    (localStorage) and `/api/config.default_date` before `handleDateSelected`/`loadHoldings`
    issue anything, so the request always carries date + keys when they can be known.
    """
    body = _function_body(_read_app_js(), _INIT_SIGNATURE)
    restore_at = body.find("restoreSessionState();")
    assert restore_at != -1, f"init() no longer restores the session ({_APP_JS_PATH})"
    assert body.find("await loadConfig();") < restore_at, (
        "init() restores the session BEFORE `/api/config` populated the selects, so the "
        f"restored values cannot be matched to an option ({_APP_JS_PATH})"
    )
    for call in ("await handleDateSelected(", "await loadHoldings("):
        at = body.find(call)
        assert at != -1, f"init() no longer calls `{call}` ({_APP_JS_PATH})"
        assert restore_at < at, (
            f"init() reaches `{call}` before restoring the session state; the first request "
            f"would be sent without strategy/universe keys ({_APP_JS_PATH})"
        )


def test_previous_run_carry_over_seeds_the_costs_before_repainting():
    """The reported symptom, pinned: the previous-run arm paints the book, so seed first.

    Re-break: delete the `syncEntryPricesForPanel(targetDate)` call from that arm -> the
    ordering assertion is red, and the 加权成交价 column comes up empty on the first screen of
    a day whose dated dir does not exist yet.
    """
    body = _function_body(_read_app_js(), _DATE_SELECTED_SIGNATURE)
    paint_at = body.find(_PREVIOUS_PAINT)
    assert paint_at != -1, (
        f"the previous-run repaint lost its third argument ({_APP_JS_PATH})"
    )
    sync_at = body.find("await syncEntryPricesForPanel(targetDate)")
    assert sync_at != -1, (
        "the previous-run carry-over arm no longer seeds the operator costs; the table is "
        f"painted from an empty `state.entryPrices` ({_APP_JS_PATH})"
    )
    assert sync_at < paint_at, (
        "the costs are seeded AFTER the table is repainted, so the first paint is still "
        f"blank ({_APP_JS_PATH})"
    )
    # Same rule for the exact-archive arm (it paints through `renderRunBundle`).
    bundle_paint_at = body.find("renderRunBundle(bundle)")
    assert bundle_paint_at != -1
    assert body.find("await syncEntryPricesForPanel(targetDate)", 0, bundle_paint_at) != -1, (
        f"the exact-archive arm repaints without seeding the costs ({_APP_JS_PATH})"
    )


def test_latest_run_load_seeds_the_costs_before_the_bundle_paint():
    body = _function_body(_read_app_js(), _LATEST_SIGNATURE)
    sync_at = body.find("await syncEntryPricesForPanel(")
    paint_at = body.find("renderRunBundle(bundle)")
    assert sync_at != -1, (
        f"loadLatestRunForCurrentPair() repaints without seeding the costs ({_APP_JS_PATH})"
    )
    assert paint_at != -1
    assert sync_at < paint_at, (
        "the bundle is painted before the operator costs are fetched, so the column comes up "
        f"blank on a fresh page ({_APP_JS_PATH})"
    )


def test_sync_helper_stores_the_cache_and_never_prefills_from_reference_prices():
    """The seed uses `entry_prices` only; approximated values never become a fill.

    Re-break: let the helper read `account_state.entry_prices` / `entry_price_reference` into
    `state.entryPrices` -> the guard assertions are red.  That is the iron rule: only a sidecar
    entry (or a value inherited from one) may be painted as the operator's cost.
    """
    body = _function_body(_read_app_js(), _SYNC_SIGNATURE)
    assert "state.entryPrices = payload.entryPrices;" in body, (
        f"the seed helper no longer fills the cost cache ({_APP_JS_PATH})"
    )
    assert "state.entryCostBasisSource = payload.source;" in body, (
        f"the seed helper drops the provenance label ({_APP_JS_PATH})"
    )
    for forbidden in ("entry_price_reference", "account_state.entry_prices"):
        assert forbidden not in body, (
            f"the seed helper pulls `{forbidden}` into the painted cost map -- an "
            f"approximated reference price would be shown as an operator fill "
            f"({_APP_JS_PATH})"
        )


# ---------------------------------------------------------------------------
# 9. High #4 & Med #8 regressions (2026-12-01 review fixes)
# ---------------------------------------------------------------------------
def test_confirmed_flat_intermediate_session_does_not_resurrect_day_one_basis(workspace):
    """High #4(a): a confirmed-flat `{}` session returns `set()`, never `None`, dropping closed lots."""
    storage = workspace
    _write_book(storage, _DAY_ONE, _BOOK)
    _write_sidecar(storage, _DAY_ONE, _PRICES)
    _write_round_state(
        storage, _DAY_ONE, basis=_PRICES, source_date=_DAY_ONE, reference=_PRICES
    )
    # Day 2 liquidates to all-cash `{}` (confirmed flat, no basis keys left).
    _write_book(storage, _DAY_TWO, {})
    _write_round_state(storage, _DAY_TWO, reference={})
    assert storage._session_book_symbols(
        _session_dir(storage, _DAY_TWO), _STRATEGY, _UNIVERSE
    ) == set()

    # Day 3 re-buys 600900.SH: Day 1's closed-lot cost MUST NOT be resurrected.
    _write_book(storage, _DAY_THREE, {"600900.SH": 400})
    _write_round_state(storage, _DAY_THREE, reference={"600900.SH": 31.25})

    resolved = storage.resolve_entry_cost_basis(
        _DAY_THREE, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert resolved[ENTRY_PRICES_FIELD] is None
    assert resolved[ENTRY_COST_BASIS_SOURCE_FIELD] is None
    assert resolved[ENTRY_PRICE_APPROX_FIELD] is True
    assert resolved[ENTRY_PRICE_REFERENCE_FIELD] == {"600900.SH": 31.25}


def test_four_day_gap_liquidation_then_rebuy_does_not_resurrect_day_one_cost(workspace):
    """High #4(b): intersecting EVERY intermediate session catches Day 2 exit + Day 3 re-buy on Day 4."""
    storage = workspace
    d1, d2, d3, d4 = "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"
    _write_book(storage, d1, {"600900.SH": 400, "600660.SH": 600})
    _write_sidecar(
        storage,
        d1,
        {"600900.SH": 27.825, "600660.SH": 53.834},
        book={"600900.SH": 400, "600660.SH": 600},
    )
    _write_round_state(
        storage,
        d1,
        basis={"600900.SH": 27.825, "600660.SH": 53.834},
        source_date=d1,
        reference={"600900.SH": 30.0, "600660.SH": 55.0},
    )
    # Day 2 sells 600900.SH (keeps 600660.SH), state chain lacks basis keys.
    _write_book(storage, d2, {"600660.SH": 600})
    _write_round_state(storage, d2, reference={"600660.SH": 55.2})
    # Day 3 re-opens 600900.SH (still no basis keys written).
    _write_book(storage, d3, {"600900.SH": 400, "600660.SH": 600})
    _write_round_state(
        storage, d3, reference={"600900.SH": 31.5, "600660.SH": 55.4}
    )
    # Day 4 holds both -> 600660.SH was held continuously so it inherits; 600900.SH closed on d2 so it starts approx!
    _write_book(storage, d4, {"600900.SH": 400, "600660.SH": 600})
    _write_round_state(
        storage, d4, reference={"600900.SH": 31.8, "600660.SH": 55.6}
    )

    resolved = storage.resolve_entry_cost_basis(
        d4, strategy_key=_STRATEGY, universe_key=_UNIVERSE
    )
    assert resolved[ENTRY_PRICES_FIELD] == {"600660.SH": 53.834}
    assert "600900.SH" not in resolved[ENTRY_PRICES_FIELD]
    assert resolved[ENTRY_PRICE_APPROX_FIELD] is True
    assert resolved[ENTRY_PRICE_REFERENCE_FIELD] == {"600900.SH": 31.8}


def test_zero_share_book_entries_are_ignored_in_session_book_symbols(workspace):
    """High #4(c): `0` or `{"shares": 0}` in a book is NOT a held position."""
    storage = workspace
    _write_book(
        storage,
        _DAY_ONE,
        {"600900.SH": 0, "600660.SH": {"shares": 0}, "300394.SZ": 200, "BIL": 500},
    )
    syms = storage._session_book_symbols(
        _session_dir(storage, _DAY_ONE), _STRATEGY, _UNIVERSE
    )
    assert syms == {"300394.SZ"}


def test_get_holdings_exposes_entry_price_approx_even_when_entry_prices_is_none(workspace):
    """Med #8: `GET /api/holdings` discloses `entry_price_approx` & `entry_price_reference` when `entry_prices` is None."""
    storage = workspace
    _write_book(storage, _DAY_ONE, {"600900.SH": 400})
    _write_round_state(storage, _DAY_ONE, reference={"600900.SH": 30.38})

    body = TestClient(create_app(storage)).get(
        f"/api/holdings?date={_DAY_ONE}&strategy={_STRATEGY}&universe={_UNIVERSE}"
    ).json()
    assert body["600900.SH"] == 400
    assert ENTRY_PRICES_FIELD not in body
    assert body[ENTRY_PRICE_APPROX_FIELD] is True
    assert body[ENTRY_PRICE_REFERENCE_FIELD] == {"600900.SH": 30.38}
