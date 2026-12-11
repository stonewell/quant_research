#!/usr/bin/env python3
"""Universal Operational Daily Live Execution Runner for Quantitative Trading Strategies.

Supports all strategies in the quantitative workspace:
  - 55+ research strategies (Chan blend models, Chan structural timing, Turtle, Bollinger, WorldQuant, etc.)
  - static allocation templates (equal_weight, hierarchical_risk_parity, momentum, sleeve_allocator, etc.)
  - Composite aspect hybrids and mined pattern models
  - Custom strategy configuration JSON files

Loads the strategy specification, fetches point-in-time market data up to `--as-of-date`,
evaluates strategy logic and portfolio weights, checks account state / circuit breakers,
applies turnover inertia filtering and liquidity constraints, and outputs a complete,
actionable 4-phase trading ticket:
  Phase 1: SELLS FIRST (releases purchasing power)
  Phase 2: BUYS SECOND (lot-rounded entries with minimum lot alerts)
  Phase 3: POSITIONS HELD (inertia-filtered holds)
  Phase 4: CASH PROXY & LIQUIDITY MANAGEMENT (idle cash sweep into BIL / 511880 / GC001)

Usage:
    # 1. Run live check with default strategy (chan_four_state_blend) and synthetic data:
    uv run python scripts/run_live_strategy.py --data-provider synthetic

    # 2. Run with any research strategy by name / key:
    uv run python scripts/run_live_strategy.py --strategy turtle_breakout --data-provider synthetic
    uv run python scripts/run_live_strategy.py --strategy chan_dual_hybrid_blend --data-provider synthetic

    # 3. Run with a static allocation template:
    uv run python scripts/run_live_strategy.py --strategy equal_weight --data-provider synthetic
    uv run python scripts/run_live_strategy.py --strategy hierarchical_risk_parity --data-provider synthetic

    # 4. Run with a specific strategy JSON file:
    uv run python scripts/run_live_strategy.py \
        --strategy-file pipeline/research_strategy/results/strategy_dumps/chan_four_state_blend_strategy.json \
        --data-provider marketdb --as-of-date 2025-08-22

    # 5. Rebalance against actual live brokerage holdings with 100,000 RMB equity:
    uv run python scripts/run_live_strategy.py \
        --strategy chan_four_state_blend \
        --current-holdings '{"300394.SZ": 0.15, "000938.SZ": 0.10, "BIL": 0.75}' \
        --portfolio-value 100000
"""

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd


def _find_repo_root() -> str:
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(10):
        if os.path.isfile(os.path.join(d, "AGENTS.md")):
            return d
        d = os.path.dirname(d)
    raise RuntimeError("Cannot locate repo root (AGENTS.md not found)")


_REPO_ROOT = _find_repo_root()
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
for _group in ("pipeline", "ml"):
    _group_dir = os.path.join(_REPO_ROOT, _group)
    if _group_dir not in sys.path:
        sys.path.insert(0, _group_dir)


def _resolve_path(p: Optional[str]) -> Optional[str]:
    """Resolve path relative to repo root if it does not exist relative to CWD."""
    if not p:
        return p
    if os.path.isabs(p) or os.path.exists(p):
        return os.path.abspath(p)
    candidate = os.path.join(_REPO_ROOT, p)
    if os.path.exists(candidate):
        return os.path.abspath(candidate)
    return p


from common.advisory_report import (
    ADVISORY_PHASE_P3,
    _json_number,
    build_advisory_block,
    r1_decision_to_dict,
)
from common.data import get_data_provider
from common.effective_params import (
    EFFECTIVE_PARAMS_FILENAME,
    EFFECTIVE_PARAMS_TMP_FILENAME,
    MIN_GUARD_LATENCY_BARS,
    SOURCE_CONFIG,
    SOURCE_DEFAULT,
    SOURCE_DUMP,
    SOURCE_OVERRIDE,
    STATUS_CAPTURED,
    STATUS_CAPTURE_FAILED,
    STATUS_NOT_CAPTURED,
    VALID_CAPTURE_STATUSES,
    build_effective_params,
    normalize_guard_latency_bars,
    param_entry,
    resolve_cli_latency_override,
)
from common.allocation_backtester import CASH_PROXY_SYMBOLS, _get_hk_board_lot
from common.cli_utils import (
    add_data_provider_cli_args,
    add_market_clock_cli_args,
    add_vaa_canary_cli_args,
    build_data_kwargs,
    load_live_universe,
    load_universe_with_banner,
    persist_run_metadata,
    resolve_live_clock_context,
    shared_data_dir,
)
from common.market_profile import MARKET_VAA_PROFILES, template_needs_vaa_canary
from common.financial_api import check_missing_trading_days, get_trading_days_calendar
from common.intraday_drawdown_derisk import evaluate_intraday_drawdown
from common.r1_derisk_report import apply_r1_intraday_derisk
from common.live_execution_timing import (
    MissedExecutionOpenError,
    annotate_executability,
    build_ticket_payload,
    executability_log_line,
    merge_timing_into_summary,
    resolve_execution_timing,
    ticket_order_rows,
    write_execution_timing,
)
from common.market_clock import (
    MARKET_CHINA,
    MixedMarketUniverseError,
    UnknownSymbolMarketError,
    as_of_trading_date,
    infer_market_from_symbol,
    infer_market_from_symbols,
)
from common.overnight_derisk import (
    DECISION_SPEC_VERSION as OVERNIGHT_DERISK_SPEC_VERSION,
    DEFAULT_DOWNSCALE_RATIO as OVERNIGHT_DERISK_DEFAULT_RATIO,
    OvernightDeriskConfig,
    OvernightDeriskStatus,
    apply_overnight_downscale,
    compute_gap_series,
    evaluate_overnight_derisk,
)
from common.position_lifecycle import (
    AssetLifecycleState,
    BlockingReason,
    ExitType,
    LifecycleDecision,
    PositionLifecycleConfig,
    PositionState,
    blocking_reason_label,
    coerce_blocking_reason,
    cold_start_lifecycle_state,
    derive_lifecycle_context_from_frame,
    is_liquidation_event,
    lifecycle_context_at,
    resolve_inertia_echo_target,
    resolve_position_policy_config,
    step_position_lifecycle,
)
# CD1 (`docs/development_plan.md` §2.43): the ONE `veto_reason` a `caller_book` blend
# stop publishes. The two final lifecycle write points below key on it exactly like gate
# 6 does, so the literal lives in the kernel module only.
from common.position_policy import CALLER_BOOK_STOP_VETO_REASON
from common.strategy_spec import _STATIC_TEMPLATES, get_template, load_strategy_file
from common.universe import (
    FALLBACK_STOCK_NAMES,
    get_stock_name,
    is_placeholder_stock_name,
    resolve_universe_from_args,
)
from pipeline.live_signal.lsig.signal import as_of_universe, latest_rebalance_rows

# Default *output directory* owner -- shared with Stage 1
# (`scripts/check_live_portfolio_health.py`), which writes the very
# `stage1_health_report.json` / `account_state.json` this script reads back out of
# its own `--output-dir`. Moving the default in one file and not the other would
# silently split "tickets written here, health check reads there", so neither file
# may re-spell the path. See `scripts/live_paths.py` for the layout and its evidence.
from scripts.live_paths import DEFAULT_STRATEGY_KEY, default_live_output_dir
from scripts.live_preflight import (
    LiveDumpPreflightError,
    PRIOR_STATE_LOG_PREFIX,
    VOIDED_TICKET_MARKERS,
    apply_prior_state_selection,
    assert_account_state_version_parity,
    assert_dump_version_parity,
    assert_state_version_not_clobbered,
    collect_recent_voided_buy_symbols,
    derive_session_root,
    select_prior_state,
    verify_live_strategy_dump_preflight,
)

#: (D3, 2026-11-13) Machine-readable markers for the `prior_state` resolutions that selected
#: NOTHING. They are written into `account_state.json` as
#: `prior_state_source` / `prior_state_source_reason` (the resolution that DID succeed keeps
#: writing its provenance DICT into `prior_state_source`, unchanged). They exist because a
#: bare absent/`null` field conflated two different facts:
#:
#:   * ``not_applicable`` -- the resolver never looked. `derive_session_root` refused the
#:     output dir (a FLAT directory such as the CLI default
#:     `scripts/results/live/<strategy_key>`, which is not the
#:     `<root>/<strategy>/<universe>/<date>` archive shape), so "which snapshot should this
#:     resume from?" does not apply to this run at all. ``reason=flat_run_dir``.
#:   * ``unresolved`` -- the resolver ran and RAISED (unreadable archive / bad version axis).
#:     The carried state is kept and the failure is now visible in-band instead of only in a
#:     `[WARN]` line on the console. ``reason=resolver_error``.
#:
#: A third state -- the resolver looked and found no admissible candidate -- deliberately gets
#: NO marker: it is the pre-existing shape and `select_prior_state`'s log line already names
#: the reason (`no_candidate_directories_under_session_root` / `no_admissible_candidate`).
PRIOR_STATE_SOURCE_NOT_APPLICABLE = "not_applicable"
PRIOR_STATE_SOURCE_UNRESOLVED = "unresolved"
PRIOR_STATE_NOT_APPLICABLE_FLAT_RUN_DIR = "flat_run_dir"
PRIOR_STATE_UNRESOLVED_RESOLVER_ERROR = "resolver_error"


def _stamp_prior_state_applicability(
    account_state: Dict[str, Any], marker: str, reason: str
) -> Optional[str]:
    """Record WHY no `prior_state` snapshot was selected; returns the log fragment.

    NON-DESTRUCTIVE on purpose, and that is the whole contract: when the carried state already
    holds a `prior_state_source` DICT, a round that could not resolve must not overwrite it --
    the dict says which snapshot the carried `prior_state` actually came from, and losing that
    would re-create the D2 blind spot (a two-session-old book with no provenance at all). The
    reason is still recorded (`prior_state_source_reason`), so the absence of a fresh selection
    is never silent. A `None`/absent/string `prior_state_source` (i.e. no provenance to lose)
    is replaced by the marker.
    """
    if not isinstance(account_state, dict):
        return None
    existing = account_state.get("prior_state_source")
    replaced = not isinstance(existing, dict)
    if replaced:
        account_state["prior_state_source"] = marker
    account_state["prior_state_source_reason"] = reason
    return (
        f"prior_state_source={marker} reason={reason}"
        if replaced
        else f"prior_state_source_reason={reason} (carried prior_state_source kept)"
    )


class LiveGateDegradedError(RuntimeError):
    """(LV11 item 6) Stage 1's gate NAV was unavailable, so NO ticket may be produced.

    The circuit breaker is what authorises risk on this account, and it needs a marked-to-market
    NAV. When Stage 1 could not measure one it records `tier_status="UNKNOWN"` /
    `nav_gate_status="DEGRADED_NAV_UNAVAILABLE"` (and, since LV11, persists
    `circuit_breaker_tier="UNKNOWN"` rather than the placeholder's "NORMAL"). Until now Stage 2
    read ONLY `circuit_breaker_tier` and would have carried on ordering: "report UNKNOWN /
    archive NORMAL / orders issued" could all be true at once.

    Missing is NOT "not triggered" (same rule as the 10-day NAV recovery leg and §2.19 D11
    item 4), so this refuses instead of assuming the breaker passed. The operator's remedy is
    to restore/stage `nav_breakdown.json` and re-run Stage 1 -- never to widen the gate.
    """


#: (LV11) The ONE documented way to proceed on a degraded gate: an explicit operator
#: acknowledgement, never a default and never inferred.
#:
#: WHY IT HAS TO EXIST. Stage 1 takes no holdings/cash input, so on the very first round of a
#: brand-new account there is nothing in the archive to mark (`resolve_seed_holdings` ->
#: `("none")`) and the gate legitimately cannot be evaluated. Without an escape that state
#: would be a bootstrap deadlock: no gate -> refuse to order -> the archive never gains the
#: snapshot the next gate would need. The web layer sets this variable ONLY for the run whose
#: operator checked "人工覆盖净值" (`nav_override=True`, i.e. "I assert the NAV by hand")
#: -- the same assertion that already authorises an unmarkable book in `_resolve_nav`.
#:
#: It does NOT make the degradation invisible: the archive still carries
#: `circuit_breaker_tier="UNKNOWN"` / `tier_status="UNKNOWN"`, and this run additionally
#: records `gate_degraded_acknowledged=True` in `summary.json`, so "orders were issued on an
#: unevaluated breaker, knowingly" is machine-readable rather than silent.
ALLOW_DEGRADED_GATE_ENV = "LIVETRADING_ALLOW_DEGRADED_GATE"


def degraded_gate_acknowledged() -> bool:
    """True only when the operator explicitly acknowledged an unevaluated breaker."""
    return str(os.environ.get(ALLOW_DEGRADED_GATE_ENV, "")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


#: NAV provenance spelling Stage 1 stamps when the operator asserted the NAV BY HAND
#: (`check_live_portfolio_health.py`: `nav_source == "override"`). It is the only in-band
#: evidence that THIS run's degradation was accepted by a human, as opposed to inherited.
NAV_SOURCE_OVERRIDE = "override"


def degraded_gate_ack_env_inherited(gate_info: Optional[Dict[str, Any]]) -> bool:
    """True when the degraded-gate permission plausibly came from the PROCESS env, not a human.

    (gate re-review, item 4) `web/livetrading/execution_service.py::_get_subprocess_env`
    builds every child env as `dict(os.environ)`, so a `LIVETRADING_ALLOW_DEGRADED_GATE` preset
    in the web service process is inherited by EVERY Stage-1/Stage-2 run it launches. The
    permission is only legitimate when it accompanies THIS run's explicit "人工覆盖净值"
    acknowledgement, which Stage 1 records as `nav_source="override"`. So: degraded gate +
    env flag set + no `override` provenance on this run = the acknowledgement is inherited
    ambient state, and it is reported as such -- loudly on the console and machine-readably
    as `summary.json::gate_degraded_ack_env_inherited=true`.

    A healthy gate is not flagged: the flag is inert when nothing degraded, so warning about
    a "degraded release" there would be a false statement (and would train operators to
    ignore the line).
    """
    if not isinstance(gate_info, dict) or not gate_info.get("degraded"):
        return False
    if not degraded_gate_acknowledged():
        return False
    nav_source = str(gate_info.get("nav_source") or "").strip().lower()
    return nav_source != NAV_SOURCE_OVERRIDE


#: (2026-11-12 defect A) `stage1_health_report.json` publishes the gate verdict INSIDE
#: `portfolio_health` (`tier_status`, `nav_gate_status`, `nav_breaker_evaluated`,
#: `nav_source`, ...), but `README`-era vintages only mirrored a subset at the top level and
#: that top level could carry the placeholder `circuit_breaker_tier="NORMAL"`. The pre-fix
#: reader looked ONLY at the top level, so `tier_status`/`nav_gate_status` were always
#: `None` and the fail-closed branch leaned entirely on `account_state.json` -- which is
#: itself carried over from the previous round (`web/livetrading/execution_service.py`),
#: i.e. exactly the archive that can be stale-but-green.
HEALTH_GATE_UNKNOWN_STATUS = "UNKNOWN"
HEALTH_GATE_DEGRADED_NAV_STATUS = "DEGRADED_NAV_UNAVAILABLE"
#: "More defensive" ordering used when the two archives disagree about the tier. A
#: lower-severity tier may never override a higher-severity one; `"UNKNOWN"` outranks
#: everything because an unevaluated breaker is not a passing breaker.
HEALTH_GATE_TIER_SEVERITY: Dict[str, int] = {
    "UNKNOWN": 100,
    "TIER_3_HALT": 40,
    "TIER_2_DEFENSIVE": 30,
    "TIER_1_DAMPING": 20,
    "CAUTION_RECOVERING": 10,
    "NORMAL": 0,
}


#: (gate re-review, item 3) Severity ladder for `gate_code`, used by the same "keep the WORSE
#: answer" rule as the tier ladder above. A gate code may only ever ESCALATE: a STALE
#: `CAUTION_RECOVERING` carried in `account_state.json` may not soften a `TIER_3_HALT` /
#: `HALT` verdict published by THIS round's report -- that is what made Stage 2 skip the 100%
#: cash sweep and take the fast-recovery (30%) branch on a halted account.
HEALTH_GATE_CODE_SEVERITY: Dict[str, int] = {
    "GO": 0,
    "NORMAL": 0,
    "CAUTION_RECOVERING": 10,
    "CAUTION": 15,
}


def _gate_code_severity(code: Optional[str]) -> int:
    """Severity rank of a gate code; `-1` when absent, and never `GO` for an unknown code.

    An unrecognised code ranks ABOVE `CAUTION` (it cannot license the recovery branch) but
    BELOW `TIER_3_HALT`; codes that spell a tier (or "HALT") borrow the tier ladder, so
    `gate_code="TIER_3_HALT"` outranks `circuit_breaker_tier="CAUTION_RECOVERING"`.
    """
    text = (code or "").strip().upper()
    if not text:
        return -1
    if text in HEALTH_GATE_CODE_SEVERITY:
        return HEALTH_GATE_CODE_SEVERITY[text]
    if text in HEALTH_GATE_TIER_SEVERITY:
        return HEALTH_GATE_TIER_SEVERITY[text]
    if "TIER_3" in text or "HALT" in text:
        return HEALTH_GATE_TIER_SEVERITY["TIER_3_HALT"]
    if "UNKNOWN" in text or "UNVERIFIED" in text:
        return HEALTH_GATE_TIER_SEVERITY["UNKNOWN"]
    if "RECOVER" in text or "CAUTION" in text:
        return HEALTH_GATE_CODE_SEVERITY["CAUTION_RECOVERING"]
    return HEALTH_GATE_CODE_SEVERITY["CAUTION"]


def _gate_bool(value: Any) -> Optional[bool]:
    """Force a JSON-ish flag to a tri-state bool: `True/False` when recognisable, else `None`.

    (gate re-review, item 2) The archived flag is JSON, but archives are also hand-edited and
    re-serialised by other tools, so `"false"` / `"0"` / `0` occur in the wild. The old
    `flag is False` test only matched the Python `False` singleton, so a `"false"` string
    silently read as "no opinion" and the breaker passed. Only the spellings listed here are
    recognised -- nothing is guessed (an unparsable value stays `None`, i.e. no opinion).
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1"):
            return True
        if text in ("false", "0"):
            return False
    return None


def _gate_float(value: Any) -> Optional[float]:
    """`value` as a float, or `None` when absent/unparsable (never a silent `0.0`)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _gate_int(value: Any, default: int = 0) -> int:
    """`value` as an int, or `default` when absent/unparsable."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _gate_text(value: Any) -> Optional[str]:
    """`value` as a stripped string, or `None` when absent/blank (never `"None"`)."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _gate_first_present(*values: Any) -> Any:
    """First value that is not `None`. Unlike `a or b` this keeps a legitimate `0.0`."""
    for value in values:
        if value is not None:
            return value
    return None


def _gate_keyed_provenance(gate: Dict[str, Any], key: str, *fallbacks: Any) -> Any:
    """THIS round's gate value when the key exists (even as `None`), else the fallbacks.

    A degraded report explicitly stores `nav_mtm: null`; falling back to a carried-over
    numeric NAV in that case would print a marked-to-market value the gate refused to use.
    """
    if key in gate:
        return gate.get(key)
    return _gate_first_present(*fallbacks)


def resolve_stage1_health_gate(
    account_state: Optional[Dict[str, Any]],
    health_report: Optional[Dict[str, Any]],
    *,
    run_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve the Stage-1 gate verdict from BOTH archives, keeping the WORSE answer.

    WHY BOTH: `stage1_health_report.json` is this round's measurement;
    `account_state.json` is what the previous round persisted. Either can be the stale one,
    and a green value in the stale one must not launder a degraded value in the other (the
    2026-11-12 incident: the report said `tier_status=UNKNOWN` nested while the carried
    account state said `EVALUATED`, and Stage 2 ordered anyway).

    Resolution rules (deliberately additive -- nothing previously refused becomes allowed):
      * `tier_status`     -- `UNKNOWN` if EITHER source has it; else `EVALUATED` if either does;
      * `nav_gate_status` -- `DEGRADED_NAV_UNAVAILABLE` if either has it;
      * `circuit_breaker_tier` -- max SEVERITY across `account_state`, the nested
        `portfolio_health` block and the report's top-level mirror. A top-level placeholder
        `"NORMAL"` therefore cannot outvote a nested `TIER_2_DEFENSIVE`, and when the gate is
        known to be unevaluated the resolved tier is forced to `"UNKNOWN"` instead of the
        placeholder "NORMAL";
      * `nav_breaker_evaluated` -- `False` wins over `True`, with JSON-ish spellings
        (`"false"` / `"0"` / `0`) coerced first; a string-independent guard for the same
        condition (a rewritten/renamed status string cannot hide it);
      * `gate_code` -- max SEVERITY across BOTH archives, so a stale `CAUTION_RECOVERING`
        in `account_state.json` can never soften a `TIER_3_HALT` / `HALT` gate in THIS
        round's report;
      * `linear_equity_scale` -- the MINIMUM of the two archives (the more conservative
        damping), not "account_state first";
      * `freeze_remaining_bars` -- the MAXIMUM of the two archives (a freeze may not be
        aged out by a stale carry-over);
      * `is_recovering` -- `CAUTION_RECOVERING` ONLY while no source reports anything more
        severe: a resolved tier/tier-naming gate code above CAUTION, or a positive freeze,
        always wins (that is what routes the account to the 100% cash sweep instead of the
        fast-recovery scale).

    (gate re-review, item 1) MISSING != EVALUATED, the remaining legs: a degradation is a
    positive finding, so "no gate block at all" must not read as green. When THIS round's
    report was loaded (`health_report` non-empty) but carries NEITHER `portfolio_health` NOR
    any top-level gate key, or when `account_state` is nothing but a placeholder
    `circuit_breaker_tier` with no `tier_status` / `nav_breaker_evaluated` anywhere, the gate
    is `UNKNOWN` and is refused. `run_mode="replay"` is the one exemption: a historical
    replay has no live gate to evaluate, and offline fixtures built before the gate block
    existed must keep working (`main()` passes the resolved run mode).

    Pure dict-in/dict-out (no I/O) so the fail-closed decision is unit-testable offline.
    """
    acct = account_state if isinstance(account_state, dict) else {}
    report = health_report if isinstance(health_report, dict) else {}
    # The nested block is where Stage 1 actually writes the verdict; older/flat reports put
    # it at the top level. Read both -- the top level is a fallback, never the only source.
    _health_gate = report.get("portfolio_health")
    if not isinstance(_health_gate, dict):
        _health_gate = report
    sources = (acct, _health_gate, report)
    # A historical replay is exempt from the "no gate block" rule below (see docstring).
    _is_replay = str(run_mode or "").strip().lower() == "replay"

    tier_statuses = [_gate_text(s.get("tier_status")) for s in sources]
    nav_gate_statuses = [_gate_text(s.get("nav_gate_status")) for s in sources]

    def _worse_status(values: List[Optional[str]], degraded: str) -> Optional[str]:
        present = [v for v in values if v]
        if any(v.upper() == degraded for v in present):
            return degraded
        return present[0] if present else None

    tier_status = _worse_status(tier_statuses, HEALTH_GATE_UNKNOWN_STATUS)
    nav_gate_status = _worse_status(nav_gate_statuses, HEALTH_GATE_DEGRADED_NAV_STATUS)

    # (item 1) "This round's report was loaded but says nothing about the gate" is NOT a pass.
    # `_GATE_BLOCK_KEYS` deliberately includes `circuit_breaker_tier`: a report that only
    # mirrors a tier still HAS a gate block (legacy flat vintages, pinned elsewhere).
    _GATE_BLOCK_KEYS = (
        "tier_status",
        "nav_gate_status",
        "nav_breaker_evaluated",
        "circuit_breaker_tier",
        "gate_code",
    )
    report_has_gate_block = (
        isinstance(report.get("portfolio_health"), dict) and bool(report.get("portfolio_health"))
    ) or any(key in report for key in _GATE_BLOCK_KEYS)
    # An EXPLICIT evaluation marker in either archive means the gate really was evaluated;
    # a bare `circuit_breaker_tier="NORMAL"` is a placeholder, not an evaluation.
    _evaluation_markers = ("tier_status", "nav_breaker_evaluated", "nav_gate_status")
    acct_evaluated = any(key in acct for key in _evaluation_markers)
    report_evaluated = any(key in report for key in _evaluation_markers) or any(
        key in _health_gate for key in _evaluation_markers
    )
    unevaluated_source: Optional[str] = None
    if report and not report_has_gate_block:
        unevaluated_source = (
            "report_has_no_gate_block(no portfolio_health / top-level status keys)"
        )
    elif (
        acct
        and "circuit_breaker_tier" in acct
        and not acct_evaluated
        and not report_evaluated
    ):
        unevaluated_source = (
            "account_state_placeholder_only(circuit_breaker_tier without "
            "tier_status/nav_breaker_evaluated)"
        )
    if unevaluated_source and not _is_replay:
        tier_status = HEALTH_GATE_UNKNOWN_STATUS

    breaker_flags = [_gate_bool(s.get("nav_breaker_evaluated")) for s in sources]
    if any(flag is False for flag in breaker_flags):
        nav_breaker_evaluated: Optional[bool] = False
    elif any(flag is True for flag in breaker_flags):
        nav_breaker_evaluated = True
    else:
        nav_breaker_evaluated = None

    gate_codes = [
        _gate_text(acct.get("gate_code")),
        _gate_text(_health_gate.get("gate_code")),
        _gate_text(report.get("gate_code")),
    ]
    _known_codes = [c for c in gate_codes if c]
    gate_code: Optional[str] = None
    if _known_codes:
        # max() keeps the FIRST of equal-severity candidates, so an unchanged pair keeps the
        # historical "account_state first" answer while a worse code always wins.
        gate_code = max(_known_codes, key=_gate_code_severity)
    _gate_code_sev = _gate_code_severity(gate_code)

    tier_candidates = [
        _gate_text(acct.get("circuit_breaker_tier")),
        _gate_text(_health_gate.get("circuit_breaker_tier")),
        _gate_text(_health_gate.get("tier")),
        _gate_text(report.get("circuit_breaker_tier")),
    ]
    # A gate code that NAMES a tier (`TIER_3_HALT`, `HALT`, ...) is also a tier verdict, so it
    # joins the severity comparison instead of being read from account_state alone.
    tier_candidates.extend(
        c
        for c in _known_codes
        if c.upper() in HEALTH_GATE_TIER_SEVERITY
        or "TIER_" in c.upper()
        or "HALT" in c.upper()
    )
    _known_tiers = [c for c in tier_candidates if c]
    if (
        tier_status == HEALTH_GATE_UNKNOWN_STATUS
        or nav_breaker_evaluated is False
        or any(c.upper() == HEALTH_GATE_UNKNOWN_STATUS for c in _known_tiers)
    ):
        # An unevaluated breaker is not a passing breaker -- never let the placeholder
        # "NORMAL" (or a carried-over green tier) speak for it.
        circuit_tier: Optional[str] = HEALTH_GATE_UNKNOWN_STATUS
    elif _known_tiers:
        circuit_tier = max(
            _known_tiers,
            key=lambda c: HEALTH_GATE_TIER_SEVERITY.get(c.upper(), 15),
        )
    else:
        circuit_tier = None

    _tier_sev = HEALTH_GATE_TIER_SEVERITY.get((circuit_tier or "").upper(), -1)
    _recovering_sev = HEALTH_GATE_TIER_SEVERITY["CAUTION_RECOVERING"]
    # (item 3) `freeze_remaining_bars`: the MAXIMUM of the two archives -- a stale 0 in the
    # carried state may not age out a freeze this round's report still reports.
    freeze_remaining_bars = max(
        _gate_int(acct.get("freeze_remaining_bars")),
        _gate_int(report.get("freeze_remaining_bars")),
        _gate_int(_health_gate.get("freeze_remaining_bars")),
    )
    # (item 3) Recovery ONLY while nothing more severe is on the table anywhere: a worse
    # resolved tier, a worse gate code, or an active freeze all veto it, so the Tier-3 halt
    # (100% cash sweep) keeps priority over `CAUTION_RECOVERING` (30% scale).
    is_recovering = bool(
        (gate_code == "CAUTION_RECOVERING" or circuit_tier == "CAUTION_RECOVERING")
        and _gate_code_sev <= _recovering_sev
        and _tier_sev <= _recovering_sev
        and freeze_remaining_bars <= 0
    )
    # (item 3) `linear_equity_scale`: the MINIMUM of the two archives -- the more conservative
    # damping wins, instead of letting a stale 1.0 in account_state override a 0.5 this round.
    _scale_candidates = [
        _gate_float(acct.get("linear_equity_scale")),
        _gate_float(report.get("linear_equity_scale")),
        _gate_float(_health_gate.get("linear_equity_scale")),
    ]
    _present_scales = [v for v in _scale_candidates if v is not None]
    linear_equity_scale: Optional[float] = min(_present_scales) if _present_scales else None

    degraded_reasons: List[str] = []
    if unevaluated_source and not _is_replay:
        degraded_reasons.append(unevaluated_source)
    if tier_status == HEALTH_GATE_UNKNOWN_STATUS:
        degraded_reasons.append("tier_status=UNKNOWN")
    if nav_gate_status == HEALTH_GATE_DEGRADED_NAV_STATUS:
        degraded_reasons.append("nav_gate_status=DEGRADED_NAV_UNAVAILABLE")
    if nav_breaker_evaluated is False:
        degraded_reasons.append("nav_breaker_evaluated=false")
    if circuit_tier == HEALTH_GATE_UNKNOWN_STATUS:
        degraded_reasons.append("circuit_breaker_tier=UNKNOWN")

    return {
        "degraded": bool(degraded_reasons),
        "degraded_reasons": degraded_reasons,
        "tier_status": tier_status,
        "nav_gate_status": nav_gate_status,
        "circuit_breaker_tier": circuit_tier,
        "nav_breaker_evaluated": nav_breaker_evaluated,
        # (item 3) Worse-answer resolution for the three values `main()` used to read from
        # account_state first. A stale carry-over must never soften this round's verdict.
        "gate_code": gate_code,
        "is_recovering": is_recovering,
        "freeze_remaining_bars": freeze_remaining_bars,
        "linear_equity_scale": linear_equity_scale,
        "run_mode": "replay" if _is_replay else "live",
        "unevaluated_source": unevaluated_source,
        # Provenance is read from THIS round's gate block first (it names the degradation),
        # then the carried-over account_state (which may hold a persisted timebase verdict),
        # then the report's flat mirror.
        "nav_source": _gate_keyed_provenance(
            _health_gate, "nav_source", acct.get("nav_source"), report.get("nav_source")
        ),
        "nav_mtm": _gate_keyed_provenance(
            _health_gate, "nav_mtm", acct.get("nav_mtm"), report.get("nav_mtm")
        ),
        "nav_timebase_status": _gate_keyed_provenance(
            _health_gate,
            "nav_timebase_status",
            acct.get("nav_timebase_status"),
            report.get("nav_timebase_status"),
        ),
        "gate": _health_gate,
    }


def format_stage1_gate_degraded_detail(info: Dict[str, Any]) -> str:
    """One-line, copy-pasteable provenance for a refused/acknowledged degraded gate."""
    return (
        f"tier_status={info.get('tier_status')!r} "
        f"nav_gate_status={info.get('nav_gate_status')!r} "
        f"circuit_breaker_tier={info.get('circuit_breaker_tier')!r} "
        f"nav_breaker_evaluated={info.get('nav_breaker_evaluated')!r} "
        # (gate re-review, item 3) The resolved gate code, so "was this the stale carried
        # CAUTION_RECOVERING or this round's HALT?" is answerable from the refusal text.
        f"gate_code={info.get('gate_code')!r} "
        f"nav_source={info.get('nav_source')!r} "
        f"nav_mtm={info.get('nav_mtm')!r} "
        # (LV1-TIMEBASE) Which KIND of degradation this is: the snapshot existed, but its
        # equity and cash legs spanned two instants.
        f"nav_timebase_status={info.get('nav_timebase_status')!r} "
        f"reasons={info.get('degraded_reasons')}"
    )


def resolve_nav_form_original(
    health_report: Optional[Dict[str, Any]] = None,
    account_state: Optional[Dict[str, Any]] = None,
    *,
    fallback: Optional[float] = None,
) -> Optional[float]:
    """(D8, 2026-11-30) The operator FORM NAV this booking came from, preserved verbatim.

    `LV12` made BOTH stages run on the marked-to-market NAV (`nav_breakdown.json::
    nav_effective`, threaded to Stage 2 as `--portfolio-value`), so the number this run
    sizes against is the MTM one. The operator's `"人工覆盖净值"` form input is still
    archived by Stage 1 (`nav_form` on the gate block / the carried state) and must stay
    readable, because the whole point of the LV1 cross-check (`nav_deviation_pct`) is the
    DIFFERENCE between the two. Before this, the Stage-2 `summary.json` named neither.

    Provenance only: no weight, share, price or `trade_value` is computed from it.
    Reads THIS round's gate block first, then the report's flat mirror, then the carried
    state, then `fallback` (the CLI value, which on a Stage-1-launched run is the MTM one
    -- a truthful "no separate form value was recorded" answer).
    """
    candidates: List[Any] = []
    if isinstance(health_report, dict):
        gate = health_report.get("portfolio_health")
        if isinstance(gate, dict):
            candidates.append(gate.get("nav_form"))
        candidates.append(health_report.get("nav_form"))
    if isinstance(account_state, dict):
        candidates.append(account_state.get("nav_form"))
    candidates.append(fallback)
    for value in candidates:
        try:
            numeric = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if np.isfinite(numeric) and numeric > 0.0:
            return numeric
    return None


def assert_stage1_gate_usable(
    account_state: Optional[Dict[str, Any]],
    health_report: Optional[Dict[str, Any]],
    *,
    acknowledged: Optional[bool] = None,
    run_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Refuse BEFORE any order math when Stage 1's gate NAV was not usable.

    Returns the resolved gate info (including `circuit_breaker_tier`, which `main()` still
    needs for the Tier-2/Tier-3 paths). Raises `LiveGateDegradedError` unless the operator
    explicitly acknowledged the degradation (`LIVETRADING_ALLOW_DEGRADED_GATE=1`); the
    acknowledgement is logged loudly and is NOT silent.

    `run_mode="replay"` exempts only the "no gate block at all" leg of
    `resolve_stage1_health_gate` (a historical replay has no live gate to evaluate); every
    explicit UNKNOWN / unevaluated-breaker verdict stays refused in both modes.
    """
    info = resolve_stage1_health_gate(account_state, health_report, run_mode=run_mode)
    if not info["degraded"]:
        return info
    _degraded_detail = format_stage1_gate_degraded_detail(info)
    if acknowledged is None:
        acknowledged = degraded_gate_acknowledged()
    if not acknowledged:
        raise LiveGateDegradedError(
            "\n" + "!" * 110
            + "\n[REFUSED / 拒绝出票] Stage 1 门禁净值不可用：本次回撤/熔断判定为 UNKNOWN，"
            "\n**不是**「未触发」。缺失 ≠ 未触发 —— 在未取得盯市净值前不得生成任何工单。"
            f"\n  {_degraded_detail}"
            "\n处置: 恢复/预置 nav_breakdown.json 后重跑 Stage 1（web 启动器会在拉起 Stage 1 前"
            "预置估值快照），切勿放宽门禁或用表单值替代盯市净值。"
            "\n唯一例外: 操作员已人工裁定净值（表单勾选「人工覆盖净值」）时，"
            f"{ALLOW_DEGRADED_GATE_ENV}=1 会记录该次知情承担并继续。"
            + "\n" + "!" * 110
        )
    # Acknowledged: proceed, but NEVER quietly -- the archive records the acknowledgement
    # (`gate_degraded_acknowledged` in `summary.json`) on top of Stage 1's own
    # `circuit_breaker_tier="UNKNOWN"`, so an auditor can see the breaker was unevaluated.
    print("\n" + "!" * 110)
    print(
        "[WARN] (LV11) 操作员已显式确认在**门禁净值不可用**的前提下继续出票 "
        f"({ALLOW_DEGRADED_GATE_ENV}=1)。熔断档位仍为 UNKNOWN —— 这不是「已评估且未触发」。"
    )
    print(f"       {_degraded_detail}")
    print("!" * 110 + "\n")
    return info


# (2026-10-22 incident, Fix 2) Freshness policy -- bar-date-vs-expected-session
# comparison and the strict/allow-stale decision -- has exactly ONE owner:
# `common/freshness.py`. Do NOT re-implement `df.index[-1].date() != as_of_date`
# anywhere in this file; two drifting freshness checks is the same class of bug
# the incident was. The re-export below keeps `scripts.run_live_strategy.StalePriceError`
# working for callers/tests that already reference it here.
from common.freshness import (
    StalePriceError,
    assert_fresh_universe,
    is_stale_bar,
    last_bar_session,
    latest_close,
)


# (2026-11-16) `CHINA_EQUITY_SECTORS` is imported BESIDE `_get_symbol_sector` on purpose:
# `_get_symbol_sector` silently falls back to a code-prefix bucket (`sec_60` / `sec_00`) for
# any name the table does not list, and the audit label `detail_reason.sector_throttle
# ["sector_source"]` must be derived from the SAME table the classifier used -- re-spelling
# the mapping here would let the two drift apart. A missing import degrades the label to
# `"unknown"` (see `resolve_sector_source`); it must never crash a ticket.
try:
    from pipeline.research.blend.blend_base import (
        CHINA_EQUITY_SECTORS,
        _get_symbol_sector,
    )
except ImportError:
    try:
        from research.blend.blend_base import CHINA_EQUITY_SECTORS, _get_symbol_sector
    except ImportError:
        CHINA_EQUITY_SECTORS = None  # type: ignore[assignment]

        def _get_symbol_sector(sym: str) -> str:
            raw = sym.split(".")[0]
            return f"sec_{raw[:2]}" if len(raw) >= 2 else "sec_other"


DEFAULT_STRATEGY_FILE = os.path.join(
    _REPO_ROOT,
    "pipeline",
    "research_strategy",
    "results",
    "strategy_dumps",
    "chan_four_state_blend_strategy.json",
)
DEFAULT_UNIVERSE_FILE = os.path.join(_REPO_ROOT, "docs", "universe", "china", "core_satellite_22_stocks.txt")
# Default output dir: `<repo_root>/scripts/results/live/<strategy_key>`.
# Owned by `scripts/live_paths.py` and shared with Stage 1 -- NOT `docs/ruleset/`
# any more (that tree is hand-authored manuals; a live run must not write tickets
# into it, and nothing may create it by default). The effective default is bound to
# the *resolved* strategy key in `parse_args`; this constant only documents the
# unparameterised case, so it must be derived, never re-spelled.
DEFAULT_OUTPUT_DIR = default_live_output_dir(DEFAULT_STRATEGY_KEY)

_FALLBACK_STOCK_NAMES: Dict[str, str] = dict(FALLBACK_STOCK_NAMES)

_INVALID_STOCK_NAME_WORDS = {
    "custom", "universe", "generated", "portfolio", "strategy", "benchmark",
    "index", "note", "notes", "warning", "attention", "header", "date",
    "time", "stocks", "stock", "tickers", "ticker", "asset", "assets",
    "selection", "selected", "source", "core", "satellite", "total", "temp",
    "run", "runs", "phase", "config", "none", "unknown", "null", "undefined",
    "china", "us", "hk", "hongkong", "america", "global", "etf", "etfs",
    "架构定位", "定量来源", "沪深", "优质", "股票池", "精选", "核心底仓", "卫星增强",
}


def _clean_stock_name_candidate(cand: str) -> Optional[str]:
    """Validate and clean a candidate stock name string, returning None if invalid."""
    if not cand:
        return None
    cand = cand.strip().strip(":,;：，；")
    if not cand or len(cand) > 12:
        return None
    cand_lower = cand.lower()
    if cand_lower in _INVALID_STOCK_NAME_WORDS:
        return None
    for bad_w in ("generated", "universe", "copyright", "license", "table", "strategy", "portfolio", "custom"):
        if bad_w in cand_lower:
            return None
    return cand


def pad_east_asian(s: str, width: int) -> str:
    """Pad string considering East Asian wide characters (each counting as 2 display columns)."""
    display_w = sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)
    padding = max(0, width - display_w)
    return s + " " * padding


def load_symbol_names(universe_file: Optional[str] = None) -> Dict[str, str]:
    """Extract symbol -> stock name mapping from universe file comments and fallback dict."""
    names = dict(_FALLBACK_STOCK_NAMES)
    if universe_file and os.path.exists(universe_file):
        try:
            last_comment = None
            with open(universe_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        last_comment = None
                        continue
                    if line.startswith("#"):
                        after_hash = line.lstrip("#").strip()
                        if not after_hash or after_hash[0] in "=*-~#/+_[]{}:!>@$%^&":
                            last_comment = None
                            continue
                        if "(" in after_hash or "（" in after_hash:
                            raw_cand = after_hash.split("(")[0].split("（")[0].strip()
                        else:
                            words = after_hash.split()
                            raw_cand = words[0] if words else None
                        if raw_cand:
                            cleaned = _clean_stock_name_candidate(raw_cand)
                            last_comment = cleaned
                        else:
                            last_comment = None
                    else:
                        inline_name = None
                        if "#" in line:
                            parts = line.split("#", 1)
                            sym = parts[0].replace(",", " ").split()[0].upper() if parts[0].strip() else ""
                            raw_inline = parts[1].strip().split("(")[0].split("（")[0].strip()
                            inline_name = _clean_stock_name_candidate(raw_inline)
                        else:
                            sym = line.replace(",", " ").split()[0].upper()

                        cand_name = inline_name or last_comment
                        if cand_name and sym:
                            existing = _FALLBACK_STOCK_NAMES.get(sym)
                            if not existing or any(ord(c) > 127 for c in cand_name):
                                names[sym] = cand_name
                        last_comment = None
        except Exception:
            pass
    # Final sanity pass: ensure no symbol gets placeholder or invalid names
    for s, n in list(names.items()):
        if is_placeholder_stock_name(n, s):
            names[s] = _FALLBACK_STOCK_NAMES.get(s, s)
    return names


def resolve_lot_size(sym: str, override_lot: Optional[int] = None) -> int:
    """Resolve trading lot size by symbol context (100 for A-shares, 1 for US, board lot for HK)."""
    if override_lot is not None:
        return override_lot
    clean = sym.strip()
    if clean.endswith(".HK") or (clean.isdigit() and len(clean) in (4, 5)):
        return _get_hk_board_lot(clean, default_lot=100)
    elif clean.endswith(".SH") or clean.endswith(".SZ"):
        return 100
    else:
        return 1


def resolve_blend_param(
    params: Dict[str, Any],
    name: str,
    default: Any = None,
    param_type: Optional[type] = None,
) -> Any:
    """Resolve configuration parameter across blend strategy prefix variants:
    cfsb_*, crb_*, ccsb_*, cfssb_*, cdhb_*, blend_*, or direct un-prefixed name.
    """
    for prefix in _BLEND_PARAM_PREFIXES:
        k = f"{prefix}_{name}"
        if k in params:
            val = params[k]
            return param_type(val) if param_type is not None and val is not None else val
    if name in params:
        val = params[name]
        return param_type(val) if param_type is not None and val is not None else val
    return default


#: Blend prefix spellings, in resolution order. One tuple so the resolver and the
#: AT8 provenance layer can never disagree about which key won.
_BLEND_PARAM_PREFIXES: Tuple[str, ...] = ("cfsb", "crb", "ccsb", "cfssb", "cdhb", "blend")

#: Literal marker for "this run has no strategy-dump artifact".
MISSING_DUMP_SHA256 = "MISSING"


def effective_params_dump_sha256(
    config_source: Optional[str],
    repo_root: Optional[str] = None,
) -> str:
    """sha256 of the strategy-dump artifact this run resolved, else ``"MISSING"``.

    `config_source` is `resolve_strategy_definition`'s `resolved_desc`: a repo-relative
    path for a strategy/dump file, or ``strategies_config.json:<key>`` /
    ``static_template:<name>`` for the two non-dump origins.

    Only a REAL file gets a hash. A static template, a `strategies_config.json:` entry
    (that file is not the run's SSOT dump) and a nonexistent path all report the
    literal ``"MISSING"`` -- never a fabricated 64-hex value that would look like
    provenance. Read-only: the file is opened ``rb`` and never written.
    """
    if not config_source:
        return MISSING_DUMP_SHA256
    desc = str(config_source)
    if desc.startswith("strategies_config.json:") or desc.startswith("static_template:"):
        return MISSING_DUMP_SHA256
    path = desc if os.path.isabs(desc) else os.path.join(repo_root or _REPO_ROOT, desc)
    if not os.path.isfile(path):
        return MISSING_DUMP_SHA256
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return MISSING_DUMP_SHA256


def _effective_param_source(
    declared_params: Dict[str, Any],
    keys: Iterable[str],
    *,
    cli_override: bool = False,
    config_origin: str = SOURCE_DUMP,
) -> Tuple[Any, str]:
    """Return ``(declared, source)`` for the first key present in `declared_params`.

    Precedence mirrors the resolver: the caller passes `keys` in RESOLUTION order
    (blend prefixes first, then the bare name, then suffix aliases). A CLI override
    outranks everything (that is what the runner's own resolvers do).
    """
    declared = None
    found = False
    for key in keys:
        if key in declared_params:
            declared = declared_params[key]
            found = True
            break
    if cli_override:
        return declared, SOURCE_OVERRIDE
    if not found:
        return None, SOURCE_DEFAULT
    return declared, config_origin


def _record_effective_param(
    entries: Dict[str, Dict[str, Any]],
    declared_params: Dict[str, Any],
    name: str,
    resolved: Any,
    *,
    keys: Optional[Iterable[str]] = None,
    cli_override: bool = False,
    config_origin: str = SOURCE_DUMP,
    aliases: Iterable[str] = (),
) -> None:
    """Record one resolved parameter's provenance triple into `entries`."""
    if keys is None:
        keys = [f"{prefix}_{name}" for prefix in _BLEND_PARAM_PREFIXES] + [name]
    declared_keys = list(keys) + [k for k in aliases if k not in keys]
    declared, source = _effective_param_source(
        declared_params, declared_keys, cli_override=cli_override, config_origin=config_origin
    )
    entries[name] = param_entry(declared, resolved, source)


def _effective_params_config_origin(resolved_desc: Optional[str]) -> str:
    """Classify where a declared param came from: dump vs `strategies_config.json`.

    A static template's injected `param_grid` defaults are DEFAULTS, not a config
    artifact, so they report `default`.
    """
    desc = str(resolved_desc or "")
    if desc.startswith("strategies_config.json:"):
        return SOURCE_CONFIG
    if desc.startswith("static_template:"):
        return SOURCE_DEFAULT
    return SOURCE_DUMP


def cleanup_orphan_effective_params_tmp(output_dir: Optional[str]) -> bool:
    """Safely remove `<output_dir>/effective_params.json.tmp` if left behind (AT10).

    Never touches `effective_params.json` and never raises into the run.
    Returns True iff an orphan temp file was found and removed.
    """
    if not output_dir:
        return False
    try:
        tmp_path = os.path.join(output_dir, EFFECTIVE_PARAMS_TMP_FILENAME)
        if os.path.isfile(tmp_path):
            os.unlink(tmp_path)
            print(f"[EFFECTIVE PARAMS] cleaned orphan temp file: {tmp_path}")
            return True
    except Exception:
        pass
    return False


def _record_effective_params_status(output_dir: Optional[str], status: str) -> None:
    """Best-effort merge of `{"effective_params_status": status}` into `summary.json` (AT10).

    Observation-only: never raises and never overwrites unrelated summary keys.
    """
    if not output_dir or status not in VALID_CAPTURE_STATUSES:
        return
    try:
        os.makedirs(output_dir, exist_ok=True)
        summary_path = os.path.join(output_dir, "summary.json")
        existing: Dict[str, Any] = {}
        if os.path.exists(summary_path):
            try:
                with open(summary_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        existing["effective_params_status"] = status
        tmp_path = summary_path + ".epstatus.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(existing, fh, ensure_ascii=False, indent=2, default=str)
                fh.flush()
            os.replace(tmp_path, summary_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception:
        pass


def _write_effective_params(
    output_dir: str,
    payload: Dict[str, Any],
) -> Optional[str]:
    """Write ``<output_dir>/effective_params.json`` atomically; never raise into the run.

    AT8 is an OBSERVATION layer: a capture/write failure must print loudly and let
    the order path continue unchanged. Returns the path, or ``None`` on failure.

    ATOMIC (same pattern as `scripts/repair_live_run_snapshots.write_bytes_atomic`):
    the payload is serialised into ``effective_params.json.tmp`` in the SAME directory,
    flushed/closed, then `os.replace`d onto the final name. A crash mid-write therefore
    leaves at most a ``.tmp`` -- never a truncated ``effective_params.json`` that a
    reader would parse as a complete-but-empty provenance record. A failed replace
    deletes the leftover ``.tmp`` before re-raising for the caller's loud warning.
    """
    try:
        os.makedirs(output_dir, exist_ok=True)
        cleanup_orphan_effective_params_tmp(output_dir)
        path = os.path.join(output_dir, EFFECTIVE_PARAMS_FILENAME)
        tmp_path = os.path.join(output_dir, EFFECTIVE_PARAMS_TMP_FILENAME)
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
                f.flush()
            os.replace(tmp_path, path)
        except BaseException:
            # `KeyboardInterrupt`/`SystemExit` must keep propagating, but a half-written
            # temp file is never a useful artifact -- remove it on the way out.
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        print(f"[EFFECTIVE PARAMS] 参数溯源已写入: {path}")
        return path
    except Exception as exc:
        print(
            f"[EFFECTIVE PARAMS] warning: 写入失败，运行继续（参数溯源缺失）: {exc}",
            file=sys.stderr,
        )
        return None


def resolve_snapshot_universe_id(universe_file: Optional[str]) -> str:
    """Canonical non-empty universe_id token from `--universe-file` basename stem."""
    if not universe_file:
        return "default_universe"
    stem = os.path.splitext(os.path.basename(str(universe_file).strip()))[0].strip()
    return stem or "default_universe"


def _resolve_snapshot_recorded_at(
    as_of_date: Any,
    *,
    data_provider: str = "",
    clock_ctx: Any = None,
) -> pd.Timestamp:
    """Resolve honest `recorded_at` for AT3 anti-backfill validation.

    Synthetic/offline test runs anchor `recorded_at` to `as_of_date` so synthetic
    dates pass deterministic tests; real live runs stamp the actual naive wall-clock
    time (`clock_ctx.clock.local_now()` if available, else `pd.Timestamp.now()`) so
    genuine post-hoc backfills are caught by `ICDecayMonitor`.
    """
    if str(data_provider or "").strip().lower() == "synthetic":
        return pd.Timestamp(as_of_date)
    clock = getattr(clock_ctx, "clock", None)
    if clock is not None and hasattr(clock, "local_now"):
        try:
            now_val = clock.local_now()
            ts = pd.Timestamp(now_val)
            return ts.tz_localize(None) if ts.tzinfo is not None else ts
        except Exception:
            pass
    now_ts = pd.Timestamp.now()
    return now_ts.tz_localize(None) if now_ts.tzinfo is not None else now_ts


def _write_signal_snapshot_atomic(
    output_dir: str,
    *,
    template: Any,
    universe: Dict[str, pd.DataFrame],
    params: Dict[str, Any],
    candidate_symbols: Sequence[str],
    as_of_date: Any,
    strategy_key: str,
    universe_file: Optional[str],
    cutoff_time: str = "15:00",
    data_provider: str = "",
    clock_ctx: Any = None,
) -> Optional[str]:
    """Emit `<output_dir>/signal_snapshot.json` atomically (AT3-W2, advisory-only).

    Never raises into order generation: any extraction or IO error logs a stderr
    warning and returns None.
    """
    try:
        from common.signal_snapshot import (
            CLOSE_INFORMATION_SET,
            INTRADAY_INFORMATION_SET,
            SIGNAL_SNAPSHOT_FILENAME,
            compute_cross_sectional_scores_for_snapshot,
            record_signal_snapshot,
            serialize_snapshot,
        )

        scores = compute_cross_sectional_scores_for_snapshot(
            template,
            universe,
            params,
            candidate_symbols,
            as_of_date=as_of_date,
        )
        if not scores:
            return None
        cutoff_str = str(cutoff_time or "15:00").strip()
        info_set = (
            CLOSE_INFORMATION_SET
            if cutoff_str >= "15:00"
            else INTRADAY_INFORMATION_SET
        )
        recorded_at = _resolve_snapshot_recorded_at(
            as_of_date,
            data_provider=data_provider,
            clock_ctx=clock_ctx,
        )
        snap = record_signal_snapshot(
            date=as_of_date,
            strategy=str(strategy_key),
            universe_id=resolve_snapshot_universe_id(universe_file),
            scores=scores,
            candidates=candidate_symbols,
            information_set=info_set,
            recorded_at=recorded_at,
            source=f"stage2:{strategy_key}",
        )
        payload_text = serialize_snapshot(snap)
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, SIGNAL_SNAPSHOT_FILENAME)
        tmp_path = path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(payload_text + "\n")
                f.flush()
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        print(f"[SIGNAL SNAPSHOT] 横截面信号快照已写入: {path} (N={len(scores)}, info={info_set})")
        return path
    except Exception as exc:
        print(
            f"[SIGNAL SNAPSHOT] warning: 信号快照写入失败，运行继续（零下单影响）: {exc}",
            file=sys.stderr,
        )
        return None


def resolve_trade_inertia_threshold(params: Dict[str, Any], default: float = 0.05) -> float:
    """Universal trade inertia / turnover threshold resolver across all 55+ strategies.

    Checks:
    1. Direct keys: 'min_weight_change', 'inertia_threshold'
    2. Strategy-specific prefixes ending with '_min_weight_change' or '_min_weight_pct'
       (e.g., cfsb_min_weight_change, turtle_min_weight_change, chan3_min_weight_change,
       wq_min_weight_change, aaa_min_weight_pct, bb_min_weight_change, ms_min_weight_change)
    3. Fallback default (0.05).
    """
    if "min_weight_change" in params and params["min_weight_change"] is not None:
        return float(params["min_weight_change"])
    if "inertia_threshold" in params and params["inertia_threshold"] is not None:
        return float(params["inertia_threshold"])
    for k, v in params.items():
        if (k.endswith("_min_weight_change") or k.endswith("_min_weight_pct")) and v is not None:
            return float(v)
    return float(default)


def resolve_min_entry_bars(
    params: Dict[str, Any],
    cli_override: Optional[int] = None,
    default: int = 2,
) -> int:
    """Resolve minimum entry confirmation bars threshold across all strategies.

    Precedence:
    1. Direct CLI override (--min-entry-bars)
    2. Strategy parameter via resolve_blend_param (cfsb_min_entry_bars, cfssb_min_entry_bars, etc., or min_entry_bars)
    3. Strategy parameter matching ending with '_min_entry_bars'
    4. Fallback default (2).
    """
    if cli_override is not None:
        return normalize_guard_latency_bars(cli_override)
    val = resolve_blend_param(params, "min_entry_bars", None, int)
    if val is not None:
        return normalize_guard_latency_bars(val)
    for k, v in params.items():
        if k.endswith("_min_entry_bars") and v is not None:
            return normalize_guard_latency_bars(v)
    return int(default)


def resolve_min_holding_bars(
    params: Dict[str, Any],
    cli_override: Optional[int] = None,
    default: int = 2,
) -> int:
    """Resolve minimum continuous holding bars/tenure threshold across all strategies.

    Precedence:
    1. Direct CLI override (--min-holding-bars)
    2. Strategy parameter via resolve_blend_param (cfsb_min_holding_bars, crb_min_holding_bars, etc., or min_holding_bars)
    3. Strategy parameter via resolve_blend_param with min_hold_bars (chan_fse_min_hold_bars, etc.)
    4. Strategy parameter matching ending with '_min_holding_bars' or '_min_hold_bars'
    5. Fallback default (2).
    """
    if cli_override is not None:
        return max(0, int(cli_override))
    val = resolve_blend_param(params, "min_holding_bars", None, int)
    if val is not None:
        return max(0, int(val))
    val_short = resolve_blend_param(params, "min_hold_bars", None, int)
    if val_short is not None:
        return max(0, int(val_short))
    for k, v in params.items():
        if (k.endswith("_min_holding_bars") or k.endswith("_min_hold_bars")) and v is not None:
            return max(0, int(v))
    return int(default)


def resolve_run_mode(clock_ctx: Any) -> str:
    """`replay` or `live` for this run -- the machine-readable marker (`L2.30`).

    Semantics, and they are NOT invented here: `common/cli_utils.resolve_live_clock_context`
    already decides this when it resolves the run-window gate. An explicit `--as-of-date`
    pinned to a session EARLIER than the clock's latest published session is a deliberate
    historical replay (`window_gate == "not_applicable_replay"`): the window gate is
    skipped *by design* so 复盘/重放 works, but such a run still emits a full order ticket.
    Without a marker that ticket is indistinguishable from a same-day real one, so it could
    be archived under today's key or used in post-hoc attribution.

    Every other shape is `live`:
      * no `--as-of-date` (as-of = the clock's published session),
      * `--as-of-date` == the clock's published session (an explicit same-day run),
      * a future `--as-of-date`, which is rejected upstream by the clock (never reaches here).
    Same-day and future-day behaviour is therefore unchanged bit-for-bit; only the marker
    and its banner are new.
    """
    gate = str(getattr(clock_ctx, "window_gate", "") or "")
    if gate == "not_applicable_replay":
        return "replay"
    # Defensive second spelling of the same predicate, so the marker cannot silently read
    # "live" if the gate label is ever renamed: as-of strictly before the clock's session.
    as_of = str(getattr(clock_ctx, "as_of_date", "") or "")
    clock_as_of = str(getattr(clock_ctx, "clock_as_of", "") or "")
    if (
        str(getattr(clock_ctx, "as_of_source", "")) == "explicit"
        and as_of
        and clock_as_of
        and as_of < clock_as_of
    ):
        return "replay"
    return "live"


def enforce_execution_executability(
    timing: Dict[str, Any],
    clock_ctx: Any,
    output_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """(`D3`) Refuse to write a ticket AFTER the open it declares as its fill instant.

    THE DEFECT. `execution_session=as_of+1` / `price_reference=next_open` declare that the
    orders fill at the NEXT session's open. Nothing compared that declared instant with the
    instant the ticket was actually written: the archived runs of 2026-11-09 / 11-10 / 11-11
    were all generated around noon of their own `execution_date`
    (`local_now=2026-11-10T12:50:14+08:00` for `execution_date=2026-11-10`, etc.), i.e. the
    declared next-open reference price had ALREADY expired when the file appeared. The run
    still succeeded, so the archive said "next_open" about an order that could only be read
    as stale.

    DISPOSITION = (A) HARD REFUSE, fail-closed. Deferring instead ((B)) would carry
    `execution_date` to a later open while `price_reference` stayed `next_open` -- a false
    statement about which close the prices came from, and `common/live_execution_timing.py`'s
    frozen vocabulary has no third spelling for "close t-1, fill t+2". So: no ticket, a
    `MissedExecutionOpenError`, and the operator re-runs (which re-prices on the then-latest
    closed session).

    `--allow-intraday` is deliberately NOT consulted here: it only relaxes the designed
    inspection WINDOW (`common/cli_utils.assert_run_window`). Missing the open is a different
    fact and no flag may launder it.

    Returns the annotated timing block (the caller keeps using it); raises when violated.
    The structured audit block is written to `execution_timing.json` BEFORE raising, so the
    refusal itself is auditable in the archive (`executable=false` + `timing_violation` +
    `lateness_minutes` + `disposition=refused`).
    """
    annotated = annotate_executability(timing, getattr(clock_ctx, "clock", None))
    generated_at: Optional[str] = None
    try:
        generated_at = clock_ctx.clock.local_now().isoformat()
    except Exception:
        generated_at = None
    line = executability_log_line(annotated, generated_at)
    print(line)
    violation = annotated.get("timing_violation")
    if not violation:
        return annotated
    # Keep the persisted `timing_log` identical to the printed verdict (the clock's own
    # instant when it is readable, `annotate_executability`'s fallback otherwise).
    annotated["timing_log"] = line
    if output_dir:
        try:
            write_execution_timing(output_dir, annotated)
        except Exception as exc:  # pragma: no cover - audit write must not mask the refusal
            print(f"[WARN] 未能写入 execution_timing.json 审计块: {exc}")
    raise MissedExecutionOpenError(
        f"{line}\n"
        f"票据声明在 {annotated.get('execution_date')} 开盘成交"
        f"（execution_session=as_of+1, price_reference=next_open），但本次运行发生在其后 "
        f"（violation={violation}, lateness_minutes={annotated.get('lateness_minutes')}）。"
        "因此该票的参考价已失效：本轮不出票（fail-closed），请重跑。"
        "`--allow-intraday` 只放宽运行窗口，不放行「已错过开盘」，不能作为绕过。"
    )


def announce_run_mode(clock_ctx: Any, run_mode: str) -> None:
    """Loud operator-facing banner when a replay ticket is about to be produced (`L2.30`).

    A replay bypasses the run-window gate (by design). The banner exists so nobody mistakes
    the resulting ticket for a same-day real instruction: intraday manual replay still
    produces orders, and that is exactly the sentence the operator must see.
    """
    if run_mode != "replay":
        return
    print("\n" + "!" * 110)
    print(
        "[WARN] REPLAY MODE / 历史回放模式 (run_mode=replay): "
        f"--as-of-date={clock_ctx.as_of_date} 早于市场时钟最近已收盘交易日 "
        f"{clock_ctx.clock_as_of}。"
    )
    print(
        "       运行窗口门禁按设计不适用于 replay（盘中手工回放仍能出工单），"
        "因此本工单不是当前时点的实盘指令。"
    )
    print(
        "       禁止把本工单当作当日真实工单归档，或用于事后归因/业绩归因；"
        "summary.json 已写入 run_mode=replay 可机读标记。"
    )
    print("!" * 110 + "\n")


def resolve_market_as_of_date(
    symbols: Optional[List[str]] = None,
    now: Optional[Any] = None,
) -> date:
    """The **market** as-of trading day, used whenever a caller passes no `as_of_date`.

    (development_plan.md `L2.31`) This replaces a bare `date.today()` fallback. OWNER of
    "what day is it in the market" is `common/market_clock.py` (`L2.1`/`L2.5`); a host-side
    calendar day is a different day on any host whose timezone is not the market's -- e.g.
    a UTC-7 host at 2026-10-23T00:30Z reads 10-22 while Shanghai is already mid 10-23, so
    the old fallback silently aged every holding/cooldown verdict by one session. That is
    the same root cause as the `L2.4` archive-key incident, one layer down (script layer).

    Market selection: inferred from `symbols` via the clock's own
    `infer_market_from_symbols`. When the list is empty, unrecognisable (`NEW_SYM`,
    synthetic fixtures) or spans markets, the calendar cannot be picked from it, so we
    fall back to `MARKET_CHINA` -- this script's operating market (every default universe
    under `docs/universe/china/` is A-share) -- rather than raising: an exception here
    would be swallowed by callers' `except Exception: default_bars` paths and would look
    exactly like "no anchor at all", which is worse than a documented default.

    `now` is an injection seam for tests/replays (tz-aware UTC); production passes None,
    so the one wall-clock read stays inside `market_clock.market_now()`.
    """
    market: Optional[str] = None
    try:
        market = infer_market_from_symbols(list(symbols or []))
    except (UnknownSymbolMarketError, MixedMarketUniverseError):
        market = None
    return as_of_trading_date(now=now, market=market or MARKET_CHINA)


def resolve_holding_bars(
    current_holdings: Dict[str, Any],
    account_state: Optional[Dict[str, Any]] = None,
    output_dir: Optional[str] = None,
    current_holdings_file: Optional[str] = None,
    as_of_date: Optional[str] = None,
    default_bars: int = 1,
) -> Dict[str, int]:
    """Resolves continuous holding bars/tenure for currently held assets.

    Resolution sources (in priority order):
    1. account_state.json's 'holding_bars' dictionary (if available).
    2. Historical run folders in the parent directory of output_dir / current_holdings_file:
       Walks backwards across previous date folders (YYYY-MM-DD), inspecting
       live_trading_ticket.csv, post_holdings.json, or holdings.json to count
       consecutive holding periods and identify the entry trade date.
    3. Fallback: default_bars (defaults to 1).
    """
    holding_bars: Dict[str, int] = {}
    cand_parents = []
    if output_dir:
        cand_parents.append(os.path.dirname(os.path.abspath(output_dir)))
        cand_parents.append(os.path.abspath(output_dir))
    if current_holdings_file:
        cand_parents.append(os.path.dirname(os.path.abspath(current_holdings_file)))
        cand_parents.append(os.path.dirname(os.path.dirname(os.path.abspath(current_holdings_file))))

    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    cur_date = as_of_date or (
        os.path.basename(output_dir)
        if output_dir and date_re.match(os.path.basename(output_dir))
        else "9999-99-99"
    )

    parent_dir = None
    prior_dates: List[str] = []
    for p in cand_parents:
        if os.path.isdir(p):
            sub_dates = sorted([d for d in os.listdir(p) if date_re.match(d) and d < cur_date], reverse=True)
            if sub_dates:
                parent_dir = p
                prior_dates = sub_dates
                break

    for sym in current_holdings:
        if current_holdings[sym] is None:
            continue
        try:
            qty_or_w = float(current_holdings[sym])
        except (ValueError, TypeError):
            continue
        if qty_or_w <= 0:
            continue
        clean_sym = str(sym).strip()

        age = 0
        found_in_history = False
        if parent_dir and prior_dates:
            for d in prior_dates:
                d_dir = os.path.join(parent_dir, d)
                d_ticket = os.path.join(d_dir, "live_trading_ticket.csv")
                d_post = os.path.join(d_dir, "post_holdings.json")
                d_hold = os.path.join(d_dir, "holdings.json")

                held_on_d = False
                is_entry_on_d = False
                if os.path.exists(d_ticket):
                    try:
                        df = pd.read_csv(d_ticket)
                        row = df[df["symbol"] == clean_sym]
                        if not row.empty:
                            r = row.iloc[0]
                            tgt_sh = float(r.get("target_shares", 0))
                            tgt_w = float(r.get("target_weight", 0))
                            cur_sh = float(r.get("current_shares", 0))
                            act = str(r.get("action", ""))
                            if tgt_sh > 0 or tgt_w > 0:
                                held_on_d = True
                                if act == "BUY" and cur_sh == 0:
                                    is_entry_on_d = True
                    except Exception:
                        pass
                elif os.path.exists(d_post):
                    try:
                        with open(d_post, "r", encoding="utf-8") as pf:
                            ph = json.load(pf)
                            held_on_d = float(ph.get(clean_sym, 0)) > 0
                    except Exception:
                        pass
                elif os.path.exists(d_hold):
                    try:
                        with open(d_hold, "r", encoding="utf-8") as hf:
                            hh = json.load(hf)
                            held_on_d = float(hh.get(clean_sym, 0)) > 0
                    except Exception:
                        pass

                if held_on_d:
                    age += 1
                    found_in_history = True
                    if is_entry_on_d:
                        break  # entered on date d, stop counting backwards
                else:
                    break  # continuity broken

        acc_bars = None
        if account_state and isinstance(account_state, dict):
            # If account_state was already updated today, its top-level holding_bars
            # contains today's post-trade targets (with fresh BUYs reset to 0).
            # We must resolve against the pre-trade baseline entering today (prior_state).
            if account_state.get("as_of_date") == cur_date and isinstance(account_state.get("prior_state"), dict):
                prior_hb = account_state["prior_state"].get("holding_bars")
                if isinstance(prior_hb, dict):
                    acc_bars = prior_hb
            elif account_state.get("as_of_date") != cur_date:
                hb = account_state.get("holding_bars")
                if isinstance(hb, dict):
                    acc_bars = hb

        if found_in_history:
            holding_bars[clean_sym] = age
        elif acc_bars is not None and clean_sym in acc_bars:
            try:
                holding_bars[clean_sym] = int(acc_bars[clean_sym])
            except (ValueError, TypeError):
                holding_bars[clean_sym] = default_bars
        else:
            holding_bars[clean_sym] = default_bars

    return holding_bars


def resolve_exit_cooldown(
    symbols: List[str],
    account_state: Optional[Dict[str, Any]] = None,
    output_dir: Optional[str] = None,
    as_of_date: Optional[str] = None,
    default_bars: int = 999,
    now: Optional[Any] = None,
) -> Dict[str, int]:
    """Calculates elapsed trading days since the last full exit for each symbol.

    Reads last_exit_date from account_state (or historical run folders), and uses
    check_missing_trading_days from common.financial_api to determine elapsed trading days
    in the open-closed interval (last_exit_date, as_of_date].

    Archive-scan anchoring caveat (narrowed 2026-10-23, development_plan.md L2.21):
    when reconstructing last_exit_date from historical live_trading_ticket.csv
    files, a row anchors an exit ONLY if action == "SELL".

    (L2.24) The verdict is taken from `common.position_lifecycle.is_liquidation_event`
    -- the single predicate for "did this row liquidate the position?" -- and NOT
    from `target_weight`, and NOT from `blocking_reason`. Archived tickets written
    before `L2.24` simply have no `blocking_reason` column; the read goes through
    `coerce_blocking_reason` (missing -> `NONE`) so legacy archives keep working
    unchanged instead of raising `KeyError`. A `blocking_reason` can only ever
    explain why a row traded nothing; it can never promote a non-`SELL` row into
    an anchor.

    History / why the old `target_weight == 0.0` leg was removed: the 2026-10-22
    hotfix already excluded CANCEL_PENDING (a cancelled PENDING_ENTRY for a symbol
    that was never held), but kept `tgt_w == 0.0` as an anchor for every OTHER
    action. That leg was phantoms-only -- `target_weight == 0.0` is written by
    three code paths that never executed a single share:
      1. minimum-entry / rebalance threshold filtering
         (common/position_lifecycle.py:458 -> HOLD_FILTERED, tgt_w 0.0);
      2. the PENDING_ENTRY confirmation window
         (common/position_lifecycle.py:543 -> HOLD_FILTERED, tgt_w 0.0);
      3. the market-closed freeze (common/position_lifecycle.py:200-209 ->
         HOLD_FILTERED with target_weight = state.current_weight, which is 0.0
         whenever the symbol is flat -- an ordinary "market shut" note became an
         exit).
    A forensic scan of the 25 archived tickets found 34 such phantom-anchoring
    rows. Because the scan runs newest-first, a phantom anchor frequently sits
    only ONE day before as_of -- enough to arm the 2-trading-day re-entry cooldown
    (`--reentry-cooldown-bars` default 2), so the symbol got pinned to COOLDOWN ->
    HOLD_FILTERED and flattened right before Phase 2 could buy it again. Every
    real liquidation path in this script emits action == "SELL", so narrowing to
    SELL loses no genuine anchor; CANCEL_PENDING needs no special case any more.

    Deliberately unchanged:
      - the account_state / prior_state `last_exit_date` path above never consults
        the archive, so state-file-anchored cooldowns behave exactly as before;
      - `default_bars` (999) still means "no known exit".
    (L2.22, decided 2026-10-23) Partial de-risking is NOT an exit. Both anchor
    paths enforce that now:
      - the ticket-writing site uses `should_anchor_reentry_cooldown` -- a real
        `SELL` AND a post-trade position of zero AND not a closed-session freeze;
      - THIS archive scan additionally requires the archived row's post-fill
        quantity to be zero (`_archived_shares_after`), because an archived partial
        trim is a `SELL` row and the L2.21 SELL-only verdict would have re-armed
        the cooldown on the next run, defeating the ticket-site fix.
    Only a full liquidation restarts the exit clock.
    The companion reader resolve_holding_bars classifies by holdings/entry columns
    and is NOT affected by this heuristic.
    """
    as_of_d = (
        pd.Timestamp(as_of_date).date()
        if as_of_date
        # (L2.31) No explicit valuation date -> ask the MARKET clock, never the host's
        # `date.today()`. This date decides "how many bars held" and therefore every
        # cooldown/tenure verdict, so a host-vs-market off-by-one silently shortens the
        # re-entry cooldown. Owner: `common/market_clock.as_of_trading_date`.
        else resolve_market_as_of_date(symbols, now=now)
    )
    account_state = account_state or {}
    last_exit_dates: Dict[str, str] = {}
    if isinstance(account_state.get("last_exit_date"), dict):
        last_exit_dates.update(account_state["last_exit_date"])

    if isinstance(account_state.get("prior_state"), dict) and isinstance(account_state["prior_state"].get("last_exit_date"), dict):
        for k, v in account_state["prior_state"]["last_exit_date"].items():
            if k not in last_exit_dates:
                last_exit_dates[k] = v

    unresolved = [s for s in symbols if s not in last_exit_dates]
    if unresolved and output_dir:
        cand_parents = [os.path.dirname(os.path.abspath(output_dir)), os.path.abspath(output_dir)]
        date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
        cur_date_str = as_of_d.isoformat()
        prior_dates = []
        parent_dir = None
        for p in cand_parents:
            if os.path.isdir(p):
                sub_dates = sorted([d for d in os.listdir(p) if date_re.match(d) and d < cur_date_str], reverse=True)
                if sub_dates:
                    parent_dir = p
                    prior_dates = sub_dates
                    break
        if parent_dir and prior_dates:
            for sym in unresolved:
                for d in prior_dates:
                    d_ticket = os.path.join(parent_dir, d, "live_trading_ticket.csv")
                    if os.path.exists(d_ticket):
                        try:
                            df = pd.read_csv(d_ticket)
                            row = df[df["symbol"] == sym]
                            if not row.empty:
                                first = row.iloc[0]
                                act = str(first.get("action", ""))
                                # (L2.24) `blocking_reason` is read only for the
                                # legacy-tolerance contract: pre-L2.24 archives have
                                # no such column (`Series.get` -> None -> NONE), so
                                # nothing may raise and nothing may change. The
                                # anchoring verdict below comes from `action` (see
                                # is_liquidation_event()) PLUS the L2.22 post-fill
                                # share check -- never from `target_weight`.
                                # (`target_weight` is intentionally not read any more -- see the
                                # narrowing rationale below.)
                                # (2026-10-23 narrowing, development_plan.md L2.21) ONLY a real
                                # `SELL` anchors. The old `tgt_w == 0.0` leg (with CANCEL_PENDING
                                # excluded by the 2026-10-22 hotfix) was pure phantom-anchor
                                # machinery: HOLD_FILTERED + tgt_w 0.0 is emitted by the min-entry
                                # threshold filter, by the PENDING_ENTRY confirmation window, and by
                                # the market-closed freeze while flat -- none of which traded
                                # anything. 34 such rows across the 25 archived tickets, often one
                                # day before as_of, armed the 2-day cooldown and flattened the
                                # symbol before Phase 2 buys. `act != "CANCEL_PENDING"` is now
                                # redundant: a CANCEL_PENDING row is never `SELL`, so it cannot
                                # shadow a genuine day-1 SELL anchor any more.
                                # (L2.22, decided 2026-10-23) A `SELL` alone is NOT enough
                                # to anchor from an ARCHIVE either: the ruling is "only a
                                # position going to zero is an exit; a partial trim never
                                # resets the cooldown". An archived partial trim carries
                                # `action == "SELL"` with `target_shares > 0`, so the
                                # SELL-only verdict below (L2.21) re-armed the cooldown on
                                # the NEXT run and silently defeated the ticket-site fix.
                                # The post-fill quantity recorded in the archive row
                                # (`target_shares`) is the second, independent fact: the
                                # position must be gone. Same predicate family as
                                # `should_anchor_reentry_cooldown` (which adds the
                                # `blocking_reason` leg; an ARCHIVED freeze row can never be
                                # a SELL, so it needs no special case here).
                                block_label = coerce_blocking_reason(first.get("blocking_reason"))
                                if (
                                    is_liquidation_event(act, block_label)
                                    and _archived_shares_after(first) == 0
                                ):
                                    last_exit_dates[sym] = d
                                    break
                        except Exception:
                            pass

    exit_bars: Dict[str, int] = {}
    for sym in symbols:
        exit_date_str = last_exit_dates.get(sym)
        if not exit_date_str:
            exit_bars[sym] = default_bars
            continue
        try:
            exit_d = pd.Timestamp(exit_date_str).date()
            if as_of_d <= exit_d:
                exit_bars[sym] = 0
            else:
                missed = check_missing_trading_days(exit_d, as_of_d)
                exit_bars[sym] = len(missed)
        except Exception:
            exit_bars[sym] = default_bars

    return exit_bars


def _archived_shares_after(row: Any) -> int:
    """Post-fill held quantity recorded by an archived `live_trading_ticket.csv` row.

    `docs/development_plan.md` **L2.22**. Returns the row's `target_shares`, i.e. the
    quantity the account holds once that historical ticket's orders have filled --
    the archive-side counterpart of the live runner's post-trade share count. Only
    a zero here (a position that went to ZERO) may anchor a re-entry cooldown.

    Legacy tolerance is deliberate and directional: a pre-column archive (no
    `target_shares` key -- the column predates the archive heuristic, so this is a
    tolerance path rather than a normal one) or an unparseable value returns 0,
    i.e. it keeps the old "a `SELL` anchors" verdict. Refusing to anchor on a row
    whose fill quantity cannot be read would silently DISABLE a genuine cooldown,
    which is the riskier failure. Never invert this default.
    """
    try:
        raw = row.get("target_shares")
    except AttributeError:
        return 0
    if raw is None:
        return 0
    try:
        if pd.isna(raw):
            return 0
    except (TypeError, ValueError):
        pass
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return 0


def should_anchor_reentry_cooldown(
    action: Any,
    blocking_reason: Any,
    shares_before: int,
    shares_after: int,
) -> bool:
    """Whether a ticket row may re-arm (anchor) an asset's re-entry cooldown.

    `docs/development_plan.md` **L2.22**, decided 2026-10-23. The product ruling is
    deliberately NOT "any de-risking anchors": **only a position actually going to
    zero counts as an exit, and a partial trim never resets the cooldown clock.**

    Three independent facts must all hold:

    1. a real exit EXECUTED -- `common.position_lifecycle.is_liquidation_event`
       (i.e. `action == "SELL"`). A gated / holding / record row is never an exit
       no matter what weight it carries;
    2. the position is GONE afterwards -- `shares_after == 0` on a position that was
       non-empty before (`shares_before > 0`). This is SHARE arithmetic on the
       post-trade book, the one honest "did we exit?" datum; a partial trim leaves
       shares behind and therefore anchors nothing;
    3. the row was EVALUATED at all -- `blocking_reason != MARKET_CLOSED_FREEZE`.
       A closed-session row freezes the whole state machine and trades nothing; it
       documents that nothing ran, not that we exited.

    Why this is a named predicate rather than an inline condition: the previous
    inline form (`cur_sh > 0 and (act == "SELL" or tgt_sh == 0)`) anchored on the
    `SELL` leg for PARTIAL trims too, so a de-risking trim re-armed the cooldown and
    pinned the asset out of Phase 2 for the next N sessions. It also still carried a
    `tgt_sh == 0` inference -- exactly the zero-target liquidation inference that
    `L2.21`/`L2.24`/`L2.25` removed everywhere else. NEVER re-derive an exit from
    `target_weight == 0.0` (or a zero target SHARE count) alone: only the pair
    (real `SELL`, zero shares after) is a liquidation.
    """
    if coerce_blocking_reason(blocking_reason) is BlockingReason.MARKET_CLOSED_FREEZE:
        # Nothing was evaluated: the state machine is frozen, no order exists.
        return False
    if not is_liquidation_event(action, blocking_reason):
        # Not a SELL -> not an exit (a blocking label can never promote a row).
        return False
    # Post-trade share truth: the position must be fully gone.
    return shares_after == 0 and shares_before > 0


_STATIC_NAME_ALIASES = {
    "risk_parity": "hierarchical_risk_parity",
    "hrp": "hierarchical_risk_parity",
    "momentum": "cross_sectional_momentum",
    "csm": "cross_sectional_momentum",
    "ew": "equal_weight",
    "inv_vol": "inverse_volatility",
    "min_var": "minimum_variance",
    "max_div": "max_diversification",
}


def resolve_strategy_definition(
    strategy_arg: Optional[str] = None,
    strategy_file_arg: Optional[str] = None,
) -> Tuple[Dict[str, Any], str, str, Any]:
    """Universal resolver for quantitative strategy specifications.

    Accepts:
    1. Direct file path to strategy.json
    2. Strategy key from strategy_dumps/ (e.g. chan_four_state_blend, turtle_breakout)
    3. Strategy key from strategies_config.json (all 55 research strategies)
    4. Static allocation template name or alias (equal_weight, hierarchical_risk_parity, etc.)
    5. Fallback default (chan_four_state_blend)

    Returns:
        (strategy_def_dict, strategy_key, resolved_description, template_instance)
    """
    target = strategy_file_arg or strategy_arg or DEFAULT_STRATEGY_FILE
    dumps_dir = os.path.join(_REPO_ROOT, "pipeline", "research_strategy", "results", "strategy_dumps")

    resolved_path = _resolve_path(target)
    strategy_def: Optional[Dict[str, Any]] = None
    strategy_key: str = ""
    resolved_desc: str = ""

    # Case 1: Target is an existing file on disk
    if resolved_path and os.path.isfile(resolved_path):
        strategy_def = load_strategy_file(resolved_path)
        strategy_key = (
            strategy_def.get("research_strategy_spec", {}).get("strategy_key")
            or strategy_def.get("template_name", "custom_strategy")
        )
        resolved_desc = os.path.relpath(resolved_path, _REPO_ROOT) if resolved_path.startswith(_REPO_ROOT) else resolved_path

    # Case 2: Target is a strategy dump in pipeline/research_strategy/results/strategy_dumps/
    if strategy_def is None and os.path.isdir(dumps_dir):
        clean_target = target.strip()
        candidates = [
            clean_target,
            f"{clean_target}.json",
            f"{clean_target}_strategy.json",
        ]
        for cand in candidates:
            cand_path = os.path.join(dumps_dir, cand)
            if os.path.isfile(cand_path):
                strategy_def = load_strategy_file(cand_path)
                strategy_key = (
                    strategy_def.get("research_strategy_spec", {}).get("strategy_key")
                    or strategy_def.get("template_name")
                    or clean_target
                )
                resolved_desc = os.path.relpath(cand_path, _REPO_ROOT)
                break

    # Case 3: Target is in pipeline/research_strategy/strategies_config.json
    if strategy_def is None:
        config_file = os.path.join(_REPO_ROOT, "pipeline", "research_strategy", "strategies_config.json")
        if os.path.isfile(config_file):
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    cfg_data = json.load(f)
                clean_key = target.strip()
                if clean_key in cfg_data:
                    entry = cfg_data[clean_key]
                    strategy_key = clean_key
                    strategy_def = {
                        "template_name": clean_key,
                        "strategy_name": entry.get("name", clean_key.replace("_", " ").title()),
                        "params": entry.get("parameters", {}),
                        "explanation": entry.get("description", ""),
                        "research_strategy_spec": {
                            "strategy_key": clean_key,
                            "entry_data": entry,
                        },
                    }
                    resolved_desc = f"strategies_config.json:{clean_key}"
            except Exception:
                pass

    # Case 4: Target is a static allocation template (or alias)
    if strategy_def is None:
        clean_target = target.strip().lower()
        static_name = _STATIC_NAME_ALIASES.get(clean_target, clean_target)
        if static_name in _STATIC_TEMPLATES:
            strategy_key = static_name
            strategy_def = {
                "template_name": static_name,
                "strategy_name": static_name.replace("_", " ").title(),
                "params": {},
                "explanation": f"Static basket allocation template: {static_name}",
            }
            resolved_desc = f"static_template:{static_name}"

    if strategy_def is None:
        raise ValueError(
            f"Could not resolve strategy '{target}'. Please specify an existing strategy.json path, "
            f"a research strategy key (e.g. chan_four_state_blend, turtle_breakout), "
            f"or a static template name (e.g. equal_weight, hierarchical_risk_parity)."
        )

    template_name = strategy_def["template_name"]
    params = strategy_def.get("params", {})

    # Reconstruct the template instance
    template = get_template(
        template_name=template_name,
        pattern_spec=strategy_def.get("pattern_spec"),
        research_strategy_spec=strategy_def.get("research_strategy_spec"),
        composite_spec=strategy_def.get("composite_spec"),
        params=params,
        fundamental_spec=strategy_def.get("fundamental_spec"),
        bnn_spec=strategy_def.get("bnn_spec"),
    )

    # For static templates or templates with a param_grid, supply default params if missing
    if hasattr(template, "param_grid") and isinstance(template.param_grid, dict):
        for k, v in template.param_grid.items():
            if k not in params and isinstance(v, (list, tuple)) and len(v) > 0:
                params[k] = v[0]
        strategy_def["params"] = params

    # Extract version metadata
    #
    # (LV7, frozen contract `docs/lv7_prior_state_contract.md` §5.2) COMPARE BEFORE TAKING.
    # The two expressions below give the LIVE CLASS precedence and then the result is
    # stamped back over `strategy_def["strategy_version"]`, so a dump/class disagreement
    # used to be unobservable (it got overwritten) and the ticket printed a number no
    # persisted artifact agreed with -- exactly how the 2026-11-02 archive ended up with
    # two coexisting version pairs. The parity check runs first and fails closed.
    #
    # LAYERING (LV7 defect B.5, decided 2026-11-06 -- shape A, "keep the check here"):
    # this call therefore fails closed at the PARSING layer, because `parse_args` calls
    # `resolve_strategy_definition` to learn `strategy_key` (the output directory depends
    # on it, so that disk read is unavoidable). The P1.10 rule ("argument parsing stays
    # free of disk-backed fail-fast validation") applies ONLY to
    # `verify_live_strategy_dump_preflight`, which is still called from `main()`; it does
    # NOT apply to the version axis. Do NOT relocate this call into `main()` beside that
    # verifier: by then the two re-stamps four lines below have already overwritten the
    # recorded values, so the check would compare live-vs-live and could never fail.
    # The check MUST stay above those re-stamps. It is also the ONLY version gate on the
    # netted/matrix path (`scripts/run_live_multi_strategy.py` calls this same resolver;
    # its own `verify_live_strategy_dump_preflight` has no version axis).
    assert_dump_version_parity(
        strategy_def,
        getattr(template, "version", None),
        getattr(template, "base_version", None),
        dump_display=resolved_desc,
    )
    strat_version = getattr(template, "version", None) or strategy_def.get("strategy_version") or "1.0.0"
    base_version = getattr(template, "base_version", None) or strategy_def.get("base_version")
    if hasattr(template, "get_version_info"):
        try:
            strat_version_info = template.get_version_info(params=params)
        except Exception:
            try:
                strat_version_info = template.get_version_info()
            except Exception:
                strat_version_info = {
                    "version": str(strat_version),
                    "template_name": template_name,
                }
    else:
        strat_version_info = strategy_def.get("version_info") or {
            "version": str(strat_version),
            "template_name": template_name,
        }

    strategy_def["strategy_version"] = str(strat_version)
    strategy_def["base_version"] = str(base_version) if base_version else None
    strategy_def["strategy_version_info"] = strat_version_info

    return strategy_def, strategy_key, resolved_desc, template


def _cli_flag_given(raw_args: Iterable[str], flag: str) -> bool:
    """True when ``flag`` was actually typed on the command line.

    Recognises both ``--flag value`` and ``--flag=value`` spellings. A parsed value
    cannot answer this: argparse defaults make "typed 2" and "default 2"
    indistinguishable, and the latency flags are aliases of one collapsed value.
    """
    return any(a == flag or a.startswith(flag + "=") for a in raw_args)


def parse_args(args: Optional[List[str]] = None):
    parser = argparse.ArgumentParser(
        description="Universal Operational Live Trading Execution Runner (All Strategies)"
    )
    parser.add_argument(
        "--strategy",
        "-s",
        default=None,
        help="Strategy key, name, or path to strategy.json (e.g. chan_four_state_blend, turtle_breakout, equal_weight)",
    )
    parser.add_argument(
        "--strategy-file",
        default=None,
        help="Path to strategy.json (alternative to --strategy)",
    )
    parser.add_argument(
        "--universe-file",
        default=DEFAULT_UNIVERSE_FILE,
        help="Path to universe symbols file (default: core_satellite_22_stocks.txt)",
    )
    parser.add_argument(
        "--as-of-date",
        type=str,
        default=None,
        help=(
            "Point-in-time valuation date (YYYY-MM-DD). Default: resolved from the market clock's "
            "as_of_trading_date (close + publication grace, in the market's own timezone) -- never the "
            "host's local date. An explicit value is still validated against the clock: it must be a "
            "trading day of --market and may not be later than the latest published session. "
            "WARN: passing a PAST trading day is a deliberate history replay -- the run-window gate is "
            "skipped by design (盘中手工回放仍能出工单 / intraday manual replay still produces an order "
            "ticket) and the run is marked run_mode=replay in summary.json; do not archive that ticket "
            "as a same-day live one or use it for attribution."
        ),
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default=None,
        help="Lookback start date for historical market data loading (YYYY-MM-DD, default: as_of_date - lookback_days)",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=800,
        help="Lookback calendar days for indicator warmup (default: 800 days)",
    )
    parser.add_argument(
        "--guard-latency-bars",
        type=int,
        default=2,
        help="Unified entry and exit confirmation latency bars (UPLSM master parameter, default: 2)",
    )
    parser.add_argument(
        "--entry-confirm-bars",
        type=int,
        default=2,
        help="Consecutive bars required to confirm a new BUY signal (default: 2)",
    )
    parser.add_argument(
        "--exit-confirm-bars",
        type=int,
        default=2,
        help="Consecutive bars required to confirm liquidation for small positions below inertia threshold (default: 2)",
    )
    parser.add_argument(
        "--reentry-cooldown-bars",
        type=int,
        default=2,
        help="Trading days cooldown after full exit before permitting re-entry (default: 2)",
    )
    parser.add_argument(
        "--live-use-policy-kernel",
        action="store_true",
        default=False,
        help=(
            "(M4.3) INERT LEGACY KEY. The `common.position_policy` kernel is the ONLY engine for "
            "the per-asset lifecycle step since M4.4 D3 (`step_position_lifecycle` delegates to "
            "`AssetPolicy.step`; the legacy 6-state body was deleted in BASE_VERSION 2.0.0). "
            "Resolution is still CLI -> strategy params (`live_use_policy_kernel`) -> True, but a "
            "pinned `false` now only emits a one-time removal warning and the kernel runs anyway. "
            "Kept for back-compat with persisted configs. Hydrated symbols with no persisted "
            "lifecycle state are cold-started by the kernel rule (counters zeroed, state "
            "restricted to FLAT/HELD_ACTIVE/COOLDOWN) instead of fabricating "
            "PENDING_ENTRY/HELD_GESTATION."
        ),
    )
    parser.add_argument(
        "--min-entry-threshold",
        type=float,
        default=None,
        help="Minimum target weight threshold for fresh entry (default: inherits trade inertia threshold, e.g. 0.05 / 5%%)",
    )
    parser.add_argument(
        "--liquidate-stale-input-lots",
        action="store_true",
        help=(
            "(D6, 2026-10-29 incident) ENABLE the residual-lot liquidation order. When the model "
            "target for a symbol is 0 and its lifecycle state is NOT a holding state "
            "(FLAT/COOLDOWN/PENDING_ENTRY) while the operator's input book still carries shares, "
            "the row is a STALE INPUT LOT (600584.SH / 600362.SH kept 100-share residuals after "
            "being sold out of the model, and the inertia filter -- |drift| 2.49%% < 5%% -- emitted "
            "HOLD shares:0 forever, so the lot could never be cleared). DEFAULT OFF = warn-only: "
            "the row is annotated + a loud warning is printed, but NO order is emitted, so this "
            "flag cannot change the next live run unless somebody asks. "
            "Kill-switch: LIVETRADING_DISABLE_STALE_LOT_LIQUIDATION=1 disables even when set."
        ),
    )
    parser.add_argument(
        "--max-single-position",
        type=float,
        default=0.20,
        help=(
            "(D7, 2026-10-29 incident) Maximum DELIVERED market-value weight per symbol "
            "(target_shares * price / portfolio_value), default 0.20. The model clamps its raw "
            "weight, but lot rounding can push the delivered value over the cap (observed 20.28%% "
            "and 20.01%%). This value alone is WARN-ONLY: rows over the cap are annotated with "
            "MV_CAP and nothing is changed. Pair it with --enforce-mv-cap to clamp to whole lots. "
            "Kill-switch: LIVETRADING_DISABLE_MV_CAP=1."
        ),
    )
    parser.add_argument(
        "--enforce-mv-cap",
        action="store_true",
        help=(
            "(D7) ENABLE the clamp: after lot rounding, a row whose delivered market-value weight "
            "exceeds --max-single-position is reduced to whole lots at or below the cap "
            "(delta_shares / trade_value / target_weight recomputed, reason annotated MV_CAP). "
            "DEFAULT OFF = warn-only, so this cannot change an order unless explicitly asked."
        ),
    )
    parser.add_argument(
        "--enforce-r1-derisk",
        action="store_true",
        help=(
            "(AT7 P3) ENABLE the R1 intraday de-risk on the sizing path: buy increments are "
            "multiplied by the R1 multiplier (real intraday_buy_scale x R1 multiplier, e.g. "
            "0.50 x 0.25 = 0.125), sells and the cash leg untouched. "
            "DEFAULT OFF = the shadow line only, so this cannot change an order unless "
            "explicitly asked. Kill-switch: LIVETRADING_DISABLE_R1_DERISK=1."
        ),
    )
    parser.add_argument(
        "--lot-round-nearest",
        action="store_true",
        help=(
            "(D2-b, 2026-11-30) Round BUY leg quantities to the NEAREST whole lot instead of "
            "flooring (169.68 raw shares -> 200, not 100). The SELL leg keeps its existing "
            "whole-lot CEIL so reduction semantics cannot move. DEFAULT OFF = every BUY still "
            "floors, byte-identical to the pre-D2-b ticket; an over-buy is still clawed back by "
            "reconcile_delivered_weight_budget. Kill-switch: "
            "LIVETRADING_DISABLE_LOT_ROUND_NEAREST=1 overrides even when set."
        ),
    )
    parser.add_argument(
        "--use-operator-cost-basis",
        action="store_true",
        help=(
            "(Phase B 2026-11-30; DEFAULT ON since `BASE_VERSION 3.0.0`, 2026-12-08) Kept only "
            "for invocation compatibility: the operator's persistent weighted cost basis "
            "(`account_state.entry_cost_basis`) is now a MANDATORY model input -- it re-anchors "
            "each held position's lifecycle `entry_price` AND is injected as "
            "`params['entry_cost_basis']` into the strategy engine, which refuses to derive a "
            "stop anchor from a close the operator never paid. A missing cost for a HELD symbol "
            "aborts the round (`OperatorCostBasisRequiredError`) instead of falling back to the "
            "reference price. `entry_streak` / `peak_price` / `held_bars` / `breakdown_streak` are "
            "NOT reset, and the peak is never lifted to the cost (`peak_below_cost=true` records "
            "that case). The cost map survives deploys (inherited from the previous round) and is "
            "dropped for a fully liquidated symbol. Kill-switch: "
            "LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1 now REFUSES TO ISSUE A TICKET (it never "
            "falls back to the reference price)."
        ),
    )
    parser.add_argument(
        "--deleverage-locked-max-cut",
        type=float,
        default=None,
        help=(
            "(D9c, 2026-11-30) Cap the SINGLE-ROUND weight cut a portfolio-level deleverage may "
            "take from a tenure-locked position (`holding_lock.locked=true`, i.e. held_bars < "
            "min_holding_bars) at this fraction of its CURRENT weight. The 2026-11-30/145159 "
            "ticket trimmed 300394.SZ 200 -> 100 shares outright while it was locked. With a "
            "value m a locked name's trim is limited to `m * current_weight`; the excess is NOT "
            "sold (shares are kept, and the deferred equity lowers the cash/BIL target), and is "
            "disclosed in `detail_reason.deleverage_locked_cap` (max_cut / requested_delta_weight "
            "/ applied_delta_weight / deferred_weight). Non-locked positions and the "
            "vol-ceiling FORCE-EXIT path are NEVER capped. DEFAULT None = OFF (byte-identical "
            "ticket). Flipping the default requires its own Rule 9 ablation. Kill-switch: "
            "LIVETRADING_DISABLE_DELEVERAGE_LOCKED_CAP=1 overrides even when set."
        ),
    )
    parser.add_argument(
        "--volume-breakout-mult",
        type=float,
        default=1.5,
        help="Volume multiplier over 20-day MA volume to qualify as breakout exempting confirmation (default: 1.5)",
    )
    parser.add_argument(
        "--portfolio-value",
        type=float,
        default=None,
        help="Total portfolio NAV in account currency / RMB (default: loaded from account-state-file or 100,000.0)",
    )
    parser.add_argument(
        "--current-holdings",
        type=str,
        default=None,
        help="JSON string of current portfolio holdings: '{\"SYMBOL\": weight_or_shares, ...}'",
    )
    parser.add_argument(
        "--current-holdings-file",
        type=str,
        default=None,
        help="Path to JSON file containing current portfolio holdings",
    )
    parser.add_argument(
        "--lot-size",
        type=int,
        default=None,
        help="Trading lot size for buy order rounding (default: auto-detect 100 for A-shares, 1 for US, board lots for HK)",
    )
    parser.add_argument(
        "--min-entry-bars",
        type=int,
        default=None,
        help="Minimum continuous signal confirmation bars before initial entry (default: resolved from strategy config or 2)",
    )
    parser.add_argument(
        "--min-holding-bars",
        type=int,
        default=None,
        help="Minimum continuous holding bars before exit/liquidation is permitted (default: resolved from strategy config or 2)",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help=(
            "Directory to save generated trading orders CSV (default: "
            "scripts/results/live/<strategy_key>, an ordinary workspace artifact "
            "directory -- never docs/ruleset/)"
        ),
    )
    parser.add_argument(
        "--account-state-file",
        default=None,
        help="Path to persistent account state JSON file (default: account_state.json inside output-dir)",
    )
    parser.add_argument(
        "--health-report-file",
        default=None,
        help="Path to Stage 1 health report JSON file (default: stage1_health_report.json inside output-dir)",
    )
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Folder path for DuckDB / parquet market data cache (default: data/ in repo root)",
    )
    parser.add_argument(
        "--enable-intraday-5m",
        action="store_true",
        help="Enable 5-minute intraday execution price guidance and microstructure checks",
    )
    parser.add_argument(
        "--intraday-5m-provider",
        default=None,
        help=(
            "Provider that serves the 5m BARS (default: unset -> the strategy's own "
            "`intraday_5m_provider` param, else the run-level --data-provider). Forwarded "
            "by Stage 1 for `--auto-run-stage2` so both stages load the same 5m source. "
            "Use a canonical short name accepted by common.data.get_data_provider "
            "(e.g. baostock, fuyao, eastmoney). It NEVER changes the DAILY provider."
        ),
    )
    parser.add_argument(
        "--cutoff-time",
        default="15:00",
        help=(
            "Intraday cutoff time for Stage 2 order generation, expressed in the MARKET's local wall "
            "clock (not the host's; default: the FULL session, 15:00 / 48 5m bars). Live runs are "
            "post-close only, so the default does NOT truncate anything. Passing an earlier value "
            "(e.g. 14:15) narrows the 5m FEATURE information set only -- daily-bar valuation always "
            "uses the as-of session from the market clock, and a complete official daily bar is "
            "never overwritten by a truncated 5m aggregation."
        ),
    )
    parser.add_argument(
        "--intraday-publish-after",
        default="20:00",
        help=(
            "Market-local wall-clock time after which the as-of session's 5m bars are assumed "
            "published (default 20:00). BaoStock 5m data often only appears after ~20:00 -- a live "
            "observation, not a protocol guarantee. Independent of --publication-grace-minutes (the "
            "DAILY bar rule): it never moves the run window, it only labels a missing 5m layer as "
            "'pending_publication' (wait and rerun) vs 'missing' (sync defect). See "
            "common.intraday_features.INTRADAY_5M_PUBLICATION_AFTER_LOCAL."
        ),
    )
    parser.add_argument(
        "--enable-overnight-derisk",
        action=argparse.BooleanOptionalAction,
        default=False,
        help=(
            "`R6` (rule r6.3) overnight de-risking, DEFAULT OFF (owner ruling 2026-11-17: retired as "
            "a NEGATIVE RESULT -- this deployment runs post-close and fills at the T+1 open, i.e. "
            "AFTER the overnight gap the judgement exists to avoid, so it can only act as a "
            "one-day-lagged exposure tilt; see the freeze doc `## Revision 2026-11-17`). The flag "
            "is kept so an owner can still turn it ON explicitly "
            "(`--enable-overnight-derisk`). When enabled: at the "
            "derived instant D = session_close_time(market, day) - 45min (half-day aware, market-"
            "local -- never a hard-coded 14:15), decide whether the cross-sectional overnight gap "
            "volatility has spiked above 2x its trailing 252-session median and, if so, multiply "
            "every NON-cash-proxy target weight by --overnight-derisk-ratio (the difference stays "
            "in cash; no renormalisation). The sigma cross-section is the LOADED UNIVERSE for the "
            "market minus the cash proxies (r6.3), never the target book. Insufficient data does "
            "NOT de-risk and does NOT refuse the ticket: it warns loudly and lands an explicit "
            "field on every affected row. See docs/overnight_derisk_judgement_freeze.md."
        ),
    )
    parser.add_argument(
        "--overnight-derisk-ratio",
        type=float,
        default=OVERNIGHT_DERISK_DEFAULT_RATIO,
        help=(
            "Downscale applied to non-cash-proxy target weights when the overnight-de-risk "
            "judgement TRIGGERS (default: 0.5). Must satisfy 0 < ratio < 1: 0.0 would mean "
            "liquidation and >= 1.0 would mean leverage, both outside this rule's semantics."
        ),
    )
    parser.add_argument(
        "--enable-sigma-limit-buffer",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "`OG2` Option A (DEFAULT ON, 2026-12-05 owner ruling; opt-out via "
            "`--no-enable-sigma-limit-buffer`): scale suggested BUY/SELL limit-order buffers by "
            "each symbol's trailing 20-day return volatility (`clip(k * sigma_20, min, max)`), "
            "asymmetric cap (`buy_max=1.0%%`, `sell_max=2.0%%`), clamped by "
            "`limit_up_next`/`limit_down_next` with NO weekend multiplier. When OFF, "
            "limit prices remain bitwise identical to flat 0.2%%/0.3%%."
        ),
    )
    parser.add_argument(
        "--sigma-limit-buffer-k",
        type=float,
        default=0.5,
        help="Multiplier k on trailing 20-day return volatility sigma_20 for OG2 limit buffer (default: 0.5).",
    )
    parser.add_argument(
        "--sigma-limit-buffer-min",
        type=float,
        default=0.002,
        help="Floor for OG2 dynamic limit buffer (default: 0.002 = 0.2%%; stop/halt SELL uses >= 0.003).",
    )
    parser.add_argument(
        "--sigma-limit-buffer-buy-max",
        type=float,
        default=0.010,
        help="Cap for OG2 dynamic BUY limit buffer (default: 0.010 = 1.0%%).",
    )
    parser.add_argument(
        "--sigma-limit-buffer-max",
        type=float,
        default=0.020,
        help="Cap for OG2 dynamic SELL/stop limit buffer (default: 0.020 = 2.0%%).",
    )
    parser.add_argument(
        "--vol-ceiling-scope",
        choices=VOL_CEILING_SCOPES,
        default=None,
        help=(
            "(2026-11-16) WHICH volatility the Stage-1 vol ceiling is measured against, for the "
            "allowlisted live strategy only (chan_four_state_blend). `stage1` (DEFAULT, and the "
            "value used when this flag is omitted) keeps today's scope: a cross-sectional median "
            "of single-name vols compared against a portfolio target -- the offline ablation "
            "2022-04..2026-11 (backtests_research/20261116_131625_volscope_ablation) shows it "
            "binds on 100%% of trading days, cutting CAGR 14.19%%->6.04%% with a Sharpe change "
            "whose paired bootstrap 95%% CI (-0.175..+0.162) straddles 0, i.e. NOT a proven "
            "improvement. `portfolio` measures sqrt(w'Cov w) on the model's own target weights "
            "(21d covariance, 252-annualised) against the strategy's regime target (0.24 when "
            "breadth >= 0.60 else 0.12): 17%% of days binding, CAGR 13.16%%, Sharpe 1.129. The "
            "verdict was INCONCLUSIVE, so the default is unchanged and this flag is the opt-in. "
            "Omitted -> the strategy param `cfsb_vol_ceiling_scope` -> `stage1`. An unknown "
            "spelling falls back to `stage1` and records the rejection in the overlay audit."
        ),
    )
    parser.add_argument(
        "--allow-stale-prices",
        action="store_true",
        help=(
            "DANGEROUS EMERGENCY OVERRIDE (equivalent to --no-strict-freshness). By default Stage 2 "
            "REFUSES to run (raises StalePriceError) when any mark-to-market close is not the --as-of-date "
            "bar, because a stale close silently corrupts NAV, weights and share quantities. With this flag "
            "the mismatch is downgraded to a loud warning, the run continues, and every affected ticket row "
            "carries price_stale=true plus a [陈旧价格] note in its reason. Intended only for non-trading-day "
            "dry runs / known provider gaps."
        ),
    )
    parser.add_argument(
        "--allow-weighting-mode-override",
        action="store_true",
        help=(
            "EXPLORATION ONLY -- bypasses two pre-flight refusals: (1) a strategy dump whose "
            "blend_weighting_mode differs from strategies_config.json, and (2) a strategy key "
            "that is not present in strategies_config.json at all (this path prints a loud "
            "warning: the pinned mode was never verified). It does NOT bypass a malformed dump, "
            "an unidentifiable dump, or a registered strategy whose blend_weighting_mode is "
            "missing entirely. Do NOT archive the resulting run as a live ticket."
        ),
    )
    parser.add_argument(
        "--record-signal-snapshot",
        dest="record_signal_snapshot",
        action="store_true",
        default=True,
        help=(
            "(AT3) Emit <output-dir>/signal_snapshot.json covering all candidate risky "
            "symbols for Stage-1 live IC/ICIR decay monitoring (default: True; "
            "advisory-only, zero impact on weights or orders)."
        ),
    )
    parser.add_argument(
        "--no-record-signal-snapshot",
        dest="record_signal_snapshot",
        action="store_false",
        default=True,
        help="(AT3) Opt out of emitting <output-dir>/signal_snapshot.json.",
    )
    parser.add_argument(
        "--suppress-inertia-echo",
        dest="suppress_inertia_echo",
        action="store_true",
        default=True,
        help="(VT3) Suppress echo buy orders caused by model internal inertia/tenure lock when live/broker position was flat or voided. Default True.",
    )
    parser.add_argument(
        "--no-suppress-inertia-echo",
        dest="suppress_inertia_echo",
        action="store_false",
        default=True,
        help="(VT3) Opt out of inertia echo suppression.",
    )
    parser.add_argument(
        "--suppress-general-inertia-echo",
        dest="suppress_general_inertia_echo",
        action="store_true",
        default=False,
        help="(VT3) Enable general inertia carry buy clamping across all assets. Default False.",
    )
    parser.add_argument(
        "--no-suppress-general-inertia-echo",
        dest="suppress_general_inertia_echo",
        action="store_false",
        default=False,
        help="(VT3) Disable general inertia carry buy clamping.",
    )
    add_data_provider_cli_args(parser, default_provider="synthetic")
    # (L2.3) --market / --allow-intraday / --strict-market-clock / --strict-freshness /
    # --publication-grace-minutes / --max-probe-attempts: the as-of + run-window gate
    # flags from design §8. Declared through the shared helper so Stage 1, Stage 2 and
    # the multi-strategy netting runner cannot drift apart.
    add_market_clock_cli_args(parser, stage="stage2")
    add_vaa_canary_cli_args(parser)
    parsed = parser.parse_args(args)

    # Reconcile guard_latency_bars with backward compatibility overrides
    raw_args = args if args is not None else sys.argv[1:]
    has_guard = _cli_flag_given(raw_args, "--guard-latency-bars")
    has_entry = _cli_flag_given(raw_args, "--entry-confirm-bars")
    has_exit = _cli_flag_given(raw_args, "--exit-confirm-bars")
    has_min_entry = _cli_flag_given(raw_args, "--min-entry-bars")
    # AT8: which latency/tenure flags the operator ACTUALLY typed. Provenance derives
    # `source=override` from this set, never from a parsed value -- an argparse default
    # (e.g. `guard_latency_bars`'s 2) is indistinguishable from a typed 2, and the four
    # latency spellings below all move the ONE collapsed value the runner keeps.
    parsed._explicit_cli_flags = frozenset(
        flag
        for flag, given in (
            ("--guard-latency-bars", has_guard),
            ("--entry-confirm-bars", has_entry),
            ("--exit-confirm-bars", has_exit),
            ("--min-entry-bars", has_min_entry),
            ("--min-holding-bars", _cli_flag_given(raw_args, "--min-holding-bars")),
        )
        if given
    )

    if not has_guard:
        if has_min_entry:
            parsed.guard_latency_bars = parsed.min_entry_bars
        elif has_entry:
            parsed.guard_latency_bars = parsed.entry_confirm_bars
        elif has_exit:
            parsed.guard_latency_bars = parsed.exit_confirm_bars

    if not has_entry:
        parsed.entry_confirm_bars = parsed.guard_latency_bars
    if not has_exit:
        parsed.exit_confirm_bars = parsed.guard_latency_bars

    # (`R6`, rule r6.3) Validate the overnight-de-risk budget HERE, before any data load or
    # order math: 0.0 would mean liquidation and >= 1.0 leverage, both outside the frozen
    # semantics of a *downscale*. `enabled=False` still validates the ratio, because a budget
    # that cannot be honoured must not sit silently in a config waiting for the next flag flip.
    overnight_derisk_config = OvernightDeriskConfig(
        downscale_ratio=float(parsed.overnight_derisk_ratio),
        enabled=bool(parsed.enable_overnight_derisk),
    )
    parsed._overnight_derisk_config = overnight_derisk_config

    # 1. Resolve strategy definition to determine strategy key and output directory
    strategy_input = parsed.strategy_file or parsed.strategy
    strategy_def, strategy_key, resolved_desc, template = resolve_strategy_definition(
        strategy_arg=parsed.strategy,
        strategy_file_arg=parsed.strategy_file,
    )
    parsed._strategy_def = strategy_def
    parsed._strategy_key = strategy_key
    parsed._resolved_desc = resolved_desc
    parsed._template = template

    # 2. Dynamically bind output directory to strategy key if not explicitly given.
    #    The path comes from `scripts.live_paths.default_live_output_dir` -- the same
    #    resolver Stage 1 (`scripts/check_live_portfolio_health.py`) uses for its own
    #    `--output-dir` default. Stage 1 writes `stage1_health_report.json` and
    #    `account_state.json` there and this script reads them back, so the two
    #    defaults MUST resolve to one directory; they do so by sharing a function,
    #    not by two literals that happen to match.
    if parsed.output_dir is None:
        parsed.output_dir = default_live_output_dir(strategy_key)
    else:
        parsed.output_dir = _resolve_path(parsed.output_dir) or parsed.output_dir

    if parsed.account_state_file is None:
        parsed.account_state_file = os.path.join(parsed.output_dir, "account_state.json")
    else:
        parsed.account_state_file = _resolve_path(parsed.account_state_file)

    if parsed.health_report_file is None:
        parsed.health_report_file = os.path.join(parsed.output_dir, "stage1_health_report.json")
    else:
        parsed.health_report_file = _resolve_path(parsed.health_report_file)

    parsed.universe_file = _resolve_path(parsed.universe_file)
    if parsed.strategy_file:
        parsed.strategy_file = _resolve_path(parsed.strategy_file)
    else:
        parsed.strategy_file = resolved_desc

    if parsed.current_holdings_file:
        if not os.path.exists(parsed.current_holdings_file) and os.path.exists(
            os.path.join(parsed.output_dir, parsed.current_holdings_file)
        ):
            parsed.current_holdings_file = os.path.join(parsed.output_dir, parsed.current_holdings_file)
        else:
            parsed.current_holdings_file = _resolve_path(parsed.current_holdings_file)

    if parsed.cache_dir:
        parsed.cache_dir = _resolve_path(parsed.cache_dir)

    return parsed


def load_holdings(args) -> Optional[Dict[str, Any]]:
    """Load current user holdings from CLI argument, file, or output directory."""
    if args.current_holdings and args.current_holdings_file:
        raise ValueError("Specify either --current-holdings or --current-holdings-file, not both.")
    if args.current_holdings:
        return json.loads(args.current_holdings)
    if args.current_holdings_file and os.path.exists(args.current_holdings_file):
        with open(args.current_holdings_file, "r", encoding="utf-8") as f:
            return json.load(f)
    # Check default current_holdings.json in output_dir
    default_holdings = os.path.join(args.output_dir, "current_holdings.json")
    if os.path.exists(default_holdings):
        print(f"[INFO] 自动加载持仓配置文件 (Auto-loaded holdings from): {default_holdings}")
        with open(default_holdings, "r", encoding="utf-8") as f:
            return json.load(f)
    # Check if account_state_file exists and contains a holdings dictionary
    if args.account_state_file and os.path.exists(args.account_state_file):
        try:
            with open(args.account_state_file, "r", encoding="utf-8") as f:
                state_data = json.load(f)
                if "holdings" in state_data and isinstance(state_data["holdings"], dict):
                    print(f"[INFO] 自动从账户状态加载持仓 (Auto-loaded holdings from state): {args.account_state_file}")
                    return state_data["holdings"]
        except Exception:
            pass
    return None


def resolve_cash_proxy_target_symbols(
    target_symbols: Iterable[str],
    cash_proxy: str,
) -> set[str]:
    """Target keys that count as **cash** for the overnight-de-risk multiplier (`R6`).

    Two *existing* authorities, no new ticker literals invented here:

    1. ``cash_proxy`` -- the run's cash-sweep symbol (``params["cash_proxy"]``, default ``BIL``),
       i.e. exactly the symbol ``model_cash_target`` / the Tier-3 "100% cash sweep" / Phase 4 use;
    2. ``common.allocation_backtester.CASH_PROXY_SYMBOLS`` -- the repo's canonical set of "a symbol
       whose own price already carries the risk-free rate" (T-bill ETF / money-market fund / 1-day
       repo). A China book holding both ``511880.SH`` and ``GC001`` must not have either of them
       halved as if it were risky equity.

    Matching uses the **bare code** (exchange suffix stripped, case folded), because the canonical
    set stores ``511880`` while universes carry ``511880.SH``. The return value is a subset of
    `target_symbols` itself, so it can be passed straight to
    `common.overnight_derisk.apply_overnight_downscale`, whose cash test is a deliberate exact-key
    match (no fuzzy matching that could silently exempt a genuinely risky ticker).
    """
    bare_codes: set[str] = set()
    for sym in [cash_proxy] + sorted(CASH_PROXY_SYMBOLS):
        text = str(sym or "").strip().upper()
        if not text:
            continue
        bare_codes.add(text)
        if "." in text:
            bare_codes.add(text.split(".", 1)[0])
    return {
        sym
        for sym in target_symbols
        if str(sym).strip().upper() in bare_codes
        or str(sym).strip().upper().split(".", 1)[0] in bare_codes
    }


def resolve_holdings_weights_and_shares(
    raw_holdings: Optional[Dict[str, Any]],
    universe: Dict[str, pd.DataFrame],
    portfolio_value: float,
    cash_proxy: str = "BIL",
    as_of_date: Optional[str] = None,
    allow_stale_prices: bool = False,
) -> Tuple[Dict[str, float], Dict[str, int], float, float]:
    """Resolve user-supplied holdings (either share quantities or fractional weights)
    into normalized portfolio weights and exact held share counts.

    Returns:
        (weights_dict, shares_dict, total_equity_val, cash_val)

    (2026-10-22 incident, Fix 2) This is a mark-to-market path: `total_equity_val`
    / `cash_val` / each holding's weight are all derived from the symbol's last
    close. A stale last bar therefore silently rewrites the whole reference book,
    not just one number. Every price here is resolved through
    `common.freshness.latest_close()`, the single owner of the bar-date-vs-
    expected-session comparison, which raises `StalePriceError` on a mismatch
    unless `allow_stale_prices=True` -- the call site passes
    `not clock_ctx.freshness_strict`, i.e. the single boolean that both
    `--no-strict-freshness` and `--allow-stale-prices` fold into.
    """
    if not raw_holdings:
        return {}, {}, 0.0, portfolio_value

    # Filter out 0 or null values
    cleaned = {k.strip(): float(v) for k, v in raw_holdings.items() if v is not None and float(v) > 0}
    if not cleaned:
        return {}, {}, 0.0, portfolio_value

    # Non-cash held assets
    non_cash_items = {k: v for k, v in cleaned.items() if k not in (cash_proxy, "BIL", "CASH")}

    # Detect weight mode: all non-cash values <= 1.0, sum <= 1.05, and has non-integer float
    is_weight_mode = False
    if non_cash_items:
        all_le_1 = all(v <= 1.0 for v in non_cash_items.values())
        sum_le_105 = sum(non_cash_items.values()) <= 1.05
        has_fraction = any(not float(v).is_integer() for v in non_cash_items.values())
        if all_le_1 and sum_le_105 and has_fraction:
            is_weight_mode = True

    weights_dict: Dict[str, float] = {}
    shares_dict: Dict[str, int] = {}
    total_equity_val = 0.0

    if is_weight_mode:
        # Legacy weight mode: user supplied fractional weights
        for sym, w in non_cash_items.items():
            weights_dict[sym] = float(w)
            if sym in universe and not universe[sym].empty:
                # Same mark-to-market concept as the order loop's price site:
                # routed through the single freshness owner (common/freshness.py).
                price = latest_close(
                    universe,
                    sym,
                    as_of_date,
                    strict=not allow_stale_prices,
                )
            else:
                price = 0.0
            eq_val = w * portfolio_value
            total_equity_val += eq_val
            shares_dict[sym] = int(np.round(eq_val / price)) if price > 0 else 0
        cash_val = max(0.0, portfolio_value - total_equity_val)
        weights_dict[cash_proxy] = max(0.0, cash_val / portfolio_value) if portfolio_value > 0 else 0.0
    else:
        # Quantity / Shares mode: user supplied share counts
        for sym, qty in non_cash_items.items():
            int_qty = int(np.round(qty))
            shares_dict[sym] = int_qty
            if sym in universe and not universe[sym].empty:
                # Same mark-to-market concept as the order loop's price site:
                # routed through the single freshness owner (common/freshness.py).
                price = latest_close(
                    universe,
                    sym,
                    as_of_date,
                    strict=not allow_stale_prices,
                )
            else:
                price = 0.0
                print(f"[WARN] 无法获取标的 {sym} 的最新收盘价，持仓市值暂计为 0。")
            eq_val = int_qty * price
            total_equity_val += eq_val
            weights_dict[sym] = (eq_val / portfolio_value) if portfolio_value > 0 else 0.0

        cash_val = portfolio_value - total_equity_val
        if cash_val < -1e-4:
            print(f"[WARN] 股票总持仓市值 (¥{total_equity_val:,.2f}) 超过账户总资产 (¥{portfolio_value:,.2f})，推算现金比例置为 0。")
            cash_val = 0.0
            cash_w = 0.0
        else:
            cash_w = cash_val / portfolio_value if portfolio_value > 0 else 0.0

        weights_dict[cash_proxy] = cash_w

    return weights_dict, shares_dict, total_equity_val, cash_val


# --------------------------------------------------------------------------- #
# (defect A/B, 2026-11-12) 5m GATE THREE-STATE RESOLUTION -- the SINGLE owner
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (why the old code was wrong):
#   Both old read sites resolved the buy scale as
#       float(health_report.get("intraday_buy_scale",
#                               account_state.get("intraday_buy_scale", 0.50)))
#   i.e. a MISSING key -- "this run never measured anything" -- silently became
#   `0.50`, "halve the buys". That is the exact opposite of this repo's standing
#   discipline ("missing != evaluated": Stage-1's own SKIPPED branch writes
#   `intraday_buy_scale = 1.0` + `distribution_gate_status = "SKIPPED"` rather
#   than fabricating a scale). It also left the `R7` half of the freeze contract
#   unimplemented: a `missing` 5m layer only PRINTED a warning
#   (`summarize_intraday_5m_loading`) and never entered the decision, so a run
#   with no 5m data still opened new positions.
#
# FOUR STATUS LABELS, THREE SCALE OUTCOMES (1.0 / 0.0 / measured) -- and no
# `0.50` anywhere:
#   * `not_applicable`          -- the strategy does not engage the 5m gate
#                                  (`enable_intraday_5m` off / no 5m metrics /
#                                  no CAUTION_INTRADAY_DISTRIBUTION directive)
#                                  => scale 1.0, buy increments bit-identical;
#   * `unknown_fail_closed`     -- 5m IS engaged but nothing usable was measured
#                                  (status `missing` / stale / unsupported /
#                                  unmeasured, or a measured status with no
#                                  scale key) => scale 0.0, new buys and adds are
#                                  frozen at the current weight, SELLS untouched;
#   * `evaluated`               -- a real measurement exists => use it verbatim;
#   * `pending_publication`     -- the day's 5m bars are not published yet
#                                  (BaoStock: usually after ~20:00). This is the
#                                  NORMAL state of a 15:30-20:00 pre-open run, so
#                                  it must NOT freeze: scale = the measured value
#                                  if present, else 1.0 (allow).
INTRADAY_GATE_NOT_APPLICABLE = "not_applicable"
INTRADAY_GATE_UNKNOWN_FAIL_CLOSED = "unknown_fail_closed"
INTRADAY_GATE_EVALUATED = "evaluated"
INTRADAY_GATE_PENDING_PUBLICATION = "pending_publication"

#: Reason codes (stable, grep-able; the exact Stage-1 status travels beside them
#: in `intraday_5m_status` so the token never has to encode every variant).
INTRADAY_GATE_REASON_NOT_ENABLED = "intraday_5m_not_enabled"
INTRADAY_GATE_REASON_NOT_ENGAGED = "intraday_5m_gate_not_engaged"
INTRADAY_GATE_REASON_5M_MISSING = "5m_missing_fail_closed"
INTRADAY_GATE_REASON_SCALE_MISSING = "intraday_buy_scale_missing_fail_closed"
INTRADAY_GATE_REASON_PENDING = "intraday_5m_pending_publication"

#: Stage-1 `intraday_5m_metrics.status` / `publication_state` values that mean
#: "something WAS measured / published" -- the only ones allowed to keep a
#: non-zero buy scale. `pending_publication` has its own (non-freezing) branch;
#: every OTHER token is treated as "not measured" and freezes (`R7`).
#:
#: (`R7b` F2) These sets deliberately mix the two Stage-1 vocabularies, and the test
#: pins that the SPELLINGS are identical to their owners (a rename must fail loudly):
#:   * `"evaluated"` -- `check_live_portfolio_health.INTRADAY_5M_STATUS_EVALUATED`, the
#:     `status` axis (what `classify_intraday_5m_status` emits; `_resolve_5m_status_token`
#:     prefers it);
#:   * `"available"` -- `common.intraday_features.INTRADAY_5M_PUBLICATION_AVAILABLE`, the
#:     `publication_state` axis. It is UNREACHABLE today (`_resolve_5m_status_token` only
#:     reaches `publication_state` when `status` is absent, which Stage 1 never produces),
#:     and it is kept ON PURPOSE as belt-and-braces: a future/third-party report carrying
#:     only the publication axis would then be READ as measured instead of being frozen.
#:     Do not "clean it up" -- an extra token here can only allow a run that Stage 1
#:     itself called published; every branch below still requires a real scale.
_5M_MEASURED_STATUSES = frozenset({"evaluated", "available"})
_5M_PENDING_STATUSES = frozenset({"pending_publication"})

#: (2026-11-18, defect D2) Ticket / `summary.json` field carrying the 5m sessions whose
#: sample was short of a full session. ONE literal for both artifacts, so a consumer greps one
#: name. It is present ONLY when at least one symbol-day was skipped -- a 5m-off run (the
#: production default) and a fully-sampled one add NOTHING, which is what keeps those runs
#: byte-identical to a pre-change ticket.
INTRADAY_5M_UNDERSAMPLED_KEY = "intraday_5m_undersampled"


def _resolve_5m_status_token(metrics: Dict[str, Any]) -> Optional[str]:
    """The 5m measurement axis of the Stage-1 report, in priority order.

    `status` is `classify_intraday_5m_status`'s verdict (the owner of the
    `degraded_*` vocabulary); `publication_state` is the publication axis that
    `assess_intraday_5m_publication_state` merged in beside it. Both are read
    here rather than re-derived, so this function never invents a status.
    """
    for key in ("status", "publication_state"):
        token = metrics.get(key)
        if isinstance(token, str) and token.strip():
            return token.strip()
    return None


def resolve_intraday_gate_state(
    health_report: Optional[Dict[str, Any]] = None,
    account_state: Optional[Dict[str, Any]] = None,
    *,
    intraday_5m_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """Resolve the 5m gate into ONE of three states and ONE applied buy scale.

    This is the ONLY place the buy scale is decided; `apply_intraday_distribution_gate`
    and the advisory/provenance read site both consume its output, so the two can
    never disagree again (they used to re-implement the same fallback chain).

    `intraday_5m_enabled` is the caller's already-resolved switch
    (`main()`: the `--enable-intraday-5m` CLI flag ALONE since 2026-11-17 -- the
    `resolve_blend_param(params, "enable_intraday_5m", ...)` leg is gone with the
    blend-side switches -- i.e. the SAME decision that decides whether the 5m layer
    is loaded). When omitted, the report itself is consulted
    (`intraday_5m_metrics.requested` / presence of the block).

    Never returns 0.50: a missing measurement is `0.0` (fail-closed), an unused
    gate is `1.0`, and only a real measurement can produce anything else. Pure:
    no I/O, no mutation of either dict.

    SOURCE OF TRUTH (`R7b` F1): the measured scale is read from
    `intraday_5m_metrics["intraday_buy_scale"]` -- the nested block Stage 1 actually
    writes. `account_state["intraday_buy_scale"]` is a CARRY-OVER: honoured by the
    non-freezing `pending_publication` branch, by the "report carries a status token but
    no readable scale" shape, and by the legacy caller that never resolved the switch. A
    bare carried scale with no report attestation fails closed (0.0) whenever 5m is
    affirmatively enabled, instead of being reported as `evaluated`.
    """
    health_report = health_report or {}
    account_state = account_state or {}
    metrics = health_report.get("intraday_5m_metrics") or {}
    if not isinstance(metrics, dict):
        metrics = {}

    status_5m = _resolve_5m_status_token(metrics)
    gate_code = health_report.get("gate_code") or account_state.get("gate_code")
    gate_fired = gate_code == "CAUTION_INTRADAY_DISTRIBUTION"

    if intraday_5m_enabled is not None:
        enabled: Optional[bool] = bool(intraday_5m_enabled)
        enabled_source = "effective_params.enable_intraday_5m"
    elif "requested" in metrics:
        enabled = bool(metrics.get("requested"))
        enabled_source = "intraday_5m_metrics.requested"
    elif metrics:
        enabled = True
        enabled_source = "intraday_5m_metrics.present"
    else:
        enabled = None
        enabled_source = "unresolved"

    # (`R7b` F1) THE SCALE LIVES INSIDE `intraday_5m_metrics`, NOT AT THE REPORT's TOP
    # LEVEL. Stage 1 nests it in the very dict it builds for the 5m layer
    # (`check_live_portfolio_health.py`: `intraday_5m_info["intraday_buy_scale"]`, on the
    # measured AND the unmeasured branch) and mirrors it into `account_state.json`
    # (`build_account_state_update`); it writes no report-level key at all. Reading only
    # the top level therefore ALWAYS fell through to the carried-over `account_state`, so
    # "this round's measurement" was never actually read in the real two-stage flow.
    reported_raw = metrics.get("intraday_buy_scale")
    if reported_raw is None:
        # LAST-resort legacy shape, kept only for hand-built / pre-nesting reports that
        # put the scale at the report top level. Production Stage 1 has never written
        # this key, so in the real flow `reported_raw` above is the only source.
        reported_raw = health_report.get("intraday_buy_scale")

    def _finite_scale(value: Any) -> Optional[float]:
        """A non-finite "measurement" is not a measurement (`NaN`/`inf` must never
        reach the weight vector -- the old inline `float(...)` let it through)."""
        if value is None:
            return None
        try:
            candidate = float(value)
        except (TypeError, ValueError):
            return None
        return candidate if bool(np.isfinite(candidate)) else None

    # `report_carries_scale` is deliberately tracked separately from the parsed value: a
    # report that DOES carry a key with an unusable value must not silently borrow the
    # carried state and look measured.
    report_carries_scale = reported_raw is not None
    reported_scale = _finite_scale(reported_raw)
    # A scale surviving only in `account_state` is LAST RUN's carry-over. It is still used
    # by the non-freezing `pending_publication` branch, by 4b (a status token attests a
    # reading) and by 4d (legacy caller with an unresolved switch) -- but NEVER as a
    # stand-in for "this round measured a scale" when 5m is affirmatively enabled (4c).
    measured_scale: Optional[float] = reported_scale
    if measured_scale is None and not report_carries_scale:
        measured_scale = _finite_scale(account_state.get("intraday_buy_scale"))

    def _state(
        gate_status: str,
        scale: float,
        reason: Optional[str],
    ) -> Dict[str, Any]:
        return {
            "intraday_gate_status": gate_status,
            "intraday_gate_reason": reason,
            "intraday_buy_scale_applied": float(scale),
            "intraday_5m_status": status_5m,
            "intraday_5m_enabled": enabled,
            "intraday_5m_enabled_source": enabled_source,
            "gate_code": gate_code,
        }

    # 1. Switch OFF => the 5m gate is not part of this run: apply nothing.
    if enabled is False:
        return _state(
            INTRADAY_GATE_NOT_APPLICABLE, 1.0, INTRADAY_GATE_REASON_NOT_ENABLED
        )

    # 2. Nothing engages the 5m gate at all (no switch, no metrics block, no
    #    CAUTION_INTRADAY_DISTRIBUTION directive): also "apply nothing". This is
    #    the pre-existing behaviour for every non-5m strategy and MUST stay
    #    bit-identical.
    if not (enabled is True or gate_fired or bool(metrics)):
        return _state(
            INTRADAY_GATE_NOT_APPLICABLE, 1.0, INTRADAY_GATE_REASON_NOT_ENGAGED
        )

    # 3. Not published yet (typically a 15:30-20:00 run): DO NOT freeze. A
    #    measured scale (if Stage-1 somehow had one) is still honoured; otherwise
    #    the allow value is 1.0 -- never 0.50 and never 0.0.
    if status_5m in _5M_PENDING_STATUSES:
        return _state(
            INTRADAY_GATE_PENDING_PUBLICATION,
            measured_scale if measured_scale is not None else 1.0,
            INTRADAY_GATE_REASON_PENDING,
        )

    # 4. Measured, or no status token at all.
    if status_5m is None or status_5m in _5M_MEASURED_STATUSES:
        # 4a. The REPORT itself carries this round's scale (nested block, or the legacy
        #     top-level shape): use it verbatim -- the single source of truth.
        if reported_scale is not None:
            return _state(INTRADAY_GATE_EVALUATED, reported_scale, None)
        # 4b. The report carries a status token but no readable scale. A token means
        #     Stage 1 DID measure something this round, and it wrote its scale into
        #     `account_state` in the same run -- so the mirror is still this round's
        #     number, and the pre-nesting report shape keeps working.
        if status_5m is not None:
            if measured_scale is not None:
                return _state(INTRADAY_GATE_EVALUATED, measured_scale, None)
            return _state(
                INTRADAY_GATE_UNKNOWN_FAIL_CLOSED, 0.0, INTRADAY_GATE_REASON_SCALE_MISSING
            )
        # ---- no status token: the report has NO metrics block (or no status key) ----
        # 4c. (`R7b` F1) 5m is AFFIRMATIVELY ENABLED for this run, yet the report attests
        #     nothing measured. A scale surviving in `account_state` is therefore the
        #     PREVIOUS run's carry-over (it is never cleared -- Stage 1 rewrites the value
        #     in place), so it must NOT be reported as `evaluated`. Fail closed with the
        #     existing SCALE_MISSING code: same class of defence as the frozen/unevaluated
        #     `prior_state` refusals, and the whole point of R7b's "no measurement is not a
        #     measurement". THIS is the behaviour change: pre-F1 this branch returned
        #     `evaluated` + yesterday's scale, because the scale was only ever looked for at
        #     the report's top level (which Stage 1 never writes) and so always came from
        #     `account_state`.
        if enabled is True:
            return _state(
                INTRADAY_GATE_UNKNOWN_FAIL_CLOSED, 0.0, INTRADAY_GATE_REASON_SCALE_MISSING
            )
        # 4d. Legacy / non-`main()` caller shape: the 5m switch was never resolved
        #     (`intraday_5m_enabled` omitted AND no `metrics.requested`), so nothing can be
        #     said about whether 5m is on; the only attestation is the CAUTION directive
        #     itself. Keep the pre-R7b mirror fallback here -- `main()` ALWAYS passes the
        #     resolved switch, so this shape cannot arise in the live two-stage flow
        #     (pinned by `test_legacy_unresolved_switch_still_uses_the_state_mirror`).
        if measured_scale is not None:
            return _state(INTRADAY_GATE_EVALUATED, measured_scale, None)
        return _state(
            INTRADAY_GATE_UNKNOWN_FAIL_CLOSED, 0.0, INTRADAY_GATE_REASON_SCALE_MISSING
        )

    # 5. Any other Stage-1 token (`provider_unsupported`,
    #    `degraded_stale_intraday_cache`, `degraded_unmeasured_features`,
    #    `missing`, ...) means the 5m layer delivered nothing usable.
    return _state(
        INTRADAY_GATE_UNKNOWN_FAIL_CLOSED, 0.0, INTRADAY_GATE_REASON_5M_MISSING
    )


def format_intraday_gate_line(state: Dict[str, Any]) -> str:
    """One grep-able line stating WHICH of the states this run is in.

    `[WARN/INTRADAY GATE]` is reserved for the two "nothing measured" verdicts
    (fail-closed, and the undeterminable variant) because those are the ones an
    operator must act on; the two benign states print `[INFO/INTRADAY GATE]`.
    Both share the `INTRADAY GATE` token so one `grep` finds every run.
    """
    status = str(state.get("intraday_gate_status") or "?")
    level = "WARN" if status == INTRADAY_GATE_UNKNOWN_FAIL_CLOSED else "INFO"
    scale = float(state.get("intraday_buy_scale_applied") or 0.0)
    if status == INTRADAY_GATE_NOT_APPLICABLE:
        effect = "买入增量不缩放（bit-identical），未启用/未进入 5m 门禁"
    elif status == INTRADAY_GATE_UNKNOWN_FAIL_CLOSED:
        effect = "买入增量冻结为 0（不新开/不加仓）；卖单与减仓路径不变"
    elif status == INTRADAY_GATE_PENDING_PUBLICATION:
        effect = "5m 当日未发布属正常（通常 20:00 后可用），不冻结交易"
    else:
        effect = "按实测值缩放买入增量；卖单与现金不动"
    return (
        f"[{level}/INTRADAY GATE] status={status} "
        f"reason={state.get('intraday_gate_reason') or '-'} "
        f"intraday_5m_status={state.get('intraday_5m_status') or '-'} "
        f"5m_enabled={state.get('intraday_5m_enabled')} "
        f"buy_scale={scale:.2f} -> {effect}"
    )


def apply_intraday_distribution_gate(
    target_series: pd.Series,
    current_series: pd.Series,
    cash_proxy: str,
    health_report: Optional[Dict[str, Any]] = None,
    account_state: Optional[Dict[str, Any]] = None,
    *,
    intraday_5m_enabled: Optional[bool] = None,
    gate_state: Optional[Dict[str, Any]] = None,
) -> pd.Series:
    """Applies Stage 1 intraday distribution gating to target weights.

    When gate_code is 'CAUTION_INTRADAY_DISTRIBUTION', all Phase 1 sell orders remain
    100% untouched, but buy increments (target > current) for non-cash assets are scaled down
    by the scale `resolve_intraday_gate_state` resolved (0.0 on a fail-closed 5m
    `missing`, 0.50 on a measured distribution alert, ...). The unallocated weight
    automatically sweeps into cash.

    (`R7` defect B) A 5m layer that is ENGAGED but delivered nothing usable
    (`unknown_fail_closed`) freezes new buys even when the directive is absent:
    the freeze is exactly `scale = 0.0`, so every `target > current` leg lands on
    `current` and every `target <= current` leg is never touched -- SELLS and
    trims must never be blocked by missing intraday data.

    Every path whose scale is `1.0` (not applicable / pending publication /
    measured-but-not-scaling) returns the caller's own object (identity), so the
    vector -- and every downstream order -- stays byte-identical.
    """
    health_report = health_report or {}
    account_state = account_state or {}
    if gate_state is None:
        gate_state = resolve_intraday_gate_state(
            health_report, account_state, intraday_5m_enabled=intraday_5m_enabled
        )
        # Only when it resolved on its own; `main()` resolves once and prints there,
        # so a run never emits the line twice.
        print(format_intraday_gate_line(gate_state))

    gate_code = health_report.get("gate_code") or account_state.get("gate_code")
    gate_status = gate_state.get("intraday_gate_status")
    intraday_buy_scale = float(gate_state.get("intraday_buy_scale_applied") or 0.0)

    if gate_status == INTRADAY_GATE_UNKNOWN_FAIL_CLOSED:
        print("\n" + "!" * 110)
        print(
            "[INTRADAY GATE FREEZE / 5m 缺失冻结新开仓] "
            f"status={gate_status} reason={gate_state.get('intraday_gate_reason')} "
            f"intraday_5m_status={gate_state.get('intraday_5m_status')}"
        )
        print("5m 日内层未测得（不是『测得为中性』）：新开/加仓增量置 0，卖单与减仓正常执行；"
              "未测量的状态不得被当成 0.50 缩放，也不得凭空放行。")
        print("!" * 110 + "\n")
    elif gate_code != "CAUTION_INTRADAY_DISTRIBUTION":
        return target_series
    elif intraday_buy_scale >= 1.0:
        # Nothing instructed: hand back the SAME object so the vector is untouched.
        return target_series
    else:
        print("\n" + "!" * 110)
        print(f"[INTRADAY DISTRIBUTION ALERT / 日内冲高派发预警] 检测到 Stage 1 门禁指令: CAUTION_INTRADAY_DISTRIBUTION")
        print(f"根据实盘风控守则，所有 Phase 1 卖单正常执行，新开/加仓风险资产的目标买入增量压缩至: {intraday_buy_scale:.1%}")
        print("!" * 110 + "\n")

    scaled_target = target_series.copy()
    for s in scaled_target.index:
        if s != cash_proxy and scaled_target[s] > current_series.get(s, 0.0):
            cur_w = float(current_series.get(s, 0.0))
            delta_w = float(scaled_target[s]) - cur_w
            scaled_target[s] = cur_w + delta_w * intraday_buy_scale

    return scaled_target


def compute_r1_advisory(health_report: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """(`AT7` **P2** shadow) The `R1` multiplier *as a diary entry* -- never a sizing input.

    Reads the Stage-1 `intraday_5m_metrics` pair (`hwm_intra` / `dd_trough`) that
    `scripts/check_live_portfolio_health.py` already writes, hands it to
    `common.intraday_drawdown_derisk.evaluate_intraday_drawdown` (the SOLE owner of
    the `-2 / -3 / -4 %` ladder and of the `1.0 / 0.75 / 0.50 / 0.25` multipliers --
    none is re-declared here), and flattens the verdict with
    `common.advisory_report.r1_decision_to_dict`.

    Returns `None` when either reading is absent. `None` is the honest answer, not a
    failure: `R1` itself returns `INSUFFICIENT_DATA` with `drawdown=None` for an
    unmeasurable session, and this wrapper keeps that distinction one level up -- an
    absent shadow line says "there was nothing to shadow", while a fabricated
    multiplier of `1.0` (or a drawdown of `0.0`) would claim "measured, and it was
    fine", which is a far stronger and false statement. Stage-1 writes explicit
    `null`s on its SKIPPED path (`check_live_portfolio_health.py:2737-2738`), so this
    branch is reachable in production, not just in tests.

    `reference_price` is deliberately NOT passed: the self-consistency anchor is the
    previous close / carried prior peak, and Stage-1 does not surface that anchor as
    its own field (`hwm_intra` is already `max(carried peak, session peak)`), so the
    guard cannot be evaluated from the report alone. Guessing an anchor would
    manufacture a verdict; omitting it just leaves that one guard unevaluated.

    Pure: no I/O, no mutation of the report, no module state -- callable twice with the
    same dict and bit-identically repeatable (pinned by
    `pipeline/tests/test_advisory_wiring.py`).
    """
    metrics = (health_report or {}).get("intraday_5m_metrics") or {}
    hwm, dd = metrics.get("hwm_intra"), metrics.get("dd_trough")
    if hwm is None or dd is None:
        return None            # unmeasurable -> no shadow line; never fabricate 0/1
    return r1_decision_to_dict(evaluate_intraday_drawdown(hwm_intra=hwm, dd_trough=dd))


# --------------------------------------------------------------------------- #
# (D6/D7, 2026-10-29 live incident) Delivery-time guards on the generated ticket
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (why these live here, not in the strategy/backtest layer):
#   Both defects are about what the ORDER TICKET actually delivers, i.e. they are
#   invisible to the model and to `blend_base.py`:
#
#   D6 -- RESIDUAL LOTS.  600584.SH and 600362.SH were sold out of the model, but the
#   operator's input book kept 100-share residuals.  The lifecycle machine was already
#   FLAT, and the inertia filter compares |target - current| against 5%: a 2.49%-weight
#   residual is below it EVERY day, so the row was emitted as `HOLD` with `shares: 0`
#   forever.  A position the model no longer wants could never be liquidated -- a
#   phantom holding that every downstream reader (NAV, reconciliations, the holdings
#   table) then treated as real.
#
#   D7 -- DELIVERED MARKET-VALUE CAP.  The 20% single-name cap was enforced on the
#   model's RAW weight (`blend_base.py`), but lot rounding happens AFTER that, so the
#   delivered `target_shares * price / portfolio_value` reached 20.28% and 20.01% -- a
#   silent cap breach that no strategy-side check can see.
#
#   PREDICTABILITY RULE FOR BOTH: detection + annotation is unconditional (the condition
#   can never be silent), but the ORDER-changing half is opt-in and OFF by default, and
#   an env kill-switch overrides even that.  Nothing here can change the next live run
#   unless the operator passes the flag.
STALE_LOT_LIQUIDATION_BADGE = "STALE_LOT_LIQUIDATION"
MV_CAP_BADGE = "MV_CAP"
_DISABLE_STALE_LOT_ENV = "LIVETRADING_DISABLE_STALE_LOT_LIQUIDATION"
_DISABLE_MV_CAP_ENV = "LIVETRADING_DISABLE_MV_CAP"
#: (`AT7` P3) Kill-switch for the R1 intraday de-risk enforcement.
_DISABLE_R1_DERISK_ENV = "LIVETRADING_DISABLE_R1_DERISK"
#: (D2-b, 2026-11-30) Kill-switch for whole-lot NEAREST rounding on the BUY leg.
#: `LIVETRADING_DISABLE_LOT_ROUND_NEAREST=1` forces the legacy floor even when
#: `--lot-round-nearest` was passed, so a persisted invocation can be neutralised
#: without editing it.
_DISABLE_LOT_ROUND_NEAREST_ENV = "LIVETRADING_DISABLE_LOT_ROUND_NEAREST"
#: (D9c, 2026-11-30) Kill-switch for the locked-position portfolio-deleverage trim
#: cap. `LIVETRADING_DISABLE_DELEVERAGE_LOCKED_CAP=1` forces the cap OFF even when
#: `--deleverage-locked-max-cut` was passed.
_DISABLE_DELEVERAGE_LOCKED_CAP_ENV = "LIVETRADING_DISABLE_DELEVERAGE_LOCKED_CAP"
#: (Phase B, 2026-11-30) Kill-switch for the operator cost-basis ANCHOR. When set,
#: `--use-operator-cost-basis` is neutralised and every ticket/state is byte-identical
#: to the pre-Phase-B behaviour (the decision-day reference price stays the anchor).
_DISABLE_OPERATOR_COST_BASIS_ENV = "LIVETRADING_DISABLE_OPERATOR_COST_BASIS"
#: `account_state` keys carrying the operator's persistent weighted cost basis. Written
#: by the web layer (Phase A) and RE-PERSISTED here (Phase B) so it survives successive
#: deploys and cannot silently revert to the reference price when a day has no sidecar.
ENTRY_COST_BASIS_FIELD = "entry_cost_basis"
ENTRY_COST_BASIS_SOURCE_FIELD = "entry_cost_basis_source"
ENTRY_COST_BASIS_SOURCE_DATE_FIELD = "entry_cost_basis_source_date"
#: Provenance labels (the web layer's Phase-A vocabulary; kept verbatim).
ENTRY_COST_BASIS_SOURCE_PRIOR_STATE = "prior_state"
ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL = "operator_fill"
ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL = "sidecar_backfill"
#: Reason prefix for an emitted residual-lot sell (kept verbatim: operators grep it).
STALE_LOT_REASON = "残仓强制清出（已离场标的仍有持股）"
#: Default single-name delivery cap (mirrors the 20% model-side cap).
DEFAULT_MAX_SINGLE_POSITION = 0.20


def _env_truthy(name: str) -> bool:
    """True for the repo's usual truthy spellings (`1/true/yes/on/y/t`)."""
    return str(os.environ.get(name, "")).strip().lower() in {"1", "true", "yes", "on", "y", "t"}


def stale_lot_liquidation_enabled(requested: Optional[bool] = None) -> bool:
    """Whether a detected stale input lot may produce a SELL (default OFF).

    Two independent gates must both say yes:
      * `--liquidate-stale-input-lots` (the operator's explicit request), and
      * `LIVETRADING_DISABLE_STALE_LOT_LIQUIDATION` NOT set (the kill-switch wins).
    """
    if _env_truthy(_DISABLE_STALE_LOT_ENV):
        return False
    return bool(requested)


def mv_cap_enforcement_enabled(requested: Optional[bool] = None) -> bool:
    """Whether the delivered market-value cap may clamp an order (default OFF).

    Same two-gate shape as `stale_lot_liquidation_enabled`:
    `--enforce-mv-cap` AND not `LIVETRADING_DISABLE_MV_CAP=1`.
    """
    if _env_truthy(_DISABLE_MV_CAP_ENV):
        return False
    return bool(requested)


def lot_round_nearest_enabled(requested: Optional[bool] = None) -> bool:
    """Whether a BUY leg may round to the NEAREST whole lot instead of flooring (default OFF).

    (D2-b, 2026-11-30) Same two-gate shape as `stale_lot_liquidation_enabled` /
    `mv_cap_enforcement_enabled`: env kill-switch > CLI flag > OFF.

      * `LIVETRADING_DISABLE_LOT_ROUND_NEAREST=1` wins over everything, including an
        explicit `--lot-round-nearest`;
      * otherwise the CLI request decides, and `None` / `False` mean OFF.

    The flag changes the BUY leg ONLY: the SELL leg keeps its existing whole-lot CEIL
    (`int(np.ceil(raw_shares / lot) * lot)`, i.e. "never leave a residual lot on a
    reduction") so the trim semantics cannot move.  With the flag OFF the BUY leg stays
    `int(np.floor(raw_shares / lot) * lot)` -- byte-identical to the pre-D2-b ticket.
    """
    if _env_truthy(_DISABLE_LOT_ROUND_NEAREST_ENV):
        return False
    return bool(requested)


def operator_cost_basis_enabled(requested: Optional[bool] = None) -> bool:
    """Whether the operator weighted cost IS the anchor (now DEFAULT ON / mandatory).

    (Phase B 2026-11-30 shipped this as an opt-in parity repair; 2026-12-08
    `BASE_VERSION 3.0.0` made the operator cost a MANDATORY model input, so the
    default flips and the switch can no longer select the reference-price behaviour.)

    `requested` (`--use-operator-cost-basis` / `RunDeployRequest.use_operator_cost_basis`)
    is accepted ONLY for invocation/serialisation compatibility: a persisted argv or a
    client that still sends `False` keeps working, and both values resolve to the same
    answer. There is no reference-price arm left to fall back to -- the engine refuses to
    derive a stop anchor from a close the operator never paid.

    The env kill-switch `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` still wins, but its
    meaning changed: it returns `False` and the caller therefore REFUSES TO ISSUE A
    TICKET (`OperatorCostBasisRequiredError`), instead of silently re-anchoring on the
    reference price.
    """
    return not operator_cost_basis_kill_switch_active()


def resolve_deleverage_locked_max_cut(requested: Optional[float] = None) -> Optional[float]:
    """Effective per-round cap on a LOCKED position's portfolio-deleverage trim.

    (D9c, 2026-11-30) Real ticket .../2026-11-30/145159/: 300394.SZ was
    `HELD_GESTATION`, `held_bars=1`, `holding_lock.locked=true`, yet a portfolio-level
    deleverage trimmed 200 -> 100 shares outright. D9b only ANNOTATED the override
    (`overridden=true`); this switch bounds HOW MUCH a single round may cut from a
    tenure-locked position.

    Two-gate shape (env kill-switch > CLI value > OFF), identical to the other opt-in
    switches in this file:

      * `LIVETRADING_DISABLE_DELEVERAGE_LOCKED_CAP=1` wins over everything, including an
        explicit `--deleverage-locked-max-cut`, so a persisted invocation can be
        neutralised without editing it;
      * otherwise the CLI request decides; `None` / `<= 0` / non-finite all mean OFF.

    When a positive cap `m` is returned, a locked position's single-round weight cut is
    limited to `m * current_weight`; the remainder is deferred (kept invested) and
    disclosed in `detail_reason.deleverage_locked_cap`. DEFAULT OFF keeps the ticket
    byte-identical to the pre-D9c behaviour. Flipping the default requires its own
    Rules 9/10 ablation.
    """
    if _env_truthy(_DISABLE_DELEVERAGE_LOCKED_CAP_ENV):
        return None
    if requested is None:
        return None
    try:
        val = float(requested)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(val) or val <= 0.0:
        return None
    return val


def apply_deleverage_locked_cap(
    cur_w: float,
    requested_tgt_w: float,
    *,
    max_cut: Optional[float],
    is_tenure_locked: bool,
    action: str,
    is_portfolio_deleverage: bool,
) -> Tuple[float, Optional[Dict[str, Any]]]:
    """Bound a single-round portfolio-deleverage trim on a LOCKED position (D9c).

    Pure, no I/O. Returns `(applied_target_weight, block)` where `block` is `None`
    whenever the cap does not bind (so the caller can leave the row untouched and the
    default ticket stays byte-identical).

    Binding conditions -- ALL must hold:
      * `max_cut` is a positive, finite float (the CLI value; env kill-switch already
        resolved by `resolve_deleverage_locked_max_cut`);
      * a portfolio-level deleverage is active (`is_portfolio_deleverage`);
      * the position is tenure-locked (`is_tenure_locked`, i.e. `held_bars < min`);
      * the row is a PARTIAL trim: `action == "SELL"` and `requested_tgt_w > 0`. A full
        exit (`requested_tgt_w <= 0`, i.e. a stop-loss / emergency liquidation) is NEVER
        capped -- the tenure lock never blocks a risk exit, and neither may this cap.

    Arithmetic (`r = cur_w - requested_tgt_w > 0` is the requested cut):
      * `allowed = max_cut * cur_w`  (the single-round weight budget);
      * if `r <= allowed` the request already fits -> no block, target unchanged;
      * else `applied_tgt = cur_w - allowed`, `deferred = r - allowed`.
        `block = {"max_cut", "requested_delta_weight" (SIGNED, = -r),
        "applied_delta_weight" (SIGNED, = -allowed), "deferred_weight" (POSITIVE, = r -
        allowed)}`. `applied_delta_weight` equals the row's `delta_weight`; the sum
        `abs(applied_delta_weight) + deferred_weight == abs(requested_delta_weight)`.

    The cash leg is NOT touched here: `main()` reconciles the cash proxy from the
    delivered equity trades AFTER this pass, so the deferred equity automatically lowers
    the cash target and the book still sums to 1. Shares are derived by the caller; the
    capped quantity is rounded DOWN to whole lots so an order can never exceed the cap.
    """
    if max_cut is None:
        return requested_tgt_w, None
    try:
        cap = float(max_cut)
    except (TypeError, ValueError):
        return requested_tgt_w, None
    if not np.isfinite(cap) or cap <= 0.0:
        return requested_tgt_w, None
    if not is_portfolio_deleverage or not is_tenure_locked:
        return requested_tgt_w, None
    if str(action).strip().upper() != "SELL":
        return requested_tgt_w, None
    if requested_tgt_w <= 1e-9:
        # Full exit / already-flat: never a deleverage trim.
        return requested_tgt_w, None
    cur_w_f = float(cur_w)
    if cur_w_f <= 1e-9:
        return requested_tgt_w, None
    requested_reduction = cur_w_f - float(requested_tgt_w)
    if requested_reduction <= 0.0:
        return requested_tgt_w, None
    allowed = cap * cur_w_f
    if requested_reduction <= allowed + 1e-12:
        return requested_tgt_w, None
    applied_tgt = cur_w_f - allowed
    deferred = requested_reduction - allowed
    block = {
        "max_cut": float(cap),
        "requested_delta_weight": round(-requested_reduction, 6),
        "applied_delta_weight": round(-allowed, 6),
        "deferred_weight": round(deferred, 6),
    }
    return applied_tgt, block


def _clean_entry_cost_basis(raw: Any) -> Dict[str, float]:
    """`{symbol: cost}` from a raw map, POSITIVE FINITE values only (else dropped)."""
    if not isinstance(raw, dict):
        return {}
    cleaned: Dict[str, float] = {}
    for symbol, value in raw.items():
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if numeric > 0 and np.isfinite(numeric):
            cleaned[str(symbol)] = numeric
    return cleaned


def resolve_operator_cost_basis(
    account_state: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, float], Optional[str], Optional[str]]:
    """`(prices, source, source_date)` of the operator's cost basis IN FORCE, or empty.

    PRECEDENCE -- an unchanged operator number must never change (the contract this
    whole block exists for):

      1. `account_state.entry_cost_basis` (the persistent map the previous round
         wrote, or this session's sidecar the web layer installed before the run).
         Its `entry_cost_basis_source` label is preserved, EXCEPT that a map which is
         IDENTICAL to `prior_state.entry_cost_basis` is re-labelled ``prior_state``:
         the seeded state file copies yesterday's ``operator_fill`` label verbatim,
         and a value nobody edited must not be presented as a fresh fill.
      2. `account_state.prior_state.entry_cost_basis` when the top-level key is
         missing (a same-day rerun whose seed dropped the key).
      3. Nothing -> `({}, None, None)`. It is deliberately impossible to fall back to
         `entry_prices`: the reference price is exactly what must not become a cost.

    UNBOUNDED in time: no day boundary, holiday or deploy expires a recorded basis.
    Removing it is the ONLY way to change it (or a re-open, which the caller handles
    by pruning the map of a liquidated symbol).
    """
    if not isinstance(account_state, dict):
        return {}, None, None
    prior = account_state.get("prior_state")
    prior_basis = (
        _clean_entry_cost_basis(prior.get(ENTRY_COST_BASIS_FIELD))
        if isinstance(prior, dict)
        else {}
    )
    prior_date = (
        prior.get(ENTRY_COST_BASIS_SOURCE_DATE_FIELD) if isinstance(prior, dict) else None
    )
    has_today_key = (
        isinstance(account_state, dict)
        and ENTRY_COST_BASIS_FIELD in account_state
        and isinstance(account_state.get(ENTRY_COST_BASIS_FIELD), dict)
    )
    today_basis = _clean_entry_cost_basis(account_state.get(ENTRY_COST_BASIS_FIELD))
    today_source = str(account_state.get(ENTRY_COST_BASIS_SOURCE_FIELD) or "").strip().lower()
    today_date = account_state.get(ENTRY_COST_BASIS_SOURCE_DATE_FIELD)

    def _known_source(label: str) -> Optional[str]:
        if label in (
            ENTRY_COST_BASIS_SOURCE_PRIOR_STATE,
            ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
            ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL,
        ):
            return label
        return None

    if today_basis:
        if today_source == ENTRY_COST_BASIS_SOURCE_PRIOR_STATE:
            return today_basis, ENTRY_COST_BASIS_SOURCE_PRIOR_STATE, (
                str(today_date) if today_date else (str(prior_date) if prior_date else None)
            )
        if today_source == ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL:
            return today_basis, ENTRY_COST_BASIS_SOURCE_SIDECAR_BACKFILL, (
                str(today_date) if today_date else None
            )
        if prior_basis and today_basis == prior_basis:
            # Copied forward by the round seed, NOT typed today: inherited.
            return today_basis, ENTRY_COST_BASIS_SOURCE_PRIOR_STATE, (
                str(today_date) if today_date else (str(prior_date) if prior_date else None)
            )
        return today_basis, (
            _known_source(today_source) or ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
        ), (str(today_date) if today_date else None)
    if has_today_key:
        # Explicitly present empty dict (e.g. pruned after full liquidation): never
        # fall through to `prior_basis` and resurrect liquidated lot costs.
        return {}, None, None
    if prior_basis:
        return prior_basis, ENTRY_COST_BASIS_SOURCE_PRIOR_STATE, (
            str(prior_date) if prior_date else None
        )
    return {}, None, None


def apply_operator_cost_basis_to_entry_prices(
    entry_prices: Optional[Dict[str, float]],
    cost_basis: Optional[Dict[str, float]],
) -> Dict[str, float]:
    """`entry_prices` with every POSITIVE finite cost substituted (copy, never in place).

    Only the anchor moves: callers keep using the SAME map for hydration, so a symbol
    without a cost keeps its reference price untouched (and its `entry_price_approx`
    flag unchanged).
    """
    merged: Dict[str, float] = dict(entry_prices or {})
    for symbol, cost in _clean_entry_cost_basis(cost_basis).items():
        merged[str(symbol)] = float(cost)
    return merged


def annotate_lifecycle_state_with_cost_basis(
    state: Any,
    cost: float,
    source: Optional[str],
    source_date: Optional[str] = None,
) -> bool:
    """Re-anchor `state.entry_price` on the operator cost; return `peak_below_cost`.

    ONLY the anchor (plus its provenance annotations) moves:
      * `entry_streak` / `exit_streak` / `held_bars` / `breakdown_streak` /
        `expansion_streak` are NEVER reset -- the position's history is not replayed;
      * `peak_price` is NEVER raised to the cost. If the stored peak sits below the
        cost, it is kept and `peak_below_cost=True` says why (lifting it would invent
        a level the asset never printed and silently activate an ATR trailing stop).
    """
    numeric = float(cost)
    state.entry_price = numeric
    # A real operator cost supersedes a cold-start approximation.
    state.entry_price_approx = False
    state.entry_cost_basis_applied = True
    state.entry_cost_basis_source = (
        str(source) if source else ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
    )
    if source_date:
        state.entry_cost_basis_source_date = str(source_date)
    peak = float(getattr(state, "peak_price", 0.0) or 0.0)
    below = bool(peak > 0.0 and peak < numeric)
    state.peak_below_cost = below
    return below


def prune_operator_cost_basis(
    cost_basis: Optional[Dict[str, float]],
    held_symbols: Optional[Iterable[str]],
) -> Dict[str, float]:
    """The cost map restricted to `held_symbols` -- a FULL exit drops the number.

    `held_symbols` is the delivered book (`post_holdings`). A re-opened symbol is
    absent from the previous round's book, so its old lot's cost is never reused: it
    must wait for the operator to type a new basis. `None` (unknown book) keeps the
    map untouched rather than clearing every number on a bookkeeping failure.
    """
    cleaned = _clean_entry_cost_basis(cost_basis)
    if held_symbols is None:
        return cleaned
    held = {str(symbol) for symbol in held_symbols}
    return {symbol: price for symbol, price in cleaned.items() if symbol in held}


# ---- (2026-12-08) PEAK WINDOW START: the CURRENT batch's own first session -------------
# `entry_cost_basis_source_date` is the date the COST ROW was recorded, not the date the
# current position batch was opened. The cost table is persistent and UNBOUNDED in time
# (`resolve_operator_cost_basis`: "Removing it is the ONLY way to change it"); it is
# dropped only when the symbol disappears from the previous round's delivered book
# (`prune_operator_cost_basis`). A PARTIAL reduction (the 2026-11-30 `300394` leg went
# 200 -> 100 and never reached 0), a bookkeeping residue, an unknown book
# (`held_symbols=None` -> prune deliberately keeps every number) or a later cost RE-ENTRY
# therefore all leave a `source_date` that has nothing to do with this batch's entry.
# Cutting the trailing-stop peak window there mixes the PREVIOUS batch's high into `peak`,
# which arms the chandelier stop at a level this position never paid for and exits it at a
# loss it never had.
#
# RULE (owner decision, 2026-12-08): the window starts at the symbol's most recent
# 0 -> positive transition -- the first session AFTER the last archived book that shows a
# ZERO quantity or omits the symbol. The cost-record date is NOT a window start and NOT a
# fallback. When that transition cannot be established (unreadable archive, or the walk
# reaches the oldest archived session while the symbol was positive all along) the round
# REFUSES to ticket (`BatchStartUndeterminedError`) rather than guess: a peak window
# anchored on an unverifiable date is exactly the silent mis-stop this rule removes.


def _coerce_book_shares(raw: Any) -> Optional[Dict[str, float]]:
    """`{symbol: shares}` from a raw JSON object, or `None` when it is not one.

    A value that cannot be parsed keeps the symbol OUT of the map (missing == 0 shares in
    a delivered book), never a fabricated 0.0 that would fake a flat session.
    """
    if not isinstance(raw, dict):
        return None
    out: Dict[str, float] = {}
    for symbol, shares in raw.items():
        try:
            out[str(symbol).strip()] = float(shares)
        except (TypeError, ValueError):
            continue
    return out


def _read_archived_book(run_dir: str) -> Optional[Dict[str, float]]:
    """The book one archived round carried, or `None` when that round is unreadable.

    Three readable sources, in decreasing authority:
      1. `post_holdings.json` (`{symbol: shares}`, `{}` = flat) -- the DELIVERED book;
      2. `account_state.json::holdings` -- the optional block `load_holdings` accepts;
      3. `holdings.json` -- the book the round was GIVEN (pre-trade). Weaker than the
         delivered book but still literal evidence the symbol was held that session, and
         the ONLY book older rounds / operator saves carry (the web layer writes it next
         to the run dir, `StorageManager.save_holdings`).

    A round with NONE of them is UNKNOWN, not flat -- returning `{}` there would date a
    batch start on a bookkeeping gap.
    """
    post_path = os.path.join(run_dir, POST_HOLDINGS_FILENAME)
    if os.path.exists(post_path):
        try:
            with open(post_path, "r", encoding="utf-8") as handle:
                book = _coerce_book_shares(json.load(handle))
        except (OSError, ValueError, TypeError):
            book = None
        if book is not None:
            return book
    state_path = os.path.join(run_dir, "account_state.json")
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as handle:
                state = json.load(handle)
        except (OSError, ValueError, TypeError):
            state = None
        if isinstance(state, dict) and isinstance(state.get("holdings"), dict):
            return _coerce_book_shares(state["holdings"])
    input_path = os.path.join(run_dir, "holdings.json")
    if os.path.exists(input_path):
        try:
            with open(input_path, "r", encoding="utf-8") as handle:
                return _coerce_book_shares(json.load(handle))
        except (OSError, ValueError, TypeError):
            return None
    return None


def _archived_voided_ticket(run_dir: str) -> Tuple[bool, set]:
    """`(whole_ticket_voided, voided_symbols)` from the `VT2`/`VT4` marker files.

    Same markers and same fail-closed reading as `scripts/live_preflight.py`
    (`VOIDED_TICKET_MARKERS` / `_read_voided_ticket_info`): a marker without a parsable
    `voided_symbols` key voids the WHOLE round. A voided leg never executed, so its share
    count did not change on that session -- the backtrace carries it forward instead of
    dating a batch start on a book the round did not trade.
    """
    for marker in VOIDED_TICKET_MARKERS:
        marker_path = os.path.join(run_dir, marker)
        if not os.path.exists(marker_path):
            continue
        try:
            with open(marker_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, TypeError):
            return True, set()
        if not isinstance(payload, dict) or "voided_symbols" not in payload:
            return True, set()
        raw = payload.get("voided_symbols")
        if isinstance(raw, dict):
            values = list(raw.keys())
        elif isinstance(raw, list):
            values = raw
        else:
            values = []
        return False, {str(value).strip().upper() for value in values}
    return False, set()


def _archived_dir_carries_book(run_dir: str) -> bool:
    """True when `run_dir` carries at least one book source `_read_archived_book` can read.

    Applies to BOTH shapes `_iter_archived_run_dirs` walks: a DATE dir (`<date>/`) and an
    INSTANCE dir (`<date>/<HHMMSS>/`). Either is a round worth walking only when it holds a
    book: `post_holdings.json`, `holdings.json`, or an `account_state.json` whose top-level
    `holdings` key is a JSON object.

    WHY THIS GUARD EXISTS (2026-12-09 failure): a Stage-1-only snapshot dir (the web layer's
    `account_state.json` written BEFORE the trade, with NO `holdings` key and no delivered
    book) was yielded by `_iter_archived_run_dirs` on bare file EXISTENCE -- first for
    instance dirs, and for date dirs the same bare check survived a first pass at this fix.
    `_read_archived_book` then returned `None`, `resolve_current_batch_start_dates` set
    `archive_broken` and `break`-ed, and the whole walk aborted -- every still-pending symbol
    was mislabelled `归档不可读` and Stage 2 refused to ticket (`600660.SH` / `601919.SH`),
    collapsing the printed scan range from ~43 trading days to 7. Real Stage-1-only DATE
    dirs (`2026-11-01`, `2026-10-25`, `2026-10-23` in the 2026-12-08 archive) kept the walk
    aborting until this check was shared by both branches. Such a dir is not a corrupt book,
    it is simply not a book: skip it and keep walking. Do not "simplify" this back to
    `os.path.exists` / `os.path.isdir`.

    Skipping a DATE dir never skips its instance dirs: each instance is judged on its own by
    this same check.

    A CORRUPT `account_state.json` (unparsable, or unreadable) deliberately counts as
    PRESENT: the round is still yielded so `_read_archived_book` / the caller fail closed
    with `归档不可读` rather than silently skipping a book we could not verify. Only a
    MISSING state file, or one whose `holdings` is absent / `null` / not an object, is not
    a book.
    """
    if os.path.exists(os.path.join(run_dir, POST_HOLDINGS_FILENAME)):
        return True
    if os.path.exists(os.path.join(run_dir, "holdings.json")):
        return True
    state_path = os.path.join(run_dir, "account_state.json")
    if not os.path.exists(state_path):
        return False
    try:
        with open(state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError, TypeError):
        # Unparsable/unreadable snapshot: fail CLOSED downstream, never skip it here.
        return True
    return isinstance(state, dict) and isinstance(state.get("holdings"), dict)


def _iter_archived_run_dirs(output_dir: Optional[str], as_of_date: Optional[str]):
    """`(run_date, run_dir)` of archived rounds STRICTLY BEFORE `as_of_date`, newest first.

    Two layouts are recognised because both exist in this repo: the web archive
    `<root>/<strategy>/<universe>/<YYYY-MM-DD>/[<HHMMSS>/]` (`derive_session_root`, same
    layout `live_preflight.list_prior_state_candidates` walks) and the flat
    `<parent>/<YYYY-MM-DD>/` layout `resolve_holding_bars` scans. Instances inside one date
    dir are yielded newest-first; today's own run is never included.
    """
    if not output_dir or not as_of_date:
        return
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    instance_re = re.compile(r"^\d{6}$")
    roots: List[str] = []
    session_root = derive_session_root(output_dir)
    if session_root:
        roots.append(session_root)
    # `resolve_holding_bars` also treats the output dir ITSELF as a candidate archive root
    # (a run dir that holds dated subdirectories instead of being one); keep that shape so
    # a book archive is found whatever the operator's `--output-dir` looks like.
    absolute_output = os.path.abspath(str(output_dir))
    if absolute_output not in roots:
        roots.append(absolute_output)
    parent = os.path.dirname(absolute_output)
    if parent and parent not in roots:
        roots.append(parent)
    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            date_dirs = sorted(
                (
                    name
                    for name in os.listdir(root)
                    if date_re.match(name) and name < str(as_of_date)
                ),
                reverse=True,
            )
        except OSError:
            continue
        if not date_dirs:
            continue
        for run_date in date_dirs:
            date_dir = os.path.join(root, run_date)
            if not os.path.isdir(date_dir):
                continue
            # A date dir is a round only if it CARRIES A BOOK -- the SAME readability check
            # the instance loop below uses. Bare existence of `account_state.json` yielded
            # Stage-1-only date dirs (`2026-11-01`, `2026-10-25`, `2026-10-23` on
            # 2026-12-09) and aborted the whole walk via `归档不可读`. A corrupt book still
            # passes here and fails closed in `_read_archived_book`.
            if _archived_dir_carries_book(date_dir):
                yield run_date, date_dir
            try:
                instances = sorted(
                    (name for name in os.listdir(date_dir) if instance_re.match(name)),
                    reverse=True,
                )
            except OSError:
                instances = []
            for instance in instances:
                instance_dir = os.path.join(date_dir, instance)
                # Same rule per instance; a skipped DATE dir never skips its instances.
                if os.path.isdir(instance_dir) and _archived_dir_carries_book(
                    instance_dir
                ):
                    yield run_date, instance_dir
        return


def resolve_current_batch_start_dates(
    symbols: Iterable[str],
    output_dir: Optional[str],
    as_of_date: Optional[str],
) -> Dict[str, str]:
    """`{symbol: first session of the CURRENT holding batch}` -- 0 -> positive transition.

    Walks the archived delivered books newest-first ONCE for all symbols (one JSON read per
    round, not per symbol) and STOPS each symbol at the first round whose book shows a ZERO
    quantity or omits it (the delivered book is complete, so absent == flat). The earliest
    archived session after that boundary is the batch start. A symbol already flat in the
    newest archived round was opened by THIS round, so its batch start is `as_of_date`.

    FAIL-CLOSED (raises `BatchStartUndeterminedError`, naming EVERY affected symbol at
    once) in exactly two situations, because neither can produce an honest window:

      1. the archive is missing / unreadable / structurally unparsable;
      2. the walk reaches the OLDEST archived session while the symbol was positive in
         every one of them -- no 0 -> positive boundary exists, so "held since the archive
         began" is indistinguishable from a stale book.

    The cost-record date is never used as a substitute (see the block comment above).
    """
    clean_symbols: List[str] = []
    for symbol in symbols or []:
        text = str(symbol).strip()
        if text and text not in clean_symbols:
            clean_symbols.append(text)
    if not clean_symbols:
        return {}
    if not output_dir or not as_of_date:
        raise BatchStartUndeterminedError(
            {symbol: "归档不可读" for symbol in clean_symbols}, as_of_date, []
        )
    pending = set(clean_symbols)
    batch_start: Dict[str, str] = {}
    resolved: Dict[str, str] = {}
    sessions_seen: List[str] = []
    archive_broken = False
    for run_date, run_dir in _iter_archived_run_dirs(output_dir, as_of_date):
        if not pending:
            break
        if run_date not in sessions_seen:
            sessions_seen.append(run_date)
        whole_voided, voided_symbols = _archived_voided_ticket(run_dir)
        if whole_voided:
            # Whole ticket voided: the round traded nothing, so the book did not change.
            continue
        book = _read_archived_book(run_dir)
        if book is None:
            archive_broken = True
            break
        still_pending: set = set()
        for symbol in pending:
            if symbol.upper() in voided_symbols:
                # This leg's own ticket was voided: its quantity carried forward.
                still_pending.add(symbol)
                continue
            if float(book.get(symbol, 0.0) or 0.0) > 0.0:
                batch_start[symbol] = run_date
                still_pending.add(symbol)
            else:
                resolved[symbol] = batch_start.get(symbol) or str(as_of_date)
        pending = still_pending
    if not sessions_seen and not resolved:
        raise BatchStartUndeterminedError(
            {symbol: "归档不可读" for symbol in clean_symbols}, as_of_date, []
        )
    if archive_broken or pending:
        reason = "归档不可读" if archive_broken else "未找到零仓位边界"
        raise BatchStartUndeterminedError(
            {symbol: reason for symbol in sorted(pending)}, as_of_date, sessions_seen
        )
    return resolved


def resolve_current_batch_start_date(
    symbol: str,
    output_dir: Optional[str],
    as_of_date: Optional[str],
) -> str:
    """Single-symbol view of :func:`resolve_current_batch_start_dates`."""
    text = str(symbol).strip()
    return resolve_current_batch_start_dates([text], output_dir, as_of_date)[text]


def build_live_book_entry(
    cost: float,
    closes: Optional[pd.Series],
    batch_start_date: Optional[str] = None,
) -> Dict[str, float]:
    """`{"cost": cost, "peak": peak}` for ONE held leg -- the only place the window is cut.

    PEAK SEMANTICS (disclosed): a broker ledger has no "peak price" concept; the engine's
    trailing stop needs the highest close the position has traded through, reconstructed as
    the max close from the CURRENT BATCH's first session (`batch_start_date`, resolved from
    the archived books) to today. DISCLOSED LIMITS: a high printed before that batch began
    is deliberately not observable here (it belonged to an earlier position), and the window
    is only as good as the archive it came from.

    A missing close frame degrades to `cost` (no peak information -> the fixed-percent leg
    still works), and a call with NO batch start (a harness / direct caller -- the live path
    always resolves one or refuses to ticket) degrades to `max(cost, today's close)`.
    `peak` is deliberately NOT raised to `cost` when the window exists; that would invent a
    level the asset never printed (`annotate_lifecycle_state_with_cost_basis` keeps the same
    rule for `peak_price`).
    """
    today_close = (
        float(closes.iloc[-1]) if closes is not None and not closes.empty else None
    )
    window_start: Optional[pd.Timestamp] = None
    if batch_start_date:
        try:
            window_start = pd.Timestamp(batch_start_date)
        except (TypeError, ValueError):
            window_start = None
    peak: Optional[float] = None
    if window_start is not None and closes is not None and not closes.empty:
        try:
            window = closes.loc[closes.index >= window_start]
        except TypeError:  # tz-aware frame vs naive date: no window, use the fallback
            window = None
        if window is not None and not window.empty:
            peak = float(window.max())
    if peak is None or not np.isfinite(peak) or peak <= 0:
        peak = max(float(cost), today_close) if today_close is not None else float(cost)
    return {"cost": float(cost), "peak": float(peak)}


class BatchStartUndeterminedError(RuntimeError):
    """(2026-12-08) The CURRENT batch's first session could not be established.

    WHY THIS EXISTS (defect it closes): the trailing-stop `peak` window used to start at
    `entry_cost_basis_source_date` -- the date the cost ROW was recorded, which outlives a
    partial reduction or a re-entry and can sit before the current batch's real entry. The
    window then swallowed the PREVIOUS batch's high and armed the chandelier stop at a level
    this position never paid for. The window start now comes ONLY from the archived books
    (most recent 0 -> positive transition); when that transition cannot be established the
    run REFUSES to ticket instead of guessing from the cost date or today's close.

    Same reporting shape as `assert_operator_cost_basis_covers_held_book`: EVERY affected
    symbol is listed in one message with its own reason, plus the `as_of` date, the scanned
    archive range and the operator remedy. Raised before `generate_weights`, i.e. before any
    ticket/book artifact exists, and it propagates as a non-zero exit.
    """

    def __init__(
        self,
        reasons: Dict[str, str],
        as_of_date: Optional[str] = None,
        scanned: Optional[Sequence[str]] = None,
    ) -> None:
        self.reasons = dict(reasons)
        self.as_of_date = str(as_of_date) if as_of_date else None
        self.scanned = tuple(scanned or ())
        if self.scanned:
            scanned_range = f"{self.scanned[-1]} .. {self.scanned[0]} ({len(self.scanned)} 个交易日)"
        else:
            scanned_range = "无（未找到可读的运行归档）"
        lines = [
            "[FATAL] 无法确定当前持仓批次的建仓日（峰值窗口起点）:",
            f"  as_of={self.as_of_date or '<unknown>'} 回溯范围={scanned_range}",
        ]
        for symbol, reason in self.reasons.items():
            lines.append(f"  - {symbol}: {reason}")
        lines.append(
            "  补救路径: 在交易页面重新录入该标的的持仓数量、建仓日期与加权成本 "
            "(entry_cost_basis / entry_cost_basis_source_date)。"
        )
        super().__init__("\n".join(lines))


class OperatorCostBasisRequiredError(RuntimeError):
    """(2026-12-08, `BASE_VERSION 3.0.0`) NO ticket may be produced without the cost.

    WHY THIS EXISTS (defect it closes): until `BASE_VERSION 3.0.0` the live path treated
    the operator's weighted fill cost as an OPTIONAL alternative to the decision-day
    reference price, and the run printed an `[INFO]` line and carried on whenever the
    numbers were missing. The blend engine now refuses to derive a stop anchor from a
    close the operator never paid (`pipeline/research/blend/blend_base.py` raises
    `ValueError: no operator cost basis for held symbol ...`), so continuing was a run
    whose stop ladder measured something nobody bought at.

    Two situations raise it, and both mean "refuse to issue a ticket", never "fall back
    to the reference price":

      1. a POSITION-CARRYING symbol has no positive finite `entry_cost_basis`;
      2. the env kill-switch `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` is set -- from
         2026-12-08 on, "disable the cost anchor" IS "refuse to ticket" (the anchor is a
         mandatory model input, not a presentation option).

    Cash-proxy legs (`BIL` / `511880` / `GC001`) and non-trading bookkeeping legs are
    never checked: they carry no stop ladder.
    """


def operator_cost_basis_kill_switch_active() -> bool:
    """True when `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` disables the anchor.

    (2026-12-08, `BASE_VERSION 3.0.0`) Kept as a separate predicate because the switch's
    MEANING changed: it no longer selects the reference-price behaviour (nothing does any
    more), it makes the run refuse to issue a ticket. Reading it through one named helper
    keeps "which environment variable turned this off" in a single place.
    """
    return _env_truthy(_DISABLE_OPERATOR_COST_BASIS_ENV)


def held_symbols_for_cost_basis(
    raw_holdings: Optional[Dict[str, Any]],
    cash_proxy: str = "BIL",
) -> Dict[str, float]:
    """`{symbol: raw ledger value}` for the positions that actually carry risk.

    ONLY genuinely held, non-cash legs are returned -- the caller must never hand the
    whole universe to `generate_weights` as a cost map (that would be an anchor demand
    for symbols with no position at all, and a `0.0`-weight symbol has no stop ladder).

    "Held" is the same predicate the run already uses everywhere else: a POSITIVE,
    finite ledger value. A `0` / `None` / negative entry is a bookkeeping remnant, not a
    position. Cash-proxy legs (`cash_proxy`, `BIL`, `511880`, `GC001`, i.e.
    `resolve_cash_proxy_target_symbols`) are excluded by construction: they are the
    risk-free sweep, never a stopped risk position.
    """
    if not isinstance(raw_holdings, dict):
        return {}
    cash_like = resolve_cash_proxy_target_symbols(raw_holdings.keys(), cash_proxy)
    held: Dict[str, float] = {}
    for raw_symbol, value in raw_holdings.items():
        if raw_symbol in cash_like:
            continue
        symbol = str(raw_symbol).strip()
        if not symbol or symbol.upper() == "CASH":
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if numeric > 0 and np.isfinite(numeric):
            held[symbol] = numeric
    return held


def _describe_held_position_for_error(
    ledger_value: float,
    last_price: Optional[float],
    portfolio_value: Optional[float],
) -> str:
    """One human-readable `持股 / 权重` clause for the fail-closed message.

    The ledger value is either a share count or a fractional weight (both are accepted by
    `resolve_holdings_weights_and_shares`), so the clause reports the reading it used and
    converts the OTHER one with the last close when a price is available. The numbers are
    diagnostics only -- nothing downstream consumes this string.
    """
    parts: List[str] = []
    price = float(last_price) if last_price and last_price > 0 else None
    nav = float(portfolio_value) if portfolio_value and portfolio_value > 0 else None
    # Same shape test the holdings resolver applies per item: `<= 1.0` and non-integral
    # means "the operator typed weights", anything else is a share count.
    is_weight = (ledger_value <= 1.0) and (not float(ledger_value).is_integer())
    if is_weight:
        parts.append(f"权重 {ledger_value:.4%}")
        if price and nav:
            parts.append(f"约 {int(round(ledger_value * nav / price))} 股")
    else:
        shares = int(round(ledger_value))
        parts.append(f"持仓 {shares} 股")
        if price and nav:
            parts.append(f"约 {shares * price / nav:.4%} NAV")
    if price:
        parts.append(f"最新收盘 {price:.4f}")
    return "，".join(parts)


def assert_operator_cost_basis_covers_held_book(
    held: Optional[Dict[str, float]],
    cost_basis: Optional[Dict[str, float]],
    *,
    last_prices: Optional[Dict[str, float]] = None,
    portfolio_value: Optional[float] = None,
) -> None:
    """FAIL CLOSED unless every HELD symbol has a positive finite operator cost.

    Called right before `generate_weights`: the engine (`BASE_VERSION 3.0.0`) raises at the
    anchor bar for exactly this population, so refusing here keeps the failure BEFORE any
    ticket artifact, and reports every missing symbol at once instead of the engine's
    first-bar/first-symbol abort.

    An EMPTY book is a valid state and injects nothing (no position => no anchor demand).
    """
    cleaned = _clean_entry_cost_basis(cost_basis)
    missing = sorted(
        symbol for symbol in (held or {}) if symbol not in cleaned
    )
    if not missing:
        return
    lines = [
        "[FATAL/COST BASIS] 拒绝出票：以下持仓标的缺少操作员加权成本 (entry_cost_basis)，"
        "引擎拒绝用参考价代替真实成本锚 (BASE_VERSION 3.0.0)：",
    ]
    for symbol in missing:
        lines.append(
            "  - "
            + symbol
            + ": "
            + _describe_held_position_for_error(
                float((held or {}).get(symbol) or 0.0),
                (last_prices or {}).get(symbol),
                portfolio_value,
            )
        )
    lines.append(
        "补救路径：在 web 页面「当前实盘持仓」表重新提交上述标的的加权成交成本 "
        "(`account_state.entry_cost_basis`)，然后重跑本轮。成本不再有参考价回落路径。"
    )
    raise OperatorCostBasisRequiredError("\n".join(lines))


def r1_derisk_enforcement_enabled(requested: Optional[bool] = None) -> bool:
    """Whether the `R1` intraday de-risk may scale BUY increments (default OFF).

    Third instance of the same two-gate shape (`AT7` P3, user-approved
    2026-11-09), and the precedence is: **env kill-switch > CLI flag > OFF**.

      * `LIVETRADING_DISABLE_R1_DERISK=1` wins over everything -- even over an
        explicit `--enforce-r1-derisk`, so an operator can neutralise a persisted
        invocation without editing it;
      * otherwise the CLI request decides, and `None`/`False` both mean OFF.

    Nothing else in the run reads this: the caller passes the boolean down to the
    one sizing call site (`apply_r1_intraday_derisk`), there is no module state.
    """
    if _env_truthy(_DISABLE_R1_DERISK_ENV):
        return False
    return bool(requested)


def resolve_r1_derisk_target(
    target_series: pd.Series,
    current_series: pd.Series,
    cash_proxy: str,
    *,
    enforced: bool,
    r1_multiplier: Optional[float],
) -> Tuple[pd.Series, bool]:
    """Return `(target_series_after, applied)` for the `AT7` P3 de-risk gate. Pure; no I/O.

    The ONE place the enforcement predicate lives, so a wiring regression (wrong
    flag, wrong series, dropped block) is testable instead of hidden inside
    `main()`. `applied` is `False` -- and the caller's OWN object is returned
    unchanged, not a copy -- unless enforcement was granted AND there is a real
    de-risking multiplier (`< 1.0`); `>= 1.0`, `None` and a non-finite value are
    all no-ops, exactly as in `common.r1_derisk_report.apply_r1_intraday_derisk`.
    Multiplying by a missing multiplier is never "assume 1.0".
    """
    if not enforced or r1_multiplier is None or not float(r1_multiplier) < 1.0:
        return target_series, False
    return (
        apply_r1_intraday_derisk(target_series, current_series, cash_proxy, r1_multiplier),
        True,
    )


def assess_stale_input_lot(
    *,
    current_shares: float,
    model_target: float,
    is_holding: bool,
    lifecycle_action: str,
    enforce: bool = False,
    price: float = 0.0,
) -> Dict[str, Any]:
    """Classify one row as a stale input lot and decide what (if anything) to do.

    INVARIANT (D6): ``current_shares > 0 ∧ model_target == 0 ∧ not is_holding``
    => ``detected`` is True.  Note `model_target` is the RAW strategy target captured
    before the lifecycle machine runs: on the inertia path the machine rewrites the
    target to `state.current_weight` (the residual's own weight), which is precisely why
    the pre-lifecycle value is the only honest witness of "the model wants none of this".

    SCOPE INVARIANT (review finding 1, required): this helper may ONLY be asked about
    rows the lifecycle did NOT already decide to liquidate.  The phantom-lot shape is
    always *"state FLAT/COOLDOWN + a HOLD row"* -- it is never a lifecycle-emitted
    SELL.  The risk-exit paths in ``common/position_lifecycle.py`` (hard stop / ATR
    trailing stop / Tier-3 emergency halt / normal exit confirmation) all set
    ``state = COOLDOWN`` *before* returning the ``SELL``, so after the call
    ``state.is_holding()`` is False and ``current_shares > 0`` -- shape-identical to a
    residual lot.  Feeding such a row in here used to append the stale-lot sentence
    ("惰性阈值会永久挡住清出，未启用 --liquidate-stale-input-lots 故本行不下单") to a row that
    *does* place an order, and under ``--liquidate-stale-input-lots`` it prefixed the
    exit reason with `STALE_LOT_REASON`, so anyone grepping the badge to reconcile
    residual-lot cleanups also matched stop-loss / circuit-breaker exits and real risk
    events became unsearchable.  ``lifecycle_action`` is therefore REQUIRED and a
    liquidation event is rejected loudly instead of being silently mislabelled.

    Returns a dict that is BOTH the audit annotation and (when enforced) the order
    instruction, so the caller cannot annotate one thing and trade another::

        {"detected": bool, "enforced": bool, "badge": "STALE_LOT_LIQUIDATION",
         "shares": int, "model_target": float,
         "action": "SELL"|None, "target_shares": int|None, "delta_shares": int|None,
         "trade_value": float|None, "reason": str|None}

    Detection alone never changes an order: `enforced` is False and `action` is None.
    """
    if is_liquidation_event(lifecycle_action):
        raise ValueError(
            "assess_stale_input_lot() must never be applied to a row the lifecycle already "
            f"decided to liquidate (lifecycle_action={lifecycle_action!r}). A lifecycle SELL "
            "is a real risk event (stop-loss / trailing stop / circuit breaker / confirmed "
            "exit) and must keep its own reason verbatim; the phantom-lot shape is always a "
            "HOLD row in a non-holding state. Gate the call site with "
            "common.position_lifecycle.is_liquidation_event() first."
        )
    shares = int(round(float(current_shares or 0.0)))
    target = float(model_target or 0.0)
    detected = bool(shares > 0 and not is_holding and target <= 1e-6)
    enforced = bool(detected and enforce)
    if not detected:
        return {
            "detected": False,
            "enforced": False,
            "badge": STALE_LOT_LIQUIDATION_BADGE,
            "shares": max(0, shares),
            "model_target": target,
            "action": None,
            "target_shares": None,
            "delta_shares": None,
            "trade_value": None,
            "reason": None,
        }
    px = float(price or 0.0)
    if enforced:
        reason = (
            f"{STALE_LOT_REASON} [{STALE_LOT_LIQUIDATION_BADGE}: 卖出 {shares} 股"
            f"（模型目标 0，生命周期非持仓）]"
        )
    else:
        reason = (
            f"[残仓告警 {STALE_LOT_LIQUIDATION_BADGE}: 输入账本仍有 {shares} 股，"
            f"而模型目标为 0 且生命周期非持仓；惰性阈值会永久挡住清出，"
            f"未启用 --liquidate-stale-input-lots 故本行不下单]"
        )
    return {
        "detected": True,
        "enforced": enforced,
        "badge": STALE_LOT_LIQUIDATION_BADGE,
        "shares": shares,
        "model_target": target,
        "action": "SELL" if enforced else None,
        "target_shares": 0 if enforced else None,
        "delta_shares": -shares if enforced else None,
        "trade_value": (-shares * px) if enforced else None,
        "reason": reason,
    }


def market_value_weight(quantity: float, price: float, portfolio_value: float) -> float:
    """`quantity * price / portfolio_value`, 0.0 when either denominator is unusable."""
    try:
        q = float(quantity or 0.0)
        p = float(price or 0.0)
        pv = float(portfolio_value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if pv <= 0 or p <= 0:
        return 0.0
    return (q * p) / pv


#: (D2-a, 2026-11-30) Threshold above which one whole lot is such a coarse quantum that
#: the `delivery_note` prose is appended.  5% of NAV is the point where "1 lot or 2 lots"
#: is the only choice an operator has, so the gap between the model target and the
#: delivered weight is material rather than cosmetic.
LOT_WEIGHT_DISCLOSURE_NOTE_THRESHOLD = 0.05
LOT_WEIGHT_DISCLOSURE_WEIGHT_DECIMALS = 6
LOT_WEIGHT_DISCLOSURE_PCT_DECIMALS = 2


def lot_rounding_disclosure(
    *,
    lot_size: int,
    price: float,
    portfolio_value: float,
    target_weight: float,
) -> Dict[str, Any]:
    """Per-row whole-lot granularity disclosure (D2-a): audit keys ONLY.

    Quantifies the 2026-11-30 delivery shortfall: with a 200k RMB account and a
    `163.27` A-share, one lot (100 shares) is 16,327 RMB = 8.14% of NAV, so a 13.81%
    model target (169.68 shares) can only be delivered as 8.14% (1 lot) or 16.28%
    (2 lots).  The ticket's `delivered_equity_sum` vs `post_lifecycle_equity_sum`
    gap of ~7.4pp was almost entirely this quantum, with nothing on the row saying so.

    Returns the additive keys merged into `detail_reason.lot_rounding`:
      * `min_expressible_weight` -- `lot_size * price / NAV` (6 dp);
      * `lot_weight_pct_nav`      -- the same number as a percentage (2 dp);
      * `delivery_note`           -- Chinese prose, ONLY when that weight exceeds
        `LOT_WEIGHT_DISCLOSURE_NOTE_THRESHOLD` AND a positive `target_weight` was
        requested (a flat/HOLD row has nothing to deliver, so no note).

    `price` / `portfolio_value` must be the SAME values the share count was computed
    from (the caller passes the row loop's `price` and `args.portfolio_value`).
    Pure arithmetic; no order field is read back from the result.
    """
    try:
        lot = max(1, int(lot_size or 1))
        p = float(price or 0.0)
        pv = float(portfolio_value or 0.0)
        tw = float(target_weight or 0.0)
    except (TypeError, ValueError):
        return {}
    if not (np.isfinite(p) and np.isfinite(pv) and np.isfinite(tw)) or p <= 0.0 or pv <= 0.0:
        return {}

    min_expressible = (lot * p) / pv
    out: Dict[str, Any] = {
        "min_expressible_weight": round(min_expressible, LOT_WEIGHT_DISCLOSURE_WEIGHT_DECIMALS),
        "lot_weight_pct_nav": round(
            min_expressible * 100.0, LOT_WEIGHT_DISCLOSURE_PCT_DECIMALS
        ),
    }
    if min_expressible > LOT_WEIGHT_DISCLOSURE_NOTE_THRESHOLD and tw > 0.0:
        # The two whole-lot quantities that bracket the model's requested weight. `+1e-9`
        # so an exact multiple (2.0 lots) reports 2 vs 3 rather than 1 vs 2.
        lower_lots = max(0, int(np.floor(tw / min_expressible + 1e-9)))
        lower_w = lower_lots * min_expressible
        upper_w = (lower_lots + 1) * min_expressible
        out["delivery_note"] = (
            f"该名单手可表达权重 {min_expressible * 100.0:.2f}%"
            f"（模型目标 {tw * 100.0:.2f}%），"
            f"实际只能取 {lower_w * 100.0:.2f}%({lower_lots}手) "
            f"或 {upper_w * 100.0:.2f}%({lower_lots + 1}手)"
        )
    return out


def round_buy_shares_to_lot(
    raw_shares: float, lot_size: int, nearest: bool = False
) -> int:
    """Whole-lot quantity for a BUY leg (D2-b: this is the ONLY place the mode is applied).

    `nearest=False` (default) reproduces the pre-D2-b expression byte-for-byte:
    `int(np.floor(raw / lot) * lot)`. `nearest=True` rounds HALF-UP to the closest lot
    (`+0.5` then floor -- Python's `round` is banker's rounding, which would turn 150
    shares of a 100-share lot into 100).

    Sells never come through here: `round_sell_shares_to_lot` keeps the existing CEIL.
    """
    lot = max(1, int(lot_size or 1))
    try:
        raw = float(raw_shares or 0.0)
    except (TypeError, ValueError):
        return 0
    if not np.isfinite(raw) or raw <= 0.0:
        return 0
    if nearest:
        return int(np.floor(raw / lot + 0.5)) * lot
    return int(np.floor(raw / lot) * lot)


def round_sell_shares_to_lot(raw_sell_shares: float, lot_size: int) -> int:
    """Whole-lot quantity for a SELL leg: CEIL, deliberately NOT changed by D2-b.

    A reduction rounds UP so the order never leaves a residual sub-lot behind, which is
    the documented, intentional divergence from the backtest's floor
    (`common/allocation_backtester.py::_lot_round`, see `docs/version.md`).
    """
    lot = max(1, int(lot_size or 1))
    try:
        raw = abs(float(raw_sell_shares or 0.0))
    except (TypeError, ValueError):
        return 0
    if not np.isfinite(raw):
        return 0
    return int(np.ceil(raw / lot) * lot)


def apply_market_value_cap(
    row: Dict[str, Any],
    *,
    portfolio_value: float,
    max_weight: float = DEFAULT_MAX_SINGLE_POSITION,
    lot_size: int = 100,
    enforce: bool = False,
    tolerance: float = 1e-6,
) -> Dict[str, Any]:
    """Flag (and, when enforced, clamp) one ticket row against the DELIVERED MV cap.

    D7 (2026-10-29 incident): `blend_base.py` clamps the model's raw weight, and lot
    rounding afterwards pushes the delivered `target_shares * price / portfolio_value`
    over the cap (observed 20.28% / 20.01%).  This is the only place that sees the
    post-rounding quantity, so the check must live here.

    Behaviour:
      * ALWAYS (warn-only mode included): compute `mv_weight`, store it in
        `detail_reason["mv_cap"]`, and append a `MV_CAP` badge to `reason` /
        `summary_reason` when the cap is breached -- a breach can never be silent;
      * ONLY with `enforce=True`: for a row that still BUYS (`delta_shares > 0`), reduce
        the delta to whole lots so the delivered weight is at or below the cap, then
        recompute `target_shares` / `trade_value` / `target_weight` / `delta_weight`.
        A row that is already above the cap without trading (a HOLD of legacy drift) is
        annotated but never sold down here -- this guard is not an exit rule.

    Disclosed limitation: clamping to WHOLE lots means the post-clamp weight is usually
    slightly BELOW the cap, not exactly at it (e.g. 20.28% -> 17.75% for a 100-share lot
    at 25.35).  Trading a fractional lot to hit 20.00% exactly is not possible.

    The row is mutated in place AND returned (callers use the return value).
    """
    price = float(row.get("price") or 0.0)
    pv = float(portfolio_value or 0.0)
    cap = float(max_weight or 0.0)
    if price <= 0 or pv <= 0 or cap <= 0:
        return row

    target_shares = float(row.get("target_shares") or 0)
    current_shares = float(row.get("current_shares") or 0)
    delta_shares = float(row.get("delta_shares") or 0)
    mv_before = market_value_weight(target_shares, price, pv)
    breached = bool(mv_before > cap + tolerance)
    block: Dict[str, Any] = {
        "market_value_weight": round(mv_before, 6),
        "cap": cap,
        "breached": breached,
        "enforced": False,
        "clamped": False,
    }
    detail = row.get("detail_reason")
    if isinstance(detail, dict):
        detail["mv_cap"] = block

    if not breached:
        return row

    clamped = False
    if enforce and delta_shares > 0:
        lot = max(1, int(lot_size or 1))
        # Whole-lot ceiling for the TOTAL target quantity at the cap.
        cap_shares = np.floor((cap * pv) / price / lot) * lot
        allowed_delta = np.floor((cap_shares - current_shares) / lot) * lot
        new_delta = int(max(0, allowed_delta))
        if new_delta < int(delta_shares):
            row["delta_shares"] = new_delta
            row["shares"] = abs(new_delta)
            row["target_shares"] = int(round(current_shares + new_delta))
            row["trade_value"] = new_delta * price
            row["trade_value_rmb"] = row["trade_value"]
            row["target_weight"] = market_value_weight(row["target_shares"], price, pv)
            row["delta_weight"] = row["target_weight"] - float(row.get("current_weight") or 0.0)
            clamped = True
            block["pre_clamp_market_value_weight"] = round(mv_before, 6)
            block["post_clamp_market_value_weight"] = round(row["target_weight"], 6)
            block["clamped_delta_shares"] = new_delta
            if isinstance(detail, dict):
                if isinstance(detail.get("lot_rounding"), dict):
                    detail["lot_rounding"]["shares"] = new_delta
                if isinstance(detail.get("inertia_check"), dict):
                    detail["inertia_check"]["delta_weight"] = round(row["delta_weight"], 4)

    block["clamped"] = clamped
    block["enforced"] = bool(enforce)
    if clamped:
        _cap_tail = f"，已按整手回收至 {block['post_clamp_market_value_weight']:.2%}"
    elif enforce:
        _cap_tail = "，本行无买入增量可回收（非加仓），仅标注"
    else:
        _cap_tail = "，未启用 --enforce-mv-cap 故不改单"
    badge_note = (
        f"[市值权重超限 {MV_CAP_BADGE}: 交付市值权重 {mv_before:.2%} > 上限 {cap:.2%}{_cap_tail}]"
    )
    for key in ("reason", "summary_reason"):
        text = str(row.get(key) or "")
        if MV_CAP_BADGE not in text:
            row[key] = f"{text} {badge_note}".strip()
    return row


# ---------------------------------------------------------------------------
# (D4, evidence `runs/2026-11-09/204956`) Delivered-weight accounting
# ---------------------------------------------------------------------------
#
# THE DEFECT THIS CLOSES.  A ticket row states a MODEL target weight (`target_weight`)
# and a WHOLE-LOT quantity (`target_shares`) that cannot express it, and nothing bridged
# the two:
#
#   * 600660.SH: `target_weight = 0.2`, `detail_reason.lot_rounding.target_shares_raw =
#     299.04`, `shares = 200` -> the row delivers `200 * 56.62 / NAV = 17.17%`, but the
#     ticket still printed "目标: 20.0%" and `account_state.lifecycle_states` persisted
#     `current_weight = 0.2`.  The next round's inertia filter / min-entry filter /
#     single-name cap therefore all compared against a weight the book can never hold.
#   * the whole ticket summed to `Σ target_weight = 1.028337` (BIL row included) while
#     `Σ current_weight = 1.000000` -- i.e. the generated book claimed 102.8% of NAV.
#   * 601919.SH breached the 20% delivered cap (`market_value_weight = 0.211865`) and the
#     breach existed ONLY inside `detail_reason.mv_cap`; the operator had to open the JSON
#     to find it.
#
# THE CONTRACT (three additive fields, no existing meaning changed):
#   * `target_weight_model`    -- the row's target coordinate AFTER the Stage-1 intraday
#                                 gate and the vol cap, AFTER `step_position_lifecycle` /
#                                 the min-entry filter, and BEFORE lot rounding (audit
#                                 only; divide by `equity_scale_factor` to recover the
#                                 pre-cap value).
#   * `target_weight_effective`-- `target_shares * price / NAV`, i.e. what the ticket
#                                 actually delivers; the cash-proxy row carries the NAV
#                                 RESIDUAL (`1 - Σ equity effective`), which is the only
#                                 honest weight a placeholder row with no share quantity
#                                 can have.
#   * ticket top level: `weights_normalized` / `weight_normalization_factor` /
#     `target_weight_sum` / `target_weight_sum_model` / `rounding_rebalanced` /
#     `mv_cap_breaches`.
#     NOTE (2026-11-12 defect B): `target_weight_sum_model` is `normalize_model_target_weights`'
#     Σ over the legs it may rewrite (BUY rows + cash proxy) at the pre-normalization,
#     pre-lot-rounding instant -- NOT the sum of the whole model book.
# `target_weight` itself keeps its pre-D4 meaning (the model/clamped target that sizing
# used), because archived readers and the live UI consume it.
WEIGHT_BUDGET_TOLERANCE = 1e-9
TARGET_WEIGHT_EFFECTIVE_DECIMALS = 8

# ---------------------------------------------------------------------------------------
# (LV18 wiring, 2026-11-12) STAGE-1 BARROSO VOLATILITY SCALING -> CAP ON THE EQUITY BUDGET
#
# `scripts/check_live_portfolio_health.py::evaluate_realized_volatility` has always computed
# `vol_scaling_factor = clip(target_vol / realized_vol_21d)` (Barroso & Santa-Clara 2015,
# target_vol = 0.12), printed it three times and archived it -- but `docs/development_plan.md`
# LV18 registered that it had NO downstream consumer: the number was presented as an applied
# risk action while nothing in Stage 2 was sized by it.
#
# WHY `cap` AND NOT A SECOND MULTIPLICATION (the load-bearing decision):
#   `BaseBlendAllocationStrategy` already applies its OWN Garman-Klass target-vol scaling
#   (`blend_enable_vol_targeting` / `blend_target_vol = 0.12`) to the portfolio, which is why
#   the model's own equity target on 2026-11-11 was 46.3% instead of a fully invested book.
#   Multiplying the two independent estimates of "how much risk to take" (archived 11-11:
#   model equity 0.463, Stage-1 factor 0.370) would ask the book to hold only
#   0.463 * 0.370 = 0.171 of NAV -- i.e. cut risk twice for the same observation of elevated
#   volatility. Stage-1's factor is therefore wired as a CEILING the book may not exceed:
#       equity_budget = min(model_equity_sum, vol_scaling_factor)
#   The strategy's own vol targeting stays the primary sizing engine; Stage-1 can only make
#   the book LESS aggressive, never more. See docs/version.md (2026-11-12 entry, §LV18).
PORTFOLIO_VOL_OVERLAY_MODE_CAP = "cap"
PORTFOLIO_VOL_OVERLAY_MODE_OFF = "off"
PORTFOLIO_VOL_OVERLAY_MODES: Tuple[str, ...] = (
    PORTFOLIO_VOL_OVERLAY_MODE_CAP,
    PORTFOLIO_VOL_OVERLAY_MODE_OFF,
)
#: Allowlist (deliberate): the overlay is wired for `chan_four_state_blend` ONLY, declared in
#: `pipeline/research_strategy/strategies_config.json` under the prefixed keys
#: `cfsb_portfolio_vol_overlay_enabled` / `cfsb_portfolio_vol_overlay_mode`. AGENTS.md is
#: explicit that blend sub-strategy/state resolution must use the strategy-PREFIXED key and
#: never a bare name that can collide with a global `StrategyConfig` field (the 2026-10-21
#: `wq_alpha_id` incident), so the resolver below only reads prefixed spellings.
PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS: Tuple[str, ...] = ("chan_four_state_blend",)
#: Reason code for "Stage-1 worked but produced no MEASURED factor" (short history / stale
#: intraday window). A missing factor must NEVER be read as 1.0x -- that would silently
#: re-enable full risk exactly when the risk input is unknown.
VOL_OVERLAY_UNAVAILABLE_REASON = "vol_unavailable"
#: (LV18 item 2, 2026-11-12) DELIVERY-SHORTFALL GUARDRAIL. The ceiling is expressed in
#: continuous weight space, but the ticket can only deliver whole LOTS. A tiny ceiling
#: (e.g. factor 0.037 on a ~200k account) can round down to almost nothing: the measured
#: replay delivered 0.48% of NAV against a 3.70% ceiling -- 87% of the intended de-risking
#: silently failed to reach the market. Anything below this delivered/capped ratio is
#: reported (`delivery_shortfall`, `vol_overlay_delivery_ok=false`) and printed as a WARN.
#: The guard NEVER enlarges weights and NEVER skips lot rounding to close the gap: the fix
#: is for an operator to see the shortfall, not for the runner to invent exposure.
VOL_OVERLAY_DELIVERY_SHORTFALL_RATIO = 0.5
#: (2026-11-12 defect B) LIFECYCLE-ATTRITION GUARDRAIL. The ceiling is measured on the
#: target VECTOR, but the ticket only carries rows that SURVIVED `step_position_lifecycle`
#: (PENDING_ENTRY confirmation, exit-confirming, inertia/tenure blocks) plus the 5% /
#: minimum-entry filter. On the archived `2026-11-12/162857` ticket that pass removed
#: 12.85pp of a 38.94pp cap (33%) before lot rounding even started, yet the old
#: `delivery_shortfall_ratio` divided by the CAP (`0.2507/0.3894 = 0.64`) and stayed quiet:
#: a third of the de-risking could vanish without a single WARN. This ratio is
#: `post_lifecycle / capped` and WARNS below the threshold (default 0.8, i.e. more than
#: one fifth of the ceiling lost before lots). Report-only, exactly like the delivery leg.
VOL_OVERLAY_LIFECYCLE_SHORTFALL_RATIO = 0.8
#: Reason code stamped into the audit block when a Stage-1 circuit breaker has ALREADY
#: zeroed the risk book before the ceiling is evaluated. Without it the audit reads
#: "capped_equity_sum=0, binding=false" and could be mistaken for the vol cap clearing the
#: book (it did not -- it had nothing left to cap).
VOL_OVERLAY_SUPERSEDED_BY_CIRCUIT_BREAKER = "circuit_breaker_tier3"

# ---------------------------------------------------------------------------------------
# (2026-11-16) VOL CEILING *SCOPE* -- a switch, NOT a default flip
#
# MEASURED (offline ablation `scripts/run_vol_ceiling_ablation.py`, results archived in
# `backtests_research/20261116_131625_volscope_ablation/`, 2022-04..2026-11): the status-quo
# Stage-1 scope compares a CROSS-SECTIONAL MEDIAN of single-name vols (2026-11-16: 0.3033)
# against a PORTFOLIO target (0.12). It binds on 100% of trading days, cutting CAGR
# 14.19% -> 6.04% while Sharpe only moved 1.173 -> 1.128 -- and the paired block-bootstrap
# 95% CI on the B-A Sharpe difference is [-0.175, +0.162], i.e. the improvement is NOT
# significant. A portfolio-scoped cap (sqrt(w' Σ w), 63d or 21d covariance) binds on 17%
# of days with CAGR 13.16% / Sharpe 1.129.
#
# VERDICT: INCONCLUSIVE (the documented decision rule requires the CI to exclude 0). So the
# DEFAULT MUST NOT CHANGE without a human decision: `stage1` stays the default and reproduces
# today's orders bit-for-bit. `portfolio` is OPT-IN via the strategy-PREFIXED key
# `cfsb_vol_ceiling_scope` (AGENTS.md: never a bare name -- the 2026-10-21 `wq_alpha_id`
# collision) or the `--vol-ceiling-scope` CLI override. Gated behind the SAME
# `PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS` allowlist as the overlay itself.
VOL_CEILING_SCOPE_PARAM = "cfsb_vol_ceiling_scope"
VOL_CEILING_SCOPE_STAGE1 = "stage1"
VOL_CEILING_SCOPE_PORTFOLIO = "portfolio"
VOL_CEILING_SCOPES: Tuple[str, ...] = (
    VOL_CEILING_SCOPE_STAGE1,
    VOL_CEILING_SCOPE_PORTFOLIO,
)
#: Reason code for "a scope spelling was declared/typed that is not in `VOL_CEILING_SCOPES`".
#: The effective scope degrades to the SAFE default (`stage1` = today's behaviour), and the
#: rejected spelling stays visible in `declared` + this reason -- never silently swallowed.
VOL_CEILING_SCOPE_UNKNOWN_REASON = "unknown_vol_ceiling_scope"
#: Reason code for "portfolio scope was requested but the covariance inputs were not usable".
#: There is NO cap in that case (the Stage-1 factor is used instead): an unmeasured portfolio
#: vol is not a calm market, and inventing a factor from a partial window would silently
#: re-lever the book.
VOL_CEILING_SCOPE_FALLBACK_REASON = "portfolio_vol_unavailable"
#: Regime target vols and the breadth branch, copied from `blend_base.py:1557-1575` (the
#: strategy's OWN sizing engine) so the alternative scope is measured against the target the
#: backtest actually used: 0.24 when breadth >= 0.60 (bull branch), else 0.12.
VOL_CEILING_TARGET_BULL_VOL = 0.24
VOL_CEILING_TARGET_BASE_VOL = 0.12
VOL_CEILING_BREADTH_BULL_THRESHOLD = 0.60
#: Covariance windows for the portfolio-scoped factor. 21d feeds the factor; 63d is REPORTED
#: alongside (the ablation's primary arm used 63d, B21 was the 21d robustness check -- both
#: were statistically indistinguishable, so the faster-reacting 21d is the applied one).
VOL_CEILING_COV_SHORT_WINDOW = 21
VOL_CEILING_COV_LONG_WINDOW = 63
VOL_CEILING_TRADING_DAYS = 252

# ---------------------------------------------------------------------------------------
# (PLAN C, 2026-11-12) VOL CEILING -> FORCED DE-RISK OF ALREADY-EXITING POSITIONS
#
# MEASURED DEFECT (replay of 2026-11-09): `binding=true` did NOT mean "the book was reduced to
# the ceiling". The Stage-1 cap scales the TARGET VECTOR to 0.3995, but
# `step_position_lifecycle` then keeps holding a position that is already in an exit state --
# `000157.SZ` sat in `EXIT_CONFIRMING` (decision made, only the confirmation counters/tenure
# were still running) at 16.66% of NAV. The delivered book therefore summed to 0.5166,
# `ceiling_exceeded_by = 0.1172`, and the ONLY consequence was that audit number: an
# over-ceiling book was shipped with a note attached.
#
# THE FIX (this narrow slice, "plan C"): when the cap is BINDING and the post-lifecycle book
# is still more than `VOL_CEILING_FORCE_EXIT_MIN_OVERAGE` above the ceiling, forcibly flatten
# ONLY positions that ALREADY have an exit intent -- lifecycle state `PENDING_EXIT` or
# `EXIT_CONFIRMING` -- largest contribution first, until the book is back inside the ceiling.
# This is NOT a general de-risk: `HELD_ACTIVE` names are never forced out (that would be a
# silent strategy override dressed as risk management), and the three hard blocks below are
# absolute.
#
# WHITELIST (may be force-sold):
#   * an exit intent already recorded by the machine -- lifecycle state `PENDING_EXIT`, or
#     the structured `blocking_reason == EXIT_CONFIRMING` verdict (the six-state enum has no
#     `EXIT_CONFIRMING` state: an exit being confirmed is `PENDING_EXIT` + `HOLD_FILTERED` /
#     `EXIT_CONFIRMING`, which is exactly what 2026-11-09's row carried);
#   * actually held (`current_shares > 0`) and not already liquidating today;
#   * a usable price (`price > 0`, `price_stale == False`);
#   * China T+1 satisfied (`held_bars >= 1`). China's settlement rule is a BROKER constraint,
#     not a risk preference: a position bought today cannot be sold today no matter how
#     over-ceiling the book is.
# BLACKLIST (never force-sold, each recorded in `force_exit_skipped`):
#   * `t_plus_one`   -- today's buy (China, `held_bars < 1`), even inside an exit state;
#   * `no_exit_intent` -- `HELD_ACTIVE` / no lifecycle state / `MIN_ENTRY_THRESHOLD`-filtered
#     and any other held row the model has NOT decided to leave;
#   * `no_price`     -- halted / stale / placeholder price.
# The switch is `cfsb_portfolio_vol_ceiling_force_exits` (default True, strategy-PREFIXED per
# AGENTS.md so it can never collide with a global `StrategyConfig` field). With it OFF the
# ticket is byte-identical to 1.3.0: no `forced_exits`, no skip list, no extra stdout line.
VOL_CEILING_FORCE_EXIT_MIN_OVERAGE = 0.01
VOL_CEILING_FORCE_EXIT_REASON = "ceiling_enforced_pending_exit"
#: The six-state lifecycle machine has NO `EXIT_CONFIRMING` state -- an exit being confirmed
#: is `state=PENDING_EXIT` PLUS the structured verdict `blocking_reason=EXIT_CONFIRMING`
#: (`common/position_policy.py`: "one counted bar -> PENDING_EXIT + HOLD_FILTERED /
#: EXIT_CONFIRMING"). Both spellings therefore count as "already has an exit intent", and the
#: archived 2026-11-09 row (`000157.SZ`, HOLD_FILTERED / EXIT_CONFIRMING) is eligible through
#: the SECOND tuple -- reading only the state values would silently make the measured defect
#: unfixable.
VOL_CEILING_FORCE_EXIT_STATES: Tuple[str, ...] = (
    PositionState.PENDING_EXIT.value,
    "EXIT_CONFIRMING",
)
VOL_CEILING_FORCE_EXIT_BLOCKING_REASONS: Tuple[str, ...] = (
    BlockingReason.EXIT_CONFIRMING.value,
)
VOL_CEILING_FORCE_EXITS_PARAM = "cfsb_portfolio_vol_ceiling_force_exits"

#: (D5) Sidecar that makes "an EMPTY book" distinguishable from "no book". Written next to
#: `post_holdings.json` by this runner; read by `web/livetrading/storage.py`
#: (`post_holdings_meta_status`), which keeps the same filename constant.
POST_HOLDINGS_META_FILENAME = "post_holdings.meta.json"
POST_HOLDINGS_FILENAME = "post_holdings.json"

#: (NV10) `reason` values of `write_post_holdings_attestation` -- kept byte-identical to
#: `web/livetrading/storage.py`'s constants so a reader can switch on one vocabulary.
POST_HOLDINGS_REASON_OK = "post_holdings_meta_complete"
POST_HOLDINGS_REASON_WRITE_FAILED = "post_holdings_write_failed"


class PostHoldingsAttestationError(RuntimeError):
    """(NV10) The ticket was produced, but its post-trade book could not be attested.

    Raised at the very END of `main()` (after `account_state.json` is persisted) so the
    operator keeps the ticket AND the state, while the ROUND stops being reportable as
    successful: `web/livetrading` derives `deploy_status` from this process's exit code, and
    `check_live_run_integrity.py` reads the last `...Error:` line of stderr as the detail.

    WHY THIS EXISTS (defect): the write used to live in `try/except` blocks that printed
    `[WARN] Failed to write post_holdings.json` and carried on.  A round whose book was lost
    looked EXACTLY like a pre-D5 legacy round -- no sidecar -- so nothing could tell
    "this round lost its book" from "this round is old" (the 10 `POST_HOLDINGS_MISSING`
    findings measured on 2026-11-16 are all the latter).  Silent, and unfalsifiable.
    """


def _json_positive_symbol_count(book: Optional[Dict[str, Any]]) -> int:
    """Symbols in `book` with a POSITIVE integer share count (never raises)."""
    count = 0
    for value in (book or {}).values():
        try:
            if int(float(value)) > 0:
                count += 1
        except (TypeError, ValueError):
            continue
    return count


def _atomic_write_json_file(path: str, payload: Any) -> None:
    """Serialise to `<path>.tmp` then `os.replace` (same pattern as `_write_effective_params`).

    A reader can only ever observe the previous bytes or the complete new payload -- which is
    what makes "attestation last" meaningful: no half-written sidecar can be mistaken for an
    attestation, and no truncated book can replace a good one.
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp"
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


def post_holdings_attestation_gate(
    ticket_written: bool,
    write_result: Optional[Dict[str, Any]],
    *,
    out_json: str = "",
) -> Optional[str]:
    """(NV10) The FATAL message when a ticket exists without its attested book, else None.

    Extracted from `main()` so the rule is testable without running a whole strategy:
    `ticket_written and not write_result["written"]` is the ONLY condition that fails a
    round.  Everything else -- no ticket at all, an underivable book -- is reported through
    the result dict, never by inventing a failure.  This message is returned to `main()`,
    which raises it: the process then exits nonzero, and that exit code is what
    `web/livetrading` records as `deploy_status=FAILED` (this child never writes
    `summary.json::post_holdings_written`; the parent's `execution_service` does).
    """
    if not ticket_written:
        return None
    result = write_result or {}
    if result.get("written"):
        return None
    return (
        f"ticket written to {out_json or '<output_dir>'} but its post-trade book could not "
        f"be attested ({POST_HOLDINGS_FILENAME} + {POST_HOLDINGS_META_FILENAME}): "
        f"reason={result.get('reason')} error={result.get('error')} -- the next round must "
        "not seed from an un-attested book; re-run this round after fixing the write failure "
        "(a partial sidecar stays complete=false on purpose)"
    )


def write_post_holdings_attestation(
    output_dir: Optional[str],
    book: Optional[Dict[str, Any]],
    *,
    as_of_date: Any,
    run_mode: str = "live",
) -> Dict[str, Any]:
    """(NV10) Write `post_holdings.json` + `post_holdings.meta.json` as ONE fail-closed pair.

    ORDER IS THE CONTRACT. The sidecar is first written with `complete: false`, then the
    book, then `complete: true` LAST. A crash between the steps therefore leaves
    `post_holdings_meta_incomplete` (UNUSABLE) -- never the pre-D5 shape ("book present, no
    sidecar") that `classify_post_holdings_meta` deliberately treats as legacy-but-usable.

    Returns a result dict; NEVER raises on I/O (the caller decides to fail the round):
      {"written": bool, "book_written": bool, "meta_written": bool, "complete": bool,
       "reason": str, "n_symbols": int, "source": "ticket"|"replay",
       "book_path": str|None, "meta_path": str|None, "error": str|None}

    `book=None`/non-dict is reported as `ticket_without_target_shares`: an UNKNOWN book is
    not an empty one and must not be attested as complete.
    """
    result: Dict[str, Any] = {
        "written": False,
        "book_written": False,
        "meta_written": False,
        "complete": False,
        "reason": POST_HOLDINGS_REASON_WRITE_FAILED,
        "n_symbols": 0,
        "source": "replay" if str(run_mode) == "replay" else "ticket",
        "book_path": None,
        "meta_path": None,
        "error": None,
    }
    if not output_dir:
        result["reason"] = "output_dir_missing"
        return result
    if not isinstance(book, dict):
        result["reason"] = "ticket_without_target_shares"
        return result

    book_path = os.path.join(output_dir, POST_HOLDINGS_FILENAME)
    meta_path = os.path.join(output_dir, POST_HOLDINGS_META_FILENAME)
    n_symbols = _json_positive_symbol_count(book)
    result.update(book_path=book_path, meta_path=meta_path, n_symbols=n_symbols)

    def _meta(complete: bool, n: int, note: Optional[str] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "as_of": str(as_of_date),
            "complete": complete,
            "n_symbols": n,
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source": result["source"],
        }
        if note:
            payload["note"] = note
        return payload

    try:
        _atomic_write_json_file(
            meta_path,
            _meta(
                False,
                0,
                "pending: the book is being written (a crash here must read as INCOMPLETE, "
                "never as a legacy-but-usable book)",
            ),
        )
        result["meta_written"] = True
        _atomic_write_json_file(book_path, book)
        result["book_written"] = True
        _atomic_write_json_file(meta_path, _meta(True, n_symbols))
    except OSError as exc:
        result.update(
            written=False,
            complete=False,
            reason=POST_HOLDINGS_REASON_WRITE_FAILED,
            error=f"{type(exc).__name__}: {exc}",
        )
        return result

    result.update(written=True, complete=True, reason=POST_HOLDINGS_REASON_OK)
    return result


def _row_weight(row: Dict[str, Any], key: str = "target_weight") -> float:
    """`row[key]` as a finite float, 0.0 when absent/unusable (never NaN into JSON)."""
    try:
        value = float(row.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return value if np.isfinite(value) else 0.0


def _detail_block(row: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    """`row["detail_reason"][name]` as a mutable dict, created on demand; None if unusable."""
    detail = row.get("detail_reason")
    if not isinstance(detail, dict):
        return None
    block = detail.get(name)
    if not isinstance(block, dict):
        block = {}
        detail[name] = block
    return block


def stamp_cash_residual_inertia(
    detail_reason: Any, residual_delta_weight: float
) -> Optional[Dict[str, Any]]:
    """(D4, 2026-11-30) Re-stamp the CASH-PROXY row's `inertia_check` after reconciliation.

    `detail_reason["inertia_check"]` is built in the row loop from the MODEL's delta
    (`target_weight_model - current_weight`). The cash proxy is the ONE row whose target is
    rewritten afterwards: `main()` sets it to the ACTUAL residual
    (`initial cash - Σ equity trade_value`), and `delta_weight` / `trade_value` are updated
    on the frame. The nested audit block was left on the model number, so the archived BIL
    row claimed `delta_weight = 0.0049` while the ticket bought 11.85pp of cash
    (`0.1185` after the fix) -- an auditor reading only `detail_reason` saw a different
    order from the one printed.

    AUDIT ONLY: nothing reads this block back. It writes the new signed delta (4dp) plus
    `basis="cash_residual"` so the number is self-declaring, and deliberately leaves
    `triggered` on its MODEL verdict -- re-deriving it here would silently claim the
    inertia gate re-ran on a residual that is arithmetic, not a signal.

    Returns the mutated block (or `None` when the row carries no usable `inertia_check`).
    """
    if not isinstance(detail_reason, dict):
        return None
    block = detail_reason.get("inertia_check")
    if not isinstance(block, dict):
        return None
    try:
        delta = float(residual_delta_weight)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(delta):
        return None
    block["delta_weight"] = round(delta, 4)
    block["basis"] = "cash_residual"
    return block


def normalize_model_target_weights(
    rows: List[Dict[str, Any]],
    *,
    portfolio_value: float,
    cash_proxy: Optional[str] = None,
    lot_size_fn: Optional[Any] = None,
    tolerance: float = WEIGHT_BUDGET_TOLERANCE,
) -> Dict[str, Any]:
    """Scale the model's target weights down when the buy side sums above 100% (D4).

    Runs BEFORE the purchasing-power rescale and the delivered-cap pass, so every later
    stage (lot rounding, cash reconciliation, printing) sees a book that already fits
    inside one NAV.  Proportional: `factor = 1 / Σ`, where `Σ` counts ONLY the weights this
    function is allowed to rewrite: the BUY legs plus the cash-proxy placeholder.

    SCOPE (deliberate, load-bearing): a SELL / HOLD / CANCEL_PENDING row's TARGET is NEVER
    rescaled.  A ticket may not silently turn "sell 300" into "sell 280" (a different
    order), and a freeze/HOLD row's target is the position being carried -- rewriting it
    would break the "market closed => nothing was evaluated" invariant.  Those rows also
    cannot be rescaled in practice: with a stale price the carried weight can legitimately
    exceed 100% (`current_weight = 4.75` in the L2.23 freeze test), and normalizing it would
    manufacture a trade the model never asked for.  If the non-BUY rows keep the book above
    100%, `reconcile_delivered_weight_budget` reports `budget_ok = False` and WARNs instead
    of touching them.

    Pure arithmetic on plain dicts (no I/O, no globals) so it is unit-testable offline.
    Returns the audit summary that ends up at the ticket's top level.
    """
    lot_size_fn = lot_size_fn or resolve_lot_size
    pv = float(portfolio_value or 0.0)
    summary: Dict[str, Any] = {
        "weights_normalized": False,
        "weight_normalization_factor": 1.0,
        "target_weight_sum_model": 0.0,
        "weight_normalization_partial": False,
    }
    if pv <= 0 or not rows:
        return summary

    def _scalable(row: Dict[str, Any]) -> bool:
        if cash_proxy is not None and row.get("symbol") == cash_proxy:
            return True
        return str(row.get("action") or "").strip().upper() == "BUY"

    total = 0.0
    for r in rows:
        if _scalable(r):
            total += _row_weight(r)
    summary["target_weight_sum_model"] = round(total, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
    if not np.isfinite(total) or total <= 1.0 + tolerance:
        return summary

    factor = 1.0 / total
    summary["weights_normalized"] = True
    summary["weight_normalization_factor"] = round(factor, 10)

    for r in rows:
        if not _scalable(r):
            continue
        before = _row_weight(r)
        if before <= 0.0:
            continue
        r["target_weight"] = before * factor
        r["delta_weight"] = r["target_weight"] - _row_weight(r, "current_weight")
        block = _detail_block(r, "weight_budget")
        if block is not None:
            block["normalization_factor"] = summary["weight_normalization_factor"]
            block["target_weight_model"] = round(_row_weight(r, "target_weight_model") or before, 10)
        if cash_proxy is not None and r.get("symbol") == cash_proxy:
            continue
        price = _row_weight(r, "price")
        if price <= 0.0:
            continue
        lot = max(1, int(lot_size_fn(str(r.get("symbol") or "")) or 1))
        target_f = (r["target_weight"] * pv) / price
        new_target = int(np.floor(target_f / lot) * lot)
        new_delta = new_target - int(r.get("current_shares") or 0)
        if new_delta < 0:
            # The scaled target fell below what is already held.  Emitting a SELL was not
            # asked for by the model, so the row becomes a zero-quantity record instead of
            # an order in the opposite direction.
            new_delta = 0
            new_target = int(r.get("current_shares") or 0)
            summary["weight_normalization_partial"] = True
        r["target_shares"] = new_target
        r["delta_shares"] = new_delta
        r["shares"] = int(abs(new_delta))
        r["trade_value"] = new_delta * price
        r["trade_value_rmb"] = r["trade_value"]
        detail = r.get("detail_reason")
        if isinstance(detail, dict):
            if isinstance(detail.get("lot_rounding"), dict):
                detail["lot_rounding"]["shares"] = int(new_delta)
                detail["lot_rounding"]["target_shares_raw"] = round(target_f, 2)
            if isinstance(detail.get("inertia_check"), dict):
                detail["inertia_check"]["delta_weight"] = round(r["delta_weight"], 4)
    return summary


def _as_config_bool(value: Any, default: bool) -> bool:
    """Coerce a JSON/CLI-ish config value to bool, keeping string spellings honest.

    `bool("false")` is `True`, which would make a persisted `"cfsb_portfolio_vol_overlay_enabled":
    "false"` silently ENABLE a risk overlay. Config values here are JSON booleans in practice,
    but the coercion must not depend on that.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n"):
        return False
    return default


def resolve_portfolio_vol_overlay_params(
    strategy_key: Optional[str],
    params: Optional[Dict[str, Any]],
) -> Tuple[bool, str]:
    """Resolve `(enabled, mode)` for the Stage-1 volatility overlay.

    Gating order is deliberate:
      1. STRATEGY ALLOWLIST FIRST. Only `chan_four_state_blend` may carry the overlay; every
         other strategy resolves `(False, "off")` regardless of what its params say, so the
         50+ other strategies keep byte-identical behaviour (AGENTS.md: do not change the
         default behaviour of the rest of the fleet).
      2. Then the strategy-PREFIXED keys (`cfsb_portfolio_vol_overlay_enabled` / `_mode`),
         never a bare name -- `resolve_blend_param`'s final fallback is a bare
         `getattr(cfg, name)`, which is exactly the collision class the `wq_alpha_id` incident
         came from. Here the prefixed spelling is spelled out explicitly for this strategy.
      3. Default ENABLED (user requirement, 2026-11-12): a dump that predates the key must not
         silently revert the wiring to inert again.
    """
    if strategy_key not in PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS:
        return False, PORTFOLIO_VOL_OVERLAY_MODE_OFF
    p = params or {}
    enabled = _as_config_bool(p.get("cfsb_portfolio_vol_overlay_enabled"), True)
    mode = str(p.get("cfsb_portfolio_vol_overlay_mode") or PORTFOLIO_VOL_OVERLAY_MODE_CAP).strip().lower()
    if mode not in PORTFOLIO_VOL_OVERLAY_MODES:
        # Unknown spelling: fall back to the conservative-but-active `cap` (a ceiling can
        # only de-risk); never silently switch to "multiply" or "off".
        mode = PORTFOLIO_VOL_OVERLAY_MODE_CAP
    if mode == PORTFOLIO_VOL_OVERLAY_MODE_OFF:
        enabled = False
    return bool(enabled), mode


#: (2026-11-12 AT8 audit) The two config keys this overlay resolves. They were resolved here
#: and CONSUMED by `apply_portfolio_vol_overlay_for_strategy`, but never registered in
#: `effective_param_entries` -- so a ticket carrying `vol_overlay.applied = true` could not be
#: reproduced from its own `effective_params.json`: the snapshot held no overlay key at all,
#: and "why was a cap enabled on this round?" was answerable only by opening the dump.
VOL_OVERLAY_ENABLED_PARAM = "cfsb_portfolio_vol_overlay_enabled"
VOL_OVERLAY_MODE_PARAM = "cfsb_portfolio_vol_overlay_mode"


def resolve_vol_ceiling_scope(
    strategy_key: Optional[str],
    params: Optional[Dict[str, Any]],
    *,
    cli_value: Optional[str] = None,
    config_origin: str = SOURCE_DUMP,
) -> Dict[str, Any]:
    """Resolve WHICH volatility the ceiling is measured against: `(scope, source, declared)`.

    RESOLUTION ORDER (documented, and pinned by `test_vol_ceiling_scope.py`):
      1. STRATEGY ALLOWLIST FIRST -- the scope belongs to the same overlay, so a strategy off
         `PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS` reports `stage1` / `source=default` and its
         ticket never mentions a scope at all.
      2. `--vol-ceiling-scope` CLI value (source `override`) -- an operator pin outranks the
         dump, exactly like every other runner resolver.
      3. The strategy-PREFIXED dump key `cfsb_vol_ceiling_scope` (source = `config_origin`).
         A BARE `vol_ceiling_scope` / `portfolio_vol_ceiling_scope` spelling is IGNORED on
         purpose: `resolve_blend_param`'s final fallback is a bare `getattr(cfg, name)`, the
         exact collision class of the 2026-10-21 `wq_alpha_id` incident.
      4. Default `stage1` (source `default`) = today's behaviour, which the ablation did NOT
         justify changing (`decision.flip_recommended = false`).

    An UNKNOWN spelling (case/whitespace-insensitive) degrades to `stage1` and reports the
    rejection in `fallback_reason`; the raw spelling stays in `declared`, so a typo is
    readable rather than silent. Returns all keys always:

        {allowlisted, scope, declared, source, cli_override, fallback_reason}
    """
    allowlisted = strategy_key in PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS
    declared_raw = (params or {}).get(VOL_CEILING_SCOPE_PARAM)
    result: Dict[str, Any] = {
        "allowlisted": allowlisted,
        "scope": VOL_CEILING_SCOPE_STAGE1,
        "declared": declared_raw,
        "source": SOURCE_DEFAULT,
        "cli_override": False,
        "fallback_reason": None,
    }
    if not allowlisted:
        # The gate's own built-in default, not the dump's value (same honesty rule as
        # `resolve_portfolio_vol_overlay_provenance`).
        return result

    def _normalise(raw: Any) -> Optional[str]:
        if raw is None:
            return None
        text = str(raw).strip().lower()
        return text or None

    cli_norm = _normalise(cli_value)
    declared_norm = _normalise(declared_raw)
    if cli_norm is not None:
        result["cli_override"] = True
        result["source"] = SOURCE_OVERRIDE
        if cli_norm in VOL_CEILING_SCOPES:
            result["scope"] = cli_norm
        else:
            # argparse `choices` normally makes this unreachable; a programmatic caller can
            # still get here, and a typo must never disable the (default) stage1 cap.
            result["scope"] = VOL_CEILING_SCOPE_STAGE1
            result["fallback_reason"] = VOL_CEILING_SCOPE_UNKNOWN_REASON
        return result
    if declared_norm is not None:
        result["source"] = config_origin
        if declared_norm in VOL_CEILING_SCOPES:
            result["scope"] = declared_norm
        else:
            result["scope"] = VOL_CEILING_SCOPE_STAGE1
            result["fallback_reason"] = VOL_CEILING_SCOPE_UNKNOWN_REASON
        return result
    return result


def resolve_portfolio_vol_overlay_provenance(
    strategy_key: Optional[str],
    params: Optional[Dict[str, Any]],
    *,
    declared_params: Optional[Dict[str, Any]] = None,
    config_origin: str = SOURCE_DUMP,
    cli_override: bool = False,
) -> Dict[str, Any]:
    """`resolve_portfolio_vol_overlay_params` + WHERE each resolved value came from (AT8).

    Resolution itself is NOT re-implemented: the `(enabled, mode)` pair is taken from
    `resolve_portfolio_vol_overlay_params`, so the snapshot can never disagree with the run
    (allowlist-first, prefixed-only keys, unknown spelling -> `cap`, `off` -> disabled).

    `params` is what the resolver reads; `declared_params` (the caller's pre-mutation freeze)
    is what gets reported as `declared`. They coincide for these two keys -- nothing in this
    runner writes them back -- but keeping the two inputs separate makes that an explicit fact
    rather than an assumption.

    SOURCE LABELS use `common/effective_params.py`'s CLOSED vocabulary
    (`default` / `config` / `dump` / `override`), which has no `"allowlist"` member. A strategy
    OFF the allowlist therefore reports `default` for both keys: the effective value does not
    come from that strategy's params at all, it is the gate's own built-in default
    (`enabled=False`, `mode="off"`). `allowlisted=False` plus the echoed `declared_*` values
    make the "why" readable -- a dump that declares `enabled=True` still shows
    `declared=True / resolved=False / source=default`, i.e. declared-but-gated, never
    "the config turned it off".
    """
    declared_src: Dict[str, Any] = declared_params if declared_params is not None else (params or {})
    enabled, mode = resolve_portfolio_vol_overlay_params(strategy_key, params)
    allowlisted = strategy_key in PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS

    def _source(param_name: str) -> str:
        if not allowlisted:
            return SOURCE_DEFAULT
        if cli_override:
            return SOURCE_OVERRIDE
        return config_origin if param_name in declared_src else SOURCE_DEFAULT

    return {
        "enabled": enabled,
        "mode": mode,
        "allowlisted": allowlisted,
        "declared_enabled": declared_src.get(VOL_OVERLAY_ENABLED_PARAM),
        "declared_mode": declared_src.get(VOL_OVERLAY_MODE_PARAM),
        "enabled_source": _source(VOL_OVERLAY_ENABLED_PARAM),
        "mode_source": _source(VOL_OVERLAY_MODE_PARAM),
    }


def record_portfolio_vol_overlay_effective_params(
    entries: Dict[str, Dict[str, Any]],
    declared_params: Dict[str, Any],
    strategy_key: Optional[str],
    *,
    config_origin: str = SOURCE_DUMP,
    cli_override: bool = False,
) -> Dict[str, Any]:
    """Register the two overlay keys as provenance triples; returns the resolution.

    `entries` is the `{param_name: {declared, resolved, source}}` map that
    `build_effective_params` projects into `effective_params.json` -- no key cap and no
    de-duplication beyond plain dict assignment, so these two names are written exactly once
    (a later write for the same name would simply overwrite it, as for every other param).
    """
    provenance = resolve_portfolio_vol_overlay_provenance(
        strategy_key,
        declared_params,
        declared_params=declared_params,
        config_origin=config_origin,
        cli_override=cli_override,
    )
    entries[VOL_OVERLAY_ENABLED_PARAM] = param_entry(
        provenance["declared_enabled"],
        provenance["enabled"],
        provenance["enabled_source"],
    )
    entries[VOL_OVERLAY_MODE_PARAM] = param_entry(
        provenance["declared_mode"], provenance["mode"], provenance["mode_source"]
    )
    # (PLAN C) The forced-exit switch is part of the SAME overlay, so it is registered by the
    # same call: a ticket carrying `forced_exits` must be reproducible from its own snapshot.
    # A strategy OFF the allowlist records `False` / `source=default` for the same reason the
    # two keys above do -- the value does not come from that strategy's params at all.
    _declared_force = declared_params.get(VOL_CEILING_FORCE_EXITS_PARAM)
    _force_enabled = resolve_vol_ceiling_force_exits_enabled(strategy_key, declared_params)
    if strategy_key not in PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS:
        _force_source = SOURCE_DEFAULT
    elif cli_override:
        _force_source = SOURCE_OVERRIDE
    elif VOL_CEILING_FORCE_EXITS_PARAM in declared_params:
        _force_source = config_origin
    else:
        _force_source = SOURCE_DEFAULT
    entries[VOL_CEILING_FORCE_EXITS_PARAM] = param_entry(
        _declared_force, _force_enabled, _force_source
    )
    return provenance


def record_vol_ceiling_scope_effective_param(
    entries: Dict[str, Dict[str, Any]],
    declared_params: Dict[str, Any],
    params: Optional[Dict[str, Any]],
    strategy_key: Optional[str],
    *,
    cli_value: Optional[str] = None,
    config_origin: str = SOURCE_DUMP,
) -> Dict[str, Any]:
    """Register `cfsb_vol_ceiling_scope` as a provenance triple; returns the resolution.

    Same registration contract as `record_portfolio_vol_overlay_effective_params` (which owns
    the other overlay keys), kept as its own function so the scope can be resolved ONCE for
    the run -- `main()` stores the returned dict and hands `["scope"]` to
    `apply_portfolio_vol_overlay_for_strategy`, so the snapshot and the executed cap can never
    disagree. `params` is what the resolver reads, `declared_params` the pre-mutation freeze;
    they coincide for this key (nothing writes it back).
    """
    resolution = resolve_vol_ceiling_scope(
        strategy_key,
        params,
        cli_value=cli_value,
        config_origin=config_origin,
    )
    entries[VOL_CEILING_SCOPE_PARAM] = param_entry(
        declared_params.get(VOL_CEILING_SCOPE_PARAM),
        resolution["scope"],
        resolution["source"],
    )
    return resolution


def resolve_stage1_vol_inputs(health_report: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Read Stage-1's realized volatility / Barroso factor out of the health report.

    Accepts both shapes the report has carried: the nested `volatility_targeting` block and
    the duplicated top-level keys. A factor is only `available` when it is a FINITE POSITIVE
    number measured by Stage 1 -- `vol_degraded` / `vol_scaling_fallback` (the 2026-11-11 D7
    degradation path, where `realized_vol_21d` is NULL and the factor is a neutral 1.0x label
    rather than a measurement) is reported as `vol_unavailable`, never as "1.0x, nothing to
    see". The caller keeps the model weights untouched in that case.
    """
    report = health_report or {}
    nested = report.get("volatility_targeting")
    vt: Dict[str, Any] = nested if isinstance(nested, dict) else {}

    def _get(key: str) -> Any:
        if key in vt and vt[key] is not None:
            return vt[key]
        return report.get(key)

    realized = _get("realized_vol_21d")
    raw_scale = _get("vol_scaling_factor")
    degraded = bool(_get("vol_degraded") or False)
    fallback = _get("vol_scaling_fallback")

    info: Dict[str, Any] = {
        "realized_vol_21d": None,
        "vol_scaling_factor": None,
        "available": False,
        "reason": None,
    }
    try:
        if realized is not None:
            realized_f = float(realized)
            info["realized_vol_21d"] = realized_f if np.isfinite(realized_f) else None
    except (TypeError, ValueError):
        info["realized_vol_21d"] = None

    if degraded or fallback:
        info["reason"] = VOL_OVERLAY_UNAVAILABLE_REASON
        return info
    try:
        scale = float(raw_scale)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        info["reason"] = VOL_OVERLAY_UNAVAILABLE_REASON
        return info
    if not np.isfinite(scale) or scale <= 0.0:
        info["reason"] = VOL_OVERLAY_UNAVAILABLE_REASON
        return info
    info["vol_scaling_factor"] = scale
    info["available"] = True
    return info


def _health_breadth(health_report: Optional[Dict[str, Any]]) -> Optional[float]:
    """Market breadth out of the health report (`market_macro.breadth` then top-level).

    Mirrors the two spellings the runner already reads elsewhere (`main()`'s
    `breadth_val`), but returns `None` instead of a 0.50 placeholder: the caller must be able
    to say "breadth was unavailable", because a silent 0.50 would pick the BEAR target while
    looking like a measurement.
    """
    report = health_report or {}
    candidates: List[Any] = []
    macro = report.get("market_macro")
    if isinstance(macro, dict):
        candidates.append(macro.get("breadth"))
    candidates.append(report.get("breadth"))
    for raw in candidates:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if np.isfinite(value):
            return value
    return None


def resolve_target_vol_for_scope(
    health_report: Optional[Dict[str, Any]],
) -> Tuple[float, str]:
    """Regime target vol for the PORTFOLIO-scoped factor + WHERE it came from.

    `blend_base.py:1557-1575` (the strategy's own sizing engine, and therefore the target the
    ablation measured against) uses 0.24 on the bull branch (`breadth >= 0.60`) and 0.12
    otherwise. Breadth unavailable -> 0.12, reported as
    `target_vol_source="breadth_unavailable_default"` so the audit never presents a defaulted
    target as a measured one.
    """
    breadth = _health_breadth(health_report)
    if breadth is None:
        return VOL_CEILING_TARGET_BASE_VOL, "breadth_unavailable_default"
    if breadth >= VOL_CEILING_BREADTH_BULL_THRESHOLD:
        return VOL_CEILING_TARGET_BULL_VOL, "breadth"
    return VOL_CEILING_TARGET_BASE_VOL, "breadth"


def _close_series(frame: Any) -> Optional[pd.Series]:
    """Close-price series of one loaded universe frame (`Close` first, then the aliases)."""
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    for col in ("Close", "close", "Adj Close"):
        if col in frame.columns:
            series = pd.to_numeric(frame[col], errors="coerce")
            if series.notna().any():
                return series
    return None


def _covariance_annualized_vol(
    returns: pd.DataFrame,
    weights: Dict[str, float],
    window: int,
    trading_days: int,
) -> Optional[float]:
    """`sqrt(252 * w' Σ w)` over the last `window` daily returns, Σ = sample cov (ddof=1).

    Returns `None` -- never a fabricated number -- when the window is incomplete, carries a
    NaN, or the resulting variance is non-positive. Weights are the MODEL target weights as
    passed (they need not sum to 1: the residual is cash, which contributes no variance).
    """
    syms = [s for s in weights if s in returns.columns]
    if not syms:
        return None
    sub = returns[syms].tail(int(window))
    if len(sub) < int(window):
        return None
    matrix = sub.to_numpy(dtype=float)
    if not np.isfinite(matrix).all():
        return None
    w = np.array([float(weights[s]) for s in syms], dtype=float)
    cov = np.cov(matrix, rowvar=False, ddof=1)
    cov = np.atleast_2d(np.asarray(cov, dtype=float))
    if cov.shape != (len(syms), len(syms)):
        return None
    var = float(w @ cov @ w)
    if not np.isfinite(var) or var <= 0.0:
        return None
    return float(np.sqrt(var * float(trading_days)))


def compute_portfolio_volatility(
    target_series: Optional[pd.Series],
    universe: Optional[Dict[str, Any]],
    *,
    cash_proxy: Optional[str] = None,
    short_window: int = VOL_CEILING_COV_SHORT_WINDOW,
    long_window: int = VOL_CEILING_COV_LONG_WINDOW,
    trading_days: int = VOL_CEILING_TRADING_DAYS,
) -> Dict[str, Any]:
    """Portfolio vol of the MODEL's own pre-cap risky book, from the loaded daily bars.

    `w` is the target vector `apply_portfolio_vol_overlay_for_strategy` receives (pre-cap,
    cash excluded), `Σ` the sample covariance of the last `short_window` / `long_window` daily
    close-to-close returns of the SAME loaded universe frames, annualised by `trading_days`.
    This is the scope the strategy's own backtest scales on (`blend_base.py`), as opposed to
    Stage-1's cross-sectional median of single-name vols.

    STRICTNESS (deliberate): a held-but-unpriced symbol, a short window or a NaN cell makes
    that window `None` -- the caller then records `portfolio_vol_unavailable` and keeps the
    Stage-1 factor. Silently dropping a name would UNDERSTATE the portfolio vol and therefore
    de-risk LESS, which is the one direction a risk ceiling must never drift by accident.

    Returns (all keys always present):
      * `portfolio_vol_21d` / `portfolio_vol_63d` -- annualised vols, `None` when unusable;
      * `short_window` / `long_window` / `trading_days` -- the actual inputs used;
      * `n_symbols` -- symbols that contributed; `missing_symbols` -- held but unpriced;
      * `unavailable_reason` -- `None` when both windows produced a number.
    """
    info: Dict[str, Any] = {
        "portfolio_vol_21d": None,
        "portfolio_vol_63d": None,
        "short_window": int(short_window),
        "long_window": int(long_window),
        "trading_days": int(trading_days),
        "n_symbols": 0,
        "missing_symbols": [],
        "unavailable_reason": None,
    }
    if target_series is None or len(target_series) == 0:
        info["unavailable_reason"] = "no_targets"
        return info
    weights: Dict[str, float] = {}
    for sym in target_series.index:
        if cash_proxy is not None and str(sym) == str(cash_proxy):
            continue
        try:
            w = float(target_series[sym])
        except (TypeError, ValueError):
            continue
        if not np.isfinite(w) or w <= 0.0:
            continue
        weights[str(sym)] = w
    if not weights:
        info["unavailable_reason"] = "no_risky_weights"
        return info
    closes: Dict[str, pd.Series] = {}
    missing: List[str] = []
    for sym in weights:
        frame = (universe or {}).get(sym)
        series = _close_series(frame)
        if series is None:
            missing.append(sym)
            continue
        closes[sym] = series
    info["missing_symbols"] = sorted(missing)
    info["n_symbols"] = len(closes)
    if missing:
        # One unpriced holding is enough to make the aggregate incomplete.
        info["unavailable_reason"] = "missing_price_history"
        return info
    if not closes:
        info["unavailable_reason"] = "no_price_history"
        return info
    frame = pd.DataFrame(closes).sort_index()
    # A suspension is a 0% return for a HELD name, not a missing observation (the ablation
    # forward-filled for the same reason); leading NaNs still make the window unusable.
    frame = frame.ffill()
    returns = frame.pct_change()
    info["portfolio_vol_21d"] = _covariance_annualized_vol(
        returns, weights, info["short_window"], info["trading_days"]
    )
    info["portfolio_vol_63d"] = _covariance_annualized_vol(
        returns, weights, info["long_window"], info["trading_days"]
    )
    if info["portfolio_vol_21d"] is None or info["portfolio_vol_63d"] is None:
        info["unavailable_reason"] = "insufficient_history"
    return info


def resolve_vol_ceiling_factor(
    *,
    scope: str,
    stage1_factor: Optional[float],
    portfolio_vol: Optional[Dict[str, Any]] = None,
    target_vol_used: Optional[float] = None,
    target_vol_source: Optional[str] = None,
) -> Dict[str, Any]:
    """Decide the EFFECTIVE ceiling factor for `scope`, and say why when it cannot.

    `stage1` (default) -- `effective_factor` is left `None` here and derived by the caller
    from the cap's own binding verdict (`book_scale_factor` is NOT used), so the arithmetic is
    exactly the pre-2026-11-16 one.

    `portfolio` -- `factor = min(1, target_vol_used / portfolio_vol_21d)`; `portfolio_vol_63d`
    is reported alongside (the ablation's primary arm; the two were indistinguishable). If
    EITHER vol is unusable there is NO cap: `scope_fallback_reason` is set and the caller
    falls back to the Stage-1 factor, because an unmeasured portfolio vol must never be read
    as a calm market.
    """
    effective_scope = str(scope or VOL_CEILING_SCOPE_STAGE1).strip().lower()
    info: Dict[str, Any] = {
        "scope": VOL_CEILING_SCOPE_STAGE1,
        "stage1_factor": stage1_factor,
        "portfolio_vol_21d": None,
        "portfolio_vol_63d": None,
        "target_vol_used": None,
        "target_vol_source": None,
        "effective_factor": None,
        "scope_fallback_reason": None,
    }
    if effective_scope not in VOL_CEILING_SCOPES:
        info["scope_fallback_reason"] = VOL_CEILING_SCOPE_UNKNOWN_REASON
        return info
    info["scope"] = effective_scope
    if effective_scope == VOL_CEILING_SCOPE_STAGE1:
        return info

    vol_info = portfolio_vol or {}
    raw_21 = vol_info.get("portfolio_vol_21d")
    raw_63 = vol_info.get("portfolio_vol_63d")

    def _positive(value: Any) -> Optional[float]:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not np.isfinite(number) or number <= 0.0:
            return None
        return number

    v21 = _positive(raw_21)
    v63 = _positive(raw_63)
    info["portfolio_vol_21d"] = v21
    info["portfolio_vol_63d"] = v63
    target = _positive(target_vol_used)
    if target is None:
        target = VOL_CEILING_TARGET_BASE_VOL
        info["target_vol_source"] = target_vol_source or "default_base_vol"
    else:
        info["target_vol_source"] = target_vol_source or "caller"
    info["target_vol_used"] = target
    if v21 is None or v63 is None:
        # BOTH windows must be usable: 21d feeds the factor, 63d is the disclosed reference,
        # and a half-measured pair is exactly the "unknown read as calm" failure mode.
        info["scope_fallback_reason"] = VOL_CEILING_SCOPE_FALLBACK_REASON
        return info
    info["effective_factor"] = float(min(1.0, target / v21))
    return info


def apply_portfolio_vol_ceiling(
    target_series: pd.Series,
    *,
    cash_proxy: Optional[str],
    vol_scaling_factor: Optional[float],
    realized_vol_21d: Optional[float] = None,
    tolerance: float = WEIGHT_BUDGET_TOLERANCE,
    superseded_by: Optional[str] = None,
    book_scale_factor: Optional[float] = None,
    scope: str = VOL_CEILING_SCOPE_STAGE1,
) -> Tuple[pd.Series, Dict[str, Any]]:
    """Apply Stage-1's Barroso factor as a CEILING on the equity weight vector.

    CONTRACT (`mode="cap"`):
        equity_budget = min(Σ equity target weights, vol_scaling_factor)

    `book_scale_factor` (2026-11-16, scope=portfolio ONLY) switches the SECOND term of that
    `min` from "a fraction of NAV the book may occupy" to "scale the book's gross equity by
    this ratio": `equity_budget = Σ equity * book_scale_factor`. The two are NOT
    interchangeable: a portfolio-scoped factor (e.g. 0.6) is a RISK ratio, so reading it as a
    NAV budget would leave a 46%-equity book completely untouched at 0.46 < 0.6 -- the exact
    "presented as applied, actually inert" shape LV18 exists to kill. With the default
    `book_scale_factor=None` this function is BIT-IDENTICAL to before.

    The factor is a CAP, never a multiplier. `BaseBlendAllocationStrategy` already applies its
    own Garman-Klass target-vol scaling (`blend_target_vol = 0.12`), which is why the model's
    own equity target on the archived 2026-11-11 round was 0.463 instead of a fully invested
    book; multiplying the two would ask for `0.463 * 0.370 = 0.171` of NAV, i.e. de-risk the
    same elevated-volatility observation twice.

    WHY THIS RUNS ON THE WEIGHT VECTOR AND NOT ON THE BUILT ROWS (the load-bearing decision,
    measured 2026-11-12): a pass over already-built ticket rows cannot de-risk a book that is
    ALREADY invested. `normalize_model_target_weights`' contract forbids inventing a SELL when
    a scaled target falls below the held quantity, and the same rule applied here left the
    delivered book at 78.6% while the row claimed a 3.7% target (`partial=true`) -- i.e. the
    exact "presented as applied, actually inert" shape LV18 exists to kill. Silently emitting
    SELLs from the row pass is worse: it would bypass `step_position_lifecycle`'s `can_sell`
    (China T+1 gestation), the tenure lock and the inertia/normalization gates. Scaling the
    TARGET VECTOR instead is the same place `apply_r1_intraday_derisk` and the Stage-1 linear
    damping / Tier-2 defense already operate, so every downstream gate (lifecycle, tenure,
    lot rounding, purchasing power, delivered MV cap) still applies, and a trim is emitted by
    the machinery that is allowed to emit it. Callers must ALSO set
    `is_portfolio_deleverage=True` when this binds so the tenure lock permits the trim (L2.40).

    Cash is deliberately untouched here: the caller recomputes the implied cash residual
    immediately after (`1 - Σ equity`), so a capped book parks the difference in the cash
    proxy instead of leaving it unallocated.

    A missing / degraded factor is a NO-OP (`applied=False`, `reason="vol_unavailable"`) --
    never a 1.0x multiplier, because an unmeasured volatility is not a calm market.

    ORDERING vs. THE STAGE-1 DEFENSES (Tier-2 recovery damping / linear drawdown damping) --
    the rule is STRICTER WINS, NEVER THE PRODUCT: this function consumes the target vector
    AFTER those defenses have already scaled it, so it can only tighten an already-damped
    book, never re-scale it. A 0.50 damping followed by a 0.37 ceiling yields 0.37 (not
    0.50 x 0.37 = 0.185); a 0.30 damping against a 0.37 ceiling is a no-op (`binding=False`),
    also not a product. If a Tier-3 halt (`TIER_3_HALT`) has already zeroed the book, the
    caller passes `superseded_by="circuit_breaker_tier3"` so the audit says "nothing left to
    cap" instead of crediting the ceiling with clearing the book (`binding` stays `False`,
    `equity_scale_factor` stays `None`).

    Pure function: returns a NEW series plus the audit block (no I/O, no globals).
    """
    summary: Dict[str, Any] = {
        "applied": False,
        "mode": PORTFOLIO_VOL_OVERLAY_MODE_CAP,
        #: Which scope produced `vol_scaling_factor` (`stage1` = today's behaviour). The
        #: deeper audit keys (`stage1_factor` / `effective_factor` / the portfolio vols) are
        #: stamped by `apply_portfolio_vol_overlay_for_strategy`, which is the only caller
        #: that knows what it passed in.
        "scope": scope if scope in VOL_CEILING_SCOPES else VOL_CEILING_SCOPE_STAGE1,
        #: REPORTING-ONLY: never read by the arithmetic below. Always Stage-1's own
        #: measurement -- the quantity that actually produced the factor is
        #: `consumed_vol_21d` (stamped by `apply_portfolio_vol_overlay_for_strategy`).
        "realized_vol_21d": realized_vol_21d,
        "vol_scaling_factor": vol_scaling_factor,
        # (2026-11-12 defect B) `model_equity_sum` is the Σ equity target of the vector this
        # function RECEIVED -- i.e. AFTER the intraday distribution gate and any Stage-1
        # damping, and BEFORE this cap. It was never "the model's original target"; Stage 2
        # had already applied the intraday gate upstream. `pre_cap_equity_sum` is the same
        # number under an unambiguous name; both are kept so archived readers keep working.
        "model_equity_sum": None,
        "pre_cap_equity_sum": None,
        "capped_equity_sum": None,
        "equity_scale_factor": None,
        "binding": False,
        "reason": None,
        "superseded_by_circuit_breaker": False,
    }
    if target_series is None or len(target_series) == 0:
        summary["reason"] = "no_targets"
        return target_series, summary

    risky_idx = [s for s in target_series.index if cash_proxy is None or str(s) != str(cash_proxy)]
    model_sum = float(
        sum(max(0.0, float(target_series[s])) for s in risky_idx)
    )
    # Recorded even when the factor is unusable: the ticket must still say what the book
    # asked for, so an operator can see that nothing was capped and why. SEMANTICS
    # (2026-11-12 defect B): this is the POST-intraday-gate, POST-Stage-1-damping, PRE-cap
    # equity sum -- NOT the model's original book (see `pre_cap_equity_sum`, the same value
    # under an unambiguous name).
    summary["model_equity_sum"] = round(model_sum, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
    summary["pre_cap_equity_sum"] = summary["model_equity_sum"]
    summary["capped_equity_sum"] = summary["model_equity_sum"]

    if superseded_by:
        # A Stage-1 breaker already emptied the book. There is nothing to cap, and the audit
        # must NOT be readable as "the vol ceiling cleared the book" (`binding=False`,
        # `equity_scale_factor=None`). Deliberately does not touch `is_portfolio_deleverage`.
        summary["superseded_by_circuit_breaker"] = True
        summary["reason"] = str(superseded_by)
        return target_series.copy(), summary

    if vol_scaling_factor is None or not np.isfinite(float(vol_scaling_factor)) or float(vol_scaling_factor) <= 0.0:
        summary["reason"] = VOL_OVERLAY_UNAVAILABLE_REASON
        return target_series.copy(), summary
    summary["applied"] = True
    if model_sum <= 0.0:
        summary["reason"] = "empty_equity_book"
        return target_series.copy(), summary

    budget = min(model_sum, float(vol_scaling_factor))
    if book_scale_factor is not None and summary["scope"] == VOL_CEILING_SCOPE_PORTFOLIO:
        # scope=portfolio ONLY: the factor is a RISK ratio applied to the book's own gross
        # equity, never a NAV budget (see the docstring). Falls back to the `min` above when
        # the scale is unusable, so a caller can never widen the book by passing junk.
        try:
            scale_f = float(book_scale_factor)
        except (TypeError, ValueError):
            scale_f = None
        if scale_f is not None and np.isfinite(scale_f) and scale_f >= 0.0:
            budget = model_sum * scale_f
    summary["capped_equity_sum"] = round(budget, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
    summary["binding"] = bool(budget < model_sum - tolerance)
    if not summary["binding"]:
        # The strategy's own book is already at or below the Stage-1 ceiling.
        return target_series.copy(), summary

    factor = budget / model_sum
    summary["equity_scale_factor"] = round(factor, 10)
    capped = target_series.copy()
    for sym in risky_idx:
        capped[sym] = float(target_series[sym]) * factor
    return capped, summary


def apply_portfolio_vol_overlay_for_strategy(
    target_series: pd.Series,
    *,
    strategy_key: Optional[str],
    params: Optional[Dict[str, Any]],
    health_report: Optional[Dict[str, Any]],
    cash_proxy: Optional[str] = None,
    superseded_by: Optional[str] = None,
    scope: Optional[str] = None,
    portfolio_vol: Optional[Dict[str, Any]] = None,
    target_vol_used: Optional[float] = None,
    target_vol_source: Optional[str] = None,
) -> Tuple[pd.Series, Optional[Dict[str, Any]]]:
    """Strategy-gated entry point used by `main()`.

    Returns the caller's series UNCHANGED and `None` as the audit block for every
    non-allowlisted strategy AND for a disabled overlay, so their tickets simply do not
    carry a `vol_overlay` key -- that is what keeps the other 50+ strategies byte-identical
    to before this change.

    `scope` is the SAME resolved switch `main()` already registered in
    `effective_params.json` (passing it keeps one resolution for the run and the snapshot);
    `None` re-resolves it from the strategy-prefixed param, which is what the tests use.
    `portfolio_vol` / `target_vol_used` / `target_vol_source` are the portfolio-scope inputs
    computed from the loaded daily bars; with `scope="portfolio"` and no usable vols the call
    FALLS BACK to the Stage-1 factor and records `scope_fallback_reason` (never no-ops, and
    never invents a factor). With `scope="stage1"` -- the default -- every one of those keys
    is ignored, so the capped series and audit block are the pre-2026-11-16 ones plus the
    additive scope keys.

    TWO VOLATILITY NUMBERS, NEVER ONE (2026-11-16, reporting-only). Before this, under
    `scope="portfolio"` the audit's `realized_vol_21d` held the PORTFOLIO vol that produced
    the factor (11.82% on the archived 2026-11-16 round), so an auditor comparing the
    Stage-1 report (30.33%) with the ticket read two different quantities under one name.
    The block therefore carries:

      * `realized_vol_21d` -- ALWAYS Stage-1's own measurement (the cross-sectional median),
        in BOTH scopes, so it is directly comparable with the Stage-1 health report;
      * `consumed_vol_21d` -- the number that actually produced the factor applied to the
        weights (the portfolio vol under `portfolio`, the Stage-1 median under `stage1`);
      * `consumed_vol_source` -- which of the two it is: `stage1` or `portfolio` (equal to
        `scope_applied`, so a degraded portfolio request reports `stage1`).

    Both are ADDITIVE: under the default `scope="stage1"` every other key -- and the whole
    capped series -- keeps the exact value it had before, and `consumed_vol_21d` equals the
    old `realized_vol_21d`. Neither key is read by the ceiling arithmetic; `realized_vol_21d`
    in particular is reporting-only in `apply_portfolio_vol_ceiling`.
    """
    enabled, mode = resolve_portfolio_vol_overlay_params(strategy_key, params)
    if not enabled:
        return target_series, None
    if scope is None:
        scope_info = resolve_vol_ceiling_scope(strategy_key, params)
        requested_scope = scope_info["scope"]
        scope_fallback_reason = scope_info["fallback_reason"]
    else:
        literal = str(scope).strip().lower()
        if literal in VOL_CEILING_SCOPES:
            requested_scope = literal
            scope_fallback_reason = None
        else:
            # A programmatic caller can hand us anything; a typo must not disable the cap.
            requested_scope = VOL_CEILING_SCOPE_STAGE1
            scope_fallback_reason = VOL_CEILING_SCOPE_UNKNOWN_REASON
    vol = resolve_stage1_vol_inputs(health_report)
    stage1_factor = vol["vol_scaling_factor"]
    factor_info = resolve_vol_ceiling_factor(
        scope=requested_scope,
        stage1_factor=stage1_factor,
        portfolio_vol=portfolio_vol,
        target_vol_used=target_vol_used,
        target_vol_source=target_vol_source,
    )
    if factor_info["scope_fallback_reason"] and not scope_fallback_reason:
        scope_fallback_reason = factor_info["scope_fallback_reason"]
    portfolio_factor = factor_info["effective_factor"]
    if requested_scope == VOL_CEILING_SCOPE_PORTFOLIO and portfolio_factor is not None:
        applied_scope = VOL_CEILING_SCOPE_PORTFOLIO
        #: The vol that PRODUCED the factor (`consumed_vol_*` below), kept distinct from
        #: `realized_vol_21d`, which always reports Stage-1's own measurement.
        consumed_vol: Optional[float] = factor_info["portfolio_vol_21d"]
        capped, summary = apply_portfolio_vol_ceiling(
            target_series,
            cash_proxy=cash_proxy,
            # The portfolio factor IS the book's scale ratio, and is ALSO what the audit /
            # the printed alert call the "factor": the stage1 factor is kept beside it in
            # `stage1_factor` for comparison.
            vol_scaling_factor=portfolio_factor,
            # Reporting-only, and ALWAYS Stage-1's measurement even here: on the archived
            # 2026-11-16 round this used to be the portfolio vol (11.82%), which made the
            # ticket's `realized_vol_21d` incomparable with the Stage-1 report (30.33%).
            # The quantity that produced the factor is `consumed_vol_21d` instead.
            realized_vol_21d=vol["realized_vol_21d"],
            superseded_by=superseded_by,
            book_scale_factor=portfolio_factor,
            scope=VOL_CEILING_SCOPE_PORTFOLIO,
        )
    else:
        applied_scope = VOL_CEILING_SCOPE_STAGE1
        #: Stage1 scope (or a degraded portfolio request) consumes the Stage-1 median -- the
        #: same number `realized_vol_21d` already carried, hence the bit-identical default.
        consumed_vol = vol["realized_vol_21d"]
        capped, summary = apply_portfolio_vol_ceiling(
            target_series,
            cash_proxy=cash_proxy,
            vol_scaling_factor=stage1_factor,
            realized_vol_21d=vol["realized_vol_21d"],
            superseded_by=superseded_by,
            scope=VOL_CEILING_SCOPE_STAGE1,
        )
    summary["mode"] = mode
    summary["scope"] = factor_info["scope"]
    #: Which scope ACTUALLY produced the factor. Equal to `scope` except when a portfolio-scope
    #: request degraded (`scope_fallback_reason` says why) -- the ticket must not claim a
    #: portfolio-scoped cap when the Stage-1 number was used.
    summary["scope_applied"] = applied_scope
    summary["stage1_factor"] = stage1_factor
    summary["portfolio_vol_21d"] = factor_info["portfolio_vol_21d"]
    summary["portfolio_vol_63d"] = factor_info["portfolio_vol_63d"]
    summary["target_vol_used"] = factor_info["target_vol_used"]
    summary["target_vol_source"] = factor_info["target_vol_source"]
    summary["scope_fallback_reason"] = scope_fallback_reason
    # (2026-11-16) The two ADDITIVE keys that keep `realized_vol_21d` unambiguous: which
    # number the factor actually consumed, and which scope produced it. Under the default
    # `stage1` both are the values the block already implied (`consumed_vol_21d` == the old
    # `realized_vol_21d`, `source` == `scope_applied`), so nothing else moves.
    summary["consumed_vol_21d"] = consumed_vol
    summary["consumed_vol_source"] = applied_scope
    if not summary.get("applied"):
        # Nothing was scaled: the factor is UNMEASURED, not 1.0x (LV18's own rule).
        effective_factor: Optional[float] = None
    elif summary.get("binding"):
        effective_factor = summary.get("equity_scale_factor")
    else:
        effective_factor = 1.0
    summary["effective_factor"] = effective_factor
    summary["scope_note"] = _vol_scope_note(summary)
    return capped, summary


def _vol_scope_note(summary: Dict[str, Any]) -> str:
    """ONE Chinese line saying which scope produced the factor, and what it means.

    Reads only the audit block it decorates, so it can never disagree with the numbers the
    ticket carries. The `stage1` wording states the measured semantics of that scope plainly
    (position reduction, NOT a proven risk improvement -- the 2022-2026 ablation's paired
    bootstrap CI on the B-A Sharpe difference straddles 0) instead of implying a benefit.
    """
    applied = str(summary.get("scope_applied") or VOL_CEILING_SCOPE_STAGE1)
    fallback = summary.get("scope_fallback_reason")
    if applied == VOL_CEILING_SCOPE_PORTFOLIO:
        vol_21 = summary.get("portfolio_vol_21d")
        vol_63 = summary.get("portfolio_vol_63d")
        target = summary.get("target_vol_used")
        vol_txt = f"{vol_21:.2%}" if isinstance(vol_21, (int, float)) else "N/A"
        vol63_txt = f"{vol_63:.2%}" if isinstance(vol_63, (int, float)) else "N/A"
        target_txt = f"{target:.2%}" if isinstance(target, (int, float)) else "N/A"
        source = summary.get("target_vol_source") or "N/A"
        return (
            f"口径=组合波动（按模型目标权重 sqrt(w'Σw)，21d 协方差、252 年化：{vol_txt}；"
            f"63d 对照 {vol63_txt}），目标 {target_txt}（来源 {source}）。"
        )
    note = (
        "口径=单名波动率横截面中位数（现状 stage1）；上限语义=削减仓位，"
        "不等于风险改善（ablation 2022-2026: 触发 100% 交易日, "
        "CAGR 14.19%->6.04%, Sharpe 1.173->1.128, 差异不显著）。"
    )
    if fallback:
        note += f" 组合口径回退原因={fallback}。"
    if not summary.get("binding"):
        note += " 本次未触发上限。"
    return note


def resolve_vol_ceiling_force_exits_enabled(
    strategy_key: Optional[str],
    params: Optional[Dict[str, Any]],
) -> bool:
    """Resolve the plan-C switch for the vol-ceiling forced-exit pass.

    SAME GATING ORDER as `resolve_portfolio_vol_overlay_params`: the strategy ALLOWLIST is
    checked first (path C is part of the same Stage-1 overlay, so any strategy off the list
    keeps a byte-identical ticket), then the strategy-PREFIXED key
    `cfsb_portfolio_vol_ceiling_force_exits` -- never the bare name, because
    `resolve_blend_param`'s final fallback is a bare `getattr(cfg, name)` and that is exactly
    the 2026-10-21 `wq_alpha_id` collision class AGENTS.md forbids. Default ENABLED (user
    decision, 2026-11-12): a dump that predates the key must not silently leave the ceiling
    unenforced again.
    """
    if strategy_key not in PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS:
        return False
    # The literal spelling is deliberate and mirrors `resolve_portfolio_vol_overlay_params`
    # above: `pipeline/tests/test_config_wiring.py` proves a `StrategyConfig` field is
    # CONSUMED by finding the literal key in business code (`p.get("<key>")`), so this
    # resolver must spell the key out -- `VOL_CEILING_FORCE_EXITS_PARAM` is the same string
    # and is used for the `effective_params.json` provenance registration.
    return _as_config_bool(
        (params or {}).get("cfsb_portfolio_vol_ceiling_force_exits"), True
    )


def _row_asset_market(symbol: str, default_market: Optional[str] = None) -> str:
    """Market of a ticket row, derived from the symbol exactly as the sizing loop does.

    Kept as one helper so the China T+1 test in the forced-exit pass cannot drift from the
    T+1 test in the sizing loop (`is_china_t1_gestation`).
    """
    sym = str(symbol or "")
    if sym.endswith(".SH") or sym.endswith(".SZ") or sym.endswith(".BJ"):
        return "china"
    if sym.endswith(".HK") or (sym.isdigit() and len(sym) in (4, 5)):
        return "hk"
    return "china" if str(default_market or "").lower() == "china" else "us"


def apply_vol_ceiling_force_exits(
    rows: List[Dict[str, Any]],
    *,
    capped_equity_sum: Optional[float],
    binding: bool,
    portfolio_value: float,
    cash_proxy: Optional[str] = None,
    enabled: bool = True,
    default_market: Optional[str] = None,
    min_overage: float = VOL_CEILING_FORCE_EXIT_MIN_OVERAGE,
) -> Dict[str, Any]:
    """(PLAN C) Flatten ALREADY-EXITING positions until the book is back inside the ceiling.

    Runs on the BUILT ticket rows, AFTER `step_position_lifecycle` has had its say, and it
    only ever rewrites rows whose lifecycle state is `PENDING_EXIT` / `EXIT_CONFIRMING` --
    i.e. names the model already decided to leave and is merely waiting out the confirmation
    counters / tenure lock. The measured failure it closes: `binding=true`, capped 0.3995,
    post-lifecycle 0.5661 because `000157.SZ` was parked in `EXIT_CONFIRMING`, delivered
    0.5166 -- 11.72pp OVER the ceiling with nothing but `ceiling_exceeded_by` to show for it.

    WHY THE ROW PASS IS CORRECT HERE (and was wrong for the general cap): the LC18 wiring
    applies the cap to the TARGET VECTOR precisely because a row pass cannot de-risk a book
    the model still wants to hold. Plan C does not contradict that -- it never touches a
    position the model wants, it only completes an exit the model ALREADY ordered. Every
    protective gate is still honoured explicitly (China T+1 / no usable price / no exit
    intent), because those are execution realities, not risk preferences.

    ORDER / SIZE: largest contribution first (`shares * price / NAV`, the delivered weight),
    each sold to ZERO in one step. Half-trims are deliberately NOT emitted: they would
    multiply the order count and leave a sub-threshold scrap behind that the minimum-entry /
    inertia filters can never clean up.

    PURE MUTATION of `rows` + a summary dict; no I/O, no globals, no rounding of weights into
    order fields other than the share arithmetic the ticket already uses.

    Returns (all keys always present):
      * `applied`                                 -- True when at least one row was forced out;
      * `forced_exits`                            -- [{symbol, lifecycle_state, shares, weight, reason}];
      * `forced_exit_equity_sum`                  -- Σ delivered weight removed;
      * `force_exit_skipped`                      -- [{symbol, reason}] (`t_plus_one` /
                                                     `no_exit_intent` / `no_price`);
      * `post_lifecycle_equity_sum_before_force`  -- Σ equity target BEFORE this pass;
      * `post_lifecycle_equity_sum_after_force`   -- Σ equity target AFTER this pass;
      * `overage_before` / `overage_after`        -- `Σ - capped`, `None` when not binding.
    """
    result: Dict[str, Any] = {
        "applied": False,
        "forced_exits": [],
        "forced_exit_equity_sum": 0.0,
        "force_exit_skipped": [],
        "post_lifecycle_equity_sum_before_force": None,
        "post_lifecycle_equity_sum_after_force": None,
        "overage_before": None,
        "overage_after": None,
        "skipped_reason": None,
    }
    equity_rows = [
        r for r in (rows or []) if cash_proxy is None or str(r.get("symbol")) != str(cash_proxy)
    ]
    post_before = 0.0
    for r in equity_rows:
        post_before += max(0.0, _row_weight(r, "target_weight"))
    _deferred_sum = round(
        sum(
            float(
                (((r.get("detail_reason") or {}).get("deleverage_locked_cap") or {}).get("deferred_weight") or 0.0)
            )
            for r in equity_rows
            if isinstance(r, dict)
        ),
        6,
    )
    if _deferred_sum > 0.0:
        result["deleverage_locked_deferred_equity_sum"] = _deferred_sum
    result["post_lifecycle_equity_sum_before_force"] = round(
        post_before, TARGET_WEIGHT_EFFECTIVE_DECIMALS
    )
    result["post_lifecycle_equity_sum_after_force"] = round(
        post_before, TARGET_WEIGHT_EFFECTIVE_DECIMALS
    )
    if not enabled:
        result["skipped_reason"] = "disabled"
        return result
    try:
        capped = float(capped_equity_sum)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        result["skipped_reason"] = "no_ceiling"
        return result
    if not np.isfinite(capped) or capped <= 0.0 or not binding:
        # Nothing was capped on the vector, so there is no ceiling to enforce. An absent /
        # non-binding ceiling must NEVER be read as "0.0, so sell everything".
        result["skipped_reason"] = "not_binding"
        return result
    overage_before = post_before - capped
    result["overage_before"] = round(
        max(0.0, overage_before), TARGET_WEIGHT_EFFECTIVE_DECIMALS
    )
    if overage_before <= float(min_overage):
        # 1pp dead-band: a sub-threshold overage is left alone rather than traded on, so a
        # book oscillating around the ceiling does not churn positions in and out.
        result["skipped_reason"] = "below_threshold"
        result["overage_after"] = result["overage_before"]
        return result

    candidates: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for r in equity_rows:
        sym = str(r.get("symbol") or "")
        shares = int(r.get("current_shares") or 0)
        cur_w = _row_weight(r, "current_weight")
        if shares <= 0 and cur_w <= 1e-9:
            continue  # nothing held: not a candidate and not a "skip" finding
        detail = r.get("detail_reason") if isinstance(r.get("detail_reason"), dict) else {}
        lifecycle_block = detail.get("lifecycle_state") if isinstance(detail, dict) else {}
        state_value = (
            str(lifecycle_block.get("state") or "")
            if isinstance(lifecycle_block, dict)
            else ""
        )
        blocking_value = str(r.get("blocking_reason") or "").strip().upper()
        # An already-planned liquidation is not a second order: it will be gone anyway.
        if (
            str(r.get("action") or "").strip().upper() == "SELL"
            and int(r.get("target_shares") or 0) == 0
        ):
            continue
        if state_value not in VOL_CEILING_FORCE_EXIT_STATES and (
            blocking_value not in VOL_CEILING_FORCE_EXIT_BLOCKING_REASONS
        ):
            skipped.append({"symbol": sym, "reason": "no_exit_intent"})
            continue
        if _row_asset_market(sym, default_market) == "china" and int(
            r.get("holding_bars") or 0
        ) < 1:
            # China T+1: today's buy cannot be sold today, even inside an exit state.
            skipped.append({"symbol": sym, "reason": "t_plus_one"})
            continue
        price = float(r.get("price") or 0.0)
        if price <= 0.0 or not np.isfinite(price) or bool(r.get("price_stale")):
            skipped.append({"symbol": sym, "reason": "no_price"})
            continue
        candidates.append(r)

    # "Contribution to the overage" is measured the way the book is actually delivered
    # (`shares * price / NAV`), not from the persisted broker weight: the two can drift by
    # exactly the rounding the ticket is about to apply.
    _nav_for_sort = float(portfolio_value) if portfolio_value and float(portfolio_value) > 0 else 0.0

    def _delivered_weight(row: Dict[str, Any]) -> float:
        _shares = float(row.get("current_shares") or 0)
        _price = float(row.get("price") or 0.0)
        if _nav_for_sort > 0 and _shares > 0 and _price > 0:
            return _shares * _price / _nav_for_sort
        return _row_weight(row, "current_weight")

    candidates.sort(key=lambda r: -_delivered_weight(r))

    forced: List[Dict[str, Any]] = []
    remaining = post_before
    nav = float(portfolio_value) if portfolio_value and float(portfolio_value) > 0 else 0.0
    for r in candidates:
        if remaining <= capped + 1e-12:
            break
        sym = str(r.get("symbol") or "")
        shares = int(r.get("current_shares") or 0)
        price = float(r.get("price") or 0.0)
        cur_w = _row_weight(r, "current_weight")
        delivered_w = (shares * price / nav) if nav > 0 else cur_w
        if delivered_w <= 0.0:
            skipped.append({"symbol": sym, "reason": "no_price"})
            continue
        detail = r.get("detail_reason") if isinstance(r.get("detail_reason"), dict) else {}
        lifecycle_block = detail.get("lifecycle_state") if isinstance(detail, dict) else {}
        state_value = (
            str(lifecycle_block.get("state") or "") if isinstance(lifecycle_block, dict) else ""
        )
        blocking_value = str(r.get("blocking_reason") or "").strip().upper()
        # The exit intent as an operator reads it in the replay log: the structured
        # `EXIT_CONFIRMING` verdict wins over the bare lifecycle state, because that is the
        # label the 2026-11-09 row actually carried.
        exit_intent = (
            blocking_value
            if blocking_value in VOL_CEILING_FORCE_EXIT_BLOCKING_REASONS
            else state_value
        )
        old_reason = str(r.get("reason") or "")
        badge = f"[风控强制减仓 {VOL_CEILING_FORCE_EXIT_REASON}]"
        r["action"] = "SELL"
        r["target_weight"] = 0.0
        r["target_weight_model"] = 0.0
        r["delta_weight"] = -cur_w
        r["target_shares"] = 0
        r["delta_shares"] = -shares
        r["shares"] = int(shares)
        r["trade_value"] = -shares * price
        r["trade_value_rmb"] = r["trade_value"]
        r["blocking_reason"] = BlockingReason.NONE.value
        r["reason"] = f"{badge} | 原信号: {old_reason}" if old_reason else badge
        r["summary_reason"] = (
            f"波动率天花板生效({capped:.2%})，强制平掉退出确认期仓位 {delivered_w:.2%} "
            f"({VOL_CEILING_FORCE_EXIT_REASON})"
        )
        if isinstance(r.get("detail_reason"), dict):
            block = r["detail_reason"].setdefault("vol_ceiling_force_exit", {})
            block.update(
                {
                    "reason": VOL_CEILING_FORCE_EXIT_REASON,
                    "lifecycle_state": state_value,
                    "exit_intent": exit_intent,
                    "blocking_reason": blocking_value,
                    "shares": int(shares),
                    "weight": round(delivered_w, TARGET_WEIGHT_EFFECTIVE_DECIMALS),
                    "ceiling": round(capped, TARGET_WEIGHT_EFFECTIVE_DECIMALS),
                    "post_lifecycle_before": round(
                        post_before, TARGET_WEIGHT_EFFECTIVE_DECIMALS
                    ),
                }
            )
            r["detail_reason"]["is_liquidation"] = True
            inertia = r["detail_reason"].get("inertia_check")
            if isinstance(inertia, dict):
                inertia["triggered"] = True
                inertia["delta_weight"] = round(-cur_w, 4)
            lot = r["detail_reason"].get("lot_rounding")
            if isinstance(lot, dict):
                lot["shares"] = int(shares)
                # (D1, 2026-11-30) SIGNED, exactly like `delta_weight = -cur_w` one line
                # above. This row is a SELL-to-zero: its delivered shares are `-shares`, so
                # the raw target the ticket must be compared against is `-shares` too.
                # The unsigned `float(shares)` made `lot_rounding_drag_for_row` compute
                # `(-shares - shares) * price` -- a phantom drag equal to TWICE the sold
                # value. On the archived 600900.SH row (400 sh @ 31.03) that printed
                # `drag_rmb = -24,824.0` for a perfectly lot-aligned full exit, and pushed
                # the book total from ~-14,885.88 to -39,709.88 (-19.797% -> -7.42% NAV).
                lot["target_shares_raw"] = -float(shares)
        forced.append(
            {
                "symbol": sym,
                "lifecycle_state": exit_intent,
                "shares": int(shares),
                "weight": round(delivered_w, TARGET_WEIGHT_EFFECTIVE_DECIMALS),
                "reason": VOL_CEILING_FORCE_EXIT_REASON,
            }
        )
        remaining -= delivered_w

    result["forced_exits"] = forced
    result["force_exit_skipped"] = skipped
    result["forced_exit_equity_sum"] = round(
        sum(f["weight"] for f in forced), TARGET_WEIGHT_EFFECTIVE_DECIMALS
    )
    result["applied"] = bool(forced)
    result["post_lifecycle_equity_sum_after_force"] = round(
        max(0.0, remaining), TARGET_WEIGHT_EFFECTIVE_DECIMALS
    )
    result["overage_after"] = round(
        max(0.0, remaining - capped), TARGET_WEIGHT_EFFECTIVE_DECIMALS
    )
    return result


def compute_ceiling_exceeded(
    equity_sum: Optional[float], capped_equity_sum: Optional[float]
) -> Optional[float]:
    """`max(0, equity_sum - capped_equity_sum)` in ticket weight decimals (D3).

    ONE pure formula, called twice with TWO different `equity_sum` bases, because the
    ticket publishes two different facts and they must never be mixed up:

      * `ceiling_exceeded_by`              -- `equity_sum` = DELIVERED
        (`Σ target_weight_effective`), i.e. "how far whole lots pushed the order book
        past the ceiling". Measured AFTER the (PLAN C) forced pass.
      * `ceiling_exceeded_by_before_force` -- `equity_sum` = the POST-LIFECYCLE target
        book (`post_lifecycle_equity_sum_before_force`), i.e. the same TARGET-coordinate
        base its sibling `post_lifecycle_equity_sum_before_force` reports, so the two
        numbers on the ticket describe the same book.

    (D3, 2026-11-30) The pre-force number used to be rebuilt as
    `delivered + forced_exit_equity_sum - capped`, i.e. a DELIVERED-coordinate sum, and
    therefore printed `0.0` whenever the forced pass had already brought delivery inside
    the ceiling (archived 600900.SH round: post-lifecycle 0.61193814, capped 0.58944439,
    so the honest pre-force overage is 0.02249375 -- the old expression said 0.0).

    Returns `None` when no usable ceiling was measured (`capped` absent / non-finite):
    an absent ceiling is NOT "0.0, and therefore no overage" NOR "sell everything".
    """
    if capped_equity_sum is None:
        return None
    try:
        capped = float(capped_equity_sum)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(capped):
        return None
    try:
        eq = float(equity_sum or 0.0)
    except (TypeError, ValueError):
        eq = 0.0
    if not np.isfinite(eq):
        eq = 0.0
    return round(max(0.0, eq - capped), TARGET_WEIGHT_EFFECTIVE_DECIMALS)


def format_vol_ceiling_force_exit_line(
    report: Dict[str, Any], capped_equity_sum: Optional[float] = None
) -> str:
    """One greppable `[INFO/VOL CEILING]` line for the forced-exit pass (plan C)."""
    forced = report.get("forced_exits") or []
    pp = float(report.get("forced_exit_equity_sum") or 0.0) * 100.0
    ceiling_txt = "N/A"
    try:
        _c = float(capped_equity_sum)  # type: ignore[arg-type]
        if np.isfinite(_c):
            ceiling_txt = f"{_c:.2%}"
    except (TypeError, ValueError):
        pass
    return (
        f"[INFO/VOL CEILING] 强制平掉 {len(forced)} 个退出期仓位 ({pp:.2f}pp) "
        f"以满足上限 {ceiling_txt}"
    )


def format_vol_ceiling_force_exit_skip_line(report: Dict[str, Any]) -> Optional[str]:
    """The optional second `[INFO/VOL CEILING]` line naming what could NOT be forced out."""
    skipped = report.get("force_exit_skipped") or []
    if not skipped:
        return None
    by_reason: Dict[str, List[str]] = {}
    for item in skipped:
        by_reason.setdefault(str(item.get("reason") or "unknown"), []).append(
            str(item.get("symbol") or "")
        )
    parts = [f"{code}: {', '.join(syms)}" for code, syms in sorted(by_reason.items())]
    return (
        "[INFO/VOL CEILING] 超限但不可强制卖出 "
        + " | ".join(parts)
        + "（T+1/无退出意向/无有效价，均不下单）"
    )


def evaluate_vol_overlay_delivery(
    capped_equity_sum: Optional[float],
    delivered_equity_sum: Optional[float],
    *,
    post_lifecycle_equity_sum: Optional[float] = None,
    binding: bool = False,
    shortfall_ratio: float = VOL_OVERLAY_DELIVERY_SHORTFALL_RATIO,
    lifecycle_shortfall_threshold: float = VOL_OVERLAY_LIFECYCLE_SHORTFALL_RATIO,
) -> Dict[str, Any]:
    """Compare the CEILING against what the ticket can actually deliver, in TWO legs.

    (2026-11-12 defect B) The original single-leg version divided the delivered equity by
    the CAP and called the result "lot-rounding loss". That was wrong whenever the lifecycle
    machine (or the minimum-entry filter) removed part of the book FIRST: on the archived
    `2026-11-12/162857` ticket the cap was 0.3894, the rows that survived lifecycle summed to
    0.2610, and whole lots delivered 0.2507 -- the old ratio `0.2507/0.3894 = 0.64` cleared
    its 0.5 threshold even though 12.85pp (33% of the ceiling) had already disappeared
    before rounding. This function therefore reports BOTH legs:

      * LIFECYCLE leg -- `lifecycle_shortfall_ratio = post_lifecycle / capped`, flagged
        (`lifecycle_shortfall`) below `lifecycle_shortfall_threshold` (0.8): the ceiling was
        mostly eaten by lifecycle / minimum-entry filtering, not by lots.
      * DELIVERY leg -- `delivery_shortfall_ratio = delivered / post_lifecycle` (the true
        whole-lot loss), flagged below `shortfall_ratio` (0.5). When the caller does not pass
        a lifecycle sum the denominator falls back to the cap, preserving the legacy meaning
        for old callers/tests.

    Contract (unchanged in spirit):
      * not binding, or a zero/absent ceiling -> nothing to measure, all flags False;
      * `delivered > denominator` (lots rounded UP) -> ratio > 1 -> no shortfall (drift is
        already reported by `ceiling_exceeded_by`);
      * `post_lifecycle == 0` with a positive cap -> lifecycle leg flags the total loss and
        the delivery leg is NOT measured (there is no denominator left).

    Pure arithmetic on floats (no I/O) so it is unit-testable offline. Report-only: it never
    rounds up, enlarges a weight, or skips lot rounding to close the gap.
    """
    result: Dict[str, Any] = {
        "delivery_shortfall": False,
        "delivery_shortfall_ratio": None,
        "lifecycle_shortfall": False,
        "lifecycle_shortfall_ratio": None,
        "delivery_ok": True,
        "lifecycle_ok": True,
    }
    try:
        capped = float(capped_equity_sum)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return result
    if not np.isfinite(capped) or capped <= 0.0 or not binding:
        return result

    post_lifecycle: Optional[float]
    try:
        post_lifecycle = (
            float(post_lifecycle_equity_sum)
            if post_lifecycle_equity_sum is not None
            else None
        )
    except (TypeError, ValueError):
        post_lifecycle = None
    if post_lifecycle is not None and not np.isfinite(post_lifecycle):
        post_lifecycle = None

    denominator = capped
    if post_lifecycle is not None:
        lifecycle_ratio = max(0.0, post_lifecycle) / capped
        result["lifecycle_shortfall_ratio"] = round(lifecycle_ratio, 4)
        result["lifecycle_shortfall"] = bool(
            lifecycle_ratio < float(lifecycle_shortfall_threshold)
        )
        result["lifecycle_ok"] = not result["lifecycle_shortfall"]
        if post_lifecycle <= 0.0:
            # Nothing survived the lifecycle pass: there is no delivery to measure, but the
            # lifecycle leg above already reports the full loss.
            return result
        denominator = post_lifecycle

    try:
        delivered = float(delivered_equity_sum)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return result
    if not np.isfinite(delivered):
        return result
    ratio = max(0.0, delivered) / denominator
    result["delivery_shortfall_ratio"] = round(ratio, 4)
    result["delivery_shortfall"] = bool(ratio < float(shortfall_ratio))
    result["delivery_ok"] = not result["delivery_shortfall"]
    return result


def format_vol_overlay_lifecycle_warning(
    capped_equity_sum: float,
    post_lifecycle_equity_sum: float,
    reasons: Optional[Dict[str, Any]] = None,
) -> str:
    """The greppable one-liner for a ceiling mostly eaten by the lifecycle pass."""
    capped_pct = float(capped_equity_sum) * 100.0
    post_pct = float(post_lifecycle_equity_sum) * 100.0
    gap_pp = capped_pct - post_pct
    reason_txt = ""
    if isinstance(reasons, dict) and reasons:
        parts = []
        for code in sorted(reasons):
            block = reasons.get(code) or {}
            try:
                weight = float(block.get("equity_sum") or 0.0) * 100.0
                count = int(block.get("symbols") or 0)
            except (TypeError, ValueError):
                continue
            parts.append(f"{code}: {count} 只 / {weight:.2f}pp")
        if parts:
            reason_txt = "；归因(" + ", ".join(parts) + ")"
    return (
        f"[WARN/VOL OVERLAY] 上限 {capped_pct:.2f}% 但有 {gap_pp:.2f}pp 被生命周期/最低建仓"
        f"过滤掉（过滤后仅剩 {post_pct:.2f}%）{reason_txt} —— 已如实记录，"
        "未放大权重也未放宽任何门槛。"
    )


def format_vol_overlay_delivery_warning(
    capped_equity_sum: float,
    delivered_equity_sum: float,
    post_lifecycle_equity_sum: Optional[float] = None,
) -> str:
    """The greppable one-liner for a capped-but-undeliverable book (`[WARN/VOL OVERLAY]`).

    (2026-11-12 defect B) When `post_lifecycle_equity_sum` is supplied the message names BOTH
    brackets, so the operator can tell a whole-lot loss from lifecycle attrition: the ceiling
    percentage alone used to be read as "lots ate 33%" when lots had only eaten 3pp.
    """
    capped_pct = float(capped_equity_sum) * 100.0
    delivered_pct = float(delivered_equity_sum) * 100.0
    if post_lifecycle_equity_sum is not None:
        post_pct = float(post_lifecycle_equity_sum) * 100.0
        gap_pp = post_pct - delivered_pct
        return (
            f"[WARN/VOL OVERLAY] 上限 {capped_pct:.2f}%（生命周期后 {post_pct:.2f}%）但整手后仅能交付 "
            f"{delivered_pct:.2f}%（整手缺口 {gap_pp:.2f}pp）—— 整手取整吃掉了大部分可交付幅度，"
            "已如实记录，未放大权重也未跳过整手取整。"
        )
    gap_pp = capped_pct - delivered_pct
    return (
        f"[WARN/VOL OVERLAY] 上限 {capped_pct:.2f}% 但整手后仅能交付 "
        f"{delivered_pct:.2f}%（缺口 {gap_pp:.2f}pp）—— 整手取整吃掉了大部分降风险幅度，"
        "已如实记录，未放大权重也未跳过整手取整。"
    )


# --------------------------------------------------------------------------- #
# (D7, 2026-11-30) `fill_deviation` -- CLOSE-DECISION vs NEXT-OPEN-FILL AUDIT
# --------------------------------------------------------------------------- #
# THE INCIDENT UNDER TEST. The 2026-11-30 ticket (chan_four_state_blend,
# `custom_astock_202609_20_new`) priced `300394.SZ` at 160.52 (the 2026-11-27 close) and the
# order filled at 148.25 at the 2026-11-28 open -- a -7.64% overnight gap -- while
# `vol_overlay_delivery_ok` / `vol_overlay_lifecycle_ok` both said `true` and NOTHING anywhere
# on the ticket mentioned a gap. Every equity number on that ticket
# (`model_equity_sum` / `capped_equity_sum` / `portfolio_vol_21d` / `equity_before`) is computed
# from REFERENCE-PRICE weights, so the entire risk chain silently assumed "close == fill".
#
# This block is the honest probe for that blind spot, and it is AUDIT ONLY:
#   * it is built AFTER every order field (action / shares / price / weights / trade_value) and
#     after the vol-overlay delivery verdicts are frozen;
#   * NO gate, sizing function, share calculation or lifecycle decision reads it back (grep
#     `fill_deviation` in this file: one builder call, one attach, one ERROR downgrade, two
#     prints -- nothing else);
#   * its ONLY write to an existing field is the D7 degradation rule below: an ERROR makes the
#     two `vol_overlay_*_ok` verdicts `None` (= NOT JUDGEABLE) instead of leaving a `true` that
#     the gap just falsified.
#
# DISCLOSED APPROXIMATION (unchanged by this block): the overnight gap itself is STILL NOT
# MODELLED. The proxy is the NEXT SESSION'S OPEN, not a real fill: no slippage, no partial
# fills, no intraday path, and the position still holds at the reference-price weight until the
# broker actually fills it. This block only makes the divergence OBSERVABLE after the fact.
#
#: Default (main-board 60/00) price limit. Also the block-level `threshold_pct` reference --
#: the AUTHORITATIVE band is the per-row `limit_pct` (see `classify_price_limit_pct`).
DEFAULT_PRICE_LIMIT_PCT = 0.10
#: ChiNext (300/301) and STAR market (688/689/588) daily limit.
GROWTH_BOARD_PRICE_LIMIT_PCT = 0.20
#: Beijing Stock Exchange (43/83/87/92 / .BJ) daily limit.
BSE_PRICE_LIMIT_PCT = 0.30
#: ST / *ST daily limit.
ST_PRICE_LIMIT_PCT = 0.05

FILL_DEVIATION_PROXY = "next_open"
FILL_DEVIATION_REASON_UNAVAILABLE = "next_open_unavailable"
FILL_DEVIATION_REASON_NO_ORDERS = "no_order_rows"

#: Severity brackets as a FRACTION OF THE BOARD LIMIT (NOT flat percentages): a 7.64% gap is a
#: HIGH on a 10% main board and only a WARN on a 20% ChiNext/STAR board.
FILL_DEVIATION_INFO_RATIO = 0.30
FILL_DEVIATION_WARN_RATIO = 0.70
FILL_DEVIATION_HIGH_RATIO = 1.00

#: `ERROR` = physically impossible under a single price basis (|gap| > the whole board limit):
#: the reference close and the next open cannot have come from the same adjusted series, so the
#: comparison -- and every reference-price number that fed the order -- is NOT JUDGEABLE.
FILL_DEVIATION_ERROR = "ERROR"
FILL_DEVIATION_HIGH = "HIGH"
FILL_DEVIATION_WARN = "WARN"
FILL_DEVIATION_INFO = "INFO"

#: Audit keys the ERROR degradation clears (they stay untouched for WARN/HIGH/INFO).
FILL_DEVIATION_DEGRADED_TICKET_KEYS = ("vol_overlay_delivery_ok", "vol_overlay_lifecycle_ok")


def classify_price_limit_pct(symbol: str, *, is_st: Optional[bool] = None) -> Optional[float]:
    """The board's daily price-limit `limit_pct` for `symbol`, or `None` for unlimited markets.

    Market & board bands:
      * US / HK equities & ETFs (`.HK`, 4-5 digit HK tickers, non-China alpha tickers such
        as `AAPL`/`SPY`/`BIL`) -> `None` (no statutory daily price-limit board; `is_st` is
        ignored outside China A-shares);
      * ST / *ST China A-shares (`is_st=True`) -> 5%;
      * Beijing Stock Exchange (`.BJ` or `43`/`83`/`87`/`92` prefixes) -> 30%;
      * ChiNext (`300`/`301`) and STAR equities/CDRs/ETFs (`688`/`689`/`588`) -> 20%;
      * everything else in China A-shares (main board `60`/`00`, standard `51`/`15`/`16`
        ETFs) -> 10%.

    DISCLOSED SIMPLIFICATIONS:
      * ST/*ST: the 5% band requires a trading-status feed (`is_st=True`); without one, ST
        names fall back to the 10% main-board band rather than guessing from display names.
      * `159xxx` SZSE ETFs: ChiNext-tracking `159xxx` ETFs (20%) share the `159` prefix with
        10% broad/sector ETFs and have no static mapping in this repo, so `15xxxx` stays at
        the conservative 10% default.
    """
    raw = str(symbol or "").strip().upper()
    code = raw.split(".")[0]
    if raw.endswith(".HK") or (
        code.isdigit() and len(code) in (4, 5) and not raw.endswith((".SH", ".SZ", ".BJ"))
    ):
        return None
    is_china = raw.endswith((".SH", ".SZ", ".BJ")) or (code.isdigit() and len(code) == 6)
    if not is_china:
        return None
    if is_st:
        return ST_PRICE_LIMIT_PCT
    if raw.endswith(".BJ") or code.startswith(("43", "83", "87", "92")):
        return BSE_PRICE_LIMIT_PCT
    if code.startswith(("688", "689", "300", "301", "588")):
        return GROWTH_BOARD_PRICE_LIMIT_PCT
    return DEFAULT_PRICE_LIMIT_PCT


def classify_fill_deviation_severity(deviation_pct: float, limit_pct: float) -> str:
    """Map `|deviation_pct| / limit_pct` onto the D7 bracket (30% / 70% / 100% of the band).

    Boundaries belong to the LOWER bracket ("≤3%" is INFO, "3%-7%" is WARN), so a gap of exactly
    30% of the band is still silent and exactly 100% of the band is still `HIGH`, not `ERROR`.
    """
    try:
        limit = float(limit_pct)
        deviation = abs(float(deviation_pct))
    except (TypeError, ValueError):
        return FILL_DEVIATION_ERROR
    if not np.isfinite(limit) or limit <= 0.0 or not np.isfinite(deviation):
        # A non-positive/undefined band cannot bound anything: the comparison is meaningless,
        # which is exactly what ERROR means here. NEVER silently report INFO.
        return FILL_DEVIATION_ERROR
    ratio = deviation / limit
    #: Float guard: 0.07/0.10 evaluates to 0.7000000000000001, which must stay in the WARN
    #: bracket ("3%-7%" including 7%). 1e-12 is far below any real price-resolution effect.
    tolerance = 1e-12
    if ratio <= FILL_DEVIATION_INFO_RATIO + tolerance:
        return FILL_DEVIATION_INFO
    if ratio <= FILL_DEVIATION_WARN_RATIO + tolerance:
        return FILL_DEVIATION_WARN
    if ratio <= FILL_DEVIATION_HIGH_RATIO + tolerance:
        return FILL_DEVIATION_HIGH
    return FILL_DEVIATION_ERROR


def evaluate_fill_deviation(
    order_rows: Sequence[Dict[str, Any]],
    *,
    as_of: Optional[str],
    next_open_by_symbol: Optional[Dict[str, float]],
    threshold_pct: float = DEFAULT_PRICE_LIMIT_PCT,
    limit_pct_fn: Any = None,
) -> Dict[str, Any]:
    """Build the ticket's `fill_deviation` block (`deviation_pct = (next_open - price) / price`).

    Every ACTUAL ORDER row (`action` BUY/SELL with `shares > 0`) is compared against the next
    session's open, using the row's own `price` (the reference close the whole ticket is sized
    from) as the denominator. Bars for `HOLD*` / `CANCEL_PENDING` / cash rows are records, not
    fills, so they are never checked.

    Three honest outcomes -- and NO fourth:
      * `{"checked": True, ...}` -- at least one order row had a usable `next_open`. `rows` holds
        only the WARN/HIGH/ERROR rows (an INFO row is deliberately NOT written); `exceeded` is
        true iff at least one row was written. A partially-resolved round still reports
        `checked: True` and simply omits the rows it could not measure.
      * `{"checked": False, "reason": "next_open_unavailable"}` -- no order row had a usable
        next open. The caller must then leave every verdict alone: missing data is NOT evidence.
      * `{"checked": False, "reason": "no_order_rows"}` -- there was nothing to fill.

    The `next_open` is NEVER guessed: no previous bar, no reference price, no fill estimate is
    substituted when it is unavailable (using the last close would report a permanent 0.0% gap).
    """
    limit_fn = limit_pct_fn or classify_price_limit_pct
    prices: Dict[str, float] = next_open_by_symbol or {}
    ordered: List[Tuple[str, float]] = []
    for row in order_rows or []:
        if not isinstance(row, dict):
            continue
        action = str(row.get("action") or "").strip().upper()
        if action not in ("BUY", "SELL"):
            continue
        try:
            shares = int(row.get("shares") or 0)
        except (TypeError, ValueError):
            shares = 0
        if shares <= 0:
            continue
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        try:
            reference = float(row.get("price"))
        except (TypeError, ValueError):
            continue
        if not np.isfinite(reference) or reference <= 0.0:
            continue
        ordered.append((symbol, reference))

    if not ordered:
        return {"checked": False, "reason": FILL_DEVIATION_REASON_NO_ORDERS}

    measured = 0
    rows_out: List[Dict[str, Any]] = []
    for symbol, reference in ordered:
        try:
            next_open = float(prices.get(symbol))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if not np.isfinite(next_open) or next_open <= 0.0:
            continue
        measured += 1
        deviation = (next_open - reference) / reference
        raw_limit = limit_fn(symbol)
        if raw_limit is None:
            advisory = classify_fill_deviation_severity(deviation, threshold_pct)
            severity = (
                FILL_DEVIATION_HIGH if advisory == FILL_DEVIATION_ERROR else advisory
            )
            limit_out: Optional[float] = None
        else:
            limit_val = float(raw_limit)
            severity = classify_fill_deviation_severity(deviation, limit_val)
            limit_out = round(limit_val, 4) if np.isfinite(limit_val) else None
        if severity == FILL_DEVIATION_INFO:
            continue
        rows_out.append(
            {
                "symbol": symbol,
                "reference_price": round(float(reference), 4),
                "next_open": round(float(next_open), 4),
                "deviation_pct": round(float(deviation), 4),
                "limit_pct": limit_out,
                "severity": severity,
            }
        )

    if measured == 0:
        return {"checked": False, "reason": FILL_DEVIATION_REASON_UNAVAILABLE}

    return {
        "checked": True,
        "as_of": (str(as_of) if as_of else None),
        "proxy": FILL_DEVIATION_PROXY,
        "threshold_pct": round(float(threshold_pct), 4),
        "exceeded": bool(rows_out),
        "rows": rows_out,
    }


def fill_deviation_has_error(block: Optional[Dict[str, Any]]) -> bool:
    """True iff any written row is `ERROR` (=> the delivery verdicts must be degraded to None)."""
    if not isinstance(block, dict):
        return False
    for row in block.get("rows") or []:
        if isinstance(row, dict) and str(row.get("severity") or "").upper() == FILL_DEVIATION_ERROR:
            return True
    return False


def degrade_vol_overlay_verdicts_on_fill_error(
    ticket_payload: Dict[str, Any],
    fill_deviation_block: Optional[Dict[str, Any]],
) -> List[str]:
    """(D7/B3) An `ERROR` deviation makes the two delivery verdicts NOT JUDGEABLE (`None`).

    `vol_overlay_delivery_ok` / `vol_overlay_lifecycle_ok` are computed from REFERENCE-PRICE
    weights. When a fill's reference close and next open do not even share one price basis
    (`|deviation|` > the whole board limit), those numbers describe a coordinate that does not
    exist, so leaving a `true` on the ticket would be a false all-clear -- the exact shape of the
    2026-11-30 incident. They are therefore set to `None`, which every reader already treats as
    "never evaluated / not judgeable" (the same convention `vol_cap_binding=None` uses).

    WARN / HIGH / INFO blocks, `checked: false` blocks and payloads without the two keys are
    left COMPLETELY untouched (`False`/`True` keep whatever the delivery evaluation said).

    Returns the keys actually degraded (empty list = no-op). Pure, no I/O.
    """
    if not fill_deviation_has_error(fill_deviation_block):
        return []
    degraded: List[str] = []
    for key in FILL_DEVIATION_DEGRADED_TICKET_KEYS:
        if key in ticket_payload:
            ticket_payload[key] = None
            degraded.append(key)
    return degraded


def format_fill_deviation_lines(block: Optional[Dict[str, Any]]) -> List[str]:
    """The greppable console lines for a `fill_deviation` block (nothing for INFO/empty).

    `[WARN/FILL DEVIATION]` for WARN/HIGH (recorded only -- no verdict is touched) and
    `[ERROR/FILL DEVIATION]` for ERROR (which also degrades the two `vol_overlay_*_ok` keys to
    `None`; the line says so, so an operator never reads `null` as a transient bug).
    """
    if not isinstance(block, dict) or not block.get("checked"):
        return []
    rows = [r for r in (block.get("rows") or []) if isinstance(r, dict)]
    if not rows:
        return []
    warn_rows = [r for r in rows if str(r.get("severity")) != FILL_DEVIATION_ERROR]
    error_rows = [r for r in rows if str(r.get("severity")) == FILL_DEVIATION_ERROR]
    def _fmt_limit(lp: Any) -> str:
        return f"limit {float(lp):.0%}" if lp is not None else "limit N/A"

    lines: List[str] = []
    if warn_rows:
        parts = [
            f"{r.get('symbol')} {float(r.get('deviation_pct') or 0.0):+.2%}"
            f"/{_fmt_limit(r.get('limit_pct'))}[{r.get('severity')}]"
            for r in warn_rows
        ]
        lines.append(
            "[WARN/FILL DEVIATION] 参考收盘价与次日开盘偏离超阈值: "
            + ", ".join(parts)
            + " -- 仅记录(隔夜跳空未建模; 下单量/权重/离场判定均未改变)。"
        )
    if error_rows:
        parts = [
            f"{r.get('symbol')} {float(r.get('deviation_pct') or 0.0):+.2%}"
            f"/{_fmt_limit(r.get('limit_pct'))}"
            for r in error_rows
        ]
        lines.append(
            "[ERROR/FILL DEVIATION] 偏离超出该板块涨跌停，参考价与次日开盘不属于同一价格基准"
            "(复权/拆股错位): " + ", ".join(parts)
            + " -- vol_overlay_delivery_ok / vol_overlay_lifecycle_ok 若存在则置为 null(不可判定)。"
        )
    return lines


def resolve_next_open_prices(
    symbols: Sequence[str],
    *,
    as_of_date: Optional[str],
    frames: Optional[Dict[str, Any]] = None,
    cache_dir: Optional[str] = None,
    provider: Optional[str] = None,
    use_cache: bool = True,
) -> Dict[str, float]:
    """Next-session OPEN per symbol, from data this process ALREADY has (never a download).

    Two sources, in this order:
      1. the in-memory frames this run loaded (a REPLAY of a past session can legitimately
         carry bars after `as_of_date`; the pricing path truncates them, this audit may not);
      2. the EXISTING local DuckDB cache, opened `read_only=True` and queried for the first bar
         strictly after `as_of_date`. A missing cache file is not created, and no provider call
         is made here -- "取不到就不猜" is the contract.

    `provider="synthetic"` is skipped on purpose: synthetic series are generated per run and
    never live in the shared cache, so reading that cache for a synthetic round could mix an
    unrelated dataset into a test fixture. Callers pass `use_cache=False` (`--no-cache`) for the
    same guarantee.

    Unknown/NaN/non-positive values are simply ABSENT from the returned dict -- there is no
    sentinel, no fallback to the reference price, and no last-close substitution.
    """
    wanted = [str(s).strip() for s in (symbols or []) if str(s or "").strip()]
    if not wanted or not as_of_date:
        return {}
    try:
        as_of_ts = pd.Timestamp(str(as_of_date)).normalize()
    except (TypeError, ValueError):
        return {}

    found: Dict[str, float] = {}

    def _take(df: Any) -> Optional[float]:
        if df is None or getattr(df, "empty", True):
            return None
        try:
            if "Open" not in df.columns:
                return None
            idx = df.index
            if isinstance(idx, pd.DatetimeIndex):
                if idx.tz is not None:
                    idx = idx.tz_localize(None)
                idx = idx.normalize()
            else:
                try:
                    idx = pd.to_datetime(idx)
                    if getattr(idx, "tz", None) is not None:
                        idx = idx.tz_localize(None)
                    idx = idx.normalize()
                except (TypeError, ValueError):
                    return None
            after = df.loc[idx > as_of_ts]
        except (TypeError, ValueError, KeyError):
            return None
        if after is None or after.empty:
            return None
        try:
            value = float(after["Open"].iloc[0])
        except (TypeError, ValueError, IndexError):
            return None
        if not np.isfinite(value) or value <= 0.0:
            return None
        return value

    for symbol in wanted:
        value = _take((frames or {}).get(symbol))
        if value is not None:
            found[symbol] = value

    remaining = [s for s in wanted if s not in found]
    if not remaining or not use_cache or not cache_dir or not provider:
        return found
    if str(provider).strip().lower() == "synthetic":
        return found
    cache_provider = _cache_provider_key(provider)
    if not cache_provider:
        return found
    db_path = os.path.join(str(cache_dir), "cache.duckdb")
    if not os.path.exists(db_path):
        return found
    try:
        from common.duckdb_cache import DuckDBCache

        cache = DuckDBCache(db_path, read_only=True)
    except Exception as exc:  # corrupt / locked / unreadable cache -> checked:false, never a guess
        print(f"[WARN/FILL DEVIATION] 本地缓存无法只读打开（{exc}）；next_open 视为不可得。")
        return found
    start = (as_of_ts + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    end = (as_of_ts + pd.Timedelta(days=14)).strftime("%Y-%m-%d")
    for symbol in remaining:
        try:
            bars = cache.query_bars(cache_provider, symbol, start=start, end=end, adjust="qfq")
        except Exception:
            continue
        value = _take(bars)
        if value is not None:
            found[symbol] = value
    return found


def _cache_provider_key(provider: Any) -> Optional[str]:
    """Map the CLI provider name (`marketdb`) to the key the DuckDB cache stores.

    `CachedDataProvider` keys every bar by `type(inner_provider).__name__`
    (`MarketDBDataProvider`, `YFinanceDataProvider`, ...), NOT by the CLI alias, so a raw
    `query_bars("marketdb", ...)` would silently return nothing. Resolved through the provider
    REGISTRY (class lookup only -- no instantiation, no network); an unrecognised name is passed
    through unchanged in case a caller already supplied the class name.
    """
    name = str(provider or "").strip()
    if not name:
        return None
    try:
        from common.data import _PROVIDER_REGISTRY

        provider_cls = _PROVIDER_REGISTRY.get(name.lower())
        if provider_cls is not None:
            return provider_cls.__name__
    except Exception:
        pass
    return name


def format_vol_scope_alert_line(
    vol_overlay: Optional[Dict[str, Any]],
    health_report: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Honest SCOPE caption for a BINDING `stage1` ceiling (2026-11-16).

    The old banner said only "上限生效: 模型权益 75.02% -> 39.57%", which reads as a risk
    improvement. The physics is different: `realized_vol_21d` is a CROSS-SECTIONAL MEDIAN of
    single-name vols compared against a PORTFOLIO target, so the "cap" is mostly a standing
    position cut -- the 2022-2026 ablation measured it binding on 100% of trading days
    (CAGR 14.19% -> 6.04%, Sharpe 1.173 -> 1.128, paired-bootstrap CI straddling 0).

    Prints NOTHING for portfolio scope (that banner's own numbers are already the portfolio
    comparison) and nothing for a non-binding round. `vol_scope_ratio` /
    `vol_portfolio_ew_21d` are read from the health report WHEN PRESENT (Stage-1's scope
    diagnostic); when absent that clause is simply omitted -- an unavailable diagnostic must
    never crash the ticket nor be invented.

    CROSS-REFERENCE (audited 2026-11-16, both literals pinned by
    `pipeline/tests/test_ticket_audit_fields.py`): the closing pointer
    `…当前仓位变动方向见票面 EQUITY DIRECTION。` can never dangle. Its ONLY print site is
    nested under the binding banner in `main()`, while
    `equity_direction_block = compute_equity_direction(...)`, the
    `format_equity_direction_line(...)` print and the `ticket_payload["equity_direction"]`
    attach are all unconditional top-level statements later in the SAME function -- and
    `main()` contains no `sys.exit` and no early `return`/`raise` between the two, so a run
    that emits this caption always emits the direction line (and carries the block). Renaming
    either tag silently breaks the pointer.
    """
    if not isinstance(vol_overlay, dict):
        return None
    if vol_overlay.get("scope_applied") != VOL_CEILING_SCOPE_STAGE1:
        return None
    if not vol_overlay.get("binding"):
        return None
    report = health_report or {}
    nested = report.get("volatility_targeting")
    vt: Dict[str, Any] = nested if isinstance(nested, dict) else {}

    def _get(key: str) -> Any:
        if key in vt and vt[key] is not None:
            return vt[key]
        return report.get(key)

    median = vol_overlay.get("realized_vol_21d")
    median_txt = f"{float(median):.1%}" if isinstance(median, (int, float)) else "N/A"
    ew_vol = _get("vol_portfolio_ew_21d")
    ratio = _get("vol_scope_ratio")
    comparison = ""
    try:
        if ew_vol is not None:
            comparison = f"，同窗口等权组合口径约 {float(ew_vol):.1%}"
            if ratio is not None:
                comparison += f"({float(ratio):.2f}x)"
    except (TypeError, ValueError):
        comparison = ""
    return (
        f"口径提示: 因子基于单名波动率横截面中位数({median_txt}){comparison}；"
        "上限语义=仓位削减(ablation 2022-2026: 触发 100% 交易日, "
        "CAGR 14.19%->6.04%, Sharpe 1.173->1.128, 差异不显著)，不等于风险改善。"
        "当前仓位变动方向见票面 EQUITY DIRECTION。"
    )


def reconcile_delivered_weight_budget(
    rows: List[Dict[str, Any]],
    *,
    portfolio_value: float,
    cash_proxy: Optional[str] = None,
    lot_size_fn: Optional[Any] = None,
    tolerance: float = WEIGHT_BUDGET_TOLERANCE,
) -> Dict[str, Any]:
    """Stamp `target_weight_effective` and keep `Σ effective <= 1` (D4).

    Always: every row gets `target_weight_effective = target_shares * price / NAV` (cash
    proxy: the NAV residual).  That is the number the book can actually deliver AFTER
    whole-lot rounding, and the one `account_state.lifecycle_states.current_weight` now
    persists.

    When `Σ effective` still exceeds 1 because a lot rounded UP above its target, whole
    lots are shaved off the SMALLEST delivered positions first (`action == "BUY"` rows with
    a real delta only -- a ticket may not invent a SELL), and `rounding_rebalanced` is set.
    The function is idempotent, so the caller runs it once before the delivered-cap pass
    (where shaving is still allowed) and once after it (to refresh the stamp on rows whose
    quantity the cap just clamped).

    Pure arithmetic on plain dicts (no I/O) so it is unit-testable offline.
    """
    lot_size_fn = lot_size_fn or resolve_lot_size
    pv = float(portfolio_value or 0.0)
    summary: Dict[str, Any] = {
        "rounding_rebalanced": False,
        "target_weight_sum": 0.0,
        "equity_weight_sum": 0.0,
        "cash_weight_effective": None,
        "budget_ok": True,
        "shaved_rows": [],
    }
    if pv <= 0 or not rows:
        return summary

    equity = [r for r in rows if not (cash_proxy is not None and r.get("symbol") == cash_proxy)]
    cash_rows = [r for r in rows if cash_proxy is not None and r.get("symbol") == cash_proxy]

    def eff(row: Dict[str, Any]) -> float:
        return market_value_weight(
            row.get("target_shares"), row.get("price"), pv
        )

    total = float(sum(eff(r) for r in equity))
    guard = 0
    while total > 1.0 + tolerance and guard < 100000:
        guard += 1
        candidates: List[Tuple[float, Dict[str, Any], int]] = []
        for r in equity:
            if str(r.get("action") or "").strip().upper() != "BUY":
                continue
            lot = max(1, int(lot_size_fn(str(r.get("symbol") or "")) or 1))
            if int(r.get("delta_shares") or 0) < lot:
                continue
            candidates.append((eff(r), r, lot))
        if not candidates:
            break
        candidates.sort(key=lambda item: item[0])
        _w, row, lot = candidates[0]
        price = _row_weight(row, "price")
        if price <= 0.0:
            break
        excess_value = (total - 1.0) * pv
        # `- 1e-9` on the lot count, not on the weights: `total - 1.0` is 0.02000000000000002
        # for a 1.02 book, and a bare `ceil` would then shave ONE LOT TOO MANY.
        lots = int(np.ceil(excess_value / (lot * price) - 1e-9))
        lots = max(1, min(lots, int(row.get("delta_shares") or 0) // lot))
        shaved = lots * lot
        row["target_shares"] = int(row.get("target_shares") or 0) - shaved
        row["delta_shares"] = int(row.get("delta_shares") or 0) - shaved
        row["shares"] = int(abs(row["delta_shares"]))
        row["trade_value"] = float(row["delta_shares"]) * price
        row["trade_value_rmb"] = row["trade_value"]
        block = _detail_block(row, "weight_budget")
        if block is not None:
            block["shaved_shares"] = int(block.get("shaved_shares") or 0) + shaved
        detail = row.get("detail_reason")
        if isinstance(detail, dict) and isinstance(detail.get("lot_rounding"), dict):
            detail["lot_rounding"]["shares"] = int(row["delta_shares"])
        summary["rounding_rebalanced"] = True
        summary["shaved_rows"].append(row.get("symbol"))
        total = float(sum(eff(r) for r in equity))

    for r in equity:
        r["target_weight_effective"] = round(eff(r), TARGET_WEIGHT_EFFECTIVE_DECIMALS)
    summary["equity_weight_sum"] = round(total, TARGET_WEIGHT_EFFECTIVE_DECIMALS)

    total_effective = total
    if cash_rows:
        # A cash-proxy row carries no share quantity (`target_shares` is 0 by construction),
        # so the only truthful "delivered weight" it can state is the NAV left over.
        cash_eff = max(0.0, 1.0 - total)
        for r in cash_rows:
            r["target_weight_effective"] = round(cash_eff, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
        total_effective = total + cash_eff
        summary["cash_weight_effective"] = round(cash_eff, TARGET_WEIGHT_EFFECTIVE_DECIMALS)

    summary["target_weight_sum"] = round(total_effective, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
    summary["budget_ok"] = bool(-tolerance <= total_effective <= 1.0 + tolerance)
    return summary


def guard_nearest_buy_lots_against_vol_ceiling(
    rows: List[Dict[str, Any]],
    *,
    capped_equity_sum: Optional[float],
    binding: bool,
    portfolio_value: float,
    cash_proxy: Optional[str] = None,
    lot_size_fn: Optional[Any] = None,
    tolerance: float = WEIGHT_BUDGET_TOLERANCE,
) -> Dict[str, Any]:
    """Pull `--lot-round-nearest` upward-rounded BUY lots back to floor when they breach a binding Stage-1 vol ceiling.

    Pure arithmetic on plain dicts (no I/O). No-op unless `binding=True`, `capped_equity_sum`
    is finite `> 0`, `portfolio_value > 0`, and `Σ eff(equity) > capped_equity_sum + tolerance`.
    Never shaves floor-rounded BUY rows (`delta_shares <= floor_shares`) or non-BUY rows.
    """
    lot_size_fn = lot_size_fn or resolve_lot_size
    pv = float(portfolio_value or 0.0)
    summary: Dict[str, Any] = {
        "applied": False,
        "clamped_rows": [],
        "reverted_to_flat": [],
        "equity_weight_sum_before": 0.0,
        "equity_weight_sum_after": 0.0,
    }
    try:
        cap = float(capped_equity_sum)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return summary
    if not binding or not np.isfinite(cap) or cap <= 0.0 or pv <= 0.0 or not rows:
        return summary

    equity = [r for r in rows if not (cash_proxy is not None and r.get("symbol") == cash_proxy)]

    def eff(row: Dict[str, Any]) -> float:
        return market_value_weight(row.get("target_shares"), row.get("price"), pv)

    def _raw_buy_shares(row: Dict[str, Any]) -> Optional[float]:
        detail = row.get("detail_reason")
        lot_blk = detail.get("lot_rounding") if isinstance(detail, dict) else None
        raw_val = None
        if isinstance(lot_blk, dict) and lot_blk.get("target_shares_raw") is not None:
            raw_val = lot_blk.get("target_shares_raw")
        elif row.get("raw_shares") is not None:
            raw_val = row.get("raw_shares")
        if raw_val is None:
            return None
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            return None
        return val if np.isfinite(val) else None

    total = float(sum(eff(r) for r in equity))
    summary["equity_weight_sum_before"] = round(total, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
    summary["equity_weight_sum_after"] = summary["equity_weight_sum_before"]
    if total <= cap + tolerance:
        return summary

    guard = 0
    while total > cap + tolerance and guard < 100000:
        guard += 1
        candidates: List[Tuple[float, float, str, Dict[str, Any], int]] = []
        for r in equity:
            if str(r.get("action") or "").strip().upper() != "BUY":
                continue
            sym = str(r.get("symbol") or "")
            lot = max(1, int(lot_size_fn(sym) or 1))
            delta_sh = int(r.get("delta_shares") or 0)
            if delta_sh < lot:
                continue
            raw_sh = _raw_buy_shares(r)
            if raw_sh is None:
                continue
            floor_sh = round_buy_shares_to_lot(raw_sh, lot, nearest=False)
            if delta_sh <= floor_sh:
                continue
            price = _row_weight(r, "price")
            if price <= 0.0:
                continue
            overshoot = (float(delta_sh) - float(raw_sh)) / float(lot)
            candidates.append((-overshoot, eff(r), sym, r, lot))
        if not candidates:
            break
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        _, _, sym, row, lot = candidates[0]
        price = _row_weight(row, "price")
        row["target_shares"] = int(row.get("target_shares") or 0) - lot
        row["delta_shares"] = int(row.get("delta_shares") or 0) - lot
        row["shares"] = int(abs(row["delta_shares"]))
        row["trade_value"] = float(row["delta_shares"]) * price
        row["trade_value_rmb"] = row["trade_value"]
        detail = row.get("detail_reason")
        if isinstance(detail, dict):
            lot_blk = detail.setdefault("lot_rounding", {})
            if isinstance(lot_blk, dict):
                lot_blk["shares"] = int(abs(row["delta_shares"]))
                lot_blk["vol_ceiling_clamped"] = True
        if int(row.get("current_shares") or 0) == 0 and int(row.get("target_shares") or 0) == 0:
            row["action"] = "HOLD_FILTERED"
            if sym and sym not in summary["reverted_to_flat"]:
                summary["reverted_to_flat"].append(sym)
        if sym and sym not in summary["clamped_rows"]:
            summary["clamped_rows"].append(sym)
        summary["applied"] = True
        total = float(sum(eff(r) for r in equity))

    summary["equity_weight_sum_after"] = round(total, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
    return summary


def merge_weight_budget_summaries(
    base: Dict[str, Any], update: Dict[str, Any]
) -> Dict[str, Any]:
    """Fold a second `reconcile_delivered_weight_budget` pass into the first (D4).

    The refresh pass (after the delivered-cap clamp) must not lose the "we had to shave
    lots / normalize weights" verdict the first pass recorded.
    """
    merged = dict(base or {})
    for key in ("rounding_rebalanced",):
        merged[key] = bool((base or {}).get(key)) or bool((update or {}).get(key))
    for key in ("weights_normalized", "weight_normalization_partial"):
        merged[key] = bool((base or {}).get(key)) or bool((update or {}).get(key))
    for key in ("target_weight_sum", "equity_weight_sum", "cash_weight_effective", "budget_ok"):
        if key in (update or {}):
            merged[key] = (update or {}).get(key)
    shaved: List[Any] = []
    for src in (base or {}, update or {}):
        for sym in src.get("shaved_rows") or []:
            if sym not in shaved:
                shaved.append(sym)
    merged["shaved_rows"] = shaved
    return merged


def collect_mv_cap_breaches(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Ticket-level summary of every delivered market-value cap breach (D4).

    `apply_market_value_cap` records the verdict inside `detail_reason.mv_cap`; a breach
    that only lives there is invisible to an operator reading the ticket header (the
    2026-11-09 601919.SH case: 21.19% delivered against a 20% cap, undiscovered).
    """
    breaches: List[Dict[str, Any]] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        block = (r.get("detail_reason") or {}).get("mv_cap") or {}
        if not block.get("breached"):
            continue
        breaches.append({
            "symbol": r.get("symbol"),
            "market_value_weight": block.get("market_value_weight"),
            "cap": block.get("cap"),
            "enforced": bool(block.get("enforced")),
            "clamped": bool(block.get("clamped")),
        })
    return breaches


# ---------------------------------------------------------------------------
# (2026-11-16 incident) Ticket-level DIRECTION reporting
# ---------------------------------------------------------------------------
#
# THE DEFECT THIS CLOSES.  The 2026-11-16 run printed the 110-column
# `RISK ALERT / VOL OVERLAY` banner ("上限生效 模型权益 75.02% -> 39.57%") and then issued
# NET BUYING of 14,193 RMB, taking the equity book from 25.1% to 32.3%.  Both statements
# are true -- the ceiling binds the TARGET VECTOR, while the LIVE book sat well BELOW that
# ceiling, so closing the gap had to be done with buys -- but nothing on the ticket said
# so, and to an operator "cap binding" reads as "the book was de-risked today".
#
# The block below is that missing sentence.  It is computed from the DELIVERED rows only
# (`current_weight` -> `target_weight_effective`), so it can never disagree with the
# printed order lines.  AUDIT ONLY: it is built after every order field is frozen and is
# read back by nothing -- no order, share count, price, target weight or `trade_value`
# depends on it.

#: |`equity_after - equity_before`| at or below this (in percentage points) reads as FLAT.
#: Chosen to match the ticket's printed 1-decimal percentages: a 0.5pp move is the
#: smallest change that survives the rounding on both sides.
EQUITY_DIRECTION_FLAT_BAND_PP = 0.5

#: Boundary slack for the band above. `0.195 - 0.200` is `-0.0050000000000000044`, i.e.
#: exactly-half-a-point arithmetic lands on the WRONG side of a bare `<` comparison and
#: would report REDUCE for a move the docs call FLAT. Strict `>` / `<` is kept (`at the band`
#: is FLAT) with just enough epsilon to absorb float representation noise.
_EQUITY_DIRECTION_PP_EPS = 1e-9


def compute_equity_direction(
    rows: Iterable[Dict[str, Any]],
    *,
    cash_proxy: Optional[str] = None,
    vol_overlay: Optional[Dict[str, Any]] = None,
    flat_band_pp: float = EQUITY_DIRECTION_FLAT_BAND_PP,
) -> Dict[str, Any]:
    """The equity book's DIRECTION, stated once at the ticket's top level (2026-11-16).

    `equity_before`  = `Σ current_weight`      (what the book held before today's orders)
    `equity_after`   = `Σ target_weight_effective` (what the ticket actually DELIVERS)
    `delta_pp`       = (after - before) * 100
    `net_trade_value_rmb` = `Σ trade_value_rmb` (negative = net sell)

    The cash-proxy row is EXCLUDED: its `trade_value_rmb` is the mirror image of the
    equity legs (written as `-equity_trades_val` by the cash reconciliation), so counting
    it would always net the ticket to zero and destroy the direction signal.

    `target_weight_effective` is the delivered weight stamped by
    `reconcile_delivered_weight_budget`; when a caller hands over rows from before that
    pass (or a hand-built test row) it falls back to `target_weight`, which is the stated
    target -- a disclosed approximation, never a silent zero.

    `direction` is ADD / REDUCE / FLAT at `±flat_band_pp`.

    `interpretation_note` fires ONLY when the vol ceiling bound AND the book was net ADDED.
    That is exactly the 2026-11-16 shape, and the wording exists to stop the contradiction
    from being read as a de-risk: the ceiling capped the TARGET vector, the live book was
    below that ceiling, so the delta had to be bought.  The numbers are interpolated, never
    hardcoded, so the note stays true on a different day.

    Pure arithmetic on plain dicts (no I/O) so it is unit-testable offline.
    """
    equity_before = 0.0
    equity_after = 0.0
    net_trade_value = 0.0
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        if cash_proxy is not None and str(r.get("symbol") or "") == str(cash_proxy):
            continue
        equity_before += _row_weight(r, "current_weight")
        if r.get("target_weight_effective") is None:
            equity_after += _row_weight(r, "target_weight")
        else:
            equity_after += _row_weight(r, "target_weight_effective")
        net_trade_value += _row_weight(r, "trade_value_rmb")

    delta_pp = (equity_after - equity_before) * 100.0
    try:
        band = float(flat_band_pp)
    except (TypeError, ValueError):
        band = EQUITY_DIRECTION_FLAT_BAND_PP
    if delta_pp > band + _EQUITY_DIRECTION_PP_EPS:
        direction = "ADD"
    elif delta_pp < -(band + _EQUITY_DIRECTION_PP_EPS):
        direction = "REDUCE"
    else:
        direction = "FLAT"

    # `None` (not `False`) when the strategy carries no vol overlay at all: "the ceiling
    # was never evaluated" and "the ceiling was evaluated and did not bind" are different
    # facts, and only the second one may be read as "no cap pressure".
    vol_cap_binding: Optional[bool] = None
    if isinstance(vol_overlay, dict):
        vol_cap_binding = bool(vol_overlay.get("binding"))

    interpretation_note: Optional[str] = None
    if vol_cap_binding and direction == "ADD":
        capped = vol_overlay.get("capped_equity_sum")
        try:
            capped_txt = f"{float(capped):.1%}"
        except (TypeError, ValueError):
            capped_txt = "上限值未记录"
        interpretation_note = (
            f"上限绑定的对象是目标向量（{capped_txt}），而当前真实仓位（{equity_before:.1%}）"
            f"低于该上限，因此本次差量必须靠买入兑现"
            f"（净买入 ¥{net_trade_value:,.0f}，{delta_pp:+.1f}pp）；"
            "“上限生效”与“今日加仓”同时成立，切勿读成今日在降风险。"
        )

    return {
        "equity_before": round(equity_before, 6),
        "equity_after": round(equity_after, 6),
        "delta_pp": round(delta_pp, 2),
        "net_trade_value_rmb": round(net_trade_value, 2),
        "direction": direction,
        "vol_cap_binding": vol_cap_binding,
        "interpretation_note": interpretation_note,
    }


def format_equity_direction_line(equity_direction: Dict[str, Any]) -> str:
    """One grep-able Chinese line for `compute_equity_direction`'s verdict (2026-11-16).

    The literal tag `EQUITY DIRECTION` is part of the contract -- the vol-ceiling caption
    points the reader at it ("...当前仓位变动方向见票面 EQUITY DIRECTION"), so renaming the
    tag would silently break that cross-reference.
    """
    block = equity_direction or {}
    label = {"ADD": "加仓", "REDUCE": "减仓", "FLAT": "持平"}.get(
        str(block.get("direction") or ""), "未知"
    )
    verb = {"ADD": "净买入", "REDUCE": "净卖出", "FLAT": "净成交"}.get(
        str(block.get("direction") or ""), "净成交"
    )
    try:
        delta_pp = float(block.get("delta_pp") or 0.0)
    except (TypeError, ValueError):
        delta_pp = 0.0
    try:
        net = float(block.get("net_trade_value_rmb") or 0.0)
    except (TypeError, ValueError):
        net = 0.0
    before = float(block.get("equity_before") or 0.0)
    after = float(block.get("equity_after") or 0.0)
    return (
        f"[INFO/EQUITY DIRECTION] 权益方向: {label} {delta_pp:+.1f}pp"
        f"（{verb} ¥{abs(net):,.0f}）| 前 {before:.1%} -> 后 {after:.1%}"
    )


def is_partial_trim(action: Any, target_weight: Any) -> bool:
    """TRUE when a SELL row keeps the name instead of exiting it (2026-11-16).

    Companion to `is_liquidation`, NOT a replacement and NOT folded into it:
    `is_liquidation` is pinned to `common.position_lifecycle.is_liquidation_event`, i.e.
    `action == "SELL"`, because at least three gates write a 0.0 target while trading
    nothing and `CANCEL_PENDING` is a never-held record -- its meaning must not move.  This
    key answers the narrower question an operator asks of a SELL row: "did it exit the name
    or just trim it?".  2026-11-16 rows: 600660.SH (-2.3%) and 601919.SH (-2.2%) are
    partial trims; 600362.SH (target 0) is a full exit.
    """
    if str(action or "").strip().upper() != "SELL":
        return False
    try:
        tgt = float(target_weight)
    except (TypeError, ValueError):
        return False
    if not np.isfinite(tgt):
        return False
    return bool(tgt > 0.0)


# ---------------------------------------------------------------------------
# (2026-11-16) SECTOR MAP PROVENANCE -- make the silent code-prefix fallback self-declaring
# ---------------------------------------------------------------------------
#
# `blend_base._get_symbol_sector` classifies a symbol through `CHINA_EQUITY_SECTORS` and
# falls back to a CODE-PREFIX bucket (`sec_60` for 600900.SH / 长江电力, `sec_00` for
# 000999.SZ / 华润三九) for every name the table does not list. That fallback is not a
# sector: it groups by code range, so `max_assets_per_sector` throttling is INERT for those
# names -- which is why 600900.SH was actually bought on 2026-11-16. Recording the gap in
# the mapping is a `BASE_VERSION` bump on the blend engine and would cold-start
# `prior_state`, so the mapping is deliberately NOT changed here.
#
# What this layer adds is PROVENANCE ONLY: `sector_source` says which branch produced the
# `sector` value beside it, plus ONE aggregate WARN line naming the affected symbols.
# No `sector` / `throttled` / `throttle_state` value and no order field is touched.

#: The symbol is a key of `CHINA_EQUITY_SECTORS` -- the sector is a real industry bucket.
SECTOR_SOURCE_MAP = "map"
#: Not a key: the sector is the meaningless code-prefix bucket, throttling is inert.
SECTOR_SOURCE_CODE_PREFIX_FALLBACK = "code_prefix_fallback"
#: The mapping could not be imported, or no symbol was handed over -- no claim is made.
SECTOR_SOURCE_UNKNOWN = "unknown"

#: Distinguishes "caller did not override the table" from `sector_map=None` ("no table").
_SECTOR_MAP_UNSET = object()


def resolve_sector_source(symbol: Any, *, sector_map: Any = _SECTOR_MAP_UNSET) -> str:
    """Which branch of `_get_symbol_sector` classified `symbol`, as an audit label.

    * `"map"`                  -- the symbol is a key of `CHINA_EQUITY_SECTORS`;
    * `"code_prefix_fallback"` -- it is not, so `sector` is a code-prefix bucket and sector
                                  throttling is inert for this name;
    * `"unknown"`              -- the table is unavailable (the defensive `try/except` at
                                  the top of this module), or no symbol was supplied.

    Never raises: an audit label must not be able to fail a ticket.
    """
    mapping = CHINA_EQUITY_SECTORS if sector_map is _SECTOR_MAP_UNSET else sector_map
    if not isinstance(mapping, dict):
        return SECTOR_SOURCE_UNKNOWN
    if symbol is None:
        return SECTOR_SOURCE_UNKNOWN
    try:
        sym = str(symbol).strip()
    except Exception:  # pragma: no cover - pathological __str__, still never raises
        return SECTOR_SOURCE_UNKNOWN
    if not sym:
        return SECTOR_SOURCE_UNKNOWN
    return SECTOR_SOURCE_MAP if sym in mapping else SECTOR_SOURCE_CODE_PREFIX_FALLBACK


def format_sector_map_fallback_warning(
    rows: Iterable[Dict[str, Any]],
) -> Optional[str]:
    """ONE aggregate WARN line naming rows whose sector came from the code-prefix fallback.

    Returns `None` -- i.e. prints nothing -- when no row resolved through the fallback
    (`"map"` and `"unknown"` rows never trigger it: the latter is not a proven fallback).
    Read-only: it scans `detail_reason.sector_throttle` and never writes a row.
    """
    fallback_symbols: List[str] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        detail = row.get("detail_reason")
        block = detail.get("sector_throttle") if isinstance(detail, dict) else None
        if not isinstance(block, dict):
            continue
        if block.get("sector_source") != SECTOR_SOURCE_CODE_PREFIX_FALLBACK:
            continue
        sym = str(row.get("symbol") or "").strip()
        if sym and sym not in fallback_symbols:
            fallback_symbols.append(sym)
    if not fallback_symbols:
        return None
    return (
        f"[WARN/SECTOR MAP] 以下标的的行业取自代码前缀兜底(非产业分类): "
        f"{', '.join(fallback_symbols)} —— 行业节流(max_assets_per_sector)对它们是空转的"
        "(sector_source=code_prefix_fallback)，请人工核对这些名字的行业实际集中度。"
    )


def classify_sector_throttle(
    *,
    sector: Any,
    current_sector_holdings: Any,
    max_allowed: Any,
    already_held: bool,
    symbol: Any = None,
    sector_map: Any = _SECTOR_MAP_UNSET,
) -> Dict[str, Any]:
    """The `detail_reason["sector_throttle"]` block, with a TRUTHFUL verdict (2026-11-16).

    THE DEFECT THIS CLOSES.  `throttled` used to be the hardcoded literal `False`, i.e. the
    block claimed "sector throttle checked and cleared" on every row, including rows a full
    sector should have blocked -- a verdict nobody computed.

    WHAT THIS SCRIPT CAN AND CANNOT KNOW.  The live runner has NO throttle of its own:
    `max_assets_per_sector` is only READ here (resolved once from `params`), while the real
    admission rule lives in the blend weight layer
    (`pipeline/research/blend/blend_base.py`, thrust candidate selection over
    `sector_counts[sec] < allowed_sec_cap`, where `adaptive_sector_throttle` may raise the
    cap).  So this is an INFERENCE from the delivered book, never a re-execution of the
    rule:

      * `throttled = (not already_held) and current_sector_holdings >= max_allowed`
        -- the row is a NEW entry into a sector already at its asset cap;
      * `throttle_state` is always present and says how strong the claim is:
          - `"binding"`     -- the inference above holds;
          - `"not_binding"` -- the cap is disabled (`<= 0`), the name is an incumbent
                              (the throttle only gates ADMISSION, never an existing
                              holding), or the sector still has free slots;
          - `"cannot_prove"`-- inputs unusable (`None` / non-numeric); the block says so
                              rather than inventing a verdict.
      * `throttled_reason` is added when True, `throttle_note` when False -- a reader must
        never have to guess which side of the cap the row was on, nor which layer owns the
        rule.
      * `sector_source` (2026-11-16, additive) states WHICH branch produced `sector`:
          - `"map"`                  -- `symbol` is a key of `CHINA_EQUITY_SECTORS`;
          - `"code_prefix_fallback"` -- it is not, so `sector` is a code-prefix bucket
                                        (`sec_60` / `sec_00`) and the cap above is inert for
                                        this name; the ticket prints ONE aggregate WARN line
                                        naming such symbols;
          - `"unknown"`              -- the table could not be imported or no `symbol` was
                                        supplied; no claim is made.

    `sector`, `throttled` and `throttle_state` keep their exact previous meaning and values:
    the provenance key is the only addition, and the caller's `symbol` is used for it ALONE
    (never to re-derive `sector`).

    2026-11-16 inputs (1 holding per sector against `max 3`) therefore render
    `throttled=False` + `throttle_state="not_binding"`, exactly as they should.

    Note the inference is one-sided: a sector AT its cap with a flat, zero-target name can
    also be a name the model simply did not pick.  That is why the state is named
    "binding" (the constraint held) instead of claiming an order was suppressed.
    """
    sector_name = sector
    try:
        counts: Optional[int] = (
            None if current_sector_holdings is None else int(current_sector_holdings)
        )
    except (TypeError, ValueError):
        counts = None
    try:
        cap: Optional[int] = None if max_allowed is None else int(max_allowed)
    except (TypeError, ValueError):
        cap = None

    block: Dict[str, Any] = {
        "sector": sector_name,
        "max_allowed": cap,
        "current_sector_holdings": counts,
        "throttled": False,
        "throttle_state": "cannot_prove",
        # PROVENANCE, not a verdict: says whether `sector` above is a real industry bucket
        # or the meaningless code-prefix fallback (see the block comment above). Placed
        # here so it is present on EVERY return path, including `cannot_prove`.
        "sector_source": resolve_sector_source(symbol, sector_map=sector_map),
    }
    if counts is None or cap is None:
        block["throttle_note"] = (
            "节流输入缺失（行业/上限/持仓数任一不可用），无法判定本次是否受行业名额约束；"
            "真实节流在 blend 权重层（blend_base.py）执行，本脚本不计权重，故按未触发上报。"
        )
        return block
    if cap <= 0:
        block["throttle_state"] = "not_binding"
        block["throttle_note"] = (
            f"行业名额上限 <= 0（{cap}），节流在该参数下不启用；"
            "真实节流在 blend 权重层（blend_base.py）执行，本脚本不计权重。"
        )
        return block
    if already_held:
        block["throttle_state"] = "not_binding"
        block["throttle_note"] = (
            f"本行标的已在该行业持仓中（行业 {counts} 只 / 上限 {cap} 只）："
            "行业节流只拦新增入场，不作用于存量仓位，故本行不受约束；"
            "真实节流在 blend 权重层（blend_base.py）执行，本脚本不计权重。"
        )
        return block
    if counts >= cap:
        block["throttled"] = True
        block["throttle_state"] = "binding"
        block["throttled_reason"] = (
            f"本行是行业新增，而该行业名额已用满（已有 {counts} 只 >= 上限 {cap} 只）："
            "行业节流在 blend 权重层（blend_base.py）已生效，该行业不应再获得新增名额；"
            "若本行仍带着新增目标权重，说明权重层放宽了名额（adaptive_sector_throttle），"
            "请以本块为准核对，本脚本不改任何权重。"
        )
        return block
    block["throttle_state"] = "not_binding"
    block["throttle_note"] = (
        f"行业持仓 {counts} 只 < 上限 {cap} 只，行业名额尚有余量，节流未触发；"
        "真实节流在 blend 权重层（blend_base.py）执行，本脚本不计权重。"
    )
    return block


# ---------------------------------------------------------------------------
# (2026-11-16 incident) Whole-lot DRAG accounting
# ---------------------------------------------------------------------------
#
# The ticket states a model target and a whole-lot quantity that cannot express it, and
# `detail_reason.lot_rounding` already exposes BOTH halves (`target_shares_raw` vs
# `shares`) without ever combining them.  On 2026-11-16 the two halves added up to about
# -5,281 RMB (-2.68% NAV): buys came up ~3,383 RMB short of the raw target and sells ran
# ~1,913 RMB long, i.e. the delivered book deployed LESS equity than the model asked for
# while the ticket reported the raw percentages.  That gap has to be stated in money.
#
# SIGN CONVENTION (one formula, both legs):
#   `drag_rmb = (delivered_shares - raw_shares) * price`
#     * negative -> LESS equity deployed than the raw target asked for
#       (buy under-fill: asked 150, delivered 100 -> -50 * price;
#        sell over-fill: asked -150, delivered -200 -> -50 * price);
#     * positive -> MORE equity deployed than asked (buy over-fill / sell under-fill).
# `delivered_shares` is SIGNED (`shares` is stored unsigned, so the sign comes from
# `action`), matching `target_shares_raw`, which is signed by construction in the row
# builder (positive BUY, negative SELL, `-current_shares` on a full liquidation).
# REPORTING ONLY -- this block never feeds sizing, lot rounding or any order field.


def signed_delivered_shares(row: Dict[str, Any]) -> int:
    """`row["shares"]` with the sign of the order (BUY +, SELL -, else 0)."""
    if not isinstance(row, dict):
        return 0
    try:
        shares = abs(int(float(row.get("shares") or 0)))
    except (TypeError, ValueError):
        return 0
    action = str(row.get("action") or "").strip().upper()
    if action == "BUY":
        return shares
    if action == "SELL":
        return -shares
    return 0


def lot_rounding_drag_for_row(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Per-row whole-lot drag, or `None` when the row carries no `lot_rounding` block.

    Reads `detail_reason.lot_rounding.target_shares_raw` (kept in sync by the
    purchasing-power rescale) and the row's final `shares` (kept in sync by
    `apply_market_value_cap` and `reconcile_delivered_weight_budget`), so the numbers are
    only correct when this is called AFTER all three passes -- which is where `main()` calls
    it.
    """
    if not isinstance(row, dict):
        return None
    detail = row.get("detail_reason")
    block = detail.get("lot_rounding") if isinstance(detail, dict) else None
    if not isinstance(block, dict):
        return None
    try:
        raw_shares = float(block.get("target_shares_raw") or 0.0)
    except (TypeError, ValueError):
        raw_shares = 0.0
    if not np.isfinite(raw_shares):
        raw_shares = 0.0
    price = _row_weight(row, "price")
    delivered = signed_delivered_shares(row)
    return {
        "delivered_shares": int(delivered),
        "raw_shares": round(raw_shares, 2),
        "drag_rmb": round((float(delivered) - raw_shares) * price, 2),
    }


def annotate_lot_rounding_drag(
    rows: Iterable[Dict[str, Any]],
    *,
    cash_proxy: Optional[str] = None,
    portfolio_value: Optional[float] = None,
) -> Dict[str, Any]:
    """Write the per-row drag fields and return the ticket-level `lot_rounding_drag` block.

    Per row (`detail_reason.lot_rounding`, additive keys): `delivered_shares`, `raw_shares`,
    `drag_rmb`.  Ticket level: `drag_rmb` (total), `buy_drag_rmb`, `sell_drag_rmb`,
    `drag_pct_nav`, plus `rows_measured` so a reader can tell "no drag" from "nothing was
    measured".  The cash proxy is excluded: it is not lot-rounded and its trade value is the
    mirror of the equity legs.

    Pure arithmetic + in-place annotation on plain dicts (no I/O) so it is unit-testable.
    """
    total = 0.0
    buy_total = 0.0
    sell_total = 0.0
    measured = 0
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        if cash_proxy is not None and str(r.get("symbol") or "") == str(cash_proxy):
            continue
        row_drag = lot_rounding_drag_for_row(r)
        if row_drag is None:
            continue
        block = _detail_block(r, "lot_rounding")
        if block is not None:
            block["delivered_shares"] = row_drag["delivered_shares"]
            block["raw_shares"] = row_drag["raw_shares"]
            block["drag_rmb"] = row_drag["drag_rmb"]
        measured += 1
        total += row_drag["drag_rmb"]
        action = str(r.get("action") or "").strip().upper()
        if action == "BUY":
            buy_total += row_drag["drag_rmb"]
        elif action == "SELL":
            sell_total += row_drag["drag_rmb"]

    try:
        pv = float(portfolio_value or 0.0)
    except (TypeError, ValueError):
        pv = 0.0
    drag_pct_nav: Optional[float]
    if pv > 0.0 and np.isfinite(pv):
        drag_pct_nav = round(total / pv * 100.0, 4)
    else:
        drag_pct_nav = None

    result: Dict[str, Any] = {
        "drag_rmb": round(total, 2),
        "buy_drag_rmb": round(buy_total, 2),
        "sell_drag_rmb": round(sell_total, 2),
        "drag_pct_nav": drag_pct_nav,
        "rows_measured": measured,
    }
    if total < 0:
        result["note"] = (
            f"整手取整令实际交付权益比模型原始目标少 ¥{abs(total):,.0f}"
            f"（买腿少投 ¥{abs(buy_total):,.0f}，卖腿多卖 ¥{abs(sell_total):,.0f}）；"
            "负值 = 比原始目标少投入权益，仅用于解释票面与模型的差额，不参与任何下单计算。"
        )
    return result


#: Grep-able markers for the machine check below (`D6`).
TICKET_BUY_STDOUT_MARKER = "🟢 BUY "
TICKET_SELL_STDOUT_MARKER = "🔴 SELL "


#: Below this gap the delivered weight and the stated target are the same number with
#: rounding noise (`20.0%` vs `19.9996%`), so no annotation is printed.
DELIVERED_WEIGHT_NOTE_TOLERANCE = 0.001


def _delivered_weight_note(row: Any) -> str:
    """` | 可交付: 17.17% (整手取整后)` when the ticket cannot deliver its stated target.

    (D4) The 2026-11-09 600660.SH row said `目标: 20.0%` while its 200-share lot delivered
    17.17%; the operator had no way to see the gap without doing the arithmetic by hand.
    """
    try:
        eff = row.get("target_weight_effective")
        tgt = float(row.get("target_weight") or 0.0)
        eff_f = float(eff)
    except (TypeError, ValueError):
        return ""
    if not np.isfinite(eff_f):
        return ""
    if abs(eff_f - tgt) <= DELIVERED_WEIGHT_NOTE_TOLERANCE:
        return ""
    return f" | 可交付: {eff_f:>5.2%} (整手取整后)"


def print_ticket_order_line(line: str, sink: Optional[List[str]] = None) -> None:
    """`print` one rendered ticket line, keeping a copy for the parity check (D6)."""
    print(line)
    if sink is not None:
        sink.append(line)


def verify_ticket_stdout_order_parity(
    orders: Iterable[Any],
    stdout_text: Optional[str],
    *,
    action: str = "BUY",
    marker: str = TICKET_BUY_STDOUT_MARKER,
) -> Dict[str, Any]:
    """Machine check: one printed order line per ticket order of `action` (D6).

    2026-11-09/204956 evidence: PHASE 2 printed `🟢 BUY 600660.SH ... 200 股` TWICE while
    the ticket carried one order -- an operator copying the stdout would have doubled the
    position.  The rendering loop had two `print()` calls per row (the second one existed
    only to attach the sub-lot warning), so the invariant "orders == printed lines" is now
    asserted instead of assumed.

    Pure text/count comparison (no I/O), so it can be run against any archived
    `summary.json::deploy_stdout` as well as against a live run's captured lines.
    """
    wanted = str(action or "").strip().upper()
    n_orders = 0
    for o in orders or []:
        getter = getattr(o, "get", None)
        if not callable(getter):
            continue
        if str(getter("action") or "").strip().upper() == wanted:
            n_orders += 1
    n_lines = sum(1 for line in str(stdout_text or "").splitlines() if marker in line)
    result = {
        "action": wanted,
        "marker": marker,
        "orders": n_orders,
        "printed_lines": n_lines,
        "parity": n_orders == n_lines,
    }
    if not result["parity"]:
        print(
            f"[WARN/TICKET STDOUT PARITY] {wanted}: 票据 {n_orders} 条 vs 标准输出 "
            f"{n_lines} 行 (marker={marker!r}) -- 照 stdout 抄单可能重复或漏单。"
        )
    return result


def format_intraday_5m_undersampled(
    report: Optional[Dict[str, Any]],
) -> List[str]:
    """Operator lines for the 5m symbol-days that were SKIPPED as undersampled (D2, 2026-11-18).

    Takes the dict `common.intraday_features.enrich_universe_with_intraday_features(report=...)`
    filled: `{}`/`None` (nothing skipped -- a 5m-off run or a complete sample) returns `[]`, so
    the default path prints NOTHING new. Otherwise one warning header plus one indented
    `symbol date: bars/48` line per skipped day and the machine-readable pointer.

    Same idiom as the file's other operator warnings (`[STALE PRICE WARNING]`,
    `[WARN/SECTOR MAP]`): a `[WARN]` header, an indented enumeration, and the field name a
    reader can grep in the archived artifacts. Pure formatting -- no I/O, no state.
    """
    if not report:
        return []
    symbol_days = report.get("symbol_days") or []
    count = report.get("count", len(symbol_days))
    if not symbol_days and not count:
        # Defensive: the producer publishes `{}` when nothing was skipped, but a caller that
        # normalises to `{"count": 0, "symbol_days": []}` must be just as silent.
        return []
    lines = [
        f"[WARN] 5m 日内特征欠采样 (INTRADAY 5M UNDERSAMPLED)：{count} 个 symbol-day 的 5m "
        "样本不足 45/48 根，已整体跳过该日 (5m 字段为 NaN, 日线未被改动, 无插补)。"
    ]
    for entry in symbol_days:
        symbol = entry.get("symbol") or "<universe>"
        lines.append(
            f"    {symbol} {entry.get('date', '?')}: "
            f"{entry.get('bars', '?')}/48 bars -> 5m 特征跳过"
        )
    lines.append(
        f"    机器可读: live_trading_ticket.json / summary.json "
        f"{INTRADAY_5M_UNDERSAMPLED_KEY} (count={count})"
    )
    return lines


def summarize_intraday_5m_loading(
    universe_5m: Optional[Dict[str, Any]],
    symbols: Iterable[str],
    *,
    provider_label: Optional[str],
    cutoff_time: str,
    expected_last_session: Optional[Any] = None,
    market: str = "china",
    now: Optional[Any] = None,
    publish_after: str = "20:00",
) -> List[str]:
    """Report what the 5m layer ACTUALLY delivered, with the attribution it can prove.

    (2026-11-11, `六` item 6) The zero-row branch used to print
    ``常见原因：provider does not support 5m (该数据源仅支持日线 interval='1d')``. That
    diagnosis is FALSE: the live run used a 5m-capable provider and still saw zero rows,
    because the symbols had no 5m coverage in the provider OR in the DuckDB fallback (and,
    in the sibling failure, because the cache stopped a session earlier than the daily
    data). The misleading sentence is replaced by the two causes that are actually
    distinguishable from the frames themselves:

      * ``该 provider 无该标的 5m 行`` -- the caller's provider offered no rows and the
        fallback chain (other providers in the DuckDB cache / parquet) had none either.
        When a fallback DID serve some symbols its ``fallback_from -> fallback_to``
        (and ``fallback_reason``) is printed, so "who served this" is never inferred
        from timestamps;
      * ``缓存陈旧 (lag=N 天)`` -- rows exist but the newest one predates the expected
        session, measured by `common.intraday_features.assess_intraday_5m_freshness`
        (never re-derived here).

    The success line additionally carries `provider` / `source` / `fallback_reason` /
    `stale` / `lag_calendar_days`, which is what makes a silently frozen 5m layer visible
    where the old line only printed a timestamp.

    Pure formatting over `df.attrs`: no I/O, no fetch, no calendar guessing.
    """
    symbol_list = list(symbols)
    total = len(symbol_list)
    frames = universe_5m or {}
    ok = [
        df
        for df in frames.values()
        if df is not None and not bool(getattr(df, "empty", True))
    ]
    n_ok = len(ok)

    providers: Dict[str, int] = {}
    sources: Dict[str, int] = {}
    fallback_reasons: Dict[str, int] = {}
    chains: Dict[str, int] = {}
    n_stale = 0
    lags: List[int] = []
    stale_evidence = False
    for df in ok:
        attrs = getattr(df, "attrs", None) or {}
        if attrs.get("intraday_5m_provider"):
            key = str(attrs["intraday_5m_provider"])
            providers[key] = providers.get(key, 0) + 1
        if attrs.get("intraday_5m_source"):
            key = str(attrs["intraday_5m_source"])
            sources[key] = sources.get(key, 0) + 1
        if attrs.get("fallback_reason"):
            key = str(attrs["fallback_reason"])
            fallback_reasons[key] = fallback_reasons.get(key, 0) + 1
        if attrs.get("fallback_from") or attrs.get("fallback_to"):
            key = f"{attrs.get('fallback_from') or '?'}->{attrs.get('fallback_to') or '?'}"
            chains[key] = chains.get(key, 0) + 1
        if attrs.get("intraday_5m_stale") is not None:
            stale_evidence = True
            if attrs.get("intraday_5m_stale") is True:
                n_stale += 1
        lag = attrs.get("intraday_5m_lag_calendar_days")
        if isinstance(lag, int) and not isinstance(lag, bool):
            lags.append(int(lag))

    def _joined(counts: Dict[str, int]) -> str:
        if not counts:
            return "n/a"
        return ", ".join(f"{k}x{v}" for k, v in sorted(counts.items()))

    if n_ok == 0:
        fallback_text = (
            f"回退链 {provider_label or '<no provider>'} -> DuckDB 缓存（其它 provider） -> parquet"
            if provider_label
            else "回退链 DuckDB 缓存（其它 provider） -> parquet"
        )
        return [
            f"[WARN] 5m 日内特征不可用：{total} 个标的的 5m 数据帧全部为空 "
            f"(provider={provider_label or 'n/a'}, 截断时点={cutoff_time})。"
            f"归因：该 provider 无这批标的的 5m 行（{fallback_text} 亦无该标的的行）。"
            "（旧文案把零行归因为『该数据源不支持 5m，仅支持日线 interval=1d』，此判断已被证伪："
            "支持 5m 的 provider 同样会零行；逐标的的回退/缓存告警见上方 5m 加载日志。）"
            "后续 intraday_vwap / vwap_premium_pct / chan_5m_state 等日内字段将为空值，"
            "Stage-2 仅按日线信号生成工单；请勿把本行理解为日内特征已生效。"
        ]

    try:
        last_5m_ts = max(
            pd.Timestamp(df.index.max()) for df in ok
        )
    except (TypeError, ValueError):
        last_5m_ts = None

    stale_flag: Optional[bool] = (n_stale > 0) if stale_evidence else None
    lag_value: Optional[int] = max(lags) if lags else None
    expected_session = None
    if expected_last_session is not None:
        try:
            expected_session = pd.Timestamp(expected_last_session).date().isoformat()
        except (TypeError, ValueError):
            expected_session = None
        # Frames loaded WITHOUT `expected_last_session` carry no stale/lag attrs; measure
        # the aggregate then, through the shared owner, instead of guessing "fresh".
        if not stale_evidence and not lags:
            try:
                from common.intraday_features import assess_intraday_5m_freshness

                freshness = assess_intraday_5m_freshness(
                    {s: d for s, d in frames.items() if d is not None},
                    expected_last_session=expected_last_session,
                    market=market,
                )
                stale_flag = bool(freshness.get("stale"))
                lag_value = freshness.get("lag_calendar_days")
            except Exception:  # diagnostics must never break the run
                pass

    lines = [
        f"[INFO] 5m 日内特征已聚合: 有效标的数 {n_ok}/{total} "
        f"(截断时点: {cutoff_time}, 最新 5m K 线: {last_5m_ts}, "
        f"provider={_joined(providers)}, source={_joined(sources)}, "
        f"fallback_reason={_joined(fallback_reasons)}, "
        f"stale={stale_flag}, lag_calendar_days={lag_value})"
    ]
    if chains:
        lines.append(
            f"[WARN] 5m 数据来源回退：{_joined(chains)}（reason={_joined(fallback_reasons)}）-- "
            "这些标的的日内特征由回退 provider 提供，不等于所配置 provider 已交付 5m 数据。"
        )
    if stale_flag:
        # (2026-11-12) Distinguish "the provider has not published the day's 5m bars yet"
        # (BaoStock: usually after ~20:00) from "the cache is frozen". Both mean the 5m
        # features are unusable for this run, so neither is relaxed -- only the operator
        # action differs: wait and rerun vs. fix the sync.
        pending_after: Optional[str] = None
        publication_missing = False
        try:
            from common.intraday_features import assess_intraday_5m_publication_state

            _pub = assess_intraday_5m_publication_state(
                {s: d for s, d in frames.items() if d is not None},
                as_of=expected_session or expected_last_session,
                market=market,
                now=now,
                publish_after=publish_after,
            )
            if _pub.get("status") == "pending_publication":
                pending_after = str(_pub.get("expected_after") or publish_after)
            elif _pub.get("status") == "missing":
                publication_missing = True
        except Exception:  # diagnostics must never break the run
            pending_after = None
        if pending_after:
            lines.append(
                f"[WARN] 5m 当日数据尚未发布（BaoStock 通常 {pending_after} 后可用）；本次运行将不使用 5m 特征"
                f"（最新 5m K 线未达期望会话 {expected_session or expected_last_session}，"
                f"lag_calendar_days={lag_value}）。5m 依赖型门禁建议 {pending_after} 后重跑；"
                "本次仅按日线信号生成工单。"
            )
        else:
            lines.append(
                f"[WARN] 5m 缓存陈旧：最新 5m K 线未达期望会话 {expected_session or expected_last_session} "
                f"(stale=True, lag_calendar_days={lag_value})。"
                "日内特征不代表当日，请勿据此判断日内状态；需刷新 5m 缓存后重跑。"
                + (
                    f"已过 {publish_after} 仍缺当日 5m，需检查同步。"
                    if publication_missing
                    else ""
                )
            )
    if n_ok < total:
        missing = sorted(
            str(s)
            for s in symbol_list
            if s not in frames or frames.get(s) is None or bool(getattr(frames.get(s), "empty", True))
        )
        lines.append(
            f"[WARN] 以下 {len(missing)} 个标的缺少 5m 数据，日内字段为空: "
            f"{', '.join(missing[:20])}{' ...' if len(missing) > 20 else ''}"
        )
    return lines


def compute_symbol_sigma_20(
    df: Optional[pd.DataFrame],
    as_of_date: Any = None,
    window: int = 20,
) -> Optional[float]:
    """Compute trailing `window`-day close-to-close return std strictly <= `as_of_date` (no look-ahead).

    Returns `None` when `df` is missing/empty, has fewer than `window + 1` valid closes,
    or yields a non-finite std.
    """
    if df is None or not isinstance(df, pd.DataFrame) or df.empty or "Close" not in df.columns:
        return None
    sub = df
    if as_of_date is not None and isinstance(df.index, pd.DatetimeIndex):
        cutoff = pd.Timestamp(as_of_date)
        idx = df.index
        if idx.tz is not None and cutoff.tz is None:
            cutoff = cutoff.tz_localize(idx.tz)
        sub = df.loc[idx <= cutoff]
    closes = pd.to_numeric(sub["Close"], errors="coerce").dropna()
    if len(closes) < window + 1:
        return None
    rets = closes.pct_change().dropna()
    if len(rets) < window:
        return None
    val = float(rets.iloc[-window:].std(ddof=1))
    if not np.isfinite(val) or val < 0.0:
        return None
    return val


def compute_buy_passive_support_limit_price(
    *,
    price: float,
    suggested_limit_price: float,
    p_limit_down_next: float,
    decimals: int,
    intraday_vwap: Optional[float] = None,
    chan_5m_zg: float = 0.0,
    daily_df: Optional[pd.DataFrame] = None,
    as_of_date: Any = None,
    buf_px: Optional[float] = None,
) -> Tuple[float, str]:
    """Compute BUY passive support limit price and basis label (`LV26`), clamped to `[p_limit_down_next, suggested_limit_price]`."""
    if intraday_vwap is not None and intraday_vwap > 0 and price > intraday_vwap:
        support_anchor = max(float(intraday_vwap), float(chan_5m_zg)) if chan_5m_zg > 0 else float(intraday_vwap)
        basis = "intraday_vwap_zg" if chan_5m_zg > float(intraday_vwap) else "intraday_vwap"
        upper_cap = round(float(buf_px), decimals) if buf_px is not None else round(price * 1.002, decimals)
        raw_p = min(upper_cap, round(support_anchor * 1.005, decimals))
        if raw_p <= p_limit_down_next:
            return float(p_limit_down_next), "limit_down_floor"
        if raw_p >= suggested_limit_price:
            return float(suggested_limit_price), basis
        return float(round(raw_p, decimals)), basis

    # Downward structural/technical passive support from daily bars strictly <= as_of_date
    raw_support: Optional[float] = None
    basis = "daily_fallback_pct"
    if daily_df is not None and isinstance(daily_df, pd.DataFrame) and not daily_df.empty:
        sub = daily_df
        if as_of_date is not None and isinstance(daily_df.index, pd.DatetimeIndex):
            cutoff = pd.Timestamp(as_of_date)
            idx = daily_df.index
            if idx.tz is not None and cutoff.tz is None:
                cutoff = cutoff.tz_localize(idx.tz)
            sub = daily_df.loc[idx <= cutoff]
        if not sub.empty and "Low" in sub.columns:
            lows = pd.to_numeric(sub["Low"], errors="coerce").dropna()
            cands: List[float] = []
            if not lows.empty:
                cands.append(round(float(lows.iloc[-5:].min()), decimals))
            if "High" in sub.columns and "Close" in sub.columns and len(sub) >= 2:
                highs = pd.to_numeric(sub["High"], errors="coerce")
                low_s = pd.to_numeric(sub["Low"], errors="coerce")
                closes = pd.to_numeric(sub["Close"], errors="coerce")
                prev_c = closes.shift(1)
                tr = pd.concat(
                    [(highs - low_s), (highs - prev_c).abs(), (low_s - prev_c).abs()],
                    axis=1,
                ).max(axis=1).dropna()
                if not tr.empty:
                    atr14 = float(tr.iloc[-14:].mean())
                    if np.isfinite(atr14) and atr14 > 0:
                        cands.append(round(price - 0.5 * atr14, decimals))
            if cands:
                raw_support = min(cands)
                basis = "daily_support_5d_low_atr"

    if raw_support is None or not np.isfinite(raw_support):
        raw_support = round(price * 0.995, decimals)
        basis = "daily_fallback_pct"

    if raw_support <= p_limit_down_next:
        return float(p_limit_down_next), "limit_down_floor"
    if raw_support >= suggested_limit_price:
        return float(suggested_limit_price), "suggested_limit"
    return float(round(raw_support, decimals)), basis


def resolve_dynamic_limit_buffer(
    action: str,
    *,
    enable_sigma_limit_buffer: bool = True,
    sigma_20: Optional[float] = None,
    is_stop_or_halt: bool = False,
    k: float = 0.5,
    buf_min: float = 0.002,
    buf_max: float = 0.020,
    buy_buf_max: Optional[float] = None,
) -> Tuple[float, str]:
    """Resolve OG2 Option A limit-order buffer `(buffer_pct, source)` with NO weekend multiplier.

    When `enable_sigma_limit_buffer` is False, returns flat 0.002 (or 0.003 for
    stop/halt SELL) with source `"default_flat"`.
    When True, BUY uses `cap = max(floor, buy_buf_max if buy_buf_max is not None else buf_max)`
    and SELL uses `cap = max(floor, buf_max)`.
    """
    flat_default = 0.003 if (action == "SELL" and is_stop_or_halt) else 0.002
    if not enable_sigma_limit_buffer:
        return flat_default, "default_flat"
    if sigma_20 is None or not np.isfinite(float(sigma_20)) or float(sigma_20) < 0.0:
        return flat_default, "default_flat"
    safe_k = max(0.0, float(k))
    safe_min = max(0.0, float(buf_min))
    floor = max(safe_min, 0.003) if (action == "SELL" and is_stop_or_halt) else safe_min
    raw_cap = float(buy_buf_max) if (action == "BUY" and buy_buf_max is not None) else float(buf_max)
    cap = max(floor, raw_cap)
    buf = min(cap, max(floor, safe_k * float(sigma_20)))
    return float(buf), "sigma_20"


def is_caller_book_stop_meta(request_meta: Optional[dict]) -> bool:
    """(CD1, `docs/development_plan.md` §2.43) Is this symbol's request meta a blend stop?

    The runner's two final lifecycle write points re-state an exit's cooldown AFTER the
    kernel already decided it, and both used to write `reentry_cooldown_bars` /
    `ExitType.NORMAL` unconditionally -- stomping the STOP cooldown gate 6 assigns to a
    `caller_book` stop and leaving live 3 bars looser than the backtest. They now key on
    the SAME discriminator the kernel does (`CALLER_BOOK_STOP_VETO_REASON`), read from the
    meta this run already forwards into `request_meta=`; `None` / any other reason ->
    `False` (unchanged legacy behaviour).
    """
    return (
        isinstance(request_meta, dict)
        and request_meta.get("veto_reason") == CALLER_BOOK_STOP_VETO_REASON
    )


def main(cli_args: Optional[List[str]] = None):
    args = parse_args(cli_args)
    # (`R6`, rule r6.3) The overnight-de-risk budget, already validated inside `parse_args`
    # (0 < ratio < 1). Read it here as one object so the integration site cannot re-derive a
    # different default than the CLI documents.
    overnight_derisk_config: OvernightDeriskConfig = args._overnight_derisk_config

    # (P1.10 / 2026-10-24) Pre-flight consistency check between the resolved strategy dump and
    # strategies_config.json. MOVED here from `parse_args()` so argument parsing stays free of
    # this side effect (Stage 1 and the multi-strategy runner already gate in `main()`), and it
    # now runs exactly once, at the start of the run.
    # SCOPE (LV7 defect B.5, 2026-11-06): "argument parsing stays free of disk-backed
    # fail-fast validation" holds for THIS gate (the weighting-mode axis) only. The VERSION
    # axis is deliberately a parsing-layer gate: `parse_args` calls
    # `resolve_strategy_definition` (it must -- `output_dir` is derived from the resolved
    # `strategy_key`), and that function compares the dump's recorded version fields against
    # the live class BEFORE re-stamping them. Moving that comparison here would be vacuous
    # (it would read the already-re-stamped dict) and would drop the only version guard on
    # the netted/matrix runner. See the layering note at the comparison site.
    # INVARIANT: this must stay ABOVE every write in this function -- the run has to fail
    # BEFORE any ticket artifact exists -- so do NOT move it below `os.makedirs(...)` or the
    # ticket construction; a "fail-before-ticket" regression is what P1.10 exists to prevent.
    # The exemption for genuine static templates lives INSIDE the verifier
    # (`is_static_template_exempt`); there is deliberately no name-only gate here any more --
    # the bare name test skipped `dual_momentum`, a static template name that is ALSO a
    # `strategies_config.json` key (P1.9).
    verify_live_strategy_dump_preflight(
        strategy_def=args._strategy_def,
        strategy_key=args._strategy_key,
        strategy_file=args.strategy_file or args._resolved_desc,
        allow_override=getattr(args, "allow_weighting_mode_override", False),
    )

    # (L2.3) as-of and the run-window gate come from `common/market_clock.py`, NOT
    # from the host's `date.today()`. The universe is resolved first only because the
    # authoritative market is inferred from its symbol suffixes; the gate then runs
    # BEFORE any data load, so an out-of-window invocation costs nothing and cannot
    # half-produce a ticket.
    universe_symbols = resolve_universe_from_args(args)
    if not universe_symbols:
        raise ValueError(f"Could not resolve universe symbols from {args.universe_file}")
    clock_ctx = resolve_live_clock_context(args, universe_symbols, stage="stage2")
    as_of_date = clock_ctx.as_of_date
    expected_last_session = clock_ctx.expected_last_session
    # (L2.30) A pinned past session is a REPLAY: the run-window gate is skipped by design,
    # so the run must announce itself and carry a machine-readable marker into summary.json.
    # Every other shape (no --as-of-date, same-day, future-day) resolves to "live" and its
    # behaviour is unchanged.
    run_mode = resolve_run_mode(clock_ctx)
    announce_run_mode(clock_ctx, run_mode)
    # (LV2) Resolve the execution-timing block from the SAME clock context the window gate
    # used. The two enums are frozen (`as_of+1` / `next_open`, 2026-11-03 user ruling): an
    # in-window intraday run still values on the last CLOSED session, so it is never a
    # same-session execution. What varies is only the header provenance / gap hint.
    timing = resolve_execution_timing(clock_ctx, as_of=clock_ctx.as_of_date, run_mode=run_mode)
    print(f"[EXECUTION TIMING] {timing['header_text']}")
    print(f"[EXECUTION TIMING] {timing['overnight_gap_hint']}")
    # (D3) Compare the DECLARED fill instant (`execution_date` open) with the real generation
    # instant. A run that is already past that open (or past the close) cannot produce a
    # truthful `as_of+1` / `next_open` ticket, so it fails closed HERE -- before any data
    # load, any order math and any ticket write. Replay runs are exempt inside
    # `annotate_executability` (there is no live fill to be late for).
    timing = enforce_execution_executability(timing, clock_ctx, args.output_dir)
    if getattr(args, "start_date", None):
        start_date = args.start_date
    else:
        start_date = (pd.Timestamp(as_of_date) - timedelta(days=args.lookback_days)).date().isoformat()

    strategy_def = args._strategy_def
    strategy_key = args._strategy_key
    resolved_desc = args._resolved_desc
    template = args._template

    template_name = strategy_def["template_name"]
    params = strategy_def.get("params", {})
    # ---- AT8: save the DECLARED params before anything mutates them in place ----
    # `params` IS `strategy_def["params"]`, and the resolution block below writes
    # `params["min_entry_bars"]` / `params["guard_latency_bars"]` back into it. Reading
    # "declared" after that would report the RESOLVED value as declared. Freeze a shallow
    # copy NOW; this is the only mandatory ordering constraint of the provenance layer.
    declared_params = dict(params)
    effective_param_entries: Dict[str, Dict[str, Any]] = {}
    _effective_origin = _effective_params_config_origin(resolved_desc)
    _effective_dump_sha = effective_params_dump_sha256(resolved_desc)
    # No run id is minted anywhere in this runner, so derive a deterministic one from the
    # SAME clock context the run stamps into summary.json (`<as_of>_<local HHMMSS>`).
    try:
        _run_hhmmss = clock_ctx.clock.local_now().strftime("%H%M%S")
    except Exception:
        _run_hhmmss = clock_ctx.clock.stamp().local_now.strftime("%H%M%S")
    effective_run_id = f"{as_of_date}_{_run_hhmmss}"
    strat_name = (
        strategy_def.get("strategy_name")
        or strategy_def.get("research_strategy_spec", {}).get("entry_data", {}).get("name")
        or template_name.replace("_", " ").title()
    )
    cash_proxy = params.get("cash_proxy", "BIL")
    _record_effective_param(
        effective_param_entries,
        declared_params,
        "cash_proxy",
        cash_proxy,
        keys=("cash_proxy",),
        config_origin=_effective_origin,
    )

    # Load account state (if available) for NAV or circuit breakers
    account_state = {}
    if args.account_state_file and os.path.exists(args.account_state_file):
        try:
            with open(args.account_state_file, "r", encoding="utf-8") as f:
                account_state = json.load(f)
        except Exception as e:
            print(f"[WARN] Failed to read account state from {args.account_state_file}: {e}")

    # ---- (D2) `prior_state` must be the PREVIOUS session's CONFIRMED snapshot ----------
    # The 2026-11-09 archive carried `prior_state.as_of_date = 2026-11-05` while a SUCCESSFUL
    # 2026-11-06 snapshot (`2026-11-06/185016/`) existed, so the lifecycle/streak/entry-price
    # baseline resumed from a two-session-old book (a FAILED 11-06 deploy and an orphan 11-08
    # copy of the 11-05 ledger were the only other candidates). Resolve the snapshot HERE from
    # the archive itself instead of trusting whatever block the carried state happens to hold:
    # newest date, newest SUCCESSFUL instance within it, snapshot's own `as_of_date` equal to
    # its run date, and `base_version` in the SAME MAJOR as today's live engine (patch/minor
    # may differ -- `NV8`; `scripts/live_preflight.py::_version_majors_match`). A different
    # MAJOR still refuses the snapshot, because that is a different engine era. The decision
    # (and every skipped candidate with its reason) lands in
    # `account_state["prior_state_source"]`, and the line is printed for `summary.json`'s
    # `deploy_stdout` / `prior_state_log`.
    #
    # (D3, 2026-11-13) THE THREE NON-SELECTED STATES ARE NOW MACHINE-READABLE. A selection
    # that resolved nothing used to leave `prior_state_source` ABSENT, which reads as a bare
    # `null`: "did we not look?" and "did we look and find nothing?" were the same shape. They
    # are different facts and must not be collapsed:
    #   * `not_applicable` + reason `flat_run_dir` -- `derive_session_root` REFUSED the output
    #     dir (the CLI default `scripts/results/live/<strategy_key>` is a FLAT directory, not
    #     the `<root>/<strategy>/<universe>/<date>` archive shape), so the resolver did NOT
    #     look at anything. Nothing is wrong with the archive; the question does not apply.
    #   * `unresolved` + reason `resolver_error` -- the resolver RAN and raised. Something is
    #     wrong (unreadable archive, bad version axis); the carried state was kept.
    #   * no marker at all -- the resolver ran, looked, and found no admissible candidate. That
    #     is the pre-existing shape (`select_prior_state` still logs
    #     `reason=no_candidate_directories_under_session_root` / `no_admissible_candidate`) and
    #     is left untouched deliberately: an unresolved selection must never rewrite state.
    # A real `prior_state_source` dict is NEVER overwritten by any of these markers (see
    # `_stamp_prior_state_applicability`); provenance that resolved is not destroyed by a
    # later round that could not resolve.
    prior_state_log: Optional[str] = None
    try:
        _prior_session_root = derive_session_root(args.output_dir)
        _prior_selection = select_prior_state(
            _prior_session_root,
            as_of_date,
            expected_base_version=(
                getattr(template, "base_version", None) or strategy_def.get("base_version")
            ),
        )
        prior_state_log = apply_prior_state_selection(account_state, _prior_selection)
        if _prior_selection.source is None and not _prior_session_root:
            _applicability = _stamp_prior_state_applicability(
                account_state,
                PRIOR_STATE_SOURCE_NOT_APPLICABLE,
                PRIOR_STATE_NOT_APPLICABLE_FLAT_RUN_DIR,
            )
            if _applicability:
                prior_state_log = f"{prior_state_log} {_applicability}" if prior_state_log else _applicability
        if prior_state_log:
            print(prior_state_log)
    except Exception as exc:  # a resolver failure must not eat the carried state
        print(f"[WARN] prior_state 解析失败（保留既有 prior_state）: {exc}")
        _applicability = _stamp_prior_state_applicability(
            account_state,
            PRIOR_STATE_SOURCE_UNRESOLVED,
            PRIOR_STATE_UNRESOLVED_RESOLVER_ERROR,
        )
        if _applicability:
            print(f"{PRIOR_STATE_LOG_PREFIX} {_applicability}")
            prior_state_log = (
                f"{prior_state_log} {_applicability}" if prior_state_log else f"{PRIOR_STATE_LOG_PREFIX} {_applicability}"
            )

    # (VT3) Scan prior sessions for voided BUY orders to prevent spurious inertia echo buys
    recent_voided_buys: Dict[str, Dict[str, Any]] = {}
    if bool(getattr(args, "suppress_inertia_echo", True)) and _prior_session_root:
        try:
            recent_voided_buys = collect_recent_voided_buy_symbols(_prior_session_root, as_of_date)
            if recent_voided_buys:
                _sym_list = ", ".join(
                    f"{s} (voided on {v.get('voided_date', '')}, shares={v.get('voided_shares', 0)})"
                    for s, v in sorted(recent_voided_buys.items())
                )
                print(f"[INFO/INERTIA_ECHO] 近期作废买入未恢复标的 ({len(recent_voided_buys)} 个): {_sym_list}")
        except Exception as exc:
            print(f"[WARN] (VT3) 近期作废买单采集失败（跳过作废回声拦截）: {exc}")

    # Track streak counters, historical entry prices, and UPLSM lifecycle states from account_state
    entry_signal_streak: Dict[str, int] = dict(account_state.get("entry_signal_streak", {}))
    zero_target_streak: Dict[str, int] = dict(account_state.get("zero_target_streak", {}))
    entry_prices: Dict[str, float] = dict(account_state.get("entry_prices", {}))
    last_exit_date: Dict[str, str] = dict(account_state.get("last_exit_date", {}))
    lifecycle_states_raw: Dict[str, Any] = dict(account_state.get("lifecycle_states", {}))

    if account_state.get("as_of_date") == as_of_date and isinstance(account_state.get("prior_state"), dict):
        ps = account_state["prior_state"]
        if isinstance(ps.get("entry_signal_streak"), dict):
            entry_signal_streak = dict(ps["entry_signal_streak"])
        if isinstance(ps.get("zero_target_streak"), dict):
            zero_target_streak = dict(ps["zero_target_streak"])
        if isinstance(ps.get("entry_prices"), dict):
            entry_prices = dict(ps["entry_prices"])
        if isinstance(ps.get("last_exit_date"), dict):
            last_exit_date = dict(ps["last_exit_date"])
        if isinstance(ps.get("lifecycle_states"), dict):
            lifecycle_states_raw = dict(ps["lifecycle_states"])

    # ---- (Phase B 2026-11-30 / `BASE_VERSION 3.0.0` 2026-12-08) COST-BASIS ANCHOR ----
    # Rule 11 parity: the backtest anchors stop-losses on the REAL fill price, while
    # live used the decision-day reference price (`entry_prices`, itself hydrated from
    # the previous round). The anchor is now the operator's persistent weighted cost
    # (`account_state.entry_cost_basis`), which is INHERITED from the previous round
    # without any time bound -- an unchanged operator number must never change.
    #
    # (2026-12-08) The anchor is NO LONGER OPTIONAL. The blend engine
    # (`pipeline/research/blend/blend_base.py`, `BASE_VERSION 3.0.0`) raises at the
    # anchor bar for a held symbol with no positive cost, and the `generate_weights`
    # call site below injects the resolved map as `params["entry_cost_basis"]`. The old
    # "switch on but no cost -> print INFO, keep the reference price" fallback is
    # DELETED: falling back to a price the operator never paid is exactly the defect
    # the engine change closed. There are now only two outcomes -- the cost map is
    # used, or the round refuses to issue a ticket.
    #
    # `source` / `source_date` are resolved here (not per symbol) because the map is
    # authored as a whole; the per-state provenance is written by the annotation
    # helper, and the map itself is re-persisted at the end of the round (pruned to
    # the delivered book, so a fully liquidated symbol's cost cannot leak to a re-open).
    operator_cost_basis_kill_switch = operator_cost_basis_kill_switch_active()
    operator_cost_basis_active = operator_cost_basis_enabled(
        bool(getattr(args, "use_operator_cost_basis", True))
    )
    if operator_cost_basis_kill_switch:
        # "Disabled" now means "refuse to ticket", never "fall back to the reference
        # price": with `BASE_VERSION 3.0.0` the cost is a mandatory model input, so a
        # round that cannot supply it must not produce an order plan at all.
        raise OperatorCostBasisRequiredError(
            "[FATAL/COST BASIS] 拒绝出票：环境变量 "
            f"{_DISABLE_OPERATOR_COST_BASIS_ENV}=1 禁用了操作员加权成本锚，而 "
            "BASE_VERSION 3.0.0 已将该成本设为模型的强制输入（引擎不会再用参考价推导止损锚）。"
            "移除该环境变量后重跑；如需更正视同成本，请在页面重新提交加权成交成本。"
        )
    (
        operator_cost_basis,
        operator_cost_basis_source,
        operator_cost_basis_source_date,
    ) = resolve_operator_cost_basis(account_state)
    if operator_cost_basis:
        print(
            f"[INFO/COST BASIS] 启用操作员加权成本锚 (source={operator_cost_basis_source}"
            + (
                f", entered_on={operator_cost_basis_source_date}"
                if operator_cost_basis_source_date
                else ""
            )
            + f"): {len(operator_cost_basis)} 个标的的 entry_price 换锚；"
            "不重置 entry_streak / peak_price / held_bars / breakdown_streak。"
        )
    # (NO fallback branch on purpose: an empty map is legal for an EMPTY book -- the held
    # population is checked fail-closed right before `generate_weights`, where the book
    # is known. A held symbol without a cost aborts the round there.)

    health_report = {}
    if args.health_report_file and os.path.exists(args.health_report_file):
        try:
            with open(args.health_report_file, "r", encoding="utf-8") as f:
                health_report = json.load(f)
            print(f"[INFO] 成功读取 Stage 1 门禁报告: {args.health_report_file}")
        except Exception as e:
            print(f"[WARN] Failed to read health report from {args.health_report_file}: {e}")

    # Resolve portfolio NAV: priority CLI > account_state.json current_nav > default 100,000
    if args.portfolio_value is None:
        if account_state.get("current_nav") is not None:
            args.portfolio_value = float(account_state["current_nav"])
            print(f"[INFO] 自动读取账户净值 (Loaded current NAV from state): ¥{args.portfolio_value:,.2f}")
        else:
            args.portfolio_value = 100000.0

    # (D8, 2026-11-30) NAV PROVENANCE -- what this ticket was sized against, and what the
    # operator form said. `LV12` made both stages run on the MTM NAV, so the weight
    # denominator here IS `nav_breakdown.json::nav_effective` (threaded by Stage 1);
    # `nav_form_original` preserves the form/old value verbatim so a reader can still
    # reproduce the `nav_deviation_pct` cross-check the gate published. AUDIT ONLY: these
    # two values are never read by any weight / share / price computation.
    nav_form_original = resolve_nav_form_original(
        health_report, account_state, fallback=args.portfolio_value
    )
    _nav_source_resolved = str(account_state.get("nav_source") or "").strip().lower()
    #: `mtm` on a normal round (Stage 1 threaded the marked NAV, or recorded none and the
    #: CLI value IS that number); any other recorded verdict (`override` /
    #: `form_fallback_refused` / `timebase_mismatch_refused`) is copied through so the
    #: field never claims a marking that the gate explicitly refused.
    nav_adopted_source = "mtm" if _nav_source_resolved in ("", "mtm") else _nav_source_resolved

    # Universal inertia / turnover threshold and holding tenure constraints
    min_trade_thresh = resolve_trade_inertia_threshold(params, default=0.05)
    min_entry_thresh = getattr(args, "min_entry_threshold", None) or resolve_blend_param(params, "entry_threshold", None, float) or min_trade_thresh
    min_holding_bars = resolve_min_holding_bars(params, args.min_holding_bars, default=2)
    _explicit_cli_flags = getattr(args, "_explicit_cli_flags", frozenset())
    guard_latency_bars = getattr(args, "guard_latency_bars", 2)
    if "--min-entry-bars" in _explicit_cli_flags or args.min_entry_bars is not None:
        guard_latency_bars = resolve_min_entry_bars(params, args.min_entry_bars, default=guard_latency_bars)
    elif any(
        flag in _explicit_cli_flags
        for flag in ("--guard-latency-bars", "--entry-confirm-bars", "--exit-confirm-bars")
    ):
        guard_latency_bars = normalize_guard_latency_bars(guard_latency_bars)
    elif "guard_latency_bars" in params:
        guard_latency_bars = normalize_guard_latency_bars(int(params["guard_latency_bars"]))
    elif (
        "min_entry_bars" in params
        or any(isinstance(k, str) and k.endswith("_min_entry_bars") for k in params)
    ):
        guard_latency_bars = resolve_min_entry_bars(params, default=guard_latency_bars)
    else:
        guard_latency_bars = normalize_guard_latency_bars(guard_latency_bars)

    entry_confirm_bars = guard_latency_bars
    exit_confirm_bars = guard_latency_bars
    min_entry_bars = guard_latency_bars
    params["min_entry_bars"] = min_entry_bars
    params["guard_latency_bars"] = guard_latency_bars

    # ---- AT8 provenance: the values just re-resolved, against the frozen declared dict ----
    # `source` keys off the flags the operator ACTUALLY typed (`parse_args` records them),
    # never off a parsed value: `--guard-latency-bars` / `--entry-confirm-bars` /
    # `--exit-confirm-bars` / `--min-entry-bars` all collapse into the same guard latency
    # (the resolution chain just above), so any of them that was typed can override both keys.
    _explicit_cli_flags = getattr(args, "_explicit_cli_flags", frozenset())
    _latency_flag_typed = any(
        flag in _explicit_cli_flags
        for flag in (
            "--guard-latency-bars",
            "--entry-confirm-bars",
            "--exit-confirm-bars",
            "--min-entry-bars",
        )
    )
    # A typed latency flag is an OVERRIDE when its value survived the resolution chain:
    # `parse_args` folds `--entry-confirm-bars`/`--exit-confirm-bars` into
    # `args.guard_latency_bars`, and `AT11` gives explicit CLI flags (`--min-entry-bars`,
    # `--guard-latency-bars`, `--entry-confirm-bars`, `--exit-confirm-bars`) precedence
    # over dump-pinned `guard_latency_bars` / `*_min_entry_bars`.
    # The floor mirrors `resolve_min_entry_bars`'s `max(1, ...)`.
    _cli_latency, _latency_cli_override = resolve_cli_latency_override(
        _explicit_cli_flags,
        min_entry_bars_arg=args.min_entry_bars,
        guard_latency_bars_arg=getattr(args, "guard_latency_bars", 2),
        resolved_guard_latency_bars=guard_latency_bars,
    )
    # `--min-holding-bars` has no sibling spelling and its resolver checks the CLI FIRST,
    # so a typed flag always wins there -- presence is the honest test.
    _min_holding_cli_override = "--min-holding-bars" in _explicit_cli_flags
    # `min_holding_bars` resolution order (see `resolve_min_holding_bars`): prefixed
    # `*_min_holding_bars` -> bare -> prefixed/`*_min_hold_bars` suffix scan -> default.
    _min_holding_keys: List[str] = [
        f"{prefix}_min_holding_bars" for prefix in _BLEND_PARAM_PREFIXES
    ] + ["min_holding_bars"]
    _min_holding_keys += [
        f"{prefix}_min_hold_bars" for prefix in _BLEND_PARAM_PREFIXES
    ] + ["min_hold_bars"]
    _min_holding_keys += [
        k
        for k in declared_params
        if (k.endswith("_min_holding_bars") or k.endswith("_min_hold_bars"))
        and k not in _min_holding_keys
    ]
    _record_effective_param(
        effective_param_entries,
        declared_params,
        "min_holding_bars",
        min_holding_bars,
        keys=_min_holding_keys,
        cli_override=_min_holding_cli_override,
        config_origin=_effective_origin,
    )
    # `guard_latency_bars` / `min_entry_bars` collapse to ONE resolved value (the chain
    # above) but are recorded under both names an operator may search for. Declared is the
    # first of the two spellings present in the frozen dict; `_latency_cli_override` is true
    # only when a typed latency flag supplied the value that survived the chain.
    _entry_keys: List[str] = [
        f"{prefix}_min_entry_bars" for prefix in _BLEND_PARAM_PREFIXES
    ] + ["min_entry_bars"]
    _entry_keys += [
        k
        for k in declared_params
        if k.endswith("_min_entry_bars") and k not in _entry_keys
    ]
    _entry_cli_override = _latency_cli_override
    _record_effective_param(
        effective_param_entries,
        declared_params,
        "guard_latency_bars",
        guard_latency_bars,
        keys=("guard_latency_bars",) + tuple(_entry_keys),
        cli_override=_entry_cli_override,
        config_origin=_effective_origin,
    )
    _record_effective_param(
        effective_param_entries,
        declared_params,
        "min_entry_bars",
        min_entry_bars,
        keys=("min_entry_bars", "guard_latency_bars") + tuple(_entry_keys),
        cli_override=_entry_cli_override,
        config_origin=_effective_origin,
    )

    # ---- M4.3: inert policy-kernel key + M1.1 opt-in knobs -------------------
    # The key is still RESOLVED (1. `--live-use-policy-kernel` -> args, 2. strategy
    # params `live_use_policy_kernel` / blend-prefixed spellings, 3. True) and
    # still carried on the config, but since M4.4 stage D3 it selects NOTHING: the
    # legacy state machine it used to opt out of was deleted in BASE_VERSION 2.0.0.
    # A persisted strategy param pinning `live_use_policy_kernel=false` therefore
    # only makes `step_position_lifecycle` log its one-time removal warning; the
    # kernel runs either way (failing the run closed over a dead key would be a
    # bigger behaviour change than the removal).
    live_use_policy_kernel = bool(getattr(args, "live_use_policy_kernel", False)) or bool(
        resolve_blend_param(params, "live_use_policy_kernel", True, bool)
    )
    _record_effective_param(
        effective_param_entries,
        declared_params,
        "live_use_policy_kernel",
        live_use_policy_kernel,
        keys=[f"{prefix}_live_use_policy_kernel" for prefix in _BLEND_PARAM_PREFIXES]
        + ["live_use_policy_kernel", "lifecycle_live_use_policy_kernel"],
        cli_override=bool(getattr(args, "live_use_policy_kernel", False)),
        config_origin=_effective_origin,
    )
    # The six M1.1 knobs come from the SHARED resolver so the live driver and the
    # kernel can never disagree about them (one mapping, `position_policy_
    # config_from_lifecycle`). Only these six are taken: the runner keeps its own
    # resolution for every legacy field (notably `min_entry_threshold`, which the
    # backtest-side resolver deliberately leaves `None` while live derives 0.05).
    _policy_cfg = resolve_position_policy_config(params, args)
    # AT8: per-knob provenance for the six M1.1 opt-in gates. `lifecycle_<field>` outranks
    # the bare field in the shared resolver, so `declared` reads the same two spellings and
    # a `--lifecycle-*` CLI value is the only override.
    for _knob_name in (
        "two_day_breakdown_rule",
        "breakdown_days",
        "breakdown_vol_shrink_pct",
        "price_reentry_gate",
        "price_reentry_pct",
        "reentry_vwap_lookback",
    ):
        _record_effective_param(
            effective_param_entries,
            declared_params,
            _knob_name,
            getattr(_policy_cfg, _knob_name),
            keys=(f"lifecycle_{_knob_name}", _knob_name),
            cli_override=getattr(args, f"lifecycle_{_knob_name}", None) is not None,
            config_origin=_effective_origin,
        )

    # AT8 (incident-2 anchor): `declared` is the BARE key -- usually absent -- while the
    # resolver picks the blend-prefixed spelling (`cfsb_inertia_relative_ratio`) out of the
    # dump. Recording the prefixed value as "declared" would hide exactly the divergence
    # this artifact exists to expose (declared null -> resolved 0.30).
    _inertia_relative_ratio = resolve_blend_param(params, "inertia_relative_ratio", 0.0, float)
    _inertia_present = "inertia_relative_ratio" in declared_params or any(
        f"{prefix}_inertia_relative_ratio" in declared_params for prefix in _BLEND_PARAM_PREFIXES
    )
    effective_param_entries["inertia_relative_ratio"] = param_entry(
        declared_params.get("inertia_relative_ratio"),
        _inertia_relative_ratio,
        _effective_origin if _inertia_present else SOURCE_DEFAULT,
    )

    # ---- LV18 / AT8 (2026-11-12 defect): the vol-overlay gate must be reproducible ------
    # A ticket with `vol_overlay.applied = true` was un-explainable from its own snapshot:
    # `cfsb_portfolio_vol_overlay_enabled` / `_mode` were resolved (and consumed, see
    # `apply_portfolio_vol_overlay_for_strategy` below) but never registered here, so
    # `effective_params.json` carried neither key. Recorded through the SAME resolver the run
    # executes (no re-derivation), and for a strategy OFF the allowlist the keys are recorded
    # too -- as `enabled=False` / `mode="off"` with `source="default"` -- so the snapshot can
    # also answer "why does THIS strategy carry no overlay?".
    record_portfolio_vol_overlay_effective_params(
        effective_param_entries,
        declared_params,
        strategy_key,
        config_origin=_effective_origin,
    )
    # ---- (2026-11-16) VOL CEILING SCOPE: resolved ONCE, registered beside `_mode` --------
    # The scope decides WHICH volatility the same ceiling consumes, so it belongs in the same
    # snapshot block as `cfsb_portfolio_vol_overlay_mode` -- a ticket that says
    # `vol_overlay.scope = "stage1"` must be reproducible from its own `effective_params.json`.
    # Resolution order: CLI `--vol-ceiling-scope` (source `override`) > the strategy-PREFIXED
    # key `cfsb_vol_ceiling_scope` (source = this run's config origin) > `stage1` (`default`).
    # A bare/foreign spelling is never read (AGENTS.md prefixed-key rule) and an unknown value
    # degrades to `stage1`, keeping the rejected spelling visible in `declared`.
    vol_scope_resolution = record_vol_ceiling_scope_effective_param(
        effective_param_entries,
        declared_params,
        params,
        strategy_key,
        cli_value=getattr(args, "vol_ceiling_scope", None),
        config_origin=_effective_origin,
    )

    lifecycle_cfg = PositionLifecycleConfig(
        guard_latency_bars=guard_latency_bars,
        min_holding_bars=min_holding_bars,
        normal_cooldown_bars=getattr(args, "reentry_cooldown_bars", 2),
        stop_cooldown_bars=max(5, getattr(args, "reentry_cooldown_bars", 2)),
        inertia_threshold=min_trade_thresh,
        # (2026-10-22 incident) Relative trim-side inertia hurdle (Fix 7):
        # SELL trims must clear max(inertia_threshold, ratio * current_weight).
        # Resolved via cfsb_inertia_relative_ratio for chan_four_state_blend;
        # 0.0 (disabled) everywhere else so other strategies are unaffected.
        inertia_relative_ratio=_inertia_relative_ratio,
        min_entry_threshold=min_entry_thresh,
        hard_stop_loss_pct=0.08,
        atr_multiplier=4.5,
        volume_surge_multiplier=getattr(args, "volume_breakout_mult", 1.5),
        breadth_thrust_threshold=0.60,
        enable_entry_fast_path=True,
        enable_exit_fast_path=True,
        # M4.3: the inert kernel key + the six M1.1 opt-in gates. Since M4.4 D3 the
        # key selects nothing (`False` only triggers the adapter's removal warning);
        # it is carried so a persisted config keeps round-tripping.
        live_use_policy_kernel=live_use_policy_kernel,
        two_day_breakdown_rule=_policy_cfg.two_day_breakdown_rule,
        breakdown_days=_policy_cfg.breakdown_days,
        breakdown_vol_shrink_pct=_policy_cfg.breakdown_vol_shrink_pct,
        price_reentry_gate=_policy_cfg.price_reentry_gate,
        price_reentry_pct=_policy_cfg.price_reentry_pct,
        reentry_vwap_lookback=_policy_cfg.reentry_vwap_lookback,
        suppress_inertia_echo=bool(getattr(args, "suppress_inertia_echo", True)),
        suppress_general_inertia_echo=bool(getattr(args, "suppress_general_inertia_echo", False)),
    )

    # Build descriptive engine banner information
    engine_parts = []
    if "blend_weighting_mode" in params or "blend" in template_name.lower():
        engine_parts.append(f"加权={params.get('blend_weighting_mode', 'rolling_ic_ir')}")
        engine_parts.append(f"正交化={params.get('blend_enable_orthogonalization', True)}")
    if "vol_model" in params or any(k.endswith("_vol_model") for k in params):
        vm = resolve_blend_param(params, "vol_model", "garman_klass", str)
        engine_parts.append(f"波动率模型={vm}")
        _record_effective_param(
            effective_param_entries,
            declared_params,
            "vol_model",
            vm,
            config_origin=_effective_origin,
        )
    if "rebalance_freq_days" in params:
        engine_parts.append(f"调仓周期={params['rebalance_freq_days']}日")
    engine_parts.append(f"UPLSM确认={guard_latency_bars}日")
    engine_parts.append(f"买入确认={min_entry_bars}日")
    engine_parts.append(f"最低持仓={min_holding_bars}日")
    engine_parts.append(f"惰性过滤={min_trade_thresh:.1%}")
    engine_parts.append(f"最低建仓={min_entry_thresh:.1%}")
    # M4.4 D3: the kernel is the ONLY engine, so the banner always says so. (The
    # inert `live_use_policy_kernel` key is not consulted -- announcing the engine
    # conditionally would imply a choice that no longer exists.)
    engine_parts.append("策略内核=position_policy")
    engine_info = " | ".join(engine_parts)

    strat_ver = strategy_def.get("strategy_version", "1.0.0")
    base_ver = strategy_def.get("base_version")
    # (LV7, `docs/lv7_prior_state_contract.md` §5.3) The carried-forward account state must
    # have been written by TODAY's engine version. Checked HERE (before any order math and
    # before any ticket artifact exists), and again immediately before the state is
    # persisted -- the state dict is heavily mutated in between.
    # Fail closed: a stale `base_version` (the 2026-11-02 archive carries 1.7.0 while the
    # live class is 1.8.0) must STOP the run, never be silently re-stamped. The remedy is
    # an explicit operator action (§5.4), not an automatic overwrite.
    _live_strategy_version = getattr(template, "version", None) or strat_ver
    _live_base_version = getattr(template, "base_version", None) or base_ver
    # (2026-11-12 seeding race) BEFORE the parity gate, label the specific case it cannot
    # distinguish: this state ALREADY claims THIS session but carries another engine's
    # version, i.e. the round's own `account_state.json` was overwritten by the seeding of a
    # previous session's snapshot. Parity alone would send the operator to "regenerate the
    # dump" -- the wrong remedy, because the dump check already passed above. Fail-closed
    # either way; this only re-labels the diagnosis.
    assert_state_version_not_clobbered(
        account_state,
        _live_strategy_version,
        _live_base_version,
        as_of_date=as_of_date,
        state_display=args.account_state_file,
    )
    assert_account_state_version_parity(
        account_state,
        _live_strategy_version,
        _live_base_version,
        state_display=args.account_state_file,
    )
    strategy_version_info = strategy_def.get("version_info")
    if strategy_version_info is None and hasattr(template, "get_version_info"):
        try:
            strategy_version_info = template.get_version_info()
        except Exception:
            pass
    if strategy_version_info is None:
        strategy_version_info = {"version": strat_ver}
        if base_ver:
            strategy_version_info["base_version"] = base_ver
    ver_str = f"v{strat_ver}" + (f" [base: v{base_ver}]" if base_ver else "")

    print("=" * 110)
    print("UNIVERSAL QUANTITATIVE LIVE TRADING EXECUTION RUNNER (实盘量化调仓指令生成器)")
    print(f"策略方案 (Strategy) : {strat_name} ({template_name} / {strategy_key})")
    print(f"策略版本 (Version)  : {ver_str}")
    print(f"配置模型 (Engine)   : {engine_info}")
    print(f"策略来源 (Config)   : {resolved_desc}")
    print(f"标的资产 (Universe) : {args.universe_file}")
    print(f"数据周期 (Window)   : {start_date} -> {as_of_date} (最新估值日: {as_of_date})")
    print(f"账户资金 (NAV)      : {args.portfolio_value:,.2f} RMB")
    print(f"行情数据 (Provider) : {args.data_provider}")
    # (2026-10-22 incident) Stage-1 `target_exposure` is an advisory macro
    # "should" level, NOT an executable equity weight. The executable equity /
    # cash split is the model's generate_weights output printed below after
    # computation. This note prevents the Stage-1 advisory (e.g. 71.1% equity)
    # being misread as the literal Stage-2 cash-proxy target (e.g. 44.4% BIL).
    print("提示 (Note)         : Stage-1 target_exposure 为咨询值；实际权益/现金仓位以下方模型权重输出为准")
    print("=" * 110)

    # 2. Load Universe (including any held symbols outside the universe list)
    if not universe_symbols:
        raise ValueError(f"Could not resolve universe symbols from {args.universe_file}")
    symbol_names = load_symbol_names(args.universe_file)

    raw_user_holdings = load_holdings(args)
    held_symbols = [
        s.strip()
        for s in (raw_user_holdings.keys() if raw_user_holdings else [])
        if s.strip() not in (cash_proxy, "BIL", "CASH")
    ]
    symbols_to_load = sorted(list(set(universe_symbols).union(set(held_symbols))))

    cache_dir = args.cache_dir or shared_data_dir()
    # (L2.3) `expected_last_session=as_of` is what turns the cache gate from "we synced
    # today" into "this session's bar is on disk" (design §6/§7). The bounded re-probe
    # lives in cli_utils.load_live_universe; freshness JUDGEMENT stays in
    # common/freshness.py (assert_fresh_universe below).
    universe, probe_attempts = load_live_universe(
        args,
        symbols_to_load,
        start_date,
        as_of_date,
        clock_ctx=clock_ctx,
        use_cache=not args.no_cache,
        cache_dir=cache_dir,
        data_kwargs=build_data_kwargs(args),
        require_nonempty=True,
    )
    # (D7, 2026-11-30) KEEP the untruncated frames for the `fill_deviation` audit only: a
    # replay of a past session can carry bars AFTER `as_of_date`, and the next session's open
    # is exactly what that audit compares the reference close against. The pricing/decision
    # path below keeps using the truncated dict -- this reference is never re-assigned into
    # `universe`, and no gate reads it.
    universe_untruncated_for_fill_audit = universe
    universe = as_of_universe(universe, as_of_date)
    # (L2.3) Hard freshness assertion (design §8 --strict-freshness): a symbol whose
    # latest bar is not the as-of session aborts the run before ANY price, weight or
    # share count is computed. `exclude={cash_proxy}` keeps "no frame at all" (a
    # legitimate cash-proxy fallback) out of the staleness verdict.
    freshness_summary = assert_fresh_universe(
        universe,
        as_of_date,
        strict=clock_ctx.freshness_strict,
        expected_symbols=symbols_to_load,
        exclude=(cash_proxy,),
        stage="stage2",
    )
    cleanup_orphan_effective_params_tmp(args.output_dir)
    persist_run_metadata(
        args.output_dir,
        clock_ctx,
        freshness_summary=freshness_summary,
        probe_attempts=probe_attempts,
        extra={
            "date": as_of_date,
            "stage": "stage2",
            "run_mode": run_mode,
            "effective_params_status": STATUS_NOT_CAPTURED,
            **merge_timing_into_summary(timing),
            # (D8, 2026-11-30) NAV provenance: the MTM number this ticket was sized against
            # (`nav_adopted_source`) and the operator form/old value kept verbatim next to it.
            "nav_form_original": nav_form_original,
            "nav_adopted_source": nav_adopted_source,
            # (D2) Grep-able `[PRIOR STATE] ...` conclusion (same line the console printed),
            # so "which snapshot did this ticket resume from?" is answerable from the archive
            # alone. Absent when the resolver had nothing to say (no archive context).
            **({"prior_state_log": prior_state_log} if prior_state_log else {}),
            # (LV11) Only present when the operator explicitly acknowledged an unevaluated
            # breaker; recorded here so the permission is auditable next to the ticket rather
            # than living only in the server's console scrollback.
            **(
                {"gate_degraded_acknowledged": True, "gate_degraded_ack_env": ALLOW_DEGRADED_GATE_ENV}
                if degraded_gate_acknowledged()
                else {}
            ),
            # (Rule 11 / W1.2) Record opt-out when --no-include-turn was explicitly supplied;
            # omitted on default include_turn=True so summary.json stays byte-identical.
            **({"include_turn": False} if not bool(getattr(args, "include_turn", True)) else {}),
            **({"enable_vaa_external_canary": False} if not bool(getattr(args, "enable_vaa_external_canary", True)) else {}),
        },
    )

    # (2026-11-17 owner ruling) CLI ONLY. The blend-side 5m FEATURE switches were deleted, so
    # there is no `enable_intraday_5m` strategy param left to OR in -- the old
    # `args.enable_intraday_5m or resolve_blend_param(params, "enable_intraday_5m", ...)`
    # expression could only ever have been true through the flag. The deployed run gets the
    # flag from Web Station, which appends `--enable-intraday-5m` unconditionally
    # (`web/livetrading/execution_service.py`), so 5m is NOT silently turned off in production.
    enable_intraday_5m = bool(getattr(args, "enable_intraday_5m", False))
    # (2026-11-18, defect D2) Machine-readable record of the 5m sessions SKIPPED as
    # undersampled (`< 45` of ~48 bars). Filled IN PLACE by
    # `enrich_universe_with_intraday_features(report=...)` a few dozen lines below; it stays
    # `{}` on the default (5m-off) path AND on a fully-sampled one, and EVERY consumer is
    # gated on truthiness -- so a run whose 5m layer is off produces a ticket and a
    # `summary.json` byte-identical to a pre-change run.
    intraday_5m_undersampled: Dict[str, Any] = {}
    _record_effective_param(
        effective_param_entries,
        declared_params,
        "enable_intraday_5m",
        enable_intraday_5m,
        cli_override=bool(getattr(args, "enable_intraday_5m", False)),
        config_origin=_effective_origin,
    )
    # (2026-11-13) WHICH provider serves the 5m BARS -- independent of the run-level
    # `--data-provider`, which keeps owning every DAILY bar. Precedence:
    #   1. `--intraday-5m-provider` (operator pin, and the value Stage 1 forwards for
    #      `--auto-run-stage2`): an explicit pin must never be silently overridden by a
    #      config value, exactly like the `--enable-intraday-5m` flag.
    #   2. the strategy's own `intraday_5m_provider` param, through the SAME resolver chain
    #      as the switch above (`cfsb_intraday_5m_provider` -> `blend_intraday_5m_provider`
    #      -> `intraday_5m_provider`).
    #   3. the run-level `--data-provider`.
    # `None` (nothing pinned) reproduces the pre-2026-11-13 behaviour bit-for-bit: the 5m
    # loader gets the run-level provider and its per-symbol fallback chain decides.
    # WHY a separate provider exists: measured on the live cache, the 20 traded EQUITIES
    # carry 5m bars only under `BaoStockDataProvider` (2,256 rows each) while the 7 INDICES
    # carry them only under `FuyaoDataProvider`/`EastMoneyDataProvider` -- one run-level
    # provider cannot serve both halves.
    _cli_5m_provider = getattr(args, "intraday_5m_provider", None)
    intraday_5m_provider = (
        (str(_cli_5m_provider).strip() or None) if _cli_5m_provider else None
    ) or (resolve_blend_param(params, "intraday_5m_provider", None, str) or None)
    if intraday_5m_provider is not None:
        intraday_5m_provider = str(intraday_5m_provider).strip() or None
    _record_effective_param(
        effective_param_entries,
        declared_params,
        "intraday_5m_provider",
        intraday_5m_provider,
        cli_override=bool(_cli_5m_provider),
        config_origin=_effective_origin,
    )
    universe_5m: Dict[str, pd.DataFrame] = {}
    if enable_intraday_5m:
        try:
            from common.intraday_features import (
                IntradayFeatureConfig,
                intraday_5m_bounded_start,
                load_intraday_5m_universe,
                enrich_universe_with_intraday_features,
            )
            # SECOND provider instance, used ONLY for the 5m bars. The daily provider (built
            # earlier from `args.data_provider`) and every daily/fundamental fetch are
            # untouched.
            provider_5m = get_data_provider(
                intraday_5m_provider or args.data_provider, **build_data_kwargs(args)
            )
            cutoff_t = getattr(args, "cutoff_time", "15:00") or "15:00"
            _5m_market = getattr(clock_ctx, "market", None) or "china"
            # (2026-11-15 incident, Stage-2 half) The 5m window is BOUNDED and INDEPENDENT of
            # the daily `--start-date`, exactly like Stage 1
            # (`check_live_portfolio_health.py`). Forwarding `start_date` verbatim made a live
            # run re-download ~2 years x 20 symbols of BaoStock 5m bars over the network on
            # EVERY invocation (py-spy on the lost 2026-11-15 run: `send_msg` <-
            # `_fetch_ohlcv_internal`; 22+ minutes of pure waste) while `data/cache.duckdb`
            # already held every one of those bars. `intraday_5m_bounded_start` is the loader's
            # OWN public clamp, so this window and the loader's network floor cannot drift
            # apart; only the 5m call is affected -- the DAILY load above (and every strategy
            # that consumes it) still gets `start_date` unchanged.
            intraday_5m_start = intraday_5m_bounded_start(start_date, as_of_date)
            # ONE line, BEFORE the call, that names the stage, the symbol count and the window:
            # after it, the loader's own `[INTRADAY 5M] i/N <symbol> <- <origin>` progress lines
            # follow, so a slow load can never again look like a hang. This EXTENDS the previous
            # provider-pinning line instead of adding a second status line (the pin, when set,
            # stays a suffix verbatim so the documented message is unchanged).
            print(
                f"[INTRADAY 5M] loading {len(symbols_to_load)} symbols "
                f"{intraday_5m_start} -> {as_of_date} "
                f"(provider={intraday_5m_provider or args.data_provider}, cache-first; "
                f"日线起点仍为 {start_date})"
                + (
                    f"（5m 行情提供方已固定为 {intraday_5m_provider}，"
                    f"日线仍用 {args.data_provider}）"
                    if intraday_5m_provider
                    else ""
                )
                + " ..."
            )
            universe_5m = load_intraday_5m_universe(
                symbols_to_load,
                start=intraday_5m_start,
                end=as_of_date,
                data_provider=provider_5m,
                # (2026-11-17) No `cutoff_time`: the loader's dead `cutoff_time` parameter was
                # removed (it never narrowed anything). The cutoff below is applied by
                # `enrich_universe_with_intraday_features` via `IntradayFeatureConfig`.
                # The same cache directory every other Stage-2 read uses (resolved once above,
                # next to the daily load). It was accepted as a kwarg by the loader but never
                # forwarded here, so `cache_dir` stayed `None` and the CWD-relative candidate
                # paths missed the warm cache entirely.
                cache_dir=cache_dir,
                # One `[INTRADAY 5M] i/N <symbol> <- <origin>` line per symbol: after the banner
                # above, the next visible line proves WHICH symbol/stage is running.
                verbose=True,
                # (2026-11-11, `六` item 6) Stamp `intraday_5m_stale` /
                # `intraday_5m_lag_calendar_days` on each frame so a FROZEN cache is
                # distinguishable from "no 5m support" at the loader, not inferred from
                # timestamps by every downstream reader.
                expected_last_session=expected_last_session,
                market=_5m_market,
            )
            # (2026-10-22 incident, Fix 1) This line used to print
            # "成功加载并聚合 5m 日内特征 ... 标的数: {len(universe)}" -- a SUCCESS
            # message whose count was the DAILY symbol count. On 2026-10-22 the
            # configured provider (FuyaoDataProvider) raises on any
            # interval != "1d", so EVERY 5m fetch failed, the 5m universe was
            # empty, enrich_universe_with_intraday_features early-returned an
            # un-enriched frame, and downstream VWAP/Chan-5m fields were all
            # None -- while this line still claimed 20 symbols of intraday
            # microstructure had been aggregated.
            # (2026-11-11, `六` item 6) The zero-row WARN then blamed "provider does not
            # support 5m", which is DISPROVEN: the live provider delivered 5m fine, its
            # per-symbol coverage was missing / its cache stopped one session early. The
            # reporting now says WHICH cause it can prove (`provider=`, `source=`,
            # `fallback_from->to`, `stale`, `lag_calendar_days`) instead of guessing.
            #
            # Reported BEFORE the enrichment on purpose: the enrichment can raise (a
            # malformed/degenerate 5m frame does), and a report that only runs on the
            # success path would once again hide the state of the data it describes.
            for _line in summarize_intraday_5m_loading(
                universe_5m,
                symbols_to_load,
                provider_label=str(
                    intraday_5m_provider or getattr(args, "data_provider", "") or ""
                ),
                cutoff_time=str(cutoff_t),
                expected_last_session=expected_last_session,
                market=_5m_market,
                publish_after=str(
                    getattr(args, "intraday_publish_after", None) or "20:00"
                ),
            ):
                print(_line)
            universe = enrich_universe_with_intraday_features(
                universe,
                universe_5m,
                config=IntradayFeatureConfig(cutoff_time=cutoff_t),
                # (2026-11-18, defect D2) OUT-parameter, not a return-value change: the
                # skipped 缺根日 symbol-days land in `intraday_5m_undersampled` so they can
                # reach the ticket / `summary.json` instead of dying in a log line.
                report=intraday_5m_undersampled,
            )
            # Printed HERE (where the 5m layer's own status lines live) and emitted only when
            # something was skipped: `format_intraday_5m_undersampled({})` is `[]`.
            for _line in format_intraday_5m_undersampled(intraday_5m_undersampled):
                print(_line)
        except Exception as exc:
            print(f"[WARN] Failed to load 5m intraday features in Stage 2 runner: {exc}")

    # Check if as_of_date is an open trading day
    as_of_dt = pd.Timestamp(as_of_date)
    as_of_d = as_of_dt.date()
    is_weekend = as_of_dt.weekday() in (5, 6)
    official_cal = get_trading_days_calendar() if getattr(args, "data_provider", "") != "synthetic" else None
    is_calendar_holiday = bool(official_cal and (max(official_cal) >= as_of_d) and (as_of_d not in official_cal))

    has_market_bars = False
    for df_sym in universe.values():
        if df_sym is not None and not df_sym.empty:
            last_dt = df_sym.index[-1]
            last_d = last_dt.date() if hasattr(last_dt, "date") else pd.Timestamp(last_dt).date()
            if last_d == as_of_d:
                has_market_bars = True
                break

    is_market_open = (not is_weekend) and (not is_calendar_holiday) and has_market_bars
    if not is_market_open:
        closed_reasons = []
        if is_weekend:
            closed_reasons.append("周末休市 (Weekend)")
        if is_calendar_holiday:
            closed_reasons.append("法定节假日 (Exchange Holiday)")
        if not has_market_bars:
            closed_reasons.append("当日无交易行情K线 (No Market Bar)")
        closed_desc = " / ".join(closed_reasons) if closed_reasons else "非交易日"
        print("\n" + "=" * 110)
        print(f"[MARKET CLOSED / 休市提示] 今日 ({as_of_date}) 为非交易日/休市日 ({closed_desc})。")
        print("                      UPLSM 仓位状态机与确认门禁计数器将全额冻结维持，不推进确认期、锁定期与冷却期。")
        print("=" * 110 + "\n")

    # Resolve actual continuous holding tenure across previous runs / account state
    holding_bars = resolve_holding_bars(
        raw_user_holdings or {},
        account_state=account_state,
        output_dir=args.output_dir,
        current_holdings_file=args.current_holdings_file,
        as_of_date=as_of_date,
        default_bars=1,
    )

    # Load external VAA canary data if needed
    vaa_canary_bars = None
    if getattr(args, "enable_vaa_external_canary", True) and template_needs_vaa_canary(
        template, getattr(args, "_strategy_key", "") or getattr(args, "strategy", "")
    ):
        resolved_m = clock_ctx.market
        if resolved_m in MARKET_VAA_PROFILES:
            ext_syms = list(MARKET_VAA_PROFILES[resolved_m]["external_canary_symbols"])
            vaa_canary_bars = {s: universe[s] for s in ext_syms if s in universe}
            missing_ext = [s for s in ext_syms if s not in universe]
            if missing_ext:
                try:
                    raw_ext = load_universe_with_banner(
                        missing_ext,
                        start_date,
                        as_of_date,
                        use_cache=not args.no_cache,
                        cache_dir=cache_dir,
                        data_kwargs=build_data_kwargs(args),
                        require_nonempty=False,
                        expected_last_session=clock_ctx.expected_last_session,
                        include_turn=False,
                    )
                    if raw_ext:
                        vaa_canary_bars.update(as_of_universe(raw_ext, as_of_date))
                except Exception as e:
                    print(f"[WARN] Failed to load VAA external canary bars: {e}")
            if not vaa_canary_bars:
                vaa_canary_bars = None

    # 3. Generate Weights & Extract Latest Rebalance
    # (W1.3 / MS23 / WU1) Pass raw 5m bars, market, and VAA canary bars transiently
    # without mutating `params` (which is serialized into effective_params.json).
    _gen_params = dict(params)
    if universe_5m:
        _gen_params["intraday_5m_universe"] = universe_5m
    _gen_params["market"] = clock_ctx.market
    if vaa_canary_bars is not None:
        _gen_params["chan_vaa_canary_bars"] = vaa_canary_bars
    # ---- (2026-12-08, `BASE_VERSION 3.0.0`/`3.3.0`) OPERATOR COST -> MODEL LAYER -----
    # THE user/operator cost must reach the MODEL, not just the lifecycle states: the
    # blend engine refuses to derive a stop anchor from a close nobody paid. As of
    # `BASE_VERSION 3.3.0` the live path hands the engine THE REAL BOOK, not a cost map:
    # `risk_book_source="caller_book"` + `params["live_book"] = {sym: {"cost", "peak"}}`.
    # The engine then runs NO historical risk-state transition and seeds the decision
    # bar from this book only. Two deliberate properties:
    #
    #   1. ONLY the actually-held, non-cash legs are injected. The whole universe would
    #      be an anchor demand for symbols with no position, and the model already knows
    #      a zero-weight symbol has no stop ladder;
    #   2. the population is checked BEFORE `generate_weights` so a missing cost names
    #      every offending symbol, with its book line, instead of aborting at the
    #      engine's decision bar. Empty book => `live_book={}`, nothing raised.
    #
    # Transient side channel like the three keys above: `params` itself stays untouched
    # (`effective_params.json` must not grow a live-only map). `held_symbols` and
    # `entry_cost_basis` are NO LONGER written on the live path -- `live_book` replaces
    # both (its keys are the sole held population, its `cost` the anchor).
    _held_cost_population = held_symbols_for_cost_basis(raw_user_holdings, cash_proxy)
    assert_operator_cost_basis_covers_held_book(
        _held_cost_population,
        operator_cost_basis,
        last_prices={
            sym: float(frame["Close"].dropna().iloc[-1])
            for sym, frame in universe.items()
            if isinstance(frame, pd.DataFrame)
            and "Close" in frame.columns
            and not frame["Close"].dropna().empty
        },
        portfolio_value=getattr(args, "portfolio_value", None),
    )
    _live_book: Dict[str, Dict[str, float]] = {}
    # (2026-12-08) The peak window must start at the CURRENT batch's first session, never
    # at a cost row that outlived an earlier batch (partial reduction / residue / later
    # re-entry). Resolved ONCE for the whole book from the run archive; a symbol whose
    # 0 -> positive boundary cannot be established ABORTS the round before any artifact
    # (`BatchStartUndeterminedError`: unreadable archive or no boundary in the archive).
    _batch_start_dates = resolve_current_batch_start_dates(
        _held_cost_population, getattr(args, "output_dir", None), as_of_date
    )
    for _symbol in _held_cost_population:
        if _symbol not in operator_cost_basis:
            # Production cannot reach this branch: the gate above aborts first. A
            # harness that supplies the basis separately must not turn it into a
            # KeyError.
            continue
        _cost = float(operator_cost_basis[_symbol])
        _frame = universe.get(_symbol)
        _closes = None
        if isinstance(_frame, pd.DataFrame) and "Close" in _frame.columns:
            _closes = pd.to_numeric(_frame["Close"], errors="coerce").dropna()
        # PEAK SEMANTICS (disclosed): a broker ledger has no "peak price" concept. The
        # window starts at this batch's first session (`_batch_start_dates`), so a high
        # printed by an EARLIER batch can never arm this batch's trailing stop. The
        # cost-record date is deliberately NOT part of the window, and the only fallback
        # left is "no close frame" (see `build_live_book_entry`).
        _live_book[_symbol] = build_live_book_entry(
            _cost,
            _closes,
            _batch_start_dates.get(_symbol),
        )
    _gen_params["risk_book_source"] = "caller_book"
    _gen_params["live_book"] = _live_book
    sparse_weights = template.generate_weights(universe, _gen_params)
    rebalances = latest_rebalance_rows(sparse_weights)
    if rebalances.empty:
        print("\n[ERROR] No rebalance rows generated at or before this date. Ensure sufficient lookback history.")
        return

    latest_rebal_date = rebalances.index[-1].strftime("%Y-%m-%d")
    current_targets = rebalances.iloc[-1].fillna(0.0)

    # (2026-11-20, `BASE_VERSION 2.2.0`) OPT-IN forced-exit side channel.
    # The blend engine publishes `_last_forced_exits` (a `dict[Timestamp, set]`)
    # ONLY when `enable_incumbent_requalification` is on; every other strategy --
    # and any blend with the flag off -- simply does not expose the attribute, so
    # `getattr` returns `None` and NOTHING below changes. Keep it a side channel:
    # `generate_weights`' return type must stay the sparse-weights frame.
    #
    # The set is keyed by the rebalance date whose row the ticket is built from:
    # that is the bar on which the engine wrote the explicit `0.0`, so the same
    # date is the only one that can authorise a same-bar forced sell.
    _last_forced_exits = getattr(template, "_last_forced_exits", None)
    live_forced_exits = None
    if _last_forced_exits:
        try:
            live_forced_exits = _last_forced_exits.get(rebalances.index[-1]) or None
        except Exception:  # pragma: no cover - defensive: never fail a live run on this
            live_forced_exits = None

    # (2026-11-26, `BASE_VERSION 2.5.0`) ZR1 zero-request semantics side channel
    _last_request_meta = getattr(template, "_last_request_meta", None)
    live_request_meta = None
    if _last_request_meta:
        try:
            live_request_meta = _last_request_meta.get(rebalances.index[-1]) or None
        except Exception:  # pragma: no cover - defensive: never fail a live run on this
            live_request_meta = None

    # (2026-11-27, `BASE_VERSION 2.6.0`) VT3 inertia metadata side channel
    _last_inertia_meta = getattr(template, "_last_inertia_meta", None)
    live_inertia_meta = None
    if _last_inertia_meta:
        try:
            live_inertia_meta = _last_inertia_meta.get(rebalances.index[-1]) or None
        except Exception:  # pragma: no cover - defensive: never fail a live run on this
            live_inertia_meta = None

    # ------------------------------------------------------------------ #
    # (`R6`, rule r6.3) OVERNIGHT DE-RISKING -- decided here, applied here
    # ------------------------------------------------------------------ #
    # Positioning (frozen judgement: `docs/overnight_derisk_judgement_freeze.md`): this is
    # "how much exposure do we carry through tonight's gap", NOT intraday timing and NOT
    # per-symbol selection. It sits exactly where the model's target weights become final --
    # before `model_equity_target` and before every downstream gate -- so the circuit breakers
    # / recovery scale / Stage-1 distribution gate all consume the DE-RISKED book instead of
    # silently re-scaling the un-de-risked one.
    #
    # (freeze doc `## Revision 2026-11-17`) This whole block runs ONLY on an explicit opt-in:
    # `R6` was retired as a negative result (post-close run, T+1-open fill => the trigger executes
    # after the gap it exists to avoid), so `--enable-overnight-derisk` now defaults to False.
    # Skipping the block is NOT `NOT_TRIGGERED`: the ticket simply carries no `overnight_derisk`
    # field, which means "this judgement did not run".
    #
    # Applied PER MARKET: `D = session_close_time(market, day) - 45min` is market-local and
    # half-day aware, so lending one market's clock to another market's book is precisely the
    # look-ahead the freeze document §2.2 forbids (a fixed 14:15 is after the close on a US/HK
    # half-day). `resolve_live_clock_context` already refuses a cross-market universe unless
    # `--market` was passed explicitly, so the normal run collapses to exactly one group.
    #
    # (`r6.3`, freeze doc `## Revision 2026-11-07b`) TWO DIFFERENT SETS, never confused:
    #   * the SIGMA cross-section is the LOADED UNIVERSE for the market minus the cash proxies
    #     (`cross_section_markets` below). It must not be the target book: a 2-name book yields a
    #     2-name sigma, the trigger then flips on strategy rotation rather than on risk, and
    #     recomputing the trailing 252-sigma baseline from TODAY's book retroactively rewrites
    #     history (a mild look-ahead). A market whose cross-section is empty yields
    #     INSUFFICIENT_DATA -- there is deliberately NO fallback to the book.
    #   * the APPLICATION surface is still the target book (`market_groups`): a market only gets
    #     a multiplier where the book actually holds a risky weight.
    overnight_derisk_by_market: Dict[str, Dict[str, Any]] = {}
    overnight_derisk_row_market: Dict[str, str] = {}
    overnight_derisk_summary: Optional[Dict[str, Any]] = None
    if overnight_derisk_config.enabled:
        session_date_for_derisk = pd.Timestamp(as_of_date).date()
        cash_proxy_keys = resolve_cash_proxy_target_symbols(current_targets.index, cash_proxy)
        risky_keys = [s for s in current_targets.index if s not in cash_proxy_keys]

        # (r6.3) Sigma cross-section: loaded universe, grouped by market, cash proxies removed.
        universe_cash_proxy_keys = resolve_cash_proxy_target_symbols(list(universe.keys()), cash_proxy)
        universe_market_of: Dict[str, str] = {}
        cross_section_markets: Dict[str, List[str]] = {}
        universe_market_fallback: List[str] = []
        for sym in universe:
            try:
                sym_market = infer_market_from_symbol(sym)
            except UnknownSymbolMarketError:
                # The gate already resolved this run's authoritative market; a symbol it could
                # not identify does not open a new one, and guessing a calendar is what the
                # market-clock design (§14 row 3) explicitly refuses. It is NOT silent any more:
                # the fallback is printed below so an unverified market attribution is visible.
                sym_market = clock_ctx.market
                universe_market_fallback.append(str(sym))
            universe_market_of[str(sym)] = sym_market
            if sym in universe_cash_proxy_keys:
                # Cash proxies carry the risk-free rate, not overnight equity gap risk: they must
                # never enter N_t (they would mechanically damp sigma toward zero).
                continue
            cross_section_markets.setdefault(sym_market, []).append(sym)

        # Application surface: the book, grouped by the same markets.
        market_groups: Dict[str, List[str]] = {}
        book_market_fallback: List[str] = []
        for sym in risky_keys:
            sym_market = universe_market_of.get(str(sym))
            if sym_market is None:
                try:
                    sym_market = infer_market_from_symbol(sym)
                except UnknownSymbolMarketError:
                    sym_market = clock_ctx.market
                    book_market_fallback.append(str(sym))
            market_groups.setdefault(sym_market, []).append(sym)

        if universe_market_fallback:
            print(
                f"[INFO] (R6) universe 中 {len(universe_market_fallback)} 个标的无法从符号推断市场，"
                f"已回退到本次运行市场 {clock_ctx.market}: {sorted(universe_market_fallback)}"
                "（市场归属未经符号验证，判定时点与横截面均按该市场计算）"
            )
        if book_market_fallback:
            print(
                f"[INFO] (R6) 目标簿中无法从符号推断市场的标的已回退到本次运行市场 "
                f"{clock_ctx.market}: {sorted(book_market_fallback)}"
            )

        for sym_market in sorted(market_groups):
            group_symbols = market_groups[sym_market]
            cross_section_symbols = cross_section_markets.get(sym_market, [])
            group_universe = {s: universe[s] for s in cross_section_symbols}
            gap, symbols_used_series = compute_gap_series(group_universe, as_of_date)
            decision = evaluate_overnight_derisk(
                gap,
                symbols_used_series,
                sym_market,
                session_date_for_derisk,
                overnight_derisk_config,
            )
            scaled = apply_overnight_downscale(
                {s: float(current_targets[s]) for s in group_symbols},
                decision,
                cash_proxy_keys,
            )
            for sym, weight in scaled.items():
                current_targets[sym] = weight
            block = decision.ticket_block(overnight_derisk_config)
            overnight_derisk_by_market[sym_market] = block
            for sym in group_symbols:
                overnight_derisk_row_market[sym] = sym_market

            if decision.status is OvernightDeriskStatus.INSUFFICIENT_DATA:
                # (Owner ruling 2026-11-07) insufficient data only WARNS: it does not de-risk,
                # and it does not refuse the ticket -- but it must NEVER look like "not
                # triggered", so the state, the evidence and the reason all print AND land on
                # every affected ticket row.
                print("\n" + "!" * 110)
                print(
                    f"[WARN] (R6) 隔夜暴露下调判据数据不足 (market={sym_market}) —— "
                    "**不降暴露**，且这**不是**「未触发」。"
                )
                print(f"       {decision.reason}")
                print(
                    f"       decision_instant={block['decision_instant']} "
                    f"sessions_used={decision.sessions_used} "
                    f"symbols_used={decision.symbols_used} ratio_applied={block['ratio_applied']}"
                )
                print("!" * 110 + "\n")
            else:
                print(
                    f"\n[OVERNIGHT DERISK / 隔夜暴露] market={sym_market} "
                    f"status={decision.status.value} D={block['decision_instant']} "
                    f"σ_gap={block['sigma_gap']} baseline={block['baseline_median']} "
                    f"ratio={block['ratio_applied']}"
                )

        if not market_groups:
            print(
                "\n[INFO] (R6) 隔夜暴露下调判据已启用，但目标权重中没有任何风险标的"
                "（全部为现金代理），无需判定。"
            )

        overnight_derisk_summary = {
            "spec_version": OVERNIGHT_DERISK_SPEC_VERSION,
            "config": {
                "minutes_before_close": overnight_derisk_config.minutes_before_close,
                "gap_window": overnight_derisk_config.gap_window,
                "baseline_window": overnight_derisk_config.baseline_window,
                "sigma_multiplier": overnight_derisk_config.sigma_multiplier,
                "downscale_ratio": overnight_derisk_config.downscale_ratio,
            },
            "cash_proxy_symbols": sorted(str(s) for s in cash_proxy_keys),
            "status_by_market": {
                market: block["status"] for market, block in overnight_derisk_by_market.items()
            },
            "markets": overnight_derisk_by_market,
        }
        if len(overnight_derisk_by_market) == 1:
            # Normal case: flatten so `summary.json.overnight_derisk.status` is directly
            # readable. A mixed book keeps the per-market map only -- there is no single status,
            # and inventing a fourth word (e.g. "MIXED") would break the closed tri-state.
            only = next(iter(overnight_derisk_by_market.values()))
            overnight_derisk_summary.update(
                {
                    key: only[key]
                    for key in (
                        "status",
                        "market",
                        "decision_instant",
                        "sigma_gap",
                        "baseline_median",
                        "sigma_multiplier",
                        "ratio_applied",
                        "sessions_used",
                        "symbols_used",
                        "reason",
                    )
                }
            )
        # A MERGE into the same summary.json (`persist_run_metadata` is a merge, not an
        # overwrite), so the clock/freshness block written before the data load survives and
        # this run gains one machine-readable decision block. It repeats the "审计字段已写入"
        # banner -- cosmetic, and far cheaper than a second writer that could clobber a key.
        persist_run_metadata(
            args.output_dir,
            clock_ctx,
            freshness_summary=freshness_summary,
            probe_attempts=probe_attempts,
            extra={"overnight_derisk": overnight_derisk_summary},
        )

    # (2026-10-22 incident) Surface the MODEL's executable equity/cash split so
    # it is clearly distinguishable from the Stage-1 advisory target_exposure.
    # The model's equity weight is the sum of risky-symbol targets; the cash
    # weight is the cash proxy target (plus any residual to 100%).
    model_equity_target = float(current_targets.drop(cash_proxy, errors="ignore").sum())
    model_cash_target = float(current_targets.get(cash_proxy, 0.0))
    model_residual = max(0.0, 1.0 - model_equity_target - model_cash_target)
    print(f"\n[INFO] 模型目标仓位 (Model Targets): 权益 {model_equity_target:.1%} | 现金停泊 {model_cash_target:.1%} | 未分配 {model_residual:.1%}")
    print(f"       (Stage-1 target_exposure 仅为咨询值；实际执行以本行模型权益/现金拆分为准)")

    is_today_rebal = (pd.Timestamp(as_of_date) in sparse_weights.index) and (
        not sparse_weights.loc[pd.Timestamp(as_of_date)].dropna().empty
    )
    if not is_today_rebal:
        print(f"\n[INFO] 今日 ({as_of_date}) 非模型既定调仓日 (最近调仓信号日: {latest_rebal_date})。")
        print(f"       将严格执行最低持仓锁定期 (min_holding_bars={min_holding_bars})，锁定未满期持仓，避免日内/隔日频繁反向开平仓。")

    # Check circuit breaker from account_state or health_report
    # (2026-11-12 defect A) The verdict lives INSIDE the report's `portfolio_health` block;
    # the top-level mirror is a fallback (and may be a placeholder). `resolve_stage1_health_gate`
    # reads BOTH archives and keeps the worse answer, and `assert_stage1_gate_usable` refuses
    # BEFORE any order math when either says the breaker was never evaluated.
    #
    # (gate re-review, item 3) `freeze_remaining_bars`, `gate_code`, `is_recovering` and
    # `linear_equity_scale` are ALSO resolved across both archives and keep the worse answer
    # (freeze: max, gate_code: max severity, linear scale: min). Reading them "account_state
    # first" let a STALE carried-over `gate_code="CAUTION_RECOVERING"` mark a Tier-3-halted
    # account as recovering, which skipped the 100% cash sweep below, and let a stale
    # `linear_equity_scale=1.0` override this round's 0.5. A stale archive must never soften
    # the latest report's more severe conclusion.
    _gate_info = assert_stage1_gate_usable(account_state, health_report, run_mode=run_mode)
    circuit_tier = _gate_info["circuit_breaker_tier"]
    freeze_rem = int(_gate_info.get("freeze_remaining_bars") or 0)
    gate_code = _gate_info.get("gate_code")
    # Only true while NOTHING more severe is on the table (see `resolve_stage1_health_gate`):
    # TIER_3_HALT / a positive freeze / a worse gate code all beat CAUTION_RECOVERING.
    is_recovering = bool(_gate_info.get("is_recovering"))

    # (gate re-review, item 4) `web/livetrading/execution_service.py::_get_subprocess_env`
    # seeds every child env with `dict(os.environ)`, so a `LIVETRADING_ALLOW_DEGRADED_GATE`
    # preset in the web SERVICE process is inherited by every Stage-1/Stage-2 run it launches
    # -- the per-run "人工覆盖净值" acknowledgement is then no longer per-run. The web file is
    # NOT modified here (single-owner discipline); this run only refuses to let the permission
    # pass as if a human had confirmed THIS booking: it warns and records the provenance.
    if degraded_gate_ack_env_inherited(_gate_info):
        print("\n" + "!" * 110)
        print(
            "[WARN] 降级放行来自进程环境而非当次人工确认 —— "
            f"{ALLOW_DEGRADED_GATE_ENV} 已存在于本进程环境 (子进程继承自 web 服务)，"
            f"而本次门禁净值来源为 nav_source={_gate_info.get('nav_source')!r}"
            f"（人工裁决应记为 {NAV_SOURCE_OVERRIDE!r}）。"
        )
        print(
            "       该次放行不构成「操作员已裁定本轮净值」的证据；"
            "summary.json 已落 gate_degraded_ack_env_inherited=true 供审计。"
        )
        print("!" * 110 + "\n")
        # Merge (never overwrite) into the same summary.json the earlier stages wrote.
        persist_run_metadata(
            args.output_dir,
            clock_ctx,
            freshness_summary=freshness_summary,
            probe_attempts=probe_attempts,
            extra={"gate_degraded_ack_env_inherited": True},
        )
    is_portfolio_deleverage = False
    # (LV18 item 3) Set ONLY by the Tier-3 halt below. Threaded into the vol-ceiling audit so
    # an emptied book is attributed to the breaker rather than to Stage-1's vol cap. It is
    # deliberately NOT `is_portfolio_deleverage`: the halt path keeps its existing semantics.
    circuit_breaker_superseded = None
    if (circuit_tier == "TIER_3_HALT" or freeze_rem > 0) and not is_recovering:
        print("\n" + "!" * 110)
        print(f"[CIRCUIT BREAKER ENGAGED / 熔断器生效] 账户处于第三级熔断停牌期 (Tier 3 Emergency Halt, 剩余冷冻: {freeze_rem} 交易日)")
        print("根据风控守则，所有风险标的持仓清零，全额切换为现金停泊 (100% Cash Sweep).")
        print("!" * 110 + "\n")
        current_targets = pd.Series(0.0, index=current_targets.index)
        if cash_proxy in current_targets.index:
            current_targets[cash_proxy] = 1.0
        circuit_breaker_superseded = VOL_OVERLAY_SUPERSEDED_BY_CIRCUIT_BREAKER
    elif is_recovering:
        # (item 3) Same resolution as below: the MINIMUM of the two archives.
        raw_scale = _gate_info.get("linear_equity_scale")
        rec_scale = float(raw_scale) if raw_scale is not None else 0.30
        if rec_scale <= 0.0 or rec_scale >= 0.999:
            rec_scale = 0.30
        print(f"[FAST RECOVERY OVERRIDE / 快速恢复] 账户处于快速恢复期 (CAUTION_RECOVERING)，降级为 Tier 2 防御模式，股票仓位比例控制在: {rec_scale:.1%}")
        is_portfolio_deleverage = True
        risky_syms_in_targets = [s for s in current_targets.index if s != cash_proxy]
        current_targets[risky_syms_in_targets] = current_targets[risky_syms_in_targets] * rec_scale
        if cash_proxy in current_targets.index:
            tot_risky = float(current_targets[risky_syms_in_targets].sum())
            current_targets[cash_proxy] = max(0.0, 1.0 - tot_risky)
    elif _gate_info.get("linear_equity_scale") is not None:
        # (item 3) The MINIMUM of the two archives, not "account_state first": a stale 1.0 in
        # the carried state must not cancel the 0.5 this round's report asked for.
        live_scale = float(_gate_info["linear_equity_scale"])
        if live_scale < 0.999:
            print(f"[RISK DAMPING / 风险阻尼] 根据账户实盘回撤，线性压缩股票仓位比例至: {live_scale:.1%}")
            is_portfolio_deleverage = True
            live_scale_clamped = max(0.0, live_scale)
            risky_syms_in_targets = [s for s in current_targets.index if s != cash_proxy]
            current_targets[risky_syms_in_targets] = current_targets[risky_syms_in_targets] * live_scale_clamped
            if cash_proxy in current_targets.index:
                tot_risky = float(current_targets[risky_syms_in_targets].sum())
                current_targets[cash_proxy] = max(0.0, 1.0 - tot_risky)

    # 4. Resolve Reference Portfolio (Actual Holdings vs Strategy Last Rebalance)
    current_shares_dict: Dict[str, int] = {}
    if raw_user_holdings is not None:
        reference_weights, current_shares_dict, total_eq_val, cash_bal_val = resolve_holdings_weights_and_shares(
            raw_user_holdings,
            universe,
            args.portfolio_value,
            cash_proxy,
            as_of_date=as_of_date,
            # One switch, two spellings: `clock_ctx.freshness_strict` already folds
            # `--no-strict-freshness` and `--allow-stale-prices` into one boolean, so the
            # mark-to-market path cannot honour one flag while `assert_fresh_universe`
            # honours the other.
            allow_stale_prices=not clock_ctx.freshness_strict,
        )
        reference = pd.Series(reference_weights)
        reference_source = "User-Supplied Actual Live Brokerage Holdings"
        print("\n" + "-" * 110)
        print("[持仓资产与闲置资金对账 (Holdings & Cash Reconciliation)]")
        print(f"  当前股票持仓市值 : ¥{total_eq_val:>10,.2f} ({total_eq_val/args.portfolio_value:>5.1%})")
        print(f"  推算账户闲置现金 : ¥{cash_bal_val:>10,.2f} ({cash_bal_val/args.portfolio_value:>5.1%})")
        print(f"  账户总资产估值   : ¥{args.portfolio_value:>10,.2f}")
        print("-" * 110)
    elif len(rebalances) >= 2:
        reference = rebalances.iloc[-2].fillna(0.0)
        reference_source = f"Strategy Prior Rebalance ({rebalances.index[-2].strftime('%Y-%m-%d')})"
    else:
        reference = pd.Series(0.0, index=current_targets.index)
        reference_source = "Initial Fresh Launch (100% Cash Base)"

    all_symbols = sorted(list(set(current_targets.index).union(set(reference.index))))
    target_series = current_targets.reindex(all_symbols, fill_value=0.0)
    current_series = reference.reindex(all_symbols, fill_value=0.0)

    # Apply Stage 1 intraday distribution gating (CAUTION_INTRADAY_DISTRIBUTION)
    # (2026-11-12 defect B) Capture the equity sum BEFORE the gate so the vol-overlay audit
    # can attribute the whole chain instead of collapsing "gate x cap x lifecycle x lot
    # rounding" into one opaque number. The gate's own scaling logic is NOT touched.
    _pre_distribution_gate_equity_sum = float(
        sum(
            max(0.0, float(target_series[s]))
            for s in target_series.index
            if cash_proxy is None or str(s) != str(cash_proxy)
        )
    )
    # (defect A, 2026-11-12) ONE resolution for the whole run: the gate below and the
    # provenance/advisory read site further down both consume THIS dict, so the scale
    # that was applied and the scale that is reported can never diverge again (they used
    # to re-implement the same `health_report -> account_state -> 0.50` fallback chain in
    # two places). `enable_intraday_5m` is the switch resolved at the top of `main()`
    # (CLI flag or the strategy's own param) -- the SAME resolution that decided whether
    # the 5m layer was loaded, never a second predicate.
    intraday_gate_state = resolve_intraday_gate_state(
        health_report,
        account_state,
        intraday_5m_enabled=enable_intraday_5m,
    )
    print(format_intraday_gate_line(intraday_gate_state))
    # (defect A/B, 2026-11-12) The SAME three fields land in summary.json, so a consumer
    # that never opens the ticket can still tell WHICH state this run was in and what
    # scale was applied. A merge into the existing summary (never an overwrite).
    _intraday_summary_extra: Dict[str, Any] = {
        "intraday_gate_status": intraday_gate_state["intraday_gate_status"],
        "intraday_gate_reason": intraday_gate_state["intraday_gate_reason"],
        "intraday_buy_scale_applied": intraday_gate_state["intraday_buy_scale_applied"],
        "intraday_5m_status": intraday_gate_state["intraday_5m_status"],
        "intraday_5m_enabled": intraday_gate_state["intraday_5m_enabled"],
    }
    # (2026-11-18, defect D2) Additive and CONDITIONAL: the field exists only when the
    # enrichment actually skipped an undersampled symbol-day, so `summary.json` for a
    # 5m-off run is byte-identical to a pre-change one.
    if intraday_5m_undersampled:
        _intraday_summary_extra[INTRADAY_5M_UNDERSAMPLED_KEY] = intraday_5m_undersampled
    persist_run_metadata(
        args.output_dir,
        clock_ctx,
        freshness_summary=freshness_summary,
        probe_attempts=probe_attempts,
        extra=_intraday_summary_extra,
    )
    target_series = apply_intraday_distribution_gate(
        target_series,
        current_series,
        cash_proxy,
        health_report=health_report,
        account_state=account_state,
        intraday_5m_enabled=enable_intraday_5m,
        gate_state=intraday_gate_state,
    )

    # (`AT7` P2) SHADOW line, computed NEXT TO the real gate and read by it never.
    # `r1_adv` is `None` when Stage-1 could not measure the intraday drawdown; in
    # that case no shadow number is invented (see `compute_r1_advisory`).
    r1_adv = compute_r1_advisory(health_report)
    # The REAL buy-side scale: the scale the gate above ACTUALLY applied to this run's
    # buy increments, read straight out of the ONE resolved state. (defect A, 2026-11-12:
    # this used to re-resolve the same `health_report -> account_state -> 0.50` chain
    # inline, which is how "never measured" became "halve the buys"; the 0.50 default is
    # gone and there is no second copy of the logic.)
    real_intraday_buy_scale = float(
        intraday_gate_state["intraday_buy_scale_applied"]
    )
    # (`AT7` P3) SCOPE OF `intraday_buy_scale`: it is Stage-1's *intraday
    # distribution* brake and NOTHING else. `R4` (cross-sectional dispersion /
    # market-level de-risk) is explicitly OUT OF SCOPE for this row -- there is no
    # `R4` import here, no market-level de-risk is computed, and this scale must
    # not be stretched to cover one. `R1` below is the ONLY thing that composes
    # with it, and only on buy increments.
    #
    # (`AT7` P3) ENFORCEMENT of the frozen composition:
    #     effective_buy_scale = real_buy_scale x r1.multiplier   (0.50 x 0.25 = 0.125)
    # Two gates must both say yes (`r1_derisk_enforcement_enabled`: env kill-switch
    # > `--enforce-r1-derisk` > OFF), so the default path is bit-identical to P2.
    # `apply_r1_intraday_derisk` scales the float weights HERE -- upstream of lot
    # rounding, of the purchasing-power rescale and of the delivered market-value
    # cap -- so a de-risked target still flows through every existing rounding and
    # validation gate instead of bypassing them. It runs AFTER
    # `apply_intraday_distribution_gate`, which is what makes the composition
    # multiplicative rather than a replacement.
    r1_enforced = r1_derisk_enforcement_enabled(getattr(args, "enforce_r1_derisk", False))
    # (2026-11-17 retirement) The banner is emitted HERE, where the two-gate resolution
    # actually settles, and NOT from argparse: this is an *intent of execution*, not a
    # *declaration of a parameter*, and only this line has seen the
    # `LIVETRADING_DISABLE_R1_DERISK` kill-switch. Printing from argparse would let a run
    # the env var just neutralised announce itself as "enabled", and it would also fire on
    # `--help`, which returns before `main` ever reaches this point. The guard is the
    # RESOLVED boolean, so the banner and the behaviour cannot disagree.
    if r1_enforced:
        print("\n" + "!" * 110)
        print(
            "[R1 INTRADAY DERISK RETIRED / 日内回撤降险已退役] "
            "`--enforce-r1-derisk` 已显式开启；R1 已按负结果结项 (2026-11-17)。"
        )
        print(
            "       理由：测量面取决策会话收盘、成交在 T+1 开盘，两者不同基准；"
            "且现路径只压缩买入增量、不下调存量暴露 (sells 与现金腿不动)。"
        )
        print(
            "       重新启用须先满足 docs/intraday_drawdown_derisk.md 的 "
            "`## Revision 2026-11-17` 第 4 节预注册。本条横幅只做声明，"
            "未改动任何算术或默认值。"
        )
        print("!" * 110 + "\n")
    r1_multiplier: Optional[float] = None
    if r1_adv is not None and r1_adv.get("multiplier") is not None:
        r1_multiplier = float(r1_adv["multiplier"])
    # The whole predicate (flag AND real multiplier) lives in this pure helper; on
    # the default OFF path it hands back the caller's own object, so nothing below
    # can tell P3 from P2.
    target_series, r1_applied = resolve_r1_derisk_target(
        target_series,
        current_series,
        cash_proxy,
        enforced=r1_enforced,
        r1_multiplier=r1_multiplier,
    )
    if r1_applied:
        effective_buy_scale = real_intraday_buy_scale * r1_multiplier
        print("\n" + "!" * 110)
        print(
            f"[R1 INTRADAY DERISK / 日内回撤降险] status={r1_adv['status']} "
            f"multiplier={r1_multiplier:.2f}; 买入增量按 实盘系数 {real_intraday_buy_scale:.2%} "
            f"× R1 {r1_multiplier:.2f} = {effective_buy_scale:.2%} 压缩；卖单与现金不动。"
        )
        print("!" * 110 + "\n")

    # ---------------------------------------------------------------------------------
    # (LV18, 2026-11-12) STAGE-1 BARROSO CEILING -> EQUITY BUDGET CAP (not a multiplier)
    #
    # `check_live_portfolio_health.py::evaluate_realized_volatility` always COMPUTED
    # `vol_scaling_factor = clip(target_vol / realized_vol_21d)` and archived it, but
    # nothing consumed it (docs/development_plan.md LV18: "presented as an applied risk
    # action, actually inert"). It is wired HERE, on the TARGET WEIGHT VECTOR, for exactly
    # the reason `apply_r1_intraday_derisk` right above is: a later pass over built rows
    # cannot de-risk an already-invested book without inventing SELLs that would bypass
    # `step_position_lifecycle`'s `can_sell` (China T+1 gestation), the tenure lock and the
    # inertia gate -- measured on 2026-11-11 synthetic replay, the row pass left the
    # delivered book at 78.6% while the row claimed 3.7% (`partial=true`), i.e. inert again.
    #
    # SEMANTICS (`model_equity_sum` = Σ equity targets of the model book):
    #     equity_budget = min(model_equity_sum, vol_scaling_factor)
    # NOT a product: `blend_base.py` already applies its own Garman-Klass target-vol
    # scaling (`blend_target_vol = 0.12`), so multiplying would de-risk the same elevated
    # volatility twice (archived 2026-11-11/205137: 0.463 x 0.370 = 0.171, not 0.370).
    #
    # The implied cash residual is recomputed immediately below (`1 - Σ equity`), so a
    # capped book parks the difference in the cash proxy. `is_portfolio_deleverage=True`
    # is set when the cap binds so the tenure lock permits the trim (L2.40), exactly like
    # the Tier-2 / linear-damping Stage-1 defenses above.
    #
    # ORDERING vs. THOSE DEFENSES (Tier-2 recovery damping / linear drawdown damping):
    # STRICTER WINS, NEVER THE PRODUCT. This pass reads the vector AFTER they scaled it, so
    # it can only tighten an already-damped book: 0.50 damping + 0.37 ceiling -> 0.37 (not
    # 0.185); 0.30 damping + 0.37 ceiling -> binding=False, series untouched (also not
    # 0.111). A Tier-3 halt has already zeroed the book before this point, so the breaker is
    # passed in as `superseded_by` and the audit attributes the empty book to the breaker
    # (`superseded_by_circuit_breaker=true`) instead of crediting the vol cap with it.
    # Strategy-gated (`chan_four_state_blend` ONLY): every other strategy gets its series
    # back untouched and `vol_overlay=None`, keeping its ticket byte-identical.
    #
    # (2026-11-16) SCOPE. `vol_scope_resolution` was resolved once, next to the overlay
    # provenance block, and is reused here (one resolution per run). Under the DEFAULT
    # `stage1` NOTHING below changes: no portfolio vol is computed and the ceiling consumes
    # the Stage-1 factor exactly as before. Only `scope=portfolio` computes
    # `sqrt(w' Σ w)` from the ALREADY-LOADED daily bars against the model's pre-cap target
    # vector, and the ablation that motivated it was INCONCLUSIVE
    # (`backtests_research/20261116_131625_volscope_ablation`), which is why it stays OPT-IN.
    # ---------------------------------------------------------------------------------
    _scope_portfolio_vol: Optional[Dict[str, Any]] = None
    _scope_target_vol: Optional[float] = None
    _scope_target_vol_source: Optional[str] = None
    if (
        vol_scope_resolution["scope"] == VOL_CEILING_SCOPE_PORTFOLIO
        and strategy_key in PORTFOLIO_VOL_OVERLAY_STRATEGY_KEYS
    ):
        _scope_target_vol, _scope_target_vol_source = resolve_target_vol_for_scope(health_report)
        _scope_portfolio_vol = compute_portfolio_volatility(
            target_series,
            universe,
            cash_proxy=cash_proxy,
        )
    target_series, vol_overlay = apply_portfolio_vol_overlay_for_strategy(
        target_series,
        strategy_key=strategy_key,
        params=params,
        health_report=health_report,
        cash_proxy=cash_proxy,
        superseded_by=circuit_breaker_superseded,
        scope=vol_scope_resolution["scope"],
        portfolio_vol=_scope_portfolio_vol,
        target_vol_used=_scope_target_vol,
        target_vol_source=_scope_target_vol_source,
    )
    if vol_overlay is not None:
        if vol_overlay.get("reason") == VOL_OVERLAY_UNAVAILABLE_REASON:
            print(
                "[INFO/VOL OVERLAY] Stage-1 波动率因子不可用（未实测/已降级），"
                "保留模型原始仓位，不做任何缩放（默认 1.0x 会把未测得当成平静市况）。"
            )
        elif vol_overlay.get("superseded_by_circuit_breaker"):
            print(
                "[INFO/VOL OVERLAY] 三级熔断已先行清零风险仓位 "
                f"(superseded_by={vol_overlay.get('reason')})；上限没有参与本次降风险，"
                "不重复缩放，也不把清仓记在上限名下。"
            )
        elif vol_overlay.get("binding"):
            # The vol printed beside the factor must be the one the factor CONSUMED (a
            # portfolio-scoped cap is sized off the portfolio vol, not Stage-1's median);
            # `realized_vol_21d` now always carries the Stage-1 measurement, so reading it
            # here would pair a 30.3% median with an 11.8%-vol factor.
            _rv = vol_overlay.get("consumed_vol_21d", vol_overlay.get("realized_vol_21d"))
            _rv_txt = f"{_rv:.1%}" if isinstance(_rv, (int, float)) else "N/A"
            print("\n" + "!" * 110)
            print(
                f"[RISK ALERT / VOL OVERLAY] Stage-1 Barroso 上限生效: "
                f"模型权益 {vol_overlay['model_equity_sum']:.2%} -> 上限 "
                f"{vol_overlay['capped_equity_sum']:.2%} "
                f"(21d 实测波动 {_rv_txt}, 因子 {vol_overlay['vol_scaling_factor']:.4f}x；"
                f"语义=取上限(min)，非相乘); 超出部分转为现金停泊。"
            )
            # (2026-11-16) SCOPE caption INSIDE the same `!` banner: the percentages above
            # describe a CROSS-SECTIONAL median of single-name vols on the default scope, and
            # the ablation showed that scope cuts exposure without a significant Sharpe gain.
            # The existing line above is kept verbatim (archived readers depend on it).
            _scope_line = format_vol_scope_alert_line(vol_overlay, health_report)
            if _scope_line:
                print(_scope_line)
            print("!" * 110 + "\n")
            is_portfolio_deleverage = True
        else:
            print(
                f"[INFO/VOL OVERLAY] Stage-1 上限未触发（模型权益 "
                f"{vol_overlay['model_equity_sum']:.2%} <= 因子 "
                f"{vol_overlay['vol_scaling_factor']:.4f}x），目标仓位保持不变。"
            )

    # 5. Build Execution Order Plan
    # Compute implied cash weight: strategy outputs equity weights, remainder is cash
    equity_weight_sum = sum(float(target_series[s]) for s in target_series.index if s != cash_proxy)
    implied_cash_weight = max(0.0, 1.0 - equity_weight_sum)
    if cash_proxy not in target_series.index:
        target_series = pd.concat([target_series, pd.Series({cash_proxy: implied_cash_weight})])
        current_series = pd.concat([current_series, pd.Series({cash_proxy: current_series.get(cash_proxy, 0.0)})])
        all_symbols = sorted(list(set(target_series.index).union(set(current_series.index))))
    else:
        target_series[cash_proxy] = implied_cash_weight

    # Resolve exit cooldown bars since last full exit for each symbol
    exit_cooldown = resolve_exit_cooldown(
        all_symbols,
        account_state=account_state,
        output_dir=args.output_dir,
        as_of_date=as_of_date,
    )

    # Detect macro thrust & volume breakout
    macro_dict = health_report.get("market_macro", {})
    thrust_active = (
        bool(macro_dict.get("thrust_active", False))
        or bool(health_report.get("thrust_active", False))
        or float(macro_dict.get("thrust", 0.0) or 0.0) >= 0.60
        or float(macro_dict.get("breadth_thrust_10d", 0.0) or 0.0) >= 0.60
        or float(health_report.get("breadth_thrust_10d", 0.0) or 0.0) >= 0.60
    )

    # Precompute sub-strategy signals for blend strategies
    sub_strategy_weights_by_symbol: Dict[str, Dict[str, float]] = {}
    _sub_strategy_classes: Optional[Dict[str, str]] = None
    _effective_weighting_mode: Optional[str] = None
    # DA2: the date axis the recorded attribution was read on, and per-leg the leg-row
    # date that actually supplied each value. AUDIT ONLY -- nothing reads these back for
    # sizing; they exist so "0.0" can never again be confused between two dates.
    _dim_signals_as_of: Optional[str] = None
    _dim_signals_row_dates: Dict[str, Optional[str]] = {}
    if hasattr(template, "get_sub_strategies"):
        # DA1: 观测层必须消费引擎在 :9250 用过的同一份 _gen_params（含 market /
        # chan_vaa_canary_bars / risk_book_source / live_book），而不是原始 params，
        # 否则 chan_vaa_compound 会在退化 regime 下重算，把持仓标的记成伪 0.0。
        obs_params = _gen_params
        assert "market" in obs_params, "DA1: 观测层需要 _gen_params['market']"
        try:
            sub_strats = template.get_sub_strategies(universe, obs_params)
            # ---- AT8 run-level facts, captured ONCE per run ------------------------
            # Not per symbol and never inside `detail_reason`: these describe the RUN,
            # so they belong beside `params`, not in every ticket row.
            _sub_strategy_classes = {
                sname: type(s_strat).__name__ for sname, s_strat in sub_strats.items()
            }
            if hasattr(template, "resolve_param"):
                # Deliberately the SAME resolver, the SAME `params` and the SAME default
                # the engine's own call uses inside `blend_base.generate_weights` (which
                # this observation layer must not touch). `resolve_param` is pure, so a
                # second call cannot disagree with the first -- but this IS a duplicate
                # call site, disclosed here rather than silently re-deriving the mode.
                _effective_weighting_mode = template.resolve_param(
                    params, "weighting_mode", "rolling_ic_ir", str
                )
            # DA2: 行日期单一事实源. 归因必须读「解释该权重的那条指令日」的腿状态, 而不是
            # 每条腿自己最后一条稀疏行:
            #   1. 票据的 `raw_target_weight` 就来自 `rebalances.iloc[-1]` (`:9257`
            #      `current_targets`, 再经 `:10113` `tgt_w` / `:10129` `raw_tgt_w`), 即
            #      blend 引擎自己的最后一条指令行 -- 归因行必须与它同日。
            #   2. blend 引擎消费的正是 `ffill().fillna(0.0)` (`blend_base.py:1473-1478`),
            #      所以「指令日的有效持仓」才是解释该权重的量; 读取更晚的腿行解释不了
            #      更早的指令 (2026-12-10 run: 601919.SH 的 12-10 腿行是显式 0/0/0,
            #      而它承载的 0.1305 权重写于 12-07, 当日腿态 0.142857/0.042857/0.0)。
            # 值语义不变 (LV8): 仍是该腿自身簿内的原始目标权重, 不是它对 blend 的贡献;
            # 本次只补日期轴, 不改数值口径。
            instruction_ts = (
                pd.Timestamp(rebalances.index[-1]) if len(rebalances) else None
            )
            if instruction_ts is not None:
                _dim_signals_as_of = instruction_ts.strftime("%Y-%m-%d")

                def _cmp_dates(index, ts):
                    """比较用的日期轴副本: 一方 tz-aware、一方 naive 时, 双侧去 tz。

                    (DA2/MINOR-1) 腿帧与 blend 帧的索引可能一方 tz-aware、一方 naive
                    (或类型不同), 直接 `<=` 会抛异常, 而外层 `except Exception: pass`
                    (`:10013-10014`) 会把它静默吞掉、整块归因消失。这里只改**比较副本**,
                    绝不 `tz_localize` 回写、绝不改写任何帧。
                    """
                    dts = pd.DatetimeIndex(index)
                    cts = pd.Timestamp(ts)
                    if (getattr(dts, "tz", None) is None) != (
                        getattr(cts, "tz", None) is None
                    ):
                        if dts.tz is not None:
                            dts = dts.tz_localize(None)
                        else:
                            cts = cts.tz_localize(None)
                    return dts, cts

                for sname, s_strat in sub_strats.items():
                    w_sp = s_strat.generate_weights(universe, obs_params)
                    if w_sp.empty:
                        # 该腿没有可供数的帧: 只跳过这一条腿, 不影响其它腿的归因。
                        continue
                    # per-column ffill 后才是指令日的有效状态 (与引擎同一变换), 值就取该
                    # 日期上的 ffill 行; 用位置索引而非 `.loc`: 稀疏帧若出现重复日期,
                    # `.loc` 会返回 DataFrame, 与旧实现的 `.iloc[-1]` 位置语义也不再一致。
                    w_eff = w_sp.ffill()
                    rebal_sub = latest_rebalance_rows(w_sp)
                    # (DA2/MINOR-1) 失败必须局部且响亮: 只跳过本腿的归因, 不再让日期轴
                    # 解析异常经外层 `except Exception: pass` 静默抹掉整块归因 (该外层
                    # 处理器保持原样, 处理的是别的失败面)。值先算进局部变量, 全部成功
                    # 才落库 —— 否则「值已写、行日期才失败」会留下半条腿。
                    try:
                        leg_dates, leg_ts = _cmp_dates(w_eff.index, instruction_ts)
                        prior_mask = np.asarray(leg_dates <= leg_ts, dtype=bool)
                        if not prior_mask.any():
                            # 该腿的所有行都晚于指令日 (不应发生的稀疏契约违例): 跳过该腿。
                            continue
                        leg_row = w_eff.iloc[int(np.flatnonzero(prior_mask)[-1])]
                        leg_vals = {
                            sym_k: round(float(val_k), 4)
                            for sym_k, val_k in leg_row.items()
                            if pd.notna(val_k)
                        }
                        # 供数行日期 = 该腿在 <= 指令日的**最后一条真实稀疏行** (指令日无
                        # 腿行时 ffill 沿用的就是它), 不是日历上的指令日本身。该腿行内某
                        # 列若为 NaN, ffill 会从更旧的行取值; 本标签按约定只标行日期,
                        # 不逐列展开。
                        rebal_dates, rebal_ts = _cmp_dates(rebal_sub.index, instruction_ts)
                        row_mask = np.asarray(rebal_dates <= rebal_ts, dtype=bool)
                        row_date = (
                            rebal_dates[int(np.flatnonzero(row_mask)[-1])].strftime("%Y-%m-%d")
                            if row_mask.any()
                            else None
                        )
                    except Exception as exc:
                        print(
                            f"[DA2] warning: 子策略 {sname} 的日期轴解析失败，"
                            f"跳过该腿归因（其余腿不受影响）: {exc}",
                            file=sys.stderr,
                        )
                        continue
                    for sym_k, val_k in leg_vals.items():
                        if sym_k not in sub_strategy_weights_by_symbol:
                            sub_strategy_weights_by_symbol[sym_k] = {}
                        sub_strategy_weights_by_symbol[sym_k][sname] = val_k
                    _dim_signals_row_dates[sname] = row_date
        except Exception:
            pass

    # ---- AT8: persist parameter provenance. OBSERVATION ONLY -------------------------
    # Nothing below reads this file back, so a failure here must never alter sizing or the
    # order path: both the pure build and the disk write are wrapped, and the only effect
    # of a failure is one loud stderr warning.
    try:
        _effective_payload = build_effective_params(
            strategy_id=strategy_key,
            strategy_version=strategy_def.get("strategy_version"),
            base_version=strategy_def.get("base_version"),
            config_source=resolved_desc,
            strategy_dump_sha256=_effective_dump_sha,
            as_of=as_of_date,
            run_id=effective_run_id,
            params=effective_param_entries,
            sub_strategy_classes=_sub_strategy_classes,
            effective_weighting_mode=_effective_weighting_mode,
        )
        _written_ep_path = _write_effective_params(args.output_dir, _effective_payload)
        _record_effective_params_status(
            args.output_dir,
            STATUS_CAPTURED if _written_ep_path is not None else STATUS_CAPTURE_FAILED,
        )
    except Exception as exc:
        _record_effective_params_status(args.output_dir, STATUS_CAPTURE_FAILED)
        print(
            f"[EFFECTIVE PARAMS] warning: 参数溯源构建失败，运行继续: {exc}",
            file=sys.stderr,
        )

    # ---- AT3-W2: emit point-in-time cross-sectional signal snapshot. ADVISORY ONLY ---
    if bool(getattr(args, "record_signal_snapshot", True)):
        try:
            _snap_cash_keys = resolve_cash_proxy_target_symbols(
                list(universe.keys()), cash_proxy
            )
            _snap_candidates = tuple(
                sorted(s for s in universe.keys() if s not in _snap_cash_keys)
            )
            if _snap_candidates:
                _write_signal_snapshot_atomic(
                    args.output_dir,
                    template=template,
                    universe=universe,
                    params=_gen_params,
                    candidate_symbols=_snap_candidates,
                    as_of_date=as_of_date,
                    strategy_key=strategy_key,
                    universe_file=getattr(args, "universe_file", None),
                    cutoff_time=getattr(args, "cutoff_time", "15:00"),
                    data_provider=getattr(args, "data_provider", ""),
                    clock_ctx=clock_ctx,
                )
        except Exception as exc:
            print(
                f"[SIGNAL SNAPSHOT] warning: 信号快照阶段异常，运行继续: {exc}",
                file=sys.stderr,
            )

    # Sector holding counts & throttle limit
    sector_counts: Dict[str, int] = {}
    for sym_c, w_c in current_series.items():
        if sym_c != cash_proxy and w_c > 1e-4:
            sec_c = _get_symbol_sector(sym_c)
            sector_counts[sec_c] = sector_counts.get(sec_c, 0) + 1
    max_assets_per_sector = int(params.get("max_assets_per_sector", 3))

    breadth_val = float(macro_dict.get("breadth", health_report.get("breadth", 0.50)) or 0.50)
    thrust_val = float(macro_dict.get("thrust", health_report.get("thrust", 0.50)) or 0.50)
    macro_passed = not ((circuit_tier == "TIER_3_HALT" or freeze_rem > 0) and not is_recovering)

    updated_lifecycle_states: Dict[str, Any] = {}
    rows = []
    stale_price_symbols: List[str] = []
    # (`AT7` P3) ONE portfolio-level advisory block per run, built OUTSIDE the
    # per-symbol loop so every row carries the same object shape. This run is
    # labelled `P3` and REPLACES the `P2` block -- one run is one phase, never
    # two blocks. Honest empty inputs for the two dimensions that still have no
    # live source: no cross-sectional score source exists in the live chain yet
    # (`common/signal_snapshot.py:12-38`) and there is no executed-notional
    # ledger, so the matrix renders INSUFFICIENT and both capacity labels render
    # MISSING. `r1` / `real_buy_scale` / `shadow_buy_scale` keep the same shape as
    # P2; `r1_effective` is flipped to `True` ONLY when the two-gate switch let
    # `apply_r1_intraday_derisk` actually shrink a buy increment, and
    # `effective_buy_scale` is added exactly then.
    #
    # `r1_effective` is (re)assigned here rather than passed to the builder: the
    # builder is the frozen shared shape (`common/advisory_report.py`, owned by
    # P1/P2) and it always renders the conservative `False`; only this caller
    # knows whether an order was really resized.
    advisory_block = build_advisory_block(
        phase=ADVISORY_PHASE_P3,
        leg_reports=(),
        turnover=None,
        participation=None,
        as_of=as_of_date,
        r1=r1_adv,
        real_buy_scale=real_intraday_buy_scale,
    )
    advisory_block["r1_effective"] = r1_applied
    if r1_applied:
        # `_json_number` guard: the ticket writer has no `allow_nan=False` crutch, so
        # a non-finite composed scale must be ABSENT, never `NaN`.
        effective_buy_scale_json = _json_number(
            real_intraday_buy_scale * r1_multiplier
        )
        if effective_buy_scale_json is not None:
            advisory_block["effective_buy_scale"] = effective_buy_scale_json
        # `gates_orders` on the R1 sub-block means "THIS run's orders were actually
        # resized by R1" -- the top-level flag stays `False` because the advisory
        # LAYER never gates (it is a report, not an input to any sizing function).
        advisory_block["r1"]["gates_orders"] = True
    # NOTE on the TOP-LEVEL `gates_orders`: it stays `False`, and that is not in
    # tension with `r1_effective=True`. The flag is the ADVISORY-LAYER fence ("no
    # other gate or sizing function consumes this block" -- still exactly true, the
    # multiplier is applied by the caller from `r1_adv`), while `r1_effective`
    # records that the R1 multiplier itself was applied to buy increments. Flipping
    # the top-level `gates_orders` here would contradict the frozen builder's
    # contract; `advisory_block["r1"]["gates_orders"]` (set above) is the field that
    # does describe this run. The two fields answer two different questions.
    # Exactly ONE R1 log line per run, and only when there was a verdict to
    # report. When enforcement fired the line says so (the banner above already
    # stated the composed scale); otherwise it states the P2 fence in the line
    # itself so a pasted log cannot be mistaken for an executed de-risk.
    if r1_adv is not None and advisory_block.get("shadow_buy_scale") is not None:
        if r1_applied:
            print(
                "[ADVISORY R1 DERISK] real intraday_buy_scale=%.2f | "
                "R1 multiplier=%.2f (status=%s) | "
                "effective_buy_scale=%.2f | APPLIED to buy increments only"
                % (
                    advisory_block["real_buy_scale"],
                    advisory_block["r1"]["multiplier"],
                    advisory_block["r1"]["status"],
                    advisory_block["effective_buy_scale"],
                )
            )
        else:
            print(
                "[ADVISORY SHADOW] real intraday_buy_scale=%.2f | "
                "R1 shadow multiplier=%.2f (status=%s) | "
                "composed shadow scale=%.2f | NOT applied to orders"
                % (
                    advisory_block["real_buy_scale"],
                    advisory_block["r1"]["multiplier"],
                    advisory_block["r1"]["status"],
                    advisory_block["shadow_buy_scale"],
                )
            )
    # (D2-b, 2026-11-30) Resolve the whole-lot rounding MODE once per run:
    # env kill-switch > `--lot-round-nearest` > OFF. Read per-row would be equivalent
    # but this makes the precedence a single, testable decision.
    lot_round_nearest = lot_round_nearest_enabled(getattr(args, "lot_round_nearest", False))
    # (D9c, 2026-11-30) Resolve ONCE for the whole run: `None` = OFF (default). A positive
    # value bounds a locked position's portfolio-deleverage trim; the env kill-switch wins.
    deleverage_locked_max_cut = resolve_deleverage_locked_max_cut(
        getattr(args, "deleverage_locked_max_cut", None)
    )
    for sym in all_symbols:
        # (fix A, 2026-11-30) `echo_audit` was ASSIGNED only inside the non-cash branch
        # (VT3 inertia-echo resolution below) but is READ unconditionally further down in
        # this same iteration (`detail_reason["inertia_echo_audit"]`). The cash-proxy row
        # takes the `if sym == cash_proxy` branch, skips the assignment, and the read then
        # raised `UnboundLocalError` -- a real production crash on every round that had a
        # cash-sweep row (it surfaced on the US PRE_OPEN synthetic round, where the cash
        # leg is always present). Initialised HERE, BEFORE the branch, to the same
        # "no echo" value the non-cash path starts from (`None` = no inertia-echo verdict;
        # the later write is `if echo_audit is not None`, so no key is emitted). This
        # changes NO cash-row control flow and emits NO new ticket field.
        echo_audit: Optional[Dict[str, Any]] = None
        # (D9c, 2026-11-30) Per-row locked-deleverage-cap verdict; `None` = cap did not bind.
        # Initialised BOTH here (cash row / every non-binding row keeps it None) so the
        # `detail_reason` injection below can read it unconditionally.
        _deleverage_locked_cap_block: Optional[Dict[str, Any]] = None
        _deleverage_capped = False
        _cost_basis_reanchored = False
        _cost_basis_peak_below_cost = False
        tgt_w = float(target_series[sym])
        # (2026-10-22 incident, Fix 6) FREEZE the raw strategy target here, before
        # step_position_lifecycle() overwrites `tgt_w` with
        # `decision.target_weight`. Thrust attribution used to subtract the
        # sub-strategy total from the POST-lifecycle target, so a symbol whose
        # allocation came from the macro breadth-thrust bucket but whose
        # lifecycle decision later flattened it (PENDING_ENTRY confirmation
        # pending, inertia filter, tenure lock) showed a residual of exactly 0.0
        # and `macro_breadth_thrust` was silently dropped from
        # `detail_reason.dimension_signals` -- the ticket then claimed the symbol
        # had no thrust allocation at all. This is AUDIT metadata only: every
        # downstream share/trade computation keeps using the lifecycle-adjusted
        # `tgt_w` exactly as before.
        # On an enforced `R1` (`--enforce-r1-derisk`) run this target is already
        # POST-de-risk; stale-lot detection stays correct because a buy increment
        # can only shrink, never invert, so `raw_tgt_w > current >= 0` still holds.
        raw_tgt_w = tgt_w
        cur_w = float(current_series[sym])
        delta_w = tgt_w - cur_w
        abs_delta = abs(delta_w)

        # Get latest close price -- and never silently accept a bar that is not
        # the as_of_date bar (2026-10-22 incident, Fix 2: five held symbols were
        # priced at the 2026-10-21 close with no warning). All freshness policy
        # lives in common/freshness.py; the "no data at all" fallback stays here
        # because a missing frame and a stale frame are different conditions.
        price_stale = False
        price_bar_date: Optional[str] = None
        if sym in universe and not universe[sym].empty:
            price = latest_close(universe, sym, as_of_date, strict=clock_ctx.freshness_strict)
            price_bar_date = last_bar_session(universe[sym])
            price_stale = is_stale_bar(universe[sym], as_of_date)
            if price_stale and sym not in stale_price_symbols:
                stale_price_symbols.append(sym)
        else:
            price = 1.0  # Cash proxy default
            # A non-cash symbol with no frame at all is priced at a placeholder
            # 1.0 -- just as fabricated as a stale close, so it is flagged too
            # (but not raised: the loader already warned / skipped it, and the
            # cash proxy legitimately has no frame when absent from the universe).
            if sym != cash_proxy:
                price_stale = True
                if sym not in stale_price_symbols:
                    stale_price_symbols.append(sym)
                print(f"[WARN] 标的 {sym} 无可用行情数据，价格以占位值 1.0 计; 工单该行标记 price_stale=True。")

        # Calculate lot-rounded shares for equities
        sym_lot = resolve_lot_size(sym, args.lot_size)
        current_val = cur_w * args.portfolio_value
        current_shares = (
            current_shares_dict.get(sym, int(np.round(current_val / price)))
            if (price > 0 and current_val > 0)
            else current_shares_dict.get(sym, 0)
        )

        is_circuit_halt = ((circuit_tier == "TIER_3_HALT" or freeze_rem > 0) and not is_recovering)
        bars_since_exit = exit_cooldown.get(sym, account_state.get("exit_bars_ago", {}).get(sym, 999))
        reentry_cooldown_bars = getattr(args, "reentry_cooldown_bars", 2)
        #: (D6) Stale-input-lot verdict for THIS row (None for the cash leg / a clean row).
        stale_input_lot: Optional[Dict[str, Any]] = None

        if sym == cash_proxy:
            asset_market = "cash"
            action = "SWEEP_CASH" if delta_w > 0 else "RELEASE_CASH"
            reason = "流动性闲置资金归集/释放"
            fast_path_badge = None
            decision_detail = {}
            held_age = 0
            is_tenure_locked = False
            # Cash sweeping is not a gated equity decision.
            blocking_reason = BlockingReason.NONE
        else:
            # Check volume breakout ratio and ATR
            cur_v = 0.0
            ma_v = 0.0
            vol_ratio = 1.0
            sym_atr = None
            if sym in universe and not universe[sym].empty:
                df_sym = universe[sym]
                if "Volume" in df_sym.columns:
                    v_series = df_sym["Volume"].dropna()
                    if len(v_series) > 0:
                        cur_v = float(v_series.iloc[-1])
                        ma_v = float(v_series.iloc[-20:].mean()) if len(v_series) >= 1 else cur_v
                        if ma_v > 0:
                            vol_ratio = cur_v / ma_v
                if all(col in df_sym.columns for col in ("High", "Low", "Close")) and len(df_sym) >= 14:
                    try:
                        from common.indicators import atr
                        sym_atr = float(atr(df_sym, 14).iloc[-1])
                    except Exception:
                        sym_atr = None

            # (M1.1 / Stage C) The two OPT-IN policy gates need bar anchors this
            # loop never carried: a 20-bar MA of close and a 20-bar VWAP (gate 2b's
            # structural floor / gate 3b's reclaim leg), plus a VAL level ONLY if
            # the loaded frame actually has one. They are derived by the SAME
            # helper the backtest simulator uses (`derive_lifecycle_context`), from
            # the SAME frame this loop just priced -- so the ticket and the
            # backtest cannot disagree on a trigger. Warmup / missing data decode
            # to `None` (both gates then no-op); nothing is ever fabricated, and
            # `None` is never read as 0.0.
            #
            # The four values are computed even while both gates are OFF (their
            # defaults): the derivation is a pure trailing window, so it cannot
            # move a decision by itself, and deriving them here means the ON path
            # has no separate code path to rot.
            #
            # `bar=None` (the frame's LAST row) is the as-of session, not a
            # look-ahead: `as_of_universe(universe, as_of_date)` has already
            # truncated every frame to `index <= as_of_date`, and `latest_close`
            # above prices the very same row.
            anchor_ctx = lifecycle_context_at(
                derive_lifecycle_context_from_frame(
                    universe.get(sym),
                    vwap_lookback=int(getattr(lifecycle_cfg, "reentry_vwap_lookback", 20) or 20),
                )
            )

            # Determine market
            if sym.endswith(".SH") or sym.endswith(".SZ") or sym.endswith(".BJ"):
                asset_market = "china"
            elif sym.endswith(".HK") or (sym.isdigit() and len(sym) in (4, 5)):
                asset_market = "hk"
            else:
                asset_market = "china" if getattr(args, "market", None) == "china" else "us"

            # Hydrate or restore AssetLifecycleState
            if sym in lifecycle_states_raw:
                state = AssetLifecycleState.from_dict(lifecycle_states_raw[sym])
                state.current_weight = cur_w
                # (2026-10-22 incident) Capture the actual brokerage weight as
                # a pre-trade snapshot BEFORE step_position_lifecycle mutates
                # `current_weight` to the post-rebalance target. Without this,
                # account_state.json persists the TARGET as if it were the
                # broker weight (see docs/version.md §8).
                state.broker_weight = cur_w
                if entry_prices.get(sym, 0.0) > 0 and state.entry_price <= 0:
                    state.entry_price = float(entry_prices.get(sym, 0.0))
                    # (M4.3) A real recorded cost basis supersedes a cold-start
                    # approximation; carrying the flag afterwards would keep
                    # claiming a stop was anchored on a guess.
                    state.entry_price_approx = False
                if state.entry_price > 0:
                    state.peak_price = max(state.peak_price, state.entry_price, price if current_shares > 0 else 0.0)
                elif state.is_holding() and current_shares > 0 and price > 0:
                    state.peak_price = max(state.peak_price, float(price))
                # (Phase B) RE-ANCHOR on the operator's weighted cost, AFTER the peak
                # recompute above -- so the peak can never be lifted by an underwater
                # operator cost. Gated on held state so non-held (`FLAT` / `COOLDOWN`)
                # symbols never carry active cost-basis provenance.
                if (
                    operator_cost_basis_active
                    and sym in operator_cost_basis
                    and state.is_holding()
                    and (current_shares > 0 or cur_w > 1e-6)
                ):
                    _cost_basis_peak_below_cost = annotate_lifecycle_state_with_cost_basis(
                        state,
                        operator_cost_basis[sym],
                        operator_cost_basis_source or ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
                        operator_cost_basis_source_date,
                    )
                    _cost_basis_reanchored = True
            else:
                cur_sh = current_shares
                is_held = (cur_sh > 0) or (cur_w > 1e-6)
                held_b = holding_bars.get(sym, 1 if is_held else 0)
                # ---- M4.3 COLD START (the ONLY cold start since M4.4 D3) -----
                # There is NO persisted lifecycle state for this symbol, so there is
                # no history to resume. The deleted legacy hydration branch
                # FABRICATED one: `HELD_GESTATION` from a broker holding-bar guess
                # and `PENDING_ENTRY` from a model signal streak -- states the
                # machine was never actually observed in, which the kernel's first
                # step would then silently credit tenure/confirmation for.
                # The rule itself lives in `cold_start_lifecycle_state` (one
                # implementation, unit-tested): zeroed counters, state restricted to
                # FLAT / HELD_ACTIVE / COOLDOWN, `entry_price` falling back to the
                # current price with `entry_price_approx=True` when no cost basis
                # exists.
                state = cold_start_lifecycle_state(
                    sym,
                    is_held=is_held,
                    held_bars=held_b,
                    bars_since_exit=bars_since_exit,
                    reentry_cooldown_bars=reentry_cooldown_bars,
                    entry_price=float(entry_prices.get(sym, 0.0) or 0.0),
                    price=price,
                    current_weight=cur_w,
                )
                # (Phase B) Re-anchor cold-started HELD positions AFTER cold-start peak
                # initialization so an underwater operator cost never lifts `peak_price`.
                if operator_cost_basis_active and sym in operator_cost_basis and is_held and state.is_holding():
                    _cost_basis_peak_below_cost = annotate_lifecycle_state_with_cost_basis(
                        state,
                        operator_cost_basis[sym],
                        operator_cost_basis_source or ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
                        operator_cost_basis_source_date,
                    )
                    _cost_basis_reanchored = True

            # Pre-execution brokerage reconciliation:
            # If the brokerage account has zero shares/weight but UPLSM thinks it is holding,
            # reconcile to FLAT or COOLDOWN to prevent phantom position locks.
            if (current_shares == 0 or cur_w <= 1e-6) and state.is_holding():
                state.state = PositionState.COOLDOWN if (state.cooldown_remaining > 0 or bars_since_exit < reentry_cooldown_bars) else PositionState.FLAT
                if state.state == PositionState.COOLDOWN and state.cooldown_remaining <= 0:
                    state.cooldown_remaining = max(1, reentry_cooldown_bars - bars_since_exit)
                state.held_bars = 0
                state.current_weight = 0.0
                state.entry_price = 0.0
                state.peak_price = 0.0
                state.entry_streak = 0
                state.exit_streak = 0
                # (M4.3) The reconciliation is not a real exit, so it must NOT
                # fabricate a gate-3b anchor (`last_exit_price`), but it does end
                # any structural ladder the phantom holding had accrued.
                state.breakdown_streak = 0
                state.expansion_streak = 0
                # (Phase B) A phantom-holding reconciliation is not a position: the
                # cost-basis anchor provenance must not outlive it, or a re-open would
                # read yesterday's annotation as today's anchor.
                state.entry_cost_basis_applied = False
                state.entry_cost_basis_source = None
                state.entry_cost_basis_source_date = None
                state.peak_below_cost = False
                _cost_basis_reanchored = False
                _cost_basis_peak_below_cost = False

            # (D6, 2026-10-29 incident) The MIRROR of the reconciliation above, and the
            # one that was missing: the lifecycle machine says the asset is gone (FLAT)
            # while the broker/input book still shows a positive weight.  That is exactly
            # the 600584.SH / 600362.SH residual lot, and it used to pass in silence --
            # the row then looked like a legitimate `HOLD` and no reconciliation, NAV or
            # ticket reader had a reason to complain.  Warn loudly, unconditionally.
            if cur_w > 1e-6 and state.state == PositionState.FLAT:
                print(
                    f"[WARN/账户不一致] {sym}: 生命周期状态=FLAT 但券商权重仍为正 "
                    f"(broker_weight={cur_w:.4%}, current_shares={current_shares}); "
                    f"疑似离场后残仓，请核对账本。"
                )

            # (VT3) Resolve inertia echo target weight before lifecycle evaluation
            # (`echo_audit` is initialised to `None` at the TOP of this loop iteration --
            # see `fix A` -- because the cash-proxy branch never reaches this line yet the
            # ticket audit block below reads it unconditionally.)
            if (
                lifecycle_cfg.suppress_inertia_echo
                and isinstance(live_inertia_meta, dict)
                and sym in live_inertia_meta
            ):
                resolved_tgt, echo_audit = resolve_inertia_echo_target(
                    tgt_w,
                    cur_w,
                    live_inertia_meta.get(sym),
                    was_voided_buy=(sym in recent_voided_buys),
                    suppress_voided_echo=True,
                    suppress_general_echo=bool(lifecycle_cfg.suppress_general_inertia_echo),
                )
                if echo_audit is not None:
                    if sym in recent_voided_buys:
                        v_src = recent_voided_buys[sym]
                        echo_audit["voided_date"] = str(v_src.get("voided_date", ""))
                        echo_audit["voided_shares"] = int(v_src.get("voided_shares", 0))
                    tgt_w = resolved_tgt
                    print(
                        f"[INFO/INERTIA_ECHO] {sym}: {echo_audit['action_taken']} ({echo_audit['carry_reason']}) "
                        f"pre={echo_audit['effective_pre_inertia_weight']:.4f} "
                        f"post={echo_audit['original_target']:.4f} cur={cur_w:.4f} -> target={tgt_w:.4f}"
                    )

            decision = step_position_lifecycle(
                state=state,
                raw_target_weight=tgt_w,
                current_price=price,
                cfg=lifecycle_cfg,
                market=asset_market,
                current_volume=cur_v if cur_v > 0 else None,
                ma20_volume=ma_v if ma_v > 0 else None,
                market_breadth=thrust_val if thrust_active else breadth_val,
                atr=sym_atr,
                is_emergency_halt=is_circuit_halt,
                is_market_open=is_market_open,
                is_portfolio_deleverage=is_portfolio_deleverage,
                ma20_close=anchor_ctx["ma20_close"],
                vwap20=anchor_ctx["vwap20"],
                vol_ma20=anchor_ctx["vol_ma20"],
                val=anchor_ctx["val"],
                # OPT-IN forced-exit channel (`None` for every non-blend strategy
                # and for a blend with the rule off -- a strict no-op).
                forced_exits=live_forced_exits,
                # (2026-11-26, `BASE_VERSION 2.5.0`) ZR1 request semantics metadata
                request_meta=(live_request_meta.get(sym) if isinstance(live_request_meta, dict) else None),
            )

            action = decision.action
            tgt_w = decision.target_weight
            delta_w = tgt_w - cur_w
            abs_delta = abs(delta_w)
            reason = decision.reason
            fast_path_badge = None
            decision_detail = decision.detail_reason
            # (L2.24) The lifecycle machine's own structured verdict. Every
            # override below that changes `action` MUST also restate this, so a
            # row can never claim one gate while having been decided by another.
            blocking_reason = decision.blocking_reason

            # (L2.23) NOT evaluated on a closed market: the script-level
            # min-entry relabel below is a SIGNAL-filter story ("目标未达门槛"),
            # which would read as "a signal was evaluated and rejected" on a day
            # nothing was evaluated at all. The economics are identical either way
            # (both write tgt_w = 0.0 for a flat symbol), so skipping it on a
            # freeze day is a pure semantics fix.
            is_market_closed_freeze = (
                coerce_blocking_reason(decision.blocking_reason)
                is BlockingReason.MARKET_CLOSED_FREEZE
            )

            if (
                not is_market_closed_freeze
                and cur_w == 0.0
                and 0.0 < target_series[sym] < min_entry_thresh
            ):
                if not (echo_audit is not None and echo_audit.get("suppressed")):
                    action = "HOLD_FILTERED"
                    tgt_w = 0.0
                    delta_w = 0.0
                    abs_delta = 0.0
                    blocking_reason = BlockingReason.MIN_ENTRY_THRESHOLD
                    reason = f"目标仓位未达最低建仓/调仓门槛 (目标 {target_series[sym]:.1%} < 门槛 {min_entry_thresh:.0%}，防微量试错损耗)"

            if echo_audit is not None and echo_audit.get("suppressed"):
                suppress_tag = f" [内层惯性回声抑制: {echo_audit.get('action_taken', 'INERTIA_ECHO')}]"
                if suppress_tag not in reason:
                    reason = f"{reason}{suppress_tag}"

            if decision.fast_path_triggered:
                fast_path_badge = f"⚡[{decision.fast_path_triggered}]"
                if fast_path_badge not in reason:
                    reason = f"{reason} {fast_path_badge}"

            if action == "COOLDOWN_BLOCKED":
                # `action` is widened to the shared HOLD_FILTERED label, but the
                # reason stays distinguishable through `blocking_reason`
                # (L2.24) -- that is the whole point of the enum.
                action = "HOLD_FILTERED"
                blocking_reason = BlockingReason.COOLDOWN_BLOCKED

            # (2026-10-22 incident, Fix 4a) Explicit allow-list, NOT an
            # implicit "everything that is not HOLD". CANCEL_PENDING must never
            # collapse into NO_POSITION: NO_POSITION rows are dropped from the
            # ticket a few lines below, which is precisely how 601857.SH became
            # invisible. Only a genuinely flat, never-signalled HOLD is a
            # no-position row.
            if (
                cur_w == 0.0
                and tgt_w == 0.0
                and action in ("HOLD", "COOLDOWN_BLOCKED")
                and not state.is_holding()
            ):
                action = "NO_POSITION"

            held_age = state.held_bars if state.is_holding() else 0
            is_tenure_locked = bool(state.held_bars < min_holding_bars if state.is_holding() else False)
            is_china_t1_gestation = (asset_market == "china" and state.held_bars < 1)
            should_block_tenure = is_china_t1_gestation or (is_tenure_locked and not is_portfolio_deleverage)

            # (2026-10-22 incident, belt-and-suspenders) Fix 1 already gates
            # partial-trim SELLs on `can_sell` inside position_lifecycle.py.
            # This is a SECOND defensive layer for any residual code path that
            # still emits a SELL while the asset is tenure-locked: a positive
            # target weight (partial trim) is downgraded to HOLD_FILTERED and
            # the weight is pinned to the current holding so no SELL order is
            # ever generated during the minimum-holding lock.
            #
            # Full exits (tgt_w <= 0) are intentionally NOT re-blocked here:
            #  - Stop-loss / emergency-halt SELLs (tgt_w == 0) are emitted by
            #    position_lifecycle.py REGARDLESS of the tenure lock (the lock
            #    is explicitly EXEMPTED for risk exits — see
            #    common/position_lifecycle.py), so they must flow through
            #    untouched and liquidate today.
            #  - Signal-driven full exits on a locked position are already
            #    downgraded to HOLD_FILTERED by position_lifecycle.py's
            #    `can_sell` gate, so they never reach this layer as a SELL.
            #
            # (2026-10-22 incident) The tenure lock is a China T+1 gestation
            # concept; `can_sell` inside position_lifecycle.py is
            # `market != "china" or held_bars >= min_holding_bars`. The
            # `is_tenure_locked` flag above is held_bars-only, so it must be
            # re-scoped to `asset_market == "china"` here to avoid over-blocking
            # partial-trim SELLs for non-China (US/HK) strategies where the
            # lock does not apply.
            # (L2.40) When portfolio deleveraging is active (`is_portfolio_deleverage`),
            # partial trims are permitted provided China T+1 gestation (`held_bars >= 1`)
            # is satisfied.
            if should_block_tenure and asset_market == "china" and action == "SELL" and tgt_w > 0:
                action = "HOLD_FILTERED"
                tgt_w = cur_w
                delta_w = 0.0
                abs_delta = 0.0
                # (L2.24) The SELL was vetoed by the tenure lock, not by inertia,
                # not by a closed market.
                blocking_reason = BlockingReason.TENURE_LOCKED
                # Keep the persisted lifecycle weight consistent with the
                # downgraded no-trade decision (no SELL order is emitted, so
                # current_weight must remain the broker weight, not the
                # unexecuted trim target that step_position_lifecycle may have
                # already staged into state.current_weight).
                state.current_weight = cur_w
                lock_reason = f"未满最低持仓周期 (持仓 {state.held_bars} 日 < 最低 {min_holding_bars} 日，锁定防洗盘)"
                reason = f"{lock_reason} | 原信号: {reason}" if reason and reason != lock_reason else lock_reason

            updated_lifecycle_states[sym] = state.to_dict()

            # (D6, 2026-10-29 incident) STALE-INPUT-LOT guard.  600584.SH / 600362.SH were
            # sold out of the model but kept 100-share residuals in the operator's input
            # book.  The lifecycle machine was already FLAT, and the inertia filter compares
            # the target against the residual's OWN weight (2.49% < 5%), so the row was
            # emitted as `HOLD` with `shares: 0` every single day and the lot could never be
            # liquidated: a position the model no longer wants, permanently stuck in the
            # book.  Detection + annotation is unconditional; the SELL itself needs
            # `--liquidate-stale-input-lots` (and survives the
            # `LIVETRADING_DISABLE_STALE_LOT_LIQUIDATION=1` kill-switch), so the default
            # behaviour cannot change a single order.
            #
            # `raw_tgt_w` (the pre-lifecycle model target) is the witness, NOT `tgt_w`: on
            # the inertia path the lifecycle machine rewrote `tgt_w` to `state.current_weight`,
            # which is the residual's own weight and therefore hides the fact that the model
            # asked for zero.
            #
            # (2026-10-29 review, finding 1) SCOPE GATE: only rows the lifecycle did NOT
            # already decide to liquidate may be assessed. The risk-exit paths in
            # `common/position_lifecycle.py` (hard stop / ATR trailing stop / Tier-3
            # emergency halt / confirmed normal exit) all move the state to COOLDOWN
            # BEFORE returning the SELL, i.e. `state.is_holding()` is False and
            # `current_shares > 0` after the call -- shape-identical to a residual lot.
            # Without this gate the guard appended "本行不下单" to a row that DOES place an
            # order, and under `--liquidate-stale-input-lots` it rewrote the exit reason to
            # `STALE_LOT_REASON | 原信号: <stop-loss/circuit-breaker>`, so grepping the
            # badge for residual-lot cleanups also matched real risk events.
            # Both the machine's own verdict (`decision.action`) and the effective row
            # action are consulted: any later gate (tenure lock) that downgrades a SELL
            # cannot resurrect the annotation either.
            lifecycle_liquidates = is_liquidation_event(
                decision.action
            ) or is_liquidation_event(action)
            if not lifecycle_liquidates:
                stale_input_lot = assess_stale_input_lot(
                    current_shares=current_shares,
                    model_target=raw_tgt_w,
                    is_holding=state.is_holding(),
                    lifecycle_action=action,
                    enforce=stale_lot_liquidation_enabled(
                        getattr(args, "liquidate_stale_input_lots", False)
                    ),
                    price=price,
                )
            if stale_input_lot and stale_input_lot["detected"]:
                mode = "已启用强制清出" if stale_input_lot["enforced"] else "告警模式（未启用 --liquidate-stale-input-lots，本行不下单）"
                print(
                    f"[WARN/残仓] {sym}: 模型目标为 0 且生命周期状态={state.state.value}，"
                    f"但输入账本仍有 {current_shares} 股残仓；惰性阈值不会清出它。{mode}"
                )
                if stale_input_lot["enforced"]:
                    # A real liquidation is never labelled as blocked (L2.24): the row's
                    # structured verdict must be NONE, exactly like the lot-rounding
                    # liquidation path below.
                    action = "SELL"
                    tgt_w = 0.0
                    delta_w = -cur_w
                    abs_delta = abs(delta_w)
                    reason = (
                        f"{stale_input_lot['reason']} | 原信号: {reason}"
                        if reason and reason != stale_input_lot["reason"]
                        else stale_input_lot["reason"]
                    )
                    blocking_reason = BlockingReason.NONE
                else:
                    # Warn-only: keep the row exactly as the gates decided it, but make the
                    # condition impossible to miss in the printed/CSV ticket.
                    reason = f"{reason} {stale_input_lot['reason']}".strip() if reason else stale_input_lot["reason"]

        # Determine board price limits and 5m microstructure indicators (R10 & R11)
        sym_name = symbol_names.get(sym, sym)
        if is_placeholder_stock_name(sym_name, sym):
            sym_name = _FALLBACK_STOCK_NAMES.get(sym, sym)
        is_st = ("ST" in sym_name.upper()) if sym_name else False
        is_etf = (sym.startswith("51") or sym.startswith("15") or sym.startswith("56") or sym.startswith("58") or sym.startswith("16"))
        decimals = 3 if is_etf else 2
        tick_tol = 0.001 if is_etf else 0.01

        if is_st:
            limit_pct = 0.05
        elif sym.endswith(".BJ") or sym.startswith("43") or sym.startswith("83") or sym.startswith("87") or sym.startswith("92"):
            limit_pct = 0.30
        elif sym.startswith("688") or sym.startswith("300") or sym.startswith("301"):
            limit_pct = 0.20
        else:
            limit_pct = 0.10

        df_sym_all = universe.get(sym, pd.DataFrame())
        is_new_stock = (len(df_sym_all) <= 5)
        if is_new_stock:
            limit_pct = 1.0  # exempt

        # ---- PRICE-BAND ANCHOR (2026-11-17 fix) -------------------------------------
        # Two DIFFERENT sessions are in play in this block, and their boards are NOT
        # mutually replaceable:
        #   * the TICKET FILLS AT THE `T+1` OPEN (`execution_session=as_of+1` /
        #     `price_reference=next_open`, see `overnight_gap_hint`). The exchange band a
        #     `T+1` order must respect is anchored on the **`T` close** -- `price`, the
        #     as-of close `latest_close()` just returned (the frame's last bar IS `T`).
        #   * "was `T` limit-locked?" (`LIMIT_UP_LOCKED` / `LIMIT_DOWN_ILLIQUID_RISK`)
        #     is a statement about **session `T`**, whose board is anchored on the `T-1`
        #     close -- hence `prev_close = Close[-2]`. That pair is CORRECT and must stay
        #     on the `_session_t` variables below; re-pointing it at the `_next` band
        #     would silently disable both risk vetoes.
        # The stale-clamp defect this replaces: the `T-1` band used to also clamp the
        # SUGGESTED limit price. After a limit-sized `T` move the old board sits on the
        # wrong side of `price`, so the clamp only ever tightened the ticket -- a buy
        # limit shaved down to the PREVIOUS session's ceiling, a sell limit lifted to the
        # previous session's floor -- i.e. a stale, silently unfillable order. It never
        # emitted an out-of-band price (the direction is always tightening), which is why
        # nothing alarmed.
        # `last_locked` (`Last_3Bars_Locked_Limit`) is likewise a **`T`-session fact** and
        # keeps suppressing a `T+1` BUY. That is deliberately conservative: it can only
        # DECLINE to chase a name that just locked, never place a wrong-priced order.
        prev_close = price
        if len(df_sym_all) >= 2:
            prev_close = float(df_sym_all["Close"].iloc[-2])

        # Session `T` board (anchored on the `T-1` close): ONLY the "was T locked?" test.
        p_limit_up_session_t = round(prev_close * (1.0 + limit_pct), decimals) if limit_pct < 1.0 else price * 2.0
        p_limit_down_session_t = round(prev_close * (1.0 - limit_pct), decimals) if limit_pct < 1.0 else 0.01
        # Session `T+1` board (anchored on the `T` close == `price`): what the suggested
        # limit price is clamped against, because that is when the order actually fills.
        p_limit_up_next = round(price * (1.0 + limit_pct), decimals) if limit_pct < 1.0 else price * 2.0
        p_limit_down_next = round(price * (1.0 - limit_pct), decimals) if limit_pct < 1.0 else 0.01

        last_locked = 0
        intraday_vwap = None
        vwap_prem_pct = None
        chan_5m_state = "N/A"
        chan_5m_zg = 0.0

        if not df_sym_all.empty:
            last_row = df_sym_all.iloc[-1]
            if "Last_3Bars_Locked_Limit" in last_row and pd.notna(last_row["Last_3Bars_Locked_Limit"]):
                last_locked = int(last_row["Last_3Bars_Locked_Limit"])
            if "VWAP" in last_row and pd.notna(last_row["VWAP"]):
                intraday_vwap = float(last_row["VWAP"])
            if "VWAP_Prem_5m" in last_row and pd.notna(last_row["VWAP_Prem_5m"]):
                vwap_prem_pct = float(last_row["VWAP_Prem_5m"])
            if "Chan_5m_State" in last_row and pd.notna(last_row["Chan_5m_State"]):
                chan_5m_state = str(last_row["Chan_5m_State"])
            if "Chan_5m_ZG" in last_row and pd.notna(last_row["Chan_5m_ZG"]):
                chan_5m_zg = float(last_row["Chan_5m_ZG"])

        execution_warning = None

        # ---------------------------------------------------------------------------
        # (D9c, 2026-11-30) LOCKED-POSITION PORTFOLIO-DELEVERAGE TRIM CAP.
        #
        # This pass runs AFTER `step_position_lifecycle` / the tenure-lock block and BEFORE
        # the share arithmetic, so a capped trim flows through the SAME `trade_val ->
        # raw_shares -> lot` path the ticket already uses. It ONLY rewrites `tgt_w` /
        # `delta_w` / `abs_delta` for a row that is simultaneously (a) a portfolio-level
        # deleverage, (b) tenure-locked, and (c) a PARTIAL trim (`SELL`, target > 0). Full
        # exits (stop-loss / emergency halt, target <= 0) and non-locked names return the
        # caller's target untouched (`block is None`), so the default run and every row the
        # switch is not meant to touch stay byte-identical.
        #
        # The deferred equity is NOT sold: the cash proxy is reconciled LATER from the
        # delivered equity trades (`actual_post_trade_cash = initial_cash - equity_trades`),
        # so holding the shares automatically lowers the cash/BIL target and the book still
        # sums to 1 -- no extra cash bookkeeping is needed here.
        # ---------------------------------------------------------------------------
        if deleverage_locked_max_cut is not None and sym != cash_proxy and asset_market == "china":
            _capped_tgt, _deleverage_locked_cap_block = apply_deleverage_locked_cap(
                cur_w,
                tgt_w,
                max_cut=deleverage_locked_max_cut,
                is_tenure_locked=bool(is_tenure_locked),
                action=action,
                is_portfolio_deleverage=bool(is_portfolio_deleverage),
            )
            if _deleverage_locked_cap_block is not None:
                tgt_w = _capped_tgt
                delta_w = tgt_w - cur_w
                abs_delta = abs(delta_w)
                _deleverage_capped = True

        trade_val = delta_w * args.portfolio_value
        raw_shares = 0.0
        if sym != cash_proxy and price > 0:
            # (2026-10-22 incident, Fix 4b) CANCEL_PENDING is a RECORD row, not an
            # order: it keeps the existing share count and trades nothing. Listing
            # it explicitly (rather than letting it fall through to the trailing
            # `else`) keeps the "no tradable instruction" guarantee self-evident.
            if action in ("HOLD_FILTERED", "HOLD", "COOLDOWN_BLOCKED", "NO_POSITION", "CANCEL_PENDING"):
                target_shares = current_shares
                delta_shares = 0
                actual_trade_val = 0.0
                raw_shares = 0.0
            elif action == "BUY":
                # Check LIMIT_UP_LOCKED (R10)
                if limit_pct < 1.0 and (price >= p_limit_up_session_t - tick_tol or last_locked == 1):
                    action = "HOLD_FILTERED"
                    target_shares = current_shares
                    delta_shares = 0
                    actual_trade_val = 0.0
                    raw_shares = 0.0
                    tgt_w = cur_w
                    delta_w = 0.0
                    abs_delta = 0.0
                    # (2026-11-18 wording) The old text -- "涨停封板无法买入" -- asserted a
                    # `T+1` market fact from a `T`-session observation: this row's BUY is
                    # never submitted, so nothing here measured whether tomorrow's open
                    # would actually be unfillable. That is the same defect class as the
                    # LIMIT_DOWN text below (a `T` fact published as a `T+1` verdict), and
                    # it matters because "无法买入" reads as a market fact while the rule
                    # applied is a POLICY choice (decline to chase a name that just
                    # locked). No LIMIT_UP counterpart of the down-side study exists, so
                    # this branch makes the narrower claim it can support.
                    # DECISION UNTOUCHED: HOLD_FILTERED / delta_shares=0 /
                    # blocking_reason=LIMIT_UP_LOCKED below are byte-identical.
                    reason = (
                        "T日收盘触及涨停板，本行按规则放弃本次买入（不追板，非断言市场无法成交）"
                        " (LIMIT_UP_LOCKED)"
                    )
                    execution_warning = "LIMIT_UP_LOCKED"
                    # (L2.24) A BUY that was vetoed at the exchange board, not at
                    # the lifecycle machine.
                    blocking_reason = BlockingReason.LIMIT_UP_LOCKED
                else:
                    raw_buy_shares = trade_val / price
                    raw_shares = raw_buy_shares
                    # (D2-b, 2026-11-30) BUY leg only: `nearest=False` (default) is the
                    # pre-D2-b floor, byte-identical; `True` rounds to the closest lot.
                    lot_buy_shares = round_buy_shares_to_lot(
                        raw_buy_shares, sym_lot, nearest=lot_round_nearest
                    )
                    delta_shares = max(0, lot_buy_shares)

                    # Check INTRADAY_OVEREXTENDED_TRIM
                    if vwap_prem_pct is not None and vwap_prem_pct > 0.035 and not df_sym_all.empty and df_sym_all.iloc[-1].get("Chan_5m_Sell_Trigger") == 1:
                        trimmed_shares = int(np.floor((delta_shares * 0.5) / sym_lot) * sym_lot)
                        if trimmed_shares < delta_shares:
                            delta_shares = max(0, trimmed_shares)
                            reason = f"{reason} [日内透支追高降档 INTRADAY_OVEREXTENDED_TRIM]"

                    target_shares = current_shares + delta_shares
                    actual_trade_val = delta_shares * price
            elif action == "SELL":
                # ---- `LIMIT_DOWN_ILLIQUID_RISK`: what this veto actually measures -----
                # (2026-11-18, real-data OFFLINE study -- read-only DuckDB, no network.)
                #
                # The old reason text said "跌停封死/流动性枯竭" ("sealed limit-down / liquidity
                # exhausted"), which reads like a claim that the sell cannot execute. The
                # label is set purely from a `T`-SESSION fact (`price <= *_session_t + tick`
                # or `last_locked == -1`); nothing in this branch observes tomorrow's book,
                # and the freeze never blocks a sell at all -- the SELL below still ships and
                # only its proceeds are held out of purchasing power / the cash sweep.
                #
                # Measured on the 20 deployed A-shares, 2024-01-02..2026-11-17, 13,756
                # symbol-days after dropping the 109 ex-dividend days (earlier history was
                # excluded: `adjust_factors` re-bases across 2024-01-02 and manufactures
                # 10-12% phantom gaps):
                #   * `T` closed on the limit-down board:                19 (0.138%)
                #   * `T+1` OPEN still at/below that board (unfillable):  1/19 = 5.3%
                #     (Wilson 95% CI 0.9%-24.6%; 239x the 0.022% base rate)
                #   * `T+1` OPEN already above it (freeze was STALE):    18/19 = 94.7%
                #     (Wilson 95% CI 75.4%-99.1%)
                #   * longest run of consecutive limit-down closes: 2 sessions (17/19 = 1)
                #   * stale-freeze cost: about 0.2% of NAV, roughly once per 181 rounds
                #     (deployed book, 4 holdings) -- the veto holds one session of
                #     purchasing power and pauses the cash sweep; it is a CASH-FLOW safety
                #     hold against an unrecoverable overdraft, not a sell prohibition.
                #
                # TWO NEGATIVE FINDINGS -- both must survive any future "tightening":
                #   (a) The only correct freeze and the only all-day seal are NOT the same
                #       day. So "was `T` sealed all day?" / "did the 5m bars never leave the
                #       floor?" has NO predictive power in this sample, and narrowing the
                #       veto on that test would drop the one case it got right.
                #   (b) n=19 bounds the claim: it supports a DIRECTION (the freeze is usually
                #       stale), not the 5.3% as a precise probability. Do not quote the
                #       percentage without the CI.
                # Hence: no logic change (narrowing is unsupported, widening is harmful --
                # SSOT `docs/development_plan.md` 2026-11-17/18 盘后口径收尾补记 item 7);
                # only this text plus the `T+1` board in `detail_reason["limit_board"]`
                # become honest about which session they describe.
                if limit_pct < 1.0 and (price <= p_limit_down_session_t + tick_tol or last_locked == -1 or cur_v == 0.0):
                    execution_warning = "LIMIT_DOWN_ILLIQUID_RISK"
                    # Fact-shaped: say what was observed on `T` and what the label does.
                    # The enum token is kept verbatim -- `test_blend_intraday_5m.py`
                    # asserts it as a substring of this reason.
                    reason = (
                        f"{reason} [T日收盘触及跌停板；T+1开盘多数可成交，本标签为资金保险持有"
                        "（冻结一拍购买力与现金归集），不是禁止卖出 LIMIT_DOWN_ILLIQUID_RISK]"
                    )

                if tgt_w <= 1e-6:
                    raw_shares = -float(current_shares)
                    delta_shares = -current_shares
                    target_shares = 0
                    actual_trade_val = delta_shares * price
                else:
                    raw_sell_shares = abs(trade_val) / price
                    raw_shares = -raw_sell_shares
                    # SELL leg: whole-lot CEIL, untouched by `--lot-round-nearest`.
                    # (D9c) A CAP-BOUND locked trim must never exceed the cap, so it rounds
                    # the capped quantity DOWN to whole lots (a 40.7-share cap allows 0 lots,
                    # not 100). If that floors to 0 the shares are KEPT (the original position
                    # stands) -- requirement "超出的部分不卖（保持原股数）".
                    if _deleverage_capped:
                        lot_sell_shares = int(np.floor(raw_sell_shares / sym_lot + 1e-9) * sym_lot)
                    else:
                        lot_sell_shares = round_sell_shares_to_lot(raw_sell_shares, sym_lot)
                    lot_sell_shares = min(max(0, lot_sell_shares), current_shares)
                    if _deleverage_capped and lot_sell_shares == 0:
                        action = "HOLD_FILTERED"
                        blocking_reason = BlockingReason.TENURE_LOCKED
                        tgt_w = cur_w
                        delta_w = 0.0
                        abs_delta = 0.0
                        raw_shares = 0.0
                        delta_shares = 0
                        target_shares = current_shares
                        actual_trade_val = 0.0
                        reason = f"{reason} [锁定期去杠杆上限取整为0手，维持原股数]"
                        state.current_weight = cur_w
                        if sym in updated_lifecycle_states and isinstance(updated_lifecycle_states[sym], dict):
                            updated_lifecycle_states[sym]["current_weight"] = cur_w
                        if isinstance(_deleverage_locked_cap_block, dict):
                            _req_dw = abs(
                                float(_deleverage_locked_cap_block.get("requested_delta_weight") or 0.0)
                            )
                            _deleverage_locked_cap_block["applied_delta_weight"] = 0.0
                            _deleverage_locked_cap_block["deferred_weight"] = round(_req_dw, 6)
                            _deleverage_locked_cap_block["lot_floored_to_zero"] = True
                    else:
                        delta_shares = -lot_sell_shares
                        target_shares = current_shares + delta_shares
                        actual_trade_val = delta_shares * price
            else:
                target_shares = current_shares
                delta_shares = 0
                actual_trade_val = 0.0
                raw_shares = 0.0
        else:
            target_shares = 0
            current_shares = 0
            delta_shares = 0
            actual_trade_val = 0.0
            raw_shares = 0.0

        # Suggested limit prices (R11 + OG2 opt-in sigma_20 buffer + LV26 passive support)
        # These fill at the `T+1` OPEN, so they are clamped against the `T+1` board
        # (`*_next`, anchored on the `T` close) -- NOT the `T`-session board above.
        suggested_limit_price = price
        passive_support_limit_price = price
        passive_support_basis = ""
        _og2_enabled = bool(getattr(args, "enable_sigma_limit_buffer", True))
        _og2_buf_pct: Optional[float] = None
        _og2_buf_src: Optional[str] = None
        if sym != cash_proxy and price > 0:
            if not _og2_enabled:
                if action == "BUY":
                    suggested_limit_price = min(p_limit_up_next, round(price * 1.002, decimals))
                    passive_support_limit_price, passive_support_basis = compute_buy_passive_support_limit_price(
                        price=price,
                        suggested_limit_price=suggested_limit_price,
                        p_limit_down_next=p_limit_down_next,
                        decimals=decimals,
                        intraday_vwap=intraday_vwap,
                        chan_5m_zg=chan_5m_zg,
                        daily_df=universe.get(sym),
                        as_of_date=as_of_date,
                        buf_px=round(price * 1.002, decimals),
                    )
                elif action == "SELL":
                    if "止损" in reason or "HALT" in reason or "EMERGENCY" in reason:
                        suggested_limit_price = max(p_limit_down_next, round(price * 0.997, decimals))
                    else:
                        suggested_limit_price = max(p_limit_down_next, round(price * 0.998, decimals))
                    passive_support_limit_price = suggested_limit_price
                    passive_support_basis = "suggested_limit"
            elif action in ("BUY", "SELL"):
                _is_stop_or_halt = ("止损" in reason or "HALT" in reason or "EMERGENCY" in reason)
                _sym_sigma_20 = compute_symbol_sigma_20(universe.get(sym), as_of_date=as_of_date)
                _og2_buf_pct, _og2_buf_src = resolve_dynamic_limit_buffer(
                    action,
                    enable_sigma_limit_buffer=True,
                    sigma_20=_sym_sigma_20,
                    is_stop_or_halt=_is_stop_or_halt,
                    k=float(getattr(args, "sigma_limit_buffer_k", 0.5)),
                    buf_min=float(getattr(args, "sigma_limit_buffer_min", 0.002)),
                    buf_max=float(getattr(args, "sigma_limit_buffer_max", 0.020)),
                    buy_buf_max=float(getattr(args, "sigma_limit_buffer_buy_max", 0.010)),
                )
                if action == "BUY":
                    _buf_px = round(price * (1.0 + _og2_buf_pct), decimals)
                    suggested_limit_price = min(p_limit_up_next, _buf_px)
                    passive_support_limit_price, passive_support_basis = compute_buy_passive_support_limit_price(
                        price=price,
                        suggested_limit_price=suggested_limit_price,
                        p_limit_down_next=p_limit_down_next,
                        decimals=decimals,
                        intraday_vwap=intraday_vwap,
                        chan_5m_zg=chan_5m_zg,
                        daily_df=universe.get(sym),
                        as_of_date=as_of_date,
                        buf_px=_buf_px,
                    )
                else:
                    suggested_limit_price = max(
                        p_limit_down_next,
                        round(price * (1.0 - _og2_buf_pct), decimals),
                    )
                    passive_support_limit_price = suggested_limit_price
                    passive_support_basis = "suggested_limit"

        # Post-calculation lot-rounding zero shares liquidation:
        # When current_shares > 0 and after lot rounding target_shares == 0
        # (whether raw tgt_w <= 1e-6 or because lot rounding rounded it down to 0),
        # the asset has been fully liquidated. Reconcile state to COOLDOWN.
        if sym != cash_proxy and current_shares > 0 and target_shares == 0:
            # (CD1, `docs/development_plan.md` §2.43) This restatement of the exit used to
            # overwrite the kernel's verdict with `reentry_cooldown_bars` / NORMAL. For a
            # blend `caller_book` stop that made live 3 bars LOOSER than the backtest's
            # `asset_stop_cooldown_bars` (Rule 11 parity). Keep the STOP cooldown / label
            # for exactly that reason; every other exit is unchanged.
            _caller_book_stop = is_caller_book_stop_meta(
                live_request_meta.get(sym) if isinstance(live_request_meta, dict) else None
            )
            state.state = PositionState.COOLDOWN
            state.cooldown_remaining = (
                max(lifecycle_cfg.stop_cooldown_bars, reentry_cooldown_bars)
                if _caller_book_stop
                else reentry_cooldown_bars
            )
            state.held_bars = 0
            state.current_weight = 0.0
            state.entry_price = 0.0
            state.peak_price = 0.0
            state.last_exit_type = (
                ExitType.HARD_STOP.value if _caller_book_stop else ExitType.NORMAL.value
            )
            state.entry_streak = 0
            state.exit_streak = 0
            updated_lifecycle_states[sym] = state.to_dict()
            held_age = 0
            is_tenure_locked = False
            action = "SELL"
            tgt_w = 0.0
            delta_w = -cur_w
            abs_delta = abs(delta_w)
            # (L2.24) A real liquidation is never labelled as blocked.
            blocking_reason = BlockingReason.NONE
            if not reason or reason == "最优权重微调":
                reason = "目标仓位不足单手或整手归零清仓"
        elif sym != cash_proxy and current_shares == 0 and target_shares == 0 and state.is_holding():
            # If a BUY was attempted from FLAT but lot rounding rounded down to 0 shares,
            # revert lifecycle state back to FLAT to avoid phantom gestation.
            state.state = PositionState.FLAT
            state.held_bars = 0
            state.current_weight = 0.0
            state.entry_price = 0.0
            state.peak_price = 0.0
            state.entry_streak = 0
            state.exit_streak = 0
            updated_lifecycle_states[sym] = state.to_dict()
            held_age = 0
            is_tenure_locked = False

        # Sector throttle and dimension signals
        sec = _get_symbol_sector(sym) if sym != cash_proxy else "cash"
        cur_sec_holdings = sector_counts.get(sec, 0)
        # (2026-12-10 owner ruling) 「子策略持有这个标的」必须按**真实腿归因**判定，不能按
        # 字典成员资格。`sub_strategy_weights_by_symbol` 由腿行填充，而腿会显式写 0.0
        # （`common/allocation_templates.py:819-828` / `:891-923`），记录器只跳过 NaN ——
        # 于是「在字典里、但整条向量全 0」被旧判据当成「子策略持有」。后果有两个：
        #   1. `macro_thrust_w = max(0.0, raw_tgt_w - sub_total_w)` 退化成整个模型权重，
        #      一个纯存量 incumbent 因此被记成「宏观宽度冲力预部署」（`:11085-11092` 记的
        #      600362.SH 误标类；11-03 的 `BIL` 行又复现过一次）；
        #   2. `blend_only_incumbent` 对任何把簿子显式清零的 blend 都不可达（实测
        #      2026-12-04 的 chan_four_state 行是 20/20 显式 0）。
        # 判据用 `abs()`：`-0.0` 向量（两个符号相反的零相加）不得算作持有。口径取腿帧原始
        # 值，不取已 `round(..., 4)` 的展示值的符号（`0.0` 与 `-0.0` 在展示层不可分）。
        _leg_vec = sub_strategy_weights_by_symbol.get(sym)
        _has_leg_attribution = bool(_leg_vec) and any(
            abs(float(_v)) > 1e-12 for _v in _leg_vec.values()
        )
        if _has_leg_attribution:
            dim_signals = dict(_leg_vec)
        else:
            dim_signals = {strategy_key: round(tgt_w, 4)}
            if _leg_vec:
                # 显式零腿成员：兜底 `{strategy_key: tgt_w}` 之上**保留原始 0.0 腿值** ——
                # 信息正在这里：「腿说 0，blend 仍持有它」。`setdefault` 保证同名腿不会
                # 覆盖兜底键的值。
                for _leg_name, _leg_val in _leg_vec.items():
                    dim_signals.setdefault(_leg_name, _leg_val)
        sub_total_w = sum(dim_signals.values()) if _has_leg_attribution else 0.0
        # (2026-10-22 incident, Fix 6) Residual thrust attribution must be measured
        # against the PRE-lifecycle target `raw_tgt_w`, not the post-lifecycle
        # `tgt_w`. When the lifecycle machine flattens an allocation (PENDING_ENTRY
        # still confirming, inertia filter, tenure lock) `tgt_w` becomes 0.0, so
        # `max(0.0, tgt_w - sub_total_w)` was always 0.0 for exactly the symbols
        # whose thrust allocation had been suppressed -- the audit block claimed
        # `macro_breadth_thrust` did not exist, hiding the reason the symbol was
        # silent. `raw_tgt_w` is AUDIT-ONLY: it never enters trade_val /
        # delta_shares / any order field (grep: the variable is read solely here
        # and in the `thrust_attribution` audit block below).
        # (2026-11-20 audit) 存量 incumbent 与新增预部署必须分开归因。判定依据是执行层
        # 参考账本权重 `cur_w`（`current_series[sym]`，由 `reference.reindex(...)` 的行
        # 权而来，即真实持仓/上次调仓），而不是子策略分解。旧实现把「blend 模型持有但
        # 无任何子策略持有」的存量也当成残差冲力，使 600362.SH 在每次冲力重激活时被
        # 反复误报为「宏观动量冲力预部署」买入 —— 实际只是存量维持。
        # 现金腿（Phase-4 归集/释放，`SWEEP_CASH`/`RELEASE_CASH`）既不是冲力部署也不是
        # blend-only 存量，两个桶都不进；旧实现曾把它记成 `macro_breadth_thrust`
        # （见 11-03 的 `BIL` 行 0.1192）。
        if _has_leg_attribution:
            # 子策略持有：残差仍是真·冲力（叠在子策略之上）
            macro_thrust_w = max(0.0, raw_tgt_w - sub_total_w)
        elif sym != cash_proxy and cur_w > 1e-4:
            # blend-only 存量：不是新增冲力买入。显式零腿成员也走这一支 —— 腿说 0 而
            # blend 仍持有它，恰是 `blend_only_incumbent` 要表达的事实。
            dim_signals["blend_only_incumbent"] = round(raw_tgt_w, 4)
            macro_thrust_w = 0.0
        else:
            # 空仓 → 真·冲力预部署（现金腿除外：它不承载任何冲力/存量桶）。
            # 显式零腿成员若 `cur_w == 0` 也落在这里，`sub_total_w` 为 0.0，残差即
            # `raw_tgt_w`，与旧实现取值一致。
            macro_thrust_w = 0.0 if sym == cash_proxy else max(0.0, raw_tgt_w - sub_total_w)
        if macro_thrust_w > 0.001 and thrust_active:
            dim_signals["macro_breadth_thrust"] = round(macro_thrust_w, 4)

        # (2026-10-22 incident, Fix 2) A stale close must be visible in the row's
        # own text, not only in the machine-readable `price_stale` column: the
        # printed/CSV ticket is what a human actually executes from.
        if price_stale:
            _stale_tag = (
                f" [陈旧价格 PRICE_STALE: 价格K线={price_bar_date or '无行情'} != as_of={as_of_date}]"
            )
            if "PRICE_STALE" not in reason:
                reason = f"{reason}{_stale_tag}"

        # Formulate human-readable summary reason
        summary_reason = reason
        if not summary_reason:
            if action == "BUY":
                summary_reason = f"目标仓位增至 {tgt_w:.1%} (变动 {delta_w:+.1%})，突破惯性阈值并满足入场准则，执行买入"
            elif action == "SELL":
                summary_reason = f"目标仓位减至 {tgt_w:.1%} (变动 {delta_w:+.1%})，满足最小持仓锁定，执行卖出"
            elif action == "HOLD_FILTERED":
                summary_reason = f"调仓未超惰性阈值 (< {min_trade_thresh:.0%})"
            else:
                summary_reason = "最优目标权重维持"

        # 该标签只代表本次新增部署的冲力权重（存量 incumbent 已归入 blend_only_incumbent，
        # 不会写入 macro_breadth_thrust，因此此处不再为存量行加标签）。
        if action == "BUY" and dim_signals.get("macro_breadth_thrust", 0.0) >= min_trade_thresh:
            if "[宏观动量冲力预部署]" not in summary_reason:
                summary_reason = f"{summary_reason} [宏观动量冲力预部署]"

        # Structured multi-dimensional detail reason
        detail_reason = {
            "summary_reason": summary_reason,
            # (L2.24) Same verdict as the ticket column, repeated inside the audit
            # block so a reader that only keeps `detail_reason` is not forced back
            # to guessing from `target_weight`.
            "blocking_reason": coerce_blocking_reason(blocking_reason).value,
            # (L2.25) Explicit audit verdict for "did this row liquidate the
            # position?". Derived by the single shared predicate
            # (`common.position_lifecycle.is_liquidation_event`, i.e. `action ==
            # "SELL"`), NOT by comparing `target_weight` with 0.0: at least three
            # gates write a 0.0 target while trading absolutely nothing
            # (min-entry filter / PENDING_ENTRY confirmation / market-closed
            # freeze), and `CANCEL_PENDING` is a never-held record. Audit,
            # attribution and UI consumers read this key (or the pair
            # `action` + `blocking_reason`) instead of re-deriving it.
            "is_liquidation": bool(is_liquidation_event(action, blocking_reason)),
            # (2026-11-16) ADDITIVE companion, deliberately NOT folded into
            # `is_liquidation`: that key is pinned to `action == "SELL"` (via
            # `common.position_lifecycle.is_liquidation_event`) and its meaning must not
            # move. This one answers the narrower question an operator asks of a SELL row
            # -- "did it exit the name or just trim it?" -- so attribution can separate a
            # 2.3pp trim from a full liquidation without re-deriving `target_weight`.
            # 2026-11-16 rows: 600660.SH (-2.3%) and 601919.SH (-2.2%) are partial trims;
            # 600362.SH (target 0) is a full exit.
            "is_partial_trim": is_partial_trim(action, tgt_w),
            "dimension_signals": dim_signals,
            # (DA2) AUDIT ONLY: the date the attribution above was read at, and per leg the
            # leg-row date that supplied it. Values are unchanged (LV8 semantics); these two
            # keys exist so an auditor can never again mistake "cancelled today" for
            # "attributed on a stale instruction date". Nothing downstream reads them back
            # for sizing -- `dim_signals` / `sub_total_w` stay the only inputs to that.
            # (DA2/MINOR-2) 只在真有腿归因的行上挂日期: 现金腿与无腿归因标的的
            # `dim_signals` 是兜底 `{strategy_key: tgt_w}`, 若也带日期会让人误以为它有腿
            # 归因。无腿归因时**保留键、置空值** (`None` / `{}`) —— 保 schema 稳定,
            # 下游不必区分「键缺失」与「无归因」; `dim_signals` 本身不动。
            "dimension_signals_as_of": (
                _dim_signals_as_of if sym in sub_strategy_weights_by_symbol else None
            ),
            "dimension_signals_row_dates": (
                dict(_dim_signals_row_dates) if sym in sub_strategy_weights_by_symbol else {}
            ),
            "lifecycle_state": state.to_dict() if sym != cash_proxy else {},
            "lifecycle_decision": decision_detail,
            "inertia_check": {
                "delta_weight": round(delta_w, 4),
                "threshold": float(min_trade_thresh),
                "triggered": bool(abs_delta >= min_trade_thresh),
            },
            "holding_lock": {
                "bars_held": int(held_age),
                "min_holding_bars": int(min_holding_bars),
                "locked": bool(is_tenure_locked),
                # (D9b, 2026-11-30) `locked=true` next to a SELL is NOT a contradiction:
                # `is_portfolio_deleverage` deliberately exempts the tenure lock for trims
                # (`should_block_tenure` above). Before this key the row said "locked" and
                # then trimmed anyway, with nothing on the ticket saying which gate let it
                # through. AUDIT ONLY -- the lock's effect on the order is untouched.
                **(
                    {"overridden": True, "override_reason": "portfolio_deleverage"}
                    if is_portfolio_deleverage and is_tenure_locked and asset_market == "china"
                    else {}
                ),
            },
            "cooldown_status": {
                "bars_since_exit": int(bars_since_exit),
                "cooldown_remaining": int(state.cooldown_remaining if sym != cash_proxy else 0),
                "min_cooldown_bars": int(reentry_cooldown_bars),
                "in_cooldown": bool(sym != cash_proxy and state.state == PositionState.COOLDOWN),
            },
            # (2026-11-16) TRUTHFUL throttle verdict. This key used to be the hardcoded
            # literal `False`, i.e. every row claimed "sector throttle checked, cleared"
            # -- a verdict nobody computed. The live runner has NO throttle of its own:
            # `max_assets_per_sector` is only READ here (resolved once from `params` above),
            # while the real admission rule lives in the blend weight layer
            # (`pipeline/research/blend/blend_base.py`, thrust candidate selection over
            # `sector_counts[sec] < allowed_sec_cap`, with `adaptive_sector_throttle` able
            # to raise the cap). So the block now reports an INFERENCE from the delivered
            # book plus an explicit `throttle_state`, and says `cannot_prove` rather than
            # inventing a verdict when the inputs cannot support one. Today's inputs
            # (1 holding per sector against max 3) render False + `not_binding`.
            "sector_throttle": classify_sector_throttle(
                sector=sec,
                current_sector_holdings=cur_sec_holdings,
                max_allowed=max_assets_per_sector,
                already_held=bool(sym != cash_proxy and cur_w > 1e-4),
                # PROVENANCE ONLY (2026-11-16): the sector VALUE still comes from
                # `_get_symbol_sector` above; the symbol is handed over solely so the block
                # can declare whether that value came from `CHINA_EQUITY_SECTORS` or from
                # the code-prefix fallback (600900.SH / 000999.SZ, i.e. names missing from
                # the table). The cash proxy is deliberately `None`: it is not an equity
                # sector and must never appear in the aggregate fallback warning.
                symbol=sym if sym != cash_proxy else None,
            ),
            "macro_gate": {
                "passed": bool(macro_passed),
                "breadth": round(breadth_val, 4),
                "thrust": round(thrust_val, 4),
            },
            "lot_rounding": {
                "target_shares_raw": round(float(raw_shares), 2),
                "shares": int(abs(delta_shares)),
                "lot_size": int(sym_lot),
                # (D2-a, 2026-11-30) ADDITIVE audit-only disclosure, computed from the SAME
                # `price` / `args.portfolio_value` the share count above used. `target_weight`
                # is the INTENDED TRADE weight (`|raw_shares| * price / NAV`), i.e. the same
                # coordinates as `shares` -- for the archived 300394.SZ round that is 13.81%
                # against an 8.14% lot quantum, the exact gap the note now states. Never read
                # back by any sizing pass; `shares` / `trade_value` / `target_weight*` do not
                # see this block.
                **lot_rounding_disclosure(
                    lot_size=sym_lot,
                    price=price,
                    portfolio_value=args.portfolio_value,
                    target_weight=(
                        abs(float(raw_shares)) * price / float(args.portfolio_value)
                        if price > 0 and float(args.portfolio_value or 0.0) > 0
                        else 0.0
                    ),
                ),
            },
        }
        # (D9c, 2026-11-30) ADDITIVE audit block, present ONLY when the locked-position cap
        # actually bound this row (default OFF -> key never emitted). Signs: the two
        # `*_delta_weight` values are SIGNED like `delta_weight` (negative = a cut) and
        # `deferred_weight` is the POSITIVE amount left un-sold beyond the cap.
        if _deleverage_locked_cap_block is not None:
            detail_reason["deleverage_locked_cap"] = dict(_deleverage_locked_cap_block)
        # (D9b, 2026-11-30) The inertia gate's exemption, stated on the row: a trim whose
        # `|Δw|` is under `min_trade_thresh` would normally be HOLD_FILTERED ("调仓未超惰性
        # 阈值"), but a portfolio-level deleverage run deliberately lets it through (gate 7 is
        # skipped when `is_portfolio_deleverage`; see `common/position_policy.py`). Without
        # this key the ticket shows `inertia_check.triggered=false` next to a live SELL.
        # AUDIT ONLY: the threshold comparison itself is NOT changed -- this labels an order
        # the gate ladder already emitted.
        if is_portfolio_deleverage and delta_w < 0.0 and abs_delta < min_trade_thresh:
            detail_reason["inertia_overridden"] = True
        # (2026-11-18) THE `T+1` BOARD NOW TRAVELS WITH THE ROW. Both board vetoes above
        # answer a question about session `T` (`*_session_t`, anchored on the `T-1` close),
        # but this ticket FILLS AT THE `T+1` OPEN, so the price an operator needs in order
        # to judge whether a frozen sell will actually clear tomorrow is the `*_next` board
        # -- anchored on the `T` close (`price`). Publishing BOTH pairs side by side, under
        # the code's own variable names, is the point: `limit_down_next` cannot be mistaken
        # for a relabelled `T` price, because `limit_down_session_t` sits right next to it.
        # `limit_pct` is included because it is the only way to tell a real board from the
        # new-listing sentinel (`limit_pct == 1.0` => `up = price*2`, `down = 0.01`, i.e.
        # "exempt", not a 100% band).
        # ADDITIVE ONLY: no gate in this file reads this block back (grep `limit_board`:
        # this assignment is its only occurrence), exactly like `advisory` /
        # `stale_input_lot`. The cash proxy is skipped -- it is a US-listed T-bill fund
        # here, so an A-share +/-10% board is meaningless for it.
        if sym != cash_proxy and price > 0:
            detail_reason["limit_board"] = {
                "limit_up_session_t": float(p_limit_up_session_t),
                "limit_down_session_t": float(p_limit_down_session_t),
                "limit_up_next": float(p_limit_up_next),
                "limit_down_next": float(p_limit_down_next),
                "limit_pct": round(float(limit_pct), 4),
            }
        if _og2_enabled and _og2_buf_pct is not None and _og2_buf_src is not None:
            detail_reason["limit_buffer_pct"] = round(float(_og2_buf_pct), 6)
            detail_reason["limit_buffer_source"] = _og2_buf_src
        _nv9_price_basis = (
            "provisional_intraday"
            if getattr(clock_ctx, "window_gate", None)
            in ("intraday_allowed", "downgraded_outside_window")
            else "official_close"
        )
        detail_reason["price_basis"] = _nv9_price_basis
        if passive_support_basis:
            detail_reason["passive_support_basis"] = passive_support_basis
        # (`AT7` P1/P2/P3) Advisory-only audit key: same shape on every symbol, never
        # read back by any gate or sizing function (P2 carries the shadow `r1` /
        # `shadow_buy_scale` line; P3 flips `r1_effective` and adds
        # `effective_buy_scale` when --enforce-r1-derisk actually applied).
        # Strictly JSON-native (no numpy/pandas scalars) because the ticket writer
        # uses `json.dump(..., ensure_ascii=False)` without `default=str` /
        # `allow_nan=False`.
        # (Phase B, 2026-11-30) The ANCHOR VERDICT, present ONLY when the operator
        # cost basis actually re-anchored this symbol. `loss_pct` is the ONE quantity
        # the hard-stop gate consumes, so it is published verbatim next to the
        # threshold: a reader can see the anchor flip (e.g. +5.10% -> -2.64%) without
        # re-deriving it from `lifecycle_state.entry_price`, and `would_hard_stop`
        # states whether the DEPLOYED threshold actually fired. AUDIT ONLY: no gate
        # or sizing pass reads this block.
        if _cost_basis_reanchored and sym != cash_proxy:
            _cb_entry = float(operator_cost_basis[sym])
            _cb_loss = (
                (float(price) / _cb_entry - 1.0)
                if (_cb_entry > 0 and float(price) > 0)
                else 0.0
            )
            _cb_hard = float(getattr(lifecycle_cfg, "hard_stop_loss_pct", 0.08))
            detail_reason["cost_basis_anchor"] = {
                "source": operator_cost_basis_source or ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
                "entry_price": round(_cb_entry, 6),
                "current_price": round(float(price), 6),
                "loss_pct": round(float(_cb_loss), 6),
                "hard_stop_loss_pct": _cb_hard,
                "would_hard_stop": bool(_cb_loss <= -_cb_hard),
                "peak_below_cost": bool(_cost_basis_peak_below_cost),
            }
        detail_reason["advisory"] = advisory_block
        if echo_audit is not None:
            detail_reason["inertia_echo_audit"] = echo_audit
        if fast_path_badge:
            detail_reason["fast_path_badge"] = fast_path_badge
            detail_reason["fast_path_triggered"] = decision.fast_path_triggered
        # (`R6`, rule r6.3) The overnight-de-risk verdict travels WITH the row, so a reader that
        # only keeps `detail_reason` can still tell TRIGGERED / NOT_TRIGGERED / INSUFFICIENT_DATA
        # apart (the last one carries `ratio_applied == 1.0` too -- `status` + `reason` are the
        # discriminators, exactly as the freeze document §9 requires).
        _overnight_market = overnight_derisk_row_market.get(sym)
        if _overnight_market is not None:
            detail_reason["overnight_derisk"] = overnight_derisk_by_market[_overnight_market]
        # (D6, 2026-10-29 incident) The structured half of the residual-lot annotation: a
        # reader that only keeps `detail_reason` (audit tooling, the UI's row inspector)
        # must still be able to tell "warned but not enforced" from "sold it".
        if stale_input_lot and stale_input_lot.get("detected"):
            detail_reason["stale_input_lot"] = {
                "detected": True,
                "enforced": bool(stale_input_lot.get("enforced")),
                "shares": stale_input_lot.get("shares"),
                "model_target_weight": round(float(stale_input_lot.get("model_target") or 0.0), 6),
                "lifecycle_state": state.state.value if sym != cash_proxy else None,
                "badge": STALE_LOT_LIQUIDATION_BADGE,
            }

        sym_name = symbol_names.get(sym, sym)
        if is_placeholder_stock_name(sym_name, sym):
            sym_name = _FALLBACK_STOCK_NAMES.get(sym, sym)
        rows.append({
            "symbol": sym,
            "name": sym_name,
            "action": action,
            "price": price,
            "current_weight": cur_w,
            "target_weight": tgt_w,
            # (D4, 2026-11-09 evidence) Two additive columns, deliberately placed HERE and
            # NOT appended at the end: `blocking_reason` must stay the TRAILING column of
            # the CSV (pinned by the L2.24 regression test), so the new audit fields are
            # inserted next to the weight they describe.
            #   * `target_weight_model` -- this row's target coordinate as the ticket froze it:
            #     it has ALREADY passed the Stage-1 intraday gate, the Stage-1 vol ceiling
            #     (`equity_scale_factor`) and `step_position_lifecycle` / the minimum-entry
            #     filter, and has NOT yet been lot-rounded / delivered-capped. (2026-11-12
            #     defect B: the pre-fix comment called it "the model's ORIGINAL target ...
            #     frozen before ... the delivered cap", which was wrong on both ends -- it is
            #     computed AFTER the cap, so dividing by `equity_scale_factor` is what
            #     recovers the cap-front model value, and AFTER the lifecycle pass.)
            #   * `target_weight_effective` -- what the ticket actually DELIVERS
            #     (`target_shares * price / NAV`), stamped by
            #     `reconcile_delivered_weight_budget` below.
            # `target_weight` itself keeps its pre-D4 meaning.
            "target_weight_model": float(tgt_w),
            "target_weight_effective": None,
            "delta_weight": delta_w,
            "current_shares": current_shares,
            "target_shares": target_shares,
            "delta_shares": delta_shares,
            "shares": int(abs(delta_shares)),
            "trade_value": actual_trade_val,
            "trade_value_rmb": actual_trade_val,
            "holding_bars": held_age,
            "reason": reason,
            "summary_reason": summary_reason,
            "detail_reason": detail_reason,
            "strategy_version": strat_ver,
            "base_version": base_ver,
            "execution_warning": execution_warning,
            # (2026-10-22 incident, Fix 2) Explicit per-row freshness mark so a
            # stale close can never hide inside a well-formed ticket row. True
            # either because the bar is not the as_of_date session (only possible
            # with --allow-stale-prices, otherwise StalePriceError aborted the
            # run) or because the symbol had no frame at all and was priced at a
            # placeholder 1.0.
            "price_stale": bool(price_stale),
            "price_bar_date": price_bar_date,
            "intraday_vwap": intraday_vwap,
            "vwap_premium_pct": vwap_prem_pct,
            "chan_5m_state": chan_5m_state,
            "suggested_limit_price": suggested_limit_price,
            "passive_support_limit_price": passive_support_limit_price,
            "passive_support_basis": passive_support_basis,
            "price_basis": _nv9_price_basis,
            # (L2.24) Appended LAST on purpose: the CSV gains one TRAILING column
            # and the JSON gains one key, so no existing column changes position
            # or meaning and no schema version bump is needed (a reader that does
            # not know this column ignores it; a pre-L2.24 archive simply lacks it
            # and reads back as `NONE` via `coerce_blocking_reason`). This is the
            # structured "why was nothing traded" verdict that replaces guessing
            # intent from `target_weight == 0.0`.
            "blocking_reason": coerce_blocking_reason(blocking_reason).value,
        })

    # (PLAN C, 2026-11-12) VOL CEILING -> FORCED DE-RISK OF ALREADY-EXITING POSITIONS.
    # Runs HERE: after `step_position_lifecycle` / the minimum-entry filter have produced the
    # post-lifecycle book (the exact book `post_lifecycle_equity_sum` measures), and BEFORE
    # the 100%-budget normalization / purchasing-power / delivered-MV-cap passes, so a forced
    # SELL participates in every later check exactly like a strategy-issued one.
    #
    # ORDERING IS THE WHOLE POINT (measured 2026-11-09): `binding=true` on the vector did NOT
    # mean the book was reduced -- `000157.SZ` held 16.66% while parked in `EXIT_CONFIRMING`,
    # so capped 0.3995 / post-lifecycle 0.5661 / delivered 0.5166 shipped 11.72pp OVER the
    # ceiling with only `ceiling_exceeded_by` to show for it.
    if vol_overlay is not None:
        vol_force_report = apply_vol_ceiling_force_exits(
            rows,
            capped_equity_sum=vol_overlay.get("capped_equity_sum"),
            binding=bool(vol_overlay.get("binding")),
            portfolio_value=args.portfolio_value,
            cash_proxy=cash_proxy,
            enabled=resolve_vol_ceiling_force_exits_enabled(strategy_key, params),
            default_market=getattr(args, "market", None),
        )
        _deferred_sum = round(
            sum(
                float(
                    (((r.get("detail_reason") or {}).get("deleverage_locked_cap") or {}).get("deferred_weight") or 0.0)
                )
                for r in rows
                if isinstance(r, dict) and (cash_proxy is None or str(r.get("symbol")) != str(cash_proxy))
            ),
            6,
        )
        if _deferred_sum > 0.0:
            vol_force_report["deleverage_locked_deferred_equity_sum"] = _deferred_sum
            vol_overlay["deleverage_locked_deferred_equity_sum"] = _deferred_sum
        if vol_force_report.get("skipped_reason") != "disabled":
            vol_overlay["forced_exits"] = vol_force_report["forced_exits"]
            vol_overlay["forced_exit_equity_sum"] = vol_force_report[
                "forced_exit_equity_sum"
            ]
            vol_overlay["force_exit_skipped"] = vol_force_report["force_exit_skipped"]
            vol_overlay["post_lifecycle_equity_sum_before_force"] = vol_force_report[
                "post_lifecycle_equity_sum_before_force"
            ]
            vol_overlay["vol_ceiling_force_exit_applied"] = bool(
                vol_force_report["applied"]
            )
            if vol_force_report.get("applied"):
                print(
                    format_vol_ceiling_force_exit_line(
                        vol_force_report, vol_overlay.get("capped_equity_sum")
                    )
                )
                _skip_line = format_vol_ceiling_force_exit_skip_line(vol_force_report)
                if _skip_line:
                    print(_skip_line)

    # (D4, evidence 2026-11-09/204956) FIRST: the buy side of the model's book must fit
    # inside one NAV before anything downstream is sized from it.  The archive's ticket
    # summed to `Σ target_weight = 1.028337` -- a book claiming 102.8% of the account.
    # Proportional normalization happens HERE (before the purchasing-power rescale and the
    # delivered-cap pass), so every later stage works on a book that already fits and the
    # ticket records `weights_normalized` + the factor it used instead of shipping 102.8%.
    # SELL/HOLD/CANCEL_PENDING targets are deliberately NOT rescaled -- see the function's
    # docstring: that would rewrite an order (or a freeze's carried weight) the model never
    # asked to change.
    weight_budget = normalize_model_target_weights(
        rows,
        portfolio_value=args.portfolio_value,
        cash_proxy=cash_proxy,
        lot_size_fn=lambda s: resolve_lot_size(s, args.lot_size),
    )
    if weight_budget["weights_normalized"]:
        print(
            f"[WARN/WEIGHT BUDGET] 模型目标权重合计 (买入侧+现金) {weight_budget['target_weight_sum_model']:.6f} > 1，"
            f"已按系数 {weight_budget['weight_normalization_factor']:.6f} 等比归一"
            + (
                "（部分买入行归一后已跌破当前持仓，按 0 股登记而不是反向卖出）"
                if weight_budget["weight_normalization_partial"]
                else ""
            )
        )

    # Purchasing power constraint: total buys cannot exceed available cash + sales proceeds
    initial_cash_val = current_series.get(cash_proxy, 0.0) * args.portfolio_value
    # Double freeze R14: exclude unexecutable LIMIT_DOWN_ILLIQUID_RISK sell orders from purchasing power
    total_sales_proceeds = abs(sum(
        r["trade_value"] for r in rows
        if r["action"] == "SELL" and r["symbol"] != cash_proxy and r.get("execution_warning") != "LIMIT_DOWN_ILLIQUID_RISK"
    ))
    available_purchasing_power = max(0.0, initial_cash_val + total_sales_proceeds)

    total_desired_buys = sum(r["trade_value"] for r in rows if r["action"] == "BUY" and r["symbol"] != cash_proxy)
    if total_desired_buys > available_purchasing_power and total_desired_buys > 0:
        buy_scale = available_purchasing_power / total_desired_buys
        print(f"\n[RISK ALERT / 购买力约束] 计划买入总额 (¥{total_desired_buys:,.2f}) 超过可用资金 (¥{available_purchasing_power:,.2f})。")
        print(f"                       自动按购买力系数 {buy_scale:.2%} 调整买入股数，防止可用资金击穿。")
        for r in rows:
            if r["action"] == "BUY" and r["symbol"] != cash_proxy and r["price"] > 0:
                sym_lot = resolve_lot_size(r["symbol"], args.lot_size)
                scaled_val = r["trade_value"] * buy_scale
                scaled_shares = int(np.floor(scaled_val / r["price"] / sym_lot) * sym_lot)
                r["delta_shares"] = max(0, scaled_shares)
                r["shares"] = int(r["delta_shares"])
                r["target_shares"] = r["current_shares"] + r["delta_shares"]
                r["trade_value"] = r["delta_shares"] * r["price"]
                r["trade_value_rmb"] = r["trade_value"]
                r["target_weight"] = (r["target_shares"] * r["price"]) / args.portfolio_value
                r["delta_weight"] = r["target_weight"] - r["current_weight"]
                if "detail_reason" in r and isinstance(r["detail_reason"], dict):
                    if "lot_rounding" in r["detail_reason"]:
                        r["detail_reason"]["lot_rounding"]["shares"] = int(r["delta_shares"])
                        r["detail_reason"]["lot_rounding"]["target_shares_raw"] = round(scaled_val / r["price"], 2)
                    if "inertia_check" in r["detail_reason"]:
                        r["detail_reason"]["inertia_check"]["delta_weight"] = round(r["delta_weight"], 4)

    # (D4) SECOND: stamp the DELIVERED weight of every row and make the book fit one NAV.
    # Whole-lot rounding rounds UP as often as down (299.04 raw shares -> 200 delivered,
    # i.e. 20.00% stated vs 17.17% delivered), and it can also push the total over 100%.
    # Shaving is only ever applied to rows that would BUY MORE (never to a HOLD whose drift
    # is already held, and never by inventing a SELL) and always starts with the SMALLEST
    # delivered position, which is where lot-rounding amplification comes from.
    _lot_fn = lambda s: resolve_lot_size(s, args.lot_size)
    if lot_round_nearest and vol_overlay is not None and bool(vol_overlay.get("binding")):
        _nearest_cap_guard = guard_nearest_buy_lots_against_vol_ceiling(
            rows,
            capped_equity_sum=vol_overlay.get("capped_equity_sum"),
            binding=True,
            portfolio_value=args.portfolio_value,
            cash_proxy=cash_proxy,
            lot_size_fn=_lot_fn,
        )
        for _rev_sym in _nearest_cap_guard.get("reverted_to_flat") or []:
            _rev_st = updated_lifecycle_states.get(_rev_sym)
            if isinstance(_rev_st, dict):
                _rev_st["state"] = PositionState.FLAT.value
                _rev_st["held_bars"] = 0
                _rev_st["current_weight"] = 0.0
                _rev_st["entry_price"] = 0.0
                _rev_st["peak_price"] = 0.0
                _rev_st["entry_streak"] = 0
                _rev_st["exit_streak"] = 0
    weight_budget = merge_weight_budget_summaries(
        weight_budget,
        reconcile_delivered_weight_budget(
            rows,
            portfolio_value=args.portfolio_value,
            cash_proxy=cash_proxy,
            lot_size_fn=_lot_fn,
        ),
    )
    if weight_budget["rounding_rebalanced"]:
        print(
            f"[WARN/WEIGHT BUDGET] 整手取整后合计权重超 100%，已从最小权重标的削减整手数: "
            f"{', '.join(str(s) for s in weight_budget['shaved_rows'])}"
        )

    # (D7, 2026-10-29 incident) DELIVERED market-value cap, evaluated AFTER lot rounding
    # (including the purchasing-power rescale above, which re-rounds every BUY).  The
    # model's 20% clamp in `blend_base.py` works on the RAW weight, so the quantity that
    # actually reaches the ticket could still deliver 20.28% / 20.01% of NAV.  Warn-only
    # by default: every breach is annotated (MV_CAP) and printed, but an order is only
    # changed under `--enforce-mv-cap` (and never when
    # `LIVETRADING_DISABLE_MV_CAP=1`).  `--max-single-position` is the cap value.
    mv_cap = float(getattr(args, "max_single_position", DEFAULT_MAX_SINGLE_POSITION) or DEFAULT_MAX_SINGLE_POSITION)
    mv_cap_enforced = mv_cap_enforcement_enabled(getattr(args, "enforce_mv_cap", False))
    for r in rows:
        if r["symbol"] == cash_proxy:
            continue
        apply_market_value_cap(
            r,
            portfolio_value=args.portfolio_value,
            max_weight=mv_cap,
            lot_size=resolve_lot_size(r["symbol"], args.lot_size),
            enforce=mv_cap_enforced,
        )
        _mv_block = (r.get("detail_reason") or {}).get("mv_cap") or {}
        if _mv_block.get("breached"):
            if _mv_block.get("clamped"):
                _tail = f"，已按整手回收至 {_mv_block.get('post_clamp_market_value_weight'):.2%}"
            else:
                _tail = "，未启用 --enforce-mv-cap 故不改单"
            print(
                f"[WARN/市值上限] {r['symbol']}: 交付市值权重 "
                f"{_mv_block.get('market_value_weight'):.2%} > 上限 {mv_cap:.2%}{_tail}"
            )
            # (D4) The same verdict in a grep-able, ASCII-tagged line: a breach that only
            # lives inside `detail_reason` was how 2026-11-09's 601919.SH (21.19% vs 20%)
            # stayed invisible to everyone reading the ticket header.
            print(
                f"[WARN/MV CAP] {r['symbol']}: delivered market-value weight "
                f"{_mv_block.get('market_value_weight'):.2%} > cap {mv_cap:.2%} "
                f"(enforced={bool(_mv_block.get('enforced'))}){_tail}"
            )

    # (D4) The cap may have clamped a BUY down (or the purchasing-power rescale re-rounded
    # it), so refresh the delivered stamp on the final quantities.  Idempotent: a book that
    # already fits is only re-stamped, never shaved twice.
    weight_budget = merge_weight_budget_summaries(
        weight_budget,
        reconcile_delivered_weight_budget(
            rows,
            portfolio_value=args.portfolio_value,
            cash_proxy=cash_proxy,
            lot_size_fn=_lot_fn,
        ),
    )
    mv_cap_breaches = collect_mv_cap_breaches(rows)
    # (2026-11-16) WHOLE-LOT DRAG, measured LAST on purpose. `raw_shares` /
    # `detail_reason.lot_rounding` are written in the row loop, but three later passes
    # rewrite the quantity: the purchasing-power rescale (re-rounds every BUY and resets
    # `target_shares_raw`), `apply_market_value_cap` (clamps `shares`), and
    # `reconcile_delivered_weight_budget` (shaves lots, then re-stamps). Measuring the gap
    # anywhere earlier would report drag the ticket no longer has. REPORTING ONLY: the
    # per-row keys and the ticket block below are pure annotations -- no order, share
    # count, price, target weight or `trade_value` is read back from them.
    lot_rounding_drag_block = annotate_lot_rounding_drag(
        rows,
        cash_proxy=cash_proxy,
        portfolio_value=args.portfolio_value,
    )
    if lot_rounding_drag_block.get("drag_rmb"):
        _drag_pct = lot_rounding_drag_block.get("drag_pct_nav")
        _drag_pct_txt = "NA" if _drag_pct is None else f"{float(_drag_pct):+.2f}%"
        print(
            f"[INFO/LOT ROUNDING DRAG] 整手取整拖累: ¥{lot_rounding_drag_block['drag_rmb']:,.0f}"
            f"（{_drag_pct_txt} NAV）| 买腿 {lot_rounding_drag_block['buy_drag_rmb']:+,.0f} / "
            f"卖腿 {lot_rounding_drag_block['sell_drag_rmb']:+,.0f}"
            "（负值 = 比原始目标少投入权益）"
        )

    if not weight_budget["budget_ok"]:
        print(
            f"[WARN/WEIGHT BUDGET] 票据目标权重合计 {weight_budget['target_weight_sum']:.6f} 仍超出 1.0，"
            f"无买入整手可削减（持仓漂移或无现金代理行），请人工核对。"
        )

    order_df = pd.DataFrame(rows)

    # Reconcile cash proxy: actual post-trade cash = initial cash - net equity purchases
    cash_mask = order_df["symbol"] == cash_proxy
    if cash_mask.any():
        # Double freeze R14: exclude LIMIT_DOWN_ILLIQUID_RISK sell orders from equity_trades_val so idle cash sweep does not overdraft
        valid_equity_mask = (~cash_mask) & (order_df.get("execution_warning") != "LIMIT_DOWN_ILLIQUID_RISK")
        equity_trades_val = order_df.loc[valid_equity_mask, "trade_value"].sum()
        actual_post_trade_cash = initial_cash_val - equity_trades_val
        actual_cash_weight = max(0.0, actual_post_trade_cash / args.portfolio_value)
        residual_delta_weight = actual_cash_weight - current_series.get(cash_proxy, 0.0)
        order_df.loc[cash_mask, "target_weight"] = actual_cash_weight
        order_df.loc[cash_mask, "delta_weight"] = residual_delta_weight
        order_df.loc[cash_mask, "trade_value"] = -equity_trades_val
        order_df.loc[cash_mask, "trade_value_rmb"] = -equity_trades_val
        # (D4, 2026-11-30) Carry the reconciled number INTO the nested audit block. The block
        # was stamped in the row loop from the MODEL delta, so on the archived round BIL said
        # `inertia_check.delta_weight = 0.0049` while the ticket actually moved 11.85pp of
        # cash (`0.1185` after this fix). Audit only: see `stamp_cash_residual_inertia`.
        for _cash_detail in order_df.loc[cash_mask, "detail_reason"]:
            stamp_cash_residual_inertia(_cash_detail, residual_delta_weight)

    # (2026-11-16 incident) DIRECTION OF THE EQUITY BOOK, stated BEFORE any order line.
    # That run printed `RISK ALERT / VOL OVERLAY ... 上限生效 模型权益 75.02% -> 39.57%`
    # and then bought a net 14,193 RMB, lifting equity from 25.1% to 32.3%. Both facts are
    # consistent (the ceiling binds the TARGET vector; the live book sat BELOW it, so the
    # delta had to be bought) but read together they look like a contradiction, and
    # "上限生效" alone reads as "the book was de-risked". Nothing else on the ticket states
    # which way the equity actually moved, so this block does, from the DELIVERED rows
    # only -- computed here, after every weight/quantity pass has run and after the cash
    # proxy is reconciled, and attached to the ticket top level further down.
    # AUDIT ONLY: no order, share count, price, target weight or `trade_value` reads it.
    equity_direction_block = compute_equity_direction(
        order_df.to_dict(orient="records"),
        cash_proxy=cash_proxy,
        vol_overlay=vol_overlay,
    )
    print(f"\n{format_equity_direction_line(equity_direction_block)}")
    if equity_direction_block.get("interpretation_note"):
        print(f"[INFO/EQUITY DIRECTION] {equity_direction_block['interpretation_note']}")

    # Sort: SELLS FIRST -> BUYS SECOND -> HOLDS; drop NO_POSITION rows (0% on both sides)
    # (2026-10-22 incident, Fix 4) CANCEL_PENDING rows are RECORDS, not orders,
    # and must survive this filter: a symbol whose entry confirmation was
    # cancelled is exactly the case an operator needs to see. Dropping it (as the
    # NO_POSITION reclassification used to) is how 601857.SH vanished from the
    # ticket entirely.
    order_df = order_df[order_df["action"] != "NO_POSITION"]

    def sort_priority(act):
        if act == "SELL":
            return 1
        if act == "BUY":
            return 2
        if act.startswith("SWEEP") or act.startswith("RELEASE"):
            return 3
        return 4

    order_df["priority"] = order_df["action"].map(sort_priority)
    order_df = order_df.sort_values(by=["priority", "delta_weight"]).drop(columns=["priority"])

    # (2026-11-16) ONE aggregate line, printed only when the ticket actually contains a row
    # whose sector came from `_get_symbol_sector`'s code-prefix fallback (600900.SH /
    # 000999.SZ on 11-16): for those names the `max_assets_per_sector` cap is INERT, and
    # before this line the ticket said nothing about it -- 600900 was silently bought into a
    # "sector" that is really `sec_60`. Deliberately not a banner block, and it never touches
    # an order field: rows are scanned AFTER the NO_POSITION filter so a record that issues no
    # order cannot trigger it.
    _sector_fallback_line = format_sector_map_fallback_warning(
        order_df.to_dict(orient="records")
    )
    if _sector_fallback_line:
        print(_sector_fallback_line)

    print(f"\n调仓基准日期 (Rebalance Date): {latest_rebal_date}")
    print(f"持仓对照基准 (Reference Basis): {reference_source}")
    print("-" * 110)

    # Display SELLS FIRST
    sells = order_df[order_df["action"] == "SELL"]
    buys = order_df[order_df["action"] == "BUY"]
    holds = order_df[order_df["action"].str.startswith("HOLD")]
    cash_rows = order_df[order_df["action"].str.contains("CASH")]

    print("\n[PHASE 1: EXECUTE SELLS FIRST (第一阶段: 卖出平仓/减仓释放资金)]")
    # (D6, evidence 2026-11-09/204956) Every rendered ORDER line is tee'd into this buffer
    # and the BUY/SELL count is asserted against the ticket AFTER it is written:
    # `verify_ticket_stdout_order_parity`.  That check exists because PHASE 2 used to print
    # one `🟢 BUY` line per row TWICE (a second `print()` existed only to attach the
    # sub-lot warning), and an operator copying the stdout would have doubled the order.
    ticket_stdout_lines: List[str] = []
    if sells.empty:
        print("  今日无需执行任何卖出指令 (No sell orders required today).")
    else:
        for _, r in sells.iterrows():
            sym_col = pad_east_asian(f"{r['symbol']} ({r['name']})", 24)
            warn_tag = " ⚠️ [LIMIT_DOWN_ILLIQUID_RISK / 资金已冻结]" if r.get("execution_warning") == "LIMIT_DOWN_ILLIQUID_RISK" else ""
            limit_p = r.get("suggested_limit_price", r["price"])
            _dr = r.get("detail_reason") if isinstance(r.get("detail_reason"), dict) else {}
            _buf_pct = _dr.get("limit_buffer_pct")
            _buf_src = _dr.get("limit_buffer_source")
            if _buf_pct is not None:
                _buf_note = f" (-{float(_buf_pct) * 100:.2f}% {'σ20' if _buf_src == 'sigma_20' else 'flat'})"
            else:
                _is_stop = any(tok in str(r.get("reason", "")) for tok in ("止损", "HALT", "EMERGENCY"))
                _buf_note = f" (-{0.30 if _is_stop else 0.20:.2f}% flat)"
            print_ticket_order_line(
                f"  🔴 SELL {sym_col} | 现价: {r['price']:>7.2f} (建议限价: {limit_p:.2f}{_buf_note}) | "
                f"仓位: {r['current_weight']:>5.1%} -> 目标: {r['target_weight']:>5.1%} "
                f"({r['delta_weight']:>+5.1%}) | 卖出: {abs(r['delta_shares']):>6} 股 "
                f"(~¥{abs(r['trade_value']):>9,.2f}){_delivered_weight_note(r)}{warn_tag}",
                ticket_stdout_lines,
            )

    print("\n[PHASE 2: EXECUTE BUYS SECOND (第二阶段: 买入建仓/加仓资金配置)]")
    if buys.empty:
        print("  今日无需执行任何买入指令 (No buy orders required today).")
    else:
        for _, r in buys.iterrows():
            sym_col = pad_east_asian(f"{r['symbol']} ({r['name']})", 24)
            _dr = r.get("detail_reason") if isinstance(r.get("detail_reason"), dict) else {}
            _buf_pct = _dr.get("limit_buffer_pct")
            _buf_src = _dr.get("limit_buffer_source")
            if _buf_pct is not None:
                _buf_note = f" (+{float(_buf_pct) * 100:.2f}% {'σ20' if _buf_src == 'sigma_20' else 'flat'})"
            else:
                _buf_note = " (+0.20% flat)"
            price_info = f"建议限价: {r.get('suggested_limit_price', r['price']):.2f}{_buf_note}"
            _passive_p = r.get("passive_support_limit_price")
            if _passive_p is None:
                _passive_p = r.get("suggested_limit_price", r["price"])
            _passive_basis = r.get("passive_support_basis") or "suggested_limit"
            price_info += f" (被动支撑: {_passive_p:.2f} [{_passive_basis}])"
            # (D6) EXACTLY ONE line per BUY row.  The sub-lot warning and the delivered
            # weight annotation are folded into THIS line -- they used to live in a second
            # `print()` of the same order, which is how the duplicated `🟢 BUY` appeared.
            qty_str = f"{r['delta_shares']:>6}"
            suffix = ""
            if r['delta_shares'] == 0:
                sym_lot = resolve_lot_size(r['symbol'], args.lot_size)
                raw_shares = (r['delta_weight'] * args.portfolio_value) / r['price'] if r['price'] > 0 else 0
                qty_str = f"{'0':>6}"
                suffix = f" ⚠️  低于单手门槛 (不足{sym_lot}股) — 目标需{raw_shares:.0f}股, 1手需¥{sym_lot * r['price']:,.0f}"
            eff_note = _delivered_weight_note(r)
            print_ticket_order_line(
                f"  🟢 BUY  {sym_col} | 现价: {r['price']:>7.2f} | 仓位: {r['current_weight']:>5.1%} "
                f"-> 目标: {r['target_weight']:>5.1%} ({r['delta_weight']:>+5.1%}) | "
                f"买入: {qty_str} 股 (~¥{r['trade_value']:>9,.2f}) | {price_info}"
                f"{eff_note}{suffix}",
                ticket_stdout_lines,
            )

    # Phase 3: only show positions the user actually holds (cur_w > 0) or that have a real target weight
    # (L2.23) EXCEPT the market-closed freeze rows, which are pulled out into
    # their own block below: a frozen row means "not evaluated", so rendering it
    # under "维持既有持仓/惰性过滤" as "⚪ HOLD 维持仓位" told the operator the
    # opposite of what happened (and, for a flat symbol, printed a 0.0% "held"
    # position). Splitting is done on the structured `blocking_reason` column
    # (L2.24), never on `target_weight == 0.0`.
    _blocking_col = (
        order_df["blocking_reason"]
        if "blocking_reason" in order_df.columns
        else pd.Series(BlockingReason.NONE.value, index=order_df.index)
    )
    # NOTE (load-bearing): do NOT pre-coerce the whole column into a Series first.
    # `BlockingReason` subclasses `str`, so `Series.map(coerce_blocking_reason)`
    # returns a *plain-string* Series -- pandas drops the enum identity -- and a
    # subsequent `is BlockingReason.X` comparison would then be silently False for
    # every row (this exact refactor briefly made Phase 3a render nothing at all).
    # Coercing element-by-element in a list comprehension keeps real members.
    _blocking_values = [coerce_blocking_reason(v) for v in _blocking_col.tolist()]
    _is_freeze_row = pd.Series(
        [b is BlockingReason.MARKET_CLOSED_FREEZE for b in _blocking_values],
        index=order_df.index,
        dtype=bool,
    )
    frozen_holds = holds[holds.index.isin(_is_freeze_row[_is_freeze_row].index)]
    active_holds = holds[~holds.index.isin(frozen_holds.index)]
    # (L2.25) Which rows belong in Phase 3 is decided from the STRUCTURED verdict,
    # never by asking whether `target_weight == 0.0` "means we exited". A gated
    # row (blocking_reason != NONE) is always shown, even at a 0.0 target, because
    # it is a real reason the operator requested; `target_weight > 0` remains ONLY
    # an inclusion rule ("the model still wants this symbol"), never a liquidation
    # verdict; and `action == "HOLD_FILTERED"` keeps pre-L2.24 rows (no
    # blocking_reason column) visible, since for those the action is the only
    # signal available.
    _is_gated_row = pd.Series(
        [b is not BlockingReason.NONE for b in _blocking_values],
        index=order_df.index,
        dtype=bool,
    )
    actual_holds = active_holds[
        (active_holds["current_weight"] > 0)
        | (active_holds["target_weight"] > 0)
        | _is_gated_row.reindex(active_holds.index, fill_value=False)
        | (active_holds["action"] == "HOLD_FILTERED")
    ]
    print(f"\n[PHASE 3: POSITIONS HELD (第三阶段: 维持既有持仓/惰性过滤 < {min_trade_thresh:.0%})]")
    if actual_holds.empty:
        print("  今日无既有持仓需要维持。")
    else:
        for _, r in actual_holds.iterrows():
            reason = r.get("reason") or (f"调仓未超惰性阈值 (< {min_trade_thresh:.0%})" if r["action"] == "HOLD_FILTERED" else "最优目标权重维持")
            sym_col = pad_east_asian(f"{r['symbol']} ({r['name']})", 24)
            shares_info = f"({int(r['current_shares'])} 股)" if r['current_shares'] > 0 else ""
            h_bar = int(r.get("holding_bars", 0))
            tenure_str = f" [持仓{h_bar}日]" if h_bar > 0 else ""
            gated = coerce_blocking_reason(r.get("blocking_reason"))
            if gated is not BlockingReason.NONE:
                # (L2.25) An EVALUATED-BUT-GATED row: a signal existed and a gate
                # stopped it. It is NOT "维持仓位" (nothing was re-affirmed) and, for
                # a flat symbol, it is emphatically not a "0.0% held position" --
                # that wording was the display half of the phantom-exit bug class.
                position_txt = (
                    f"持仓不变: {r['current_weight']:>5.1%} -> 目标 {r['target_weight']:>5.1%}"
                    if r['current_shares'] > 0
                    else f"未持仓: 0.0% -> 目标 {r['target_weight']:>5.1%}"
                )
                print(
                    f"  🟡 {blocking_reason_label(gated)} {sym_col} | {position_txt} {shares_info:<10}{tenure_str} | "
                    f"无交易指令 | ({reason})"
                )
            else:
                print(f"  ⚪ HOLD {sym_col} | 维持仓位: {r['target_weight']:>5.1%} {shares_info:<10}{tenure_str} | 持仓市值: ~¥{r['target_weight']*args.portfolio_value:>9,.2f} | ({reason})")

    # (L2.23) Market-closed freeze rows get their OWN semantics: neither "held"
    # nor "filtered". Nothing was evaluated -- no signal, no gate, no counter
    # advanced -- so the operator must not read this as "the model decided to
    # keep the position" (which is what "⚪ HOLD 维持仓位 0.0%" used to say for a
    # flat symbol). The row is still emitted and archived: it is the evidence
    # that the run happened on a non-trading day.
    if not frozen_holds.empty:
        print("\n[PHASE 3a: MARKET CLOSED — NOT EVALUATED (第三阶段附: 休市冻结，未评估任何信号 — 无交易指令)]")
        for _, r in frozen_holds.iterrows():
            sym_col = pad_east_asian(f"{r['symbol']} ({r['name']})", 24)
            shares_info = f"({int(r['current_shares'])} 股)" if r['current_shares'] > 0 else ""
            print(
                f"  🕒 {blocking_reason_label(r.get('blocking_reason'))} {sym_col} | "
                f"仓位保持不变: {r['target_weight']:>5.1%} {shares_info:<10}| "
                f"持仓市值: ~¥{r['target_weight']*args.portfolio_value:>9,.2f} | "
                f"(休市冻结，未评估任何信号；状态机/确认期/锁定期/冷却期计数器全部冻结，本行不含任何交易指令)"
            )

    # (2026-10-22 incident, Fix 4) PENDING_ENTRY cancellations are printed in
    # their own block so an operator can see that a confirmation period was
    # aborted (and how far it had progressed) WITHOUT mistaking it for an order.
    # Deliberately outside Phase 1/2/3/4: it trades nothing.
    cancel_pending_rows = order_df[order_df["action"] == "CANCEL_PENDING"]
    if not cancel_pending_rows.empty:
        print("\n[PHASE 3b: PENDING ENTRY CANCELLED (第三阶段附: 待确认开仓信号消失 — 仅记录, 非交易指令)]")
        for _, r in cancel_pending_rows.iterrows():
            sym_col = pad_east_asian(f"{r['symbol']} ({r['name']})", 24)
            lost_streak = (r.get("detail_reason") or {}).get("lifecycle_decision", {}).get("cancelled_entry_streak", 0) \
                if isinstance(r.get("detail_reason"), dict) else 0
            print(
                f"  ⛔ CANCEL_PENDING {sym_col} | 目标仓位已归零 (0.0%), 取消的确认进度: {lost_streak} 日 | "
                f"无买卖指令, 仅登记状态变化 | ({r.get('reason', '')})"
            )

    # (2026-10-22 incident, Fix 2) End-of-ticket staleness banner: impossible to
    # miss even for an operator who only reads the last screen of output.
    if stale_price_symbols:
        print("\n" + "!" * 110)
        print(
            f"[STALE PRICE WARNING / 陈旧价格警告] 以下 {len(stale_price_symbols)} 个标的的价格不是 as_of_date="
            f"{as_of_date} 的收盘价（工单行已标记 price_stale=true）:"
        )
        print(f"    {', '.join(stale_price_symbols)}")
        print("  下单前必须人工核对这些标的最新价；NAV / 权重 / 股数均基于该过期价格计算。")
        print("!" * 110)

    if not cash_rows.empty:
        print("\n[PHASE 4: CASH PROXY & LIQUIDITY MANAGEMENT (第四阶段: 闲置资金对账)]")
        for _, r in cash_rows.iterrows():
            sym_col = pad_east_asian(f"{r['symbol']} ({r['name']})", 24)
            print(f"  💰 CASH {sym_col} | 闲置现金: {r['target_weight']:>5.1%} (~¥{r['target_weight']*args.portfolio_value:>9,.2f}) | 停泊于 {r['symbol']} / 511880 / 国债逆回购")

    # Update post-trade holdings and state tracking
    post_holdings = {}
    dual_holding_bars = {}
    dual_entry_signal_streak = {}
    dual_zero_target_streak = {}
    dual_entry_prices = {}
    updated_last_exit_date = dict(last_exit_date)

    for s, st_dict in updated_lifecycle_states.items():
        st_obj = AssetLifecycleState.from_dict(st_dict)
        if st_obj.is_holding() or st_obj.held_bars > 0:
            dual_holding_bars[s] = st_obj.held_bars
        if st_obj.entry_streak > 0:
            dual_entry_signal_streak[s] = st_obj.entry_streak
        if st_obj.exit_streak > 0:
            dual_zero_target_streak[s] = st_obj.exit_streak
        if st_obj.entry_price > 0:
            dual_entry_prices[s] = st_obj.entry_price

    # (2026-10-22 incident, Fix 5) A streak RESET used to be invisible: the dict
    # above only ever writes entries whose streak is > 0, so a symbol that fell
    # from 2 back to 0 simply LOST its key. `account_state.json` then read as if
    # that symbol had never been queued at all (601857.SH's 1/2 confirmation was
    # unreadable the next day), and no log line recorded the loss. We now (a)
    # persist an EXPLICIT 0 for any symbol that was queued on entry and is no
    # longer, and (b) log the transition with the value it lost -- so a cancelled
    # or abandoned confirmation is permanently auditable.
    # Backward compatibility: the on-disk schema is unchanged (a symbol -> int
    # dict). Legacy sparse files keep working, because every reader uses
    # `.get(sym, 0) > 0` semantics; nothing interprets a present key as "queued".
    prior_entry_streaks = entry_signal_streak or {}
    for s_prev, v_prev in prior_entry_streaks.items():
        try:
            prev_streak = int(v_prev or 0)
        except (TypeError, ValueError):
            continue
        if prev_streak <= 0:
            continue
        st_now = updated_lifecycle_states.get(s_prev)
        if st_now is None:
            continue
        try:
            now_streak = int(st_now.get("entry_streak", 0) or 0)
        except (TypeError, ValueError):
            now_streak = 0
        if now_streak > 0:
            continue
        dual_entry_signal_streak[s_prev] = 0
        print(f"[INFO] entry_signal_streak reset: {s_prev} (was {prev_streak})")

    for _, r in order_df.iterrows():
        sym = r["symbol"]
        if sym == cash_proxy:
            continue
        tgt_sh = int(r["target_shares"])
        act = r["action"]
        cur_sh = int(r["current_shares"])
        p = float(r["price"])

        if tgt_sh > 0:
            post_holdings[sym] = tgt_sh
            if act == "BUY":
                dual_zero_target_streak.pop(sym, None)
                if sym in updated_lifecycle_states:
                    updated_lifecycle_states[sym]["exit_streak"] = 0
                if cur_sh == 0:
                    dual_holding_bars[sym] = 0
                    if p > 0:
                        dual_entry_prices[sym] = p
                    updated_last_exit_date.pop(sym, None)
                    if sym in updated_lifecycle_states:
                        updated_lifecycle_states[sym]["held_bars"] = 0
                        # (M4.3) A fresh entry invalidates any breakdown ladder
                        # accrued while flat; the kernel's gate 2b counts only
                        # consecutive held bars. Inert for the legacy engine.
                        updated_lifecycle_states[sym]["breakdown_streak"] = 0
                        updated_lifecycle_states[sym]["expansion_streak"] = 0
                        if p > 0:
                            updated_lifecycle_states[sym]["entry_price"] = p
                            updated_lifecycle_states[sym]["peak_price"] = p
                            # A real fill replaces any cold-start approximation.
                            updated_lifecycle_states[sym]["entry_price_approx"] = False
            else:
                if sym not in dual_holding_bars:
                    dual_holding_bars[sym] = int(r.get("holding_bars", 1))
                if sym not in dual_entry_prices and p > 0:
                    dual_entry_prices[sym] = p
        else:
            if act == "BUY":
                dual_zero_target_streak.pop(sym, None)
                if sym in updated_lifecycle_states:
                    updated_lifecycle_states[sym]["exit_streak"] = 0
            # (L2.22, decided 2026-10-23) Cooldown anchoring is now "did a REAL real
            # exit happen AND is the position actually gone?" -- delegated to
            # `should_anchor_reentry_cooldown`. Consequences, all intentional:
            #   - a PARTIAL trim (`act == "SELL"`, `tgt_sh > 0`) no longer anchors:
            #     we still hold the name, so its exit clock must not restart
            #     (previously the `act == "SELL"` leg re-armed the cooldown and
            #     locked the still-held asset out of the next N sessions);
            #   - a closed-session freeze row never anchors (nothing was evaluated);
            #   - the old `tgt_sh == 0` zero-target leg is GONE: no exit may ever be
            #     reverse-inferred from a zero target weight/share count. Only the
            #     pair (action == "SELL", zero shares held afterwards) is an exit --
            #     see `common/position_lifecycle.is_liquidation_event` (L2.24/L2.25).
            if should_anchor_reentry_cooldown(
                act, r.get("blocking_reason"), cur_sh, tgt_sh
            ):
                updated_last_exit_date[sym] = as_of_date
                dual_entry_prices.pop(sym, None)
                dual_holding_bars.pop(sym, None)
                dual_zero_target_streak.pop(sym, None)
                dual_entry_signal_streak.pop(sym, None)
                if sym in updated_lifecycle_states:
                    # (CD1, `docs/development_plan.md` §2.43) Same discriminator as gate 6
                    # and the lot-rounding site: a blend `caller_book` stop keeps the STOP
                    # cooldown / label; every other exit keeps `reentry_cooldown_bars`.
                    _caller_book_stop = is_caller_book_stop_meta(
                        live_request_meta.get(sym) if isinstance(live_request_meta, dict) else None
                    )
                    updated_lifecycle_states[sym]["state"] = PositionState.COOLDOWN.value
                    updated_lifecycle_states[sym]["cooldown_remaining"] = (
                        max(lifecycle_cfg.stop_cooldown_bars, reentry_cooldown_bars)
                        if _caller_book_stop
                        else reentry_cooldown_bars
                    )
                    updated_lifecycle_states[sym]["held_bars"] = 0
                    updated_lifecycle_states[sym]["entry_price"] = 0.0
                    updated_lifecycle_states[sym]["peak_price"] = 0.0
                    updated_lifecycle_states[sym]["current_weight"] = 0.0
                    updated_lifecycle_states[sym]["exit_streak"] = 0
                    updated_lifecycle_states[sym]["entry_streak"] = 0
                    # (M4.3) A real, closed exit ends any in-progress structural
                    # breakdown/expansion ladder, and its close becomes the
                    # anchor `price_reentry_gate` (gate 3b) tests against. These
                    # keys are inert for the legacy engine (which reads neither),
                    # so writing them cannot change an OFF-path decision.
                    updated_lifecycle_states[sym]["breakdown_streak"] = 0
                    updated_lifecycle_states[sym]["expansion_streak"] = 0
                    if p > 0:
                        updated_lifecycle_states[sym]["last_exit_price"] = float(p)
                    if _caller_book_stop:
                        updated_lifecycle_states[sym]["last_exit_type"] = ExitType.HARD_STOP.value
                    elif not updated_lifecycle_states[sym].get("last_exit_type"):
                        updated_lifecycle_states[sym]["last_exit_type"] = ExitType.NORMAL.value
            elif cur_sh == 0 and tgt_sh == 0:
                dual_holding_bars.pop(sym, None)
                dual_entry_prices.pop(sym, None)

    # (D4, evidence `2026-11-09/204956`) Persist the DELIVERED weight, not the model's wish.
    # The archive's `account_state.lifecycle_states["600660.SH"]` carried
    # `current_weight = 0.2` (the model target) while the ticket could only deliver
    # `0.171663` (200 shares x 56.62 / NAV); nothing recorded the 17.17% that the book would
    # actually hold, so the next round's inertia / min-entry / single-name-cap gates all
    # compared against a weight that could never exist. `target_weight_model` keeps the
    # original number for audit, `current_weight` becomes what is deliverable.
    # Runs AFTER the cooldown/exit reconciliation above on purpose: a real liquidation has
    # already zeroed `current_weight` there, and its delivered weight IS 0.0, so this loop
    # cannot resurrect a phantom position.
    if "target_weight_effective" in order_df.columns:
        for _rec in order_df.to_dict(orient="records"):
            _sym = _rec.get("symbol")
            if _sym == cash_proxy:
                continue
            _st = updated_lifecycle_states.get(_sym)
            if not isinstance(_st, dict):
                continue
            _eff = _rec.get("target_weight_effective")
            if _eff is None:
                continue
            try:
                _eff_f = float(_eff)
            except (TypeError, ValueError):
                continue
            if not np.isfinite(_eff_f):
                continue
            _st["current_weight"] = round(_eff_f, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
            _model = _rec.get("target_weight_model")
            if _model is not None:
                try:
                    _st["target_weight_model"] = round(float(_model), TARGET_WEIGHT_EFFECTIVE_DECIMALS)
                except (TypeError, ValueError):
                    pass

    updated_exit_bars_ago = resolve_exit_cooldown(
        list(updated_last_exit_date.keys()),
        {"last_exit_date": updated_last_exit_date},
        output_dir=args.output_dir,
        as_of_date=as_of_date,
    )

    # Save to CSV and JSON
    os.makedirs(args.output_dir, exist_ok=True)
    out_csv = os.path.join(args.output_dir, "live_trading_ticket.csv")
    order_df.to_csv(out_csv, index=False)
    out_json = os.path.join(args.output_dir, "live_trading_ticket.json")
    # (LV2) The ticket is written as the versioned ENVELOPE carrying `execution_session` /
    # `price_reference` next to the order rows. Built OUTSIDE the try/except on purpose: a
    # timing block that is missing or out of domain must ABORT generation (no defaulting),
    # whereas an I/O failure stays the pre-existing warning. Readers must use
    # `common.live_execution_timing.ticket_order_rows` -- every archived ticket is still a
    # bare list, and a reader that assumes one shape silently sees "no ticket" for the other.
    ticket_payload = build_ticket_payload(order_df.to_dict(orient="records"), timing)
    # (D4, evidence `2026-11-09/204956`) BOOK-LEVEL verdicts at the ticket's TOP level, so a
    # reader never has to re-derive them from the rows and never has to open the per-row
    # `detail_reason` block:
    #   * `weights_normalized` (+ factor) -- the model's raw targets summed above 100% and
    #     were scaled proportionally instead of the ticket claiming 102.8% of NAV;
    #   * `target_weight_sum` / `target_weight_sum_model` -- delivered (post lot-rounding,
    #     cash-proxy residual included) vs `normalize_model_target_weights`' own sum, which
    #     counts ONLY the legs it is allowed to rewrite (BUY rows + the cash proxy) at the
    #     moment BEFORE normalization and BEFORE lot rounding -- NOT the model's whole book
    #     (SELL/HOLD rows are excluded by contract).  (2026-11-12 defect B corrected this
    #     comment: it used to call that partial sum "the model's own sum".)  The delivered one
    #     never exceeds `1 + 1e-9`;
    #   * `rounding_rebalanced` -- whole lots had to be shaved off the smallest positions to
    #     keep the delivered book inside one NAV;
    #   * `mv_cap_breaches` -- EVERY delivered single-name cap breach, so a 21.19%-against-
    #     20% breach can no longer hide inside `detail_reason.mv_cap`.
    ticket_payload["weights_normalized"] = bool(weight_budget.get("weights_normalized"))
    ticket_payload["weight_normalization_factor"] = float(
        weight_budget.get("weight_normalization_factor") or 1.0
    )
    ticket_payload["target_weight_sum"] = weight_budget.get("target_weight_sum")
    ticket_payload["target_weight_sum_model"] = weight_budget.get("target_weight_sum_model")
    #: `False` only when the book could NOT be brought inside 100% without inventing an
    #: order (e.g. held drift already above NAV): the WARN line was printed, and both the
    #: ticket and the archive say so instead of quietly claiming a fitting book.
    ticket_payload["weight_budget_ok"] = bool(weight_budget.get("budget_ok", True))
    ticket_payload["rounding_rebalanced"] = bool(weight_budget.get("rounding_rebalanced"))
    ticket_payload["mv_cap_breaches"] = mv_cap_breaches
    # (2026-11-16 incident) TWO audit-only book-level blocks, next to the verdicts above:
    #   * `equity_direction` -- which way the equity book moved today, and (when the vol
    #     ceiling bound AND the book was net ADDED) the sentence that stops "上限生效" being
    #     read as "we de-risked": the cap binds the TARGET vector, the live book was below
    #     it, so the delta had to be bought. The 2026-11-16 ticket said nothing about this.
    #     `vol_cap_binding` is `None` (not `False`) for strategies with no vol overlay:
    #     "never evaluated" and "evaluated, did not bind" are different facts.
    #   * `lot_rounding_drag` -- the whole-lot gap in MONEY (`drag_rmb`, split buy/sell, plus
    #     `drag_pct_nav`). The per-row `detail_reason.lot_rounding` already carried both
    #     halves (`target_shares_raw` vs `shares`) but never combined them, so a book that
    #     deployed 5,281 RMB less equity than the model asked for (-2.68% NAV on 11-16)
    #     showed only the raw percentages.
    # Both are pure reporting: they are built after every order field is frozen.
    ticket_payload["equity_direction"] = equity_direction_block
    ticket_payload["lot_rounding_drag"] = lot_rounding_drag_block
    ticket_payload["price_basis"] = (
        "provisional_intraday"
        if getattr(clock_ctx, "window_gate", None)
        in ("intraday_allowed", "downgraded_outside_window")
        else "official_close"
    )
    # (defect A/B, 2026-11-12) The 5m gate's three-state verdict, at the ticket's TOP
    # level next to the other book-level verdicts:
    #   * `intraday_gate_status`       -- `not_applicable` / `evaluated` /
    #                                     `pending_publication` / `unknown_fail_closed`;
    #   * `intraday_gate_reason`       -- the stable reason code (e.g.
    #                                     `5m_missing_fail_closed`); `None` when evaluated;
    #   * `intraday_buy_scale_applied` -- the DISTRIBUTION-GATE scale applied to buy
    #                                     increments (1.0 = untouched, 0.0 = new buys
    #                                     frozen). It is NOT the fully composed multiplier:
    #                                     when the `R1` intraday de-risk overlay also fires,
    #                                     the number actually applied to the weights is
    #                                     `this * r1_multiplier` (`effective_buy_scale`,
    #                                     recorded per row in
    #                                     `detail_reason.advisory.effective_buy_scale` when
    #                                     R1 fired, and in the `[R1 INTRADAY DERISK]` console
    #                                     line). Kept as
    #                                     the distribution fact -- the same axis named by
    #                                     `intraday_gate_status` -- instead of publishing a
    #                                     second composed copy that could drift from it.
    # `intraday_5m_status` / `intraday_5m_enabled` travel beside them so the exact Stage-1
    # token and the resolved switch are auditable without re-reading the Stage-1 archive.
    ticket_payload["intraday_gate_status"] = intraday_gate_state["intraday_gate_status"]
    ticket_payload["intraday_gate_reason"] = intraday_gate_state["intraday_gate_reason"]
    ticket_payload["intraday_buy_scale_applied"] = intraday_gate_state[
        "intraday_buy_scale_applied"
    ]
    ticket_payload["intraday_gate"] = dict(intraday_gate_state)
    # (2026-11-18, defect D2) The 5m layer's FEATURE-COVERAGE fact, next to the gate verdict:
    # `{"count": N, "symbol_days": [{"symbol", "date", "bars"}, ...]}` for every session whose
    # 5m sample was short of `45/48` bars and was therefore SKIPPED (its 5m columns are NaN,
    # the daily bar was never touched). Book-level and CONDITIONAL on purpose:
    #   * top-level, not per-row -- a skipped symbol-day may have no order row at all (HOLD),
    #     so a row field could never carry it universally;
    #   * absent when nothing was skipped, so a 5m-off run's ticket stays byte-identical;
    #   * NOT in `common/freshness.py`: that module judges PRICE staleness of the daily bar
    #     (`is_stale_bar` / `latest_close`), while this is feature COVERAGE of the 5m layer --
    #     a different axis, owned at the ticket/summary level.
    if intraday_5m_undersampled:
        ticket_payload[INTRADAY_5M_UNDERSAMPLED_KEY] = intraday_5m_undersampled
    # (LV18, 2026-11-12) Stage-1 Barroso ceiling, archived next to the other book-level
    # verdicts. Present ONLY for the allowlisted strategy with the overlay enabled -- every
    # other strategy's ticket is byte-identical to before this change.
    #   {"applied", "mode", "realized_vol_21d", "vol_scaling_factor",
    #    "consumed_vol_21d", "consumed_vol_source",
    #    "model_equity_sum", "pre_cap_equity_sum", "pre_gate_equity_sum",
    #    "capped_equity_sum", "equity_scale_factor", "binding",
    #    "reason", "superseded_by_circuit_breaker", "post_lifecycle_equity_sum",
    #    "lifecycle_filtered_equity_sum", "lifecycle_filtered_reasons",
    #    "lifecycle_attribution_complete", "delivered_equity_sum",
    #    "ceiling_exceeded_by", "delivery_shortfall", "delivery_shortfall_ratio",
    #    "lifecycle_shortfall", "lifecycle_shortfall_ratio"}
    # (2026-11-16) TWO VOLATILITY NUMBERS, under one rule: `realized_vol_21d` is ALWAYS
    # Stage-1's own measurement (cross-sectional median of single-name vols, comparable with
    # the Stage-1 health report), while `consumed_vol_21d` is the number that actually
    # produced the applied factor and `consumed_vol_source` (`stage1` | `portfolio`, equal to
    # `scope_applied`) says which. Before this, a portfolio-scoped round overwrote
    # `realized_vol_21d` with the portfolio vol, so `<Stage-1 report 30.3%>` and
    # `<ticket 11.8%>` looked like a contradiction instead of two different quantities.
    # (PLAN C, 2026-11-12) plus, when the forced-exit switch is ON, these additive keys:
    #    "forced_exits" [{symbol, lifecycle_state, shares, weight, reason}],
    #    "forced_exit_equity_sum", "force_exit_skipped"
    #    [{symbol, reason: t_plus_one|no_exit_intent|no_price}],
    #    "post_lifecycle_equity_sum_before_force", "post_lifecycle_equity_sum_after_force",
    #    "vol_ceiling_force_exit_applied", "ceiling_exceeded_by_before_force".
    # `ceiling_exceeded_by` keeps its meaning but is now measured AFTER the forced pass.
    # `binding=True` means the cap actually reduced the equity targets (the difference is
    # parked in the cash proxy); `applied=True` with `reason="vol_unavailable"` means Stage-1
    # produced no MEASURED factor and the book was deliberately left untouched (never
    # defaulted to a 1.0x multiplier); `superseded_by_circuit_breaker=True` means a Stage-1
    # breaker (Tier-3 halt) had ALREADY emptied the book, so the ceiling is not the reason it
    # is flat -- never read `capped_equity_sum=0` as "the vol cap cleared the book".
    # (2026-11-12 defect B) The equity chain, in order: `pre_gate_equity_sum` (before the
    # intraday distribution gate) -> `model_equity_sum` == `pre_cap_equity_sum` (post-gate,
    # pre-cap) -> `capped_equity_sum` -> `post_lifecycle_equity_sum` (after
    # `step_position_lifecycle` + the min-entry filter) -> `delivered_equity_sum` (post
    # lot-rounding, `Σ target_weight_effective`). `lifecycle_filtered_equity_sum` =
    # `capped - post_lifecycle`, attributed per reason code in `lifecycle_filtered_reasons`
    # ({code: {"symbols", "equity_sum"}}). `ceiling_exceeded_by` reports how far whole lots
    # pushed delivery past the ceiling; `delivery_shortfall` flags lot rounding delivering
    # only a sliver of the POST-LIFECYCLE book, while `lifecycle_shortfall` flags a ceiling
    # mostly eaten by the lifecycle pass instead -- they are distinct findings and the two
    # ticket flags (`vol_overlay_delivery_ok` / `vol_overlay_lifecycle_ok`) mirror them
    # separately, leaving `weight_budget_ok` (a 100%-budget verdict) untouched.
    if vol_overlay is not None:
        _delivered_equity = sum(
            _row_weight(r, "target_weight_effective")
            for r in rows
            if str(r.get("symbol") or "") != str(cash_proxy)
        )
        vol_overlay["delivered_equity_sum"] = round(_delivered_equity, TARGET_WEIGHT_EFFECTIVE_DECIMALS)
        # (PLAN C) `ceiling_exceeded_by` keeps its documented meaning ("how far whole lots
        # pushed DELIVERED delivery past the ceiling") and is measured AFTER the forced pass;
        # the pre-force number is kept next to it so the 2026-11-09 shape (11.72pp over) stays
        # auditable.
        # (D3, 2026-11-30) THE TWO NUMBERS SIT ON DIFFERENT COORDINATES -- deliberately:
        #   * `ceiling_exceeded_by`              = DELIVERED base (`Σ target_weight_effective`),
        #     i.e. "whole-lot rounding pushed the ORDERS past the ceiling". After the (PLAN C)
        #     forced pass, so a successfully forced-out name no longer shows up here.
        #   * `ceiling_exceeded_by_before_force` = TARGET base
        #     (`post_lifecycle_equity_sum_before_force`), i.e. "the model's post-lifecycle book
        #     was this far over the ceiling BEFORE the forced pass" -- the same coordinate as
        #     its sibling `post_lifecycle_equity_sum_before_force` and as
        #     `capped_equity_sum`. The old expression rebuilt it from DELIVERED + forced and so
        #     reported `0.0` for the archived round (post-lifecycle 0.61193814 vs capped
        #     0.58944439 => 0.02249375), which is the D3 defect. Never fold the two.
        vol_overlay["ceiling_exceeded_by"] = compute_ceiling_exceeded(
            _delivered_equity, vol_overlay.get("capped_equity_sum")
        )
        if "forced_exit_equity_sum" in vol_overlay:
            vol_overlay["ceiling_exceeded_by_before_force"] = compute_ceiling_exceeded(
                vol_overlay.get("post_lifecycle_equity_sum_before_force"),
                vol_overlay.get("capped_equity_sum"),
            )
        # (2026-11-12 defect B) ATTRIBUTION: the chain is
        #   pre_gate  -> (intraday distribution gate) -> model/pre_cap
        #             -> (Stage-1 vol ceiling)           -> capped
        #             -> (lifecycle + min-entry filter)  -> post_lifecycle
        #             -> (whole-lot rounding)            -> delivered.
        # Only `post_lifecycle` to `delivered` is genuine lot-rounding loss; the old
        # `delivery_shortfall_ratio` divided by `capped` and therefore stayed quiet while a
        # third of the ceiling was eaten by the lifecycle pass (archived 2026-11-12/162857:
        # capped 0.3894, post-lifecycle 0.2610, delivered 0.2507 -> old ratio 0.64 "OK").
        # `rows` here is the FULL pre-drop list (NO_POSITION rows included), so the equity sum
        # below is the model's post-lifecycle target, not the ticket's surviving subset.
        _post_lifecycle_equity = 0.0
        _lifecycle_filtered_gap = 0.0
        _lifecycle_reasons: Dict[str, Any] = {}
        for _r in rows:
            _sym = str(_r.get("symbol") or "")
            if _sym == str(cash_proxy):
                continue
            _row_target = max(0.0, _row_weight(_r, "target_weight"))
            _post_lifecycle_equity += _row_target
            try:
                _pre_lifecycle = max(0.0, float(target_series.get(_sym, 0.0) or 0.0))
            except (TypeError, ValueError):
                _pre_lifecycle = 0.0
            _gap = _pre_lifecycle - _row_target
            if _gap <= 0.0:
                continue
            _lifecycle_filtered_gap += _gap
            _action = str(_r.get("action") or "").strip().upper()
            _detail = _r.get("detail_reason") if isinstance(_r.get("detail_reason"), dict) else {}
            if isinstance(_detail, dict) and isinstance(
                _detail.get("vol_ceiling_force_exit"), dict
            ):
                # (PLAN C) A forced de-risk is NOT a lifecycle filter: name it with its own
                # bucket so `lifecycle_filtered_reasons` cannot report the ceiling enforcement
                # as "the lifecycle machine ate the ceiling" (the exact misattribution
                # 2026-11-12 defect B was about).
                _code = "vol_ceiling_force_exit"
            elif _action == "NO_POSITION":
                _code = "no_position"
            else:
                _typed = coerce_blocking_reason(_r.get("blocking_reason"))
                _code = (
                    str(_typed.value).lower()
                    if _typed is not BlockingReason.NONE
                    else f"action_{_action.lower() or 'unknown'}"
                )
            _bucket = _lifecycle_reasons.setdefault(
                _code, {"symbols": 0, "equity_sum": 0.0}
            )
            _bucket["symbols"] += 1
            _bucket["equity_sum"] = round(
                _bucket["equity_sum"] + _gap, TARGET_WEIGHT_EFFECTIVE_DECIMALS
            )
        vol_overlay["pre_gate_equity_sum"] = round(
            _pre_distribution_gate_equity_sum, TARGET_WEIGHT_EFFECTIVE_DECIMALS
        )
        vol_overlay["post_lifecycle_equity_sum"] = round(
            _post_lifecycle_equity, TARGET_WEIGHT_EFFECTIVE_DECIMALS
        )
        if "forced_exit_equity_sum" in vol_overlay:
            # Same number, unambiguous name: `post_lifecycle_equity_sum` is measured after the
            # plan-C forced pass, so a reader comparing it with the pre-force book needs both.
            vol_overlay["post_lifecycle_equity_sum_after_force"] = vol_overlay[
                "post_lifecycle_equity_sum"
            ]
        if vol_overlay.get("capped_equity_sum") is not None:
            vol_overlay["lifecycle_filtered_equity_sum"] = round(
                max(
                    0.0,
                    float(vol_overlay["capped_equity_sum"]) - _post_lifecycle_equity,
                ),
                TARGET_WEIGHT_EFFECTIVE_DECIMALS,
            )
        else:
            vol_overlay["lifecycle_filtered_equity_sum"] = None
        vol_overlay["lifecycle_filtered_reasons"] = _lifecycle_reasons
        # Cross-check: independently measured per-row gaps should equal capped - post. A
        # mismatch means a symbol in the target vector never produced a row (the caps are
        # still the authoritative headline number, this flag is just honest about it).
        vol_overlay["lifecycle_attribution_complete"] = bool(
            vol_overlay.get("lifecycle_filtered_equity_sum") is not None
            and abs(
                float(vol_overlay["lifecycle_filtered_equity_sum"]) - _lifecycle_filtered_gap
            )
            <= 1e-6
        )
        # (LV18 item 2 + 2026-11-12 defect B) Delivery-shortfall guardrail now splits into
        # two legs: lifecycle attrition (denominator = capped) and genuine whole-lot loss
        # (denominator = post_lifecycle). Report-only: weights, lot rounding and
        # `weight_budget_ok` are all left alone -- an operator sees the gap, the runner never
        # invents exposure to close it.
        _delivery = evaluate_vol_overlay_delivery(
            vol_overlay.get("capped_equity_sum"),
            _delivered_equity,
            post_lifecycle_equity_sum=vol_overlay.get("post_lifecycle_equity_sum"),
            binding=bool(vol_overlay.get("binding")),
        )
        vol_overlay["delivery_shortfall"] = _delivery["delivery_shortfall"]
        vol_overlay["delivery_shortfall_ratio"] = _delivery["delivery_shortfall_ratio"]
        vol_overlay["lifecycle_shortfall"] = _delivery["lifecycle_shortfall"]
        vol_overlay["lifecycle_shortfall_ratio"] = _delivery["lifecycle_shortfall_ratio"]
        ticket_payload["vol_overlay_delivery_ok"] = _delivery["delivery_ok"]
        ticket_payload["vol_overlay_lifecycle_ok"] = _delivery["lifecycle_ok"]
        if _delivery["lifecycle_shortfall"]:
            print(
                format_vol_overlay_lifecycle_warning(
                    float(vol_overlay["capped_equity_sum"]),
                    float(vol_overlay["post_lifecycle_equity_sum"]),
                    vol_overlay.get("lifecycle_filtered_reasons"),
                )
            )
        if _delivery["delivery_shortfall"]:
            print(
                format_vol_overlay_delivery_warning(
                    float(vol_overlay["capped_equity_sum"]),
                    _delivered_equity,
                    vol_overlay.get("post_lifecycle_equity_sum"),
                )
            )
        ticket_payload["vol_overlay"] = vol_overlay
    # ------------------------------------------------------------------ #
    # (D7, 2026-11-30) `fill_deviation` -- ticket-level, positioned like the other
    # book-level verdicts above and built AFTER every order field is frozen (the rows are
    # read, never written). AUDIT ONLY: no order, share count, weight, `trade_value`,
    # lifecycle decision or vol-overlay computation reads this block back; its single write
    # to an existing field is the ERROR degradation below.
    #
    # 2026-11-30 incident: `300394.SZ` reference 160.52 -> next open 148.25 (-7.64%) with
    # `vol_overlay_delivery_ok=true` and no gap mentioned anywhere on the ticket. The block
    # makes that divergence observable; it does NOT model the gap (DISCLOSED APPROXIMATION:
    # next open is a proxy for a real fill -- no slippage, no partial fills, and the book is
    # still sized at reference-price weights until the broker fills it).
    _fill_order_rows = [
        r
        for r in ticket_order_rows(ticket_payload)
        if str(r.get("symbol") or "") != str(cash_proxy)
        and str(r.get("action") or "").strip().upper() in ("BUY", "SELL")
    ]
    _fill_next_opens = resolve_next_open_prices(
        [str(r.get("symbol") or "") for r in _fill_order_rows],
        as_of_date=as_of_date,
        frames=universe_untruncated_for_fill_audit,
        cache_dir=cache_dir,
        provider=getattr(args, "data_provider", None),
        # `--no-cache` means "do not touch the shared cache at all" -- the audit honours it
        # rather than opening a database the run was explicitly told to ignore.
        use_cache=not getattr(args, "no_cache", False),
    )
    fill_deviation_block = evaluate_fill_deviation(
        _fill_order_rows,
        as_of=(timing or {}).get("as_of") or as_of_date,
        next_open_by_symbol=_fill_next_opens,
    )
    ticket_payload["fill_deviation"] = fill_deviation_block
    # (B3) ERROR -> both delivery verdicts become `None` (not judgeable). See
    # `degrade_vol_overlay_verdicts_on_fill_error`: WARN/HIGH/INFO keep them untouched.
    degrade_vol_overlay_verdicts_on_fill_error(ticket_payload, fill_deviation_block)
    for _fill_line in format_fill_deviation_lines(fill_deviation_block):
        print(_fill_line)
    # (D6, evidence `2026-11-09/204956`) MACHINE CHECK, archived with the ticket: one printed
    # order line per order. PHASE 2 used to render the same BUY twice (one `orders` entry),
    # i.e. an operator copying the stdout would have doubled the position.
    ticket_payload["ticket_stdout_parity"] = {
        action: verify_ticket_stdout_order_parity(
            ticket_order_rows(ticket_payload), "\n".join(ticket_stdout_lines),
            action=action, marker=marker,
        )
        for action, marker in (
            ("BUY", TICKET_BUY_STDOUT_MARKER),
            ("SELL", TICKET_SELL_STDOUT_MARKER),
        )
    }
    ticket_written = False
    try:
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(ticket_payload, f, indent=2, ensure_ascii=False)
        ticket_written = True
        # Beside the ticket and merged into summary.json, so a consumer that only knows the
        # pre-LV2 list shape still has a machine-readable place to read the timing from.
        write_execution_timing(args.output_dir, timing)
    except Exception as e:
        print(f"[WARN] Failed to write live_trading_ticket.json: {e}")
    print("\n" + "=" * 110)
    print(f"[SUCCESS] 交易指令单已导出至: {out_csv} 及 {out_json}")

    # Save post_holdings.json + its attestation sidecar (NV10: ONE fail-closed pair)
    # (D5, evidence `2026-11-11/205137`) `post_holdings.json` alone cannot tell "the book is
    # EMPTY" apart from "the file was never produced": the archive above holds `{}` because
    # the day fully liquidated, which is the CORRECT result, yet every reader saw the same
    # thing as a missing file. The shape of `post_holdings.json` is therefore unchanged
    # (`{symbol: shares}`, `{}` = flat) and a sidecar `post_holdings.meta.json` states
    # completeness explicitly. Its schema:
    #   {"as_of": "YYYY-MM-DD", "complete": bool, "n_symbols": int,
    #    "generated_at": ISO-8601 local, "source": "ticket"|"replay"}
    # `complete: true` + `{}` = a confirmed all-cash book (a legal seed); a missing file or a
    # missing/false `complete` = UNUSABLE (readers must return None, never "flat").
    #
    # (NV10) The write owns BOTH files and writes the attestation LAST; a failure here no
    # longer prints `[WARN]` and continues -- see `PostHoldingsAttestationError` below. A
    # pinned past session is a REPLAY (`resolve_run_mode`); its book is a reconstruction,
    # not a fill plan, and `source` says so.
    post_holdings_write = write_post_holdings_attestation(
        args.output_dir,
        post_holdings,
        as_of_date=as_of_date,
        run_mode=run_mode,
    )
    if post_holdings_write["written"]:
        print(f"[SUCCESS] 预测持仓已导出至: {post_holdings_write['book_path']}")
        print(
            f"[SUCCESS] 预测持仓元数据已导出至: {post_holdings_write['meta_path']} "
            f"(complete={post_holdings_write['complete']}, "
            f"n_symbols={post_holdings_write['n_symbols']})"
        )
    else:
        print(
            f"[ERROR] {POST_HOLDINGS_FILENAME} / {POST_HOLDINGS_META_FILENAME} 写入失败: "
            f"reason={post_holdings_write['reason']} error={post_holdings_write['error']}",
            file=sys.stderr,
        )

    # ---- (Phase B, 2026-11-30) PERSIST / PRUNE the operator cost basis -----------
    # The basis is STATE, not a per-round input: re-writing it here is what lets the
    # next round inherit it (unbounded -- no day boundary or deploy expires it) even
    # though a deploy never writes an `operator_holdings.json` sidecar. TWO rules make
    # an unchanged operator number stay unchanged:
    #   * a symbol in the DELIVERED book keeps its value verbatim;
    #   * a symbol the round FULLY liquidated loses it (it is absent from the delivered
    #     book), so a same-day re-open can never reuse the departed lot's cost -- the
    #     re-entered position waits for the operator to type a new basis and is
    #     re-anchored `entry_price_approx=True` in the meantime.
    # OFF: neither the map nor the source keys are touched (byte-identical state).
    if operator_cost_basis_active:
        _cost_held_symbols = set(post_holdings.keys())
        _pruned_cost_basis = prune_operator_cost_basis(
            operator_cost_basis, _cost_held_symbols
        )
        dropped_cost_symbols = sorted(set(operator_cost_basis) - set(_pruned_cost_basis))
        account_state[ENTRY_COST_BASIS_FIELD] = dict(_pruned_cost_basis)
        if _pruned_cost_basis:
            if operator_cost_basis_source:
                account_state[ENTRY_COST_BASIS_SOURCE_FIELD] = operator_cost_basis_source
            if operator_cost_basis_source_date:
                account_state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] = str(
                    operator_cost_basis_source_date
                )
        else:
            account_state.pop(ENTRY_COST_BASIS_SOURCE_FIELD, None)
            account_state.pop(ENTRY_COST_BASIS_SOURCE_DATE_FIELD, None)
        if dropped_cost_symbols:
            print(
                "[INFO/COST BASIS] 本轮清仓标的成本已从 state 移除: "
                f"{', '.join(dropped_cost_symbols)}（重新建仓需操作员重新录入）"
            )
    else:
        _cost_held_symbols = set(post_holdings.keys())
        if ENTRY_COST_BASIS_FIELD in account_state and isinstance(
            account_state.get(ENTRY_COST_BASIS_FIELD), dict
        ):
            _existing_off = account_state[ENTRY_COST_BASIS_FIELD]
            _pruned_off = prune_operator_cost_basis(_existing_off, _cost_held_symbols)
            if len(_pruned_off) != len(_existing_off):
                _dropped_off = sorted(set(_existing_off) - set(_pruned_off))
                account_state[ENTRY_COST_BASIS_FIELD] = dict(_pruned_off)
                if not _pruned_off:
                    account_state.pop(ENTRY_COST_BASIS_SOURCE_FIELD, None)
                    account_state.pop(ENTRY_COST_BASIS_SOURCE_DATE_FIELD, None)
                print(
                    "[INFO/COST BASIS] 本轮清仓标的成本已从 state 移除: "
                    f"{', '.join(_dropped_off)}（重新建仓需操作员重新录入）"
                )

    # Provenance annotations must not outlive the position they describe: a departed or
    # flat symbol loses them even when the switch was ON earlier in the day (a no-op
    # for every OFF run -- the keys are simply absent).
    for _cb_sym, _cb_state in updated_lifecycle_states.items():
        if not isinstance(_cb_state, dict):
            continue
        _cb_entry = _cb_state.get("entry_price", 0.0)
        try:
            _cb_numeric = float(_cb_entry or 0.0)
        except (TypeError, ValueError):
            _cb_numeric = 0.0
        _cb_cost = operator_cost_basis.get(_cb_sym)
        # Keep the annotation ONLY on a held symbol whose anchor still IS the resolved
        # operator cost. A re-open in this same round writes the real fill price, and a
        # full exit zeroes the anchor -- both must drop the stale provenance.
        _cb_keep = (
            _cb_cost is not None
            and _cb_numeric > 0.0
            and _cb_sym in _cost_held_symbols
            and abs(_cb_numeric - float(_cb_cost)) <= 1e-9
        )
        if not _cb_keep:
            _cb_state.pop("entry_cost_basis_applied", None)
            _cb_state.pop("entry_cost_basis_source", None)
            _cb_state.pop("entry_cost_basis_source_date", None)
            _cb_state.pop("peak_below_cost", None)

    # Persist updated state into account_state.json if available
    if args.account_state_file:
        # (LV7, `docs/lv7_prior_state_contract.md` §5.3) Re-assert the version parity
        # IMMEDIATELY before the write: the state object is mutated throughout this
        # function, so the early check is not sufficient proof of what would land on disk.
        # Same read-only predicate, no auto-heal -- and note this block never rewrites a
        # MISMATCHED version, it only re-stamps today's (already-verified) values.
        #
        # (2026-11-12 seeding race) The clobber guard runs FIRST for the same reason as the
        # early call: a state dated today with an older triple is the seeding defect, not a
        # stale dump, and that distinction must reach the operator.
        assert_state_version_not_clobbered(
            account_state,
            _live_strategy_version,
            _live_base_version,
            as_of_date=as_of_date,
            state_display=args.account_state_file,
        )
        assert_account_state_version_parity(
            account_state,
            _live_strategy_version,
            _live_base_version,
            state_display=args.account_state_file,
        )
        if isinstance(account_state.get("prior_state"), dict):
            if "lifecycle_states" not in account_state["prior_state"]:
                account_state["prior_state"]["lifecycle_states"] = dict(account_state.get("lifecycle_states", {}))
            if "holding_bars" not in account_state["prior_state"]:
                account_state["prior_state"]["holding_bars"] = dict(holding_bars)
            if "entry_signal_streak" not in account_state["prior_state"]:
                account_state["prior_state"]["entry_signal_streak"] = dict(account_state.get("entry_signal_streak", {}))
            if "zero_target_streak" not in account_state["prior_state"]:
                account_state["prior_state"]["zero_target_streak"] = dict(account_state.get("zero_target_streak", {}))
            if "last_exit_date" not in account_state["prior_state"]:
                account_state["prior_state"]["last_exit_date"] = dict(account_state.get("last_exit_date", {}))
            if "entry_prices" not in account_state["prior_state"]:
                account_state["prior_state"]["entry_prices"] = dict(account_state.get("entry_prices", {}))
        account_state["lifecycle_states"] = updated_lifecycle_states
        account_state["holding_bars"] = dual_holding_bars
        account_state["entry_prices"] = dual_entry_prices
        account_state["last_exit_date"] = updated_last_exit_date
        account_state["exit_bars_ago"] = updated_exit_bars_ago
        account_state["entry_signal_streak"] = dual_entry_signal_streak
        account_state["zero_target_streak"] = dual_zero_target_streak
        account_state["strategy_version"] = strat_ver
        if base_ver:
            account_state["base_version"] = base_ver
        if strategy_version_info:
            account_state["strategy_version_info"] = strategy_version_info
        try:
            with open(args.account_state_file, "w", encoding="utf-8") as f:
                json.dump(account_state, f, indent=2, ensure_ascii=False)
            print(f"[SUCCESS] 账户状态持仓周期与防抖跟踪及UPLSM状态已更新至: {args.account_state_file}")
        except Exception as e:
            print(f"[WARN] Failed to update account state file: {e}")
    print("=" * 110)
    # (NV10) FAIL CLOSED -- the last thing this round does is refuse to look successful.
    # `web/livetrading` derives `deploy_status` from this process's exit code and
    # `check_live_run_integrity.py` reads the last `...Error:` line of stderr as the finding's
    # detail, so raising here is what turns "the book is missing" from a silent `[WARN]` into
    # a named, counted failure. Deliberately AFTER `account_state.json` is persisted: the
    # operator keeps the ticket and the state; only the verdict is withheld.
    _attestation_failure = post_holdings_attestation_gate(
        ticket_written, post_holdings_write, out_json=out_json
    )
    if _attestation_failure:
        raise PostHoldingsAttestationError(_attestation_failure)
    return order_df


if __name__ == "__main__":
    main()
