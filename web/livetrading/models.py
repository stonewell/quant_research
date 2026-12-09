"""Pydantic data models for the Live Trading Deployment Web Application."""

import math
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, field_validator

#: (`NV16`, 2026-11-17) `allow_intraday` is SPLIT BY PATH, not uniform across the three models:
#:
#: * TICKETING paths (`RunDeployRequest`, `MultiStrategyDeployRequest`) default **False** --
#:   live ticketing is **post-close -> next-open only**, so no intraday instant is ever a
#:   legitimate moment to emit a ticket, and the web form must not silently launder an
#:   11:00 / 14:00 submission into an order ticket;
#: * INSPECTION path (`RunHealthRequest`, Stage 1) defaults **True** again -- a health check
#:   emits no orders, so refusing it intraday buys no safety and only costs diagnostics.
#:
#: The field itself is KEPT on all three, because an explicit value is still the documented
#: escape hatch for a deliberate inspection or a replay/backfill of a past session.
#:
#: Why the default mattered: without the explicit flag the child runner REFUSES an out-of-window
#: run (`common.cli_utils.assert_run_window` -> `RunWindowError`), but `--allow-intraday`
#: downgrades that refusal to a warning. The single-strategy path was still fail-closed because
#: of `scripts/run_live_strategy.py::enforce_execution_executability` (`MissedExecutionOpenError`);
#: the NETTED path had no such gate until `NV16`, so the flag alone was enough to produce a
#: `netted_trading_ticket.json` after its own declared open. Both runners now carry the D3 gate,
#: so `allow_intraday` can only ever relax the WINDOW, never a missed fill instant.


class SettingsModel(BaseModel):
    """Dynamic path and execution configuration settings."""
    repo_root: str = Field(..., description="Root directory of the quantitative workspace")
    strategy_dir: str = Field(..., description="Directory containing strategy JSON dumps")
    universe_dir: str = Field(..., description="Directory containing pre-defined universe files")
    data_dir: str = Field(..., description="Base directory for persistence (holdings, custom universes)")
    archive_dir: str = Field(..., description="Directory for historical daily snapshot archives")
    cache_dir: Optional[str] = Field(None, description="DuckDB / parquet market data cache folder")
    stage1_script: Optional[str] = Field(None, description="Path to Stage 1 Health Check runner script")
    stage2_script: Optional[str] = Field(None, description="Path to Stage 2 Live Deployment runner script")
    python_executable: Optional[str] = Field(None, description="Python executable for script execution")
    default_data_provider: str = Field("marketdb", description="Default data provider")
    default_portfolio_value: float = Field(100000.0, description="Default portfolio NAV value")
    default_start_date: Optional[str] = Field("2024-01-01", description="Default start date for execution lookback")


class CustomUniverseModel(BaseModel):
    """User-customized universe definition."""
    name: str = Field(..., description="Unique name for the custom universe")
    description: Optional[str] = Field("", description="Optional description or note")
    symbols: List[str] = Field(..., description="List of asset ticker symbols")


class HoldingItemModel(BaseModel):
    """Individual holding item."""
    symbol: str
    name: Optional[str] = ""
    shares: Optional[float] = None
    weight: Optional[float] = None
    price: Optional[float] = None
    market_value: Optional[float] = None
    notes: Optional[str] = ""


class HoldingsUpdateModel(BaseModel):
    """Holdings update payload."""
    holdings: Dict[str, Any] = Field(
        ..., description="Holdings mapping (symbol -> shares or weight, e.g. {'600519.SH': 100})"
    )
    date: Optional[str] = Field(None, description="Optional date (YYYY-MM-DD) for historical archival")
    portfolio_value: Optional[float] = Field(None, description="Total portfolio value for weight/share math")
    #: Explicit cash balance for the dividend-aware NAV engine (`valuation.compute_nav`).
    #: ``None`` (blank field) means "use the parked-cash holding's market value
    #: (BIL / 511880)"; an empty book with neither is a `MissingCashError`, never a zero.
    cash: Optional[float] = Field(None, description="Explicit cash balance; blank = use the BIL/511880 market value")
    strategy_key: Optional[str] = Field(None, description="Strategy identifier key")
    universe_key: Optional[str] = Field(None, description="Universe identifier key")
    #: (Phase A, 2026-11-30) Operator-maintained WEIGHTED cost basis (元/股), symbol -> price.
    #:
    #: SEMANTICS: this is the加权成交价 (weighted average fill cost) the OPERATOR keeps by
    #: hand -- after every add/reduce they must update it themselves; the script does NOT
    #: roll it forward automatically.  It is advisory provenance only in Phase A: it is
    #: recorded in the `operator_holdings.json` sidecar (and later as
    #: `account_state.entry_cost_basis`) but NEVER feeds exit / stop-loss / P&L decisions.
    #: `holdings.json` itself stays a byte-identical `{symbol: shares}` map, so this field
    #: must never be merged into it.
    entry_prices: Optional[Dict[str, float]] = Field(
        None,
        description=(
            "加权成交价（元/股）。由操作员维护：每次加仓/减仓后需手工更新为该标的的"
            "加权成本，脚本不做自动滚动加权。"
        ),
    )

    @field_validator("entry_prices", mode="before")
    @classmethod
    def _validate_entry_prices(cls, value: Any) -> Optional[Dict[str, float]]:
        """Only positive, finite floats are accepted; anything else is a 422.

        `mode="before"` is deliberate: the default (after) validator would let pydantic
        coerce a JSON string like `"12.5"` into a float, which the contract explicitly
        forbids -- a string is a malformed operator input, not a price.
        """
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("entry_prices 必须是以 symbol -> 加权成交价为键值的对象")
        cleaned: Dict[str, float] = {}
        for symbol, price in value.items():
            if isinstance(price, bool) or not isinstance(price, (int, float)):
                raise ValueError(f"entry_prices[{symbol!r}] 必须是数值（元/股）")
            numeric = float(price)
            if not math.isfinite(numeric) or numeric <= 0:
                raise ValueError(
                    f"entry_prices[{symbol!r}] 必须是正的有限数值（元/股）"
                )
            cleaned[str(symbol)] = numeric
        return cleaned


class AccountStateModel(BaseModel):
    """Persistent live account state model."""
    as_of_date: Optional[str] = None
    strategy_key: Optional[str] = None
    universe_key: Optional[str] = None
    current_nav: Optional[float] = None
    peak_nav: Optional[float] = None
    circuit_breaker_tier: Optional[str] = "NORMAL"
    circuit_breaker_label: Optional[str] = "🟢 NORMAL"
    linear_equity_scale: Optional[float] = 1.0
    tier1_consecutive_bars: Optional[int] = 0
    tier3_consecutive_bars: Optional[int] = 0
    freeze_remaining_bars: Optional[int] = 0
    nav_history_10d: Optional[List[float]] = []
    holdings: Optional[Dict[str, Any]] = None
    holding_bars: Optional[Dict[str, int]] = None
    entry_prices: Optional[Dict[str, float]] = None
    last_exit_date: Optional[Dict[str, str]] = None
    exit_bars_ago: Optional[Dict[str, int]] = None
    entry_signal_streak: Optional[Dict[str, int]] = None
    zero_target_streak: Optional[Dict[str, int]] = None


class RunHealthRequest(BaseModel):
    """Request payload for running Stage 1 Health Check."""
    strategy_file: str
    universe_file: Optional[str] = None
    custom_symbols: Optional[List[str]] = None
    strategy_key: Optional[str] = None
    universe_key: Optional[str] = None
    strategy_name: Optional[str] = None
    universe_name: Optional[str] = None
    as_of_date: Optional[str] = None
    start_date: Optional[str] = None
    portfolio_value: float = 100000.0
    peak_nav: Optional[float] = None
    data_provider: Optional[str] = None
    #: (`NV16`) INSPECTION path: default True -- a health check emits no orders, so relaxing
    #: the run window here cannot launder a ticket (see the module-level note above).
    allow_intraday: bool = Field(
        True,
        description=(
            "允许在盘中/午间会话运行（默认 True：巡检不出票，仅影响运行窗口门禁）；"
            "出票路径（Stage 2 部署 / 多策略净额化）默认 False，只允许收盘后→次日开盘"
        ),
    )
    refresh_data: bool = Field(True, description="Refresh market data before Stage 1 starts")
    #: (LV1-TIMEBASE) The operator's CURRENT cash balance, used ONLY to mark the pre-staged
    #: valuation snapshot at one instant. Without it the staging path has no same-session
    #: cash and must NOT combine today's equity with a previous session's residual, so it
    #: publishes `nav_effective=None` and the gate degrades to UNKNOWN. Must be forwarded
    #: explicitly by the route -- an unlisted model field is silently dropped.
    cash: Optional[float] = Field(
        None,
        description="现金余额（用于预置快照的同口径计价）；留空则拒绝跨时点拼装净值",
    )
    #: (P1-1, 2026-11-12) Wall-clock time after which THIS session's 5m bars are assumed
    #: published, forwarded to the Stage-1 child as `--intraday-publish-after HH:MM`.
    #: ``None`` (the default) means the flag is NOT passed at all, so the child keeps its
    #: own 20:00 default and argv stays byte-identical to the pre-P1-1 shape. It only
    #: decides whether a missing 5m layer is reported as `pending_publication` (wait) or
    #: `missing` (sync defect); it never moves the run window or the daily-bar rule.
    #: MUST be forwarded explicitly by the route -- an unlisted model field is silently
    #: dropped (exactly how `cash` / `confirm_empty_book` were lost before).
    intraday_publish_after: Optional[str] = Field(
        None,
        description=(
            "5m 当日数据的发布时刻 HH:MM（00:00–23:59，默认留空=沿用子进程的 20:00）；"
            "仅决定缺失的 5m 层记为 pending_publication 还是 missing"
        ),
    )


class RunDeployRequest(BaseModel):
    """Request payload for running Stage 2 Live Deployment."""
    strategy_file: str
    universe_file: Optional[str] = None
    custom_symbols: Optional[List[str]] = None
    strategy_key: Optional[str] = None
    universe_key: Optional[str] = None
    strategy_name: Optional[str] = None
    universe_name: Optional[str] = None
    as_of_date: Optional[str] = None
    start_date: Optional[str] = None
    portfolio_value: float = 100000.0
    #: Explicit cash balance for `valuation.compute_nav`. ``None`` -> the engine falls back
    #: to the parked-cash holding (BIL / 511880) and reports ``cash_source="bil_fallback"``.
    cash: Optional[float] = Field(None, description="现金余额；留空则用 BIL/511880 市值（cash_source=bil_fallback）")
    #: Human override: keep ``portfolio_value`` as the NAV instead of the computed mark.
    #: Logged at WARNING with the computed value and the drift; the UI highlights it.
    nav_override: bool = Field(False, description="人工覆盖净值：以 portfolio_value 作为 NAV（会记录 WARNING 与偏差）")
    current_holdings: Optional[Dict[str, Any]] = None
    #: (fix 1) The ONLY way to deploy an EMPTY book.  `{}` cannot be told apart from "the
    #: holdings table was never filled in", and an empty book makes the engine size a full
    #: liquidation (a SELL for every held symbol) -- so the service REFUSES it
    #: (`execution_service.EmptyBookConfirmationRequiredError`) unless this is `True`.
    #: The UI sets it only after the operator accepts the "treat the account as fully in
    #: cash" dialog; API/batch clients that genuinely want an all-cash book pass it too.
    confirm_empty_book: bool = Field(
        False,
        description=(
            "确认为“全部空仓”持仓簿：仅当持仓表为空且确实要按全现金部署时置 true"
            "（否则空簿会被拒绝，因为空簿会生成整仓卖出工单）"
        ),
    )
    #: (ITEM 1, 2026-10-30) the operator asserts the submitted holdings were reviewed against
    #: broker fills; never inferred.
    #:
    #: An UNEDITED book that is byte-identical to this same date's plan is never assumed to
    #: be actual holdings: `ExecutionService` refuses it with
    #: `UnconfirmedPlanAsInputError` unless this is `True`.  Rationale: the UI paints the
    #: round's planned post book into the table, so re-submitting the table unchanged asks
    #: the engine to size "held == target" -- which is zero orders, silently.  This gate is
    #: INDEPENDENT of `confirm_empty_book` (that one governs an EMPTY book, this one a
    #: plan-shaped non-empty book); neither implies the other.
    edited: bool = Field(
        False,
        description=(
            "已对照券商实际成交核实/编辑过提交的持仓簿（edited=true）；"
            "未标记且持仓与同日票面计划完全一致时会被拒绝"
        ),
    )
    data_provider: Optional[str] = None

    lot_size: Optional[int] = None
    guard_latency_bars: int = Field(2, description="UPLSM entry confirmation latency guard bars (default 2)")
    #: (`NV16`) TICKETING path: default False -- the deploy emits an order ticket, so the
    #: post-close -> next-open window may only be relaxed by an explicit request; pass `true`
    #: only for a deliberate inspection or a replay/backfill round.
    allow_intraday: bool = Field(
        False,
        description=(
            "允许在盘中/午间会话运行（默认 False：实盘出票只允许收盘后→次日开盘）；"
            "仅在刻意盘中巡检或历史回放/补录时显式置 true"
        ),
    )
    #: (P1-1, 2026-11-12) Same contract as `RunHealthRequest.intraday_publish_after`:
    #: ``None`` = the flag is not passed (child keeps 20:00); a value is forwarded verbatim
    #: as `--intraday-publish-after HH:MM` after validation. Stage 1 and Stage 2 must agree
    #: on this axis, otherwise the gate evaluates a different 5m availability rule than the
    #: deploy does.
    intraday_publish_after: Optional[str] = Field(
        None,
        description=(
            "5m 当日数据的发布时刻 HH:MM（00:00–23:59，默认留空=沿用子进程的 20:00）；"
            "与 Stage-1 门禁保持同一口径"
        ),
    )
    #: (Phase B 2026-11-30; flipped to True 2026-12-08, `BASE_VERSION 3.0.0`.)
    #:
    #: `run_live_strategy.py` grew `--use-operator-cost-basis` as a Phase-B PARITY repair
    #: (the backtest anchors stops on the fill price; live used the decision-day
    #: reference), shipped default-OFF. The blend engine then made the operator cost a
    #: MANDATORY model input: `generate_weights` raises for a held symbol with no positive
    #: `params["entry_cost_basis"]`, so there is no reference-price arm left to fall back
    #: to. The web/model default therefore flips to `True` (the round either uses the
    #: operator's weighted cost or refuses to issue a ticket).
    #:
    #: `True` -> the flag IS appended (and the child now treats it as the default anyway).
    #: A client that still sends `false` keeps working; the child ignores the token and
    #: the only way to stop using the cost basis is the global kill-switch
    #: `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1`, which makes the child REFUSE TO ISSUE
    #: A TICKET rather than re-anchor on the reference price.
    use_operator_cost_basis: bool = Field(
        True,
        description=(
            "成本锚使用操作员维护的加权成交价（默认开启，已为强制模型输入；"
            "持仓标的缺少成本时本轮拒绝出票）"
        ),
    )


# Harmonized alias for Stage 2 live strategy request
RunStrategyRequest = RunDeployRequest


class QuotesRequestModel(BaseModel):
    """Request payload for market quotes lookup."""
    symbols: List[str] = Field(..., description="List of ticker symbols")
    as_of_date: Optional[str] = Field(None, description="Valuation date (YYYY-MM-DD)")
    data_provider: Optional[str] = Field(None, description="Data provider name (e.g. marketdb, fuyao, yfinance, synthetic)")
    strategy_key: Optional[str] = Field(None, description="Strategy key filter for ticket price reference")
    universe_key: Optional[str] = Field(None, description="Universe key filter for ticket price reference")


class RunResponse(BaseModel):
    """Response payload for health check or live deployment run."""
    status: str
    message: str
    date: str
    strategy_key: Optional[str] = None
    strategy_name: Optional[str] = None
    universe_key: Optional[str] = None
    universe_name: Optional[str] = None
    stdout: str
    stderr: str
    health_report: Optional[Dict[str, Any]] = None
    trading_ticket: Optional[List[Dict[str, Any]]] = None
    account_state: Optional[Dict[str, Any]] = None
    holdings: Optional[Dict[str, Any]] = None
    #: (NAV) Dividend-aware mark from `valuation.compute_nav`, and where it came from.
    #: ``nav_source``: ``"computed"`` (engine mark, the normal path), ``"override"``
    #: (operator pinned `portfolio_value`) or ``"fallback_input"`` (engine failed and
    #: `LIVETRADING_ALLOW_NAV_FALLBACK=1` degraded to the form value).
    #: MUST be declared here: FastAPI's `response_model` filters undeclared keys out, so
    #: the UI would silently lose the provenance badge otherwise.
    nav_computed: Optional[float] = None
    nav_effective: Optional[float] = None
    nav_source: Optional[str] = None
    cash: Optional[float] = None
    cash_source: Optional[str] = None
    #: (P1-3, 2026-11-12) Provenance of the cash leg's TIMEBASE, beside `cash` itself:
    #: `operator_form` / `operator_override` / `archive_residual` / `missing`, the ISO-8601
    #: moment it was adopted, and the warning string
    #: `identical_to_previous_round_residual` when this round's cash numerically equals the
    #: previous archived residual (advisory only). MUST be declared here: `response_model`
    #: filters undeclared keys out, so the UI would silently lose the "上次录入" line.
    cash_as_of: Optional[str] = None
    cash_as_of_source: Optional[str] = None
    cash_as_of_input_at: Optional[str] = None
    cash_as_of_warning: Optional[str] = None
    nav_warnings: Optional[List[str]] = None
    #: Provenance of the position-open dates behind the total-return ratio:
    #: ``"run_archive"`` when derived from archived books, else ``None`` (those symbols
    #: were marked at RAW -- a lower bound that excludes dividends since entry).
    anchor_source: Optional[str] = None
    #: PLANNED post-ticket book derived from the ticket's `target_shares`
    #: (`post_holdings_from_ticket`). The UI refreshes the holdings table from this so a
    #: page left open across days cannot re-submit the PRE-trade book (defect 2026-10-27).
    #: MUST be declared here: FastAPI's `response_model` filters undeclared keys out.
    holdings_plan: Optional[Dict[str, Any]] = None
    #: Advisory reconciliation of the submitted input book vs the previous round's planned
    #: post-ticket book (`storage.diff_holdings_input_vs_prev_post`). Never a fill receipt.
    holdings_input_check: Optional[Dict[str, Any]] = None


class SubStrategyConfigModel(BaseModel):
    """Configuration for a single sub-strategy in a collaborative portfolio."""
    strategy_key: str
    capital_weight: float = 1.0
    name: Optional[str] = None
    universe_file: Optional[str] = None


class MultiStrategyDeployRequest(BaseModel):
    """Request payload for multi-strategy order netting deployment."""
    matrix_id: str = "tri_core_blend"
    matrix_name: Optional[str] = None
    strategies: Optional[List[SubStrategyConfigModel]] = None
    universe_file: Optional[str] = None
    custom_symbols: Optional[List[str]] = None
    #: (P4) The selection this matrix round is run UNDER, recorded in the matrix
    #: `summary.json` so `list_runs` can report the round under its real universe instead
    #: of the literal `multi_matrix` (which no selection can match).  RETRIEVAL METADATA
    #: ONLY: it is never an input channel into universe resolution -- `_resolve_universe`
    #: keeps taking `universe_file` / `custom_symbols`, in that order.
    universe_key: Optional[str] = None
    universe_name: Optional[str] = None
    as_of_date: Optional[str] = None
    start_date: Optional[str] = None
    portfolio_value: float = 100000.0
    current_holdings: Optional[Dict[str, Any]] = None
    #: (fix 1) Same contract as `RunDeployRequest.confirm_empty_book`: an empty/all-zero
    #: matrix book would be turned into `{"BIL": portfolio_value}` and liquidate every
    #: existing position, so it is refused unless the caller confirms an all-cash account.
    confirm_empty_book: bool = Field(
        False,
        description=(
            "确认为“全部空仓”矩阵持仓簿：仅当持仓表为空且确实要按全现金部署时置 true"
            "（否则空簿会被拒绝，因为空簿会生成整仓卖出工单）"
        ),
    )
    #: (ITEM 1, 2026-10-30) Same contract as `RunDeployRequest.edited`: the operator asserts
    #: the submitted holdings were reviewed against broker fills; never inferred.  A matrix
    #: book identical to this date's already-completed netted plan is refused with
    #: `UnconfirmedPlanAsInputError` unless this is `True`.
    edited: bool = Field(
        False,
        description=(
            "已对照券商实际成交核实/编辑过提交的矩阵持仓簿（edited=true）；"
            "未标记且持仓与同日净额化票面计划完全一致时会被拒绝"
        ),
    )
    data_provider: Optional[str] = None
    min_holding_bars: int = 2
    inertia_threshold: float = 0.05
    #: (`NV16`) TICKETING path (netted matrix): default False -- this round writes
    #: `netted_trading_ticket.json`, so the window may only be relaxed on an explicit request.
    allow_intraday: bool = Field(
        False,
        description=(
            "允许在盘中/午间会话运行（默认 False：实盘出票只允许收盘后→次日开盘）；"
            "仅在刻意盘中巡检或历史回放/补录时显式置 true"
        ),
    )
    #: (P1-1 parity, 2026-11-13) Same contract as `RunHealthRequest.intraday_publish_after`
    #: and `RunDeployRequest.intraday_publish_after`: ``None`` (the default) means the flag is
    #: NOT passed at all, so the netted child keeps its own "no assessment" behaviour and the
    #: child argv is byte-identical to the pre-P1-1 shape; a value is forwarded verbatim as
    #: `--intraday-publish-after HH:MM` after `normalize_intraday_publish_after` validation
    #: (the ONE validator, shared with both single-strategy stages -- never a second copy).
    #: DEFECT CLOSED: this field existed only on the two single-strategy requests, so a
    #: session whose 5m bars are published later could be described to the gate and to Stage 2
    #: but NOT to the netted matrix round -- which would then label its empty as-of 5m layer
    #: `missing` (a sync defect, the wrong remedy) instead of `pending_publication` (wait).
    #: MUST be forwarded explicitly by the route -- an unlisted model field is silently
    #: dropped (exactly how `cash` / `confirm_empty_book` were lost before).
    intraday_publish_after: Optional[str] = Field(
        None,
        description=(
            "5m 当日数据的发布时刻 HH:MM（00:00–23:59，默认留空=不做发布时点评估）；"
            "仅决定缺失的 5m 层记为 pending_publication 还是 missing"
        ),
    )


class VoidTicketSymbolRequest(BaseModel):
    """Request payload for symbol-level BUY/SELL ticket voiding (VT4)."""

    strategy_key: Optional[str] = None
    universe_key: Optional[str] = None
    matrix_id: Optional[str] = None
    date_str: Optional[str] = None
    instance: Optional[str] = None
    symbol: str = Field(..., description="Order symbol to void (case-insensitive)")
    reason: str = Field(..., description="Non-empty operator reason for voiding")
    note: str = Field("", description="Optional additional note")
    voided_by: str = Field("operator", description="Operator identifier")

