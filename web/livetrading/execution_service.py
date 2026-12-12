"""Execution service for invoking Stage 1 Health Check and Stage 2 Live Deployment.

Runs scripts via isolated Python subprocesses with bounded, buffered-then-reported output
capture and automatic archival.

**Bounded Stage-1 launch (2026-11-15 incident).** The children used to be launched with
``subprocess.run(capture_output=True)`` and NO ``timeout=``, with their stdout read only
after exit.  A legitimately slow run was therefore both unbounded and invisible: a real
Stage-1 round was still progressing after 30+ minutes while the operator saw no output at
all and the station had no way to abort.  Stage 1 now runs under
``STAGE1_DEFAULT_TIMEOUT_SECONDS`` (``LIVETRADING_STAGE1_TIMEOUT_SECONDS`` overrides it),
children get ``PYTHONUNBUFFERED=1`` so the pipe carries progress as it is printed, and a
round that hits the bound is archived as ``health_status="TIMEOUT"`` and returned as a
structured ``stage1_timeout`` failure carrying the partial output -- never a traceback,
never a silent success.  HONEST LIMIT: this is not yet a live stream (the web station has
no progress channel to forward to and the dashboard polls a single request/response), so
"live output capture" remains only partially true: output is delivered when the child
finishes or when the bound kills it.

**Valuation date ownership (L2.3 / C6 fix).** The web layer no longer pushes
``--as-of-date=today`` at the child scripts.  ``date.today()`` is the *host's*
calendar day, which has no relationship to the market's session: it is a
non-trading weekend day on Saturdays, and during the session it names a bar that
does not exist yet.  ``common/cli_utils.py::resolve_live_clock_context`` (the single
owner of the as-of decision, `L2.3`) now resolves the valuation session itself from
``common/market_clock.py`` whenever ``--as-of-date`` is omitted, so the web omits it
and keeps only its *own* need for a date -- naming the run directory -- fed from the
same clock (``_market_clock_val_date``).  An explicitly requested as-of (a replay of
a specific session) is still forwarded verbatim, and validated by that same gate in
the child process, never here: duplicating the trading-day/close-publication rules in
the web layer is exactly how the two sides drift apart.

**Actionable failures (the other half of C6).** The child runner lets
``RunWindowError`` / ``StalePriceError`` / as-of ``ValueError`` propagate as a
traceback, so the only copy of "why" used to live in raw ``stderr`` while the UI
showed ``Execution failed with code N``.  ``summarize_execution_failure`` now
classifies ``stderr`` into an operator-facing ``error_kind`` / ``error_headline`` /
``error_hint`` and folds them into the human-readable ``message`` the UI renders,
while the raw ``stderr`` is preserved untouched in both the response and
``summary.json``.

**Observability + 0-row intraday (`L2.4`).** ``summary.json`` carries design §9's
clock block (tz-aware UTC, market-local, session, as-of), the stage scripts'
``freshness_summary`` and this layer's own ``observability.intraday_5m`` verdict --
merged, never overwritten.  A 5m universe with ZERO real rows on the as-of session
yields ``enabled=False`` plus a WARNING (case 11), and the affected symbols are
named inside ``freshness_summary.intraday_5m`` so "no intraday data" can never be
mistaken for "the intraday gates passed".

**One archive date key (`L2.4` / `L2.5`).** ``StorageManager.market_clock_date`` is
the only date-key resolver in the web trio; ``_assert_archive_keyed_by`` enforces
that the run directory really is keyed by the valuation session it writes into
``summary.json``.
"""

import json
import logging
import math
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

import pandas as pd

try:
    from common.universe import get_stock_name, is_placeholder_stock_name
except ImportError:
    try:
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
        from common.universe import get_stock_name, is_placeholder_stock_name
    except Exception:
        def get_stock_name(sym: str, default: Optional[str] = None) -> str:
            return default if default is not None else sym
        def is_placeholder_stock_name(name: object, symbol: object = None) -> bool:
            n = "" if name is None else str(name).strip()
            return n.lower() in ("custom", "universe", "none", "unknown", "nan", "") or (
                symbol is not None and n == str(symbol).strip()
            )

try:
    from .storage import (
        ENTRY_COST_BASIS_FIELD,
        ENTRY_COST_BASIS_SOURCE_DATE_FIELD,
        ENTRY_COST_BASIS_SOURCE_FIELD,
        ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        ENTRY_PRICE_APPROX_FIELD,
        ENTRY_PRICE_REFERENCE_FIELD,
        ENTRY_PRICES_FIELD,
        ENTRY_PRICES_INPUT_AT_FIELD,
        ENTRY_PRICES_SOURCE_DATE_FIELD,
        PHANTOM_REFERENCE_ENTRY,
        HoldingsInputMismatchError,
        LiveSeedBookMissingError,
        StorageManager,
        diff_holdings_input_vs_prev_post,
        diff_reference_book_vs_lifecycle,
        extract_lifecycle_states,
        format_holdings_input_mismatch,
        format_phantom_reference_entries,
        is_cash_symbol,
        is_instance_dir_name,
        parse_ticket_csv,
        post_holdings_from_ticket,
        strict_holdings_input_enabled,
    )
except (ImportError, ValueError):
    from storage import (
        ENTRY_COST_BASIS_FIELD,
        ENTRY_COST_BASIS_SOURCE_DATE_FIELD,
        ENTRY_COST_BASIS_SOURCE_FIELD,
        ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        ENTRY_PRICE_APPROX_FIELD,
        ENTRY_PRICE_REFERENCE_FIELD,
        ENTRY_PRICES_FIELD,
        ENTRY_PRICES_INPUT_AT_FIELD,
        ENTRY_PRICES_SOURCE_DATE_FIELD,
        PHANTOM_REFERENCE_ENTRY,
        HoldingsInputMismatchError,
        LiveSeedBookMissingError,
        StorageManager,
        diff_holdings_input_vs_prev_post,
        diff_reference_book_vs_lifecycle,
        extract_lifecycle_states,
        format_holdings_input_mismatch,
        format_phantom_reference_entries,
        is_cash_symbol,
        is_instance_dir_name,
        parse_ticket_csv,
        post_holdings_from_ticket,
        strict_holdings_input_enabled,
    )

try:
    from .valuation import MissingCashError, StalePriceError, compute_nav
except (ImportError, ValueError):
    # The web app imports this module by bare name after putting `web/livetrading` on
    # sys.path (`server.py` / `app.py`), so the package-relative form is not always valid.
    from valuation import MissingCashError, StalePriceError, compute_nav

# (LV2) The ticket envelope shape has one owner. Readers must use `ticket_order_rows`,
# writers `replace_ticket_orders`: every archived ticket is still a pre-LV2 bare list, and a
# reader that pattern-matches on `isinstance(payload, list)` sees "no ticket" for every run
# written after LV2.
try:
    from common.live_execution_timing import replace_ticket_orders, ticket_order_rows
except ImportError:  # pragma: no cover - repo root not importable
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
    from common.live_execution_timing import replace_ticket_orders, ticket_order_rows


# --------------------------------------------------------------------------- #
# (C6) Actionable failure classification for the child runner's stderr
# --------------------------------------------------------------------------- #
#: ``kind`` -> stdout-visible headline -> operator hint, in *match priority* order.
#:
#: The markers are the literal strings `common/cli_utils.py` (run-window gate /
#: as-of gate) and `common/freshness.py` (stale price) put in the exception message,
#: i.e. the last line of the child's traceback -- plus, since the LV11 family, the
#: class name and status vocabulary of `scripts/run_live_strategy.py`'s
#: `LiveGateDegradedError`, whose cause is fully determined but which used to be
#: archived as ``error_kind="unknown"``. They are matched as plain
#: substrings (never parsed as data) so a reworded message degrades to
#: ``error_kind="unknown"`` -- still showing the raw traceback -- instead of
#: mislabelling the failure.
_FAILURE_RULES: Tuple[Tuple[str, Tuple[str, ...], str, str], ...] = (
    (
        "run_window_gate",
        ("RunWindowError", "运行窗口门禁拒绝", "RUN WINDOW GATE REFUSED"),
        "运行窗口门禁拒绝：当前不在允许的实盘运行窗口内（盘中 / 开盘后 / 收盘后但日线尚未发布，默认拒绝生成工单）",
        "等到市场本地「当日收盘+日线发布宽限 → 次日开盘」窗口内再跑（A 股约 15:30 起至次日 "
        "09:30；若启用 5m 特征，建议 20:00 后再跑）；"
        "确需窗口外放行，请确认后在被调脚本上显式加 --allow-intraday（或 --no-strict-market-clock "
        "降级为警告）——窗口外工单只能使用上一已收盘交易日的价格。",
    ),
    (
        # (2026-11-04) `LiveGateDegradedError` is raised by Stage 2 BEFORE any order math
        # precisely when Stage 1 could not measure the gate NAV. Its cause is fully
        # determined, so archiving it under the generic "未识别出已知的门禁 / 行情原因"
        # headline hid a known, actionable refusal. Matched on the CLASS name first; the
        # status vocabulary (`DEGRADED_NAV_UNAVAILABLE` / `form_fallback_refused`) is the
        # same refusal when it arrives quoted inside another message.
        "gate_nav_unavailable",
        (
            "LiveGateDegradedError",
            "DEGRADED_NAV_UNAVAILABLE",
            "门禁净值不可用",
            "form_fallback_refused",
        ),
        "门禁净值不可用：Stage 1 未能取得盯市净值，熔断 / 回撤判定为 UNKNOWN，拒绝出票",
        "先恢复或预置本轮 nav_breakdown.json 再重跑 Stage 1（web 启动器会在拉起 Stage 1 前"
        "预置估值快照），随后重跑 Stage 2。确属新账户首次建仓、门禁确实无法评估时，只能由"
        "操作员勾选「人工覆盖净值」留痕放行（LIVETRADING_ALLOW_DEGRADED_GATE=1）——"
        "不得用表单值或上一轮快照替代盯市净值（缺失 ≠ 未触发）。",
    ),
    (
        "stale_prices",
        ("StalePriceError", "陈旧价格拒绝执行", "(STALE PRICE)"),
        "行情陈旧被拒：缓存里用于估值的最新 K 线不是目标估值日，拒绝在旧价上交易",
        "先把行情缓存同步到该交易日的收盘 bar（或换用正确的 --data-provider）再重跑；"
        "若确属数据源已知缺口的人工演练，可在被调脚本上显式加 --allow-stale-prices"
        "（工单对应行会被标记 price_stale=True）。",
    ),
    (
        "as_of_not_honourable",
        (
            "晚于市场时钟公布的最近已收盘交易日",
            "估值日必须是交易日",
            "的交易日 (calendar=",
            "--as-of-date 必须是 YYYY-MM-DD",
        ),
        "估值日被拒：该日期不是此市场的交易日，或其收盘价尚未收盘/尚未发布",
        "留空 as-of（由脚本按市场时钟解析最近已收盘交易日），或改传前一交易日；"
        "若是当日收盘价尚未发布，请等收盘 + 发布宽限之后再跑。",
    ),
    (
        "market_resolution",
        (
            "MixedMarketUniverseError",
            "UnknownSymbolMarketError",
            "无法从标的推断市场",
            "只包含现金/流动性代理标的",
        ),
        "市场无法确定：universe 跨市场或无法推断，实盘无法选择时区/节假日历",
        "把跨市场标的拆成两个组合，或在被调脚本上显式指定 --market {china,hk,us}。",
    ),
    (
        "holiday_calendar_unknown",
        ("HolidayCalendarCoverageError", "holiday calendar looks corrupt"),
        "节假日历不覆盖该年份/该市场：无法判断是否交易日（“日历未知”不等于“开市”）",
        "在 common/market_holidays.py 补齐该市场该年份的休市表后重跑。",
    ),
)

#: Trailing line of a Python traceback: ``pkg.module.SomeError: message``.
_ERROR_LINE_RE = re.compile(
    r"^(?:[A-Za-z_]\w*\.)*([A-Za-z_]\w*(?:Error|Exception))\s*:\s*(.*)$"
)

# NOTE (L2.4/L2.5): the cash-proxy exclusion that keeps ``BIL`` from voting on the
# market -- and therefore on the run-directory date key -- now lives in exactly one
# place, `storage.is_clock_cash_proxy`, used by `StorageManager.market_clock_markets`.
# Do not re-derive a second copy here: two drifting market inferences are how the
# run directory, the summary date and the quotes basis come apart again.


def _extract_error_line(stderr: str) -> str:
    """Last exception line of a traceback, verbatim (``""`` when there is none)."""
    lines = [ln.rstrip() for ln in (stderr or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        if _ERROR_LINE_RE.match(line.strip()):
            return line.strip()
    return lines[-1].strip() if lines else ""


def summarize_execution_failure(
    stderr: str,
    returncode: Optional[int] = None,
    label: str = "Execution",
) -> Dict[str, Any]:
    """Turn a child runner's ``stderr`` into an operator-actionable failure block.

    Returns a dict with ``error_kind`` / ``error_headline`` / ``error_hint`` /
    ``error_detail`` (the exception line, verbatim) / ``error_excerpt`` (last 8
    stderr lines) / ``error_message`` (the single human sentence the UI renders).

    Classification reads **only** ``stderr`` -- the runner prints the market-clock
    banner and the ``[STALE PRICE WARNING]`` list to stdout, and matching those would
    label a successful run as a refusal.  Nothing is swallowed: ``error_detail`` and
    ``error_excerpt`` are always the untouched original text, and callers still
    return the full ``stderr``.
    """
    stderr = stderr or ""
    detail = _extract_error_line(stderr)

    kind = "unknown"
    headline = ""
    hint = ""
    for rule_kind, markers, rule_headline, rule_hint in _FAILURE_RULES:
        if any(marker in stderr for marker in markers) or (
            detail and any(marker in detail for marker in markers)
        ):
            kind, headline, hint = rule_kind, rule_headline, rule_hint
            break

    if kind == "unknown":
        headline = "脚本执行失败，未识别出已知的门禁 / 行情原因"
        hint = (
            "展开 STDERR 查看完整回溯；门禁类拒绝通常会带 RunWindowError / "
            "StalePriceError / --as-of-date 字样。"
        )

    excerpt = "\n".join(
        [ln.rstrip() for ln in stderr.splitlines() if ln.strip()][-8:]
    )
    message = f"{label} 执行失败 (returncode={returncode})：{headline}"
    if detail:
        message += f"\n原因原文：{detail}"
    if hint:
        message += f"\n处理建议：{hint}"

    return {
        "error_kind": kind,
        "error_headline": headline,
        "error_hint": hint,
        "error_detail": detail,
        "error_excerpt": excerpt,
        "error_message": message,
    }


# --------------------------------------------------------------------------- #
# (L2.4, design §9 / §12 case 11) A 0-row 5m frame must never read as success
# --------------------------------------------------------------------------- #
#: The child runners' honest WARN marker (§9). Stage 2 prints it when the 5m
#: universe came back with zero real rows; Stage 1 additionally persists a
#: structured `intraday_5m_metrics` block inside `stage1_health_report.json`.
INTRADAY_5M_WARN_MARKER = "5m 日内特征不可用"


def _market_clock_module():
    """`common.market_clock`, with a repo-root sys.path retry (standalone web launch)."""
    try:
        import common.market_clock as market_clock
    except ImportError:  # pragma: no cover - repo root not importable yet
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
        import common.market_clock as market_clock
    return market_clock


def _preflight_module():
    """`scripts.live_preflight`, with a repo-root sys.path retry (standalone web launch).

    The VERSION contract (which triple a state may carry, and the `[STATE VERSION
    CLOBBERED]` diagnosis) has one owner, exactly like the `prior_state` resolver
    `storage.py` already imports from this module. Re-spelling the rules here is how the web
    layer and Stage 2 would drift apart.
    """
    try:
        import scripts.live_preflight as live_preflight
    except ImportError:  # pragma: no cover - repo root not importable yet
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
        import scripts.live_preflight as live_preflight
    return live_preflight


def summarize_intraday_5m_availability(
    universe_5m: Optional[Mapping[str, Any]] = None,
    as_of_date: Optional[str] = None,
    *,
    enabled_requested: bool = True,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """`enabled` for the 5m intraday layer: True only on REAL rows for `as_of_date`.

    `common/intraday_features.py` marks a frame it could not fill with
    ``df.attrs["intraday_5m_available"] = False``.  That marker is CONSUMED here --
    never re-derived by attempting another fetch -- and a frame carrying it stays
    "unavailable" even if a caller accidentally hands over non-empty rows.

    The count is of 5m ROWS on the as-of session: not symbols, not daily bars.
    That distinction is the 2026-10-22 defect -- Stage 2 printed
    "成功加载并聚合 5m 日内特征 (标的数: 20)" where the 20 was the DAILY symbol count
    while the 5m universe was empty, so every intraday gate silently passed on data
    that did not exist.  Zero rows therefore means `enabled=False` + a WARNING, and
    the returned block is what gets persisted for downstream readers.
    """
    rows = 0
    with_rows: List[str] = []
    unavailable: List[str] = []
    session = None
    if as_of_date:
        try:
            session = pd.Timestamp(as_of_date).normalize()
        except (TypeError, ValueError):
            session = None

    for sym, df in (universe_5m or {}).items():
        name = str(sym)
        if (
            df is None
            or bool(getattr(df, "empty", True))
            or getattr(df, "attrs", {}).get("intraday_5m_available") is False
        ):
            unavailable.append(name)
            continue
        if session is not None:
            try:
                n_on_session = int((pd.DatetimeIndex(df.index).normalize() == session).sum())
            except (TypeError, ValueError):
                n_on_session = 0
        else:
            n_on_session = int(len(df))
        rows += n_on_session
        (with_rows if n_on_session > 0 else unavailable).append(name)

    enabled = bool(enabled_requested) and rows > 0
    block: Dict[str, Any] = {
        "requested": bool(enabled_requested),
        "enabled": enabled,
        "rows_5m": rows,
        "as_of_date": as_of_date,
        "symbols_with_rows": sorted(with_rows),
        "symbols_unavailable": sorted(unavailable),
        "reason": reason,
    }
    if block["requested"] and not enabled:
        message = (
            f"[WARNING] 5m 日内特征不可用 (enabled=False)：as_of={as_of_date} 当日真实 5m 行数为 0"
            "（统计的是 5m 行数，不是标的数，也不是日线 bar 数）。"
        )
        if reason:
            message += f"原因：{reason}。"
        message += " 下游必须把日内 VWAP / Chan-5m 门槛视为 UNKNOWN/SKIPPED，绝不静默 PASS。"
        print(message)
        block["warning"] = message
    return block


def _coerce_utc_datetime(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp into a tz-aware UTC `datetime`, or ``None``.

    A NAIVE timestamp is rejected (``None``) rather than assumed to be UTC: the whole point
    of the freshness check below is to reject a block we cannot PROVE belongs to this round,
    and "which timezone was that?" is exactly that kind of unprovable. The child stamps
    tz-aware UTC, so this only ever fires on a foreign/hand-made block.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _normalize_child_intraday_5m_block(
    child_report: Optional[Mapping[str, Any]],
    as_of_date: Optional[str],
    round_started_at: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """Normalize a CHILD RUNNER's self-reported `observability.intraday_5m` block.

    Returns ``None`` when the block is ABSENT or STALE, so the caller falls through to the
    older sources. Four distinct cases must not be conflated:

    * ``None`` / empty / not a mapping / missing the `requested`+`enabled` pair
      -> "no usable self-report", fall through;
    * ``as_of_date`` present on the block and different from this round's session
      -> a block inherited from another round's `summary.json`, fall through;
    * ``round_started_at`` given and the block's own ``generated_at`` is BEFORE it (or is
      missing / unparseable / timezone-naive) -> a block left behind by an EARLIER same-day
      round in the SAME run directory, fall through. The netted run directory is fixed per
      matrix+date, so `as_of_date` alone can never separate two same-day rounds; this
      monotonic freshness rule is the only tie that can. FAIL CLOSED: an unstamped block is
      treated as stale, never as fresh;
    * ``requested=False`` -> a WELL-FORMED answer ("this round did not ask for 5m") and it
      is RESPECTED, never overridden by a stray stdout marker.

    The `enabled` invariant is enforced, not trusted: a block claiming `enabled=True` with
    zero measured rows becomes `enabled=False`, exactly like
    `summarize_intraday_5m_availability`.
    """
    if not isinstance(child_report, Mapping) or not child_report:
        return None
    if "requested" not in child_report or "enabled" not in child_report:
        return None
    reported_as_of = child_report.get("as_of_date")
    if reported_as_of and as_of_date and str(reported_as_of) != str(as_of_date):
        return None
    if round_started_at is not None:
        produced_at = _coerce_utc_datetime(child_report.get("generated_at"))
        started_at = _coerce_utc_datetime(round_started_at)
        # Our own caller always passes a tz-aware datetime; a value we cannot parse means we
        # cannot certify freshness either, so nothing is accepted.
        if produced_at is None or started_at is None or produced_at < started_at:
            return None

    requested = bool(child_report.get("requested"))
    try:
        rows = int(child_report.get("rows_5m") or 0)
    except (TypeError, ValueError):
        rows = 0
    block: Dict[str, Any] = {
        "requested": requested,
        "enabled": bool(child_report.get("enabled")) and requested and rows > 0,
        "rows_5m": rows,
        "as_of_date": reported_as_of if reported_as_of else as_of_date,
        "symbols_with_rows": sorted(str(s) for s in (child_report.get("symbols_with_rows") or [])),
        "symbols_unavailable": sorted(
            str(s) for s in (child_report.get("symbols_unavailable") or [])
        ),
        "reason": child_report.get("reason"),
        "source": str(child_report.get("source") or "child_self_report"),
    }
    if child_report.get("warning"):
        block["warning"] = str(child_report.get("warning"))
    return block


def extract_child_intraday_5m_block(summary: Any) -> Optional[Mapping[str, Any]]:
    """Extract `observability.intraday_5m` from a child round's `summary.json` payload."""
    if not isinstance(summary, Mapping):
        return None
    observability = summary.get("observability")
    if not isinstance(observability, Mapping):
        return None
    block = observability.get("intraday_5m")
    return block if isinstance(block, Mapping) and block else None


def reconcile_intraday_5m_observability(
    health_report: Optional[Mapping[str, Any]] = None,
    *,
    stdout: str = "",
    as_of_date: Optional[str] = None,
    child_report: Optional[Mapping[str, Any]] = None,
    round_started_at: Optional[Any] = None,
) -> Dict[str, Any]:
    """Persistable 5m-availability verdict for a run, derived from its artifacts.

    Priority (most specific first):
      1. THE CHILD'S OWN self-report (`child_report`, e.g. the netted runner's
         `observability.intraday_5m`) -- the only source that knows whether 5m was
         requested, loaded and usable for THIS round;
      2. THIS stage's own stdout marker -- the child's honest WARN;
      3. Stage 1's structured ``intraday_5m_metrics`` block.

    `child_report` defaults to ``None`` so the Stage-1/Stage-2 call sites are untouched
    (they resolve the same facts from their own stdout/report). Before D11 the matrix path
    could only ever produce ``source="stdout"`` or ``source="none"`` -- and a real block the
    child had already persisted was then HARD-OVERWRITTEN by `_apply_intraday_observability`,
    which is why the child's block has to win here or it would be unobservable.

    ``round_started_at`` (matrix netting only) makes the child block MONOTONICALLY fresh:
    a block whose own ``generated_at`` predates this round's start, or that carries no
    provable timestamp, is treated as absent. That is what prevents an EARLIER same-day
    round's block -- in the same, reused `multi_netted_<matrix>` directory -- from being
    read as the current round's self-report. Stage-1/Stage-2 call sites omit it, so their
    behaviour is unchanged.

    A report that says "requested, but nothing measured" is reconciled IN PLACE:
    ``enabled`` is forced to ``False`` and ``intraday_5m_available`` to ``False``,
    so a downstream reader can never see ``enabled=True`` on zero measured rows.
    """
    metrics: Optional[Mapping[str, Any]] = None
    if isinstance(health_report, Mapping):
        candidate = health_report.get("intraday_5m_metrics")
        if isinstance(candidate, Mapping):
            metrics = candidate

    child_block = _normalize_child_intraday_5m_block(
        child_report, as_of_date, round_started_at=round_started_at
    )

    if child_block is not None:
        block = child_block
    elif INTRADAY_5M_WARN_MARKER in (stdout or ""):
        block = summarize_intraday_5m_availability(
            None,
            as_of_date,
            enabled_requested=True,
            reason="子进程 stdout 报告 5m 日内特征不可用（当日 5m 行数为 0）",
        )
        block["source"] = "stdout"
    elif metrics is not None:
        requested = bool(metrics.get("enabled"))
        unavailable = (
            metrics.get("intraday_features_available") is False
            or metrics.get("available") is False
            or metrics.get("symbols_5m_available") == 0
            or metrics.get("symbols_measured") == 0
        )
        if requested and unavailable:
            block = summarize_intraday_5m_availability(
                None,
                as_of_date,
                enabled_requested=True,
                reason=str(metrics.get("unavailable_reason") or "stage1 报告显示无任何已测得的 5m 特征"),
            )
            block["source"] = "stage1_health_report.intraday_5m_metrics"
        else:
            block = {
                "requested": requested,
                "enabled": bool(requested and not unavailable),
                "rows_5m": None,  # not measured at this layer: the report counts symbols
                "as_of_date": as_of_date,
                "symbols_with_rows": [],
                "symbols_unavailable": [],
                "symbols_measured": metrics.get("symbols_measured"),
                "symbols_5m_available": metrics.get("symbols_5m_available"),
                "reason": metrics.get("unavailable_reason"),
                "source": "stage1_health_report.intraday_5m_metrics",
            }
    else:
        return {
            "requested": False,
            "enabled": False,
            "rows_5m": 0,
            "as_of_date": as_of_date,
            "symbols_with_rows": [],
            "symbols_unavailable": [],
            "reason": "本次运行未请求 / 未产出 5m 日内特征",
            "source": "none",
        }

    missing = metrics.get("symbols_missing_features") if metrics is not None else None
    if isinstance(missing, (list, tuple)):
        block["symbols_unavailable"] = sorted(str(s) for s in missing)

    if isinstance(metrics, dict) and not block["enabled"]:
        # Readers of stage1_health_report.json must not see enabled=True next to
        # "nothing measured": the raw block is normalized, not just annotated.
        metrics["enabled"] = False
        metrics["intraday_5m_available"] = False
        metrics["rows_5m"] = block["rows_5m"]

    return block


# --------------------------------------------------------------------------- #
# Dividend-aware NAV valuation (web/livetrading/valuation.py) into Stage 2
# --------------------------------------------------------------------------- #
# WHY THIS BLOCK EXISTS
# ---------------------
# Stage 2 used to be handed `--portfolio-value <the operator's form field>` verbatim, i.e.
# a NAV nobody had checked against the book.  `valuation.compute_nav` now marks the
# submitted shares dividend-inclusively (`shares x raw_close x factor_ratio`) and THAT
# number is what the child receives.  Three consequences are load-bearing:
#
#   1. `--portfolio-value` in the child's argv is no longer the form value.  The subprocess
#      contract is unchanged (same flag), only its producer moved.
#   2. A failure is a REFUSAL by default.  Silently falling back to the form value would
#      reintroduce exactly the defect this engine removes (a NAV that ignores dividends /
#      holds a stale price), so falling back needs an explicit `LIVETRADING_ALLOW_NAV_FALLBACK`
#      opt-in that logs an ERROR and is recorded as `nav_source="fallback_input"`.
#   3. `cache_uninitialized` and `stale_price` are DIFFERENT failures with different fixes.
#      An empty/uninitialised cache (the operator deleted `data/cache.duckdb`) otherwise
#      surfaces as "no price at all for X" -- which reads like a stale-market problem and
#      sends the operator to look at the wrong thing.  `cache_structure_reason` probes the
#      tables/row counts so the message names the actual cure (a Stage-1 data refresh).
NAV_FALLBACK_ENV = "LIVETRADING_ALLOW_NAV_FALLBACK"

#: (LV11) The operator's acknowledgement that Stage 1's circuit breaker could NOT be evaluated
#: and Stage 2 may proceed anyway. This is the SAME contract as
#: `scripts/run_live_strategy.py::ALLOW_DEGRADED_GATE_ENV` -- the web layer is the only thing
#: that ever SETS it (never the operator's shell, never a default), and it sets it for exactly
#: one run, the one whose operator asserted "人工覆盖净值" (`nav_override=True`).
#:
#: The two spellings are pinned equal by
#: `pipeline/tests/test_stage1_nav_prestaging.py::test_the_gate_ack_env_has_one_spelling`, so a
#: rename on either side fails a test instead of silently disconnecting the escape hatch.
ALLOW_DEGRADED_GATE_ENV = "LIVETRADING_ALLOW_DEGRADED_GATE"

#: Row-level mark, one entry per symbol.  NEVER folded into `summary.json` (which stays a
#: top-level digest): a 20-symbol book would otherwise bloat every summary by 20 blocks.
#:
#: (D8, 2026-11-11) ONE FILE PER STAGE. `nav_breakdown.json` is the GATE snapshot: the
#: web layer pre-stages it before Stage 1 launches (`run_health_check`, LV11) and Stage 1
#: reads exactly that file (`--nav-breakdown-file`), so the archived file IS what the
#: breaker was shown. Stage 2's own deploy-time mark goes to
#: `nav_breakdown.stage2.json` instead of overwriting it: the old single-path write meant
#: the gate could decide on `nav_effective = 197,899.90` (equity 172,303.00 + archive cash
#: 25,596.90) while the archive kept Stage 2's `197,899.60` (form cash 25,596.60), a 0.30
#: difference that made the stored gate input unreconstructable (2026-11-09/204716).
NAV_BREAKDOWN_FILENAME = "nav_breakdown.json"
#: (D8) Stage 2's OWN deploy-time mark -- the number its `--portfolio-value` was built
#: from. Written alongside, NEVER over `NAV_BREAKDOWN_FILENAME`.
NAV_BREAKDOWN_STAGE2_FILENAME = "nav_breakdown.stage2.json"

#: (P1-1, 2026-11-12) `--intraday-publish-after HH:MM` -- the R1/§9 second availability axis
#: on TOP of `--allow-intraday`: it says when the as-of session's 5m bars are assumed
#: published, so a not-yet-published layer is `pending_publication` (wait) instead of
#: `missing` (sync defect). Both children define it with their own 20:00 default
#: (`scripts/check_live_portfolio_health.py`, `scripts/run_live_strategy.py`), so the web
#: layer forwards it ONLY when the operator typed one -- an absent value must leave argv
#: byte-identical to the pre-P1-1 shape rather than pinning a second default here.
INTRADAY_PUBLISH_AFTER_FLAG = "--intraday-publish-after"

#: Strict `HH:MM`, 00:00-23:59. One digit-hour ("9:30") is REJECTED on purpose: the child
#: parses it with `datetime.strptime(..., "%H:%M")`-style logic in places and a silently
#: different spelling would make the gate and the deploy disagree about the same session.
_INTRADAY_PUBLISH_AFTER_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def normalize_intraday_publish_after(value: Optional[str]) -> Optional[str]:
    """`HH:MM` (00:00-23:59) or ``None``; raises ``ValueError`` on anything else.

    Absent / blank / whitespace-only all mean "not supplied" -> ``None`` -> the flag is
    never appended, i.e. the child keeps its documented 20:00 default. A malformed value
    is a REFUSAL (the route maps it to HTTP 400), never a silent drop: silently ignoring
    it is the exact failure mode that made the web form's 现金余额 unreachable, and here it
    would leave the operator believing the 5m layer is being judged at, say, 21:30 while
    the gate still used 20:00.
    """
    if value is None:
        return None
    text = str(value).strip()
    if text == "":
        return None
    if not _INTRADAY_PUBLISH_AFTER_RE.match(text):
        raise ValueError(
            f"{INTRADAY_PUBLISH_AFTER_FLAG} 只接受 HH:MM（00:00–23:59）格式，收到 {value!r}；"
            "留空表示沿用子进程默认的 20:00"
        )
    return text

#: (P1-3, 2026-11-12) Provenance of `cash_as_of` -- WHERE the cash leg's timebase came
#: from, so a reader never has to guess. Exactly these four:
#:   * ``operator_form``      -- the form's 现金余额 for THIS session (``cash_as_of=val_date``);
#:   * ``operator_override``  -- the operator pinned the NAV (`nav_override=True`);
#:   * ``archive_residual``   -- the previous round's measured residual, carrying THAT
#:                              round's own `cash_as_of` (`_archived_cash_for`);
#:   * ``missing``            -- no cash input at all; whatever stamp ends up on disk came
#:                              from the engine's mark, not from an operator/archive value.
#: The parked-cash leg is NOT a 5th value: `cash_source="bil_fallback"` already says the
#: engine valued BIL / 511880, and duplicating it here would give one situation two labels.
CASH_AS_OF_SOURCE_OPERATOR_FORM = "operator_form"
CASH_AS_OF_SOURCE_OPERATOR_OVERRIDE = "operator_override"
CASH_AS_OF_SOURCE_ARCHIVE_RESIDUAL = "archive_residual"
CASH_AS_OF_SOURCE_MISSING = "missing"

#: (P1-3) WARNING ONLY, never a refusal: this round's cash leg is numerically identical to
#: the previous archived round's residual. On a genuine fill the residual moves; an
#: identical number is much more often a copied/stale entry (or the residual being recycled
#: unchanged), and the operator should see that before the order ticket is built. The
#: archive decides nothing on it.
CASH_AS_OF_WARNING_IDENTICAL = "identical_to_previous_round_residual"

# --------------------------------------------------------------------------- #
# (D6', 2026-11-30) Cost-basis HEALTH CHECK thresholds -- warn-only, read-only
# --------------------------------------------------------------------------- #
#: Relative distance between the operator's weighted cost and the latest close at which
#: `cost_basis_outlier` is reported. WARN-ONLY: nothing is re-sized or re-baselined off it.
COST_BASIS_OUTLIER_THRESHOLD = 0.40
#: Relative difference (%) under which a previous `entry_prices` reference and this round's
#: `entry_cost_basis` are "the same basis" (percentage rounding must not read as a switch).
COST_BASIS_RESET_THRESHOLD_PCT = 0.1
#: Degradation reasons inside the health blocks. `checked=False` + one of these says
#: "this could not be measured", which must never be read as "measured and clean".
COST_BASIS_UNCHECKED_PRICE = "price_unavailable"
COST_BASIS_UNCHECKED_DATE = "date_unavailable"

#: Machine-readable failure classes.  They are written into `nav_warnings` (prefixed as
#: `reason=<class>: ...`) and into the refusal text, so the two failure families below can
#: never be conflated by a reader or by a future log-grep.
NAV_REASON_CACHE_UNINITIALIZED = "cache_uninitialized"
NAV_REASON_STALE_PRICE = "stale_price"
NAV_REASON_MISSING_CASH = "missing_cash"
NAV_REASON_ADJUST_BASIS = "adjust_basis"
NAV_REASON_INPUT = "input_error"
NAV_REASON_OTHER = "valuation_error"

#: (headline, operator hint) per failure class.  The cache class deliberately does NOT
#: mention staleness: the cure is a data refresh, not "wait for the close".
_NAV_REASON_TEXT: Dict[str, Tuple[str, str]] = {
    NAV_REASON_CACHE_UNINITIALIZED: (
        "缓存库为空或未初始化（不是行情过期）",
        "请先执行 Stage-1 数据刷新，把 ohlcv_bars / adjust_factors 补齐后重跑："
        "scripts/check_live_portfolio_health.py（其前置行情刷新）或 "
        "scripts/sync_china_5m_and_indices.py；若 adjust_factors 表缺失，还需要因子写入/重建脚本。"
        "本次确需按人工净值部署时，在表单勾选「人工覆盖净值」，"
        f"或设置 {NAV_FALLBACK_ENV}=1 显式回退（会记录一条 ERROR 日志）。",
    ),
    NAV_REASON_STALE_PRICE: (
        "行情陈旧或该标的缺当日 bar",
        "先把行情缓存同步到本次估值日（或换用正确的 --data-provider）再重跑；"
        f"确属数据源已知缺口的人工演练，可设置 {NAV_FALLBACK_ENV}=1 回退表单净值"
        "（会记录一条 ERROR），或在表单勾选「人工覆盖净值」。",
    ),
    NAV_REASON_MISSING_CASH: (
        "现金余额无法确定",
        "在持仓表单填写「现金余额」（留空才回退 BIL / 511880 的市值）；"
        "账户里没有任何停放现金标的时必须显式填写，否则 NAV 只是一个残差猜测。",
    ),
    NAV_REASON_ADJUST_BASIS: (
        "缓存价格口径（basis）未声明或无法派生",
        "运行 scripts/migrate_adjust_basis.py 为缓存声明价格口径后重跑；"
        "按错误的口径估值是百分比级的价格错误，不能降级为警告。",
    ),
    NAV_REASON_INPUT: (
        "持仓输入无法解析",
        "检查持仓股数（必须是整数、非负）与现金金额（不得为负）；"
        "表单里的权重列不会被当作股数。",
    ),
    NAV_REASON_OTHER: (
        "净值估值失败",
        "展开 STDERR / 服务端日志查看完整回溯后重试。",
    ),
}

_NAV_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "y", "t"})


# --------------------------------------------------------------------------- #
# (L2.62) Same-day run instances: `summary.json` must not accumulate across rounds
# --------------------------------------------------------------------------- #
#: Cross-round summary inheritance whitelist -- INTENTIONALLY EMPTY.
#:
#: Forensic origin: `2026-10-27/summary.json` simultaneously carried
#: `deploy_status="SUCCESS"` AND `error_detail="KeyboardInterrupt"`, with a
#: `deploy_stdout` (UTC 03:06) older than the `health_stdout` (UTC 04:31). Two rounds had
#: merged into one file, so "did the 04:31 run deploy?" had no single answer. Every field
#: named in that audit -- `deploy_status` / `deploy_stdout` / `health_stdout` / `nav_*` /
#: `trades_count` / `error_*` -- must therefore NEVER survive into another round's summary.
#:
#: The layout fix (one directory per round) makes inheritance structurally impossible for
#: a genuinely new instance. `de_merge_run_summary` below is the second line of defence for
#: the one case where a directory IS reused (same-second idempotent allocation, or
#: `LIVETRADING_RUN_INSTANCE_SPLIT=0`). If inheritance is ever needed, add the field here
#: AND record `inherited_from` + `inherited_fields` in the summary.
SUMMARY_INHERITANCE_WHITELIST: Tuple[str, ...] = ()


def de_merge_run_summary(
    pre_summary: Optional[Mapping[str, Any]],
    post_summary: Optional[Mapping[str, Any]],
    owned_keys: Optional[Any],
) -> Tuple[Dict[str, Any], List[str]]:
    """Drop fields that leaked in from a PREVIOUS round's `summary.json`.

    ``pre_summary`` is what the directory contained BEFORE this round started, so any key
    in it that this round did not re-derive (``owned_keys``) and that is absent from
    :data:`SUMMARY_INHERITANCE_WHITELIST` is a cross-round leftover.  Returns
    ``(cleaned_summary, dropped_keys)``; pure, so it is unit-testable offline.

    A genuinely new instance directory has an empty ``pre_summary``, making this a no-op --
    exactly the "starts from an empty dict" contract, enforced rather than assumed.
    """
    post: Dict[str, Any] = dict(post_summary or {})
    pre = dict(pre_summary or {})
    if not pre:
        return post, []
    owned = set(owned_keys or ())
    dropped: List[str] = []
    for key in list(post):
        if key in owned or key in SUMMARY_INHERITANCE_WHITELIST:
            continue
        if key in pre:
            dropped.append(key)
            post.pop(key)
    return post, sorted(dropped)


#: (L2.62) Stage-1's gate artifact, and the fields inside it a Stage-2 ticket obeys.
#:
#: A Stage-2 round that has to inherit a report from an EARLIER instance of the same
#: session records `inherited_fields` = this tuple minus what the report lacks. It is
#: derived from the report file that was ACTUALLY handed to the child -- never copied out
#: of a previous round's `summary.json`, which is exactly the merge the de-merge defends
#: against.
STAGE1_HEALTH_REPORT_FILENAME = "stage1_health_report.json"
STAGE1_GATE_FIELDS: Tuple[str, ...] = (
    "directive",
    "gate_code",
    "linear_equity_scale",
    "intraday_buy_scale",
    "circuit_breaker_tier",
    "freeze_remaining_bars",
    "market_macro",
    "breadth",
    "thrust",
    "thrust_active",
    "breadth_thrust_10d",
    "portfolio_health",
)
#: (L2.62) Summary keys proving a directory's round really RAN Stage 1. Used to decide
#: whether a missing gate report is a hard precondition failure (Stage 1 ran, its report
#: is unreachable -> refuse) or merely "Stage 1 was never invoked for this session"
#: (pre-L2.62 behaviour, warned about rather than silently upgraded to a new default).
STAGE1_EVIDENCE_SUMMARY_KEYS: Tuple[str, ...] = (
    "health_status",
    "health_returncode",
    "health_report_source",
)


# --------------------------------------------------------------------------- #
# (2026-11-15 incident) A Stage-1 child must be BOUNDED and its partial output
# must survive the bound -- an invisible infinite wait is the defect
# --------------------------------------------------------------------------- #
#: Wall-clock budget for ONE Stage-1 child launch (``run_health_check``).
#:
#: WHY THIS EXISTS. The launch used to be ``subprocess.run(capture_output=True)`` with NO
#: ``timeout=`` -- and ``proc.stdout`` was only read after the child exited.  So a slow child
#: was unbounded AND invisible.  On 2026-11-15 a real Stage-1 run was still *progressing*
#: after 30+ minutes (py-spy on the live PID showed it advancing) while the operator saw
#: zero output, read the station as hung, and had no way to abort the round.  A bound turns
#: that into a REPORTED outcome (`health_status="TIMEOUT"` + the partial output the child
#: had produced) instead of an unbounded, silent wait.
#:
#: WHY 60 MINUTES (not 30). The observed honest duration exceeded 30 minutes because of a
#: KNOWN data-path problem (provider refresh latency) that is being fixed separately, so a
#: 30-minute bound would kill legitimate runs and fabricate a gate failure -- strictly worse
#: than the defect.  60 minutes is ~2x the worst observed honest run: generous enough that
#: only a genuinely wedged child reaches it, tight enough that the operator is not left
#: waiting indefinitely.
#:
#: `LIVETRADING_STAGE1_TIMEOUT_SECONDS` overrides it (the repo's `LIVETRADING_*` convention,
#: same as `LIVETRADING_STRICT_SEED_BOOK`).  ``0`` / negative disables the bound (documented
#: escape hatch for an operator who KNOWS a round needs longer, logged every time).
#: An unparsable value falls back to the default with a WARNING instead of silently removing
#: the safety net -- "a typo disables the guard" is how the original defect comes back.
STAGE1_TIMEOUT_ENV = "LIVETRADING_STAGE1_TIMEOUT_SECONDS"
STAGE1_DEFAULT_TIMEOUT_SECONDS: float = 60.0 * 60.0

#: `error_kind` / machine-readable token of the bounded-launch outcome.  A DISTINCT state on
#: purpose: this round was neither gated (`health_status="SUCCESS"`) nor refused by a gate
#: (the classified `run_window` / `stale_price` / `as_of` kinds) -- the child never finished.
#: The HTTP `status` stays ``"error"`` because that is the ONLY branch the dashboard renders
#: as a failure (`static/js/app.js`: `if (data.status === "error") throw`); a novel status
#: value would be toasted as a SUCCESS, i.e. the "silent success" this fix must not produce.
STAGE1_TIMEOUT_ERROR_KIND = "stage1_timeout"


def resolve_stage1_timeout_seconds() -> Optional[float]:
    """Seconds to allow ONE Stage-1 child, or ``None`` for "unbounded" (explicit opt-out).

    Read at CALL time (never cached at import) so an operator can change the budget for the
    next round without restarting the station, and so tests can drive it with ``monkeypatch``.
    """
    raw = os.environ.get(STAGE1_TIMEOUT_ENV)
    if raw is None or str(raw).strip() == "":
        return STAGE1_DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        logging.warning(
            "[stage1-timeout] %s=%r 无法解析为秒数，回退默认上限 %.0fs",
            STAGE1_TIMEOUT_ENV,
            raw,
            STAGE1_DEFAULT_TIMEOUT_SECONDS,
        )
        return STAGE1_DEFAULT_TIMEOUT_SECONDS
    if value <= 0:
        # Deliberate opt-out, but never silent: an unbounded round must be visible in the
        # log, otherwise "no timeout" and "a timeout nobody can see" look the same.
        logging.warning(
            "[stage1-timeout] %s=%r <= 0：本次 Stage 1 不设超时上限（显式关闭）",
            STAGE1_TIMEOUT_ENV,
            raw,
        )
        return None
    return value


def _timeout_partial_text(value: Any) -> str:
    """Text a killed child had produced, whatever ``TimeoutExpired`` handed back.

    ``text=True`` normally means ``str``, but bytes (or ``None``) are still possible.  The
    whole point of keeping partial output is that the operator sees how far the child got,
    so this must never raise.
    """
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


class Stage1HealthReportMissingError(RuntimeError):
    """Refusal to deploy because this session's Stage-1 gate report cannot be found.

    Subclasses ``RuntimeError`` for the same reason as ``NavValuationError``: ``server.py``
    maps it to HTTP 500 with the whole message as ``detail``, so the operator reads the
    refusal plus the one command that fixes it instead of receiving a ticket that was
    produced with the macro gate / circuit breaker silently switched off.
    """


def _env_truthy(name: str) -> bool:
    """Same truthy set as `storage._truthy_env`, so every `LIVETRADING_*` knob reads alike."""
    return str(os.environ.get(name, "")).strip().lower() in _NAV_TRUE_VALUES


def nav_fallback_allowed() -> bool:
    """Opt-in degradation: on valuation failure, deploy anyway with the form-provided NAV.

    Off by default.  When on, the failure is logged at ERROR level and the result is tagged
    ``nav_source="fallback_input"`` so a later reader cannot mistake it for a computed mark.
    """
    return _env_truthy(NAV_FALLBACK_ENV)


class NavValuationError(RuntimeError):
    """Refusal to deploy because the book could not be marked honestly.

    Subclasses ``RuntimeError`` because that is what `server.py` maps to HTTP 500 +
    ``detail`` -- the same convention as ``storage.HoldingsInputMismatchError`` -- so the
    operator receives the WHOLE refusal (class + cause + the command that fixes it)
    instead of a bare ``Execution failed with code N``.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        detail: str = "",
        nav_warnings: Optional[List[str]] = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.detail = detail
        self.nav_warnings = list(nav_warnings or [])


def _shares_book(holdings: Optional[Mapping[str, Any]]) -> Dict[str, int]:
    """``symbol -> integer shares`` for the valuation engine.

    The web payload is polymorphic (JSON numbers, numeric strings, ``{shares: n}`` row
    dicts, weight-only rows).  ``compute_nav`` accepts ONLY ints and raises on anything
    else, so coercion happens here -- and weight-only rows (no share count) are dropped
    rather than valued as if the weight were a share count.
    """
    book: Dict[str, int] = {}
    for raw_symbol, raw_value in (holdings or {}).items():
        symbol = str(raw_symbol or "").strip().upper()
        if not symbol:
            continue
        if isinstance(raw_value, Mapping):
            raw_value = raw_value.get("shares", raw_value.get("share", raw_value.get("quantity")))
        try:
            shares_f = float(raw_value)
        except (TypeError, ValueError):
            continue
        if shares_f != shares_f or shares_f in (float("inf"), float("-inf")):
            continue
        if shares_f == 0:
            continue
        book[symbol] = int(shares_f)
    return book


def open_live_valuation_cache(cache_dir: Optional[str]):
    """Read-ONLY ``DuckDBCache`` over the live OHLCV cache directory.

    PATH RESOLUTION -- deliberately not re-implemented here:
      * the DIRECTORY is `StorageManager.cache_dir` (env ``LIVETRADING_CACHE_DIR`` >
        ``web/livetrading/data/settings.local.json`` key ``cache_dir`` > dynamic default
        ``<repo_root>/data``), i.e. the exact value already handed to the child as
        ``--cache-dir`` (and the same default as `common/cli_utils.shared_data_dir`);
      * the FILE NAME is resolved by `DuckDBCache.__init__` itself
        (``common/duckdb_cache.py:1104-1108``: a directory becomes
        ``<dir>/cache.duckdb``).  Nothing here hardcodes ``cache.duckdb``.

    WHY READ-ONLY: a writable `DuckDBCache.__init__` CREATES the database and its tables
    (`_init_tables`, ``duckdb_cache.py:1159``).  After the live cache was deleted, a
    writable open would silently leave a fresh EMPTY cache behind and then report "no
    price at all" for every holding -- an uninitialised cache masquerading as stale
    prices, plus a brand-new file the operator never asked for.  Read-only raises
    ``FileNotFoundError`` instead (``duckdb_cache.py:1116``), which
    `ExecutionService._valuation_cache` classifies as ``cache_uninitialized``.
    """
    if not cache_dir:
        raise FileNotFoundError("cache_dir is not configured")
    from common.duckdb_cache import DuckDBCache

    return DuckDBCache(db_path=str(cache_dir), read_only=True)


def refresh_held_book_daily_bars(
    cache_dir: Optional[str],
    symbols: Sequence[str],
    *,
    as_of: str,
    market: str = "china",
    data_provider: Optional[str] = None,
) -> Dict[str, Any]:
    """Patch the HELD BOOK's daily bars up to ``as_of`` (LV11b, 2026-11-04).

    WHY THIS EXISTS -- THE 2026-11-04 TWO-RUN DEFECT
    -----------------------------------------------
    The LV11 preset is the FIRST thing in a round to read the cache, but the only data
    refresh lived in the Stage-1 CHILD, which starts later.  On the first run of every new
    ``as_of`` date the cache therefore still ended at the PREVIOUS session: `compute_nav`
    fail-fasted (`StalePriceError: ... last stored bar is <as_of - 1>`), no snapshot was
    written, the gate degraded (`SNAPSHOT_NOT_YET_WRITTEN` -> `DEGRADED_NAV_UNAVAILABLE`)
    and Stage 2 refused with `LiveGateDegradedError`.  The run 4 minutes later -- the
    child's refresh having landed in between -- succeeded.  "First run of a new session
    always fails, second always succeeds" was structural, not market data.

    WHAT IT IS, AND IS NOT
    ----------------------
    * It calls the SAME primitive the child uses (`scripts.sync_china_5m_and_indices.
      patch_equity_daily_bars`) on the HELD-BOOK symbols only -- the exact set the preset
      is about to mark.  No bar-patching is re-implemented here.
    * It is ADDITIVE, never a replacement: the child keeps its own UNIVERSE-WIDE refresh
      (symbols this book does not hold still feed the gate's breadth / index inputs), so
      `--no-refresh-data` is deliberately NOT passed to it.
    * It does NOT remove the stale check.  A symbol that genuinely has no ``as_of`` bar
      even after this call (suspended / delisted / provider gap) still makes `compute_nav`
      raise, still skips the pin, and still degrades the gate.  This function exists to
      delete the SPURIOUS stale read, never to launder a real one.

    SKIPS (each returns a machine-readable ``reason``; nothing is guessed)
    ---------------------------------------------------------------------
    ``empty_book`` / ``synthetic_or_no_cache`` (the repo's 100% offline rule, same test as
    the child's `refresh_stage1_data`) / ``market_not_patched`` (the primitive above is
    China-only, exactly as in the child) / ``cache_dir_unconfigured`` / ``cache_missing``.

    ``cache_missing`` NEVER CREATES THE FILE.  A writable `DuckDBCache.__init__` would
    `makedirs` + `_init_tables`, i.e. leave a brand-new EMPTY cache behind -- the same
    hazard `open_live_valuation_cache`'s read-only open and the child's
    `allow_create_cache=False` refusal exist to prevent.  The gate therefore IS a read-only
    open of that same owner (`open_live_valuation_cache`), which both proves the file exists
    and resolves its path (`DuckDBCache.__init__`'s "directory -> <dir>/cache.duckdb" rule)
    before any writable handle is constructed -- no second copy of the resolution rule.

    Returns ``{"status": "completed"|"skipped", "reason", "symbols", "cache_file",
    "fetch_errors", "strict_namespace", "per_namespace"}``; ``fetch_errors`` is the primitive's own
    per-symbol ``"<provider>: Type: msg"`` map (an empty dict on a clean run), carried through so the
    caller can say WHY a symbol stayed stale instead of only that it did. ``per_namespace`` is LV19's
    machine-readable ``{provider -> skipped|patched|failed}`` trace (read back from the cache, not
    from the primitive's return value -- that shape is frozen), and ``strict_namespace`` is the
    resolved provider key the zero-day tolerance was applied to (empty when nothing resolved).
    """
    syms = sorted({str(s).strip().upper() for s in (symbols or []) if str(s or "").strip()})
    summary: Dict[str, Any] = {
        "status": "skipped",
        "reason": None,
        "symbols": syms,
        "cache_file": None,
        "fetch_errors": {},
        "strict_namespace": None,
        "per_namespace": {},
    }
    if not syms:
        summary["reason"] = "empty_book"
        return summary
    if str(data_provider or "").strip().lower() in ("synthetic", "csv"):
        # Same short-circuit as the child: synthetic/csv bars are generated on read and
        # are never cached, so there is nothing to patch (and nothing to reach a network for).
        summary["reason"] = "synthetic_or_no_cache"
        return summary
    if str(market or "").strip().lower() != "china":
        # `patch_equity_daily_bars` speaks BaoStock/EastMoney only; the child gates its
        # refresh on `market == "china"` for the same reason.
        summary["reason"] = f"market_not_patched:{market}"
        return summary
    if not cache_dir:
        summary["reason"] = "cache_dir_unconfigured"
        return summary

    # EXISTENCE GATE + PATH RESOLUTION -- ONE OWNER, NOT A THIRD COPY.
    # `open_live_valuation_cache` is this layer's single "cache_dir -> live cache handle"
    # entry point, and it deliberately delegates the FILE NAME to `DuckDBCache.__init__`
    # (`common/duckdb_cache.py`: a directory becomes `<dir>/cache.duckdb`, a `.duckdb`/`.db`
    # path is itself). Re-deriving `endswith(".duckdb") or os.path.isdir(...)` here -- as the
    # child's `refresh_stage1_data` does for its own REFUSAL contract, and
    # `scripts/run_batch_backtest.py` for its own -- would add a third, silently-drifting
    # copy of that rule. The read-only open both proves the file EXISTS (a writable
    # `DuckDBCache.__init__` would `makedirs` + `_init_tables` and leave an EMPTY cache
    # behind -- the hazard `allow_create_cache=False`/read-only exist to prevent) and yields
    # the already-resolved path, which is what the writable handle below is opened on.
    # `FileNotFoundError` is the documented "not initialised" signal; anything else
    # propagates and is handled as a refresh failure by the caller (log + preset continues).
    try:
        probe = open_live_valuation_cache(str(cache_dir))
    except FileNotFoundError:
        summary["reason"] = "cache_missing"
        return summary

    db_file = str(probe.db_path)
    summary["cache_file"] = db_file

    from common.duckdb_cache import DuckDBCache

    try:
        from scripts.sync_china_5m_and_indices import patch_equity_daily_bars
    except ImportError as exc:  # pragma: no cover - repo root not importable
        summary["reason"] = f"import_failed:{type(exc).__name__}"
        summary["error"] = str(exc)
        return summary

    cache = DuckDBCache(db_path=db_file)
    # LV19 §1 (freeze doc `docs/lv19_freshness_contract.md`): the STRICT namespace is the one the
    # valuation read is about to demand the exact `as_of` bar from -- i.e. the station's own
    # configured provider, mapped onto the key the cache actually stores through
    # `resolve_provider_key` (`fuyao` -> `FuyaoDataProvider`). NEVER a literal here: the two write
    # namespaces are hardcoded in the primitive, and the read side is configured, so this is the
    # single place where the two are reconciled.
    # DISCLOSED LIMIT: a provider name that resolves to no stored key (a typo, or a cache that has
    # never held bars from it) yields an empty strict namespace -- the 2-day tolerance then applies
    # to every write namespace, exactly as before LV19. It is NOT silent: `resolve_provider_key`
    # logs a WARNING and the resolved value is echoed in `summary["strict_namespace"]` / the log.
    strict_namespace = cache.resolve_provider_key(str(data_provider or "").strip())
    summary["strict_namespace"] = strict_namespace
    fetch_errors = patch_equity_daily_bars(
        cache,
        syms,
        end=as_of,
        strict_namespaces=(strict_namespace,) if strict_namespace else (),
    ) or {}
    summary["status"] = "completed"
    summary["fetch_errors"] = dict(fetch_errors)
    # LV19 §4: the primitive's return shape is frozen (`fetch_errors` keeps its meaning), so the
    # per-namespace trace (`skipped` / `patched` / `failed`) comes back through the cache channel.
    trace_reader = getattr(cache, "namespace_trace", None)
    summary["per_namespace"] = dict(trace_reader()) if callable(trace_reader) else {}
    return summary


def cache_structure_reason(cache: Any) -> Optional[str]:
    """``None`` when the cache looks initialised, else a machine-readable reason.

    ROW-COUNT PROBE, not exception sniffing: `query_bars`/`query_adjust_factors` return an
    EMPTY frame for an unknown symbol on a healthy cache and raise a duckdb
    ``CatalogException`` on a cache whose tables were never created, so the failure cannot
    be told apart from "this symbol has no data" at that layer.  Counting rows in
    ``ohlcv_bars`` / ``adjust_factors`` distinguishes the two:
      * table missing  -> ``<table>_table_missing`` (the live cache predates the table, or
                          is a brand-new empty database);
      * table empty    -> ``<table>_empty`` (initialised schema, zero history).
    Both mean "Stage-1 data refresh needed", never "stale price".

    ``adjust_factors`` is required because the default ``dividend_mode="total_return"``
    cannot be honoured without it: the engine would degrade to RAW marking (dividends
    excluded) one symbol at a time, which is the very defect `valuation.py` exists to fix.

    A duck-typed cache without ``_get_connection`` (fakes used by `test_portfolio_valuation`)
    is treated as healthy -- there is nothing structural to probe.
    """
    get_con = getattr(cache, "_get_connection", None)
    if get_con is None:
        return None
    # No public row-count API exists on DuckDBCache; this read-only handle is the same one
    # its own query methods use, and it never writes.
    con = get_con(read_only=True)
    try:
        for table in ("ohlcv_bars", "adjust_factors"):
            try:
                row = con.execute(f"SELECT count(*) FROM {table}").fetchone()
            except Exception:
                return f"{table}_table_missing"
            count = int(row[0]) if row and row[0] is not None else 0
            if count <= 0:
                return f"{table}_empty"
    finally:
        try:
            if not getattr(cache, "is_memory", False):
                con.close()
        except Exception:
            pass
    return None


# --------------------------------------------------------------------------- #
# (2026-10-30) Strict seed book: a live deploy may never size from an empty book
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (defect this knob defaults ON to prevent):
#   Until 2026-10-30 both deploy paths ended their holdings resolution with a read of the
#   web `data/current_holdings.json` GLOBAL copy (via `get_holdings()`'s last fallback).
#   That file was the third copy of the book next to the per-run archive, so whenever it
#   lagged the archive it RESURRECTED lots the archive said had already been sold --
#   the 2026-10-30 incident where 600584.SH / 600362.SH came back from a duplicate copy
#   after being fully exited.  `storage.resolve_seed_holdings()` deletes that fallback and
#   makes the two states distinguishable -- `(None, "none")` = "we do not know the book",
#   `({}, "previous_post_holdings")` = "CONFIRMED all-cash".  A deploy that sizes from an
#   UNKNOWN book treats every target weight as a fresh BUY, i.e. it re-buys the lots the
#   archive says were sold, which is why "unknown" must be a REFUSAL, not a zero.
#
#   This is the same contract shape as `storage.strict_holdings_input_enabled()`, but its
#   DEFAULT IS INVERTED (ON): the failure it guards is unrecoverable (real orders against a
#   phantom book), whereas the input-vs-plan reconciliation can legitimately disagree after
#   a partial fill.  `LIVETRADING_STRICT_SEED_BOOK=0` restores the pre-2026-10-30
#   `get_holdings()` fallback and logs a WARNING on EVERY deploy that uses it, so a
#   degraded run can never look like a strict one in the archive.
STRICT_SEED_BOOK_ENV = "LIVETRADING_STRICT_SEED_BOOK"


def strict_seed_book_enabled() -> bool:
    """Default-ON gate: refuse a deploy whose seed book cannot be resolved from the archive.

    Parsed exactly like `storage.prefer_instance_state_enabled()` -- the repo's other
    default-ON `LIVETRADING_*` knob: an absent or blank value means ENABLED, and anything
    else is read through `_env_truthy` (the same truthy set as `storage._truthy_env`), so
    `0` / `false` / `no` / `off` (or any unlisted spelling) is the explicit opt-out.
    """
    raw = os.environ.get(STRICT_SEED_BOOK_ENV)
    if raw is None or str(raw).strip() == "":
        return True
    return _env_truthy(STRICT_SEED_BOOK_ENV)


def _seed_book_missing_message(
    date_str: Optional[str],
    strategy_key: Optional[str],
    universe_key: Optional[str],
) -> str:
    """Actionable Chinese + English refusal text for an unresolvable seed book."""
    scope = f"date={date_str!r} strategy={strategy_key!r} universe={universe_key!r}"
    return (
        "无法解析种子持仓（holdings seed book）：归档里既没有本轮会话的持仓快照，"
        "也没有上一轮的计划收盘（post）持仓，因此拒绝部署。"
        f"范围/scope: {scope}。"
        " 空簿不是“全部空仓”——引擎会把每个目标权重都当成新的买入，"
        "从而重新买入归档已记录卖出的头寸（2026-10-30 事件：600584.SH / 600362.SH "
        "因重复簿副本复活）。"
        " 处理办法/Next steps: (1) 在持仓表单里显式填写当前持股与现金后重新部署（前端每次都会显式提交）；"
        "(2) 或先补跑漏掉的上一轮部署/确认其 live_trading_ticket / post_holdings 已归档；"
        "(3) 核对 --as-of-date / strategy / universe 是否指向了正确的归档链；"
        f"(4) 仅在完全知情时设置 {STRICT_SEED_BOOK_ENV}=0 回到旧的 get_holdings() 回退（会记录 WARNING）。"
        " Refusing to deploy: an unknown book must never be treated as an empty one."
    )


# --------------------------------------------------------------------------- #
# (fix 1) An EMPTY explicit book is NOT "confirmed all-cash"
# --------------------------------------------------------------------------- #
# FORENSIC CONTEXT (the failure class this closes):
#   `static/js/app.js::getHoldingsFromTable()` returns `{}` for a holdings table with no
#   positive row -- a page whose table never rendered, an operator who cleared it, or a
#   first-ever deploy where nobody typed the real book.  The explicit-book arm of both
#   deploy paths used to accept that `{}` as a legitimate book, and an empty book makes the
#   engine treat every target weight as a fresh position: it is the SAME failure class as
#   the 2026-10-30 duplicate-book incident (a wrong book produced real orders), except that
#   "wrong" here means "nothing" and the orders are SELLs for every symbol -- a full
#   liquidation -- instead of re-buys.
#   DECISION: an empty explicit book is a REFUSAL unless the caller states, per request,
#   that an all-cash account is what they mean (`confirm_empty_book=True`).  There is
#   deliberately NO env kill-switch (unlike `LIVETRADING_STRICT_SEED_BOOK`): there is no
#   legitimate "silently treat an unfilled form as cash" case, and a process-wide knob would
#   make every future deploy in that process a liquidation candidate.  Batch jobs / API
#   clients that genuinely want an all-cash book pass the same per-request field.
EMPTY_BOOK_CONFIRM_FIELD = "confirm_empty_book"

#: (ITEM 1, 2026-10-30) The field an API/batch caller sets to say "this submitted book is
#: real, I checked it against broker fills".  Deliberately separate from
#: `EMPTY_BOOK_CONFIRM_FIELD`: that one licenses an EMPTY book (a full liquidation), this one
#: licenses a NON-empty book that happens to be identical to the same date's recorded plan.
#: Folding them together would make either gesture silently authorize the other.
EDITED_INPUT_FIELD = "edited"

#: Seed-source labels for the explicit-book arm.  The confirmed-empty value is a SEPARATE
#: label on purpose: `summary.json['holdings_seed_source']` must let an auditor see that the
#: round was sized from a deliberately-confirmed all-cash book rather than from an
#: operator-entered position list.
EXPLICIT_BOOK_SOURCE = "operator_input"
CONFIRMED_EMPTY_BOOK_SOURCE = "operator_confirmed_empty_book"


class EmptyBookConfirmationRequiredError(LiveSeedBookMissingError):
    """Refusal: the submitted book is empty and nobody confirmed that it is intentional.

    Subclasses :class:`storage.LiveSeedBookMissingError` because the two refusals share one
    meaning -- "this deploy has no usable seed book" -- so an existing ``except
    LiveSeedBookMissingError`` handler (and the HTTP 500 + ``detail`` mapping in
    `server.py`) keeps working while tests and logs can name the exact cause.

    The message (see `_empty_book_unconfirmed_message`) names the two cures: enter the real
    holdings, or pass ``confirm_empty_book=true`` for an intentional all-cash book.
    """


class UnconfirmedPlanAsInputError(LiveSeedBookMissingError):
    """Refusal: the submitted book IS this same date's plan, and nobody says it was verified.

    (ITEM 1, 2026-10-30) FORENSIC CONTEXT -- the failure this closes: the UI paints the
    round's PLANNED post book into the holdings table (`bundle["holdings"]` /
    `holdings_plan`), and `getHoldingsFromTable()` submits whatever the table holds.  Re-
    submitting an UNEDITED table for a date that already completed therefore hands the engine
    the plan as if it were holdings: every target equals the current position, so the ticket
    is zero orders -- successful-looking, archived, and completely inert.  Nothing in the
    response said "you gave me my own plan back".

    Subclasses :class:`storage.LiveSeedBookMissingError` for the same reason
    `EmptyBookConfirmationRequiredError` does: one meaning, one existing handler.  The two
    gates are INDEPENDENT -- an empty book never needs ``edited`` (it is governed by
    `confirm_empty_book`), and a plan-shaped non-empty book never needs
    ``confirm_empty_book`` (it is governed by ``edited``).
    """


def _plan_as_input_unconfirmed_message(
    date_str: Optional[str],
    strategy_key: Optional[str],
    universe_key: Optional[str],
    matrix_id: Optional[str] = None,
) -> str:
    """Bilingual refusal text for an unedited book identical to the same date's plan."""
    scope = f"date={date_str!r} strategy={strategy_key!r} universe={universe_key!r}"
    if matrix_id:
        scope += f" matrix_id={matrix_id!r}"
    return (
        "提交的持仓与上一轮票面计划完全一致，且未标记为已编辑核实；已拒绝部署。"
        "请对照券商实际成交核实/编辑持仓表后重新提交，或显式确认该计划即为真实持仓"
        f"（{EDITED_INPUT_FIELD}=true）。"
        "An unedited book identical to the previous round's plan is never assumed to be "
        f"actual holdings: pass {EDITED_INPUT_FIELD}=true to confirm, or edit the table."
        f" 范围/scope: {scope}。"
    )


def _holding_value_is_zero(raw: Any) -> bool:
    """Per-row test: only a PROVABLY zero/blank row counts as "no position".

    The payload is polymorphic (JSON numbers, numeric strings, ``{shares: n}`` row dicts),
    so this mirrors `_shares_book`'s coercion.  An UNPARSABLE row returns False -- unknown
    is never zero, the same rule the seed resolution follows.
    """
    if isinstance(raw, Mapping):
        raw = raw.get("shares", raw.get("share", raw.get("quantity")))
    if raw is None:
        return True
    if isinstance(raw, str) and not raw.strip():
        return True
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return False
    if value != value or value in (float("inf"), float("-inf")):
        return False
    return value == 0.0


def book_is_empty(holdings: Optional[Mapping[str, Any]]) -> bool:
    """True when a book carries NO net position: ``{}``, all-zero, or all-blank rows.

    Decided on VALUES, never on ``len()``: a holdings table that still lists deleted
    symbols at 0 shares is exactly as empty as ``{}``, and the engine would size the same
    full liquidation from either shape.  A non-mapping / unparsable cell is NOT an empty
    book (that would let a malformed payload read as "all cash").
    """
    if holdings is None:
        return True
    if not isinstance(holdings, Mapping):
        return False
    for raw in holdings.values():
        if not _holding_value_is_zero(raw):
            return False
    return True


def _empty_book_unconfirmed_message(
    date_str: Optional[str],
    strategy_key: Optional[str],
    universe_key: Optional[str],
    matrix_id: Optional[str] = None,
) -> str:
    """Actionable Chinese + English refusal text for an unconfirmed empty book."""
    scope = f"date={date_str!r} strategy={strategy_key!r} universe={universe_key!r}"
    if matrix_id:
        scope += f" matrix_id={matrix_id!r}"
    return (
        "提交的持仓簿无法得到任何持仓（{}、每个标的的股数都是 0，或股数无法解析/不是数字），"
        "已拒绝部署："
        "空簿与“持仓表还没填”无法区分，而引擎会把每个目标权重都当成一笔新的仓位调整，"
        "对现有持仓逐个生成卖出工单——等价于一次整仓清仓。"
        f"范围/scope: {scope}。"
        " 处理办法/Next steps: (1) 在持仓表单里填写真实的持股与现金后重新提交；"
        "(2) 若账户确实已全部转为现金、本次就是要按“全部空仓”部署，"
        f"请在请求体里显式传 {EMPTY_BOOK_CONFIRM_FIELD}=true"
        "（前端会先弹窗向操作员确认；API / 批量客户端同样必须显式传这个字段）——"
        "只有显式确认的空簿才会被当作 CONFIRMED all-cash 记入归档。"
        " An empty book ({} / all shares at zero / no parsable share count) is never assumed: "
        f"pass `{EMPTY_BOOK_CONFIRM_FIELD}=true` to deploy an intentional all-cash account."
    )


def resolve_explicit_book_source(
    holdings: Optional[Mapping[str, Any]],
    confirm_empty_book: bool,
    *,
    date_str: Optional[str] = None,
    strategy_key: Optional[str] = None,
    universe_key: Optional[str] = None,
    matrix_id: Optional[str] = None,
) -> str:
    """Seed-source label for a CALLER-SUPPLIED book; refuses an unconfirmed empty one.

    Returns :data:`EXPLICIT_BOOK_SOURCE` for a real book and
    :data:`CONFIRMED_EMPTY_BOOK_SOURCE` when the caller explicitly confirmed that an empty
    book means "the whole account is in cash".  An empty/all-zero book WITHOUT that
    confirmation raises :class:`EmptyBookConfirmationRequiredError`.

    ONLY the caller-supplied arm goes through here.  An empty book resolved from the run
    archive (`storage.resolve_seed_holdings` -> `({}, "previous_post_holdings")`) is
    confirmed by the archive itself and must stay honourable -- that is how a fully
    liquidated session deploys again.
    """
    # The engine sizes from `_shares_book`, which DROPS unparsable/None/zero rows.  A book
    # whose every row is dropped is indistinguishable from {} downstream -- it becomes a
    # full liquidation -- so it must satisfy the same confirmation gate as an empty book.
    #
    # Dict emptiness, NOT `book_is_empty(_shares_book(...))`: a legitimate WEIGHT-mode book
    # (`{"600900.SH": 0.05}`, see `scripts/run_live_strategy.py`'s `is_weight_mode`) coerces
    # to `{"600900.SH": 0}` -- a NON-empty dict holding a zero-share row that the child then
    # re-derives from the weight.  `book_is_empty` would call that "empty" and refuse a real
    # weight book, which is why the test here is `bool(_shares_book(...))`.
    if not book_is_empty(holdings) and _shares_book(holdings):
        return EXPLICIT_BOOK_SOURCE

    scope = f"date={date_str!r} strategy={strategy_key!r} universe={universe_key!r}"
    if matrix_id:
        scope += f" matrix_id={matrix_id!r}"

    if not confirm_empty_book:
        raise EmptyBookConfirmationRequiredError(
            _empty_book_unconfirmed_message(
                date_str, strategy_key, universe_key, matrix_id=matrix_id
            )
        )

    # Confirmed on purpose: allowed, but never quietly.  This round sizes the book as
    # "everything in cash", i.e. the ticket will ask to sell every currently-held symbol.
    logging.warning(
        "[empty-book] 调用方显式确认了“全部空仓”持仓簿（%s=true, %s）：本轮部署按全现金计价，"
        "会对此前持有的每个标的生成卖出工单（整仓清仓）。若这不是本意，请立即终止该轮。",
        EMPTY_BOOK_CONFIRM_FIELD,
        scope,
    )
    return CONFIRMED_EMPTY_BOOK_SOURCE


class ExecutionService:
    """Orchestrates health check and live deployment runs."""

    #: (L2.62) How long a Stage-2 request may reuse the directory of an immediately
    #: preceding Stage-2 request for the same `(strategy, universe, date)`.  A
    #: double-click must not fragment the archive into two instances of one round.
    PENDING_STAGE2_REUSE_SECONDS = 1.0

    def __init__(self, storage: StorageManager):
        self.storage = storage
        #: (L2.62) `(strategy, universe, date) -> (run_dir, owned_keys)` allocated by Stage 1
        #: and not yet consumed by Stage 2.  Both stages of one deploy MUST share one
        #: directory: Stage 2 receives `--health-report-file` from it and is the only writer
        #: of the ticket.  `owned_keys` is the set of summary fields THIS round's Stage 1
        #: wrote -- Stage 2 must re-own them, otherwise the de-merge would delete the health
        #: half of the very round it is completing.
        #:
        #: **LIMITATION -- in-process only.** This is a plain dict, so the hand-off exists
        #: only inside ONE Python process: a web restart between Stage 1 and Stage 2 (or a
        #: deploy served by a different uvicorn worker) finds no entry.  Stage 2 must never
        #: treat that as "no macro gate needed" -- `_resolve_stage2_health_gate` then
        #: re-discovers the newest `stage1_health_report.json` of the same session on disk,
        #: hands it to the child, and records `health_report_source` / `inherited_from` /
        #: `inherited_fields` in the new round's summary.  If the session shows Stage-1
        #: evidence (see `STAGE1_EVIDENCE_SUMMARY_KEYS`) but no report is reachable, the
        #: deploy is REFUSED (`Stage1HealthReportMissingError`) rather than run ungated.
        self._pending_stage1: Dict[Tuple[str, str, str], Tuple[str, FrozenSet[str]]] = {}
        #: `(strategy, universe, date) -> (monotonic_ts, run_dir, inherited_owned_keys)` of the
        #: last Stage-2 dir, consulted only when no Stage-1 allocation is pending (a
        #: Stage-2-only deploy or a double-click).
        #:
        #: **LIMITATION -- in-process only**, exactly like `_pending_stage1`: after a
        #: restart a double-click is deduped only by the second-level
        #: `storage.allocate_run_instance_dir` idempotency (one archive entry per second),
        #: never by this window.  Losing the window costs an extra instance dir, never a
        #: gate: the health report is re-resolved from disk (see `_resolve_stage2_health_gate`).
        self._pending_stage2: Dict[Tuple[str, str, str], Tuple[float, str, FrozenSet[str]]] = {}

    # -- (L2.62) same-day run instances: allocation + hand-off -- #
    @staticmethod
    def _instance_key(strategy_key: Optional[str], universe_key: Optional[str], val_date: str) -> Tuple[str, str, str]:
        return (str(strategy_key or ""), str(universe_key or ""), str(val_date or ""))

    def _allocate_stage1_run_dir(self, base_dir: str, key: Tuple[str, str, str]) -> str:
        """Stage 1 owns the allocation; Stage 2 reuses it. Returns the run dir to use.

        The flat (first-of-session) directory is handed off too, not just instances: both
        stages of ONE deploy must write into the SAME directory, otherwise Stage 2's
        `--health-report-file` would point at a Stage-1 report that lives somewhere else
        and the session would be split across two directories by accident.
        """
        run_dir = self.storage.allocate_run_instance_dir(base_dir)
        if len(self._pending_stage1) >= 64:
            self._pending_stage1.pop(next(iter(self._pending_stage1)), None)
        self._pending_stage1[key] = (run_dir, frozenset())
        return run_dir

    def _record_stage1_owned_keys(
        self, key: Tuple[str, str, str], run_dir: str, owned_keys: Any
    ) -> None:
        """Publish the fields Stage 1 wrote for THIS round, for Stage 2 to re-own."""
        pending = self._pending_stage1.get(key)
        if pending and pending[0] == run_dir:
            self._pending_stage1[key] = (run_dir, frozenset(owned_keys or ()))

    def _resolve_stage2_run_dir(
        self, base_dir: str, key: Tuple[str, str, str]
    ) -> Tuple[str, FrozenSet[str], str]:
        """`(run directory, Stage-1-owned keys, hand-off source)` for this Stage-2 round.

        The third element says WHERE the directory came from, which decides how the
        Stage-1 gate report is resolved:

        * ``"stage1"``     -- this process still holds the Stage-1 allocation: the report
                              belongs to this very round (same directory, same round);
        * ``"stage2_reuse"`` -- the double-click window (`PENDING_STAGE2_REUSE_SECONDS`);
        * ``"new"``        -- neither is known, i.e. a Stage-2-only deploy, a RESTART, or a
                              request served by another uvicorn worker.  This is the case
                              that must not silently deploy without a macro gate; see
                              `_resolve_stage2_health_gate`.
        """
        pending = self._pending_stage1.pop(key, None)
        if pending and os.path.isdir(pending[0]):
            run_dir, inherited = pending
            self._remember_stage2_dir(key, run_dir, inherited)
            return run_dir, inherited, "stage1"
        previous = self._pending_stage2.get(key)
        if previous and (time.monotonic() - previous[0]) <= self.PENDING_STAGE2_REUSE_SECONDS:
            if os.path.isdir(previous[1]):
                return previous[1], previous[2], "stage2_reuse"
        run_dir = self.storage.allocate_run_instance_dir(base_dir)
        self._remember_stage2_dir(key, run_dir, frozenset())
        return run_dir, frozenset(), "new"

    def _remember_stage2_dir(
        self, key: Tuple[str, str, str], run_dir: str, inherited: FrozenSet[str]
    ) -> None:
        if len(self._pending_stage2) >= 64:
            self._pending_stage2.pop(next(iter(self._pending_stage2)), None)
        self._pending_stage2[key] = (time.monotonic(), run_dir, inherited)

    # -- (L2.62) Stage-1 gate report: restart / multi-worker tolerant resolution -- #
    def _read_health_report(self, path: str) -> Optional[Dict[str, Any]]:
        """Top-level dict of a gate report, or `None` when it is absent/unreadable."""
        report = self.storage._load_json(path, default=None)
        return report if isinstance(report, dict) else None

    def _health_gate_summary_fields(
        self,
        report_file: Optional[str],
        report: Optional[Dict[str, Any]],
        source_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Summary provenance for the gate report THIS round used.

        Everything here is derived from the report file that was actually handed to the
        child (or from its absence) -- never from a previous round's `summary.json`, so
        re-owning these keys cannot resurrect another round's health/nav/deploy fields.
        `inherited_*` is only populated when the report came from a DIFFERENT directory
        than this round's own.
        """
        fields: Dict[str, Any] = {
            "health_gate_applied": bool(report_file),
            "health_report_file": report_file,
            "health_gate_code": (report or {}).get("gate_code"),
            "health_gate_directive": (report or {}).get("directive"),
        }
        if source_dir is not None:
            fields["health_report_source"] = os.path.basename(os.path.normpath(source_dir))
            try:
                fields["inherited_from"] = os.path.relpath(source_dir, self.storage.archive_dir)
            except ValueError:  # different drive on Windows -- keep the absolute path
                fields["inherited_from"] = source_dir
            fields["inherited_fields"] = sorted(f for f in STAGE1_GATE_FIELDS if f in (report or {}))
        return fields

    def _find_inheritable_stage1_report(
        self, base_dir: str, run_dir: str
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """`(run dir, report)` of the newest USABLE Stage-1 report of this session.

        Same ordering rule as every other L2.62 reader -- `summary.json`'s `timestamp`
        first, the `HHMMSS` directory name as fallback/tiebreak (`_instance_sort_key`, the
        single owner of the rule), newest first, never mtime -- so a gate report restored
        from a backup cannot be mistaken for a newer one, and a later-day re-run whose name
        sorts LOWEST still counts as the newest.  `run_dir` itself is skipped: the caller
        already knows it has no report (otherwise it would not be searching).
        """
        own = os.path.normpath(run_dir)
        candidates: List[str] = []
        latest = self.storage.resolve_latest_instance_dir(base_dir)
        if latest:
            candidates.append(latest)
        candidates.extend(reversed(self.storage.list_instances_for_date(base_dir)))
        seen = set()
        for candidate in candidates:
            norm = os.path.normpath(candidate)
            if norm in seen or norm == own:
                continue
            seen.add(norm)
            report_file = os.path.join(norm, STAGE1_HEALTH_REPORT_FILENAME)
            if not os.path.exists(report_file):
                continue
            report = self._read_health_report(report_file)
            if report is None:
                logging.warning(
                    "[L2.62] 忽略不可读的 Stage-1 门禁报告（继续向前回溯）: %s", report_file
                )
                continue
            return norm, report
        return None, None

    def _stage1_evidence_dirs(self, base_dir: str) -> List[str]:
        """Run dirs of this session whose `summary.json` proves their round ran Stage 1.

        This is the boundary between "a macro gate existed and is now unreachable" (a hard
        refusal -- the regression this method exists for) and "Stage 1 was never invoked
        for this session at all" (the pre-L2.62 behaviour, kept but warned about).
        """
        evidence: List[str] = []
        for candidate in self.storage.list_instances_for_date(base_dir):
            summary = self.storage._load_json(
                os.path.join(candidate, "summary.json"), default=None
            )
            if isinstance(summary, dict) and any(k in summary for k in STAGE1_EVIDENCE_SUMMARY_KEYS):
                evidence.append(candidate)
        return evidence

    def _resolve_stage2_health_gate(
        self, base_dir: str, run_dir: str, handoff: str
    ) -> Tuple[Optional[str], Dict[str, Any]]:
        """`(path to hand the child as --health-report-file, summary provenance)`.

        An IN-PROCESS Stage-1 hand-off whose own child wrote no report keeps the historic
        behaviour (no flag, loud warning): nothing older can be more authoritative than
        the Stage-1 round that just ran, so inheriting there would be misattribution.

        Everywhere else the report is re-resolved from the filesystem, which is what makes
        the Stage 1 -> Stage 2 hand-off survive a restart or a request landing on another
        uvicorn worker:

        1. this round's own directory (a reused instance dir may already hold one);
        2. `resolve_latest_instance_dir(base_dir)`, then `list_instances_for_date` newest
           -> oldest, for a directory containing `stage1_health_report.json`;
        3. `handoff == "new"` (restart / another uvicorn worker / Stage-2-only) and nothing
           was found while the session shows Stage-1 evidence -> raise
           `Stage1HealthReportMissingError`.  Deploying here would hand the engine a ticket
           with the macro gate / circuit breaker silently switched off, which is exactly
           the L2.62 regression;
        4. nothing found and no Stage-1 evidence -> keep the pre-L2.62 semantics (flag
           omitted) but make it explicit in both the log and the summary
           (`health_gate_applied=False`), never a silent default.

        Step 3 is deliberately scoped to `"new"`: a `"stage2_reuse"` round is the same
        in-process round as the one that just ran (a double-click), so there is no new
        gate decision to refuse -- it logs and proceeds exactly like its predecessor.
        """
        own_report = os.path.join(run_dir, STAGE1_HEALTH_REPORT_FILENAME)
        if os.path.exists(own_report):
            report = self._read_health_report(own_report)
            if report is not None:
                return own_report, self._health_gate_summary_fields(own_report, report)

        if handoff == "stage1":
            logging.warning(
                "[L2.62] Stage-1 本轮目录缺少可用门禁报告（%s）；按既有语义不带 --health-report-file 部署，"
                "本轮 summary 记录 health_gate_applied=False。若需门禁生效，请重跑 Stage 1 健康检查。",
                own_report,
            )
            return None, self._health_gate_summary_fields(None, None)

        source_dir, report = self._find_inheritable_stage1_report(base_dir, run_dir)
        if source_dir is not None and report is not None:
            report_file = os.path.join(source_dir, STAGE1_HEALTH_REPORT_FILENAME)
            logging.warning(
                "[L2.62] 未找到本进程内的 Stage-1 交接（进程重启 / 多 worker / 仅跑 Stage 2），"
                "已回溯并继承同一会话的门禁报告: %s（%s）",
                report_file,
                handoff,
            )
            return report_file, self._health_gate_summary_fields(report_file, report, source_dir)

        evidence = self._stage1_evidence_dirs(base_dir) if handoff == "new" else []
        if evidence:
            raise Stage1HealthReportMissingError(
                "[L2.62] 拒绝部署：本次会话（%s）已有 Stage-1 健康检查记录（%s），但目录中没有可用的 "
                "stage1_health_report.json，且本进程没有 Stage-1 -> Stage-2 交接（进程重启 / 多 worker）。"
                "继续部署会让宏观门禁与熔断指令被静默跳过。"
                "处理：重新执行一次 Stage 1 健康检查（/api/run-health）后再部署；"
                "或确认该会话的门禁报告未被删除/移出归档目录。"
                % (
                    os.path.basename(os.path.normpath(base_dir)) or base_dir,
                    ", ".join(os.path.basename(os.path.normpath(p)) or p for p in evidence[-3:]),
                )
            )

        logging.warning(
            "[L2.62] 本次会话没有任何 Stage-1 门禁报告（%s），按既有语义（L2.62 之前同为不带 "
            "--health-report-file）部署；本轮 summary 记录 health_gate_applied=False。"
            "需要宏观门禁/熔断生效时，请先执行 Stage 1 健康检查。",
            os.path.basename(os.path.normpath(run_dir)) or run_dir,
        )
        return None, self._health_gate_summary_fields(None, None)

    # -- (C6) valuation-date resolution: market clock, never `date.today()` -- #
    def _locate_universe_file(self, universe_file: Optional[str]) -> Optional[str]:
        """Path-resolution half of `_resolve_universe`, with no run-dir side effects.

        Split out so the *valuation date* can be resolved before the run directory
        exists: the run directory is named after that date, so its path cannot be an
        input to computing it.  Same precedence as `_resolve_universe` (absolute ->
        repo root -> universe dir -> cwd-relative), returning `None` when nothing is
        found or a custom (materialized) universe was requested.
        """
        if not universe_file or universe_file == "__CUSTOM__":
            return None
        if os.path.isabs(universe_file) and os.path.exists(universe_file):
            return universe_file
        candidate = os.path.join(self.storage.repo_root, universe_file)
        if os.path.exists(candidate):
            return candidate
        candidate_u = os.path.join(self.storage.universe_dir, universe_file)
        if os.path.exists(candidate_u):
            return candidate_u
        if os.path.exists(universe_file):
            return universe_file
        return None

    @staticmethod
    def _read_universe_symbols(path: str) -> List[str]:
        """Symbols of a universe file (one per line, `#` comments allowed)."""
        symbols: List[str] = []
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    token = line.split("#", 1)[0].strip()
                    if token:
                        # Universe files are one symbol per line; be tolerant of
                        # whitespace/comma separated rows anyway.
                        for tok in token.replace(",", " ").split():
                            symbols.append(tok.upper())
        except OSError:
            return []
        return symbols

    def _symbols_for_valuation_clock(
        self,
        universe_file: Optional[str],
        custom_symbols: Optional[List[str]],
    ) -> List[str]:
        """The symbol set used only to infer the market (timezone + holiday calendar).

        Custom symbols win (they are exactly what will be traded); otherwise the
        selected preset universe file is read; otherwise the same China
        core-satellite default `_resolve_universe` falls back to.
        """
        if custom_symbols:
            return [str(s).strip().upper() for s in custom_symbols if s and str(s).strip()]
        preset = self._locate_universe_file(universe_file)
        if preset:
            symbols = self._read_universe_symbols(preset)
            if symbols:
                return symbols
        default_u = os.path.join(
            self.storage.repo_root, "docs", "universe", "china", "core_satellite_22_stocks.txt"
        )
        return self._read_universe_symbols(default_u)

    def _market_clock_val_date(
        self,
        universe_file: Optional[str] = None,
        custom_symbols: Optional[List[str]] = None,
        now: Optional[datetime] = None,
    ) -> str:
        """ISO valuation date = the market clock's latest *published* session.

        (L2.4 / L2.5) The date MATH lives in exactly one place --
        `StorageManager.market_clock_date` -> `common.market_clock.expected_last_session`
        -- so the run-directory name, `summary.json['date']`, the multi-netting
        archive key and the `/api/*/latest` lookups are all the same session by
        construction.  This method only chooses *which* symbols vote on the market
        (the set that will actually be traded, cash proxies excluded).

        Replaces `date.today()`: that is the host's calendar day, which is a
        non-trading weekend on Saturdays and, intraday, a bar that does not exist.
        """
        return self.storage.market_clock_date(
            symbols=self._symbols_for_valuation_clock(universe_file, custom_symbols),
            now=now,
        )

    def _assert_explicit_as_of_is_trading_session(
        self,
        valuation_date: str,
        universe_file: Optional[str] = None,
        custom_symbols: Optional[List[str]] = None,
    ) -> None:
        """Refuse a pinned `--as-of-date` that is not a trading session BEFORE any write.

        INCIDENT (2026-11-08/184755).  An explicit `--as-of-date 2026-11-08` (a Sunday)
        was only validated by the Stage-1 CHILD (`common/cli_utils.py::
        resolve_live_clock_context`), i.e. after the web layer had already allocated
        `<date>/<HHMMSS>/` and seeded it from `latest_account_state_at_or_before`.  The
        refusal therefore left an orphan instance behind: a copied 11-05 book
        (`base_version=1.8.0`) plus a `health_status: "FAILED"` summary, which then
        outranked the healthy 11-06 dirs as the next Stage-2 seed.  Checking the calendar
        HERE keeps a mis-typed / holiday as-of from touching the archive at all.

        Callers invoke this ONLY for an operator-pinned as-of: the resolved
        (`market_clock`) date is a trading session by construction, and re-checking it
        would add a second, drifting definition of "trading day".  The check itself is
        offline (the holiday tables are local; `market_now` reads the host clock only for
        the `calendar=<status>` label) and it does not decide order semantics: it refuses
        the RUN, it never "fixes" the date.

        The market is inferred exactly like `_clock_observability` (the ONE owner of
        market inference, `StorageManager.market_clock_markets`, with China as the
        workspace default when nothing votes).  An uncovered calendar year raises
        `HolidayCalendarCoverageError` (a `ValueError`) rather than guessing "open".
        """
        try:
            parsed = datetime.strptime(str(valuation_date).strip(), "%Y-%m-%d").date()
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"--as-of-date 必须是 YYYY-MM-DD，收到 {valuation_date!r}: {exc}"
            ) from exc
        market_clock = _market_clock_module()
        markets_fn = getattr(self.storage, "market_clock_markets", None)
        symbols = self._symbols_for_valuation_clock(universe_file, custom_symbols)
        markets = list(markets_fn(symbols=symbols) or []) if callable(markets_fn) else []
        primary = markets[0] if markets else "china"
        clock = market_clock.market_now(primary)
        try:
            is_trading = clock.is_trading_day(parsed)
        except market_clock.HolidayCalendarCoverageError as exc:
            raise ValueError(
                f"--as-of-date {parsed.isoformat()} 的 {primary} 节假日历不可用"
                f"（calendar={clock.calendar_status()}）：{exc}。"
                "日历未知不等于开市，估值日必须是交易日；请先补齐节假日历再运行。"
            ) from exc
        if not is_trading:
            raise ValueError(
                f"--as-of-date {parsed.isoformat()} 不是 {primary} 的交易日"
                f"（calendar={clock.calendar_status()}）。估值日必须是交易日；"
                "休市日请使用其前一个交易日。"
                "（本轮在创建任何 run 目录 / 播种 account_state 之前即已拒绝，归档未被改动。）"
            )

    # -- (L2.4) archive key + §9 observability -- #
    @staticmethod
    def _assert_archive_keyed_by(run_dir: str, valuation_date: str) -> None:
        """The run directory MUST be keyed by the valuation session, not by `today`.

        `L2.4`'s acceptance is "run_dir naming and `summary.json['as_of']` agree".
        Both are written from the same `val_date`, and this path-component assertion
        is what keeps a future "just use `date.today()`" shortcut from silently
        splitting them apart.
        """
        parts = [p for p in str(run_dir).replace("\\", "/").split("/") if p]
        if valuation_date not in parts:
            raise ValueError(
                f"Archive directory {run_dir!r} is not keyed by the valuation session "
                f"{valuation_date!r}: run_dir and summary.json['date'] would disagree."
            )

    def _round_version_triple(self, strategy_file: Optional[str]) -> Dict[str, Any]:
        """The version triple THIS round's strategy dump records.

        Read from the dump the child itself will load (`strategy_version` / `base_version` /
        `version_info`), never from the state being seeded: that is the whole point of the
        2026-11-12 fix. Stage 2 still cross-checks the dump against the live class and fails
        closed before any ticket exists, so this is a stamp of "what this round ran", not a
        claim that it was verified.
        """
        dump: Any = None
        if strategy_file:
            try:
                dump = self.storage._load_json(strategy_file, default=None)
            except Exception as exc:  # an unreadable dump is the child's failure to report
                logging.warning("[ACCOUNT STATE SEED] 策略 dump 读取失败（不阻断播种）: %s", exc)
                dump = None
        return _preflight_module().version_triple_from_strategy_def(
            dump if isinstance(dump, dict) else {}
        )

    def _assert_seeded_state_version(
        self, account_state_file: str, version_triple: Mapping[str, Any], val_date: str
    ) -> None:
        """Fail loudly (grep-able marker) when the state just created carries another triple.

        Only meaningful for a state that claims THIS round's session; the caller invokes it
        exactly then. Read-only: nothing is re-stamped.
        """
        preflight = _preflight_module()
        landed = self.storage._load_json(account_state_file, default=None)
        if not isinstance(landed, dict):
            raise preflight.LiveDumpPreflightError(
                f"[ACCOUNT STATE SEED] 播种后无法回读 `{account_state_file}`，"
                "无法证明落盘的版本号就是本轮的版本号（失败关闭）。"
            )
        message = preflight.detect_state_version_clobber(
            landed,
            version_triple.get("strategy_version"),
            version_triple.get("base_version"),
            as_of_date=val_date,
        )
        if message:
            raise preflight.LiveDumpPreflightError(f"{message} `{account_state_file}`")

    def _seed_round_account_state(
        self,
        account_state_file: str,
        *,
        val_date: str,
        strat_key: Optional[str],
        univ_key: Optional[str],
        version_triple: Mapping[str, Any],
        install_prior_state: bool,
    ) -> None:
        """Create this round's `account_state.json` if (and only if) it does not exist yet.

        (2026-11-12 seeding race) TWO rules, both load-bearing:

        1. **CREATE-ONLY.** When the file already exists it belongs to THIS round -- Stage 1
           may already have written it for `val_date` -- and nothing here may rewrite it. The
           previous shape re-saved the loaded dict after merging `prior_state`, which is one
           write ordering away from putting an earlier instance's copy over the freshly
           stamped file (the two same-day instances of 2026-11-12: `162625` FAILED on
           `strategy_version=1.2.2`, `162857` SUCCEEDED with `1.3.0`). Only the
           `prior_state` / `prior_state_source` audit block is merged; the top-level version
           fields and business fields (`current_nav`, ...) are never touched.

        2. **THE ROUND'S OWN TRIPLE, NEVER THE SNAPSHOT'S.** A seed that already describes
           `val_date` (a same-day rerun's earlier instance) is stamped with `version_triple`
           and verified on disk. A seed that describes an EARLIER session is copied
           VERBATIM on purpose: Stage 1 turns it into `prior_state`, and that block is
           lineage evidence -- its `strategy_version` must keep saying which engine wrote it
           (`docs/lv7_prior_state_contract.md` §5.4). The state for the new session gets its
           triple from the stage that actually creates it
           (`check_live_portfolio_health.build_account_state_update`), which is why the web
           layer does not re-stamp an older-dated copy (that would mislabel yesterday's book
           as today's AND destroy the lineage the same fix must preserve).
        """
        preflight = _preflight_module()
        created_for_today = False
        try:
            if os.path.exists(account_state_file):
                existing = self.storage._load_json(account_state_file, default=None)
                if (
                    install_prior_state
                    and isinstance(existing, dict)
                    and existing.get("as_of_date") == val_date
                    and "prior_state" not in existing
                ):
                    carried = self.storage._carry_forward_account_state(
                        val_date, strat_key, univ_key
                    )
                    if carried:
                        self._install_prior_state(existing, carried)
                        self.storage._save_json(account_state_file, existing)
                return
            state_data = self.storage.latest_account_state_at_or_before(
                val_date, strat_key, univ_key
            )
            if not state_data:
                state_data = self.storage.get_account_state(
                    date_str=val_date, strategy_key=strat_key, universe_key=univ_key
                )
            if not state_data:
                return
            if state_data.get("as_of_date") == val_date:
                state_data = dict(state_data)
                if install_prior_state and "prior_state" not in state_data:
                    carried = self.storage._carry_forward_account_state(
                        val_date, strat_key, univ_key
                    )
                    if carried:
                        self._install_prior_state(state_data, carried)
                preflight.stamp_account_state_version(state_data, version_triple)
                created_for_today = True
            self.storage._save_json(account_state_file, state_data)
        except Exception as exc:  # a missing baseline must not block the stage (unchanged)
            logging.warning("[ACCOUNT STATE SEED] account_state 预置失败（忽略）: %s", exc)
            return
        if created_for_today:
            self._assert_seeded_state_version(account_state_file, version_triple, val_date)

    # ------------------------------------------------------------------
    # (Phase A, 2026-11-30) Operator entry cost basis -- PROVENANCE ONLY
    # ------------------------------------------------------------------
    # The operator's hand-maintained WEIGHTED cost (元/股) arrives in the
    # `operator_holdings.json` sidecar.  This records it beside the engine's own
    # `account_state.entry_prices` as `entry_cost_basis` + its source label.
    #
    # CONTRACT (Phase A): not a decision input.  It must not overwrite `entry_prices`,
    # `lifecycle_states[*].entry_price`, any action, weight or share count.  That wiring is
    # Phase B and needs its own Rule 9 ablation; until then this block only ADDS two keys.
    #
    # (2026-12-01, state-inheritance) The WRITE side reads through the same single reader the
    # PANEL reads through -- `storage.resolve_entry_cost_basis` -- instead of the sidecar walk
    # below.  Two readers would drift: a basis inherited from yesterday's `account_state` would
    # be re-persisted as `operator_fill` (losing the "not typed today" fact) and a full
    # liquidation would never clear the number (the round seed copies the previous state
    # verbatim).  `_entry_cost_basis_and_source_from_sidecar` survives only as the low-level
    # SIDECAR read pinned by the bounded-walk unit tests; no round path calls it.
    def _entry_cost_basis_from_sidecar(
        self, run_dir: Optional[str]
    ) -> Optional[Dict[str, float]]:
        """This session's operator weighted cost basis, or None (no sidecar / empty)."""
        prices, _source_date = self._entry_cost_basis_and_source_from_sidecar(run_dir)
        return prices

    def _entry_cost_basis_and_source_from_sidecar(
        self, run_dir: Optional[str]
    ) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
        """`(prices, source_date)` for this session's operator weighted cost basis.

        (Phase A carry-over, 2026-11-30) `source_date` is the dated directory the winning
        sidecar lives in and may be EARLIER than this session: a deploy never writes
        `operator_holdings.json`, so the next trading day has no sidecar of its own and Stage 2
        carries the last entered basis forward (bounded by
        `ENTRY_PRICES_BACKFILL_MAX_SESSIONS`).  Callers MUST disclose it in
        `account_state.entry_cost_basis_source_date` rather than presenting the carried value
        as if it had been entered today.
        """
        try:
            return self.storage.operator_entry_prices_with_source_for_run_dir(run_dir)
        except Exception as exc:  # provenance must never block a round
            logging.warning("[ENTRY COST BASIS] 读取边车失败（忽略）: %s", exc)
            return None, None

    def _resolve_round_entry_cost_basis(
        self,
        val_date: Optional[str],
        strat_key: Optional[str],
        univ_key: Optional[str],
    ) -> Dict[str, Any]:
        """This round's cost basis, read through the ONE reader `resolve_entry_cost_basis`.

        Precedence (owned by `storage`, never re-implemented here): this session's sidecar ->
        `prior_state` inheritance (unbounded) -> bounded `sidecar_backfill`.  The returned map
        is already restricted to symbols this book holds AND the previous book held, so a full
        liquidation drops the number and a re-entry starts blank -- the reason the round path
        must NOT filter by hand.

        Returns the resolver's dict unchanged (`entry_prices` = the resolved cost basis,
        `entry_prices_source_date`, `entry_cost_basis_source`, `entry_price_approx`,
        `entry_price_reference`).  An empty dict means "could not resolve: disclose nothing".
        Warn-only: a bookkeeping read must never refuse a round.
        """
        try:
            resolved = self.storage.resolve_entry_cost_basis(
                val_date, strategy_key=strat_key, universe_key=univ_key
            )
        except Exception as exc:  # provenance must never block a round
            logging.warning("[ENTRY COST BASIS] 解析成本基准失败（忽略）: %s", exc)
            return {}
        return resolved if isinstance(resolved, dict) else {}

    @staticmethod
    def _round_entry_cost_basis_source_date(
        resolved: Mapping[str, Any],
    ) -> Optional[str]:
        """`entry_cost_basis_source_date` to persist, or None for a same-session entry.

        ONLY an inherited / backfilled basis is stamped with the day it was actually typed
        (`prior_state` / `sidecar_backfill`).  An `operator_fill` value belongs to THIS round,
        so it must carry no source date at all: the ABSENCE of the key is what distinguishes
        "typed today" from "carried over" on disk.
        """
        source = resolved.get(ENTRY_COST_BASIS_SOURCE_FIELD)
        if not source or source == ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL:
            return None
        source_date = resolved.get(ENTRY_PRICES_SOURCE_DATE_FIELD)
        return str(source_date) if source_date else None

    @classmethod
    def _apply_entry_cost_basis_state(
        cls,
        state: Dict[str, Any],
        entry_prices: Optional[Mapping[str, Any]],
        *,
        source: Optional[str] = None,
        source_date: Optional[str] = None,
        reference: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """Merge ONE resolved cost basis into an `account_state` dict, in place.

        `entry_prices` here is the RESOLVED cost basis (`resolve_entry_cost_basis`'s
        `entry_prices`), NEVER `account_state.entry_prices`: this method never writes, reads
        for comparison, or deletes the engine's rolling reference map.  That separation is the
        whole point of the ledger discipline -- the operator's weighted cost and the engine's
        reference price must not be able to overwrite each other.

        Keys written:
          * `entry_cost_basis` -- the merged map;
          * `entry_cost_basis_source` -- `operator_fill` / `prior_state` / `sidecar_backfill`;
          * `entry_cost_basis_source_date` -- ONLY when supplied, i.e. only for a basis that did
            not originate in this round (see `_round_entry_cost_basis_source_date`).

        An EMPTY basis CLEARS all three.  The round seed copies the previous
        `account_state.json` verbatim (`_seed_round_account_state`), so without the clear a
        fully liquidated book would keep yesterday's map and present it as still in force.

        `reference` marks the DISCLOSED approximation on each affected symbol's lifecycle
        state -- `entry_price_approx`, the flag `common/position_lifecycle.py` already
        persists -- and a symbol that DOES carry a real cost has that stale flag cleared.
        `entry_price` / `peak_price` are never re-anchored here (Phase A contract).

        Returns True when the dict actually changed, so callers can skip a pointless rewrite.
        """
        if not isinstance(state, dict):
            return False
        changed = False
        basis = cls._entry_price_map(entry_prices)
        if basis:
            if state.get(ENTRY_COST_BASIS_FIELD) != basis:
                state[ENTRY_COST_BASIS_FIELD] = basis
                changed = True
            resolved_source = (
                str(source) if source else ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
            )
            if state.get(ENTRY_COST_BASIS_SOURCE_FIELD) != resolved_source:
                state[ENTRY_COST_BASIS_SOURCE_FIELD] = resolved_source
                changed = True
            if source_date:
                if state.get(ENTRY_COST_BASIS_SOURCE_DATE_FIELD) != str(source_date):
                    state[ENTRY_COST_BASIS_SOURCE_DATE_FIELD] = str(source_date)
                    changed = True
            elif ENTRY_COST_BASIS_SOURCE_DATE_FIELD in state:
                state.pop(ENTRY_COST_BASIS_SOURCE_DATE_FIELD, None)
                changed = True
        else:
            for key in (
                ENTRY_COST_BASIS_FIELD,
                ENTRY_COST_BASIS_SOURCE_FIELD,
                ENTRY_COST_BASIS_SOURCE_DATE_FIELD,
            ):
                if key in state:
                    state.pop(key, None)
                    changed = True
        lifecycle = state.get("lifecycle_states")
        if isinstance(lifecycle, dict):
            for symbol in (reference or {}):
                block = lifecycle.get(str(symbol))
                if isinstance(block, dict) and block.get(ENTRY_PRICE_APPROX_FIELD) is not True:
                    block[ENTRY_PRICE_APPROX_FIELD] = True
                    changed = True
            for symbol in basis:
                block = lifecycle.get(str(symbol))
                if isinstance(block, dict) and block.get(ENTRY_PRICE_APPROX_FIELD):
                    block[ENTRY_PRICE_APPROX_FIELD] = False
                    changed = True
        return changed

    def _install_entry_cost_basis(
        self,
        account_state_file: str,
        entry_prices: Optional[Dict[str, float]],
        source_date: Optional[str] = None,
        *,
        source: Optional[str] = None,
        reference: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Write this round's RESOLVED cost basis into `account_state.json`, additively.

        Best-effort and NEVER touching `entry_prices`: a missing/unreadable state file simply
        leaves the ticket's own provenance untouched (the same tolerance `_seed_round_account_state`
        shows), because a bookkeeping write must not refuse a round.

        `entry_prices` is the RESOLVED basis from `_resolve_round_entry_cost_basis` -- never the
        engine's reference map.  `source` is the mechanism that produced it and defaults to
        `operator_fill` for callers that only know the sidecar value.

        `source_date` (Phase A carry-over, 2026-11-30) is the day the cost basis was actually
        entered.  It is written ONLY when supplied, so a same-session value keeps the exact
        pre-carry-over key set and every pre-existing assertion stays byte-identical -- the
        round path enforces that rule by supplying it only for an inherited/backfilled basis
        (`_round_entry_cost_basis_source_date`).

        An empty basis CLEARS the three keys instead (`_apply_entry_cost_basis_state`), and the
        file is left untouched when nothing changed.
        """
        try:
            state = self.storage._load_json(account_state_file, default=None)
            if not isinstance(state, dict):
                return
            if not self._apply_entry_cost_basis_state(
                state,
                entry_prices,
                source=source,
                source_date=source_date,
                reference=reference,
            ):
                return
            self.storage._save_json(account_state_file, state)
        except Exception as exc:  # provenance must never block a round
            logging.warning("[ENTRY COST BASIS] 写入失败（忽略）: %s", exc)

    @staticmethod
    def _row_has_executed_shares(row: Mapping[str, Any]) -> bool:
        """True when a ticket order row actually moves a non-zero share count.

        Zero-share rows (lot-rounded to 0, capped to 0, etc.) never executed a trade and must
        not widen the mismatch audit scope or mark a cost basis as stale against a non-trade.
        Rows that omit share fields altogether default to True so minimal unit-test fixtures
        keep their documented behaviour.
        """
        if "delta_shares" in row and row["delta_shares"] is not None:
            if isinstance(row["delta_shares"], bool):
                return False
            try:
                val = float(row["delta_shares"])
            except (TypeError, ValueError):
                return False
            return math.isfinite(val) and abs(int(val)) > 0
        if "shares" in row and row["shares"] is not None:
            if isinstance(row["shares"], bool):
                return False
            try:
                val = float(row["shares"])
            except (TypeError, ValueError):
                return False
            return math.isfinite(val) and abs(int(val)) > 0
        if (
            "current_shares" in row
            and row["current_shares"] is not None
            and "target_shares" in row
            and row["target_shares"] is not None
        ):
            if isinstance(row["current_shares"], bool) or isinstance(
                row["target_shares"], bool
            ):
                return False
            try:
                cur = float(row["current_shares"])
                tgt = float(row["target_shares"])
            except (TypeError, ValueError):
                return False
            return math.isfinite(cur) and math.isfinite(tgt) and int(tgt) != int(cur)
        return True

    @staticmethod
    def _ticket_order_symbols(
        ticket_records: Optional[Iterable[Any]],
    ) -> List[str]:
        """Symbols this round actually ORDERED (non-zero BUY / SELL rows), full exits included.

        Third source of the audit's symbol scope: a row that liquidates a position to zero
        shares is exactly the row whose price reference disappears from the post-round
        `entry_prices` map (see `_entry_cost_basis_mismatch`), so the ticket itself has to
        keep it in scope. `HOLD` rows and zero-share orders are ignored here.
        """
        symbols = set()
        for row in ticket_records or ():
            if not isinstance(row, Mapping):
                continue
            if str(row.get("action") or "").upper() not in ("BUY", "SELL"):
                continue
            if not ExecutionService._row_has_executed_shares(row):
                continue
            symbol = str(row.get("symbol") or "").strip()
            if symbol:
                symbols.add(symbol)
        return sorted(symbols)

    @staticmethod
    def _entry_price_map(raw: Any) -> Dict[str, float]:
        """`{symbol: price}` from a raw `entry_prices`-shape map, positive finite only."""
        if not isinstance(raw, Mapping):
            return {}
        prices: Dict[str, float] = {}
        for symbol, value in raw.items():
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if numeric > 0 and math.isfinite(numeric):
                prices[str(symbol)] = numeric
        return prices

    @classmethod
    def _prior_entry_prices_from_state(
        cls, state: Optional[Mapping[str, Any]]
    ) -> Dict[str, float]:
        """`state.prior_state.entry_prices` -- the PREVIOUS round's engine reference.

        Source #2 of the audit's ticket side. A same-day rerun seeds `account_state.json`
        from the earlier instance, whose own post-round map has already dropped everything
        that instance sold; the previous round's reference survives ONLY in this lineage
        block, which is why it is read instead of assumed.
        """
        if not isinstance(state, Mapping):
            return {}
        prior = state.get("prior_state")
        if not isinstance(prior, Mapping):
            return {}
        return cls._entry_price_map(prior.get(ENTRY_PRICES_FIELD))

    @classmethod
    def _merged_entry_prices(cls, *maps: Optional[Mapping[str, Any]]) -> Dict[str, float]:
        """Merge `entry_prices` maps; LATER maps win (positive finite values only)."""
        merged: Dict[str, float] = {}
        for mapping in maps:
            merged.update(cls._entry_price_map(mapping))
        return merged

    @classmethod
    def _entry_cost_basis_mismatch(
        cls,
        state: Optional[Dict[str, Any]],
        *,
        ticket_entry_prices: Optional[Mapping[str, Any]] = None,
        round_symbols: Optional[Iterable[Any]] = None,
        operator_cost_basis: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Dict[str, float]]:
        """Compare the operator basis with the ticket's own `entry_prices`, record-only.

        `diff_pct` is the signed relative difference `(operator - ticket) / ticket * 100`.
        Only symbols present in BOTH maps are compared (a one-sided value is never an
        inconsistency), and only actual differences are reported, so a round whose basis
        agrees with the ticket adds no key at all.

        SCOPE -- the union of every symbol the round touched, NOT just the post-round book:

          * `account_state.entry_cost_basis` (plus optional pre-round `operator_cost_basis`)
            keys -- what the operator typed;
          * this round's `account_state.entry_prices` keys -- the engine's own reference
            (merged by `ticket_entry_prices`, which also carries the PRE-round reference);
          * `round_symbols` -- everything the ticket ordered, SELL-full-exit rows included.

        WHY THE DEPARTED SYMBOLS MUST BE HERE. `entry_prices` is a HOLDINGS-shaped map: the
        child drops a symbol as soon as the round liquidates it. On 2026-11-30/145159 the
        vol-ceiling force exit sold 600900.SH, so post-round `entry_prices` no longer had
        it -- and an audit that iterated only the post-round book lost exactly that row,
        the one whose operator cost (27.825) sat 8.4% below the ticket's 30.38. Its
        reference survives in `prior_state.entry_prices` / the pre-child snapshot, which is
        why the ticket side is the merged map rather than `state["entry_prices"]` alone.
        """
        if not isinstance(state, dict) and operator_cost_basis is None:
            return {}
        state_map = state if isinstance(state, Mapping) else {}
        if operator_cost_basis is None:
            basis = state_map.get(ENTRY_COST_BASIS_FIELD)
        else:
            basis = cls._merged_entry_prices(
                operator_cost_basis, state_map.get(ENTRY_COST_BASIS_FIELD)
            )
        if not isinstance(basis, Mapping) or not basis:
            return {}
        current = state_map.get("entry_prices")
        if ticket_entry_prices is None:
            ticket = cls._merged_entry_prices(
                cls._prior_entry_prices_from_state(state_map), current
            )
        else:
            ticket = cls._merged_entry_prices(ticket_entry_prices, current)

        symbols: List[str] = []
        seen = set()
        for source in (basis, current, round_symbols):
            if source is None:
                continue
            candidates = source.keys() if isinstance(source, Mapping) else source
            for raw_symbol in candidates:
                symbol = str(raw_symbol)
                if not symbol or symbol in seen:
                    continue
                seen.add(symbol)
                symbols.append(symbol)

        mismatches: Dict[str, Dict[str, float]] = {}
        for symbol in symbols:
            if symbol not in basis or symbol not in ticket:
                continue
            try:
                operator_numeric = float(basis[symbol])
                ticket_price = float(ticket[symbol])
            except (TypeError, ValueError):
                continue
            if ticket_price <= 0 or not math.isfinite(operator_numeric):
                continue
            if abs(operator_numeric - ticket_price) <= 1e-9:
                continue
            mismatches[symbol] = {
                "ticket": ticket_price,
                "operator": operator_numeric,
                "diff_pct": (operator_numeric - ticket_price) / ticket_price * 100.0,
            }
        return mismatches

    # ------------------------------------------------------------------
    # (D6', 2026-11-30) Cost-basis HEALTH CHECKS -- read-only, warn-only
    # ------------------------------------------------------------------
    # Three ADDITIVE round fields beside Phase A's `entry_cost_basis_mismatch`:
    #
    #   * `cost_basis_outlier`     -- the operator's weighted cost is >40% away from the
    #                                 latest close ALREADY loaded by the valuation engine;
    #   * `cost_basis_stale`       -- `entry_prices_input_at` predates the round's (only
    #                                 provable) trade date;
    #   * `entry_basis_reset`      -- the ticket's own `entry_prices` reference changed to
    #                                 the operator's basis (>0.1%).
    #
    # HARD CONTRACT (same as Phase A): none of these is a decision input. Nothing here
    # touches an order, a weight, a share count, an exit, or `entry_streak` /
    # `peak_price` / `held_bars`; an exception is a WARNING and the round proceeds. Each
    # block is emitted ONLY when it has something to say, so every pre-D6' summary keeps
    # its exact shape.

    @staticmethod
    def _latest_closes_from_nav(
        *payloads: Optional[Mapping[str, Any]],
    ) -> Dict[str, float]:
        """``symbol -> latest close`` from NAV payloads the round ALREADY computed.

        Reads ``per_symbol[*].raw_close`` (the engine's own mark, `valuation.py`) from the
        Stage-2 mark first and then the Stage-1 gate snapshot.  Deliberately NO new fetch:
        a health check must never turn into a second, drifting price source -- and never
        into network I/O.  Symbols the engine could not mark are simply absent, which the
        outlier check reports as ``price_unavailable`` instead of guessing.
        """
        closes: Dict[str, float] = {}
        for payload in payloads:
            if not isinstance(payload, Mapping):
                continue
            per_symbol = payload.get("per_symbol")
            if not isinstance(per_symbol, Mapping):
                continue
            for symbol, entry in per_symbol.items():
                key = str(symbol)
                if key in closes or not isinstance(entry, Mapping):
                    continue
                try:
                    value = float(entry.get("raw_close"))
                except (TypeError, ValueError):
                    continue
                if value > 0 and math.isfinite(value):
                    closes[key] = value
        return closes

    @staticmethod
    def _parse_cost_basis_date(value: Any) -> Optional[date]:
        """Calendar date of an ISO-8601 stamp (``2026-11-25`` or ``...T02:00:00+00:00``).

        The timestamp's OWN calendar day is used (no timezone conversion): the operator's
        "when did I type this" is compared with a session date, and shifting the stamp into
        another zone could move it across a session boundary for no benefit.
        """
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        text = str(value).strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text).date()
        except ValueError:
            return None

    @staticmethod
    def _cost_basis_outliers(
        cost_basis: Optional[Mapping[str, Any]],
        latest_closes: Optional[Mapping[str, float]],
    ) -> Dict[str, Any]:
        """``{symbol: {cost_basis, latest_close, diff_pct}}`` for >40% deviations.

        ``diff_pct`` is ``(cost_basis / latest_close - 1) * 100`` (percent, signed; -7.4
        means the cost is 7.4% BELOW the close).  Empty when nothing is off, and
        ``{"checked": False, "reason": "price_unavailable"}`` when NO cost-basis symbol has
        a price at all -- "we could not look" must never read as "everything is fine".
        """
        if not cost_basis:
            return {}
        closes = latest_closes or {}
        outliers: Dict[str, Any] = {}
        checked_any = False
        for symbol, raw_cost in cost_basis.items():
            key = str(symbol)
            close = closes.get(key)
            if close is None:
                continue
            try:
                cost = float(raw_cost)
                close_value = float(close)
            except (TypeError, ValueError):
                continue
            if close_value <= 0 or cost <= 0 or not math.isfinite(cost):
                continue
            checked_any = True
            relative = cost / close_value - 1.0
            if abs(relative) <= COST_BASIS_OUTLIER_THRESHOLD:
                continue
            outliers[key] = {
                "cost_basis": cost,
                "latest_close": close_value,
                "diff_pct": relative * 100.0,
            }
        if outliers:
            return outliers
        if not checked_any:
            return {"checked": False, "reason": COST_BASIS_UNCHECKED_PRICE}
        return {}

    @staticmethod
    def _cost_basis_staleness(
        input_at: Any,
        last_trade_dates: Optional[Mapping[str, Any]],
    ) -> Dict[str, Any]:
        """``{symbol: {input_at, last_trade_date}}`` when the cost was typed BEFORE the trade.

        Day granularity on purpose: a same-session input is fresh.  Empty when nothing is
        stale, and ``{"checked": False, "reason": "date_unavailable"}`` when either side of
        the comparison is unavailable -- an unprovable verdict is never reported as clean.
        """
        if not last_trade_dates:
            return {"checked": False, "reason": COST_BASIS_UNCHECKED_DATE}
        input_date = ExecutionService._parse_cost_basis_date(input_at)
        if input_date is None:
            return {"checked": False, "reason": COST_BASIS_UNCHECKED_DATE}
        stale: Dict[str, Any] = {}
        for symbol, raw_last in last_trade_dates.items():
            last_date = ExecutionService._parse_cost_basis_date(raw_last)
            if last_date is None or input_date >= last_date:
                continue
            stale[str(symbol)] = {
                "input_at": str(input_at),
                "last_trade_date": last_date.isoformat(),
            }
        return stale

    @staticmethod
    def _entry_basis_resets(
        cost_basis: Optional[Mapping[str, Any]],
        prior_ticket_entry_prices: Optional[Mapping[str, Any]],
        *,
        source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """``{symbol: {old, new, source}}`` where the ticket's reference basis CHANGED.

        ``old`` is the PRE-round `entry_prices` reference (the deploy path merges
        `account_state.prior_state.entry_prices` with the pre-child snapshot, so a symbol the
        round SOLD OUT -- e.g. 600900.SH, 30.38 -> 27.825 on 2026-11-30/145159 -- still has
        an ``old`` even though the post-round holdings map no longer names it), ``new`` this
        round's `entry_cost_basis`.  Recorded ONLY (no `entry_streak` / `peak_price` /
        `held_bars` reset): the point is to make "the basis moved" auditable, not to change
        what the engine does with it.  A symbol with no provable ``old`` produces nothing:
        an absent reference is not a switch.
        """
        if not cost_basis or not prior_ticket_entry_prices:
            return {}
        resolved_source = str(source) if source else ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL
        resets: Dict[str, Any] = {}
        for symbol, raw_new in cost_basis.items():
            old_raw = prior_ticket_entry_prices.get(symbol)
            if old_raw is None:
                old_raw = prior_ticket_entry_prices.get(str(symbol).upper())
            if old_raw is None:
                continue
            try:
                old = float(old_raw)
                new = float(raw_new)
            except (TypeError, ValueError):
                continue
            if old <= 0 or new <= 0 or not (math.isfinite(old) and math.isfinite(new)):
                continue
            if abs(new - old) / old * 100.0 <= COST_BASIS_RESET_THRESHOLD_PCT:
                continue
            resets[str(symbol)] = {
                "old": old,
                "new": new,
                "source": resolved_source,
            }
        return resets

    @classmethod
    def _cost_basis_health_checks(
        cls,
        cost_basis: Optional[Mapping[str, Any]],
        *,
        latest_closes: Optional[Mapping[str, float]] = None,
        input_at: Any = None,
        last_trade_dates: Optional[Mapping[str, Any]] = None,
        prior_ticket_entry_prices: Optional[Mapping[str, Any]] = None,
        source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """The three D6' blocks that apply this round (possibly none).

        ``cost_basis`` is the sidecar's weighted cost.  ``None``/empty means the operator
        supplied no basis: NO key is produced (not even a ``checked`` marker) and nothing
        is compared -- an absent input is not a verdict.  Each block is built in its own
        ``try`` so one malformed cell can never suppress the others or fail the round.
        """
        if not cost_basis:
            return {}
        blocks: Dict[str, Any] = {}

        try:
            outliers = cls._cost_basis_outliers(cost_basis, latest_closes)
        except Exception as exc:  # warn-only: never block a round
            logging.warning("[COST BASIS HEALTH] cost_basis_outlier 生成失败（忽略）: %s", exc)
            outliers = {}
        if outliers:
            blocks["cost_basis_outlier"] = outliers

        try:
            stale = cls._cost_basis_staleness(input_at, last_trade_dates)
        except Exception as exc:
            logging.warning("[COST BASIS HEALTH] cost_basis_stale 生成失败（忽略）: %s", exc)
            stale = {}
        if stale:
            blocks["cost_basis_stale"] = stale

        try:
            resets = cls._entry_basis_resets(
                cost_basis, prior_ticket_entry_prices, source=source
            )
        except Exception as exc:
            logging.warning("[COST BASIS HEALTH] entry_basis_reset 生成失败（忽略）: %s", exc)
            resets = {}
        if resets:
            blocks["entry_basis_reset"] = resets

        if blocks:
            logging.info(
                "[COST BASIS HEALTH] 只读体检：%s（不参与下单 / 权重 / 离场）",
                ", ".join(sorted(blocks)),
            )
        return blocks

    def _ticket_entry_prices(self, account_state_file: str) -> Dict[str, float]:
        """The ticket's own `entry_prices` reference map currently in `account_state.json`.

        Read BEFORE the child runs: the child rewrites this file (and sets `entry_prices`
        for newly opened positions), so a post-child read could no longer tell "the basis
        the operator replaced" from "the basis the engine just wrote".
        """
        try:
            state = self.storage._load_json(account_state_file, default=None)
        except Exception as exc:
            logging.warning("[ENTRY COST BASIS] 读取票面 entry_prices 失败（忽略）: %s", exc)
            return {}
        if not isinstance(state, Mapping):
            return {}
        raw = state.get(ENTRY_PRICES_FIELD)
        if not isinstance(raw, Mapping):
            return {}
        prices: Dict[str, float] = {}
        for symbol, value in raw.items():
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if numeric > 0 and math.isfinite(numeric):
                prices[str(symbol)] = numeric
        return prices

    def _entry_prices_input_at_from_sidecar(self, run_dir: Optional[str]) -> Optional[str]:
        """`entry_prices_input_at` from the SAME sidecar that supplied the prices, or None.

        The precedence walk is `storage`'s (`_operator_sidecar_envelopes`), not a second
        copy of it: the prices and their stamp must come from one file, or a cost basis
        could be paired with another instance's timestamp.
        """
        try:
            for envelope in self.storage._operator_sidecar_envelopes(run_dir):
                if self.storage._entry_prices_from_envelope(envelope) is None:
                    continue
                value = envelope.get(ENTRY_PRICES_INPUT_AT_FIELD)
                if value is None:
                    return None
                text = str(value).strip()
                return text or None
        except Exception as exc:  # provenance only: never block a round
            logging.warning("[ENTRY COST BASIS] 读取 entry_prices_input_at 失败（忽略）: %s", exc)
        return None

    @staticmethod
    def _last_trade_dates_from_ticket(
        ticket_payload: Any,
        ticket_records: Optional[Sequence[Mapping[str, Any]]],
        *,
        session_date: Optional[str],
    ) -> Dict[str, str]:
        """``symbol -> date of the most recent trade this round can PROVE``, traded rows only.

        There is no broker fill channel in this system (see `storage.py`), so two dates
        exist: the round's own session and the ticket envelope's `execution_date`.
        `execution_date` names the PLANNED FUTURE open, so treating it as "already traded"
        would flag every same-session cost input as stale; it is therefore used only when it
        does not post-date the session (a replay / backdated ticket).  Symbols with no traded
        row get no entry at all -- an untouched position's cost basis has no new trade to be
        stale against, and inventing one would make the field pure noise.
        """
        traded = set()
        for row in ticket_records or ():
            if not isinstance(row, Mapping):
                continue
            if str(row.get("action") or "") not in ("BUY", "SELL"):
                continue
            if not ExecutionService._row_has_executed_shares(row):
                continue
            symbol = str(row.get("symbol") or "").strip()
            if symbol:
                traded.add(symbol)
        if not traded:
            return {}
        reference = str(session_date or "").strip()
        if not reference:
            return {}
        session_parsed = ExecutionService._parse_cost_basis_date(reference)
        if isinstance(ticket_payload, Mapping) and session_parsed is not None:
            declared = ExecutionService._parse_cost_basis_date(
                ticket_payload.get("execution_date")
            )
            if declared is not None and declared <= session_parsed:
                reference = declared.isoformat()
        return {symbol: reference for symbol in sorted(traded)}

    @staticmethod
    def _install_prior_state(
        container: Dict[str, Any], carried: Optional[Dict[str, Any]]
    ) -> None:
        """Install `_carry_forward_account_state`'s result the way Stage 2 records it.

        `carried` is the (D2) resolver-selected snapshot -- the newest SUCCESSFUL,
        `as_of`-consistent, same-engine state -- plus its `prior_state_source` audit
        block. Stage 2's shape puts the SNAPSHOT in `prior_state` and the provenance
        NEXT TO IT at the top level, so this mirrors that split:

          * `prior_state`         <- the snapshot (its embedded `prior_state_source`
                                     removed, so the block is not duplicated one level
                                     deeper on every round);
          * `prior_state_source`  <- `path` / `as_of` / `run_date` / `instance` /
                                     `run_status` / `base_version` / `selection_reason`
                                     / `skipped[*]` (every rejected candidate + reason).

        No version field is touched: the snapshot is copied verbatim, never re-stamped
        (`docs/lv7_prior_state_contract.md` §5.4). A no-op on `None`.
        """
        if not isinstance(carried, dict) or not carried:
            return
        source = carried.get("prior_state_source")
        snapshot = {k: v for k, v in carried.items() if k != "prior_state_source"}
        if snapshot:
            container["prior_state"] = snapshot
        if isinstance(source, dict) and source:
            container["prior_state_source"] = dict(source)

    def _clock_observability(
        self,
        valuation_date: str,
        universe_file: Optional[str],
        custom_symbols: Optional[List[str]],
        as_of_source: str,
    ) -> Dict[str, Any]:
        """Design §9 fields this layer owns: tz-aware UTC + market-local + session + as_of.

        The live stage scripts already persist a richer `clock` block through
        `common/cli_utils.persist_run_metadata`; this block is the COMPLETION that
        guarantees the fields exist even when the child failed before writing them
        (a refusal happens after the banner but before the report in some paths).
        Callers merge with `setdefault`, so the child's authoritative values win.
        """
        market_clock = _market_clock_module()
        symbols = self._symbols_for_valuation_clock(universe_file, custom_symbols)
        markets = self.storage.market_clock_markets(symbols=symbols)
        primary = markets[0] if markets else "china"
        block = market_clock.market_now(primary).stamp().to_dict()
        # `as_of_trading_date` must describe THIS run's valuation (a replay pins an
        # older session), while the clock's own answer is kept for audit.
        block["clock_as_of_trading_date"] = block.get("as_of_trading_date")
        block.update(
            {
                "as_of_trading_date": valuation_date,
                "as_of_source": as_of_source,
                "expected_last_session": valuation_date,
                "markets": markets,
                "source": "web/livetrading",
            }
        )
        return block

    @staticmethod
    def _not_checked_freshness(valuation_date: str, stage: str) -> Dict[str, Any]:
        """Honest placeholder when the child persisted no `freshness_summary`.

        `NOT_CHECKED` is deliberately NOT `PASS`: a missing audit block must not read
        as "the bars were verified".
        """
        return {
            "stage": stage,
            "status": "NOT_CHECKED",
            "expected_session": valuation_date,
            "reason": "子进程未持久化 freshness_summary（可能在其之前失败）；NOT_CHECKED 不是 PASS",
            "source": "web/livetrading",
        }

    def _merge_observability(
        self,
        summary: Dict[str, Any],
        *,
        valuation_date: str,
        universe_file: Optional[str],
        custom_symbols: Optional[List[str]],
        as_of_source: str,
        stage: str,
    ) -> Dict[str, Any]:
        """Fill in §9 fields the child did not write, then log them for the operator.

        A MERGE: the child's `clock` / `freshness_summary` (written by
        `persist_run_metadata`) survive verbatim; only missing keys are added.
        """
        block = self._clock_observability(valuation_date, universe_file, custom_symbols, as_of_source)
        existing_clock = summary.get("clock")
        if isinstance(existing_clock, dict):
            for key, value in block.items():
                existing_clock.setdefault(key, value)
            clock_block = existing_clock
        else:
            summary["clock"] = block
            clock_block = block

        if not isinstance(summary.get("freshness_summary"), dict):
            summary["freshness_summary"] = self._not_checked_freshness(valuation_date, stage)

        print(
            f"[OBSERVABILITY] stage={stage} utc={clock_block.get('utc_now')} "
            f"local={clock_block.get('local_now')} session={clock_block.get('session')} "
            f"as_of={valuation_date} ({as_of_source}) "
            f"freshness={summary['freshness_summary'].get('status')}"
        )
        return clock_block

    def _apply_intraday_observability(
        self,
        summary: Dict[str, Any],
        block: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Persist the 5m verdict into `summary.json` and its `freshness_summary`.

        Case 11 (§12) requires the affected symbols to be visible in the freshness
        audit, so a 0-row run names them there instead of leaving a blank that reads
        like "nothing to report".
        """
        observability = summary.get("observability")
        if not isinstance(observability, dict):
            observability = {}
            summary["observability"] = observability
        observability["intraday_5m"] = block

        fresh = summary.get("freshness_summary")
        if isinstance(fresh, dict) and block.get("requested") and not block.get("enabled"):
            fresh["intraday_5m"] = {
                "status": "UNAVAILABLE",
                "enabled": False,
                "rows_5m": block.get("rows_5m"),
                "symbols_unavailable": list(block.get("symbols_unavailable") or []),
                "reason": block.get("reason"),
            }
        return block

    @staticmethod
    def _as_of_args(explicit_as_of: Optional[str]) -> List[str]:
        """`--as-of-date` argv fragment: **only** for an explicitly requested session.

        Omitting it (the normal live case) is what makes the child runner resolve the
        session from the market clock, since `resolve_live_clock_context` only takes
        the `explicit` branch when the flag is present.  A user-supplied date is
        forwarded verbatim -- it is a deliberate replay of that session, and the
        child's own gate validates it (trading day, close already published).
        """
        return ["--as-of-date", explicit_as_of] if explicit_as_of else []

    def _resolve_universe(
        self,
        universe_file: Optional[str],
        custom_symbols: Optional[List[str]],
        run_dir: str,
    ) -> str:
        """Resolve universe file path or materialize custom symbols to a universe file."""
        # 1. If an actual preset universe file was selected, resolve it
        located = self._locate_universe_file(universe_file)
        if located:
            return located

        # 2. If custom symbols are provided (or custom universe selected), materialize them cleanly
        if custom_symbols and len(custom_symbols) > 0:
            custom_path = os.path.join(run_dir, "resolved_universe.txt")
            with open(custom_path, "w", encoding="utf-8") as f:
                f.write("# ==============================================================================\n")
                f.write(f"# Auto-generated custom universe: {datetime.now(timezone.utc).isoformat()}\n")
                f.write("# ==============================================================================\n")
                for s in custom_symbols:
                    if s and s.strip():
                        clean_sym = s.strip().upper()
                        stock_name = get_stock_name(clean_sym)
                        if stock_name and not is_placeholder_stock_name(stock_name, clean_sym):
                            f.write(f"# {stock_name}\n")
                        f.write(f"{clean_sym}\n")
            return custom_path

        # Default fallback: China Core-Satellite 22
        default_u = os.path.join(self.storage.repo_root, "docs", "universe", "china", "core_satellite_22_stocks.txt")
        return default_u

    def _resolve_strategy(self, strategy_file: str) -> str:
        """Resolve strategy file path relative to strategy_dir or repo_root."""
        if os.path.isabs(strategy_file) and os.path.exists(strategy_file):
            return strategy_file
        candidate = os.path.join(self.storage.strategy_dir, strategy_file)
        if os.path.exists(candidate):
            return candidate
        candidate_repo = os.path.join(self.storage.repo_root, strategy_file)
        if os.path.exists(candidate_repo):
            return candidate_repo
        return strategy_file

    def _get_subprocess_env(self, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        env = dict(os.environ)
        # Ensure repo root is on PYTHONPATH for common/ and pipeline/ imports
        existing_pythonpath = env.get("PYTHONPATH", "")
        paths = [self.storage.repo_root]
        if existing_pythonpath:
            paths.append(existing_pythonpath)
        env["PYTHONPATH"] = os.path.pathsep.join(paths)
        # (2026-11-15 incident) THE CHILD MUST NOT BLOCK-BUFFER ITS STDOUT.
        #
        # WHY. `run_health_check` captures the child's output through a PIPE, and CPython
        # block-buffers a non-tty stdout (~8 KB). The 2026-11-15 run had been working for
        # 30+ minutes and had flushed NOTHING: the parent's `proc.stdout` stayed empty and
        # the operator, with no line of progress to read, correctly concluded "hung". The
        # same buffering is why the timeout path could not report how far the child got.
        #
        # `PYTHONUNBUFFERED=1` (read by the child's interpreter before it starts) forces
        # line-unbuffered stdout/stderr, so every `print()` reaches the pipe as it happens.
        # That makes the partial output attached to a `TimeoutExpired` REAL progress, and is
        # the precondition for any future live streaming through this module.
        #
        # It is set UNCONDITIONALLY (overriding an inherited `PYTHONUNBUFFERED=0`): a
        # buffered child is exactly the defect, and no caller here benefits from batching.
        #
        # Encoding is deliberately NOT forced (`PYTHONIOENCODING`): tracked code has no
        # precedent for it (the only hits are inside a third-party venv), and pinning
        # `utf-8` here would silently change how a child writes Chinese gate messages on a
        # non-UTF-8 host -- a separate decision, not part of this fix.
        env["PYTHONUNBUFFERED"] = "1"
        if extra:
            env.update({str(k): str(v) for k, v in extra.items()})
        return env

    # --------------------------------------------------------------------------
    # (NAV) Dividend-aware valuation, delegated to `valuation.compute_nav`
    # --------------------------------------------------------------------------
    def _nav_refusal(
        self,
        reason: str,
        detail: str,
        *,
        exc: Optional[BaseException] = None,
        book: Optional[Mapping[str, Any]] = None,
        as_of: Optional[str] = None,
    ) -> NavValuationError:
        """Build the operator-facing refusal for one failure class.

        The class-specific headline/hint pair comes from `_NAV_REASON_TEXT`, so a missing
        CACHE can never be reported with the stale-price wording (and vice versa).  The
        machine-readable class also lands in `nav_warnings` as ``reason=<class>: ...``.
        """
        headline, hint = _NAV_REASON_TEXT.get(reason, _NAV_REASON_TEXT[NAV_REASON_OTHER])
        message = f"实盘调仓已中止（净值估值失败）：{headline}。\n原因：{detail}\n处理建议：{hint}"
        logging.error(
            "[nav] 拒绝部署: reason=%s as_of=%s symbols=%s detail=%s",
            reason,
            as_of,
            sorted(book or {}),
            detail,
            exc_info=exc if exc is not None else False,
        )
        return NavValuationError(
            message,
            reason=reason,
            detail=detail,
            nav_warnings=[f"reason={reason}: {detail}"],
        )

    def _refresh_held_book_daily_bars(
        self,
        book: Mapping[str, Any],
        *,
        as_of: str,
        provider: str,
        refresh_data: bool = True,
    ) -> Dict[str, Any]:
        """(LV11b) Bring the HELD BOOK's daily bars up to ``as_of`` before the preset marks it.

        THE SEAM THIS FILLS.  The preset is the first cache reader of a round; the child's
        refresh ran minutes later.  On the first run of every new ``as_of`` date the mark
        therefore fail-fasted on the PREVIOUS session's bar, the gate degraded and Stage 2
        refused -- while the next run, whose cache the child had since patched, succeeded.
        This call closes that race on the HELD BOOK only (see
        `refresh_held_book_daily_bars` for the primitive, the skip rules and the honesty
        contract).

        It is deliberately NOT a fallback: a symbol that still has no ``as_of`` bar after
        this call makes `compute_nav` raise exactly as before, so "the refresh ran" can
        never be mistaken for "the book is markable" (缺失 ≠ 未触发).  It also never
        substitutes the form NAV or a previous round's snapshot -- Test C in
        `pipeline/tests/test_stage1_nav_prestaging.py` fails if that is ever added.

        ``refresh_data=False`` is honoured: the operator's "do not touch the network"
        switch travels to the child as ``--no-refresh-data``, and a pre-refresh that went
        to the network anyway would silently override it.  The preset then fails closed on
        whatever the cache holds -- the honest answer to "you told me not to refresh".
        """
        symbols = [sym for sym in _shares_book(book) if not is_cash_symbol(sym)]
        if not symbols:
            print(
                "[ExecutionService] (LV11) 持仓日线预刷新跳过: reason=no_equity_in_book "
                "（账本里只有现金/流动性代理，无需行情）"
            )
            return {"status": "skipped", "reason": "no_equity_in_book", "symbols": []}
        if not refresh_data:
            print(
                "[ExecutionService] (LV11) 持仓日线预刷新跳过: reason=refresh_data_disabled "
                "（操作员已关闭行情刷新；预置将按缓存现状估值，缺 as_of bar 时按陈旧价格失败关闭）"
            )
            return {"status": "skipped", "reason": "refresh_data_disabled", "symbols": symbols}

        # The refresh primitive is China-only (BaoStock/EastMoney) -- the same gate the
        # child's `refresh_stage1_data` applies.  The market comes from the ONE owner of
        # market inference (`StorageManager.market_clock_markets`), never re-derived here.
        markets_fn = getattr(self.storage, "market_clock_markets", None)
        markets = list(markets_fn(symbols=symbols) or []) if callable(markets_fn) else []
        market = markets[0] if markets else "china"

        summary = refresh_held_book_daily_bars(
            getattr(self.storage, "cache_dir", None),
            symbols,
            as_of=as_of,
            market=market,
            data_provider=provider,
        )
        if summary.get("status") == "completed":
            fetch_errors = summary.get("fetch_errors") or {}
            per_namespace = summary.get("per_namespace") or {}
            # LV19 §4: `per_namespace` is MANDATORY output, not decoration -- `fetch_errors=none`
            # alone was read as "every namespace is fresh" on 2026-11-05 while the namespace
            # `compute_nav` reads had been skipped. `strict_namespace` is printed next to it so the
            # operator can see WHICH namespace carried the zero-day requirement.
            print(
                f"[ExecutionService] (LV11) 持仓日线预刷新完成: as_of={as_of} "
                f"symbols={symbols} fetch_errors={sorted(fetch_errors) or 'none'} "
                f"strict_namespace={summary.get('strict_namespace') or '<unresolved>'} "
                f"per_namespace={per_namespace or '{}'} "
                f"(仅账本内标的；Stage 1 仍会做全 universe 刷新)"
            )
        else:
            print(
                f"[ExecutionService] (LV11) 持仓日线预刷新未执行: "
                f"reason={summary.get('reason')} symbols={symbols} "
                f"(继续预置估值快照；若缓存缺 as_of bar 将按陈旧价格失败关闭)"
            )
        return summary

    def _valuation_cache(self, *, book=None, as_of=None):
        """Read-only live cache handle; a missing file is `cache_uninitialized`, not stale."""
        cache_dir = getattr(self.storage, "cache_dir", None)
        try:
            return open_live_valuation_cache(cache_dir)
        except FileNotFoundError as exc:
            raise self._nav_refusal(
                NAV_REASON_CACHE_UNINITIALIZED,
                f"cache_db_missing: {cache_dir} (<cache_dir>/cache.duckdb 不存在；"
                f"DuckDBCache 以只读打开，因此不会自动建库)",
                exc=exc,
                book=book,
                as_of=as_of,
            ) from exc
        except Exception as exc:
            raise self._nav_refusal(
                NAV_REASON_CACHE_UNINITIALIZED,
                f"cache_open_failed: {cache_dir}: {type(exc).__name__}: {exc}",
                exc=exc,
                book=book,
                as_of=as_of,
            ) from exc

    @staticmethod
    def _classify_nav_exception(exc: BaseException) -> Tuple[str, str]:
        """``(reason, detail)`` for any exception raised while marking the book.

        Ordered most-specific first.  `StalePriceError` is a ``ValueError`` subclass, so it
        must be tested before the generic ``ValueError`` branch -- otherwise a stale bar
        would be reported as bad operator input.
        """
        detail = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, MissingCashError):
            return NAV_REASON_MISSING_CASH, detail
        if isinstance(exc, StalePriceError):
            return NAV_REASON_STALE_PRICE, detail
        text = str(exc)
        if type(exc).__name__ == "UnknownAdjustBasisError" or "stored data has basis" in text:
            return NAV_REASON_ADJUST_BASIS, detail
        if "Catalog Error" in text or "does not exist" in text:
            # A table vanished between the structural probe and the read (or the probe was
            # skipped for a duck-typed cache): same cure, same class.
            return NAV_REASON_CACHE_UNINITIALIZED, detail
        if isinstance(exc, ValueError):
            return NAV_REASON_INPUT, detail
        return NAV_REASON_OTHER, detail

    def _compute_nav_result(
        self,
        book: Mapping[str, int],
        *,
        as_of: str,
        cash: Optional[float],
        provider: str,
        nav_override: Optional[float] = None,
        anchors: Optional[Mapping[str, str]] = None,
    ):
        """``NavResult`` for ``book``; any failure becomes a classified `NavValuationError`."""
        cache = self._valuation_cache(book=book, as_of=as_of)
        try:
            structure = cache_structure_reason(cache)
        except Exception as exc:  # corrupt file / unreadable table: same cure as "empty"
            raise self._nav_refusal(
                NAV_REASON_CACHE_UNINITIALIZED,
                f"cache_probe_failed: {type(exc).__name__}: {exc}",
                exc=exc,
                book=book,
                as_of=as_of,
            ) from exc
        if structure:
            raise self._nav_refusal(
                NAV_REASON_CACHE_UNINITIALIZED,
                f"cache_structure={structure} (ohlcv_bars/adjust_factors 缺失或零行)",
                book=book,
                as_of=as_of,
            )
        try:
            return compute_nav(
                dict(book),
                as_of=as_of,
                cache=cache,
                cash=cash,
                anchors=dict(anchors or {}),
                nav_override=nav_override,
                provider=provider,
            )
        except Exception as exc:
            reason, detail = self._classify_nav_exception(exc)
            raise self._nav_refusal(reason, detail, exc=exc, book=book, as_of=as_of) from exc

    def _derive_anchors(
        self,
        book: Mapping[str, int],
        *,
        as_of: str,
        strategy_key: Optional[str],
        universe_key: Optional[str],
        exclude_dir: Optional[str] = None,
    ) -> Tuple[Dict[str, str], List[str]]:
        """``(anchors, missing)`` -- start of each held symbol's CURRENT holding spell.

        SEMANTICS: ``anchors[symbol]`` is the archived session, STRICTLY before ``as_of``,
        of the most recent 0 -> >0 transition in that symbol's book -- i.e. the start of
        the CURRENT holding spell, not the earliest-ever appearance of the symbol.  A name
        that was sold and later re-bought is a NEW spell: keeping the stale pre-exit date
        would let ``factor_mark / factor_anchor`` fold in every dividend paid while the
        position was flat, crediting it with distributions it was never entitled to
        (over-valuation).  Real evidence: ``601728.SH`` is held 2026-10-20..11-30, flat
        2026-12-01..12-10, re-entered 2026-12-11 in the live archive; anchoring it to
        2026-10-20 marks a fresh one-day old position as a three-month holding.

        WHY THIS EXISTS: the engine's total-return mark is
        ``shares x raw_close x (factor_mark / factor_anchor)``, and ``factor_hfq`` is
        monotone increasing, so the anchor MUST be the day the position was opened.
        Without one the engine now degrades to raw (a lower bound, dividends excluded).
        A lower bound under-sizes every order slightly, which is far safer than the
        alternative, but it is still an avoidable error -- and this station already
        archives every session's book, so the open date is recoverable.

        Resolution is deliberately reuse-only (no new path logic): `StorageManager`
        already owns the archive layout via `list_runs`, `_load_snapshot_holdings`
        (that session's pre-trade `holdings.json`) and `extract_post_run_holdings`
        (fallback for pre-`holdings.json` archives).  Scanned oldest -> newest, keeping a
        per-symbol OPEN flag: ``held > 0`` opens a spell and records that session's date,
        ``held == 0`` closes it and drops the anchor.  The resolution granularity is the
        SESSION: the known books of one date are unioned, and only a session in which NO
        known book holds the symbol ends the spell.  That is required, not cosmetic --
        a sibling dir of the same date can carry an empty pre-trade book
        (`2026-10-19/summary.json` declares `date=2026-10-20`), and sibling order inside a
        date is write-time, not chronological, so replaying books one by one would let an
        empty seed close a spell that never ended.  A key MISSING from a KNOWN book counts
        as 0 -- that is exactly how the 2026-12-01..12-10 flat stretch of ``601728.SH`` is
        recorded -- so a flat session is as informative as a held one and the WHOLE
        pre-``as_of`` history must be walked; there is no early exit once every symbol has
        an anchor (that shortcut is only sound for "earliest ever").  Every symbol is
        resolved independently (a book built over several rounds gets per-name anchors).

        An UNKNOWN book (both `_load_snapshot_holdings` and the legacy fallback return
        None) says nothing about any symbol: the session is skipped WITHOUT closing any
        spell, otherwise an unreadable snapshot would invent a sell.

        DISCLOSED APPROXIMATION (legacy fallback only): `extract_post_run_holdings` may
        return a TICKET-derived book, which is a ``next_open`` PLAN -- its
        ``post_holdings.meta.json`` sidecar marks it ``source: "ticket"`` -- whose zeros are
        targets, not fills.  A planned flat on a name that is in fact still held ENDS the
        spell early, making the derived anchor LATER than the truth: a lower bound on the
        dividend credit, the same safe direction as ``anchor_unavailable``.  It only
        affects archives that carry no pre-trade `holdings.json`, which is why the
        snapshot is always preferred.

        Best effort by design: an unreadable/empty archive yields ``({}, missing)`` and
        the engine reports ``anchor_unavailable`` -- never a guessed date.
        """
        wanted = set(book)
        if not wanted or not strategy_key or not universe_key:
            return {}, sorted(wanted)
        try:
            runs = self.storage.list_runs(
                strategy_key=strategy_key, universe_key=universe_key, require_both=True
            )
        except Exception as exc:  # corrupt archive must not block a valuation
            logging.warning("[nav] 建仓日回溯失败（忽略，按裸价下限估值）：%s", exc)
            return {}, sorted(wanted)

        # Oldest first.  Order WITHIN a date is not trusted (see the union below), so the
        # sort is by `date` alone -- exactly the pre-existing ordering.
        ordered = sorted(
            (r for r in runs if r.get("path") and r.get("date")),
            key=lambda r: str(r.get("date")),
        )
        exclude = os.path.abspath(exclude_dir) if exclude_dir else None
        #: date -> symbols seen > 0 in ANY known book of that session.  A session is
        #: UNIONED rather than replayed run-by-run because sibling dirs of one date are
        #: not reliably in chronological order: the live archive's `2026-10-19/` carries
        #: `summary.date=2026-10-20` (the as_of it was planned for) with an EMPTY pre-trade
        #: book, and `_instance_sort_key` sorts it AFTER the real `2026-10-20/` book of the
        #: same stamp -- replaying it last would close a spell that never ended and push
        #: that name's anchor one day forward.  Positions in this archive are recorded
        #: PRE-trade and A-shares are T+1, so "held on any known book of the day" is the
        #: day's state; a FULLY flat session (every known book 0) still closes the spell.
        held_by_date: Dict[str, set] = {}
        for run in ordered:
            run_path = str(run.get("path"))
            if exclude and os.path.abspath(run_path) == exclude:
                continue  # the run being written right now is not history
            date_val = str(run.get("date"))
            if date_val >= as_of:
                # `>=`, not `>` (L2.62): same-day runs are now *sibling instance dirs*
                # (`<date>/<HHMMSS>/`), not the single flat dir.  A symbol first seen in
                # one of them may well have been opened during today's own session, so
                # today's date is NOT a usable anchor date -- anchoring to it would make
                # the total-return ratio identically 1.0 while *claiming* `total_return`
                # in `dividend_basis`, i.e. silently reporting a raw valuation as if it
                # were dividend-inclusive.  Excluding the whole day keeps that case on
                # the honest `anchor_unavailable` -> raw path (a lower bound).
                break
            snapshot = self.storage._load_snapshot_holdings(run_path)
            if snapshot is None:
                snapshot = self.storage.extract_post_run_holdings(run_path)
            if snapshot is None:
                # UNKNOWN, not flat: no information about any symbol, so no spell may be
                # closed here (a missing/unreadable snapshot must never read as "sold").
                continue
            held = _shares_book(snapshot)
            held_today = held_by_date.setdefault(date_val, set())
            held_today.update(s for s in wanted if held.get(s, 0) > 0)
        anchors: Dict[str, str] = {}
        #: symbols currently inside an open holding spell (started, not yet closed)
        open_spells: set = set()
        for date_val in sorted(held_by_date):
            held_today = held_by_date[date_val]
            for symbol in wanted:
                if symbol in held_today:
                    if symbol not in open_spells:
                        open_spells.add(symbol)
                        anchors[symbol] = date_val
                else:
                    # A key missing from every known book of a KNOWN session is 0: the
                    # position is flat, so the spell is over and any earlier anchor stale.
                    open_spells.discard(symbol)
                    anchors.pop(symbol, None)
        return anchors, sorted(wanted - set(anchors))

    @staticmethod
    def _nav_payload(
        *,
        nav: float,
        nav_source: str,
        nav_computed: Optional[float],
        equity: Optional[float],
        cash: Optional[float],
        cash_source: Optional[str],
        as_of: str,
        cash_as_of: Optional[str] = None,
        per_symbol: Optional[Mapping[str, Any]] = None,
        stale_symbols: Optional[List[str]] = None,
        dividend_alarms: Optional[List[dict]] = None,
        nav_warnings: Optional[List[str]] = None,
        anchors: Optional[Mapping[str, str]] = None,
        anchor_source: Optional[str] = None,
        cash_as_of_source: Optional[str] = None,
        cash_as_of_input_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """The single shape every NAV path returns, so three code paths cannot drift."""
        #: (P1-3, 2026-11-12) `cash_as_of` alone said WHICH session the cash leg belongs
        #: to but never WHERE that stamp came from, and nothing recorded WHEN it was
        #: adopted -- so a residual carried from the archive and a same-session operator
        #: entry were indistinguishable after the fact. Both are additive fields.
        #:
        #: The fallback is `missing`, never an invented `operator_form`: every caller that
        #: HAS an operator/archive cash input names its source explicitly, so reaching this
        #: default means no such input existed (`cash_source` then also reports
        #: `bil_fallback` when the engine valued the parked-cash holding).
        resolved_cash_as_of_source = cash_as_of_source or CASH_AS_OF_SOURCE_MISSING
        return {
            #: value handed to the child as `--portfolio-value`
            "nav_effective": float(nav),
            #: the ENGINE's own mark (`equity + cash`); on an override this is "Y" in the
            #: diff log line, and on a fallback it is None (nothing could be computed)
            "nav_computed": None if nav_computed is None else float(nav_computed),
            "nav_source": nav_source,
            "equity": None if equity is None else float(equity),
            "cash": None if cash is None else float(cash),
            "cash_source": cash_source,
            #: (LV1-TIMEBASE) The SESSION the `cash` leg belongs to, i.e. the timebase that
            #: `equity` must share. `None` = unknown (e.g. `cash_source="missing"`, an
            #: operator override with no engine mark). Consumers (Stage 1's gate) compare it
            #: with `as_of` and refuse a cross-timebase `nav_effective` rather than gating on
            #: `today's equity + the previous session's settled cash`.
            "cash_as_of": cash_as_of,
            #: (P1-3) WHERE that timebase came from (see `CASH_AS_OF_SOURCE_*`) and WHEN it
            #: was adopted (ISO-8601, UTC). Additive: old readers ignore both keys.
            "cash_as_of_source": resolved_cash_as_of_source,
            "cash_as_of_input_at": cash_as_of_input_at
            or (
                datetime.now(timezone.utc).isoformat()
                if cash_as_of is not None
                else None
            ),
            "as_of": as_of,
            #: ``symbol -> position-open date`` actually handed to the engine, and where
            #: those dates came from: ``"run_archive"`` (derived from archived books) or
            #: ``None`` when nothing could be derived (then those symbols are marked at
            #: RAW -- a lower bound -- and say so via `anchor_unavailable`).
            "anchors": dict(anchors or {}),
            "anchor_source": anchor_source,
            "per_symbol": dict(per_symbol or {}),
            "stale_symbols": list(stale_symbols or []),
            "dividend_alarms": list(dividend_alarms or []),
            "nav_warnings": list(nav_warnings or []),
        }

    def _archived_cash_for(
        self,
        date_str: Optional[str],
        strategy_key: Optional[str],
        universe_key: Optional[str],
        exclude_dir: Optional[str] = None,
    ) -> Tuple[Optional[float], Optional[str], Optional[str]]:
        """`(cash, cash_as_of, summary_path)` from the most recent archived round at-or-before `date_str`.

        `cash_as_of` is the ARCHIVED ROUND's own session date (structured, from the run
        record -- never parsed out of a path or a log string). It is the timebase of the
        returned cash, and callers MUST compare it with the session they are marking before
        publishing `equity + cash` as one NAV: the 2026-11-10 / 11-11 incident was exactly
        `today's equity + the previous session's settled cash` (LV1-TIMEBASE).

        Returns `(None, None, None)` when nothing usable is archived.

        WHY THIS EXISTS (LV11). `resolve_seed_holdings` returns SHARE counts only -- cash is
        the implied NAV residual, so it is deliberately NOT a holding
        (`post_holdings_from_ticket` skips BIL/CASH/`*_CASH` rows).  The engine refuses to
        mark a book whose cash it cannot resolve (`MissingCashError`, fail-closed), which
        would make pre-staging fail on every ordinary equity-only book and leave the gate
        degraded exactly as before.

        The previous round's `summary.json::cash` (with `cash_source`) IS the residual that
        the seed book was sized against -- the same number Stage 2 had in hand when it wrote
        that plan -- so it is the ONE defensible estimate available before the operator's
        form is consulted.  It is used only when the archived round actually MEASURED cash
        (`cash_source` in explicit / bil_fallback); a `missing` 0.0 is never recycled  -- that
        would turn "unknown" into a measured zero, the exact inversion this task forbids.

        (D8, 2026-11-11) TWO FIELD FAMILIES, ONE PREFERENCE ORDER.  `summary.json::cash`
        is now the STAGE-1 GATE residual (the value the breaker was shown), with its own
        `cash_as_of`; `cash_stage2` is Stage 2's deploy-time residual.  The gate value wins,
        because it is the one the archive's decision was made on, and its `cash_as_of` is
        honoured -- a gate cash carried from an earlier session must stay stamped with THAT
        session, otherwise the LV1-TIMEBASE comparison would bless exactly the cross-timebase
        mix (`today's equity + yesterday's cash`) it exists to reject.  Stage 2's value is
        the fallback for a round whose gate could not measure cash at all (`cash_source` not
        in explicit / bil_fallback): same capability as before, new field name.

        Returns `(None, None, None)` when nothing usable is archived, which leaves the engine's
        own parked-cash fallback (or its refusal) in charge.
        """
        if not strategy_key or not universe_key:
            return None, None, None
        try:
            runs = self.storage.list_runs(
                strategy_key=strategy_key, universe_key=universe_key, require_both=True
            )
        except Exception:  # pragma: no cover - archive walk is best-effort here
            return None, None, None
        excluded = os.path.abspath(exclude_dir) if exclude_dir else None
        for run in runs:
            run_path = run.get("path") or ""
            if not run_path or not os.path.isdir(run_path):
                continue
            if excluded and os.path.abspath(run_path) == excluded:
                continue
            run_date = str(run.get("date") or "")
            if date_str and run_date and run_date > str(date_str):
                continue
            summary_path = os.path.join(run_path, "summary.json")
            if not os.path.exists(summary_path):
                continue
            summary = self.storage._load_json(summary_path, default={}) or {}
            cash, cash_as_of = self._cash_residual_from_summary(summary, run_date)
            if cash is None:
                continue
            return cash, cash_as_of, summary_path
        return None, None, None

    @staticmethod
    def _cash_residual_from_summary(
        summary: Mapping[str, Any], run_date: Optional[str]
    ) -> Tuple[Optional[float], Optional[str]]:
        """`(cash, cash_as_of)` from a round's `summary.json`, gate fields first.

        Measured sources only (`explicit` / `bil_fallback`): `missing` means "unknown" and
        must never be recycled as a number.  The timebase is the one the writer stamped
        (`cash_as_of`) -- falling back to the archived round's session only for legacy
        summaries written before the stamp existed, which is exactly the pre-existing
        behaviour for those files.
        """
        candidates = (
            ("cash", "cash_source", "cash_as_of"),
            ("cash_stage2", "cash_source_stage2", "cash_as_of_stage2"),
        )
        for cash_key, source_key, as_of_key in candidates:
            if str(summary.get(source_key) or "") not in ("explicit", "bil_fallback"):
                continue
            try:
                cash = float(summary.get(cash_key))
            except (TypeError, ValueError):
                continue
            if cash != cash or cash in (float("inf"), float("-inf")):  # NaN / inf
                continue
            cash_as_of = (
                summary.get(as_of_key)
                or run_date
                or str(summary.get("date") or "")
                or None
            )
            return cash, cash_as_of
        return None, None

    def _resolve_nav(
        self,
        holdings: Optional[Mapping[str, Any]],
        *,
        as_of: str,
        cash: Optional[float],
        portfolio_value: float,
        nav_override: bool,
        provider: str,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        exclude_dir: Optional[str] = None,
        cash_as_of: Optional[str] = None,
        cash_as_of_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Mark the book to market and decide what `--portfolio-value` will be.

        Three paths, and only three:
          * ``computed``       -- the engine's mark (the normal live path);
          * ``override``       -- the operator explicitly pinned a NAV (`nav_override=True`);
                                  the engine is still run for the diff line, but a failed
                                  computation does NOT block the deploy the operator asked for;
          * ``fallback_input`` -- the engine failed AND ``LIVETRADING_ALLOW_NAV_FALLBACK`` is
                                  on: deploy with the form value, ERROR-logged.

        Position-open dates are derived from the run archive (`_derive_anchors`) and fed to
        the engine as ``anchors``.  Without them the engine marks at RAW -- a LOWER BOUND --
        and says so; it must never substitute the start of the factor history, which would
        capitalise pre-entry dividends into today's NAV (see `valuation.py`).

        Without the opt-in a failure raises `NavValuationError` (abort, no child process).
        """
        book = _shares_book(holdings)
        anchors, anchors_missing = self._derive_anchors(
            book,
            as_of=as_of,
            strategy_key=strategy_key,
            universe_key=universe_key,
            exclude_dir=exclude_dir,
        )
        anchor_source = "run_archive" if anchors else None
        if anchors_missing:
            logging.warning(
                "[nav] %d/%d 个标的找不到建仓日（%s），这些标的将按裸价下限估值（不含建仓以来股息）",
                len(anchors_missing),
                len(book),
                ",".join(anchors_missing[:5]) + ("..." if len(anchors_missing) > 5 else ""),
            )

        if nav_override:
            return self._resolve_nav_override(
                book,
                as_of=as_of,
                cash=cash,
                override_value=float(portfolio_value),
                provider=provider,
                anchors=anchors,
                anchor_source=anchor_source,
                cash_as_of=cash_as_of,
                cash_as_of_source=cash_as_of_source,
            )

        try:
            res = self._compute_nav_result(
                book, as_of=as_of, cash=cash, provider=provider, anchors=anchors
            )
        except NavValuationError as exc:
            if not nav_fallback_allowed():
                raise
            logging.error(
                "[nav] 估值失败，按 %s=1 回退为人工入参净值 %.2f（reason=%s, as_of=%s）：%s",
                NAV_FALLBACK_ENV,
                float(portfolio_value),
                exc.reason,
                as_of,
                exc.detail,
            )
            return self._nav_payload(
                nav=float(portfolio_value),
                nav_source="fallback_input",
                nav_computed=None,
                equity=None,
                cash=float(cash) if cash is not None else None,
                cash_source="explicit" if cash is not None else None,
                as_of=as_of,
                cash_as_of=cash_as_of,
                cash_as_of_source=cash_as_of_source,
                anchors=anchors,
                anchor_source=anchor_source,
                nav_warnings=list(exc.nav_warnings)
                + [
                    f"nav_fallback_applied: {NAV_FALLBACK_ENV}=1，估值失败后回退表单净值 "
                    f"{float(portfolio_value):.2f}；本次 NAV 未经引擎校验"
                ],
            )

        return self._nav_payload(
            nav=res.nav,
            nav_source=res.nav_source,
            nav_computed=res.equity + res.cash,
            equity=res.equity,
            cash=res.cash,
            cash_source=res.cash_source,
            as_of=res.as_of,
            cash_as_of=cash_as_of or res.as_of,
            cash_as_of_source=cash_as_of_source,
            anchors=anchors,
            anchor_source=anchor_source,
            per_symbol=res.per_symbol,
            stale_symbols=res.stale_symbols,
            dividend_alarms=res.dividend_alarms,
            nav_warnings=res.warnings,
        )

    def _resolve_nav_override(
        self,
        book: Mapping[str, int],
        *,
        as_of: str,
        cash: Optional[float],
        override_value: float,
        provider: str,
        anchors: Optional[Mapping[str, str]] = None,
        anchor_source: Optional[str] = None,
        cash_as_of: Optional[str] = None,
        cash_as_of_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Explicit human override: deploy with `override_value`, but say what was skipped.

        The engine is still run so the operator learns how far the override drifted from the
        computed mark (``本次使用了人工覆盖净值 X，计算值为 Y，差异 Z%``, at WARNING level).
        An override exists precisely for the case where the engine CANNOT run (deleted
        cache, suspended name), so a failed computation is logged rather than raised -- the
        operator has already taken responsibility for the number by ticking the box.
        """
        computed = None
        equity = None
        cash_value = float(cash) if cash is not None else None
        cash_source = "explicit" if cash is not None else None
        warnings: List[str] = []
        per_symbol: Mapping[str, Any] = {}
        stale_symbols: List[str] = []
        dividend_alarms: List[dict] = []

        try:
            res = self._compute_nav_result(
                book,
                as_of=as_of,
                cash=cash,
                provider=provider,
                nav_override=override_value,
                anchors=anchors,
            )
            computed = float(res.equity + res.cash)
            equity = res.equity
            cash_value = res.cash
            cash_source = res.cash_source
            per_symbol = res.per_symbol
            stale_symbols = list(res.stale_symbols)
            dividend_alarms = list(res.dividend_alarms)
            warnings = list(res.warnings)
        except NavValuationError as exc:
            warnings = list(exc.nav_warnings)
            logging.warning(
                "[nav] 人工覆盖净值路径：引擎无法计算参考净值（reason=%s, as_of=%s）：%s；"
                "本次直接使用人工值 %.2f，差异无法计算",
                exc.reason,
                as_of,
                exc.detail,
                override_value,
            )
            warnings.append(
                f"nav_override_no_reference: 覆盖路径下引擎无法计算参考净值（reason={exc.reason}），"
                f"人工值 {override_value:.2f} 的偏差不可量化"
            )

        if computed is not None:
            diff = override_value - computed
            diff_pct = (diff / computed * 100.0) if computed else None
            pct_text = f"{diff_pct:+.2f}%" if diff_pct is not None else "n/a（计算值为 0）"
            message = (
                f"本次使用了人工覆盖净值 {override_value:,.2f}，计算值为 {computed:,.2f}，"
                f"差异 {diff:+,.2f}（{pct_text}）"
            )
            logging.warning("[nav] %s", message)
            warnings.append("nav_override: " + message)

        return self._nav_payload(
            nav=override_value,
            nav_source="override",
            nav_computed=computed,
            equity=equity,
            cash=cash_value,
            cash_source=cash_source,
            as_of=as_of,
            cash_as_of=cash_as_of or as_of,
            cash_as_of_source=cash_as_of_source,
            anchors=anchors,
            anchor_source=anchor_source,
            per_symbol=per_symbol,
            stale_symbols=stale_symbols,
            dividend_alarms=dividend_alarms,
            nav_warnings=warnings,
        )

    def _write_nav_breakdown(
        self,
        run_dir: str,
        nav_info: Mapping[str, Any],
        *,
        filename: str = NAV_BREAKDOWN_FILENAME,
    ) -> str:
        """Persist the per-symbol mark to its own file, never into `summary.json`.

        A 20-symbol book would add ~20 blocks to every summary; the digest keeps scalars
        plus a pointer (`nav_breakdown_file` / `nav_symbol_count`) to this file instead.

        (D8, 2026-11-11) `filename` exists so the two stages cannot share one path: Stage 1
        pre-stages the GATE snapshot (`nav_breakdown.json`) and Stage 2 writes its own mark
        to `nav_breakdown.stage2.json`.  Both callers keep the documented payload shape;
        only the destination differs, so no reader has to learn a second schema.
        """
        path = os.path.join(run_dir, filename)
        payload = {
            "as_of": nav_info.get("as_of"),
            "nav_effective": nav_info.get("nav_effective"),
            "nav_computed": nav_info.get("nav_computed"),
            "nav_source": nav_info.get("nav_source"),
            "equity": nav_info.get("equity"),
            "cash": nav_info.get("cash"),
            "cash_source": nav_info.get("cash_source"),
            #: (LV1-TIMEBASE) STRUCTURED timebase of the `cash` leg (see `_nav_payload`):
            #: Stage 1 compares it with `as_of` instead of parsing dates out of a log line.
            "cash_as_of": nav_info.get("cash_as_of"),
            #: (P1-3, 2026-11-12) ADDITIVE provenance pair so the archived snapshot is
            #: self-describing: where the `cash_as_of` stamp came from
            #: (`operator_form` / `operator_override` / `archive_residual` / `missing`) and
            #: when it was adopted. Old readers simply ignore them.
            "cash_as_of_source": nav_info.get("cash_as_of_source"),
            "cash_as_of_input_at": nav_info.get("cash_as_of_input_at"),
            #: Position-open dates used for the total-return ratio, and their provenance.
            #: ``None`` means every symbol inside `per_symbol` was marked at RAW (a lower
            #: bound) -- see the `anchor_unavailable` entries in `nav_warnings`.
            "anchor_source": nav_info.get("anchor_source"),
            "anchors": dict(nav_info.get("anchors") or {}),
            "raw_valuation_total": sum(
                float(e.get("value_raw") or 0.0)
                for e in (nav_info.get("per_symbol") or {}).values()
                if isinstance(e, Mapping) and e.get("counted_as") == "equity"
            ),
            "stale_symbols": list(nav_info.get("stale_symbols") or []),
            "dividend_alarms": list(nav_info.get("dividend_alarms") or []),
            "nav_warnings": list(nav_info.get("nav_warnings") or []),
            "per_symbol": dict(nav_info.get("per_symbol") or {}),
        }
        # (LV1-TIMEBASE) Present ONLY when the writer deliberately withheld a NAV (a
        # cross-timebase staged snapshot). A normal mark emits no such key, so every
        # pre-existing payload stays exactly as before.
        if nav_info.get("nav_degradation_reason"):
            payload["nav_degradation_reason"] = nav_info.get("nav_degradation_reason")
        # (P1-3) Same additive contract: the warning key exists ONLY when this round's cash
        # numerically equals the previous archived residual. It never blocks anything --
        # the value is a provenance hint for the operator/audit, not a gate.
        if nav_info.get("cash_as_of_warning"):
            payload["cash_as_of_warning"] = nav_info.get("cash_as_of_warning")
        self.storage._save_json(path, payload)
        return path

    @staticmethod
    def _flag_cash_identical_to_previous_round(
        nav_info: Dict[str, Any], previous_round_cash: Optional[float]
    ) -> bool:
        """Append `cash_as_of_warning` when this round's cash == the previous residual.

        (P1-3, 2026-11-12) WARNING ONLY -- the deploy is never refused on this. On a real
        fill the residual moves (a BUY spends cash, a SELL adds it), so an IDENTICAL number
        is far more often a copied/stale form entry -- or the archived residual being
        recycled unchanged -- than a coincidence. The operator should see that before the
        ticket is built, and the archive should say it after the fact.

        Returns whether the warning was set. Numeric comparison with a 1e-6 tolerance:
        the archived value round-trips through JSON, so `==` on floats is the wrong test.
        """
        current = nav_info.get("cash")
        if previous_round_cash is None or current is None:
            return False
        try:
            if abs(float(current) - float(previous_round_cash)) > 1e-6:
                return False
        except (TypeError, ValueError):  # pragma: no cover - defensive, values are floats
            return False
        nav_info["cash_as_of_warning"] = CASH_AS_OF_WARNING_IDENTICAL
        logging.warning(
            "[nav] 本轮现金 %s 与上一轮归档残差 %s 数值相同（%s）：只告警，不拒绝；"
            "若并非真实成交后的余量，请核对表单是否沿用了旧值。",
            current,
            previous_round_cash,
            CASH_AS_OF_WARNING_IDENTICAL,
        )
        return True

    def _read_nav_breakdown(self, path: str) -> Optional[Dict[str, Any]]:
        """The snapshot at `path` as a dict, or `None` when absent/unreadable/empty."""
        if not path or not os.path.exists(path):
            return None
        payload = self.storage._load_json(path, default=None)
        return payload if isinstance(payload, dict) and payload else None

    @staticmethod
    def _nav_summary_fields(nav: Mapping[str, Any], *, suffix: str = "") -> Dict[str, Any]:
        """The NAV scalars `summary.json` records, from EITHER nav payload shape.

        Accepts a `_nav_payload` (`nav_info`, key `equity`) and a `nav_breakdown.*`
        snapshot (same keys, see `_write_nav_breakdown`), so the gate snapshot and Stage 2's
        own mark can be published side by side without copying one into the other's names.

        (D8) `suffix` names the producer: `""` = Stage-1 gate snapshot (what the breaker
        was shown), `"_stage2"` = Stage 2's deploy-time mark (what `--portfolio-value`
        was built from).  They are NEVER averaged or merged -- a reader must pick one.
        """
        per_symbol = nav.get("per_symbol") or {}
        anchors = nav.get("anchors") or {}
        return {
            f"nav_effective{suffix}": nav.get("nav_effective"),
            f"nav_computed{suffix}": nav.get("nav_computed"),
            f"nav_source{suffix}": nav.get("nav_source"),
            #: `nav_info` spells the equity leg `equity`; the summary has always spelled
            #: the same number `nav_equity` (see the Stage-2 round fields).
            f"nav_equity{suffix}": nav.get("nav_equity", nav.get("equity")),
            f"cash{suffix}": nav.get("cash"),
            f"cash_source{suffix}": nav.get("cash_source"),
            #: (LV1-TIMEBASE) The session the `cash` leg belongs to.  Published in the
            #: summary so a later reader does not have to infer it (`_archived_cash_for`
            #: consumes exactly this field when it carries a residual forward).
            f"cash_as_of{suffix}": nav.get("cash_as_of"),
            #: (P1-3) Provenance of that timebase, published next to it so a summary reader
            #: never has to open the breakdown file to learn `operator_form` vs
            #: `archive_residual`. Old summaries lack the keys -> `None`, which reads as
            #: "not recorded" rather than "measured".
            f"cash_as_of_source{suffix}": nav.get("cash_as_of_source"),
            f"cash_as_of_input_at{suffix}": nav.get("cash_as_of_input_at"),
            f"cash_as_of_warning{suffix}": nav.get("cash_as_of_warning"),
            f"nav_stale_symbols{suffix}": list(nav.get("stale_symbols") or []),
            f"nav_warnings{suffix}": list(nav.get("nav_warnings") or []),
            f"nav_symbol_count{suffix}": len(per_symbol),
            f"anchor_source{suffix}": nav.get("anchor_source"),
            f"anchor_count{suffix}": len(anchors),
        }

    def run_health_check(
        self,
        strategy_file: str,
        universe_file: Optional[str] = None,
        custom_symbols: Optional[List[str]] = None,
        as_of_date: Optional[str] = None,
        start_date: Optional[str] = None,
        portfolio_value: float = 100000.0,
        peak_nav: Optional[float] = None,
        data_provider: Optional[str] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        strategy_name: Optional[str] = None,
        universe_name: Optional[str] = None,
        #: (`NV16`, split by path) INSPECTION default True: Stage 1 emits no orders, so denying
        #: it intraday buys no safety and only costs diagnostics. The two TICKETING methods below
        #: keep False. Forwarded verbatim either way -- the child is told the caller's value.
        allow_intraday: bool = True,
        refresh_data: bool = True,
        cash: Optional[float] = None,
        #: (P1-1, 2026-11-12) `HH:MM` after which this session's 5m bars are assumed
        #: published, forwarded as `--intraday-publish-after`. ``None`` = do not pass it:
        #: the child keeps its own 20:00 default, so argv is byte-identical to before.
        #: Appended LAST so every existing positional caller keeps its meaning.
        intraday_publish_after: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute Stage 1 Health Check.

        ``cash`` is the operator's CURRENT cash balance for this session. It exists so the
        LV11 pre-staged snapshot can be marked at ONE instant (LV1-TIMEBASE): without it the
        only pre-form cash source is the previous round's `summary.json::cash`, and
        `today's equity + the previous session's settled cash` is not a NAV (2026-11-10 /
        11-11: phantom +5.14% / -51.59%, the latter tripping TIER_3 and liquidating the
        account while the book had moved -0.23%). When it is omitted, a previous-session
        cash residual is NOT silently combined with today's mark: the staged snapshot
        carries `nav_effective=None` + `cash_as_of`, Stage 1 degrades to tier UNKNOWN and
        Stage 2 fails closed.
        """
        # (P1-1) Validate BEFORE any side effect (run dir allocation / cache refresh), so a
        # malformed `HH:MM` cannot leave a half-built archive entry behind.
        publish_after = normalize_intraday_publish_after(intraday_publish_after)
        provider = data_provider or self.storage.default_data_provider or "marketdb"
        strat_key, univ_key, strat_name, univ_name = self.storage.resolve_keys(
            strategy_file=strategy_file,
            universe_file=universe_file,
            custom_symbols=custom_symbols,
            strategy_key=strategy_key,
            universe_key=universe_key,
        )
        if strategy_name:
            strat_name = strategy_name
        if universe_name:
            univ_name = universe_name

        val_date = as_of_date or self._market_clock_val_date(universe_file, custom_symbols)
        explicit_as_of = as_of_date or None
        as_of_source = "explicit" if explicit_as_of else "market_clock"
        # (2026-11-08/184755 incident) A pinned as-of that is not a trading session is
        # refused HERE, before `get_run_dir` / `_allocate_stage1_run_dir` /
        # `os.makedirs` / the account-state seed below can leave an orphan instance.
        if explicit_as_of:
            self._assert_explicit_as_of_is_trading_session(
                val_date, universe_file, custom_symbols
            )
        base_dir = self.storage.get_run_dir(strat_key, univ_key, val_date, prefer_existing=True)
        # (L2.4) The archive KEY is the valuation session; asserting it here keeps
        # run_dir and summary.json['date'] from ever drifting apart.
        self._assert_archive_keyed_by(base_dir, val_date)
        # (L2.62) The FIRST run of a session keeps the flat directory; every later run gets
        # its own `<date>/<HHMMSS>/`. Stage 2 reuses whatever this stage allocated.
        pending_key = self._instance_key(strat_key, univ_key, val_date)
        run_dir = self._allocate_stage1_run_dir(base_dir, pending_key)
        self._assert_archive_keyed_by(run_dir, val_date)
        os.makedirs(run_dir, exist_ok=True)
        # (L2.62) What this directory held BEFORE this round writes anything: empty for a
        # freshly allocated instance, so `de_merge_run_summary` cannot let an earlier
        # round's `health_*` / `error_*` / `deploy_*` fields survive into this one.
        summary_file = os.path.join(run_dir, "summary.json")
        pre_summary = self.storage._load_json(summary_file, default={}) or {}

        strat_path = self._resolve_strategy(strategy_file)
        univ_path = self._resolve_universe(universe_file, custom_symbols, run_dir)
        account_state_file = os.path.join(run_dir, "account_state.json")

        # (2026-11-12 seeding race) CREATE-ONLY baseline for this round's instance dir, with
        # the round's own version triple -- see `_seed_round_account_state`. The previous
        # inline block re-saved an EARLIER state here, so whichever write landed last decided
        # which `strategy_version` the round published.
        self._seed_round_account_state(
            account_state_file,
            val_date=val_date,
            strat_key=strat_key,
            univ_key=univ_key,
            version_triple=self._round_version_triple(strat_path),
            install_prior_state=True,
        )

        # (LV11) PRE-STAGE the valuation snapshot BEFORE the gate child is launched.
        #
        # WHY HERE. `nav_breakdown.json`'s only producer used to be Stage 2, so the FIRST
        # round of every session ran Stage 1 with no snapshot at all: the gate could not
        # mark the book, degraded to `SNAPSHOT_NOT_YET_WRITTEN`, and Stage 2 was then handed
        # a `tier_status="UNKNOWN"` report.  Staging it here makes both stages of one round
        # share ONE valuation snapshot, written before anyone asks the breaker for a verdict.
        #
        # BEST-EFFORT, DELIBERATELY. Stage 1 has no operator holdings input, so the book can
        # only come from the archive (`resolve_seed_holdings`) -- and a book that cannot be
        # resolved or marked must NOT turn the health check into a hard failure.  When the
        # snapshot cannot be staged we simply do NOT pin a path: Stage 1 then reads its
        # default location, classifies the absence honestly (`SNAPSHOT_NOT_YET_WRITTEN` vs
        # `SNAPSHOT_MISSING`) and persists `circuit_breaker_tier="UNKNOWN"`, which makes
        # Stage 2 refuse to issue a ticket (fail closed) instead of guessing a NAV.
        staged_nav_path: Optional[str] = None
        try:
            seed_book, seed_source = self.storage.resolve_seed_holdings(
                val_date, strat_key, univ_key
            )
            if seed_book:
                # (LV11b, 2026-11-04) REFRESH THE HELD BOOK'S BARS *BEFORE* THE MARK.
                #
                # THE DEFECT THIS CLOSES. This preset used to be the first reader of the
                # cache in a round, while the actual data refresh ran in the Stage-1 CHILD
                # minutes later. On the FIRST run of every new `as_of` date the cache
                # therefore still ended at the PREVIOUS session: `compute_nav` fail-fasted
                # (`StalePriceError: ... last stored bar is <as_of-1>`), no snapshot was
                # written, the gate degraded (`SNAPSHOT_NOT_YET_WRITTEN` ->
                # `DEGRADED_NAV_UNAVAILABLE`) and Stage 2 refused with
                # `LiveGateDegradedError`. The next run -- the child's refresh having
                # landed in between -- succeeded. Reproduced 2026-11-04: `203129/` FAILED,
                # `203553/` SUCCESS on identical inputs.
                #
                # The preset cannot simply be moved after the child (Stage 1 READS the
                # snapshot), so the held book's bars are patched here with the SAME
                # primitive the child uses, for `val_date`.
                #
                # ADDITIVE ONLY: `--no-refresh-data` is NOT passed to the child. It keeps
                # its own UNIVERSE-WIDE refresh (symbols this book does not hold still feed
                # the gate's breadth / index inputs); this is the held-book subset brought
                # forward in time, nothing more.
                #
                # HONESTY, UNCHANGED: this deletes only the SPURIOUS stale read. A symbol
                # that genuinely has no `val_date` bar after the refresh (suspended,
                # delisted, provider gap) still makes `compute_nav` raise, still leaves the
                # snapshot unwritten and unpinned, and still degrades the gate -- so
                # "缺失 ≠ 未触发" holds. This is NOT a "fall back to the form value /
                # previous round's snapshot" change and must never become one.
                #
                # FAILURE IS NON-FATAL BY CONSTRUCTION: a refresh failure must not abort
                # `run_health_check`. It is logged loudly and the preset proceeds -- on an
                # unrefreshed cache, i.e. exactly the old (honest) fail-closed path.
                try:
                    self._refresh_held_book_daily_bars(
                        seed_book,
                        as_of=val_date,
                        provider=provider,
                        refresh_data=refresh_data,
                    )
                except Exception as exc:
                    logging.error(
                        "[LV11] 持仓日线预刷新失败（不阻断 Stage 1；继续预置估值快照，"
                        "若缓存仍缺 as_of bar 将按陈旧价格失败关闭）: %s", exc
                    )
                # Cash is NOT a holding (it is the NAV residual), so the seed book alone
                # cannot be marked. THREE sources, in strict timebase order:
                #
                #   1. `cash` (operator-provided for THIS health check, e.g. the web form's
                #      现金余额) -- same-instant by construction: `cash_as_of = val_date`;
                #   2. the previous round's measured residual -- STAMPED with that round's
                #      session (`_archived_cash_for` -> `cash_as_of`). Using it is allowed
                #      ONLY when it is this session's; a PREVIOUS SESSION's settled balance
                #      combined with today's equity is the 2026-11-10/11-11 defect
                #      (`208,067.60 = 182,471.00 + 25,596.60` from 11-09, and
                #      `101,093.32 = 86,712.00 + 14,381.32` from 11-10 -> a phantom
                #      -51.59% drawdown -> TIER_3_HALT -> full liquidation);
                #   3. no cash at all -> the engine's own parked-cash `bil_fallback` (marked
                #      at `as_of`, therefore same-instant) or its fail-closed refusal.
                staged_cash, cash_as_of, cash_origin = self._archived_cash_for(
                    val_date, strat_key, univ_key, exclude_dir=run_dir
                )
                #: (P1-3) Snapshot of the PREVIOUS round's residual BEFORE the operator's
                #: form value can replace it: that is the number the identical-cash warning
                #: compares against, and Stage 1 must not consult the form for it.
                previous_round_cash = staged_cash
                if cash is not None:
                    # The operator's number wins over the archive: it is the only source
                    # that can describe THIS session's cash.
                    staged_cash, cash_as_of, cash_origin = float(cash), val_date, None
                    staged_cash_source = CASH_AS_OF_SOURCE_OPERATOR_FORM
                else:
                    # (P1-3) No form cash -> either the archived residual (carrying THAT
                    # round's own `cash_as_of`) or no cash input at all (`missing`). The
                    # parked-cash leg is described by `cash_source="bil_fallback"`, not
                    # duplicated as a second source value here.
                    staged_cash_source = (
                        CASH_AS_OF_SOURCE_ARCHIVE_RESIDUAL
                        if staged_cash is not None
                        else CASH_AS_OF_SOURCE_MISSING
                    )
                staged_nav = self._resolve_nav(
                    seed_book,
                    as_of=val_date,
                    cash=staged_cash,
                    cash_as_of=cash_as_of,
                    cash_as_of_source=staged_cash_source,
                    portfolio_value=portfolio_value,
                    nav_override=False,
                    provider=provider,
                    strategy_key=strat_key,
                    universe_key=univ_key,
                    exclude_dir=run_dir,
                )
                # (P1-3) Warning only -- the gate is NOT refused on it (see the helper).
                self._flag_cash_identical_to_previous_round(
                    staged_nav, previous_round_cash
                )
                if cash_origin:
                    staged_nav["nav_warnings"] = list(staged_nav.get("nav_warnings") or []) + [
                        f"cash_from_archive: cash={staged_nav.get('cash')} 取自上一轮 "
                        f"summary.json ({cash_origin})，该轮 as_of={cash_as_of}"
                        "——持仓本身不含现金，这是唯一可用的已测量残差"
                    ]
                if staged_cash is not None and str(cash_as_of or "") != str(val_date):
                    # (LV1-TIMEBASE) REFUSE to publish a cross-timebase NAV. The equity leg
                    # was just refreshed to `val_date`; the cash leg belongs to
                    # `cash_as_of`. Their sum is not a NAV for any single instant, and Stage
                    # 1 has no way to un-mix it (the same-instant cash is simply not on
                    # disk), so the snapshot says so explicitly: `nav_effective=None` =>
                    # Stage 1 degrades (`NAV_EFFECTIVE_MISSING` -> tier UNKNOWN) and Stage 2
                    # refuses to issue a ticket until the operator supplies this session's
                    # cash (the web form's 现金余额, forwarded as `cash`).
                    #
                    # Rejected alternative: publishing the mixed number with a warning.
                    # That is precisely the silent path the 11-10/11-11 rounds took -- a
                    # >1:1 cash move turns into a phantom +/-50% NAV and trips (or hides)
                    # TIER_3. Rejected alternative: silently reusing the operator FORM nav
                    # (`portfolio_value`) -- LV1 (ii) forbids the form value entering the
                    # gate arithmetic.
                    staged_nav["nav_effective"] = None
                    staged_nav["nav_computed"] = None
                    staged_nav["nav_source"] = "staged_cash_timebase_mismatch"
                    staged_nav["nav_degradation_reason"] = (
                        f"(LV1-TIMEBASE) 预置快照拒绝跨时点拼装净值：权益腿已按 as_of="
                        f"{val_date} 盯市，现金腿却来自 as_of={cash_as_of} 的归档残差"
                        f"（cash={staged_nav.get('cash')}）——这不是任何单一时点的 NAV。"
                        "请用本交易日已结算现金重跑（web 表单的『现金余额』会作为 cash 传入），"
                        "或人工覆盖净值后再部署；缺失 ≠ 未触发，本快照不构成熔断结论。"
                    )
                    staged_nav["nav_warnings"] = list(staged_nav.get("nav_warnings") or []) + [
                        "cash_timebase_mismatch: "
                        f"cash_as_of={cash_as_of} != as_of={val_date}; "
                        "nav_effective withheld (LV1-TIMEBASE)"
                    ]
                    print(
                        "[LV1-TIMEBASE] 拒绝预置跨时点净值: "
                        f"as_of={val_date}, cash_as_of={cash_as_of}, "
                        f"equity={staged_nav.get('equity')}, cash={staged_nav.get('cash')} "
                        f"-> nav_effective withheld（Stage 1 将显式降级为 UNKNOWN）"
                    )
                staged_nav_path = self._write_nav_breakdown(run_dir, staged_nav)
                print(
                    f"[ExecutionService] (LV11) 估值快照已预置: {staged_nav_path} "
                    f"(seed_source={seed_source}, nav_effective={staged_nav.get('nav_effective')}, "
                    f"cash_source={staged_nav.get('cash_source')}, "
                    f"cash_as_of={staged_nav.get('cash_as_of')}"
                    f"{', cash_from_archive=' + cash_origin if cash_origin else ''})"
                )
            else:
                print(
                    "[ExecutionService] (LV11) 归档里没有可用的种子持仓 "
                    f"(seed_source={seed_source})，本次不预置估值快照；"
                    "Stage 1 将记为 SNAPSHOT_NOT_YET_WRITTEN 并把熔断档位落 UNKNOWN，"
                    "Stage 2 会据此拒绝出票（缺失 ≠ 未触发）。"
                )
        except Exception as exc:  # best-effort by design -- see the comment above
            logging.warning(
                "[LV11] 估值快照预置失败（不阻断 Stage 1，门禁将显式降级）: %s", exc
            )
            staged_nav_path = None

        cmd = [
            self.storage.python_executable,
            self.storage.stage1_script,
            "--strategy-file", strat_path,
            "--universe-file", univ_path,
            "--portfolio-value", str(portfolio_value),
            "--output-dir", run_dir,
            "--account-state-file", account_state_file,
            "--data-provider", provider,
        ]
        if staged_nav_path:
            # Pinned on purpose: `--nav-breakdown-file` tells Stage 1 "the gate NAV comes
            # from THIS file", so an unreadable one is a hard refusal (`NavSnapshotError`)
            # rather than a silent degradation. We only pin a file we just wrote.
            cmd.extend(["--nav-breakdown-file", staged_nav_path])
        # (C6) `--as-of-date` is passed ONLY for an explicitly requested session: a
        # live run must let `common/cli_utils.py` resolve it from the market clock
        # (`date.today()` here used to force a non-existent intraday / weekend bar).
        cmd.extend(self._as_of_args(explicit_as_of))

        start_d = start_date or getattr(self.storage, "default_start_date", None)
        if start_d:
            cmd.extend(["--start-date", start_d])
        if peak_nav is not None and peak_nav > 0:
            cmd.extend(["--peak-nav", str(peak_nav)])
        if self.storage.cache_dir:
            cmd.extend(["--cache-dir", self.storage.cache_dir])
        cmd.append("--enable-intraday-5m")
        if allow_intraday:
            cmd.append("--allow-intraday")
        else:
            cmd.append("--no-allow-intraday")
        if not refresh_data:
            cmd.append("--no-refresh-data")
        # (P1-1, 2026-11-12) ONLY when the operator supplied one: no token is added for
        # `None`, so the pre-P1-1 argv is reproduced byte for byte and the child keeps its
        # own 20:00 default. Appended last so every pre-existing token keeps its position.
        if publish_after:
            cmd.extend([INTRADAY_PUBLISH_AFTER_FLAG, publish_after])

        # (2026-11-15 incident) BOUNDED launch. Read at call time, so an operator can change
        # the budget for the next round without restarting the station.
        stage1_timeout = resolve_stage1_timeout_seconds()
        budget_label = "unbounded" if stage1_timeout is None else f"{stage1_timeout:.0f}s"
        print(
            f"[ExecutionService] Running Stage 1 Health Check (timeout={budget_label}): "
            f"{' '.join(cmd)}",
            flush=True,
        )
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.storage.repo_root,
                env=self._get_subprocess_env(),
                capture_output=True,
                text=True,
                # (2026-11-15) THE DEFECT THIS CLOSES: no `timeout=` meant a slow child was
                # unbounded and -- because stdout was read only after exit -- invisible too.
                # `None` here only happens through the explicit env opt-out; the default is a
                # real bound (see `STAGE1_DEFAULT_TIMEOUT_SECONDS` for the 60-minute choice).
                timeout=stage1_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            # (2026-11-15 incident) THE ROUND DID NOT FINISH -- report that, and how far it got.
            #
            # WHY THE BOUND IS REAL HERE: `cmd` is spawned directly, with no wrapper process
            # in front of it, so the PID that `subprocess.run` SIGKILLs on timeout IS the
            # Stage-1 runner: no descendant survives the bound, and the BaoStock session it
            # held dies with it.
            #
            # HONEST LIMIT OF THIS HANDLER: `subprocess.run` kills the child itself
            # (`Popen.kill()` -> SIGKILL on POSIX) *before* re-raising, so no SIGTERM grace
            # interval can be sent from here. A graceful teardown would need a `Popen` handle
            # that this call site does not hold; giving it one is a separate change (every
            # existing test, including the out-of-scope `pipeline/tests/` suite, intercepts
            # `subprocess.run`, so swapping the launch mechanism would make those suites
            # launch REAL runners).
            #
            # What this handler CAN do and does: preserve the output produced up to the kill
            # (`PYTHONUNBUFFERED=1` in `_get_subprocess_env` is what makes it real progress
            # rather than an empty buffer), archive the round as `health_status="TIMEOUT"`,
            # and return a structured `stage1_timeout` failure instead of a traceback or --
            # worse -- a silent success.
            partial_output = getattr(exc, "output", None)
            if partial_output is None:
                partial_output = getattr(exc, "stdout", None)
            stdout = _timeout_partial_text(partial_output)
            stderr = _timeout_partial_text(getattr(exc, "stderr", None))
            timeout_seconds = float(
                getattr(exc, "timeout", None) or stage1_timeout or 0.0
            )
            partial_lines = len([ln for ln in stdout.splitlines() if ln.strip()])
            message = (
                f"Stage 1 健康度门禁超时（{STAGE1_TIMEOUT_ERROR_KIND}）：子进程运行 "
                f"{timeout_seconds:.0f}s 后仍未结束，已被终止，本轮没有取得门禁结论。"
                f"\n已保留部分输出 {partial_lines} 行 / {len(stdout)} 字符（见下方 STDOUT，"
                f"并归档至 {run_dir}）；请据此判断它卡在哪一步。"
                f"\n处理建议：先排查数据刷新/网络为何耗时异常（这是本次超时的已知原因）；"
                f"若确认该轮只是需要更长时间，可设置 {STAGE1_TIMEOUT_ENV}=<秒数> 放宽上限"
                f"（默认 {STAGE1_DEFAULT_TIMEOUT_SECONDS:.0f}s，设为 0 表示不设上限）。"
            )
            print(f"[ExecutionService] {message}", flush=True)
            logging.error(
                "[stage1-timeout] kind=%s run_dir=%s timeout=%.0fs stdout_chars=%d "
                "stderr_chars=%d",
                STAGE1_TIMEOUT_ERROR_KIND,
                run_dir,
                timeout_seconds,
                len(stdout),
                len(stderr),
            )
            failure = {
                "error_kind": STAGE1_TIMEOUT_ERROR_KIND,
                "error_headline": "Stage 1 门禁超时终止（子进程未在预算内结束）",
                "error_hint": (
                    "排查数据刷新耗时；确需更长预算可设置 "
                    f"{STAGE1_TIMEOUT_ENV}=<秒数>（0 = 不设上限）。"
                ),
                "error_detail": (
                    f"timeout_seconds={timeout_seconds:.0f} "
                    f"partial_stdout_lines={partial_lines}"
                ),
                "error_message": message,
            }
            # Nothing was measured (no report), so the 5m verdict must NOT read as "measured
            # and fine": `reconcile_intraday_5m_observability` is handed NO report, and only
            # the partial stdout can speak.
            intraday_obs = reconcile_intraday_5m_observability(
                None, stdout=stdout, as_of_date=val_date
            )
            summary = self.storage._load_json(summary_file, default={}) or {}
            round_fields = {
                # Same field set as the completed path, so a Stage-2 round (and every reader
                # of `summary.json`) sees one shape regardless of how Stage 1 ended.
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "date": val_date,
                "as_of": val_date,
                "strategy_key": strat_key,
                "strategy_name": strat_name,
                "strategy_file": strat_path,
                "universe_key": univ_key,
                "universe_name": univ_name,
                "universe_file": univ_path,
                "portfolio_value": portfolio_value,
                "data_provider": provider,
                "as_of_source": as_of_source,
                # `"TIMEOUT"`, never `"SUCCESS"`/`"FAILED"`: the child neither passed nor
                # refused. `storage._instance_summary_is_admissible` treats any non-SUCCESS
                # status as non-admissible, so this round can never seed a later round.
                "health_status": "TIMEOUT",
                "health_returncode": None,
                "health_stdout": stdout,
                "health_stderr": stderr,
                # Machine-readable bound, so a later reader can tell "we gave up at T" from
                # "the child said no": `health_output_truncated` marks the stdout above as
                # PARTIAL rather than the child's complete output.
                "health_timeout_seconds": timeout_seconds,
                "health_output_truncated": True,
            }
            summary.update(round_fields)
            owned_keys = set(round_fields)
            failure_fields = {
                k: failure[k]
                for k in ("error_kind", "error_headline", "error_hint", "error_detail")
            }
            summary.update(failure_fields)
            owned_keys |= set(failure_fields)
            clock_block = self._merge_observability(
                summary,
                valuation_date=val_date,
                universe_file=universe_file,
                custom_symbols=custom_symbols,
                as_of_source=as_of_source,
                stage="stage1",
            )
            self._apply_intraday_observability(summary, intraday_obs)
            owned_keys |= {"clock", "freshness_summary", "observability", "intraday_5m"}
            summary, dropped_fields = de_merge_run_summary(
                pre_summary, summary, owned_keys
            )
            if dropped_fields:
                logging.warning(
                    "[summary-de-merge] %s: dropped cross-round fields %s "
                    "(L2.62 继承白名单为空)",
                    run_dir,
                    dropped_fields,
                )
            self.storage._save_json(summary_file, summary)
            # Recorded even though the round failed: Stage 2 must still re-own this round's
            # fields (so the timeout evidence survives a later de-merge) and will REFUSE to
            # deploy, because `stage1_health_report.json` was never written
            # (`Stage1HealthReportMissingError` -- fail closed, never an ungated ticket).
            self._record_stage1_owned_keys(pending_key, run_dir, owned_keys)
            # The child's `account_state.json` is NOT promoted to the global state: it may be
            # truncated mid-write by the kill, and publishing a half-written book would change
            # what the NEXT round sizes from. The archive keeps it untouched for forensics.
            return {
                # `"error"` on purpose, NOT a novel status: `static/js/app.js` only fails
                # loudly on `status === "error"`, so a new value would be toasted as SUCCESS
                # (a silent success, which this fix must never produce). The DISTINCT state is
                # `error_kind="stage1_timeout"` -- the same taxonomy `run_window` /
                # `stale_price` / `as_of` failures use -- plus `timeout_seconds` below.
                "status": "error",
                "message": message,
                "date": val_date,
                "as_of_source": as_of_source,
                "clock": clock_block,
                "freshness_summary": summary.get("freshness_summary"),
                "intraday_5m": intraday_obs,
                "strategy_key": strat_key,
                "strategy_name": strat_name,
                "universe_key": univ_key,
                "universe_name": univ_name,
                "stdout": stdout,
                "stderr": stderr,
                "health_report": None,
                "account_state": None,
                # Explicit, machine-readable timed-out marker for in-process callers/tests;
                # `RunResponse` does not declare it, so it does not travel over HTTP (same as
                # every other `error_kind` today -- reported, not hidden).
                "timeout_seconds": timeout_seconds,
                "timed_out": True,
                **failure,
            }

        stdout = proc.stdout
        stderr = proc.stderr
        success = proc.returncode == 0

        # Load reports
        health_rep_file = os.path.join(run_dir, STAGE1_HEALTH_REPORT_FILENAME)
        health_data = self.storage._load_json(health_rep_file, default=None)
        # (L2.4, §9/§12-11) A 0-row 5m frame must not survive as "enabled". Reconcile
        # from THIS stage's stdout marker (most specific) or Stage 1's structured
        # block, normalizing the persisted report in place when nothing was measured.
        intraday_obs = reconcile_intraday_5m_observability(
            health_data, stdout=stdout, as_of_date=val_date
        )
        if health_data and isinstance(health_data, dict):
            # Normalize fields for UI and API compatibility
            if "directive" not in health_data:
                health_data["directive"] = health_data.get("gate_code", "UNKNOWN")
            if "directive_label" not in health_data:
                health_data["directive_label"] = health_data.get("gate_headline", "")
            if "portfolio_health" in health_data:
                ph = health_data["portfolio_health"]
                health_data.setdefault("current_nav", ph.get("current_nav"))
                health_data.setdefault("peak_nav", ph.get("peak_nav"))
                health_data.setdefault("drawdown", ph.get("drawdown_pct"))
                health_data.setdefault("circuit_breaker_tier", ph.get("tier"))
                health_data.setdefault("linear_equity_scale", ph.get("linear_equity_scale"))
            if "market_macro" in health_data:
                mm = health_data["market_macro"]
                health_data.setdefault("market_breadth_50d", mm.get("breadth"))
                health_data.setdefault("breadth_thrust_10d", mm.get("thrust"))
                health_data.setdefault("target_exposure", mm.get("target_exposure"))
            if "volatility_targeting" in health_data:
                vt = health_data["volatility_targeting"]
                health_data.setdefault("realized_vol_21d", vt.get("realized_vol_21d"))
                health_data.setdefault("vol_scaling_factor", vt.get("vol_scaling_factor"))
            if "trader_actions" in health_data and "directive_summary" not in health_data:
                health_data["directive_summary"] = " \n".join(health_data["trader_actions"][:2])
            health_data["intraday_5m"] = intraday_obs
            # Re-save normalized version
            self.storage._save_json(health_rep_file, health_data)

        state_data = self.storage._load_json(account_state_file, default=None)

        # Update global account state
        if state_data:
            self.storage.save_account_state(
                state_data,
                date_str=val_date,
                strategy_key=strat_key,
                universe_key=univ_key,
                run_dir=run_dir,
            )

        # (C6) A gate refusal (`RunWindowError` / as-of `ValueError` / `StalePriceError`)
        # reaches us as a child traceback in `stderr`. Classify it so the UI shows the
        # reason and the next action instead of only `code N`; raw `stderr` is kept.
        failure = summarize_execution_failure(
            stderr, returncode=proc.returncode, label="Stage 1 Health Check"
        ) if not success else {}

        # Write summary.json
        summary = self.storage._load_json(summary_file, default={})
        round_fields = {
            # (L2.4, §9) tz-aware UTC anchor; the market-local anchor lives in `clock`.
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "date": val_date,
            # (L2.4) Literal alias of `date` == the archive key: `_assert_archive_keyed_by`
            # guarantees this equals the run-dir component, so "dir names one session,
            # summary says another" cannot happen.
            "as_of": val_date,
            "strategy_key": strat_key,
            "strategy_name": strat_name,
            "strategy_file": strat_path,
            "universe_key": univ_key,
            "universe_name": univ_name,
            "universe_file": univ_path,
            "portfolio_value": portfolio_value,
            "data_provider": provider,
            "as_of_source": as_of_source,
            "health_status": "SUCCESS" if success else "FAILED",
            "health_returncode": proc.returncode,
            "health_stdout": stdout,
            "health_stderr": stderr,
        }
        summary.update(round_fields)
        owned_keys = set(round_fields)
        if failure:
            failure_fields = {k: failure[k] for k in ("error_kind", "error_headline", "error_hint", "error_detail")}
            summary.update(failure_fields)
            owned_keys |= set(failure_fields)
        clock_block = self._merge_observability(
            summary,
            valuation_date=val_date,
            universe_file=universe_file,
            custom_symbols=custom_symbols,
            as_of_source=as_of_source,
            stage="stage1",
        )
        self._apply_intraday_observability(summary, intraday_obs)
        owned_keys |= {"clock", "freshness_summary", "observability", "intraday_5m"}
        # (L2.62) De-merge: only this round's own fields survive; the inheritance whitelist
        # is empty, so nothing from an earlier same-day round can leak through.
        summary, dropped_fields = de_merge_run_summary(pre_summary, summary, owned_keys)
        if dropped_fields:
            logging.warning(
                "[summary-de-merge] %s: dropped cross-round fields %s (L2.62 继承白名单为空)",
                run_dir,
                dropped_fields,
            )
        self.storage._save_json(summary_file, summary)
        # Hand THIS round's field set to Stage 2 (same directory, same round): without it
        # the de-merge there would delete the health half of the summary it completes.
        self._record_stage1_owned_keys(pending_key, run_dir, owned_keys)

        return {
            "status": "success" if success else "error",
            "message": "Stage 1 Health Check executed successfully" if success else failure["error_message"],
            "date": val_date,
            "as_of_source": as_of_source,
            "clock": clock_block,
            "freshness_summary": summary.get("freshness_summary"),
            "intraday_5m": intraday_obs,
            "strategy_key": strat_key,
            "strategy_name": strat_name,
            "universe_key": univ_key,
            "universe_name": univ_name,
            "stdout": stdout,
            "stderr": stderr,
            "health_report": health_data,
            "account_state": state_data,
            **failure,
        }

    # --------------------------------------------------------------------------
    # Holdings-input reconciliation (no fill receipt exists -- this is advisory)
    # --------------------------------------------------------------------------
    def _prev_post_status(
        self, prev_run_dir: Optional[str], prev_post: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """(D5) Classify the REFERENCE itself: available / complete / WHY.

        `prev_post_available` answers "is there a previous planned book?"; it cannot answer
        "is that book a CONFIRMED one?" -- `{}` from a fully-liquidated round, a book
        re-derived from the ticket because `post_holdings.json` was never written, and an
        incomplete sidecar all looked identical (and all read as a clean pass).

        The verdict comes from the single owner (`StorageManager.post_holdings_meta_status`
        -> `classify_post_holdings_meta`), never re-derived here. Passed `None` for the
        directory it still returns the honest "no reference" answer (`available=False`,
        `reason="post_holdings_missing"`), so callers do not need a second branch.

        Keys are additive to `holdings_input_check`; no existing key changes meaning.
        """
        try:
            status = self.storage.post_holdings_meta_status(prev_run_dir, book=prev_post)
        except Exception as exc:  # a broken sidecar must not block the deploy
            logging.warning("[holdings-input-check] prev_post_status 判定失败（忽略）: %s", exc)
            return {
                "available": False,
                "complete": None,
                "reason": f"post_holdings_status_error: {exc}",
                "legacy": False,
                "meta_present": False,
                "path": None,
            }
        return {
            "available": bool(status.get("available")),
            # `None` = unknown (no sidecar / no book), NOT "incomplete": a legacy archive
            # legitimately has no sidecar and keeps its pre-D5 semantics.
            "complete": status.get("complete"),
            "reason": status.get("reason"),
            "legacy": bool(status.get("legacy")),
            "meta_present": bool(status.get("meta_present")),
            "path": status.get("path"),
        }

    def _check_holdings_input(
        self,
        current_holdings: Optional[Dict[str, Any]],
        val_date: str,
        strategy_key: Optional[str],
        universe_key: Optional[str],
        matrix_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compare the operator's INPUT book against the previous round's PLANNED book.

        Returns the block embedded in the response as ``holdings_input_check`` and in
        ``summary.json`` under the same key, so a stale-table deploy stays forensically
        traceable after the fact. Cash proxies (BIL/CASH/...) are dropped from the INPUT
        side only: `post_holdings_from_ticket` never records cash (cash is the implied NAV
        residual), so leaving them in would flag every single deploy forever.

        ``matrix_id`` switches the REFERENCE to the previous multi-strategy netting run
        (`get_previous_multi_netting_post_holdings`): matrix runs live in
        `<archive>/<date>/multi_netted_<matrix>` and are deliberately not part of the
        `(strategy, universe)` carry-forward chain, so the per-strategy walk would report
        "no reference" on every matrix deploy and the advisory check would be inert on
        exactly the path that produced the 2026-10-27 stale-book incident.

        Strict mode (`LIVETRADING_STRICT_HOLDINGS_INPUT=1`) raises
        `HoldingsInputMismatchError` BEFORE `save_holdings()` is called, so a refused
        deploy writes no `holdings.json` -- the archive keeps the last operator-confirmed
        book instead of recording a book we just said we do not believe.

        D5 (2026-10-29 incident): the differ above cannot see a defect that sits in the
        REFERENCE itself.  That day's report said `n_mismatched: 0` -- a clean pass --
        while the input carried 600584.SH and 600362.SH, two names the model had already
        exited, because those phantom 100-share lots had been written into the planned book
        by earlier rounds.  The independent witness is the previous run's
        `account_state.json` lifecycle machine: `prev_post[sym] > 0` for a symbol whose
        recorded state is FLAT / COOLDOWN / PENDING_ENTRY means the reference is stale.
        Those symbols are flagged as `PHANTOM_REFERENCE_ENTRY` (advisory) and `clean_pass`
        becomes False, so "no mismatch" can never again be reported as a clean pass.  Under
        strict mode a flagged reference refuses the deploy, same as a mismatch.
        """
        shares_input = {
            sym: value
            for sym, value in (current_holdings or {}).items()
            if not is_cash_symbol(sym)
        }
        if matrix_id:
            prev_post, prev_run_dir = self.storage.get_previous_multi_netting_post_holdings(
                date_str=val_date, matrix_id=matrix_id
            )
        else:
            prev_post, prev_run_dir = self.storage.get_previous_post_holdings(
                date_str=val_date, strategy_key=strategy_key, universe_key=universe_key
            )

        if prev_post is None:
            # No earlier plan to compare against (first ever run, or every earlier run
            # lacked both post_holdings.json and a ticket with target_shares).
            # (D5) The reference resolver hands back a DIRECTORY only when it found a plan,
            # so an incomplete sidecar / missing book would otherwise lose the reason that
            # explains it. Classify the newest earlier round instead -- that is the dir a
            # reader would have used, and its sidecar is what says why no plan came out.
            status_dir = prev_run_dir
            if status_dir is None and not matrix_id:
                earlier = self.storage._earlier_runs(
                    val_date, strategy_key, universe_key
                )
                if earlier:
                    status_dir = earlier[0].get("path")
            return {
                "mismatched": {},
                "n_mismatched": 0,
                "n_symbols": len(shares_input),
                "prev_post_available": False,
                "prev_post_run_dir": None,
                "strict": strict_holdings_input_enabled(),
                "phantom_reference": {},
                "n_phantom_reference": 0,
                "phantom_reference_warning_code": PHANTOM_REFERENCE_ENTRY,
                "reference_symbols_without_lifecycle": [],
                "prev_post_lifecycle_available": False,
                "clean_pass": True,
                # (D5) WHY there is no reference: the same classifier the readers use, so
                # "first ever run" / "file never produced" / "sidecar says incomplete" are
                # distinguishable instead of collapsing into one `False`.
                "prev_post_status": self._prev_post_status(status_dir, prev_post),
            }

        check = diff_holdings_input_vs_prev_post(shares_input, prev_post)
        check["prev_post_available"] = True
        check["prev_post_run_dir"] = prev_run_dir
        check["strict"] = strict_holdings_input_enabled()
        # (D5) `prev_post_available` only says a reference EXISTS. This says how much the
        # reference can be trusted: a `post_holdings.json` with `complete: true` (a
        # confirmed book, `{}` = flat) vs. a book RECONSTRUCTED from the ticket
        # (`post_holdings_missing`) vs. an incomplete sidecar vs. a legacy archive with no
        # sidecar at all. Additive: no existing key changes meaning.
        check["prev_post_status"] = self._prev_post_status(prev_run_dir, prev_post)

        # (D5) Cross-check the REFERENCE book against the previous run's lifecycle state.
        # `None` prev_run_dir (a legacy reference we could not attribute to a directory)
        # yields an empty lifecycle map -> nothing flagged, which is the correct
        # "no evidence" answer rather than a guessed one.
        prev_state: Dict[str, Any] = {}
        if prev_run_dir:
            try:
                prev_state = self.storage._load_json(
                    os.path.join(prev_run_dir, "account_state.json"), default={}
                ) or {}
            except Exception as exc:  # a broken baseline must not block the deploy
                logging.warning("[holdings-input-check] 上一轮 account_state 读取失败（忽略）: %s", exc)
                prev_state = {}
        prev_lifecycle = extract_lifecycle_states(prev_state)
        check.update(diff_reference_book_vs_lifecycle(prev_post, prev_lifecycle))
        check["prev_post_lifecycle_available"] = bool(prev_lifecycle)
        #: "Nothing to see here" needs BOTH halves: no diff AND no phantom reference.
        check["clean_pass"] = not (check["n_mismatched"] or check["n_phantom_reference"])

        if check["n_phantom_reference"]:
            phantom_line = format_phantom_reference_entries(check)
            logging.warning(
                "[holdings-input-check] %s (prev planned book: %s)",
                phantom_line,
                os.path.basename(os.path.normpath(prev_run_dir)) if prev_run_dir else "?",
            )
            if check["strict"]:
                raise HoldingsInputMismatchError(
                    "上一轮票面计划持仓本身已失效（生命周期状态显示标的不在持仓中），"
                    "已按严格模式（LIVETRADING_STRICT_HOLDINGS_INPUT=1）拒绝部署。"
                    + phantom_line
                )

        if check["n_mismatched"]:
            summary_line = format_holdings_input_mismatch(check)
            logging.warning(
                "[holdings-input-check] %s (prev planned book: %s)",
                summary_line,
                os.path.basename(os.path.normpath(prev_run_dir)) if prev_run_dir else "?",
            )
            if check["strict"]:
                raise HoldingsInputMismatchError(
                    "持仓输入与上一轮票面计划持仓不一致，已按严格模式"
                    "（LIVETRADING_STRICT_HOLDINGS_INPUT=1）拒绝部署。" + summary_line
                )
        return check

    def _same_day_planned_book(
        self, run_dir: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """PLANNED book of this date's ALREADY-COMPLETED round, or None (a new date).

        (ITEM 1, 2026-10-30) The reference the unedited-input gate compares against.  It is
        deliberately the SAME resolution the display and the seed use
        (`StorageManager._planned_book_from_run_dir`: `post_holdings.json`, else the ticket's
        `target_shares`, for either ticket family) applied to THIS date's dir -- never to an
        earlier date (`get_previous_post_holdings`), because the hazard is "the table still
        shows this date's plan".

        `run_dir` may be the session's base dir (single-strategy: the newest instance holds
        the plan a rerun would overwrite) or a matrix dir (`<archive>/<date>/multi_netted_*`,
        which has no instance subdirs).  A date with no completed round yields `None`, which
        is what keeps a FIRST-EVER deploy on a new date unaffected by the gate.
        """
        if not run_dir or not os.path.isdir(run_dir):
            return None
        candidates: List[str] = [self.storage.resolve_latest_instance_dir(run_dir) or run_dir, run_dir]
        seen = set()
        for candidate in candidates:
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            plan = self.storage._planned_book_from_run_dir(
                candidate, ("live_trading_ticket", "netted_trading_ticket")
            )
            if plan is not None:
                return plan
        return None

    def _refuse_unconfirmed_plan_input(
        self,
        submitted: Optional[Mapping[str, Any]],
        *,
        edited: bool,
        planned: Optional[Mapping[str, Any]],
        date_str: Optional[str],
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        matrix_id: Optional[str] = None,
    ) -> None:
        """REFUSE a book that IS this date's plan unless the caller says it was verified.

        (ITEM 1, 2026-10-30) The zero-order trap: the UI's table is painted from the plan, so
        an untouched table re-submits the plan as `current_holdings`; the engine then sizes
        "held == target" and emits NO order -- archived as a success.  `edited=True` is the
        caller's explicit statement that a human compared the book with broker fills.

        ORTHOGONAL to the empty-book gate (`resolve_explicit_book_source`), and placed AFTER
        it on purpose: an EMPTY book is that gate's business and is never classified here
        (an engine-empty book normalises to no positions, so it can never equal a non-empty
        plan).  A plan-shaped NON-empty book is never rescued by `confirm_empty_book`.

        Raises :class:`UnconfirmedPlanAsInputError` (a `LiveSeedBookMissingError`) BEFORE any
        side effect, so a refused round leaves no run dir, no `holdings.json`, no
        `nav_breakdown.json`, no `summary.json` and no launched child.
        """
        if edited or planned is None:
            return
        submitted_shares = {
            sym: shares
            for sym, shares in _shares_book(submitted).items()
            if not is_cash_symbol(sym)
        }
        # An EMPTY submitted book belongs to the empty-book gate, never to this one: this is
        # the independence the two gates promise, expressed in one line.
        if not submitted_shares:
            return
        planned_shares = {
            sym: shares
            for sym, shares in _shares_book(planned).items()
            if not is_cash_symbol(sym)
        }
        # `_shares_book` normalises `100` / `100.0` / `"100"` to the same int, which is
        # exactly the tolerance this comparison needs; a weight-mode book coerces to nothing
        # and therefore cannot masquerade as a plan.
        if submitted_shares != planned_shares:
            return
        logging.warning(
            "[plan-as-input] 提交的持仓与同日票面计划完全一致且未标记 %s=true，已拒绝部署: %s",
            EDITED_INPUT_FIELD,
            f"date={date_str} strategy={strategy_key} universe={universe_key} matrix_id={matrix_id}",
        )
        raise UnconfirmedPlanAsInputError(
            _plan_as_input_unconfirmed_message(
                date_str, strategy_key, universe_key, matrix_id=matrix_id
            )
        )

    def run_live_deploy(
        self,
        strategy_file: str,
        universe_file: Optional[str] = None,
        custom_symbols: Optional[List[str]] = None,
        as_of_date: Optional[str] = None,
        start_date: Optional[str] = None,
        portfolio_value: float = 100000.0,
        current_holdings: Optional[Dict[str, Any]] = None,
        data_provider: Optional[str] = None,
        lot_size: Optional[int] = None,
        strategy_key: Optional[str] = None,
        universe_key: Optional[str] = None,
        strategy_name: Optional[str] = None,
        universe_name: Optional[str] = None,
        guard_latency_bars: int = 2,
        #: (`NV16`, split by path) TICKETING default False: this deploy emits an order ticket, so
        #: the post-close->next-open window may only be relaxed by an explicit caller value; the
        #: runner stays fail-closed past its declared open (`MissedExecutionOpenError`).
        allow_intraday: bool = False,
        cash: Optional[float] = None,
        nav_override: bool = False,
        max_single_position: Optional[float] = None,
        enforce_mv_cap: bool = False,
        liquidate_stale_input_lots: bool = False,
        confirm_empty_book: bool = False,
        #: (ITEM 1, 2026-10-30) Appended LAST so every existing positional caller keeps its
        #: meaning.  "The operator asserts the submitted holdings were reviewed against
        #: broker fills" -- never inferred; see `_refuse_unconfirmed_plan_input`.
        edited: bool = False,
        #: (P1-1, 2026-11-12) Same contract as `run_health_check`'s parameter: `HH:MM`,
        #: appended after `edited` (still last), and ONLY forwarded when supplied
        #: (`None` = the child keeps its 20:00 default and argv is unchanged).
        intraday_publish_after: Optional[str] = None,
        #: (Phase B, 2026-11-30; default flipped 2026-12-08 by `BASE_VERSION 3.0.0`)
        #: Forwarded LAST, and ONLY when true: `False` reproduces the pre-toggle Stage-2
        #: argv byte for byte.  The SERVICE default stays `False` so direct/batch callers
        #: keep their old argv; the WEB default lives on
        #: `models.RunDeployRequest.use_operator_cost_basis` (now `True` -- the operator
        #: cost became a MANDATORY model input, so the child uses it whether or not the
        #: token is present), and `server.py` re-lists this keyword EXPLICITLY (a model
        #: field that is not re-listed there is silently dropped -- the trap that lost
        #: `cash`). The child's `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` kill-switch
        #: still wins over `True`, and now makes the child REFUSE TO ISSUE A TICKET
        #: (never re-anchor on the reference price); see `_get_subprocess_env` (it starts
        #: from `os.environ`, so the web host's environment reaches the child unchanged).
        use_operator_cost_basis: bool = False,
    ) -> Dict[str, Any]:
        """Execute Stage 2 Live Deployment.

        ``cash``/``nav_override`` feed the dividend-aware NAV engine (`valuation.compute_nav`):
        ``cash=None`` means "use the parked-cash holding (BIL / 511880)", and
        ``nav_override=True`` means the operator pinned ``portfolio_value`` by hand.
        Both the archived summary and the child's ``--portfolio-value`` are derived from that
        mark, never from the raw form value (see `_resolve_nav`).

        ``max_single_position`` / ``enforce_mv_cap`` / ``liquidate_stale_input_lots`` are the
        D6/D7 delivery-time guards (2026-10-29 incident).  All three default to the
        no-order-change behaviour: `None`/`False` means the flags are NOT passed to the
        child at all, so the next live run cannot change unless somebody asks.  Passing
        ``max_single_position=0.20`` only sets the CAP the child annotates against; the
        order-changing part is ``enforce_mv_cap=True`` (CLI `--enforce-mv-cap`).  The
        child-side env kill-switches (`LIVETRADING_DISABLE_MV_CAP=1`,
        `LIVETRADING_DISABLE_STALE_LOT_LIQUIDATION=1`) win over these flags.

        ``confirm_empty_book`` (fix 1, default ``False``) is the ONLY way an EMPTY explicit
        book may be deployed: without it an empty/all-zero ``current_holdings`` is refused
        with :class:`EmptyBookConfirmationRequiredError` (a ``LiveSeedBookMissingError``),
        because an empty book is indistinguishable from "the table was never filled in" and
        would size a full liquidation.  There is intentionally no env override.

        ``edited`` (ITEM 1, default ``False``) is the ONLY way a NON-empty explicit book that
        is identical to this date's already-completed plan may be deployed: without it such a
        book is refused with :class:`UnconfirmedPlanAsInputError` (also a
        ``LiveSeedBookMissingError``), because the plan re-submitted as holdings sizes "held
        == target" -- zero orders, silently.  The two gates are INDEPENDENT (see
        `_refuse_unconfirmed_plan_input`).

        REFUSAL ORDERING (fix 2): the seed book, the empty-book confirmation, the
        unedited-plan gate and the opt-in strict-input gate are all decided BEFORE
        `_resolve_stage2_run_dir` allocates this round's directory (which also CONSUMES the
        Stage-1 hand-off).  A refused deploy therefore leaves no `summary.json` /
        `account_state.json` / `holdings.json` / `nav_breakdown.json` behind, keeps the
        hand-off pending and launches no child.
        """
        # (P1-1) Validated BEFORE the run dir is allocated / the hand-off consumed, so a
        # malformed `HH:MM` refuses the round without touching the archive.
        publish_after = normalize_intraday_publish_after(intraday_publish_after)
        provider = data_provider or self.storage.default_data_provider or "marketdb"
        strat_key, univ_key, strat_name, univ_name = self.storage.resolve_keys(
            strategy_file=strategy_file,
            universe_file=universe_file,
            custom_symbols=custom_symbols,
            strategy_key=strategy_key,
            universe_key=universe_key,
        )
        if strategy_name:
            strat_name = strategy_name
        if universe_name:
            univ_name = universe_name

        val_date = as_of_date or self._market_clock_val_date(universe_file, custom_symbols)
        explicit_as_of = as_of_date or None
        as_of_source = "explicit" if explicit_as_of else "market_clock"
        # (2026-11-08/184755 incident) Same fail-before-side-effects rule as
        # `run_health_check`: a pinned non-trading as-of must not reach `get_run_dir`.
        if explicit_as_of:
            self._assert_explicit_as_of_is_trading_session(
                val_date, universe_file, custom_symbols
            )
        base_dir = self.storage.get_run_dir(strat_key, univ_key, val_date, prefer_existing=True)
        # (L2.4) Archive key == valuation session (never the host's `date.today()`).
        self._assert_archive_keyed_by(base_dir, val_date)

        strat_path = self._resolve_strategy(strategy_file)

        # ------------------------ VALIDATION / REFUSALS ONLY ------------------------
        # (fix 2) Nothing in this block may touch the archive.  `_resolve_stage2_run_dir`
        # POPS the Stage-1 hand-off and CREATES this round's instance dir, and the
        # `account_state.json` seed / `resolved_universe.txt` / `nav_breakdown.json` writes
        # below all target that dir -- so a refusal decided AFTER them would leave a
        # half-built archive entry AND eat the Stage-1 -> Stage-2 hand-off for a deploy that
        # never happened.  INVARIANT: a refused deploy (unknown seed, unconfirmed empty
        # book, or the opt-in strict-input gate) leaves the archive byte-unchanged, keeps
        # the hand-off pending and launches no child.
        # --------------------------------------------------------------------------
        # Resolve holdings
        if current_holdings is not None:
            effective_holdings = current_holdings
            # (fix 1) The UI always submits the book explicitly, so this arm is the normal
            # path -- and it is also how an EMPTY holdings table arrives, as `{}`.  Refuses
            # an unconfirmed empty/all-zero book (`EmptyBookConfirmationRequiredError`) and
            # returns the label that records WHICH explicit book this was.
            holdings_seed_source = resolve_explicit_book_source(
                effective_holdings,
                confirm_empty_book,
                date_str=val_date,
                strategy_key=strat_key,
                universe_key=univ_key,
            )
            # (ITEM 1, 2026-10-30) A NON-empty book that is byte-for-byte this date's plan is
            # the table re-submitted untouched (`app.js` paints the plan into it): the engine
            # would size "held == target" and emit ZERO orders, silently.  Refused unless the
            # caller states `edited=true`.  Ordered AFTER the empty-book gate (that one owns
            # the empty case; this one never looks at it) and BEFORE every side effect.
            self._refuse_unconfirmed_plan_input(
                effective_holdings,
                edited=edited,
                planned=self._same_day_planned_book(base_dir),
                date_str=val_date,
                strategy_key=strat_key,
                universe_key=univ_key,
            )
        else:
            # (2026-10-30) STRICT seed resolution -- see `strict_seed_book_enabled`.
            # The book must come from the run archive (`operator_snapshot` = this
            # session's own pre-trade snapshot, `previous_post_holdings` = the last
            # round's PLANNED post-ticket book).  `(None, "none")` means "unknown" and is
            # a REFUSAL: sizing from an empty book turns every target weight into a fresh
            # BUY and re-buys lots the archive says were sold (2026-10-30 / 600584.SH /
            # 600362.SH resurrecting through a duplicate `data/current_holdings.json`).
            # `{}` with a real source is a CONFIRMED all-cash book and is honoured.
            # Raised HERE -- before the run dir is allocated, before `_resolve_nav`, before
            # `save_holdings`, before argv assembly and before the child starts -- so a
            # refused deploy leaves the archive byte-unchanged (no instance dir, no
            # `account_state.json`, no `holdings.json`, no `nav_breakdown.json`, no
            # `summary.json`), keeps the Stage-1 hand-off pending and launches no subprocess
            # (same shape as the `HoldingsInputMismatchError` strict-input refusal below).
            seed, seed_source = self.storage.resolve_seed_holdings(val_date, strat_key, univ_key)
            if seed is None:
                if strict_seed_book_enabled():
                    raise LiveSeedBookMissingError(
                        _seed_book_missing_message(val_date, strat_key, univ_key)
                    )
                logging.warning(
                    "[seed-book] %s=0 已显式关闭严格种子持仓校验：%s 的归档里没有种子持仓"
                    "（快照 / 上一轮计划簿均缺失），回退到旧的 get_holdings() 解析。"
                    " 本次部署的 holdings_seed_source 记为 legacy_get_holdings_fallback。",
                    STRICT_SEED_BOOK_ENV,
                    f"date={val_date} strategy={strat_key} universe={univ_key}",
                )
                seed = self.storage.get_holdings(
                    date_str=val_date, strategy_key=strat_key, universe_key=univ_key
                )
                seed_source = "legacy_get_holdings_fallback"
                if not seed:
                    # Even in the opt-out mode an EMPTY book is never allowed to look like
                    # a resolution: name it, so the run's summary + log carry the warning.
                    logging.warning(
                        "[seed-book] 回退解析返回空簿：本次部署将按“全部空仓”计价。"
                        " 若持仓表其实有仓位，请立即终止该轮并显式提交持仓。"
                    )
            effective_holdings = seed
            holdings_seed_source = seed_source

        # Advisory reconciliation of the INPUT book against the previous round's PLANNED
        # post-trade book (see `diff_holdings_input_vs_prev_post`). This system has no
        # broker fill receipt, so a mismatch means "the table may still be holding the
        # pre-trade book" -- NOT "the trade failed". Default: warn + report; only
        # `LIVETRADING_STRICT_HOLDINGS_INPUT=1` turns it into a refusal -- which is why it
        # stays INSIDE this validation block, ahead of the run-dir allocation: a refused
        # round must not leave a `nav_breakdown.json` behind either.
        holdings_input_check = self._check_holdings_input(
            effective_holdings,
            val_date=val_date,
            strategy_key=strat_key,
            universe_key=univ_key,
        )

        # ------------------------ SIDE EFFECTS START HERE ------------------------
        # (L2.62) Reuse the directory Stage 1 allocated for THIS round (both stages of one
        # deploy share it); otherwise allocate our own, deduping a double-click within
        # `PENDING_STAGE2_REUSE_SECONDS`.
        pending_key = self._instance_key(strat_key, univ_key, val_date)
        run_dir, inherited_owned, handoff = self._resolve_stage2_run_dir(base_dir, pending_key)
        self._assert_archive_keyed_by(run_dir, val_date)
        os.makedirs(run_dir, exist_ok=True)
        summary_file = os.path.join(run_dir, "summary.json")
        pre_summary = self.storage._load_json(summary_file, default={}) or {}

        # (L2.62) The in-process Stage-1 hand-off is the fast path; a restart / another
        # uvicorn worker has no entry, so the gate report is re-resolved from this
        # session's archive instead of being silently dropped (see the method's docstring).
        # `health_rep_file` may therefore point at an EARLIER instance's report, and the
        # summary records which one (`health_report_source` / `inherited_from`).  Resolved
        # BEFORE any further write so a refused (ungated) round leaves no half-written dir.
        health_rep_file, health_gate_fields = self._resolve_stage2_health_gate(
            base_dir, run_dir, handoff
        )
        #: This round's own copy of the gate report. It is where the post-run 5m
        #: normalization writes when the report was INHERITED, so a Stage-2-only round can
        #: never mutate a previous instance's archive (de-merge applies to files too).
        health_rep_local_file = os.path.join(run_dir, STAGE1_HEALTH_REPORT_FILENAME)

        univ_path = self._resolve_universe(universe_file, custom_symbols, run_dir)
        account_state_file = os.path.join(run_dir, "account_state.json")

        # (L2.62) A fresh instance dir starts WITHOUT `account_state.json`; Stage 2 reads
        # forward-only state (lifecycle / entry-price / streak) from it, so seed it from the
        # newest run at-or-before this session -- on a rerun that is THIS session's earlier
        # instance (what the flat layout kept in the same file, and the reason the
        # carry-forward chain must not be allowed to break).
        #
        # (2026-11-12 seeding race) Same CREATE-ONLY helper as Stage 1: it never rewrites a
        # state Stage 1 already wrote for `val_date` (that write carries the round's own
        # version triple) and it stamps this round's triple when the seed itself is already
        # dated `val_date`. `install_prior_state=False` keeps this path's historical shape --
        # Stage 2 resolves `prior_state` itself (`apply_prior_state_selection`).
        self._seed_round_account_state(
            account_state_file,
            val_date=val_date,
            strat_key=strat_key,
            univ_key=univ_key,
            version_triple=self._round_version_triple(strat_path),
            install_prior_state=False,
        )
        # (Phase A, 2026-11-30 / state-inheritance, 2026-12-01) Record the cost basis IN FORCE
        # for this round through the ONE reader (`storage.resolve_entry_cost_basis`): the write
        # side must not re-derive "sidecar vs inherited vs backfill" on its own, or the number
        # persisted here could disagree with the number `GET /api/holdings` paints and the
        # chain would quietly break at the next session.  Written BEFORE the child starts so
        # its `account_state.json` read already carries the provenance; re-applied after the
        # child returns (below) because the child rewrites the file.  Pure bookkeeping: no
        # action / weight / share / entry_price value is derived from it.
        round_entry_cost_basis = self._resolve_round_entry_cost_basis(
            val_date, strat_key, univ_key
        )
        operator_entry_cost_basis = self._entry_price_map(
            round_entry_cost_basis.get(ENTRY_PRICES_FIELD)
        )
        operator_entry_cost_basis_source = round_entry_cost_basis.get(
            ENTRY_COST_BASIS_SOURCE_FIELD
        )
        operator_entry_cost_basis_source_date = round_entry_cost_basis.get(
            ENTRY_PRICES_SOURCE_DATE_FIELD
        )
        self._install_entry_cost_basis(
            account_state_file,
            operator_entry_cost_basis,
            source_date=self._round_entry_cost_basis_source_date(
                round_entry_cost_basis
            ),
            source=operator_entry_cost_basis_source,
            reference=round_entry_cost_basis.get(ENTRY_PRICE_REFERENCE_FIELD),
        )
        # (D6', 2026-11-30) Inputs for the read-only cost-basis health checks, captured
        # BEFORE the child runs: the child rewrites `account_state.json` (and sets
        # `entry_prices` for positions it just opened), so a post-child read could no longer
        # say which reference basis the operator replaced. `_install_entry_cost_basis` above
        # never touches `entry_prices`, so the snapshot below is the previous round's basis.
        prior_ticket_entry_prices = self._ticket_entry_prices(account_state_file)
        operator_entry_prices_input_at = (
            self._entry_prices_input_at_from_sidecar(run_dir)
            or operator_entry_cost_basis_source_date
        )

        # (NAV) Mark the book BEFORE any further side effect or argv assembly.  Fails
        # closed: a book that cannot be valued is a refusal by default (see `_resolve_nav`),
        # so the run directory never gains a holdings.json for a deploy that will not happen.
        nav_info = self._resolve_nav(
            effective_holdings,
            as_of=val_date,
            cash=cash,
            # (LV1-TIMEBASE) The deploy form's cash (`payload.cash`, or the parked-cash
            # holding marked at `val_date`) is the operator's assertion about the CURRENT
            # book, so its timebase is this session. Stamped explicitly instead of inferred.
            cash_as_of=val_date,
            #: (P1-3, 2026-11-12) WHERE that stamp came from. An override is named first:
            #: the operator pinned the NAV by hand, so the timebase is theirs even when a
            #: form cash also exists.
            cash_as_of_source=(
                CASH_AS_OF_SOURCE_OPERATOR_OVERRIDE
                if nav_override
                else (
                    CASH_AS_OF_SOURCE_OPERATOR_FORM
                    if cash is not None
                    else CASH_AS_OF_SOURCE_MISSING
                )
            ),
            portfolio_value=portfolio_value,
            nav_override=nav_override,
            provider=provider,
            strategy_key=strat_key,
            universe_key=univ_key,
            exclude_dir=run_dir,
        )
        # (P1-3) WARNING ONLY, computed against the PREVIOUS archived round's residual
        # (`exclude_dir=run_dir` keeps this round's own dir out of the walk, so a rerun
        # compares with the round before it, not with itself). Never refuses the deploy.
        previous_cash, _previous_cash_as_of, _previous_summary = (
            self._archived_cash_for(
                val_date, strat_key, univ_key, exclude_dir=run_dir
            )
        )
        self._flag_cash_identical_to_previous_round(nav_info, previous_cash)
        #: The value the child receives (`--portfolio-value`).  For the computed path this is
        #: the engine's dividend-inclusive mark -- deliberately NOT `portfolio_value`.
        effective_portfolio_value = nav_info["nav_effective"]
        # (D8, 2026-11-11) TWO SNAPSHOTS, TWO PATHS -- Stage 2 MUST NOT overwrite the gate's.
        #
        # THE DEFECT THIS CLOSES. `nav_breakdown.json` used to be written twice per round:
        # `run_health_check` pre-staged it before the gate child (LV11) and THIS line
        # rewrote the same path with Stage 2's mark. Whenever the two marks differ -- the
        # pre-stage uses the previous round's archived cash, Stage 2 uses the operator's
        # form cash -- the archived file stopped being the number the breaker decided on.
        # 2026-11-09/204716: gate `nav_effective = 197,899.90` (equity 172,303.00 + archive
        # cash 25,596.90), archived `197,899.60` (form cash 25,596.60). Audit point: the
        # gate input is unreconstructable from the archive, so "the breaker saw X" cannot be
        # proven after the fact. `nav_breakdown.json` therefore stays EXACTLY what Stage 1
        # read, and Stage 2's own mark goes to `nav_breakdown.stage2.json`.
        #
        # STAGE-2-ONLY ROUNDS (restart / another uvicorn worker / no Stage 1 at all) have
        # no gate snapshot in this (freshly allocated) directory. There is nothing to
        # preserve, so the legacy path is still populated for readers that only know that
        # filename -- and the summary says which case it was
        # (`nav_gate_snapshot_source`), never silently pretending a gate ran.
        stage2_nav_path = self._write_nav_breakdown(
            run_dir, nav_info, filename=NAV_BREAKDOWN_STAGE2_FILENAME
        )
        gate_nav_path = os.path.join(run_dir, NAV_BREAKDOWN_FILENAME)
        gate_nav = self._read_nav_breakdown(gate_nav_path)
        if gate_nav is not None:
            gate_nav_source = "stage1_gate_snapshot"
        else:
            self._write_nav_breakdown(run_dir, nav_info)
            gate_nav = nav_info
            gate_nav_source = "stage2_nav_no_stage1_snapshot"
            logging.warning(
                "[D8] %s: 本目录没有 Stage-1 预置的估值快照（仅 Stage 2 / 重启 / 多 worker），"
                "门禁字段回落为 Stage-2 自己的估值并标记 nav_gate_snapshot_source=%s；"
                "这不是门禁依据，summary 的 nav_*_stage2 仍单独留痕。",
                run_dir,
                gate_nav_source,
            )
        print(
            f"[ExecutionService] (D8) 估值快照分开落盘: gate={gate_nav_path} "
            f"(source={gate_nav_source}, nav_effective={gate_nav.get('nav_effective')}, "
            f"cash={gate_nav.get('cash')}) | stage2={stage2_nav_path} "
            f"(nav_effective={nav_info.get('nav_effective')}, cash={nav_info.get('cash')})"
        )

        # Save holdings snapshot in run_dir and globally. (L2.62) `run_dir` pins the archive
        # write to THIS round's instance directory -- "latest" would resolve the session's
        # base dir and break the carry-forward chain.
        holdings_file = os.path.join(run_dir, "holdings.json")
        self.storage.save_holdings(
            effective_holdings,
            date_str=val_date,
            strategy_key=strat_key,
            universe_key=univ_key,
            run_dir=run_dir,
        )

        cmd = [
            self.storage.python_executable,
            self.storage.stage2_script,
            "--strategy-file", strat_path,
            "--universe-file", univ_path,
            "--portfolio-value", str(effective_portfolio_value),
            "--current-holdings-file", holdings_file,
            "--output-dir", run_dir,
            "--account-state-file", account_state_file,
            "--data-provider", provider,
        ]
        # (C6) No `--as-of-date` unless the operator pinned a session explicitly.
        cmd.extend(self._as_of_args(explicit_as_of))

        start_d = start_date or getattr(self.storage, "default_start_date", None)
        if start_d:
            cmd.extend(["--start-date", start_d])
        if health_rep_file and os.path.exists(health_rep_file):
            cmd.extend(["--health-report-file", health_rep_file])
        if lot_size is not None and lot_size > 0:
            cmd.extend(["--lot-size", str(lot_size)])
        if self.storage.cache_dir:
            cmd.extend(["--cache-dir", self.storage.cache_dir])
        cmd.append("--enable-intraday-5m")
        if guard_latency_bars is not None:
            cmd.extend(["--guard-latency-bars", str(guard_latency_bars)])
        if allow_intraday:
            cmd.append("--allow-intraday")
        else:
            cmd.append("--no-allow-intraday")
        # (D7, 2026-10-29 incident) Delivery-time market-value cap. The child clamps ONLY
        # when `--enforce-mv-cap` is present; the cap VALUE alone is warn-only, so passing
        # it here cannot change an order by itself.
        if max_single_position is not None and max_single_position > 0:
            cmd.extend(["--max-single-position", str(max_single_position)])
        if enforce_mv_cap:
            cmd.append("--enforce-mv-cap")
        # (D6, 2026-10-29 incident) Residual-lot liquidation is opt-in: without this flag
        # the child only annotates + warns on a stale input lot.
        if liquidate_stale_input_lots:
            cmd.append("--liquidate-stale-input-lots")
        # (P1-1, 2026-11-12) ONLY when the operator supplied one -- see `run_health_check`:
        # no token for `None`, so the pre-P1-1 argv is reproduced byte for byte and the two
        # stages judge the same 5m availability axis.
        if publish_after:
            cmd.extend([INTRADAY_PUBLISH_AFTER_FLAG, publish_after])
        # (Phase B, 2026-11-30; 2026-12-08 `BASE_VERSION 3.0.0`) Operator-maintained
        # weighted cost basis as the model/lifecycle anchor. Appended LAST and ONLY for
        # `True`, so `False`/unsupplied keeps the child argv byte-identical to the
        # pre-toggle one. The child now uses the cost basis REGARDLESS of this token (it
        # is a mandatory model input), so the token is compatibility-only; the child's
        # env kill-switch still wins and now REFUSES TO ISSUE A TICKET. No argv token is
        # invented for the "off" request (a hypothetical `--no-use-operator-cost-basis`
        # does not exist).
        if use_operator_cost_basis:
            cmd.append("--use-operator-cost-basis")

        print(f"[ExecutionService] Running Stage 2 Live Deployment: {' '.join(cmd)}")
        # (LV11) An explicit "人工覆盖净值" IS the operator's assertion that the book could not
        # be engine-marked, so it is also the one documented acknowledgement that lets Stage 2
        # proceed while Stage 1's breaker verdict is UNKNOWN (the bootstrap case: a brand-new
        # account has no archive for Stage 1 to mark). The child records it in `summary.json`
        # (`gate_degraded_acknowledged`); without this the child REFUSES to issue a ticket.
        stage2_env_extra: Dict[str, str] = {}
        if nav_override:
            stage2_env_extra[ALLOW_DEGRADED_GATE_ENV] = "1"
        proc = subprocess.run(
            cmd,
            cwd=self.storage.repo_root,
            env=self._get_subprocess_env(stage2_env_extra),
            capture_output=True,
            text=True,
        )

        stdout = proc.stdout
        stderr = proc.stderr
        success = proc.returncode == 0

        # Load generated trading ticket CSV/JSON
        csv_file = os.path.join(run_dir, "live_trading_ticket.csv")
        ticket_json_file = os.path.join(run_dir, "live_trading_ticket.json")
        ticket_records = []
        #: PLANNED post-ticket book ("if every row filled as instructed"), None = unknown.
        #: Surfaced to the UI as `holdings_plan` so the holdings table can be refreshed
        #: with what the book SHOULD be -- never presented as a fill receipt.
        post_holdings: Optional[Dict[str, int]] = None
        #: (NV10) Outcome of writing the book+sidecar PAIR, mirrored into `summary.json`
        #: (`post_holdings_written` / `post_holdings_reason`). Defaults describe "no ticket",
        #: so a round that never produced one is not mistaken for one that lost its book.
        post_holdings_write: Dict[str, Any] = {
            "written": False,
            "book_written": False,
            "meta_written": False,
            "complete": False,
            "reason": "no_ticket",
            "source": None,
            "n_symbols": None,
            "as_of": None,
            "path": None,
            "meta_path": None,
            "error": None,
        }
        try:
            # (LV2) The ticket may be the pre-LV2 bare list OR the versioned envelope
            # (`{"ticket_schema": ..., "execution_session": ..., "orders": [...]}`), and the
            # JSON and the CSV are written by the same child. Normalize through
            # `ticket_order_rows`/`replace_ticket_orders` so (a) an envelope never reaches
            # `ticket_records` as a dict-of-str, and (b) re-serializing from the CSV does not
            # strip the timing block out of this round's archive.
            ticket_payload: Any = []
            if os.path.exists(ticket_json_file):
                ticket_payload = self.storage._load_json(ticket_json_file, default=[])
            if os.path.exists(csv_file):
                csv_newer = (not os.path.exists(ticket_json_file)) or (
                    os.path.getmtime(csv_file) > os.path.getmtime(ticket_json_file)
                )
                if csv_newer:
                    ticket_payload = replace_ticket_orders(
                        ticket_payload, parse_ticket_csv(csv_file)
                    )
                    self.storage._save_json(ticket_json_file, ticket_payload)
            ticket_records = ticket_order_rows(ticket_payload)

            if ticket_records:
                for r in ticket_records:
                    if isinstance(r, dict) and is_placeholder_stock_name(r.get("name"), r.get("symbol")):
                        r["name"] = get_stock_name(r.get("symbol"), r.get("symbol"))
                # (NV10) The PAIR, not just the book. This used to write `post_holdings.json`
                # and NEVER its `post_holdings.meta.json` attestation -- byte-identical to a
                # pre-D5 legacy round, i.e. a lost sidecar was indistinguishable from an old
                # archive. `ensure_post_holdings_attestation` leaves an already-attested dir
                # byte-unchanged (the child's own `source: "replay"` and `generated_at`
                # survive) and otherwise fills the gap fail-closed.
                post_holdings = post_holdings_from_ticket(ticket_records)
                if post_holdings is not None:
                    post_holdings_write = self.storage.ensure_post_holdings_attestation(
                        run_dir,
                        post_holdings,
                        as_of=val_date,
                    )
                else:
                    post_holdings_write.update(
                        written=False,
                        reason="ticket_without_target_shares",
                        path=os.path.join(run_dir, "post_holdings.json"),
                    )
        except Exception as e:
            post_holdings_write.update(
                written=False,
                complete=False,
                reason="ticket_load_error",
                error=f"{type(e).__name__}: {e}",
            )
            print(f"[ExecutionService] Error loading or converting ticket: {e}")

        state_data = self.storage._load_json(account_state_file, default=None)
        # (L2.62) `health_rep_file` is `None` only when this session has no gate report at
        # all (a Stage-2-only deploy); `_read_health_report` owns the unreadable case.
        health_data = self._read_health_report(health_rep_file) if health_rep_file else None
        # (L2.4, §9/§12-11) Stage 2 fetches its own 5m series, so THIS stage's stdout
        # marker is consulted first; the report is normalized in place when zero rows.
        intraday_obs = reconcile_intraday_5m_observability(
            health_data, stdout=stdout, as_of_date=val_date
        )
        if isinstance(health_data, dict) and health_data:
            health_data["intraday_5m"] = intraday_obs
            # (L2.62) Always write THIS round's own copy. When the report was inherited
            # from an earlier instance, `health_rep_file` points at THAT archive, and
            # writing there would mutate a previous round's directory -- the file-level
            # form of the cross-round merge the de-merge prevents.
            self.storage._save_json(health_rep_local_file, health_data)

        # (Phase A + state-inheritance) Re-apply after the child: it rewrites
        # `account_state.json` from its own dict, and the provenance keys must survive that
        # round-trip.  Re-RESOLVED here (not the pre-child dict) on purpose: the inheritance
        # filter is "held now AND held before", and only now is the POST-trade book on disk --
        # a symbol this round fully liquidated must drop out of the cost map, and a same-day
        # re-entry must not inherit the old lot's number.  `entry_prices` (the engine's rolling
        # reference) is never written by this block.
        round_entry_cost_basis = self._resolve_round_entry_cost_basis(
            val_date, strat_key, univ_key
        )
        post_basis = self._entry_price_map(
            round_entry_cost_basis.get(ENTRY_PRICES_FIELD)
        )
        entry_price_reference = dict(
            round_entry_cost_basis.get(ENTRY_PRICE_REFERENCE_FIELD) or {}
        )
        if isinstance(post_holdings, dict):
            post_held_syms = {
                str(s)
                for s, q in post_holdings.items()
                if str(s).upper() not in ("BIL", "CASH")
                and self.storage._is_positive_book_qty(q)
            }
            post_basis = {s: p for s, p in post_basis.items() if s in post_held_syms}
            state_refs = (
                self._entry_price_map(state_data.get("entry_prices"))
                if isinstance(state_data, Mapping)
                else {}
            )
            fallback_refs = self._entry_price_map(entry_price_reference)
            merged_refs = {**fallback_refs, **state_refs}
            entry_price_reference = {
                s: merged_refs[s]
                for s in sorted(post_held_syms - set(post_basis))
                if s in merged_refs
            }
        if isinstance(state_data, dict):
            try:
                self._apply_entry_cost_basis_state(
                    state_data,
                    post_basis,
                    source=round_entry_cost_basis.get(ENTRY_COST_BASIS_SOURCE_FIELD),
                    source_date=self._round_entry_cost_basis_source_date(
                        round_entry_cost_basis
                    ),
                    reference=entry_price_reference,
                )
            except Exception as exc:  # provenance must never block a round
                logging.warning("[ENTRY COST BASIS] 回写失败（忽略）: %s", exc)
        if state_data:
            self.storage.save_account_state(
                state_data,
                date_str=val_date,
                strategy_key=strat_key,
                universe_key=univ_key,
                run_dir=run_dir,
            )
        # (D6', 2026-11-30b) THE AUDIT'S SYMBOL SCOPE: the union of the operator basis, the
        # engine reference AND every ordered symbol -- never just the post-round book.
        # `entry_prices` is holdings-shaped, so a round that liquidates a position deletes it
        # from the map and both blocks below used to iterate only the survivors.
        # 2026-11-30/145159 sold 600900.SH on the vol ceiling; its ticket reference (30.38)
        # survived ONLY in `prior_state.entry_prices`, so the operator's 27.825 (-8.4%) was
        # never reported.  `prior_round_reference` is the PRE-round basis `entry_basis_reset`
        # compares against (adding post-round values there would let a position opened TODAY
        # read as "the basis moved"); `round_ticket_reference` adds this round's values for
        # the mismatch's `ticket` side.
        try:
            prior_round_reference = self._merged_entry_prices(
                self._prior_entry_prices_from_state(state_data),
                prior_ticket_entry_prices,
            )
            round_ticket_reference = self._merged_entry_prices(
                prior_round_reference,
                state_data.get("entry_prices")
                if isinstance(state_data, Mapping)
                else None,
            )
        except Exception as exc:  # warn-only: an audit input must never block a round
            logging.warning("[ENTRY COST BASIS] 参考价并集构建失败（忽略）: %s", exc)
            prior_round_reference = self._merged_entry_prices(prior_ticket_entry_prices)
            round_ticket_reference = dict(prior_round_reference)
        # (Phase A) Record-only reconciliation against the ticket's own `entry_prices`.
        # Never refuses, never re-sizes: a divergence is evidence about the operator's
        # estimate, not an order.
        try:
            entry_cost_basis_mismatch = self._entry_cost_basis_mismatch(
                state_data,
                ticket_entry_prices=round_ticket_reference,
                round_symbols=self._ticket_order_symbols(ticket_records),
                operator_cost_basis=operator_entry_cost_basis,
            )
        except Exception as exc:  # warn-only: never block a round
            logging.warning(
                "[ENTRY COST BASIS] entry_cost_basis_mismatch 生成失败（忽略）: %s", exc
            )
            entry_cost_basis_mismatch = {}

        # (C6) Classify a gate/staleness refusal out of the child's traceback so the UI
        # can say why (and what to do) instead of only `code N`; `stderr` stays raw.
        failure = summarize_execution_failure(
            stderr, returncode=proc.returncode, label="Stage 2 Live Deployment"
        ) if not success else {}

        # (NV10) FAIL CLOSED. A round that shipped a ticket but whose post-trade book could
        # not be attested is NOT a successful round: the next session would seed from an
        # un-attested (or worse, partial) book while this one claims SUCCESS. The child now
        # raises `PostHoldingsAttestationError` for its own failures (that arm already lands
        # in `failure` above via `returncode != 0`); this arm covers a write that failed HERE,
        # after the child succeeded -- the case that used to be a bare `print(...)`.
        if (
            success
            and ticket_records
            and not post_holdings_write.get("written")
            and post_holdings_write.get("reason") == "post_holdings_write_failed"
            # No ticket rows with `target_shares` -> the book is UNDERIVABLE, not lost; that
            # is reported through `post_holdings_written=false` + its reason instead of
            # failing a round whose orders are already correct (see NV10 in
            # `docs/development_plan.md`).
        ):
            success = False
            headline = (
                "票据已出，但交易后账簿 post_holdings.json / post_holdings.meta.json "
                "未能落盘 —— 本轮不得视为成功（下一轮无法安全地以此为种子）"
            )
            hint = (
                "检查 run_dir 的写权限与磁盘空间后重跑本轮；"
                "残缺的 sidecar 会保持 complete=false，读取方会拒绝使用该账簿。"
            )
            detail = (
                f"reason={post_holdings_write.get('reason')} "
                f"error={post_holdings_write.get('error')} "
                f"run_dir={run_dir}"
            )
            # Built from the SAME helper so every key the summary/UI expects
            # (`error_excerpt` / `error_message` included) is present, then overridden with
            # this defect's cause instead of a child traceback there is none of.
            failure = summarize_execution_failure(
                "", returncode=proc.returncode, label="Stage 2 Live Deployment"
            )
            failure.update(
                error_kind="PostHoldingsAttestationError",
                error_headline=headline,
                error_hint=hint,
                error_detail=detail,
                error_excerpt=detail,
                error_message=(
                    f"Stage 2 Live Deployment 未完成（票据已出但交易后账簿未落盘）：{headline}"
                    f"\n原因原文：{detail}\n处理建议：{hint}"
                ),
            )

        # Update summary.json
        summary = self.storage._load_json(summary_file, default={})
        round_fields = {
            # (L2.4, §9) tz-aware UTC anchor; market-local/session live in `clock`.
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "date": val_date,
            # (L2.4) Literal alias of `date` == the archive key: `_assert_archive_keyed_by`
            # guarantees this equals the run-dir component, so "dir names one session,
            # summary says another" cannot happen.
            "as_of": val_date,
            "strategy_key": strat_key,
            "strategy_name": strat_name,
            "strategy_file": strat_path,
            "universe_key": univ_key,
            "universe_name": univ_name,
            "universe_file": univ_path,
            # `portfolio_value` stays the OPERATOR'S input (audit: what was asked for).
            "portfolio_value": portfolio_value,
            # (D8, 2026-11-11) GATE fields and STAGE-2 fields are published SIDE BY SIDE and
            # NEVER merged/averaged. The bare `nav_effective` / `cash` / `nav_source` ... are
            # the STAGE-1 GATE snapshot -- the only NAV the breaker was ever shown -- because
            # that is the number a post-hoc audit must be able to reconstruct. Stage 2's own
            # deploy-time mark (the one `--portfolio-value` was built from) lives in the
            # `*_stage2` suffix and in `nav_breakdown.stage2.json`.
            #
            # The two can legitimately differ by cents (archive cash vs operator form cash):
            # 2026-11-09/204716 was gate 197,899.90 vs deploy 197,899.60. Before D8 the
            # summary kept only the deploy number, so the gate input was lost.
            # Scalars only -- the per-symbol detail lives in each `nav_breakdown*` file.
            **self._nav_summary_fields(gate_nav),
            **self._nav_summary_fields(nav_info, suffix="_stage2"),
            #: (D8) `nav_breakdown.json` = what Stage 1 read. `nav_breakdown.stage2.json` =
            #: what Stage 2 marked. A reader that only knows the first name keeps getting the
            #: gate snapshot (that is the desired, backwards-compatible semantics).
            "nav_breakdown_file": NAV_BREAKDOWN_FILENAME,
            "nav_breakdown_stage2_file": NAV_BREAKDOWN_STAGE2_FILENAME,
            #: Which producer the bare `nav_*` gate fields came from:
            #: ``"stage1_gate_snapshot"`` (normal) or
            #: ``"stage2_nav_no_stage1_snapshot"`` (Stage-2-only round in a fresh dir, where
            #: no gate snapshot existed -- the fields then repeat Stage 2's own mark and must
            #: NOT be read as a gate decision).
            "nav_gate_snapshot_source": gate_nav_source,
            "data_provider": provider,
            "as_of_source": as_of_source,
            # (L2.62) Which Stage-1 gate report this ticket obeyed -- derived from the
            # report file actually passed to the child, so a restart-inherited gate is
            # auditable (`health_report_source` / `inherited_from` / `inherited_fields`)
            # and a deploy that ran WITHOUT a gate says so (`health_gate_applied=False`)
            # instead of looking identical to a gated one.
            **health_gate_fields,
            "deploy_status": "SUCCESS" if success else "FAILED",
            "deploy_returncode": proc.returncode,
            "deploy_stdout": stdout,
            "deploy_stderr": stderr,
            "trades_count": len([r for r in ticket_records if r.get("action") in ("BUY", "SELL")]),
            # (2026-10-30) Which store produced the seed book this ticket was sized from:
            # `operator_input` (the form's explicit book), `operator_confirmed_empty_book`
            # (the form was EMPTY and the operator explicitly confirmed an all-cash account
            # -- fix 1: an audit can see the full-liquidation round was intentional),
            # `operator_snapshot` (this session's archived pre-trade snapshot),
            # `previous_post_holdings` (the last round's planned post-ticket book) or, only
            # under the explicit `LIVETRADING_STRICT_SEED_BOOK=0` opt-out,
            # `legacy_get_holdings_fallback`.  An auditor can therefore tell a
            # strict-sourced deploy from a degraded one without reading the server log.
            "holdings_seed_source": holdings_seed_source,
            # Advisory (never blocking by default): the INPUT book vs the previous round's
            # PLANNED post-ticket book, so a stale-table deploy stays reconstructable.
            "holdings_input_check": holdings_input_check,
            # (NV10) Did THIS round end with an attested post-trade book? Additive key: its
            # ABSENCE is how a pre-D5 legacy round is told apart from a current round that
            # lost its book -- the two are otherwise byte-identical on disk (book present, no
            # sidecar). `post_holdings_reason` is one of storage.POST_HOLDINGS_REASON_*:
            #   post_holdings_meta_complete / post_holdings_meta_already_complete / ...
            #   post_holdings_write_failed      -> the round is FAILED (fail-closed)
            #   ticket_without_target_shares    -> UNDERIVABLE, not lost (flag says so)
            #   no_ticket                       -> nothing to attest
            # `post_holdings_meta_source` names the producer of the sidecar that ended up on
            # disk (`ticket` / `replay` / `backfill_from_ticket`), so a backfilled legacy
            # round can never masquerade as a fresh live attestation.
            "post_holdings_written": bool(post_holdings_write.get("written")),
            "post_holdings_reason": post_holdings_write.get("reason"),
            "post_holdings_meta_source": post_holdings_write.get("source"),
            # (AT10) Observation-only provenance capture state (`CAPTURED` / `NOT_CAPTURED` /
            # `CAPTURE_FAILED`), derived from `effective_params.json` + `.tmp` + summary.
            "effective_params_status": self.storage.inspect_effective_params(run_dir)["status"],
        }
        # (Phase A) Additive, and ONLY when something actually differs: an agreeing (or
        # absent) basis adds no key, so every pre-Phase-A summary keeps its exact shape.
        if entry_cost_basis_mismatch:
            round_fields["entry_cost_basis_mismatch"] = entry_cost_basis_mismatch
        # (D6', 2026-11-30) READ-ONLY cost-basis health checks (outlier / stale / basis
        # switch). ADDITIVE and best-effort: each block appears only when it has something
        # to say, every internal failure is a WARNING (see `_cost_basis_health_checks`), and
        # nothing here feeds an order, a weight, a share count or an exit -- nor does it
        # reset `entry_streak` / `peak_price` / `held_bars`.
        round_fields.update(
            self._cost_basis_health_checks(
                operator_entry_cost_basis,
                latest_closes=self._latest_closes_from_nav(nav_info, gate_nav),
                input_at=operator_entry_prices_input_at,
                last_trade_dates=self._last_trade_dates_from_ticket(
                    ticket_payload, ticket_records, session_date=val_date
                ),
                prior_ticket_entry_prices=prior_round_reference,
                source=operator_entry_cost_basis_source,
            )
        )
        # (state-inheritance, 2026-12-01) DISCLOSED APPROXIMATION.  A position opened in THIS
        # round has no operator cost (a number that belonged to a closed lot is never reused),
        # so the round says WHICH held symbols were valued off the engine's own reference
        # price instead of presenting that number as a filled-in cost.  ADDITIVE: the two keys
        # appear only when at least one held symbol lacked a basis, and the reference map stays
        # SEPARATE from `entry_prices` (never merged into it).
        if entry_price_reference:
            round_fields[ENTRY_PRICE_APPROX_FIELD] = True
            round_fields[ENTRY_PRICE_REFERENCE_FIELD] = entry_price_reference
        summary.update(round_fields)
        owned_keys = set(round_fields)
        if failure:
            failure_fields = {k: failure[k] for k in ("error_kind", "error_headline", "error_hint", "error_detail")}
            summary.update(failure_fields)
            owned_keys |= set(failure_fields)
        clock_block = self._merge_observability(
            summary,
            valuation_date=val_date,
            universe_file=universe_file,
            custom_symbols=custom_symbols,
            as_of_source=as_of_source,
            stage="stage2",
        )
        self._apply_intraday_observability(summary, intraday_obs)
        owned_keys |= {"clock", "freshness_summary", "observability", "intraday_5m"}
        # (L2.62) De-merge: a same-day instance's summary holds THIS round's fields only.
        # `inherited_owned` are the fields this round's OWN Stage 1 wrote into this same
        # directory -- re-owned here so the summary keeps both halves of one round, while
        # anything from an EARLIER round is still dropped.
        summary, dropped_fields = de_merge_run_summary(
            pre_summary, summary, owned_keys | set(inherited_owned)
        )
        if dropped_fields:
            logging.warning(
                "[summary-de-merge] %s: dropped cross-round fields %s (L2.62 继承白名单为空)",
                run_dir,
                dropped_fields,
            )
        self.storage._save_json(summary_file, summary)

        return {
            "status": "success" if success else "error",
            "message": "Stage 2 Live Deployment executed successfully" if success else failure["error_message"],
            "date": val_date,
            "as_of_source": as_of_source,
            "clock": clock_block,
            "freshness_summary": summary.get("freshness_summary"),
            "intraday_5m": intraday_obs,
            "strategy_key": strat_key,
            "strategy_name": strat_name,
            "universe_key": univ_key,
            "universe_name": univ_name,
            "stdout": stdout,
            "stderr": stderr,
            "health_report": health_data,
            "trading_ticket": ticket_records,
            "account_state": state_data,
            "holdings": effective_holdings,
            # (NAV) What the book was marked at, and where that number came from. The UI
            # highlights `nav_source == "override"` and shows the cash provenance so a
            # BIL-derived cash balance is never mistaken for an operator-entered one.
            # NOTE (D8): these are the DEPLOY values (what `--portfolio-value` was built
            # from), i.e. `summary.json`'s `*_stage2` fields. The gate snapshot -- the number
            # the breaker decided on -- is returned separately under `nav_gate_snapshot` and
            # is what `summary.json`'s bare `nav_*` keys now carry.
            "nav_computed": nav_info["nav_computed"],
            "nav_effective": nav_info["nav_effective"],
            "nav_source": nav_info["nav_source"],
            "cash": nav_info["cash"],
            "cash_source": nav_info["cash_source"],
            #: (P1-3, 2026-11-12) The cash leg's timebase provenance for THIS deploy:
            #: which input stamped `cash_as_of` (operator_form / operator_override /
            #: archive_residual / missing), when it was adopted, and -- only when it applies
            #: -- the "identical to the previous round's residual" warning. MUST be declared
            #: on `RunResponse` too, or `response_model` filters them out over HTTP and the
            #: UI's "上次录入" line can never render.
            "cash_as_of": nav_info["cash_as_of"],
            "cash_as_of_source": nav_info["cash_as_of_source"],
            "cash_as_of_input_at": nav_info["cash_as_of_input_at"],
            "cash_as_of_warning": nav_info.get("cash_as_of_warning"),
            "nav_warnings": nav_info["nav_warnings"],
            "anchor_source": nav_info["anchor_source"],
            "nav_gate_snapshot": {
                "file": NAV_BREAKDOWN_FILENAME,
                "source": gate_nav_source,
                **self._nav_summary_fields(gate_nav),
            },
            # Planned post-ticket book (from `target_shares`) -- what the holdings table should
            # show after this deploy. `holdings` above is the PRE-trade input book.
            "holdings_plan": post_holdings,
            # Advisory reconciliation of the INPUT book vs the previous round's PLANNED
            # post-ticket book. See `diff_holdings_input_vs_prev_post`.
            "holdings_input_check": holdings_input_check,
            **failure,
        }

    def run_multi_strategy_netted_deploy(
        self,
        matrix_id: str = "tri_core_blend",
        strategies: Optional[List[Dict[str, Any]]] = None,
        universe_file: Optional[str] = None,
        custom_symbols: Optional[List[str]] = None,
        as_of_date: Optional[str] = None,
        start_date: Optional[str] = None,
        portfolio_value: float = 100000.0,
        current_holdings: Optional[Dict[str, Any]] = None,
        data_provider: Optional[str] = None,
        min_holding_bars: int = 2,
        inertia_threshold: float = 0.05,
        #: (`NV16`, split by path) TICKETING default False: the netted matrix round writes
        #: `netted_trading_ticket.json`, so the post-close->next-open window may only be relaxed
        #: by an explicit caller value; the D3 gate is unconditional regardless.
        allow_intraday: bool = False,
        confirm_empty_book: bool = False,
        #: (P4) Retrieval metadata ONLY: recorded in the matrix summary so `list_runs` can
        #: report this round under the selection it ran under instead of the literal
        #: `multi_matrix`.  Deliberately NOT fed to `_resolve_universe` -- that keeps
        #: resolving from `universe_file` / `custom_symbols`, so passing these can never
        #: change which universe (or symbol set) the child loads.  Appended at the end of
        #: the signature so every existing positional caller keeps its meaning.
        universe_key: Optional[str] = None,
        universe_name: Optional[str] = None,
        #: (ITEM 1, 2026-10-30) Same contract as `run_live_deploy`'s `edited`, appended at
        #: the end of the signature so every existing positional caller keeps its meaning.
        #: A matrix book identical to THIS date's already-completed netted plan is refused
        #: with `UnconfirmedPlanAsInputError` unless this is `True`.
        edited: bool = False,
        #: (P1-1 parity, 2026-11-13) `HH:MM` after which the as-of session's 5m bars are
        #: assumed published, forwarded as `--intraday-publish-after`. ``None`` = do NOT pass
        #: the token: `scripts/run_live_multi_strategy.py` has no default of its own for this
        #: axis (unset means "no publication assessment"), so an unset request keeps the child
        #: argv byte-identical to the pre-P1-1 shape. Appended at the END of the signature so
        #: every existing positional caller keeps its meaning.
        intraday_publish_after: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute Multi-Strategy Order Netting & Live Deployment.

        ``confirm_empty_book`` (fix 1) mirrors `run_live_deploy`: an empty/all-zero explicit
        book is refused unless the caller confirms an intentional all-cash account, because
        the netting path sizes the same full liquidation from it (see
        `resolve_explicit_book_source`).

        ``edited`` (ITEM 1) mirrors `run_live_deploy` too: a NON-empty book identical to this
        date's netted plan is refused with `UnconfirmedPlanAsInputError` unless the caller
        states the book was reviewed against broker fills.  Independent of
        `confirm_empty_book` -- neither implies the other.

        ``intraday_publish_after`` (P1-1 parity) mirrors both single-strategy stages on the
        THIRD request shape: the same `normalize_intraday_publish_after` validator, the same
        "``None`` = no token at all" argv contract, and the effective value mirrored into the
        matrix `summary.json` so an auditor can tell "not supplied" (``null``) apart from a
        value the round actually judged the 5m layer at.
        """
        # (P1-1 parity) Validate BEFORE any side effect (run dir allocation /
        # `resolved_universe.txt` / `holdings.json`), exactly like `run_health_check` and
        # `run_live_deploy`: a malformed `HH:MM` is an INPUT error and must not be able to
        # leave a half-built archive entry (or a partially written matrix plan chain) behind.
        publish_after = normalize_intraday_publish_after(intraday_publish_after)
        provider = data_provider or self.storage.default_data_provider or "synthetic"
        # (C6) Same rule as Stage 1/2: the run directory is named after the market
        # clock's published session unless the operator pinned one.
        val_date = as_of_date or self._market_clock_val_date(universe_file, custom_symbols)
        explicit_as_of = as_of_date or None
        as_of_source = "explicit" if explicit_as_of else "market_clock"
        run_dir = self.storage.get_multi_netting_run_dir(matrix_id, val_date)
        # (L2.4/L2.5) Same archive-key invariant as Stage 1/2; the matrix run dir is
        # `<archive>/<as_of>/multi_netted_<matrix>`.
        self._assert_archive_keyed_by(run_dir, val_date)
        # (B1) THIS round's start, in tz-aware UTC, captured before anything is written into
        # the run directory. `<archive>/<date>/multi_netted_<matrix>` is FIXED per matrix+date
        # and never cleaned, so a same-day rerun finds the previous round's
        # `observability.intraday_5m` sitting in `summary.json`; `as_of_date` is identical on
        # both, so only a monotonic timestamp can tell them apart. Passed to
        # `reconcile_intraday_5m_observability` below, which rejects any child block whose
        # `generated_at` predates this instant (and any block it cannot prove is fresh).
        round_started_at = datetime.now(timezone.utc)

        # ------------------------ VALIDATION / REFUSALS ONLY ------------------------
        # (fix 2) Same invariant as Stage 2: everything that can REFUSE is decided BEFORE
        # `os.makedirs(run_dir)` / `resolved_universe.txt` / `holdings.json`, so a refused
        # netted deploy leaves the archive (and the matrix plan chain) untouched.
        # --------------------------------------------------------------------------
        # Resolve holdings
        if current_holdings is not None:
            effective_holdings = current_holdings
            # (fix 1) `{}` from an empty holdings table is a REFUSAL unless confirmed --
            # the same hazard as Stage 2, and on this path it becomes `{"BIL": ...}` and a
            # full liquidation / reallocation of the matrix book.
            holdings_seed_source = resolve_explicit_book_source(
                effective_holdings,
                confirm_empty_book,
                date_str=val_date,
                matrix_id=matrix_id,
            )
            # (ITEM 1, 2026-10-30) Same gate as the single path, on the MATRIX plan: the
            # netted ticket's book is what the UI paints, so re-submitting it untouched makes
            # the netting a no-op ("held == target") instead of a reallocation.  Refused
            # unless the caller states `edited=true`; independent of `confirm_empty_book`.
            self._refuse_unconfirmed_plan_input(
                effective_holdings,
                edited=edited,
                planned=self._same_day_planned_book(run_dir),
                date_str=val_date,
                matrix_id=matrix_id,
            )
        else:
            # (2026-10-30) STRICT seed resolution -- see `strict_seed_book_enabled`.
            # FAILURE MODE PREVENTED HERE: this used to be `get_holdings(date_str=val_date)`
            # with NO keys, whose only remaining source was the global
            # `data/current_holdings.json`.  Once that duplicate copy is gone the call
            # returns `{}` -- which lines up with `... or {"BIL": portfolio_value}` below,
            # i.e. a live matrix deploy would silently go from the real book to "all cash"
            # and the child would act on it as a FULL LIQUIDATION / reallocation.  An empty
            # seed must never be produced by accident.
            #
            # This path has no single `(strategy, universe)` key: a matrix run's directory
            # is `<archive>/<date>/multi_netted_<matrix>` and is deliberately outside the
            # per-`(strategy, universe)` carry-forward chain.  So the matrix equivalent of
            # `previous_post_holdings` is `get_previous_multi_netting_post_holdings()`
            # (the same reference `_check_holdings_input(matrix_id=...)` uses), tried
            # FIRST because it is unambiguously this matrix's own planned book and is
            # strictly EARLIER than `val_date`.  The keyless `resolve_seed_holdings()` is
            # the secondary archive-first attempt (it can only add the flat
            # `<archive>/<date>` operator-snapshot tier, i.e. a same-day explicitly saved
            # book -- the pre-refactor precedence).  Both are archive reads; neither can
            # invent an empty book out of "nothing found" -- that is `(None, "none")`.
            seed: Optional[Dict[str, Any]] = None
            seed_source = "none"
            prev_plan, _prev_plan_dir = self.storage.get_previous_multi_netting_post_holdings(
                date_str=val_date, matrix_id=matrix_id
            )
            if prev_plan is not None:  # `{}` is a CONFIRMED all-cash matrix plan
                seed, seed_source = prev_plan, "previous_multi_netting_post_holdings"
            else:
                seed, seed_source = self.storage.resolve_seed_holdings(val_date)
            if seed is None:
                if strict_seed_book_enabled():
                    raise LiveSeedBookMissingError(
                        _seed_book_missing_message(val_date, None, None)
                        + f" matrix_id={matrix_id!r}（多策略矩阵路径没有单一 strategy/universe 键，"
                        "已尝试 get_previous_multi_netting_post_holdings 与归档快照）。"
                    )
                logging.warning(
                    "[seed-book] %s=0 已显式关闭严格种子持仓校验：matrix=%s date=%s 的归档里"
                    "没有种子持仓（上一轮矩阵计划簿与同日快照均缺失），回退到旧的"
                    " get_holdings() 解析。 本次部署的 holdings_seed_source 记为"
                    " legacy_get_holdings_fallback。",
                    STRICT_SEED_BOOK_ENV,
                    matrix_id,
                    val_date,
                )
                seed = self.storage.get_holdings(date_str=val_date)
                seed_source = "legacy_get_holdings_fallback"
                if not seed:
                    logging.warning(
                        "[seed-book] 回退解析返回空簿：本次矩阵部署将按“全部空仓”计价并下发"
                        "（这会对现有仓位产生整仓清仓/再配置指令）。若持仓表其实有仓位，"
                        "请立即终止该轮并显式提交持仓。"
                    )
            effective_holdings = seed
            holdings_seed_source = seed_source

        # Advisory reconciliation of the INPUT book against the previous MATRIX round's
        # PLANNED post-trade book (L2.53 closure). Matrix runs do not call
        # `save_holdings`/`get_previous_post_holdings` (their directory is not part of the
        # per-(strategy, universe) carry-forward chain), so without this call the stale-book
        # check was inert on the netted path -- the very path the 2026-10-27 incident ran.
        # Same contract as Stage 2: warn + report by default, refuse only when
        # `LIVETRADING_STRICT_HOLDINGS_INPUT=1`. Kept INSIDE the validation block (fix 2) so
        # the refusal cannot leave a `holdings.json` / `resolved_universe.txt` behind.
        holdings_input_check = self._check_holdings_input(
            effective_holdings,
            val_date=val_date,
            strategy_key=None,
            universe_key=None,
            matrix_id=matrix_id,
        )

        # ------------------------ SIDE EFFECTS START HERE ------------------------
        os.makedirs(run_dir, exist_ok=True)

        univ_path = self._resolve_universe(universe_file, custom_symbols, run_dir)

        # Resolve strategy pairs
        strat_args = []
        if strategies and isinstance(strategies, list):
            for s in strategies:
                k = s.get("strategy_key") or s.get("key")
                w = s.get("capital_weight", 1.0)
                if k:
                    strat_args.append(f"{k}:{w}")
        else:
            # Fall back to configured matrix
            cfgs = self.storage.get_multi_strategy_configs()
            target_cfg = next((c for c in cfgs if c.get("matrix_id") == matrix_id), cfgs[0] if cfgs else None)
            if target_cfg and "strategies" in target_cfg:
                for s in target_cfg["strategies"]:
                    strat_args.append(f"{s['strategy_key']}:{s.get('capital_weight', 1.0)}")
            else:
                strat_args = [
                    "chan_crisis_shield_blend:0.40",
                    "chan_risk_managed_blend:0.35",
                    "chan_four_state_shield_blend:0.25",
                ]

        holdings_file = os.path.join(run_dir, "holdings.json")

        # (2026-10-30) `effective_holdings` can no longer be an ACCIDENTAL `{}`: the
        # strict seed resolution above raises on `(None, "none")` and a caller-supplied
        # empty book now needs `confirm_empty_book=True` (fix 1), so an empty dict here
        # means "CONFIRMED all-cash" (every row of the previous matrix plan liquidated) and
        # the cash proxy is the correct representation of that.  Kept byte-identical to the
        # pre-refactor expression on purpose -- this is not where the emptying hazard was.
        self.storage._save_json(holdings_file, effective_holdings or {"BIL": portfolio_value})

        cmd = [
            self.storage.python_executable,
            self.storage.multi_netting_script,
            "--strategies", *strat_args,
            "--universe-file", univ_path,
            "--portfolio-value", str(portfolio_value),
            "--current-holdings-file", holdings_file,
            "--output-dir", run_dir,
            "--data-provider", provider,
            "--min-holding-bars", str(min_holding_bars),
            "--inertia-threshold", str(inertia_threshold),
        ]
        # (C6) Let the runner resolve as-of from the market clock; forward a session
        # only when the operator explicitly pinned one.
        cmd.extend(self._as_of_args(explicit_as_of))
        start_d = start_date or getattr(self.storage, "default_start_date", None)
        if start_d:
            cmd.extend(["--start-date", start_d])
        if self.storage.cache_dir:
            cmd.extend(["--cache-dir", self.storage.cache_dir])
        # (`P4b` / `D11`) NO `--enable-intraday-5m` here, and that is now a DESIGN choice, not
        # a limitation.  `c8559e6` (2026-10-20) added the flag to THIS argv only;
        # `scripts/run_live_multi_strategy.py` never defined it (no commit on any branch ever
        # had), so every matrix round since then died in argparse with `error: unrecognized
        # arguments: --enable-intraday-5m` (exit 2, ~0.8 s, `deploy_status: FAILED`,
        # `trades_count: 0`) before the runner read a single bar.  `891df17` stopped emitting
        # it; `D11` then gave the netted runner REAL 5m support
        # (`load_intraday_5m_universe` + `enrich_universe_with_intraday_features`, one
        # round-level union load) driven by CONFIGURATION, per the frozen ruling in
        # `docs/development_plan.md` §4.50.0: the switch follows the strategy's own
        # `enable_intraday_5m` param, resolved through that template's own `resolve_param`,
        # and there is deliberately NO default-off manual CLI switch.  Re-adding the flag here
        # would therefore (a) be a second, manually-operated criterion the strategy's config
        # could contradict and (b) push a load decision through an argv that the real runner
        # would have to accept.  The honest three-state outcome (no request / enabled /
        # requested-but-unavailable) is reported by the CHILD itself in
        # `observability.intraday_5m` and reconciled below.
        if allow_intraday:
            cmd.append("--allow-intraday")
        else:
            cmd.append("--no-allow-intraday")
        # (P1-1 parity, 2026-11-13) ONLY when the operator supplied one: no token is added for
        # `None`, so the pre-P1-1 argv is reproduced byte for byte (the regression test
        # asserts the FULL token list) and the runner keeps its own "unset = no publication
        # assessment" default. Appended last so every pre-existing token keeps its position.
        if publish_after:
            cmd.extend([INTRADAY_PUBLISH_AFTER_FLAG, publish_after])

        print(f"[ExecutionService] Running Multi-Strategy Netting Deploy: {' '.join(cmd)}")
        proc = subprocess.run(
            cmd,
            cwd=self.storage.repo_root,
            env=self._get_subprocess_env(),
            capture_output=True,
            text=True,
        )

        stdout = proc.stdout
        stderr = proc.stderr
        success = proc.returncode == 0

        # Load generated netting artifacts
        ticket_json_file = os.path.join(run_dir, "netted_trading_ticket.json")
        savings_json_file = os.path.join(run_dir, "friction_savings_report.json")
        ledgers_json_file = os.path.join(run_dir, "sub_ledgers.json")

        ticket_records = self.storage._load_json(ticket_json_file, default=[])
        savings_data = self.storage._load_json(savings_json_file, default={})
        ledgers_data = self.storage._load_json(ledgers_json_file, default={})

        if ticket_records and isinstance(ticket_records, list):
            for r in ticket_records:
                if isinstance(r, dict) and is_placeholder_stock_name(r.get("name"), r.get("symbol")):
                    r["name"] = get_stock_name(r.get("symbol"), r.get("symbol"))

        # Update summary.json
        # (C6) Same actionable-failure classification as Stage 1/2; `stderr` stayed raw.
        failure = summarize_execution_failure(
            stderr, returncode=proc.returncode, label="Multi-Strategy Netting Deploy"
        ) if not success else {}
        summary_file = os.path.join(run_dir, "summary.json")
        # (D11 / §4.50.3) The child persists its OWN `observability.intraday_5m` block
        # (`scripts/run_live_multi_strategy.py`, source `multi_strategy_netted`). Read it
        # BEFORE reconciling and hand it over as the first priority: `_apply_intraday_observability`
        # HARD-OVERWRITES `observability["intraday_5m"]`, so without this the child's real
        # block was replaced with `source="none"` and "the matrix supports 5m" could never be
        # observed -- exactly the false-green §4.50.3 exists to prevent.
        # MERGE, never overwrite: `run_live_multi_strategy.py` already persisted the §9
        # `clock` / `freshness_summary` block here; replacing the file with this layer's keys
        # used to delete exactly the audit trail we are adding.
        summary = self.storage._load_json(summary_file, default={})
        intraday_obs = reconcile_intraday_5m_observability(
            None,
            stdout=stdout,
            as_of_date=val_date,
            child_report=extract_child_intraday_5m_block(summary),
            # (B1) Reject a block left behind by an earlier same-day round in this reused
            # matrix directory; fail closed when the block's `generated_at` is absent/unusable.
            round_started_at=round_started_at,
        )
        summary.update({
            # (L2.4, §9) tz-aware UTC anchor; market-local/session live in `clock`.
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "date": val_date,
            # (L2.4) Literal alias of `date` == the archive key: `_assert_archive_keyed_by`
            # guarantees this equals the run-dir component, so "dir names one session,
            # summary says another" cannot happen.
            "as_of": val_date,
            "matrix_id": matrix_id,
            "universe_file": univ_path,
            # (P4) The selection this matrix round ran under, as the REQUEST stated it --
            # taken verbatim, never derived or looked up here.  A matrix run's directory
            # (`<archive>/<date>/multi_netted_<matrix>`) has no strategy/universe path of
            # its own, so without these fields `list_runs` can only label the round
            # `multi_matrix` and NO selection can ever match it.  `None` (not a
            # placeholder) when the caller is an old client that sends neither; `list_runs`
            # keeps its `multi_matrix` fallback for those rounds.
            "universe_key": universe_key,
            "universe_name": universe_name,
            "portfolio_value": portfolio_value,
            "data_provider": provider,
            "as_of_source": as_of_source,
            "deploy_status": "SUCCESS" if success else "FAILED",
            "deploy_returncode": proc.returncode,
            "deploy_stdout": stdout,
            "deploy_stderr": stderr,
            "friction_savings": savings_data,
            "strategies": strat_args,
            "trades_count": len([r for r in ticket_records if r.get("action") in ("BUY", "SELL")]),
            # (2026-10-30) Which archive store produced the seed book this netted ticket was
            # sized from (`operator_input` / `operator_confirmed_empty_book` (fix 1: an
            # explicitly confirmed all-cash matrix book) / `previous_multi_netting_post_holdings`
            # / `operator_snapshot` / `legacy_get_holdings_fallback`). Matrix runs are outside
            # the per-(strategy, universe) chain, so without this field "which book did the
            # netting start from?" is unanswerable from the archive alone.
            "holdings_seed_source": holdings_seed_source,
            # Advisory (never blocking by default): the INPUT book vs the previous MATRIX
            # round's planned post-ticket book, so a stale-table netted deploy stays
            # reconstructable from the archive.
            "holdings_input_check": holdings_input_check,
            # (P1-1 parity, 2026-11-13) The EFFECTIVE 5m publication cutoff this round ran
            # with: `None` = the operator supplied none, so the token was not passed and the
            # runner computed no publication assessment at all. Recorded here (the same
            # provenance block that already carries `as_of_source` / `holdings_seed_source`)
            # rather than only in the child's argv, so "which rule judged this session's 5m
            # layer?" is answerable from the archive alone -- and so `null` can never be
            # mistaken for "judged at some default".
            "intraday_publish_after": publish_after,
        })
        if failure:
            summary.update({k: failure[k] for k in ("error_kind", "error_headline", "error_hint", "error_detail")})
        clock_block = self._merge_observability(
            summary,
            valuation_date=val_date,
            universe_file=universe_file,
            custom_symbols=custom_symbols,
            as_of_source=as_of_source,
            stage="multi_netted",
        )
        self._apply_intraday_observability(summary, intraday_obs)
        self.storage._save_json(summary_file, summary)

        return {
            "status": "success" if success else "error",
            "message": "Multi-Strategy Netting Deploy executed successfully" if success else failure["error_message"],
            "date": val_date,
            "as_of_source": as_of_source,
            "clock": clock_block,
            "freshness_summary": summary.get("freshness_summary"),
            "intraday_5m": intraday_obs,
            "matrix_id": matrix_id,
            "stdout": stdout,
            "stderr": stderr,
            "trading_ticket": ticket_records,
            "friction_savings": savings_data,
            "sub_ledgers": ledgers_data,
            "summary": summary,
            "holdings": effective_holdings,
            # No `post_holdings.json` is written for matrix runs (their directory is not part
            # of the per-(strategy, universe) carry-forward chain), so the planned book is
            # derived on the fly purely for the UI's holdings-table refresh.
            "holdings_plan": post_holdings_from_ticket(ticket_records),
            # Advisory reconciliation of the INPUT book vs the previous MATRIX round's
            # PLANNED post-ticket book (`get_previous_multi_netting_post_holdings`).
            "holdings_input_check": holdings_input_check,
            **failure,
        }

