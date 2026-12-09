/**
 * Live Trading Station - Modern Responsive Frontend Controller
 */

(function () {
    // -------------------------------------------------------------------------
    // Application State
    // -------------------------------------------------------------------------
    const state = {
        config: null,
        mode: "multi", // "multi" (netting) or "single"
        multiConfigs: [],
        selectedMatrixId: "tri_core_blend",
        currentDate: new Date().toISOString().split("T")[0],
        holdings: {},
        // (Phase A carry-over, 2026-11-30) The operator's 加权成交价 map (`symbol -> 元/股`)
        // for the book CURRENTLY on screen, as returned by `GET /api/holdings`.
        //
        // WHY A CACHE: `renderHoldingsTable` deletes every row and rebuilds it from the
        // arguments it is handed, so any repaint that forgets the third argument blanks the
        // cost column visually (the data was never lost -- only the paint was).  Deploy
        // refreshes repaint the table from a PLAN (`refreshHoldingsAfterDeploy`), which the
        // server does not annotate with costs, so the last fetched map has to be available
        // to pass in.
        //
        // ONLY the sidecar-derived map is ever stored here: never
        // `account_state.entry_prices` (the engine's rolling REFERENCE price), because
        // pre-filling that would disguise a guess as a fill (see `renderHoldingsTable`).
        entryPrices: {},
        // (2026-12-01, state-inheritance contract) HOW the cached cost basis was produced:
        // `prior_state` (inherited from the previous round's `account_state` -- the operator
        // did not change it, so it must not change), `sidecar_backfill` (bounded last resort),
        // or `null` (this session's own operator save).  Display/logging only.
        entryCostBasisSource: null,
        // (ITEM 1, 2026-10-30) Did a HUMAN actually touch the holdings table since it was last
        // painted from a bundle?  `renderHoldingsTable` clears it (the table then mirrors the
        // ARCHIVE/plan verbatim); the delegated `input`/`change` handler on `tbody-holdings`
        // sets it.  When it is false the deploy paths send `current_holdings: null` so the
        // backend seeds from the archive instead of being handed back its own plan -- which
        // would size "held == target" and emit ZERO orders, silently.
        holdingsEdited: false,
        entryPricesDirty: false,
        accountState: {},
        // (LVCASH, 2026-11-18) The cash leg of the round whose book is CURRENTLY on screen
        // (engine-measured, same valuation date).  `null` means "no authoritative number":
        // the card falls back to `#input-cash`, then to the derived `NAV − Σequity`.
        //
        // Only the run/bundle loaders may set it, and every one of them also stamps the
        // round's engine mark into `#input-portfolio-value`, so the NAV and equity legs are
        // on one timebase.  It is deliberately NOT persisted to localStorage: a restored
        // session must not resurrect a cash leg from another date.
        authoritativeCash: null,
        // Guard for programmatic form writes (`setNavInputValue`).  Named for its first
        // user (the NAV box) but it is the SHARED guard: both `#input-portfolio-value` and
        // `#input-cash` listeners check it, because a write the page performs itself must
        // never be read as an operator edit -- an operator edit is what clears the run's
        // cash binding below.  Assigning `.value` fires no `input` event; the flag keeps the
        // contract explicit so a future `dispatchEvent(new Event("input"))` stays safe.
        isProgrammaticNavWrite: false,
        activeTicket: [],
        activeVoidedTicket: null,
        activeRunInstance: null,
        activeRunMatrixId: null,
        pendingVoidRow: null,
        activeHealth: null,
        activeFrictionSavings: null,
        activeSubLedgers: null,
        historyRuns: [],
        isHistoricalView: false,
        activeTab: "tab-all",
    };

    const KNOWN_STRAT_NAMES = {
        "chan_crisis_shield_blend": "🛡️ 危机盾动态防守策略",
        "chan_risk_managed_blend": "⚖️ 风险平价自适应策略",
        "chan_four_state_shield_blend": "🔄 四态周期极盾轮动策略",
        "chan_four_state_blend": "📈 缠论四态自适应混合策略",
        "chan_dual_hybrid_blend": "⚡ 双混动量自适应策略",
        "generic_blend": "🌐 通用多因子自适应策略",
    };

    const KNOWN_STOCK_NAMES = {
        "601872.SH": "招商轮船", "601728.SH": "中国电信", "601288.SH": "农业银行",
        "601225.SH": "陕西煤业", "601919.SH": "中远海控", "601111.SH": "中国国航",
        "601857.SH": "中国石油", "601601.SH": "中国太保", "600941.SH": "中国移动",
        "600028.SH": "中国石化", "601088.SH": "中国神华", "601398.SH": "工商银行",
        "600362.SH": "江西铜业", "600000.SH": "浦发银行", "000157.SZ": "中联重科",
        "601166.SH": "兴业银行", "601390.SH": "中国中铁", "600519.SH": "贵州茅台",
        "601186.SH": "中国铁建", "600862.SH": "中航高科", "600036.SH": "招商银行",
        "000001.SZ": "平安银行", "601318.SH": "中国平安", "600030.SH": "中信证券",
        "601688.SH": "华泰证券", "600426.SH": "华鲁恒升", "600900.SH": "长江电力",
        "600886.SH": "国投电力", "600011.SH": "华能国际", "600050.SH": "中国联通",
        "002352.SZ": "顺丰控股", "600104.SH": "上汽集团", "601668.SH": "中国建筑",
        "600019.SH": "宝钢股份", "603993.SH": "洛阳钼业", "600547.SH": "山东黄金",
        "601600.SH": "中国铝业", "600111.SH": "北方稀土", "600141.SH": "兴发集团",
        "000425.SZ": "徐工机械", "601100.SH": "恒立液压", "002028.SZ": "思源电气",
        "600312.SH": "平高电气", "601126.SH": "四方股份", "000333.SZ": "美的集团",
        "000651.SZ": "格力电器", "600690.SH": "海尔智家", "600887.SH": "伊利股份",
        "000538.SZ": "云南白药", "000963.SZ": "华东医药", "000768.SZ": "中航西飞",
        "600372.SH": "中航机载", "601766.SH": "中国中车", "000999.SZ": "华润三九",
        "601939.SH": "建设银行", "600919.SH": "江苏银行", "601319.SH": "中国人保",
        "600938.SH": "中国海油", "600150.SH": "中国船舶", "600066.SH": "宇通客车",
        "605499.SH": "东鹏饮料",
        "300394.SZ": "天孚通信", "601899.SH": "紫金矿业", "600584.SH": "长电科技",
        "600660.SH": "福耀玻璃", "000938.SZ": "紫光股份", "002371.SZ": "北方华创",
        "688008.SH": "澜起科技", "603501.SH": "韦尔股份", "688012.SH": "中微公司",
        "688041.SH": "海光信息", "688981.SH": "中芯国际", "002156.SZ": "通富微电",
        "688072.SH": "拓荆科技", "688120.SH": "华海清科", "300750.SZ": "宁德时代",
        "300059.SZ": "东方财富", "300033.SZ": "同花顺", "300760.SZ": "迈瑞医疗",
        "002460.SZ": "赣锋锂业", "600309.SH": "万华化学", "002049.SZ": "紫光国微",
        "688111.SH": "金山办公", "300496.SZ": "中科创达", "300308.SZ": "中际旭创",
        "300502.SZ": "新易盛", "300274.SZ": "阳光电源", "002812.SZ": "恩捷股份",
        "688599.SH": "天合光能", "600406.SH": "国电南瑞", "300347.SZ": "泰格医药",
        "300122.SZ": "智飞生物", "688271.SH": "联影医疗", "600276.SH": "恒瑞医药",
        "600760.SH": "中航沈飞", "600893.SH": "航发动力", "600118.SH": "中国卫星",
        "002179.SZ": "中航光电", "300124.SZ": "汇川技术", "600031.SH": "三一重工",
        "688169.SH": "石头科技", "601799.SH": "星宇股份", "601689.SH": "拓普集团",
        "002601.SZ": "龙佰集团", "603596.SH": "伯特利", "002920.SZ": "德赛西威",
        "603799.SH": "华友钴业", "688256.SH": "寒武纪",
        "002463.SZ": "沪电股份", "603019.SH": "中科曙光", "600498.SH": "烽火通信",
        "600522.SH": "中天科技", "600487.SH": "亨通光电", "000063.SZ": "中兴通讯",
        "002594.SZ": "比亚迪", "601127.SH": "赛力斯", "600418.SH": "江淮汽车",
        "002050.SZ": "三花智控", "600741.SH": "华域汽车", "600699.SH": "均胜电子",
        "603179.SH": "新泉股份", "601877.SH": "正泰电器", "002230.SZ": "科大讯飞",
        "002236.SZ": "大华股份", "002415.SZ": "海康威视", "000725.SZ": "京东方A",
        "002475.SZ": "立讯精密", "002241.SZ": "歌尔股份", "601138.SH": "工业富联",
        "002126.SZ": "银轮股份", "300408.SZ": "三环集团", "002281.SZ": "光迅科技",
        "BIL": "流动性现金", "SHV": "短期美债ETF", "511880.SH": "银华日利ETF", "511990.SH": "华宝添益ETF",
    };

    function resolveStockDisplayName(sym, name) {
        if (name && name !== "Custom" && name !== "custom" && name !== sym) {
            return name;
        }
        return KNOWN_STOCK_NAMES[sym] || name || sym;
    }

    // DOM Elements
    const el = {
        btnToggleMobileParams: document.getElementById("btn-toggle-mobile-params"),
        headerControls: document.getElementById("header-controls"),
        mParamSummary: document.getElementById("m-param-summary"),
        selectMode: document.getElementById("select-mode"),
        ctrlMultiMatrix: document.getElementById("ctrl-multi-matrix"),
        ctrlSingleStrategy: document.getElementById("ctrl-single-strategy"),
        selectMultiMatrix: document.getElementById("select-multi-matrix"),
        btnConfigMatrix: document.getElementById("btn-config-matrix"),
        iconRunDeploy: document.getElementById("icon-run-deploy"),
        labelRunDeploy: document.getElementById("label-run-deploy"),
        selectStrategy: document.getElementById("select-strategy"),
        inputDate: document.getElementById("input-as-of-date"),
        inputValue: document.getElementById("input-portfolio-value"),
        inputCash: document.getElementById("input-cash"),
        cashLastRecord: document.getElementById("cash-last-record"),
        inputIntradayPublishAfter: document.getElementById("input-intraday-publish-after"),
        inputNavOverride: document.getElementById("input-nav-override"),
        inputUseOperatorCostBasis: document.getElementById("input-use-operator-cost-basis"),
        inputPeakNav: document.getElementById("input-peak-nav"),
        selectProvider: document.getElementById("select-provider"),
        btnRunHealth: document.getElementById("btn-run-health"),
        btnRunDeploy: document.getElementById("btn-run-deploy"),
        btnRunAll: document.getElementById("btn-run-all"),
        btnSettings: document.getElementById("btn-open-settings"),
        btnShowAll: document.getElementById("btn-show-all-segments"),

        // Universe
        selectUniverse: document.getElementById("select-universe"),
        textCustomSymbols: document.getElementById("textarea-custom-symbols"),
        badgeUniverseCount: document.getElementById("badge-universe-count"),
        btnSaveCustomUniverse: document.getElementById("btn-save-custom-universe"),

        // Holdings
        btnAddHolding: document.getElementById("btn-add-holding"),
        btnSaveHoldings: document.getElementById("btn-save-holdings"),
        tbodyHoldings: document.getElementById("tbody-holdings"),
        planNotice: document.getElementById("holdings-plan-notice"),
        holdingsInputAlert: document.getElementById("holdings-input-alert"),
        navProvenance: document.getElementById("nav-provenance"),
        valHoldingsEquity: document.getElementById("val-holdings-equity"),
        valHoldingsCash: document.getElementById("val-holdings-cash"),
        valHoldingsCashRatio: document.getElementById("val-holdings-cash-ratio"),

        // History
        selectHistoryDate: document.getElementById("select-history-date"),
        btnLoadDate: document.getElementById("btn-load-date"),
        btnTodayView: document.getElementById("btn-today-view"),

        // Health Outputs
        badgeDirective: document.getElementById("badge-gate-directive"),
        mDrawdown: document.getElementById("m-drawdown"),
        mPeakInfo: document.getElementById("m-peak-info"),
        mTier: document.getElementById("m-tier"),
        mTierScale: document.getElementById("m-tier-scale"),
        mBreadth: document.getElementById("m-breadth"),
        mThrust: document.getElementById("m-thrust"),
        mVol: document.getElementById("m-vol"),
        mVolScale: document.getElementById("m-vol-scale"),
        directiveTitle: document.getElementById("directive-title"),
        directiveDesc: document.getElementById("directive-desc"),
        directiveBox: document.getElementById("directive-box"),

        // Friction Savings Card
        cardFriction: document.getElementById("card-friction"),
        btnViewSubledgers: document.getElementById("btn-view-subledgers"),
        valCrossedShares: document.getElementById("val-crossed-shares"),
        valChurnReduction: document.getElementById("val-churn-reduction"),
        valTotalFrictionSaved: document.getElementById("val-total-friction-saved"),
        valSavedStampDuty: document.getElementById("val-saved-stamp-duty"),
        valSavedCommission: document.getElementById("val-saved-commission"),
        valSavedSlippage: document.getElementById("val-saved-slippage"),
        valGrossTurnover: document.getElementById("val-gross-turnover"),
        valSavedTurnover: document.getElementById("val-saved-turnover"),
        valNetTurnover: document.getElementById("val-net-turnover"),

        // Orders Outputs
        btnDownloadCsv: document.getElementById("btn-download-csv"),
        ticketSummaryText: document.getElementById("ticket-summary-text"),
        tbodyOrders: document.getElementById("tbody-orders"),

        // Console
        cardConsole: document.getElementById("card-console"),
        consoleToggle: document.getElementById("console-toggle"),
        consoleBody: document.getElementById("console-body"),
        consoleOutput: document.getElementById("console-output"),
        consoleStatus: document.getElementById("console-status"),

        // Mobile
        mobileTabs: document.getElementById("mobile-tabs"),
        mBtnRunHealth: document.getElementById("m-btn-run-health"),
        mBtnRunDeploy: document.getElementById("m-btn-run-deploy"),
        mBtnSaveHoldings: document.getElementById("m-btn-save-holdings"),

        // Modals
        modalSettings: document.getElementById("modal-settings"),
        btnCloseSettings: document.getElementById("btn-close-settings"),
        btnSaveSettings: document.getElementById("btn-save-settings"),
        modalSaveUniverse: document.getElementById("modal-save-universe"),
        btnCloseUnivModal: document.getElementById("btn-close-universe-modal"),
        btnConfirmSaveUniv: document.getElementById("btn-confirm-save-universe"),
        inputCustomUnivName: document.getElementById("input-custom-universe-name"),
        inputCustomUnivDesc: document.getElementById("input-custom-universe-desc"),
        previewCustomSymbols: document.getElementById("preview-custom-symbols"),

        // Multi-Strategy Modals
        modalMatrixConfig: document.getElementById("modal-matrix-config"),
        btnCloseMatrixModal: document.getElementById("btn-close-matrix-modal"),
        inputMatrixPreset: document.getElementById("input-matrix-preset"),
        containerStrategyWeights: document.getElementById("container-strategy-weights"),
        btnSaveMatrixConfig: document.getElementById("btn-save-matrix-config"),

        modalSubLedgers: document.getElementById("modal-sub-ledgers"),
        btnCloseSubLedgersModal: document.getElementById("btn-close-subledgers-modal"),
        btnCloseSubLedgersFooter: document.getElementById("btn-close-subledgers-footer"),
        containerSubLedgersContent: document.getElementById("container-subledgers-content"),

        // Order Detail Modal Elements
        modalOrderDetail: document.getElementById("modal-order-detail"),
        btnCloseOrderDetailModal: document.getElementById("btn-close-order-detail-modal"),
        btnCloseOrderDetailFooter: document.getElementById("btn-close-order-detail-footer"),
        modalOrderSymbol: document.getElementById("modal-order-symbol"),
        modalSummaryReason: document.getElementById("modal-summary-reason"),
        modalStrategyVersion: document.getElementById("modal-strategy-version"),
        modalDimensionSignals: document.getElementById("modal-dimension-signals"),
        modalRiskChecks: document.getElementById("modal-risk-checks"),
        modalLotRounding: document.getElementById("modal-lot-rounding"),

        // Void Ticket Symbol Modal Elements (VT4)
        modalVoidTicket: document.getElementById("modal-void-ticket"),
        voidTicketSummary: document.getElementById("void-ticket-summary"),
        voidTicketReason: document.getElementById("void-ticket-reason"),
        voidTicketNote: document.getElementById("void-ticket-note"),
        btnCloseVoidTicketModal: document.getElementById("btn-close-void-ticket-modal"),
        btnCancelVoidTicket: document.getElementById("btn-cancel-void-ticket"),
        btnConfirmVoidTicket: document.getElementById("btn-confirm-void-ticket"),

        // Running overlay & toast
        loadingOverlay: document.getElementById("loading-overlay"),
        loadingTitle: document.getElementById("loading-title"),
        loadingDetail: document.getElementById("loading-detail"),
        toastNotification: document.getElementById("toast-notification"),
    };

    // -------------------------------------------------------------------------
    // Toast & Running Indicator Helpers
    // -------------------------------------------------------------------------
    function showToast(msg, type = "success", duration = 4000) {
        if (!el.toastNotification) return;
        el.toastNotification.textContent = msg;
        el.toastNotification.className = `toast-notification active toast-${type}`;
        setTimeout(() => {
            el.toastNotification.classList.remove("active");
        }, duration);
    }

    let runningRestoreHandlers = [];

    function setRunningIndicator(isRunning, actionText = "", activeBtn = null) {
        const runButtons = [
            el.btnRunHealth, el.btnRunDeploy, el.btnRunAll,
            el.mBtnRunHealth, el.mBtnRunDeploy
        ].filter(Boolean);

        if (isRunning) {
            runButtons.forEach(btn => {
                const origHtml = btn.innerHTML;
                btn.disabled = true;
                runningRestoreHandlers.push(() => {
                    btn.disabled = false;
                    btn.innerHTML = origHtml;
                });
            });

            if (activeBtn) {
                activeBtn.innerHTML = '<span class="spinner-sm"></span> 运行中...';
            }

            if (el.loadingOverlay) {
                el.loadingOverlay.classList.add("active");
                if (el.loadingTitle) el.loadingTitle.textContent = "⏳ 正在执行实盘运算与风控门禁...";
                if (el.loadingDetail) el.loadingDetail.textContent = actionText;
            }

            setConsoleStatus("运行中 (Running)...", true);
            if (el.consoleBody) el.consoleBody.style.display = "block";
        } else {
            while (runningRestoreHandlers.length > 0) {
                const restore = runningRestoreHandlers.pop();
                try { restore(); } catch (e) {}
            }
            if (el.loadingOverlay) {
                el.loadingOverlay.classList.remove("active");
            }
            setConsoleStatus("就绪 (Idle)", false);
        }
    }

    // -------------------------------------------------------------------------
    // Session State Management (localStorage)
    // -------------------------------------------------------------------------
    const SESSION_KEYS = {
        OP_MODE: "livetrading_session_op_mode",
        MATRIX_ID: "livetrading_session_matrix_id",
        STRAT_KEY: "livetrading_session_strat_key",
        STRAT_VAL: "livetrading_session_strat_val",
        UNIV_KEY: "livetrading_session_univ_key",
        UNIV_VAL: "livetrading_session_univ_val",
        CUSTOM_SYMBOLS: "livetrading_session_custom_symbols",
        DATA_PROVIDER: "livetrading_session_data_provider",
    };

    function applyModeUI(mode) {
        state.mode = mode;
        if (mode === "multi") {
            if (el.ctrlMultiMatrix) el.ctrlMultiMatrix.style.display = "";
            if (el.ctrlSingleStrategy) el.ctrlSingleStrategy.style.display = "none";
            if (el.iconRunDeploy) el.iconRunDeploy.textContent = "🔀";
            if (el.labelRunDeploy) el.labelRunDeploy.textContent = "2. 净额调仓";
            if (el.btnRunDeploy) el.btnRunDeploy.title = "运行多策略撮合与净额化调仓指令生成";
            if (el.mBtnRunDeploy) el.mBtnRunDeploy.textContent = "🔀 净额调仓";
        } else {
            if (el.ctrlMultiMatrix) el.ctrlMultiMatrix.style.display = "none";
            if (el.ctrlSingleStrategy) el.ctrlSingleStrategy.style.display = "";
            if (el.iconRunDeploy) el.iconRunDeploy.textContent = "🚀";
            if (el.labelRunDeploy) el.labelRunDeploy.textContent = "2. 生成指令";
            if (el.btnRunDeploy) el.btnRunDeploy.title = "运行单策略实盘调仓指令生成";
            if (el.mBtnRunDeploy) el.mBtnRunDeploy.textContent = "🚀 生成指令";
        }
    }

    function onModeChange() {
        const mode = el.selectMode ? el.selectMode.value : "multi";
        applyModeUI(mode);
        saveSessionState();
        updateScopedHistoryRuns();
        loadLatestRunForCurrentPair(true);
    }

    function populateMultiStrategySelect(configs) {
        if (!el.selectMultiMatrix) return;
        el.selectMultiMatrix.innerHTML = "";
        (configs || []).forEach(cfg => {
            const opt = document.createElement("option");
            opt.value = cfg.matrix_id;
            opt.dataset.matrixId = cfg.matrix_id;
            opt.dataset.matrixName = cfg.name || cfg.matrix_id;
            const star = (cfg.matrix_id === "tri_core_blend") ? "⭐ [推荐] " : "🔀 ";
            opt.textContent = `${star}${cfg.name || cfg.matrix_id}`;
            el.selectMultiMatrix.appendChild(opt);
        });

        // Set default or restore
        const savedMatrixId = localStorage.getItem(SESSION_KEYS.MATRIX_ID) || "tri_core_blend";
        if (savedMatrixId) {
            for (let i = 0; i < el.selectMultiMatrix.options.length; i++) {
                if (el.selectMultiMatrix.options[i].value === savedMatrixId) {
                    el.selectMultiMatrix.selectedIndex = i;
                    state.selectedMatrixId = savedMatrixId;
                    break;
                }
            }
        }
    }

    async function onMatrixChange() {
        if (el.selectMultiMatrix) {
            state.selectedMatrixId = el.selectMultiMatrix.value;
            try {
                localStorage.setItem(SESSION_KEYS.MATRIX_ID, state.selectedMatrixId);
            } catch (e) {}
        }
        saveSessionState();
        await updateScopedHistoryRuns();
        await loadLatestRunForCurrentPair(true);
    }

    function getActiveKeys() {
        let stratKey = "";
        let stratName = "";
        let stratVal = "";

        if (state.mode === "multi") {
            const matrixOpt = el.selectMultiMatrix ? el.selectMultiMatrix.selectedOptions[0] : null;
            stratKey = matrixOpt ? matrixOpt.value : (state.selectedMatrixId || "tri_core_blend");
            stratName = matrixOpt ? (matrixOpt.dataset.matrixName || matrixOpt.textContent) : "多策略协同矩阵";
            stratVal = stratKey;
        } else {
            const stratOpt = el.selectStrategy ? el.selectStrategy.selectedOptions[0] : null;
            stratKey = stratOpt?.dataset.strategyKey || "";
            stratName = stratOpt?.dataset.strategyName || stratOpt?.textContent || "";
            stratVal = stratOpt?.value || "";
        }

        let univKey = "";
        let univName = "";
        let univVal = "";
        const univOpt = el.selectUniverse ? el.selectUniverse.selectedOptions[0] : null;
        univVal = univOpt?.value || "";

        if (univVal === "__CUSTOM__") {
            const customText = el.textCustomSymbols ? el.textCustomSymbols.value.trim() : "";
            const syms = customText ? customText.split(/[\s,;\n]+/).filter(s => s && s.trim()) : [];
            univKey = syms.length > 0 ? `custom_${syms.length}_symbols` : "";
            univName = syms.length > 0 ? `自定义标的池 (${syms.length} 只标的)` : "";
        } else if (univOpt) {
            univKey = univOpt.dataset.universeKey || "";
            univName = univOpt.textContent || "";
        }

        return {
            stratKey,
            stratName,
            stratVal,
            univKey,
            univName,
            univVal,
            isBothSelected: Boolean(stratKey && univKey),
        };
    }

    function saveSessionState() {
        const keys = getActiveKeys();
        try {
            localStorage.setItem(SESSION_KEYS.OP_MODE, state.mode);
            if (state.selectedMatrixId) {
                localStorage.setItem(SESSION_KEYS.MATRIX_ID, state.selectedMatrixId);
            }
            if (keys.stratKey) {
                localStorage.setItem(SESSION_KEYS.STRAT_KEY, keys.stratKey);
                localStorage.setItem(SESSION_KEYS.STRAT_VAL, keys.stratVal);
            }
            if (keys.univVal) {
                localStorage.setItem(SESSION_KEYS.UNIV_VAL, keys.univVal);
                localStorage.setItem(SESSION_KEYS.UNIV_KEY, keys.univKey);
            }
            if (keys.univVal === "__CUSTOM__" && el.textCustomSymbols) {
                localStorage.setItem(SESSION_KEYS.CUSTOM_SYMBOLS, el.textCustomSymbols.value);
            }
            if (el.selectProvider && el.selectProvider.value) {
                localStorage.setItem(SESSION_KEYS.DATA_PROVIDER, el.selectProvider.value);
            }
        } catch (e) {
            console.warn("Could not save session state to localStorage:", e);
        }
    }

    function restoreSessionState() {
        try {
            // (LVCASH, 2026-11-18) A restored session must NEVER resurrect a cash leg: the
            // value is not persisted at all (see `saveSessionState`), and the date that
            // follows may have no archive for the round it belonged to.  Clearing it here
            // makes that explicit rather than relying on the initial `state` literal.
            state.authoritativeCash = null;
            const savedMode = localStorage.getItem(SESSION_KEYS.OP_MODE);
            if (savedMode && (savedMode === "multi" || savedMode === "single")) {
                state.mode = savedMode;
                if (el.selectMode) el.selectMode.value = savedMode;
                applyModeUI(savedMode);
            } else {
                applyModeUI("multi");
            }

            const savedMatrixId = localStorage.getItem(SESSION_KEYS.MATRIX_ID);
            if (savedMatrixId && el.selectMultiMatrix) {
                for (let i = 0; i < el.selectMultiMatrix.options.length; i++) {
                    if (el.selectMultiMatrix.options[i].value === savedMatrixId) {
                        el.selectMultiMatrix.selectedIndex = i;
                        state.selectedMatrixId = savedMatrixId;
                        break;
                    }
                }
            }

            const savedStratVal = localStorage.getItem(SESSION_KEYS.STRAT_VAL);
            const savedStratKey = localStorage.getItem(SESSION_KEYS.STRAT_KEY);
            let stratMatched = false;
            if (savedStratVal || savedStratKey) {
                for (let i = 0; i < el.selectStrategy.options.length; i++) {
                    const opt = el.selectStrategy.options[i];
                    if (opt.value === savedStratVal || (savedStratKey && opt.dataset.strategyKey === savedStratKey)) {
                        el.selectStrategy.selectedIndex = i;
                        stratMatched = true;
                        break;
                    }
                }
            }
            if (!stratMatched) {
                const targetKey = (state.config && state.config.default_strategy_key) || "chan_four_state_blend";
                for (let i = 0; i < el.selectStrategy.options.length; i++) {
                    const opt = el.selectStrategy.options[i];
                    if (opt.dataset.strategyKey === targetKey || opt.value.includes(targetKey)) {
                        el.selectStrategy.selectedIndex = i;
                        break;
                    }
                }
            }

            const savedUnivVal = localStorage.getItem(SESSION_KEYS.UNIV_VAL);
            const savedUnivKey = localStorage.getItem(SESSION_KEYS.UNIV_KEY);
            if (savedUnivVal || savedUnivKey) {
                for (let i = 0; i < el.selectUniverse.options.length; i++) {
                    const opt = el.selectUniverse.options[i];
                    if (opt.value === savedUnivVal || (savedUnivKey && opt.dataset.universeKey === savedUnivKey)) {
                        el.selectUniverse.selectedIndex = i;
                        if (opt.value === "__CUSTOM__") {
                            const syms = localStorage.getItem(SESSION_KEYS.CUSTOM_SYMBOLS) || "";
                            el.textCustomSymbols.value = syms;
                            onCustomSymbolsInput();
                        } else {
                            onUniverseChange(false);
                        }
                        break;
                    }
                }
            }

            const savedProvider = localStorage.getItem(SESSION_KEYS.DATA_PROVIDER);
            if (savedProvider && savedProvider !== "synthetic" && el.selectProvider) {
                for (let i = 0; i < el.selectProvider.options.length; i++) {
                    if (el.selectProvider.options[i].value === savedProvider) {
                        el.selectProvider.selectedIndex = i;
                        break;
                    }
                }
            }
        } catch (e) {
            console.warn("Could not restore session state from localStorage:", e);
        }
    }

    function renderRunBundle(bundle) {
        if (!bundle) return;
        state.activeVoidedTicket = bundle.voided_ticket || null;
        state.activeRunInstance = bundle.instance || null;
        state.activeRunMatrixId = bundle.matrix_id || (bundle.summary && bundle.summary.matrix_id) || null;
        if (bundle.health_report) {
            renderHealthReport(bundle.health_report);
        }
        if (bundle.trading_ticket) {
            state.activeTicket = bundle.trading_ticket;
            renderTradingTicket(bundle.trading_ticket, state.activeVoidedTicket);
            el.btnDownloadCsv.disabled = false;
        }
        if (bundle.friction_savings) {
            state.activeFrictionSavings = bundle.friction_savings;
            renderFrictionSavings(bundle.friction_savings);
        } else {
            state.activeFrictionSavings = null;
            if (el.cardFriction) el.cardFriction.style.display = "none";
        }
        if (bundle.sub_ledgers) {
            state.activeSubLedgers = bundle.sub_ledgers;
        }

        const priceMap = bundle.prices ? { ...bundle.prices } : {};
        if (bundle.trading_ticket && Array.isArray(bundle.trading_ticket)) {
            bundle.trading_ticket.forEach(t => {
                if (t.symbol && t.price !== undefined && t.price !== null) {
                    const p = parseFloat(t.price);
                    if (p > 0) priceMap[t.symbol.toUpperCase()] = p;
                }
            });
        }
        if (bundle.health_report?.market_macro?.leaders) {
            bundle.health_report.market_macro.leaders.forEach(l => {
                if (l.symbol && l.last_price && priceMap[l.symbol.toUpperCase()] === undefined) {
                    const p = parseFloat(l.last_price);
                    if (p > 0) priceMap[l.symbol.toUpperCase()] = p;
                }
            });
        }

        const runProvider = bundle.summary?.data_provider || bundle.data_provider;
        // Archived runs persist the mark's provenance in `summary.json`; show it when the
        // operator loads that day, so a past override cannot be read as a computed NAV.
        if (bundle.summary && bundle.summary.nav_source) {
            renderNavProvenance(bundle.summary);
        }
        // (P1-3) Cash provenance of the round being displayed, beside the cash box.
        renderCashLastRecord(bundle.summary || null);
        if (runProvider && el.selectProvider) {
            el.selectProvider.value = runProvider;
            saveSessionState();
        }

        if (bundle.account_state) {
            state.accountState = bundle.account_state;
            if (bundle.account_state.peak_nav && el.inputPeakNav) {
                el.inputPeakNav.placeholder = `自动: ¥${bundle.account_state.peak_nav.toLocaleString()}`;
            }
        }
        // (LVCASH, 2026-11-18) Bind the card to this bundle's OWN cash leg and stamp the
        // engine mark into the NAV box BEFORE the table is (re)painted, so `NAV − Σequity`
        // stays a true residual instead of a cross-timebase one.  `applyRunResultTimebase`
        // falls back through `summary.nav_effective[_stage2]` -> `account_state.current_nav`,
        // which is what this block used to write by hand.
        applyRunResultTimebase(bundle);

        if (bundle.holdings && Object.keys(bundle.holdings).length > 0) {
            // (Phase A carry-over) Pass the cached cost map: a bundle repaint without it
            // blanks the 加权成交价 column (the data is only ever in the sidecar).
            renderHoldingsTable(bundle.holdings, priceMap, state.entryPrices || {});
            recalcHoldings();
            fetchQuotesForCurrentHoldings();
        } else {
            recalcHoldings();
        }
    }

    function resetRunDisplaysToAwaiting(reason = "") {
        el.badgeDirective.className = "badge badge-lg badge-neutral";
        el.badgeDirective.textContent = "待运行 (AWAITING)";
        el.mDrawdown.textContent = "--%";
        el.mTier.textContent = "NORMAL";
        el.mTierScale.textContent = "仓位乘数: 100%";
        el.mBreadth.textContent = "--%";
        el.mThrust.textContent = "--%";
        el.mVol.textContent = "--%";
        el.mVolScale.textContent = "Barroso缩放: 1.00x";
        el.directiveTitle.textContent = "尚未执行健康检查";
        el.directiveDesc.textContent = reason || "点击上方「1. 健康门禁」评估账户回撤梯级、连续冷却状态与市场宽度。";

        state.activeFrictionSavings = null;
        state.activeSubLedgers = null;
        if (el.cardFriction) el.cardFriction.style.display = "none";

        el.tbodyOrders.innerHTML = '<tr><td colspan="14" class="text-center text-muted">暂无调仓指令</td></tr>';
        el.ticketSummaryText.textContent = reason || (state.mode === "multi" ? "尚未生成多策略净额调仓指令。请点击上方「2. 净额调仓」按最新行情计算。" : "尚未生成调仓指令。请点击上方「2. 生成指令」按最新行情计算。");
        el.btnDownloadCsv.disabled = true;
    }

    async function loadLatestRunForCurrentPair(silent = false) {
        const keys = getActiveKeys();
        if (!keys.isBothSelected) {
            resetRunDisplaysToAwaiting("请先选择策略与标的池以查看运行结果。");
            return null;
        }

        try {
            const res = await fetch(`/api/runs/latest?strategy=${encodeURIComponent(keys.stratKey)}&universe=${encodeURIComponent(keys.univKey)}`, { cache: "no-store" });
            if (res.ok) {
                const bundle = await res.json();
                // (2026-12-01) Seed the operator costs BEFORE the bundle repaints the table:
                // `renderRunBundle` paints with `state.entryPrices`, and a first-screen load
                // may never have called `loadHoldings`, which is where that cache used to be
                // filled.  Without this the 加权成交价 column came up empty on a fresh page.
                await syncEntryPricesForPanel(bundle.date || el.inputDate?.value || state.currentDate);
                renderRunBundle(bundle);
                if (bundle.date) {
                    el.inputDate.value = bundle.date;
                    if (el.ticketSummaryText) {
                        el.ticketSummaryText.textContent = `[展示 ${bundle.date} 最新运算结果] ` + el.ticketSummaryText.textContent;
                    }
                }
                if (!silent) {
                    logConsole(`[SESSION] 已恢复上次会话: 策略「${keys.stratName}」| 标的池「${keys.univName}」，已呈现最新运行结果 (${bundle.date})`);
                }
                return bundle;
            } else {
                resetRunDisplaysToAwaiting(`当前策略「${keys.stratName}」与标的池「${keys.univName}」暂无历史运行记录。点击上方「1. 健康门禁」或「2. 生成指令」开始计算。`);
                return null;
            }
        } catch (err) {
            console.warn("Could not load latest run:", err);
            return null;
        }
    }

    async function updateScopedHistoryRuns() {
        const keys = getActiveKeys();
        if (!keys.isBothSelected) {
            el.selectHistoryDate.innerHTML = '<option value="">-- 请先选择策略与标的池以查看归档 --</option>';
            el.selectHistoryDate.disabled = true;
            el.btnLoadDate.disabled = true;
            state.historyRuns = [];
            return [];
        }

        try {
            // (L2.62) `latest_only=true`: a session may own several instance dirs
            // (`<date>/`, `<date>/090000/`, ...). The history dropdown picks a DATE, so it
            // must see one entry per date -- otherwise a same-day rerun would duplicate the
            // option (same `value`) and silently hide which round is being restored.
            const res = await fetch(`/api/runs?strategy=${encodeURIComponent(keys.stratKey)}&universe=${encodeURIComponent(keys.univKey)}&require_both=true&latest_only=true`, { cache: "no-store" });
            const runs = await res.json();
            state.historyRuns = runs || [];

            el.selectHistoryDate.innerHTML = "";
            if (!runs || runs.length === 0) {
                el.selectHistoryDate.innerHTML = '<option value="">-- 该策略与标的池暂无历史归档 --</option>';
                el.selectHistoryDate.disabled = true;
                el.btnLoadDate.disabled = true;
            } else {
                const defaultOpt = document.createElement("option");
                defaultOpt.value = "";
                defaultOpt.textContent = `-- 选择该策略与标的池的历史归档 (${runs.length}条记录) --`;
                el.selectHistoryDate.appendChild(defaultOpt);

                runs.forEach(r => {
                    const opt = document.createElement("option");
                    opt.value = r.date;
                    // (L2.62) `instance` is empty for a session's flat/first run and
                    // `HHMMSS` for later same-day rounds; show it only when present.
                    const round = r.instance ? ` @${r.instance}` : "";
                    opt.textContent = `${r.date}${round} | ${r.directive} (${r.trade_count} 笔交易) | ${r.tier}`;
                    el.selectHistoryDate.appendChild(opt);
                });
                el.selectHistoryDate.disabled = false;
                el.btnLoadDate.disabled = false;
            }
            return runs;
        } catch (err) {
            logConsole(`[WARN] 获取历史归档列表失败: ${err}`);
            return [];
        }
    }

    async function onStrategyChange() {
        saveSessionState();
        await updateScopedHistoryRuns();
        await loadLatestRunForCurrentPair(true);
    }

    async function handleDateSelected(targetDate, updateUrl = true) {
        if (!targetDate) return null;
        state.currentDate = targetDate;
        if (el.inputDate) el.inputDate.value = targetDate;
        // (LVCASH, 2026-11-18) A date change invalidates the cash binding unconditionally:
        // whatever round was bound before belonged to another valuation date.  Every loader
        // below re-binds it when (and only when) it finds an archive for THIS date.  The
        // operator's typed `#input-cash` is deliberately NOT cleared here: their entry is
        // their own input, it is simply read at precedence 2 (and labelled `operator_input`
        // by the card) instead of being silently overwritten or credited to this date's run.
        state.authoritativeCash = null;

        const keys = getActiveKeys();

        if (updateUrl) {
            const url = new URL(window.location.href);
            url.searchParams.set("date", targetDate);
            if (keys.stratKey) url.searchParams.set("strategy", keys.stratKey);
            if (keys.univKey) url.searchParams.set("universe", keys.univKey);
            window.history.replaceState({}, document.title, url.toString());
        }
        saveSessionState();

        if (!keys.isBothSelected) {
            await loadHoldings(targetDate);
            await loadAccountState(targetDate);
            recalcHoldings();
            return null;
        }

        // 1. Try to load exact historical run bundle for targetDate
        try {
            const res = await fetch(`/api/runs/${encodeURIComponent(keys.stratKey)}/${encodeURIComponent(keys.univKey)}/${encodeURIComponent(targetDate)}`, { cache: "no-store" });
            if (res.ok) {
                const bundle = await res.json();
                const hasHealth = !!bundle.health_report;
                const hasTicket = bundle.has_csv || (bundle.trading_ticket && bundle.trading_ticket.length > 0);
                if (hasHealth || hasTicket) {
                    state.isHistoricalView = true;
                    // (2026-12-01) Costs BEFORE the paint: see `syncEntryPricesForPanel`.
                    await syncEntryPricesForPanel(targetDate);
                    renderRunBundle(bundle);
                    if (el.selectHistoryDate) {
                        el.selectHistoryDate.value = targetDate;
                    }
                    logConsole(`[ARCHIVE] 成功加载 ${targetDate} 实盘运行快照 (含持仓、状态与工单)`);
                    showToast(`✅ 已刷新并呈现 ${targetDate} 最新实盘运算结果！`, "success");
                    return bundle;
                }
            }
        } catch (err) {
            // Ignore error and proceed to previous run fallback
        }

        // 2. Exact run bundle not available for targetDate:
        // Reset historical view state and reset run displays to awaiting
        state.isHistoricalView = false;
        if (el.selectHistoryDate) {
            el.selectHistoryDate.value = "";
        }
        resetRunDisplaysToAwaiting(`基准日 ${targetDate} 暂无历史运行归档。可点击上方「1. 健康门禁」或「2. 生成指令」按此基准日计算。`);

        // Load account info and holdings from previous available date run data
        try {
            const prevRes = await fetch(`/api/runs/previous?date=${encodeURIComponent(targetDate)}&strategy=${encodeURIComponent(keys.stratKey)}&universe=${encodeURIComponent(keys.univKey)}`, { cache: "no-store" });
            if (prevRes.ok) {
                const prevData = await prevRes.json();
                if (prevData.has_previous) {
                    const prevDate = prevData.previous_date;
                    // Load account state FIRST so nav is available for holdings recalc
                    state.accountState = prevData.account_state || {};
                    if (prevData.account_state) {
                        if (prevData.account_state.peak_nav && el.inputPeakNav) {
                            el.inputPeakNav.placeholder = `自动: ¥${prevData.account_state.peak_nav.toLocaleString()}`;
                        }
                        // Programmatic write (never an operator edit): the guard inside
                        // `setNavInputValue` keeps it from clearing the cash binding.
                        setNavInputValue(prevData.account_state.current_nav);
                    }

                    // (LVCASH, 2026-11-18) NO cash binding on this path.  The book below is
                    // the PREVIOUS round's, re-priced at today's quotes, while any cash we
                    // could carry is LAST-SETTLED.  Using it here would silently present a
                    // mixed-timebase number as this round's cash, so the card falls back to
                    // the derived residual -- and the "上次录入" strip names the round the
                    // cash actually came from, so the page says which number is which.
                    state.authoritativeCash = null;
                    renderCashLastRecord(prevData.bundle?.summary || null);

                    // Load holdings
                    state.holdings = prevData.holdings || {};
                    // (2026-12-01) The first screen of a fresh day lands HERE (today's dated
                    // dir does not exist yet).  The previous round's book is re-painted, so the
                    // operator's cost basis must be re-seeded first -- otherwise the table is
                    // painted with `{}` and the 加权成交价 column comes up empty although the
                    // backend can serve the inherited basis for `targetDate`.
                    await syncEntryPricesForPanel(targetDate);
                    const priceMap = prevData.prices ? { ...prevData.prices } : {};
                    if (prevData.bundle?.trading_ticket) {
                        prevData.bundle.trading_ticket.forEach(t => {
                            if (t.symbol && t.price) priceMap[t.symbol.toUpperCase()] = parseFloat(t.price);
                        });
                    }
                    // (Phase A carry-over) Same rule: the previous round's book is re-painted
                    // with the costs already fetched for the panel.
                    renderHoldingsTable(state.holdings, priceMap, state.entryPrices || {});
                    recalcHoldings();
                    fetchQuotesForCurrentHoldings();

                    const symCount = Object.keys(state.holdings).filter(k => k !== "BIL" && k !== "CASH").length;
                    logConsole(`[SESSION] 基准日 ${targetDate} 暂无运行归档，已自动继承前一可用基准日 (${prevDate}) 的账户信息与持仓 (${symCount} 只标的)，就绪待计算。`);
                    showToast(`📅 基准日 ${targetDate} 无运行数据，已载入前一日 (${prevDate}) 账户与持仓`, "info");
                    return null;
                }
            }
        } catch (err) {
            console.warn("Failed to load previous run:", err);
        }

        // 3. Fallback if no previous run data found at all
        await loadAccountState(targetDate);
        await loadHoldings(targetDate);
        recalcHoldings();
        logConsole(`[SESSION] 已切换至基准日 ${targetDate} (该日暂无历史归档，就绪待计算)`);
        showToast(`📅 已切换至基准日 ${targetDate} (该日暂无归档，就绪待计算)`, "info");
        return null;
    }

    async function onTopDateChange() {
        const newDate = el.inputDate.value;
        if (!newDate) return;
        await handleDateSelected(newDate, true);
    }

    // -------------------------------------------------------------------------
    // Initialization
    // -------------------------------------------------------------------------
    async function init() {
        bindEvents();
        await loadConfig();
        restoreSessionState();

        // Check if redirected/refreshed with specific URL query parameters
        const urlParams = new URLSearchParams(window.location.search);
        const qMode = urlParams.get("mode");
        if (qMode && (qMode === "multi" || qMode === "single")) {
            applyModeUI(qMode);
            if (el.selectMode) el.selectMode.value = qMode;
        }

        const qMatrix = urlParams.get("matrix");
        if (qMatrix && el.selectMultiMatrix) {
            for (let i = 0; i < el.selectMultiMatrix.options.length; i++) {
                const opt = el.selectMultiMatrix.options[i];
                if (opt.value === qMatrix) {
                    el.selectMultiMatrix.selectedIndex = i;
                    state.selectedMatrixId = qMatrix;
                    break;
                }
            }
        }

        const qStrat = urlParams.get("strategy");
        const qUniv = urlParams.get("universe");
        const qDate = urlParams.get("date");
        const qTab = urlParams.get("tab");

        // Prioritize URL strategy/universe if present
        if (qStrat) {
            for (let i = 0; i < el.selectStrategy.options.length; i++) {
                const opt = el.selectStrategy.options[i];
                if (opt.value === qStrat || opt.dataset.strategyKey === qStrat) {
                    el.selectStrategy.selectedIndex = i;
                    break;
                }
            }
        }
        if (qUniv) {
            for (let i = 0; i < el.selectUniverse.options.length; i++) {
                const opt = el.selectUniverse.options[i];
                if (opt.value === qUniv || opt.dataset.universeKey === qUniv) {
                    el.selectUniverse.selectedIndex = i;
                    if (opt.value === "__CUSTOM__") {
                        const syms = localStorage.getItem(SESSION_KEYS.CUSTOM_SYMBOLS) || "";
                        el.textCustomSymbols.value = syms;
                        onCustomSymbolsInput();
                    } else {
                        onUniverseChange(false);
                    }
                    break;
                }
            }
        }

        const qProvider = urlParams.get("provider");
        if (qProvider && el.selectProvider) {
            for (let i = 0; i < el.selectProvider.options.length; i++) {
                if (el.selectProvider.options[i].value === qProvider) {
                    el.selectProvider.selectedIndex = i;
                    saveSessionState();
                    break;
                }
            }
        }

        await updateScopedHistoryRuns();

        const activeDate = qDate || el.inputDate.value || state.currentDate;
        if (activeDate) {
            await handleDateSelected(activeDate, false);
        } else {
            await loadHoldings();
            await loadAccountState();
            await loadLatestRunForCurrentPair(false);
            recalcHoldings();
        }
        updateMobileParamSummary();

        // If on mobile, switch to focused tab; on desktop, keep all four segments visible
        if (window.innerWidth <= 1024) {
            const targetTab = (qTab && qTab !== "all") ? (qTab === "orders" ? "tab-orders" : "tab-health") : "tab-orders";
            handleMobileTabSwitch(targetTab);
            const tabBtn = el.mobileTabs?.querySelector(`[data-tab="${targetTab}"]`);
            if (tabBtn) {
                el.mobileTabs.querySelectorAll(".mobile-tab").forEach(t => t.classList.remove("active"));
                tabBtn.classList.add("active");
            }
        } else {
            showAllFourSegments(false);
        }

        // Smooth scroll to results
        if (qTab) {
            setTimeout(() => {
                const targetEl = (qTab === "orders") ? document.getElementById("card-orders") : document.getElementById("card-health");
                if (targetEl) targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
            }, 300);
        }
    }

    function bindEvents() {
        // Show All 4 Segments (Universe, Holdings, Health, Orders)
        if (el.btnShowAll) el.btnShowAll.addEventListener("click", () => showAllFourSegments(true));

        // Date on top of screen: change triggers page refresh & loading archive data
        if (el.inputDate) {
            el.inputDate.addEventListener("change", onTopDateChange);
            el.inputDate.addEventListener("keydown", (e) => {
                if (e.key === "Enter") {
                    e.preventDefault();
                    onTopDateChange();
                }
            });
            // Open Chrome calendar picker immediately when clicking anywhere on the input
            el.inputDate.addEventListener("click", () => {
                try {
                    if (typeof el.inputDate.showPicker === "function") {
                        el.inputDate.showPicker();
                    }
                } catch (e) {
                    // Ignore if picker already open or browser restriction
                }
            });
        }

        // Mobile Parameter Drawer Toggle
        if (el.btnToggleMobileParams && el.headerControls) {
            el.btnToggleMobileParams.addEventListener("click", () => {
                const isOpen = el.headerControls.classList.toggle("mobile-open");
                const icon = el.btnToggleMobileParams.querySelector(".toggle-icon");
                if (icon) icon.textContent = isOpen ? "▲" : "▾";
            });
        }

        // Mode and Matrix Selection
        if (el.selectMode) el.selectMode.addEventListener("change", () => {
            onModeChange();
            updateMobileParamSummary();
        });
        if (el.selectMultiMatrix) el.selectMultiMatrix.addEventListener("change", () => {
            onMatrixChange();
            updateMobileParamSummary();
        });
        if (el.btnConfigMatrix) el.btnConfigMatrix.addEventListener("click", openMatrixModal);
        if (el.btnCloseMatrixModal) el.btnCloseMatrixModal.addEventListener("click", () => el.modalMatrixConfig.classList.remove("active"));
        if (el.btnSaveMatrixConfig) el.btnSaveMatrixConfig.addEventListener("click", saveMatrixConfig);

        // Sub-Ledgers Modal
        if (el.btnViewSubledgers) el.btnViewSubledgers.addEventListener("click", openSubLedgersModal);
        if (el.btnCloseSubLedgersModal) el.btnCloseSubLedgersModal.addEventListener("click", () => el.modalSubLedgers.classList.remove("active"));
        if (el.btnCloseSubLedgersFooter) el.btnCloseSubLedgersFooter.addEventListener("click", () => el.modalSubLedgers.classList.remove("active"));

        // Order Detail Modal
        if (el.btnCloseOrderDetailModal) el.btnCloseOrderDetailModal.addEventListener("click", () => el.modalOrderDetail && el.modalOrderDetail.classList.remove("active"));
        if (el.btnCloseOrderDetailFooter) el.btnCloseOrderDetailFooter.addEventListener("click", () => el.modalOrderDetail && el.modalOrderDetail.classList.remove("active"));
        if (el.modalOrderDetail) el.modalOrderDetail.addEventListener("click", (e) => { if (e.target === el.modalOrderDetail) el.modalOrderDetail.classList.remove("active"); });

        // Void Ticket Symbol Modal (VT4)
        if (el.btnCloseVoidTicketModal) el.btnCloseVoidTicketModal.addEventListener("click", closeVoidTicketModal);
        if (el.btnCancelVoidTicket) el.btnCancelVoidTicket.addEventListener("click", closeVoidTicketModal);
        if (el.modalVoidTicket) el.modalVoidTicket.addEventListener("click", (e) => { if (e.target === el.modalVoidTicket) closeVoidTicketModal(); });
        if (el.btnConfirmVoidTicket) el.btnConfirmVoidTicket.addEventListener("click", submitVoidTicketSymbol);

        // Strategy, Universe & Data Provider Change
        el.selectStrategy.addEventListener("change", () => {
            onStrategyChange();
            updateMobileParamSummary();
        });
        el.selectUniverse.addEventListener("change", () => onUniverseChange(true));
        el.textCustomSymbols.addEventListener("input", onCustomSymbolsInput);
        if (el.selectProvider) {
            el.selectProvider.addEventListener("change", () => {
                saveSessionState();
                fetchQuotesForCurrentHoldings();
            });
        }

        // Run Actions
        el.btnRunHealth.addEventListener("click", () => runHealthCheck(el.btnRunHealth));
        el.btnRunDeploy.addEventListener("click", () => handleDeployAction(el.btnRunDeploy));
        el.btnRunAll.addEventListener("click", () => runFullWorkflow(el.btnRunAll));

        if (el.mBtnRunHealth) el.mBtnRunHealth.addEventListener("click", () => runHealthCheck(el.mBtnRunHealth));
        if (el.mBtnRunDeploy) el.mBtnRunDeploy.addEventListener("click", () => handleDeployAction(el.mBtnRunDeploy));
        if (el.mBtnSaveHoldings) el.mBtnSaveHoldings.addEventListener("click", () => saveHoldings());

        // Custom Universe Modal
        el.btnSaveCustomUniverse.addEventListener("click", openSaveUniverseModal);
        el.btnConfirmSaveUniv.addEventListener("click", confirmSaveUniverse);
        el.btnCloseUnivModal.addEventListener("click", () => el.modalSaveUniverse.classList.remove("active"));

        // Holdings
        el.btnAddHolding.addEventListener("click", () => addHoldingRow("", 0, null));
        el.btnSaveHoldings.addEventListener("click", () => saveHoldings());
        // (ITEM 1, 2026-10-30) Track operator AUTHORSHIP of the holdings table.  Anything the
        // operator types/changes here marks the book as edited; a render from a bundle clears
        // the flag again (see `renderHoldingsTable`).  Delegated on the <tbody> so the flag
        // survives row add/delete without touching each row's listeners.
        if (el.tbodyHoldings) {
            const onHoldingsTableInput = (ev) => {
                const target = ev && ev.target;
                if (target && target.classList && target.classList.contains("holding-entry-price")) {
                    state.entryPricesDirty = true;
                    return;
                }
                state.holdingsEdited = true;
            };
            el.tbodyHoldings.addEventListener("input", onHoldingsTableInput);
            el.tbodyHoldings.addEventListener("change", onHoldingsTableInput);
        }
        el.inputValue.addEventListener("input", () => {
            // (LVCASH) Only a REAL keystroke lands here (programmatic `.value =` fires no
            // `input` event).  The operator is previewing a hypothetical NAV, so the run's
            // own cash leg no longer describes the number in the box: drop it explicitly
            // (never rely on truthiness) and let the derived residual take over.
            if (!state.isProgrammaticNavWrite) {
                state.authoritativeCash = null;
            }
            recalcHoldings();
            updateMobileParamSummary();
        });

        // (LVCASH, 2026-11-18) `#input-cash` mirrors the NAV box, symmetrically: a real
        // operator entry is an explicit assertion about THIS account, so it must take effect
        // immediately instead of being outranked by precedence-1 run cash (which would make
        // the field inert once a round is displayed).  Clearing the binding makes
        // `resolveDisplayedCash` read the typed value at precedence 2 and label it
        // `operator_input`; blanking the field hands the card back to the derived residual.
        // `getCashInput()` is untouched: blank still means `null` (never `0`) for the backend.
        if (el.inputCash) {
            el.inputCash.addEventListener("input", () => {
                if (!state.isProgrammaticNavWrite) {
                    state.authoritativeCash = null;
                }
                recalcHoldings();
            });
        }

        // History
        el.btnLoadDate.addEventListener("click", onLoadDateClicked);
        el.btnTodayView.addEventListener("click", () => showAllFourSegments(true));
        el.selectHistoryDate.addEventListener("change", onLoadDateClicked);

        // Orders
        el.btnDownloadCsv.addEventListener("click", downloadTicketCsv);

        // Console Drawer Toggle
        if (el.consoleToggle) {
            el.consoleToggle.addEventListener("click", () => {
                const isCollapsed = el.cardConsole ? el.cardConsole.classList.toggle("collapsed") : false;
                if (el.consoleStatus) {
                    el.consoleStatus.textContent = isCollapsed ? "就绪 (Idle) ▾" : "就绪 (Idle) ▴";
                }
            });
        }

        // Settings Modal
        el.btnSettings.addEventListener("click", openSettingsModal);
        el.btnCloseSettings.addEventListener("click", () => el.modalSettings.classList.remove("active"));
        el.btnSaveSettings.addEventListener("click", saveSettings);

        // Mobile Tabs
        if (el.mobileTabs) {
            el.mobileTabs.querySelectorAll(".mobile-tab").forEach(tab => {
                tab.addEventListener("click", () => {
                    el.mobileTabs.querySelectorAll(".mobile-tab").forEach(t => t.classList.remove("active"));
                    tab.classList.add("active");
                    const tabId = tab.dataset.tab;
                    handleMobileTabSwitch(tabId);
                });
            });
        }
    }

    function updateMobileParamSummary() {
        if (!el.mParamSummary) return;
        const mode = el.selectMode ? (el.selectMode.value === "multi" ? "🔀 多策略" : "🔹 单策略") : "";
        const date = el.inputDate ? el.inputDate.value : "";
        const navVal = parseFloat(el.inputValue?.value) || 100000;
        const navK = navVal >= 10000 ? `${(navVal / 10000).toFixed(0)}万` : `${(navVal / 1000).toFixed(0)}k`;
        el.mParamSummary.textContent = `${mode} · ${date || "今日"} · ${navK}`;
    }

    // -------------------------------------------------------------------------
    // API & Data Loaders
    // -------------------------------------------------------------------------
    async function loadConfig() {
        try {
            const res = await fetch("/api/config");
            const data = await res.json();
            state.config = data;

            // Populate Multi-Strategy Presets
            state.multiConfigs = data.multi_strategy_presets || [];
            populateMultiStrategySelect(state.multiConfigs);

            // Populate Strategies: SHOW ONLY STRATEGY NAME, NOT FILE NAME!
            el.selectStrategy.innerHTML = "";
            (data.strategies || []).forEach(st => {
                const opt = document.createElement("option");
                opt.value = st.rel_path || st.path;
                opt.dataset.strategyKey = st.strategy_key || "";
                opt.dataset.strategyName = st.strategy_name || st.name;
                const star = (st.strategy_key === "chan_four_state_blend") ? "⭐ [推荐] " : (st.is_blend ? "🔹 " : "");
                opt.textContent = `${star}${st.strategy_name || st.name}`;
                el.selectStrategy.appendChild(opt);
            });

            // Set default date
            if (data.default_date && !el.inputDate.value) {
                el.inputDate.value = data.default_date;
                state.currentDate = data.default_date;
            }

            // Set default NAV
            if (data.default_portfolio_value) {
                el.inputValue.value = data.default_portfolio_value;
            }

            // Set default data provider: if saved in localStorage and is not stale 'synthetic', use it; else use settings default
            const savedProvider = localStorage.getItem(SESSION_KEYS.DATA_PROVIDER);
            const serverDefaultProvider = (data.settings && data.settings.default_data_provider) || "marketdb";
            if (el.selectProvider) {
                if (savedProvider && savedProvider !== "synthetic") {
                    el.selectProvider.value = savedProvider;
                } else {
                    el.selectProvider.value = serverDefaultProvider;
                    localStorage.setItem(SESSION_KEYS.DATA_PROVIDER, serverDefaultProvider);
                }
            }

            // Populate Universes
            populateUniverseSelect(data.universes || []);
        } catch (err) {
            logConsole(`[ERROR] 加载配置失败: ${err}`);
        }
    }

    function populateUniverseSelect(universes) {
        el.selectUniverse.innerHTML = "";

        // Custom Entry Option
        const optCustom = document.createElement("option");
        optCustom.value = "__CUSTOM__";
        optCustom.dataset.universeKey = "";
        optCustom.textContent = "✏️ 自定义输入标的代码 (Custom Symbols)";
        el.selectUniverse.appendChild(optCustom);

        universes.forEach(u => {
            const opt = document.createElement("option");
            opt.value = u.path || u.name;
            opt.textContent = `${u.name} [${u.count}只标的]`;
            opt.dataset.symbols = JSON.stringify(u.symbols || []);
            opt.dataset.type = u.type;
            opt.dataset.universeKey = u.universe_key || "";
            if (u.rel_path) opt.dataset.relPath = u.rel_path;
            el.selectUniverse.appendChild(opt);
        });

        // Default to first preset if available
        const firstPreset = universes.find(u => u.type === "preset");
        if (firstPreset) {
            el.selectUniverse.value = firstPreset.path || firstPreset.name;
            onUniverseChange(false);
        }
    }

    function onUniverseChange(isUserAction = true) {
        const selected = el.selectUniverse.selectedOptions[0];
        if (!selected) return;

        if (selected.value === "__CUSTOM__") {
            el.textCustomSymbols.value = "";
            el.badgeUniverseCount.textContent = "0 标的";
        } else {
            try {
                const syms = JSON.parse(selected.dataset.symbols || "[]");
                el.textCustomSymbols.value = syms.join(", ");
                el.badgeUniverseCount.textContent = `${syms.length} 标的`;
            } catch (e) {
                el.textCustomSymbols.value = "";
            }
        }

        if (isUserAction) {
            saveSessionState();
            updateScopedHistoryRuns();
            loadLatestRunForCurrentPair(true);
        }
    }

    function onCustomSymbolsInput() {
        const raw = el.textCustomSymbols.value;
        const syms = raw.split(/[\s,;\n]+/).filter(s => s && s.trim());
        el.badgeUniverseCount.textContent = `${syms.length} 标的`;
        saveSessionState();
        updateScopedHistoryRuns();
        loadLatestRunForCurrentPair(true);
    }

    // -------------------------------------------------------------------------
    // Holdings Interactive Manager
    // -------------------------------------------------------------------------
    /**
     * Label the holdings table as carrying the TICKET'S PLANNED book.
     *
     * WHY (defect fixed 2026-10-27): this app has NO broker fill-receipt channel --
     * nothing ever reports `fill_price` / `filled_shares`. Before this change a page
     * left open across days kept its pre-trade table after a deploy, so the NEXT day's
     * deploy submitted the previous round's pre-trade holdings (10-27/holdings.json was
     * byte-identical to 10-22/post_holdings.json). The table is now refreshed from the
     * ticket's planned book -- and says so, because "planned" must never read as "filled".
     */
    function showHoldingsPlanNotice(meta = {}) {
        if (!el.planNotice) return;
        const datePart = meta.date ? `（基准日 ${meta.date}）` : "";
        const strictPart = meta.fromPreviousRun ? "内容取自上一运行归档中的票后计划持仓" : "内容取自本次票面 target_shares";
        el.planNotice.textContent = `⚠️ 以下为本次票面计划持仓${datePart}，请对照券商实际持仓核实/编辑后再提交下一轮。`
            + `系统未收到任何成交回执，无法确认真实成交（${strictPart}）。`;
        el.planNotice.style.display = "block";
    }

    function clearHoldingsPlanNotice() {
        if (!el.planNotice) return;
        el.planNotice.style.display = "none";
        el.planNotice.textContent = "";
    }

    /**
     * Show the deploy-time "input vs previous round's planned book" mismatch.
     *
     * Advisory text only: the backend cannot tell a stale table from a deliberate
     * post-partial-fill correction, so this prompts a manual check instead of asking the
     * user to trust a number the system has no receipt for.
     */
    function renderHoldingsInputAlert(check) {
        if (!el.holdingsInputAlert) return;
        const mismatched = (check && check.mismatched) ? check.mismatched : {};
        const syms = Object.keys(mismatched);
        if (syms.length === 0) {
            el.holdingsInputAlert.style.display = "none";
            el.holdingsInputAlert.textContent = "";
            return;
        }
        const fmt = (v) => (typeof v === "number" ? (Number.isInteger(v) ? String(v) : v.toFixed(2)) : String(v));
        const preview = syms.slice(0, 5).map(sym => {
            const row = mismatched[sym] || {};
            const delta = Number(row.delta) >= 0 ? `+${fmt(row.delta)}` : fmt(row.delta);
            return `${sym} 输入 ${fmt(row.input)} / 上轮票面 ${fmt(row.prev_post)} (差 ${delta})`;
        }).join("；");
        const more = syms.length > 5 ? ` …等共 ${syms.length} 只` : "";
        const strictNote = check.strict ? " 【严格模式已启用：下次不一致将直接拒绝部署】" : "";
        el.holdingsInputAlert.textContent = `⚠️ 当前输入与上一轮票面计划持仓不一致`
            + `（${check.n_mismatched}/${check.n_symbols} 只，可能未更新为成交后持仓）：${preview}${more}。`
            + `请先按券商实际持仓核对（或直接编辑左侧表格）再生成工单。本提示仅为比对结果，不代表成交失败。${strictNote}`;
        el.holdingsInputAlert.style.display = "block";
    }

    /**
     * Show where the NAV used by this deploy came from.
     *
     * The share counts / weights in the ticket are sized off this number, so it must never
     * be implicit:
     *   - `computed`       engine mark (`shares x raw_close x factor_ratio`, dividend-inclusive);
     *   - `override`       the operator pinned the NAV by hand -> RED banner, with the drift
     *                      against the engine's own computation when it was available;
     *   - `fallback_input` engine failed AND `LIVETRADING_ALLOW_NAV_FALLBACK=1` degraded to
     *                      the form value -> also RED, and it means the mark was NOT verified.
     * `cash_source` distinguishes an operator-entered cash balance from the BIL/511880
     * fallback, because those two produce the same NAV number for different reasons.
     */
    function renderNavProvenance(data) {
        if (!el.navProvenance) return;
        if (!data || data.nav_source === undefined || data.nav_source === null) {
            el.navProvenance.style.display = "none";
            el.navProvenance.textContent = "";
            el.navProvenance.classList.remove("nav-override");
            return;
        }
        const source = String(data.nav_source);
        const fmtMoney = (v) => (typeof v === "number" && isFinite(v)
            ? `¥${v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
            : "--");
        const effective = (typeof data.nav_effective === "number") ? data.nav_effective : null;
        const computed = (typeof data.nav_computed === "number") ? data.nav_computed : null;

        const sourceLabel = {
            computed: "引擎计算 (含息净值)",
            override: "人工覆盖净值",
            fallback_input: "回退表单值 (引擎估值失败)",
            restated: "归档重述净值",
        }[source] || source;
        const cashLabel = {
            explicit: "手工填写",
            bil_fallback: "BIL/511880 市值",
            missing: "无法确定",
        }[data.cash_source] || (data.cash_source || "--");
        const cashLabelDeploy = {
            explicit: "手工填写",
            bil_fallback: "BIL/511880 市值",
            missing: "无法确定",
        }[data.cash_source_stage2] || (data.cash_source_stage2 || "--");

        // (review MINOR 2, 2026-11-18) GATE vs DEPLOY legs are both legitimate and they
        // legitimately differ on a round with real BUY/SELL rows: `summary.json`'s bare keys
        // are the Stage-1 gate snapshot (pre-trade book), the `*_stage2` keys are Stage 2's own
        // mark (post-trade book). The cash card reads the deploy leg, so printing only the gate
        // figure here left the same screen showing two unexplained cash numbers. Show BOTH,
        // distinctly labelled, whenever they differ; keep the single-figure wording otherwise.
        const cashGate = (typeof data.cash === "number" && isFinite(data.cash)) ? data.cash : null;
        const cashDeploy = (typeof data.cash_stage2 === "number" && isFinite(data.cash_stage2)) ? data.cash_stage2 : null;
        const navDeploy = (typeof data.nav_effective_stage2 === "number" && isFinite(data.nav_effective_stage2))
            ? data.nav_effective_stage2
            : null;
        const stagesDiffer = (a, b) => (a !== null && b !== null && Math.abs(a - b) > 0.005);
        const cashDual = stagesDiffer(cashGate, cashDeploy);
        const navDual = stagesDiffer(effective, navDeploy);

        const parts = [`本次部署净值来源：${sourceLabel}（nav_source=${source}）`];
        parts.push(`生效净值${navDual ? "(门禁/盘前)" : ""} ${fmtMoney(effective)}`);
        if (navDual) parts.push(`部署净值(盘后) ${fmtMoney(navDeploy)}`);
        if (computed !== null) parts.push(`引擎计算值 ${fmtMoney(computed)}`);
        if (cashDual) {
            parts.push(`现金(门禁/盘前) ${fmtMoney(cashGate)}（${cashLabel}）`);
            parts.push(`现金(部署/盘后) ${fmtMoney(cashDeploy)}（${cashLabelDeploy}）`);
        } else {
            parts.push(`现金 ${fmtMoney(cashGate !== null ? cashGate : cashDeploy)}`
                + `（${cashGate !== null ? cashLabel : cashLabelDeploy}）`);
        }
        // A missing position-open date means the mark is a LOWER BOUND (raw price, no
        // dividends). Say it here too: `anchor_inflation_ratio` is then 1.0, which would
        // otherwise read as "this name pays no dividend".
        const anchorMissing = data.anchor_source === null || data.anchor_source === undefined;
        if (anchorMissing) parts.push("无建仓日 → 按裸价下限估值（不含建仓以来股息）");

        let text = "🧮 " + parts.join(" | ");

        if (source === "override") {
            let drift = "";
            if (computed !== null && computed !== 0 && effective !== null) {
                const diff = effective - computed;
                drift = `；差异 ${diff >= 0 ? "+" : ""}${diff.toLocaleString(undefined, { maximumFractionDigits: 2 })}`
                    + `（${(diff / computed * 100).toFixed(2)}%）`;
            }
            text = `⚠️ 本次为人工覆盖净值：未采用引擎计算结果，工单股数/权重均按人工值 ${fmtMoney(effective)} 计算`
                + `${drift}。`;
            el.navProvenance.classList.add("nav-override");
        } else if (source === "fallback_input") {
            text = "⚠️ 本次净值回退为表单值：引擎估值失败（详见下方警告），本工单未经含息净值校验。";
            el.navProvenance.classList.add("nav-override");
        } else {
            el.navProvenance.classList.remove("nav-override");
        }

        const warnings = Array.isArray(data.nav_warnings) ? data.nav_warnings : [];
        if (warnings.length > 0) {
            const head = warnings.slice(0, 3).join("；");
            const more = warnings.length > 3 ? ` …等 ${warnings.length} 条` : "";
            text += `\n估值告警 ${warnings.length} 条：${head}${more}`;
        }

        el.navProvenance.textContent = text;
        el.navProvenance.style.display = "block";
        if (warnings.length > 0) {
            logConsole(`[NAV] ${sourceLabel} | ${parts.slice(1).join(" | ")}\n${warnings.join("\n")}`);
        }
    }

    /**
     * (P1-3, 2026-11-12) "上次录入：<时间> / 来源：<source>" beside the cash box.
     *
     * Read from whichever round the page is SHOWING: `summary.json` on load (the archived
     * round) or a run response's top-level scalars right after a run. The two field
     * families exist because a round publishes the gate mark and Stage 2's own mark side by
     * side (`*_stage2`); Stage 2's is the one describing what the operator just entered,
     * so it wins when present.
     *
     * Absent keys (any archive written before P1-3) hide the line entirely: "not recorded"
     * must never be rendered as a timestamp, and the box must not imply a provenance the
     * archive does not have.
     */
    const CASH_AS_OF_SOURCE_LABEL = {
        operator_form: "手工填写",
        operator_override: "人工覆盖净值",
        archive_residual: "上一轮归档残差",
        missing: "未录入（由引擎自行估值）",
    };

    function renderCashLastRecord(src) {
        if (!el.cashLastRecord) return;
        const hide = () => {
            el.cashLastRecord.style.display = "none";
            el.cashLastRecord.textContent = "";
        };
        if (!src || typeof src !== "object") { hide(); return; }
        const at = src.cash_as_of_input_at_stage2 ?? src.cash_as_of_input_at ?? null;
        const source = src.cash_as_of_source_stage2 ?? src.cash_as_of_source ?? null;
        if (!at && !source) { hide(); return; }
        const sourceLabel = CASH_AS_OF_SOURCE_LABEL[source] || (source || "--");
        const atLabel = at
            ? String(at).replace("T", " ").replace(/\.\d+/, "").replace(/\+00:00$/, " UTC")
            : "--";
        let text = `上次录入：${atLabel} / 来源：${sourceLabel}`;
        const warn = src.cash_as_of_warning_stage2 ?? src.cash_as_of_warning ?? null;
        if (warn === "identical_to_previous_round_residual") {
            text += "（现金与上一轮归档残差数值相同：仅告警，请确认这不是沿用的旧值）";
        }
        el.cashLastRecord.textContent = "💵 " + text;
        el.cashLastRecord.style.display = "block";
    }

    /**
     * Fetch the operator 加权成交价 map from `GET /api/holdings` for the panel.
     *
     * (Phase A carry-over, 2026-11-30) Returns `{ entryPrices, sourceDate }` on a 2xx
     * response -- `entryPrices` may legitimately be `{}` (this session has no operator cost
     * basis), and `sourceDate` is the day the winning sidecar was written on (`null` when the
     * server did not attach one).  Returns `null` when the request itself failed, so callers
     * can keep whatever they already had instead of blanking the column.
     *
     * `entry_prices_source_date` is split out exactly like `entry_prices`: neither key is a
     * holding symbol, and both would otherwise be painted as one.
     */
    async function fetchEntryPricesForPanel(dateStr) {
        const targetDate = dateStr || el.inputDate?.value || state.currentDate;
        const keys = getActiveKeys();
        const params = new URLSearchParams();
        if (targetDate) params.append("date", targetDate);
        if (keys.stratKey) params.append("strategy", keys.stratKey);
        if (keys.univKey) params.append("universe", keys.univKey);
        let url = "/api/holdings";
        if (params.toString()) url += `?${params.toString()}`;
        try {
            const res = await fetch(url, { cache: "no-store" });
            if (!res.ok) return null;
            const payload = await res.json();
            const entryPrices = {};
            let sourceDate = null;
            let source = null;
            Object.entries(payload || {}).forEach(([key, value]) => {
                if (key === "entry_prices" && value && typeof value === "object") {
                    Object.assign(entryPrices, value);
                } else if (key === "entry_prices_source_date" && typeof value === "string") {
                    sourceDate = value;
                } else if (key === "entry_cost_basis_source" && typeof value === "string") {
                    // (2026-12-01) WHICH mechanism produced the basis: `prior_state` (inherited
                    // from the previous round -- an unchanged basis), `sidecar_backfill` (the
                    // bounded last resort) or absent (this session's own operator save).
                    source = value;
                }
            });
            return { entryPrices, sourceDate, source };
        } catch (err) {
            console.warn("读取 /api/holdings 加权成交价失败（保留内存缓存，不清空该列）:", err);
            return null;
        }
    }

    /**
     * Seed `state.entryPrices` from the server BEFORE a repaint, and remember the provenance.
     *
     * (2026-12-01) WHY: the first screen of the day usually has NO archive for the selected
     * date, so `handleDateSelected` takes the `/api/runs/previous` carry-over path and paints
     * the book directly.  That path never called `loadHoldings`, so `state.entryPrices` was
     * `{}` and the 加权成交价 column came up empty even though the backend could serve the
     * inherited cost.  Seeding here (rather than only inside `loadHoldings`) makes every
     * repaint site paint the same numbers.
     *
     * A failed request keeps whatever is cached: a blank column reads as "never filled in".
     */
    async function syncEntryPricesForPanel(dateStr) {
        const payload = await fetchEntryPricesForPanel(dateStr);
        if (!payload) return null;
        state.entryPrices = payload.entryPrices;
        state.entryPricesSourceDate = payload.sourceDate;
        state.entryCostBasisSource = payload.source;
        if (payload.sourceDate) {
            const requestedDate = dateStr || el.inputDate?.value || state.currentDate;
            const carried = payload.sourceDate !== requestedDate;
            logConsole(`[HOLDINGS] 加权成交价来源日 ${payload.sourceDate}`
                + (payload.source ? `（来源: ${payload.source}）` : "")
                + (carried ? `（沿用自 ${payload.sourceDate} 的录入，非 ${requestedDate} 当天填写）` : "（当天录入）"));
        }
        return payload;
    }

    /**
     * Re-render the holdings table from a deploy response.
     *
     * Source priority:
     *   1. `data.holdings_plan` -- the PLANNED post-ticket book the backend derives from
     *      the ticket's `target_shares` (`post_holdings_from_ticket`);
     *   2. `GET /api/runs/previous` -- the previous run's post-ticket holdings (that
     *      endpoint returns `extract_post_run_holdings`, i.e. also a planned book);
     *   3. nothing: keep the table EXACTLY as-is and warn. Never clear it, and never fall
     *      back to `data.holdings`, which is the PRE-trade book this deploy was computed
     *      from -- re-rendering that would preserve the very staleness being fixed.
     */
    async function refreshHoldingsAfterDeploy(data, keys) {
        let plan = (data && data.holdings_plan && typeof data.holdings_plan === "object") ? data.holdings_plan : null;
        let fromPreviousRun = false;

        if (!plan || Object.keys(plan).length === 0) {
            try {
                const qs = new URLSearchParams({
                    date: (data && data.date) || state.currentDate || "",
                    strategy: (keys && keys.stratKey) || "",
                    universe: (keys && keys.univKey) || "",
                });
                const res = await fetch(`/api/runs/previous?${qs.toString()}`, { cache: "no-store" });
                if (res.ok) {
                    const prev = await res.json();
                    if (prev && prev.holdings && typeof prev.holdings === "object" && Object.keys(prev.holdings).length > 0) {
                        plan = prev.holdings;
                        fromPreviousRun = true;
                    }
                }
            } catch (err) {
                console.warn("部署后读取 /api/runs/previous 持仓失败:", err);
            }
        }

        if (!plan || Object.keys(plan).length === 0) {
            console.warn("部署返回体无 holdings_plan，且 /api/runs/previous 也无持仓 —— 保持当前持仓表格不动。");
            // The round DID complete and carries a fresh engine mark, so refresh the NAV leg
            // anyway (the two legs stop drifting).  (review MINOR 1) The cash binding is
            // DROPPED here: the table was not repainted from this round's book, so keeping the
            // previous round's cash would print it against THIS round's NAV (an all-cash
            // account would show the old cash instead of ~`nav`).  Derived residual against
            // the new NAV is the coherent answer.
            state.authoritativeCash = null;
            const unboundNav = pickRoundMark(data).nav;
            if (unboundNav !== null) {
                setNavInputValue(unboundNav);
                recalcHoldings();
                // (review MINOR B, 2026-11-18) This branch REFUSES to repaint the table, so the
                // residual it now shows mixes the fresh NAV with the previous round's (or an
                // operator-edited) book.  Disclose instead of compute: keep the number and the
                // `derived_residual` source, and say plainly that it is not this round's cash.
                // `recalcHoldings` repaints the tooltip, so this must come AFTER it; the
                // `dataset` marker survives later repaints and is what a human/test can read.
                if (el.valHoldingsCash) {
                    el.valHoldingsCash.dataset.cashNote = "no_holdings_plan";
                    el.valHoldingsCash.title = "本轮未返回持仓计划，表格保持上一轮；"
                        + "现金为净值减当前表格市值的推导残差（非本轮实测）";
                }
            }
            return;
        }

        // (LVCASH, 2026-11-18) Bind the displayed book to THIS round's own timebase before it
        // is painted: the card's cash becomes the round's measured leg and `#input-portfolio-value`
        // becomes the engine mark the book was priced against.  Doing it earlier (or not at all)
        // is exactly what printed 67,946.52 instead of 69,033.52 on the 2026-11-18 round.
        applyRunResultTimebase(data);
        state.holdings = plan;
        // (Phase A carry-over, 2026-11-30) Re-read the operator 加权成交价 from the SERVER and
        // repaint with it, BEFORE the plan notice is re-shown (`renderHoldingsTable` clears
        // that notice).  A repaint that forgets the third argument blanks the cost column even
        // though no data was lost -- and this is the exact path that did it (the deploy response
        // carries a plan, not the sidecar's costs).
        //
        // On a network failure `fetchEntryPricesForPanel` returns null and we keep
        // `state.entryPrices`: clearing the column would read as "no cost basis was ever
        // entered", which is precisely the false state this fix removes.
        const entryPricePayload = await fetchEntryPricesForPanel(
            (data && data.date) || state.currentDate
        );
        if (entryPricePayload) {
            state.entryPrices = entryPricePayload.entryPrices;
            state.entryPricesSourceDate = entryPricePayload.sourceDate;
            if (entryPricePayload.sourceDate) {
                // Disclose a CARRIED basis: the number was entered on an earlier day (a deploy
                // never writes `operator_holdings.json`), so it must not look like today's input.
                const requestedDate = (data && data.date) || state.currentDate;
                const carried = entryPricePayload.sourceDate !== requestedDate;
                logConsole(`[HOLDINGS] 加权成交价来源日 ${entryPricePayload.sourceDate}`
                    + (carried ? `（沿用自 ${entryPricePayload.sourceDate} 的录入，非 ${requestedDate} 当天填写）` : "（当天录入）"));
            }
        }
        renderHoldingsTable(state.holdings, {}, state.entryPrices || {});
        recalcHoldings();
        fetchQuotesForCurrentHoldings();
        showHoldingsPlanNotice({
            date: (data && data.date) || state.currentDate,
            fromPreviousRun,
        });
        logConsole(`[HOLDINGS] 已按${fromPreviousRun ? "上一运行归档的票后计划" : "本次票面计划"}刷新持仓表格`
            + `（${Object.keys(plan).length} 项）—— 该表为计划持仓，非成交回执。`);
    }

    function renderHoldingsTable(holdingsMap, priceMap = {}, entryPrices = {}) {
        // Any generic render means the table no longer necessarily holds the ticket's
        // planned book (archive view / API reload / manual save), so the provenance banner
        // is dropped here; `refreshHoldingsAfterDeploy` re-shows it right after rendering.
        clearHoldingsPlanNotice();
        // (ITEM 1, 2026-10-30) A render REPLACES the operator's text with the archive's book,
        // so whatever they had typed is gone: the table is authoritative-from-the-bundle
        // again, which is exactly what "not edited" means.  Every deploy path therefore sends
        // `current_holdings: null` until the operator touches the table.
        state.holdingsEdited = false;
        state.entryPricesDirty = false;
        el.tbodyHoldings.innerHTML = "";
        const keys = Object.keys(holdingsMap).filter(k => k !== "BIL" && k !== "CASH");

        if (keys.length === 0) {
            addHoldingRow("", 0, null, null);
            return;
        }

        keys.forEach(sym => {
            const val = holdingsMap[sym];
            const price = priceMap[sym.toUpperCase()] !== undefined ? priceMap[sym.toUpperCase()] : (priceMap[sym] !== undefined ? priceMap[sym] : null);
            // (Phase A) 加权成交价 ONLY from the operator sidecar.  A symbol with no entry
            // stays blank on purpose: `account_state.entry_prices` is the engine's rolling
            // REFERENCE, and pre-filling it here would disguise a guess as a fill.
            const entryPrice = entryPrices[sym] ?? entryPrices[sym.toUpperCase()] ?? null;
            if (typeof val === "number") {
                if (val <= 1.0 && !Number.isInteger(val)) {
                    addHoldingRow(sym, null, val, price, entryPrice);
                } else {
                    addHoldingRow(sym, parseInt(val), null, price, entryPrice);
                }
            } else if (val && typeof val === "object") {
                const p = price !== null ? price : (val.price || null);
                addHoldingRow(sym, val.shares || 0, val.weight || null, p, entryPrice);
            }
        });
    }

    function addHoldingRow(symbol = "", shares = 0, weight = null, price = null, entryPrice = null) {
        const tr = document.createElement("tr");

        const tdSym = document.createElement("td");
        const inSym = document.createElement("input");
        inSym.type = "text";
        inSym.className = "form-input form-input-sm holding-sym";
        inSym.value = symbol;
        inSym.placeholder = "如: 600519.SH";
        inSym.addEventListener("input", () => {
            recalcHoldings();
            debounceFetchQuotes();
        });
        tdSym.setAttribute("data-label", "标的代码");
        tdSym.appendChild(inSym);

        const tdShares = document.createElement("td");
        const inShares = document.createElement("input");
        inShares.type = "number";
        inShares.className = "form-input form-input-sm holding-shares";
        inShares.value = (shares !== null && shares > 0) ? shares : "";
        inShares.placeholder = "股数";
        inShares.addEventListener("input", recalcHoldings);
        tdShares.setAttribute("data-label", "持仓股数");
        tdShares.appendChild(inShares);

        const tdWeight = document.createElement("td");
        const inWeight = document.createElement("input");
        inWeight.type = "number";
        inWeight.className = "form-input form-input-sm holding-weight";
        inWeight.value = (weight !== null) ? (weight * 100).toFixed(1) : "";
        inWeight.placeholder = "%";
        inWeight.step = "0.1";
        inWeight.addEventListener("input", recalcHoldings);
        tdWeight.setAttribute("data-label", "目标权重");
        tdWeight.appendChild(inWeight);

        const tdPrice = document.createElement("td");
        tdPrice.className = "holding-price text-muted font-mono";
        if (price !== null && !isNaN(price) && Number(price) > 0) {
            tdPrice.textContent = `¥${Number(price).toFixed(2)}`;
            tdPrice.dataset.price = Number(price);
        } else {
            tdPrice.textContent = "--";
            tdPrice.dataset.price = "";
        }
        tdPrice.setAttribute("data-label", "参考价格");

        // (Phase A) 加权成交价 -- the operator's hand-maintained weighted cost.  Blank means
        // "not provided" (the engine falls back to its own reference price); 0 is never
        // written here, so an empty cell stays distinguishable from a real cost of zero.
        const tdEntry = document.createElement("td");
        const inEntry = document.createElement("input");
        inEntry.type = "number";
        inEntry.step = "0.01";
        inEntry.min = "0";
        inEntry.className = "form-input form-input-sm holding-entry-price";
        inEntry.placeholder = "加权成交价";
        inEntry.title = "加权成交价（元/股）：由操作员手工维护，加仓后请手工更新；"
            + "留空表示未提供，系统将沿用参考价（可能偏差较大）。";
        inEntry.value = (entryPrice !== null && entryPrice !== undefined
            && !isNaN(Number(entryPrice)) && Number(entryPrice) > 0) ? entryPrice : "";
        tdEntry.setAttribute("data-label", "加权成交价");
        tdEntry.appendChild(inEntry);

        const tdVal = document.createElement("td");
        tdVal.className = "holding-val font-mono";
        tdVal.textContent = "¥0.00";
        tdVal.setAttribute("data-label", "持仓市值");

        const tdAction = document.createElement("td");
        tdAction.className = "col-action text-center";
        tdAction.setAttribute("data-label", "操作");

        const btnDel = document.createElement("button");
        btnDel.type = "button";
        btnDel.className = "btn-del-holding";
        btnDel.innerHTML = "🗑️";
        btnDel.title = "删除此行持仓";
        btnDel.setAttribute("aria-label", "删除此行持仓");
        btnDel.addEventListener("click", () => {
            tr.remove();
            // (ITEM 1, 2026-10-30) Deleting a row is a human edit of the book even though it
            // fires no `input`/`change` event: without this the operator's removal would be
            // discarded (the deploy would send `current_holdings: null`) rather than asserted.
            state.holdingsEdited = true;
            recalcHoldings();
            if (el.tbodyHoldings.querySelectorAll("tr").length === 0) {
                addHoldingRow("", 0, null, null);
            }
        });
        tdAction.appendChild(btnDel);

        tr.appendChild(tdSym);
        tr.appendChild(tdShares);
        tr.appendChild(tdWeight);
        tr.appendChild(tdPrice);
        tr.appendChild(tdEntry);
        tr.appendChild(tdVal);
        tr.appendChild(tdAction);

        el.tbodyHoldings.appendChild(tr);
        recalcHoldings();
        checkHoldingsTableColumnAlignment();
    }

    // (CACHE, 2026-12-01) "new app.js + old index.html" pair guard.  A mixed static pair is
    // what put the weighted-cost input under the 市值 header: the row grew a cell the stale
    // <thead> does not describe.  index.html now version-stamps its js/css (`?v=20261201a`)
    // and is served `Cache-Control: no-store`, but a browser can still hold a stale copy, so
    // say it out loud.  READ-ONLY on purpose: this never repairs the DOM, it only points the
    // operator at Ctrl+Shift+R.
    let holdingsColumnMismatchWarned = false;
    function checkHoldingsTableColumnAlignment() {
        if (holdingsColumnMismatchWarned) return;
        const table = document.getElementById("table-holdings");
        if (!table || !el.tbodyHoldings) return;
        const thCount = table.querySelectorAll("thead th").length;
        if (thCount === 0) return;
        const rows = el.tbodyHoldings.querySelectorAll("tr");
        for (const r of rows) {
            const tdCount = r.querySelectorAll("td").length;
            if (tdCount === 0 || tdCount === thCount) continue;
            holdingsColumnMismatchWarned = true;
            console.warn(
                `[HOLDINGS] 持仓表格列数不一致：表头 ${thCount} 列，数据行 ${tdCount} 列 —— `
                + "静态资源版本不一致（app.js 与 index.html 不是同一版本），"
                + "请强制刷新（Ctrl+Shift+R）后重试。"
            );
            return;
        }
    }

    // -- (fix 1, 2026-10-30) an EMPTY book is never "confirmed all-cash" by accident -----
    // `getHoldingsFromTable()` returns `{}` for a table with no positive row (a page whose
    // table never rendered, an operator who cleared it, a first-ever deploy).  The server
    // cannot tell that apart from "the account really is all in cash", and an empty book
    // makes the engine emit a SELL for every symbol -- a full liquidation (same class of
    // failure as the 2026-10-30 wrong-book incident).  So the operator has to say it out
    // loud, per submit, and only then do we forward `confirm_empty_book: true`.
    //   returns null  -> book is not empty, nothing to confirm (request stays byte-identical)
    //   returns true  -> operator accepted "treat the account as fully in cash"
    //   returns false -> operator cancelled: the caller MUST abort and send nothing
    function confirmEmptyBookIfNeeded(holdings) {
        if (holdings && Object.keys(holdings).length > 0) return null;
        return window.confirm(
            "持仓表是空的。\n\n" +
            "空持仓簿会被理解为「整个账户已全部转为现金」，" +
            "本次部署将对当前持有的每一个标的生成卖出工单（等同于整仓清仓）。\n\n" +
            "・如果确实要全部空仓，选「确定」继续（会向前端/服务端显式确认 confirm_empty_book）；\n" +
            "・如果只是还没录入真实持仓，选「取消」，先在持仓表里填写持股与现金再部署。"
        );
    }

    // Explicit abort banner for the cancelled case: nothing was submitted, nothing was
    // archived, and no ticket exists -- say so instead of leaving a silent no-op.
    function abortEmptyBookDeploy(label) {
        const msg = `已取消${label}：持仓表为空且未确认「全部空仓」，未生成任何工单。`;
        logConsole(`[ABORT] ${msg}`);
        showToast(`已取消：空持仓表需要确认才会按「全部空仓」部署`, "error");
    }

    function getHoldingsFromTable() {
        const rows = el.tbodyHoldings.querySelectorAll("tr");
        const holdings = {};
        rows.forEach(r => {
            const sym = r.querySelector(".holding-sym")?.value.trim().toUpperCase();
            if (!sym) return;
            const sharesVal = parseFloat(r.querySelector(".holding-shares")?.value);
            const weightVal = parseFloat(r.querySelector(".holding-weight")?.value);

            if (!isNaN(sharesVal) && sharesVal > 0) {
                holdings[sym] = sharesVal;
            } else if (!isNaN(weightVal) && weightVal > 0) {
                holdings[sym] = weightVal / 100.0;
            }
        });
        return holdings;
    }

    // (Phase A) 加权成交价 submitted with the book.  Only symbols with a POSITIVE value are
    // sent, and an all-blank column sends NO key at all -- so an ordinary save keeps its
    // pre-Phase-A payload and the sidecar stays byte-comparable to an old one.  Never
    // defaulted to 0: blank means "the operator did not provide a cost", not "cost is zero".
    function getEntryPricesFromTable() {
        const rows = el.tbodyHoldings.querySelectorAll("tr");
        const entryPrices = {};
        rows.forEach(r => {
            const sym = r.querySelector(".holding-sym")?.value.trim().toUpperCase();
            if (!sym) return;
            const raw = String(r.querySelector(".holding-entry-price")?.value ?? "").trim();
            if (raw === "") return;
            const val = parseFloat(raw);
            if (!isNaN(val) && isFinite(val) && val > 0) {
                entryPrices[sym] = val;
            }
        });
        return entryPrices;
    }

    // Cash balance for the dividend-aware NAV engine. Blank means "let the engine value the
    // parked-cash holding (BIL / 511880)" -- NOT zero, and NOT "infer from NAV - equity".
    // Sending 0 would silently understate NAV, so an empty field must stay `null`.
    function getCashInput() {
        if (!el.inputCash) return null;
        const raw = String(el.inputCash.value ?? "").trim();
        if (raw === "") return null;
        const val = parseFloat(raw);
        if (isNaN(val) || val < 0) return null;
        return val;
    }

    function getNavOverrideInput() {
        return !!(el.inputNavOverride && el.inputNavOverride.checked);
    }

    // (Phase B, 2026-11-30; default ON since `BASE_VERSION 3.0.0`, 2026-12-08) Stage-2 cost
    // anchor: `true` -> the backend appends `--use-operator-cost-basis`. The operator's
    // weighted fill price is a MANDATORY model input now (the strategy engine refuses to
    // derive a stop anchor from a close nobody paid), so the checkbox ships CHECKED and
    // DISABLED and a missing element reads as `true` too -- a payload can never be the thing
    // that silently drops the cost basis. `false` would only reproduce the legacy argv; the
    // child uses the cost basis regardless.
    function getOperatorCostBasisInput() {
        if (!el.inputUseOperatorCostBasis) return true;
        return !!el.inputUseOperatorCostBasis.checked;
    }

    // (P1-1, 2026-11-12) Optional override of the children's 20:00 5m-publication default.
    // Blank -> `null` -> the backend does NOT append `--intraday-publish-after`, so the argv
    // stays exactly what it was before this field existed. A malformed value is NOT
    // silently dropped: the route answers 400 with the reason and the run does not start.
    function getIntradayPublishAfterInput() {
        if (!el.inputIntradayPublishAfter) return null;
        const raw = String(el.inputIntradayPublishAfter.value ?? "").trim();
        if (raw === "") return null;
        return raw;
    }

    // -------------------------------------------------------------------------
    // (LVCASH, 2026-11-18) Cash card: ONE precedence, ONE engine-mark write-back.
    //
    // The summary card's cash used to be `NAV箱 − Σ持仓市值` unconditionally.  Both legs are
    // refreshed at different moments: the table is repainted from a round's planned book
    // (re-priced) by `refreshHoldingsAfterDeploy`, while the NAV box still held whatever the
    // operator typed BEFORE that round.  On the 2026-11-18 round that printed 67,946.52
    // (197,652.52 − 129,706.00) while the engine's own numbers were NAV 198,739.52, equity
    // 129,706.00, cash 69,033.52 -- off by exactly 1,087.00, and contradicting the
    // NAV-provenance strip on the same screen which already showed 69,033.52.
    //
    // So: (1) the displayed round's OWN cash leg, used directly; (2) an explicit
    // `#input-cash` entry; (3) the derived residual, clamped -- now only a preview for a
    // hypothetical NAV or a date with no archive.  The arithmetic itself lives in
    // `static/js/cash_resolve.js` (loaded before this file) so a test can execute the
    // SHIPPED function instead of re-implementing it.
    //
    // OPERATOR EDITS CLEAR THE BINDING -- FOR BOTH FIELDS.  Precedence 1 would otherwise make
    // the operator's own entry inert (type a cash figure and the card keeps printing the
    // run's number), so a REAL keystroke in `#input-portfolio-value` **or** `#input-cash`
    // does `state.authoritativeCash = null` before recomputing: from that moment the box's
    // value wins at precedence 2 (cash) or the residual is derived from the typed NAV (3),
    // and `dataset.cashSource` says which.  Programmatic writes (engine marks) are excluded
    // by `state.isProgrammaticNavWrite`; date switches / `restoreSessionState` /
    // `loadAccountState` clear the binding on their own and deliberately LEAVE the operator's
    // typed `#input-cash` in place -- their input is not destroyed, it is simply still read
    // at precedence 2 and labelled `operator_input`.
    // -------------------------------------------------------------------------
    const CASH_CARD_SOURCE_LABEL = {
        authoritative_run: "本轮运行现金（引擎入账，与净值同一估值日）",
        operator_input: "手工填写的现金余额（表单录入）",
        derived_residual: "推导残差「净值 − 持仓市值」（非本轮入账现金）",
    };

    //: Local alias for the shared finite-number coercion (`null` = absent, never 0).
    function toFiniteNumber(value) {
        if (window.LiveTradingCash && typeof window.LiveTradingCash.toFiniteNumber === "function") {
            return window.LiveTradingCash.toFiniteNumber(value);
        }
        if (value === null || value === undefined) return null;
        if (typeof value === "string" && value.trim() === "") return null;
        const num = typeof value === "number" ? value : parseFloat(value);
        return isFinite(num) ? num : null;
    }

    /**
     * Programmatic write into `#input-portfolio-value` -- the engine mark, never an edit.
     *
     * Returns `true` when the box was written.  The `isProgrammaticNavWrite` flag is
     * belt-and-braces (`.value =` fires no `input` event) but keeps the contract explicit
     * for the `input` listener below, which is what invalidates `state.authoritativeCash`.
     */
    function setNavInputValue(value) {
        const num = toFiniteNumber(value);
        if (num === null || !el.inputValue) return false;
        state.isProgrammaticNavWrite = true;
        try {
            el.inputValue.value = num;
        } finally {
            state.isProgrammaticNavWrite = false;
        }
        return true;
    }

    /**
     * Resolve ONE round's mark as a LOCKSTEP pair: `{nav, cash, stage}`.
     *
     * WHY ONE RESOLVER (review MINOR 3, 2026-11-18): the NAV leg and the cash leg used to be
     * picked by two independent "first finite candidate" scans.  A round with
     * `nav_effective_stage2` but a `null` `cash_stage2` (the engine could not value cash: no
     * BIL/511880 held and the form blank) therefore paired Stage 2's NAV with the Stage-1
     * gate's cash -- a cross-timebase mix, and in the worst case a cash figure LARGER than the
     * NAV it was printed against.  That is the exact bug class this whole change exists to
     * kill, so failover is now lockstep:
     *
     *   (a) `stage2` -- the `*_stage2` pair.  Chosen as soon as a stage-2 NAV exists; its cash
     *       is taken from the SAME stage or is `null`.  It never borrows the gate's leg: the
     *       book on screen is the post-trade book, so the gate's cash belongs to another book.
     *   (b) `gate` -- the unprefixed pair (`nav_effective` / `cash`).  For a Stage-1-only
     *       archive this is the gate snapshot; on a `/api/run-*` response these top-level keys
     *       ARE the deploy values (`RunResponse`, `execution_service` 4689-4697), which is why
     *       the reported round resolves through this branch.  Again same stage or `null`.
     *   (c) `account_state` -- carried `current_nav` / `nav_mtm`, NAV only, `cash = null`.
     *
     * An incomplete pair yields `cash = null` ("unrecorded"), so the card falls through to
     * `derived_residual`, which is self-consistent with the NAV that was just written.  `0` is
     * a legitimate fully-invested balance and stays a pair; a negative cash leg does not.
     */
    function pickRoundMark(src) {
        const NONE = { nav: null, cash: null, stage: null };
        if (!src || typeof src !== "object") return NONE;
        const account = (src.account_state && typeof src.account_state === "object") ? src.account_state : null;
        const summary = (src.summary && typeof src.summary === "object") ? src.summary : null;

        // Top-level key first, then the same key inside `summary` -- never a DIFFERENT stage's.
        // The VALUE and its `cash_source` are read from the SAME carrier: a carrier that states
        // the number must also state where it came from, and a summary-level source must never
        // be attached to a top-level number.
        const readPair = (valueKey, sourceKey) => {
            if (src[valueKey] !== undefined && src[valueKey] !== null) {
                return {
                    value: src[valueKey],
                    source: sourceKey ? src[sourceKey] : null,
                };
            }
            if (summary && summary[valueKey] !== undefined && summary[valueKey] !== null) {
                return {
                    value: summary[valueKey],
                    source: (sourceKey && summary[sourceKey] !== undefined) ? summary[sourceKey] : null,
                };
            }
            return { value: null, source: null };
        };
        const navOf = (key) => {
            const num = toFiniteNumber(readPair(key, null).value);
            return (num !== null && num > 0) ? num : null;
        };
        // (review MINOR A, 2026-11-18) `cash_source === "missing"` means "the engine could not
        // value cash", NOT zero -- the same rule `_cash_residual_from_summary`
        // (`execution_service.py:2706-2708`) enforces, and the reason `compute_nav` can fail
        // closed there. `fail_closed` keeps `missing` from serialising today, but that
        // invariant is implicit, so mirror it: unrecorded -> `null` -> the card derives.
        // Only the matcher's values are trusted (`explicit` / `bil_fallback`); an ABSENT source
        // key keeps the old numeric-only behaviour, and a DIFFERENT stage's source is never
        // consulted (it was never read at all).
        const cashOf = (valueKey, sourceKey) => {
            const pair = readPair(valueKey, sourceKey);
            if (String(pair.source || "") === "missing") return null;
            const num = toFiniteNumber(pair.value);
            return (num !== null && num >= 0) ? num : null;
        };

        // (a) Stage 2's own pair.
        const stage2Nav = navOf("nav_effective_stage2");
        if (stage2Nav !== null) {
            return { nav: stage2Nav, cash: cashOf("cash_stage2", "cash_source_stage2"), stage: "stage2" };
        }
        // (b) Gate snapshot / run-response deploy pair.
        const gateNav = navOf("nav_effective");
        if (gateNav !== null) {
            return { nav: gateNav, cash: cashOf("cash", "cash_source"), stage: "gate" };
        }
        // (c) NAV-only carried account state.
        const carried = [account ? account.current_nav : null, account ? account.nav_mtm : null];
        for (let i = 0; i < carried.length; i++) {
            const num = toFiniteNumber(carried[i]);
            if (num !== null && num > 0) {
                return { nav: num, cash: null, stage: "account_state" };
            }
        }
        return NONE;
    }

    /**
     * Bind a completed run/bundle to the card: its cash leg becomes authoritative AND the
     * NAV box is stamped from the SAME `pickRoundMark` result, so the two visible legs are one
     * snapshot by construction.
     *
     * A round whose pair is incomplete (`cash = null`) CLEARS the binding instead of keeping a
     * previous round's number: that number described another book.
     */
    function applyRunResultTimebase(data) {
        const mark = pickRoundMark(data);
        state.authoritativeCash = mark.cash;
        if (mark.nav !== null) {
            setNavInputValue(mark.nav);
        } else {
            console.warn("[NAV] 本轮结果未携带 nav_effective，净值框保持原值（现金卡片将退回推导残差）。");
        }
        return mark;
    }

    /** Resolve the displayed cash, with a degraded fallback if `cash_resolve.js` is absent. */
    function resolveCashForCard(input) {
        const api = window.LiveTradingCash;
        if (api && typeof api.resolveDisplayedCash === "function") {
            return api.resolveDisplayedCash(input);
        }
        // A cached `index.html` (older than this file) may not load `cash_resolve.js`; the
        // card must still render, so degrade to the historical derived residual.
        const nav = toFiniteNumber(input.nav);
        const navVal = nav === null ? 100000.0 : nav;
        const equity = toFiniteNumber(input.totalEquity);
        const cash = Math.max(0, navVal - (equity === null ? 0.0 : equity));
        return {
            cash: cash,
            cashRatio: navVal > 0 ? (cash / navVal) * 100.0 : 0.0,
            source: "derived_residual",
        };
    }

    function recalcHoldings() {
        const nav = parseFloat(el.inputValue.value) || 100000.0;
        const rows = el.tbodyHoldings.querySelectorAll("tr");
        let totalEquity = 0.0;

        rows.forEach(r => {
            const sharesInput = r.querySelector(".holding-shares");
            const weightInput = r.querySelector(".holding-weight");
            const priceTd = r.querySelector(".holding-price");
            const valTd = r.querySelector(".holding-val");

            const shares = parseFloat(sharesInput?.value);
            const weight = parseFloat(weightInput?.value);
            const price = parseFloat(priceTd?.dataset.price || (priceTd?.textContent ? priceTd.textContent.replace(/[¥,]/g, "") : "0")) || 0.0;

            let rowVal = 0.0;
            if (!isNaN(shares) && shares > 0) {
                if (price > 0) {
                    rowVal = shares * price;
                } else if (!isNaN(weight) && weight > 0) {
                    rowVal = (weight / 100.0) * nav;
                }
                valTd.textContent = `¥${rowVal.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
                valTd.dataset.val = rowVal;
                totalEquity += rowVal;

                if (weightInput && document.activeElement !== weightInput) {
                    const rowWeightPct = nav > 0 ? ((rowVal / nav) * 100.0) : 0.0;
                    weightInput.value = rowWeightPct.toFixed(1);
                }
            } else if (!isNaN(weight) && weight > 0) {
                rowVal = (weight / 100.0) * nav;
                valTd.textContent = `¥${rowVal.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
                valTd.dataset.val = rowVal;
                totalEquity += rowVal;

                if (sharesInput && document.activeElement !== sharesInput && price > 0) {
                    const estShares = Math.floor(rowVal / price / 100) * 100;
                    if (estShares > 0 && !sharesInput.value) {
                        sharesInput.placeholder = `~${estShares}`;
                    }
                }
            } else {
                valTd.textContent = "¥0.00";
                valTd.dataset.val = 0;
                if (weightInput && document.activeElement !== weightInput && (!sharesInput || !sharesInput.value)) {
                    weightInput.value = "";
                }
            }
        });

        // (LVCASH) ONE precedence for the card: the displayed round's own measured cash leg
        // (used directly, never subtracted), then an explicit `#input-cash` entry, then the
        // historical derived residual -- which now only covers a hypothetical NAV preview or
        // a date with no run archive.  See `cash_resolve.js` for the arithmetic and the
        // 2026-11-18 regression it fixes.
        const resolved = resolveCashForCard({
            authoritativeCash: state.authoritativeCash,
            operatorCash: getCashInput(),
            nav: nav,
            totalEquity: totalEquity,
        });
        const cash = resolved.cash;
        const cashRatio = resolved.cashRatio;

        el.valHoldingsEquity.textContent = `¥${totalEquity.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        el.valHoldingsCash.textContent = `¥${cash.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        el.valHoldingsCashRatio.textContent = `${cashRatio.toFixed(1)}%`;
        // Say WHERE the number came from (hover + DOM introspection), so a derived residual
        // can never be read as the round's measured cash on a screenshot.
        if (el.valHoldingsCash) {
            el.valHoldingsCash.dataset.cashSource = resolved.source;
            el.valHoldingsCash.title = CASH_CARD_SOURCE_LABEL[resolved.source] || "";
        }
    }

    let fetchQuotesTimer = null;
    function debounceFetchQuotes() {
        if (fetchQuotesTimer) clearTimeout(fetchQuotesTimer);
        fetchQuotesTimer = setTimeout(fetchQuotesForCurrentHoldings, 500);
    }

    async function fetchQuotesForCurrentHoldings() {
        const rows = el.tbodyHoldings.querySelectorAll("tr");
        const symbols = [];
        rows.forEach(r => {
            const sym = r.querySelector(".holding-sym")?.value.trim().toUpperCase();
            if (sym && sym !== "BIL" && sym !== "CASH") symbols.push(sym);
        });

        if (symbols.length === 0) return;

        const dateVal = el.inputDate?.value || state.currentDate;
        const provider = el.selectProvider?.value || "marketdb";
        const keys = getActiveKeys();

        try {
            const res = await fetch("/api/quotes", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    symbols: symbols,
                    as_of_date: dateVal,
                    data_provider: provider,
                    strategy_key: keys.stratKey,
                    universe_key: keys.univKey,
                })
            });
            if (res.ok) {
                const data = await res.json();
                const quotes = data.quotes || {};
                rows.forEach(r => {
                    const sym = r.querySelector(".holding-sym")?.value.trim().toUpperCase();
                    if (sym && quotes[sym] && quotes[sym].price !== null && quotes[sym].price !== undefined) {
                        const price = Number(quotes[sym].price);
                        const priceTd = r.querySelector(".holding-price");
                        if (priceTd && price > 0) {
                            priceTd.textContent = `¥${price.toFixed(2)}`;
                            priceTd.dataset.price = price;
                        }
                    }
                });
                recalcHoldings();
            }
        } catch (err) {
            console.warn("Failed to fetch quotes:", err);
        }
    }

    async function loadHoldings(dateStr = null) {
        try {
            const targetDate = dateStr || el.inputDate?.value || state.currentDate;
            const keys = getActiveKeys();
            let url = "/api/holdings";
            const params = new URLSearchParams();
            if (targetDate) params.append("date", targetDate);
            if (keys.stratKey) params.append("strategy", keys.stratKey);
            if (keys.univKey) params.append("universe", keys.univKey);
            if (params.toString()) url += `?${params.toString()}`;

            const res = await fetch(url);
            if (res.ok) {
                const payload = await res.json();
                // (Phase A) `entry_prices` is an ADDITIVE provenance key on the same JSON
                // object (absent when this session has no operator cost basis).  Split it out
                // so it can never be rendered as a holding symbol.  `entry_prices_source_date`
                // is its provenance sibling (the day the value was entered on, which may be an
                // EARLIER session -- the backend carries it forward, bounded) and is split out
                // for the same reason: it is not a holding either.
                const entryPrices = {};
                const book = {};
                let entryPricesSourceDate = null;
                let entryCostBasisSource = null;
                Object.entries(payload || {}).forEach(([key, value]) => {
                    if (key === "entry_prices" && value && typeof value === "object") {
                        Object.assign(entryPrices, value);
                    } else if (key === "entry_prices_source_date" && typeof value === "string") {
                        entryPricesSourceDate = value;
                    } else if (key === "entry_cost_basis_source" && typeof value === "string") {
                        // (2026-12-01) `prior_state` / `sidecar_backfill`; absent = own save.
                        entryCostBasisSource = value;
                    } else if (key === "entry_price_approx" || key === "entry_price_reference") {
                        // DISCLOSED APPROXIMATION for freshly (re)opened positions: kept OUT of
                        // the cost column (never painted as an operator fill), read by the UI's
                        // diagnostic log only.
                        return;
                    } else {
                        book[key] = value;
                    }
                });
                state.holdings = book;
                // (Phase A carry-over, 2026-11-30) Cache the operator's cost map so every later
                // repaint (a deploy's plan refresh, a previous-run carry-over) can pass it as
                // `renderHoldingsTable`'s third argument instead of blanking the column.
                state.entryPrices = entryPrices;
                state.entryPricesSourceDate = entryPricesSourceDate;
                state.entryCostBasisSource = entryCostBasisSource;
                renderHoldingsTable(state.holdings, {}, state.entryPrices);
                recalcHoldings();
                fetchQuotesForCurrentHoldings();
            }
        } catch (err) {
            console.warn("Failed to load holdings:", err);
        }
    }

    async function loadAccountState(dateStr = null) {
        try {
            const targetDate = dateStr || el.inputDate?.value || state.currentDate;
            const keys = getActiveKeys();
            let url = "/api/account-state";
            const params = new URLSearchParams();
            if (targetDate) params.append("date", targetDate);
            if (keys.stratKey) params.append("strategy", keys.stratKey);
            if (keys.univKey) params.append("universe", keys.univKey);
            if (params.toString()) url += `?${params.toString()}`;

            const res = await fetch(url);
            if (res.ok) {
                const data = await res.json();
                state.accountState = data || {};
                if (data.peak_nav && el.inputPeakNav) {
                    el.inputPeakNav.placeholder = `自动: ¥${data.peak_nav.toLocaleString()}`;
                }
                // (LVCASH, 2026-11-18) A date-level account state carries a NAV but no cash
                // leg, so any previously bound cash described another book: drop it, and
                // write the mark programmatically (never as an operator edit).
                state.authoritativeCash = null;
                const navMark = toFiniteNumber(data.current_nav) !== null
                    ? data.current_nav
                    : data.nav_mtm;
                if (setNavInputValue(navMark)) {
                    recalcHoldings();
                }
            }
        } catch (err) {
            console.warn("Failed to load account state:", err);
        }
    }

    // -- (SSOT item 10, 2026-11-16) a save must never LAUNDER A PLAN INTO A BOOK ---------
    // After a successful Stage 2 the table is repainted from the ticket's PROJECTED
    // post-trade book (`holdings_plan`, same source as `post_holdings.json`) under a notice
    // that says it is a plan, not a fill receipt.  `POST /api/holdings` now REFUSES that
    // exact non-empty book with HTTP 409 unless the caller passes `confirm_plan_book: true`
    // (`storage.UnconfirmedPlanBookSaveError`), because persisting it writes
    // `operator_holdings.json` with `source: operator_manual_correction` -- the file every
    // later round reads as "a human checked this against the broker".
    //
    // `saveHoldings()` used to ignore `res.ok` entirely and log `[SUCCESS]` no matter what,
    // so the 409 was invisible and the operator was told a refusal had been persisted --
    // strictly worse than no guard, because it produces a false confirmation.  The refusal
    // is therefore handled as a REFUSAL (log `detail` verbatim, keep the plan notice, toast
    // an error) and only an operator who has checked the broker can convert it into a
    // deliberate `confirm_plan_book: true` re-submit.  Same `window.confirm` pattern as the
    // empty-book guard (`confirmEmptyBookIfNeeded`, above) -- a second modal framework for
    // one question would be more surface, not more safety.
    //   The two guards stay INDEPENDENT: the empty-book question is asked first (it is
    // about "the account is all cash", which the server cannot tell apart from "the table
    // never rendered"), and this one only ever fires on a non-empty plan-shaped book.
    function confirmPlanBookSave(detail) {
        return window.confirm(
            "服务器拒绝保存：当前持仓表与「同一交易日」工单的票后【计划】账簿逐股一致。\n\n" +
            "・计划 ≠ 成交回执：这张表是「若每一张工单都按其指令成交」的推演，" +
            "系统没有收到任何券商成交回执，无法确认真实成交；\n" +
            "・保存它会把计划值写成 operator_holdings.json（source: operator_manual_correction），" +
            "此后每一轮都会被当作「人已核实过的账本」；\n\n" +
            "只有当你已对照券商实际成交逐股核实、确认真实账簿与该计划完全一致时，" +
            "才选「确定」（将以 confirm_plan_book=true 重新提交同一份持仓）。\n" +
            "若表格只是还停在计划上，请选「取消」，先按券商持仓修正股数与现金再保存。\n\n" +
            "── 服务器原文 ──\n" + detail
        );
    }

    async function saveHoldings() {
        const holdings = getHoldingsFromTable();
        const entryPrices = getEntryPricesFromTable();
        const clearedEntryPrices = (
            Object.keys(entryPrices).length === 0
            && state.entryPricesDirty
            && Object.keys(state.entryPrices || {}).length > 0
        );
        const dateVal = el.inputDate.value || state.currentDate;
        const nav = parseFloat(el.inputValue.value) || 100000.0;
        const keys = getActiveKeys();

        // `confirmPlanBook` is the ONLY difference between the first attempt and the
        // operator-confirmed re-submit: the key is omitted (not sent as `false`) until the
        // 409 prompt has been accepted, so an ordinary save keeps its pre-guard payload.
        const postHoldings = (confirmPlanBook) => fetch("/api/holdings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                holdings: holdings,
                date: dateVal,
                portfolio_value: nav,
                cash: getCashInput(),
                strategy_key: keys.stratKey,
                universe_key: keys.univKey,
                // (Phase A) Send `entry_prices` when non-empty, or `{}` when the operator
                // explicitly cleared previously saved costs; otherwise omit the key.
                ...(Object.keys(entryPrices).length
                    ? { entry_prices: entryPrices }
                    : (clearedEntryPrices ? { entry_prices: {} } : {})),
                // Present ONLY on the re-submit the operator explicitly accepted above.
                ...(confirmPlanBook ? { confirm_plan_book: true } : {}),
            }),
        });

        // The server's `detail` names `date=` and `instance=`, i.e. WHICH plan was painted
        // into the table -- forward it verbatim instead of paraphrasing.  A 422 carries a
        // list of field errors, hence the JSON fallback.
        const refusalDetail = (data, res) => {
            const detail = data ? data.detail : null;
            if (detail === undefined || detail === null || detail === "") {
                return res.statusText ? `${res.status} ${res.statusText}` : `HTTP ${res.status}`;
            }
            return typeof detail === "string" ? detail : JSON.stringify(detail);
        };

        try {
            setConsoleStatus("正在保存持仓...", true);

            // GUARD 1 -- an empty table is never "confirmed all-cash" by accident.  Asked
            // first and on its own: the server's plan-book gate never licenses an empty
            // book, and this gate never licenses a plan-shaped one.
            if (confirmEmptyBookIfNeeded(holdings) === false) {
                const msg = "已取消保存持仓：持仓表为空且未确认「全部空仓」，未向服务端发送任何请求。";
                logConsole(`[ABORT] ${msg}`);
                showToast("已取消：空持仓表需要确认才会按「全部空仓」保存", "error");
                setConsoleStatus("保存已取消", false);
                return;
            }

            let res = await postHoldings(false);
            let data = await res.json();

            // GUARD 2 -- 409: the submitted book IS this date's plan.  Nothing was written
            // (the server raises before any write), so nothing may be reported as written.
            if (!res.ok && res.status === 409) {
                const detail = refusalDetail(data, res);
                logConsole(`[REFUSED] 保存被拒绝 (HTTP 409)：提交的持仓与同日计划账本完全一致，未声明已核实；服务端未写入任何持仓。\n${detail}`);
                if (!confirmPlanBookSave(detail)) {
                    const msg = "已取消保存：未确认该账簿来自券商实际成交，计划账本不会作为已核实持仓保存（持仓表与计划提示均未改动）。";
                    logConsole(`[ABORT] ${msg}`);
                    showToast("已取消：计划账本不会作为已核实持仓保存", "error");
                    setConsoleStatus("保存已取消", false);
                    return;
                }
                logConsole("[CONFIRMED] 操作员已对照券商核实，以 confirm_plan_book=true 重新提交同一份持仓。");
                res = await postHoldings(true);
                data = await res.json();
            }

            // Any other non-2xx (422 validation, 500, ...) is a failure too: never log
            // success for a response the server did not acknowledge as a save.
            if (!res.ok) {
                const detail = refusalDetail(data, res);
                logConsole(`[ERROR] 保存持仓失败 (HTTP ${res.status})：服务端未写入任何持仓。\n${detail}`);
                showToast(`❌ 保存持仓失败: HTTP ${res.status}`, "error");
                setConsoleStatus("保存失败", false);
                return;
            }

            logConsole(`[SUCCESS] 持仓配置已成功保存 (${Object.keys(holdings).length} 只持仓标的已持久化)`);
            // The operator has now confirmed the REAL book: the "planned" label no longer
            // describes this table, so drop it rather than leave a misleading banner.
            clearHoldingsPlanNotice();
            state.holdings = holdings;
            state.entryPrices = entryPrices;
            state.entryPricesSourceDate = Object.keys(entryPrices).length ? dateVal : null;
            state.entryCostBasisSource = null;
            state.holdingsEdited = false;
            state.entryPricesDirty = false;
            setConsoleStatus("持仓已保存", false);
        } catch (err) {
            logConsole(`[ERROR] 保存持仓失败: ${err}`);
            setConsoleStatus("保存出错", false);
        }
    }

    // -------------------------------------------------------------------------
    // Execution: Health Check & Live Deploy
    // -------------------------------------------------------------------------
    // -------------------------------------------------------------------------
    // Execution: Health Check & Live Deploy
    // -------------------------------------------------------------------------
    function getExecutionParams() {
        const strat = el.selectStrategy.value;
        const dateVal = el.inputDate.value || state.currentDate;
        const nav = parseFloat(el.inputValue.value) || 100000.0;
        const peakNav = parseFloat(el.inputPeakNav.value) || null;
        const provider = el.selectProvider.value;

        const keys = getActiveKeys();

        // Custom symbols or file
        const selectedUnivOpt = el.selectUniverse.selectedOptions[0];
        const isCustomUniv = !selectedUnivOpt || selectedUnivOpt.value === "__CUSTOM__" || selectedUnivOpt.dataset.type === "custom";
        const customText = el.textCustomSymbols.value.trim();
        const customSymbols = (isCustomUniv && customText) ? customText.split(/[\s,;\n]+/).filter(s => s && s.trim()) : null;
        const univFile = (!isCustomUniv && selectedUnivOpt && selectedUnivOpt.value !== "__CUSTOM__") ? selectedUnivOpt.value : null;

        return {
            strategy_file: strat,
            universe_file: univFile,
            custom_symbols: customSymbols,
            strategy_key: keys.stratKey,
            strategy_name: keys.stratName,
            universe_key: keys.univKey,
            universe_name: keys.univName,
            as_of_date: dateVal,
            portfolio_value: nav,
            // Blank cash -> null -> backend uses the parked-cash holding's market value.
            cash: getCashInput(),
            // Human override: only when the operator ticks the box. Default false, i.e. the
            // backend's dividend-aware mark decides `--portfolio-value`.
            nav_override: getNavOverrideInput(),
            peak_nav: peakNav,
            data_provider: provider,
            // (P1-1) `null` = not supplied -> the children keep their own 20:00 default.
            // Sent by BOTH Stage 1 and Stage 2 (this object is the base for the deploy
            // payload too), so the gate and the deploy judge the same 5m availability axis.
            intraday_publish_after: getIntradayPublishAfterInput(),
        };
    }

    async function runHealthCheck(activeBtn = el.btnRunHealth) {
        const params = getExecutionParams();
        const keys = getActiveKeys();
        setRunningIndicator(true, "正在评估账户最大回撤、熔断等级、市场宽度与实现波动率...", activeBtn);
        logConsole(`\n[Stage 1] 启动账户健康与宏观风控门禁...\n策略: ${keys.stratName}\n标的池: ${keys.univName}\n基准日: ${params.as_of_date} | NAV: ¥${params.portfolio_value.toLocaleString()}`);

        try {
            const res = await fetch("/api/run-health", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(params),
            });
            const data = await res.json();

            if (data.stdout) logConsole(data.stdout);
            if (data.stderr) logConsole(`[STDERR]\n${data.stderr}`);

            if (data.status === "error") {
                throw new Error(data.message || "执行返回错误");
            }

            if (data.health_report) {
                renderHealthReport(data.health_report);
            }
            if (data.account_state) {
                state.accountState = data.account_state;
            }
            // (LVCASH, 2026-11-18) Stage 1 re-marks the account with its own engine NAV, so
            // write that mark back and DROP any cash binding: the gate's cash is not a deploy
            // leg, and with the mark stamped the derived residual reproduces it exactly
            // (gate NAV = equity + gate cash for the very book the table shows).
            state.authoritativeCash = null;
            const gateNavMark = pickRoundMark(data).nav;
            if (gateNavMark !== null) setNavInputValue(gateNavMark);
            recalcHoldings();

            saveSessionState();
            await updateScopedHistoryRuns();

            setRunningIndicator(false);
            showToast("✅ Stage 1 健康门禁完成！已呈现最新风控指标", "success");

            const targetDate = params.as_of_date || state.currentDate;
            const newUrl = `${window.location.pathname}?strategy=${encodeURIComponent(keys.stratKey)}&universe=${encodeURIComponent(keys.univKey)}&date=${encodeURIComponent(targetDate)}&tab=health`;
            window.history.pushState({}, document.title, newUrl);

            const targetEl = document.getElementById("card-health");
            if (targetEl) targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
            return data;
        } catch (err) {
            logConsole(`[ERROR] 健康门禁运行失败: ${err.message || err}`);
            setRunningIndicator(false);
            showToast(`❌ 健康门禁运行失败: ${err.message || err}`, "error");
        }
    }

    function confirmUnsavedEntryPricesBeforeDeploy(label) {
        if (!state.entryPricesDirty) return true;
        const proceed = window.confirm(
            "检测到「加权成交价」有尚未保存的修改。\n\n" +
            "・直接发起「" + label + "」不会自动写入 operator_holdings.json，未保存的成本修改将在面板刷新时丢失且不会参与本轮归档；\n" +
            "・建议先选「取消」，点击「💾 保存持仓」落盘后再执行。\n\n" +
            "是否忽略未保存的加权成交价修改并继续执行「" + label + "」？"
        );
        if (!proceed) {
            logConsole("[ABORT] 已取消" + label + "：请先点击「💾 保存持仓」保存加权成交价修改。");
            showToast("已取消：请先点击「💾 保存持仓」保存加权成交价", "error");
            return false;
        }
        return true;
    }

    async function handleDeployAction(activeBtn = el.btnRunDeploy) {
        if (state.mode === "multi") {
            return await runMultiStrategyNettingDeploy(activeBtn);
        } else {
            return await runLiveDeploy(activeBtn);
        }
    }

    async function runMultiStrategyNettingDeploy(activeBtn = el.btnRunDeploy) {
        const baseParams = getExecutionParams();
        const keys = getActiveKeys();
        const holdings = getHoldingsFromTable();
        // (fix 1) An empty table means a full liquidation of the matrix book; refuse to
        // submit it unless the operator explicitly confirmed an all-cash account.
        const emptyBookConfirmed = confirmEmptyBookIfNeeded(holdings);
        if (emptyBookConfirmed === false) {
            abortEmptyBookDeploy("多策略净额调仓");
            return;
        }
        if (!confirmUnsavedEntryPricesBeforeDeploy("多策略净额调仓")) {
            return;
        }
        const matrixId = (el.selectMultiMatrix && el.selectMultiMatrix.value) || state.selectedMatrixId || "tri_core_blend";

        const currentCfg = (state.multiConfigs || []).find(c => c.matrix_id === matrixId);
        const subStrategies = currentCfg && currentCfg.strategies ? currentCfg.strategies : null;

        const deployParams = {
            matrix_id: matrixId,
            strategies: subStrategies,
            universe_file: baseParams.universe_file,
            custom_symbols: baseParams.custom_symbols,
            // (P4) The selection this matrix round is run under, so the archive can report
            // it under that universe instead of the literal `multi_matrix`. Same source as
            // the single-path deploy (`getActiveKeys`); `keys` is already in scope above
            // and `universe_file`/`custom_symbols` keep determining what is loaded.
            universe_key: keys.univKey,
            universe_name: keys.univName,
            as_of_date: baseParams.as_of_date,
            portfolio_value: baseParams.portfolio_value,
            // (ITEM 1, 2026-10-30) Same rule as the single path, plus the all-cash case:
            //  * an untouched NON-EMPTY table is just the bundle's book painted back, so
            //    submit `null` (key kept) and let the backend seed from the archive --
            //    `operator_holdings.json` first, then the plan;
            //  * a table the operator EMPTIED and CONFIRMED submits `{}` so the server's
            //    `confirm_empty_book` can authorise the all-cash deploy (a `null` here would
            //    make the backend resolve a seed instead, i.e. refuse on a seedless pair);
            //  * only an actually edited table is marked `edited` (below), never a
            //    confirmed-empty one.
            current_holdings: (state.holdingsEdited || emptyBookConfirmed === true) ? holdings : null,
            data_provider: baseParams.data_provider,
            min_holding_bars: 2,
            inertia_threshold: 0.05,
            // (P1-1 parity, 2026-11-13) The multi payload is built field-by-field, so the
            // key must be named here or `MultiStrategyDeployRequest` never sees it. Same
            // source as the single path's `...baseParams` spread: `getExecutionParams`
            // stores `null` when the operator left the input blank, and the route appends
            // `--intraday-publish-after` only for a non-empty value.
            intraday_publish_after: baseParams.intraday_publish_after,
        };
        if (state.holdingsEdited) deployParams.edited = true;
        if (emptyBookConfirmed === true) deployParams.confirm_empty_book = true;

        setRunningIndicator(true, "正在执行多策略虚拟账本划分、目标权重聚合、内部对冲与净额化撮合...", activeBtn);
        logConsole(`\n[Stage 2 - Multi-Strategy Netting] 启动多策略撮合净额化调仓...\n矩阵: ${keys.stratName} (${matrixId})\n标的池: ${keys.univName}\n持仓数: ${Object.keys(holdings).length} | 数据源: ${deployParams.data_provider}`);

        try {
            const res = await fetch("/api/deploy/multi", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(deployParams),
            });
            const data = await res.json();
            if (!res.ok) {
                // Strict holdings-input gate (LIVETRADING_STRICT_HOLDINGS_INPUT=1) refuses
                // with HTTP 500 + `detail`; surface it instead of reading it as success.
                throw new Error((data && (data.detail || data.message)) || `多策略部署失败 (HTTP ${res.status})`);
            }

            if (data.stdout) logConsole(data.stdout);
            if (data.stderr) logConsole(`[STDERR]\n${data.stderr}`);

            if (data.status === "error") {
                throw new Error(data.message || "多策略撮合执行返回错误");
            }

            state.activeTicket = data.trading_ticket || [];
            state.activeVoidedTicket = data.voided_ticket || null;
            state.activeRunInstance = data.instance || null;
            state.activeRunMatrixId = data.matrix_id || state.selectedMatrixId || null;
            state.activeFrictionSavings = data.friction_savings || null;
            state.activeSubLedgers = data.sub_ledgers || null;

            if (data.trading_ticket) {
                renderTradingTicket(data.trading_ticket, state.activeVoidedTicket);
                if (el.btnDownloadCsv) el.btnDownloadCsv.disabled = false;
            }
            if (data.friction_savings) {
                renderFrictionSavings(data.friction_savings);
            }
            if (data.account_state) {
                state.accountState = data.account_state;
            }

            // (defect 2026-10-27) The response's planned book drives a table refresh, so the
            // next submission cannot silently reuse this round's pre-trade holdings.
            renderHoldingsInputAlert(data.holdings_input_check);
            await refreshHoldingsAfterDeploy(data, keys);

            saveSessionState();
            await updateScopedHistoryRuns();

            setRunningIndicator(false);
            const savedCrossed = (data.friction_savings && data.friction_savings.total_crossed_shares) || 0;
            const savedMoney = (data.friction_savings && data.friction_savings.total_friction_saved) || 0;
            showToast(`✅ 多策略净额调仓完成！化解 ${savedCrossed.toLocaleString()} 股对冲，节省摩擦 ¥${savedMoney.toFixed(2)}`, "success");

            const targetDate = deployParams.as_of_date || state.currentDate;
            const newUrl = `${window.location.pathname}?strategy=${encodeURIComponent(matrixId)}&universe=${encodeURIComponent(keys.univKey)}&date=${encodeURIComponent(targetDate)}&tab=orders`;
            window.history.pushState({}, document.title, newUrl);

            const targetEl = document.getElementById("card-friction") || document.getElementById("card-orders");
            if (targetEl) targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
            return data;
        } catch (err) {
            logConsole(`[ERROR] 多策略净额调仓失败: ${err.message || err}`);
            setRunningIndicator(false);
            showToast(`❌ 多策略净额调仓失败: ${err.message || err}`, "error");
        }
    }

    async function runLiveDeploy(activeBtn = el.btnRunDeploy) {
        const baseParams = getExecutionParams();
        const keys = getActiveKeys();
        const holdings = getHoldingsFromTable();
        // (fix 1) `{}` would be sized as a full liquidation by the engine; the operator must
        // explicitly accept that before we forward `confirm_empty_book: true`.
        const emptyBookConfirmed = confirmEmptyBookIfNeeded(holdings);
        if (emptyBookConfirmed === false) {
            abortEmptyBookDeploy("实盘调仓");
            return;
        }
        if (!confirmUnsavedEntryPricesBeforeDeploy("实盘调仓")) {
            return;
        }
        const deployParams = {
            ...baseParams,
            // (ITEM 1, 2026-10-30) An UNEDITED table is the archive's own book painted back
            // into the form (see `renderHoldingsTable`), so sending it would hand the backend
            // its own plan as holdings -- every target equals the current position and the
            // ticket is ZERO orders, archived as a success. Submit `null` (the KEY stays
            // present) and let the backend's archive seed decide: `operator_holdings.json`
            // (a human's partial-fill correction) first, then the round's plan, then the
            // snapshot. The one exception is a table the operator EMPTIED and CONFIRMED:
            // that submits `{}` (still not `edited`) so `confirm_empty_book` can authorise
            // the all-cash deploy -- `null` there would ask the backend to resolve a seed
            // instead, which refuses on a pair with no seed book. Only a table the operator
            // actually touched is submitted as an edit, and then it carries `edited: true`
            // so the server-side refusal (`UnconfirmedPlanAsInputError`) stays out of the
            // way.
            current_holdings: (state.holdingsEdited || emptyBookConfirmed === true) ? holdings : null,
            // (Phase B, 2026-11-30) Deploy-only key (Stage 2 has no cost anchor): the
            // checkbox is unticked by default (Rule 9, reverted 2026-11-30), so this is
            // normally `false` and the backend omits `--use-operator-cost-basis`. Read here
            // rather than from `baseParams`, because `getExecutionParams()` is shared with
            // the Stage-1 gate, which does not model the field.
            use_operator_cost_basis: getOperatorCostBasisInput(),
        };
        if (state.holdingsEdited) deployParams.edited = true;
        if (emptyBookConfirmed === true) deployParams.confirm_empty_book = true;

        setRunningIndicator(true, "正在计算标的目标权重、惯性过滤、持仓对账与买卖工单...", activeBtn);
        logConsole(`\n[Stage 2] 启动实盘调仓工单生成...\n策略: ${keys.stratName}\n标的池: ${keys.univName}\n持仓数: ${Object.keys(holdings).length} | 数据源: ${deployParams.data_provider}`);

        try {
            const res = await fetch("/api/run-deploy", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(deployParams),
            });
            const data = await res.json();
            if (!res.ok) {
                // Strict holdings-input gate refusal arrives as HTTP 500 + `detail`.
                throw new Error((data && (data.detail || data.message)) || `实盘调仓失败 (HTTP ${res.status})`);
            }

            if (data.stdout) logConsole(data.stdout);
            if (data.stderr) logConsole(`[STDERR]\n${data.stderr}`);

            if (data.status === "error") {
                throw new Error(data.message || "执行返回错误");
            }

            if (data.health_report) {
                renderHealthReport(data.health_report);
            }
            state.activeVoidedTicket = data.voided_ticket || null;
            state.activeRunInstance = data.instance || null;
            state.activeRunMatrixId = null;
            if (data.trading_ticket) {
                state.activeTicket = data.trading_ticket;
                renderTradingTicket(data.trading_ticket, state.activeVoidedTicket);
                el.btnDownloadCsv.disabled = false;
            }
            if (data.account_state) {
                state.accountState = data.account_state;
            }

            // (defect 2026-10-27) Refresh the holdings table from the ticket's planned book
            // so a long-lived page cannot re-submit this round's pre-trade holdings tomorrow.
            renderNavProvenance(data);
            // (P1-3) The cash leg this round just adopted, with its source and timestamp.
            renderCashLastRecord(data);
            renderHoldingsInputAlert(data.holdings_input_check);
            await refreshHoldingsAfterDeploy(data, keys);

            saveSessionState();
            await updateScopedHistoryRuns();

            setRunningIndicator(false);
            showToast("✅ Stage 2 调仓指令生成完成！已呈现最新工单", "success");

            const targetDate = deployParams.as_of_date || state.currentDate;
            const newUrl = `${window.location.pathname}?strategy=${encodeURIComponent(keys.stratKey)}&universe=${encodeURIComponent(keys.univKey)}&date=${encodeURIComponent(targetDate)}&tab=orders`;
            window.history.pushState({}, document.title, newUrl);

            const targetEl = document.getElementById("card-orders");
            if (targetEl) targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
            return data;
        } catch (err) {
            logConsole(`[ERROR] 实盘调仓运行失败: ${err.message || err}`);
            setRunningIndicator(false);
            showToast(`❌ 实盘调仓运行失败: ${err.message || err}`, "error");
        }
    }

    async function runFullWorkflow(activeBtn = el.btnRunAll) {
        const baseParams = getExecutionParams();
        const keys = getActiveKeys();
        const holdings = getHoldingsFromTable();
        // (fix 1) Confirm BEFORE Stage 1 runs: an unconfirmed empty book must abort the whole
        // workflow (no Stage-1 round archived for a deploy that will never be allowed).
        const emptyBookConfirmed = confirmEmptyBookIfNeeded(holdings);
        if (emptyBookConfirmed === false) {
            abortEmptyBookDeploy("全流程执行");
            return;
        }
        if (!confirmUnsavedEntryPricesBeforeDeploy("全流程执行")) {
            return;
        }
        const deployParams = {
            ...baseParams,
            // (ITEM 1, 2026-10-30) Same rule as `runLiveDeploy`: an untouched NON-EMPTY
            // table is the archive's book, so submit `null` (key kept) and let the archive
            // seed it; a table the operator emptied AND confirmed submits `{}` so
            // `confirm_empty_book` can authorise the all-cash deploy; only an actually
            // edited table is marked `edited`.
            current_holdings: (state.holdingsEdited || emptyBookConfirmed === true) ? holdings : null,
            // (Phase B, 2026-11-30) Same deploy-only key as `runLiveDeploy`: this literal
            // spreads `baseParams` (the Stage-1 object), so the cost-anchor toggle has to be
            // named here for the full-workflow Stage 2 to honour the checkbox (unticked by
            // default since the 2026-11-30 Rule 9 revert).
            use_operator_cost_basis: getOperatorCostBasisInput(),
        };
        if (state.holdingsEdited) deployParams.edited = true;
        if (emptyBookConfirmed === true) deployParams.confirm_empty_book = true;

        setRunningIndicator(true, "正在依次执行 Stage 1 健康门禁 与 Stage 2 调仓工单生成...", activeBtn);
        logConsole(`\n[WORKFLOW] 启动全流程执行 (Stage 1 + Stage 2)...\n模式: ${state.mode === "multi" ? "多策略净额协同" : "单策略独立"}\n标的池: ${keys.univName}`);

        try {
            // Stage 1
            if (el.loadingDetail) el.loadingDetail.textContent = "第 1/2 步: 正在执行 Stage 1 账户健康与宏观风控门禁...";
            const resHealth = await fetch("/api/run-health", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(baseParams),
            });
            const dataHealth = await resHealth.json();
            if (dataHealth.stdout) logConsole(dataHealth.stdout);
            if (dataHealth.stderr) logConsole(`[STDERR]\n${dataHealth.stderr}`);
            if (dataHealth.status === "error") {
                throw new Error(`Stage 1 失败: ${dataHealth.message}`);
            }
            if (dataHealth.health_report) {
                renderHealthReport(dataHealth.health_report);
            }

            // Stage 2
            if (state.mode === "multi") {
                if (el.loadingDetail) el.loadingDetail.textContent = "第 2/2 步: 正在执行多策略虚拟账本划分、内部对冲与净额化调仓...";
                const matrixId = (el.selectMultiMatrix && el.selectMultiMatrix.value) || state.selectedMatrixId || "tri_core_blend";
                const currentCfg = (state.multiConfigs || []).find(c => c.matrix_id === matrixId);
                const subStrategies = currentCfg && currentCfg.strategies ? currentCfg.strategies : null;

                const multiDeployParams = {
                    matrix_id: matrixId,
                    strategies: subStrategies,
                    universe_file: baseParams.universe_file,
                    custom_symbols: baseParams.custom_symbols,
                    as_of_date: baseParams.as_of_date,
                    portfolio_value: baseParams.portfolio_value,
                    // (ITEM 1, 2026-10-30) Same rule as the standalone multi deploy: an
                    // untouched NON-EMPTY table is the archive's book, so submit `null`
                    // (key kept) and let `operator_holdings.json` / the netted plan seed the
                    // engine; a table the operator emptied AND confirmed submits `{}` so
                    // `confirm_empty_book` can authorise the all-cash deploy; only an
                    // actually edited table is marked `edited`.
                    current_holdings: (state.holdingsEdited || emptyBookConfirmed === true) ? holdings : null,
                    data_provider: baseParams.data_provider,
                    min_holding_bars: 2,
                    inertia_threshold: 0.05,
                    // (P1-1 parity, 2026-11-13) Same reason/source as the standalone multi
                    // deploy above: this literal is field-by-field, so the key has to be
                    // named; `baseParams.intraday_publish_after` is `null` unless the
                    // operator set the input.
                    intraday_publish_after: baseParams.intraday_publish_after,
                };
                if (state.holdingsEdited) multiDeployParams.edited = true;
                if (emptyBookConfirmed === true) multiDeployParams.confirm_empty_book = true;
                const resDeploy = await fetch("/api/deploy/multi", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(multiDeployParams),
                });
                const dataDeploy = await resDeploy.json();
                if (!resDeploy.ok) {
                    throw new Error((dataDeploy && (dataDeploy.detail || dataDeploy.message)) || `Stage 2 多策略撮合失败 (HTTP ${resDeploy.status})`);
                }
                if (dataDeploy.stdout) logConsole(dataDeploy.stdout);
                if (dataDeploy.stderr) logConsole(`[STDERR]\n${dataDeploy.stderr}`);
                if (dataDeploy.status === "error") {
                    throw new Error(`Stage 2 多策略撮合失败: ${dataDeploy.message}`);
                }
                state.activeTicket = dataDeploy.trading_ticket || [];
                state.activeVoidedTicket = dataDeploy.voided_ticket || null;
                state.activeRunInstance = dataDeploy.instance || null;
                state.activeRunMatrixId = dataDeploy.matrix_id || state.selectedMatrixId || null;
                state.activeFrictionSavings = dataDeploy.friction_savings || null;
                state.activeSubLedgers = dataDeploy.sub_ledgers || null;
                if (dataDeploy.trading_ticket) {
                    renderTradingTicket(dataDeploy.trading_ticket, state.activeVoidedTicket);
                    if (el.btnDownloadCsv) el.btnDownloadCsv.disabled = false;
                }
                if (dataDeploy.friction_savings) {
                    renderFrictionSavings(dataDeploy.friction_savings);
                }
                if (dataDeploy.account_state) {
                    state.accountState = dataDeploy.account_state;
                }
                renderHoldingsInputAlert(dataDeploy.holdings_input_check);
                await refreshHoldingsAfterDeploy(dataDeploy, keys);
            } else {
                if (el.loadingDetail) el.loadingDetail.textContent = "第 2/2 步: 正在执行 Stage 2 实盘调仓工单生成与买卖对账...";
                const resDeploy = await fetch("/api/run-deploy", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(deployParams),
                });
                const dataDeploy = await resDeploy.json();
                if (!resDeploy.ok) {
                    throw new Error((dataDeploy && (dataDeploy.detail || dataDeploy.message)) || `Stage 2 失败 (HTTP ${resDeploy.status})`);
                }
                if (dataDeploy.stdout) logConsole(dataDeploy.stdout);
                if (dataDeploy.stderr) logConsole(`[STDERR]\n${dataDeploy.stderr}`);
                if (dataDeploy.status === "error") {
                    throw new Error(`Stage 2 失败: ${dataDeploy.message}`);
                }
                state.activeVoidedTicket = dataDeploy.voided_ticket || null;
                state.activeRunInstance = dataDeploy.instance || null;
                state.activeRunMatrixId = null;
                if (dataDeploy.trading_ticket) {
                    state.activeTicket = dataDeploy.trading_ticket;
                    renderTradingTicket(dataDeploy.trading_ticket, state.activeVoidedTicket);
                    el.btnDownloadCsv.disabled = false;
                }
                if (dataDeploy.account_state) {
                    state.accountState = dataDeploy.account_state;
                }
                renderNavProvenance(dataDeploy);
                // (P1-3) Same provenance line as the standalone deploy path.
                renderCashLastRecord(dataDeploy);
                renderHoldingsInputAlert(dataDeploy.holdings_input_check);
                await refreshHoldingsAfterDeploy(dataDeploy, keys);
            }

            saveSessionState();
            await updateScopedHistoryRuns();

            setRunningIndicator(false);
            showToast("⚡ 全流程执行完成！已更新 Stage 1 风控与 Stage 2 调仓工单", "success");

            const targetDate = deployParams.as_of_date || state.currentDate;
            const newUrl = `${window.location.pathname}?strategy=${encodeURIComponent(keys.stratKey)}&universe=${encodeURIComponent(keys.univKey)}&date=${encodeURIComponent(targetDate)}&tab=all`;
            window.history.pushState({}, document.title, newUrl);
        } catch (err) {
            logConsole(`[FAIL] 全流程中断: ${err.message || err}`);
            setRunningIndicator(false);
            showToast(`❌ 全流程中断: ${err.message || err}`, "error");
        }
    }

    // -------------------------------------------------------------------------
    // Rendering: Health & Orders
    // -------------------------------------------------------------------------
    function renderHealthReport(rep) {
        if (!rep) return;

        // Directive Badge
        // (2026-10-22 live-path hardening, FIX 1 reconciliation) Stage 1 emits
        // GRANULAR gate codes (GO / CAUTION_DAMPING / CAUTION_DEFENSIVE /
        // CAUTION_RECOVERING / CAUTION_INTRADAY_DISTRIBUTION /
        // CAUTION_INTRADAY_TROUGH / NO_GO_EMERGENCY) alongside the coarse
        // 3-value `directive`. Reports archived before that field existed still
        // carry a granular value here, and the previous exact-match test painted
        // ANY of them as the red "NO-GO / 严禁开仓" badge -- i.e. an
        // intraday-distribution caution (BUY budget halved, sells unaffected)
        // was displayed as a full emergency halt. Match by FAMILY instead, and
        // render a genuinely unrecognised value as a neutral "unknown" badge
        // rather than silently claiming the most extreme state.
        const dir = rep.directive || rep.gate_code || "UNKNOWN";
        const dirFam = String(dir).toUpperCase();
        el.badgeDirective.className = "badge badge-lg";
        if (dirFam.startsWith("GO")) {
            el.badgeDirective.classList.add("badge-go");
            el.badgeDirective.textContent = "🟢 GO (准许交易 / 正常风控预算)";
        } else if (dirFam.startsWith("CAUTION")) {
            el.badgeDirective.classList.add("badge-caution");
            el.badgeDirective.textContent = "🟡 CAUTION (防守阻尼 / 缩减仓位)";
        } else if (dirFam.startsWith("NO_GO")) {
            el.badgeDirective.classList.add("badge-nogo");
            el.badgeDirective.textContent = "🔴 NO-GO (熔断停牌 / 严禁开仓)";
        } else {
            el.badgeDirective.classList.add("badge-neutral");
            el.badgeDirective.textContent = `❔ UNKNOWN DIRECTIVE (${dir})`;
        }

        // Metrics
        const dd = rep.drawdown !== undefined ? (rep.drawdown * 100).toFixed(2) : "--";
        el.mDrawdown.textContent = `${dd}%`;
        if (rep.peak_nav) {
            el.mPeakInfo.textContent = `HWM: ¥${rep.peak_nav.toLocaleString()}`;
        }

        el.mTier.textContent = rep.circuit_breaker_tier || "NORMAL";
        if (rep.linear_equity_scale !== undefined) {
            el.mTierScale.textContent = `仓位乘数: ${(rep.linear_equity_scale * 100).toFixed(0)}%`;
        }

        const breadth = rep.market_breadth_50d !== undefined ? (rep.market_breadth_50d * 100).toFixed(1) : "--";
        el.mBreadth.textContent = `${breadth}%`;

        const thrust = rep.breadth_thrust_10d !== undefined ? (rep.breadth_thrust_10d * 100).toFixed(1) : "--";
        el.mThrust.textContent = `${thrust}%`;

        const vol = rep.realized_vol_21d !== undefined ? (rep.realized_vol_21d * 100).toFixed(1) : "--";
        el.mVol.textContent = `${vol}%`;
        if (rep.vol_scaling_factor !== undefined) {
            el.mVolScale.textContent = `Barroso缩放: ${rep.vol_scaling_factor.toFixed(2)}x`;
        }

        // Directive Box
        el.directiveTitle.textContent = rep.directive_label || `门禁指令: ${dir}`;
        el.directiveDesc.textContent = rep.directive_summary || "宏观宽度、动量冲击与账户回撤已综合核算。";
    }

    function renderFrictionSavings(savings) {
        if (!el.cardFriction) return;
        if (!savings) {
            el.cardFriction.style.display = "none";
            return;
        }

        el.cardFriction.style.display = "block";
        const crossedSh = savings.total_crossed_shares || 0;
        const churnRed = savings.churn_reduction_ratio || 0;
        const totalSaved = savings.total_friction_saved || 0;
        const savedTax = savings.saved_stamp_duty || 0;
        const savedComm = savings.saved_commission || 0;
        const savedSlip = savings.saved_slippage || 0;
        const grossTurnover = savings.total_gross_turnover || 0;
        const savedTurnover = savings.saved_turnover || 0;
        const netTurnover = savings.total_net_turnover || 0;

        if (el.valCrossedShares) el.valCrossedShares.textContent = `${crossedSh.toLocaleString()} 股`;
        if (el.valChurnReduction) el.valChurnReduction.textContent = `无效换手削减率: ${(churnRed * 100).toFixed(1)}%`;
        if (el.valTotalFrictionSaved) el.valTotalFrictionSaved.textContent = `¥${totalSaved.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        if (el.valSavedStampDuty) el.valSavedStampDuty.textContent = `¥${savedTax.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        if (el.valSavedCommission) el.valSavedCommission.textContent = `¥${savedComm.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        if (el.valSavedSlippage) el.valSavedSlippage.textContent = `¥${savedSlip.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        if (el.valGrossTurnover) el.valGrossTurnover.textContent = `¥${grossTurnover.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        if (el.valSavedTurnover) el.valSavedTurnover.textContent = `¥${savedTurnover.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        if (el.valNetTurnover) el.valNetTurnover.textContent = `¥${netTurnover.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
    }

    // (L2.20 / L2.25) Structured "why did this row not trade" labels, mirrored
    // verbatim from `common/position_lifecycle.py::BLOCKING_REASON_LABELS`.
    // Kept as DATA (not inline strings) on purpose: the operator reads the
    // console ticket (rendered from the Python map) and this table side by side,
    // so wording drift between the two is itself a misleading display. A test
    // asserts the two maps are identical.
    const BLOCKING_REASON_LABELS = {
        "MARKET_CLOSED_FREEZE": "休市未评估",
        "MIN_ENTRY_THRESHOLD": "未达最低建仓门槛",
        "PENDING_ENTRY_CONFIRM": "开仓信号确认中",
        "EXIT_CONFIRMING": "平仓信号确认中",
        "COOLDOWN_BLOCKED": "再入场冷却中",
        "INERTIA": "未超惰性阈值",
        "TENURE_LOCKED": "未满最低持仓周期",
        "LIMIT_UP_LOCKED": "涨停封板",
        "NO_PRICE": "价格缺失",
        "REENTRY_GATED": "再入场价格未确认",
        "NONE": "无阻断",
    };

    /**
     * Resolve the action badge for one ticket row (`docs/development_plan.md`
     * L2.25, absorbing `L2.20`).
     *
     * Contract: the verdict comes from `action` + `blocking_reason` -- the
     * structured pair written by `scripts/run_live_strategy.py` -- and NEVER
     * from `target_weight === 0`, which is written by every gate that traded
     * nothing (min-entry filter, PENDING_ENTRY confirmation window, market-closed
     * freeze) as well as by `CANCEL_PENDING` (a never-held record). Inferring
     * "already liquidated" from that 0.0 is the phantom-exit bug class.
     *
     * Four distinct states must stay distinguishable, because each one implies a
     * different operator action (do nothing / wait for the open / release no
     * order / execute):
     *   - `维持`      : the model re-affirmed the current position (nothing to do);
     *   - `休市未评估` : the market was shut, NO signal was evaluated;
     *   - `已取消开仓` : a PENDING_ENTRY confirmation was aborted, no order exists;
     *   - `已阻断`     : a real signal was evaluated and rejected by a named gate.
     *
     * `key` is the stable semantics tag (used for counting and by tests);
     * `cls` / `text` are presentation only.
     *
     * CSS note: `badge-cancel` / `badge-freeze` are NEW class hooks with no rule
     * yet in `static/css/style.css` (that file was outside this task's file
     * ownership). Each new badge therefore also carries an existing class
     * (`badge-sell` for the cancelled entry, `badge-hold` for the freeze) so it
     * renders legibly today, while the distinct hook is available for a later
     * stylesheet pass. Emoji + wording already make the three states
     * distinguishable without any CSS change.
     */
    function resolveTicketActionBadge(row) {
        const act = String((row && row.action) || "HOLD").trim().toUpperCase();
        const blocking = String((row && row.blocking_reason) || "").trim().toUpperCase();

        // A real liquidation is an `action`, never a weight comparison.
        if (act === "SELL") {
            return { key: "SELL", cls: "badge badge-sell", text: "🔴 SELL (卖出)" };
        }
        if (act === "BUY") {
            return { key: "BUY", cls: "badge badge-buy", text: "🟢 BUY (买入)" };
        }
        // (L2.20) A cancelled PENDING_ENTRY holds nothing and traded nothing. It
        // used to fall through to the generic "⚪ HOLD (维持)" badge -- literally
        // the opposite of what happened.
        if (act === "CANCEL_PENDING") {
            return {
                key: "CANCEL_PENDING",
                cls: "badge badge-sell badge-cancel",
                text: "⛔ 已取消开仓 (CANCEL_PENDING)",
            };
        }
        // (L2.25) Closed market: nothing was evaluated at all. Neither "held" nor
        // "filtered by a signal" -- a third state.
        if (blocking === "MARKET_CLOSED_FREEZE") {
            return {
                key: "MARKET_CLOSED_FREEZE",
                cls: "badge badge-hold badge-freeze",
                text: "🕒 休市未评估 (NOT EVALUATED)",
            };
        }
        // A real signal was evaluated and rejected by a named gate.
        if (act === "HOLD_FILTERED" || (blocking !== "" && blocking !== "NONE")) {
            const label = BLOCKING_REASON_LABELS[blocking] || "";
            return {
                key: "HOLD_FILTERED",
                cls: "badge badge-hold-filtered",
                text: label ? `🟡 HOLD (${label})` : "🟡 HOLD (锁仓/过滤)",
            };
        }
        if (act.includes("CASH") || act.includes("SWEEP") || act.includes("RELEASE")) {
            return {
                key: "CASH",
                cls: "badge badge-sweep",
                text: act.includes("RELEASE") ? "💰 CASH RELEASE" : "💰 CASH SWEEP",
            };
        }
        return { key: "HOLD", cls: "badge badge-hold", text: "⚪ HOLD (维持)" };
    }

    function escapeHtml(value) {
        if (value === null || value === undefined) return "";
        return String(value)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    // -------------------------------------------------------------------------
    // WV1 -- weight cells are PASSED THROUGH, never recomputed.
    //
    // The ticket artifact already carries three target coordinates per row:
    // `target_weight` (the delivered/ticket coordinate the engine trades, after
    // lot-rounding), `target_weight_model` (post-Stage-1/vol-cap/lifecycle/min-entry
    // target before lot rounding, also forced to 0.0 by vol-ceiling force-exit), and
    // `target_weight_effective` (post-lot-rounding delivered weight).
    // The page only formats them; it must never re-derive one from another.
    //
    // An ABSENT key and a genuine `0.0` are different facts and must look
    // different: a run that never produced a model coordinate has nothing to
    // show (`--`), whereas `target_weight_model == 0.0` is the decisive evidence
    // that the model itself wanted the name gone (the 2026-11-25 `600362.SH`
    // case -- three positive sleeve shares, yet the blend's final target is 0).
    function formatWeightPct(value) {
        if (value === null || value === undefined || value === "") return "--";
        const num = Number(value);
        if (!Number.isFinite(num)) return "--";
        return `${(num * 100).toFixed(1)}%`;
    }

    function buildWeightPctCell(value, label, extraClass) {
        const td = document.createElement("td");
        td.className = "text-right font-mono";
        if (extraClass) td.classList.add(extraClass);
        td.setAttribute("data-label", label);
        const text = formatWeightPct(value);
        td.textContent = text;
        if (text === "--") td.classList.add("text-muted");
        return td;
    }

    function _resolveVoidedEntryForSymbol(voidedTicket, symbol) {
        if (!voidedTicket || typeof voidedTicket !== "object") return null;
        const symUpper = String(symbol || "").trim().toUpperCase();
        if (!symUpper) return null;
        if (!Object.prototype.hasOwnProperty.call(voidedTicket, "voided_symbols")) {
            return {
                whole_ticket: true,
                reason: voidedTicket.reason || "整票已作废",
                note: voidedTicket.note || "",
            };
        }
        const vs = voidedTicket.voided_symbols;
        if (vs && !Array.isArray(vs) && typeof vs === "object") {
            for (const [k, v] of Object.entries(vs)) {
                if (String(k).trim().toUpperCase() === symUpper) {
                    return Object.assign({ whole_ticket: false }, (v && typeof v === "object") ? v : { symbol: symUpper });
                }
            }
            return null;
        }
        if (Array.isArray(vs)) {
            for (const item of vs) {
                const itemSym = (item && typeof item === "object")
                    ? String(item.symbol || "").trim().toUpperCase()
                    : String(item || "").trim().toUpperCase();
                if (itemSym === symUpper) {
                    return Object.assign({ whole_ticket: false }, (item && typeof item === "object") ? item : { symbol: symUpper });
                }
            }
        }
        return null;
    }

    function openVoidTicketModal(row) {
        if (!el.modalVoidTicket || !row) return;
        state.pendingVoidRow = row;
        const sym = String(row.symbol || "").trim().toUpperCase();
        const name = resolveStockDisplayName(row.symbol, row.name);
        const verdict = resolveTicketActionBadge(row);
        const deltaSh = row.delta_shares !== undefined && row.delta_shares !== null ? row.delta_shares : (row.shares || 0);
        if (el.voidTicketSummary) {
            el.voidTicketSummary.textContent = `${sym} (${name}) | ${verdict.key} | 股数: ${deltaSh > 0 ? "+" : ""}${Number(deltaSh).toLocaleString()}`;
        }
        if (el.voidTicketReason) el.voidTicketReason.value = "";
        if (el.voidTicketNote) el.voidTicketNote.value = "";
        el.modalVoidTicket.classList.add("active");
        if (el.voidTicketReason) el.voidTicketReason.focus();
    }

    function closeVoidTicketModal() {
        if (el.modalVoidTicket) el.modalVoidTicket.classList.remove("active");
        state.pendingVoidRow = null;
    }

    async function submitVoidTicketSymbol() {
        const row = state.pendingVoidRow;
        if (!row) return;
        const reason = el.voidTicketReason ? el.voidTicketReason.value.trim() : "";
        const note = el.voidTicketNote ? el.voidTicketNote.value.trim() : "";
        if (!reason) {
            showToast("请填写作废理由！", "warning");
            if (el.voidTicketReason) el.voidTicketReason.focus();
            return;
        }

        const keys = getActiveKeys();
        const dateStr = (el.inputDate && el.inputDate.value) ? el.inputDate.value.trim() : state.currentDate;
        const payload = {
            symbol: String(row.symbol || "").trim().toUpperCase(),
            reason,
            note,
            date_str: dateStr,
            instance: state.activeRunInstance || null,
            voided_by: "operator",
        };
        if (state.activeRunMatrixId || state.mode === "multi") {
            payload.matrix_id = state.activeRunMatrixId || state.selectedMatrixId || null;
        } else {
            payload.strategy_key = keys.stratKey || null;
            payload.universe_key = keys.univKey || null;
        }

        if (el.btnConfirmVoidTicket) el.btnConfirmVoidTicket.disabled = true;
        try {
            const res = await fetch("/api/tickets/void", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            const resp = await res.json();
            if (!res.ok) {
                throw new Error((resp && (resp.detail || resp.message)) || `作废失败 (HTTP ${res.status})`);
            }
            state.activeVoidedTicket = resp.voided_ticket || null;
            renderTradingTicket(state.activeTicket, state.activeVoidedTicket);
            if (resp.post_holdings && typeof resp.post_holdings === "object") {
                state.holdings = resp.post_holdings;
                renderHoldingsTable(resp.post_holdings, null, state.entryPrices);
            }
            closeVoidTicketModal();
            showToast(`已作废 ${payload.symbol} 订单（原票据与历史归档保持不可变）`, "success");
        } catch (err) {
            showToast(`作废失败: ${err.message || err}`, "error");
        } finally {
            if (el.btnConfirmVoidTicket) el.btnConfirmVoidTicket.disabled = false;
        }
    }

    function renderTradingTicket(ticketRows, voidedTicket = state.activeVoidedTicket) {
        el.tbodyOrders.innerHTML = "";
        if (!ticketRows || ticketRows.length === 0) {
            el.tbodyOrders.innerHTML = '<tr><td colspan="14" class="text-center text-muted">今日无需执行任何调仓指令</td></tr>';
            el.ticketSummaryText.textContent = "今日无需调仓 (No trades required).";
            return;
        }

        let buysCount = 0;
        let sellsCount = 0;
        let totalBuyVal = 0.0;
        let totalSellVal = 0.0;

        ticketRows.forEach(r => {
            const tr = document.createElement("tr");
            const verdict = resolveTicketActionBadge(r);
            const rawDeltaShares = r.delta_shares !== undefined && r.delta_shares !== null ? r.delta_shares : (r.shares || 0);
            const isActionableOrder = (verdict.key === "BUY" || verdict.key === "SELL") && Math.abs(Number(rawDeltaShares) || 0) > 0;
            const voidedEntry = isActionableOrder ? _resolveVoidedEntryForSymbol(voidedTicket, r.symbol) : null;

            // Action Badge -- single source of truth for the row verdict
            // (L2.25). Counting only ever counts what will actually trade, and it
            // keys off the same `verdict.key` that picks the badge, so the badge
            // and the summary totals can never disagree.
            const tdAct = document.createElement("td");
            tdAct.setAttribute("data-label", "动作");
            tdAct.classList.add("col-action", "col-header-group");
            const badge = document.createElement("span");
            badge.className = verdict.cls;
            badge.setAttribute("data-action-state", verdict.key);
            badge.textContent = verdict.text;
            if (!voidedEntry) {
                if (verdict.key === "SELL") {
                    sellsCount++;
                    totalSellVal += Math.abs(r.trade_value || 0);
                } else if (verdict.key === "BUY") {
                    buysCount++;
                    totalBuyVal += Math.abs(r.trade_value || 0);
                }
            }
            tdAct.appendChild(badge);
            if (voidedEntry) {
                tr.style.opacity = "0.6";
                tr.classList.add("ticket-row-voided");
                const voidBadge = document.createElement("span");
                voidBadge.className = "badge badge-secondary ms-1";
                voidBadge.textContent = "⛔ VOIDED (已作废)";
                const tipParts = [];
                if (voidedEntry.reason) tipParts.push(`理由: ${voidedEntry.reason}`);
                if (voidedEntry.note) tipParts.push(`备注: ${voidedEntry.note}`);
                if (tipParts.length > 0) voidBadge.title = tipParts.join(" | ");
                tdAct.appendChild(voidBadge);
            }

            const tdSym = document.createElement("td");
            tdSym.className = "font-mono";
            tdSym.setAttribute("data-label", "标的代码");
            tdSym.textContent = r.symbol;

            const tdName = document.createElement("td");
            tdName.setAttribute("data-label", "标的名称");
            tdName.textContent = resolveStockDisplayName(r.symbol, r.name);

            const tdPrice = document.createElement("td");
            tdPrice.className = "text-right font-mono";
            tdPrice.setAttribute("data-label", "现价");
            tdPrice.textContent = r.price ? r.price.toFixed(2) : "--";

            const tdLimitPrice = document.createElement("td");
            tdLimitPrice.className = "text-right font-mono";
            tdLimitPrice.setAttribute("data-label", "建议限价 / 被动支撑");
            const _hasLimit = r.suggested_limit_price !== null && r.suggested_limit_price !== undefined && String(r.suggested_limit_price).trim() !== "" && Number.isFinite(Number(r.suggested_limit_price));
            if (_hasLimit) {
                const limitMain = document.createElement("div");
                let limitText = Number(r.suggested_limit_price).toFixed(2);
                const dr = (r.detail_reason && typeof r.detail_reason === "object") ? r.detail_reason : {};
                const bufPct = dr.limit_buffer_pct;
                const bufSrc = dr.limit_buffer_source;
                if (bufPct !== null && bufPct !== undefined && String(bufPct).trim() !== "" && Number.isFinite(Number(bufPct))) {
                    const actUpper = String(r.action || "").toUpperCase();
                    const sign = actUpper === "SELL" ? "-" : "+";
                    const srcLabel = bufSrc === "sigma_20" ? "σ20" : "flat";
                    limitText += ` (${sign}${(Number(bufPct) * 100).toFixed(2)}% ${srcLabel})`;
                }
                limitMain.textContent = limitText;
                tdLimitPrice.appendChild(limitMain);
                const _hasPassive = r.passive_support_limit_price !== null && r.passive_support_limit_price !== undefined && String(r.passive_support_limit_price).trim() !== "" && Number.isFinite(Number(r.passive_support_limit_price));
                if (_hasPassive) {
                    const sub = document.createElement("div");
                    sub.className = "text-muted";
                    sub.style.fontSize = "11px";
                    sub.textContent = `支撑 ${Number(r.passive_support_limit_price).toFixed(2)}`;
                    if (r.passive_support_basis) {
                        sub.title = `passive_support_basis: ${r.passive_support_basis}`;
                    }
                    tdLimitPrice.appendChild(sub);
                }
            } else {
                tdLimitPrice.textContent = "--";
            }

            const tdCurW = document.createElement("td");
            tdCurW.className = "text-right font-mono";
            tdCurW.setAttribute("data-label", "当前仓位");
            tdCurW.textContent = `${((r.current_weight || 0) * 100).toFixed(1)}%`;

            const tdTgtW = buildWeightPctCell(r.target_weight, "目标仓位");

            // WV1: model target (post-blend/lifecycle, before lot rounding) then
            // delivered weight (post-lot-rounding), rendered straight from the artifact
            // so the four weight columns read current -> model -> delivered -> delta.
            const tdTgtModelW = buildWeightPctCell(r.target_weight_model, "生命周期后目标(取整前)", "col-weight-model");
            const tdTgtEffW = buildWeightPctCell(r.target_weight_effective, "交付权重(取整后)", "col-weight-effective");

            const tdDeltaW = document.createElement("td");
            tdDeltaW.className = "text-right font-mono";
            tdDeltaW.setAttribute("data-label", "权重变动");
            const delta = (r.delta_weight || 0) * 100;
            tdDeltaW.textContent = `${delta >= 0 ? "+" : ""}${delta.toFixed(1)}%`;
            if (delta > 0.01) tdDeltaW.classList.add("text-success");
            else if (delta < -0.01) tdDeltaW.classList.add("text-danger");

            const tdShares = document.createElement("td");
            tdShares.className = "text-right font-mono";
            tdShares.setAttribute("data-label", "净交易股数");
            const deltaShares = r.delta_shares || 0;
            tdShares.textContent = deltaShares !== 0 ? `${deltaShares > 0 ? "+" : ""}${deltaShares.toLocaleString()}` : "0";

            // Internal Crossing Column
            const tdCrossed = document.createElement("td");
            tdCrossed.className = "text-right font-mono";
            tdCrossed.setAttribute("data-label", "内部对冲");
            const crossedSh = r.crossed_shares || 0;
            if (crossedSh > 0) {
                const sp = document.createElement("span");
                sp.className = "badge badge-crossed font-mono";
                sp.textContent = `⚡ ${crossedSh.toLocaleString()} 股`;
                tdCrossed.appendChild(sp);
            } else {
                tdCrossed.textContent = "--";
                tdCrossed.classList.add("text-muted");
            }

            const tdVal = document.createElement("td");
            tdVal.className = "text-right font-mono";
            tdVal.setAttribute("data-label", "预估交易额");
            const tradeVal = r.trade_value || 0;
            tdVal.textContent = tradeVal !== 0 ? `¥${Math.abs(tradeVal).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}` : "--";

            // Reason / Narrative Column
            const tdReason = document.createElement("td");
            tdReason.className = "text-muted col-reason-group";
            tdReason.setAttribute("data-label", "调仓动因");
            tdReason.style.fontSize = "11px";
            const reasonText = r.summary_reason || r.reason || (verdict.key === "SELL" ? "目标调降卖出" : (verdict.key === "BUY" ? "增配开仓买入" : "维持"));
            tdReason.textContent = reasonText;

            const btnDetail = document.createElement("button");
            btnDetail.type = "button";
            btnDetail.className = "btn btn-sm btn-outline-info ms-2 py-0 px-1 btn-order-detail";
            btnDetail.textContent = "🔍 详细动因";
            btnDetail.addEventListener("click", (e) => {
                e.stopPropagation();
                showOrderDetailModal(r);
            });
            tdReason.appendChild(btnDetail);

            if (isActionableOrder) {
                if (voidedEntry) {
                    const btnVoided = document.createElement("button");
                    btnVoided.type = "button";
                    btnVoided.className = "btn btn-sm btn-outline-secondary ms-2 py-0 px-1 btn-void-ticket";
                    btnVoided.textContent = "⛔ 已作废";
                    btnVoided.disabled = true;
                    if (voidedEntry.reason) btnVoided.title = `作废理由: ${voidedEntry.reason}`;
                    tdReason.appendChild(btnVoided);
                } else {
                    const btnVoid = document.createElement("button");
                    btnVoid.type = "button";
                    btnVoid.className = "btn btn-sm btn-outline-danger ms-2 py-0 px-1 btn-void-ticket";
                    btnVoid.textContent = "🗑️ 作废";
                    btnVoid.addEventListener("click", (e) => {
                        e.stopPropagation();
                        openVoidTicketModal(r);
                    });
                    tdReason.appendChild(btnVoid);
                }
            }

            tr.appendChild(tdAct);
            tr.appendChild(tdSym);
            tr.appendChild(tdName);
            tr.appendChild(tdPrice);
            tr.appendChild(tdLimitPrice);
            tr.appendChild(tdCurW);
            tr.appendChild(tdTgtW);
            tr.appendChild(tdTgtModelW);
            tr.appendChild(tdTgtEffW);
            tr.appendChild(tdDeltaW);
            tr.appendChild(tdShares);
            tr.appendChild(tdCrossed);
            tr.appendChild(tdVal);
            tr.appendChild(tdReason);

            el.tbodyOrders.appendChild(tr);
        });

        if (state.activeFrictionSavings && (state.activeFrictionSavings.total_crossed_shares || 0) > 0) {
            const cSh = state.activeFrictionSavings.total_crossed_shares || 0;
            const fSav = state.activeFrictionSavings.total_friction_saved || 0;
            el.ticketSummaryText.textContent = `调仓计划: 卖出 ${sellsCount} 只 (~¥${totalSellVal.toLocaleString()}) | 买入 ${buysCount} 只 (~¥${totalBuyVal.toLocaleString()}) | 内部对冲化解 ${cSh.toLocaleString()} 股 (免摩擦 ¥${fSav.toFixed(2)})`;
        } else {
            el.ticketSummaryText.textContent = `调仓计划: 卖出 ${sellsCount} 只 (~¥${totalSellVal.toLocaleString()}) | 买入 ${buysCount} 只 (~¥${totalBuyVal.toLocaleString()})`;
        }
    }

    // -------------------------------------------------------------------------
    // Historical Date Viewer (Scoped to Strategy & Universe)
    // -------------------------------------------------------------------------
    async function loadHistoricalDate(dateStr, stratKey = null, univKey = null) {
        if (!dateStr) return null;
        const keys = getActiveKeys();
        const sk = stratKey || keys.stratKey;
        const uk = univKey || keys.univKey;
        if (!sk || !uk) {
            showToast("请先选择策略与标的池以查看归档！", "warning");
            return null;
        }

        state.isHistoricalView = true;
        setConsoleStatus(`查看历史归档: ${dateStr}`, false);
        logConsole(`\n[ARCHIVE] 加载策略「${keys.stratName}」标的池「${keys.univName}」日期 ${dateStr} 的历史记录...`);

        try {
            const res = await fetch(`/api/runs/${encodeURIComponent(sk)}/${encodeURIComponent(uk)}/${encodeURIComponent(dateStr)}`, { cache: "no-store" });
            if (!res.ok) throw new Error("无法加载该日期的历史归档");
            const bundle = await res.json();

            // (2026-12-01) Seed the operator costs for THIS archived date before painting.
            await syncEntryPricesForPanel(dateStr);
            renderRunBundle(bundle);

            el.inputDate.value = dateStr;
            if (el.selectHistoryDate) {
                el.selectHistoryDate.value = dateStr;
            }
            logConsole(`[ARCHIVE] 成功加载 ${dateStr} 实盘运行快照 (含持仓、状态与工单)`);
            return bundle;
        } catch (err) {
            logConsole(`[ERROR] 加载历史归档失败: ${err.message || err}`);
            throw err;
        }
    }

    async function onLoadDateClicked() {
        const keys = getActiveKeys();
        if (!keys.isBothSelected) {
            showToast("请先选择策略与标的池以查看归档！", "warning");
            return;
        }
        const dateStr = el.selectHistoryDate.value;
        if (!dateStr) return;
        await handleDateSelected(dateStr, true);
    }

    function onTodayViewClicked() {
        showAllFourSegments(true);
    }

    function downloadTicketCsv() {
        const keys = getActiveKeys();
        const dateVal = el.inputDate.value || state.currentDate;
        if (state.mode === "multi") {
            const matrixId = (el.selectMultiMatrix && el.selectMultiMatrix.value) || state.selectedMatrixId || "tri_core_blend";
            window.open(`/api/deploy/multi/latest/csv?matrix_id=${encodeURIComponent(matrixId)}&date=${encodeURIComponent(dateVal)}`, "_blank");
        } else if (keys.isBothSelected) {
            window.open(`/api/runs/${encodeURIComponent(keys.stratKey)}/${encodeURIComponent(keys.univKey)}/${encodeURIComponent(dateVal)}/csv`, "_blank");
        } else {
            window.open(`/api/runs/${encodeURIComponent(dateVal)}/csv`, "_blank");
        }
    }

    // -------------------------------------------------------------------------
    // Modals: Custom Universe & Settings
    // -------------------------------------------------------------------------
    function openSaveUniverseModal() {
        const raw = el.textCustomSymbols.value.trim();
        const syms = raw.split(/[\s,;\n]+/).filter(s => s && s.trim());
        if (syms.length === 0) {
            alert("请先在标的代码框中输入至少一个标的代码！");
            return;
        }

        el.previewCustomSymbols.innerHTML = "";
        syms.forEach(s => {
            const span = document.createElement("span");
            span.className = "symbol-tag";
            span.textContent = s.toUpperCase();
            el.previewCustomSymbols.appendChild(span);
        });

        el.inputCustomUnivName.value = "";
        el.inputCustomUnivDesc.value = "";
        el.modalSaveUniverse.classList.add("active");
    }

    async function confirmSaveUniverse() {
        const name = el.inputCustomUnivName.value.trim();
        const desc = el.inputCustomUnivDesc.value.trim();
        const raw = el.textCustomSymbols.value.trim();
        const syms = raw.split(/[\s,;\n]+/).filter(s => s && s.trim());

        if (!name) {
            alert("请输入标的池名称！");
            return;
        }

        try {
            const res = await fetch("/api/universes", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name, description: desc, symbols: syms }),
            });
            const created = await res.json();
            el.modalSaveUniverse.classList.remove("active");
            logConsole(`[SUCCESS] 自选标的池 '${name}' 已保存 (${syms.length} 标的)`);
            await loadConfig();
        } catch (err) {
            alert(`保存失败: ${err}`);
        }
    }

    async function openSettingsModal() {
        try {
            const res = await fetch("/api/settings");
            const cfg = await res.json();

            document.getElementById("cfg-repo-root").value = cfg.repo_root || "";
            document.getElementById("cfg-strategy-dir").value = cfg.strategy_dir || "";
            document.getElementById("cfg-universe-dir").value = cfg.universe_dir || "";
            document.getElementById("cfg-data-dir").value = cfg.data_dir || "";
            document.getElementById("cfg-archive-dir").value = cfg.archive_dir || "";
            document.getElementById("cfg-stage1-script").value = cfg.stage1_script || "";
            document.getElementById("cfg-stage2-script").value = cfg.stage2_script || "";
            document.getElementById("cfg-python-bin").value = cfg.python_executable || "";
            const cfgProv = document.getElementById("cfg-default-provider");
            if (cfgProv && cfg.default_data_provider) {
                cfgProv.value = cfg.default_data_provider;
            }

            el.modalSettings.classList.add("active");
        } catch (err) {
            alert(`读取配置失败: ${err}`);
        }
    }

    async function saveSettings() {
        const payload = {
            repo_root: document.getElementById("cfg-repo-root").value.trim(),
            strategy_dir: document.getElementById("cfg-strategy-dir").value.trim(),
            universe_dir: document.getElementById("cfg-universe-dir").value.trim(),
            data_dir: document.getElementById("cfg-data-dir").value.trim(),
            archive_dir: document.getElementById("cfg-archive-dir").value.trim(),
            stage1_script: document.getElementById("cfg-stage1-script").value.trim(),
            stage2_script: document.getElementById("cfg-stage2-script").value.trim(),
            python_executable: document.getElementById("cfg-python-bin").value.trim(),
            default_data_provider: document.getElementById("cfg-default-provider")?.value || "marketdb",
        };

        try {
            const res = await fetch("/api/settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            await res.json();
            el.modalSettings.classList.remove("active");
            logConsole("[SUCCESS] 系统路径与配置已更新");
            await loadConfig();
        } catch (err) {
            alert(`保存设置失败: ${err}`);
        }
    }

    // -------------------------------------------------------------------------
    // Modals: Multi-Strategy Matrix & Virtual Sub-Ledgers
    // -------------------------------------------------------------------------
    function openMatrixModal() {
        if (!el.inputMatrixPreset) return;
        el.inputMatrixPreset.innerHTML = "";
        (state.multiConfigs || []).forEach(cfg => {
            const opt = document.createElement("option");
            opt.value = cfg.matrix_id;
            opt.textContent = `${cfg.name || cfg.matrix_id} (${cfg.matrix_id})`;
            el.inputMatrixPreset.appendChild(opt);
        });

        const activeId = (el.selectMultiMatrix && el.selectMultiMatrix.value) || state.selectedMatrixId || "tri_core_blend";
        el.inputMatrixPreset.value = activeId;

        renderMatrixWeightInputs(activeId);
        if (!el.inputMatrixPreset._hasMatrixChangeListener) {
            el.inputMatrixPreset.addEventListener("change", () => {
                renderMatrixWeightInputs(el.inputMatrixPreset.value);
            });
            el.inputMatrixPreset._hasMatrixChangeListener = true;
        }

        if (el.modalMatrixConfig) el.modalMatrixConfig.classList.add("active");
    }

    function renderMatrixWeightInputs(matrixId) {
        if (!el.containerStrategyWeights) return;
        el.containerStrategyWeights.innerHTML = "";
        const cfg = (state.multiConfigs || []).find(c => c.matrix_id === matrixId);
        if (!cfg || !cfg.strategies || cfg.strategies.length === 0) {
            el.containerStrategyWeights.innerHTML = '<div class="text-muted text-center" style="padding: 10px;">暂无该矩阵的子策略配置</div>';
            return;
        }

        cfg.strategies.forEach(st => {
            const row = document.createElement("div");
            row.className = "strategy-weight-row";

            const label = document.createElement("div");
            label.className = "strat-name";
            label.innerHTML = `${st.name || st.key} <span class="text-muted font-mono" style="font-size:11px;">(${st.key})</span>`;

            const inputWrap = document.createElement("div");
            inputWrap.style.display = "flex";
            inputWrap.style.alignItems = "center";
            inputWrap.style.gap = "4px";

            const input = document.createElement("input");
            input.type = "number";
            input.min = "0";
            input.max = "100";
            input.step = "5";
            input.className = "form-input strat-weight-input font-mono text-right";
            input.dataset.stratKey = st.key;
            input.dataset.stratName = st.name || st.key;
            input.value = Math.round((st.capital_weight || 0) * 100);

            const suffix = document.createElement("span");
            suffix.className = "text-muted font-mono";
            suffix.style.fontSize = "12px";
            suffix.textContent = "%";

            inputWrap.appendChild(input);
            inputWrap.appendChild(suffix);

            row.appendChild(label);
            row.appendChild(inputWrap);
            el.containerStrategyWeights.appendChild(row);
        });
    }

    async function saveMatrixConfig() {
        const matrixId = el.inputMatrixPreset ? el.inputMatrixPreset.value : (state.selectedMatrixId || "tri_core_blend");
        const weightInputs = el.containerStrategyWeights ? el.containerStrategyWeights.querySelectorAll(".strat-weight-input") : [];
        if (!weightInputs || weightInputs.length === 0) return;

        let totalWeight = 0;
        const strategies = [];
        weightInputs.forEach(inp => {
            const wVal = parseFloat(inp.value) || 0;
            totalWeight += wVal;
            strategies.push({
                key: inp.dataset.stratKey,
                name: inp.dataset.stratName || inp.dataset.stratKey,
                capital_weight: wVal / 100.0,
            });
        });

        if (totalWeight <= 0) {
            alert("子策略权重加和必须大于 0%！");
            return;
        }

        try {
            const payload = {
                matrix_id: matrixId,
                strategies: strategies,
            };
            const res = await fetch("/api/multi-strategy/configs", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            if (!res.ok) {
                const errData = await res.json().catch(() => ({}));
                throw new Error(errData.detail || "保存配置失败");
            }
            const updatedList = await res.json();
            state.multiConfigs = updatedList;

            // Update main matrix dropdown options if modified
            populateMultiStrategySelect(state.multiConfigs);

            if (el.modalMatrixConfig) el.modalMatrixConfig.classList.remove("active");
            showToast("✅ 协同资金矩阵权重已保存生效！", "success");
            logConsole(`[CONFIG] 矩阵「${matrixId}」配置已更新并固化，当前权重: ${strategies.map(s => `${s.key}: ${(s.capital_weight * 100).toFixed(0)}%`).join(", ")}`);
        } catch (err) {
            alert(`保存矩阵权重失败: ${err.message || err}`);
        }
    }

    function openSubLedgersModal() {
        if (!el.containerSubLedgersContent) return;
        const ledgers = state.activeSubLedgers;
        if (!ledgers || Object.keys(ledgers).length === 0) {
            el.containerSubLedgersContent.innerHTML = '<p class="text-muted text-center" style="padding: 24px;">当前尚无子策略虚拟账本数据。<br>请在「多策略协同」模式下执行净额调仓后查看。</p>';
            if (el.modalSubLedgers) el.modalSubLedgers.classList.add("active");
            return;
        }

        el.containerSubLedgersContent.innerHTML = "";
        const grid = document.createElement("div");
        grid.className = "subledger-grid";

        Object.values(ledgers).forEach(ledger => {
            const col = document.createElement("div");
            col.className = "subledger-col";

            const h4 = document.createElement("h4");
            h4.innerHTML = `<span>${ledger.strategy_name || ledger.strategy_key}</span> <span class="badge badge-sm badge-go" style="float:right;">${((ledger.capital_weight || 0) * 100).toFixed(0)}% 资本</span>`;
            col.appendChild(h4);

            const statsDiv = document.createElement("div");
            statsDiv.style.fontSize = "12px";
            statsDiv.style.marginBottom = "10px";
            statsDiv.style.lineHeight = "1.6";
            statsDiv.innerHTML = `
                <div>分配总资本: <strong class="font-mono">¥${(ledger.allocated_nav || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</strong></div>
                <div>股票持仓市值: <span class="font-mono text-primary">¥${(ledger.virtual_equity_value || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</span> (${((ledger.equity_ratio || 0) * 100).toFixed(1)}%)</div>
                <div>虚拟保留现金: <span class="font-mono text-muted">¥${(ledger.virtual_cash || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</span> (${((ledger.cash_ratio || 0) * 100).toFixed(1)}%)</div>
            `;
            col.appendChild(statsDiv);

            const tableContainer = document.createElement("div");
            tableContainer.style.maxHeight = "220px";
            tableContainer.style.overflowY = "auto";

            const holdings = ledger.holdings || {};
            const syms = Object.keys(holdings);

            if (syms.length === 0) {
                tableContainer.innerHTML = '<div class="text-muted text-center" style="font-size: 11px; padding: 10px;">当前子策略持有 100% 现金，无持股</div>';
            } else {
                const table = document.createElement("table");
                table.className = "data-table";
                table.style.fontSize = "11px";
                table.innerHTML = `
                    <thead>
                        <tr>
                            <th>标的代码</th>
                            <th>标的名称</th>
                            <th class="text-right">子账本持股</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${syms.map(sym => {
                            const sh = holdings[sym];
                            const name = resolveStockDisplayName(sym, sym);
                            return `
                                <tr>
                                    <td class="font-mono">${sym}</td>
                                    <td>${name}</td>
                                    <td class="text-right font-mono">${(sh || 0).toLocaleString()} 股</td>
                                </tr>
                            `;
                        }).join("")}
                    </tbody>
                `;
                tableContainer.appendChild(table);
            }

            col.appendChild(tableContainer);
            grid.appendChild(col);
        });

        el.containerSubLedgersContent.appendChild(grid);
        if (el.modalSubLedgers) el.modalSubLedgers.classList.add("active");
    }

    // -------------------------------------------------------------------------
    // Order Detail & Multi-Dimensional Reason Modal
    // -------------------------------------------------------------------------
    // WV1 -- the dimension-signal block renders sub-strategy SHARES of the held
    // book, not direction scores and not cross-sectional ranking. The bare table
    // (header `模型输出权重`) read as a directional verdict, which is exactly how
    // the 2026-11-25 `600362.SH` row got misread: three positive shares
    // (0.2 / 0.1667 / 0.1429) next to a final model target of 0.0.
    // The caption is display copy only -- every number still comes from
    // `detail_reason.dimension_signals` untouched.
    function buildDimensionSignalsHtml(dr) {
        const dims = (dr || {}).dimension_signals || {};
        const dimEntries = Object.entries(dims);
        if (dimEntries.length === 0) {
            return '<span class="text-muted">单策略单一维度信号</span>';
        }
        let dTable = '<div class="dimension-signals-caption">子策略组合权重，非方向信号</div>'
            + '<div class="dimension-signals-note text-muted">下表百分比为各子策略 / 因子维度各自组合内分配给该标的的权重（各路独立口径，跨路合计不等于 100%），不代表方向投票或候选池排序分数，且未经生命周期与风控过滤。</div>'
            + '<table class="order-detail-table"><thead><tr><th>子策略 / 因子维度</th><th>子策略权重</th><th>配置状态</th></tr></thead><tbody>';
        dimEntries.forEach(([dName, dWeight]) => {
            const safeName = escapeHtml(dName);
            const wVal = parseFloat(dWeight) || 0;
            const pct = (wVal * 100).toFixed(1);
            if (dName === "macro_breadth_thrust") {
                const titleHtml = `<code style="color: #38bdf8;">🚀 宏观动量冲力预部署 (Macro Breadth Thrust)</code><div class="text-muted" style="font-size: 11px; margin-top: 2px;">大盘动量冲力 ≥ 60% 时，将闲置资金自动配置于 20日 ROC 强势龙头，杜绝现金拖累。</div>`;
                const tag = '<span class="badge badge-go">冲力预部署</span>';
                dTable += `<tr><td>${titleHtml}</td><td class="font-mono"><strong>${pct}%</strong></td><td>${tag}</td></tr>`;
            } else {
                const tag = wVal > 0.05
                    ? '<span class="badge badge-go">高配 (>5%)</span>'
                    : (wVal > 0.0 ? '<span class="badge badge-sweep">轻配 (0-5%]</span>' : '<span class="badge badge-hold">未配置 (0%)</span>');
                dTable += `<tr><td><code style="color: #cbd5e1;">${safeName}</code></td><td class="font-mono"><strong>${pct}%</strong></td><td>${tag}</td></tr>`;
            }
        });
        dTable += '</tbody></table>';
        return dTable;
    }

    function showOrderDetailModal(ticket) {
        if (!el.modalOrderDetail || !ticket) return;

        // 1. Symbol & Name Title
        const displayName = resolveStockDisplayName(ticket.symbol, ticket.name);
        if (el.modalOrderSymbol) {
            el.modalOrderSymbol.textContent = `${ticket.symbol} (${displayName})`;
        }

        let dr = ticket.detail_reason || {};
        if (typeof dr === "string") {
            try {
                dr = JSON.parse(dr);
            } catch (e) {
                dr = { summary_reason: dr };
            }
        }

        // 2. Summary Reason
        if (el.modalSummaryReason) {
            const summary = dr.summary_reason || ticket.summary_reason || ticket.reason || "最优目标权重维持";
            el.modalSummaryReason.innerHTML = `<div style="font-weight: 600; color: #38bdf8; font-size: 13px;">${escapeHtml(summary)}</div>`;
        }

        // 3. Strategy Version
        if (el.modalStrategyVersion) {
            const stratVer = ticket.strategy_version || "1.0.0";
            const baseVer = ticket.base_version;
            let vHtml = `<span class="badge badge-go font-mono">策略版本: v${escapeHtml(stratVer)}</span>`;
            if (baseVer) {
                vHtml += ` <span class="badge badge-sweep font-mono ms-2">基类版本: v${escapeHtml(baseVer)}</span>`;
            }
            el.modalStrategyVersion.innerHTML = vHtml;
        }

        // 4. Dimension Signals
        if (el.modalDimensionSignals) {
            el.modalDimensionSignals.innerHTML = buildDimensionSignalsHtml(dr);
        }

        // 5. Risk Checks & Gating
        if (el.modalRiskChecks) {
            const ic = dr.inertia_check || {};
            const hl = dr.holding_lock || {};
            const cd = dr.cooldown_status || {};
            const st = dr.sector_throttle || {};
            const mg = dr.macro_gate || {};

            // UPLSM Lifecycle State & Fast-Path detection
            const ls = dr.lifecycle_state || ticket.lifecycle_state || {};
            const rawState = ls.state || dr.state_after || ticket.state_after || dr.uplsm_state || ticket.uplsm_state || dr.position_state || ticket.position_state || "";
            const validUplsmStates = ["HELD_GESTATION", "HELD_ACTIVE", "COOLDOWN", "PENDING_ENTRY", "PENDING_EXIT", "FLAT"];
            const uplsmState = validUplsmStates.includes(rawState) ? rawState : (rawState && validUplsmStates.find(s => rawState.toUpperCase().includes(s)) || "");
            const fastPath = dr.fast_path_triggered || ticket.fast_path_triggered || (dr.lifecycle_decision && dr.lifecycle_decision.fast_path_triggered) || "";

            let bannerHtml = '';
            if (uplsmState || fastPath) {
                let badgeClass = "badge-hold";
                let stateNameCn = uplsmState;
                if (uplsmState === "HELD_ACTIVE") {
                    badgeClass = "badge-go";
                    stateNameCn = "成熟持仓 (HELD_ACTIVE)";
                } else if (uplsmState === "HELD_GESTATION") {
                    badgeClass = "badge-sweep";
                    stateNameCn = "培育观察期 (HELD_GESTATION)";
                } else if (uplsmState === "COOLDOWN") {
                    badgeClass = "badge-caution";
                    stateNameCn = "冷却冷静期 (COOLDOWN)";
                } else if (uplsmState === "PENDING_ENTRY") {
                    badgeClass = "badge-sweep";
                    stateNameCn = "入场确认中 (PENDING_ENTRY)";
                } else if (uplsmState === "PENDING_EXIT") {
                    badgeClass = "badge-caution";
                    stateNameCn = "离场确认中 (PENDING_EXIT)";
                } else if (uplsmState === "FLAT") {
                    badgeClass = "badge-hold";
                    stateNameCn = "空仓观察 (FLAT)";
                }

                bannerHtml = '<div style="display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 12px; padding: 10px 14px; background: rgba(30, 41, 59, 0.7); border-radius: 6px; border-left: 3px solid #38bdf8;">';
                if (uplsmState) {
                    bannerHtml += `<div><span style="color: #94a3b8; font-size: 12px; margin-right: 6px;">生命周期状态:</span><span class="badge ${badgeClass} font-mono">${stateNameCn}</span></div>`;
                }
                if (fastPath) {
                    // Gate-5 fast-path labels were split into two on 2026-11-20
                    // (`common/position_policy.py` owns the constants): the
                    // confluence leg vs the standalone super-volume leg. The
                    // legacy shared literal is kept for archived tickets only.
                    const fpText = (
                        fastPath === "BREADTH_CONFLUENCE" ? "广度+放量合流闪电入场 (0-delay)"
                        : fastPath === "SUPER_VOLUME" ? "超量突破闪电入场 (0-delay)"
                        : fastPath === "VOLUME_BREAKOUT" ? "放量突破闪电入场 (0-delay，旧标签)"
                        : fastPath === "STOP_LOSS" ? "硬止损/跟踪止损紧急避险 (0-delay)"
                        : fastPath
                    );
                    bannerHtml += `<div><span style="color: #94a3b8; font-size: 12px; margin-right: 6px;">风控穿透快通道:</span><span class="badge badge-nogo font-mono" style="background: rgba(239, 68, 68, 0.2); border: 1px solid #ef4444; color: #fca5a5;">⚡ ${fpText}</span></div>`;
                }
                bannerHtml += '</div>';
            }

            let rHtml = '<table class="order-detail-table"><thead><tr><th>风控门禁检查项</th><th>当前指标值</th><th>规则基准 / 阈值</th><th>门禁判定</th></tr></thead><tbody>';

            // UPLSM Lifecycle State Row (if present)
            if (uplsmState) {
                const barsHeld = ls.held_bars !== undefined ? ls.held_bars : (ticket.holding_bars || 0);
                const cdRemaining = ls.cooldown_remaining !== undefined ? ls.cooldown_remaining : (cd.cooldown_remaining || 0);
                let metricInfo = `状态: ${uplsmState}`;
                if (uplsmState === "HELD_GESTATION" || uplsmState === "HELD_ACTIVE") {
                    metricInfo += ` (已持仓 ${barsHeld} 日)`;
                } else if (uplsmState === "COOLDOWN") {
                    metricInfo += ` (剩余冷却 ${cdRemaining} 日)`;
                }
                let stBadge = uplsmState === "COOLDOWN" ? '<span class="badge badge-caution">冷却防追高</span>' : (uplsmState === "HELD_ACTIVE" ? '<span class="badge badge-go">活跃持仓</span>' : `<span class="badge badge-sweep">${uplsmState}</span>`);
                rHtml += `<tr><td><strong>生命周期状态机 (UPLSM)</strong></td><td class="font-mono">${metricInfo}</td><td class="font-mono">6 状态有限状态机</td><td>${stBadge}</td></tr>`;
            }

            // Fast-Path Row (if present)
            if (fastPath) {
                rHtml += `<tr><td><strong>非对称快通道 (Fast-Path Gating)</strong></td><td class="font-mono" style="color: #f87171;">⚡ ${fastPath}</td><td class="font-mono">0-Delay 闪电穿透 (守 A 股 T+1)</td><td><span class="badge badge-nogo">已激活快通道</span></td></tr>`;
            }

            // (L2.25) Ticket verdict row -- the honest "did this row trade, and if
            // not, why" answer, read from `action` + `blocking_reason` (plus the
            // pre-computed `detail_reason.is_liquidation`). Never derived from
            // `target_weight === 0`: that 0.0 is also written by the min-entry
            // filter, the PENDING_ENTRY confirmation window and the market-closed
            // freeze, none of which traded a single share.
            {
                const vAct = String(ticket.action || "").toUpperCase();
                const vBlocking = String(
                    (dr && dr.blocking_reason) || ticket.blocking_reason || ""
                ).toUpperCase();
                const vLabel = BLOCKING_REASON_LABELS[vBlocking] || "";
                const vSold = dr && dr.is_liquidation !== undefined
                    ? dr.is_liquidation === true
                    : vAct === "SELL";
                let vVerdict;
                let vBadge;
                if (vSold) {
                    vVerdict = "卖出指令已生成 (action=SELL)";
                    vBadge = '<span class="badge badge-sell">卖出执行</span>';
                } else if (vAct === "CANCEL_PENDING") {
                    vVerdict = "待确认开仓已取消 (从未持仓)";
                    vBadge = '<span class="badge badge-nogo">无交易指令</span>';
                } else if (vBlocking === "MARKET_CLOSED_FREEZE") {
                    vVerdict = "休市冻结，未评估任何信号";
                    vBadge = '<span class="badge badge-hold">未评估</span>';
                } else if (vLabel && vBlocking !== "NONE") {
                    vVerdict = vLabel;
                    vBadge = '<span class="badge badge-hold-filtered">已被门禁拦截</span>';
                } else if (vAct === "BUY") {
                    vVerdict = "买入指令已生成 (action=BUY)";
                    vBadge = '<span class="badge badge-buy">买入执行</span>';
                } else {
                    vVerdict = "维持现状，无交易指令";
                    vBadge = '<span class="badge badge-hold">维持</span>';
                }
                rHtml += `<tr><td><strong>工单判定 (action + blocking_reason)</strong></td><td class="font-mono">${vAct || "--"}${vLabel ? " / " + vLabel : ""}</td><td class="font-mono">已清仓与否只由 action=SELL 判定，禁止由 target_weight=0 推断</td><td>${vBadge}</td></tr>`;
            }

            // 1. Inertia Check
            const dPct = (Math.abs(ic.delta_weight !== undefined ? ic.delta_weight : (ticket.delta_weight || 0)) * 100).toFixed(1);
            const thPct = (((ic.threshold !== undefined ? ic.threshold : 0.05)) * 100).toFixed(1);
            const icTriggered = ic.triggered !== undefined ? ic.triggered : (Math.abs(ticket.delta_weight || 0) >= 0.05);
            const icBadge = icTriggered
                ? '<span class="badge badge-go">突破阈值 (触发调仓)</span>'
                : `<span class="badge badge-caution">🛡️ 未超 ${thPct}% 惰性门槛 (已拦截过滤)</span>`;
            rHtml += `<tr><td><strong>换手惰性过滤 (Turnover Inertia)</strong></td><td class="font-mono">调仓变动: ${dPct}%</td><td class="font-mono">阈值: &ge; ${thPct}%</td><td>${icBadge}</td></tr>`;

            // 2. Holding Lock
            const barsHeld = hl.bars_held !== undefined ? hl.bars_held : (ticket.holding_bars || 0);
            const minBars = hl.min_holding_bars !== undefined ? hl.min_holding_bars : 2;
            const isLocked = hl.locked !== undefined ? hl.locked : false;
            rHtml += `<tr><td><strong>最低持仓锁定期 (Min Holding Tenure)</strong></td><td class="font-mono">已持仓: ${barsHeld} 交易日</td><td class="font-mono">要求: &ge; ${minBars} 日</td><td>${isLocked ? '<span class="badge badge-caution">锁定保护中 (禁止卖出)</span>' : '<span class="badge badge-go">满足周期 (准许调仓)</span>'}</td></tr>`;

            // 3. Cooldown Status
            const exitBars = cd.bars_since_exit !== undefined ? cd.bars_since_exit : 999;
            const minCd = cd.min_cooldown_bars !== undefined ? cd.min_cooldown_bars : 2;
            const inCd = cd.in_cooldown !== undefined ? cd.in_cooldown : false;
            const exitStr = exitBars >= 999 ? "无近期平仓" : `${exitBars} 交易日`;
            rHtml += `<tr><td><strong>再入场冷却期 (Re-entry Cooldown)</strong></td><td class="font-mono">离场间隔: ${exitStr}</td><td class="font-mono">要求: &ge; ${minCd} 日</td><td>${inCd ? '<span class="badge badge-caution">冷却防追高中</span>' : '<span class="badge badge-go">正常准入</span>'}</td></tr>`;

            // 4. Sector Throttle
            const secName = st.sector || "sec_other";
            const maxAllowed = st.max_allowed !== undefined ? st.max_allowed : 3;
            const curSec = st.current_sector_holdings !== undefined ? st.current_sector_holdings : 0;
            const isThrottled = st.throttled !== undefined ? st.throttled : false;
            rHtml += `<tr><td><strong>行业板块集中度 (Sector Throttle)</strong></td><td class="font-mono">${secName} (${curSec} 只)</td><td class="font-mono">上限: ${maxAllowed} 只</td><td>${isThrottled ? '<span class="badge badge-nogo">行业超限拦截</span>' : '<span class="badge badge-go">额度充裕</span>'}</td></tr>`;

            // 5. Macro Gate
            const mgPassed = mg.passed !== false;
            const bPct = (((mg.breadth !== undefined ? mg.breadth : 0.5)) * 100).toFixed(1);
            const tPct = (((mg.thrust !== undefined ? mg.thrust : 0.5)) * 100).toFixed(1);
            rHtml += `<tr><td><strong>宏观与账户健康门禁 (Health Gate)</strong></td><td class="font-mono">宽度: ${bPct}%, 冲力: ${tPct}%</td><td>Stage 1 门禁指令</td><td>${mgPassed ? '<span class="badge badge-go">门禁准许 (GO)</span>' : '<span class="badge badge-nogo">熔断拦截 (HALT)</span>'}</td></tr>`;

            rHtml += '</tbody></table>';
            el.modalRiskChecks.innerHTML = bannerHtml + rHtml;
        }

        // 6. Lot Rounding & Execution Sizing
        if (el.modalLotRounding) {
            const lr = dr.lot_rounding || {};
            const rawSh = lr.target_shares_raw !== undefined ? lr.target_shares_raw : (ticket.delta_shares || 0);
            const shares = lr.shares !== undefined ? lr.shares : Math.abs(ticket.delta_shares || 0);
            const lotSize = lr.lot_size !== undefined ? lr.lot_size : 100;
            const price = parseFloat(ticket.price) || 0;
            const tradeVal = shares * price;

            let lrHtml = '<table class="order-detail-table"><tbody>';
            lrHtml += `<tr><td><strong>目标测算理论股数 (Raw Model Shares)</strong></td><td class="font-mono text-right">${rawSh.toLocaleString()} 股</td></tr>`;
            lrHtml += `<tr><td><strong>交易板单手基准 (Exchange Board Lot)</strong></td><td class="font-mono text-right">${lotSize} 股 / 手</td></tr>`;
            lrHtml += `<tr><td><strong>实际整手规整股数 (Executable Shares)</strong></td><td class="font-mono text-right text-primary" style="font-weight:700;">${shares.toLocaleString()} 股</td></tr>`;
            lrHtml += `<tr><td><strong>单手基准金额 (1 Lot Value)</strong></td><td class="font-mono text-right">¥${(lotSize * price).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td></tr>`;
            lrHtml += `<tr><td><strong>最终预估交易额 (Estimated Trade Value)</strong></td><td class="font-mono text-right text-success" style="font-weight:700;">¥${tradeVal.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td></tr>`;
            lrHtml += '</tbody></table>';
            el.modalLotRounding.innerHTML = lrHtml;
        }

        el.modalOrderDetail.classList.add("active");
    }

    // -------------------------------------------------------------------------
    // Four Segments View Controller (Universe, Holdings, Health, Orders)
    // -------------------------------------------------------------------------
    function showAllFourSegments(clearArchive = true) {
        state.activeTab = "tab-all";
        const workspace = document.querySelector(".app-workspace");
        if (workspace) workspace.classList.remove("single-focus");

        const leftPanel = document.getElementById("panel-left");
        const rightPanel = document.getElementById("panel-right");
        const cardUniv = document.getElementById("card-universe");
        const cardHold = document.getElementById("card-holdings");
        const cardHealth = document.getElementById("card-health");
        const cardFriction = document.getElementById("card-friction");
        const cardOrders = document.getElementById("card-orders");
        const cardConsole = document.getElementById("card-console");
        const histBar = document.getElementById("history-bar");

        // 1. Remove all inline display overrides on cards and panels to show all 4 segments
        [cardUniv, cardHold, cardHealth, cardOrders, cardConsole].forEach(c => {
            if (c) c.style.display = "";
        });
        if (cardFriction) {
            cardFriction.style.display = state.activeFrictionSavings ? "block" : "none";
        }
        if (leftPanel) leftPanel.style.display = "";
        if (rightPanel) rightPanel.style.display = "";
        if (histBar) histBar.style.display = "";

        if (clearArchive) {
            // 2. Clear historical archive view state
            state.isHistoricalView = false;
            if (el.selectHistoryDate) {
                el.selectHistoryDate.value = "";
            }
            if (el.inputDate) {
                el.inputDate.value = state.currentDate;
            }

            // 3. Clear URL search query parameters (remove ?date=... and ?tab=...)
            if (window.location.search) {
                const cleanUrl = window.location.pathname;
                window.history.pushState({}, document.title, cleanUrl);
            }

            // 4. Reload latest active holdings and account state, and latest run for current pair
            // (LVCASH, 2026-11-18) AWAIT them, latest run LAST: the account-state loader clears
            // the card's cash binding and only the run bundle/archive may re-bind it, so
            // response ARRIVAL order must not decide which leg the card shows.
            (async () => {
                await loadHoldings();
                await loadAccountState();
                await loadLatestRunForCurrentPair(true);
            })();

            setConsoleStatus("就绪 (全部4板块全景)", false);
            logConsole(`\n[VIEW] 已恢复全部四大板块全景展示 (1.标的池 2.实盘持仓 3.健康风控 4.调仓工单)，退出归档查看。`);
            showToast("📑 已呈现全部四大核心板块 (标的、持仓、风控、指令)", "info", 2000);
        }

        // 5. Update mobile tabs active button to tab-all
        if (el.mobileTabs) {
            el.mobileTabs.querySelectorAll(".mobile-tab").forEach(t => t.classList.remove("active"));
            const tabAll = el.mobileTabs.querySelector('[data-tab="tab-all"]');
            if (tabAll) tabAll.classList.add("active");
        }
    }

    // -------------------------------------------------------------------------
    // Mobile & Desktop Tab Navigation
    // -------------------------------------------------------------------------
    function handleMobileTabSwitch(tabId) {
        state.activeTab = tabId;
        const workspace = document.querySelector(".app-workspace");

        if (tabId === "tab-all") {
            if (workspace) workspace.classList.remove("single-focus");
            showAllFourSegments(true);
            return;
        }

        if (workspace) workspace.classList.add("single-focus");

        const leftPanel = document.getElementById("panel-left");
        const rightPanel = document.getElementById("panel-right");
        const cardUniv = document.getElementById("card-universe");
        const cardHold = document.getElementById("card-holdings");
        const cardHealth = document.getElementById("card-health");
        const cardFriction = document.getElementById("card-friction");
        const cardOrders = document.getElementById("card-orders");
        const cardConsole = document.getElementById("card-console");
        const histBar = document.getElementById("history-bar");

        // Hide all cards first
        [cardUniv, cardHold, cardHealth, cardFriction, cardOrders, cardConsole].forEach(c => {
            if (c) c.style.display = "none";
        });
        if (leftPanel) leftPanel.style.display = "flex";
        if (rightPanel) rightPanel.style.display = "flex";

        if (tabId === "tab-setup") {
            if (cardUniv) cardUniv.style.display = "block";
            if (rightPanel) rightPanel.style.display = "none";
        } else if (tabId === "tab-holdings") {
            if (cardHold) cardHold.style.display = "block";
            if (rightPanel) rightPanel.style.display = "none";
        } else if (tabId === "tab-health") {
            if (leftPanel) leftPanel.style.display = "none";
            if (cardHealth) cardHealth.style.display = "block";
            if (histBar) histBar.style.display = "none";
        } else if (tabId === "tab-orders") {
            if (leftPanel) leftPanel.style.display = "none";
            if (cardFriction && state.activeFrictionSavings) cardFriction.style.display = "block";
            if (cardOrders) cardOrders.style.display = "block";
            if (histBar) histBar.style.display = "none";
        } else if (tabId === "tab-history") {
            if (leftPanel) leftPanel.style.display = "none";
            if (cardHealth) cardHealth.style.display = "block";
            if (cardOrders) cardOrders.style.display = "block";
            if (histBar) histBar.style.display = "flex";
        }

        // Keep active tab styling in sync
        if (el.mobileTabs) {
            el.mobileTabs.querySelectorAll(".mobile-tab").forEach(t => {
                if (t.dataset.tab === tabId) {
                    t.classList.add("active");
                } else {
                    t.classList.remove("active");
                }
            });
        }
    }

    // -------------------------------------------------------------------------
    // Utilities
    // -------------------------------------------------------------------------
    function logConsole(msg) {
        el.consoleOutput.textContent += `\n${msg}`;
        el.consoleOutput.scrollTop = el.consoleOutput.scrollHeight;
    }

    function setConsoleStatus(text, isBusy) {
        if (el.consoleStatus) {
            el.consoleStatus.textContent = text;
            if (isBusy) {
                el.consoleStatus.classList.add("text-warning");
            } else {
                el.consoleStatus.classList.remove("text-warning");
            }
        }
        if (isBusy && el.cardConsole) {
            el.cardConsole.classList.remove("collapsed");
        }
    }

    // Window Resize Handler: Ensure desktop always displays all 4 segments unless a tab was chosen
    window.addEventListener("resize", () => {
        if (state.activeTab && state.activeTab !== "tab-all") {
            return;
        }
        if (window.innerWidth > 1024) {
            const leftPanel = document.getElementById("panel-left");
            const rightPanel = document.getElementById("panel-right");
            const cardUniv = document.getElementById("card-universe");
            const cardHold = document.getElementById("card-holdings");
            const cardHealth = document.getElementById("card-health");
            const cardFriction = document.getElementById("card-friction");
            const cardOrders = document.getElementById("card-orders");
            const cardConsole = document.getElementById("card-console");
            const histBar = document.getElementById("history-bar");
            const workspace = document.querySelector(".app-workspace");

            [cardUniv, cardHold, cardHealth, cardOrders, cardConsole].forEach(c => {
                if (c) c.style.display = "";
            });
            if (cardFriction) {
                cardFriction.style.display = state.activeFrictionSavings ? "block" : "none";
            }
            if (leftPanel) leftPanel.style.display = "";
            if (rightPanel) rightPanel.style.display = "";
            if (histBar) histBar.style.display = "";
            if (workspace) workspace.classList.remove("single-focus");
        }
    });

    // Bootstrap
    window.addEventListener("DOMContentLoaded", init);
})();
