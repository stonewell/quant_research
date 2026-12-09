"""FastAPI server application for Live Trading Deployment.

Provides REST APIs for live quantitative trading operations, dynamic path configuration,
custom universe management, interactive holdings, daily archival, and responsive UI serving.
"""

import math
import os
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from starlette.concurrency import run_in_threadpool

try:
    from .execution_service import ExecutionService, normalize_intraday_publish_after
    from .models import (
        AccountStateModel,
        CustomUniverseModel,
        HoldingsUpdateModel,
        MultiStrategyDeployRequest,
        QuotesRequestModel,
        RunDeployRequest,
        RunHealthRequest,
        RunResponse,
        SettingsModel,
        VoidTicketSymbolRequest,
    )
    from .storage import (
        DuplicateVoidError,
        ENTRY_COST_BASIS_SOURCE_FIELD,
        ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        ENTRY_PRICE_APPROX_FIELD,
        ENTRY_PRICE_REFERENCE_FIELD,
        ENTRY_PRICES_FIELD,
        ENTRY_PRICES_SOURCE_DATE_FIELD,
        StorageManager,
        UnconfirmedPlanBookSaveError,
        is_instance_dir_name,
        validate_date_str,
    )
except (ImportError, ValueError):
    from execution_service import ExecutionService, normalize_intraday_publish_after
    from models import (
        AccountStateModel,
        CustomUniverseModel,
        HoldingsUpdateModel,
        MultiStrategyDeployRequest,
        QuotesRequestModel,
        RunDeployRequest,
        RunHealthRequest,
        RunResponse,
        SettingsModel,
        VoidTicketSymbolRequest,
    )
    from storage import (
        DuplicateVoidError,
        ENTRY_COST_BASIS_SOURCE_FIELD,
        ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        ENTRY_PRICE_APPROX_FIELD,
        ENTRY_PRICE_REFERENCE_FIELD,
        ENTRY_PRICES_FIELD,
        ENTRY_PRICES_SOURCE_DATE_FIELD,
        StorageManager,
        UnconfirmedPlanBookSaveError,
        is_instance_dir_name,
        validate_date_str,
    )


#: (D8, 2026-11-11) Version-metadata fields an `account_state.json` carries. They are
#: written by the engine (Stage 1 / Stage 2 child) and cross-checked READ-ONLY against the
#: live class; `docs/lv7_prior_state_contract.md` §5.4 forbids "re-stamping" them as a
#: repair. `POST /api/account-state` therefore refuses a body containing any of them.
#:
#: `AccountStateModel` declares none of them, so pydantic silently DROPS them today --
#: which is precisely why the check reads the raw body instead of the validated model: the
#: guard must not depend on the model staying narrow.
ACCOUNT_STATE_VERSION_STAMP_FIELDS = (
    "base_version",
    "strategy_version",
    "strategy_version_info",
)


class HoldingsSaveRequest(HoldingsUpdateModel):
    """`POST /api/holdings` payload: the shared book shape plus its ONE route-local flag.

    (SSOT item 10, 2026-11-16) The save button persists whatever the holdings table
    contains.  After a successful Stage 2 that table is repainted from the ticket's
    PROJECTED post-trade book, so an unconfirmed click used to turn the plan into
    `operator_holdings.json` -- a "human-verified" book that outranks the plan on both the
    display and the deploy-seed path.  `confirm_plan_book=true` is the caller's explicit
    statement that the fills genuinely matched the plan exactly, and is the ONLY way to
    save a plan-shaped book.  Declared next to the route that enforces it (rather than
    widening the shared `HoldingsUpdateModel`) so the flag and its refusal cannot drift.
    """

    confirm_plan_book: bool = Field(
        False,
        description=(
            "确认提交的持仓确实与同日计划账本逐股一致（成交完全按计划执行时）——"
            "未标记且提交簿等于同日最新实例的计划账本时返回 409"
        ),
    )


def _json_safe(value: Any) -> Any:
    """Recursively replace non-finite floats so a JSON response can always be encoded."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def create_app(storage: Optional[StorageManager] = None) -> FastAPI:
    """Application factory for FastAPI live trading web app."""
    if storage is None:
        storage = StorageManager()

    execution_service = ExecutionService(storage)

    app = FastAPI(
        title="Live Trading Deployment Dashboard",
        description="Institutional quantitative trading operations, portfolio health gate, and live order generation",
        version="0.1.0",
    )

    # Enable CORS for local and web development
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def add_no_cache_headers(request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        elif path in ("/", "/static/index.html") or path.endswith(".html"):
            # (CACHE, 2026-12-01) The HTML shell must NEVER be cached: it names the exact
            # js/css build via the `?v=` query string, so a stale copy re-points the browser
            # at the previous build.  That mixed pair ("new app.js + old index.html") is what
            # painted the weighted-cost input under the 市值 header on the operator's screen.
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        elif path.startswith("/static/"):
            # Versioned js/css (`?v=<stamp>`) may be cached forever because a new build is a
            # new URL; unversioned `/static/*` requests revalidate so they never freeze stale.
            if request.query_params.get("v"):
                response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
            else:
                response.headers["Cache-Control"] = "no-cache"
        return response

    # Attach storage and service to app state for testability and route access
    app.state.storage = storage
    app.state.execution_service = execution_service

    @app.exception_handler(RequestValidationError)
    async def _request_validation_error_handler(request: Request, exc: RequestValidationError):
        """Return the standard 422 `{"detail": [...]}` shape, JSON-safe.

        WHY THIS EXISTS (Phase A, 2026-11-30): the `entry_prices` validator must reject a
        non-finite float (`NaN` / `Infinity`) with 422 -- but pydantic echoes the offending
        value back in `errors()[*]["input"]`, and the DEFAULT handler serialises that echo
        with `allow_nan=False`, which raises while BUILDING the error response.  A real
        client that posts `NaN` would therefore see a server error instead of a validation
        refusal.  Non-finite floats are stringified here; every other value (and the shape
        of the body) is untouched.
        """
        content = {"detail": _json_safe(jsonable_encoder(exc.errors()))}
        return JSONResponse(status_code=422, content=content)

    # --------------------------------------------------------------------------
    # API Routes: Configuration & Settings
    # --------------------------------------------------------------------------
    @app.get("/api/config", summary="Get overall operational configuration")
    async def get_config() -> Dict[str, Any]:
        """Return discovered strategies, universes, paths, and default parameters."""
        return {
            "strategies": storage.discover_strategies(),
            "universes": storage.discover_universes(),
            "settings": storage.get_settings(),
            "multi_strategy_presets": storage.get_multi_strategy_configs(),
            "data_providers": ["synthetic", "marketdb", "fuyao", "yfinance"],
            # (L2.5) The archive date key is the market clock's published session,
            # never the host's `date.today()` -- a Saturday "today" is not a session.
            "default_date": storage.market_clock_date(),
            "default_portfolio_value": storage.default_portfolio_value,
            "default_strategy_key": getattr(storage, "default_strategy_key", "chan_four_state_blend"),
        }

    @app.get("/api/settings", summary="Get path and runtime settings")
    async def get_settings() -> Dict[str, Any]:
        return storage.get_settings()

    @app.post("/api/settings", summary="Update path and runtime settings")
    async def update_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
        return storage.update_settings(payload)

    # --------------------------------------------------------------------------
    # API Routes: Universes
    # --------------------------------------------------------------------------
    @app.get("/api/universes", summary="List pre-defined and custom universes")
    async def list_universes() -> List[Dict[str, Any]]:
        return storage.discover_universes()

    @app.post("/api/universes", summary="Create or update a custom universe")
    async def create_custom_universe(payload: CustomUniverseModel) -> Dict[str, Any]:
        if not payload.name.strip():
            raise HTTPException(status_code=400, detail="Universe name cannot be empty")
        if not payload.symbols:
            raise HTTPException(status_code=400, detail="Symbols list cannot be empty")
        return storage.save_custom_universe(payload.name, payload.symbols, payload.description or "")

    @app.delete("/api/universes/{name}", summary="Delete a custom universe")
    async def delete_custom_universe(name: str) -> Dict[str, Any]:
        deleted = storage.delete_custom_universe(name)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Custom universe '{name}' not found")
        return {"status": "success", "message": f"Universe '{name}' deleted"}

    # --------------------------------------------------------------------------
    # API Routes: Holdings
    # --------------------------------------------------------------------------
    @app.get("/api/holdings", summary="Get current or historical holdings")
    async def get_holdings(
        date_str: Optional[str] = Query(None, alias="date"),
        strategy_key: Optional[str] = Query(None, alias="strategy"),
        universe_key: Optional[str] = Query(None, alias="universe"),
    ) -> Dict[str, Any]:
        book = storage.get_holdings(date_str, strategy_key=strategy_key, universe_key=universe_key)
        # (Phase A, 2026-11-30) ADDITIVE fill-back only: when this session's manual-save
        # sidecar carries the operator's weighted cost basis, return it as an extra key so
        # the holdings panel can repaint the 加权成交价 column.  ABSENT when there is no
        # sidecar entry -- not `{}` -- so `GET /api/holdings` keeps its historical
        # `{symbol: shares}` shape byte-for-byte for every archive that predates this field.
        #
        # (Phase A carry-over, 2026-11-30) The value may be carried over from an EARLIER
        # session (a deploy never writes `operator_holdings.json`, so the next trading day
        # starts without one).  `entry_prices_source_date` names the day the winning sidecar
        # was actually written on, so a carried Tuesday number can never be read as "typed
        # today".  It is returned NEXT TO the map, never inside it.
        #
        # (2026-12-01, state-inheritance contract) `resolve_entry_cost_basis` is the single
        # reader: same-session sidecar -> INHERITED from the previous round's
        # `account_state.entry_cost_basis` (unbounded -- an unchanged basis must not change)
        # -> bounded sidecar backfill, and a liquidated / re-opened position is filtered out.
        # `entry_cost_basis_source` is attached ONLY when it has something to disclose: a
        # same-session `operator_fill` basis keeps this route's historical three-key shape
        # (pinned by `test_holdings_entry_prices.py`), while an inherited value says so.
        resolved = storage.resolve_entry_cost_basis(
            date_str, strategy_key=strategy_key, universe_key=universe_key
        )
        entry_prices = resolved.get(ENTRY_PRICES_FIELD)
        entry_prices_source_date = resolved.get(ENTRY_PRICES_SOURCE_DATE_FIELD)
        if isinstance(book, dict) and (
            entry_prices or resolved.get(ENTRY_PRICE_REFERENCE_FIELD)
        ):
            book = dict(book)
            if entry_prices:
                book[ENTRY_PRICES_FIELD] = entry_prices
                if entry_prices_source_date:
                    book[ENTRY_PRICES_SOURCE_DATE_FIELD] = entry_prices_source_date
                basis_source = resolved.get(ENTRY_COST_BASIS_SOURCE_FIELD)
                if basis_source and basis_source != ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL:
                    book[ENTRY_COST_BASIS_SOURCE_FIELD] = basis_source
            # DISCLOSED APPROXIMATION: a position opened in this round has no operator cost,
            # so the panel gets the engine reference price SEPARATELY (never inside
            # `entry_prices`) and can label it instead of pretending it was filled in.
            if resolved.get(ENTRY_PRICE_REFERENCE_FIELD):
                book[ENTRY_PRICE_APPROX_FIELD] = True
                book[ENTRY_PRICE_REFERENCE_FIELD] = dict(
                    resolved[ENTRY_PRICE_REFERENCE_FIELD]
                )
        return book

    @app.post("/api/holdings", summary="Save current holdings")
    async def save_holdings(payload: HoldingsSaveRequest) -> Dict[str, Any]:
        # (SSOT item 10, 2026-11-16) A 409 here means "the table you are saving IS this
        # date's plan, not a book": the plan is a projection from the ticket, never a fill
        # receipt, and persisting it writes `operator_holdings.json` -- the file every later
        # round reads as "a human verified this".  `storage.save_holdings` raises BEFORE any
        # write, so a refusal leaves the archive byte-identical.
        try:
            storage.save_holdings(
                payload.holdings,
                date_str=payload.date,
                strategy_key=payload.strategy_key,
                universe_key=payload.universe_key,
                confirm_plan_book=payload.confirm_plan_book,
                entry_prices=payload.entry_prices,
            )
        except UnconfirmedPlanBookSaveError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"status": "success", "message": "Holdings saved successfully", "holdings": payload.holdings}

    # --------------------------------------------------------------------------
    # API Routes: Quotes & Market Prices
    # --------------------------------------------------------------------------
    @app.get("/api/quotes", summary="Get current or historical market quotes for symbols")
    async def get_quotes_get(
        symbols: str = Query(..., description="Comma-separated symbols list"),
        as_of_date: Optional[str] = Query(None, description="Valuation date (YYYY-MM-DD)"),
        data_provider: Optional[str] = Query(None, description="Data provider name"),
        strategy_key: Optional[str] = Query(None, description="Strategy key filter for ticket fallback"),
        universe_key: Optional[str] = Query(None, description="Universe key filter for ticket fallback"),
    ) -> Dict[str, Any]:
        sym_list = [s.strip() for s in symbols.split(",") if s.strip()]
        return storage.get_quotes(
            sym_list,
            as_of_date=as_of_date,
            data_provider=data_provider,
            strategy_key=strategy_key,
            universe_key=universe_key,
        )

    @app.post("/api/quotes", summary="Get market quotes for symbols payload")
    async def get_quotes_post(payload: QuotesRequestModel) -> Dict[str, Any]:
        return storage.get_quotes(
            payload.symbols,
            as_of_date=payload.as_of_date,
            data_provider=payload.data_provider,
            strategy_key=payload.strategy_key,
            universe_key=payload.universe_key,
        )

    # --------------------------------------------------------------------------
    # API Routes: Account State
    # --------------------------------------------------------------------------
    @app.get("/api/account-state", summary="Get current or historical account state")
    async def get_account_state(
        date_str: Optional[str] = Query(None, alias="date"),
        strategy_key: Optional[str] = Query(None, alias="strategy"),
        universe_key: Optional[str] = Query(None, alias="universe"),
    ) -> Dict[str, Any]:
        return storage.get_account_state(date_str, strategy_key=strategy_key, universe_key=universe_key)

    @app.post("/api/account-state", summary="Update account state")
    async def update_account_state(payload: AccountStateModel, request: Request) -> Dict[str, Any]:
        # (D8, 2026-11-11) NO RE-STAMPING THROUGH THE GENERIC SAVE PATH.
        #
        # `docs/lv7_prior_state_contract.md` §5.4: version metadata is cross-checked
        # READ-ONLY and a mismatch is fail-closed; the only ways out are an operator-supplied
        # updated state file, a documented manual update, or rolling back the dump/engine.
        # "Save the state and quietly refresh `base_version`" is exactly the forbidden
        # repair, and this endpoint is the one place a caller could attempt it with a plain
        # HTTP POST (the real archive shows such later writes: `2026-10-15/account_state.json`
        # was rewritten 2.9 days after its round ended).
        #
        # The RAW body is inspected on purpose: `AccountStateModel` does not declare these
        # keys, so pydantic DROPS them today -- the request "succeeds" while the version
        # fields vanish. That silent partial write is bad enough; the real hazard is a future
        # `extra="allow"` / declared field turning this into a working re-stamp. Refusing the
        # attempt explicitly keeps the guard true regardless of the model's shape.
        raw_body: Any = None
        try:
            raw_body = await request.json()
        except Exception:  # not JSON / already-consumed body: nothing to inspect
            raw_body = None
        if isinstance(raw_body, dict):
            offending = [key for key in ACCOUNT_STATE_VERSION_STAMP_FIELDS if key in raw_body]
            if offending:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "禁止重新盖章（docs/lv7_prior_state_contract.md §5.4）："
                        f"/api/account-state 不接受版本元数据字段 {offending}。"
                        "版本校验是只读比对、失败关闭，任何不一致必须由操作者按 §5.4 显式"
                        "处理（提供已更新的状态文件 / 人工更新并在运行记录中写明依据 / "
                        "回滚到匹配的 dump 与引擎版本），不得通过通用状态保存接口改写。"
                        "请移除这些字段后重试。"
                    ),
                )
        data = payload.model_dump(exclude_unset=True)
        storage.save_account_state(
            data,
            date_str=payload.as_of_date,
            strategy_key=payload.strategy_key,
            universe_key=payload.universe_key,
        )
        return {"status": "success", "account_state": data}

    # --------------------------------------------------------------------------
    # API Routes: Execution (Stage 1 Health Check & Stage 2 Live Deploy)
    # --------------------------------------------------------------------------
    @app.post("/api/run-health", response_model=RunResponse, summary="Execute Stage 1 Health Check")
    async def run_health_check(payload: RunHealthRequest) -> Dict[str, Any]:
        # (P1-1, 2026-11-12) A malformed `HH:MM` is a 400 at the ROUTE, before the service
        # can build a run dir: the service would otherwise surface it as the generic 500
        # that means "the child failed", which hides an input error behind a run failure.
        try:
            publish_after = normalize_intraday_publish_after(
                payload.intraday_publish_after
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            # (2026-11-15 incident) THIS CALL BLOCKS FOR THE WHOLE CHILD RUN (up to
            # `STAGE1_DEFAULT_TIMEOUT_SECONDS`, 60 min by default). Called inline from this
            # `async def` route it pinned the event loop for the entire duration: every other
            # request -- the dashboard, its polls, the settings API -- was frozen, which is
            # exactly what made a merely-slow Stage 1 look like a dead station. Offloading to
            # the threadpool keeps the loop serving while one worker waits on the child.
            #
            # `run_in_threadpool` (not `asyncio.to_thread`) because it is starlette's own
            # anyio-backed pool: the one the framework already sizes and shuts down with the
            # app, so a long Stage 1 cannot outlive a reload as a stray task.
            return await run_in_threadpool(
                execution_service.run_health_check,
                strategy_file=payload.strategy_file,
                universe_file=payload.universe_file,
                custom_symbols=payload.custom_symbols,
                as_of_date=payload.as_of_date,
                start_date=payload.start_date,
                portfolio_value=payload.portfolio_value,
                peak_nav=payload.peak_nav,
                data_provider=payload.data_provider,
                strategy_key=payload.strategy_key,
                universe_key=payload.universe_key,
                strategy_name=payload.strategy_name,
                universe_name=payload.universe_name,
                allow_intraday=payload.allow_intraday,
                refresh_data=payload.refresh_data,
                # (LV1-TIMEBASE) MUST be forwarded: this is an explicit keyword list, so a
                # model field not re-listed here is accepted by pydantic and silently
                # dropped -- which is how the web form's 现金余额 never reached the
                # pre-staged snapshot and the gate marked `today's equity + last round's
                # cash`. Dropping it again would restore exactly that defect (tier UNKNOWN
                # on every first run of a session instead of a same-instant NAV).
                cash=payload.cash,
                # (P1-1, 2026-11-12) Forwarded EXPLICITLY -- this is an explicit keyword
                # list, so a model field not re-listed here is accepted by pydantic and
                # silently dropped (the same trap that lost `cash`). `None` means "not
                # supplied": the child keeps its own 20:00 default.
                intraday_publish_after=publish_after,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/run-deploy", response_model=RunResponse, summary="Execute Stage 2 Live Deployment")
    async def run_live_deploy(payload: RunDeployRequest) -> Dict[str, Any]:
        # (P1-1) Same route-level 400 as `/api/run-health`; without it a typo would reach
        # the child as an argparse failure indistinguishable from a real run failure.
        try:
            publish_after = normalize_intraday_publish_after(
                payload.intraday_publish_after
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            return execution_service.run_live_deploy(
                strategy_file=payload.strategy_file,
                universe_file=payload.universe_file,
                custom_symbols=payload.custom_symbols,
                as_of_date=payload.as_of_date,
                start_date=payload.start_date,
                portfolio_value=payload.portfolio_value,
                current_holdings=payload.current_holdings,
                # `confirm_empty_book` MUST be forwarded explicitly: this call is an
                # explicit keyword list, so a model field that is not re-listed here is
                # accepted by pydantic and then SILENTLY DROPPED (the service keeps its
                # `False` default).  That made the confirmed-all-cash escape hatch
                # unreachable over HTTP: a client submitting `confirm_empty_book: true`
                # was still refused by `EmptyBookConfirmationRequiredError`.
                confirm_empty_book=payload.confirm_empty_book,
                # Same silent-drop hazard (ITEM 1, 2026-10-30): `edited` is the ONLY way a
                # client can state that a non-empty book identical to this date's plan was
                # verified, so dropping it here would make `UnconfirmedPlanAsInputError`
                # unavoidable over HTTP.
                edited=payload.edited,
                data_provider=payload.data_provider,
                lot_size=payload.lot_size,
                strategy_key=payload.strategy_key,
                universe_key=payload.universe_key,
                strategy_name=payload.strategy_name,
                universe_name=payload.universe_name,
                guard_latency_bars=payload.guard_latency_bars,
                allow_intraday=payload.allow_intraday,
                cash=payload.cash,
                nav_override=payload.nav_override,
                # (P1-1, 2026-11-12) Explicit forward (see above): dropping it would make
                # the deploy judge a different 5m publication window than the gate.
                intraday_publish_after=publish_after,
                # (Phase B, 2026-11-30; 2026-12-08 `BASE_VERSION 3.0.0`) Explicit forward
                # (same silent-drop hazard): `RunDeployRequest.use_operator_cost_basis`
                # now defaults to True -- the operator cost is a MANDATORY model input --
                # so omitting it here would keep the service's `False` default and send a
                # client that ticked the box the legacy argv.
                use_operator_cost_basis=payload.use_operator_cost_basis,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    # --------------------------------------------------------------------------
    # API Routes: Multi-Strategy Collaborative Netting Deployment
    # --------------------------------------------------------------------------
    @app.get("/api/multi-strategy/configs", summary="List multi-strategy collaborative matrix configs")
    async def list_multi_strategy_configs() -> List[Dict[str, Any]]:
        return storage.get_multi_strategy_configs()

    @app.post("/api/multi-strategy/configs", summary="Save multi-strategy matrix configuration")
    async def save_multi_strategy_config(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        try:
            return storage.save_multi_strategy_config(payload)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/deploy/multi", summary="Execute Multi-Strategy Order Netting Deployment")
    async def run_multi_strategy_deploy(payload: MultiStrategyDeployRequest) -> Dict[str, Any]:
        # (P1-1 parity, 2026-11-13) Same route-level 400 as `/api/run-health` and
        # `/api/run-deploy`, through the SAME validator: a malformed `HH:MM` is an input error
        # at the boundary, not the generic 500 that means "the child failed", and it is
        # refused before any matrix run directory is allocated.
        try:
            publish_after = normalize_intraday_publish_after(
                payload.intraday_publish_after
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            strat_list = [s.model_dump() for s in payload.strategies] if payload.strategies else None
            return execution_service.run_multi_strategy_netted_deploy(
                matrix_id=payload.matrix_id,
                strategies=strat_list,
                universe_file=payload.universe_file,
                custom_symbols=payload.custom_symbols,
                # (P4) Retrieval metadata recorded in the matrix summary; the universe the
                # child actually loads still comes from `universe_file`/`custom_symbols`.
                universe_key=payload.universe_key,
                universe_name=payload.universe_name,
                as_of_date=payload.as_of_date,
                start_date=payload.start_date,
                portfolio_value=payload.portfolio_value,
                current_holdings=payload.current_holdings,
                # Same silent-drop hazard as `/api/run-deploy` above: the netted path
                # refuses an unconfirmed empty matrix book, so without this line an
                # operator-confirmed all-cash deploy could never get past the route.
                confirm_empty_book=payload.confirm_empty_book,
                # (ITEM 1) ... and the same for `edited`: without it the unedited-plan gate
                # would be unavoidable over HTTP.
                edited=payload.edited,
                data_provider=payload.data_provider,
                min_holding_bars=payload.min_holding_bars,
                inertia_threshold=payload.inertia_threshold,
                allow_intraday=payload.allow_intraday,
                # (P1-1 parity, 2026-11-13) Explicit forward -- this is an explicit keyword
                # list, so a model field not re-listed here is accepted by pydantic and
                # silently dropped (the same trap that lost `cash`/`confirm_empty_book`).
                # `None` means "not supplied": the child gets no token at all.
                intraday_publish_after=publish_after,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.get("/api/deploy/multi/latest", summary="Get latest multi-strategy netting run result")
    async def get_latest_multi_netting_run(
        matrix_id: str = Query("tri_core_blend", description="Collaborative matrix identifier"),
        date_str: Optional[str] = Query(
            None, alias="date", description="Valuation date (default: market clock's latest published session)"
        ),
    ) -> Dict[str, Any]:
        # (L2.5) Same date-key source as the run that WROTE the directory
        # (`execution_service` / `storage.get_multi_netting_run_dir`): the market
        # clock. `date.today()` here used to point at a day the writer never used,
        # so the lookup 404'd on weekends and whenever the host/clock dates split.
        val_date = date_str or storage.market_clock_date()
        bundle = storage.get_multi_netting_run(val_date, matrix_id)
        if not bundle:
            raise HTTPException(status_code=404, detail=f"No netting run found for matrix '{matrix_id}' on {val_date}")
        return bundle

    @app.get("/api/deploy/multi/latest/csv", summary="Download latest multi-strategy netted ticket CSV")
    async def download_latest_multi_netting_csv(
        matrix_id: str = Query("tri_core_blend", description="Collaborative matrix identifier"),
        date_str: Optional[str] = Query(
            None, alias="date", description="Valuation date (default: market clock's latest published session)"
        ),
    ) -> Response:
        val_date = date_str or storage.market_clock_date()
        bundle = storage.get_multi_netting_run(val_date, matrix_id)
        if not bundle:
            raise HTTPException(status_code=404, detail=f"No netting run found for matrix '{matrix_id}' on {val_date}")
        run_dir = bundle.get("path")
        if not run_dir or not os.path.isdir(run_dir):
            raise HTTPException(status_code=404, detail="Run directory not found")
        csv_file = os.path.join(run_dir, "netted_trading_ticket.csv")
        if not os.path.exists(csv_file):
            raise HTTPException(status_code=404, detail="Netted trading ticket CSV not found")
        with open(csv_file, "r", encoding="utf-8") as f:
            content = f.read()
        filename = f"netted_trading_ticket_{matrix_id}_{val_date}.csv"
        return Response(
            content=content,
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )


    # --------------------------------------------------------------------------
    # API Routes: Historical Runs Archive (Scoped by Strategy & Universe)
    # --------------------------------------------------------------------------
    @app.get("/api/runs", summary="List historical daily run archives")
    async def list_runs(
        strategy: Optional[str] = Query(None, description="Optional strategy key filter"),
        universe: Optional[str] = Query(None, description="Optional universe key filter"),
        require_both: bool = Query(False, description="Strict mode: require both strategy and universe"),
        latest_only: bool = Query(
            False,
            description=(
                "Collapse a session's instance dirs (L2.62) to the newest one per "
                "(date, strategy, universe). Default returns every instance."
            ),
        ),
    ) -> List[Dict[str, Any]]:
        return storage.list_runs(
            strategy_key=strategy,
            universe_key=universe,
            require_both=require_both,
            latest_only=latest_only,
        )

    @app.get("/api/runs/latest", summary="Get latest run for a specific strategy and universe")
    async def get_latest_run(
        strategy: Optional[str] = Query(None, description="Strategy key"),
        strategy_key: Optional[str] = Query(None, description="Alias for strategy"),
        universe: Optional[str] = Query(None, description="Universe key"),
        universe_key: Optional[str] = Query(None, description="Alias for universe"),
    ) -> Dict[str, Any]:
        eff_strat = strategy or strategy_key
        eff_univ = universe or universe_key
        if not eff_strat or not eff_univ:
            raise HTTPException(status_code=400, detail="Both strategy and universe are required to fetch latest run")
        bundle = storage.get_latest_run(strategy_key=eff_strat, universe_key=eff_univ)
        if not bundle:
            raise HTTPException(
                status_code=404,
                detail=f"No archived runs found for strategy '{eff_strat}' and universe '{eff_univ}'",
            )
        return bundle

    @app.get("/api/runs/previous", summary="Get previous available run data before a given date")
    async def get_previous_run(
        date: Optional[str] = Query(None, description="Reference date (YYYY-MM-DD)"),
        target_date: Optional[str] = Query(None, description="Alias for date"),
        strategy: Optional[str] = Query(None, description="Strategy key"),
        strategy_key: Optional[str] = Query(None, description="Alias for strategy"),
        universe: Optional[str] = Query(None, description="Universe key"),
        universe_key: Optional[str] = Query(None, description="Alias for universe"),
    ) -> Dict[str, Any]:
        eff_date = date or target_date
        eff_strat = strategy or strategy_key
        eff_univ = universe or universe_key
        if not eff_strat or not eff_univ:
            return {
                "has_previous": False,
                "previous_date": None,
                "holdings": storage.get_holdings(date_str=eff_date),
                "account_state": storage.get_account_state(date_str=eff_date),
            }

        prev_bundle = storage.get_previous_run(eff_date, strategy_key=eff_strat, universe_key=eff_univ)
        if not prev_bundle:
            return {
                "has_previous": False,
                "previous_date": None,
                "holdings": storage.get_holdings(date_str=eff_date, strategy_key=eff_strat, universe_key=eff_univ),
                "account_state": storage.get_account_state(date_str=eff_date, strategy_key=eff_strat, universe_key=eff_univ),
            }

        prev_path = prev_bundle.get("path", "")
        post_holdings = storage.extract_post_run_holdings(prev_path) or prev_bundle.get("holdings", {})
        return {
            "has_previous": True,
            "previous_date": prev_bundle.get("date"),
            "strategy_key": prev_bundle.get("strategy_key"),
            "universe_key": prev_bundle.get("universe_key"),
            "holdings": post_holdings,
            "prices": prev_bundle.get("prices") or {},
            "account_state": prev_bundle.get("account_state") or {},
            "bundle": prev_bundle,
        }

    @app.get("/api/runs/{strategy_key}/{universe_key}/{date_str}", summary="Get keyed daily run archive")
    async def get_keyed_run(strategy_key: str, universe_key: str, date_str: str) -> Dict[str, Any]:
        run_bundle = storage.get_run(date_str, strategy_key=strategy_key, universe_key=universe_key)
        if not run_bundle:
            raise HTTPException(
                status_code=404,
                detail=f"No run archive found for '{strategy_key}/{universe_key}/{date_str}'",
            )
        return run_bundle

    @app.get("/api/runs/{strategy_key}/{universe_key}/{date_str}/csv", summary="Download trading ticket CSV for keyed run")
    async def download_keyed_ticket_csv(strategy_key: str, universe_key: str, date_str: str) -> Response:
        csv_text = storage.get_run_csv(date_str, strategy_key=strategy_key, universe_key=universe_key)
        if not csv_text:
            raise HTTPException(
                status_code=404,
                detail=f"No ticket CSV found for '{strategy_key}/{universe_key}/{date_str}'",
            )
        filename = f"live_trading_ticket_{strategy_key}_{universe_key}_{date_str}.csv"
        return Response(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    @app.get("/api/runs/{date_str}", summary="Get full daily archive for a specific date")
    async def get_run(
        date_str: str,
        strategy: Optional[str] = Query(None, description="Optional strategy key filter"),
        universe: Optional[str] = Query(None, description="Optional universe key filter"),
    ) -> Dict[str, Any]:
        run_bundle = storage.get_run(date_str, strategy_key=strategy, universe_key=universe)
        if not run_bundle:
            raise HTTPException(status_code=404, detail=f"No run archive found for date '{date_str}'")
        return run_bundle

    @app.get("/api/runs/{date_str}/csv", summary="Download trading ticket CSV for a date")
    async def download_ticket_csv(
        date_str: str,
        strategy: Optional[str] = Query(None, description="Optional strategy key filter"),
        universe: Optional[str] = Query(None, description="Optional universe key filter"),
    ) -> Response:
        csv_text = storage.get_run_csv(date_str, strategy_key=strategy, universe_key=universe)
        if not csv_text:
            raise HTTPException(status_code=404, detail=f"No ticket CSV found for date '{date_str}'")
        filename = f"live_trading_ticket_{date_str}.csv"
        return Response(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    @app.post("/api/tickets/void", summary="Void a single BUY/SELL order symbol in an archived ticket (VT4)")
    async def void_ticket_symbol_endpoint(req: VoidTicketSymbolRequest) -> Dict[str, Any]:
        for field_name, raw_val in (
            ("strategy_key", req.strategy_key),
            ("universe_key", req.universe_key),
            ("matrix_id", req.matrix_id),
            ("date_str", req.date_str),
            ("instance", req.instance),
        ):
            if raw_val is not None and any(tok in str(raw_val) for tok in ("..", "/", "\\")):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid path characters in '{field_name}'",
                )

        if req.date_str is not None and str(req.date_str).strip():
            clean_date = validate_date_str(req.date_str)
            if not clean_date:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid date_str format (expected YYYY-MM-DD): {req.date_str!r}",
                )
        else:
            clean_date = storage.market_clock_date()

        run_dir: Optional[str] = None
        ticket_kind: Optional[str] = None
        if req.matrix_id and str(req.matrix_id).strip():
            run_dir = storage.get_multi_netting_run_dir(req.matrix_id, clean_date)
            ticket_kind = "netted_trading_ticket"
        elif req.strategy_key and req.universe_key:
            if req.instance and str(req.instance).strip():
                inst = str(req.instance).strip()
                if not is_instance_dir_name(inst):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid instance directory name: {req.instance!r}",
                    )
                base_dir = storage.find_existing_run_base_dir(
                    req.strategy_key, req.universe_key, clean_date
                )
                if not base_dir:
                    raise HTTPException(
                        status_code=404,
                        detail=f"No run archive found for '{req.strategy_key}/{req.universe_key}/{clean_date}'",
                    )
                run_dir = os.path.join(base_dir, inst)
            else:
                run_dir = storage.find_existing_run_dir(
                    req.strategy_key, req.universe_key, clean_date
                )
                if not run_dir:
                    matching = [
                        r
                        for r in storage.list_runs(
                            strategy_key=req.strategy_key,
                            universe_key=req.universe_key,
                        )
                        if r["date"] == clean_date
                    ]
                    if matching:
                        run_dir = matching[0]["path"]
            ticket_kind = "live_trading_ticket"
        elif not req.strategy_key and not req.universe_key:
            base_dir = os.path.join(storage.archive_dir, clean_date)
            if req.instance and str(req.instance).strip():
                inst = str(req.instance).strip()
                if not is_instance_dir_name(inst):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid instance directory name: {req.instance!r}",
                    )
                run_dir = os.path.join(base_dir, inst)
            else:
                run_dir = base_dir
        else:
            cand_netted = (
                storage.get_multi_netting_run_dir(req.strategy_key, clean_date)
                if req.strategy_key
                else None
            )
            if cand_netted and os.path.isdir(cand_netted):
                run_dir = cand_netted
                ticket_kind = "netted_trading_ticket"
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Both strategy_key and universe_key are required (or provide matrix_id).",
                )

        if not run_dir or not os.path.isdir(run_dir):
            raise HTTPException(
                status_code=404,
                detail=f"Run directory not found for date '{clean_date}'",
            )

        try:
            result = storage.void_ticket_symbol(
                run_dir=run_dir,
                symbol=req.symbol,
                reason=req.reason,
                note=req.note,
                voided_by=req.voided_by,
                ticket_kind=ticket_kind,
            )
        except DuplicateVoidError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {
            "status": "success",
            "voided_ticket": result["voided_ticket"],
            "post_holdings": result["post_holdings"],
            "run_dir": run_dir,
        }

    # --------------------------------------------------------------------------
    # Static Assets & Webpage Serving
    # --------------------------------------------------------------------------
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    if os.path.isdir(static_dir):
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

        @app.api_route("/", methods=["GET", "HEAD"], summary="Serve Live Trading Web Dashboard", response_class=FileResponse)
        async def serve_index():
            index_path = os.path.join(static_dir, "index.html")
            if os.path.exists(index_path):
                return FileResponse(index_path)
            return PlainTextResponse("Static index.html not found.", status_code=404)

    return app
