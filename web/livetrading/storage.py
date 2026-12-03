"""Storage and configuration persistence layer for the Live Trading Web Application.

Enforces zero hardcoded paths by prioritizing:
  Explicit Override / CLI > Environment Variable > settings.local.json (operator
  override) > settings.json (committed TEMPLATE, placeholders only) > Dynamically
  Discovered Relative Fallback (always under ``repo_root``).

The committed ``web/livetrading/data/settings.json`` must NEVER carry machine-specific
absolute paths: it is a template whose path keys are empty.  Real deployments supply
their paths through environment variables or through the untracked
``web/livetrading/data/settings.local.json``; that local file is also the write target
of ``update_settings`` so the UI can never rewrite the template.  See ``L2.16`` in
``docs/development_plan.md``.
"""

import copy
import json
import logging
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
import pandas as pd

logger = logging.getLogger(__name__)


def find_repo_root() -> str:
    """Dynamically discover the quantitative workspace repository root."""
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(10):
        if os.path.isfile(os.path.join(d, "AGENTS.md")) or os.path.isdir(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    # Fallback to two levels up if marker not found
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


try:
    from common.universe import (
        FileUniverseProvider,
        get_stock_name,
        is_placeholder_stock_name,
    )
except ImportError:
    try:
        sys.path.insert(0, find_repo_root())
        from common.universe import (
            FileUniverseProvider,
            get_stock_name,
            is_placeholder_stock_name,
        )
    except Exception:
        def get_stock_name(sym: str, default: Optional[str] = None) -> str:
            return default if default is not None else sym

        def is_placeholder_stock_name(name: object, symbol: object = None) -> bool:
            n = "" if name is None else str(name).strip()
            return n.lower() in ("custom", "universe", "none", "unknown", "nan", "") or (
                symbol is not None and n == str(symbol).strip()
            )

        class FileUniverseProvider:  # type: ignore[no-redef]
            """Placeholder for a deployment where `common/` is not importable at all.

            Deliberately NOT a local re-implementation of the text parsing: a copy
            would drift from `common/universe.py` and the dropdown would once again
            describe a universe the runner does not load. `discover_universes`
            catches the failure and lists the universe with an EMPTY symbol list --
            visibly unknown instead of quietly wrong.
            """

            def __init__(self, file_path: str):
                self.file_path = file_path

            def get_symbols(self, **_kwargs) -> List[str]:
                raise RuntimeError(
                    "common.universe.FileUniverseProvider is unavailable; "
                    "cannot read universe symbols"
                )


# (L2.3) The bar-date-vs-expected-session comparison has exactly one owner. The UI quote
# path may not re-derive it (design §7), so it asks `common/freshness.py` and merely
# reports the verdict alongside the price.
try:
    from common.freshness import is_stale_bar
except ImportError:  # pragma: no cover - repo root not yet importable
    sys.path.insert(0, find_repo_root())
    from common.freshness import is_stale_bar

# (LV2) One owner of the ticket-payload shape. `live_trading_ticket.json` became a versioned
# envelope (`{"ticket_schema": ..., "orders": [...]}`) carrying `execution_session` /
# `price_reference`; every archived run still holds the pre-LV2 bare list. Readers MUST go
# through `ticket_order_rows` so neither shape reads as "no ticket".
try:
    from common.live_execution_timing import ticket_order_rows, replace_ticket_orders
except ImportError:  # pragma: no cover - repo root not yet importable
    sys.path.insert(0, find_repo_root())
    from common.live_execution_timing import ticket_order_rows, replace_ticket_orders


# Directory the multi-strategy netting CLI (`scripts/run_live_multi_strategy.py`)
# writes its netted ticket / sub-ledgers into when the operator does not pass
# `--output-dir`. The reader below falls back to it when a matrix has no dated archive
# run yet -- i.e. when the ticket was produced from the CLI rather than by this web
# app's own deploy path (which always passes `--output-dir <archive>/<date>/multi_netted_<matrix>`).
#
# Why this is imported, not spelled: until 2026-10-23 both ends named
# `docs/ruleset/multi_strategy_netted` independently. `docs/ruleset/` is the
# hand-authored operating-manual tree and is being deleted; a fallback that still
# pointed there would be a silent-empty-read (the CLI now writes elsewhere), and a
# second literal would let "CLI writes here, web reads there" split again. So the path
# and the `multi_strategy_netted` key both come from `scripts/live_paths.py`, the same
# resolver the writer imports.
#
# `default_live_output_dir()` is self-locating (`live_paths.__file__` -> repo root), so
# this follows the checkout that actually CONTAINS the writer script rather than this
# StorageManager's configurable `repo_root`. That is the correct anchor: a
# `repo_root` that does not contain `scripts/run_live_multi_strategy.py` has no default
# run output to read in the first place.
try:
    from scripts.live_paths import MULTI_STRATEGY_KEY, default_live_output_dir
except ImportError:  # pragma: no cover - repo root not yet importable
    sys.path.insert(0, find_repo_root())
    from scripts.live_paths import MULTI_STRATEGY_KEY, default_live_output_dir

# (D2, 2026-11-09 incident) WHICH earlier snapshot may be carried forward is ONE rule with ONE
# owner, and that owner is `scripts/live_preflight.py` (the same resolver Stage 2 runs before
# it issues a ticket). Imported, never re-implemented: a second copy here is how the web layer
# used to select `2026-11-08/184755` (an orphan instance holding an 11-05 book,
# `base_version=1.8.0`) as the carry source while a SUCCESSFUL `2026-11-06/185016`
# (`nav=199,480.90`, `base_version=2.0.0`) existed.
#
# The resolver is read-only with respect to the archive, and this module only ever consumes
# `selection.state` / `selection.source` -- the carried snapshot is returned as it was
# written. Versions are NEVER re-stamped here (`docs/lv7_prior_state_contract.md` §5.4).
try:
    from scripts.live_preflight import select_prior_state
except ImportError:  # pragma: no cover - repo root not yet importable
    sys.path.insert(0, find_repo_root())
    from scripts.live_preflight import select_prior_state

#: Resolved fallback location for `get_multi_netting_run`. One owner above; nothing in
#: this module may re-spell it.
MULTI_NETTING_FALLBACK_DIR = default_live_output_dir(MULTI_STRATEGY_KEY)


def normalize_universe_key(key: Optional[str]) -> str:
    """Normalize a universe key for robust comparison across custom universe conventions.

    Treats custom universe conventions equivalently:
      'custom_astock_202609_20' <-> 'astock_202609_20_custom' <-> 'astock_202609_20'
    """
    if not key:
        return ""
    k = str(key).strip().lower()
    k = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fa5]+", "_", k).strip("_")
    if k.startswith("custom_"):
        k = k[7:]
    if k.endswith("_custom"):
        k = k[:-7]
    return k


def keys_match(key_a: Optional[str], key_b: Optional[str]) -> bool:
    """Compare two keys (strategy or universe) for equality, casing, or custom naming equivalence."""
    if key_a is None or key_b is None:
        return key_a == key_b
    ka = str(key_a).strip().lower()
    kb = str(key_b).strip().lower()
    if ka == kb:
        return True
    return normalize_universe_key(ka) == normalize_universe_key(kb)


def get_universe_key_variants(universe_key: Optional[str]) -> List[str]:
    """Generate all common filesystem naming variants for a universe key."""
    if not universe_key:
        return []
    variants: List[str] = [universe_key]
    low = str(universe_key).strip().lower()
    if low not in variants:
        variants.append(low)

    if low.startswith("custom_"):
        slug = low[7:]
        cand_suffix = f"{slug}_custom"
        if cand_suffix not in variants:
            variants.append(cand_suffix)
        if slug not in variants:
            variants.append(slug)
    elif low.endswith("_custom"):
        slug = low[:-7]
        cand_prefix = f"custom_{slug}"
        if cand_prefix not in variants:
            variants.append(cand_prefix)
        if slug not in variants:
            variants.append(slug)
    else:
        cand_prefix = f"custom_{low}"
        cand_suffix = f"{low}_custom"
        if cand_prefix not in variants:
            variants.append(cand_prefix)
        if cand_suffix not in variants:
            variants.append(cand_suffix)

    return variants


def selection_spelling_for_universe_dir(dir_name: Optional[str]) -> str:
    """Report a physical universe DIRECTORY name in the selection spelling that owns it.

    WHY THIS EXISTS (P2): a round's archive path is
    ``<archive>/<strategy>/<universe dir>/<date>/``.  ``list_runs`` prefers the
    ``universe_key`` recorded in ``summary.json`` and falls back to the DIRECTORY
    name when that file is missing.  On the real archive both spellings occur: the
    directory is ``astock_202609_20_custom`` while every ``summary.json`` inside it
    records ``custom_astock_202609_20``.  So three summary-less rounds
    (``2026-09-27/28/29``) echoed ``astock_202609_20_custom`` and their twelve
    siblings echoed ``custom_astock_202609_20`` -- the reported key of ONE physical
    directory depended on whether a sidecar file happened to be written.

    Reachability was never the problem: the listing filter compares with
    :func:`keys_match`, which normalises both spellings to the same class, so both
    answered to either selection.  The defect was the ECHOED key, i.e. any consumer
    that compares ``run["universe_key"]`` as a string sees two sessions where there
    is one.

    So the fallback is re-spelled into the prefix form (``X_custom`` ->
    ``custom_X``) -- the convention every writer in this repo uses -- but only after
    :func:`keys_match` confirms the two names are in the same alias class.  The move
    is therefore INSIDE ``normalize_universe_key``'s equivalence class and cannot
    change which selection a round answers to; a name that is not in that class (or
    one that does not end in ``_custom``) is returned unchanged.

    Deliberately NOT canonicalised through ``custom_universes.json``: the archive
    must be readable without a configuration file, and a registry-driven spelling
    would make the listing depend on data outside the archive it is listing.
    """
    if not dir_name:
        return dir_name or ""
    name = str(dir_name)
    if not name.lower().endswith("_custom"):
        return name
    candidate = "custom_" + name[: -len("_custom")]
    return candidate if keys_match(candidate, name) else name


def universe_key_from_path(path: Optional[str], universe_dir: Optional[str]) -> str:
    """Derive a universe key from a universe FILE PATH -- the single implementation.

    WHY THIS EXISTS (P0 dedup, behaviour-preserving): the same rule used to be
    spelled twice, in ``StorageManager.resolve_keys`` and in
    ``StorageManager.discover_universes``.  They agreed only because both
    hardcoded the root's name in a different way:

    * ``resolve_keys`` tested the IMMEDIATE PARENT against the literal set
      ``("universe", "docs", ".")``;
    * ``discover_universes`` tested it against ``basename(self.universe_dir)``.

    With the shipped ``universe_dir=<repo>/docs/universe`` those are the same
    predicate, and a probe over every preset under ``docs/universe/**`` plus both
    ``custom_universes.json`` entries found zero divergence.  The divergence was
    LATENT: configure ``universe_dir`` to any other directory (a per-deployment
    folder, a symlinked tree) and the UI would advertise
    ``<folder>_<stem>``-prefixed keys from one path while the deploy wrote -- and
    every archive lookup read -- the bare-stem key from the other.  A universe
    the operator can select but no run can ever match.

    So the rule is stated once, here, and both call sites ask it:

        ``<folder>_<stem>``   unless ``<folder>`` IS the universe root's own
                              directory name (the file sits directly in
                              ``universe_dir``) -> bare ``<stem>``.

    The root test is ``folder == basename(universe_dir)`` -- NOT the historical
    hardcoded set -- because the root's name is a property of the configured
    directory, not of this checkout.  A path with no parent at all
    (``"foo.txt"``, ``"./foo.txt"``, ``universe_dir=""``) also yields the bare
    stem: that is what BOTH old spellings produced once the trailing-underscore
    strip ran (``"_foo"`` -> ``"foo"``), so keeping it preserves today's output.

    Normalisation is byte-for-byte the existing one:
    ``[^a-zA-Z0-9_\\u4e00-\\u9fa5]+ -> "_"``, ``strip("_")``, ``lower()``.
    An empty/``None`` path yields ``""``.

    Separators: ``os.path`` only (``ntpath`` on Windows), never hand-rolled
    splitting -- the same call the two original implementations made.
    """
    if not path:
        return ""
    norm_path = os.fspath(path)
    folder = os.path.basename(os.path.dirname(norm_path))
    stem = os.path.splitext(os.path.basename(norm_path))[0]
    # `abspath` only to drop a trailing separator (``basename("a/b/") == ""``);
    # it does not change the basename of any real directory name.
    root_folder = os.path.basename(os.path.abspath(universe_dir)) if universe_dir else ""
    if not folder or folder == os.curdir or (root_folder and folder == root_folder):
        raw_key = stem
    else:
        raw_key = f"{folder}_{stem}"
    return re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fa5]+", "_", raw_key).strip("_").lower()


_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9_\-\u4e00-\u9fa5]+")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: (2026-10-30, ITEM 2) Sidecar written NEXT TO `holdings.json` by a MANUAL save, recording
#: that a HUMAN asserted this book (`save_holdings`'s only non-deploy caller, `/api/holdings`).
#: Why a separate file instead of a flag inside `holdings.json`: `holdings.json` has TWO
#: writers with different meanings -- the operator's hand-entered book AND the Stage-2 deploy
#: persisting its own PRE-trade seed (`run_live_deploy` -> `save_holdings(run_dir=...)`).  A
#: completed round's `holdings.json` therefore proves nothing about what is held (that is the
#: 2026-10-29 ghost-lot defect), so "a human said so" needs its own file.  A manual save is
#: the ONLY record of a PARTIAL FILL (the system has no broker fill receipt), so this sidecar
#: deliberately OUTRANKS the round's planned post book in both the display and the seed.
#:
#: INVARIANT: a deploy-path `save_holdings` call always pins `run_dir`, and MUST NOT write
#: this file -- marking an automated pre-trade seed as "a human asserted this" would restore
#: exactly the ghost book the display rule exists to hide.
OPERATOR_HOLDINGS_FILENAME = "operator_holdings.json"

#: Source label for a book that came from `OPERATOR_HOLDINGS_FILENAME`.  Legal values of
#: `bundle["holdings_source"]` are now exactly `{operator_manual_correction, post_trade_book,
#: pre_trade_fallback, snapshot}`; `resolve_seed_holdings` adds it to its own legal set too
#: (`operator_snapshot` / `previous_post_holdings` / `none`).
OPERATOR_MANUAL_CORRECTION_SOURCE = "operator_manual_correction"

#: (Phase A, 2026-11-30) The operator's hand-maintained WEIGHTED fill cost, kept in the
#: `operator_holdings.json` sidecar as `entry_prices` + the two provenance keys below.
#:
#: WHY IT LIVES IN THE SIDECAR, NEVER IN `holdings.json`: `holdings.json` is a
#: `{symbol: shares}` map with several readers that depend on exactly that shape (see
#: `save_holdings`'s docstring).  Mixing prices into it would silently turn a symbol into
#: an object/dict for every reader that expects a share count.
#:
#: `entry_prices_source` names WHERE the numbers came from (`operator_fill`), while
#: `entry_prices_semantics` names WHAT they mean (`operator_weighted_cost`): the value is a
#: weighted cost the operator updates after each add/reduce, not a single fill price, and
#: nothing rolls it forward automatically.
ENTRY_PRICES_FIELD = "entry_prices"
ENTRY_PRICES_CLEARED_FIELD = "entry_prices_cleared"
ENTRY_PRICES_SOURCE_FIELD = "entry_prices_source"
ENTRY_PRICES_SEMANTICS_FIELD = "entry_prices_semantics"
ENTRY_PRICES_INPUT_AT_FIELD = "entry_prices_input_at"
ENTRY_PRICES_SOURCE_OPERATOR_FILL = "operator_fill"
ENTRY_PRICES_SEMANTICS_OPERATOR_WEIGHTED_COST = "operator_weighted_cost"

#: `account_state.json` provenance keys written by the Stage-2 deploy path from the sidecar.
#: Kept OUT of `entry_prices` on purpose: the engine's rolling reference prices must never be
#: overwritten by (or confused with) the operator's weighted cost.
ENTRY_COST_BASIS_FIELD = "entry_cost_basis"
ENTRY_COST_BASIS_SOURCE_FIELD = "entry_cost_basis_source"
ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL = ENTRY_PRICES_SOURCE_OPERATOR_FILL

#: (Phase A carry-over, 2026-11-30) WHERE a returned / recorded cost basis actually
#: originated, as `YYYY-MM-DD`, for the case that matters most in live operation: the
#: operator types the weighted cost once, and every LATER session's dated directory has no
#: `operator_holdings.json` of its own.  The readers below therefore walk back a bounded
#: number of earlier SESSIONS (see `ENTRY_PRICES_BACKFILL_MAX_SESSIONS`) instead of
#: returning nothing -- and every carried value is stamped with the date it was entered on,
#: so a Tuesday panel can never present Monday's number as "filled in today".
#:
#: `GET /api/holdings` returns these NEXT TO their map (never inside it): the map keeps its
#: `{symbol: price}` shape and a symbol can never be mistaken for a date.  The names carry
#: the same `_source_date` suffix the archive already uses for provenance (`as_of`,
#: `cash_as_of`, `health_report_source`).
ENTRY_PRICES_SOURCE_DATE_FIELD = "entry_prices_source_date"
ENTRY_COST_BASIS_SOURCE_DATE_FIELD = "entry_cost_basis_source_date"

#: (State-inheritance contract, 2026-12-01) *WHICH* mechanism produced a session's cost basis.
#: The operator's rule: "成本如果 operator 不改，就不应该发生变化" -- a number entered once must
#: survive a day boundary, a holiday week and every deploy, so the PRIMARY mechanism is STATE
#: INHERITANCE, not a bounded sidecar walk.
#:
#:   * `operator_fill`      -- this session's `operator_holdings.json.entry_prices` (the
#:                            operator's own assertion; also what Stage 2 records);
#:   * `prior_state`        -- INHERITED from an earlier round's
#:                            `account_state.entry_cost_basis`, i.e. the SAME chain
#:                            `entry_prices` / `holding_bars` / `lifecycle_states` already
#:                            follow.  No time limit.
#:   * `sidecar_backfill`   -- the LAST-RESORT bounded sidecar walk
#:                            (`ENTRY_PRICES_BACKFILL_MAX_SESSIONS`), reached only when the
#:                            state chain is missing or broken (an archive whose rounds predate
#:                            the basis keys: restored copy, pre-Phase-A history).
ENTRY_COST_BASIS_SOURCE_PRIOR_STATE = "prior_state"
ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL = "sidecar_backfill"

#: A position OPENED in this round has no operator cost (a cost that belonged to a closed lot
#: may never be reused).  Its value is the engine's own reference price, DISCLOSED as such:
#: `entry_price_approx = True` plus the map that was used.  Approximation never enters
#: `entry_prices` -- the iron rule is that only a sidecar entry (or a value inherited FROM one)
#: is a cost basis, never `account_state.entry_prices`.
ENTRY_PRICE_APPROX_FIELD = "entry_price_approx"
ENTRY_PRICE_REFERENCE_FIELD = "entry_price_reference"

#: How many EARLIER sessions the cost-basis readers may walk back.  Deliberately bounded:
#: an unbounded walk would resurrect a stale basis entered months ago as if it were current
#: (a wrong cost basis is worse than a blank one -- blank is visibly "not filled in").  Five
#: covers a long public-holiday week plus a suspension; beyond that the panel asks again.
#:
#: (2026-12-01) This is now the SIDECAR-BACKFILL-only bound: the primary path inherits from the
#: previous round's `account_state` and is intentionally unbounded (see
#: `ENTRY_COST_BASIS_SOURCE_PRIOR_STATE`).  It still applies when the state chain is unusable.
ENTRY_PRICES_BACKFILL_MAX_SESSIONS = 5

# --------------------------------------------------------------------------- #
# (D5, evidence `2026-11-11/205137`) "empty book" is NOT "no book"
# --------------------------------------------------------------------------- #
# `2026-11-11/205137/post_holdings.json` holds `{}` because that day fully liquidated --
# the CORRECT result.  Nothing in the file says so, though: `{}` and "the writer never ran"
# are byte-indistinguishable, so `holdings_input_check.prev_post_available` and the next
# day's seed both had to guess, and a caller that guessed "no book" silently re-bought a
# liquidated book (the 2026-10-26/10-27 ghost-position class).
#
# The fix keeps `post_holdings.json`'s shape EXACTLY as it is (`{symbol: shares}`, `{}` =
# flat) and adds a sidecar written by `scripts/run_live_strategy.py`:
#   {"as_of": "YYYY-MM-DD", "complete": bool, "n_symbols": int,
#    "generated_at": ISO-8601 local, "source": "ticket"|"replay"}
# `{}` + `complete: true` = a CONFIRMED all-cash book (a legal seed); an incomplete sidecar
# = unusable.  A pre-D5 archive has no sidecar at all and keeps the old semantics
# ("file exists => the book is the book", `{}` = flat) while being flagged
# `legacy_post_holdings_no_meta`, so the two cases remain distinguishable in logs.
POST_HOLDINGS_FILENAME = "post_holdings.json"
POST_HOLDINGS_META_FILENAME = "post_holdings.meta.json"

#: `reason` values returned by `classify_post_holdings_meta` / `post_holdings_meta_status`.
POST_HOLDINGS_REASON_OK = "post_holdings_meta_complete"
POST_HOLDINGS_REASON_INCOMPLETE = "post_holdings_meta_incomplete"
POST_HOLDINGS_REASON_MISSING = "post_holdings_missing"
POST_HOLDINGS_REASON_LEGACY = "legacy_post_holdings_no_meta"

#: Run dirs already reported as legacy, so a reader that walks the whole archive
#: (`_planned_book_from_run_dir` runs per candidate dir) logs ONCE per directory instead of
#: once per walk.  Bounded: the marker only exists to keep a live server's log readable.
_LEGACY_POST_HOLDINGS_WARNED: set = set()


def classify_post_holdings_meta(meta: Any, *, file_exists: bool) -> Dict[str, Any]:
    """(D5) May a run dir's `post_holdings.json` be used, and on what grounds?

    Pure function: inputs are the PARSED sidecar and whether the book file exists, no file
    I/O, so the rule itself is unit-testable offline.

    Returns::

        {"available": bool, "reason": str, "complete": bool | None, "legacy": bool,
         "as_of": str | None, "n_symbols": int | None, "source": str | None}

    The rule, in order:
      1. no book file -> UNAVAILABLE (`post_holdings_missing`).  "Unknown" must never be
         read as "flat";
      2. book file + sidecar `complete: true` -> AVAILABLE (`post_holdings_meta_complete`).
         An EMPTY book is legal here -- that is the whole point of the sidecar;
      3. book file + sidecar present but not `complete` -> UNAVAILABLE
         (`post_holdings_meta_incomplete`): the writer says its own output is partial;
      4. book file + NO sidecar -> AVAILABLE, flagged `legacy_post_holdings_no_meta`
         (backward compatibility: every archive written before D5 has no sidecar, and
         its `{}` still means "flat");
      5. book file + UNREADABLE sidecar (not a mapping) -> same legacy treatment: a corrupt
         sidecar proves nothing about the book, so it must not silently invalidate it.
    """
    result: Dict[str, Any] = {
        "available": False,
        "reason": POST_HOLDINGS_REASON_MISSING,
        "complete": None,
        "legacy": False,
        "as_of": None,
        "n_symbols": None,
        "source": None,
    }
    if not file_exists:
        return result
    if not isinstance(meta, dict) or not meta:
        result.update(available=True, reason=POST_HOLDINGS_REASON_LEGACY, legacy=True)
        return result
    result["as_of"] = meta.get("as_of")
    result["n_symbols"] = meta.get("n_symbols")
    result["source"] = meta.get("source")
    complete = meta.get("complete")
    if complete is True:
        result.update(available=True, reason=POST_HOLDINGS_REASON_OK, complete=True)
        return result
    result.update(available=False, reason=POST_HOLDINGS_REASON_INCOMPLETE, complete=False)
    return result

# Ticket/cash names that never denote a real share position. BIL is included deliberately: the
# Stage 2 runner (`resolve_holdings_weights_and_shares` in scripts/run_live_strategy.py)
# treats BIL/CASH/<cash_proxy> as the IMPLIED cash residual (NAV - equity value), never as a
# share count, so carrying a BIL "share" quantity forward would be meaningless.
_CASH_SYMBOLS = {"BIL", "CASH"}


def sanitize_key(key: Optional[str]) -> Optional[str]:
    """Make a strategy/universe key safe to use as a single path component.

    Keys arrive from query strings / request bodies and are joined into archive paths, so any
    separator or '..' must be neutralized (path traversal). Allowed: letters, digits, '_', '-', CJK.
    """
    if key is None:
        return None
    cleaned = _SAFE_KEY_RE.sub("_", str(key).strip()).strip("_")
    return cleaned or None


def validate_date_str(date_str: Optional[str]) -> Optional[str]:
    """Validate an ISO YYYY-MM-DD date string (also a path component); raise ValueError if malformed."""
    if date_str is None or date_str == "":
        return None
    s = str(date_str).strip()
    if not _DATE_RE.match(s):
        raise ValueError(f"Invalid date '{date_str}': expected YYYY-MM-DD")
    return s


def is_cash_symbol(sym: Optional[str]) -> bool:
    s = str(sym or "").strip().upper()
    return s in _CASH_SYMBOLS or s.startswith("CASH")


# --------------------------------------------------------------------------- #
# (L2.4 / L2.5) Market clock: the ONE source of an archive date key
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (why this lives here, not in each caller):
#   `web/livetrading` used to key its daily archive on `date.today()` -- the HOST's
#   calendar day.  On a Saturday that names a non-trading day, and during the session
#   it names a bar that does not exist yet, so the Stage-1/Stage-2 run directory, the
#   `summary.json` `date`, the quotes basis and the `/api/deploy/multi/latest` lookup
#   could each be keyed by a different day.  `L2.3` moved the *decision* into
#   `common/market_clock.expected_last_session`; `L2.4`/`L2.5` finish the job for the
#   ARCHIVE KEY by routing every date-key resolution in this trio
#   (`storage.py`, `server.py`, `execution_service.py`) through the two methods below.
#   Never reintroduce `date.today()` as a fallback: a missing date is "ask the
#   market clock", not "ask the host".
_CLOCK_CASH_PROXIES = frozenset({"BIL", "CASH"})


def is_clock_cash_proxy(symbol: Optional[str]) -> bool:
    """Cash/liquidity proxy: priced at 1.0, no calendar, must not vote on the date key."""
    s = str(symbol or "").strip().upper()
    return s in _CLOCK_CASH_PROXIES or s.startswith("CASH")


def read_universe_symbols(path: Optional[str]) -> List[str]:
    """Symbols of a universe file (one per line, `#` comments allowed); `[]` if unreadable."""
    if not path:
        return []
    symbols: List[str] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                token = line.split("#", 1)[0].strip()
                if not token:
                    continue
                symbols.extend(tok.upper() for tok in token.replace(",", " ").split())
    except OSError:
        return []
    return symbols


def post_holdings_from_ticket(ticket: Any) -> Optional[Dict[str, int]]:
    """Derive assumed post-trade share holdings from a ticket's `target_shares` column.

    Returns None if the ticket carries no target_shares information at all, and a (possibly
    EMPTY) dict otherwise -- an empty dict means "fully liquidated to cash", which callers must
    not confuse with "unknown". Cash-proxy rows (BIL/CASH, or any SWEEP_CASH / RELEASE_CASH row,
    which is how the Stage 2 runner tags its configured cash_proxy such as 511880.SH) are skipped
    because cash is the implied residual, not a share position.
    """
    # (LV2) `ticket_order_rows` normalizes BOTH shapes -- the pre-LV2 bare list (what every
    # archived run still holds) and the versioned envelope. A bare `isinstance(ticket, list)`
    # test here would report "no ticket" for every run written after LV2.
    rows = ticket_order_rows(ticket)
    if not rows:
        return None
    holdings: Dict[str, int] = {}
    saw_target = False
    for r in rows:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol", "")).strip().upper()
        action = str(r.get("action", "")).upper()
        if not sym or is_cash_symbol(sym) or "CASH" in action:
            continue
        ts = r.get("target_shares")
        if ts is None or ts == "":
            continue
        try:
            s_int = int(float(ts))
        except (ValueError, TypeError):
            continue
        saw_target = True
        if s_int > 0:
            holdings[sym] = s_int
    return holdings if saw_target else None


# --------------------------------------------------------------------------- #
# (NV10) The WRITE side of the D5 pair: book + attestation, fail-closed
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (measured 2026-11-16, `check_live_run_integrity.py` on the real archive)
# --------------------------------------------------------------------------------------
# Ten rounds (2026-10-29/215823 .. 2026-11-10/202644) carry `post_holdings.json` but NO
# `post_holdings.meta.json`, while every round from 2026-11-11/234433 onward carries
# `complete: true`.  ALL TEN PREDATE the sidecar feature (commit d0e8c93, 2026-11-11
# 23:43 -0800): the runner at 2026-11-11/205137 (20:51, before the commit) wrote no
# sidecar and got one only from an ad-hoc `source="repair_backfill"` patch at 23:31, while
# 2026-11-11/234433 (23:46, after the commit) wrote `source="replay"` itself.  So the ten
# findings are LEGACY rounds, not live losses -- see `docs/development_plan.md` NV10.
#
# The hole that DID still exist at write time is here, in the producer:
#   * `ExecutionService.run_live_deploy` rewrote `post_holdings.json` from the ticket and
#     NEVER wrote the sidecar, so any round whose book came from that re-derivation was
#     byte-identical to a pre-D5 legacy round (book present, no attestation);
#   * both producers swallowed a failed write behind `print("[WARN] ...")`, so a round with
#     a lost book was still reported `deploy_status=SUCCESS`.
# The helpers below close both: one function owns the pair, the attestation is written
# LAST (a crash leaves `complete: false`, never a "legacy but usable" dir), and every
# failure is returned as data so the caller can fail the round closed instead of warning.
POST_HOLDINGS_REASON_ALREADY = "post_holdings_meta_already_complete"
POST_HOLDINGS_REASON_WRITE_FAILED = "post_holdings_write_failed"
POST_HOLDINGS_REASON_NOT_DERIVABLE = "ticket_without_target_shares"
POST_HOLDINGS_REASON_NO_TICKET = "no_ticket"
POST_HOLDINGS_REASON_NO_BOOK = "post_holdings_missing"
POST_HOLDINGS_REASON_NO_RUN_DIR = "run_dir_missing"
POST_HOLDINGS_REASON_DIFFERS = "book_differs_from_ticket"
POST_HOLDINGS_REASON_META_INCOMPLETE = "post_holdings_meta_incomplete"
POST_HOLDINGS_REASON_TICKET_VOIDED = "ticket_voided"
POST_HOLDINGS_REASON_AS_OF_UNKNOWN = "as_of_unknown"

#: `post_holdings.meta.json::source` values this module can produce.
POST_HOLDINGS_SOURCE_TICKET = "ticket"
POST_HOLDINGS_SOURCE_BACKFILL = "backfill_from_ticket"


def _positive_share_count(book: Any) -> int:
    """How many symbols the book holds with a POSITIVE share count (never raises)."""
    if not isinstance(book, dict):
        return 0
    count = 0
    for value in book.values():
        try:
            if int(float(value)) > 0:
                count += 1
        except (TypeError, ValueError):
            continue
    return count


def _atomic_write_json(path: str, payload: Any) -> None:
    """Serialise to `<path>.tmp` then `os.replace` it, so a crash never leaves half JSON.

    Same pattern as `scripts/run_live_strategy.py::_write_effective_params` and
    `scripts/repair_live_run_snapshots.write_bytes_atomic`: a reader can only ever observe
    the previous bytes or the complete new payload -- which is what makes the
    "attestation last" ordering below meaningful.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False, default=str)
            fh.flush()
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def build_post_holdings_meta(
    *,
    as_of: Any,
    complete: bool,
    n_symbols: int,
    source: str,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """The sidecar payload, in ONE place (schema pinned by `test_post_holdings_meta_semantics`)."""
    payload: Dict[str, Any] = {
        "as_of": str(as_of) if as_of is not None else None,
        "complete": bool(complete),
        "n_symbols": int(n_symbols),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": source,
    }
    if note:
        payload["note"] = note
    return payload


def read_post_holdings_status(run_dir: Optional[str]) -> Dict[str, Any]:
    """Read-only status of one run dir's book+sidecar pair (no logging, never raises).

    Extends :func:`classify_post_holdings_meta` with the file-level facts a writer needs
    (`file_exists` / `meta_present` / the parsed book) so the write path and the backfill
    planner judge a directory through the SAME rule a reader does.
    """
    result: Dict[str, Any] = {
        "run_dir": run_dir,
        "file_exists": False,
        "meta_present": False,
        "book": None,
        "path": None,
        "meta_path": None,
    }
    if not run_dir or not os.path.isdir(run_dir):
        result.update(classify_post_holdings_meta(None, file_exists=False))
        result["available"] = False
        return result
    post_path = os.path.join(run_dir, POST_HOLDINGS_FILENAME)
    meta_path = os.path.join(run_dir, POST_HOLDINGS_META_FILENAME)
    file_exists = os.path.exists(post_path)
    meta_present = os.path.exists(meta_path)
    meta: Any = None
    if meta_present:
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            meta = None
    book: Any = None
    if file_exists:
        try:
            with open(post_path, "r", encoding="utf-8") as fh:
                book = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            book = None
    result.update(classify_post_holdings_meta(meta, file_exists=file_exists))
    result.update(
        file_exists=file_exists,
        meta_present=meta_present,
        book=book if isinstance(book, dict) else None,
        path=post_path,
        meta_path=meta_path,
    )
    return result


def write_post_holdings_attestation(
    run_dir: str,
    book: Optional[Dict[str, int]],
    *,
    as_of: Any,
    source: str = POST_HOLDINGS_SOURCE_TICKET,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Write `post_holdings.json` + `post_holdings.meta.json` as a PAIR; return the outcome.

    ORDER IS THE CONTRACT (fail-closed): the sidecar is first written with
    `complete: false`, only then the book, and `complete: true` is written LAST.  A crash
    or a failing rename therefore leaves a dir that `classify_post_holdings_meta` reports
    `post_holdings_meta_incomplete` -- i.e. UNUSABLE -- instead of the pre-D5 shape
    ("book present, no sidecar") that every legacy reader silently trusts.

    Never raises: a write failure is returned as `{"written": False, "reason":
    "post_holdings_write_failed", "error": ...}` so the CALLER (not this helper) decides to
    fail the round closed.  `book=None` means "the ticket cannot express a book" and is
    reported as `ticket_without_target_shares` -- it is NOT an empty book.
    """
    outcome: Dict[str, Any] = {
        "written": False,
        "book_written": False,
        "meta_written": False,
        "complete": False,
        "reason": POST_HOLDINGS_REASON_WRITE_FAILED,
        "source": source,
        "n_symbols": 0,
        "as_of": str(as_of) if as_of is not None else None,
        "path": None,
        "meta_path": None,
        "error": None,
    }
    if not run_dir:
        outcome["reason"] = POST_HOLDINGS_REASON_NO_RUN_DIR
        return outcome
    if book is None:
        outcome["reason"] = POST_HOLDINGS_REASON_NOT_DERIVABLE
        return outcome
    if not isinstance(book, dict):
        outcome["reason"] = POST_HOLDINGS_REASON_NOT_DERIVABLE
        return outcome

    post_path = os.path.join(run_dir, POST_HOLDINGS_FILENAME)
    meta_path = os.path.join(run_dir, POST_HOLDINGS_META_FILENAME)
    n_symbols = _positive_share_count(book)
    outcome.update(path=post_path, meta_path=meta_path, n_symbols=n_symbols)
    try:
        _atomic_write_json(
            meta_path,
            build_post_holdings_meta(
                as_of=as_of,
                complete=False,
                n_symbols=0,
                source=source,
                note="pending: the book below is being written (a crash here must read as INCOMPLETE, never as a legacy-but-usable book)",
            ),
        )
        outcome["meta_written"] = True
        _atomic_write_json(post_path, book)
        outcome["book_written"] = True
        _atomic_write_json(
            meta_path,
            build_post_holdings_meta(
                as_of=as_of,
                complete=True,
                n_symbols=n_symbols,
                source=source,
                note=note,
            ),
        )
    except OSError as exc:
        # The `complete: false` sidecar (if it landed) keeps the dir unusable on purpose.
        outcome.update(
            written=False,
            complete=False,
            reason=POST_HOLDINGS_REASON_WRITE_FAILED,
            error=f"{type(exc).__name__}: {exc}",
        )
        return outcome
    outcome.update(
        written=True,
        complete=True,
        reason=POST_HOLDINGS_REASON_OK,
    )
    return outcome


def ensure_post_holdings_attestation(
    run_dir: str,
    book: Optional[Dict[str, int]],
    *,
    as_of: Any,
    source: str = POST_HOLDINGS_SOURCE_TICKET,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Idempotent variant: an ALREADY attested dir is left byte-unchanged.

    Used by the deploy path after the child has run: the child's own pair (which may say
    `source: "replay"` and carries ITS `generated_at`) wins, and this only fills a gap --
    a missing book, or a book without a usable sidecar.  `written=True, reason=
    "post_holdings_meta_already_complete"` reports the no-op explicitly so a caller can log
    it instead of mistaking silence for success.
    """
    status = read_post_holdings_status(run_dir)
    if status.get("available") and status.get("complete") is True and status.get("file_exists"):
        return {
            "written": True,
            "book_written": False,
            "meta_written": False,
            "complete": True,
            "reason": POST_HOLDINGS_REASON_ALREADY,
            "source": status.get("source"),
            "n_symbols": status.get("n_symbols"),
            "as_of": status.get("as_of"),
            "path": status.get("path"),
            "meta_path": status.get("meta_path"),
            "error": None,
        }
    return write_post_holdings_attestation(
        run_dir, book, as_of=as_of, source=source, note=note
    )


def _load_ticket_from_run_dir(run_dir: str, names: Tuple[str, ...] = ("live_trading_ticket",)) -> Any:
    """First parseable ticket in `run_dir` (`<name>.json`, else `<name>.csv`); else None."""
    for name in names:
        json_path = os.path.join(run_dir, f"{name}.json")
        if os.path.exists(json_path):
            try:
                with open(json_path, "r", encoding="utf-8") as fh:
                    return json.load(fh)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return None
        csv_path = os.path.join(run_dir, f"{name}.csv")
        if os.path.exists(csv_path):
            try:
                return parse_ticket_csv(csv_path)
            except Exception:  # noqa: BLE001 - a broken CSV is "no ticket", not a crash
                return None
    return None


def _same_book(left: Optional[Dict[str, Any]], right: Optional[Dict[str, Any]]) -> bool:
    """Exact per-symbol share equality (casing-normalized); `None` never equals a book."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    if set(left) != set(right):
        return False
    for sym, value in left.items():
        try:
            if int(float(value)) != int(float(right[sym])):
                return False
        except (TypeError, ValueError):
            return False
    return True


class DuplicateVoidError(ValueError):
    """Raised when a ticket or symbol has already been voided (HTTP 409)."""


def _read_voided_ticket_info(
    run_dir: Optional[str],
    ticket_names: Tuple[str, ...] = ("live_trading_ticket", "netted_trading_ticket"),
) -> Dict[str, Any]:
    """Read `<name>.voided.json` marker metadata in `run_dir` (VT1 + VT4 subset extension).

    Returns:
      {
        "has_void": bool,
        "whole_ticket": bool,
        "voided_symbols": Set[str],
        "entries": Dict[str, dict],
        "marker_path": Optional[str],
        "raw": Optional[dict],
      }

    Backward compatibility & fail-closed:
      * A marker file WITHOUT a `voided_symbols` key (legacy VT1 whole-ticket void) or
        with corrupted/unreadable JSON is treated as `whole_ticket=True`.
      * A marker file WITH `voided_symbols` (dict or list) is treated as symbol-level
        partial void (`whole_ticket=False`, `voided_symbols` normalized to uppercase).
    """
    result: Dict[str, Any] = {
        "has_void": False,
        "whole_ticket": False,
        "voided_symbols": set(),
        "entries": {},
        "marker_path": None,
        "raw": None,
    }
    if not run_dir or not os.path.isdir(run_dir):
        return result

    for name in ticket_names:
        marker_path = os.path.join(run_dir, f"{name}.voided.json")
        if not os.path.exists(marker_path):
            continue
        result["has_void"] = True
        if result["marker_path"] is None:
            result["marker_path"] = marker_path
        try:
            with open(marker_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            result["whole_ticket"] = True
            continue
        if not isinstance(raw, dict):
            result["whole_ticket"] = True
            continue
        if result["raw"] is None:
            result["raw"] = raw
        if "voided_symbols" not in raw:
            result["whole_ticket"] = True
            continue
        vs = raw.get("voided_symbols")
        if isinstance(vs, dict):
            for k, v in vs.items():
                sym = str(k).strip().upper()
                if not sym:
                    continue
                result["voided_symbols"].add(sym)
                result["entries"][sym] = dict(v) if isinstance(v, dict) else {"symbol": sym}
        elif isinstance(vs, list):
            for item in vs:
                if isinstance(item, dict):
                    sym = str(item.get("symbol", "")).strip().upper()
                    if sym:
                        result["voided_symbols"].add(sym)
                        result["entries"][sym] = dict(item)
                else:
                    sym = str(item).strip().upper()
                    if sym:
                        result["voided_symbols"].add(sym)
                        result["entries"][sym] = {"symbol": sym}
        else:
            result["whole_ticket"] = True
    return result


def _extract_numeric_shares(val: Any) -> Optional[float]:
    if isinstance(val, dict):
        val = val.get("shares")
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _apply_partial_void_to_planned_book(
    run_dir: str,
    base_book: Dict[str, Any],
    ticket_names: Tuple[str, ...],
    voided_symbols: Set[str],
) -> Dict[str, Any]:
    """Revert ONLY `voided_symbols` in `base_book` back to pre-trade shares (in-memory).

    For each symbol in `voided_symbols`:
      1. Look up pre-trade `current_shares` from the round's ticket row;
      2. If absent, fall back to `holdings.json` / `current_holdings.json` in `run_dir`;
      3. If pre-trade shares > 0, restore that share count; if <= 0, remove the symbol.
    Non-voided symbols keep their post-trade shares from `base_book`.
    Never modifies `post_holdings.json` on disk.
    """
    if not voided_symbols:
        return dict(base_book)

    voided_upper = {str(s).strip().upper() for s in voided_symbols if str(s).strip()}
    if not voided_upper:
        return dict(base_book)

    ticket = _load_ticket_from_run_dir(run_dir, ticket_names)
    rows = ticket_order_rows(ticket)
    pre_from_ticket: Dict[str, Tuple[str, float]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        raw_sym = str(r.get("symbol", "")).strip()
        if not raw_sym:
            continue
        sym_u = raw_sym.upper()
        cur_sh = _extract_numeric_shares(r.get("current_shares"))
        if cur_sh is not None:
            pre_from_ticket[sym_u] = (raw_sym, cur_sh)

    pre_from_snapshot: Dict[str, Tuple[str, float]] = {}
    for fname in ("holdings.json", "current_holdings.json"):
        snap_path = os.path.join(run_dir, fname)
        if os.path.exists(snap_path):
            try:
                with open(snap_path, "r", encoding="utf-8") as fh:
                    snap_data = json.load(fh)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                snap_data = None
            if isinstance(snap_data, dict):
                for k, v in snap_data.items():
                    raw_sym = str(k).strip()
                    if not raw_sym:
                        continue
                    sh = _extract_numeric_shares(v)
                    if sh is not None:
                        pre_from_snapshot[raw_sym.upper()] = (raw_sym, sh)
                break

    result: Dict[str, Any] = {}
    existing_casing: Dict[str, str] = {}
    for k, v in base_book.items():
        ku = str(k).strip().upper()
        existing_casing[ku] = k
        if ku not in voided_upper:
            result[k] = v

    for sym_u in sorted(voided_upper):
        canonical_sym = existing_casing.get(sym_u, sym_u)
        pre_sh: Optional[float] = None
        if sym_u in pre_from_ticket:
            canonical_sym, pre_sh = pre_from_ticket[sym_u]
        elif sym_u in pre_from_snapshot:
            canonical_sym, pre_sh = pre_from_snapshot[sym_u]
        if pre_sh is not None and pre_sh > 0:
            result[canonical_sym] = int(pre_sh) if float(pre_sh).is_integer() else float(pre_sh)

    return result


def _run_dir_has_voided_ticket(
    run_dir: Optional[str],
    ticket_names: Tuple[str, ...] = ("live_trading_ticket", "netted_trading_ticket"),
) -> bool:
    """True if `run_dir` carries a `<name>.voided.json` marker for any name in `ticket_names`."""
    return bool(_read_voided_ticket_info(run_dir, ticket_names)["has_void"])


def plan_post_holdings_meta_backfill(
    run_dir: Optional[str],
    *,
    as_of: Optional[str] = None,
    ticket_names: Tuple[str, ...] = ("live_trading_ticket",),
) -> Dict[str, Any]:
    """Decide (never write) whether one LEGACY round's sidecar can be reconstructed losslessly.

    "Losslessly" is deliberately narrow, because the alternative is inventing a book:

    * the round must have a `post_holdings.json` (this tool never creates one -- a missing
      book is a missing book, not something to derive and call fact);
    * the ticket must carry `target_shares` (`post_holdings_from_ticket` -> None otherwise),
      must not be VOIDED (`<name>.voided.json` next to it), and its derivation must match
      the on-disk book EXACTLY -- any difference is ambiguity, so it is refused and
      reported rather than resolved by preference;
    * an existing sidecar is never touched: `complete: true` is a no-op, anything else is
      refused (that is a writer defect to investigate, not a hole to paper over).

    Returns `{"action": "write_sidecar"|"skip"|"refuse", "reason", "book", "as_of",
    "ticket_source", "meta_payload", "run_dir"}`.  Pure I/O reads; no writes.
    """
    plan: Dict[str, Any] = {
        "run_dir": run_dir,
        "action": "refuse",
        "reason": POST_HOLDINGS_REASON_NO_RUN_DIR,
        "book": None,
        "as_of": as_of,
        "ticket_source": None,
        "meta_payload": None,
    }
    if not run_dir or not os.path.isdir(run_dir):
        return plan

    status = read_post_holdings_status(run_dir)
    if not status.get("file_exists"):
        plan["reason"] = POST_HOLDINGS_REASON_NO_BOOK
        return plan

    if _run_dir_has_voided_ticket(run_dir, ticket_names):
        plan["reason"] = POST_HOLDINGS_REASON_TICKET_VOIDED
        return plan

    if status.get("meta_present"):
        if status.get("complete") is True:
            plan.update(action="skip", reason=POST_HOLDINGS_REASON_ALREADY)
        else:
            plan["reason"] = POST_HOLDINGS_REASON_META_INCOMPLETE
        return plan

    ticket = _load_ticket_from_run_dir(run_dir, ticket_names)
    if ticket is None:
        plan["reason"] = POST_HOLDINGS_REASON_NO_TICKET
        return plan
    plan["ticket_source"] = (
        "live_trading_ticket.json"
        if os.path.exists(os.path.join(run_dir, f"{ticket_names[0]}.json"))
        else f"{ticket_names[0]}.csv"
    )

    derived = post_holdings_from_ticket(ticket)
    if derived is None:
        plan["reason"] = POST_HOLDINGS_REASON_NOT_DERIVABLE
        return plan
    existing = status.get("book")
    if not _same_book(existing, derived):
        plan["reason"] = POST_HOLDINGS_REASON_DIFFERS
        plan["book"] = existing
        return plan

    resolved_as_of = ticket.get("as_of") if isinstance(ticket, dict) else None
    resolved_as_of = resolved_as_of or as_of
    if not resolved_as_of:
        resolved_as_of = _date_from_run_dir(run_dir)
    if not resolved_as_of:
        plan["reason"] = POST_HOLDINGS_REASON_AS_OF_UNKNOWN
        return plan

    plan.update(
        action="write_sidecar",
        reason=POST_HOLDINGS_REASON_OK,
        book=existing,
        as_of=str(resolved_as_of),
        meta_payload=build_post_holdings_meta(
            as_of=resolved_as_of,
            complete=True,
            n_symbols=_positive_share_count(existing),
            source=POST_HOLDINGS_SOURCE_BACKFILL,
            note=(
                "legacy round: the book was written before the D5 sidecar existed and is "
                "reconstructed here from the SAME round's ticket target_shares (exact match, "
                "no shares invented, post_holdings.json untouched)"
            ),
        ),
    )
    return plan


def _date_from_run_dir(run_dir: str) -> Optional[str]:
    """`<...>/<YYYY-MM-DD>/<HHMMSS>` -> the date component; else the dir's own date name."""
    for candidate in (os.path.basename(os.path.dirname(os.path.abspath(run_dir))),
                      os.path.basename(os.path.abspath(run_dir))):
        if _DATE_RE.match(candidate or ""):
            return candidate
    return None


def clean_price_map(raw: Any) -> Optional[Dict[str, float]]:
    """`{symbol: price}` with malformed cells dropped; `None` when nothing survives.

    Shared by BOTH cost-basis readers (the sidecar envelope and the `account_state`
    inheritance chain), so a hand-edited or half-written file is normalised one way.  A
    non-positive / non-finite value is DROPPED rather than coerced to 0.0: a 0.0 cost basis
    would look like a real, fully-lost position to any later consumer.
    """
    if not isinstance(raw, dict):
        return None
    cleaned: Dict[str, float] = {}
    for symbol, price in raw.items():
        try:
            numeric = float(price)
        except (TypeError, ValueError):
            continue
        if math.isfinite(numeric) and numeric > 0:
            cleaned[str(symbol)] = numeric
    return cleaned or None


def apply_post_holdings_meta_backfill(
    plan: Dict[str, Any],
    *,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Apply (or, with `dry_run`, merely report) one backfill plan.

    The write is `<meta_path>` ONLY, created with `O_EXCL` so an existing sidecar can never
    be overwritten even if one appeared between planning and applying.  A non-`write_sidecar`
    plan is reported and left alone -- there is no "force" mode.
    """
    outcome: Dict[str, Any] = {
        "run_dir": (plan or {}).get("run_dir"),
        "action": (plan or {}).get("action", "refuse"),
        "reason": (plan or {}).get("reason"),
        "applied": False,
        "would_write": False,
        "meta_path": None,
        "payload": (plan or {}).get("meta_payload"),
        "error": None,
    }
    if not plan or plan.get("action") != "write_sidecar":
        return outcome
    meta_path = os.path.join(plan["run_dir"], POST_HOLDINGS_META_FILENAME)
    outcome["meta_path"] = meta_path
    outcome["would_write"] = True
    if dry_run:
        return outcome

    payload = plan.get("meta_payload")
    if not isinstance(payload, dict):
        outcome.update(reason=POST_HOLDINGS_REASON_WRITE_FAILED, error="no meta_payload in plan")
        return outcome
    try:
        os.makedirs(os.path.dirname(os.path.abspath(meta_path)), exist_ok=True)
        # O_EXCL: never overwrite an existing sidecar, even a file created a moment ago.
        handle = os.open(meta_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False, default=str)
                fh.write("\n")
                fh.flush()
        except BaseException:
            try:
                os.unlink(meta_path)
            except OSError:
                pass
            raise
    except FileExistsError:
        outcome.update(
            applied=False,
            would_write=True,
            reason=POST_HOLDINGS_REASON_ALREADY,
            error="an existing sidecar appeared before the write; left untouched",
        )
        return outcome
    except OSError as exc:
        outcome.update(
            applied=False,
            reason=POST_HOLDINGS_REASON_WRITE_FAILED,
            error=f"{type(exc).__name__}: {exc}",
        )
        return outcome
    outcome.update(applied=True, reason=POST_HOLDINGS_REASON_OK)
    return outcome


# --------------------------------------------------------------------------- #
# Holdings-input reconciliation (advisory; never assumes a fill)
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (defect this exists to catch, 2026-10-27):
#   There is NO broker fill-receipt channel in this system -- no `fill_price` /
#   `filled_shares` / broker callback anywhere.  `save_holdings()` therefore persists
#   whatever the operator's DOM table submits, and the front end used to keep that table
#   untouched after a deploy, so the NEXT day's deploy re-submitted the PREVIOUS round's
#   pre-trade holdings (proven: `10-27/holdings.json` was byte-identical to
#   `10-22/post_holdings.json` while `10-26/post_holdings.json` held the real assumed
#   book).  The strategy then reconciles against a book that is one round stale.
#
#   This check is ADVISORY BY DESIGN.  It compares the operator's INPUT against the
#   previous round's POST-TICKET ASSUMED holdings (`post_holdings.json`, i.e. "what the
#   book should look like IF every ticket row were filled exactly as instructed").  A
#   mismatch is therefore not proof of an error -- partial fills, unexecuted rows and
#   manual corrections all look identical here -- so it must never silently rewrite
#   holdings.  The operator (or `LIVETRADING_STRICT_HOLDINGS_INPUT=1`, opt-in) decides.
_STRICT_HOLDINGS_INPUT_ENV = "LIVETRADING_STRICT_HOLDINGS_INPUT"


class HoldingsInputMismatchError(RuntimeError):
    """Raised when strict mode is on and the holdings input disagrees with the prior plan.

    Only reachable when `LIVETRADING_STRICT_HOLDINGS_INPUT` is truthy: default behaviour
    is to deploy and merely WARN, because the system cannot distinguish "stale table"
    from "operator corrected the book after a partial fill".
    """


class LiveSeedBookMissingError(RuntimeError):
    """No previous book and no operator-entered book -> refuse, never size from zero.

    (2026-10-30) The deploy path used to fall back to the web `data/` dir's global
    `current_holdings.json`, so "the operator has not entered today's book yet" silently
    resolved to whatever that file last held.  Sizing a Stage-2 ticket from an EMPTY book
    turns every target weight into a fresh BUY -- it would re-buy lots the archive says
    were already sold.  There is therefore no legal "assume zero": the caller must obtain
    a real seed (previous run's `post_holdings.json`, or a same-session operator
    `holdings.json`) or stop.  Raised by the deploy path when
    `resolve_seed_holdings()` returns `(None, "none")`.
    """


# --------------------------------------------------------------------------- #
# (SSOT item 10, 2026-11-16) The MANUAL save must not persist the PLAN as a book
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (witnessed in production, 2026-11-16):
#   After a successful Stage 2 the UI repaints the holdings table from the ticket's
#   PROJECTED post-trade book (`post_holdings.json` via `RunResponse.holdings_plan`) and
#   shows a notice that this is a PLAN, not a fill receipt.  For 2026-11-16 that plan is
#   `600660.SH 300 / 601919.SH 900 / 601728.SH 2300 / 600900.SH 500` -- two symbols the
#   account never owned.
#   `POST /api/holdings` (the 「💾 保存持仓」 button) then persists whatever the table
#   contains into `operator_holdings.json` with `source: operator_manual_correction`, i.e.
#   a book that means "a human asserted this against broker fills".  It had NO guard, while
#   the DEPLOY path already refuses this shape (`execution_service.UnconfirmedPlanAsInputError`,
#   see README_ZH §3/§6).  The save button was therefore the bypass: one click converted a
#   plan into a verified book, and (because `operator_holdings.json` outranks the plan on
#   both the display and the seed path) every later round sized against a fiction.
#
#   DECISION: the manual-arm save refuses a NON-EMPTY book that equals the date's LATEST
#   recorded plan, unless the caller passes `confirm_plan_book=true`.  The gate is
#   deliberately shaped like the deploy-side one -- cash proxies filtered, share-for-share
#   equality, empty books NOT its business -- so the two cannot drift apart.
#: The per-request field that licenses saving a book identical to this date's plan.  The
#: operator sets it only after checking that the fills really did match the plan exactly.
PLAN_BOOK_CONFIRM_FIELD = "confirm_plan_book"


class UnconfirmedPlanBookSaveError(RuntimeError):
    """Refusal (HTTP 409): a manual save re-submitted this date's PLAN as a verified book.

    Same shape and naming as `execution_service.UnconfirmedPlanAsInputError` (a
    `LiveSeedBookMissingError`): one message builder, one meaning, and the refusal carries
    the `date` / instance that matched so the operator can see WHICH plan was painted into
    the table.  Unlike the deploy-side gate this one guards a WRITE of
    `operator_holdings.json`, so it is raised before any directory is created -- a refused
    save must leave the archive byte-identical.

    The two gates are INDEPENDENT: an empty book is `EmptyBookConfirmationRequiredError`'s
    business (deploy side, `confirm_empty_book`), never this one, and this one never
    licenses an empty book.
    """

    def __init__(
        self,
        message: str,
        *,
        date_str: Optional[str] = None,
        plan_run_dir: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        #: The date whose plan matched (`YYYY-MM-DD`).
        self.date_str = date_str
        #: The run dir of the instance whose `post_holdings.json` matched.
        self.plan_run_dir = plan_run_dir


def _plan_shape_shares(book: Any) -> Dict[str, int]:
    """`symbol -> integer shares`, the book shape a PLAN can be compared in.

    Mirrors `execution_service._shares_book`'s coercion on purpose (the payload is
    polymorphic: JSON numbers, numeric strings, `{shares: n}` row dicts): symbols are
    upper-cased, zero rows and unparsable/weight-only rows are DROPPED, so `{"A": 100,
    "B": 0}` and `{"A": 100}` are the SAME book -- a deleted line left at 0 shares is not a
    position.  A row whose count truncates to 0 is dropped too, which is what keeps a
    weight-mode book (0.05) from masquerading as a 0-share plan.

    Cash proxies (`BIL` / `CASH*`) are filtered exactly as the deploy-side plan gate filters
    them: they are the cash leg, never part of `post_holdings.json`, and leaving them in
    would let a plan-shaped table pass merely by adding one parked-cash row.
    """
    out: Dict[str, int] = {}
    if not isinstance(book, dict):
        return out
    for raw_symbol, raw_value in book.items():
        symbol = str(raw_symbol or "").strip().upper()
        if not symbol or is_cash_symbol(symbol):
            continue
        if isinstance(raw_value, dict):
            raw_value = raw_value.get("shares", raw_value.get("share", raw_value.get("quantity")))
        try:
            shares = float(raw_value)
        except (TypeError, ValueError):
            continue
        if shares != shares or shares in (float("inf"), float("-inf")):
            continue
        count = int(shares)
        if count == 0:
            continue
        out[symbol] = count
    return out


def plan_book_save_unconfirmed_message(
    date_str: Optional[str],
    plan_run_dir: Optional[str] = None,
) -> str:
    """Bilingual refusal text for a manual save identical to the date's plan book."""
    instance = os.path.basename(os.path.normpath(plan_run_dir)) if plan_run_dir else None
    scope = f"date={date_str!r} instance={instance!r} plan={plan_run_dir!r}"
    return (
        "提交的持仓与同日计划盘后账本完全一致，且未声明已核实；已拒绝保存。"
        "计划账本（post_holdings.json）只是“若每一张工单都按其指令成交”的推演，"
        "不是成交回执；把它保存为 operator_holdings.json 会在此后每一轮被当作"
        "“人已核实的账本”。请对照券商实际成交修正持仓表后重试；若成交确实与该计划"
        f"逐股完全一致，请以 {PLAN_BOOK_CONFIRM_FIELD}=true 重新提交。"
        "A book identical to the same date's plan is never saved as a verified book: the "
        "plan is not a fill receipt. Correct the table against the broker, or re-submit "
        f"with {PLAN_BOOK_CONFIRM_FIELD}=true if the fills genuinely match the plan exactly."
        f" 范围/scope: {scope}。"
    )


# --------------------------------------------------------------------------- #
# Single source of truth for the trading book (2026-10-30 incident)
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (defect this exists to make impossible):
#   Until 2026-10-30 the book existed in THREE persisted places at once -- the web
#   `data/current_holdings.json` (global), `data/account_state.json` (global), and the
#   per-run archive copies under `<archive>/<strategy>/<universe>/<date>[/<HHMMSS>]/`.
#   The globals were written by `save_holdings` / `save_account_state` /
#   `save_daily_run` on EVERY save, but read back through a different resolution order
#   than the archive, so a global copy that lagged the archive (a failed/partial run,
#   a restored archive, or a manual edit) could win the read and RESURRECT lots that
#   had already been sold -- the strategy then saw them as held, skipped the sell, and
#   carried a phantom position forward.
#   DECISION: the archive is the ONLY store.  The global files are never read and never
#   written again; if an old copy is still on disk it is IGNORED (warned about once at
#   startup, see `_warn_legacy_state_files`) and should be quarantined to a non-`.json`
#   path so no `*.json` scan can pick it up.
#: Legacy global state filenames under `data_dir`. Read NEVER, written NEVER (2026-10-30).
_LEGACY_STATE_FILENAMES = ("current_holdings.json", "account_state.json")

#: Account state served when the archive carries none (fresh book). This literal used to
#: be inlined as the `default=` of a read of the global `account_state.json`; it is the
#: engine's own "no history yet" baseline, not persisted state.
_DEFAULT_ACCOUNT_STATE: Dict[str, Any] = {
    "as_of_date": None,
    "current_nav": 100000.0,
    "peak_nav": 100000.0,
    "circuit_breaker_tier": "NORMAL",
    "circuit_breaker_label": "🟢 NORMAL",
    "linear_equity_scale": 1.0,
    "tier1_consecutive_bars": 0,
    "tier3_consecutive_bars": 0,
    "freeze_remaining_bars": 0,
    "nav_history_10d": [],
    "holdings": {},
}


def strict_holdings_input_enabled() -> bool:
    """Opt-in hard gate: refuse to deploy when the input != prior round's planned book."""
    return _truthy_env(_STRICT_HOLDINGS_INPUT_ENV)


def _holding_share_value(raw: Any) -> float:
    """Best-effort share count from a holdings payload value (int / float / str / row dict)."""
    if isinstance(raw, dict):
        raw = raw.get("shares", raw.get("share", raw.get("quantity")))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        return 0.0
    return value


def _holding_number(value: float) -> Any:
    """Render a share number as int when integral, else float (keeps JSON tidy)."""
    return int(value) if float(value).is_integer() else round(float(value), 6)


def diff_holdings_input_vs_prev_post(current_holdings: dict, prev_post_holdings: dict) -> dict:
    """Compare an operator's holdings INPUT against the previous round's PLANNED post book.

    Pure function -- no filesystem, no fastapi, no logging -- so it is importable and
    unit-testable offline (see `pipeline/tests/test_live_holdings_input_check.py`).

    Contract:
      * keys are the UNION of both sides, normalized `strip().upper()` (the DOM table and
        `post_holdings_from_ticket` disagree on casing in practice; casing is not a
        mismatch);
      * a key missing on either side counts as 0, so it IS a mismatch when the other side
        holds a positive quantity ("double-sided": an input symbol the plan never had and
        a planned symbol the input dropped are both reported);
      * a `None` / non-dict argument is treated as `{}` (no crash on a fresh checkout);
      * both sides 0 / absent -> not a mismatch.

    Returns `{"mismatched": {sym: {"input": n, "prev_post": m, "delta": n - m}},
    "n_mismatched": int, "n_symbols": int}` where `n_symbols` is the union's size.

    NOTE: this function deliberately does NOT filter cash proxies (BIL/CASH/...): it is a
    generic dict differ. The caller filters them, because `post_holdings_from_ticket`
    never records cash (cash is the implied NAV residual, not a share position).
    """
    def _normalize(payload: Any) -> Dict[str, float]:
        out: Dict[str, float] = {}
        if not isinstance(payload, dict):
            return out
        for key, value in payload.items():
            sym = str(key or "").strip().upper()
            if not sym:
                continue
            out[sym] = _holding_share_value(value)
        return out

    current = _normalize(current_holdings)
    previous = _normalize(prev_post_holdings)
    union = sorted(set(current) | set(previous))

    mismatched: Dict[str, Dict[str, Any]] = {}
    for sym in union:
        have = current.get(sym, 0.0)
        plan = previous.get(sym, 0.0)
        if abs(have - plan) > 1e-9:
            mismatched[sym] = {
                "input": _holding_number(have),
                "prev_post": _holding_number(plan),
                "delta": _holding_number(have - plan),
            }

    return {
        "mismatched": mismatched,
        "n_mismatched": len(mismatched),
        "n_symbols": len(union),
    }


def format_holdings_input_mismatch(check: Dict[str, Any], limit: int = 5) -> str:
    """One readable line for `logging.warning` / the UI (first `limit` symbols, totals)."""
    mismatched = (check or {}).get("mismatched") or {}
    if not mismatched:
        return ""

    def _num(value: Any) -> str:
        try:
            f = float(value)
        except (TypeError, ValueError):
            return str(value)
        return f"{int(f):+d}" if f.is_integer() else f"{f:+g}"

    items = list(mismatched.items())
    shown = ", ".join(
        f"{sym}: input={v.get('input')} prev_post={v.get('prev_post')} delta={_num(v.get('delta'))}"
        for sym, v in items[:limit]
    )
    if len(items) > limit:
        shown += f" ... (+{len(items) - limit} more)"
    # Net drift shows whether the input is stale in one direction; gross |delta| is the
    # share volume an operator would have to reconcile by hand.
    net_delta = sum(float(v.get("delta") or 0) for v in mismatched.values())
    abs_delta = sum(abs(float(v.get("delta") or 0)) for v in mismatched.values())
    return (
        f"holdings input differs from the previous round's PLANNED post-trade book on "
        f"{len(items)}/{int((check or {}).get('n_symbols') or 0)} symbol(s); "
        f"net delta {net_delta:+.0f} shares, gross |delta| {abs_delta:.0f} shares -- {shown}"
    )


# ---------------------------------------------------------------------------
# Reference-book lifecycle cross-check (D5, 2026-10-29 incident)
# ---------------------------------------------------------------------------
# FORENSIC CONTEXT (the bug class, not a style preference):
#   `diff_holdings_input_vs_prev_post` compares the operator's INPUT book against the
#   previous round's PLANNED post-trade book.  On 2026-10-29 that comparison reported
#   `n_mismatched: 0` -- a clean pass -- while the input book carried 600584.SH and
#   600362.SH, two names the model had ALREADY exited.  The reason is structural: those
#   phantom 100-share lots had been written into the PLANNED book itself (they survived
#   every round because the inertia filter never emitted the sell), so the reference and
#   the input agreed with each other and the differ could not see anything wrong.
#
#   The independent witness is `account_state.json`'s lifecycle machine: if the previous
#   round's `post_holdings.json` claims a positive quantity for a symbol whose lifecycle
#   state is FLAT / COOLDOWN / PENDING_ENTRY, the REFERENCE is the thing that is wrong
#   and "no mismatch" must never be reported as a clean pass.
#
#   Invariant (asserted by `pipeline/tests/test_live_holdings_input_check.py`):
#     prev_post[sym] > 0  AND  lifecycle(sym) not a holding state
#       => sym IS flagged as a phantom reference entry.
#   Advisory by default (warn + a structured block in `summary.json`); strict mode reuses
#   `LIVETRADING_STRICT_HOLDINGS_INPUT=1`, which must refuse the deploy.
PHANTOM_REFERENCE_ENTRY = "PHANTOM_REFERENCE_ENTRY"

#: The states in which a positive broker quantity is EXPECTED.  Mirrors
#: `common.position_lifecycle.AssetLifecycleState.is_holding` (kept as plain strings
#: because this module must stay importable without the strategy stack).
_HOLDING_LIFECYCLE_STATES = frozenset({"HELD_GESTATION", "HELD_ACTIVE", "PENDING_EXIT"})


def extract_lifecycle_states(account_state: Any) -> Dict[str, str]:
    """`{SYMBOL: STATE}` from an `account_state.json` payload.  Pure, no I/O.

    Stage 2 persists the machine under the top-level key `lifecycle_states`; the archived
    `prior_state` block holds the pre-round copy of the same structure.  Both are read
    (top-level wins) because a partially-repaired archive may carry only one of them.

    A symbol that is absent from the map is NOT returned as FLAT -- "no recorded state"
    is not evidence of an exit, and treating it as such would flag every legacy archive
    that predates the lifecycle machine.  Callers get only real, recorded states.
    """
    out: Dict[str, str] = {}
    if not isinstance(account_state, dict):
        return out
    candidates = [account_state.get("lifecycle_states")]
    prior = account_state.get("prior_state")
    if isinstance(prior, dict):
        candidates.append(prior.get("lifecycle_states"))
    for block in candidates:
        if not isinstance(block, dict):
            continue
        for sym, raw in block.items():
            key = str(sym or "").strip().upper()
            if not key or key in out:
                continue
            state = raw.get("state") if isinstance(raw, dict) else raw
            if state is None:
                continue
            out[key] = str(state).strip().upper()
    return out


def diff_reference_book_vs_lifecycle(
    prev_post_holdings: Any,
    lifecycle_states: Any,
    warn_code: str = PHANTOM_REFERENCE_ENTRY,
) -> Dict[str, Any]:
    """Flag reference-book entries whose lifecycle state says the asset is NOT held.

    Pure function (no filesystem / logging / fastapi) so the D5 invariant is unit-testable
    offline.  `prev_post[sym] > 0` combined with a recorded non-holding lifecycle state
    means the reference book itself is stale -- exactly the 2026-10-29 shape where the
    phantom lot had entered the planned book and `n_mismatched` stayed 0.

    Returns::

        {"phantom_reference": {sym: {"prev_post": n, "lifecycle_state": "FLAT"}},
         "n_phantom_reference": int,
         "phantom_reference_warning_code": warn_code,
         "reference_symbols_without_lifecycle": [sym, ...]}

    Symbols with no recorded lifecycle state are listed (audit only) and never flagged.
    """
    reference: Dict[str, float] = {}
    if isinstance(prev_post_holdings, dict):
        for key, value in prev_post_holdings.items():
            sym = str(key or "").strip().upper()
            if not sym:
                continue
            reference[sym] = _holding_share_value(value)

    states = {
        str(k or "").strip().upper(): str(v or "").strip().upper()
        for k, v in (lifecycle_states or {}).items()
    } if isinstance(lifecycle_states, dict) else {}

    phantom: Dict[str, Dict[str, Any]] = {}
    unknown: List[str] = []
    for sym, qty in reference.items():
        if qty <= 0:
            continue
        state = states.get(sym)
        if not state:
            unknown.append(sym)
            continue
        if state not in _HOLDING_LIFECYCLE_STATES:
            phantom[sym] = {
                "prev_post": _holding_number(qty),
                "lifecycle_state": state,
            }

    return {
        "phantom_reference": phantom,
        "n_phantom_reference": len(phantom),
        "phantom_reference_warning_code": warn_code,
        "reference_symbols_without_lifecycle": sorted(unknown),
    }


def format_phantom_reference_entries(check: Dict[str, Any], limit: int = 5) -> str:
    """One readable line for the phantom-reference block ("" when there is nothing)."""
    phantom = (check or {}).get("phantom_reference") or {}
    if not phantom:
        return ""
    items = list(phantom.items())
    shown = ", ".join(
        f"{sym}: prev_post={v.get('prev_post')} lifecycle={v.get('lifecycle_state')}"
        for sym, v in items[:limit]
    )
    if len(items) > limit:
        shown += f" ... (+{len(items) - limit} more)"
    return (
        f"{PHANTOM_REFERENCE_ENTRY}: the previous round's PLANNED book still carries "
        f"{len(items)} symbol(s) the lifecycle machine says are NOT held; the reference "
        f"itself is stale, so 'n_mismatched == 0' must not be read as a clean pass -- {shown}"
    )


def parse_ticket_csv(csv_path: str) -> List[Dict[str, Any]]:
    """Parse live_trading_ticket.csv into a structured list of ticket records if JSON is missing."""
    if not os.path.exists(csv_path):
        return []
    records: List[Dict[str, Any]] = []
    try:
        import csv
        with open(csv_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                sym = row.get("symbol", "").strip()
                name = row.get("name", "").strip()
                if is_placeholder_stock_name(name, sym):
                    name = get_stock_name(sym, sym)
                row["name"] = name
                for num_key in (
                    "price", "current_weight", "target_weight", "delta_weight", "trade_value", "trade_value_rmb",
                    # WV1: target_weight_model (post-lifecycle target before lot rounding)
                    # and target_weight_effective (delivered weight post lot rounding) are
                    # emitted next to `target_weight` in the artifact. Without them here a CSV-primary read
                    # (no JSON sibling) leaves them as strings, so the page would render
                    # string concat instead of the shared percent formatter.
                    "target_weight_model", "target_weight_effective",
                ):
                    if num_key in row and row[num_key] != "":
                        try:
                            row[num_key] = float(row[num_key])
                        except ValueError:
                            pass
                for int_key in ("current_shares", "target_shares", "delta_shares"):
                    if int_key in row and row[int_key] != "":
                        try:
                            row[int_key] = int(float(row[int_key]))
                        except ValueError:
                            pass
                if "detail_reason" in row and row["detail_reason"]:
                    try:
                        row["detail_reason"] = json.loads(row["detail_reason"])
                    except Exception:
                        pass
                records.append(row)
    except Exception:
        pass
    return records


def is_run_dir(path: Optional[str]) -> bool:
    """Check if path is a directory containing at least one real run artifact."""
    if not path or not os.path.isdir(path):
        return False
    try:
        files = set(os.listdir(path))
    except OSError:
        return False
    return any(
        f in files
        for f in (
            "stage1_health_report.json",
            "live_trading_ticket.json",
            "live_trading_ticket.csv",
            "netted_trading_ticket.json",
            "netted_trading_ticket.csv",
            "summary.json",
            "post_holdings.json",
            "holdings.json",
            "account_state.json",
            # AT8: parameter provenance is written by the Stage-2 runner, so its presence
            # makes the directory a real run archive worth listing. It is NOT evidence the
            # round completed: the file is written before the ticket, so a run that
            # refuses/crashes afterwards leaves it behind -- hence it stays OUT of
            # `has_stage2_artifact` (see that function's docstring).
            "effective_params.json",
            # AT3: point-in-time cross-sectional signal snapshot written beside
            # effective_params.json by Stage 2 (advisory-only, also excluded from
            # `has_stage2_artifact` for the same reason).
            "signal_snapshot.json",
        )
    )


#: (AT10) Parameter provenance filenames & capture-status vocabulary (kept standalone
#: with zero `common` import so `web/livetrading/.venv` remains 100% self-contained).
EFFECTIVE_PARAMS_FILENAME = "effective_params.json"
EFFECTIVE_PARAMS_TMP_FILENAME = "effective_params.json.tmp"
EFFECTIVE_PARAMS_STATUS_CAPTURED = "CAPTURED"
EFFECTIVE_PARAMS_STATUS_NOT_CAPTURED = "NOT_CAPTURED"
EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED = "CAPTURE_FAILED"


def inspect_effective_params(run_dir: Optional[str]) -> Dict[str, Any]:
    """Read-only, never-raising inspection of `effective_params.json` + `.tmp` (AT10).

    Never treats an orphan `effective_params.json.tmp` as valid provenance.
    """
    if not run_dir or not os.path.isdir(run_dir):
        return {
            "available": False,
            "status": EFFECTIVE_PARAMS_STATUS_NOT_CAPTURED,
            "orphan_tmp_present": False,
            "path": None,
            "tmp_path": None,
            "payload": None,
            "reason": "not_captured",
        }

    ep_path = os.path.join(run_dir, EFFECTIVE_PARAMS_FILENAME)
    tmp_path = os.path.join(run_dir, EFFECTIVE_PARAMS_TMP_FILENAME)
    try:
        ep_exists = os.path.isfile(ep_path)
    except OSError:
        ep_exists = False
    try:
        tmp_exists = os.path.isfile(tmp_path)
    except OSError:
        tmp_exists = False

    if ep_exists:
        try:
            with open(ep_path, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
        except Exception:
            obj = None
        if isinstance(obj, dict) and "strategy_id" in obj and isinstance(obj.get("params"), dict):
            return {
                "available": True,
                "status": EFFECTIVE_PARAMS_STATUS_CAPTURED,
                "orphan_tmp_present": tmp_exists,
                "path": ep_path,
                "tmp_path": tmp_path if tmp_exists else None,
                "payload": obj,
                "reason": "ok",
            }
        return {
            "available": False,
            "status": EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED,
            "orphan_tmp_present": tmp_exists,
            "path": ep_path,
            "tmp_path": tmp_path if tmp_exists else None,
            "payload": None,
            "reason": "corrupt_effective_params",
        }

    if tmp_exists:
        return {
            "available": False,
            "status": EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED,
            "orphan_tmp_present": True,
            "path": None,
            "tmp_path": tmp_path,
            "payload": None,
            "reason": "orphan_tmp_without_final",
        }

    summary_path = os.path.join(run_dir, "summary.json")
    try:
        if os.path.isfile(summary_path):
            with open(summary_path, "r", encoding="utf-8") as fh:
                summary_obj = json.load(fh)
            if (
                isinstance(summary_obj, dict)
                and summary_obj.get("effective_params_status") == EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED
            ):
                return {
                    "available": False,
                    "status": EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED,
                    "orphan_tmp_present": False,
                    "path": None,
                    "tmp_path": None,
                    "payload": None,
                    "reason": "capture_failed_in_summary",
                }
    except Exception:
        pass

    return {
        "available": False,
        "status": EFFECTIVE_PARAMS_STATUS_NOT_CAPTURED,
        "orphan_tmp_present": False,
        "path": None,
        "tmp_path": None,
        "payload": None,
        "reason": "not_captured",
    }


def cleanup_orphan_effective_params_tmp(run_dir: Optional[str]) -> bool:
    """Safely remove `<run_dir>/effective_params.json.tmp` without touching the final file (AT10)."""
    if not run_dir or not os.path.isdir(run_dir):
        return False
    try:
        tmp_path = os.path.join(run_dir, EFFECTIVE_PARAMS_TMP_FILENAME)
        if os.path.isfile(tmp_path):
            os.unlink(tmp_path)
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Pytest-only safety net: live production paths must not be resolvable by accident
# ---------------------------------------------------------------------------
# FORENSIC CONTEXT (why this net exists -- it is not defensive paranoia):
#   A bare `StorageManager(repo_root=<repo>)` resolves `cache_dir` to `<repo>/data`,
#   the production directory holding the real `cache.duckdb`.  Historically it also
#   loaded the committed `web/livetrading/data/settings.json`, which pinned
#   `data_dir` / `archive_dir` to a LIVE portfolio directory OUTSIDE the repo, so any
#   unit test, ad-hoc script, or new feature that forgot to pass an explicit
#   `cache_dir` silently wrote into production state (observed in practice).
#   `L2.16` removed that structural default: the committed settings file is now a
#   placeholder-only template and every resolved default lands under `repo_root`.
#   `web/livetrading/tests/conftest.py` isolates this package through the env-var
#   layer; the net below closes the hole at the RESOLVER, so a scratch test in any
#   other package, a doctest, or a future test module is covered too.
#
#   ZERO production behaviour change: everything below is gated on
#   `PYTEST_CURRENT_TEST`, a variable only pytest sets.  When it is absent nothing is
#   read, compared, logged, or raised -- resolution is exactly what it always was,
#   with the same parameter > environment > local override > template > dynamic
#   default order.  The guard inspects the FINAL resolved path (after
#   `os.path.abspath`), so `./data`, `data/../data`, and symlinked aliases all collide
#   with the real target instead of bypassing the check.
#
#   The refusal roots are HARDCODED in code (`<repo_root>/data`), deliberately NOT
#   inferred from the committed settings template -- that template is placeholder-only
#   after `L2.16`, so trusting its contents would silently disable the net.  The
#   operator's untracked `settings.local.json` is still inspected, because that is
#   where a real deployment records its live portfolio directory.
#
#   Escape hatch: `LIVETRADING_ALLOW_PRODUCTION_PATHS=1` for the rare test that
#   genuinely must point at the real cache / live portfolio (deliberate read-only
#   inspection tests).  The variable is honoured so an operator can always unblock
#   themselves instead of deleting this net.

_PYTEST_MARKER_ENV = "PYTEST_CURRENT_TEST"
_ALLOW_PRODUCTION_ENV = "LIVETRADING_ALLOW_PRODUCTION_PATHS"
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on", "y", "t"})
#: Environment variables StorageManager consults for each guarded directory, so the
#: actionable error can name the exact knob instead of a guessed variable name.
_PATH_ENV_VARS = {
    "data_dir": "LIVETRADING_DATA_DIR",
    "archive_dir": "LIVETRADING_ARCHIVE_DIR",
    "cache_dir": "LIVETRADING_CACHE_DIR",
}
#: Where the settings files live.  Resolved against `repo_root` (NOT against the
#: resolved `data_dir`), so that a local override can itself pin `data_dir`.
_SETTINGS_DIR_ENV = "LIVETRADING_SETTINGS_DIR"
_SETTINGS_DIR_REL = os.path.join("web", "livetrading", "data")
#: The committed TEMPLATE: placeholder-only, never machine-specific (L2.16).
_SETTINGS_TEMPLATE_NAME = "settings.json"
#: The operator's untracked override (git-ignored via `web/livetrading/.gitignore`).
_SETTINGS_LOCAL_NAME = "settings.local.json"


def settings_dir_for(repo_root: str) -> str:
    """Directory holding the settings template + local override for `repo_root`.

    `LIVETRADING_SETTINGS_DIR` relocates it (tests use this to stay hermetic; an
    operator can point it at an external deployment directory).  It is resolved from
    `repo_root` rather than from `data_dir` on purpose: the local override must be
    able to pin `data_dir` itself, which would be a chicken-and-egg otherwise.
    """
    override = os.environ.get(_SETTINGS_DIR_ENV)
    if override and str(override).strip():
        return os.path.abspath(override)
    return os.path.join(os.path.abspath(repo_root), _SETTINGS_DIR_REL)


class ProductionPathError(RuntimeError):
    """A pytest process tried to resolve a writable path onto live production state."""


def _canonical_path(path: Any) -> str:
    """Absolute, symlink- and `..`-resolved form of `path` for alias-proof comparison."""
    return os.path.realpath(os.path.abspath(os.fspath(path)))


def _is_within(path: Any, root: Any) -> bool:
    """True when `path` is `root` or a descendant of it (both canonicalized first)."""
    path_c = _canonical_path(path)
    root_c = _canonical_path(root)
    if path_c == root_c:
        return True
    try:
        return os.path.commonpath([path_c, root_c]) == root_c
    except ValueError:  # different drives (Windows): cannot possibly be nested
        return False


def _truthy_env(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in _TRUE_ENV_VALUES


def production_guard_active() -> bool:
    """True only when running under pytest without an explicit operator opt-in.

    Single source of truth for the gate: `LIVETRADING_ALLOW_PRODUCTION_PATHS=1`
    disables it, and outside pytest (`PYTEST_CURRENT_TEST` unset) it is always
    inactive, which is what keeps production resolution untouched.
    """
    return bool(os.environ.get(_PYTEST_MARKER_ENV)) and not _truthy_env(_ALLOW_PRODUCTION_ENV)


def production_path_roots(repo_root: str) -> List[Tuple[str, str]]:
    """(label, directory) pairs a pytest process must never resolve a writable path into.

    Two categories:
      1. `<repo_root>/data` -- the repo's production market cache (`cache.duckdb`).
         HARDCODED here on purpose: after L2.16 the committed settings template is
         placeholder-only, so deriving this root from file content would be a
         self-disabling guard.
      2. Any absolute directory the operator's untracked local override
         (`settings.local.json`) pins OUTSIDE the repo -- i.e. the live portfolio
         directory (and therefore its `<dir>/runs` archive, which the containment
         check catches as a descendant).  The committed template is never consulted.
    In-repo pins are skipped: they are either covered by (1) or ordinary workspace
    directories (e.g. `docs/universe`), which tests are allowed to read.
    """
    roots: List[Tuple[str, str]] = [
        (
            "the production market cache (<repo_root>/data, holds cache.duckdb)",
            os.path.join(repo_root, "data"),
        ),
    ]

    settings_dir = settings_dir_for(repo_root)
    local_path = os.path.join(settings_dir, _SETTINGS_LOCAL_NAME)
    try:
        with open(local_path, "r", encoding="utf-8") as f:
            local_settings = json.load(f)
    except Exception:
        local_settings = {}
    if not isinstance(local_settings, dict):
        return roots

    # Collect the out-of-repo pins, merging keys that live under the same root
    # (`data_dir=/live` and `archive_dir=/live/runs` are one location).
    pinned: List[Tuple[str, List[str]]] = []
    for key in ("data_dir", "archive_dir", "cache_dir"):
        value = local_settings.get(key)
        if not isinstance(value, str) or not value.strip() or not os.path.isabs(value):
            continue
        value_abs = os.path.abspath(value)
        if _is_within(value_abs, repo_root):
            continue
        if any(_is_within(value_abs, root) for _, root in roots):
            continue
        for known_root, keys in pinned:
            if _is_within(value_abs, known_root):
                keys.append(key)
                break
        else:
            pinned.append((value_abs, [key]))

    for known_root, keys in pinned:
        roots.append((
            f"the live portfolio directory pinned by the operator's local override "
            f"({local_path}, settings key(s) {', '.join(keys)})",
            known_root,
        ))
    return roots


def refuse_production_path(
    kind: str,
    path: str,
    source: str,
    roots: List[Tuple[str, str]],
) -> None:
    """Raise `ProductionPathError` if `path` lands on a live production location.

    `source` names the leg of the precedence chain that produced the path, so the
    message can tell the reader which knob to turn (`data_dir=` / env var /
    `settings.json`) instead of only that something is wrong.
    """
    for label, root in roots:
        if _is_within(path, root):
            raise ProductionPathError(
                f"Refusing to use {kind}={_canonical_path(path)} while running under pytest "
                f"({_PYTEST_MARKER_ENV} is set): it resolves into {label} "
                f"({_canonical_path(root)}), which is LIVE production state -- a test must "
                f"never read or write it.\n"
                f"  resolved from: {source}\n"
                f"  fix: pass an explicit {kind}=<temporary directory> to StorageManager "
                f"(or set the {_PATH_ENV_VARS.get(kind, 'LIVETRADING_' + kind.upper() + '_DIR')} "
                f"environment variable), e.g. "
                f"StorageManager({kind}=tmp_path / '{kind}'), and keep test data under "
                f"the OS temporary root.\n"
                f"  If this test genuinely must use production paths, opt in explicitly "
                f"with {_ALLOW_PRODUCTION_ENV}=1."
            )


def _first_defined(*candidates: Tuple[str, Any]) -> Tuple[Any, str]:
    """First truthy (value, source-label) pair -- the historical `a or b or c` chain.

    Returns the source label too, purely so the pytest guard can name the exact leg
    that resolved a bad path.  Semantics are identical to `or`-chaining (falsy
    values such as None/""/0 are skipped).
    """
    for label, value in candidates:
        if value:
            return value, label
    return None, ""


# --------------------------------------------------------------------------- #
# (L2.62) Same-day run INSTANCES: `<date>/` for the first run, `<date>/<HHMMSS>/` after
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (why this exists -- 2026-10-27 archive):
#   A dated run directory used to be reused verbatim for every run of that session, and
#   both stages MERGE their fields into one `summary.json`.  The real
#   `2026-10-27/summary.json` therefore ended up holding `deploy_status="SUCCESS"` next
#   to `error_detail="KeyboardInterrupt"`, with `deploy_stdout` (UTC 03:06) older than
#   `health_stdout` (UTC 04:31): two different runs, one file, no way to tell which
#   field came from which round.  Forensics on "did the 04:31 run deploy?" is then
#   answered by a mixture, not by a record.
#
#   Layout rule (deliberately asymmetric, for backward compatibility):
#     * the FIRST run of a session still writes the flat `<archive>/<strategy>/<universe>/<date>/`
#       -- byte-identical to every archive written before 2026-10-29;
#     * every LATER run of the same session writes `<date>/<HHMMSS>/`, and starts its
#       `summary.json` from an EMPTY dict (no cross-run inheritance at all).
#   Existing flat directories are NEVER migrated or renamed: readers must support both.
#
#   Selection is by the instance's OWN declared write time, never mtime: `_instance_sort_key`
#   orders on `summary.json`'s `timestamp` first (the `HHMMSS` name carries no DATE, so a
#   later-day re-execution against the same `as_of` date can be lexicographically smaller
#   than the round it supersedes), falling back to the `HHMMSS` name for a summary-less
#   instance and using it as the deterministic tiebreak.  Never mtime: an archive
#   copied/restored from a backup can have arbitrary mtimes.
_INSTANCE_DIR_RE = re.compile(r"^\d{6}$")
_RUN_INSTANCE_SPLIT_ENV = "LIVETRADING_RUN_INSTANCE_SPLIT"
#: D8 (2026-10-29): prefer a real `<date>/<HHMMSS>/` instance's state over a flat
#: Stage-1-only seed.  Default ON; `=0` restores the pre-fix listing/resolution.
_PREFER_INSTANCE_STATE_ENV = "LIVETRADING_PREFER_INSTANCE_STATE"
#: In-process same-second idempotency: candidate dir -> dir.  Bounded (the oldest keys are
#: dropped) because this is a long-lived web process, not a single-shot script.
#:
#: Scope is deliberately the INSTANCE branch only (`<date>/<HHMMSS>`), see
#: `allocate_run_instance_dir`: the flat first-of-session directory is an ALREADY-WRITTEN
#: round, so re-entering it in the same second would merge two rounds into one archive
#: entry -- the exact failure L2.62 removed -- rather than dedupe a double-click.
_PENDING_INSTANCE_DIRS: Dict[str, str] = {}
_PENDING_INSTANCE_LIMIT = 256


def is_instance_dir_name(name: Optional[str]) -> bool:
    """True for an `HHMMSS` instance directory name (exactly six digits)."""
    return bool(name) and bool(_INSTANCE_DIR_RE.match(str(name)))


def run_instance_split_enabled(split: Optional[bool] = None) -> bool:
    """Whether same-day reruns get their own instance dir (default ON).

    `LIVETRADING_RUN_INSTANCE_SPLIT=0` is the documented grey-release escape hatch: every
    allocation collapses back to the flat `<date>/` directory, i.e. the pre-L2.62
    behaviour, without touching any archive or caller.
    """
    if split is not None:
        return bool(split)
    raw = os.environ.get(_RUN_INSTANCE_SPLIT_ENV)
    if raw is None or str(raw).strip() == "":
        return True
    return _truthy_env(_RUN_INSTANCE_SPLIT_ENV)


def prefer_instance_state_enabled() -> bool:
    """Whether instance-state resolution outranks a flat Stage-1-only seed (default ON).

    D8 (2026-10-29 incident).  `LIVETRADING_PREFER_INSTANCE_STATE=0` is the documented
    grey-release escape hatch: it restores the pre-fix behaviour (a flat `<date>/` that
    merely holds Stage 1's `summary.json` is listed as a run alongside `<date>/<HHMMSS>/`)
    without touching the archive or any caller.
    """
    raw = os.environ.get(_PREFER_INSTANCE_STATE_ENV)
    if raw is None or str(raw).strip() == "":
        return True
    return _truthy_env(_PREFER_INSTANCE_STATE_ENV)


def list_instances_for_date(date_dir: Optional[str]) -> List[str]:
    """Run dirs of ONE dated directory, OLD -> NEW (flat layout first, then instances).

    The flat `<date>/` directory is included when it is itself a run dir, because it is
    the chronological FIRST instance of that session (see the layout rule above).  A
    directory that only CONTAINERS instances (`is_run_dir` false) is not included, so a
    reader can never mistake a bare container for a run.  Never consults mtime.

    (2026-11-04) The `HHMMSS` instances are ordered by `_instance_sort_key` -- the same
    helper as `resolve_latest_instance_dir` / `list_runs`: `summary.json`'s `timestamp`
    first, the directory name as fallback and tiebreak.  The name alone is NOT a
    chronological order: it carries no date, so a later-day re-execution against the same
    `as_of` date gets a lexicographically SMALLER name (real case: `205541/` written
    2026-11-04 supersedes `210229/` written 2026-11-03, yet sorts below it).  Every
    consumer of this function walks it `reversed(...)`, i.e. "newest first", so before this
    change a name-ordered walk handed them the empty aborted instance first.

    The flat dir deliberately stays UNCONDITIONALLY first (i.e. last after `reversed`),
    not key-ordered: that ordering is a contract of the layout rule ("the flat dir IS the
    session's first run"), and it is what keeps a D8 Stage-1-only seed in the LAST-resort
    position even if its `summary.json` carries a later timestamp than a real instance.
    """
    if not date_dir or not os.path.isdir(date_dir):
        return []
    try:
        names = os.listdir(date_dir)
    except OSError:
        return []
    instances = [
        name
        for name in names
        if is_instance_dir_name(name) and os.path.isdir(os.path.join(date_dir, name))
    ]
    instances.sort(key=lambda name: _instance_sort_key(os.path.join(date_dir, name)))
    out: List[str] = []
    if is_run_dir(date_dir):
        out.append(date_dir)
    out.extend(os.path.join(date_dir, name) for name in instances)
    return out


#: Summary keys a Stage-1 round writes ONLY when it refused/failed.
_INSTANCE_FAILURE_SUMMARY_KEYS: Tuple[str, ...] = ("error_kind", "error_headline")

#: `as_of` sentinel for an UNDATED carry-forward read (`get_account_state()` with no date).
#: `scripts.live_preflight.list_prior_state_candidates` keeps only date directories that
#: sort STRICTLY BELOW `as_of`, so a high sentinel means "every date, including today" --
#: the set the pre-D2 linear scan covered -- while the resolvers' own admissibility rules
#: still apply unchanged. It is never written to a file.
_NO_DATE_PRIOR_STATE_AS_OF = "9999-12-31"


def _instance_state_is_trustworthy(instance_dir: Optional[str]) -> bool:
    """Whether a run dir's `account_state.json` may be used as a cross-day seed.

    INCIDENT (2026-11-08/184755).  `--as-of-date 2026-11-08` (a Sunday) was rejected by
    the Stage-1 child's market-clock gate, but the web layer had ALREADY allocated
    `2026-11-08/184755/` and copied the newest at-or-before state into it
    (`base_version=1.8.0`, an 11-05 book) before launching that child.  The instance then
    carried a *failed* round's `summary.json` plus a plausible-looking state file, and
    `latest_account_state_at_or_before` -- which used to walk dates/instances newest-first
    and return the first EXISTING `account_state.json` -- handed that orphan to Stage 2
    ahead of the 11-06 dirs holding the real `2.0.0` book.  Stage 2 refused with
    `LiveDumpPreflightError` (1.8.0 vs 2.0.0).

    This predicate answers one question only: **did this round complete a healthy
    Stage 1?**  A directory that never ran (no `summary.json`, i.e. a legacy archive) or
    that ran Stage 1 successfully is accepted; a directory whose summary records a
    non-`SUCCESS` health status, or a refusal (`error_kind` / `error_headline`) without a
    health status at all, is skipped as a seed source.

    NOT a version check and NOT a substitution for one: WHICH instance is seeded changes
    here, the version stamping does not.  The fail-closed parity contract stays in
    `scripts/live_preflight.py::assert_account_state_version_parity` (untouched) -- a
    wrong-version state that somehow reaches Stage 2 still refuses.

    Deliberately tolerant where the summary cannot answer: a missing / unparseable /
    non-object `summary.json` is treated as "no verdict recorded" (legacy behaviour),
    never as a failure, so old archives keep seeding and a half-written summary cannot
    silently break the carry-forward chain.

    `deploy_status` is intentionally IGNORED: a healthy Stage-1 round whose Stage 2
    attempt failed still owns the lifecycle/streak state that the next round must
    continue from.
    """
    if not instance_dir:
        return True
    summary_path = os.path.join(str(instance_dir), "summary.json")
    if not os.path.exists(summary_path):
        return True
    try:
        with open(summary_path, "r", encoding="utf-8") as f:
            summary = json.load(f)
    except (OSError, ValueError):
        return True
    if not isinstance(summary, dict):
        return True

    status = summary.get("health_status")
    if status is not None and str(status).strip():
        return str(status).strip().upper() == "SUCCESS"
    for key in _INSTANCE_FAILURE_SUMMARY_KEYS:
        value = summary.get(key)
        if value is not None and str(value).strip():
            return False
    return True


def has_stage2_artifact(path: Optional[str]) -> bool:
    """True when a run dir carries a Stage-2 order artifact (evidence Stage 2 ran).

    D8 (2026-10-29 incident): the flat `<date>/` directory is the session's FIRST
    instance, so `summary.json`/`account_state.json` alone cannot tell "a Stage-2 round
    that happens to have no ticket" apart from "a Stage-1 health-gate seed that never
    deployed".  Only a ticket / planned-post book proves Stage 2 actually ran there, and
    that is the discriminator used to keep a Stage-1-only seed from shadowing the real
    instance's state.

    `holdings.json` is deliberately NOT in this list: Stage 2 writes the PRE-trade input
    book into the run dir BEFORE launching the child, so it exists during the deploy
    window and proves nothing about a completed round (this is the same reasoning that
    keeps `get_previous_post_holdings` from using it as a reference).
    """
    if not path:
        return False
    try:
        files = set(os.listdir(path))
    except OSError:
        return False
    return bool(
        files
        & {
            "live_trading_ticket.json",
            "live_trading_ticket.csv",
            "netted_trading_ticket.json",
            "netted_trading_ticket.csv",
            "post_holdings.json",
            # AT8's `effective_params.json` is deliberately NOT in this list: the runner
            # writes it BEFORE it builds/emits the ticket, so a Stage-2 attempt that
            # refuses or crashes between the provenance write and the order artifact would
            # otherwise masquerade as a completed round (and shadow the real instance's
            # state / distrust its own `holdings.json`). Provenance is not an order.
        }
    )


def instance_subdirs(date_dir: Optional[str]) -> List[str]:
    """Only the `HHMMSS` subdirectories of a dated directory (never the flat dir)."""
    if not date_dir or not os.path.isdir(date_dir):
        return []
    try:
        names = os.listdir(date_dir)
    except OSError:
        return []
    return sorted(
        name
        for name in names
        if is_instance_dir_name(name) and os.path.isdir(os.path.join(date_dir, name))
    )


def _read_instance_timestamp(run_dir: Optional[str]) -> str:
    """`summary.json`'s `timestamp` for one run dir, or `""` when it cannot be read.

    Defensive by contract: a missing/unreadable/malformed summary, a non-dict payload, or a
    non-string `timestamp` all degrade to `""`, so a listing/render path can never blow up
    on a half-written archive entry.  The value is an ISO-8601 UTC string, which is why a
    plain string comparison is chronological.
    """
    if not run_dir:
        return ""
    try:
        with open(os.path.join(str(run_dir), "summary.json"), "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    stamp = payload.get("timestamp")
    return stamp.strip() if isinstance(stamp, str) else ""


def _instance_sort_key(run_dir: Optional[str]) -> Tuple[str, str, str]:
    """Ordering key for one run dir: declared write time first, `HHMMSS` name second.

    Shape `(timestamp, hhmmss, basename)`:

    1. **`timestamp`** -- the instance's own `summary.json` `timestamp` (ISO-8601 UTC, so
       lexicographic == chronological).  This is the PRIMARY key because the directory
       name carries no date: a later-day re-execution against the same `as_of` date gets a
       lexicographically SMALLER `HHMMSS` than the earlier round it supersedes (real case:
       `205541/` written 2026-11-04 vs `210229/` written 2026-11-03), so name-only ordering
       served the empty aborted round and hid the real deploy.
    2. **`hhmmss`** -- the directory basename when it matches `^\\d{6}$`, else `""`.  This
       is the FALLBACK for a summary-less/legacy instance (which gets `timestamp == ""` and
       therefore ranks below any instance that declares a time), and the deterministic
       tiebreak between instances that share one timestamp.
    3. **`basename`** -- raw directory name, so the key stays a total order even for names
       that are not `HHMMSS` stamps.

    mtime is NEVER consulted (a restored archive has arbitrary mtimes).  The two call
    sites -- `resolve_latest_instance_dir` and `StorageManager.list_runs` -- both go
    through this helper so their "latest" can never drift apart.
    """
    path = str(run_dir or "")
    name = os.path.basename(os.path.normpath(path)) if path else ""
    stamp = name if is_instance_dir_name(name) else ""
    return (_read_instance_timestamp(path), stamp, name)


def resolve_latest_instance_dir(date_dir: Optional[str]) -> Optional[str]:
    """Newest run dir of a dated directory: max instance subdir, else the flat dir.

    "Newest" is the instance's own `summary.json` `timestamp`, with the `HHMMSS` directory
    name as the fallback for a summary-less (legacy/partially-written) instance and as the
    tiebreak -- see `_instance_sort_key`.  mtime is never read (a restored archive would
    otherwise reorder the chain).  Returns `date_dir` unchanged when the directory does not
    exist or carries no instance subdirectory, which is exactly the pre-L2.62 flat layout.
    """
    if not date_dir or not os.path.isdir(date_dir):
        return date_dir
    instances = instance_subdirs(date_dir)
    if not instances:
        return date_dir
    newest = max(
        instances,
        key=lambda name: _instance_sort_key(os.path.join(date_dir, name)),
    )
    return os.path.join(date_dir, newest)


def _advance_hhmmss(stamp: str, seconds: int = 1) -> str:
    """Increment an `HHMMSS` token's seconds field, keeping it six digits.

    The spec says "collision -> increment the suffix"; the suffix here IS the seconds
    field, deliberately: a non-numeric suffix (`091500_1`) would no longer match
    `^\\d{6}$` and would therefore be INVISIBLE to `resolve_latest_instance_dir` -- the
    newest run would silently stop being the one readers pick.  Wraps at midnight.
    """
    try:
        total = int(stamp[:2]) * 3600 + int(stamp[2:4]) * 60 + int(stamp[4:6])
    except (TypeError, ValueError):
        total = 0
    total = (total + seconds) % 86400
    return f"{total // 3600:02d}{(total % 3600) // 60:02d}{total % 60:02d}"


def allocate_run_instance_dir(
    base_dir: str,
    *,
    now: Optional[datetime] = None,
    split: Optional[bool] = None,
) -> str:
    """Return the directory THIS run should write to, creating it atomically.

    * split disabled (`split=False` / `LIVETRADING_RUN_INSTANCE_SPLIT=0`) -> `base_dir`;
    * `base_dir` absent  -> create it and return it (the session's FIRST run stays flat);
    * otherwise          -> `base_dir/<HHMMSS>`, created with `os.makedirs(exist_ok=False)`
      so two processes can never pick the same directory.  A collision (already-existing
      stamp, e.g. another process in the same second, or a pre-seeded archive) advances
      the stamp by one second and retries.

    Same-second idempotency is IN-PROCESS and applies to the INSTANCE branch ONLY: two
    calls for the same `base_dir` within the same second return the same
    `base_dir/<HHMMSS>` (`_PENDING_INSTANCE_DIRS`), so a double-click cannot fragment one
    round into two archive entries.  Across seconds it always allocates a new instance --
    that is the whole point of L2.62.  It is also NOT restart-tolerant: a new process
    re-reads the disk, where the stamp already exists, and advances it by a second.

    The FIRST-of-session (flat) branch is deliberately NOT idempotent: its second call
    sees `base_dir` already present and allocates `<HHMMSS>`.  Reusing the flat directory
    in the same second would mean writing a SECOND round into an already-written round's
    directory (`summary.json` + ticket + health report all present) -- i.e. exactly the
    cross-round merge L2.62 exists to prevent, which is a worse outcome than an extra
    instance.  Callers that must not be re-entered at all (Stage 2 double-click)
    additionally use `ExecutionService._pending_stage2`.
    """
    base = os.path.abspath(str(base_dir))
    if not run_instance_split_enabled(split):
        os.makedirs(base, exist_ok=True)
        return base
    if not os.path.isdir(base):
        os.makedirs(base, exist_ok=True)
        return base

    stamp = (now or datetime.now()).strftime("%H%M%S")
    attempts = 0
    while attempts < 120:
        attempts += 1
        candidate = os.path.join(base, stamp)
        cached = _PENDING_INSTANCE_DIRS.get(candidate)
        if cached:
            return cached
        try:
            os.makedirs(candidate, exist_ok=False)
        except FileExistsError:
            stamp = _advance_hhmmss(stamp)
            continue
        if len(_PENDING_INSTANCE_DIRS) >= _PENDING_INSTANCE_LIMIT:
            _PENDING_INSTANCE_DIRS.pop(next(iter(_PENDING_INSTANCE_DIRS)), None)
        _PENDING_INSTANCE_DIRS[candidate] = candidate
        return candidate
    raise RuntimeError(
        f"Could not allocate a run instance directory under {base} (120 HHMMSS collisions)"
    )


class StorageManager:
    """Manages paths, settings, custom universes, holdings, account states, and daily archives."""

    def __init__(
        self,
        repo_root: Optional[str] = None,
        data_dir: Optional[str] = None,
        archive_dir: Optional[str] = None,
        strategy_dir: Optional[str] = None,
        universe_dir: Optional[str] = None,
        cache_dir: Optional[str] = None,
        stage1_script: Optional[str] = None,
        stage2_script: Optional[str] = None,
        python_executable: Optional[str] = None,
        settings_dir: Optional[str] = None,
    ):
        # 1. Resolve repo_root
        self.repo_root = (
            repo_root
            or os.environ.get("LIVETRADING_REPO_ROOT")
            or find_repo_root()
        )
        self.repo_root = os.path.abspath(self.repo_root)

        # 1b. Pytest-only production-path net (a single env lookup in production).
        #     Disabled entirely unless PYTEST_CURRENT_TEST is set, so resolution is
        #     byte-for-byte unchanged for the live app, the CLI and the scripts.
        _prod_guard_active = production_guard_active()
        _prod_roots: List[Tuple[str, str]] = (
            production_path_roots(self.repo_root) if _prod_guard_active else []
        )

        def _guard_pytest_path(kind: str, value: str, source: str) -> None:
            """Refuse to resolve a writable directory onto live production state under pytest."""
            if _prod_guard_active:
                refuse_production_path(kind, value, source, _prod_roots)

        # 2. Settings: committed TEMPLATE (placeholders only) + untracked LOCAL override.
        #    Both live in `settings_dir`, which is resolved from repo_root (NOT from
        #    data_dir) precisely so a local override can pin `data_dir` itself.
        self.settings_dir = os.path.abspath(settings_dir) if settings_dir else settings_dir_for(self.repo_root)
        self.settings_template_file = os.path.join(self.settings_dir, _SETTINGS_TEMPLATE_NAME)
        self.settings_local_file = os.path.join(self.settings_dir, _SETTINGS_LOCAL_NAME)
        template_settings = self._load_json(self.settings_template_file, default={})
        local_settings = self._load_json(self.settings_local_file, default={})
        if not isinstance(template_settings, dict):
            template_settings = {}
        if not isinstance(local_settings, dict):
            local_settings = {}
        #: Effective file-provided settings: LOCAL OVERRIDE WINS over the template.
        saved_settings: Dict[str, Any] = {**template_settings, **local_settings}
        #: Write target for `update_settings`.  NEVER the committed template -- the UI
        #: must not be able to rewrite a tracked file with machine-specific paths.
        self.settings_file = self.settings_local_file

        def _file_setting(key: str) -> Tuple[str, Any]:
            """(source-label, value) for a key, local override before template.

            Matches `_first_defined`'s (label, value) pair order, so the pytest guard
            can name the exact file/key that produced a refused path.
            """
            local_value = local_settings.get(key)
            if local_value:
                return f"settings.local.json key '{key}' ({self.settings_local_file})", local_value
            template_value = template_settings.get(key)
            if template_value:
                return f"settings.json template key '{key}' ({self.settings_template_file})", template_value
            return "", None

        # 3. Base data_dir
        _data_dir_value, _data_dir_source = _first_defined(
            ("explicit data_dir argument", data_dir),
            ("LIVETRADING_DATA_DIR environment variable", os.environ.get("LIVETRADING_DATA_DIR")),
            _file_setting("data_dir"),
            (
                "dynamic default <repo_root>/web/livetrading/data",
                os.path.join(self.repo_root, "web", "livetrading", "data"),
            ),
        )
        self.data_dir = os.path.abspath(_data_dir_value)
        # Guard BEFORE makedirs: a refused path must not be created on disk.
        _guard_pytest_path("data_dir", self.data_dir, _data_dir_source)
        os.makedirs(self.data_dir, exist_ok=True)

        # 4. Resolve remaining paths with hierarchy:
        #    Parameter > Env > settings.local.json > settings.json template > Dynamic Default
        _archive_dir_value, _archive_dir_source = _first_defined(
            ("explicit archive_dir argument", archive_dir),
            ("LIVETRADING_ARCHIVE_DIR environment variable", os.environ.get("LIVETRADING_ARCHIVE_DIR")),
            _file_setting("archive_dir"),
            ("dynamic default <data_dir>/runs", os.path.join(self.data_dir, "runs")),
        )
        self.archive_dir = os.path.abspath(_archive_dir_value)
        # The daily run archive IS a production write target: a deployment's local
        # override pins it to `<live portfolio>/runs`, and the dynamic default lands
        # inside data_dir. Guarded for the same reason as cache_dir.
        _guard_pytest_path("archive_dir", self.archive_dir, _archive_dir_source)
        os.makedirs(self.archive_dir, exist_ok=True)

        self.strategy_dir = os.path.abspath(
            strategy_dir
            or os.environ.get("LIVETRADING_STRATEGY_DIR")
            or saved_settings.get("strategy_dir")
            or os.path.join(self.repo_root, "pipeline", "research_strategy", "results", "strategy_dumps")
        )

        self.universe_dir = os.path.abspath(
            universe_dir
            or os.environ.get("LIVETRADING_UNIVERSE_DIR")
            or saved_settings.get("universe_dir")
            or os.path.join(self.repo_root, "docs", "universe")
        )

        _cache_dir_value, _cache_dir_source = _first_defined(
            ("explicit cache_dir argument", cache_dir),
            ("LIVETRADING_CACHE_DIR environment variable", os.environ.get("LIVETRADING_CACHE_DIR")),
            _file_setting("cache_dir"),
            ("dynamic default <repo_root>/data", os.path.join(self.repo_root, "data")),
        )
        self.cache_dir = os.path.abspath(_cache_dir_value)
        _guard_pytest_path("cache_dir", self.cache_dir, _cache_dir_source)

        self.stage1_script = os.path.abspath(
            stage1_script
            or os.environ.get("LIVETRADING_STAGE1_SCRIPT")
            or saved_settings.get("stage1_script")
            or os.path.join(self.repo_root, "scripts", "check_live_portfolio_health.py")
        )

        stage2_candidate = (
            stage2_script
            or os.environ.get("LIVETRADING_STAGE2_SCRIPT")
            or saved_settings.get("stage2_script")
            or os.path.join(self.repo_root, "scripts", "run_live_strategy.py")
        )
        universal_candidate = os.path.join(self.repo_root, "scripts", "run_live_strategy.py")
        if not stage2_candidate or "run_live_four_state_blend.py" in stage2_candidate or not os.path.exists(stage2_candidate):
            stage2_candidate = universal_candidate
        self.stage2_script = os.path.abspath(stage2_candidate)
        self.multi_netting_script = os.path.abspath(os.path.join(self.repo_root, "scripts", "run_live_multi_strategy.py"))

        resolved_py = (
            python_executable
            or os.environ.get("LIVETRADING_PYTHON_BIN")
            or saved_settings.get("python_executable")
        )
        if not resolved_py:
            pipeline_py = os.path.join(self.repo_root, "pipeline", ".venv", "bin", "python")
            web_py = os.path.join(self.repo_root, "web", "livetrading", ".venv", "bin", "python")
            if os.path.exists(pipeline_py):
                resolved_py = pipeline_py
            elif os.path.exists(web_py):
                resolved_py = web_py
            else:
                resolved_py = sys.executable

        self.python_executable = os.path.abspath(resolved_py)

        # Detect local MarketDB availability
        has_marketdb = False
        try:
            from common.financial_api import _resolve_duckdb_path
            has_marketdb = _resolve_duckdb_path() is not None
        except Exception:
            pass

        default_provider_fallback = "marketdb" if has_marketdb else "synthetic"
        self.default_data_provider = saved_settings.get("default_data_provider") or default_provider_fallback
        self.default_portfolio_value = float(saved_settings.get("default_portfolio_value", 100000.0))
        self.default_strategy_key = saved_settings.get("default_strategy_key") or "chan_four_state_blend"
        self.default_start_date = saved_settings.get("default_start_date") or "2024-01-01"

        # Files in data_dir
        # (2026-10-30) `current_holdings.json` / `account_state.json` are GONE as writable
        # attributes on purpose: the web `data/` dir holds CONFIGURATION only. Holdings and
        # account state live exclusively in the run archive -- three duplicate copies of
        # the book let already-sold lots resurrect. See `_LEGACY_STATE_FILENAMES`.
        self.custom_universes_file = os.path.join(self.data_dir, "custom_universes.json")

        # A pre-fix checkout may still carry the legacy global state files. Nothing reads
        # or writes them any more; name them once so an operator knows to quarantine them.
        self._warn_legacy_state_files()

    def _warn_legacy_state_files(self) -> None:
        """WARN (once, at construction) about left-over global state files. Never reads them.

        (2026-10-30) These files are no longer part of the book. They are not deleted
        automatically -- they may be the only record of a manual correction -- but their
        mere existence is a trap for an operator who expects edits there to matter, so
        every startup names them and points at the quarantine convention. Contents are
        deliberately NOT loaded: reading them is exactly the defect being removed.
        """
        for name in _LEGACY_STATE_FILENAMES:
            path = os.path.join(self.data_dir, name)
            if os.path.exists(path):
                logger.warning(
                    "Legacy live-trading state file %s is IGNORED (never read, never "
                    "written): holdings/account state live only in the run archive "
                    "(<archive>/<strategy>/<universe>/<date>[/<HHMMSS>]/). Rename it to a "
                    "non-.json path, e.g. %s, so no *.json scan can pick it up.",
                    path,
                    os.path.join(self.data_dir, "_quarantine", name + ".quarantined-<date>"),
                )

    def _load_json(self, path: str, default: Any = None) -> Any:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return default
        return default

    def _save_json(self, path: str, data: Any) -> None:
        abs_path = os.path.abspath(path)
        parent_dir = os.path.dirname(abs_path)
        os.makedirs(parent_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(abs_path)}.",
            suffix=".tmp",
            dir=parent_dir,
        )
        closed = False
        try:
            f = os.fdopen(fd, "w", encoding="utf-8")
            closed = True
            with f:
                json.dump(data, f, indent=2, ensure_ascii=False, default=str)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, abs_path)
        except BaseException:
            if not closed:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise

    # --------------------------------------------------------------------------
    # Settings Management
    # --------------------------------------------------------------------------
    def get_settings(self) -> Dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "strategy_dir": self.strategy_dir,
            "universe_dir": self.universe_dir,
            "data_dir": self.data_dir,
            "archive_dir": self.archive_dir,
            "cache_dir": self.cache_dir,
            "stage1_script": self.stage1_script,
            "stage2_script": self.stage2_script,
            "multi_netting_script": self.multi_netting_script,
            "python_executable": self.python_executable,
            "default_data_provider": self.default_data_provider,
            "default_portfolio_value": self.default_portfolio_value,
            "default_strategy_key": self.default_strategy_key,
            "default_start_date": self.default_start_date,
        }

    def update_settings(self, new_settings: Dict[str, Any]) -> Dict[str, Any]:
        """Persist operator-edited settings to the UNTRACKED local override file.

        The write target is ``web/livetrading/data/settings.local.json`` (git-ignored),
        NEVER the committed ``settings.json`` template -- so the UI can pin a
        deployment's real paths without ever dirtying the repository (L2.16).
        """
        current = self.get_settings()
        for k, v in new_settings.items():
            if v is not None and k in current:
                setattr(self, k, v)
                current[k] = v
        self._save_json(self.settings_file, current)
        return current

    # --------------------------------------------------------------------------
    # Custom Universes Management
    # --------------------------------------------------------------------------
    def list_custom_universes(self) -> List[Dict[str, Any]]:
        raw = self._load_json(self.custom_universes_file, default=[])
        if isinstance(raw, dict):
            # In case saved as a map name -> obj
            return list(raw.values())
        return raw if isinstance(raw, list) else []

    def save_custom_universe(self, name: str, symbols: List[str], description: str = "") -> Dict[str, Any]:
        universes = self.list_custom_universes()
        # Clean symbols
        cleaned_symbols = [s.strip().upper() for s in symbols if s and s.strip()]
        new_entry = {
            "name": name.strip(),
            "description": description.strip(),
            "symbols": cleaned_symbols,
            "count": len(cleaned_symbols),
        }
        # Replace if exists, else append
        updated = [u for u in universes if u.get("name") != new_entry["name"]]
        updated.append(new_entry)
        self._save_json(self.custom_universes_file, updated)
        return new_entry

    def delete_custom_universe(self, name: str) -> bool:
        universes = self.list_custom_universes()
        filtered = [u for u in universes if u.get("name") != name]
        if len(filtered) < len(universes):
            self._save_json(self.custom_universes_file, filtered)
            return True
        return False

    # --------------------------------------------------------------------------
    # Discovery: Strategies & Universes
    # --------------------------------------------------------------------------
    def _extract_strategy_metadata(self, data: Dict[str, Any], filename: str) -> Tuple[str, str]:
        """Extract (strategy_key, human_readable_strategy_name) from strategy JSON metadata."""
        spec_name = None
        if isinstance(data.get("research_strategy_spec"), dict):
            entry = data["research_strategy_spec"].get("entry_data", {})
            if isinstance(entry, dict) and entry.get("name"):
                spec_name = str(entry["name"]).strip()

        name_field = data.get("strategy_name") or data.get("name")
        if name_field and isinstance(name_field, str):
            clean_nf = name_field.strip()
            if clean_nf and not clean_nf.endswith(".json") and clean_nf.lower() != "strategy":
                spec_name = spec_name or clean_nf

        template_name = str(data.get("template_name", "")).strip()
        if not spec_name and template_name:
            spec_name = template_name.replace("_", " ").title()

        clean_file = os.path.splitext(filename)[0]
        clean_file_fmt = clean_file.removesuffix("_strategy").replace("_", " ").title()
        strategy_name = spec_name or clean_file_fmt

        strategy_key = (
            data.get("strategy_key")
            or template_name
            or clean_file.removesuffix("_strategy")
        ).strip().lower()

        return strategy_key, strategy_name

    def resolve_keys(
        self,
        strategy_file: str,
        universe_file: Optional[str] = None,
        custom_symbols: Optional[List[str]] = None,
        custom_name: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Tuple[str, str, str, str]:
        """Resolve (strategy_key, universe_key, strategy_name, universe_name)."""
        # 1. Strategy
        strat_key = strategy_key or "default_strategy"
        strat_name = "Default Strategy"
        if strategy_file:
            strat_path = strategy_file
            if not os.path.isabs(strat_path):
                cand = os.path.join(self.strategy_dir, strategy_file)
                cand_repo = os.path.join(self.repo_root, strategy_file)
                if os.path.exists(cand):
                    strat_path = cand
                elif os.path.exists(cand_repo):
                    strat_path = cand_repo
            strat_data = self._load_json(strat_path, default={}) if os.path.exists(strat_path) else {}
            fname = os.path.basename(strat_path)
            extracted_key, extracted_name = self._extract_strategy_metadata(strat_data, fname)
            if not strategy_key:
                strat_key = extracted_key
            strat_name = extracted_name

        # 2. Universe
        # If custom_name is not provided but custom_symbols match a saved universe, auto-detect custom_name
        if not custom_name and custom_symbols:
            req_set = set(s.strip().upper() for s in custom_symbols if s and s.strip())
            for c in self.list_custom_universes():
                c_set = set(s.strip().upper() for s in c.get("symbols", []) if s and s.strip())
                if c_set and c_set == req_set:
                    custom_name = c.get("name")
                    break

        if custom_name:
            c_slug = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fa5]+", "_", custom_name).strip("_").lower()
            univ_key = universe_key or f"custom_{c_slug}"
            univ_name = f"★ {custom_name} (Custom)"
        elif custom_symbols and len(custom_symbols) > 0 and (not universe_file or universe_file == "__CUSTOM__"):
            sym_count = len(custom_symbols)
            univ_key = universe_key or f"custom_{sym_count}_symbols"
            univ_name = f"Custom Universe ({sym_count} symbols)"
        elif universe_file and universe_file != "__CUSTOM__":
            clean_u = os.path.basename(universe_file)
            folder = os.path.basename(os.path.dirname(universe_file))
            # (P0) One owner for the path -> key rule: `universe_key_from_path`.
            # This used to re-derive it with the hardcoded ("universe", "docs", ".")
            # parent test, while `discover_universes` tested the configured
            # `universe_dir`'s basename -- two spellings that diverge the moment
            # `universe_dir` is not `docs/universe` (see the helper's docstring).
            derived_key = universe_key_from_path(universe_file, self.universe_dir)
            univ_key = universe_key or derived_key
            univ_name = f"{folder}/{clean_u}" if folder and folder not in ("universe", "docs", ".") else clean_u
        else:
            univ_key = universe_key or "default_universe"
            univ_name = "Default Universe"

        return strat_key, univ_key, strat_name, univ_name

    def discover_strategies(self) -> List[Dict[str, Any]]:
        results = []
        dirs_to_scan = [self.strategy_dir]
        # Also include generator results if present and different
        gen_dir = os.path.join(self.repo_root, "pipeline", "strategy_generator", "results")
        if os.path.isdir(gen_dir) and gen_dir not in dirs_to_scan:
            dirs_to_scan.append(gen_dir)

        for d in dirs_to_scan:
            if not os.path.exists(d):
                continue
            for root, _, files in os.walk(d):
                for f in files:
                    if f.endswith(".json") and "strategy" in f.lower():
                        full_path = os.path.join(root, f)
                        rel_path = os.path.relpath(full_path, self.repo_root)
                        data = self._load_json(full_path)
                        if isinstance(data, dict) and "template_name" in data:
                            strategy_key, strategy_name = self._extract_strategy_metadata(data, f)
                            tpl = str(data.get("template_name", "")).lower()
                            params = data.get("params", {})
                            is_blend = "blend" in tpl or "blend" in strategy_key
                            category = "Blend Ensemble" if is_blend else "Single Strategy"
                            results.append({
                                "name": strategy_name,
                                "strategy_name": strategy_name,
                                "strategy_key": strategy_key,
                                "filename": f,
                                "path": full_path,
                                "rel_path": rel_path,
                                "template_name": data.get("template_name", ""),
                                "cash_proxy": params.get("cash_proxy", "BIL"),
                                "description": data.get("description", ""),
                                "is_blend": is_blend,
                                "category": category,
                                "weighting_mode": params.get("blend_weighting_mode"),
                                "orthogonalization": params.get("blend_enable_orthogonalization"),
                            })

        # Prioritize production blend strategies at the top of the UI selector
        def _strat_sort_key(x):
            k = x.get("strategy_key", "")
            if k == "chan_four_state_blend":
                return (0, x.get("strategy_name", ""))
            if k == "chan_risk_managed_blend":
                return (1, x.get("strategy_name", ""))
            if k == "chan_crisis_shield_blend":
                return (2, x.get("strategy_name", ""))
            if k == "chan_dual_hybrid_blend":
                return (3, x.get("strategy_name", ""))
            if x.get("is_blend"):
                return (4, x.get("strategy_name", ""))
            return (5, x.get("strategy_name", ""))

        results.sort(key=_strat_sort_key)
        return results

    def discover_universes(self) -> List[Dict[str, Any]]:
        universes = []
        # 1. Pre-defined from universe_dir
        if os.path.exists(self.universe_dir):
            for root, _, files in os.walk(self.universe_dir):
                for f in files:
                    if f.endswith(".txt"):
                        full_path = os.path.join(root, f)
                        rel_path = os.path.relpath(full_path, self.repo_root)
                        # Symbols: ask the RUNNER's own parser, never a local re-spelling.
                        # This block used to take `s.replace(",", " ").split()[0].upper()`
                        # -- the FIRST token of each line -- while
                        # `FileUniverseProvider.get_symbols` (common/universe.py), i.e.
                        # what `--universe <file>` actually loads, takes EVERY token of
                        # every line. Result: `china/20_etf.txt` advertised 1 symbol and
                        # ran 20 (also global_etf 1/29, 47_stock 1/47, 31_stock 1/31), so
                        # the dropdown label, the editable symbol box and the count all
                        # described a universe the run would not use. One fact, one owner:
                        # a file that cannot be read (or resolves to nothing) keeps the
                        # universe listed with an empty symbol list, as it did before.
                        try:
                            symbols = FileUniverseProvider(full_path).get_symbols()
                        except Exception:
                            symbols = []
                        # Derive friendly label and universe_key. (P0) The key comes
                        # from `universe_key_from_path`, the same owner `resolve_keys`
                        # uses -- `name` stays local because it is a display label
                        # built from `f`, not from the normalised stem.
                        folder = os.path.basename(os.path.dirname(full_path))
                        name = f"{folder}/{f}" if folder != os.path.basename(self.universe_dir) else f
                        universe_key = universe_key_from_path(full_path, self.universe_dir)
                        universes.append({
                            "type": "preset",
                            "name": name,
                            "universe_key": universe_key,
                            "filename": f,
                            "path": full_path,
                            "rel_path": rel_path,
                            "symbols": symbols,
                            "count": len(symbols),
                        })

        # 2. Add saved custom universes
        customs = self.list_custom_universes()
        for c in customs:
            c_slug = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fa5]+", "_", c["name"]).strip("_").lower()
            universes.append({
                "type": "custom",
                "name": f"★ {c['name']} (Custom)",
                "universe_key": f"custom_{c_slug}",
                "custom_name": c["name"],
                "description": c.get("description", ""),
                "symbols": c.get("symbols", []),
                "count": len(c.get("symbols", [])),
                "path": None,
                "rel_path": None,
            })

        return universes

    # --------------------------------------------------------------------------
    # Holdings Management (Global + Daily Archive)
    # --------------------------------------------------------------------------
    def extract_post_run_holdings(self, run_dir: Optional[str]) -> Optional[Dict[str, Any]]:
        """Extract the resulting post-rebalance holdings from a run directory.

        Prioritizes:
          1. post_holdings.json (if explicitly saved -- an empty dict is a valid "all cash" state)
          2. target_shares in live_trading_ticket.json or live_trading_ticket.csv
          3. holdings.json or current_holdings.json snapshot in run_dir (no ticket => no trades)

        Returns None when the run carries no holdings information at all, so callers can tell
        "fully liquidated" ({}) apart from "unknown" and keep searching earlier runs only for the
        latter. (Previously a ticket whose targets were all 0 fell through to the PRE-trade
        snapshot and silently resurrected the liquidated positions on the next day.)
        """
        if not run_dir or not os.path.isdir(run_dir):
            return None

        void_info = _read_voided_ticket_info(run_dir)
        if not void_info["whole_ticket"]:
            base_book: Optional[Dict[str, Any]] = None
            # 1. Check if post_holdings.json exists
            # (D5) Through the sidecar, so an EMPTY book (`{}` = all cash) is returned as `{}`
            # while a missing/incomplete one falls through instead of masquerading as "flat".
            post_status = self.post_holdings_meta_status(run_dir)
            if post_status.get("available") and isinstance(post_status.get("book"), dict):
                base_book = post_status["book"]

            # 2. Check ticket for target_shares
            if base_book is None:
                ticket = self._load_json(os.path.join(run_dir, "live_trading_ticket.json"))
                if not ticket:
                    csv_path = os.path.join(run_dir, "live_trading_ticket.csv")
                    if os.path.exists(csv_path):
                        ticket = parse_ticket_csv(csv_path)
                target_holdings = post_holdings_from_ticket(ticket)
                if target_holdings is not None:
                    base_book = target_holdings

            if base_book is not None:
                if void_info["has_void"] and void_info["voided_symbols"]:
                    return _apply_partial_void_to_planned_book(
                        run_dir,
                        base_book,
                        ("live_trading_ticket", "netted_trading_ticket"),
                        void_info["voided_symbols"],
                    )
                return base_book

        # 3. Fallback to holdings.json or current_holdings.json in the run dir
        for fname in ("holdings.json", "current_holdings.json"):
            data = self._load_json(os.path.join(run_dir, fname), default=None)
            if isinstance(data, dict):
                return data

        return None

    def _load_snapshot_holdings(self, run_dir: Optional[str]) -> Optional[Dict[str, Any]]:
        """Holdings explicitly snapshotted for a run date (user-saved or Stage 2 pre-trade input)."""
        if not run_dir:
            return None
        for fname in ("holdings.json", "current_holdings.json"):
            data = self._load_json(os.path.join(run_dir, fname), default=None)
            if isinstance(data, dict):
                return data
        return None

    def _operator_correction_from_dir(
        self, run_dir: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """The book a HUMAN asserted in `run_dir/operator_holdings.json`, or None.

        `save_holdings` writes that sidecar on a MANUAL save only (see
        `OPERATOR_HOLDINGS_FILENAME`), so its presence is the one signal that "a person
        checked this against broker fills" -- never a deploy-path seed write.  Returns the
        inner `holdings` mapping, NOT the envelope, so callers get a book in the same shape
        as `holdings.json` / `post_holdings.json`.
        """
        if not run_dir or not os.path.isdir(run_dir):
            return None
        data = self._load_json(
            os.path.join(run_dir, OPERATOR_HOLDINGS_FILENAME), default=None
        )
        if not isinstance(data, dict):
            return None
        holdings = data.get("holdings")
        return holdings if isinstance(holdings, dict) else None

    def _operator_sidecar_candidate_dirs(self, run_dir: Optional[str]) -> List[str]:
        """Every dir that may carry `operator_holdings.json` for this session, in read order.

        `run_dir` itself first, then this session's instance dirs newest-first, then the
        session's FLAT `<date>/` dir.  A manual save with no `run_dir` lands in the flat
        dir while the UI usually asks about `<date>/<HHMMSS>/`, so the walk must cover the
        whole session (same reasoning as `_operator_correction_for_run_dir`).

        One owner for the walk: the BOOK reader and the ENTRY-PRICE reader must agree on
        WHICH sidecar they are reading, or a book from one instance could be paired with a
        cost basis from another.
        """
        if not run_dir:
            return []
        dirs = [run_dir]
        base_dir = (
            os.path.dirname(os.path.abspath(run_dir))
            if is_instance_dir_name(os.path.basename(run_dir))
            else run_dir
        )
        if not base_dir or not os.path.isdir(base_dir):
            return dirs
        candidates = list(reversed(list_instances_for_date(base_dir)))
        if base_dir not in candidates:
            candidates.append(base_dir)
        for candidate in candidates:
            if os.path.abspath(candidate) == os.path.abspath(run_dir):
                continue
            dirs.append(candidate)
        return dirs

    def _operator_sidecar_envelope_dirs(self, run_dir: Optional[str]):
        """Yield `(dir, envelope)` for this session's `operator_holdings.json`, in read order."""
        for candidate in self._operator_sidecar_candidate_dirs(run_dir):
            data = self._load_json(
                os.path.join(candidate, OPERATOR_HOLDINGS_FILENAME), default=None
            )
            if isinstance(data, dict):
                yield candidate, data

    def _operator_sidecar_envelopes(self, run_dir: Optional[str]):
        """Yield the parsed `operator_holdings.json` envelopes of this session, in order."""
        for _candidate, envelope in self._operator_sidecar_envelope_dirs(run_dir):
            yield envelope

    def _operator_correction_for_run_dir(
        self, run_dir: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """The session's operator correction: `run_dir` itself, then instance dirs newest-first.

        `save_holdings` with no `run_dir` (a manual save from `/api/holdings`) lands in the
        session's FLAT `<date>/` directory, while the UI/`get_run` usually asks about the
        newest `<date>/<HHMMSS>/` instance -- so the walk has to cover the whole session, not
        just the dir handed in.  When `run_dir` IS an instance dir, its parent `<date>/` is
        the base of that session; when it is the flat dir, the parent is the date dir itself.
        """
        for candidate in self._operator_sidecar_candidate_dirs(run_dir):
            book = self._operator_correction_from_dir(candidate)
            if book is not None:
                return book
        return None

    def _entry_prices_from_envelope(
        self, envelope: Dict[str, Any]
    ) -> Optional[Dict[str, float]]:
        """The sidecar's `entry_prices` map, normalised, or None when absent/empty.

        Defensive normalisation only (see `clean_price_map`): the API validates, but this file
        is also hand-editable and a malformed cell must not poison every later round.
        """
        return clean_price_map(envelope.get(ENTRY_PRICES_FIELD))

    def _session_date_dir_for_run_dir(self, run_dir: Optional[str]) -> Optional[str]:
        """The DATED dir that owns `run_dir` (an `HHMMSS` instance resolves to its parent).

        Same base-dir rule `_operator_sidecar_candidate_dirs` uses, kept in one place so the
        cross-session walk below always starts from the session directory and never from an
        instance stamp (`2026-11-30/093000` would otherwise look like a session of its own).
        """
        if not run_dir:
            return None
        abs_run = os.path.abspath(run_dir)
        if is_instance_dir_name(os.path.basename(abs_run)):
            return os.path.dirname(abs_run)
        return abs_run

    def _earlier_session_date_dirs(
        self,
        run_dir: Optional[str],
        max_sessions: Optional[int] = ENTRY_PRICES_BACKFILL_MAX_SESSIONS,
    ) -> List[str]:
        """Sibling dated dirs of `run_dir`'s session that are STRICTLY earlier, newest first.

        (Phase A carry-over, 2026-11-30) The bounded cross-session walk.  ISO date directory
        names sort lexicographically, so a reverse `sorted(os.listdir(...))` IS newest-first
        and needs no market calendar -- the same rule `get_previous_multi_netting_post_holdings`
        already uses (mtime is never consulted: a restored/copied archive would reorder it).

        `max_sessions=None` means UNBOUNDED.  (2026-12-01, state-inheritance contract) The
        primary cost-basis path walks back until it finds a round whose `account_state`
        carries `entry_cost_basis`, because an unchanged operator basis must not change on a
        day boundary, a deploy or a holiday.  The bound survives for the SIDECAR backfill,
        where "carry the operator's basis forward" must still stop being "resurrect a number
        entered months ago".

        At most `max_sessions` siblings are returned (all of them when it is `None`).

        Both archive layouts work unchanged: scoped `<archive>/<strategy>/<universe>/<date>`
        walks its own session root, and the legacy flat `<archive>/<date>` walks `archive_dir`
        (its siblings there are other date dirs plus non-date strategy folders, which the
        `_DATE_RE` filter drops).
        """
        date_dir = self._session_date_dir_for_run_dir(run_dir)
        if not date_dir:
            return []
        current = os.path.basename(date_dir)
        if not _DATE_RE.match(current or ""):
            # `run_dir` is a session root (no date component) -- there is no "earlier
            # session" to anchor a walk to.  Returning [] keeps the read session-local
            # instead of guessing which order the caller meant.
            return []
        root = os.path.dirname(date_dir)
        if not root or not os.path.isdir(root):
            return []
        try:
            entries = sorted(os.listdir(root), reverse=True)
        except OSError:
            return []
        earlier: List[str] = []
        for entry in entries:
            if entry == current or not _DATE_RE.match(entry) or entry >= current:
                continue
            candidate = os.path.join(root, entry)
            if os.path.isdir(candidate):
                earlier.append(candidate)
            if max_sessions is not None and len(earlier) >= max_sessions:
                break
        return earlier

    def _entry_prices_state_in_session(
        self, run_dir: Optional[str]
    ) -> Tuple[Optional[Dict[str, float]], Optional[str], bool]:
        """`(prices, source_date, cleared)` for ONE session's sidecars.

        First sidecar in `_operator_sidecar_candidate_dirs` order that asserts either a
        non-empty `entry_prices` map OR `entry_prices_cleared: true` wins.  Returning
        `cleared=True` lets callers stop cross-session inheritance/backfill immediately so an
        explicit operator clear never resurrects yesterday's cost basis.
        """
        for candidate, envelope in self._operator_sidecar_envelope_dirs(run_dir):
            prices = self._entry_prices_from_envelope(envelope)
            if prices is not None:
                return prices, _date_from_run_dir(candidate), False
            if bool(envelope.get(ENTRY_PRICES_CLEARED_FIELD)):
                return None, _date_from_run_dir(candidate), True
        return None, None, False

    def _entry_prices_in_session(
        self, run_dir: Optional[str]
    ) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
        """`(prices, source_date)` for ONE session's sidecars, or `(None, None)`.

        First sidecar in `_operator_sidecar_candidate_dirs` order whose `entry_prices` is
        non-empty wins -- the same file precedence the BOOK reader uses, so the cost basis and
        the book describe the same operator assertion.  `source_date` is the DATED directory
        that sidecar lives in (never the instance stamp), so a caller can always say which
        day the number was entered on.
        """
        prices, source_date, _cleared = self._entry_prices_state_in_session(run_dir)
        return prices, source_date

    def operator_entry_prices_with_source_for_run_dir(
        self,
        run_dir: Optional[str],
        max_backfill: int = ENTRY_PRICES_BACKFILL_MAX_SESSIONS,
    ) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
        """The operator's weighted cost basis for a run dir PLUS the date it came from.

        (Phase A carry-over, 2026-11-30) Live behaviour that made this necessary: the operator
        types the weighted cost once, and the NEXT trading day's dated directory has no
        `operator_holdings.json` of its own (a deploy never writes one -- see
        `OPERATOR_HOLDINGS_FILENAME`).  A session-local read therefore returned None, which
        blanked the 加权成交价 column and, worse, dropped `entry_cost_basis` from Stage 2.

        Read order: THIS session's sidecars first (unchanged precedence), then up to
        `max_backfill` earlier sessions newest-first.  The returned `source_date` is the dated
        directory the winning sidecar actually lives in; it is NEVER rewritten to the requested
        date, so a carried value stays visibly "entered on <earlier day>".

        Returns `(None, None)` when nothing within the bound carries `entry_prices` -- callers
        turn that into an ABSENT response key, never `{}` (which would read as "the operator
        cleared every fill price").  An explicit `entry_prices_cleared: true` sidecar stops
        the walk immediately and returns `(None, None)`.
        """
        prices, source_date, cleared = self._entry_prices_state_in_session(run_dir)
        if cleared:
            return None, None
        if prices is not None:
            return prices, source_date
        for earlier_dir in self._earlier_session_date_dirs(run_dir, max_backfill):
            prices, source_date, cleared = self._entry_prices_state_in_session(earlier_dir)
            if cleared:
                return None, None
            if prices is not None:
                return prices, source_date or os.path.basename(earlier_dir)
        return None, None

    def operator_entry_prices_for_run_dir(
        self, run_dir: Optional[str]
    ) -> Optional[Dict[str, float]]:
        """The operator's weighted cost basis in force for this session, or None.

        Same read order as `operator_entry_prices_with_source_for_run_dir`: this session's
        sidecars, then the bounded cross-session carry-over.  This is the accessor Stage 2 and
        every book reader use; the source-date variant is for callers that must DISCLOSE where
        the number came from (`GET /api/holdings`, `account_state.entry_cost_basis_source_date`).
        """
        prices, _source_date = self.operator_entry_prices_with_source_for_run_dir(run_dir)
        return prices

    def get_operator_entry_prices_with_source(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
        """`(prices, source_date)` for `GET /api/holdings` fill-back, or `(None, None)`.

        Same addressing as `get_operator_entry_prices` (dated read resolves that session's
        base dir; undated scoped read resolves the latest run), plus one addition for the
        cross-day case: when the requested date has NO directory yet (a fresh morning, before
        this strategy has run today), the path is SYNTHESISED so the walk can still start from
        its session root.  A missing date dir is exactly when the operator most needs
        yesterday's entered costs on screen.

        (2026-12-01) Delegates to `resolve_entry_cost_basis`, i.e. this is the path that
        INHERITS from the previous round's `account_state` before falling back to the bounded
        sidecar walk.  Kept as a two-tuple for every existing caller; readers that must also
        disclose WHICH mechanism produced the number (and the approximated re-entry prices) use
        `resolve_entry_cost_basis` directly.
        """
        resolved = self.resolve_entry_cost_basis(
            date_str, strategy_key=strategy_key, universe_key=universe_key
        )
        return (
            resolved.get(ENTRY_PRICES_FIELD),
            resolved.get(ENTRY_PRICES_SOURCE_DATE_FIELD),
        )

    def get_operator_entry_prices(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Optional[Dict[str, float]]:
        """Operator entry prices for `GET /api/holdings` fill-back, or None when absent.

        Mirrors `get_holdings`'s own addressing: a dated read resolves that session's base
        dir; an undated scoped read resolves the latest run.  `None` means "no operator cost
        basis exists", which the route turns into an ABSENT response key -- never an empty
        dict, because an empty map would be indistinguishable from "the operator cleared
        every fill price".

        Carries the value forward across up to `ENTRY_PRICES_BACKFILL_MAX_SESSIONS` earlier
        sessions (see `get_operator_entry_prices_with_source`); callers that must disclose the
        origin date use the `_with_source` variant.
        """
        prices, _source_date = self.get_operator_entry_prices_with_source(
            date_str, strategy_key=strategy_key, universe_key=universe_key
        )
        return prices

    # --------------------------------------------------------------------- #
    # (2026-12-01, state-inheritance contract) THE cost-basis read path
    # --------------------------------------------------------------------- #
    # Operator rule: 成本如果 operator 不改，就不应该发生变化.  The weighted cost is typed
    # ONCE; every later session must therefore READ it out of the previous round's
    # `account_state.entry_cost_basis` (the chain `entry_prices` / `holding_bars` already
    # follow) instead of depending on a bounded sidecar walk that expires after five sessions.
    def _cost_basis_from_state_lineage(
        self, session_dir: Optional[str]
    ) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
        """`(prices, entered_on)` from ONE session's `account_state` lineage, or `(None, None)`.

        Walks the session's instances NEWEST-first (the state a completed round left), then the
        flat dir, and inside each file follows up to four `prior_state` layers -- a same-day
        rerun seeds its state from the earlier instance, so the basis can be one or two
        lineage hops down.  Only `entry_cost_basis` is read: `account_state.entry_prices` is the
        engine's rolling REFERENCE price and must never be handed out as a cost basis.

        `entered_on` is the day the value was ACTUALLY typed (`entry_cost_basis_source_date`
        recorded by the round that captured it), falling back to the dated dir it was read
        from -- never to the requesting date.
        """
        if not session_dir:
            return None, None
        candidates = list(reversed(list_instances_for_date(session_dir)))
        if os.path.abspath(session_dir) not in {
            os.path.abspath(c) for c in candidates
        }:
            candidates.append(session_dir)
        for candidate in candidates:
            state = self._load_json(
                os.path.join(candidate, "account_state.json"), default=None
            )
            if not isinstance(state, dict):
                continue
            layer: Any = state
            depth = 0
            while isinstance(layer, dict) and depth < 4:
                prices = clean_price_map(layer.get(ENTRY_COST_BASIS_FIELD))
                if prices:
                    entered_on = layer.get(ENTRY_COST_BASIS_SOURCE_DATE_FIELD)
                    return prices, (
                        str(entered_on)
                        if entered_on
                        else _date_from_run_dir(candidate)
                    )
                layer = layer.get("prior_state")
                depth += 1
        return None, None

    def _reference_prices_for_session(
        self, session_dir: Optional[str]
    ) -> Dict[str, float]:
        """The engine's own reference prices (`account_state.entry_prices`) of one session.

        DISCLOSED APPROXIMATION source: used ONLY to label a freshly (re)opened position with
        `entry_price_approx`, never to fill `entry_prices` (the operator's column).
        """
        if not session_dir:
            return {}
        for candidate in reversed(list_instances_for_date(session_dir)) or [session_dir]:
            state = self._load_json(
                os.path.join(candidate, "account_state.json"), default=None
            )
            if isinstance(state, dict):
                prices = clean_price_map(state.get(ENTRY_PRICES_FIELD))
                if prices:
                    return prices
        return {}

    @staticmethod
    def _is_positive_book_qty(qty: Any) -> bool:
        """True when a book entry represents a strictly positive finite position."""
        raw = qty
        if isinstance(raw, dict):
            if raw.get("shares") is not None:
                raw = raw.get("shares")
            elif raw.get("weight") is not None:
                raw = raw.get("weight")
            else:
                return False
        if isinstance(raw, bool):
            return False
        try:
            numeric = float(raw)
        except (TypeError, ValueError):
            return False
        return math.isfinite(numeric) and numeric > 0.0

    def _sidecar_postdates_plan(
        self,
        sidecar_dir: str,
        sidecar_env: Dict[str, Any],
        planned_dir: str,
    ) -> bool:
        """True only when `operator_holdings.json` was saved AFTER the Stage-2 planned book."""
        sidecar_file = os.path.join(sidecar_dir, OPERATOR_HOLDINGS_FILENAME)
        meta_file = os.path.join(planned_dir, POST_HOLDINGS_META_FILENAME)
        meta = self._load_json(meta_file, default=None)
        saved_raw = sidecar_env.get("saved_at") if isinstance(sidecar_env, dict) else None
        gen_raw = meta.get("generated_at") if isinstance(meta, dict) else None
        if saved_raw and gen_raw:
            try:
                dt_saved = datetime.fromisoformat(str(saved_raw).strip())
                dt_gen = datetime.fromisoformat(str(gen_raw).strip())
                if (dt_saved.tzinfo is None) != (dt_gen.tzinfo is None):
                    dt_saved = dt_saved.replace(tzinfo=None)
                    dt_gen = dt_gen.replace(tzinfo=None)
                saved_sec = dt_saved.replace(microsecond=0)
                gen_sec = dt_gen.replace(microsecond=0)
                if saved_sec > gen_sec:
                    return True
                if saved_sec < gen_sec:
                    return False
            except ValueError:
                pass
        for plan_artifact in (
            meta_file,
            os.path.join(planned_dir, POST_HOLDINGS_FILENAME),
            os.path.join(planned_dir, "live_trading_ticket.json"),
            os.path.join(planned_dir, "netted_trading_ticket.json"),
        ):
            if os.path.exists(sidecar_file) and os.path.exists(plan_artifact):
                try:
                    return os.path.getmtime(sidecar_file) > os.path.getmtime(plan_artifact)
                except OSError:
                    return False
        return True

    def _session_book_symbols(
        self,
        session_dir: Optional[str],
        strategy_key: Optional[str],
        universe_key: Optional[str],
    ) -> Optional[Set[str]]:
        """Symbols THIS session's local book holds, or `None` when no local book is known.

        `None` (unknown -- absent dir or dir with no book files) is deliberately distinct from
        an empty `set()` (confirmed flat `{}`):
          * `None` must not drop costs on a fresh morning before today's dir exists;
          * `set()` MUST drop costs after a confirmed all-cash liquidation, instead of
            carrying forward an earlier session's book via `get_holdings(...)`.
        """
        if not session_dir or not os.path.isdir(session_dir):
            return None
        instances = list(reversed(list_instances_for_date(session_dir)))
        candidates = list(instances)
        if os.path.abspath(session_dir) not in {os.path.abspath(c) for c in candidates}:
            candidates.append(session_dir)

        planned_book: Optional[Dict[str, Any]] = None
        planned_dir: Optional[str] = None
        for cand in candidates:
            if has_stage2_artifact(cand):
                plan = self._planned_book_from_run_dir(
                    cand, ("live_trading_ticket", "netted_trading_ticket")
                )
                if isinstance(plan, dict):
                    planned_book = plan
                    planned_dir = cand
                    break

        sidecar_book: Optional[Dict[str, Any]] = None
        sidecar_dir: Optional[str] = None
        sidecar_env: Optional[Dict[str, Any]] = None
        for cand, env in self._operator_sidecar_envelope_dirs(session_dir):
            raw_holdings = env.get("holdings")
            if isinstance(raw_holdings, dict):
                sidecar_book = raw_holdings
                sidecar_dir = cand
                sidecar_env = env
                break

        book: Optional[Dict[str, Any]] = None
        if planned_book is not None and sidecar_book is not None:
            assert sidecar_dir is not None and sidecar_env is not None and planned_dir is not None
            if self._sidecar_postdates_plan(sidecar_dir, sidecar_env, planned_dir):
                book = sidecar_book
            else:
                book = planned_book
        elif planned_book is not None:
            book = planned_book
        elif sidecar_book is not None:
            book = sidecar_book
        else:
            for cand in candidates:
                cand_book, _src = self._display_book_for_run_dir(cand)
                if isinstance(cand_book, dict):
                    book = cand_book
                    break

        if book is None or not isinstance(book, dict):
            return None
        return {
            str(symbol)
            for symbol, qty in book.items()
            if str(symbol).upper() not in ("BIL", "CASH")
            and self._is_positive_book_qty(qty)
        }

    def resolve_entry_cost_basis(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """The cost basis IN FORCE for a session, plus WHICH mechanism produced it.

        Precedence (the operator's contract -- an unchanged basis must not change):
          1. THIS session's manual sidecar (`operator_holdings.json.entry_prices`)
             -> `operator_fill`.  It is the operator's own assertion: returned VERBATIM
             (never book-filtered) and merged OVER anything inherited, so editing one
             symbol's cost cannot wipe the rest of the map.
          2. The nearest EARLIER session whose `account_state` carries
             `entry_cost_basis` -> `prior_state`.  UNBOUNDED in time: no day boundary,
             holiday or deploy may drop a basis the operator did not change.
          3. The bounded sidecar walk (`ENTRY_PRICES_BACKFILL_MAX_SESSIONS`)
             -> `sidecar_backfill`.  LAST RESORT, reached only when the state chain is
             missing or broken -- e.g. an archive restored from a copy, or rounds that predate
             the `entry_cost_basis` keys.

        INHERITED maps (2 and 3) are restricted to symbols this session's book holds AND
        that the previous session's book already held.  That single rule implements both
        halves of the contract: a full liquidation drops the number (the symbol is gone from
        the book), and a re-entry starts blank (it was absent from the previous book, so the
        old lot's cost is never reused).

        Symbols held with NO basis are reported in `entry_price_reference` with
        `entry_price_approx = True`; they are NEVER put into `entry_prices`.
        """
        date_str = validate_date_str(date_str)
        run_dir: Optional[str] = None
        if date_str:
            run_dir = self.find_existing_run_base_dir(
                strategy_key, universe_key, date_str
            )
            if run_dir is None and strategy_key and universe_key:
                # Synthesis keeps the walk anchored to this strategy/universe on a fresh
                # morning (the requested date has no directory yet).
                run_dir = self.get_run_dir(
                    strategy_key, universe_key, date_str, prefer_existing=False
                )
        elif strategy_key and universe_key:
            runs = self.list_runs(
                strategy_key=strategy_key, universe_key=universe_key, require_both=True
            )
            if runs:
                run_dir = runs[0].get("path")

        result: Dict[str, Any] = {
            ENTRY_PRICES_FIELD: None,
            ENTRY_PRICES_SOURCE_DATE_FIELD: None,
            ENTRY_COST_BASIS_SOURCE_FIELD: None,
            ENTRY_PRICE_APPROX_FIELD: False,
            ENTRY_PRICE_REFERENCE_FIELD: {},
        }
        if not run_dir:
            return result

        session_dir = self._session_date_dir_for_run_dir(run_dir) or run_dir
        earlier_dirs = self._earlier_session_date_dirs(run_dir, None)

        held_now = self._session_book_symbols(
            session_dir, strategy_key, universe_key
        )
        held_prev = (
            self._session_book_symbols(earlier_dirs[0], strategy_key, universe_key)
            if earlier_dirs
            else None
        )

        # 1. This session's own manual sidecar (including an explicit clear).
        own_prices, own_source_date, own_cleared = self._entry_prices_state_in_session(
            run_dir
        )

        combined: Dict[str, float] = {}
        source: Optional[str] = None
        source_date: Optional[str] = None

        if not own_cleared:
            # 2. State inheritance from the nearest earlier round that recorded a basis,
            #    intersecting EVERY intermediate session's book so a closed-and-reopened
            #    lot across a multi-day gap never resurrects its closed basis.
            running_allowed: Optional[Set[str]] = (
                set(held_now) if held_now is not None else None
            )
            inherited: Dict[str, float] = {}
            inherited_source_date: Optional[str] = None
            for earlier_dir in earlier_dirs:
                day_syms = self._session_book_symbols(
                    earlier_dir, strategy_key, universe_key
                )
                if day_syms is not None:
                    running_allowed = (
                        set(day_syms)
                        if running_allowed is None
                        else (running_allowed & day_syms)
                    )
                if self._entry_prices_state_in_session(earlier_dir)[2]:
                    break
                prices, entered_on = self._cost_basis_from_state_lineage(earlier_dir)
                if prices:
                    inherited = (
                        dict(prices)
                        if running_allowed is None
                        else {
                            s: p for s, p in prices.items() if s in running_allowed
                        }
                    )
                    inherited_source_date = entered_on or os.path.basename(earlier_dir)
                    break

            combined = dict(inherited)
            if own_prices:
                combined.update(own_prices)
                source = ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
                source_date = own_source_date
            elif combined:
                source = ENTRY_COST_BASIS_SOURCE_PRIOR_STATE
                source_date = inherited_source_date

            # 3. Bounded sidecar backfill -- only for an unusable/absent state chain,
            #    applying the same intermediate-session intersection and cleared stop.
            if not combined:
                backfill_allowed: Optional[Set[str]] = (
                    set(held_now) if held_now is not None else None
                )
                for earlier_dir in earlier_dirs[:ENTRY_PRICES_BACKFILL_MAX_SESSIONS]:
                    day_syms = self._session_book_symbols(
                        earlier_dir, strategy_key, universe_key
                    )
                    if day_syms is not None:
                        backfill_allowed = (
                            set(day_syms)
                            if backfill_allowed is None
                            else (backfill_allowed & day_syms)
                        )
                    b_prices, b_date, b_cleared = self._entry_prices_state_in_session(
                        earlier_dir
                    )
                    if b_cleared:
                        break
                    if b_prices:
                        candidate_map = (
                            dict(b_prices)
                            if backfill_allowed is None
                            else {
                                s: p
                                for s, p in b_prices.items()
                                if s in backfill_allowed
                            }
                        )
                        if candidate_map:
                            combined = candidate_map
                            source = ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL
                            source_date = b_date or os.path.basename(earlier_dir)
                        break

        # Reference-price fallback for positions with no cost at all (freshly reopened).
        # Scope: symbols held IN THIS SESSION's book (a re-entered lot is held now but was not
        # held before, so it is absent from the inherited map AND from the filter above).
        reference: Dict[str, float] = {}
        basis_scope = held_now if held_now is not None else (held_prev or set())
        if basis_scope:
            missing = sorted(symbol for symbol in basis_scope if symbol not in combined)
            if missing:
                ref_prices = self._reference_prices_for_session(session_dir)
                if not ref_prices and earlier_dirs:
                    ref_prices = self._reference_prices_for_session(earlier_dirs[0])
                reference = {
                    symbol: ref_prices[symbol]
                    for symbol in missing
                    if symbol in ref_prices
                }

        result[ENTRY_PRICES_FIELD] = combined or None
        result[ENTRY_PRICES_SOURCE_DATE_FIELD] = source_date
        result[ENTRY_COST_BASIS_SOURCE_FIELD] = source
        result[ENTRY_PRICE_APPROX_FIELD] = bool(reference)
        result[ENTRY_PRICE_REFERENCE_FIELD] = reference
        return result

    def _display_book_for_run_dir(
        self, run_dir: Optional[str]
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """The book a run dir should DISPLAY, plus a label saying which kind of book it is.

        THE RULE (one rule, one place), in rank order:
          1. an operator's own MANUAL correction for this session
             (`operator_holdings.json`, see `_operator_correction_for_run_dir`);
          2. else, when the run dir carries a Stage-2 artifact (`has_stage2_artifact`: a
             ticket or `post_holdings.json`), its PLANNED POST book
             (`_planned_book_from_run_dir`: `post_holdings.json`, else re-derived from the
             ticket's `target_shares` -- for EITHER ticket family,
             `live_trading_ticket.*` or `netted_trading_ticket.*`) -- NEVER its
             `holdings.json`;
          3. else a dir that never ran Stage 2 shows its snapshot, because there the
             snapshot is genuinely the operator's book (`save_holdings`).
        A Stage-2 dir whose plan cannot be resolved (an old ticket carrying only
        `current_shares`) is the caller-visible `pre_trade_fallback` arm below.

        Why rank 1 (2026-10-30, ITEM 2): a same-day manual save is the ONLY record of a
        PARTIAL FILL -- the system has no broker fill receipt.  The plan assumes every row
        filled exactly as instructed, so displaying it would hide the difference between
        what was ordered and what actually filled.  The operator's assertion wins.
        Why the plan outranks `holdings.json` (2026-10-29 evidence, deliberately preserved):
        the live archive's
        `chan_four_state_blend/custom_astock_202609_20_new/2026-10-29/holdings.json` and
        `.../2026-10-29/215823/holdings.json` are the round's PRE-trade input and still
        claim `600584.SH: 100` + `600362.SH: 100` -- lots that were sold and filled on
        2026-10-26.  `215823/post_holdings.json` holds the corrected 5-symbol book.  The
        UI used to paint the ghost `holdings.json` (a display-only bug: `get_run` fed
        `bundle["holdings"]` and `app.js` rendered it), so the sold lots reappeared on
        screen for a historical date.  `save_daily_run` writes that pre-trade seed before
        launching the child, so a completed round's `holdings.json` proves nothing about
        what is held -- the same reasoning that keeps `resolve_seed_holdings` and
        `get_previous_post_holdings` off it.

        DISPLAY vs SEED are separate functions on purpose: `resolve_seed_holdings` does NOT
        delegate here (it has its own precedence and its own label vocabulary), so a display
        change cannot silently move order sizing.  Both DO read the operator sidecar, each
        through `_operator_correction_for_run_dir`.

        Returns `(book, source)` with `source` one of EXACTLY:
          * `"operator_manual_correction"` -- a human asserted this book for the session
            (`operator_holdings.json`);
          * `"post_trade_book"` -- Stage-2 artifact present and its plan resolved;
          * `"pre_trade_fallback"` -- Stage-2 artifact present but NO resolvable plan
            (e.g. an old ticket carrying only `current_shares`).  The raw snapshot is
            returned rather than `{}`: blinking a display to "all cash" is worse than
            showing a labelled pre-trade book, and the label lets the consumer say so;
          * `"snapshot"` -- no Stage-2 artifact at all; the snapshot IS the book.
        `(None, <source>)` means the dir carries no book of that kind at all.
        """
        if not run_dir:
            return None, None
        correction = self._operator_correction_for_run_dir(run_dir)
        if correction is not None:
            return correction, OPERATOR_MANUAL_CORRECTION_SOURCE
        if has_stage2_artifact(run_dir):
            # (25.9.11b) BOTH ticket file names: a single-strategy round writes
            # `live_trading_ticket.*`, a multi-strategy netted round writes
            # `netted_trading_ticket.*` (see `get_multi_netting_run_dir`, which is how
            # `get_run` reaches a `multi_netted_<matrix>` dir).  With only the
            # single-strategy name, a netted dir has a Stage-2 artifact but no resolvable
            # plan, so it landed in the `pre_trade_fallback` arm and the display was the
            # PRE-trade seed -- the very ghost-class defect this helper removes.
            plan = self._planned_book_from_run_dir(
                run_dir, ("live_trading_ticket", "netted_trading_ticket")
            )
            if plan is not None:
                return plan, "post_trade_book"
            return self._load_snapshot_holdings(run_dir), "pre_trade_fallback"
        return self._load_snapshot_holdings(run_dir), "snapshot"

    def _earlier_runs(
        self,
        date_str: Optional[str],
        strategy_key: Optional[str],
        universe_key: Optional[str],
    ) -> List[Dict[str, Any]]:
        """Runs for (strategy, universe) strictly before date_str (all runs if None), newest first."""
        if not strategy_key or not universe_key:
            return []
        runs = self.list_runs(strategy_key=strategy_key, universe_key=universe_key, require_both=True)
        if date_str:
            runs = [r for r in runs if r.get("date", "") < date_str]
        return runs

    def _carry_forward_holdings(
        self,
        date_str: Optional[str],
        strategy_key: Optional[str],
        universe_key: Optional[str],
        runs: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Post-trade holdings of the most recent earlier run that has any holdings information.

        Linear scan over one `list_runs` result -- replaces the old get_run -> get_previous_run ->
        get_run recursion, which re-scanned the whole archive per level and could hit the
        recursion limit after a long streak of Stage-1-only days.
        """
        if runs is None:
            runs = self._earlier_runs(date_str, strategy_key, universe_key)
        for r in runs:
            h = self.extract_post_run_holdings(r.get("path"))
            if h is not None:
                return h
        return None

    def _select_prior_state(
        self,
        date_str: Optional[str],
        strategy_key: Optional[str],
        universe_key: Optional[str],
        *,
        expected_base_version: Optional[str] = None,
    ) -> Optional["object"]:
        """(D2) The Stage-2 resolver's verdict for this `(strategy, universe)` session.

        Thin adapter ONLY: every admissibility/ordering rule (run verdict, the orphan
        signature `state.as_of_date != its run date`, `base_version`, newest-date ->
        newest-instance, "same-day rerun is NOT an orphan") is `scripts.live_preflight.
        select_prior_state`'s. Re-implementing any of it here is what produced the
        2026-11-09 `prior_state=11-05` defect.

        The scan root is the session root `<archive>/<strategy>/<universe>` -- the shape
        the live archive actually has (`get_run_dir`) -- resolved case-insensitively
        through `find_existing_run_dir`, so a differently-cased archive folder is still
        found instead of yielding "no candidates".

        `date_str=None` (the argument-less `get_account_state()` / "newest state of all"
        read) uses a HIGH sentinel as `as_of`, which keeps the resolver's
        "strictly-earlier date dirs" contract intact while making today's own snapshot
        eligible -- exactly the set the old linear scan covered.

        `expected_base_version` is optional and defaults to None = "do not filter on
        version". That is deliberate: the AUTHORITATIVE live value is the live strategy
        class, which only Stage 2 has, and it fails closed on a mismatch anyway
        (`assert_account_state_version_parity`). A dump-derived guess here could be the
        STALE side and would then reject every healthy snapshot.
        """
        if not strategy_key or not universe_key:
            return None
        session_root = self.find_existing_run_dir(strategy_key, universe_key, None)
        # `session_root=None` is handed to the resolver on purpose: it then returns its own
        # `unresolved` verdict (`reason=no_candidate_directories_under_session_root`) so a
        # first-of-install read is still explainable, instead of silently resolving nothing.
        return select_prior_state(
            session_root,
            date_str or _NO_DATE_PRIOR_STATE_AS_OF,
            expected_base_version=expected_base_version,
        )

    def _carry_forward_account_state(
        self,
        date_str: Optional[str],
        strategy_key: Optional[str],
        universe_key: Optional[str],
        runs: Optional[List[Dict[str, Any]]] = None,
        *,
        expected_base_version: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """The newest ADMISSIBLE earlier `account_state.json`, with its provenance block.

        D2 (2026-11-09 incident): this used to return the first earlier directory that
        merely HELD an `account_state.json` -- no run verdict, no `as_of_date` check, no
        version axis. The 2026-11-08/184755 orphan (a copied 11-05 book + `health_status:
        FAILED`) therefore won over the SUCCESSFUL 2026-11-06/185016 snapshot, and the
        caller stored the orphan as `prior_state`.

        The selection is delegated wholesale to
        `scripts/live_preflight.select_prior_state` (see `_select_prior_state`), so the web
        layer and Stage 2 cannot disagree about "the previous session's confirmed
        snapshot". The returned dict is the snapshot AS WRITTEN plus one additive key:

        * `prior_state_source` -- the resolver's audit block (`path`, `as_of`,
          `run_date`, `instance`, `run_status`, `status_source`, `base_version`,
          `selection_reason`, and every rejected candidate with its machine-readable
          reason in `skipped`).

        It is NOT installed as `prior_state` here: callers place the whole returned dict
        INTO `prior_state` (`execution_service._install_prior_state`) or return it as the
        state entering `date_str` (`get_account_state`), and Stage 2 re-derives the same
        block and records it at the top level. Adding a self-referential `prior_state`
        would deepen that nesting on every round. No field of the snapshot is rewritten:
        `base_version` / `strategy_version*` stay exactly as the engine stamped them
        (`docs/lv7_prior_state_contract.md` §5.4).

        When the resolver finds NO admissible candidate the pre-D2 sweep is kept as the
        last resort (a legacy archive whose state predates `as_of_date` still seeds), and
        the `[PRIOR STATE] unresolved ...` line is logged -- an unresolved selection never
        rewrites or drops whatever `prior_state` the state already carries.
        """
        if strategy_key and universe_key:
            selection = self._select_prior_state(
                date_str,
                strategy_key,
                universe_key,
                expected_base_version=expected_base_version,
            )
            if selection is not None:
                if selection.source is not None:
                    state = copy.deepcopy(selection.state) if selection.state else None
                    if state:
                        state["prior_state_source"] = copy.deepcopy(dict(selection.source))
                        logger.info("%s", selection.log_line)
                        return state
                # Unresolved: loud when candidates existed and were all rejected (a real
                # archive defect), quiet on the first-ever run (no candidates at all).
                log = logger.warning if selection.candidates else logger.info
                log("%s", selection.log_line)

        if runs is None:
            runs = self._earlier_runs(date_str, strategy_key, universe_key)
        for r in runs:
            path = r.get("path")
            if not path:
                continue
            st = self._load_json(os.path.join(path, "account_state.json"))
            if st:
                return st
        return None

    def post_holdings_meta_status(
        self, run_dir: Optional[str], book: Any = None
    ) -> Dict[str, Any]:
        """(D5) I/O wrapper around `classify_post_holdings_meta` for one run directory.

        `book` lets a caller that already loaded `post_holdings.json` skip the second read
        (`None` means "not loaded yet, this method decides existence by itself").

        The returned dict additionally carries `path` / `meta_path` / `meta_present` so an
        operator can see WHICH file was judged.  Logging is deliberate: a legacy archive is
        usable but must be visible as `legacy_post_holdings_no_meta`, and an incomplete
        sidecar is a real defect the next round has to hear about.
        """
        result: Dict[str, Any] = {
            "available": False,
            "reason": POST_HOLDINGS_REASON_MISSING,
            "complete": None,
            "legacy": False,
            "as_of": None,
            "n_symbols": None,
            "source": None,
            "path": None,
            "meta_path": None,
            "meta_present": False,
            "book": None,
        }
        if not run_dir or not os.path.isdir(run_dir):
            return result

        post_path = os.path.join(run_dir, POST_HOLDINGS_FILENAME)
        meta_path = os.path.join(run_dir, POST_HOLDINGS_META_FILENAME)
        file_exists = os.path.exists(post_path)
        meta_present = os.path.exists(meta_path)
        meta = self._load_json(meta_path, default=None) if meta_present else None

        status = classify_post_holdings_meta(meta, file_exists=file_exists)
        resolved_book = book
        if resolved_book is None and file_exists:
            loaded = self._load_json(post_path, default=None)
            resolved_book = loaded if isinstance(loaded, dict) else None

        result.update(status)
        result["path"] = post_path
        result["meta_path"] = meta_path
        result["meta_present"] = meta_present
        result["book"] = resolved_book

        if not file_exists:
            # Not a warning: a first-ever run legitimately has no book.  The REASON is what
            # keeps this "unknown" distinguishable from "flat".
            return result
        if status["reason"] == POST_HOLDINGS_REASON_LEGACY:
            key = os.path.abspath(run_dir)
            if key not in _LEGACY_POST_HOLDINGS_WARNED:
                if len(_LEGACY_POST_HOLDINGS_WARNED) > 4096:
                    _LEGACY_POST_HOLDINGS_WARNED.clear()
                _LEGACY_POST_HOLDINGS_WARNED.add(key)
                logger.warning(
                    "[post-holdings] %s: %s (no %s) -- keeping pre-D5 semantics: the "
                    "existing book is usable and an empty dict means FLAT. Re-run Stage 2 "
                    "to emit the sidecar.",
                    run_dir,
                    POST_HOLDINGS_REASON_LEGACY,
                    POST_HOLDINGS_META_FILENAME,
                )
        elif status["reason"] == POST_HOLDINGS_REASON_INCOMPLETE:
            logger.warning(
                "[post-holdings] %s: %s (%s) -- the book is NOT usable, and an empty dict "
                "must not be read as FLAT.",
                run_dir,
                POST_HOLDINGS_REASON_INCOMPLETE,
                meta_path,
            )
        return result

    def ensure_post_holdings_attestation(
        self,
        run_dir: Optional[str],
        book: Optional[Dict[str, int]],
        *,
        as_of: Any = None,
        source: str = POST_HOLDINGS_SOURCE_TICKET,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """(NV10) Make sure a run dir ends with BOTH the book and its `complete: true` sidecar.

        The deploy path calls this after the child has run: a child that already attested
        its own pair is left byte-unchanged (`reason=post_holdings_meta_already_complete`,
        so `source: "replay"` and the child's own `generated_at` survive), while a dir that
        only has the book -- the shape a pre-D5 round and a crashed/lost-sidecar round share
        -- gets the missing sidecar.  Module-level twin of this method (same rule, same
        messages) so the standalone backfill CLI cannot drift from the writer.
        """
        return ensure_post_holdings_attestation(
            run_dir, book, as_of=as_of, source=source, note=note
        )

    @staticmethod
    def _run_dir_has_voided_ticket(
        run_dir: Optional[str],
        ticket_names: Tuple[str, ...] = ("live_trading_ticket", "netted_trading_ticket"),
    ) -> bool:
        """True if `run_dir` carries a `<name>.voided.json` marker for any name in `ticket_names`."""
        return _run_dir_has_voided_ticket(run_dir, ticket_names)

    @staticmethod
    def inspect_effective_params(run_dir: Optional[str]) -> Dict[str, Any]:
        """Read-only inspection of `effective_params.json` + `.tmp` for `run_dir` (AT10)."""
        return inspect_effective_params(run_dir)

    @staticmethod
    def cleanup_orphan_effective_params_tmp(run_dir: Optional[str]) -> bool:
        """Remove an orphan `effective_params.json.tmp` in `run_dir` without touching the final file (AT10)."""
        return cleanup_orphan_effective_params_tmp(run_dir)

    def _planned_book_from_run_dir(
        self,
        run_dir: Optional[str],
        ticket_names: Tuple[str, ...] = ("live_trading_ticket",),
    ) -> Optional[Dict[str, Any]]:
        """PLANNED post-trade book recorded in one run directory, or None.

        Sources, in order: `<run_dir>/post_holdings.json` (the authoritative planning
        record written by the deploy path), then the ticket itself re-derived through
        `post_holdings_from_ticket` (`<name>.json`, else `<name>.csv`).  `ticket_names`
        exists because a multi-strategy matrix run writes `netted_trading_ticket.*`
        instead of `live_trading_ticket.*`.

        NEVER falls back to `holdings.json` / `current_holdings.json`: those hold the
        day's PRE-trade INPUT, i.e. exactly the value the holdings-input comparison
        exists to audit -- using them would make the check agree with itself.

        (D5) `post_holdings.json` is consulted through `post_holdings_meta_status`, so
        "the book is EMPTY" (`{}` + `complete: true`) and "the book is not there / not
        complete" stay different answers: the former is returned as `{}` (a legal
        all-cash plan), the latter falls through to the ticket replay, and finally to
        `None`.  A pre-D5 archive (no sidecar) keeps the old "file exists => usable"
        semantics and is logged as `legacy_post_holdings_no_meta`.
        """
        if not run_dir or not os.path.isdir(run_dir):
            return None
        void_info = _read_voided_ticket_info(run_dir, ticket_names)
        if void_info["whole_ticket"]:
            return None
        base_book: Optional[Dict[str, Any]] = None
        post_status = self.post_holdings_meta_status(run_dir)
        if post_status.get("available") and isinstance(post_status.get("book"), dict):
            base_book = post_status["book"]
        if base_book is None:
            for name in ticket_names:
                ticket = self._load_json(os.path.join(run_dir, f"{name}.json"), default=None)
                if not ticket:
                    csv_path = os.path.join(run_dir, f"{name}.csv")
                    if os.path.exists(csv_path):
                        ticket = parse_ticket_csv(csv_path)
                plan = post_holdings_from_ticket(ticket)
                if plan is not None:
                    base_book = plan
                    break
        if base_book is None:
            return None
        if void_info["has_void"] and void_info["voided_symbols"]:
            return _apply_partial_void_to_planned_book(
                run_dir, base_book, ticket_names, void_info["voided_symbols"]
            )
        return base_book

    def void_ticket_symbol(
        self,
        run_dir: str,
        symbol: str,
        reason: str,
        note: str = "",
        voided_by: str = "operator",
        ticket_kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically record a symbol-level BUY/SELL void in `<ticket_stem>.voided.json`.

        Immutable-archive contract (VT4):
          * ONLY writes/merges `<ticket_stem>.voided.json` inside `run_dir`.
          * NEVER modifies or deletes the original ticket, `post_holdings.json`,
            `account_state.json`, or `summary.json`.
          * Rejects non-BUY/SELL rows or zero-share rows (`ValueError` -> HTTP 400).
          * Rejects duplicate symbol void or whole-ticket voided runs (`DuplicateVoidError` -> HTTP 409).
        """
        safe_dir = self._assert_inside_archive(run_dir)
        if not os.path.isdir(safe_dir):
            raise FileNotFoundError(f"Run directory not found: {run_dir}")

        sym_upper = str(symbol or "").strip().upper()
        if not sym_upper:
            raise ValueError("symbol must be non-empty")

        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise ValueError("reason must be non-empty")

        clean_note = str(note or "").strip()
        clean_by = str(voided_by or "operator").strip() or "operator"

        if ticket_kind:
            if ticket_kind not in ("live_trading_ticket", "netted_trading_ticket"):
                raise ValueError(f"Unsupported ticket_kind: {ticket_kind!r}")
            candidate_stems: Tuple[str, ...] = (ticket_kind,)
        else:
            candidate_stems = ("live_trading_ticket", "netted_trading_ticket")

        ticket_stem: Optional[str] = None
        ticket_obj: Any = None
        for stem in candidate_stems:
            json_path = os.path.join(safe_dir, f"{stem}.json")
            csv_path = os.path.join(safe_dir, f"{stem}.csv")
            if os.path.exists(json_path):
                ticket_stem = stem
                ticket_obj = self._load_json(json_path, default=None)
                break
            if os.path.exists(csv_path):
                ticket_stem = stem
                ticket_obj = parse_ticket_csv(csv_path)
                break

        if ticket_stem is None or ticket_obj is None:
            raise FileNotFoundError(f"No trading ticket found in {safe_dir}")

        rows = ticket_order_rows(ticket_obj)
        matched_row: Optional[Dict[str, Any]] = None
        for r in rows:
            if not isinstance(r, dict):
                continue
            if str(r.get("symbol", "")).strip().upper() == sym_upper:
                matched_row = r
                break

        if matched_row is None:
            raise ValueError(f"Symbol {sym_upper!r} not found in {ticket_stem}")

        action = str(matched_row.get("action", "")).strip().upper()
        raw_delta = (
            matched_row.get("delta_shares")
            if matched_row.get("delta_shares") is not None
            else matched_row.get("shares")
        )
        delta_num = _extract_numeric_shares(raw_delta)
        if action not in ("BUY", "SELL") or delta_num is None or abs(delta_num) <= 0:
            raise ValueError(
                f"Only BUY/SELL orders with non-zero shares can be voided "
                f"(symbol={sym_upper!r}, action={action!r}, delta_shares={raw_delta!r})"
            )

        void_info = _read_voided_ticket_info(safe_dir, (ticket_stem,))
        if void_info["whole_ticket"]:
            raise DuplicateVoidError(
                f"Ticket '{ticket_stem}' in {safe_dir} is already whole-ticket voided"
            )
        if sym_upper in void_info["voided_symbols"]:
            raise DuplicateVoidError(
                f"Symbol '{sym_upper}' is already voided in '{ticket_stem}'"
            )

        exec_date: Optional[str] = None
        if isinstance(ticket_obj, dict):
            exec_date = ticket_obj.get("execution_date") or ticket_obj.get("as_of")
        if not exec_date:
            summary_obj = self._load_json(os.path.join(safe_dir, "summary.json"), default={})
            if isinstance(summary_obj, dict):
                exec_date = summary_obj.get("execution_date") or summary_obj.get("date")
        if not exec_date:
            base = os.path.basename(safe_dir)
            parent_base = os.path.basename(os.path.dirname(safe_dir))
            if validate_date_str(base):
                exec_date = base
            elif validate_date_str(parent_base):
                exec_date = parent_base

        now_iso = datetime.now().isoformat(timespec="seconds")
        delta_val: Any = int(delta_num) if float(delta_num).is_integer() else float(delta_num)
        cur_sh = _extract_numeric_shares(matched_row.get("current_shares"))
        tgt_sh = _extract_numeric_shares(matched_row.get("target_shares"))
        entry: Dict[str, Any] = {
            "symbol": sym_upper,
            "action": action,
            "delta_shares": delta_val,
            "current_shares": (
                int(cur_sh) if cur_sh is not None and float(cur_sh).is_integer() else cur_sh
            ),
            "target_shares": (
                int(tgt_sh) if tgt_sh is not None and float(tgt_sh).is_integer() else tgt_sh
            ),
            "voided_at": now_iso,
            "voided_by": clean_by,
            "reason": clean_reason,
            "note": clean_note,
        }

        voided_symbols_map: Dict[str, Any] = dict(void_info["entries"])
        voided_symbols_map[sym_upper] = entry

        payload: Dict[str, Any] = {
            "ticket": f"{ticket_stem}.json",
            "execution_date": exec_date,
            "voided_at": now_iso,
            "voided_by": clean_by,
            "reason": clean_reason,
            "note": clean_note,
            "voided_symbols": voided_symbols_map,
        }

        marker_path = os.path.join(safe_dir, f"{ticket_stem}.voided.json")
        self._save_json(marker_path, payload)

        adjusted_book = self._planned_book_from_run_dir(safe_dir, (ticket_stem,))
        if adjusted_book is None:
            adjusted_book = self.extract_post_run_holdings(safe_dir) or {}

        return {
            "voided_ticket": payload,
            "post_holdings": adjusted_book,
            "marker_path": marker_path,
        }

    def get_previous_post_holdings(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """PLANNED post-trade holdings of the most recent EARLIER run, plus its run dir.

        "Planned" = what the book should look like IF every ticket row had been filled
        exactly as instructed. Sources, tried per run dir (newest first):
          1. `<run_dir>/post_holdings.json` -- written by `run_live_deploy` from the
             ticket's `target_shares`; the authoritative planning record;
          2. re-derived from `<run_dir>/live_trading_ticket.json|csv` when that file is
             missing (older archives, CLI-produced runs).

        Deliberately does NOT fall back to `holdings.json` / `current_holdings.json` the
        way `extract_post_run_holdings` does: those hold the day's PRE-trade INPUT, i.e.
        exactly the value this comparison exists to audit, so including them would make
        the check agree with itself. Returns `(None, None)` when no earlier run carries
        any plan -- the caller then reports "no reference" instead of a false mismatch.
        """
        for run in self._earlier_runs(date_str, strategy_key, universe_key):
            plan = self._planned_book_from_run_dir(run.get("path"))
            if plan is not None:
                return plan, run.get("path")
        return None, None

    def get_previous_multi_netting_post_holdings(
        self,
        date_str: Optional[str] = None,
        matrix_id: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """PLANNED post-trade book of the most recent EARLIER matrix netting run.

        Matrix runs live at `<archive_dir>/<date>/multi_netted_<matrix>`, i.e. they are
        NOT part of the per-`(strategy, universe)` carry-forward chain that
        `get_previous_post_holdings` walks -- so the holdings-input reconciliation for
        `run_multi_strategy_netted_deploy` needs its own reference.  Same contract as
        `get_previous_post_holdings`: strictly EARLIER date, plan only (post_holdings.json,
        else re-derived from `netted_trading_ticket.json|csv`), never `holdings.json`,
        `(None, None)` when no earlier matrix run carries a plan.

        Directory names are ISO dates, so a reverse lexicographic walk IS
        newest-first; mtime is never consulted (a restored/copied archive would
        otherwise reorder the chain).
        """
        target_date = validate_date_str(date_str)
        clean_m = sanitize_key(matrix_id)
        if not target_date or not clean_m or not os.path.isdir(self.archive_dir):
            return None, None
        suffix = f"multi_netted_{clean_m}"
        try:
            entries = sorted(os.listdir(self.archive_dir), reverse=True)
        except OSError:
            return None, None
        for entry in entries:
            if not _DATE_RE.match(entry) or entry >= target_date:
                continue
            run_dir = os.path.join(self.archive_dir, entry, suffix)
            plan = self._planned_book_from_run_dir(run_dir, ("netted_trading_ticket",))
            if plan is not None:
                return plan, run_dir
        return None, None

    def get_holdings(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Holdings at the START of date_str (i.e. the input to that day's Stage 2 run).

        Resolution order:
          1. The book this run dir should DISPLAY (`_display_book_for_run_dir`, 25.9.11):
             a dir that carries a Stage-2 artifact yields its PLANNED POST book
             (`post_holdings.json`, else the ticket's `target_shares`); only a dir that
             never ran Stage 2 shows `holdings.json` / `current_holdings.json` directly.
             (Before 2026-10-30 this step returned the snapshot unconditionally, so
             `GET /api/holdings` served the 2026-10-29 ghost lots `600584.SH` /
             `600362.SH` for a completed round. The raw submitted book is still
             reachable via `get_run(...)["pre_trade_holdings"]`.)
          2. Post-trade holdings carried forward from the most recent EARLIER run.
          3. Legacy flat archive snapshot.  (The global `data/current_holdings.json` fallback
             was removed on 2026-10-30 -- the archive is the only store; see
             `_LEGACY_STATE_FILENAMES`.)
        With no date: post-trade holdings of the latest run for (strategy, universe).

        (L2.62) A session can now own several instance dirs.  Step 1 prefers the NEWEST
        instance's book and then walks the session's earlier instances newest-first
        before falling back to earlier DAYS: a same-day rerun that submits no explicit
        book must be reconciled against the book that same session actually started from,
        not against yesterday's.
        """
        date_str = validate_date_str(date_str)
        if date_str:
            base_dir = self.find_existing_run_base_dir(strategy_key, universe_key, date_str)
            # (25.9.11) DISPLAY rule, same helper as `get_run`: a dir that completed Stage 2
            # must hand back its PLANNED POST book, not its stale pre-trade `holdings.json`.
            # Without this, `GET /api/holdings` kept returning the 2026-10-29 ghost lots
            # (`600584.SH` / `600362.SH`) for a completed round.  The value is IDENTICAL for
            # every dir without a Stage-2 artifact (`"snapshot"` arm of the helper).
            snap, _source = self._display_book_for_run_dir(
                self.resolve_latest_instance_dir(base_dir)
            )
            if snap is None and base_dir:
                for instance_dir in reversed(list_instances_for_date(base_dir)):
                    snap, _source = self._display_book_for_run_dir(instance_dir)
                    if snap is not None:
                        break
            if snap is not None:
                return snap

            if strategy_key and universe_key:
                carried = self._carry_forward_holdings(date_str, strategy_key, universe_key)
                if carried is not None:
                    return carried

            legacy = self._load_json(os.path.join(self.archive_dir, date_str, "holdings.json"), default=None)
            if isinstance(legacy, dict):
                return legacy
        elif strategy_key and universe_key:
            latest = self._carry_forward_holdings(None, strategy_key, universe_key)
            if latest is not None:
                return latest

        # (2026-10-30) NO global `data/current_holdings.json` fallback: that third copy of
        # the book is gone. An unresolved date now means "no book known for this date",
        # which callers must treat as unknown (empty here, for the UI's read path) rather
        # than as a durable position list. `resolve_seed_holdings` is the deploy-path
        # entry point and can distinguish "unknown" (None) from "confirmed all-cash" ({}).
        return {}

    def resolve_seed_holdings(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        """The book a Stage-2 deploy may SEED from, plus where it came from.

        Returns `(book, source)` with `source` one of:
          * `"operator_manual_correction"` -- a HUMAN asserted this session's book
            (`operator_holdings.json`, written by `save_holdings` on a manual save only).
            Read BEFORE the plan because the plan is what a partial fill corrects;
          * `"operator_snapshot"` -- a same-session book INSIDE the run archive: either an
            operator/manual snapshot (`holdings.json` / `current_holdings.json`) in a dir
            that never ran Stage 2, or -- when that dir DID run Stage 2 -- its PLANNED post
            book (`post_holdings.json`, else re-derived from the ticket), because a
            completed round's `holdings.json` is merely that round's stale PRE-trade input;
          * `"previous_post_holdings"` -- the PLANNED post-trade book of the most recent
            earlier run for `(strategy, universe)` (`post_holdings.json`, else re-derived
            from that run's ticket);
          * `"none"` -- no book at all.

        CRITICAL CONTRACT -- `None` is NOT `{}`:
          * `(None, "none")` means "we do not know the book". A deploy must REFUSE
            (`LiveSeedBookMissingError`), never size from zero: an empty book makes every
            target weight look like a fresh BUY, which re-buys lots that were sold.
          * `({}, "previous_post_holdings")` means "CONFIRMED all-cash" (every ticket row
            of the previous round liquidated, or the previous round planned a flat book).
            That is a legitimate seed and must be honoured as zero positions.

        Why this method exists instead of callers chaining readers themselves
        (2026-10-30): the global `data/current_holdings.json` used to sit at the end of the
        chain and silently turned "no seed available" into "last-saved book", i.e. a third
        copy of the book that disagreed with the archive. It is gone -- `get_holdings`
        returns `{}` for an unresolved date, so a caller that only needs a display value
        can still use it, while the DEPLOY path must call this and respect `None`.

        Resolution (reuses the D8-hardened archive helpers -- no archive walk is
        re-implemented here):
          0. (2026-10-30, ITEM 2) If this session carries an OPERATOR CORRECTION
             (`operator_holdings.json`, written by a manual save), it seeds the deploy
             (`"operator_manual_correction"`).  It is consulted FIRST among the archive
             sources because the round's plan is precisely what a partial fill corrects:
             a deploy that re-seeded from the plan would size "held == target" and emit no
             order at all.  (The caller's own explicit book still wins outright -- that arm
             is decided in `run_live_deploy`, which never calls this function when
             `current_holdings` is not `None`.)
          1. If `date_str` resolves to an existing run base dir, walk that SESSION's
             candidate dirs NEWEST instance first (`list_instances_for_date` reversed, which
             ends on the flat dir -- the session's chronological FIRST instance).  Inside
             each candidate (see the PRECEDENCE note below):
               a. its PLANNED post book (`_planned_book_from_run_dir`: `post_holdings.json`,
                  else the ticket) wins, because that is the only record of what the round
                  actually intended to hold;
               b. a dir that carries NO Stage-2 artifact may contribute its snapshot
                  (`holdings.json` / `current_holdings.json`) as `"operator_snapshot"`;
               c. a dir that carries a Stage-2 artifact but no resolvable planned book is
                  SKIPPED -- its `holdings.json` is that round's pre-trade input, never the
                  operator's current book.
          2. Otherwise carry forward the previous run's PLANNED book via
             `get_previous_post_holdings` (strictly earlier dates, never `holdings.json`).
          3. Otherwise `(None, "none")`.

        PRECEDENCE (2026-10-30 defect, this method's reason for the a/b/c order above):
        `holdings.json` has TWO writers with different meanings -- `save_holdings` (the
        operator's hand-entered book, which is exactly what `"operator_snapshot"` claims)
        and `save_daily_run` (the Stage-2 deploy persisting its own PRE-trade seed before
        launching the child).  So in a dir that already completed Stage 2 the file is a
        stale pre-trade snapshot and the authoritative book is the SAME dir's
        `post_holdings.json`.  Real evidence: the live archive's
        `chan_four_state_blend/custom_astock_202609_20_new/2026-10-29/215823/` contains a
        ghost `holdings.json` (`600584.SH:100`, `600362.SH:100` -- lots the same round's
        `post_holdings.json` had already dropped, deliberately preserved as defect
        evidence).  A same-day rerun with no explicit book resolved that ghost as
        `"operator_snapshot"`, the D5 phantom-reference check only WARNed, and the deploy
        sized orders from a book claiming already-sold lots were held -- that is exactly
        the 2026-10-30 incident recurring.  Hence: a Stage-2 artifact in the dir
        (`has_stage2_artifact`: `post_holdings.json` / ticket) makes that dir's
        `holdings.json` unusable as `"operator_snapshot"`.
        """
        date_str = validate_date_str(date_str)

        if date_str:
            base_dir = self.find_existing_run_base_dir(strategy_key, universe_key, date_str)
            if base_dir:
                # (2026-10-30, ITEM 2) An operator's own correction for THIS session first:
                # a same-day manual save is the only record of a PARTIAL FILL, and the
                # round's plan is exactly what it corrects.  Seeding from the plan instead
                # makes the next deploy see "held == target" and emit zero orders.
                correction = self._operator_correction_for_run_dir(base_dir)
                if correction is not None:
                    return correction, OPERATOR_MANUAL_CORRECTION_SOURCE
                candidates = list(reversed(list_instances_for_date(base_dir)))
                # `list_instances_for_date` omits the flat dir when it only CONTAINERS
                # instances; `base_dir` is still the place a Stage-2 pre-trade input lands,
                # so try it last (same "flat dir is the first instance" rule as `get_holdings`).
                if base_dir not in candidates:
                    candidates.append(base_dir)
                for run_dir in candidates:
                    # PRECEDENCE (see the docstring): the planned post book beats the same
                    # dir's `holdings.json`, which in a completed Stage-2 round is only the
                    # pre-trade seed `save_daily_run` wrote (`{}` here is a CONFIRMED plan).
                    plan = self._planned_book_from_run_dir(run_dir)
                    if plan is not None:
                        return plan, "operator_snapshot"
                    # Stage 2 ran here but left no resolvable plan: `holdings.json` is that
                    # round's PRE-trade input, so it must never be returned as the current
                    # book.  Skip the dir rather than trust it.
                    if has_stage2_artifact(run_dir):
                        continue
                    snap = self._load_snapshot_holdings(run_dir)
                    if snap is not None:
                        return snap, "operator_snapshot"

        if strategy_key and universe_key:
            plan, _run_dir = self.get_previous_post_holdings(date_str, strategy_key, universe_key)
            if plan is not None:  # `{}` is a CONFIRMED all-cash plan, not "unknown"
                return plan, "previous_post_holdings"

        return None, "none"

    def _plan_book_date_dirs(
        self,
        target_date: str,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> List[str]:
        """Dated directories that may carry `target_date`'s plan book.

        Scoped callers (`strategy_key` + `universe_key`, what the web UI always sends) get
        exactly their session's dated directory -- another strategy's plan must never be
        used as the reference.  A selection-less caller (legacy flat layout / a bare
        `{"date": ...}` body) gets the flat `<archive>/<date>` directory plus every
        `<archive>/<strategy>/<universe>/<date>` that exists, so omitting the keys cannot be
        used to dodge the guard.
        """
        base_dir = self.find_existing_run_base_dir(strategy_key, universe_key, target_date)
        if base_dir:
            return [base_dir]
        if strategy_key and universe_key:
            return []
        if not os.path.isdir(self.archive_dir):
            return []
        candidates: List[str] = []
        flat = os.path.join(self.archive_dir, target_date)
        if is_run_dir(flat):
            candidates.append(flat)
        try:
            strategy_entries = sorted(os.listdir(self.archive_dir))
        except OSError:
            return candidates
        for s_entry in strategy_entries:
            s_path = os.path.join(self.archive_dir, s_entry)
            if s_entry == target_date or not os.path.isdir(s_path):
                continue
            try:
                universe_entries = sorted(os.listdir(s_path))
            except OSError:
                continue
            for u_entry in universe_entries:
                cand = os.path.join(s_path, u_entry, target_date)
                if os.path.isdir(cand) and cand not in candidates:
                    candidates.append(cand)
        return candidates

    def plan_books_for_date(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> List[Tuple[Dict[str, Any], str]]:
        """One plan book per dated directory, each with the run dir it came from.

        SELECTION RULE: newest run instance first (`list_instances_for_date` reversed, i.e.
        the same ordering every reader uses -- the instance's own `summary.json` timestamp
        with the `HHMMSS` name as fallback/tiebreak, never mtime).  If that instance has no
        `post_holdings.json`, the walk continues to the newest instance that HAS one; a
        superseded instance is therefore only ever consulted when no newer instance carries
        a plan at all.  The flat `<date>/` directory is the session's FIRST instance by the
        layout contract, so it is walked last.

        A scoped (strategy + universe) call yields at most ONE candidate -- another
        strategy's plan is never a reference.  A selection-less call yields the flat legacy
        directory plus every `<strategy>/<universe>/<date>` that exists, so omitting the
        keys can neither dodge the guard nor silently pick one selection's plan over
        another's.

        File existence decides, not the D5 attestation verdict: the question here is "does
        this round's plan record say the same thing the table says?", and a half-written
        `post_holdings.json` is a writer defect to investigate, never a licence to bless a
        plan-shaped book.  A non-dict payload is treated as "no plan in this instance".

        (`2026-11-16/supersession.json` is NOT consulted -- same-date instances are ordered
        by their own declared write time, which is what that file would restate.)
        """
        target_date = validate_date_str(date_str)
        if not target_date:
            return []
        candidates: List[Tuple[Dict[str, Any], str]] = []
        for date_dir in self._plan_book_date_dirs(target_date, strategy_key, universe_key):
            for instance_dir in reversed(list_instances_for_date(date_dir)):
                status = read_post_holdings_status(instance_dir)
                if status.get("file_exists") and isinstance(status.get("book"), dict):
                    candidates.append((status["book"], instance_dir))
                    break
        return candidates

    def plan_book_for_date(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """`(book, run_dir)` of the date's LATEST plan book, or `(None, None)`.

        Single-answer view of :meth:`plan_books_for_date` (same selection rule); the save
        guard iterates the full candidate list so a selection-less caller cannot slip past
        by matching a plan other than the first one scanned.
        """
        candidates = self.plan_books_for_date(date_str, strategy_key, universe_key)
        return candidates[0] if candidates else (None, None)

    def assert_not_plan_book_save(
        self,
        holdings: Dict[str, Any],
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> None:
        """Refuse a MANUAL save that re-persists this date's plan as a verified book.

        Raises :class:`UnconfirmedPlanBookSaveError` when ALL of these hold:
          * the submitted book carries at least one non-zero share position;
          * it equals, order-insensitively and share-for-share, the date's latest plan book
            (`plan_books_for_date`);
          * the caller did not pass `confirm_plan_book=true`.

        An EMPTY / all-zero / weight-only book returns immediately: that shape is
        `EmptyBookConfirmationRequiredError`'s business on the deploy path, and the two
        gates are independent (see the module-level note above the error class).
        """
        submitted = _plan_shape_shares(holdings)
        if not submitted:
            return
        for plan, plan_run_dir in self.plan_books_for_date(date_str, strategy_key, universe_key):
            if submitted != _plan_shape_shares(plan):
                continue
            logging.warning(
                "[plan-book-save] 提交的持仓与同日计划账本完全一致且未声明 %s=true，已拒绝保存: "
                "date=%s strategy=%s universe=%s plan_dir=%s",
                PLAN_BOOK_CONFIRM_FIELD,
                date_str,
                strategy_key,
                universe_key,
                plan_run_dir,
            )
            raise UnconfirmedPlanBookSaveError(
                plan_book_save_unconfirmed_message(date_str, plan_run_dir=plan_run_dir),
                date_str=date_str,
                plan_run_dir=plan_run_dir,
            )

    def save_holdings(
        self,
        holdings: Dict[str, Any],
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        run_dir: Optional[str] = None,
        confirm_plan_book: bool = False,
        entry_prices: Optional[Dict[str, float]] = None,
    ) -> None:
        """Persist the operator's holdings input into the day's archive snapshot.

        `run_dir` (L2.62) pins the write to THIS round's instance directory.  Callers in
        the deploy path must always pass it: `get_run_dir(prefer_existing=True)` resolves
        the session's BASE directory, and the `_carry_forward_*` readers additionally
        refuse same-day runs, so relying on "latest" would write today's book into a
        directory that no reader walks forward to -- i.e. it would break the chain.

        (2026-10-30) The archive snapshot is the ONLY write. The global
        `data/current_holdings.json` write is deleted: three duplicate copies of the book
        let an already-sold lot resurrect whenever the global lagged the archive.

        (2026-10-30, ITEM 2) A MANUAL save (no `run_dir`) ALSO writes the
        `operator_holdings.json` sidecar next to the byte-identical `holdings.json`, which is
        the only file that means "a human asserted this book against broker fills".  The
        deploy path always passes `run_dir` (`run_live_deploy` pins THIS round's instance
        dir) and therefore NEVER writes it: marking an automated pre-trade seed as a human
        assertion would display/size that seed as the true book -- the 2026-10-29 ghost-lot
        defect all over again.  `run_dir=None` is exactly "an operator typed this in".

        (SSOT item 10, 2026-11-16) The MANUAL arm additionally refuses a non-empty book
        identical to this date's LATEST plan (`post_holdings.json`) unless
        `confirm_plan_book=True`: the UI paints the plan, so one click on 「保存持仓」
        otherwise turned the projection into `operator_holdings.json` -- a book that
        outranks the plan on both the display and the seed path.  The guard runs BEFORE
        `os.makedirs`, so a refused save leaves no trace, and it never runs for a
        deploy-path save (`run_dir` pinned): that arm is already guarded by `edited` in
        `execution_service`.

        (Phase A, 2026-11-30) `entry_prices` is the operator's hand-maintained WEIGHTED cost
        basis (元/股, symbol -> price).  It is written ONLY to the MANUAL-save sidecar as
        `entry_prices` + `entry_prices_source: operator_fill` +
        `entry_prices_semantics: operator_weighted_cost` + `entry_prices_input_at`, because
        `holdings.json` must keep its byte-identical `{symbol: shares}` shape (multiple
        readers depend on it).  `None`/`{}` means "not provided": the sidecar is then
        written WITHOUT those keys, byte-comparable to a pre-Phase-A file.  A deploy-path
        save (`run_dir` pinned) never writes the sidecar at all, so it can never carry
        prices either.  Nothing here feeds an exit/stop-loss/P&L decision.
        """
        date_str = validate_date_str(date_str)
        if date_str and run_dir is None and not confirm_plan_book:
            self.assert_not_plan_book_save(holdings, date_str, strategy_key, universe_key)
        if date_str:
            daily_dir = run_dir or self.get_run_dir(strategy_key, universe_key, date_str, prefer_existing=True)
            os.makedirs(daily_dir, exist_ok=True)
            if run_dir is None:
                # Sidecar FIRST, then `holdings.json` (both atomic): a failed sidecar write
                # must never leave an older `operator_holdings.json` outranking an updated
                # `holdings.json`.  `holdings.json` stays byte-identical (other readers depend
                # on it); this file only ADDS the "a human reviewed this" fact.
                now_iso = datetime.now().astimezone().isoformat()
                sidecar: Dict[str, Any] = {
                    "saved_at": now_iso,
                    "source": OPERATOR_MANUAL_CORRECTION_SOURCE,
                    "holdings": holdings,
                }
                if entry_prices is not None:
                    cleaned_entry_prices = (
                        self._entry_prices_from_envelope(
                            {ENTRY_PRICES_FIELD: entry_prices}
                        )
                        if entry_prices
                        else None
                    )
                    if cleaned_entry_prices:
                        sidecar[ENTRY_PRICES_FIELD] = cleaned_entry_prices
                        sidecar[ENTRY_PRICES_SOURCE_FIELD] = ENTRY_PRICES_SOURCE_OPERATOR_FILL
                        sidecar[ENTRY_PRICES_SEMANTICS_FIELD] = (
                            ENTRY_PRICES_SEMANTICS_OPERATOR_WEIGHTED_COST
                        )
                        sidecar[ENTRY_PRICES_INPUT_AT_FIELD] = now_iso
                    else:
                        sidecar[ENTRY_PRICES_CLEARED_FIELD] = True
                        sidecar[ENTRY_PRICES_INPUT_AT_FIELD] = now_iso
                self._save_json(os.path.join(daily_dir, OPERATOR_HOLDINGS_FILENAME), sidecar)
            self._save_json(os.path.join(daily_dir, "holdings.json"), holdings)

    # --------------------------------------------------------------------------
    # Market clock: single owner of the daily-archive date key (L2.4 / L2.5)
    # --------------------------------------------------------------------------
    def market_clock_markets(
        self,
        symbols: Optional[List[str]] = None,
        universe_file: Optional[str] = None,
        market: Optional[str] = None,
    ) -> List[str]:
        """Markets this book trades on, inferred from symbols (sorted, deduped).

        `market` (an operator's explicit `--market`) wins outright: when given, only
        that market votes.  Otherwise the symbols of `symbols` / `universe_file` vote,
        cash proxies (`BIL`/`CASH*`) are skipped -- they have no calendar and a US
        T-bill ETF in a China book would otherwise make it look cross-market -- and an
        uninferrable ticker abstains rather than raising.  Empty result means "no
        evidence"; the date resolver then falls back to China, the workspace default.
        """
        if market:
            return [str(market).strip().lower()]

        from common.market_clock import infer_market_from_symbol

        candidates = list(symbols or [])
        if not candidates:
            candidates = read_universe_symbols(universe_file)

        markets = set()
        for sym in candidates:
            if not sym or is_clock_cash_proxy(sym):
                continue
            try:
                markets.add(infer_market_from_symbol(str(sym).strip().upper()))
            except Exception:
                # Index/odd ticker: no calendar evidence, simply does not vote.
                continue
        return sorted(markets)

    def market_clock_date(
        self,
        symbols: Optional[List[str]] = None,
        universe_file: Optional[str] = None,
        market: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> str:
        """ISO date of the market clock's latest PUBLISHED session for this book.

        THE date-key resolver: the daily run directory, `summary.json`'s `date` /
        `as_of`, `get_multi_netting_run_dir`'s fallback and the `/api/*/latest`
        lookups all come from here, so they cannot disagree about which session a
        run belongs to.  A cross-market book takes the EARLIEST market's session
        (no symbol may be required to have published beyond its own close).

        `date.today()` must never appear as a fallback anywhere in this layer: the
        host's calendar day is a non-trading weekend on Saturdays and, intraday, a
        bar that does not exist yet.
        """
        try:
            from common.market_clock import expected_last_session
        except ImportError:  # pragma: no cover - repo root not importable yet
            if self.repo_root not in sys.path:
                sys.path.insert(0, self.repo_root)
            from common.market_clock import expected_last_session

        markets = self.market_clock_markets(symbols, universe_file, market=market)
        if not markets:
            markets = ["china"]
        return min(expected_last_session(m, now=now) for m in markets).isoformat()

    def get_quotes(
        self,
        symbols: List[str],
        as_of_date: Optional[str] = None,
        data_provider: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch latest quotes and reference market prices for a list of ticker symbols.

        (L2.3) This is a LIVE price path, so it may not fall back to the cache's lenient
        "we synced today" answer: the expected session is resolved and passed explicitly.
        Without an explicit `as_of_date` the target date is the MARKET clock's latest
        published session (never the host's `date.today()`), which is also what the cache
        must actually hold. A cross-market symbol list uses the EARLIEST of the involved
        markets' expected sessions, so no symbol is demanded to have published beyond its
        own market's close.
        """
        provider_name = data_provider or self.default_data_provider or "marketdb"

        from common.market_clock import (
            expected_last_session as _expected_last_session,
            infer_market_from_symbol,
        )

        clean_symbols = [str(s).strip().upper() for s in symbols if s and str(s).strip()]

        # Cash proxies have no meaningful calendar (they are priced at 1.0 below) and
        # BIL/CASH would otherwise make a single-market book look cross-market.
        market_symbols = [s for s in clean_symbols if s not in ("BIL", "CASH") and not s.startswith("CASH")]
        markets = set()
        for sym in market_symbols:
            try:
                markets.add(infer_market_from_symbol(sym))
            except Exception:
                continue
        clock_market = sorted(markets)[0] if markets else "china"
        clock_expected = _expected_last_session(clock_market)
        if len(markets) > 1:
            clock_expected = min(_expected_last_session(m) for m in markets)

        target_date = validate_date_str(as_of_date) or clock_expected.isoformat()
        quote_expected_session = (
            pd.Timestamp(target_date).date() if as_of_date else clock_expected
        )

        quotes: Dict[str, Dict[str, Any]] = {}
        for sym in clean_symbols:
            if sym in ("BIL", "CASH") or sym.startswith("CASH"):
                quotes[sym] = {
                    "symbol": sym,
                    "name": "流动性现金",
                    "price": 1.0,
                    "date": target_date,
                    "source": "cash_proxy",
                }

        needed_symbols = [s for s in clean_symbols if s not in quotes]
        if not needed_symbols:
            return {"quotes": quotes, "data_provider": provider_name, "as_of_date": target_date}

        # 1. Check if run archive exists for target_date or previous run with executed prices
        ticket_prices: Dict[str, float] = {}
        ticket_dates: Dict[str, str] = {}
        run_bundle = None
        if strategy_key and universe_key:
            run_bundle = self.get_run(target_date, strategy_key=strategy_key, universe_key=universe_key)
            if not run_bundle:
                run_bundle = self.get_previous_run(target_date, strategy_key=strategy_key, universe_key=universe_key)

        if run_bundle and run_bundle.get("trading_ticket"):
            bundle_date = run_bundle.get("date", target_date)
            for r in run_bundle["trading_ticket"]:
                if isinstance(r, dict) and r.get("symbol") and r.get("price") is not None:
                    try:
                        p_val = float(r["price"])
                        if p_val > 0:
                            ticket_prices[r["symbol"].upper()] = p_val
                            ticket_dates[r["symbol"].upper()] = bundle_date
                    except (ValueError, TypeError):
                        pass

        # 2. Query market data provider
        start_date = (pd.Timestamp(target_date) - timedelta(days=35)).strftime("%Y-%m-%d")
        loaded_universe: Dict[str, Any] = {}
        try:
            from common.data import load_universe
            # (2026-10-27) READ-ONLY cache. This is a display path: "open the page, fetch a
            # quote" must never create/repair the production DuckDB cache. Before this flag,
            # a deleted `<repo>/data/cache.duckdb` came back to life -- with exactly the
            # requested 4 holdings and the 35-day window below -- the moment someone opened
            # the UI. With `cache_read_only=True` a missing/stale cache is a missing QUOTE:
            # `DuckDBCache(read_only=True)` raises `FileNotFoundError` here and the handler
            # below degrades to "no price for this batch" instead of rebuilding the file.
            loaded_universe = load_universe(
                needed_symbols,
                start=start_date,
                end=target_date,
                interval="1d",
                use_cache=True,
                cache_dir=self.cache_dir,
                provider=provider_name,
                expected_last_session=quote_expected_session,
                cache_read_only=True,
            )
        except Exception as exc:
            # Deliberately keep the console line (operators tail this) AND log it, with the
            # cache_dir and exception type, because "the cache is gone" is the single most
            # likely cause and it must be diagnosable from the log without tracing.
            print(f"[get_quotes] Warning: failed to load from provider '{provider_name}': {exc}")
            logger.warning(
                "[get_quotes] failed to load %d symbol(s) from provider '%s' (cache_dir=%s, "
                "cache_read_only=True): %s: %s",
                len(needed_symbols),
                provider_name,
                getattr(self, "cache_dir", None),
                type(exc).__name__,
                exc,
            )

        for sym in needed_symbols:
            stock_name = get_stock_name(sym, sym)
            has_ticket = sym in ticket_prices
            t_price = ticket_prices.get(sym)
            t_date = ticket_dates.get(sym, "")

            df = loaded_universe.get(sym)
            has_df = df is not None and hasattr(df, "empty") and not df.empty and "Close" in df.columns
            if has_df:
                last_price = float(df["Close"].iloc[-1])
                last_date = df.index[-1].strftime("%Y-%m-%d") if hasattr(df.index[-1], "strftime") else str(df.index[-1])[:10]
                # (L2.3) Same single freshness owner as the live ticket paths; a UI quote
                # may still be shown for a stale bar, but it must SAY so rather than look
                # like the current price (the 2026-10-22 defect, in display form).
                price_is_stale = is_stale_bar(df, quote_expected_session.isoformat())

                # If provider is synthetic but we have real executed ticket prices, NEVER overwrite with synthetic!
                if has_ticket and provider_name == "synthetic":
                    quotes[sym] = {
                        "symbol": sym,
                        "name": stock_name,
                        "price": t_price,
                        "date": t_date or target_date,
                        "source": "ticket_archive",
                    }
                # If ticket price date is newer than or equal to provider date, prefer real ticket price
                elif has_ticket and t_date and t_date >= last_date:
                    quotes[sym] = {
                        "symbol": sym,
                        "name": stock_name,
                        "price": t_price,
                        "date": t_date,
                        "source": "ticket_archive",
                    }
                else:
                    quotes[sym] = {
                        "symbol": sym,
                        "name": stock_name,
                        "price": last_price,
                        "date": last_date,
                        "source": provider_name,
                        "stale": price_is_stale,
                        "expected_session": quote_expected_session.isoformat(),
                    }
            elif has_ticket:
                quotes[sym] = {
                    "symbol": sym,
                    "name": stock_name,
                    "price": t_price,
                    "date": t_date or target_date,
                    "source": "ticket_archive",
                }
            else:
                quotes[sym] = {
                    "symbol": sym,
                    "name": stock_name,
                    "price": None,
                    "date": None,
                    "source": "not_found",
                }

        return {"quotes": quotes, "data_provider": provider_name, "as_of_date": target_date}

    # --------------------------------------------------------------------------
    # Account State Management (Global + Daily Archive)
    # --------------------------------------------------------------------------
    def get_account_state(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        date_str = validate_date_str(date_str)
        if date_str:
            # 1. Exact run dir for date_str. (L2.62) Same walk as `get_holdings`: the
            # session's NEWEST instance first, then its earlier instances newest-first --
            # a same-day rerun's baseline is the state that session already carries, not
            # yesterday's. Only `account_state.json` is read on that walk.
            base_dir = self.find_existing_run_base_dir(strategy_key, universe_key, date_str)
            d = None
            for instance_dir in reversed(list_instances_for_date(base_dir)):
                d = self._load_json(os.path.join(instance_dir, "account_state.json"))
                if d:
                    break
            if not d and base_dir:
                d = self._load_json(os.path.join(base_dir, "account_state.json"))
            if d:
                return d

            # 2. Carry forward from the most recent earlier run that has an account state
            if strategy_key and universe_key:
                carried = self._carry_forward_account_state(date_str, strategy_key, universe_key)
                if carried:
                    return carried

            legacy = self._load_json(os.path.join(self.archive_dir, date_str, "account_state.json"))
            if legacy:
                return legacy
        elif strategy_key and universe_key:
            latest = self._carry_forward_account_state(None, strategy_key, universe_key)
            if latest:
                return latest

        # (2026-10-30) No global `data/account_state.json` read: the archive is the only
        # store. A fresh book gets the engine's own baseline literal (documented in
        # `_DEFAULT_ACCOUNT_STATE` -- note it also zeroes NAV history, so it cannot be
        # confused with a carried-forward state either).
        return dict(_DEFAULT_ACCOUNT_STATE)

    def save_account_state(
        self,
        state: Dict[str, Any],
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        run_dir: Optional[str] = None,
    ) -> None:
        """Persist account state into the day's archive copy (the ONLY copy).

        `run_dir` (L2.62) pins the archive write to THIS round's instance directory; the
        deploy path must pass it for the same reason `save_holdings` documents.

        (2026-10-30) The global `data/account_state.json` write is deleted: the archive is
        the single source of truth for the book, and a second persisted copy could disagree.
        """
        date_str = validate_date_str(date_str)
        if date_str:
            daily_dir = run_dir or self.get_run_dir(strategy_key, universe_key, date_str, prefer_existing=True)
            os.makedirs(daily_dir, exist_ok=True)
            self._save_json(os.path.join(daily_dir, "account_state.json"), state)

    def latest_account_state_at_or_before(
        self,
        date_str: Optional[str],
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Account state of the newest run at-or-before `date_str` (same-day instances included).

        (L2.62) Stage 2 reads forward-only state (`lifecycle_states`, `entry_prices`,
        `entry_signal_streak`, `zero_target_streak`, `last_exit_date`, `holding_bars`)
        from `--account-state-file`.  A fresh instance dir starts empty, so without this
        seed a same-day rerun would run WITHOUT the session's lifecycle/streak state --
        silently changing the ticket and breaking the carry-forward chain.  In the old
        flat layout the file simply existed in the (reused) run dir, which is exactly what
        this resolves to on a first-of-day deploy (the same day's Stage-1 state).

        D8 (2026-10-29 incident): per DATE, walk the session's instances newest-first
        (`list_instances_for_date`, exactly the walk `get_account_state` uses) instead of
        trusting `list_runs`' row order.  A flat Stage-1-only seed sorts AFTER
        `<date>/<HHMMSS>/` on paper, but it is a different `os.walk` row with its own
        (possibly stale) `account_state.json`; resolving the whole date through one
        ordered instance walk means the seed can only ever be the LAST resort, never the
        winner.  Legacy flat-only archives are untouched (the walk returns just the flat
        dir when there are no instance subdirs).

        (2026-11-08/184755 incident) "Newest existing `account_state.json`" is NOT the
        same thing as "newest state a completed round produced".  A rejected explicit
        as-of left an orphan instance holding a copied 11-05 book plus
        `health_status: "FAILED"`, and it outranked the older healthy dirs.  Both the
        per-instance walk and the legacy/flat branch therefore require
        `_instance_state_is_trustworthy` before a state file may be seeded.  That filter
        changes WHICH instance is seeded, never how the state is version-stamped: the
        fail-closed parity contract (`scripts/live_preflight.py::
        assert_account_state_version_parity`) is untouched and still refuses a
        wrong-version state at Stage 2.
        """
        target = validate_date_str(date_str)
        if not target or not strategy_key or not universe_key:
            return None
        prefer_instance = prefer_instance_state_enabled()
        visited_dates: set = set()
        for run in self.list_runs(strategy_key=strategy_key, universe_key=universe_key, require_both=True):
            run_date = str(run.get("date") or "")
            if run_date > target:
                continue
            path = run.get("path")
            if not path:
                continue
            if not prefer_instance:
                if not _instance_state_is_trustworthy(path):
                    continue
                state = self._load_json(os.path.join(path, "account_state.json"))
                if state:
                    return state
                continue
            # One ordered walk per DATE: newest instance first, the flat dir last.
            key = run_date or path
            if key in visited_dates:
                continue
            visited_dates.add(key)
            base_dir = os.path.dirname(path) if is_instance_dir_name(os.path.basename(path)) else path
            for instance_dir in reversed(list_instances_for_date(base_dir) or [path]):
                if not _instance_state_is_trustworthy(instance_dir):
                    continue
                state = self._load_json(os.path.join(instance_dir, "account_state.json"))
                if state:
                    return state
            # `base_dir` may be a bare container (`is_run_dir` false) for a matrix-run
            # subdirectory: read that run dir itself rather than giving up on the date.
            if _instance_state_is_trustworthy(path):
                state = self._load_json(os.path.join(path, "account_state.json"))
                if state:
                    return state
        return None

    # --------------------------------------------------------------------------
    # Daily Archive Runs Management (Keyed by Strategy and Universe)
    # --------------------------------------------------------------------------
    def _assert_inside_archive(self, path: str) -> str:
        """Defense in depth against path traversal: every archive path must stay under archive_dir."""
        root = os.path.realpath(self.archive_dir)
        real = os.path.realpath(path)
        if os.path.commonpath([root, real]) != root:
            raise ValueError(f"Refusing archive path outside archive_dir: {path}")
        return path

    def allocate_run_instance_dir(
        self,
        base_dir: Optional[str] = None,
        *,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        date_str: Optional[str] = None,
        now: Optional[datetime] = None,
        split: Optional[bool] = None,
    ) -> str:
        """This round's run directory (creating it), see `storage.allocate_run_instance_dir`.

        (L2.62) Storage-manager entry point so callers (and tests) have ONE seam: the module
        function stays pure-ish and `ExecutionService` never has to know the layout rule.
        Either pass `base_dir` explicitly or let it be derived from the archive keys.
        """
        base = base_dir or self.get_run_dir(
            strategy_key, universe_key, date_str, prefer_existing=True
        )
        return allocate_run_instance_dir(base, now=now, split=split)

    @staticmethod
    def list_instances_for_date(date_dir: Optional[str]) -> List[str]:
        """Run dirs of one dated dir, OLD -> NEW (flat first, then `HHMMSS`), see module fn."""
        return list_instances_for_date(date_dir)

    @staticmethod
    def resolve_latest_instance_dir(date_dir: Optional[str]) -> Optional[str]:
        """Newest run dir of one dated dir (max `HHMMSS`, else flat), see module fn."""
        return resolve_latest_instance_dir(date_dir)

    def find_existing_run_base_dir(
        self,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        date_str: Optional[str] = None,
    ) -> Optional[str]:
        """Find the dated run DIRECTORY (never an `HHMMSS` instance) for a session.

        (L2.62) One session can own several instance dirs (`<date>/`, `<date>/090000/`,
        `<date>/130000/`).  This returns the dated directory itself; readers that need
        "the run for this session" use `resolve_latest_instance_dir` on top of it
        (`find_existing_run_dir` does that), while readers that need the whole session
        (holdings/account-state snapshot walks) use `list_instances_for_date`.
        """
        strategy_key = sanitize_key(strategy_key)
        universe_key = sanitize_key(universe_key)
        date_str = validate_date_str(date_str)

        def _matches(p: str) -> bool:
            if not os.path.exists(p):
                return False
            if date_str:
                # (L2.62) A dated dir is also a hit when it only CONTAINERS instance dirs
                # (`<date>/091500/`): the flat directory is merely the first instance, so a
                # session whose flat files were pruned must still be discoverable. An EMPTY
                # date dir stays invalid (see `test_empty_date_dir_is_not_treated_as_valid_
                # run_and_falls_back_to_previous`) -- there is nothing to read in it.
                return is_run_dir(p) or bool(list_instances_for_date(p))
            return os.path.isdir(p)

        def _join(*parts: str) -> str:
            return os.path.join(*[p for p in parts if p])

        if not strategy_key or not universe_key:
            if date_str:
                flat_legacy = os.path.join(self.archive_dir, date_str)
                if _matches(flat_legacy):
                    return flat_legacy
            return None

        # 1. Direct candidate
        cand = self.get_run_dir(strategy_key, universe_key, date_str, prefer_existing=False)
        if _matches(cand):
            return cand

        # 2. Check universe key variants under strategy_key
        for u_var in get_universe_key_variants(universe_key):
            cand_var = self.get_run_dir(strategy_key, u_var, date_str, prefer_existing=False)
            if _matches(cand_var):
                return cand_var

        def _ordered_matches(entries: List[str], key: str) -> List[str]:
            exact = sorted(e for e in entries if e.lower() == key.lower())
            fuzzy = sorted(e for e in entries if e not in exact and keys_match(e, key))
            return exact + fuzzy

        # 3/4. Scan strategy folders (exact-case first, then case-insensitive) for a matching universe
        if os.path.isdir(self.archive_dir):
            for s_entry in _ordered_matches(os.listdir(self.archive_dir), strategy_key):
                s_path = os.path.join(self.archive_dir, s_entry)
                if not os.path.isdir(s_path):
                    continue
                for u_entry in _ordered_matches(os.listdir(s_path), universe_key):
                    cand_entry = _join(s_path, u_entry, date_str or "")
                    if _matches(cand_entry):
                        return cand_entry

        return None

    def find_existing_run_dir(
        self,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        date_str: Optional[str] = None,
    ) -> Optional[str]:
        """Find the run dir for a session, resolving same-day instances to the NEWEST.

        (L2.62) Pre-L2.62 archives have no instance subdirs, so this is a no-op there
        (`resolve_latest_instance_dir` returns the flat dir unchanged).  For a split
        session it returns `<date>/<HHMMSS>/`, so `/api/runs/{s}/{u}/{date}`,
        `/api/holdings`, `/api/account-state`, `get_run_csv` and `get_quotes` all read the
        round that actually ran last instead of a stale first round.
        """
        return resolve_latest_instance_dir(
            self.find_existing_run_base_dir(strategy_key, universe_key, date_str)
        )

    def get_run_dir(
        self,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        date_str: Optional[str] = None,
        prefer_existing: bool = True,
    ) -> str:
        """Construct hierarchical archive directory: <archive_dir>/<strategy_key>/<universe_key>/<date_str>.
        If prefer_existing is True and a matching strategy/universe folder already exists on disk,
        reuse that folder to prevent directory fragmentation.

        Keys are sanitized to single safe path components and date_str must be YYYY-MM-DD: both
        arrive from HTTP query strings / bodies, and an unsanitized '../..' key previously let a
        POST /api/holdings write files outside the archive.
        """
        strategy_key = sanitize_key(strategy_key)
        universe_key = sanitize_key(universe_key)
        date_str = validate_date_str(date_str)

        if prefer_existing and strategy_key and universe_key:
            existing_univ_dir = self.find_existing_run_dir(strategy_key, universe_key, date_str=None)
            if existing_univ_dir and os.path.isdir(existing_univ_dir):
                if date_str:
                    return self._assert_inside_archive(os.path.join(existing_univ_dir, date_str))
                return self._assert_inside_archive(existing_univ_dir)

        parts = [self.archive_dir]
        if strategy_key and universe_key:
            parts.append(strategy_key)
            parts.append(universe_key)
        if date_str:
            parts.append(date_str)
        return self._assert_inside_archive(os.path.join(*parts))

    def save_daily_run(
        self,
        date_str: str,
        health_data: Optional[Dict[str, Any]] = None,
        ticket_data: Optional[List[Dict[str, Any]]] = None,
        csv_content: Optional[str] = None,
        summary: Optional[Dict[str, Any]] = None,
        holdings: Optional[Dict[str, Any]] = None,
        account_state: Optional[Dict[str, Any]] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        strategy_name: Optional[str] = None,
        universe_name: Optional[str] = None,
    ) -> str:
        """Atomically saves all artifacts for date_str in archive_dir/<strategy_key>/<universe_key>/<date_str>/."""
        run_dir = self.get_run_dir(strategy_key, universe_key, date_str, prefer_existing=True)
        os.makedirs(run_dir, exist_ok=True)

        if summary is None:
            summary = {}
        if strategy_key:
            summary["strategy_key"] = strategy_key
        if universe_key:
            summary["universe_key"] = universe_key
        if strategy_name:
            summary["strategy_name"] = strategy_name
        if universe_name:
            summary["universe_name"] = universe_name
        summary["date"] = date_str

        if health_data is not None:
            self._save_json(os.path.join(run_dir, "stage1_health_report.json"), health_data)
        if ticket_data is not None:
            # (LV2) Normalize the names on the ROWS, then write back through
            # `replace_ticket_orders` so a caller handing us an LV2 envelope keeps its
            # `execution_session` / `price_reference` instead of having them silently
            # stripped by a bare-list re-serialization.
            ticket_rows = ticket_order_rows(ticket_data)
            for r in ticket_rows:
                if isinstance(r, dict):
                    name_val = str(r.get("name", "")).strip()
                    if not name_val or name_val.lower() in ("custom", "universe", "none", "unknown") or name_val == r.get("symbol"):
                        r["name"] = get_stock_name(r.get("symbol", ""), r.get("symbol", ""))
            self._save_json(
                os.path.join(run_dir, "live_trading_ticket.json"),
                replace_ticket_orders(ticket_data, ticket_rows),
            )
        if csv_content is not None:
            with open(os.path.join(run_dir, "live_trading_ticket.csv"), "w", encoding="utf-8") as f:
                f.write(csv_content)
        if summary:
            self._save_json(os.path.join(run_dir, "summary.json"), summary)
        if holdings is not None:
            # (2026-10-30) Archive ONLY -- the "also update global" copy is deleted; two
            # persisted books let a sold lot resurrect when the global lagged the archive.
            self._save_json(os.path.join(run_dir, "holdings.json"), holdings)
        if account_state is not None:
            # (2026-10-30) Archive ONLY, same reasoning as `holdings` above.
            self._save_json(os.path.join(run_dir, "account_state.json"), account_state)

        return run_dir

    def list_runs(
        self,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        require_both: bool = False,
        latest_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """List archived runs, optionally filtered strictly by strategy and universe.

        (L2.62) A session may now own several instance dirs (`<date>/`, `<date>/090000/`,
        `<date>/130000/`).  EACH is its own entry with an `instance` field (`"090000"`, or
        `""` for the flat/first layout), sorted `date desc, write-time desc` -- the
        instance's own `summary.json` `timestamp` first, `HHMMSS` name as the fallback and
        tiebreak (`_instance_sort_key`), never mtime.  `latest_only=True` collapses that
        back to one entry per `(date, strategy, universe)` (the newest attempt of that
        order -- deliberately NOT "the newest SUCCESS", so a failing latest round stays
        visible as failed), which is what the UI's history dropdown asks for; the default
        still returns every instance, so nothing is hidden from the API.

        D8 (2026-10-29 incident): a flat `<date>/` directory that holds ONLY Stage 1's
        `summary.json` / `account_state.json` is a SEED, not a round -- and it used to be
        listed alongside `<date>/<HHMMSS>/`, so its stale pre-deploy `account_state.json`
        could win the "newest state at-or-before" walk.  It is therefore skipped when the
        dated directory ALSO owns instance subdirs and carries no Stage-2 artifact
        (`has_stage2_artifact`, the discriminator: a real first-of-session round keeps its
        ticket there).  Two layouts must keep working unchanged: the legacy flat-only
        archive (no instance subdirs -> no skip) and the `PENDING_STAGE2_REUSE_SECONDS`
        Stage-1 -> Stage-2 hand-off (also no instance subdirs at that moment -> no skip).
        `LIVETRADING_PREFER_INSTANCE_STATE=0` restores the old listing verbatim.
        """
        if require_both and (not strategy_key or not universe_key):
            return []

        if not os.path.exists(self.archive_dir):
            return []

        prefer_instance = prefer_instance_state_enabled()
        runs = []
        custom_universes = self.list_custom_universes()
        # Walk archive_dir to discover run directories (both 3-level and legacy 1-level)
        for root, dirs, files in os.walk(self.archive_dir):
            if (
                "stage1_health_report.json" in files
                or "live_trading_ticket.json" in files
                or "netted_trading_ticket.json" in files
                or "summary.json" in files
                or "live_trading_ticket.csv" in files
                or "netted_trading_ticket.csv" in files
            ):
                # (D8) Stage-1-only flat seed shadowing its own session's real instance.
                stage1_only_seed = bool(
                    prefer_instance
                    and not is_instance_dir_name(os.path.basename(root))
                    and not has_stage2_artifact(root)
                    and instance_subdirs(root)
                )
                if stage1_only_seed:
                    continue
                health_path = os.path.join(root, "stage1_health_report.json")
                ticket_path = os.path.join(root, "live_trading_ticket.json")
                if not os.path.exists(ticket_path):
                    ticket_path = os.path.join(root, "netted_trading_ticket.json")
                csv_path = os.path.join(root, "live_trading_ticket.csv")
                if not os.path.exists(csv_path):
                    csv_path = os.path.join(root, "netted_trading_ticket.csv")
                summary_path = os.path.join(root, "summary.json")

                health_rep = self._load_json(health_path, default={})
                ticket_rep = self._load_json(ticket_path, default=[])
                summary_rep = self._load_json(summary_path, default={})

                if not ticket_rep and os.path.exists(csv_path):
                    ticket_rep = parse_ticket_csv(csv_path)

                base_name = os.path.basename(root)
                # Determine date from summary or directory basename
                date_val = summary_rep.get("date")
                if not date_val:
                    if base_name.startswith("multi_netted_"):
                        date_val = os.path.basename(os.path.dirname(root))
                    elif is_instance_dir_name(base_name):
                        # (L2.62) `<date>/<HHMMSS>/` -- the date is the PARENT, never the
                        # stamp (otherwise a summary-less instance would be listed as a run
                        # dated "091500" and sort before every real session).
                        date_val = os.path.basename(os.path.dirname(root))
                    else:
                        date_val = base_name

                # Determine strategy and universe keys
                r_strat_key = summary_rep.get("strategy_key") or summary_rep.get("matrix_id")
                if not r_strat_key and base_name.startswith("multi_netted_"):
                    r_strat_key = base_name.replace("multi_netted_", "")

                r_univ_key = summary_rep.get("universe_key")
                if not r_univ_key and base_name.startswith("multi_netted_"):
                    r_univ_key = "multi_matrix"

                r_strat_name = summary_rep.get("strategy_name") or summary_rep.get("name")
                r_univ_name = summary_rep.get("universe_name")

                # If missing from summary, deduce from relative path or strategy_file
                rel_parts = os.path.relpath(root, self.archive_dir).split(os.sep)
                if len(rel_parts) >= 3:
                    if not r_strat_key:
                        r_strat_key = rel_parts[0]
                    if not r_univ_key:
                        # P2: a summary-less round is keyed by its DIRECTORY name.
                        # Report that name in the selection spelling its siblings use,
                        # so one physical directory cannot echo two different keys
                        # depending on whether `summary.json` exists.
                        r_univ_key = selection_spelling_for_universe_dir(rel_parts[1])
                elif not base_name.startswith("multi_netted_"):
                    # Legacy flat runs
                    strat_file = summary_rep.get("strategy_file") or ""
                    univ_file = summary_rep.get("universe_file") or ""
                    sk, uk, sn, un = self.resolve_keys(strat_file, univ_file)
                    if not r_strat_key:
                        r_strat_key = sk
                    if not r_univ_key:
                        r_univ_key = uk
                    if not r_strat_name:
                        r_strat_name = sn
                    if not r_univ_name:
                        r_univ_name = un

                if not r_univ_name and r_univ_key:
                    for c in custom_universes:
                        if keys_match(c.get("name", ""), r_univ_key):
                            r_univ_name = f"★ {c.get('name')} (Custom)"
                            break
                    if not r_univ_name:
                        r_univ_name = (r_univ_key or "Universe").replace("_", " ")

                if not r_strat_name:
                    r_strat_name = (r_strat_key or "Strategy").replace("_", " ").title()

                # Apply filters using keys_match
                if require_both:
                    if not r_strat_key or not r_univ_key:
                        continue
                    if strategy_key and not keys_match(strategy_key, r_strat_key):
                        continue
                    if universe_key and not keys_match(universe_key, r_univ_key):
                        continue
                else:
                    if strategy_key and (not r_strat_key or not keys_match(strategy_key, r_strat_key)):
                        continue
                    if universe_key and (not r_univ_key or not keys_match(universe_key, r_univ_key)):
                        continue

                directive = health_rep.get("directive") or health_rep.get("gate_code", "UNKNOWN")
                tier = health_rep.get("circuit_breaker_tier") or health_rep.get("portfolio_health", {}).get("tier", "NORMAL")
                trade_count = len([x for x in ticket_rep if isinstance(x, dict) and x.get("action") in ("BUY", "SELL")])

                # (L2.62) `HHMMSS` instance dir name, "" for the flat/first-of-day layout.
                # Read from the DIRECTORY name (not the summary) so a run whose summary was
                # partially written still sorts correctly.
                instance_val = base_name if is_instance_dir_name(base_name) else ""

                runs.append({
                    "date": date_val,
                    "instance": instance_val,
                    "path": root,
                    "strategy_key": r_strat_key or "",
                    "strategy_name": r_strat_name,
                    "universe_key": r_univ_key or "",
                    "universe_name": r_univ_name,
                    "has_health": os.path.exists(health_path),
                    "has_ticket": os.path.exists(ticket_path) or os.path.exists(csv_path),
                    "directive": directive,
                    "tier": tier,
                    "trade_count": trade_count,
                    "timestamp": summary_rep.get("timestamp", ""),
                    "strategy": summary_rep.get("strategy_file", ""),
                    "universe": summary_rep.get("universe_file", ""),
                })

        # (2026-11-04) Order by the run's OWN declared write time, not by its `HHMMSS`
        # name: the name has no DATE component, so a later-day re-execution against the
        # same `as_of` date can be lexicographically SMALLER (`205541/` written
        # 2026-11-04 vs the superseded `210229/` written 2026-11-03) -- name-first
        # ordering displayed the empty aborted round and hid the real deploy.
        # Same helper as `resolve_latest_instance_dir` so the two "latest" answers cannot
        # drift: `(date, timestamp, instance, basename)` descending; `latest_only` keeps
        # the FIRST entry of that order.
        runs.sort(
            key=lambda x: (x.get("date", ""),) + _instance_sort_key(x.get("path", "")),
            reverse=True,
        )
        if latest_only:
            seen = set()
            deduped: List[Dict[str, Any]] = []
            for run in runs:
                key = (run.get("date", ""), run.get("strategy_key", ""), run.get("universe_key", ""))
                if key in seen:
                    continue
                seen.add(key)
                deduped.append(run)
            runs = deduped
        return runs

    def get_latest_run(
        self,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve latest run bundle for a specific strategy and universe."""
        runs = self.list_runs(strategy_key=strategy_key, universe_key=universe_key, require_both=True)
        if not runs:
            return None
        top_run = runs[0]
        return self.get_run(
            top_run["date"],
            strategy_key=top_run.get("strategy_key") or strategy_key,
            universe_key=top_run.get("universe_key") or universe_key,
        )

    def get_previous_run(
        self,
        date_str: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve the latest archived run strictly before date_str (or latest available if date_str is None)."""
        both_provided = bool(strategy_key and universe_key)
        runs = self.list_runs(strategy_key=strategy_key, universe_key=universe_key, require_both=both_provided)
        if not runs:
            return None

        if date_str:
            earlier_runs = [r for r in runs if r.get("date", "") < date_str]
            if not earlier_runs:
                return None
            chosen = earlier_runs[0]
        else:
            chosen = runs[0]

        return self.get_run(
            chosen["date"],
            strategy_key=chosen.get("strategy_key") or strategy_key,
            universe_key=chosen.get("universe_key") or universe_key,
        )

    def get_run(
        self,
        date_str: str,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve complete archived artifacts for a date, optionally matching strategy & universe."""
        run_dir = self.find_existing_run_dir(strategy_key, universe_key, date_str)
        if not run_dir and strategy_key and date_str:
            cand_netted = self.get_multi_netting_run_dir(strategy_key, date_str)
            if is_run_dir(cand_netted):
                run_dir = cand_netted
        if not run_dir:
            # Search list_runs
            matching = [
                r for r in self.list_runs(strategy_key=strategy_key, universe_key=universe_key)
                if r["date"] == date_str
            ]
            if matching:
                run_dir = matching[0]["path"]
            else:
                # (P3) `<archive>/<date>` is the LEGACY FLAT layout: addressable only
                # WITHOUT a scope (the unkeyed route, legacy browsing).  It used to be
                # the unconditional last resort, so a scoped MISS -- any date that only
                # exists as a flat round -- was handed that round and echoed it under the
                # caller's keys, i.e. another strategy's ticket, mislabelled.  A scoped
                # request whose keys DO match a legacy round never needed this branch:
                # the `list_runs` search just above applies the same recorded/derived-key
                # rule (`keys_match`), so refusing a scoped fallback here loses no
                # legitimate read and a scoped miss is a miss (the route's own 404).
                if not strategy_key and not universe_key:
                    legacy = os.path.join(self.archive_dir, date_str)
                    if is_run_dir(legacy):
                        run_dir = legacy

        if not run_dir or not is_run_dir(run_dir):
            return None

        summary_data = self._load_json(os.path.join(run_dir, "summary.json"), default={})
        csv_path = os.path.join(run_dir, "live_trading_ticket.csv")
        json_path = os.path.join(run_dir, "live_trading_ticket.json")
        if not os.path.exists(json_path) and not os.path.exists(csv_path):
            netted_json = os.path.join(run_dir, "netted_trading_ticket.json")
            netted_csv = os.path.join(run_dir, "netted_trading_ticket.csv")
            if os.path.exists(netted_json):
                json_path = netted_json
            if os.path.exists(netted_csv):
                csv_path = netted_csv

        ticket = None
        if os.path.exists(csv_path) and os.path.exists(json_path):
            if os.path.getmtime(csv_path) > os.path.getmtime(json_path):
                ticket = parse_ticket_csv(csv_path)
            else:
                ticket = self._load_json(json_path)
        elif os.path.exists(json_path):
            ticket = self._load_json(json_path)
        elif os.path.exists(csv_path):
            ticket = parse_ticket_csv(csv_path)

        # (LV2) `live_trading_ticket.json` is now a versioned ENVELOPE
        # (`{"ticket_schema": ..., "execution_session": ..., "orders": [...]}`) while every
        # archived run still holds a bare list. Normalize through `ticket_order_rows` at this
        # API boundary so the bundle keeps publishing the `trading_ticket` LIST the front end
        # consumes, and surface the timing separately instead of letting it masquerade as an
        # order row (or letting the whole ticket read as absent).
        ticket_rows = ticket_order_rows(ticket)
        ticket_timing: Optional[Dict[str, Any]] = None
        if isinstance(ticket, dict):
            ticket_timing = {
                k: ticket.get(k)
                for k in (
                    "ticket_schema",
                    "execution_session",
                    "price_reference",
                    "as_of",
                    "execution_date",
                    "run_mode",
                    "window_gate",
                    "provenance",
                    "overnight_gap_hint",
                )
            }

        if ticket_rows:
            for r in ticket_rows:
                if isinstance(r, dict):
                    name_val = str(r.get("name", "")).strip()
                    if is_placeholder_stock_name(name_val, r.get("symbol")):
                        r["name"] = get_stock_name(r.get("symbol", ""), r.get("symbol", ""))

        strat_k = summary_data.get("strategy_key") or summary_data.get("matrix_id") or strategy_key or ""
        univ_k = summary_data.get("universe_key") or universe_key or ""
        strat_n = summary_data.get("strategy_name", "")
        univ_n = summary_data.get("universe_name", "")

        # (25.9.11) DISPLAY book, NOT the raw `holdings.json` any more.  The old code read
        # `holdings.json` directly here, so a historical date painted the round's PRE-trade
        # INPUT: `2026-10-29` showed the ghost `600584.SH: 100` / `600362.SH: 100` lots that
        # were sold and filled on 2026-10-26, even though the same dir already carried the
        # corrected 5-symbol `post_holdings.json` (deliberately preserved evidence -- see
        # `_display_book_for_run_dir`).  `holdings_source` tells the consumer which kind of
        # book this is; the raw submitted book stays reachable as `pre_trade_holdings`.
        holdings_data, holdings_source = self._display_book_for_run_dir(run_dir)
        if holdings_data is None and strat_k and univ_k:
            # (L2.62) The session's own earlier instances come BEFORE yesterday's book: a
            # rerun's baseline is what this session started with, not what the previous
            # session ended with.
            # (25.9.11c) The walk uses the SAME `_display_book_for_run_dir` rule as
            # `get_holdings`/`_earlier_runs`: reading only `holdings.json` /
            # `current_holdings.json` here made `/api/runs/...` paint the ghost PRE-trade
            # book while `/api/holdings` painted the plan for the identical dir.  Value
            # only -- `holdings_source` keeps describing the PRIMARY dir's rule.
            for instance_dir in reversed(
                list_instances_for_date(self.find_existing_run_base_dir(strat_k, univ_k, date_str))
            ):
                snap, _instance_source = self._display_book_for_run_dir(instance_dir)
                if snap is not None:
                    holdings_data = snap
                    break
        if holdings_data is None and strat_k and univ_k:
            holdings_data = self._carry_forward_holdings(date_str, strat_k, univ_k)
        if holdings_data is None:
            holdings_data = self.get_holdings(date_str, strat_k, univ_k)

        post_holdings_data = self.extract_post_run_holdings(run_dir)

        account_state = self._load_json(os.path.join(run_dir, "account_state.json"))
        if not account_state and strat_k and univ_k:
            # (L2.62) Same rule as holdings: fall back to this session's earlier instances
            # before yesterday's state (the flat layout used to hold it in one file).
            for instance_dir in reversed(
                list_instances_for_date(self.find_existing_run_base_dir(strat_k, univ_k, date_str))
            ):
                carried_state = self._load_json(os.path.join(instance_dir, "account_state.json"))
                if carried_state:
                    account_state = carried_state
                    break
        if not account_state and strat_k and univ_k:
            account_state = self._carry_forward_account_state(date_str, strat_k, univ_k)

        # If summary didn't have nice names, resolve from custom universes / strategies
        if not univ_n and univ_k:
            for c in self.list_custom_universes():
                if keys_match(c.get("name", ""), univ_k):
                    univ_n = f"★ {c.get('name')} (Custom)"
                    break
            if not univ_n:
                univ_n = univ_k.replace("_", " ").title()

        if not strat_n and strat_k:
            strat_n = strat_k.replace("_", " ").title()

        prices_map: Dict[str, float] = {}
        if ticket_rows:
            for r in ticket_rows:
                if isinstance(r, dict) and r.get("symbol") and r.get("price") is not None:
                    try:
                        p_val = float(r["price"])
                        if p_val > 0:
                            prices_map[str(r["symbol"]).upper()] = p_val
                    except (ValueError, TypeError):
                        pass

        friction_savings = self._load_json(os.path.join(run_dir, "friction_savings_report.json"))
        sub_ledgers = self._load_json(os.path.join(run_dir, "sub_ledgers.json"))
        void_info = _read_voided_ticket_info(run_dir)

        bundle: Dict[str, Any] = {
            "date": date_str,
            "path": run_dir,
            # (L2.62) Which same-day instance this bundle came from: "HHMMSS", or None for
            # the flat/first-of-day layout and for pre-L2.62 archives. The API surfaces it
            # so "which rerun is this?" is answerable without inspecting `path`.
            "instance": os.path.basename(run_dir) if is_instance_dir_name(os.path.basename(run_dir)) else None,
            "strategy_key": strat_k,
            "strategy_name": strat_n,
            "universe_key": univ_k,
            "universe_name": univ_n,
            "health_report": self._load_json(os.path.join(run_dir, "stage1_health_report.json")),
            # (LV2) ROWS, always a list -- the envelope's timing lives in the key below.
            "trading_ticket": ticket_rows,
            "voided_ticket": void_info["raw"] if void_info["has_void"] else None,
            "friction_savings": friction_savings,
            "sub_ledgers": sub_ledgers,
            "summary": summary_data,
            "holdings": holdings_data or {},
            # (25.9.11) Which kind of book `holdings` is, one of EXACTLY four labels:
            # "operator_manual_correction" (2026-10-30: a human asserted this session's book
            # via `operator_holdings.json` -- the only record of a partial fill),
            # "post_trade_book" (a completed Stage-2 round's plan), "pre_trade_fallback"
            # (Stage-2 artifact but no resolvable plan, so the raw pre-trade snapshot is
            # shown, LABELLED), or "snapshot" (a dir that never ran Stage 2).  Display-only;
            # see `_display_book_for_run_dir`.  When the dir carries no book at all the label
            # describes that dir's rule ("snapshot") while the legacy chain below fills
            # `holdings` from earlier instances/days.

            "holdings_source": holdings_source,
            "post_holdings": post_holdings_data or {},
            "prices": prices_map,
            "account_state": account_state,
            "has_csv": os.path.exists(os.path.join(run_dir, "live_trading_ticket.csv")) or os.path.exists(os.path.join(run_dir, "netted_trading_ticket.csv")),
        }

        # (25.9.11) Keep the raw submitted PRE-trade book reachable so the defect evidence
        # stays VISIBLE rather than hidden behind the corrected display: for
        # `2026-10-29/215823` this is the ghost 6-symbol book (`600584.SH: 100`,
        # `600362.SH: 100`) while `holdings` is the corrected 5-symbol plan.  Published only
        # when it actually differs from the displayed book -- otherwise it is noise.
        raw_snapshot = self._load_snapshot_holdings(run_dir)
        if raw_snapshot is not None and raw_snapshot != bundle["holdings"]:
            bundle["pre_trade_holdings"] = raw_snapshot

        # (LV2) Which session these order rows execute in / which price the `price` column
        # references. Published only when the run's ticket actually carries it: a pre-LV2 or
        # CSV-only archive must read as "not recorded" rather than as a guessed default.
        if ticket_timing is not None:
            bundle["trading_ticket_timing"] = ticket_timing

        return bundle

    def get_run_csv(
        self,
        date_str: str,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
    ) -> Optional[str]:
        run_dir = self.find_existing_run_dir(strategy_key, universe_key, date_str)
        if not run_dir and strategy_key and date_str:
            cand_netted = self.get_multi_netting_run_dir(strategy_key, date_str)
            if is_run_dir(cand_netted):
                run_dir = cand_netted
        if not run_dir:
            matching = [
                r for r in self.list_runs(strategy_key=strategy_key, universe_key=universe_key)
                if r["date"] == date_str
            ]
            if matching:
                run_dir = matching[0]["path"]
            else:
                # (P3) Same rule as `get_run`: the CSV route is scoped by the same keys,
                # leaked the identical foreign round, and its matching case is likewise
                # served by the `list_runs` search above.
                if not strategy_key and not universe_key:
                    legacy = os.path.join(self.archive_dir, date_str)
                    if is_run_dir(legacy):
                        run_dir = legacy

        if not run_dir or not is_run_dir(run_dir):
            return None

        for cand_name in ("live_trading_ticket.csv", "netted_trading_ticket.csv"):
            cand_p = os.path.join(run_dir, cand_name)
            if os.path.exists(cand_p):
                with open(cand_p, "r", encoding="utf-8") as f:
                    return f.read()
        return None

    # ==========================================================================
    # Multi-Strategy Order Netting & Portfolio Matrix Management
    # ==========================================================================
    def get_multi_strategy_presets(self) -> List[Dict[str, Any]]:
        """Default recommended multi-strategy collaborative matrix presets."""
        return [
            {
                "matrix_id": "tri_core_blend",
                "name": "三核协同旗舰组合 (Tri-Core Blend Matrix)",
                "description": "危机盾40% + 风控盾35% + 四象危机盾25% 协同撮合净额化",
                "universe_file": "docs/universe/china/pruned_core_satellite_blend_16.txt",
                "portfolio_value": 100000.0,
                "strategies": [
                    {"strategy_key": "chan_crisis_shield_blend", "capital_weight": 0.40, "name": "Chan Single Crisis Shield Blend"},
                    {"strategy_key": "chan_risk_managed_blend", "capital_weight": 0.35, "name": "Chan Risk-Managed Blend"},
                    {"strategy_key": "chan_four_state_shield_blend", "capital_weight": 0.25, "name": "Chan Four-State Shield Blend"},
                ],
            },
            {
                "matrix_id": "dual_core_shield",
                "name": "双核攻守对冲组合 (Dual-Core Crisis-Defense Matrix)",
                "description": "危机盾50% + 风控盾50% 经典双核平衡净额化",
                "universe_file": "docs/universe/china/pruned_core_satellite_blend_16.txt",
                "portfolio_value": 100000.0,
                "strategies": [
                    {"strategy_key": "chan_crisis_shield_blend", "capital_weight": 0.50, "name": "Chan Single Crisis Shield Blend"},
                    {"strategy_key": "chan_risk_managed_blend", "capital_weight": 0.50, "name": "Chan Risk-Managed Blend"},
                ],
            },
            {
                "matrix_id": "four_state_duo",
                "name": "缠论四象主升组合 (Four-State Alpha Duo)",
                "description": "四象危机盾50% + 四象风控盾50% 拒绝盘整纯趋势配置",
                "universe_file": "docs/universe/china/pruned_core_satellite_blend_16.txt",
                "portfolio_value": 100000.0,
                "strategies": [
                    {"strategy_key": "chan_four_state_shield_blend", "capital_weight": 0.50, "name": "Chan Four-State Shield Blend"},
                    {"strategy_key": "chan_four_state_blend", "capital_weight": 0.50, "name": "Chan Four-State Risk-Managed Blend"},
                ],
            },
        ]

    def get_multi_strategy_configs(self) -> List[Dict[str, Any]]:
        """Load configured multi-strategy matrix presets."""
        cfg_file = os.path.join(self.data_dir, "multi_strategy_configs.json")
        saved = self._load_json(cfg_file, default=None)
        if saved and isinstance(saved, list) and len(saved) > 0:
            return saved
        # Return default presets and save
        presets = self.get_multi_strategy_presets()
        self._save_json(cfg_file, presets)
        return presets

    def save_multi_strategy_config(self, config: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Save or update a multi-strategy matrix preset."""
        configs = self.get_multi_strategy_configs()
        m_id = config.get("matrix_id")
        if not m_id:
            m_id = sanitize_key(config.get("name", "custom_matrix")) or "custom_matrix"
            config["matrix_id"] = m_id

        found = False
        for i, c in enumerate(configs):
            if c.get("matrix_id") == m_id:
                configs[i] = config
                found = True
                break
        if not found:
            configs.append(config)

        cfg_file = os.path.join(self.data_dir, "multi_strategy_configs.json")
        self._save_json(cfg_file, configs)
        return configs

    def get_multi_netting_run_dir(self, matrix_id: str, date_str: str) -> str:
        """Resolve archive directory path for a multi-strategy netting run.

        (L2.5) The date component is an ARCHIVE KEY, so it has exactly one source:
        the caller's explicit `as_of` when one was given, else the market clock
        (`market_clock_date`) -- never the host's `date.today()`.  An *omitted*
        date falls back to the clock; a *malformed* one is rejected by
        `validate_date_str` (this string is a path component, so silently
        substituting any other day would both hide the caller's bug and let an
        unsanitized key reach the filesystem).
        """
        clean_m = sanitize_key(matrix_id) or "matrix"
        clean_d = validate_date_str(date_str) or self.market_clock_date()
        return os.path.join(self.archive_dir, clean_d, f"multi_netted_{clean_m}")

    def get_multi_netting_run(self, date_str: str, matrix_id: str) -> Optional[Dict[str, Any]]:
        """Load netted run artifacts for specified matrix and date."""
        run_dir = self.get_multi_netting_run_dir(matrix_id, date_str)
        if not os.path.exists(run_dir):
            # No dated archive run for this matrix: fall back to the directory the
            # netting CLI writes when it is invoked without `--output-dir` (a
            # CLI-produced ticket is never copied into the archive). Resolved by
            # `scripts/live_paths.py` -- the same owner as the writer, so this can
            # never point at a code tree the CLI has stopped writing to (as
            # `docs/ruleset/multi_strategy_netted` now is).
            fallback_dir = MULTI_NETTING_FALLBACK_DIR
            if os.path.exists(fallback_dir) and os.path.exists(os.path.join(fallback_dir, "netted_trading_ticket.json")):
                run_dir = fallback_dir
            else:
                return None

        ticket_json = self._load_json(os.path.join(run_dir, "netted_trading_ticket.json"), default=[])
        savings_json = self._load_json(os.path.join(run_dir, "friction_savings_report.json"), default={})
        ledgers_json = self._load_json(os.path.join(run_dir, "sub_ledgers.json"), default={})
        summary_json = self._load_json(os.path.join(run_dir, "summary.json"), default={})

        void_info = _read_voided_ticket_info(run_dir, ("netted_trading_ticket",))
        return {
            "date": date_str,
            "matrix_id": matrix_id,
            "path": run_dir,
            "trading_ticket": ticket_json,
            "voided_ticket": void_info["raw"] if void_info["has_void"] else None,
            "friction_savings": savings_json,
            "sub_ledgers": ledgers_json,
            "summary": summary_json,
            "has_csv": os.path.exists(os.path.join(run_dir, "netted_trading_ticket.csv")),
        }


# --------------------------------------------------------------------------- #
# (NV10) Standalone, DRY-RUN-BY-DEFAULT backfill of `post_holdings.meta.json`
# --------------------------------------------------------------------------- #
# WHAT THIS IS FOR (and what it refuses to be):
#   Ten archived rounds predate the D5 sidecar, so `check_live_run_integrity.py` reports
#   them as `POST_HOLDINGS_MISSING` even though their `post_holdings.json` is present and
#   correct.  The sidecar can be reconstructed LOSSLESSLY from the SAME round's ticket when
#   `post_holdings_from_ticket(ticket)` reproduces the on-disk book exactly.  Everything else
#   is reported, never guessed:
#     * a missing book is NOT derived from the ticket (that would invent facts);
#     * a book that differs from its own ticket is AMBIGUOUS, so it is refused, not "fixed";
#     * a voided ticket is refused (the decision was withdrawn);
#     * an existing sidecar is NEVER overwritten -- `O_EXCL`, no `--force`;
#     * `--dry-run` is the DEFAULT; `--apply` is required to write anything.
#   This CLI has never been run against the live archive (`NV10` only implements + tests it).
def backfill_post_holdings_meta_runs(
    runs_root: str,
    *,
    apply: bool = False,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Plan (and optionally apply) the sidecar backfill for every `<date>/<HHMMSS>` instance."""
    results: List[Dict[str, Any]] = []
    root = os.path.abspath(runs_root)
    if not os.path.isdir(root):
        raise FileNotFoundError(f"runs root is not a directory: {runs_root}")
    for day_name in sorted(os.listdir(root)):
        if not _DATE_RE.match(day_name):
            continue
        if from_date and day_name < from_date:
            continue
        if to_date and day_name > to_date:
            continue
        day_dir = os.path.join(root, day_name)
        if not os.path.isdir(day_dir):
            continue
        for inst_name in sorted(os.listdir(day_dir)):
            if not re.match(r"^\d{6}$", inst_name):
                continue
            run_dir = os.path.join(day_dir, inst_name)
            if not os.path.isdir(run_dir):
                continue
            plan = plan_post_holdings_meta_backfill(run_dir, as_of=day_name)
            outcome = apply_post_holdings_meta_backfill(plan, dry_run=not apply)
            results.append(
                {
                    "date": day_name,
                    "instance": inst_name,
                    "run_dir": run_dir,
                    "plan_action": plan["action"],
                    "plan_reason": plan["reason"],
                    "as_of": plan.get("as_of"),
                    "ticket_source": plan.get("ticket_source"),
                    "n_symbols": (plan.get("meta_payload") or {}).get("n_symbols"),
                    "book": plan.get("book"),
                    "applied": outcome["applied"],
                    "would_write": outcome["would_write"],
                    "error": outcome.get("error"),
                }
            )
    counts: Dict[str, int] = {}
    for item in results:
        counts[item["plan_action"]] = counts.get(item["plan_action"], 0) + 1
    return {
        "runs_root": root,
        "mode": "apply" if apply else "dry_run",
        "results": results,
        "counts_by_action": counts,
        "written": sum(1 for item in results if item["applied"]),
        "would_write": sum(1 for item in results if item["would_write"] and not item["applied"]),
        "refused": [item for item in results if item["plan_action"] == "refuse"],
    }


def render_backfill_report(payload: Dict[str, Any]) -> str:
    """Aligned one-line-per-instance report; refusals carry the reason a human must act on."""
    lines: List[str] = [
        f"runs root : {payload['runs_root']}",
        f"mode      : {payload['mode']}"
        + (" (nothing is written: pass --apply to create sidecars)" if payload["mode"] == "dry_run" else ""),
        "",
    ]
    if not payload["results"]:
        lines.append("no <YYYY-MM-DD>/<HHMMSS> instance directories found")
    for item in payload["results"]:
        verdict = {
            "write_sidecar": "would write" if payload["mode"] == "dry_run" else "WROTE",
            "skip": "skip (already attested)",
            "refuse": "REFUSED",
        }.get(item["plan_action"], item["plan_action"])
        detail = item["plan_reason"]
        if item["plan_action"] == "write_sidecar":
            detail = f"{detail} as_of={item['as_of']} n_symbols={item['n_symbols']}"
        elif item["plan_action"] == "refuse":
            detail = f"{detail}" + (f" ({item['error']})" if item.get("error") else "")
        lines.append(
            f"  {item['date']}/{item['instance']}  {verdict:<22} {detail}"
        )
    lines.append("")
    counts = ", ".join(f"{k}={v}" for k, v in sorted(payload["counts_by_action"].items())) or "none"
    lines.append(
        f"summary: {len(payload['results'])} instance(s) -- {counts}; "
        f"written={payload['written']} would_write={payload['would_write']} "
        f"refused={len(payload['refused'])}"
    )
    return "\n".join(lines)


def _backfill_main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Backfill the D5 `post_holdings.meta.json` sidecar of LEGACY run rounds from "
            "their own ticket. Dry run by default; never overwrites an existing sidecar, "
            "never creates a missing `post_holdings.json`, and refuses ambiguous rounds."
        )
    )
    parser.add_argument("--runs-root", required=True, help="<runs-root> containing <YYYY-MM-DD>/<HHMMSS>/")
    parser.add_argument("--apply", action="store_true", help="write the sidecars (default: dry run)")
    parser.add_argument("--from", dest="from_date", default=None, help="first date (YYYY-MM-DD)")
    parser.add_argument("--to", dest="to_date", default=None, help="last date (YYYY-MM-DD)")
    parser.add_argument("--json-out", default=None, help="also write the JSON payload here")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any round is refused")
    args = parser.parse_args(argv)

    try:
        payload = backfill_post_holdings_meta_runs(
            args.runs_root,
            apply=args.apply,
            from_date=args.from_date,
            to_date=args.to_date,
        )
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(render_backfill_report(payload))
    if args.json_out:
        try:
            with open(args.json_out, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
                fh.write("\n")
        except OSError as exc:
            print(f"error: cannot write --json-out {args.json_out}: {exc}", file=sys.stderr)
            return 2
    if args.strict and payload["refused"]:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through `_backfill_main`
    raise SystemExit(_backfill_main())
