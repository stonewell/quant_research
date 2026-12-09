"""Base Blend Allocation Strategy Engine.

Unified, institutional-grade risk management, market breadth/thrust detection,
volatility targeting, drawdown circuit breakers, and turnover filters for
multi-strategy blend portfolios.

Features provided across all blend strategies:
- Calendar & universe synchronization complying with the workspace sparse weights NaN-vs-0.0 contract
- Universe market breadth (fraction > SMA50) & 10-day Zweig breadth thrust
- Volatility engines: Garman-Klass (1980) OHLC extreme-value vol (8x efficiency) or close-to-close rolling std
- Regime-adaptive target volatility & portfolio Markowitz diversification tracking
- Multi-tier drawdown circuit breakers with auto-healing cooldown & fast-recovery override
- Elastic flash reset of drawdown brake on confirmed thrust/breadth surge
- Dynamic bull cash deployment & dynamic single-stock position cap expansion
- Pre-emptive multi-asset breadth thrust cash deployment across momentum leaders
- Multi-signal conviction confluence sizing & volume surge confirmation
- Universal equity sector concentration throttling with adaptive expansion for leading sectors
- Inverse-volatility risk parity sizing
- Asset-level protective stop (-8%) & Chandelier ATR trailing stop with post-stop cooldown
- Quality & relative strength gate suppressing entries into persistent downtrend assets
- Volatility-scaled adaptive asymmetric inertia rebalancing with entry bypass
- The inertia step IS the `common.position_policy` kernel, unconditionally.
  `BASE_VERSION 2.0.0` (M4.4 stage D1) DELETED the pre-M4.2
  `_step_asset_inertia` branch, so there is no second engine left to select:
  `blend_use_policy_kernel=False` no longer chooses a path -- it logs a loud
  warning naming this removal and the kernel runs anyway (an explicit opt-out
  must not be honoured silently by a run that cannot honour it).
"""

from collections import defaultdict
import copy
import logging
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union
import numpy as np
import pandas as pd

from common.allocation_templates import (
    AllocationTemplate,
    apply_asset_inertia,
    _fill_out_columns,
)
from common.indicators import atr, sma
from common.position_policy import (
    PolicyContext,
    PortfolioSequencer,
    PositionPolicyConfig,
    SparseProjector,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pipeline.research_strategy.rs.config import StrategyConfig


_LOGGER = logging.getLogger(__name__)


def _lookup_entry_cost_basis(raw: Any, date: Any) -> Any:
    """Resolve ONE symbol's `entry_cost_basis` entry for the bar it anchors on.

    (2026-12-08, `BASE_VERSION 3.1.0`) `params["entry_cost_basis"][sym]` accepts
    BOTH shapes, so the live path and the backtest path can feed the same kernel
    without either one fabricating a number:

      * a scalar (`float`) -- live: the operator's weighted fill cost, one number
        for the whole run. Returned VERBATIM (never coerced here) so the caller's
        error message keeps quoting exactly the object it was given;
      * a `pandas.Series` indexed by date -- backtest: one execution price per
        bar, so the anchor can track the bar-by-bar `next_open` fills. Resolved
        on the ANCHOR BAR itself: an exact date match wins, otherwise the most
        recent ALREADY-PRICED bar is carried forward (an order queued earlier
        filled at that price and the position is still that lot). A Series whose
        history is empty up to and including that bar returns `None`, i.e. the
        same "no basis" state as a missing scalar -- never 0.0, never the close.
    """
    if not isinstance(raw, pd.Series):
        return raw
    values = pd.to_numeric(raw, errors="coerce")
    # A duplicated date is the caller's last word for that bar; sorting lets the
    # "most recent prior bar" fallback below mean what it says.
    values = values[~values.index.duplicated(keep="last")].sort_index().dropna()
    if values.empty:
        return None
    try:
        exact = values.get(date)
    except TypeError:
        # e.g. a string index vs a Timestamp: fall through to the prior-bar scan.
        exact = None
    if exact is not None and pd.notna(exact):
        return float(exact)
    try:
        prior = values.loc[values.index <= pd.Timestamp(date)]
    except (TypeError, ValueError):
        return None
    if len(prior) == 0:
        return None
    return float(prior.iloc[-1])


def _require_positive_operator_cost(
    symbol: Any,
    cost_value: Any,
    date: Any,
    curr_p: float,
    source_label: str,
) -> float:
    """Coerce ONE operator cost to a positive finite float, else fail closed.

    (2026-12-08, `BASE_VERSION 3.3.0`) This is the single fail-closed validator both
    risk-book sources share: `engine_ledger` feeds it `entry_cost_basis[sym]`
    (`source_label="params['entry_cost_basis']"`, byte-identical to the 3.0.0/3.1.0
    message), `caller_book` feeds it `live_book[sym]["cost"]`. No fallback to the
    close price, no 0.0 default, no warn-and-continue.
    """
    cost: Optional[float]
    try:
        cost = float(cost_value) if cost_value is not None else None
    except (TypeError, ValueError):
        cost = None
    if cost is None or not np.isfinite(cost) or cost <= 0:
        raise ValueError(
            f"no operator cost basis for held symbol {symbol} on {str(date)}: "
            f"{source_label} has no positive weighted fill "
            f"cost for this symbol (got {cost_value!r}); refusing to "
            f"derive the stop anchor from the {curr_p!r} close."
        )
    return cost


def _asset_stop_verdict(
    *,
    symbol: Any,
    date: Any,
    curr_p: float,
    entry_p: float,
    peak_p: Optional[float],
    stop_mode: str,
    stop_atr_mult: float,
    enable_adaptive_stop_atr: bool,
    enable_structural_chandelier_stop: bool,
    atr_value: float,
    vol_row: pd.Series,
    target_vol: float,
    universe: Dict[str, pd.DataFrame],
) -> Tuple[bool, float]:
    """THE ONLY copy of the asset stop-loss / trailing-stop math.

    (2026-12-08, `BASE_VERSION 3.3.0`) Extracted verbatim from the per-bar risk block so
    that `risk_book_source="engine_ledger"` (state = the engine's simulated book) and
    `risk_book_source="caller_book"` (state = the caller's real book, seeded on the
    decision bar) run the SAME decision code -- only the state they feed in differs.
    Pure: returns `(is_stopped, peak_after)`; every state write stays at the call site.

    `peak_after` reproduces the pre-3.3.0 two-step update exactly
    (`if curr_p > (peak or curr_p): peak = curr_p` then `peak_p = peak or curr_p`).
    """
    peak_after = peak_p if (peak_p is not None and peak_p > curr_p) else curr_p
    is_stopped = False
    if stop_mode == "atr_trailing":
        if peak_after >= entry_p * 1.05:
            eff_stop_mult = stop_atr_mult
            if enable_adaptive_stop_atr:
                s_vol = float(vol_row[symbol]) if (symbol in vol_row.index and pd.notna(vol_row[symbol])) else target_vol
                med_vol = float(vol_row.median()) if not vol_row.empty else target_vol
                if s_vol > 0.05 and med_vol > 0.05:
                    eff_stop_mult = float(np.clip(stop_atr_mult * (med_vol / s_vol), 3.5, 7.5))
            trailing_stop_p = max(entry_p * 0.92, peak_after - eff_stop_mult * atr_value)
            # Track C Anchor 5: Structural ZG/VAL Chandelier Stop floor
            if enable_structural_chandelier_stop and symbol in universe and not universe[symbol].empty:
                df_u = universe[symbol]
                if date in df_u.index:
                    cols_u = df_u.columns
                    zg = df_u.loc[date, "ZG"] if "ZG" in cols_u else (df_u.loc[date, "zg"] if "zg" in cols_u else np.nan)
                    val = df_u.loc[date, "VAL"] if "VAL" in cols_u else (df_u.loc[date, "val"] if "val" in cols_u else np.nan)
                    if pd.notna(zg) and pd.notna(val):
                        struct_floor = min(float(zg), float(val)) * 0.985
                        trailing_stop_p = max(trailing_stop_p, struct_floor)
                    elif pd.notna(zg):
                        trailing_stop_p = max(trailing_stop_p, float(zg) * 0.985)
                    elif pd.notna(val):
                        trailing_stop_p = max(trailing_stop_p, float(val) * 0.985)
        else:
            trailing_stop_p = entry_p * 0.92
        if curr_p < trailing_stop_p:
            is_stopped = True

        # Track C Anchor 5: Naked POC profit taking protection
        if not is_stopped and enable_structural_chandelier_stop and entry_p and curr_p >= entry_p * 1.10:
            if symbol in universe and not universe[symbol].empty:
                df_u = universe[symbol]
                if date in df_u.index:
                    cols_u = df_u.columns
                    npoc_col = "NPOC" if "NPOC" in cols_u else ("npoc" if "npoc" in cols_u else None)
                    if npoc_col and "standardized_divergence" in cols_u:
                        npoc_val = df_u.loc[date, npoc_col]
                        div_val = df_u.loc[date, "standardized_divergence"]
                        if pd.notna(npoc_val) and pd.notna(div_val):
                            if curr_p >= float(npoc_val) and float(div_val) < -1.0:
                                is_stopped = True
    elif stop_mode == "fixed_pct":
        if curr_p < entry_p * 0.92:
            is_stopped = True
    return is_stopped, peak_after


def _trailing_true_streak(flags: Sequence[bool]) -> int:
    """Length of the trailing run of `True` in `flags` (0 when the last is False).

    (2026-12-08, `BASE_VERSION 3.4.0`) The `caller_book` confirmation-window replay
    only ever asks "how many CONSECUTIVE bars at the END of the window satisfied
    this predicate", so the counter is a pure function of the window flags: no
    accumulator survives a `generate_weights` call, and a bar outside the window
    can never contribute (that is the whole point of the W-bar window).
    """
    streak = 0
    for flag in reversed(list(flags)):
        if not flag:
            break
        streak += 1
    return streak


def _new_empty_bucket_warn_state() -> Dict[str, Any]:
    """Fresh counter state for the empty-style-bucket warning dedupe (log only).

    Keys:
    - `bars`  : regime-weighted bars seen in the current weight computation.
    - `hits`  : those bars whose style buckets were incomplete.
    - `first_date` / `last_date` : the first / last such bar label.
    - `combos`       : every distinct empty-bucket combination seen, in order.
    - `warned`       : whether the run's FIRST warning has been emitted.
    - `warned_combos`: combinations already warned about (each warns at most once).

    Pure bookkeeping -- nothing downstream of the weight computation reads this,
    so changing it cannot move a weight, a bucket budget or a return value.
    """
    return {
        "bars": 0,
        "hits": 0,
        "first_date": None,
        "last_date": None,
        "combos": [],
        "warned": False,
        "warned_combos": set(),
    }


CHINA_EQUITY_SECTORS = {
    "601225.SH": "coal", "601088.SH": "coal",
    "601857.SH": "oil_petrochem", "600028.SH": "oil_petrochem",
    "601872.SH": "shipping", "601919.SH": "shipping",
    "601111.SH": "aviation",
    "601728.SH": "telecom", "600941.SH": "telecom",
    "601288.SH": "banking", "601398.SH": "banking", "600000.SH": "banking", "601166.SH": "banking",
    "601601.SH": "insurance",
    "601899.SH": "metals", "600362.SH": "metals",
    "000157.SZ": "machinery",
    "600584.SH": "semiconductor", "002371.SZ": "semiconductor",
    "000938.SZ": "computer_ict",
    "300394.SZ": "telecom_cpo",
    "600660.SH": "auto_parts",
    "601390.SH": "construction",
    "000999.SZ": "pharma",
    "600900.SH": "utilities",
}


def _get_symbol_sector(sym: str) -> str:
    """Classifies symbol into broad industrial sector for concentration throttling."""
    if sym in CHINA_EQUITY_SECTORS:
        return CHINA_EQUITY_SECTORS[sym]
    raw = sym.split(".")[0]
    return f"sec_{raw[:2]}" if len(raw) >= 2 else "sec_other"


def _compute_garman_klass_vol(df: pd.DataFrame, window: int = 21, default_vol: float = 0.14) -> pd.Series:
    """Computes Garman-Klass (1980) extreme-value volatility using OHLC bars.
    Provides ~8x statistical efficiency over close-to-close returns.
    Falls back gracefully to close-to-close returns std if OHLC unavailable or constant.
    """
    cols = df.columns
    if not all(k in cols for k in ["High", "Low", "Close", "Open"]):
        ret = df["Close"].pct_change().fillna(0.0)
        return (ret.rolling(window, min_periods=10).std() * np.sqrt(252)).fillna(default_vol)

    h = df["High"].replace(0, np.nan)
    l = df["Low"].replace(0, np.nan)
    c = df["Close"].replace(0, np.nan)
    o = df["Open"].replace(0, np.nan)

    if (h == l).all():
        ret = df["Close"].pct_change().fillna(0.0)
        return (ret.rolling(window, min_periods=10).std() * np.sqrt(252)).fillna(default_vol)

    log_hl = np.log((h / l).clip(lower=1e-6)) ** 2
    log_co = np.log((c / o).clip(lower=1e-6)) ** 2
    gk_var = 0.5 * log_hl - (2.0 * np.log(2.0) - 1.0) * log_co
    gk_var = gk_var.clip(lower=0.0)
    gk_vol = np.sqrt(gk_var.rolling(window, min_periods=10).mean() * 252.0)
    return gk_vol.fillna(default_vol)


def _get_risky_symbols_helper(
    universe: Dict[str, pd.DataFrame],
    params: dict,
    cfg_symbol: Optional[str] = None,
    cfg_risky_universe: Optional[List[str]] = None,
    cash_proxy: str = "BIL",
) -> List[str]:
    p = params or {}
    if "symbol" in p and p["symbol"]:
        sym = p["symbol"]
        return [sym] if sym in universe else []
    if "symbols" in p and p["symbols"]:
        return [s for s in p["symbols"] if s in universe and s != cash_proxy]
    if "risky_universe" in p and p["risky_universe"]:
        return [s for s in p["risky_universe"] if s in universe and s != cash_proxy]

    if cfg_symbol:
        return [cfg_symbol] if cfg_symbol in universe else []

    candidates = [s for s in (cfg_risky_universe or []) if s in universe and s != cash_proxy]
    if not candidates:
        candidates = [s for s in universe if s != cash_proxy]
    return candidates


def _aligned_master_index_helper(universe: Dict[str, pd.DataFrame], risky_symbols: List[str]) -> pd.DatetimeIndex:
    non_empty = [s for s in risky_symbols if s in universe and not universe[s].empty]
    if not non_empty:
        return pd.DatetimeIndex([])
    if len(non_empty) == 1:
        return universe[non_empty[0]].index
    return pd.DatetimeIndex(sorted(set().union(*(universe[s].index for s in non_empty))))


def _apply_portfolio_deleverage(
    desired_row: pd.Series,
    risky_symbols: List[str],
    cash_proxy: Optional[str],
    scale: float,
) -> pd.Series:
    """Scales risky assets by portfolio-level deleveraging scale and sweeps residual to cash proxy."""
    out = desired_row.copy()
    if scale < 1.0:
        s_clamped = max(0.0, float(scale))
        out[risky_symbols] = out[risky_symbols] * s_clamped
        if cash_proxy and cash_proxy in out.index:
            out[cash_proxy] = max(0.0, 1.0 - float(out[risky_symbols].sum()))
    return out


def _compute_post_vol_alpha_tilt_z(
    universe: Dict[str, pd.DataFrame],
    master_index: pd.DatetimeIndex,
    risky_symbols: List[str],
) -> pd.DataFrame:
    """Compute strictly causal AB1/AB2-validated GP composite z-score for AB4 post-vol alpha tilt."""
    from common.alpha101_operators import cs_zscore

    cols = [s for s in risky_symbols if s in universe and not universe[s].empty]
    if not cols:
        return pd.DataFrame(0.0, index=master_index, columns=risky_symbols, dtype=float)

    close = pd.DataFrame(
        {s: universe[s]["Close"].reindex(master_index) for s in cols},
        index=master_index,
        dtype=float,
    )
    high = pd.DataFrame(
        {
            s: (universe[s]["High"] if "High" in universe[s].columns else universe[s]["Close"]).reindex(master_index)
            for s in cols
        },
        index=master_index,
        dtype=float,
    )
    vol = pd.DataFrame(
        {
            s: (
                universe[s]["Volume"].reindex(master_index)
                if "Volume" in universe[s].columns
                else pd.Series(0.0, index=master_index)
            )
            for s in cols
        },
        index=master_index,
        dtype=float,
    )

    adv20 = (close * vol).rolling(20, min_periods=5).mean().clip(lower=0.0)
    log_adv20 = np.log1p(adv20)
    ret = close.pct_change()
    std_10 = ret.rolling(10, min_periods=5).std(ddof=1)
    std_60 = ret.rolling(60, min_periods=20).std(ddof=1)
    vcp = std_10 / std_60.where(std_60 > 1e-12)
    high_240 = high.rolling(240, min_periods=20).max()
    dist_52w = close / high_240.where(high_240.abs() > 1e-12) - 1.0

    comp = -cs_zscore(log_adv20) + cs_zscore(vcp) + cs_zscore(dist_52w)
    ema_comp = comp.ewm(span=10, adjust=False, min_periods=1).mean()
    return cs_zscore(ema_comp).clip(lower=-2.0, upper=2.0).fillna(0.0).reindex(
        columns=risky_symbols, fill_value=0.0
    )


class BaseBlendAllocationStrategy(AllocationTemplate):
    """Institutional Multi-Strategy Base Blend Allocation Engine.

    Encapsulates risk management, breadth detection, drawdown circuit breakers,
    Garman-Klass volatility targeting, ATR chandelier trailing stops, sector throttling,
    and adaptive turnover filters so any blend strategy can inherit them cleanly.

    `BASE_VERSION 2.1.0` (2026-11-17 owner ruling) DELETED the six Track-T 5m FEATURE
    switches and every column read they gated -- a MINOR bump because behaviour is
    unchanged for every deployed strategy (none ever enabled a switch; the ablation was
    a refuted negative result) and only a never-enabled parameter surface disappears.
    `intraday_5m_provider` is deliberately KEPT: it routes 5m BARS for Stage-1 metrics
    and the ticket fields, not blend features.

    `BASE_VERSION 2.2.0` (2026-11-20) adds the OPT-IN incumbent re-qualification rule
    (`enable_incumbent_requalification`, default `False`): a blend-only incumbent held
    for `incumbent_exit_bars` consecutive bars below `incumbent_min_roc` is released with
    an explicit `0.0` instead of occupying a thrust-deployment slot indefinitely. A MINOR
    bump, not a MAJOR one: the engine contract is unchanged and the flag defaults off, so
    every existing strategy's weights are byte-identical unless a caller enables it.
    See `docs/version.md` §52.

    `BASE_VERSION 2.2.0` second iteration (same unmerged change, 2026-11-20; version NOT
    bumped again): the rule alone was insufficient because the exit was swallowed one layer
    down -- the policy's sell candidacy is `diff <= -(thresh * asymmetric_ratio)`, and a
    position smaller than that adaptive band (600362.SH: 0.054982 vs ~0.0596) never becomes
    a candidate, so `asset_emergency_df` (consulted only AFTER candidacy) was never reached.
    The fix is an explicit `forced_exits` channel, flag-gated end to end: this class fills
    `incumbent_forced_exit_df` at the same site-1 sweep and forwards each bar's set into
    `PortfolioSequencer.sequence`, which pierces the band per symbol (the band itself is
    never zeroed globally) and bypasses `min_holding_bars`; `common/position_lifecycle.py`
    forwards the same channel to the 6-state ladder (gate 1c), and the live runner reads the
    opt-in `self._last_forced_exits` side channel. `asset_emergency_df` writes are unchanged
    (they still serve `min_holding_bars` and the sector-retention guard). See §52.6.

    `BASE_VERSION 2.3.0` (2026-11-20) closes the ONE remaining seam the two iterations above
    did not: the sector-incumbent protection itself. Its `sec_incumbents` shortlist admitted
    ANY held name of the sector whose live blend weight had collapsed (`raw_w <= 0.01`), and
    the retention branch then manufactured a positive score for it via `max(0.001, inc_roc)`
    -- so a name with NEGATIVE momentum that fails the thrust momentum hurdle
    (`r_val >= thrust_min_roc`) could keep being handed a deployment slot indefinitely
    (600362.SH: ROC10 -11.99% / -10.42% / -13.02% on 2026-11-04 / 11-18 / 11-19, rank 18-19
    of 20, still retained). The shortlist now requires the incumbent to clear the same
    momentum hurdle as every challenger (`roc >= max(thrust_min_roc, 0.0)`, NaN = not
    qualified). A MINOR bump, not a MAJOR one: `generate_weights`'s signature, the sparse
    weights contract and the inertia-kernel contract are unchanged, and the change only
    REMOVES names from a retention shortlist -- no state layout or "who writes the row"
    moves. It is UNCONDITIONAL (no flag): retention is a churn-suppression courtesy for
    qualifying incumbents, never a way to keep a disqualified one alive. See §54.

    `BASE_VERSION 2.4.0` (2026-11-26) fixes post-warmup denominator dilution in
    `consolidation_density` (CQ2) by masking both numerator and denominator with
    `va_available`, eliminating ~19 bars of artificial dilution following warmup.

    `BASE_VERSION 2.5.0` (2026-11-26) resolves zero-request semantics (`ZR1`,
    `docs/development_plan.md` §2.30): instruments all 10 model zero-target producer sites
    with additive metadata (`request_semantics`, `pre_gate_weight`, `veto_reason`)
    published via `self._last_request_meta`, allowing position policy Gate 6 to distinguish
    non-exit zero allocations (`ENTRY_PENDING`, `SUB_THRESHOLD`) from true risk exits (`VETO`,
    `LIQUIDATION`) and prevent accidental inertia streak advancement or premature liquidation.

    `BASE_VERSION 2.6.0` (2026-11-27) resolves inertia echo desynchronization (`VT3`,
    `docs/development_plan.md` §2.36): instruments the daily inline inertia loop with
    `bar_inertia_meta` published via `self._last_inertia_meta` side-channel, recording
    pre-inertia/post-inertia weights, tenure lock, and carry reasons so external
    execution/lifecycle engines can suppress spurious inertia-carried BUY echoes
    when real holdings differ from model holdings (e.g. after voided tickets).

    `BASE_VERSION 2.6.1` (2026-12-01) tightens `_last_inertia_meta` `tenure_locked` /
    `carry_reason` attribution to require sell-candidacy matching `AssetPolicy.inertia_step`
    (distinguishing sub-band micro-trim `INERTIA` carries during `held_bars < min_holding_bars`
    from genuine `TENURE_LOCKED` sell suppressions; zero weight change).

    `BASE_VERSION 2.7.0` (2026-12-03) adds `"000999.SZ": "pharma"` and `"600900.SH": "utilities"`
    to `CHINA_EQUITY_SECTORS` so `max_assets_per_sector` throttling and live `sector_source`
    provenance cover all 20 symbols in `custom_astock_202609_20_new` without `code_prefix_fallback`.

    `BASE_VERSION 2.8.0` (2026-12-06) adds the opt-in, default-OFF (`False`) post-vol
    bounded pure-formula alpha tilt (`blend_enable_post_vol_alpha_tilt`,
    `blend_post_vol_alpha_tilt_gamma=0.20`) via `_compute_post_vol_alpha_tilt_z(...)`
    between cooldown/cap clamping and `min_entry_bars` / `PortfolioSequencer` (`AB4`).

    `BASE_VERSION 3.0.0` (2026-12-08) BREAKS the stop-anchor contract: the risk-control
    entry anchor no longer self-derives from the bar's close and MUST arrive as
    `params["entry_cost_basis"]` (the operator/user weighted fill cost). A held symbol
    with a missing or non-positive basis raises `ValueError` at its anchor bar. No
    position => no anchor demand => no error.

    `BASE_VERSION 3.1.0` (2026-12-08) is a BACKWARD-COMPATIBLE contract extension
    of that same input: `entry_cost_basis[sym]` now accepts a date-indexed
    `pandas.Series` as well as a scalar. The Series is resolved per bar on the
    ANCHOR BAR (exact date, else the most recent already-priced bar, else the same
    fail-closed `ValueError`) via `_lookup_entry_cost_basis`. This is what lets a
    backtest anchor the risk stop on the price each BUY actually fills at
    (`next_open` under `--execution-price next_open`) instead of one scalar for the
    whole run, while the live path keeps passing its single operator cost. The
    scalar path is untouched: same value, same error message, same bars.

    `BASE_VERSION 3.2.0` (2026-12-08) makes the SOURCE OF "HELD" a CALLER
    DECLARATION via the optional `params["held_symbols"]`, because the operator cost
    map can only describe real broker positions:

      * omitted / `None` (backtest, historical default): unchanged -- the simulated
        book is the held population, every `prev_w > 1e-4` symbol must carry a
        positive `entry_cost_basis`, missing => the same fail-closed `ValueError`;
      * supplied (live: the real broker holdings, cash legs excluded): only a
        DECLARED symbol owes an operator cost. A symbol the SIMULATION held on some
        historical bar but the broker does not is a HISTORICAL SIMULATED POSITION --
        signal / cooldown / peak arithmetic only, no real order, hence no operator
        cost -- and anchors on that bar's close (`reference` basis) without raising.
        An empty iterable declares "book currently empty".

    `BASE_VERSION 3.3.0` (2026-12-08) makes the SOURCE OF RISK STATE explicit via
    `params["risk_book_source"]` (backtest and live run the SAME stop code, only the
    state origin differs):

      * `"engine_ledger"` (default, backtest): unchanged -- the per-bar simulated
        book (`prev_w`, `asset_entry_price`/`asset_peak_price`, cooldown) is the state,
        anchors resolve from `entry_cost_basis`, and every historical bar runs the
        stop / cooldown / entry-confirmation / expansion-confirmation transitions.
      * `"caller_book"` (live): the caller injects the REAL ledger as
        `params["live_book"] = {sym: {"cost": float, "peak": float}}`. Historical bars
        run NO risk-state transition at all (no anchor, no stop, no cooldown, no
        entry/expansion confirmation) -- they only feed regime IC, volatility and
        sleeve weights. On the DECISION bar (the last one) the anchors/peaks are
        seeded from `live_book` and the SAME `_asset_stop_verdict` math runs once; a
        breached name is zeroed through `asset_emergency_df`. `asset_cooldown_until`
        is deliberately NOT written: real re-entry cooldown lives in the lifecycle
        layer (`common/position_lifecycle.py`), not here.
        `live_book` keys are the sole held population (a supplied `held_symbols` is
        ignored); an empty `live_book` issues a normal ticket with no anchor; any
        missing / non-finite / non-positive `cost` raises the same fail-closed
        `ValueError` naming the symbol and bar.

    `BASE_VERSION 3.4.0` (2026-12-08, owner correction) restores ENTRY / EXPANSION /
    EXIT CONFIRMATION on the `caller_book` (live) path, which 3.3.0 had switched off
    wholesale -- that was wrong: a live ticket must be confirmed by the engine, not by
    the caller's lifecycle layer alone. The live path now replays a CONFIRMATION WINDOW
    of the last `W = max(min_entry_bars, guard_latency_bars)` bars of ITS OWN raw targets
    (the same sleeve composition, vetoes and caps the main loop already computed -- no
    second weight formula) and re-derives the counters from that window:

      * entry: a candidate needs `raw target >= entry_thresh` on the last
        `min_entry_bars` bars consecutively, else the decision-bar target is 0 and the
        bar is published as `ENTRY_PENDING`; the in-loop confluence / spring fast paths
        are NOT replayed (a live entry is never faster than its backtest sibling);
      * expansion: a held name asking for `>= min_weight_change` more needs the same
        consecutive persistence, else the request is suppressed to the current weight;
      * exit: a `live_book` holding needs `guard_latency_bars` consecutive trailing
        zero-signal bars; below that the CURRENT weight is frozen (no liquidation), at or
        above it the decision bar is zeroed;
      * an already-held name is entry-CONFIRMED by construction, and its exit streak
        starts from the window's trailing zeros;
      * fewer than `W` bars of history is a FAIL-SAFE: no entry is opened, no pending
        signal is published, and existing holdings are frozen (decision-bar stop still
        applies).

    RISK STATE IS STILL NOT REPLAYED (unchanged from 3.3.0): historical bars create no
    anchor, trigger no stop and never advance `asset_cooldown_until`; the stop is judged
    once, on the decision bar, from `live_book`'s `cost`/`peak`. Backtest (`engine_ledger`)
    weights, error text and side channels are byte-identical to 3.3.0.
    """

    BASE_VERSION: str = "3.4.0"
    version: str = "1.0.0"

    def __init__(
        self,
        name: str = "base_blend",
        param_prefix: str = "blend",
        alt_param_prefixes: Optional[List[str]] = None,
        config: Optional["StrategyConfig"] = None,
        factor_tags: Optional[List[str]] = None,
        version: Optional[str] = None,
        base_version: Optional[str] = None,
    ):
        if config is None:
            from pipeline.research_strategy.rs.config import StrategyConfig
            self.config = StrategyConfig()
        else:
            self.config = config
        self.param_prefix = param_prefix
        self.alt_param_prefixes = alt_param_prefixes or []
        self.base_version: str = base_version or getattr(self.__class__, "BASE_VERSION", "3.4.0")
        strat_version: str = version or getattr(self.__class__, "version", "1.0.0")
        tags = factor_tags or [
            "regime_trend_strength",
            "absolute_momentum_trend",
            "relative_momentum",
            "volatility_targeting",
        ]
        super().__init__(name=name, param_grid={}, factor_tags=tags, version=strat_version)
        self._last_request_meta: Dict[pd.Timestamp, Dict[str, Dict[str, Any]]] = {}
        self._last_inertia_meta: Dict[pd.Timestamp, Dict[str, Dict[str, Any]]] = {}
        # --- (2026-11-17, observability-only) Empty-style-bucket warning dedupe.
        # `_compute_adaptive_weights` used to emit the SAME warning on EVERY bar
        # with an incomplete style-bucket classification -- in practice on every
        # bar of a multi-year run (measured on a live `deploy_stderr`: 28,286
        # lines, 89.8% of the whole log), which buried the warnings that matter.
        # This dict is pure log bookkeeping: no weight / bucket / budget / return
        # value below is ever read from it, and every mutation is exception-guarded
        # so the log path cannot raise into the weight computation.
        self._eb_warn_state: Dict[str, Any] = _new_empty_bucket_warn_state()

    def get_version_info(self, params: Optional[dict] = None) -> Dict[str, Any]:
        sub_strats = {}
        try:
            sub_strats = self.get_sub_strategies(universe={}, params=params)
        except Exception:
            sub_strats = {}
        return {
            "version": str(self.version),
            "base_version": str(self.base_version),
            "composite_version": f"{self.version} [base: {self.base_version}]",
            "template_name": self.name,
            "strategy_class": self.__class__.__name__,
            "sub_strategies": {
                k: {
                    "class": inst.__class__.__name__,
                    "version": getattr(inst, "version", "1.0.0"),
                }
                for k, inst in (sub_strats or {}).items()
            },
        }

    @property
    def version_string(self) -> str:
        return f"v{self.version} [base: v{self.base_version}]"

    def resolve_param(
        self,
        p: dict,
        name: str,
        default: Any = None,
        param_type: Optional[type] = None,
    ) -> Any:
        """Resolves configuration parameter across runtime params and StrategyConfig.

        Resolution precedence:
        1. p[f"{param_prefix}_{name}"]
        2. p[f"{alt_prefix}_{name}"] (e.g. ccsb fallback to crb)
        3. p[f"blend_{name}"]
        4. p[name]
        5. getattr(cfg, f"{param_prefix}_{name}")
        6. getattr(cfg, f"{alt_prefix}_{name}")
        7. getattr(cfg, f"blend_{name}")
        8. getattr(cfg, name)
        9. default
        """
        cfg = self.config
        prefixes = [self.param_prefix] + self.alt_param_prefixes

        # 1. Runtime parameter overrides
        for prefix in prefixes:
            if prefix:
                full_key = f"{prefix}_{name}"
                if full_key in p:
                    val = p[full_key]
                    return param_type(val) if param_type is not None and val is not None else val

        if f"blend_{name}" in p:
            val = p[f"blend_{name}"]
            return param_type(val) if param_type is not None and val is not None else val

        if name in p:
            val = p[name]
            return param_type(val) if param_type is not None and val is not None else val

        # 2. Config object attributes
        for prefix in prefixes:
            if prefix:
                full_key = f"{prefix}_{name}"
                if hasattr(cfg, full_key):
                    val = getattr(cfg, full_key)
                    if val is not None:
                        return param_type(val) if param_type is not None else val

        if hasattr(cfg, f"blend_{name}"):
            val = getattr(cfg, f"blend_{name}")
            if val is not None:
                return param_type(val) if param_type is not None else val

        if hasattr(cfg, name):
            val = getattr(cfg, name)
            if val is not None:
                return param_type(val) if param_type is not None else val

        return default

    # -- Task C6.2: the two DISTINCT "confluence" sizing switches ----------------
    #
    # There are two unrelated switches whose names both contain "confluence":
    #
    #   * LEGACY_CONFLUENCE_SIZING_KEY (`confluence_sizing`, blend-prefixed
    #     `blend_confluence_sizing`, cdhb-prefixed `cdhb_confluence_sizing`)
    #     -> the long-standing `c_mult` confluence/resonance sizing block that
    #        multiplies the pre-emptive thrust score by 0.6 / 1.1 / 1.6. Default
    #        True for the `cdhb` prefix; `chan_dual_hybrid_blend` pins it True in
    #        strategies_config.json.
    #   * TRACK_C_ANCHOR3_CONFLUENCE_SIZING_KEY (`enable_vp_confluence_sizing`,
    #     blend-prefixed `blend_enable_vp_confluence_sizing`) -> Track C Anchor 3,
    #     the VP/VAH + Wyckoff effort-result *modifier* that nudges `conf_count`
    #     and applies a 0.6 damping. Default False and absent from every blend
    #     block in strategies_config.json, i.e. Anchor 3 is OFF everywhere today.
    #
    # They are NOT synonyms and neither implies the other. Anchor 3 is a modifier
    # of the legacy block, so its code is nested inside `if legacy_confluence_sizing:`
    # -- that nesting is a documented precondition, not a shared switch. Auditing
    # Track C activation by grepping for the substring "confluence" is therefore
    # WRONG; use `confluence_sizing_gates()` below.
    LEGACY_CONFLUENCE_SIZING_KEY: str = "confluence_sizing"
    TRACK_C_ANCHOR3_CONFLUENCE_SIZING_KEY: str = "enable_vp_confluence_sizing"

    def confluence_sizing_gates(self, params: Optional[dict] = None) -> Dict[str, bool]:
        """Resolve the two independent confluence switches, each from ITS OWN key.

        Returns
        -------
        dict with two keys:
          * ``legacy_confluence_sizing`` -- the legacy `c_mult` confluence/resonance
            sizing (``confluence_sizing`` / ``<prefix>_confluence_sizing``).
          * ``anchor3_vp_confluence_sizing`` -- Track C Anchor 3
            (``enable_vp_confluence_sizing`` / ``<prefix>_enable_vp_confluence_sizing``).

        This is the single authoritative attribution point: `generate_weights`
        reads both flags from here, and the audit/regression tests assert against
        it, so `cdhb_confluence_sizing=true` can never again be read as
        "Anchor 3 is enabled".

        NOTE (deliberate): the two key strings are passed to `resolve_param` as
        LITERALS, not through the class constants above. The workspace's config-wiring
        analyzer (`pipeline/tests/test_config_wiring.py`) proves a `StrategyConfig` field
        is wired by matching a literal string at `resolve_param`'s name argument, so a
        constant would make all three of `cdhb_confluence_sizing`,
        `blend_enable_vp_confluence_sizing` and `enable_vp_confluence_sizing` look like
        zombies. `test_c62_anchor3_is_nested_in_legacy_block_and_keys_stay_distinct`
        pins the constants to these literals so the two cannot drift apart.
        """
        p = params or {}
        return {
            "legacy_confluence_sizing": self.resolve_param(
                p, "confluence_sizing", (self.param_prefix == "cdhb"), bool
            ),
            "anchor3_vp_confluence_sizing": self.resolve_param(
                p, "enable_vp_confluence_sizing", False, bool
            ),
        }

    def get_sub_strategies(
        self, universe: Dict[str, pd.DataFrame], params: Optional[dict] = None
    ) -> Dict[str, AllocationTemplate]:
        """Subclasses must implement this to return {strategy_key: template_instance}."""
        raise NotImplementedError("Subclasses must implement get_sub_strategies")

    def get_sub_strategy_weights(self, params: Optional[dict] = None) -> Dict[str, float]:
        """Subclasses must implement this to return {strategy_key: base_weight}."""
        raise NotImplementedError("Subclasses must implement get_sub_strategy_weights")

    def compute_regime_weights(
        self,
        base_weights: Dict[str, float],
        breadth: float,
        thrust: float,
        date: Any,
        params: Optional[dict] = None,
    ) -> Dict[str, float]:
        """Hook for dynamic regime-adaptive weighting (Bull / Bear / Chop).
        Default returns base_weights unchanged.
        """
        return base_weights

    def _classify_sub_strategy_styles(
        self, sub_strats: Dict[str, AllocationTemplate], params: Optional[dict] = None
    ) -> Dict[str, str]:
        """Classifies sub-strategies into institutional style buckets:
        - 'momentum': Trend following, multi-scale momentum, breakout (e.g. chan_three_type, wq_alpha41)
        - 'reversal': Mean reversion, microstructure, shadow exhaustion (e.g. wq_alpha12, wq_alpha53, gtja_alpha16)
        - 'defensive': Crash protection, carry, cash preservation (e.g. chan_vaa_compound, permanent, BIL)
        """
        classification = {}
        for sname, strat in sub_strats.items():
            name_lower = sname.lower()
            tags = getattr(strat, "factor_tags", []) or []
            tags_lower = [str(t).lower() for t in tags]

            # Priority 1: Defensive / Carry
            if (
                any(k in name_lower for k in ("vaa", "defensive", "permanent", "bil", "hfea", "cash"))
                or any(k in tags_lower for k in ("defensive", "carry", "cash"))
            ):
                classification[sname] = "defensive"
            # Priority 2: Reversal / Microstructure
            elif (
                any(k in name_lower for k in ("reversal", "mean_reversion", "rsi", "gtja", "alpha12", "alpha53", "alpha101", "shadow", "microstructure", "spring", "wyckoff"))
                or any(k in tags_lower for k in ("mean_reversion", "reversal", "microstructure", "order_flow"))
            ):
                classification[sname] = "reversal"
            # Priority 3: Momentum / Trend
            elif (
                any(k in name_lower for k in ("momentum", "trend", "breakout", "three_type", "turtle", "alpha41", "alpha6", "alpha38", "chan_vp"))
                or any(k in tags_lower for k in ("relative_momentum", "absolute_momentum_trend", "regime_trend_strength", "breakout"))
            ):
                classification[sname] = "momentum"
            else:
                if "vaa" in name_lower:
                    classification[sname] = "defensive"
                else:
                    classification[sname] = "momentum"
        return classification

    def _compute_rolling_sub_strategy_performance(
        self, sub_returns_slice: pd.DataFrame, min_tstat: float = 2.0
    ) -> Tuple[Dict[str, float], Dict[str, float]]:
        """Computes rolling annualized Information Ratio and Harvey-Liu-Zhu t-statistic.
        Applies Harvey, Liu & Zhu (2016) significance hurdle: zero out IR if t-stat < min_tstat or mean <= 0.
        """
        ir_map = {}
        tstat_map = {}
        if sub_returns_slice.empty or len(sub_returns_slice) < 5:
            return ir_map, tstat_map

        n_bars = len(sub_returns_slice)
        sqrt_n = np.sqrt(n_bars)
        for col in sub_returns_slice.columns:
            series = sub_returns_slice[col]
            mu = float(series.mean())
            sigma = float(series.std(ddof=1))
            if sigma > 1e-8 and mu > 0.0:
                t_stat = (mu / sigma) * sqrt_n
                ir_ann = (mu / sigma) * np.sqrt(252.0)
            else:
                t_stat = 0.0
                ir_ann = 0.0

            tstat_map[col] = t_stat
            if t_stat >= min_tstat:
                ir_map[col] = ir_ann
            else:
                ir_map[col] = 0.0

        return ir_map, tstat_map

    def _apply_lowdin_orthogonalization(self, sub_weights_matrix: pd.DataFrame) -> pd.DataFrame:
        """Applies Löwdin symmetric orthogonalization: W* = W (W^T W)^{-1/2}.
        Removes collinearity while minimizing Frobenius distance to original weights.
        """
        W = sub_weights_matrix.values.astype(float)
        n_assets, n_strats = W.shape
        if n_strats <= 1 or np.all(np.abs(W) < 1e-6):
            return sub_weights_matrix.copy()

        col_sums = W.sum(axis=0)
        active_cols = col_sums > 1e-6
        if np.sum(active_cols) <= 1:
            return sub_weights_matrix.copy()

        S = W.T @ W
        try:
            eigvals, eigvecs = np.linalg.eigh(S)
            eigvals_clipped = np.maximum(eigvals, 1e-6)
            S_inv_sqrt = eigvecs @ np.diag(1.0 / np.sqrt(eigvals_clipped)) @ eigvecs.T
            W_star = W @ S_inv_sqrt
            W_star = np.maximum(0.0, W_star)
            for j in range(n_strats):
                csum = W_star[:, j].sum()
                if csum > 1e-6 and col_sums[j] > 1e-6:
                    W_star[:, j] = W_star[:, j] * (col_sums[j] / csum)
            return pd.DataFrame(W_star, index=sub_weights_matrix.index, columns=sub_weights_matrix.columns)
        except Exception:
            return sub_weights_matrix.copy()

    def _note_regime_weighting_bar(self, empty_buckets: List[str], date: Any) -> None:
        """Bounded logging for "empty style bucket(s)" -- observability ONLY.

        WHY THIS EXISTS (2026-11-17): the 2026-10-22 incident guard below used to
        `_LOGGER.warning(...)` on every affected bar. A blend deployed without a
        `reversal` leg has that bucket empty on EVERY bar by construction, so a
        live `deploy_stderr` measured 28,286 lines / 89.8% of log volume from this
        one message, drowning the warnings that matter. The signal itself is NOT
        dropped -- the guard exists because a silently renormalized budget can
        concentrate the portfolio.

        WHICH SCHEME (the brief allowed two): an end-of-run hook IS reachable, so
        this uses the counter + summary form -- the FIRST occurrence of each
        distinct empty-bucket combination warns with its full `date` and the exact
        legacy wording, every repeat is counted silently, and
        `_flush_empty_bucket_warning_summary` logs ONE summary when
        `generate_weights` returns. The per-bar "coarse cadence" fallback was not
        needed; re-warning only when the COMBINATION changes already bounds the
        emissions at 7 (the number of non-empty subsets of the three buckets).

        Never raises: the whole body is exception-guarded, and mutating this state
        cannot change any weight (no code path reads it back into a calculation).
        """
        try:
            st = self._eb_warn_state
            st["bars"] += 1
            if not empty_buckets:
                return
            st["hits"] += 1
            st["last_date"] = date
            if st["first_date"] is None:
                st["first_date"] = date
            key = tuple(empty_buckets)
            if key not in st["combos"]:
                st["combos"].append(key)
            if not st["warned"]:
                st["warned"] = True
                st["warned_combos"].add(key)
                _LOGGER.warning(
                    "regime weighting: empty style bucket(s) %s at date=%s — sub-strategy "
                    "style classification may be incomplete (first occurrence in this weight "
                    "computation; repeats are counted and summarised once at the end)",
                    empty_buckets,
                    date,
                )
            elif key not in st["warned_combos"]:
                # A NEW combination is new information (it names style legs that were
                # not previously empty), so it gets its own warning -- still bounded
                # by the 7 possible subsets, not by the bar count.
                st["warned_combos"].add(key)
                _LOGGER.warning(
                    "regime weighting: empty style bucket(s) %s at date=%s — sub-strategy "
                    "style classification may be incomplete (NEW combination; %d affected "
                    "bar(s) so far in this weight computation)",
                    empty_buckets,
                    date,
                    st["hits"],
                )
        except Exception:  # noqa: BLE001 - logging must never raise into the weight path
            pass

    def _flush_empty_bucket_warning_summary(self) -> None:
        """One summary line per weight computation for the empty-bucket guard.

        Called by `generate_weights` AFTER the sparse weights are produced (so no
        value can depend on it). Emits nothing when no bar was affected. Reports
        occurrences vs. regime-weighted bars, first/last date, the union of empty
        bucket combinations, and how many repeat warnings were suppressed.
        """
        try:
            st = self._eb_warn_state
            if not st["hits"]:
                return
            _LOGGER.warning(
                "regime weighting summary: empty style bucket(s) on %d of %d regime-weighted "
                "bar(s) in this computation (first date=%s, last date=%s, combinations=%s, "
                "%d repeat warning(s) suppressed) — sub-strategy style classification may be "
                "incomplete",
                st["hits"],
                st["bars"],
                st["first_date"],
                st["last_date"],
                [list(k) for k in st["combos"]],
                max(0, st["hits"] - len(st["warned_combos"])),
            )
        except Exception:  # noqa: BLE001 - logging must never raise into the weight path
            pass

    def _compute_adaptive_weights(
        self,
        sub_strats: Dict[str, AllocationTemplate],
        base_weights: Dict[str, float],
        sub_returns_slice: pd.DataFrame,
        weighting_mode: str,
        breadth_val: float,
        thrust: float,
        vol_z: float,
        persistence: float,
        adaptive_min_tstat: float,
        adaptive_shrinkage: float,
        date: Any,
        params: Optional[dict] = None,
        median_d: Optional[float] = None,
        # (2026-10-22 incident) Optional hooks threaded from generate_weights:
        # - thrust_active: hysteresis-adjusted macro thrust flag. When None the
        #   legacy `thrust >= thrust_thresh` comparison is used unchanged.
        # - prev_bucket_weights: previous bar's normalized style-bucket weights
        #   used to delta-clamp renormalization (Fix 3).
        # - bucket_renorm_max_delta: max per-bar style-bucket weight change;
        #   None disables clamping (unchanged legacy behavior).
        # - bucket_weights_out: mutable dict mutated in place to record this
        #   bar's normalized bucket weights for the next iteration.
        thrust_active: Optional[bool] = None,
        prev_bucket_weights: Optional[Dict[str, float]] = None,
        bucket_renorm_max_delta: Optional[float] = None,
        bucket_weights_out: Optional[Dict[str, float]] = None,
    ) -> Dict[str, float]:
        """Dynamically computes sub-strategy blend weights under selected weighting mode:
        - 'rolling_ic_ir': Bayesian shrinkage on rolling annualized IR with HLZ t-stat filter.
        - 'regime_adaptive': Gu-Kelly-Xiu macro style routing across Momentum / Reversal / Defensive.
        - 'regime_ic_ir_hybrid': Two-layer hybrid combining macro style budget routing and intra-bucket rolling IC-IR.
        """
        p = params or {}
        thrust_thresh = self.resolve_param(p, "thrust_thresh", 0.60, float)
        breadth_bull_thresh = self.resolve_param(p, "breadth_bull_thresh", 0.30, float)
        enable_structural_regime = self.resolve_param(p, "enable_structural_regime", True, bool)
        if bucket_renorm_max_delta is None:
            bucket_renorm_max_delta = self.resolve_param(p, "bucket_renorm_max_delta", None, float)
        # Hysteresis-adjusted thrust gate: use the threaded flag when present,
        # otherwise fall back to the exact legacy comparison.
        thrust_on = (thrust >= thrust_thresh) if thrust_active is None else bool(thrust_active)

        # If all sub-strategies have zero base weights (e.g. explicitly disabled by caller), return as-is
        if sum(base_weights.values()) <= 1e-6:
            return base_weights

        if weighting_mode == "rolling_ic_ir":
            if sub_returns_slice.empty or len(sub_returns_slice) < 5:
                return base_weights
            ir_map, _ = self._compute_rolling_sub_strategy_performance(sub_returns_slice, adaptive_min_tstat)
            active_keys = [k for k, bw in base_weights.items() if bw > 1e-6]
            if not active_keys:
                return base_weights
            tot_ir = sum(max(0.0, ir_map.get(k, 0.0)) for k in active_keys)
            if tot_ir > 1e-6:
                weights = {}
                for k, bw in base_weights.items():
                    if k in active_keys:
                        raw_w = max(0.0, ir_map.get(k, 0.0)) / tot_ir
                        weights[k] = (1.0 - adaptive_shrinkage) * raw_w + adaptive_shrinkage * bw
                    else:
                        weights[k] = 0.0
                tot_w = sum(weights.values())
                return {k: v / tot_w for k, v in weights.items()} if tot_w > 0 else base_weights
            return base_weights

        elif weighting_mode in ("regime_adaptive", "regime_ic_ir_hybrid"):
            style_map = self._classify_sub_strategy_styles(sub_strats, p)
            # Track C Anchor 1: Macro State Machine Budgeting with Fractal Dimension D_t
            if enable_structural_regime and median_d is not None and not np.isnan(median_d):
                if (breadth_val >= 0.60) or thrust_on or (median_d < 1.45 and vol_z < 1.0):
                    budgets = {"momentum": 0.80, "reversal": 0.15, "defensive": 0.05}
                elif (breadth_val >= breadth_bull_thresh and vol_z <= 2.0) or (median_d > 1.55):
                    budgets = {"momentum": 0.15, "reversal": 0.75, "defensive": 0.10}
                else:
                    budgets = {"momentum": 0.05, "reversal": 0.10, "defensive": 0.85}
            else:
                # Gu, Kelly & Xiu (2020) macro regime budget assignment
                if (breadth_val >= 0.60) or thrust_on or (persistence >= 0.65 and vol_z < 1.0):
                    budgets = {"momentum": 0.75, "reversal": 0.20, "defensive": 0.05}
                elif (breadth_val >= breadth_bull_thresh and vol_z <= 2.0):
                    budgets = {"momentum": 0.20, "reversal": 0.65, "defensive": 0.15}
                else:
                    budgets = {"momentum": 0.05, "reversal": 0.10, "defensive": 0.85}

            bucket_members = {"momentum": [], "reversal": [], "defensive": []}
            for k, bw in base_weights.items():
                if bw > 1e-6:
                    b_name = style_map.get(k, "momentum")
                    bucket_members[b_name].append(k)

            # (2026-10-22 incident) Empty style buckets previously went unnoticed:
            # a fully-renormalized budget that silently omitted a style bucket
            # concentrated the portfolio (e.g. defensive bucket jump). Warn so a
            # missing classification is visible instead of silently renormalizing.
            empty_buckets = [b for b in ("momentum", "reversal", "defensive") if not bucket_members[b]]
            # (2026-11-17 人工批准的例外，历史说明) 仅日志去重，不改任何数值/权重/风控；
            # 当时按 AGENTS §7 本应升 BASE_VERSION，因实盘账簿冷启动顾虑（当时的 prior-state
            # 门禁是**精确字符串**比较）获准免升。该顾虑随后被 `NV8` 的同 major 容差解除
            # （`scripts/live_preflight.py::_version_majors_match`），故 2.0.0 -> 2.1.0 已随
            # Track T 退役落实，且 2.0.0 的旧快照在 2.1.0 下**仍可采纳**。若日后在此处做功能
            # 性改动，升版义务照旧。
            #
            # (2026-11-17, observability-only) First occurrence + each new combination
            # warn, repeats are counted, one summary is flushed when `generate_weights`
            # returns. `empty_buckets` itself is untouched and the renormalization right
            # below is byte-for-byte the previous behaviour.
            self._note_regime_weighting_bar(empty_buckets, date)
            _LOGGER.debug(
                "regime weighting bar=%s breadth=%.3f thrust=%.3f budgets=%s members=%s",
                date, breadth_val, thrust, budgets, {b: len(v) for b, v in bucket_members.items()},
            )

            active_budgets = {b: budgets[b] for b in budgets if bucket_members[b]}
            tot_b = sum(active_budgets.values())
            if tot_b > 0:
                norm_budgets = {b: v / tot_b for b, v in active_budgets.items()}
            else:
                if bucket_weights_out is not None:
                    bucket_weights_out.clear()
                return base_weights

            _LOGGER.debug("regime weighting bar=%s pre-renorm=%s", date, norm_budgets)

            # (2026-10-22 incident) Delta-clamp bucket renormalization toward the
            # previous bar's bucket weights to prevent a single-bar regime flip
            # from 4x-ing a style bucket (defensive 0.10 -> 0.40). The new bucket
            # allocation may move at most `bucket_renorm_max_delta` from its prior
            # value, then renormalizes. None leaves legacy behavior unchanged.
            if bucket_renorm_max_delta is not None and prev_bucket_weights:
                clamped = {}
                for b, alloc in norm_budgets.items():
                    prev = float(prev_bucket_weights.get(b, 0.0))
                    if alloc > prev + bucket_renorm_max_delta:
                        clamped[b] = prev + bucket_renorm_max_delta
                    elif alloc < prev - bucket_renorm_max_delta:
                        clamped[b] = max(0.0, prev - bucket_renorm_max_delta)
                    else:
                        clamped[b] = alloc
                tot_clamped = sum(max(0.0, v) for v in clamped.values())
                if tot_clamped > 0:
                    norm_budgets = {b: max(0.0, v) / tot_clamped for b, v in clamped.items()}
                    _LOGGER.debug("regime weighting bar=%s delta-clamped=%s", date, norm_budgets)

            # Record this bar's normalized bucket weights for next iteration.
            if bucket_weights_out is not None:
                bucket_weights_out.clear()
                bucket_weights_out.update(norm_budgets)

            weights = {}
            if weighting_mode == "regime_adaptive" or sub_returns_slice.empty or len(sub_returns_slice) < 5:
                for b, b_alloc in norm_budgets.items():
                    members = bucket_members[b]
                    sum_base = sum(base_weights[m] for m in members)
                    for m in members:
                        rel_bw = (base_weights[m] / sum_base) if sum_base > 0 else (1.0 / len(members))
                        weights[m] = b_alloc * rel_bw
            else:
                # Two-layer hybrid: macro budget + intra-bucket rolling IC-IR
                ir_map, _ = self._compute_rolling_sub_strategy_performance(sub_returns_slice, adaptive_min_tstat)
                for b, b_alloc in norm_budgets.items():
                    members = bucket_members[b]
                    sum_base = sum(base_weights[m] for m in members)
                    tot_ir_b = sum(max(0.0, ir_map.get(m, 0.0)) for m in members)
                    for m in members:
                        rel_bw = (base_weights[m] / sum_base) if sum_base > 0 else (1.0 / len(members))
                        if tot_ir_b > 1e-6:
                            raw_ir_w = max(0.0, ir_map.get(m, 0.0)) / tot_ir_b
                            intra_w = (1.0 - adaptive_shrinkage) * raw_ir_w + adaptive_shrinkage * rel_bw
                        else:
                            intra_w = rel_bw
                        weights[m] = b_alloc * intra_w

            tot_w = sum(weights.values())
            return {k: v / tot_w for k, v in weights.items()} if tot_w > 0 else base_weights

        # Fallback to static compute_regime_weights hook
        return self.compute_regime_weights(base_weights, breadth_val, thrust, date, p)

    def generate_weights(self, universe: Dict[str, pd.DataFrame], params: dict = None) -> pd.DataFrame:
        cfg = self.config
        p = params or {}
        # (2026-11-17, observability-only) Restart the empty-style-bucket warning
        # counters for THIS weight computation; their one-line summary is logged
        # just before this method returns. Log bookkeeping only -- no value below
        # reads it.
        self._eb_warn_state = _new_empty_bucket_warn_state()
        # (2026-11-20, `BASE_VERSION 2.2.0`) Live-path side channel for the
        # OPT-IN forced-exit rule. Reset on EVERY call so a previous ON run can
        # never leak its exits into a later OFF run. It stays an EMPTY dict
        # unless the flag is on, and it is a SEPARATE attribute -- the
        # `AllocationTemplate` / `composite_spec` return contract is untouched.
        self._last_forced_exits: Dict[pd.Timestamp, Set[str]] = {}
        # (2026-11-26, `BASE_VERSION 2.5.0`) Side channel for zero-request semantics
        # metadata (`ZR1`). Reset on EVERY call so an earlier run cannot leak.
        self._last_request_meta: Dict[pd.Timestamp, Dict[str, Dict[str, Any]]] = {}
        request_meta_by_date: Dict[pd.Timestamp, Dict[str, Dict[str, Any]]] = {}
        # (2026-11-27, `BASE_VERSION 2.6.0`) Side channel for inertia metadata (`VT3`).
        # Reset on EVERY call so an earlier run cannot leak.
        self._last_inertia_meta: Dict[pd.Timestamp, Dict[str, Dict[str, Any]]] = {}
        inertia_meta_by_date: Dict[pd.Timestamp, Dict[str, Dict[str, Any]]] = {}

        # Core parameters with institutional defaults
        cash_proxy = self.resolve_param(p, "cash_proxy", getattr(cfg, "cash_proxy", "BIL"), str)
        max_single_pos = self.resolve_param(p, "max_single_position", 0.20, float)
        bull_max_pos = self.resolve_param(p, "bull_max_single_position", 0.20, float)
        min_weight_change = self.resolve_param(p, "min_weight_change", 0.05, float)
        entry_thresh = self.resolve_param(p, "entry_threshold", min_weight_change, float)
        min_holding_bars = self.resolve_param(p, "min_holding_bars", 2, int)
        # (2026-12-08, `BASE_VERSION 3.4.0`) The confirmation window. `W` is the number
        # of TRAILING bars the `caller_book` (live) path replays to re-derive the
        # entry / expansion / exit confirmation counters its `engine_ledger` sibling
        # accumulates in the per-bar loop. It is defined as
        # `W = max(min_entry_bars, guard_latency_bars)` -- the longest of the two
        # confirmation windows must be observable, otherwise a live exit can never be
        # confirmed (guard) or a live entry can never clear its streak (min_entry).
        # `guard_latency_bars` is resolved on its own (bare name is collision-free: it
        # is NOT a `StrategyConfig` field, verified by grep, so the 2026-10-21
        # `wq_alpha_id` shape cannot recur) and `min_entry_bars` keeps its historical
        # default of `guard_latency_bars` -> identical default resolution to 3.3.0.
        guard_latency_bars = self.resolve_param(p, "guard_latency_bars", 2, int)
        min_entry_bars = self.resolve_param(p, "min_entry_bars", self.resolve_param(p, "guard_latency_bars", 2, int), int)
        confirm_window_bars = max(int(min_entry_bars), int(guard_latency_bars), 1)
        thrust_incumbent_bonus = self.resolve_param(p, "thrust_incumbent_bonus", 1.20, float)
        dd_reduce_thresh = self.resolve_param(p, "dd_reduce_thresh", 0.10, float)
        dd_defensive_thresh = self.resolve_param(p, "dd_defensive_thresh", 0.15, float)
        dd_stop_thresh = self.resolve_param(p, "dd_stop_thresh", 0.20, float)
        tier1_cooldown_bars = self.resolve_param(p, "tier1_cooldown_bars", 15, int)
        stop_cooldown_bars = self.resolve_param(p, "stop_cooldown_bars", 21, int)
        dynamic_cash = self.resolve_param(p, "dynamic_cash_deployment", True, bool)
        breadth_lookback = self.resolve_param(p, "breadth_lookback", 50, int)
        breadth_bull_thresh = self.resolve_param(p, "breadth_bull_thresh", 0.30, float)
        thrust_lookback = self.resolve_param(p, "thrust_lookback", 10, int)
        thrust_thresh = self.resolve_param(p, "thrust_thresh", 0.60, float)
        target_bull_exposure = self.resolve_param(p, "target_bull_exposure", 0.80, float)
        enable_vol_targeting = self.resolve_param(p, "enable_vol_targeting", True, bool)
        target_vol = self.resolve_param(p, "target_vol", 0.12, float)
        target_bull_vol = self.resolve_param(p, "target_bull_vol", 0.24, float)
        target_bear_vol = self.resolve_param(p, "target_bear_vol", 0.12, float)
        smooth_drawdown = self.resolve_param(p, "smooth_drawdown", True, bool)

        # Institutional feature switches (defaulting to enabled per workspace instructions)
        vol_model = self.resolve_param(p, "vol_model", "garman_klass", str)
        stop_mode = self.resolve_param(p, "stop_mode", "atr_trailing", str)
        stop_atr_mult = self.resolve_param(p, "stop_atr_mult", 4.5, float)
        asset_stop_cooldown_bars = self.resolve_param(p, "asset_stop_cooldown_bars", 5, int)
        # (2026-12-08, `BASE_VERSION 3.0.0`) The risk-control ENTRY ANCHOR is the
        # operator/user cost basis that arrives with the submitted order ticket (the
        # weighted FILL cost), supplied through the `params` side channel exactly like
        # the other live-path inputs. The engine NO LONGER derives it from a close
        # price: a held symbol whose basis is absent or non-positive fails closed at
        # the anchor bar (see the stop-anchor block in the daily loop). This is a
        # CONTRACT BREAK (new mandatory input) => `BASE_VERSION` major bump.
        entry_cost_basis = (params or {}).get("entry_cost_basis") or {}
        # (2026-12-08, `BASE_VERSION 3.2.0`) THE CALLER DECLARES WHAT "HELD" MEANS.
        # `entry_cost_basis` is an OPERATOR input: only real broker positions have a
        # weighted fill cost, and only a real position needs a stop ladder. On the
        # backtest path the simulated book IS the held population, so the caller
        # supplies `held_symbols=None` (or omits it) and the engine keeps demanding a
        # basis for every `prev_w > 1e-4` symbol, exactly as in 3.1.0. On the live path
        # the caller passes `held_symbols=<real broker holdings>`; anything the
        # SIMULATION thought it held on some historical bar but the broker does not is
        # a bookkeeping shadow (signal/cooldown arithmetic only, no order ticket), so it
        # gets the close-price reference anchor instead of an operator cost. Empty
        # iterable (not `None`) is a legitimate declaration: "book currently empty".
        # See the stop-anchor block in the daily loop for both branches.
        held_symbols = (params or {}).get("held_symbols")
        # (2026-12-08, `BASE_VERSION 3.3.0`) THE SOURCE OF THE RISK BOOK. Both values
        # execute the SAME stop decision (`_asset_stop_verdict`); they only select
        # WHERE the state comes from. `engine_ledger` (default) is the historical
        # backtest path: the per-bar simulated book is the state. `caller_book` is the
        # live path: historical bars run no risk-state transition at all, and the
        # decision bar is seeded from the caller's real ledger (`live_book`). The
        # declared `held_symbols` population is DEMOTED: when `live_book` exists its
        # keys are the only held set (a shipped `held_symbols` is ignored).
        risk_book_source = (params or {}).get("risk_book_source", "engine_ledger")
        if risk_book_source not in ("engine_ledger", "caller_book"):
            raise ValueError(
                f"unknown risk_book_source {risk_book_source!r}: expected "
                f"'engine_ledger' (backtest, engine book) or 'caller_book' "
                f"(live, caller-injected params['live_book'])"
            )
        live_book = (params or {}).get("live_book") or {}
        if risk_book_source == "caller_book":
            held_set = frozenset(live_book)
        else:
            held_set = frozenset(held_symbols) if held_symbols is not None else None
        normal_cooldown_bars = self.resolve_param(p, "normal_cooldown_bars", self.resolve_param(p, "reentry_cooldown_bars", 1, int), int)
        adaptive_inertia = self.resolve_param(p, "adaptive_inertia", True, bool)
        asymmetric_sells = self.resolve_param(p, "asymmetric_sells", (self.param_prefix == "cdhb"), bool)
        preemptive_thrust = self.resolve_param(p, "preemptive_thrust_deployment", True, bool)
        min_thrust_assets = self.resolve_param(p, "min_thrust_assets", 5, int)
        enable_adaptive_stop_atr = self.resolve_param(p, "enable_adaptive_stop_atr", True, bool)
        enable_low_beta_inertia = self.resolve_param(p, "enable_low_beta_inertia", True, bool)
        max_assets_per_sector = self.resolve_param(p, "max_assets_per_sector", 2, int)
        adaptive_sector_throttle = self.resolve_param(p, "adaptive_sector_throttle", False, bool)
        sector_incumbent_hurdle = self.resolve_param(p, "sector_incumbent_hurdle", 0.03, float)
        # (2026-11-20, `BASE_VERSION 2.2.0`) Incumbent re-qualification switch.
        # Default `False` => the three reads below resolve to a dead `False` and
        # NOTHING downstream executes, so every existing strategy keeps its exact
        # pre-change weights. The bare names are collision-free: none of the three
        # exists as a `StrategyConfig` field (verified by grep), so `resolve_param`'s
        # final bare-name `getattr(cfg, name)` fallback can never leak a global --
        # the 2026-10-21 `wq_alpha_id` incident shape. `incumbent_exit_bars` is
        # floored at 1 because `rolling(0)` raises and a 0-bar window would veto on
        # a single spot ROC reading.
        enable_incumbent_requalification = self.resolve_param(
            p, "enable_incumbent_requalification", False, bool)
        incumbent_min_roc = self.resolve_param(p, "incumbent_min_roc", 0.0, float)
        incumbent_exit_bars = max(1, int(self.resolve_param(p, "incumbent_exit_bars", 3, int)))
        thrust_min_roc = self.resolve_param(p, "thrust_min_roc", 0.01, float)
        # (2026-11-20, `BASE_VERSION 2.3.0`) 推力候选的动量门槛，也用作「行业存量保护」
        # 的资格线。夹到 `>= 0.0` 是有意的：负动量存量不得占槽必须是不变量，即使配置把
        # `thrust_min_roc` 写成负数也不放行（负门槛只可能来自误配，不是合法意图）。
        # 不合格的在位者不得占用保留名额 —— 见下方 `sec_incumbents` 的过滤条件。
        incumbent_qualify_roc = max(thrust_min_roc, 0.0)
        thrust_sizing_mode = self.resolve_param(p, "thrust_sizing_mode", "vol_adjusted", str)
        require_asset_trend = self.resolve_param(p, "require_asset_trend", (self.param_prefix == "cdhb"), bool)
        require_rs_rank = self.resolve_param(p, "require_rs_rank", (self.param_prefix == "cdhb"), bool)
        # Task C6.2 (attribution): this is the LEGACY `c_mult` confluence/resonance
        # sizing, NOT Track C Anchor 3. Both confluence switches are resolved together
        # through `confluence_sizing_gates()` so their keys can never be swapped again
        # -- see the docstring there. `cdhb_confluence_sizing: true` in
        # strategies_config.json means "legacy resonance sizing ON", never "Anchor 3 ON".
        _confluence_gates = self.confluence_sizing_gates(p)
        legacy_confluence_sizing = _confluence_gates["legacy_confluence_sizing"]
        elastic_dd_reset = self.resolve_param(p, "elastic_drawdown_reset", (self.param_prefix == "cdhb"), bool)

        # Blend Base adaptive and weighting mode configuration
        weighting_mode = self.resolve_param(p, "weighting_mode", "rolling_ic_ir", str)
        adaptive_lookback_days = self.resolve_param(p, "adaptive_lookback_days", 60, int)
        adaptive_min_tstat = self.resolve_param(p, "adaptive_min_tstat", 2.0, float)
        adaptive_shrinkage = self.resolve_param(p, "adaptive_shrinkage", 0.20, float)
        enable_orthogonalization = self.resolve_param(p, "enable_orthogonalization", True, bool)

        # (2026-10-22 incident) Regime hysteresis (Fix 4) + bucket renormalization
        # delta-clamp (Fix 3). All default to no-op so other strategies' backtest
        # numbers are byte-for-byte unchanged.
        enable_regime_hysteresis = self.resolve_param(p, "enable_regime_hysteresis", False, bool)
        thrust_enter_thresh = self.resolve_param(p, "thrust_enter_thresh", 0.62, float)
        thrust_exit_thresh = self.resolve_param(p, "thrust_exit_thresh", 0.58, float)
        bucket_renorm_max_delta = self.resolve_param(p, "bucket_renorm_max_delta", None, float)

        # (2026-11-17 owner ruling) The six 5m FEATURE parameter reads that used to sit
        # here (`enable_intraday_5m` / `enable_5m_interval_nesting` /
        # `intraday_upvol_thresh` / `use_intraday_downside_vol` /
        # `enable_5m_stop_filter` / `intraday_cutoff_time`) are DELETED with their
        # `StrategyConfig` fields and every column-read block they gated. Track-T was a
        # refuted negative result (`docs/reports/china/ablation_intraday_5m_report.md`:
        # M1 == M0 on every column, M2/M3/M4 degrade Sharpe 0.210 -> 0.135, ERS
        # UNTRUSTED at percentile 1.0%) and no deployed strategy enabled one. The
        # `intraday_cutoff_time` local here was in fact DEAD -- never read again in this
        # module; the effective cutoff has always come from the caller
        # (`backtester/run_backtest.py`, `scripts/run_live_multi_strategy.py`).

        # Track C Multi-Theory Quantitative Synthesis Parameters (Anchors 1-5)
        enable_structural_regime = self.resolve_param(p, "enable_structural_regime", True, bool)
        enable_cyq_quality_gate = self.resolve_param(p, "enable_cyq_quality_gate", True, bool)
        min_cyq_winner_ratio = self.resolve_param(p, "min_cyq_winner_ratio", 0.20, float)
        # Task C6.1: Anchor 2's consolidation-density veto threshold. This MUST come
        # from the shared `chan_vp_min_consolidation_density` field (StrategyConfig
        # default 0.45, also 0.45 in strategies_config.json) -- the same field the
        # `chan_vp_hybrid` path already honours. Before this fix the veto was a bare
        # `0.40` float literal, so the configured value was inert on this path and the
        # live threshold silently disagreed with the declared one.
        min_consolidation_density = self.resolve_param(p, "chan_vp_min_consolidation_density", 0.45, float)
        # Task C6.2: Anchor 3's own switch (NOT the legacy `c_mult` sizing above).
        enable_vp_confluence_sizing = _confluence_gates["anchor3_vp_confluence_sizing"]
        enable_spring_fast_entry = self.resolve_param(p, "enable_spring_fast_entry", False, bool)
        enable_structural_chandelier_stop = self.resolve_param(p, "enable_structural_chandelier_stop", False, bool)
        enable_post_vol_alpha_tilt = self.resolve_param(p, "enable_post_vol_alpha_tilt", False, bool)
        post_vol_alpha_tilt_gamma = float(
            np.clip(self.resolve_param(p, "post_vol_alpha_tilt_gamma", 0.20, float), 0.0, 0.5)
        )

        symbols = list(universe.keys())
        if not symbols:
            return pd.DataFrame()

        risky_symbols = _get_risky_symbols_helper(universe, p, cfg_symbol=None, cfg_risky_universe=None, cash_proxy=cash_proxy)
        if not risky_symbols:
            return pd.DataFrame()

        # Fallback on-demand structural feature enrichment if not pre-enriched
        if (
            enable_cyq_quality_gate
            or enable_vp_confluence_sizing
            or enable_spring_fast_entry
            or enable_structural_chandelier_stop
        ):
            needs_enrich = any(
                sym in universe
                and not universe[sym].empty
                and "cyq_winner_ratio" not in universe[sym].columns
                for sym in risky_symbols
            )
            if needs_enrich:
                from common.structural_factors import enrich_universe_with_structural_features
                universe = enrich_universe_with_structural_features(universe)

        master_index = _aligned_master_index_helper(universe, risky_symbols)
        if master_index is None or len(master_index) == 0:
            return pd.DataFrame()

        post_vol_tilt_panel: Optional[pd.DataFrame] = None
        if enable_post_vol_alpha_tilt and post_vol_alpha_tilt_gamma > 0.0:
            post_vol_tilt_panel = _compute_post_vol_alpha_tilt_z(universe, master_index, risky_symbols)

        # Step 1: Precompute market breadth, 10d thrust, ROC, 50d trend, 20d slope, volume surge, and ATR
        breadth_matrix = pd.DataFrame(index=master_index, columns=risky_symbols, dtype=float)
        thrust_matrix = pd.DataFrame(index=master_index, columns=risky_symbols, dtype=float)
        roc_matrix = pd.DataFrame(index=master_index, columns=risky_symbols, dtype=float)
        roc_60_matrix = pd.DataFrame(index=master_index, columns=risky_symbols, dtype=float)
        trend_50_matrix = pd.DataFrame(index=master_index, columns=risky_symbols, dtype=float)
        ma20_slope_matrix = pd.DataFrame(index=master_index, columns=risky_symbols, dtype=float)
        vol_surge_matrix = pd.DataFrame(index=master_index, columns=risky_symbols, dtype=float)
        vol_breakout_matrix = pd.DataFrame(0.0, index=master_index, columns=risky_symbols, dtype=float)
        asset_returns = pd.DataFrame(0.0, index=master_index, columns=risky_symbols)
        asset_vol_21d = pd.DataFrame(0.0, index=master_index, columns=risky_symbols)
        atr_14_matrix = pd.DataFrame(0.0, index=master_index, columns=risky_symbols)

        for sym in risky_symbols:
            if sym in universe and not universe[sym].empty:
                df_s = universe[sym]
                c = df_s["Close"].reindex(master_index).ffill()
                ma_b = sma(c, breadth_lookback)
                breadth_matrix[sym] = (c > ma_b).astype(float)
                ma50 = sma(c, 50)
                ma20 = sma(c, 20)
                ma20_prev = ma20.shift(5)
                trend_50_matrix[sym] = (c >= ma50).astype(float)
                ma20_slope_matrix[sym] = (ma20 >= ma20_prev).astype(float)
                c_prev = c.shift(thrust_lookback)
                roc_thrust = (c / c_prev - 1.0)
                roc_matrix[sym] = roc_thrust
                roc_60_matrix[sym] = (c / c.shift(60) - 1.0).fillna(0.0)
                thrust_matrix[sym] = (roc_thrust > 0.0).astype(float)
                if "Volume" in df_s.columns:
                    v = df_s["Volume"].reindex(master_index).ffill()
                    v_ma20 = sma(v, 20)
                    base_surge = (v >= 1.2 * v_ma20)
                    vol_surge_matrix[sym] = base_surge.astype(float)
                    vol_breakout_matrix[sym] = ((v >= 1.5 * v_ma20) & (v_ma20 > 0)).astype(float).fillna(0.0)
                else:
                    vol_surge_matrix[sym] = 1.0
                    vol_breakout_matrix[sym] = 0.0

                asset_returns[sym] = c.pct_change().fillna(0.0)
                if vol_model == "garman_klass":
                    df_sym = df_s.reindex(master_index).ffill()
                    asset_vol_21d[sym] = _compute_garman_klass_vol(df_sym, 21, target_vol)
                else:
                    asset_vol_21d[sym] = (asset_returns[sym].rolling(21, min_periods=10).std() * np.sqrt(252)).fillna(target_vol)

                if stop_mode == "atr_trailing":
                    df_sym = df_s.reindex(master_index).ffill()
                    atr_14_matrix[sym] = atr(df_sym, 14).fillna(c * 0.02)
            else:
                asset_vol_21d[sym] = target_vol

        daily_breadth = breadth_matrix.mean(axis=1).fillna(0.50)
        daily_thrust = thrust_matrix.mean(axis=1).fillna(0.50)

        # (2026-11-20, `BASE_VERSION 2.2.0`) Lazy N-consecutive-bars counter for the
        # incumbent re-qualification rule (site 4 of 4). Derived PURELY from
        # `roc_matrix` (already computed above), so the counter carries NO state
        # across `generate_weights` calls -- it is a rolling count over the price
        # frame, never an accumulator. Skipped entirely when the switch is off:
        # `consec_below` stays `None` and nothing else in this method reads it.
        consec_below = None
        if enable_incumbent_requalification:
            roc_below_incumbent = (roc_matrix < incumbent_min_roc)
            consec_below = roc_below_incumbent.rolling(
                incumbent_exit_bars, min_periods=incumbent_exit_bars).sum()

        # Precompute diversified basket return volatility and macro state indicators
        basket_ret = asset_returns.mean(axis=1).fillna(0.0)
        basket_vol_21d = (basket_ret.rolling(21, min_periods=10).std() * np.sqrt(252)).fillna(target_vol)
        vol_mean_252 = basket_vol_21d.rolling(252, min_periods=20).mean().fillna(target_vol)
        vol_std_252 = basket_vol_21d.rolling(252, min_periods=20).std().replace(0, np.nan).fillna(0.04)
        vol_zscore_series = ((basket_vol_21d - vol_mean_252) / vol_std_252).fillna(0.0)
        persistence_series = (basket_ret > 0).astype(float).rolling(20, min_periods=5).mean().fillna(0.50)

        # Precompute cross-sectional median fractal dimension D_t (Track C Anchor 1)
        fractal_d_series = None
        if enable_structural_regime:
            fd_cols = [
                universe[s]["fractal_dimension"].reindex(master_index)
                for s in risky_symbols
                if s in universe and not universe[s].empty and "fractal_dimension" in universe[s].columns
            ]
            if fd_cols:
                fractal_d_series = pd.concat(fd_cols, axis=1).median(axis=1).ffill().bfill()
            else:
                try:
                    from common.structural_factors import fractal_dimension
                    basket_price = (1.0 + basket_ret).cumprod()
                    fractal_d_series = fractal_dimension(basket_price, window=60).reindex(master_index).ffill().bfill()
                except Exception:
                    fractal_d_series = None

        # Step 2: Execute sub-strategies and get daily forward-filled weights
        sub_strats = self.get_sub_strategies(universe, p)
        sub_daily = {}
        for sname, strat in sub_strats.items():
            w_sp = strat.generate_weights(universe, p)
            if not w_sp.empty:
                w_d = w_sp.reindex(master_index).ffill().fillna(0.0)
            else:
                w_d = pd.DataFrame(0.0, index=master_index, columns=symbols)
            sub_daily[sname] = _fill_out_columns(w_d, symbols)

        # Base sub-strategy weights
        raw_sub_weights = self.get_sub_strategy_weights(p)
        tot_sw = sum(raw_sub_weights.values())
        base_weights = {k: v / tot_sw for k, v in raw_sub_weights.items()} if tot_sw > 0 else raw_sub_weights

        # Precompute sub-strategy daily portfolio returns history for causal rolling performance tracking
        sub_returns_history = pd.DataFrame(0.0, index=master_index, columns=list(sub_strats.keys()))
        for sname in sub_strats.keys():
            if sname in sub_daily:
                shifted_w = sub_daily[sname].shift(1)[risky_symbols].fillna(0.0)
                sub_returns_history[sname] = (shifted_w * asset_returns[risky_symbols]).sum(axis=1).fillna(0.0)

        # Find defensive sub-strategy key if available (typically ChanVaaCompoundStrategy)
        defensive_key = None
        for k in sub_strats.keys():
            if "vaa" in k.lower():
                defensive_key = k
                break
        if defensive_key is None and sub_strats:
            for k in sub_strats.keys():
                if "defensive" in k.lower() or "permanent" in k.lower():
                    defensive_key = k
                    break

        # Step 3: Simulation loop tracking portfolio NAV, drawdown, stops, and dynamic cash
        daily_weights = pd.DataFrame(0.0, index=master_index, columns=symbols)
        desired_weights = pd.DataFrame(0.0, index=master_index, columns=symbols)
        cum_nav = 1.0
        peak_nav = 1.0
        nav_history = []
        port_ret_history = []
        tier1_counter = 0
        stop_counter = 0
        emergency_flags = []
        asset_emergency_df = pd.DataFrame(False, index=master_index, columns=risky_symbols)
        # (2026-11-20, `BASE_VERSION 2.2.0`) The FORCED-EXIT side channel: same
        # index/columns as `asset_emergency_df`, populated ONLY by the site-1
        # re-qualification sweep. It is a SEPARATE frame on purpose -- the
        # emergency frame ALSO feeds `min_holding_bars`/the sector-retention
        # guard, and a forced exit must not silently widen those.
        #   * the inertia kernel receives one row per bar as `forced_exits`, which
        #     bypasses the adaptive sell band (a sub-band exit was silently
        #     swallowed before: 5.5% < the ~6% adaptive band);
        #   * the live runner reads the same information through
        #     `self._last_forced_exits` (see the end of `generate_weights`).
        # With the flag off the frame stays all-False and is never passed on.
        incumbent_forced_exit_df = pd.DataFrame(False, index=master_index, columns=risky_symbols)

        asset_cooldown_until = {s: 0 for s in risky_symbols}
        asset_entry_price = {s: None for s in risky_symbols}
        asset_peak_price = {s: None for s in risky_symbols}
        entry_signal_bars = {s: 0 for s in risky_symbols}
        expansion_signal_bars = {s: 0 for s in risky_symbols}
        # (2026-12-08, `BASE_VERSION 3.3.0`) `caller_book` decision-bar stop verdicts.
        # The DECISION is `_asset_stop_verdict` (the one copy of the math); this set only
        # carries the resulting "clear this name" write down to the shared cap/cooldown
        # enforcement loop, because `asset_cooldown_until` is deliberately NOT written on
        # the live path (real cooldown lives in the lifecycle layer).
        caller_book_stop_zero: Set[str] = set()
        # (2026-12-08, `BASE_VERSION 3.4.0`) `caller_book` CONFIRMATION WINDOW. The live
        # path replays the last `W = max(min_entry_bars, guard_latency_bars)` bars to
        # re-derive the entry / expansion / exit confirmation counters the engine-ledger
        # loop accumulates in place. The rows stored here are the SAME `raw_w` the main
        # path already produced on those bars (sleeve composition + every veto / cap /
        # vol-targeting gate) -- there is no second weight formula. Only the trailing
        # `W` bars are kept; anything older is pruned, so a bar outside the window can
        # never contribute to a counter. Risk STATE (entry anchor, peak, stop,
        # `asset_cooldown_until`) is still NOT replayed: this buffer carries weights only.
        caller_window_targets: Dict[int, Dict[str, float]] = {}
        caller_book_held: frozenset = frozenset(live_book) if risk_book_source == "caller_book" else frozenset()

        use_inertia = (min_weight_change > 0.0 or min_holding_bars > 0)

        # --- M4.4 stage D1 (`BASE_VERSION 2.0.0`): the inertia step IS the
        # `common.position_policy` kernel, UNCONDITIONALLY. The pre-M4.2
        # `_step_asset_inertia` branch and its module-level import are deleted, so
        # there is no second engine left to select.
        #
        # `blend_use_policy_kernel` survives only as a recognisable LEGACY KEY: it
        # is still a `StrategyConfig` field and may still sit in persisted params /
        # live configs. It is NOT ignored silently -- an explicit `False` (from
        # params, else from the config attribute) logs a loud warning naming this
        # removal, then the kernel runs. Raising instead would fail-closed every
        # consumer that still carries the old opt-out (persisted strategy params,
        # the OFF arm of `pipeline/tests/test_policy_parity.py`) for a key that no
        # longer selects anything -- a bigger behaviour change than the removal,
        # and one that D1 must not make on the live path.
        #
        # Resolution is DELIBERATELY not `resolve_param`: that helper ends in a
        # bare-name `getattr(cfg, name)`, and the 2026-10-21 incident was exactly a
        # bare name (`wq_alpha_id`) falling through to a GLOBAL `StrategyConfig`
        # field and silently swapping a sub-strategy class. The lookup below uses
        # the prefixed key only -- params first, then the config attribute, with NO
        # bare-name step.
        kernel_flag = p.get("blend_use_policy_kernel")
        if kernel_flag is None:
            kernel_flag = getattr(cfg, "blend_use_policy_kernel", True)
        if bool(kernel_flag) is False:
            _LOGGER.warning(
                "blend_use_policy_kernel=False was configured but the legacy "
                "`_step_asset_inertia` path was removed in BASE_VERSION 2.0.0 "
                "(M4.4): running the position-policy kernel instead. Drop the flag "
                "from params/config to silence this warning."
            )
        inertia_thresh_df = None
        static_inertia_thresh = pd.Series(float(min_weight_change), index=risky_symbols)
        if use_inertia and adaptive_inertia and risky_symbols:
            clip_min = max(0.02, 0.5 * min_weight_change)
            clip_max = max(clip_min, min(0.08, 2.0 * min_weight_change))
            expanding_asset_vol = asset_vol_21d[risky_symbols].expanding(min_periods=1).mean().fillna(target_vol)
            expanding_mkt_vol = expanding_asset_vol.mean(axis=1).clip(lower=0.01)
            inertia_thresh_df = (
                expanding_asset_vol.div(expanding_mkt_vol, axis=0) * min_weight_change
            ).clip(lower=clip_min, upper=clip_max)
        holding_age = {s: 0 for s in risky_symbols}
        last_buy_bar = {s: -999 for s in risky_symbols}

        # Kernel handles (built once when inertia is on, reused every bar; the
        # sequencer itself holds no state between calls -- the tenure clocks above
        # are caller-owned and mutated in place).
        policy_sequencer: Optional[PortfolioSequencer] = None
        policy_cfg: Optional[PositionPolicyConfig] = None
        if use_inertia:
            policy_sequencer = PortfolioSequencer()
            # ONLY the four fields the pre-M4.2 `_step_asset_inertia` step read are
            # set. In particular `asymmetric_sell_ratio` stays at the literal 0.60
            # that step falls back to -- the legacy call site never passed this
            # argument, so exposing it here would be a behaviour change smuggled in
            # under the (now removed) equivalence flag. D1 keeps these four fields
            # byte-for-byte so the committed weights stay identical.
            policy_cfg = PositionPolicyConfig(
                min_holding_bars=min_holding_bars,
                asymmetric_sells=asymmetric_sells,
                asymmetric_sell_ratio=0.60,
                entry_threshold=entry_thresh,
            )

        # (2026-10-22 incident) Per-bar regime state threaded across iterations:
        # `prev_state["thrust_active"]` feeds regime hysteresis (Fix 4) and
        # `prev_bucket_weights` feeds bucket renormalization delta-clamp (Fix 3).
        prev_state: Dict[str, Any] = {"thrust_active": False}
        prev_bucket_weights: Dict[str, float] = {}

        for t in range(len(master_index)):
            date = master_index[t]
            bar_request_meta: Dict[str, Dict[str, Any]] = {}

            def _record_zero_meta(sym: str, semantics: str, pre_w: float, reason: Optional[str] = None) -> None:
                if pre_w <= 0.0 or not np.isfinite(pre_w):
                    return
                # First-write-wins per (date, sym): earlier VETO is never overwritten by later SUB_THRESHOLD
                if sym in bar_request_meta:
                    return
                meta: Dict[str, Any] = {
                    "request_semantics": semantics,
                    "pre_gate_weight": float(pre_w),
                }
                if reason is not None:
                    meta["veto_reason"] = str(reason)
                bar_request_meta[sym] = meta

            # Update NAV based on positions held from previous day
            if t > 0:
                prev_date = master_index[t - 1]
                held_risky = daily_weights.loc[prev_date, risky_symbols]
                port_ret = float((held_risky * asset_returns.loc[date]).sum())
                cum_nav *= (1.0 + port_ret)
                port_ret_history.append(port_ret)
                if cum_nav > peak_nav:
                    peak_nav = cum_nav
            else:
                port_ret_history.append(0.0)
            nav_history.append(cum_nav)

            # Asset-level stop loss and ATR trailing Chandelier stop tracking
            # (2026-12-08, `BASE_VERSION 3.3.0`) `engine_ledger` = the historical
            # backtest path, byte-for-byte unchanged; `caller_book` skips all historical
            # risk-state transitions and seeds the DECISION bar only (block below).
            if stop_mode in ("atr_trailing", "fixed_pct") and risk_book_source == "engine_ledger":
                for s in risky_symbols:
                    prev_w = float(daily_weights.loc[prev_date, s]) if t > 0 else 0.0
                    curr_p = float(universe[s]["Close"].reindex(master_index).ffill().iloc[t]) if s in universe and not universe[s].empty else 0.0
                    if prev_w > 1e-4 and curr_p > 0:
                        if asset_entry_price[s] is None or asset_entry_price[s] <= 0:
                            # (2026-12-08, `BASE_VERSION 3.0.0` owner ruling) The anchor
                            # comes ONLY from the operator/user cost basis passed in via
                            # `params["entry_cost_basis"]`. The old `= curr_p` self-derived
                            # close-price anchor is DELETED, not kept as a fallback: a
                            # risk stop measured off a price the operator never paid is
                            # not the stop the position actually needs. Held with no
                            # usable basis => fail closed. No position (`prev_w <= 1e-4`,
                            # cold start, fresh pool entry, or yesterday's target 0) never
                            # reaches this branch, so it creates no anchor demand.
                            # Cash-proxy legs (`BIL` / `511880` / `GC001`) are outside
                            # `risky_symbols` and never enter this loop.
                            # (2026-12-08, `BASE_VERSION 3.1.0`) The basis may be a
                            # scalar (live: the operator's weighted fill cost) or a
                            # date-indexed Series (backtest: the per-bar execution
                            # price), resolved on THIS anchor bar by
                            # `_lookup_entry_cost_basis`. A Series with no priced bar
                            # at or before it resolves to `None` and fails closed below
                            # exactly like a missing scalar.
                            #
                            # (2026-12-08, `BASE_VERSION 3.2.0`) WHICH symbols owe an
                            # operator cost is the CALLER's declaration (`held_set`), not
                            # this loop's inference from the simulated book:
                            #   * `held_set is None` (backtest, the historical default):
                            #     unchanged -- the simulated book IS the book that must be
                            #     stopped, so every `prev_w > 1e-4` symbol must carry a
                            #     positive basis or the run fails closed below.
                            #   * `held_set` given (live: the real broker holdings): only a
                            #     DECLARED position owes an operator cost (missing /
                            #     non-positive still fails closed with the same error).
                            #     A symbol the SIMULATION held on this historical bar but
                            #     the broker does not is a HISTORICAL SIMULATED POSITION --
                            #     it only feeds signal / cooldown / peak arithmetic so the
                            #     live weights are reproducible, it produces no real order,
                            #     and therefore there IS no operator cost to demand. It
                            #     anchors on this bar's close (`reference` basis), never
                            #     raising. Both branches converge on the same
                            #     `asset_peak_price = max(anchor, curr_p)` /
                            #     `asset_cooldown_until` / regime-weight / sector-throttle /
                            #     vol-targeting bookkeeping below -- only the anchor value
                            #     differs, so a live run whose costs EQUAL the closes
                            #     produces bit-identical weights either way.
                            _declared_position = held_set is None or s in held_set
                            if not _declared_position:
                                asset_entry_price[s] = curr_p
                                asset_peak_price[s] = max(curr_p, curr_p)
                            else:
                                _raw_cost = entry_cost_basis.get(s)
                                _cost_value = _lookup_entry_cost_basis(_raw_cost, date)
                                # (2026-12-08, `BASE_VERSION 3.3.0`) one shared validator;
                                # the message is byte-identical to 3.0.0/3.1.0.
                                _cost = _require_positive_operator_cost(
                                    s, _cost_value, date, curr_p, "params['entry_cost_basis']"
                                )
                                asset_entry_price[s] = _cost
                                # Peak starts AT the cost, never below it: a fill above the
                                # close must not hand the stop a peak it never traded through.
                                asset_peak_price[s] = max(_cost, curr_p)
                        else:
                            # (2026-12-08, `BASE_VERSION 3.3.0`) THE stop decision
                            # lives in exactly one place (`_asset_stop_verdict`); this
                            # call site only feeds it the engine-ledger state and
                            # applies the resulting writes.
                            _cur_atr = float(atr_14_matrix[s].iloc[t]) if s in atr_14_matrix.columns else (curr_p * 0.02)
                            is_stopped, _peak_after = _asset_stop_verdict(
                                symbol=s,
                                date=date,
                                curr_p=curr_p,
                                entry_p=float(asset_entry_price[s]),
                                peak_p=asset_peak_price[s],
                                stop_mode=stop_mode,
                                stop_atr_mult=stop_atr_mult,
                                enable_adaptive_stop_atr=enable_adaptive_stop_atr,
                                enable_structural_chandelier_stop=enable_structural_chandelier_stop,
                                atr_value=_cur_atr,
                                vol_row=asset_vol_21d.iloc[t],
                                target_vol=target_vol,
                                universe=universe,
                            )
                            asset_peak_price[s] = _peak_after

                            if is_stopped:
                                asset_emergency_df.loc[date, s] = True
                                asset_cooldown_until[s] = t + asset_stop_cooldown_bars
                                asset_entry_price[s] = None
                                asset_peak_price[s] = None
                                entry_signal_bars[s] = 0
                                expansion_signal_bars[s] = 0
                    elif prev_w <= 1e-4:
                        if t >= asset_cooldown_until[s]:
                            asset_entry_price[s] = None
                            asset_peak_price[s] = None

            # (2026-12-08, `BASE_VERSION 3.3.0`) `caller_book` DECISION-BAR SEED.
            # Historical bars produced NO risk-state transition above, so the engine's
            # book is empty/inert on the live path. On the LAST bar only, seed the
            # anchors/peaks from the caller's real ledger -- `cost` is the operator
            # weighted fill cost, `peak` is the caller's marked peak -- and run the SAME
            # `_asset_stop_verdict` math once. A breach is published through
            # `asset_emergency_df` (the existing zeroing rule). `asset_cooldown_until`
            # is deliberately NOT written: the real re-entry cooldown is owned by the
            # lifecycle layer (`common/position_lifecycle.py`).
            if (
                stop_mode in ("atr_trailing", "fixed_pct")
                and risk_book_source == "caller_book"
                and t == len(master_index) - 1
            ):
                for _s in list(live_book.keys()):
                    _spec = live_book.get(_s)
                    _curr_p = (
                        float(universe[_s]["Close"].reindex(master_index).ffill().iloc[t])
                        if _s in universe and not universe[_s].empty
                        else 0.0
                    )
                    _spec_cost = _spec.get("cost") if isinstance(_spec, dict) else None
                    _entry_p = _require_positive_operator_cost(
                        _s,
                        _spec_cost,
                        date,
                        _curr_p,
                        f"params['live_book'][{_s!r}]['cost']",
                    )
                    _peak_raw = _spec.get("peak") if isinstance(_spec, dict) else None
                    try:
                        _peak_p = float(_peak_raw) if _peak_raw is not None else 0.0
                    except (TypeError, ValueError):
                        _peak_p = 0.0
                    if not np.isfinite(_peak_p) or _peak_p <= 0:
                        # Broker book has no peak concept: fall back to the worst-case
                        # anchor the engine itself uses on a fresh position.
                        _peak_p = max(_entry_p, _curr_p)
                    if _s not in risky_symbols:
                        # A real holding outside the traded universe cannot be priced or
                        # zeroed here; the cost was still validated above.
                        continue
                    asset_entry_price[_s] = _entry_p
                    asset_peak_price[_s] = _peak_p
                    if _curr_p <= 0:
                        continue
                    _cur_atr = float(atr_14_matrix[_s].iloc[t]) if _s in atr_14_matrix.columns else (_curr_p * 0.02)
                    _is_stopped, _peak_after = _asset_stop_verdict(
                        symbol=_s,
                        date=date,
                        curr_p=_curr_p,
                        entry_p=_entry_p,
                        peak_p=_peak_p,
                        stop_mode=stop_mode,
                        stop_atr_mult=stop_atr_mult,
                        enable_adaptive_stop_atr=enable_adaptive_stop_atr,
                        enable_structural_chandelier_stop=enable_structural_chandelier_stop,
                        atr_value=_cur_atr,
                        vol_row=asset_vol_21d.iloc[t],
                        target_vol=target_vol,
                        universe=universe,
                    )
                    asset_peak_price[_s] = _peak_after
                    if _is_stopped:
                        asset_emergency_df.loc[date, _s] = True
                        # Same-bar clear: the engine's own route is the cooldown write,
                        # which the live path must NOT perform. The shared enforcement
                        # loop below turns this marker into the identical `raw_w = 0`.
                        caller_book_stop_zero.add(_s)

            # Fast-recovery override detection
            lookback_idx = max(0, len(nav_history) - 1 - 10)
            r_10d = (cum_nav / nav_history[lookback_idx] - 1.0) if len(nav_history) > 10 else 0.0
            thrust = float(daily_thrust.iloc[t])
            breadth_val = float(daily_breadth.iloc[t])

            # (2026-10-22 incident, Fix 4) Regime hysteresis on the Zweig thrust
            # gate: a single bar flipping 0.60 -> 0.50 used to slam the regime
            # state machine from the momentum budget into the defensive budget.
            # With hysteresis the thrust flag only ENTERS when thrust rises to
            # `thrust_enter_thresh` (0.62) and only EXITS when it falls below
            # `thrust_exit_thresh` (0.58), so noise around 0.60 no longer flips
            # the portfolio. Disabled by default (legacy single-threshold path).
            if enable_regime_hysteresis:
                prev_thrust_active = bool(prev_state.get("thrust_active", False))
                if prev_thrust_active:
                    thrust_active = thrust >= thrust_exit_thresh
                else:
                    thrust_active = thrust >= thrust_enter_thresh
            else:
                thrust_active = thrust >= thrust_thresh

            fast_recovery = thrust_active or (r_10d > 0.0) or (breadth_val >= 0.60)

            current_dd = (cum_nav - peak_nav) / peak_nav if peak_nav > 0 else 0.0
            dd_mag = abs(current_dd)

            # Elastic flash reset of drawdown brake on confirmed market thrust / breadth surge
            if elastic_dd_reset and fast_recovery and (dd_mag >= dd_reduce_thresh):
                peak_nav = cum_nav
                tier1_counter = 0
                stop_counter = 0
                dd_mag = 0.0

            # Auto-healing cooldown
            if dd_mag >= dd_stop_thresh:
                stop_counter += 1
                tier1_counter = 0
                if stop_counter >= stop_cooldown_bars:
                    peak_nav = cum_nav
                    stop_counter = 0
                    dd_mag = 0.0
            elif dd_mag >= dd_reduce_thresh:
                tier1_counter += 1
                stop_counter = 0
                if tier1_counter >= tier1_cooldown_bars:
                    peak_nav = cum_nav
                    tier1_counter = 0
                    dd_mag = 0.0
            else:
                stop_counter = 0
                tier1_counter = 0

            # Compute raw sub-strategy blended weights based on weighting_mode
            if weighting_mode == "static":
                cur_weights = self.compute_regime_weights(base_weights, breadth_val, thrust, date, p)
            else:
                sub_ret_slice = sub_returns_history.iloc[max(0, t - adaptive_lookback_days) : t] if t >= 10 else pd.DataFrame()
                bucket_weights_out: Dict[str, float] = {}
                cur_weights = self._compute_adaptive_weights(
                    sub_strats=sub_strats,
                    base_weights=base_weights,
                    sub_returns_slice=sub_ret_slice,
                    weighting_mode=weighting_mode,
                    breadth_val=breadth_val,
                    thrust=thrust,
                    vol_z=float(vol_zscore_series.iloc[t]),
                    persistence=float(persistence_series.iloc[t]),
                    adaptive_min_tstat=adaptive_min_tstat,
                    adaptive_shrinkage=adaptive_shrinkage,
                    date=date,
                    params=p,
                    median_d=(float(fractal_d_series.iloc[t]) if (fractal_d_series is not None and pd.notna(fractal_d_series.iloc[t])) else None),
                    # (2026-10-22 incident) Hysteresis flag threaded only when
                    # enabled (None preserves the legacy internal comparison),
                    # plus bucket delta-clamp state for Fix 3.
                    thrust_active=(thrust_active if enable_regime_hysteresis else None),
                    prev_bucket_weights=(prev_bucket_weights or None),
                    bucket_renorm_max_delta=bucket_renorm_max_delta,
                    bucket_weights_out=bucket_weights_out,
                )
                if bucket_weights_out:
                    prev_bucket_weights = dict(bucket_weights_out)

            # Optional Löwdin symmetric orthogonalization
            if enable_orthogonalization and len(sub_strats) > 1:
                mat = pd.DataFrame(
                    {sname: sub_daily[sname].loc[date, risky_symbols] for sname in sub_strats if sname in sub_daily},
                    index=risky_symbols,
                )
                mat_ortho = self._apply_lowdin_orthogonalization(mat)
                raw_blend = pd.Series(0.0, index=symbols)
                for sname, sw in cur_weights.items():
                    if sname in mat_ortho.columns:
                        raw_blend[risky_symbols] += sw * mat_ortho[sname]
                        if cash_proxy in symbols and cash_proxy in sub_daily[sname].columns:
                            raw_blend[cash_proxy] += sw * float(sub_daily[sname].loc[date, cash_proxy])
            else:
                raw_blend = pd.Series(0.0, index=symbols)
                for sname, sw in cur_weights.items():
                    if sname in sub_daily:
                        raw_blend += sw * sub_daily[sname].loc[date]

            # Circuit breaker logic
            deleverage_scale = 1.0
            if dd_mag >= dd_stop_thresh:
                if fast_recovery and defensive_key is not None:
                    raw_w = sub_daily[defensive_key].loc[date].copy()
                    is_emergency = not thrust_active
                    deleverage_scale = 1.0
                else:
                    for _s in risky_symbols:
                        _pw = float(raw_blend[_s]) if _s in raw_blend.index else 0.0
                        if _pw > 0.0:
                            _record_zero_meta(_s, "LIQUIDATION", _pw, reason="circuit_breaker")
                    raw_w = pd.Series(0.0, index=symbols)
                    if cash_proxy in symbols:
                        raw_w[cash_proxy] = 1.0
                    is_emergency = True
                    deleverage_scale = 0.0
            elif dd_mag >= dd_reduce_thresh:
                if fast_recovery:
                    raw_w = raw_blend.copy()
                    is_emergency = False
                    deleverage_scale = 1.0
                elif smooth_drawdown:
                    scale_dd = max(0.0, 1.0 - (dd_mag - dd_reduce_thresh) / max(0.01, dd_stop_thresh - dd_reduce_thresh))
                    raw_w = raw_blend.copy()
                    deleverage_scale = scale_dd
                    is_emergency = (scale_dd < 0.30)
                elif dd_mag >= dd_defensive_thresh and defensive_key is not None:
                    raw_w = sub_daily[defensive_key].loc[date].copy()
                    is_emergency = True
                    deleverage_scale = 1.0
                else:
                    raw_w = raw_blend.copy()
                    deleverage_scale = 0.50
                    is_emergency = True
            else:
                raw_w = raw_blend.copy()
                is_emergency = False
                deleverage_scale = 1.0

            emergency_flags.append(is_emergency)
            if is_emergency:
                asset_emergency_df.loc[date, :] = True

            # Quality & Relative Strength Gate
            if t > 0:
                prev_date = master_index[t - 1]
                # (2026-11-20, `BASE_VERSION 2.2.0`) Incumbent re-qualification
                # (site 1 of 4): a BLEND-ONLY incumbent that has spent
                # `incumbent_exit_bars` consecutive bars below `incumbent_min_roc`
                # must re-earn its slot instead of holding one indefinitely.
                # 审计背景（2026-11-20）：blend 独有的存量标的长期不重新资格化 ⇒
                # 600362 在 ROC10 连续为负、且已被 stage-2 −8% 止损的情况下仍占住
                # `unallocated/5` 槽位。N 根计数器由价格帧推导（`consec_below`），
                # **不依赖跨调用持久状态**；退出写显式 `0.0`（Rule 3：绝不是 NaN），
                # 并置 `asset_emergency_df` 以便惯性核强制放行（同 −8% 止损路径）。
                if enable_incumbent_requalification:
                    for _s in risky_symbols:
                        _held = (
                            float(desired_weights.loc[prev_date, _s]) > 1e-4
                            if _s in desired_weights.columns else False
                        )
                        if not _held:
                            continue
                        # Only a name NO sub-strategy holds is re-qualified: a
                        # sub-strategy's own exit logic stays authoritative.
                        _blend_only = True
                        for _k, _sd in sub_daily.items():
                            if _s in _sd.columns:
                                _v = _sd.loc[date, _s] if date in _sd.index else 0.0
                                if float(_v) > 1e-4:
                                    _blend_only = False
                                    break
                        if not _blend_only:
                            continue
                        if float(consec_below.iloc[t][_s]) >= incumbent_exit_bars:
                            _record_zero_meta(_s, "VETO", float(raw_w[_s]), reason="incumbent")
                            raw_w[_s] = 0.0
                            asset_emergency_df.loc[date, _s] = True
                            # Forced-exit channel (Rule 3 still holds: `raw_w[_s]`
                            # above is the explicit 0.0 the sparse row carries).
                            incumbent_forced_exit_df.loc[date, _s] = True
                            entry_signal_bars[_s] = 0
                            expansion_signal_bars[_s] = 0
                if require_asset_trend:
                    row_roc60 = roc_60_matrix.iloc[t]
                    roc60_median = float(row_roc60.median()) if not row_roc60.empty else 0.0
                    row_slope = ma20_slope_matrix.iloc[t]
                    row_trend50 = trend_50_matrix.iloc[t]
                    for s in risky_symbols:
                        prev_w_s = float(desired_weights.loc[prev_date, s])
                        if prev_w_s <= 1e-4 and float(raw_w[s]) > 0.01:
                            if float(row_trend50[s]) < 0.5 and float(row_slope[s]) < 0.5 and float(row_roc60[s]) < roc60_median:
                                _record_zero_meta(s, "VETO", float(raw_w[s]), reason="require_asset_trend")
                                raw_w[s] = 0.0

                # Track C Anchor 2: CYQ Quality Gate & Consolidation Density Gate
                if enable_cyq_quality_gate:
                    for s in risky_symbols:
                        prev_w_s = float(desired_weights.loc[prev_date, s])
                        if prev_w_s <= 1e-4 and float(raw_w[s]) > 0.01 and s in universe and not universe[s].empty:
                            df_u = universe[s]
                            cols = df_u.columns
                            if date in df_u.index:
                                if "cyq_winner_ratio" in cols:
                                    c_wr = df_u.loc[date, "cyq_winner_ratio"]
                                    if pd.notna(c_wr) and float(c_wr) < min_cyq_winner_ratio:
                                        # Wyckoff spring exemption: if spring >= 1.25 and curvature >= 1.5, allow pass
                                        # PROTECTIVE NOTE (Task C5.1): the 1.5 curvature leg is
                                        # DELIBERATELY left at 1.5 even though it is structurally
                                        # unreachable -- z-scored window=5 fits obey
                                        # |kappa| <= 2*sqrt(5/14) ~= 1.1952 (see
                                        # common.structural_factors.CURVATURE_KAPPA_BOUND_WINDOW5).
                                        # This is a fail-CLOSED union exemption: keeping it
                                        # unreachable preserves current behaviour. Lowering it to
                                        # 0.8 would ADD a brand-new exemption pass path with zero
                                        # walkforward evidence -- do NOT "fix" it without that
                                        # evidence.
                                        is_exempt = False
                                        if "wyckoff_spring" in cols and "extremum_curvature" in cols:
                                            w_sp = df_u.loc[date, "wyckoff_spring"]
                                            e_curv = df_u.loc[date, "extremum_curvature"]
                                            if pd.notna(w_sp) and pd.notna(e_curv) and float(w_sp) >= 1.25 and float(e_curv) >= 1.5:
                                                is_exempt = True
                                        if not is_exempt:
                                            _record_zero_meta(s, "VETO", float(raw_w[s]), reason="cyq")
                                            raw_w[s] = 0.0

                                if float(raw_w[s]) > 0.01 and "consolidation_density" in cols:
                                    c_dens = df_u.loc[date, "consolidation_density"]
                                    # Task C6.1: threshold comes from
                                    # `chan_vp_min_consolidation_density` (default 0.45),
                                    # never a float literal. A bare `0.40` here made the
                                    # configured value inert on this, the only blend-side
                                    # veto consumer, and silently disagreed with the
                                    # declared 0.45.
                                    # Task CQ2 (naming + NaN semantics): this leg is
                                    # Volume-Profile value-area overlap
                                    # (`common.structural_factors.consolidation_density`,
                                    # fed `zd`/`zg` = VAL/VAH on the blend path, see
                                    # structural_factors.py's enrichment block) — it is
                                    # NOT the CYQ chip-distribution quantity. The gate's
                                    # "cyq quality" name covers only the
                                    # `cyq_winner_ratio` leg above; `cyq_cost_concentration`
                                    # is not consulted here. `consolidation_density` now
                                    # emits NaN while the value area is unavailable
                                    # (warm-up), so `pd.notna` means "insufficient
                                    # history -> do not veto". A genuine 0.0 still vetoes.
                                    if pd.notna(c_dens) and float(c_dens) < min_consolidation_density:
                                        _record_zero_meta(s, "VETO", float(raw_w[s]), reason="consolidation")
                                        raw_w[s] = 0.0

            # Dynamic cash deployment & pre-emptive thrust cash deployment
            effective_cap = max_single_pos
            if not is_emergency and dynamic_cash:
                bull_active = (breadth_val >= breadth_bull_thresh) or thrust_active
                if bull_active:
                    breadth_factor = 1.0 if thrust_active else np.clip((breadth_val - breadth_bull_thresh) / max(0.01, 0.75 - breadth_bull_thresh), 0.0, 1.0)
                    target_exp = min(target_bull_exposure, 0.60 + breadth_factor * (target_bull_exposure - 0.60))
                    effective_cap = min(bull_max_pos, max_single_pos * (1.0 + 0.50 * breadth_factor)) if bull_max_pos > max_single_pos else max_single_pos

                    active_risky = [s for s in risky_symbols if raw_w[s] > 1e-6]
                    if active_risky:
                        tot_active = float(raw_w[active_risky].sum())
                        if tot_active > 0 and target_exp > tot_active:
                            scale = target_exp / tot_active
                            for s in active_risky:
                                raw_w[s] = min(effective_cap, raw_w[s] * scale)

                    # Pre-Emptive Breadth Thrust Deployment
                    if thrust_active and preemptive_thrust:
                        tot_active = float(raw_w[risky_symbols].sum())
                        if tot_active < target_exp:
                            unallocated = target_exp - tot_active
                            row_roc = roc_matrix.iloc[t]
                            row_roc60 = roc_60_matrix.iloc[t]
                            roc60_median = float(row_roc60.median()) if not row_roc60.empty else 0.0
                            row_trend50 = trend_50_matrix.iloc[t]
                            row_slope = ma20_slope_matrix.iloc[t]

                            cand_scores = {}
                            cand_vols = {}
                            confluence_mults = {}

                            for s in risky_symbols:
                                if t < asset_cooldown_until[s]:
                                    continue
                                r_val = float(row_roc[s]) if pd.notna(row_roc[s]) else 0.0
                                if r_val >= thrust_min_roc:
                                    if require_asset_trend and (float(row_trend50[s]) < 0.5 or float(row_slope[s]) < 0.5):
                                        continue
                                    if require_rs_rank and float(row_roc60[s]) < roc60_median:
                                        continue

                                    c_mult = 1.0
                                    # Task C6.2: this is the LEGACY `c_mult` confluence/
                                    # resonance sizing gate (`confluence_sizing`, i.e. the
                                    # `cdhb_confluence_sizing` key). It is NOT Track C
                                    # Anchor 3 -- see `confluence_sizing_gates()`.
                                    if legacy_confluence_sizing:
                                        conf_count = 1
                                        for sname, s_df in sub_daily.items():
                                            if s in s_df.columns and float(s_df.loc[date, s]) > 0.01:
                                                conf_count += 1
                                        if float(vol_surge_matrix.iloc[t][s]) > 0.5:
                                            conf_count += 1
                                        damping_5m = 1.0
                                        # (2026-11-17 owner ruling) The 5m SmartMoney/UpVol
                                        # adjustment that used to recompute `damping_5m`
                                        # here is DELETED; the local stays 1.0 so the
                                        # `c_mult *= damping_5m * damping_vp` line below is
                                        # bit-identical to the flag-off path.

                                        # Track C Anchor 3: VP Confluence & Wyckoff Effort-Result Sizing
                                        #
                                        # ATTRIBUTION (Task C6.2): Anchor 3's own switch is
                                        # `enable_vp_confluence_sizing` (blend key
                                        # `blend_enable_vp_confluence_sizing`, default False,
                                        # absent from every blend block in
                                        # strategies_config.json => OFF in all 6 blends).
                                        # The two keys above are NOT synonyms and neither
                                        # implies the other.
                                        #
                                        # STRUCTURAL PRECONDITION (documented, not a bug):
                                        # Anchor 3 only *modifies* the legacy `c_mult` score
                                        # computed in the enclosing `if
                                        # legacy_confluence_sizing:` block (it bumps
                                        # `conf_count` / applies `damping_vp`), so its code is
                                        # nested inside that block by construction. Turning on
                                        # `enable_vp_confluence_sizing` alone therefore has NO
                                        # effect -- the legacy block must also be on. Do not
                                        # infer Anchor 3 activation from the string
                                        # "confluence" anywhere; use
                                        # `confluence_sizing_gates()`.
                                        damping_vp = 1.0
                                        if enable_vp_confluence_sizing and s in universe and not universe[s].empty:
                                            df_u = universe[s]
                                            if date in df_u.index:
                                                cols_u = df_u.columns
                                                curr_close_s = float(df_u.loc[date, "Close"]) if "Close" in cols_u else 0.0
                                                if "VAH" in cols_u and "cyq_cost_concentration" in cols_u:
                                                    vah_val = df_u.loc[date, "VAH"]
                                                    conc_val = df_u.loc[date, "cyq_cost_concentration"]
                                                    if pd.notna(vah_val) and pd.notna(conc_val) and curr_close_s >= float(vah_val) and float(conc_val) >= 0.85:
                                                        conf_count += 1
                                                if "wyckoff_effort_result" in cols_u and "High" in cols_u and "Low" in cols_u:
                                                    er_val = df_u.loc[date, "wyckoff_effort_result"]
                                                    h_val = df_u.loc[date, "High"]
                                                    l_val = df_u.loc[date, "Low"]
                                                    if pd.notna(er_val) and pd.notna(h_val) and pd.notna(l_val):
                                                        mid_bar = (float(h_val) + float(l_val)) / 2.0
                                                        if float(er_val) < 0.35 and curr_close_s < mid_bar:
                                                            damping_vp = 0.6

                                        if conf_count >= 3:
                                            c_mult = 1.6
                                        elif conf_count >= 2:
                                            c_mult = 1.1
                                        else:
                                            c_mult = 0.6
                                        c_mult *= damping_5m * damping_vp
                                    confluence_mults[s] = c_mult

                                    # Alpha#3 / sub-strategy boost if available
                                    a2_bonus = 0.0
                                    if "wq_alpha2" in sub_daily and s in sub_daily["wq_alpha2"].columns:
                                        a2_bonus = max(0.0, float(sub_daily["wq_alpha2"].loc[date, s]))

                                    base_score = r_val * (1.0 + 5.0 * a2_bonus) * c_mult
                                    # (2026-11-17 owner ruling) The 5m SmartMoney_Q
                                    # risk-off multiplier that used to apply to `base_score`
                                    # here is DELETED with `enable_intraday_5m`.
                                    if t > 0:
                                        prev_date = master_index[t - 1]
                                        if float(desired_weights.loc[prev_date, s]) > 1e-4:
                                            base_score *= thrust_incumbent_bonus
                                    cand_scores[s] = base_score
                                    v = float(asset_vol_21d.iloc[t][s]) if pd.notna(asset_vol_21d.iloc[t][s]) else target_vol
                                    cand_vols[s] = max(0.10, v)

                            # Sector concentration throttle
                            sec_rocs = defaultdict(list)
                            for s in risky_symbols:
                                r_val = float(row_roc[s]) if pd.notna(row_roc[s]) else 0.0
                                sec = _get_symbol_sector(s)
                                sec_rocs[sec].append(r_val)
                            sec_mean_roc = {sec: float(np.mean(vals)) for sec, vals in sec_rocs.items() if vals}
                            top_sec_thresh = float(pd.Series(sec_mean_roc).quantile(0.80)) if sec_mean_roc else 0.03

                            # Track held and locked incumbents from the prior day
                            held_incumbents = set()
                            locked_incumbents = set()
                            if t > 0:
                                prev_date = master_index[t - 1]
                                for s in risky_symbols:
                                    if float(desired_weights.loc[prev_date, s]) > 1e-4:
                                        has_stopped = bool(asset_emergency_df.loc[date, s]) or (t < asset_cooldown_until[s])
                                        if not has_stopped and not is_emergency:
                                            held_incumbents.add(s)
                                        if min_holding_bars > 0:
                                            k = t - 1
                                            age = 0
                                            while k >= 0 and float(desired_weights.iloc[k][s]) > 1e-4:
                                                age += 1
                                                k -= 1
                                            eff_min_holding = min_holding_bars
                                            if enable_low_beta_inertia:
                                                s_vol = float(asset_vol_21d.iloc[t][s]) if (s in asset_vol_21d.columns and pd.notna(asset_vol_21d.iloc[t][s])) else target_vol
                                                if s_vol < 0.22:
                                                    eff_min_holding = max(eff_min_holding, 10)
                                            if age < eff_min_holding and not has_stopped and not is_emergency:
                                                locked_incumbents.add(s)

                            all_sorted = sorted(cand_scores.keys(), key=lambda s: (-cand_scores[s], s))
                            sorted_cands = []
                            sector_counts = defaultdict(int)
                            for s in risky_symbols:
                                if float(raw_w[s]) > 0.01:
                                    sec = _get_symbol_sector(s)
                                    sector_counts[sec] += 1

                            for cand in all_sorted:
                                if cand in sorted_cands:
                                    continue
                                sec = _get_symbol_sector(cand)
                                allowed_sec_cap = max_assets_per_sector
                                if adaptive_sector_throttle and sec_mean_roc.get(sec, 0.0) >= max(0.02, top_sec_thresh):
                                    allowed_sec_cap = max(allowed_sec_cap, 2)

                                # Sector incumbent protection: outside challenger must beat held incumbent's ROC by at least sector_incumbent_hurdle
                                # (2026-11-20, `BASE_VERSION 2.3.0`) 2026-11-20 定位结论：`600362`
                                # 三天 ROC10 全为负（-11.99% / -10.42% / -13.02%，rank 18–19 / 20），
                                # 却因 `max(0.001, inc_roc)` 把负动量洗成正分而持续占住推力槽位。
                                # 在位保护的本意是抑制换手（别让微弱的挑战者挤掉合格的在位者），
                                # 不是让负动量标的无限续命。`max(..., 0.0)` 让「负动量存量不得占槽」
                                # 成为不变量：不合格者直接从集合里剔除，集合空了整个保留分支就不执行，
                                # 挑战者按正常路径被评估（绝不能用 `continue` —— 那会连挑战者一起跳过）。
                                # NaN ROC 一律视为「不合格」，不让比较语义把 NaN 悄悄放行。
                                sec_incumbents = [
                                    s for s in held_incumbents
                                    if _get_symbol_sector(s) == sec
                                    and s not in sorted_cands
                                    and float(raw_w[s]) <= 0.01
                                    and pd.notna(row_roc[s])
                                    and float(row_roc[s]) >= incumbent_qualify_roc
                                ]
                                if cand not in held_incumbents and sec_incumbents:
                                    best_inc = max(sec_incumbents, key=lambda s: float(row_roc[s]) if pd.notna(row_roc[s]) else 0.0)
                                    # (2026-11-20, `BASE_VERSION 2.2.0`) A vetoed
                                    # incumbent must not serve as its sector's
                                    # retention benchmark. `held_incumbents` is built
                                    # AFTER the site-1 sweep, so this is defensive:
                                    # it only matters if a future reorder lets an
                                    # emergency-flagged name into that set.
                                    if bool(asset_emergency_df.loc[date, best_inc]):
                                        continue
                                    inc_roc = float(row_roc[best_inc]) if pd.notna(row_roc[best_inc]) else 0.0
                                    cand_roc = float(row_roc[cand]) if pd.notna(row_roc[cand]) else 0.0
                                    if cand_roc < inc_roc + sector_incumbent_hurdle:
                                        # Challenger fails hurdle; retain existing incumbent to fill sector quota
                                        effective_occ = sector_counts[sec] + sum(
                                            1 for s in locked_incumbents if s != best_inc and _get_symbol_sector(s) == sec
                                        )
                                        if effective_occ < allowed_sec_cap:
                                            if best_inc not in cand_scores:
                                                cand_scores[best_inc] = max(0.001, inc_roc) * thrust_incumbent_bonus
                                            if best_inc not in cand_vols:
                                                v = float(asset_vol_21d.iloc[t][best_inc]) if pd.notna(asset_vol_21d.iloc[t][best_inc]) else target_vol
                                                cand_vols[best_inc] = max(0.10, v)
                                            sorted_cands.append(best_inc)
                                            sector_counts[sec] += 1
                                        if len(sorted_cands) >= min_thrust_assets:
                                            break
                                        continue

                                # An outside challenger cannot displace a locked incumbent in the same sector
                                effective_occ = sector_counts[sec] + sum(1 for s in locked_incumbents if s != cand and _get_symbol_sector(s) == sec)
                                if effective_occ < allowed_sec_cap:
                                    sorted_cands.append(cand)
                                    sector_counts[sec] += 1
                                if len(sorted_cands) >= min_thrust_assets:
                                    break

                            n_cands = len(sorted_cands)
                            if n_cands > 0:
                                if thrust_sizing_mode == "vol_adjusted":
                                    inv_vols = {c: (cand_scores[c] / cand_vols[c]) for c in sorted_cands}
                                    tot_inv = sum(inv_vols.values()) or 1.0
                                    target_shares = {c: inv_vols[c] / tot_inv for c in sorted_cands}
                                else:
                                    target_shares = {c: 1.0 / n_cands for c in sorted_cands}

                                thrust_slot_cap = min(effective_cap, max(0.04, unallocated / n_cands))

                                # Pass 1: Proportional risk-balanced allocation
                                for cand in sorted_cands:
                                    if unallocated <= 1e-6:
                                        break
                                    current_w = float(raw_w[cand])
                                    space = max(0.0, effective_cap - current_w)
                                    if space > 0.01:
                                        alloc_desired = unallocated * target_shares[cand]
                                        cand_cap = min(effective_cap, thrust_slot_cap * confluence_mults.get(cand, 1.0))
                                        alloc = min(space, min(cand_cap, alloc_desired))
                                        raw_w[cand] = current_w + alloc
                                        unallocated -= alloc

                                # Pass 2: Fill remaining space
                                if unallocated > 1e-6:
                                    for cand in sorted_cands:
                                        if unallocated <= 1e-6:
                                            break
                                        current_w = float(raw_w[cand])
                                        space = max(0.0, effective_cap - current_w)
                                        if space > 0.01:
                                            alloc = min(space, unallocated)
                                            raw_w[cand] = current_w + alloc
                                            unallocated -= alloc

                    if cash_proxy in symbols:
                        raw_w[cash_proxy] = max(0.0, 1.0 - float(raw_w[risky_symbols].sum()))

            # Volatility targeting overlay
            if enable_vol_targeting and not is_emergency:
                if breadth_val >= 0.60 or thrust_active:
                    curr_target_vol = max(target_vol, target_bull_vol)
                elif breadth_val < 0.30 and thrust < 0.40:
                    curr_target_vol = min(target_vol, target_bear_vol)
                else:
                    curr_target_vol = target_vol

                if len(port_ret_history) >= 21:
                    port_realized_vol = float(np.std(port_ret_history[-21:], ddof=1) * np.sqrt(252))
                    cur_meas_vol = max(0.05, port_realized_vol)
                else:
                    cur_meas_vol = float(basket_vol_21d.iloc[t])

                if cur_meas_vol > curr_target_vol:
                    vol_scalar = curr_target_vol / cur_meas_vol
                    raw_w[risky_symbols] *= vol_scalar
                    if cash_proxy in symbols:
                        raw_w[cash_proxy] = max(0.0, 1.0 - float(raw_w[risky_symbols].sum()))

            # Enforce cooldown and single-position caps
            for s in risky_symbols:
                if t < asset_cooldown_until[s]:
                    if float(raw_w[s]) > 0.0:
                        _record_zero_meta(s, "VETO", float(raw_w[s]), reason="cooldown")
                    raw_w[s] = 0.0
                elif s in caller_book_stop_zero:
                    # (2026-12-08, `BASE_VERSION 3.3.0`) caller_book decision-bar stop:
                    # the verdict was made once in `_asset_stop_verdict`; this is only
                    # its same-bar application (the engine-ledger route applies it via
                    # `asset_cooldown_until`, which the live path does not write).
                    if float(raw_w[s]) > 0.0:
                        _record_zero_meta(s, "VETO", float(raw_w[s]), reason="caller_book_stop")
                    raw_w[s] = 0.0
                elif raw_w[s] > effective_cap:
                    raw_w[s] = effective_cap

            # AB4: Opt-in post-vol bounded pure-formula alpha tilt (default OFF)
            if post_vol_tilt_panel is not None and not is_emergency:
                _tilt_dt = master_index[t]
                _active_risky = [s for s in risky_symbols if float(raw_w[s]) > 1e-12]
                if _active_risky and _tilt_dt in post_vol_tilt_panel.index:
                    _pre_sum = float(sum(float(raw_w[s]) for s in _active_risky))
                    _z_row = post_vol_tilt_panel.loc[_tilt_dt]
                    _tilted = {}
                    for s in _active_risky:
                        _zv = float(_z_row[s]) if s in _z_row.index and np.isfinite(_z_row[s]) else 0.0
                        _mult = 1.0 + post_vol_alpha_tilt_gamma * float(np.clip(_zv, -2.0, 2.0))
                        _tilted[s] = max(0.0, float(raw_w[s]) * _mult)
                    _t_sum = float(sum(_tilted.values()))
                    if _t_sum > 1e-12:
                        _scale = _pre_sum / _t_sum
                        for s in _active_risky:
                            raw_w[s] = min(effective_cap, _tilted[s] * _scale)
                        if cash_proxy in symbols:
                            raw_w[cash_proxy] = max(0.0, 1.0 - float(raw_w[risky_symbols].sum()))

            # (2026-12-08, `BASE_VERSION 3.4.0`) `caller_book` CONFIRMATION WINDOW REPLAY.
            # The live path owns no confirmation state (it is not part of the injected
            # `live_book`), so on the DECISION BAR the engine re-derives it from the last
            # `W = max(min_entry_bars, guard_latency_bars)` bars of ITS OWN raw targets:
            #
            #   * entry: a candidate must satisfy `raw target >= entry_thresh` on the
            #     last `min_entry_bars` bars consecutively, else its decision-bar target
            #     is 0 (ENTRY_PENDING -- "待确认", not an error);
            #   * expansion: a held name asking for `>= min_weight_change` more must show
            #     the same consecutive persistence, else the request is suppressed back to
            #     the current weight;
            #   * exit: a `live_book` holding needs `guard_latency_bars` consecutive
            #     trailing zero-signal bars to be cleared; below that the CURRENT weight is
            #     frozen (the same freeze semantics the inertia kernel uses).
            #
            # An already-held name is entry-CONFIRMED by construction (requirement: do not
            # mark a real position "pending"), and its exit streak starts from the trailing
            # zeros of the window. A decision-bar stop verdict (`caller_book_stop_zero`)
            # always wins and is never frozen back.
            #
            # Risk STATE is still not replayed: no anchor, no stop, no cooldown write on
            # any window bar -- only these weight counters.
            if risk_book_source == "caller_book":
                caller_window_targets[t] = {s: float(raw_w[s]) for s in risky_symbols}
                for _old_t in [k for k in caller_window_targets if k < t - confirm_window_bars + 1]:
                    del caller_window_targets[_old_t]
                if t == len(master_index) - 1:
                    _prev_date_w = master_index[t - 1] if t > 0 else None
                    _win_bar_idx = list(range(t - confirm_window_bars + 1, t + 1))
                    # FAIL-SAFE: fewer than `W` bars of history => no entry may be opened.
                    # The window is incomplete, so no streak can be asserted; existing
                    # holdings keep their current weight (exit unconfirmed) and only the
                    # decision-bar stop above can clear them.
                    _history_ok = t + 1 >= confirm_window_bars and all(i in caller_window_targets for i in _win_bar_idx)
                    for _s in risky_symbols:
                        _prev_w = (
                            float(desired_weights.loc[_prev_date_w, _s])
                            if _prev_date_w is not None and _s in desired_weights.columns
                            else 0.0
                        )
                        _target_w = float(raw_w[_s])
                        if _s in caller_book_stop_zero:
                            # Decision-bar stop already decided this name; nothing here
                            # may resurrect it.
                            entry_signal_bars[_s] = 0
                            expansion_signal_bars[_s] = 0
                            continue
                        if _s in caller_book_held:
                            # 4. an existing position is entry-confirmed
                            entry_signal_bars[_s] = min_entry_bars
                            if not _history_ok:
                                # no evidence either way => freeze, never liquidate blind
                                expansion_signal_bars[_s] = 0
                                if _prev_w > 1e-4:
                                    raw_w[_s] = _prev_w
                                continue
                            _zero_flags = [
                                float(caller_window_targets[i][_s]) <= 1e-4 for i in _win_bar_idx
                            ]
                            _exit_streak = _trailing_true_streak(_zero_flags)
                            if int(guard_latency_bars) > 0 and _exit_streak >= int(guard_latency_bars):
                                # 3. exit confirmed -> clear on the decision bar
                                raw_w[_s] = 0.0
                                entry_signal_bars[_s] = 0
                                expansion_signal_bars[_s] = 0
                                continue
                            if _target_w <= 1e-4:
                                # 3. exit NOT yet confirmed -> freeze the current weight
                                raw_w[_s] = _prev_w if _prev_w > 1e-4 else 0.0
                                expansion_signal_bars[_s] = 0
                                continue
                            # 2./expansion: a real weight increase must persist too. Only
                            # meaningful when the engine's own book was holding on the prior
                            # bar; a `live_book` name the simulation never held has no
                            # engine `prev_w` to measure an increase against and must not be
                            # frozen to 0.0 (that would liquidate a real position).
                            if (
                                min_entry_bars > 1
                                and _prev_w > 1e-4
                                and (_target_w - _prev_w) >= min_weight_change
                            ):
                                _exp_flags = []
                                for i in _win_bar_idx:
                                    _bar_w = float(caller_window_targets[i][_s])
                                    _bar_prev = (
                                        float(desired_weights.loc[master_index[i - 1], _s])
                                        if i > 0
                                        else 0.0
                                    )
                                    _exp_flags.append((_bar_w - _bar_prev) >= min_weight_change)
                                _exp_streak = _trailing_true_streak(_exp_flags)
                                expansion_signal_bars[_s] = _exp_streak
                                if _exp_streak < min_entry_bars:
                                    raw_w[_s] = _prev_w
                            else:
                                expansion_signal_bars[_s] = 0
                            continue
                        # 2. entry confirmation for a candidate
                        if min_entry_bars <= 1:
                            # No entry confirmation was requested on this run => keep the
                            # 3.3.0 live behaviour exactly (the block that used to be
                            # skipped also skipped its `entry_threshold` zeroing; the
                            # inertia kernel's `entry_threshold` buy band is what blocks a
                            # sub-threshold fresh entry there). Only the counter is written.
                            entry_signal_bars[_s] = min_entry_bars if _target_w >= entry_thresh else 0
                            continue
                        if _target_w >= entry_thresh:
                            if not _history_ok:
                                # FAIL-SAFE: a configured confirmation window cannot be
                                # asserted on a short history => do not open. No
                                # ENTRY_PENDING claim is published (there is no signal to
                                # confirm, and a fake pending would be a lie to the ticket).
                                entry_signal_bars[_s] = 0
                                raw_w[_s] = 0.0
                                continue
                            _entry_flags = [
                                float(caller_window_targets[i][_s]) >= entry_thresh
                                for i in _win_bar_idx
                            ]
                            _entry_streak = _trailing_true_streak(_entry_flags)
                            entry_signal_bars[_s] = _entry_streak
                            if _entry_streak < min_entry_bars:
                                _record_zero_meta(_s, "ENTRY_PENDING", _target_w, reason=None)
                                raw_w[_s] = 0.0
                        else:
                            entry_signal_bars[_s] = 0
                            if _target_w > 0.0:
                                _record_zero_meta(_s, "SUB_THRESHOLD", _target_w, reason=None)
                            raw_w[_s] = 0.0

            # Pre-emptive Entry Confirmation Filter ("avoid 1-day trading by not entering")
            # (2026-12-08, `BASE_VERSION 3.4.0`) `caller_book` no longer skips entry /
            # expansion confirmation: the block ABOVE re-derives both from the W-bar
            # window of the engine's own raw targets, because the live caller cannot
            # supply streak counters. This block stays the `engine_ledger` per-bar
            # transition, byte-for-byte -- its in-loop fast paths (volume/breadth
            # confluence, Wyckoff spring) are deliberately NOT replayed on the live path,
            # so a live entry is never FASTER than its already-confirmed backtest sibling.
            if min_entry_bars > 1 and risk_book_source == "engine_ledger":
                prev_date_w = master_index[t - 1] if t > 0 else None
                for s in risky_symbols:
                    prev_w = float(desired_weights.loc[prev_date_w, s]) if prev_date_w is not None else 0.0
                    target_w = float(raw_w[s])

                    # 1. New position entry filter (prev_w <= 1e-4):
                    # Requires signal to persist for at least min_entry_bars consecutive trading days
                    # before opening the position. Single-day transient spikes are suppressed to 0.0.
                    # UPLSM Parity: Strict confluence of Volume breakout (>= 1.5x MA20) AND market breadth >= 60%
                    # allows Day 1 fast-path bypass.
                    if prev_w <= 1e-4:
                        if target_w >= entry_thresh:
                            entry_signal_bars[s] += 1
                            is_vol = bool(vol_breakout_matrix.iloc[t][s] > 0.5) if s in vol_breakout_matrix.columns else False
                            is_breadth = (breadth_val >= 0.60)
                            if entry_signal_bars[s] < min_entry_bars:
                                if is_vol and is_breadth:
                                    entry_signal_bars[s] = min_entry_bars  # Fast-path bypass Day 1 confirmation (strict confluence)
                                # (2026-11-17 owner ruling) The `elif` 5m Buy-Confluence
                                # fast-track that used to sit between these two branches is
                                # DELETED; the spring branch is now the only alternative
                                # fast-track, exactly as it was with the flags off.
                                elif enable_spring_fast_entry and entry_signal_bars[s] == 1 and s in universe and not universe[s].empty:
                                    df_u = universe[s]
                                    if date in df_u.index and "wyckoff_spring" in df_u.columns and "extremum_curvature" in df_u.columns:
                                        w_sp = df_u.loc[date, "wyckoff_spring"]
                                        e_curv = df_u.loc[date, "extremum_curvature"]
                                        # PROTECTIVE NOTE (Task C5.1): same unreachable window=5
                                        # curvature bound as the cyq exemption above
                                        # (|kappa| <= 2*sqrt(5/14) ~= 1.1952). The 1.5 leg is
                                        # left at 1.5 on purpose: this is a fail-closed entry
                                        # fast-track, so an unreachable leg merely preserves the
                                        # existing gating. Make it reachable (e.g. 0.8) only with
                                        # walkforward evidence that the extra entries are worth it.
                                        if pd.notna(w_sp) and pd.notna(e_curv) and float(w_sp) >= 1.25 and float(e_curv) >= 1.5:
                                            entry_signal_bars[s] = min_entry_bars  # Track C Anchor 4: Wyckoff Spring Day 1 fast-track entry bypass
                                if entry_signal_bars[s] < min_entry_bars:
                                    _record_zero_meta(s, "ENTRY_PENDING", target_w, reason=None)
                                    raw_w[s] = 0.0  # Pending confirmation on Day 1; do NOT enter!

                            # Track C Anchor 4: Extreme kinetic top divergence veto
                            if enable_spring_fast_entry and float(raw_w[s]) > 0.0 and s in universe and not universe[s].empty:
                                df_u = universe[s]
                                if date in df_u.index and "standardized_divergence" in df_u.columns and "POC" in df_u.columns:
                                    s_div = df_u.loc[date, "standardized_divergence"]
                                    poc_val = df_u.loc[date, "POC"]
                                    curr_p_s = float(df_u.loc[date, "Close"]) if "Close" in df_u.columns else 0.0
                                    if pd.notna(s_div) and pd.notna(poc_val) and float(s_div) < -1.2 and curr_p_s < float(poc_val):
                                        _record_zero_meta(s, "VETO", float(raw_w[s]), reason="spring_top_divergence")
                                        raw_w[s] = 0.0
                                        entry_signal_bars[s] = 0
                        else:
                            entry_signal_bars[s] = 0
                            if target_w > 0.0:
                                _record_zero_meta(s, "SUB_THRESHOLD", target_w, reason=None)
                            raw_w[s] = 0.0

                    # 2. Incremental expansion filter on existing positions:
                    # If target demands significant expansion (>= min_weight_change), require persistence
                    # so 1-day thrust spikes don't pump and dump existing holdings.
                    # UPLSM Parity: Volume breakout (>= 1.5x MA20) allows immediate expansion bypass.
                    else:
                        entry_signal_bars[s] = min_entry_bars  # Incumbent position has confirmed entry
                        if target_w - prev_w >= min_weight_change:
                            expansion_signal_bars[s] += 1
                            is_vol = bool(vol_breakout_matrix.iloc[t][s] > 0.5) if s in vol_breakout_matrix.columns else False
                            if expansion_signal_bars[s] < min_entry_bars:
                                if is_vol:
                                    expansion_signal_bars[s] = min_entry_bars  # Fast-path bypass for expansions
                                else:
                                    raw_w[s] = prev_w  # Suppress expansion until confirmed for min_entry_bars
                        else:
                            expansion_signal_bars[s] = 0

            # (2026-11-17 owner ruling) The "Sub-level veto for new entries (Task T3.1)"
            # block that stood here is DELETED whole: it was gated on
            # `enable_intraday_5m or enable_5m_interval_nesting` and every action inside
            # ran under that test.

            # Track C Anchor 4: Extreme kinetic top divergence veto for new entries when min_entry_bars <= 1
            if min_entry_bars <= 1 and enable_spring_fast_entry:
                prev_date_w = master_index[t - 1] if t > 0 else None
                for s in risky_symbols:
                    prev_w = float(desired_weights.loc[prev_date_w, s]) if prev_date_w is not None else 0.0
                    if prev_w <= 1e-4 and float(raw_w[s]) >= entry_thresh and s in universe and not universe[s].empty:
                        df_u = universe[s]
                        if date in df_u.index and "standardized_divergence" in df_u.columns and "POC" in df_u.columns:
                            s_div = df_u.loc[date, "standardized_divergence"]
                            poc_val = df_u.loc[date, "POC"]
                            curr_p_s = float(df_u.loc[date, "Close"]) if "Close" in df_u.columns else 0.0
                            if pd.notna(s_div) and pd.notna(poc_val) and float(s_div) < -1.2 and curr_p_s < float(poc_val):
                                _record_zero_meta(s, "VETO", float(raw_w[s]), reason="spring_top_divergence")
                                raw_w[s] = 0.0

            tot_risky = float(raw_w[risky_symbols].sum())
            if tot_risky > 1.0:
                raw_w[risky_symbols] /= tot_risky
                if cash_proxy in symbols:
                    raw_w[cash_proxy] = 0.0
            elif cash_proxy in symbols:
                raw_w[cash_proxy] = max(0.0, 1.0 - tot_risky)

            # Inline causal asset-level inertia filtering so daily_weights[date]
            # reflects actual post-inertia positions for subsequent NAV/stop/tenure tracking
            if use_inertia:
                if t == 0:
                    current_w = raw_w.copy()
                    for s in risky_symbols:
                        last_buy_bar[s] = 0 if current_w[s] > 1e-4 else -999
                else:
                    prev_w_series = desired_weights.iloc[t - 1]
                    thresh_t = inertia_thresh_df.iloc[t] if inertia_thresh_df is not None else static_inertia_thresh
                    # One bar at a time: `PortfolioSequencer.sequence` is per-bar,
                    # not panel-level (it takes this bar's `ideal_w`/`current_w` and
                    # returns the committed row). M4.4 stage D1: this is the ONLY
                    # inertia step -- the pre-M4.2 `_step_asset_inertia` branch and
                    # the `blend_use_policy_kernel` gate around it are gone.
                    #
                    # The returned Series is the COMMITTED weight row -- the only
                    # authority on weights. The per-symbol `Decision`s inside the
                    # sequencer are REQUESTS (a BUY's `target_weight` is still
                    # uncapped by freed cash), so they are never written to
                    # `desired_weights`; only this row is. Cell-level contract
                    # preserved by construction: the row is dense (a de-risked
                    # symbol is an explicit `0.0`, never `NaN`) and the frame below
                    # is never forward-filled here -- `SparseProjector.project`
                    # turns unchanged rows into `NaN` at the very end.
                    pre_holding_age = {s: int(holding_age.get(s, 0)) for s in risky_symbols}
                    pre_last_buy_bar = {s: int(last_buy_bar.get(s, -999)) for s in risky_symbols}
                    current_w = policy_sequencer.sequence(
                        raw_w,
                        prev_w_series,
                        ctx=PolicyContext(bar_index=t),
                        risky_symbols=risky_symbols,
                        symbols=symbols,
                        thresh_t=thresh_t,
                        holding_age=holding_age,
                        last_buy_bar=last_buy_bar,
                        cfg=policy_cfg,
                        cash_proxy=cash_proxy,
                        em_row=asset_emergency_df.iloc[t],
                        # OPT-IN forced-exit row. `None` when the flag is off, so
                        # the kernel evaluates exactly the pre-change predicate.
                        forced_exits=(
                            {s for s in risky_symbols if bool(incumbent_forced_exit_df.loc[date, s])}
                            if enable_incumbent_requalification else None
                        ),
                    )
                desired_weights.loc[date] = current_w
            else:
                desired_weights.loc[date] = raw_w

            daily_weights.loc[date] = _apply_portfolio_deleverage(
                desired_weights.loc[date], risky_symbols, cash_proxy, deleverage_scale
            )

            if use_inertia and t > 0:
                bar_inertia_meta: Dict[str, Dict[str, Any]] = {}
                for sym in risky_symbols:
                    pre_val = raw_w[sym] if sym in raw_w.index else 0.0
                    pre_w = float(pre_val) if pd.notna(pre_val) and np.isfinite(pre_val) else 0.0
                    post_val = current_w[sym] if sym in current_w.index else 0.0
                    post_w = float(post_val) if pd.notna(post_val) and np.isfinite(post_val) else 0.0
                    prev_val = prev_w_series[sym] if sym in prev_w_series.index else 0.0
                    prev_w = float(prev_val) if pd.notna(prev_val) and np.isfinite(prev_val) else 0.0

                    carried = bool(abs(post_w - pre_w) > 1e-6 and abs(post_w - prev_w) <= 1e-6)
                    if carried:
                        raw_thresh = (
                            float(thresh_t[sym])
                            if (sym in thresh_t.index and pd.notna(thresh_t[sym]))
                            else float(min_weight_change)
                        )
                        sell_thresh = (
                            (raw_thresh * float(policy_cfg.asymmetric_sell_ratio))
                            if policy_cfg.asymmetric_sells
                            else raw_thresh
                        )
                        is_sell_candidate = ((pre_w - prev_w) <= -sell_thresh) or (
                            (pre_w <= 1e-4) and (prev_w > 1e-4)
                        )
                        sym_em = (
                            bool(asset_emergency_df.loc[date, sym])
                            if (sym in asset_emergency_df.columns and pd.notna(asset_emergency_df.loc[date, sym]))
                            else False
                        )
                        sym_forced = (
                            bool(incumbent_forced_exit_df.loc[date, sym])
                            if (
                                enable_incumbent_requalification
                                and sym in incumbent_forced_exit_df.columns
                                and pd.notna(incumbent_forced_exit_df.loc[date, sym])
                            )
                            else False
                        )
                        new_age = (pre_holding_age[sym] + 1) if prev_w > 1e-4 else 0
                        tenure_locked = bool(
                            is_sell_candidate
                            and not sym_em
                            and not sym_forced
                            and policy_cfg.min_holding_bars > 0
                            and (post_w > pre_w + 1e-6)
                            and (
                                new_age < policy_cfg.min_holding_bars
                                or (pre_w > 1e-4 and (t - pre_last_buy_bar[sym]) < policy_cfg.min_holding_bars)
                            )
                        )
                        dl_scale = float(deleverage_scale)
                        scaled_post = (
                            float(daily_weights.loc[date, sym])
                            if pd.notna(daily_weights.loc[date, sym])
                            else float(post_w * dl_scale)
                        )
                        bar_inertia_meta[sym] = {
                            "symbol": str(sym),
                            "inertia_carried": True,
                            "pre_inertia_weight": float(pre_w * dl_scale),
                            "post_inertia_weight": float(scaled_post),
                            "prev_virtual_weight": float(prev_w * dl_scale),
                            "pre_inertia_weight_unscaled": float(pre_w),
                            "post_inertia_weight_unscaled": float(post_w),
                            "deleverage_scale": float(dl_scale),
                            "tenure_locked": bool(tenure_locked),
                            "carry_reason": "TENURE_LOCKED" if tenure_locked else "INERTIA",
                            "delta_w": float(abs(pre_w - prev_w)),
                        }
                if bar_inertia_meta:
                    inertia_meta_by_date[pd.Timestamp(date)] = bar_inertia_meta

            # Cooldown Parity: Track normal strategic exits (when target drops to 0.0)
            # and enforce normal_cooldown_bars to prevent immediate 1-bar whipsaw re-entry.
            # (2026-12-08, `BASE_VERSION 3.3.0`) `caller_book` does NOT advance cooldown
            # or clear anchors from a simulated exit: both are real book state owned by
            # the caller/lifecycle layer.
            if t > 0 and risk_book_source == "engine_ledger":
                prev_date_w = master_index[t - 1]
                for s in risky_symbols:
                    prev_w_val = float(desired_weights.loc[prev_date_w, s])
                    curr_w_val = float(desired_weights.loc[date, s])
                    if prev_w_val > 1e-4 and curr_w_val <= 1e-4:
                        if not bool(asset_emergency_df.loc[date, s]):
                            if normal_cooldown_bars > 0:
                                asset_cooldown_until[s] = max(
                                    asset_cooldown_until[s],
                                    t + 1 + normal_cooldown_bars,
                                )
                        entry_signal_bars[s] = 0
                        expansion_signal_bars[s] = 0
                        asset_entry_price[s] = None
                        asset_peak_price[s] = None

            # (2026-10-22 incident, Fix 4) Persist this bar's hysteresis-adjusted
            # thrust flag for the next iteration's enter/exit boundary decision.
            prev_state["thrust_active"] = thrust_active
            if bar_request_meta:
                request_meta_by_date[pd.Timestamp(date)] = bar_request_meta

        daily_weights = _fill_out_columns(daily_weights, symbols)
        # M4.2 phase 2 (commit 1a): the sparse compression step now goes through
        # `SparseProjector.project`, a literal transcription of
        # `_sparse_from_daily`'s compression branch (same `changed` mask, same
        # forced first row, same `where`). `apply_asset_inertia` is NOT re-entered
        # here -- the inertia pass already happened in the loop above, exactly as
        # before (this call site always passed the default `min_weight_change=0.0`,
        # for which `_sparse_from_daily` skipped inertia entirely).
        #
        # `SparseProjector.write` (M4.3) is deliberately NOT wired: the write-back
        # rule still belongs to `desired_weights`/the sequencer above.
        sparse_weights = SparseProjector().project(daily_weights)
        # (2026-11-20, `BASE_VERSION 2.2.0`) Publish the OPT-IN forced-exit
        # side channel for the LIVE path. Built from the frame the sweep already
        # filled, so it cannot disagree with the weights above: a date appears
        # only when at least one symbol was forced out on it, and the value is
        # the set of those symbols. When the flag is off the dict stays empty.
        if enable_incumbent_requalification:
            self._last_forced_exits = {
                date: {s for s in risky_symbols if bool(row[s])}
                for date, row in incumbent_forced_exit_df.iterrows()
                if bool(row.any())
            }
        # (2026-11-26, `BASE_VERSION 2.5.0`) Publish zero-request semantics metadata
        self._last_request_meta = request_meta_by_date
        # (2026-11-27, `BASE_VERSION 2.6.0`) Publish inertia metadata side-channel (`VT3`)
        self._last_inertia_meta = inertia_meta_by_date
        # (2026-11-17, observability-only) End-of-computation summary for the
        # empty-style-bucket guard. Logged AFTER the weights exist so the log path
        # can never influence them (it is also exception-guarded).
        self._flush_empty_bucket_warning_summary()
        return sparse_weights
