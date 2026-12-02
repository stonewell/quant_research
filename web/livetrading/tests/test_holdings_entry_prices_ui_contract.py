"""Phase A carry-over, FRONTEND half: a repaint must carry the 加权成交价 map with the book.

WHY THIS FILE EXISTS
--------------------
Reported live: the operator fills 「加权成交价」, saves, runs one Stage 2 deploy -- and the
column goes BLANK on screen (F5 brings the numbers back, so nothing was lost; only the paint
was).  Root cause, one line: ``refreshHoldingsAfterDeploy()`` called
``renderHoldingsTable(state.holdings)`` with NO third argument, and ``renderHoldingsTable``
deletes every row and rebuilds it from its arguments, so the cost cell defaulted to blank.  The
same two-argument call existed on the bundle-load and previous-run-carry-over paths.

There is no JS test runner in this repository (see ``tests/test_plan_book_ui_contract.py`` for
the same disclosure), so this is a STATIC CONTRACT TEST: it parses ``app.js`` as TEXT, isolates
the audited function bodies by brace matching, and asserts call shape / ordering.  A source
guard, not a behavioural one.

Pinned here, one test per claim:
(a) ``state`` owns an ``entryPrices`` memory cache, and ``loadHoldings`` writes the fetched map
    into it before repainting (the cache has to be seeded, or every later repaint has nothing
    to pass);
(b) ``refreshHoldingsAfterDeploy``'s ``renderHoldingsTable`` call carries a THIRD argument;
(c) a deploy triggers a fresh ``GET /api/holdings`` and repaints from it, and a FAILED request
    keeps the cached map (never clears the column);
(d) the other two repaint sites (bundle load / previous-run carry-over) pass the cache too.

Re-break evidence was obtained by mutating a COPY of ``app.js`` in a temp dir and re-running
this module (no production file was left modified): dropping the third argument from the
deploy call, or deleting the ``fetchEntryPricesForPanel`` call, turns (b)/(c) red.
"""

import os

_WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_APP_JS_PATH = os.path.join(_WEB_DIR, "static", "js", "app.js")

_DEPLOY_SIGNATURE = "async function refreshHoldingsAfterDeploy(data, keys)"
_LOAD_SIGNATURE = "async function loadHoldings(dateStr = null)"
_HELPER_SIGNATURE = "async function fetchEntryPricesForPanel(dateStr)"

#: The exact call the deploy path must issue: cached costs, explicit `{}` (never `undefined`,
#: which would fall through to a default-parameter read and blur "no costs" with "not passed").
_DEPLOY_RENDER_CALL = "renderHoldingsTable(state.holdings, {}, state.entryPrices || {})"


def _read_app_js() -> str:
    with open(_APP_JS_PATH, encoding="utf-8") as fh:
        return fh.read()


def _function_body(source: str, signature: str) -> str:
    """``source``'s ``signature`` function body (braces included), string/comment aware.

    Same shallow scanner as ``test_plan_book_ui_contract.py``: string literals, template
    literals and comments are skipped so their braces cannot desynchronise the depth counter.
    It does not parse JS -- it only has to be exact for the functions audited here.
    """
    start = source.find(signature)
    assert start != -1, f"`{signature}` not found in {_APP_JS_PATH} -- rename updated?"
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
                # `${...}` is skipped flat on purpose: it holds no unbalanced brace that
                # belongs to the function body.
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

    raise AssertionError(f"unbalanced braces: `{signature}` body never closes in {_APP_JS_PATH}")


def _render_calls(body: str):
    """Every ``renderHoldingsTable(...)`` call in ``body`` as a list of its top-level arguments.

    Splitting on depth-0 commas is what distinguishes the broken two-argument call
    (``renderHoldingsTable(state.holdings)``) from the fixed three-argument one -- a substring
    check for "state.entryPrices" alone could pass while the third SLOT held something else.
    """
    calls = []
    cursor = 0
    marker = "renderHoldingsTable("
    while True:
        at = body.find(marker, cursor)
        if at == -1:
            return calls
        i = at + len(marker)
        args = []
        current = []
        depth = 1
        quote = None
        n = len(body)
        while i < n and depth > 0:
            ch = body[i]
            if quote:
                current.append(ch)
                if ch == "\\":
                    i += 1
                    if i < n:
                        current.append(body[i])
                elif ch == quote:
                    quote = None
                i += 1
                continue
            if ch in ("'", '"', "`"):
                quote = ch
                current.append(ch)
            elif ch in "([{":
                depth += 1
                current.append(ch)
            elif ch in ")]}":
                depth -= 1
                if depth == 0:
                    args.append("".join(current).strip())
                    break
                current.append(ch)
            elif ch == "," and depth == 1:
                args.append("".join(current).strip())
                current = []
            else:
                current.append(ch)
            i += 1
        calls.append(args)
        cursor = i


# ---------------------------------------------------------------------------
# (a) the memory cache exists and loadHoldings seeds it
# ---------------------------------------------------------------------------
def test_state_owns_entry_prices_cache_and_load_holdings_seeds_it():
    """Re-break: delete `entryPrices: {}` from `state` (or the assignment in loadHoldings).

    Without the cache, every later repaint has nothing to pass and the column blanks again on
    the next plan refresh -- the exact reported symptom.
    """
    source = _read_app_js()
    state_start = source.find("const state = {")
    assert state_start != -1, f"`state` object not found ({_APP_JS_PATH})"
    state_block = source[state_start : source.find("\n    };", state_start)]
    assert "entryPrices: {}" in state_block, (
        "the state object no longer declares an `entryPrices` memory cache; repaints then "
        f"have nothing to paint the 加权成交价 column from ({_APP_JS_PATH})"
    )

    load_body = _function_body(source, _LOAD_SIGNATURE)
    assert "state.entryPrices = entryPrices;" in load_body, (
        "loadHoldings() no longer stores the fetched operator cost map in `state.entryPrices`; "
        f"every subsequent repaint will silently drop the column ({_APP_JS_PATH})"
    )
    calls = _render_calls(load_body)
    assert calls, f"loadHoldings() no longer paints the table ({_APP_JS_PATH})"
    for args in calls:
        assert len(args) == 3, (
            "loadHoldings() paints the table without the cost argument, so a plain reload "
            f"blanks the 加权成交价 column ({_APP_JS_PATH})"
        )
    assert calls[0][2] == "state.entryPrices", (
        "loadHoldings() does not pass the cached map as the third argument "
        f"({_APP_JS_PATH})"
    )


# ---------------------------------------------------------------------------
# (b) the deploy repaint carries a THIRD argument
# ---------------------------------------------------------------------------
def test_deploy_repaint_passes_the_cost_map_as_a_third_argument():
    """The reported bug, pinned directly: the deploy repaint must pass three arguments.

    Re-break: restore ``renderHoldingsTable(state.holdings);`` -> the 3-argument assertion is
    red.  This is the probe: the third slot is ``undefined`` before, ``state.entryPrices``
    after.
    """
    body = _function_body(_read_app_js(), _DEPLOY_SIGNATURE)
    calls = _render_calls(body)
    assert calls, f"refreshHoldingsAfterDeploy() no longer repaints the table ({_APP_JS_PATH})"
    for args in calls:
        assert len(args) == 3, (
            "refreshHoldingsAfterDeploy() repaints the holdings table with "
            f"{len(args)} argument(s); the 加权成交价 column goes blank ({_APP_JS_PATH})"
        )
    assert _DEPLOY_RENDER_CALL in body, (
        "the deploy repaint must pass the cached operator costs as "
        f"`{_DEPLOY_RENDER_CALL}` ({_APP_JS_PATH})"
    )


# ---------------------------------------------------------------------------
# (c) deploy re-reads /api/holdings, and a failure keeps the cache
# ---------------------------------------------------------------------------
def test_deploy_refreshes_entry_prices_from_the_api_before_repainting():
    """A deploy triggers a fresh `GET /api/holdings` and repaints from it.

    Why re-read at all: the deploy response carries a PLAN, which does not include the
    sidecar-derived costs, and the session may have gained/changed them since the last load.
    Ordering: the re-read must precede the plan notice (``showHoldingsPlanNotice``), because
    ``renderHoldingsTable`` clears that notice -- repainting after it would drop "this table is
    a plan".

    Re-break: delete the ``fetchEntryPricesForPanel(...)`` call -> red.
    """
    source = _read_app_js()
    body = _function_body(source, _DEPLOY_SIGNATURE)

    helper_at = body.find("fetchEntryPricesForPanel(")
    assert helper_at != -1, (
        "refreshHoldingsAfterDeploy() no longer re-reads /api/holdings, so the cost column is "
        f"painted from whatever happened to be cached (or nothing) ({_APP_JS_PATH})"
    )
    repaint_at = body.find(_DEPLOY_RENDER_CALL)
    assert repaint_at != -1, f"deploy repaint call missing ({_APP_JS_PATH})"
    assert helper_at < body.index("state.entryPrices = entryPricePayload.entryPrices"), (
        "the fetched cost map is stored before it is fetched "
        f"({_APP_JS_PATH})"
    )
    notice_at = body.find("showHoldingsPlanNotice(")
    if notice_at != -1:
        assert repaint_at < notice_at, (
            "the table is repainted AFTER the plan notice is shown; `renderHoldingsTable` "
            f"clears that notice, hiding 'this table is a plan' ({_APP_JS_PATH})"
        )

    helper_body = _function_body(source, _HELPER_SIGNATURE)
    assert 'let url = "/api/holdings";' in helper_body, (
        "fetchEntryPricesForPanel() no longer targets GET /api/holdings "
        f"({_APP_JS_PATH})"
    )
    assert "fetch(url" in helper_body, (
        f"fetchEntryPricesForPanel() no longer issues a request ({_APP_JS_PATH})"
    )
    # The cost map is split out of the payload (it is NOT a holding symbol).
    assert 'key === "entry_prices"' in helper_body, (
        f"fetchEntryPricesForPanel() no longer extracts `entry_prices` ({_APP_JS_PATH})"
    )


def test_deploy_failure_keeps_the_cached_costs_and_warns():
    """A failed re-read must NOT clear the column: a blank column reads as "never filled in".

    The assignment is guarded by ``if (entryPricePayload)`` (the helper returns ``null`` on a
    network error) and the helper warns on its catch path.  Re-break: move
    ``state.entryPrices = ...`` outside the guard, or drop the ``console.warn`` -> red.
    """
    source = _read_app_js()
    body = _function_body(source, _DEPLOY_SIGNATURE)

    guard_at = body.find("if (entryPricePayload) {")
    assert guard_at != -1, (
        "the repaint no longer guards on a successful re-read; a transient network failure "
        f"would then paint an empty cost column ({_APP_JS_PATH})"
    )
    assign_at = body.find("state.entryPrices = entryPricePayload.entryPrices")
    assert assign_at != -1, f"the fetched cost map is never stored ({_APP_JS_PATH})"
    assert guard_at < assign_at, (
        "the cost cache is overwritten unconditionally, so a failed request clears the "
        f"column instead of keeping the previous values ({_APP_JS_PATH})"
    )
    assert "state.entryPrices = {}" not in body, (
        "the deploy path clears the cached cost map on failure -- the exact false state this "
        f"fix removes ({_APP_JS_PATH})"
    )

    helper_body = _function_body(source, _HELPER_SIGNATURE)
    assert "console.warn" in helper_body, (
        f"a failed /api/holdings read is now silent ({_APP_JS_PATH})"
    )
    assert "return null;" in helper_body, (
        "fetchEntryPricesForPanel() must report failure as `null` so the caller keeps its "
        f"cache ({_APP_JS_PATH})"
    )


# ---------------------------------------------------------------------------
# (d) the other two repaint sites pass the cache too
# ---------------------------------------------------------------------------
def test_bundle_and_previous_run_repaints_pass_the_cached_costs():
    """The two other two-argument call sites are fixed the same way.

    Re-break: revert either to ``renderHoldingsTable(<book>, priceMap)`` -> red.
    """
    source = _read_app_js()
    assert "renderHoldingsTable(bundle.holdings, priceMap, state.entryPrices || {})" in source, (
        "the bundle-load repaint no longer passes the cached operator costs "
        f"({_APP_JS_PATH})"
    )
    assert "renderHoldingsTable(state.holdings, priceMap, state.entryPrices || {})" in source, (
        "the previous-run carry-over repaint no longer passes the cached operator costs "
        f"({_APP_JS_PATH})"
    )
    # No bare two-argument paint of the panel book may survive anywhere.
    assert "renderHoldingsTable(state.holdings);" not in source, (
        "a two-argument repaint of the panel book survives; it blanks the 加权成交价 column "
        f"({_APP_JS_PATH})"
    )


# ---------------------------------------------------------------------------
# (e) Med #11: entry-price edits set `entryPricesDirty` (not `holdingsEdited`),
#     `saveHoldings` syncs cache/clears dirty, and deploys guard unsaved costs
# ---------------------------------------------------------------------------
def test_entry_price_input_marks_entry_prices_dirty_without_flipping_holdings_edited():
    source = _read_app_js()
    state_start = source.find("const state = {")
    state_block = source[state_start : source.find("\n    };", state_start)]
    assert "entryPricesDirty: false" in state_block

    listener_idx = source.find('classList.contains("holding-entry-price")')
    assert listener_idx != -1, "delegated listener must distinguish `.holding-entry-price` inputs"
    listener_window = source[listener_idx : listener_idx + 260]
    assert "state.entryPricesDirty = true;" in listener_window
    assert "return;" in listener_window
    assert listener_window.index("state.entryPricesDirty = true;") < listener_window.index(
        "return;"
    )


def test_save_holdings_syncs_entry_prices_cache_and_supports_explicit_clear():
    source = _read_app_js()
    save_body = _function_body(source, "async function saveHoldings()")
    assert "clearedEntryPrices" in save_body
    assert "entry_prices: {}" in save_body
    ok_at = save_body.rfind("if (!res.ok)")
    assert ok_at != -1
    after_ok = save_body[ok_at:]
    assert "state.entryPrices = entryPrices;" in after_ok
    assert "state.entryPricesDirty = false;" in after_ok
    assert "state.holdingsEdited = false;" in after_ok


def test_deploy_entrypoints_guard_unsaved_entry_prices():
    source = _read_app_js()
    guard_body = _function_body(
        source, "function confirmUnsavedEntryPricesBeforeDeploy(label)"
    )
    assert "if (!state.entryPricesDirty) return true;" in guard_body
    assert "window.confirm(" in guard_body

    for sig in (
        "async function runMultiStrategyNettingDeploy(",
        "async function runLiveDeploy(",
        "async function runFullWorkflow(",
    ):
        fn_body = _function_body(source, sig)
        guard_at = fn_body.find("confirmUnsavedEntryPricesBeforeDeploy(")
        assert guard_at != -1, f"{sig} is missing confirmUnsavedEntryPricesBeforeDeploy guard"
        deploy_params_at = fn_body.find("const deployParams = {")
        assert deploy_params_at != -1
        assert guard_at < deploy_params_at, (
            f"{sig} must guard unsaved entry prices before building deployParams"
        )
