"""Configuration for Researched Quantitative Trading Strategies.

Grounding:
1. Dual Momentum GTAA + Risk Parity: Antonacci (2014, JPM), Faber (2007, JWM).
2. Bold Asset Allocation (BAA-G12): Wouter J. Keller (2022 SSRN).
3. Volatility-Managed Portfolios: Moreira & Muir (2017, Journal of Finance).
4. Accelerating Dual Momentum: Ludlow & Hanly (2018, EngineeredPortfolio.com).
5. Vigilant Asset Allocation (VAA-G4): Keller & Keuning (2017 SSRN #3002624).
6. RSI(2) mean-reversion, trend-pullback swing, ATR-adaptive grid, and
   regime-switching ensemble: ported from this workspace's former
   `rsi_strategy`, `swing_trend_strategy`, `grid_trading`, and
   `ensemble_strategy` side projects (see `rs/strategy.py`
   for the full research grounding each one carried, and the close-based
   approximation each port discloses relative to its original event-driven,
   intrabar-aware backtester).
7. Chan Pivot Shift: an original, from-scratch reading of 缠中说禅 (Chan
   theory) written natively for this project -- NOT a port of, or
   dependency on, the third-party `czsc` Rust/Python library. See
   `rs/chan_structure.py` for the structure detector and its disclosed
   simplifications.
8. Modular Blend Allocation Strategies: Institutional multi-strategy blend
   ensembles built on `BaseBlendAllocationStrategy` (`pipeline/research/blend/blend_base.py`),
   including `ChanRiskManagedBlendStrategy`, `ChanFourStateBlendStrategy`,
   `ChanCrisisShieldBlendStrategy`, `ChanDualHybridBlendStrategy`, and `GenericBlendStrategy`.
   Features dynamic rolling IC-IR Bayesian adaptive weighting, Gu-Kelly-Xiu (2020)
   macro regime-adaptive style routing, Löwdin symmetric orthogonalization,
   Garman-Klass volatility targeting, multi-tier drawdown circuit breakers,
   and adaptive inertia rebalancing.
9. WorldQuant 101 Formulaic Alpha Strategy: Zura Kakushadze (2015/2016, Wilmott).
10. GTJA 191 Microstructure Alpha Strategy: Guotai Junan Securities (2017)
    with Cont-Kukanov-Stoikov (2014) OFI microstructure proxy.
"""

import json
import os
import warnings
from dataclasses import dataclass, field, fields
from typing import List, Optional

from common.factor_taxonomy import FACTOR_CATEGORIES

DEFAULT_RISKY_UNIVERSE = ["SPY", "QQQ", "IWM", "EFA", "EEM", "GLD", "TLT", "VNQ"]
DEFAULT_CASH_PROXY = "BIL"

# Vigilant Asset Allocation (VAA-G4) universes. NOTE: Keller & Keuning's own
# published offensive/defensive ticker list could NOT be confirmed with high
# confidence -- two different candidate universes attributed to the paper by
# secondary sources were independently checked and refuted. These defaults
# are illustrative only, not a verified reproduction of the original paper's
# universe; substitute your own before treating results as a paper replication.
DEFAULT_VAA_OFFENSIVE = ["SPY", "QQQ", "EFA", "EEM"]
DEFAULT_VAA_DEFENSIVE = ["IEF", "BIL"]

# Protective Asset Allocation (PAA, Keller & Keuning 2016) universe. The
# original paper's 12-asset universe includes VGK (Europe) and EWJ (Japan)
# separately; this project consolidates both into the existing EFA
# (developed ex-US broad) holding already used by every other strategy here,
# trading one region-level split of granularity for consistency with the
# rest of this project's default universe -- a disclosed simplification, not
# a verified reproduction of the original 12-asset list. HYG (high-yield
# credit) has no substitute among the other strategies' universes and is
# kept as-is.
DEFAULT_PAA_UNIVERSE = ["SPY", "QQQ", "IWM", "EFA", "EEM", "VNQ", "DBC", "GLD", "HYG", "LQD", "TLT"]
DEFAULT_PAA_PROTECTION_SYMBOL = "IEF"

# Adaptive Asset Allocation (AAA, Butler/Philbrick/Gordillo/Varadi 2012)
# universe. The original 10-asset universe splits developed ex-US equity
# into EZU (Eurozone) + EWJ (Japan) and includes a dedicated international
# REIT sleeve (RWX); this project consolidates the former into EFA (same
# simplification as PAA above) and drops the latter (no international-REIT
# proxy exists elsewhere in this project's default universe, and reusing
# VNQ -- US REITs -- for both slots would misrepresent it as two distinct
# asset classes). The resulting 8-asset universe is a disclosed, reduced
# version of the original -- pass a custom `aaa_universe` (e.g. via
# --universe-kwargs or a custom strategies_config.json) for a faithful
# 10-asset reproduction against real market data.
DEFAULT_AAA_UNIVERSE = ["SPY", "EFA", "EEM", "VNQ", "IEF", "TLT", "DBC", "GLD"]

# Hybrid Asset Allocation (HAA, Keller & Keuning 2023) universes.
DEFAULT_HAA_OFFENSIVE = ["SPY", "IWM", "EFA", "EEM", "VNQ", "DBC", "IEF", "TLT"]
DEFAULT_HAA_DEFENSIVE = ["IEF", "BIL"]

# Defensive Asset Allocation (DAA, Keller & Keuning 2018) universes.
DEFAULT_DAA_CANARY = ["VWO", "BND"]
DEFAULT_DAA_RISKY = ["SPY", "QQQ", "IWM", "EFA", "EEM", "VNQ", "DBC", "GLD", "TLT", "HYG", "LQD"]
DEFAULT_DAA_DEFENSIVE = ["IEF", "LQD", "BIL"]


@dataclass
class StrategyConfig:
    rebalance_freq_days: int = 21          # Monthly trading cadence (~21 trading days)

    # Universes
    risky_universe: List[str] = field(default_factory=lambda: list(DEFAULT_RISKY_UNIVERSE))
    cash_proxy: str = DEFAULT_CASH_PROXY

    # Dual Momentum & Risk Parity parameters
    trend_sma_period: int = 200            # 200-day SMA trend gate
    mom_short_lookback: int = 63           # ~3 months (63 trading days)
    mom_long_lookback: int = 126           # ~6 months (126 trading days)
    vol_lookback: int = 60                 # ~3 months rolling window for realized volatility
    top_k: int = 3                         # Select top K assets by momentum score

    # Accelerating Dual Momentum (Ludlow & Hanly 2018) parameters. Fixed
    # 4-ETF universe per the published rule: SPY vs. SCZ on relative +
    # absolute momentum, falling back to whichever of TLT/TIP has the
    # better trailing 1-month return when neither equity sleeve qualifies.
    adm_equity_a: str = "SPY"
    adm_equity_b: str = "SCZ"
    adm_bond_a: str = "TLT"
    adm_bond_b: str = "TIP"

    # Vigilant Asset Allocation (VAA-G4) parameters -- see
    # DEFAULT_VAA_OFFENSIVE/DEFAULT_VAA_DEFENSIVE above for the universe
    # caveat. The 13612W momentum formula and T=1/B=1 binary switch
    # (Keller & Keuning 2017) are well-verified and NOT affected by that
    # caveat -- only the specific tickers are illustrative.
    vaa_offensive_universe: List[str] = field(default_factory=lambda: list(DEFAULT_VAA_OFFENSIVE))
    vaa_defensive_universe: List[str] = field(default_factory=lambda: list(DEFAULT_VAA_DEFENSIVE))

    # --- RSI(2) mean-reversion (ported from `rsi_strategy`) ---
    # Entry: price > 200d SMA (trend filter) and RSI(2) < oversold_threshold
    # (or cumulative RSI(2) over `rsi_cumulative_lookback` bars < threshold).
    # Exit rule has NO verified consensus per the original project's
    # research (only the entry + trend filter are well-verified) -- treat
    # exit_mode/exit_rsi_threshold as an open, empirically-tuned parameter.
    rsi_symbol: str = "SPY"
    rsi_period: int = 2
    rsi_method: str = "wilder"            # "wilder" or "cutler"
    rsi_entry_mode: str = "single"        # "single" or "cumulative"
    rsi_oversold_threshold: float = 10.0
    rsi_cumulative_lookback: int = 2
    rsi_cumulative_threshold: float = 10.0
    rsi_require_trend_filter: bool = True
    rsi_trend_ma_period: int = 200
    rsi_exit_mode: str = "rsi_cross"      # "rsi_cross", "ma_cross", or "either"
    rsi_exit_rsi_threshold: float = 70.0
    rsi_exit_ma_period: int = 5
    rsi_stop_loss_pct: Optional[float] = None   # None disables
    rsi_max_holding_days: Optional[int] = 10    # None disables
    rsi_position_size_pct: float = 1.0

    # --- Trend-pullback swing (ported from `swing_trend_strategy`) ---
    # Entry: close > rising 200d SMA (uptrend), close < 20d SMA (pullback),
    # 5-period RSI < 45. Only the flat "equity_pct" position-sizing mode is
    # ported -- the original's "risk_based" per-trade sizing (stop-distance
    # -> position size) doesn't fit a flat target-weight schedule.
    swing_symbol: str = "SPY"
    swing_trend_ma_period: int = 200
    swing_require_rising_trend_ma: bool = True
    swing_trend_slope_lookback: int = 20
    swing_pullback_ma_period: int = 20
    swing_rsi_period: int = 5
    swing_entry_rsi_threshold: float = 45.0
    swing_exit_rsi_threshold: float = 90.0    # high on purpose -- see original project's research notes:
    # set above the verified 65 so the trailing stop / profit target / time
    # cap do most of the exit work instead of an early RSI-cross exit.
    swing_stop_loss_pct: float = 0.05
    swing_reward_risk_ratio: float = 3.0      # profit_target_pct = stop_loss_pct * reward_risk_ratio
    swing_use_trailing_stop: bool = True
    swing_trailing_activate_pct: float = 0.07
    swing_trailing_stop_pct: float = 0.04
    swing_max_holding_days: Optional[int] = 63
    swing_position_size_pct: float = 1.0

    # --- ATR-adaptive grid trading (ported from `grid_trading`) ---
    # Long-only buy-low/sell-high grid, spacing scaled by ATR% (clipped to a
    # floor/ceiling), gated by a trend filter and an equity drawdown circuit
    # breaker. See `AdaptiveGridStrategy`'s docstring for the CLOSE-based
    # (vs. the original's intrabar High/Low) approximation this port makes.
    grid_atr_period: int = 14
    grid_atr_multiplier: float = 1.0
    grid_min_spacing_pct: float = 0.01
    grid_max_spacing_pct: float = 0.06
    grid_levels_per_side: int = 6
    grid_regrid_breakout_mult: float = 2.0
    grid_regrid_on_profit_cycle: bool = True
    grid_position_size_pct: float = 0.015     # equity fraction risked per grid slot
    grid_max_open_slots: int = 5
    grid_capital_reserve_pct: float = 0.4     # fraction of capital kept out of active grids
    grid_trend_ma_period: int = 100
    grid_trend_band_pct: float = 0.03
    grid_drawdown_stop_pct: float = 0.10
    grid_cooldown_bars_after_stop: int = 10

    # --- Regime-switching ensemble (ported from `ensemble_strategy`) ---
    # Trend-following (buy-and-hold) when ADX signals a trending regime
    # above a rising 200d SMA, tactical RSI(2) mean-reversion when
    # range-bound, cash below the 200d SMA. `ensemble_mode` selects which
    # sleeve(s) are active, matching the original project's
    # component-decomposition CLI ("ensemble", "trend_only", "meanrev_only").
    ensemble_mode: str = "ensemble"
    ensemble_trend_ma_period: int = 200
    ensemble_adx_period: int = 14
    ensemble_adx_trend_threshold: float = 25.0
    ensemble_adx_range_threshold: float = 20.0
    ensemble_rsi_period: int = 2
    ensemble_entry_rsi_threshold: float = 10.0
    ensemble_exit_rsi_threshold: float = 70.0
    ensemble_min_weight_change: float = 0.02

    # --- Protective Asset Allocation (Keller & Keuning 2016, SSRN #2759734) ---
    # Breadth-based, continuously-scaled crash protection: the fraction of
    # capital sent to `paa_protection_symbol` grows smoothly from 0% (all N
    # risky assets in positive momentum) to 100% (at or below `n1` assets in
    # positive momentum, where n1 = paa_protection_factor * N / 4). The
    # remainder splits equally across the paa_top_k highest-momentum risky
    # assets (ranked, not gated -- selected regardless of individual sign).
    # NOTE: this project could not independently verify the original paper's
    # exact bond-fraction formula/constants against the primary SSRN source
    # this session -- see rs/strategy.py's ProtectiveAssetAllocation
    # docstring for the honest caveat on what's verified vs. reconstructed.
    paa_universe: List[str] = field(default_factory=lambda: list(DEFAULT_PAA_UNIVERSE))
    paa_protection_symbol: str = DEFAULT_PAA_PROTECTION_SYMBOL
    paa_momentum_lookback: int = 252   # ~12 months of daily bars, adapting the paper's monthly 13-point SMA
    paa_top_k: int = 6
    paa_protection_factor: int = 1     # a in {0, 1, 2}; a=1 matches AllocateSmartly's published PAA variant

    # --- Adaptive Asset Allocation (Butler/Philbrick/Gordillo/Varadi 2012, SSRN #2328254) ---
    # Two-stage: (1) momentum filter keeps the top aaa_top_k of the universe
    # by aaa_momentum_lookback-day return; (2) minimum-variance optimization
    # (long-only, weights sum to 1) on the survivors, using a covariance
    # matrix built from aaa_corr_lookback-day correlation combined with
    # aaa_vol_lookback-day (shorter, more responsive) volatility -- the
    # paper's own "hybrid" covariance construction. Positions below
    # aaa_min_weight_pct are dropped and the remainder renormalized.
    aaa_universe: List[str] = field(default_factory=lambda: list(DEFAULT_AAA_UNIVERSE))
    aaa_momentum_lookback: int = 126   # 6 months
    aaa_top_k: int = 4                 # half of an 8-asset universe, preserving the paper's "keep half" rule
    aaa_vol_lookback: int = 20
    aaa_corr_lookback: int = 126
    aaa_min_weight_pct: float = 0.02

    # --- Turtle Channel Breakout Strategy (Dennis & Eckhardt / Donchian) ---
    turtle_symbol: str = "SPY"
    turtle_entry_breakout_days: int = 20
    turtle_exit_breakout_days: int = 10
    turtle_atr_period: int = 20
    turtle_atr_stop_mult: float = 2.0
    turtle_require_trend_filter: bool = True
    turtle_trend_ma_period: int = 200
    turtle_position_sizing_mode: str = "inverse_atr"  # "inverse_atr" or "equal_weight"
    turtle_min_weight_change: float = 0.02

    # --- Chan Pivot Shift (original, from-scratch reading of 缠中说禅/Chan
    # theory -- see rs/chan_structure.py; NOT ported from the `czsc`
    # library). Entry: the price pivot (consolidation range) steps up to a
    # wholly higher band and a confirming pullback low forms. Exit: a
    # symmetric downward pivot shift, a stroke-over-stroke momentum-
    # divergence proxy, a stop-loss, or a max-holding-days timeout. ---
    chan_symbol: str = "SPY"
    chan_min_gap_bars: int = 4       # min merged-bar gap between a stroke's fractals (independence rule)
    chan_min_strokes: int = 3        # min consecutive overlapping strokes to seed a pivot (theory minimum: 3)
    chan_stop_loss_pct: Optional[float] = 0.08   # None disables
    chan_max_holding_days: Optional[int] = 90    # None disables
    chan_position_size_pct: float = 1.0

    # --- Chan Three-Type Buy/Sell Points (additive extension of Chan Pivot
    # Shift above -- see rs/chan_signals.py; NOT a modification of
    # ChanPivotShiftStrategy or chan_structure.py, which are left untouched).
    # Builds segments (线段) on top of strokes, segment-level pivots (中枢),
    # real MACD-histogram-area divergence (背驰, common.indicators.macd), and
    # the formal 一/二/三类买卖点 taxonomy. Entry/exit is an unconditional OR
    # of all three buy/sell-point types respectively (no per-type toggle in
    # this first version). ---
    chan3_symbol: str = "SPY"
    chan3_min_gap_bars: int = 4
    chan3_min_strokes: int = 3
    chan3_macd_fast: int = 12
    chan3_macd_slow: int = 26
    chan3_macd_signal: int = 9
    chan3_stop_loss_pct: Optional[float] = 0.08   # None disables
    chan3_max_holding_days: Optional[int] = 90    # None disables
    chan3_position_size_pct: float = 1.0
    chan3_include_stroke_signals: bool = True
    chan3_max_single_position: float = 0.20        # Hard maximum weight per individual stock (default: 20%)
    chan3_min_weight_change: float = 0.02          # Asset inertia filter threshold (default: 2%)

    # --- Chan Pivot Shift (MACD) (additive copy of Chan Pivot Shift above --
    # see rs/chan_signals.py's compute_chan_pivot_macd_signals; NOT a
    # modification of ChanPivotShiftStrategy). Same stroke-based
    # pivot-band-shift buy/sell rule, but with the disclosed stroke-slope
    # "momentum divergence proxy" replaced by real MACD-histogram-area
    # divergence (common.indicators.macd), made symmetric: a top-divergence
    # sell AND a bottom-divergence buy (the original proxy was sell-only). ---
    chanm_symbol: str = "SPY"
    chanm_min_gap_bars: int = 4
    chanm_min_strokes: int = 3
    chanm_macd_fast: int = 12
    chanm_macd_slow: int = 26
    chanm_macd_signal: int = 9
    chanm_stop_loss_pct: Optional[float] = 0.08   # None disables
    chanm_max_holding_days: Optional[int] = 90    # None disables
    chanm_position_size_pct: float = 1.0

    # --- Chan Multi-Timeframe Trend (Chan MTF) ---
    chan_mtf_trend_ma_period: int = 200
    chan_mtf_min_gap_bars: int = 4
    chan_mtf_min_strokes: int = 3
    chan_mtf_stop_loss_pct: Optional[float] = 0.08
    chan_mtf_max_holding_days: Optional[int] = 90
    chan_mtf_position_size_pct: float = 1.0
    chan_mtf_pivot_osc_size_pct: float = 0.5   # reduced size when Lesson 107's precise-trend gate hasn't confirmed
    chan_mtf_require_weekly_regime: bool = False

    # --- Chan Trend Third Buy (B3 Breakout Retest) ---
    chan_b3_min_gap_bars: int = 4
    chan_b3_min_strokes: int = 3
    chan_b3_macd_fast: int = 12
    chan_b3_macd_slow: int = 26
    chan_b3_macd_signal: int = 9
    chan_b3_stop_loss_pct: Optional[float] = 0.08
    chan_b3_max_holding_days: Optional[int] = 90
    chan_b3_position_size_pct: float = 1.0

    # --- Chan Mean-Reversion Divergence (B1 + 防狼术 Risk Controls) ---
    chan_mrd_min_gap_bars: int = 4
    chan_mrd_min_strokes: int = 3
    chan_mrd_macd_fast: int = 12
    chan_mrd_macd_slow: int = 26
    chan_mrd_macd_signal: int = 9
    chan_mrd_entry_mode: str = "raw_b1"   # "raw_b1", "classic", "zero_axis", "failed_retest", "combined", "wyckoff_spring", "curvature_v_bottom", "spring_curvature_combined"
    # NOTE (C6.3, 2026-10-29): the default is "raw_b1", NOT "classic" -- two
    # docs (docs/缠论与筹码分布及多流派量化融合实施方案.md §6.2 / §4.3 and
    # docs/development_plan_archive.md C2.3) carried the wrong value and were
    # corrected. "classic" is merely a synonym alias of "raw_b1":
    # ChanMeanReversionDivergenceStrategy does
    # `if entry_mode in ("raw_b1", "classic")`, so the two produce bit-identical
    # entries (asserted by test_chan_mrd_entry_modes_and_backward_compatibility).
    # Valid values are validated in __post_init__ (valid_mrd_modes).
    chan_mrd_confirm_window_bars: int = 20
    chan_mrd_require_trend_filter: bool = True
    chan_mrd_trend_ma_period: int = 200
    chan_mrd_stop_loss_pct: Optional[float] = 0.05
    chan_mrd_profit_target_pct: Optional[float] = 0.15
    chan_mrd_trailing_stop_pct: Optional[float] = 0.04
    chan_mrd_trailing_activate_pct: Optional[float] = 0.08
    chan_mrd_max_holding_days: Optional[int] = 30
    chan_mrd_position_size_pct: float = 1.0

    # --- Chan Composite (Multi-Stage Position Scaling B1/B2/B3) ---
    chan_comp_min_gap_bars: int = 4
    chan_comp_min_strokes: int = 3
    chan_comp_macd_fast: int = 12
    chan_comp_macd_slow: int = 26
    chan_comp_macd_signal: int = 9
    chan_comp_b1_weight: float = 0.30
    chan_comp_b2_weight: float = 0.40
    chan_comp_b3_weight: float = 0.30
    chan_comp_stop_loss_pct: Optional[float] = 0.08
    chan_comp_max_holding_days: Optional[int] = 90
    chan_comp_allow_flat_b2_b3: bool = True
    chan_comp_max_single_position: float = 0.20    # Hard maximum weight per individual stock (default: 20%)
    chan_comp_min_weight_change: float = 0.02      # Asset inertia filter threshold (default: 2%)
    chan_comp_use_structural_stops: bool = True   # When True, enforces deterministic structural invalidation stops (Table 3)

    # --- Chan Four-State Execution Strategy (chan_four_state_execution) ---
    # Industrial-grade Chan execution strategy implementing the 4-state operational machine
    # (BUY_CANDIDATE, HOLD, HOLD_ALERT, SELL_EXIT, WAIT_OBSERVE) with deterministic structural
    # invalidation stops (1B bar low, 2B dd low, 3B zg pivot high), ratcheting trailing stop to ZG,
    # moving average entanglement filter, and Lesson 16 zero-consolidation drag.
    chan_fse_min_gap_bars: int = 4
    chan_fse_min_strokes: int = 3
    chan_fse_macd_fast: int = 12
    chan_fse_macd_slow: int = 26
    chan_fse_macd_signal: int = 9
    chan_fse_stop_loss_pct: Optional[float] = 0.08
    chan_fse_max_holding_days: Optional[int] = 90
    chan_fse_exit_on_consolidation: bool = True
    chan_fse_trail_stop_to_zg: bool = True
    chan_fse_use_ma_filter: bool = True
    chan_fse_max_single_position: float = 0.20
    chan_fse_min_weight_change: float = 0.04
    chan_fse_min_hold_bars: int = 5
    chan_fse_zg_tolerance_pct: float = 0.025
    chan_fse_cons_timeout_bars: int = 8
    chan_fse_stop_evaluation_mode: str = "close"
    chan_fse_b1_buffer_pct: float = 0.03
    chan_fse_cooldown_bars: int = 4
    chan_fse_two_stage_entry: bool = True
    chan_fse_use_breadth_filter: bool = True
    chan_fse_breadth_bull_thresh: float = 0.30
    chan_fse_adx_filter: bool = True
    chan_fse_adx_threshold: float = 20.0
    chan_fse_adx_period: int = 14
    chan_fse_min_entry_bars: int = 2          # Consecutive signal bars required before entry confirmation (1 disables)

    # --- Chan Best Selector Meta-Strategy ---
    chan_best_lookback_days: int = 63
    chan_best_metric: str = "sharpe"  # "sharpe" or "cagr"
    chan_best_rebalance_freq_days: int = 21
    chan_best_min_weight_change: float = 0.02

    # --- Chan VAA Compound Strategy ---
    # Macro regime crash protection compounder: dynamically shifts allocation
    # between Chan structural trend following (bullish alpha) and VAA-G4 dual
    # momentum (crash defense with crash protection threshold).
    chan_vaa_chan_weight: float = 0.60
    chan_vaa_mode: str = "regime_adaptive"   # "regime_adaptive" or "fixed_blend"
    chan_vaa_defensive_boost: bool = True
    chan_vaa_gate_chan_in_defensive: bool = False
    chan_vaa_rebalance_freq_days: int = 21
    chan_vaa_min_weight_change: float = 0.02
    chan_vaa_offensive_universe: List[str] = field(default_factory=lambda: list(DEFAULT_VAA_OFFENSIVE))
    chan_vaa_defensive_universe: List[str] = field(default_factory=lambda: list(DEFAULT_VAA_DEFENSIVE))
    chan_vaa_canary_mode: str = "auto"
    chan_vaa_external_canary_rule: str = "all"
    chan_vaa_breadth_bull_thresh: float = 0.50
    chan_vaa_bull_alloc_mode: str = "chan_unlock"

    # --- Chan Pivot Shift (MACD) Advanced (ChanPivotShiftMACDAdvStrategy):
    # an enhanced SIBLING of Chan Pivot Shift (MACD) above -- that strategy/
    # its config (chanm_*) are left completely untouched. Adds (Lessons
    # 92-99/103/024/027/033/061): a MACD zero-axis entry gate, weekly-level
    # 区间套 re-confirmation, a dangerous pivot-relation exit overlay, a
    # 盘整背驰-vs-背驰 divergence-strength filter, an opt-in volume
    # confirmation, and coincidence-based position sizing. See
    # rs/chan_lesson_strategies.py. ---
    chanm_adv_min_gap_bars: int = 4
    chanm_adv_min_strokes: int = 3
    chanm_adv_macd_fast: int = 12
    chanm_adv_macd_slow: int = 26
    chanm_adv_macd_signal: int = 9
    chanm_adv_stop_loss_pct: Optional[float] = 0.08
    chanm_adv_max_holding_days: Optional[int] = 90
    chanm_adv_position_size_pct: float = 1.0
    chanm_adv_require_cross_pivot_divergence: bool = True
    chanm_adv_require_volume_confirmation: bool = False
    chanm_adv_weak_signal_position_size_pct: float = 0.5
    chanm_adv_use_trend_gate: bool = True
    chanm_adv_trend_ma_period: int = 200
    chanm_adv_suppress_top_div_in_uptrend: bool = True
    chanm_adv_trailing_activate_pct: Optional[float] = 0.08
    chanm_adv_trailing_stop_pct: Optional[float] = 0.04
    chanm_adv_require_weekly_regime: bool = False

    # --- Chan Pivot-Oscillation Monitor (Zn, Lesson 92, 0844-...-092.md):
    # tracks each sub-swing's midpoint (Zn) inside a confirmed stroke-level
    # pivot vs. the pivot's own center (Z) to detect a strengthening/
    # weakening bias, and flags a breakout beyond the pivot band that
    # immediately reverts as a wedge bull-/bear-trap (disclosed
    # simplification of the lesson's fuller 3rd-buy/sell check) -- see
    # rs/chan_lesson_strategies.py. ---
    pivot_osc_min_gap_bars: int = 4
    pivot_osc_min_strokes: int = 3
    pivot_osc_trap_confirm_bars: int = 6
    pivot_osc_stop_loss_pct: Optional[float] = 0.08
    pivot_osc_max_holding_days: Optional[int] = 90
    pivot_osc_position_size_pct: float = 1.0

    # --- Chan Fibonacci MA Sector-Strength Rotation (Lesson 106,
    # 1053-...-106.md): ranks every symbol into a tier (0-8) by how many
    # Fibonacci-period SMAs (5/13/21/34/55/89/144/233) it currently trades
    # above, then rotates capital into the top-tier symbols -- a
    # cross-sectional selection/rotation strategy, not single-symbol timing.
    # See rs/chan_lesson_strategies.py. ---
    fibo_top_k: int = 3
    fibo_min_tier: int = 3
    fibo_rebalance_freq_days: int = 21

    # --- Compounder Margin-of-Safety (price-proxy adaptation of a
    # conservative value-investing community's valuation framework, see
    # docs/snowball_strategy.txt) -- holds a candidate "quality compounder"
    # only while it's in a confirmed uptrend with contained volatility (a
    # price-only proxy for the doc's moat/high-ROE screen -- this project has
    # no real ROE/dividend/earnings data anywhere, see rs/strategy.py's own
    # docstring for the full disclosed-simplification list) AND its own
    # trailing annualized return clears a required hurdle; exits once that
    # trailing return decays below the benchmark's own trailing return (the
    # doc's own sell-trigger rule, translated directly). Candidate universe
    # is illustrative -- a hand-picked, unverified blue-chip basket, not a
    # curated reproduction of the source document's own selection criteria. ---
    cms_candidate_universe: List[str] = field(
        default_factory=lambda: ["KO", "PG", "JNJ", "MSFT", "COST", "WMT", "MCD", "PEP"]
    )
    cms_benchmark_symbol: str = "SPY"
    cms_lookback_days: int = 1260           # ~5 years, mirrors the doc's own 5-year framing
    cms_trend_ma_period: int = 200
    cms_vol_lookback: int = 60
    cms_max_volatility: float = 0.30
    cms_required_return: float = 0.12       # doc's normal-environment buy hurdle

    # --- Bollinger Bands Trading Strategy (John Bollinger Methods I & III) ---
    bb_period: int = 20
    bb_num_std: float = 2.0
    bb_mode: str = "breakout"                # "breakout" (Method I Squeeze) or "mean_reversion" (%B + RSI)
    bb_squeeze_lookback: int = 126           # ~6 months for rolling BandWidth quantile
    bb_squeeze_quantile: float = 0.20        # Squeeze defined as bottom 20% BandWidth
    bb_require_trend_filter: bool = True     # 200-day SMA macro trend gate
    bb_trend_ma_period: int = 200
    bb_rsi_filter: bool = True               # RSI confirmation for mean reversion
    bb_rsi_period: int = 14
    bb_rsi_oversold: float = 35.0
    bb_exit_mode: str = "mid_band"           # "mid_band" (20 SMA) or "opposite_band"
    bb_stop_loss_pct: Optional[float] = 0.06
    bb_trailing_stop_pct: Optional[float] = 0.04
    bb_trailing_activate_pct: Optional[float] = 0.06
    bb_max_holding_days: Optional[int] = 63
    bb_position_size_pct: float = 1.0
    bb_min_weight_change: float = 0.02

    # --- Hybrid Asset Allocation (HAA, Keller & Keuning 2023, SSRN #4346906) ---
    haa_canary_symbol: str = "TIP"
    haa_top_k: int = 4
    haa_offensive_universe: List[str] = field(default_factory=lambda: list(DEFAULT_HAA_OFFENSIVE))
    haa_defensive_universe: List[str] = field(default_factory=lambda: list(DEFAULT_HAA_DEFENSIVE))
    haa_rebalance_freq_days: int = 21

    # --- Defensive Asset Allocation (DAA, Keller & Keuning 2018, SSRN #3212862) ---
    daa_canary_universe: List[str] = field(default_factory=lambda: list(DEFAULT_DAA_CANARY))
    daa_top_k: int = 6
    daa_risky_universe: List[str] = field(default_factory=lambda: list(DEFAULT_DAA_RISKY))
    daa_defensive_universe: List[str] = field(default_factory=lambda: list(DEFAULT_DAA_DEFENSIVE))
    daa_rebalance_freq_days: int = 21

    # --- Residual Momentum Strategy (Blitz, Huij & Martens 2011; Barroso & Santa-Clara 2015) ---
    resmom_lookback_days: int = 252          # ~12 months regression & standardization window
    resmom_skip_days: int = 21               # Skip most recent 1 month to prevent short-term reversal
    resmom_benchmark_symbol: str = "SPY"
    resmom_top_k: int = 3
    resmom_target_vol: float = 0.12          # 12% annualized target volatility
    resmom_rebalance_freq_days: int = 21
    resmom_require_trend_filter: bool = True
    resmom_trend_ma_period: int = 200

    # --- Macro Regime Factor Compound Strategy ---
    regime_compound_rebalance_freq_days: int = 21
    regime_compound_lookback_days: int = 63
    regime_compound_breadth_bull_thresh: float = 0.60
    regime_compound_breadth_bear_thresh: float = 0.35
    regime_compound_breadth_mom_thresh: float = 0.65
    regime_compound_vol_zscore_thresh: float = 1.0
    regime_compound_hurst_trend_thresh: float = 0.52
    regime_compound_hurst_meanrev_thresh: float = 0.48
    regime_compound_mode: str = "discrete_winner"  # "discrete_winner", "smooth_blend", or "risk_budgeted"
    regime_compound_enable_vol_targeting: bool = True
    regime_compound_target_vol: float = 0.12

    # --- Adaptive Fast Expansion Strategy ---
    afe_fast_roc_days: int = 15
    afe_slow_roc_days: int = 126
    afe_target_vol: float = 0.12
    afe_top_k: int = 3
    afe_breadth_thrust_thresh: float = 0.65
    afe_rebalance_freq_days: int = 10

    # --- Multi-Strategy Alpha Book Strategy ---
    ms_pod_preset: str = "core_satellite"   # 'core_satellite', 'alpha_leaders', 'all_regime'
    ms_execution_mode: str = "pod_native_sparse"  # 'pod_native_sparse', 'periodic_sync'
    ms_rebalance_freq_days: int = 21
    ms_lookback_days: int = 63
    ms_pod_max_drawdown_limit: float = 0.06
    ms_drawdown_recovery_days: int = 10
    ms_max_pod_budget: float = 0.35
    ms_min_pod_budget: float = 0.15
    ms_budget_smoothing_alpha: float = 0.50
    ms_canary_breadth_thresh: float = 0.50
    ms_min_weight_change: float = 0.02

    # --- Chan Risk-Managed Blend Strategy (walkforward-validated ensemble) ---
    # Derived from walkforward anomaly analysis: blends the top 3 adjusted-
    # Sharpe Chan strategies with position limits, drawdown circuit breakers,
    # and a minimum-weight-change threshold to curb excessive turnover.
    crb_composite_weight: float = 0.20       # allocation to chan_composite
    crb_three_type_weight: float = 0.45      # allocation to chan_three_type
    crb_vaa_weight: float = 0.35             # allocation to chan_vaa_compound
    crb_max_single_position: float = 0.20    # hard cap per stock (prevents 100% concentration)
    crb_min_weight_change: float = 0.05      # skip rebalance trades below 5% change
    crb_dd_reduce_thresh: float = 0.10       # drawdown level to halve position sizes
    crb_dd_defensive_thresh: float = 0.15    # drawdown level to switch to VAA-only
    crb_dd_stop_thresh: float = 0.20         # drawdown level to exit to 100% cash
    crb_tier1_cooldown_bars: int = 15        # bars in Tier 1/2 drawdown before auto-healing HWM to current NAV
    crb_dynamic_cash_deployment: bool = True # dynamically deploy idle cash to active risky assets in bull breadth
    crb_breadth_lookback: int = 50           # lookback window for breadth SMA
    crb_breadth_bull_thresh: float = 0.30    # breadth threshold for deploying idle cash (lowered to 0.30)
    crb_thrust_lookback: int = 10            # lookback window for short-term breadth thrust (Zweig 10-day thrust)
    crb_thrust_thresh: float = 0.60          # breadth thrust threshold (fraction of assets with 10d ROC > 0)
    crb_target_bull_exposure: float = 0.80   # target equity exposure in bull breadth regime
    crb_bull_max_single_position: float = 0.20 # dynamically expanded single-stock cap in bull breadth (capped at 0.20)
    crb_enable_vol_targeting: bool = True     # enable Barroso & Santa-Clara continuous volatility targeting
    crb_target_vol: float = 0.12              # 12% target annualized volatility
    crb_smooth_drawdown: bool = True          # smooth linear drawdown damping instead of cliff-edge drops
    crb_third_strategy_type: str = "composite" # "composite", "worldquant_alpha", "worldquant_mega_alpha"
    crb_wq_alpha_id: Optional[int] = None     # WorldQuant Alpha ID (1-101) when crb_third_strategy_type == "worldquant_alpha"
    crb_vol_model: str = "garman_klass"       # "garman_klass" or "close_to_close"
    crb_stop_mode: str = "atr_trailing"       # "atr_trailing" (Chandelier Exit), "fixed_pct" (-8%), or "none"
    crb_stop_atr_mult: float = 4.5            # Multiplier for ATR trailing stop
    crb_adaptive_inertia: bool = True         # Volatility-scaled asymmetric rebalancing bands
    crb_entry_threshold: float = 0.03         # Minimum initial position allocation threshold
    crb_asset_stop_cooldown_bars: int = 5     # Cooldown bars for an asset after hitting stop loss
    crb_min_holding_bars: int = 2             # Minimum holding bars to suppress 1-day whipsaws (0 disables)
    crb_min_entry_bars: int = 2               # Consecutive signal bars required before entry confirmation (1 disables)
    crb_thrust_incumbent_bonus: float = 1.20  # Score multiplier for held assets during candidate selection

    # --- Chan Four-State Risk-Managed Blend Strategy (chan_four_state_blend) ---
    # Enhanced institutional ensemble blending ChanFourStateExecutionStrategy (25%),
    # ChanThreeTypeStrategy (45%), and ChanVaaCompoundStrategy (30%) with institutional risk controls.
    cfsb_four_state_weight: float = 0.25
    cfsb_three_type_weight: float = 0.45
    cfsb_vaa_weight: float = 0.30
    cfsb_max_single_position: float = 0.20
    cfsb_min_weight_change: float = 0.05
    cfsb_dd_reduce_thresh: float = 0.10
    cfsb_dd_defensive_thresh: float = 0.15
    cfsb_dd_stop_thresh: float = 0.20
    cfsb_tier1_cooldown_bars: int = 15       # bars in Tier 1/2 drawdown before auto-healing HWM to current NAV
    cfsb_dynamic_cash_deployment: bool = True
    cfsb_breadth_lookback: int = 50
    cfsb_breadth_bull_thresh: float = 0.30
    cfsb_thrust_lookback: int = 10
    cfsb_thrust_thresh: float = 0.60
    cfsb_target_bull_exposure: float = 0.80
    cfsb_bull_max_single_position: float = 0.20
    cfsb_enable_vol_targeting: bool = True
    cfsb_target_vol: float = 0.12
    cfsb_smooth_drawdown: bool = True
    cfsb_third_strategy_type: str = "four_state" # "four_state", "worldquant_alpha", "worldquant_mega_alpha"
    cfsb_wq_alpha_id: Optional[int] = None       # WorldQuant Alpha ID (1-101) when cfsb_third_strategy_type == "worldquant_alpha"
    cfsb_vol_model: str = "garman_klass"       # "garman_klass" or "close_to_close"
    cfsb_stop_mode: str = "atr_trailing"       # "atr_trailing", "fixed_pct", or "none"
    cfsb_stop_atr_mult: float = 4.5
    cfsb_adaptive_inertia: bool = True
    cfsb_entry_threshold: float = 0.05
    cfsb_asset_stop_cooldown_bars: int = 5
    cfsb_min_holding_bars: int = 2
    cfsb_min_entry_bars: int = 2
    cfsb_thrust_incumbent_bonus: float = 1.20
    # (2026-10-22 incident, Fix 7) Relative trim-side inertia hurdle: a SELL
    # trim must clear max(inertia_threshold, ratio * current_weight). Prevents
    # micro-trims from being emitted as real SELL orders.
    #
    # Derivation vs the position cap: `cfsb_max_single_position` is 0.20, so the
    # maximum incumbent weight any symbol can reach is ~0.20. A ratio of 0.25
    # yields a hurdle of only 0.25*0.20 = 0.05, exactly equal to the absolute
    # `cfsb_min_weight_change` (0.05) — i.e. a mathematical no-op (max(0.05, 0.05)
    # never raises the hurdle). 0.30 restores a real damper: at the 0.20 cap the
    # hurdle is 0.30*0.20 = 0.06 (> 0.05), and at the observed 600660 incumbent
    # weight w=0.18 the hurdle is 0.30*0.18 = 0.054, which filters the 0.0501
    # micro-trim that previously slipped through on the absolute 0.05 gate.
    cfsb_inertia_relative_ratio: float = 0.30

    # --- (LV18, 2026-11-12) Stage-1 Barroso volatility overlay (live execution only) ---
    # Wired in `scripts/run_live_strategy.py` (ticket build), NOT in the blend engine: the
    # factor is a CEILING on the equity budget, i.e.
    # `equity_budget = min(model_equity_sum, vol_scaling_factor)`. Declared here (and in
    # `strategies_config.json` under the same prefixed names) so the config entries round-trip
    # through `StrategyConfig.from_dict` instead of being silently dropped as "unknown key(s)"
    # -- AGENTS.md §7's `wq_alpha_id` lesson is about silently ignored/mis-resolved blend keys.
    # `cap` = ceiling (default); `off` = overlay disabled. Nothing here touches
    # `cfsb_enable_vol_targeting` / `cfsb_target_vol`, which remain the engine's own scaling.
    cfsb_portfolio_vol_overlay_enabled: bool = True
    cfsb_portfolio_vol_overlay_mode: str = "cap"
    # --- (PLAN C, 2026-11-12) forced de-risk of ALREADY-EXITING positions ---
    # When the ceiling above is BINDING and the post-lifecycle book is still more than 1pp over
    # it, flatten ONLY positions whose lifecycle state is `PENDING_EXIT` / `EXIT_CONFIRMING`
    # (largest contribution first) until the book is back inside the ceiling. Never touches
    # `HELD_ACTIVE`, never breaks China T+1, never trades a stale/absent price. Default ON
    # (user decision). Prefixed like the two keys above so it can never collide with a global
    # `StrategyConfig` field through `resolve_blend_param`'s bare-name fallback.
    cfsb_portfolio_vol_ceiling_force_exits: bool = True
    # --- (2026-11-16 owner decision, ablation arm B) WHICH volatility the ceiling measures ---
    # `stage1` (DEFAULT) = the status quo: Stage-1's cross-sectional MEDIAN of single-name vols
    # compared against a PORTFOLIO target (0.12) -- two different dimensions, so it binds on
    # 100% of trading days. `portfolio` = `sqrt(w'Cov w)` on the model's own target weights
    # (21d covariance, 252-annualised) against this strategy's regime target (0.24 when
    # breadth >= 0.60 else 0.12), i.e. the same dimension, applied as SCALING (`sum x factor`)
    # instead of a cap (`min(sum, factor)`).
    # Declared here (and pinned per-strategy in `strategies_config.json`) so the key round-trips
    # through `StrategyConfig.from_dict` instead of being dropped as "unknown". The default is
    # `stage1` ON PURPOSE: the offline ablation's verdict was INCONCLUSIVE (paired bootstrap CI
    # straddles 0), so no other strategy and no legacy dump changes behaviour. The runner
    # (`scripts/run_live_strategy.py::resolve_vol_ceiling_scope`) owns the real resolution
    # order (allowlist -> CLI -> this prefixed key -> `stage1`) and degrades an unknown
    # spelling to `stage1` with `fallback_reason` instead of raising here -- a typo must never
    # make the live config unconstructible, and it must never silently re-lever the book.
    cfsb_vol_ceiling_scope: str = "stage1"

    # --- Chan Crisis Shield Blend Strategy (chan_crisis_shield_blend) ---
    ccsb_three_type_weight: float = 0.45
    ccsb_vaa_weight: float = 0.35
    ccsb_shield_weight: float = 0.20
    ccsb_shield_alpha_id: int = 12           # WorldQuant Alpha#12 (Volume Shock Reversal)
    ccsb_shield_require_trend: bool = False
    ccsb_max_single_position: float = 0.20
    ccsb_min_weight_change: float = 0.05
    ccsb_dd_reduce_thresh: float = 0.10
    ccsb_dd_defensive_thresh: float = 0.15
    ccsb_dd_stop_thresh: float = 0.20
    ccsb_tier1_cooldown_bars: int = 15
    ccsb_dynamic_cash_deployment: bool = True
    ccsb_breadth_lookback: int = 50
    ccsb_breadth_bull_thresh: float = 0.30
    ccsb_thrust_lookback: int = 10
    ccsb_thrust_thresh: float = 0.60
    ccsb_target_bull_exposure: float = 0.80
    ccsb_bull_max_single_position: float = 0.20
    ccsb_enable_vol_targeting: bool = True
    ccsb_target_vol: float = 0.12
    ccsb_smooth_drawdown: bool = True
    ccsb_vol_model: str = "garman_klass"
    ccsb_stop_mode: str = "atr_trailing"
    ccsb_stop_atr_mult: float = 4.5
    ccsb_adaptive_inertia: bool = True
    ccsb_entry_threshold: float = 0.03
    ccsb_asset_stop_cooldown_bars: int = 5
    ccsb_min_holding_bars: int = 2
    ccsb_min_entry_bars: int = 2
    ccsb_thrust_incumbent_bonus: float = 1.20

    # --- Chan Four-State Shield Blend Strategy (chan_four_state_shield_blend) ---
    cfssb_three_type_weight: float = 0.35
    cfssb_vaa_weight: float = 0.25
    cfssb_four_state_weight: float = 0.20
    cfssb_shield_weight: float = 0.20
    cfssb_shield_alpha_id: int = 12          # WorldQuant Alpha#12 (Volume Shock Reversal)
    cfssb_shield_require_trend: bool = False
    cfssb_dynamic_regime_weights: bool = True
    cfssb_max_single_position: float = 0.20
    cfssb_min_weight_change: float = 0.05
    cfssb_dd_reduce_thresh: float = 0.10
    cfssb_dd_defensive_thresh: float = 0.15
    cfssb_dd_stop_thresh: float = 0.20
    cfssb_tier1_cooldown_bars: int = 15
    cfssb_dynamic_cash_deployment: bool = True
    cfssb_breadth_lookback: int = 50
    cfssb_breadth_bull_thresh: float = 0.30
    cfssb_thrust_lookback: int = 10
    cfssb_thrust_thresh: float = 0.60
    cfssb_target_bull_exposure: float = 0.80
    cfssb_bull_max_single_position: float = 0.20
    cfssb_enable_vol_targeting: bool = True
    cfssb_target_vol: float = 0.12
    cfssb_smooth_drawdown: bool = True
    cfssb_vol_model: str = "garman_klass"
    cfssb_stop_mode: str = "atr_trailing"
    cfssb_stop_atr_mult: float = 4.5
    cfssb_adaptive_inertia: bool = True
    cfssb_entry_threshold: float = 0.03
    cfssb_asset_stop_cooldown_bars: int = 5
    cfssb_min_holding_bars: int = 2
    cfssb_min_entry_bars: int = 2
    cfssb_thrust_incumbent_bonus: float = 1.20

    # --- Chan Dual Hybrid Alpha Blend Strategy (chan_dual_hybrid_blend) ---
    cdhb_three_type_weight: float = 0.45
    cdhb_vaa_weight: float = 0.35
    cdhb_alpha1_weight: float = 0.10
    cdhb_alpha2_weight: float = 0.10
    cdhb_alpha1_id: int = 53                 # WorldQuant Alpha#53 (Candle Wick Imbalance)
    cdhb_alpha2_id: int = 3                  # WorldQuant Alpha#3 (Volume-Price Rank Delta)
    cdhb_alpha1_require_trend: bool = False  # Pure alpha extraction
    cdhb_alpha2_require_trend: bool = False
    cdhb_max_single_position: float = 0.20
    cdhb_min_weight_change: float = 0.05
    cdhb_entry_threshold: float = 0.03
    cdhb_dd_reduce_thresh: float = 0.10
    cdhb_dd_defensive_thresh: float = 0.15
    cdhb_dd_stop_thresh: float = 0.20
    cdhb_tier1_cooldown_bars: int = 15
    cdhb_dynamic_cash_deployment: bool = True
    cdhb_breadth_lookback: int = 50
    cdhb_breadth_bull_thresh: float = 0.30
    cdhb_thrust_lookback: int = 10
    cdhb_thrust_thresh: float = 0.60
    cdhb_target_bull_exposure: float = 0.80
    cdhb_bull_max_single_position: float = 0.20
    cdhb_preemptive_thrust_deployment: bool = True
    cdhb_min_thrust_assets: int = 5
    cdhb_max_assets_per_sector: int = 2      # Max assets permitted per sector during thrust deployment
    cdhb_adaptive_sector_throttle: bool = False  # Expand sector limit to 2 for leading sectors when enabled
    cdhb_thrust_min_roc: float = 0.01        # Minimum 10-day ROC velocity hurdle
    cdhb_thrust_sizing_mode: str = "vol_adjusted"  # "vol_adjusted" or "equal_dollar"
    cdhb_require_asset_trend: bool = True    # Require P >= SMA50 and 20d slope >= 0 for entries
    cdhb_require_rs_rank: bool = True        # Require 60d relative strength >= median
    cdhb_confluence_sizing: bool = True      # Multi-signal conviction weighting (1.5x-2.0x)
    cdhb_elastic_drawdown_reset: bool = True # Instant reset of drawdown brake on confirmed thrust
    cdhb_asset_stop_cooldown_bars: int = 5   # Cooldown bars for an asset after hitting stop loss
    cdhb_enable_vol_targeting: bool = True
    cdhb_target_vol: float = 0.18
    cdhb_target_bull_vol: float = 0.24       # Expanded target vol during confirmed bull regimes
    cdhb_target_bear_vol: float = 0.12       # Tightened target vol during bear regimes
    cdhb_smooth_drawdown: bool = True
    cdhb_dynamic_regime_weights: bool = True # Dynamic regime-aware allocation (bull 50/20/30, bear 45/30/25, chop 45/25/30)
    cdhb_vol_model: str = "garman_klass"     # "garman_klass" or "close_to_close"
    cdhb_adaptive_inertia: bool = True       # Volatility-scaled asymmetric rebalancing bands
    cdhb_expand_alpha_sleeve: bool = True    # Expand 20% alpha sleeve to 4 alphas (#53, #3, #41, #101)
    cdhb_alpha3_id: int = 41                 # WorldQuant Alpha#41 (VWAP Geometric Trend Breakout)
    cdhb_alpha4_id: int = 101                # WorldQuant Alpha#101 (Intraday Price Efficiency)
    cdhb_stop_mode: str = "atr_trailing"     # "atr_trailing" (Chandelier Exit) or "fixed_pct" (-8%)
    cdhb_stop_atr_mult: float = 4.5          # Multiplier for ATR trailing stop
    cdhb_min_holding_bars: int = 2           # Minimum holding bars to suppress 1-day whipsaws (0 disables)
    cdhb_min_entry_bars: int = 2             # Consecutive signal bars required before entry confirmation (1 disables)
    cdhb_thrust_incumbent_bonus: float = 1.20 # Score multiplier for held assets during candidate selection

    # --- Universal Base Blend Strategy Configuration ---
    blend_max_single_position: float = 0.20
    blend_bull_max_single_position: float = 0.20
    blend_min_weight_change: float = 0.05
    blend_entry_threshold: float = 0.03
    blend_min_holding_bars: int = 2          # Minimum holding bars to suppress 1-day whipsaws (0 disables)
    blend_min_entry_bars: int = 2            # Consecutive signal bars required before entry confirmation (1 disables)
    blend_thrust_incumbent_bonus: float = 1.20 # Score multiplier for held assets during candidate selection
    blend_dd_reduce_thresh: float = 0.10
    blend_dd_defensive_thresh: float = 0.15
    blend_dd_stop_thresh: float = 0.20
    blend_tier1_cooldown_bars: int = 15
    blend_stop_cooldown_bars: int = 21
    blend_dynamic_cash_deployment: bool = True
    blend_breadth_lookback: int = 50
    blend_breadth_bull_thresh: float = 0.30
    blend_thrust_lookback: int = 10
    blend_thrust_thresh: float = 0.60
    blend_target_bull_exposure: float = 0.80
    blend_enable_vol_targeting: bool = True
    blend_target_vol: float = 0.12
    blend_target_bull_vol: float = 0.24
    blend_target_bear_vol: float = 0.12
    blend_smooth_drawdown: bool = True
    blend_vol_model: str = "garman_klass"     # "garman_klass" or "close_to_close"
    blend_adaptive_inertia: bool = True
    blend_stop_mode: str = "atr_trailing"     # "atr_trailing", "fixed_pct", or "none"
    blend_stop_atr_mult: float = 4.5
    blend_enable_adaptive_stop_atr: bool = True
    blend_enable_low_beta_inertia: bool = True
    blend_asset_stop_cooldown_bars: int = 5
    blend_preemptive_thrust_deployment: bool = True
    blend_min_thrust_assets: int = 5
    blend_max_assets_per_sector: int = 2
    blend_adaptive_sector_throttle: bool = False
    blend_thrust_min_roc: float = 0.01
    blend_thrust_sizing_mode: str = "vol_adjusted" # "vol_adjusted" or "equal_dollar"
    blend_sub_strategies: Optional[dict] = None

    # Blend Base Template 自适应与状态机通用参数
    blend_weighting_mode: str = "rolling_ic_ir"  # static, rolling_ic_ir, regime_adaptive, regime_ic_ir_hybrid
    blend_adaptive_lookback_days: int = 60      # 滚动性能视窗
    blend_adaptive_min_tstat: float = 2.0       # 显著性门槛 (HLZ t-stat)
    blend_adaptive_shrinkage: float = 0.20      # 贝叶斯向初始权重收缩系数
    blend_enable_orthogonalization: bool = True # Löwdin 对称正交化开关
    # (2026-10-22 incident) Regime hysteresis (Fix 4) + bucket renormalization
    # delta-clamp (Fix 3). Defaults are no-ops preserving legacy backtest parity.
    blend_enable_regime_hysteresis: bool = False
    blend_thrust_enter_thresh: float = 0.62
    blend_thrust_exit_thresh: float = 0.58
    blend_bucket_renorm_max_delta: Optional[float] = None

    # M4.2: delegate the blend inertia step to the position-policy kernel
    # (`common/position_policy.py::PortfolioSequencer`). Default `True` since
    # `BASE_VERSION 1.9.0` (2026-11-06): the kernel is cell-identical to the
    # pre-M4.2 `_step_asset_inertia` path -- including the NaN input class -- so
    # the default is now the kernel and the legacy path is the explicit opt-out
    # (`{"blend_use_policy_kernel": False}` in `params`). The M4.2 call site in
    # `pipeline/research/blend/blend_base.py::generate_weights` reads `params`
    # FIRST, then this attribute as the fallback.
    # Because this default IS the behavioural contract, flipping it without the
    # `BASE_VERSION` bump would let a `1.8.0` dump run a different engine than the
    # one it names (the 2026-11-02 "two version pairs" failure shape).
    # The name is PREFIXED (`blend_`) deliberately, and the call site never routes
    # it through `BaseBlendAllocationStrategy.resolve_param`: that helper's last
    # precedence step is a bare-name `getattr(cfg, name)`, so a bare name here
    # (`use_policy_kernel`) would silently leak this GLOBAL `StrategyConfig` field
    # into every blend strategy -- the exact shape of the 2026-10-21 incident, when
    # a bare `wq_alpha_id` fell through and swapped a deployed sub-strategy class
    # (`ChanFourStateExecutionStrategy` -> `WorldQuantAlphaStrategy(#101)`).
    blend_use_policy_kernel: bool = True

    # Blend Base Template aliases (unprefixed versions for convenience)
    weighting_mode: Optional[str] = None
    enable_orthogonalization: Optional[bool] = None
    enable_adaptive_stop_atr: Optional[bool] = None
    enable_low_beta_inertia: Optional[bool] = None
    max_assets_per_sector: Optional[int] = None

    # (2026-11-17 owner ruling) The six 5m FEATURE switches that used to live here
    # (`blend_enable_intraday_5m` / `blend_enable_5m_interval_nesting` /
    # `blend_intraday_upvol_thresh` / `blend_use_intraday_downside_vol` /
    # `blend_enable_5m_stop_filter` / `blend_intraday_cutoff_time` and their six
    # unprefixed aliases) are DELETED, not defaulted off: the Track-T ablation
    # (`docs/reports/china/ablation_intraday_5m_report.md`) found M1 bit-identical to
    # the M0 baseline and M2/M3/M4 degrading Sharpe 0.210 -> 0.135, ERS
    # `UNTRUSTED` (percentile 1.0%), and no deployed strategy ever enabled one
    # (0 occurrences in `strategies_config.json`, 0/58 `strategy_dumps`). The
    # blend-side read sites went with them. Do NOT reintroduce them as inert
    # `False` defaults -- a switch nobody may turn on is a false promise.

    # Which data provider serves the 5m BARS, independent of the run-level
    # `--data-provider` (which still owns every DAILY bar). Resolved through the blend
    # param chain (`<prefix>_intraday_5m_provider` -> `blend_intraday_5m_provider` ->
    # `intraday_5m_provider`), and used to build a SECOND provider instance that is
    # passed ONLY to `load_intraday_5m_universe`. This field is KEPT (2026-11-17) even
    # though the six 5m FEATURE switches above are gone: it routes 5m BARS for the
    # Stage-1 metrics and the ticket fields, which do not go through `blend_base.py`.
    #
    # WHY a separate knob exists (2026-11-13): the live strategy's 5m coverage is not
    # uniform across providers. Measured on the live cache, the 20 traded EQUITIES hold
    # 5m bars only under `BaoStockDataProvider` (2,256 rows each), while the 7 INDICES
    # hold 5m bars only under `FuyaoDataProvider` / `EastMoneyDataProvider` (BaoStock
    # refuses index intraday queries outright). A run-level `--data-provider` therefore
    # cannot be right for both halves. Pinning `baostock` here makes the equities come
    # from BaoStock's own cache rows (no fallback) and lets the indices arrive through
    # the recorded Fuyao fallback -- instead of relying on that fallback chain by
    # accident (see `_INTRADAY_5M_FALLBACK_PROVIDERS` in `common/intraday_features.py`
    # for the dead-spelling defect that had to be fixed for the indices to survive).
    #
    # `None` (default) keeps today's behaviour EXACTLY: derive the 5m provider from the
    # run-level provider and let the loader's fallback chain decide per symbol. Short
    # station names (`baostock`, `fuyao`, ...) are the canonical spellings accepted by
    # `common.data.get_data_provider`; a class name is accepted too (the loader
    # canonicalises both when it builds cache keys).
    intraday_5m_provider: Optional[str] = None

    # --- Price Action Breakout & Retest Strategy (docs/chan_similar_trading.md Strategy 1) ---
    pabr_box_window: int = 20                # consolidation box length (~4 weeks)
    pabr_max_box_range_pct: float = 0.15     # max box range (high - low) / low
    pabr_vol_contraction_ratio: float = 0.90 # box volume / baseline volume ratio
    pabr_breakout_vol_mult: float = 1.25     # volume expansion threshold on breakout
    pabr_retest_max_bars: int = 10           # max bars allowed for retest
    pabr_retest_tolerance: float = 0.03      # retest proximity tolerance to box high
    pabr_stop_loss_pct: float = 0.06         # max protective stop loss
    pabr_take_profit_mult: float = 1.5       # profit target multiple of box height
    pabr_max_holding_days: int = 60          # time stop
    pabr_position_size_pct: float = 1.0      # single position allocation size

    # --- Volume Profile POC Migration Strategy (docs/chan_similar_trading.md Strategy 2) ---
    vp_lookback: int = 60                    # rolling volume profile window (~3 months)
    vp_n_bins: int = 30                      # number of price bins for profile
    vp_value_area_pct: float = 0.70          # standard value area coverage
    vp_poc_step_lookback: int = 20           # step lookback for staircase check (~1 month)
    vp_min_step_pct: float = 0.015           # minimum upward step in POC
    vp_dip_tolerance: float = 0.03           # tolerance for dip to POC / VAL
    vp_max_divergence_pct: float = 0.18      # profit taking divergence from POC
    vp_poc_collapse_pct: float = 0.04        # exit trigger if POC drops
    vp_stop_loss_pct: float = 0.06           # stop loss below entry/VAL
    vp_max_holding_days: int = 60            # time stop
    vp_position_size_pct: float = 1.0        # single position allocation size

    # --- Modified Elliott Wave 3 Fibonacci Strategy (docs/chan_similar_trading.md Strategy 3) ---
    w3_pivot_window: int = 5                 # local pivot extrema search window
    w3_min_wave1_pct: float = 0.08           # minimum Wave 1 impulse gain
    w3_fibo_min_retrace: float = 0.45        # Wave 2 golden pocket min retracement
    w3_fibo_max_retrace: float = 0.65        # Wave 2 golden pocket max retracement
    w3_vol_contraction_ratio: float = 0.70   # Wave 2 volume dry-up ratio vs Wave 1
    w3_fibo_extension: float = 1.618         # Wave 3 profit target extension
    w3_stop_buffer_pct: float = 0.02         # buffer below Wave 2 trough
    w3_stop_loss_pct: float = 0.06           # maximum protective stop loss
    w3_max_holding_days: int = 65            # time stop
    w3_position_size_pct: float = 1.0        # single position allocation size

    # --- WorldQuant 101 Formulaic Alpha Strategy ---
    wq_alpha_id: int = 101                   # 1 to 101
    wq_rebalance_freq_days: int = 21         # Rebalance frequency (days)
    wq_top_k: int = 3                        # Top K assets by alpha score
    wq_weighting_mode: str = "equal"         # "equal", "alpha_rank", "inverse_vol"
    wq_require_trend_filter: bool = True     # Require Close > 200d SMA
    wq_trend_ma_period: int = 200            # Trend MA filter lookback
    wq_smoothing_days: int = 1               # Decay linear smoothing on raw scores
    wq_min_weight_change: float = 0.02       # Minimum target weight change threshold (inertia)
    wq_ensemble_alphas: List[int] = field(default_factory=lambda: [6, 12, 41, 53, 101, 38])

    # --- GTJA 191 Microstructure Alpha Strategy ---
    gtja_alpha_id: int = 16                     # 1 to 191 / 'ofi'
    gtja_rebalance_freq_days: int = 5           # Rebalance frequency (days)
    gtja_top_k: int = 3                         # Top K assets by alpha score
    gtja_weighting_mode: str = "equal"          # "equal", "rank", "inv_vol"
    gtja_require_trend_filter: bool = True      # Require Close > 200d SMA
    gtja_trend_ma_period: int = 200             # Trend MA filter lookback
    gtja_smoothing_days: int = 1                # Smoothing on raw scores
    gtja_min_weight_change: float = 0.03        # Minimum target weight change threshold (inertia)

    # --- Multi-Theory Quantitative Synthesis & Structural Factor Parameters ---
    chan_vp_lookback: int = 60
    chan_vp_n_bins: int = 30
    chan_vp_val_pct: float = 0.70
    chan_vp_min_consolidation_density: float = 0.45
    chan_vp_min_gap_bars: int = 4
    chan_vp_min_strokes: int = 3
    chan_vp_stop_loss_pct: float = 0.06
    chan_vp_max_holding_days: int = 60
    chan_vp_position_size_pct: float = 1.0

    wyckoff_spring_max_penetration: float = 0.04
    wyckoff_spring_min_penetration: float = 0.005
    # Task C5.1: 1.5 -> 0.8 (interim reachability default). extremum_curvature
    # z-scores its window before the quadratic fit, so on a full window=5 fit
    # |kappa| <= 2*sqrt(5/14) ~= 1.1952 -- a 1.5 gate is structurally
    # unreachable and made every curvature-gated branch untradeable. 0.8 is NOT
    # a walkforward-optimised threshold; that calibration is a separate task.
    wyckoff_spring_min_curvature: float = 0.8
    wyckoff_spring_min_rel_vol: float = 1.0
    wyckoff_spring_stop_buffer_pct: float = 0.005
    wyckoff_spring_max_holding_days: int = 30
    wyckoff_spring_position_size_pct: float = 1.0

    # Backward-compatible single-strategy enhancement flags (default False).
    # NOTE (C6.3): chan_mrd_entry_mode, declared with the MRD block above, is
    # NOT in this group and does NOT default to False -- it is a string mode
    # defaulting to "raw_b1".
    chan_b3_enable_vp_filter: bool = False
    regime_enable_fractal_curvature: bool = False

    # Modular Blend base enhancement flags -- Track C anchors 1-5.
    # Per-anchor defaults are NOT uniform, so do not summarise this block as
    # "all new parameters default False" (two plan docs did, out of date until
    # the 2026-10-29 C6.3 doc correction):
    #   anchors 1/2 (blend_enable_structural_regime / blend_enable_cyq_quality_gate)
    #     -> True, solidified for production in BaseBlendAllocationStrategy
    #     BASE_VERSION 1.4.0 (2026-10-21, see docs/version.md), pinned by
    #     test_blend_track_c.py::test_track_c_param_resolution. Reverting these
    #     to False would silently disable the fractal state-machine budget routing
    #     and anchor 2's CYQ winner-ratio veto in all six blend strategies.
    #   anchors 3/4/5 (vp_confluence_sizing / spring_fast_entry /
    #     structural_chandelier_stop) -> False, still opt-in.
    # blend_min_cyq_winner_ratio is anchor 2's threshold and stays at 0.20.
    blend_enable_structural_regime: bool = True          # anchor 1
    blend_enable_cyq_quality_gate: bool = True           # anchor 2
    blend_min_cyq_winner_ratio: float = 0.20             # anchor 2 threshold
    blend_enable_vp_confluence_sizing: bool = False      # anchor 3
    blend_enable_spring_fast_entry: bool = False         # anchor 4
    blend_enable_structural_chandelier_stop: bool = False  # anchor 5
    blend_enable_post_vol_alpha_tilt: bool = False       # AB4 post-vol bounded pure-formula alpha tilt
    blend_post_vol_alpha_tilt_gamma: float = 0.20        # AB4 tilt strength in [0.0, 0.5]

    # Modular Blend base enhancement aliases (unprefixed versions for convenience)
    enable_structural_regime: Optional[bool] = None
    enable_cyq_quality_gate: Optional[bool] = None
    min_cyq_winner_ratio: Optional[float] = None
    enable_vp_confluence_sizing: Optional[bool] = None
    enable_spring_fast_entry: Optional[bool] = None
    enable_structural_chandelier_stop: Optional[bool] = None

    # Backtester execution defaults
    initial_capital: float = 100_000.0
    commission_pct: float = 0.0005          # 5 bps
    slippage_pct: float = 0.0005            # 5 bps
    min_shares: int = 1
    market: Optional[str] = None             # Authoritative market identifier ('china', 'hk', 'us', or None)
    china_trading: bool = False              # Apply China A-share trading rules (T+1, price limits, stamp duty, 100-share lot)
    us_trading: bool = False                 # Apply US market rules (1-share lot, SEC sell fee, T+0 margin)
    hk_trading: bool = False                 # Apply HK market rules (board lot, 0.1085% dual-sided stamp/levies, T+0)
    chan_causal_signals: bool = True         # Strictly causal point-in-time signal generation for Chan strategies (default ON)

    # --- Track MS (MS7) Microstructure Alpha Composite Strategy ---
    ms7_rebalance_freq_days: int = 10
    ms7_lookback_days: int = 20
    ms7_mad_n: float = 3.0
    ms7_buy_band_pct: float = 0.25
    ms7_sell_band_pct: float = 0.50
    ms7_delta_score_sigma: float = 0.25
    ms7_risk_aversion: float = 2.0
    ms7_turnover_penalty_l1: float = 0.05
    ms7_impact_penalty_l15: float = 0.10
    ms7_single_stock_cap: float = 0.35
    ms7_cash_allowance: float = 0.20
    ms7_enable_lowdin_ortho: bool = True
    ms7_enable_ols_neutralize: bool = True

    def __post_init__(self):
        """Validates only the handful of fields used downstream as divisors,
        loop bounds, or array indices (`strategy.py`'s generate_weights
        methods) -- a bad value there currently produces a confusing
        ZeroDivisionError/IndexError deep in strategy execution rather than a
        clear error at config-construction time. Deliberately NOT exhaustive
        over all ~60 fields; enum-like string fields (e.g. `ensemble_mode`,
        `rsi_method`) are left unvalidated since their strategies already
        handle an unrecognized value with an explicit fallback/error."""
        if self.market is not None:
            from common.market_holidays import normalize_market
            norm_m = normalize_market(str(self.market))
            object.__setattr__(self, "market", norm_m)
            if self.china_trading and norm_m != "china":
                raise ValueError(f"StrategyConfig conflict: market={norm_m} but china_trading=True")
            if self.us_trading and norm_m != "us":
                raise ValueError(f"StrategyConfig conflict: market={norm_m} but us_trading=True")
            if self.hk_trading and norm_m != "hk":
                raise ValueError(f"StrategyConfig conflict: market={norm_m} but hk_trading=True")

        if sum([bool(self.china_trading), bool(self.us_trading), bool(self.hk_trading)]) > 1:
            raise ValueError("Only one of china_trading, us_trading, hk_trading may be enabled.")
        if self.chan_vaa_canary_mode not in {"auto", "in_universe", "external", "breadth"}:
            raise ValueError(
                f"StrategyConfig.chan_vaa_canary_mode must be one of {{'auto', 'in_universe', 'external', 'breadth'}}, "
                f"got {self.chan_vaa_canary_mode!r}"
            )
        if self.chan_vaa_external_canary_rule not in {"all", "majority"}:
            raise ValueError(
                f"StrategyConfig.chan_vaa_external_canary_rule must be one of {{'all', 'majority'}}, "
                f"got {self.chan_vaa_external_canary_rule!r}"
            )
        if not (0.0 < self.chan_vaa_breadth_bull_thresh <= 1.0):
            raise ValueError(
                f"StrategyConfig.chan_vaa_breadth_bull_thresh must be in (0.0, 1.0], "
                f"got {self.chan_vaa_breadth_bull_thresh!r}"
            )
        if self.chan_vaa_bull_alloc_mode not in {"chan_unlock", "classic"}:
            raise ValueError(
                f"StrategyConfig.chan_vaa_bull_alloc_mode must be one of {{'chan_unlock', 'classic'}}, "
                f"got {self.chan_vaa_bull_alloc_mode!r}"
            )
        if self.rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.rebalance_freq_days must be > 0, got {self.rebalance_freq_days}")
        if self.top_k <= 0:
            raise ValueError(f"StrategyConfig.top_k must be > 0, got {self.top_k}")
        if self.commission_pct < 0:
            raise ValueError(f"StrategyConfig.commission_pct must be >= 0, got {self.commission_pct}")
        if self.slippage_pct < 0:
            raise ValueError(f"StrategyConfig.slippage_pct must be >= 0, got {self.slippage_pct}")
        if self.initial_capital <= 0:
            raise ValueError(f"StrategyConfig.initial_capital must be > 0, got {self.initial_capital}")
        if self.ms7_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.ms7_rebalance_freq_days must be > 0, got {self.ms7_rebalance_freq_days}")
        if self.ms7_lookback_days < 5:
            raise ValueError(f"StrategyConfig.ms7_lookback_days must be >= 5, got {self.ms7_lookback_days}")
        if self.ms7_mad_n <= 0.0:
            raise ValueError(f"StrategyConfig.ms7_mad_n must be > 0, got {self.ms7_mad_n}")
        if not (0.0 < self.ms7_buy_band_pct < self.ms7_sell_band_pct <= 1.0):
            raise ValueError(
                f"StrategyConfig requires 0 < ms7_buy_band_pct ({self.ms7_buy_band_pct}) "
                f"< ms7_sell_band_pct ({self.ms7_sell_band_pct}) <= 1"
            )
        if self.ms7_delta_score_sigma < 0.0:
            raise ValueError(f"StrategyConfig.ms7_delta_score_sigma must be >= 0, got {self.ms7_delta_score_sigma}")
        if self.ms7_risk_aversion <= 0.0:
            raise ValueError(f"StrategyConfig.ms7_risk_aversion must be > 0, got {self.ms7_risk_aversion}")
        if self.ms7_turnover_penalty_l1 < 0.0:
            raise ValueError(f"StrategyConfig.ms7_turnover_penalty_l1 must be >= 0, got {self.ms7_turnover_penalty_l1}")
        if self.ms7_impact_penalty_l15 < 0.0:
            raise ValueError(f"StrategyConfig.ms7_impact_penalty_l15 must be >= 0, got {self.ms7_impact_penalty_l15}")
        if not (0.0 < self.ms7_single_stock_cap <= 1.0):
            raise ValueError(f"StrategyConfig.ms7_single_stock_cap must be in (0, 1], got {self.ms7_single_stock_cap}")
        if not (0.0 <= self.ms7_cash_allowance < 1.0):
            raise ValueError(f"StrategyConfig.ms7_cash_allowance must be in [0, 1), got {self.ms7_cash_allowance}")
        if not isinstance(self.min_shares, int) or self.min_shares < 1:
            raise ValueError(f"StrategyConfig.min_shares must be an integer >= 1, got {self.min_shares!r}")
        if not isinstance(self.china_trading, bool):
            raise ValueError(f"StrategyConfig.china_trading must be a boolean, got {self.china_trading!r}")
        if not isinstance(self.us_trading, bool):
            raise ValueError(f"StrategyConfig.us_trading must be a boolean, got {self.us_trading!r}")
        if not isinstance(self.hk_trading, bool):
            raise ValueError(f"StrategyConfig.hk_trading must be a boolean, got {self.hk_trading!r}")
        if not isinstance(self.chan_causal_signals, bool):
            raise ValueError(f"StrategyConfig.chan_causal_signals must be a boolean, got {self.chan_causal_signals!r}")
        if not self.cash_proxy or not isinstance(self.cash_proxy, str):
            raise ValueError(f"StrategyConfig.cash_proxy must be a non-empty string, got {self.cash_proxy!r}")
        if not isinstance(self.risky_universe, list):
            raise ValueError(f"StrategyConfig.risky_universe must be a list, got {type(self.risky_universe).__name__}")
        if self.chan_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chan_min_gap_bars must be > 0, got {self.chan_min_gap_bars}")
        if self.chan_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chan_min_strokes must be >= 3, got {self.chan_min_strokes}")
        if self.chan3_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chan3_min_gap_bars must be > 0, got {self.chan3_min_gap_bars}")
        if self.chan3_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chan3_min_strokes must be >= 3, got {self.chan3_min_strokes}")
        if self.chanm_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chanm_min_gap_bars must be > 0, got {self.chanm_min_gap_bars}")
        if self.chanm_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chanm_min_strokes must be >= 3, got {self.chanm_min_strokes}")
        if self.chan_mtf_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chan_mtf_min_gap_bars must be > 0, got {self.chan_mtf_min_gap_bars}")
        if self.chan_mtf_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chan_mtf_min_strokes must be >= 3, got {self.chan_mtf_min_strokes}")
        if self.chan_b3_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chan_b3_min_gap_bars must be > 0, got {self.chan_b3_min_gap_bars}")
        if self.chan_b3_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chan_b3_min_strokes must be >= 3, got {self.chan_b3_min_strokes}")
        if self.chan_mrd_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chan_mrd_min_gap_bars must be > 0, got {self.chan_mrd_min_gap_bars}")
        if self.chan_mrd_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chan_mrd_min_strokes must be >= 3, got {self.chan_mrd_min_strokes}")
        if self.chan_comp_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chan_comp_min_gap_bars must be > 0, got {self.chan_comp_min_gap_bars}")
        if self.chan_comp_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chan_comp_min_strokes must be >= 3, got {self.chan_comp_min_strokes}")
        if self.pivot_osc_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.pivot_osc_min_gap_bars must be > 0, got {self.pivot_osc_min_gap_bars}")
        if self.pivot_osc_min_strokes < 3:
            raise ValueError(f"StrategyConfig.pivot_osc_min_strokes must be >= 3, got {self.pivot_osc_min_strokes}")
        if self.chan_mrd_confirm_window_bars <= 0:
            raise ValueError(f"StrategyConfig.chan_mrd_confirm_window_bars must be > 0, got {self.chan_mrd_confirm_window_bars}")
        if self.chan_mrd_trend_ma_period <= 0:
            raise ValueError(f"StrategyConfig.chan_mrd_trend_ma_period must be > 0, got {self.chan_mrd_trend_ma_period}")
        if self.fibo_top_k <= 0:
            raise ValueError(f"StrategyConfig.fibo_top_k must be > 0, got {self.fibo_top_k}")
        if not (0 <= self.fibo_min_tier <= 8):
            raise ValueError(f"StrategyConfig.fibo_min_tier must be in [0, 8], got {self.fibo_min_tier}")
        if self.fibo_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.fibo_rebalance_freq_days must be > 0, got {self.fibo_rebalance_freq_days}")
        if self.chanm_adv_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chanm_adv_min_gap_bars must be > 0, got {self.chanm_adv_min_gap_bars}")
        if self.chanm_adv_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chanm_adv_min_strokes must be >= 3, got {self.chanm_adv_min_strokes}")
        if self.chan_fse_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chan_fse_min_gap_bars must be > 0, got {self.chan_fse_min_gap_bars}")
        if self.chan_fse_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chan_fse_min_strokes must be >= 3, got {self.chan_fse_min_strokes}")
        if self.chan_fse_min_hold_bars < 0:
            raise ValueError(f"StrategyConfig.chan_fse_min_hold_bars must be >= 0, got {self.chan_fse_min_hold_bars}")
        if self.chan_fse_zg_tolerance_pct < 0.0:
            raise ValueError(f"StrategyConfig.chan_fse_zg_tolerance_pct must be >= 0, got {self.chan_fse_zg_tolerance_pct}")
        if self.chan_fse_cons_timeout_bars < 0:
            raise ValueError(f"StrategyConfig.chan_fse_cons_timeout_bars must be >= 0, got {self.chan_fse_cons_timeout_bars}")
        if self.chan_fse_stop_evaluation_mode not in ("close", "low"):
            raise ValueError(f"StrategyConfig.chan_fse_stop_evaluation_mode must be 'close' or 'low', got {self.chan_fse_stop_evaluation_mode}")
        if self.chan_fse_b1_buffer_pct < 0.0:
            raise ValueError(f"StrategyConfig.chan_fse_b1_buffer_pct must be >= 0, got {self.chan_fse_b1_buffer_pct}")
        if self.chan_fse_cooldown_bars < 0:
            raise ValueError(f"StrategyConfig.chan_fse_cooldown_bars must be >= 0, got {self.chan_fse_cooldown_bars}")
        if not (0.0 <= self.chan_fse_breadth_bull_thresh <= 1.0):
            raise ValueError(f"StrategyConfig.chan_fse_breadth_bull_thresh must be between 0 and 1, got {self.chan_fse_breadth_bull_thresh}")
        if self.chan_fse_min_entry_bars < 1:
            raise ValueError(f"StrategyConfig.chan_fse_min_entry_bars must be >= 1, got {self.chan_fse_min_entry_bars}")
        if self.chan_vaa_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.chan_vaa_rebalance_freq_days must be > 0, got {self.chan_vaa_rebalance_freq_days}")
        if self.bb_period <= 0:
            raise ValueError(f"StrategyConfig.bb_period must be > 0, got {self.bb_period}")
        if self.bb_squeeze_lookback <= 0:
            raise ValueError(f"StrategyConfig.bb_squeeze_lookback must be > 0, got {self.bb_squeeze_lookback}")
        if not (0.0 <= self.bb_squeeze_quantile <= 1.0):
            raise ValueError(f"StrategyConfig.bb_squeeze_quantile must be between 0 and 1, got {self.bb_squeeze_quantile}")
        if self.bb_trend_ma_period <= 0:
            raise ValueError(f"StrategyConfig.bb_trend_ma_period must be > 0, got {self.bb_trend_ma_period}")
        if self.bb_rsi_period <= 0:
            raise ValueError(f"StrategyConfig.bb_rsi_period must be > 0, got {self.bb_rsi_period}")
        if self.haa_top_k <= 0:
            raise ValueError(f"StrategyConfig.haa_top_k must be > 0, got {self.haa_top_k}")
        if self.haa_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.haa_rebalance_freq_days must be > 0, got {self.haa_rebalance_freq_days}")
        if self.daa_top_k <= 0:
            raise ValueError(f"StrategyConfig.daa_top_k must be > 0, got {self.daa_top_k}")
        if self.daa_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.daa_rebalance_freq_days must be > 0, got {self.daa_rebalance_freq_days}")
        if self.resmom_lookback_days <= 0:
            raise ValueError(f"StrategyConfig.resmom_lookback_days must be > 0, got {self.resmom_lookback_days}")
        if self.resmom_skip_days < 0:
            raise ValueError(f"StrategyConfig.resmom_skip_days must be >= 0, got {self.resmom_skip_days}")
        if self.resmom_lookback_days <= self.resmom_skip_days:
            raise ValueError(f"StrategyConfig.resmom_lookback_days ({self.resmom_lookback_days}) must be > resmom_skip_days ({self.resmom_skip_days})")
        if self.resmom_top_k <= 0:
            raise ValueError(f"StrategyConfig.resmom_top_k must be > 0, got {self.resmom_top_k}")
        if self.resmom_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.resmom_rebalance_freq_days must be > 0, got {self.resmom_rebalance_freq_days}")
        if self.regime_compound_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.regime_compound_rebalance_freq_days must be > 0, got {self.regime_compound_rebalance_freq_days}")
        if self.regime_compound_lookback_days <= 0:
            raise ValueError(f"StrategyConfig.regime_compound_lookback_days must be > 0, got {self.regime_compound_lookback_days}")
        if not (0.0 <= self.regime_compound_breadth_bear_thresh <= self.regime_compound_breadth_bull_thresh <= self.regime_compound_breadth_mom_thresh <= 1.0):
            raise ValueError(
                f"StrategyConfig: breadth thresholds must satisfy 0 <= bear ({self.regime_compound_breadth_bear_thresh}) "
                f"<= bull ({self.regime_compound_breadth_bull_thresh}) <= mom ({self.regime_compound_breadth_mom_thresh}) <= 1"
            )
        if self.regime_compound_mode not in ("discrete_winner", "smooth_blend", "risk_budgeted"):
            raise ValueError(f"StrategyConfig.regime_compound_mode must be 'discrete_winner', 'smooth_blend', or 'risk_budgeted', got {self.regime_compound_mode}")
        if self.afe_fast_roc_days <= 0:
            raise ValueError(f"StrategyConfig.afe_fast_roc_days must be > 0, got {self.afe_fast_roc_days}")
        if self.afe_slow_roc_days <= 0:
            raise ValueError(f"StrategyConfig.afe_slow_roc_days must be > 0, got {self.afe_slow_roc_days}")
        if self.afe_fast_roc_days >= self.afe_slow_roc_days:
            raise ValueError(f"StrategyConfig: afe_fast_roc_days ({self.afe_fast_roc_days}) must be < afe_slow_roc_days ({self.afe_slow_roc_days})")
        if self.afe_top_k <= 0:
            raise ValueError(f"StrategyConfig.afe_top_k must be > 0, got {self.afe_top_k}")
        if self.afe_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.afe_rebalance_freq_days must be > 0, got {self.afe_rebalance_freq_days}")
        if not (0.0 < self.afe_breadth_thrust_thresh <= 1.0):
            raise ValueError(f"StrategyConfig.afe_breadth_thrust_thresh must be between 0 and 1, got {self.afe_breadth_thrust_thresh}")
        if self.afe_target_vol <= 0:
            raise ValueError(f"StrategyConfig.afe_target_vol must be > 0, got {self.afe_target_vol}")
        if self.regime_compound_target_vol <= 0:
            raise ValueError(f"StrategyConfig.regime_compound_target_vol must be > 0, got {self.regime_compound_target_vol}")
        if self.ms_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.ms_rebalance_freq_days must be > 0, got {self.ms_rebalance_freq_days}")
        if self.ms_lookback_days <= 0:
            raise ValueError(f"StrategyConfig.ms_lookback_days must be > 0, got {self.ms_lookback_days}")
        valid_presets = {"core_satellite", "alpha_leaders", "all_regime", "alpha_worldquant", "all_regime_worldquant"}
        if self.ms_pod_preset not in valid_presets:
            raise ValueError(f"StrategyConfig.ms_pod_preset must be one of {sorted(valid_presets)}, got {self.ms_pod_preset!r}")
        valid_exec_modes = {"pod_native_sparse", "periodic_sync"}
        if self.ms_execution_mode not in valid_exec_modes:
            raise ValueError(f"StrategyConfig.ms_execution_mode must be one of {sorted(valid_exec_modes)}, got {self.ms_execution_mode!r}")
        if self.ms_drawdown_recovery_days <= 0:
            raise ValueError(f"StrategyConfig.ms_drawdown_recovery_days must be > 0, got {self.ms_drawdown_recovery_days}")
        if not (0.0 < self.ms_pod_max_drawdown_limit < 1.0):
            raise ValueError(f"StrategyConfig.ms_pod_max_drawdown_limit must be between 0 and 1, got {self.ms_pod_max_drawdown_limit}")
        if not (0.0 < self.ms_min_pod_budget <= self.ms_max_pod_budget <= 1.0):
            raise ValueError(f"StrategyConfig: ms_min_pod_budget ({self.ms_min_pod_budget}) must be <= ms_max_pod_budget ({self.ms_max_pod_budget}) and > 0")
        if not (0.0 < self.ms_budget_smoothing_alpha <= 1.0):
            raise ValueError(f"StrategyConfig.ms_budget_smoothing_alpha must be between 0 and 1, got {self.ms_budget_smoothing_alpha}")
        if not (0.0 < self.ms_canary_breadth_thresh <= 1.0):
            raise ValueError(f"StrategyConfig.ms_canary_breadth_thresh must be between 0 and 1, got {self.ms_canary_breadth_thresh}")
        if not (0.0 <= self.crb_min_weight_change <= 1.0):
            raise ValueError(f"StrategyConfig.crb_min_weight_change must be between 0 and 1, got {self.crb_min_weight_change}")
        if not (0.0 < self.crb_target_bull_exposure <= 1.0):
            raise ValueError(f"StrategyConfig.crb_target_bull_exposure must be between 0 and 1, got {self.crb_target_bull_exposure}")
        if not (0.0 < self.crb_breadth_bull_thresh <= 1.0):
            raise ValueError(f"StrategyConfig.crb_breadth_bull_thresh must be between 0 and 1, got {self.crb_breadth_bull_thresh}")
        if self.crb_breadth_lookback <= 0:
            raise ValueError(f"StrategyConfig.crb_breadth_lookback must be > 0, got {self.crb_breadth_lookback}")
        if self.crb_thrust_lookback <= 0:
            raise ValueError(f"StrategyConfig.crb_thrust_lookback must be > 0, got {self.crb_thrust_lookback}")
        if not (0.0 < self.crb_thrust_thresh <= 1.0):
            raise ValueError(f"StrategyConfig.crb_thrust_thresh must be between 0 and 1, got {self.crb_thrust_thresh}")
        if not (0.0 < self.crb_bull_max_single_position <= 1.0):
            raise ValueError(f"StrategyConfig.crb_bull_max_single_position must be between 0 and 1, got {self.crb_bull_max_single_position}")
        if not (0.0 <= self.cfsb_min_weight_change <= 1.0):
            raise ValueError(f"StrategyConfig.cfsb_min_weight_change must be between 0 and 1, got {self.cfsb_min_weight_change}")
        if not (0.0 < self.cfsb_target_bull_exposure <= 1.0):
            raise ValueError(f"StrategyConfig.cfsb_target_bull_exposure must be between 0 and 1, got {self.cfsb_target_bull_exposure}")
        if not (0.0 < self.cfsb_breadth_bull_thresh <= 1.0):
            raise ValueError(f"StrategyConfig.cfsb_breadth_bull_thresh must be between 0 and 1, got {self.cfsb_breadth_bull_thresh}")
        if self.cfsb_breadth_lookback <= 0:
            raise ValueError(f"StrategyConfig.cfsb_breadth_lookback must be > 0, got {self.cfsb_breadth_lookback}")
        if self.cfsb_thrust_lookback <= 0:
            raise ValueError(f"StrategyConfig.cfsb_thrust_lookback must be > 0, got {self.cfsb_thrust_lookback}")
        if not (0.0 < self.cfsb_thrust_thresh <= 1.0):
            raise ValueError(f"StrategyConfig.cfsb_thrust_thresh must be between 0 and 1, got {self.cfsb_thrust_thresh}")
        if not (0.0 < self.cfsb_bull_max_single_position <= 1.0):
            raise ValueError(f"StrategyConfig.cfsb_bull_max_single_position must be between 0 and 1, got {self.cfsb_bull_max_single_position}")
        if self.crb_target_vol <= 0.0:
            raise ValueError(f"StrategyConfig.crb_target_vol must be > 0, got {self.crb_target_vol}")
        if self.cfsb_target_vol <= 0.0:
            raise ValueError(f"StrategyConfig.cfsb_target_vol must be > 0, got {self.cfsb_target_vol}")
        if str(self.cfsb_portfolio_vol_overlay_mode).strip().lower() not in ("cap", "off"):
            raise ValueError(
                "StrategyConfig.cfsb_portfolio_vol_overlay_mode must be 'cap' or 'off', got "
                f"{self.cfsb_portfolio_vol_overlay_mode!r}"
            )
        if self.crb_tier1_cooldown_bars <= 0:
            raise ValueError(f"StrategyConfig.crb_tier1_cooldown_bars must be > 0, got {self.crb_tier1_cooldown_bars}")
        if self.cfsb_tier1_cooldown_bars <= 0:
            raise ValueError(f"StrategyConfig.cfsb_tier1_cooldown_bars must be > 0, got {self.cfsb_tier1_cooldown_bars}")
        if self.chan_fse_adx_threshold <= 0:
            raise ValueError(f"StrategyConfig.chan_fse_adx_threshold must be > 0, got {self.chan_fse_adx_threshold}")
        if self.chan_fse_adx_period <= 0:
            raise ValueError(f"StrategyConfig.chan_fse_adx_period must be > 0, got {self.chan_fse_adx_period}")
        if not (1 <= self.wq_alpha_id <= 101):
            raise ValueError(f"StrategyConfig.wq_alpha_id must be between 1 and 101, got {self.wq_alpha_id}")
        if self.wq_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.wq_rebalance_freq_days must be > 0, got {self.wq_rebalance_freq_days}")
        if self.wq_top_k <= 0:
            raise ValueError(f"StrategyConfig.wq_top_k must be > 0, got {self.wq_top_k}")
        if self.wq_trend_ma_period <= 0:
            raise ValueError(f"StrategyConfig.wq_trend_ma_period must be > 0, got {self.wq_trend_ma_period}")
        if self.wq_smoothing_days <= 0:
            raise ValueError(f"StrategyConfig.wq_smoothing_days must be > 0, got {self.wq_smoothing_days}")
        if not (0.0 <= self.wq_min_weight_change <= 1.0):
            raise ValueError(f"StrategyConfig.wq_min_weight_change must be between 0 and 1, got {self.wq_min_weight_change}")
        if not self.wq_ensemble_alphas or any(not (1 <= a <= 101) for a in self.wq_ensemble_alphas):
            raise ValueError(f"StrategyConfig.wq_ensemble_alphas must be a non-empty list of ints in [1, 101], got {self.wq_ensemble_alphas}")
        if self.gtja_rebalance_freq_days <= 0:
            raise ValueError(f"StrategyConfig.gtja_rebalance_freq_days must be > 0, got {self.gtja_rebalance_freq_days}")
        if self.gtja_top_k <= 0:
            raise ValueError(f"StrategyConfig.gtja_top_k must be > 0, got {self.gtja_top_k}")
        if self.gtja_trend_ma_period <= 0:
            raise ValueError(f"StrategyConfig.gtja_trend_ma_period must be > 0, got {self.gtja_trend_ma_period}")
        if self.gtja_smoothing_days <= 0:
            raise ValueError(f"StrategyConfig.gtja_smoothing_days must be > 0, got {self.gtja_smoothing_days}")
        if not (0.0 <= self.gtja_min_weight_change <= 1.0):
            raise ValueError(f"StrategyConfig.gtja_min_weight_change must be between 0 and 1, got {self.gtja_min_weight_change}")
        if self.gtja_weighting_mode not in ("equal", "rank", "inv_vol"):
            raise ValueError(f"StrategyConfig.gtja_weighting_mode must be one of 'equal', 'rank', 'inv_vol', got {self.gtja_weighting_mode}")
        if self.cdhb_max_assets_per_sector <= 0:
            raise ValueError(f"StrategyConfig.cdhb_max_assets_per_sector must be > 0, got {self.cdhb_max_assets_per_sector}")
        if not (0.0 <= self.cdhb_thrust_min_roc <= 0.20):
            raise ValueError(f"StrategyConfig.cdhb_thrust_min_roc must be between 0 and 0.20, got {self.cdhb_thrust_min_roc}")
        if self.cdhb_thrust_sizing_mode not in ("vol_adjusted", "equal_dollar"):
            raise ValueError(f"StrategyConfig.cdhb_thrust_sizing_mode must be 'vol_adjusted' or 'equal_dollar', got {self.cdhb_thrust_sizing_mode}")
        if self.cdhb_asset_stop_cooldown_bars < 0:
            raise ValueError(f"StrategyConfig.cdhb_asset_stop_cooldown_bars must be >= 0, got {self.cdhb_asset_stop_cooldown_bars}")
        if self.cdhb_vol_model not in ("garman_klass", "close_to_close"):
            raise ValueError(f"StrategyConfig.cdhb_vol_model must be 'garman_klass' or 'close_to_close', got {self.cdhb_vol_model}")
        if self.cdhb_stop_mode not in ("atr_trailing", "fixed_pct", "none"):
            raise ValueError(f"StrategyConfig.cdhb_stop_mode must be 'atr_trailing' or 'fixed_pct', got {self.cdhb_stop_mode}")
        if self.cdhb_stop_atr_mult <= 0.0:
            raise ValueError(f"StrategyConfig.cdhb_stop_atr_mult must be > 0, got {self.cdhb_stop_atr_mult}")
        if self.crb_vol_model not in ("garman_klass", "close_to_close"):
            raise ValueError(f"StrategyConfig.crb_vol_model must be 'garman_klass' or 'close_to_close', got {self.crb_vol_model}")
        if self.cfsb_vol_model not in ("garman_klass", "close_to_close"):
            raise ValueError(f"StrategyConfig.cfsb_vol_model must be 'garman_klass' or 'close_to_close', got {self.cfsb_vol_model}")
        if self.blend_vol_model not in ("garman_klass", "close_to_close"):
            raise ValueError(f"StrategyConfig.blend_vol_model must be 'garman_klass' or 'close_to_close', got {self.blend_vol_model}")
        if self.blend_stop_mode not in ("atr_trailing", "fixed_pct", "none"):
            raise ValueError(f"StrategyConfig.blend_stop_mode must be 'atr_trailing', 'fixed_pct', or 'none', got {self.blend_stop_mode}")

        # Synchronize blend aliases
        if self.weighting_mode is not None and self.weighting_mode != self.blend_weighting_mode:
            if self.blend_weighting_mode == "rolling_ic_ir":
                self.blend_weighting_mode = self.weighting_mode
            else:
                self.weighting_mode = self.blend_weighting_mode
        elif self.weighting_mode is None:
            self.weighting_mode = self.blend_weighting_mode

        if self.enable_orthogonalization is not None and self.enable_orthogonalization != self.blend_enable_orthogonalization:
            if self.blend_enable_orthogonalization is True:
                self.blend_enable_orthogonalization = self.enable_orthogonalization
            else:
                self.enable_orthogonalization = self.blend_enable_orthogonalization
        elif self.enable_orthogonalization is None:
            self.enable_orthogonalization = self.blend_enable_orthogonalization

        for alias, blend_attr in [
            ("enable_structural_regime", "blend_enable_structural_regime"),
            ("enable_cyq_quality_gate", "blend_enable_cyq_quality_gate"),
            ("min_cyq_winner_ratio", "blend_min_cyq_winner_ratio"),
            ("enable_vp_confluence_sizing", "blend_enable_vp_confluence_sizing"),
            ("enable_spring_fast_entry", "blend_enable_spring_fast_entry"),
            ("enable_structural_chandelier_stop", "blend_enable_structural_chandelier_stop"),
            ("enable_adaptive_stop_atr", "blend_enable_adaptive_stop_atr"),
            ("enable_low_beta_inertia", "blend_enable_low_beta_inertia"),
            ("max_assets_per_sector", "blend_max_assets_per_sector"),
        ]:
            val = getattr(self, alias, None)
            blend_val = getattr(self, blend_attr, None)
            if val is not None and val != blend_val:
                setattr(self, blend_attr, val)
            elif val is None and blend_val is not None:
                setattr(self, alias, blend_val)

        if self.blend_weighting_mode not in ("static", "rolling_ic_ir", "regime_adaptive", "regime_ic_ir_hybrid"):
            raise ValueError(f"StrategyConfig.blend_weighting_mode must be one of 'static', 'rolling_ic_ir', 'regime_adaptive', 'regime_ic_ir_hybrid', got {self.blend_weighting_mode}")
        if self.blend_adaptive_lookback_days <= 0:
            raise ValueError(f"StrategyConfig.blend_adaptive_lookback_days must be > 0, got {self.blend_adaptive_lookback_days}")
        if not (0.0 <= self.blend_adaptive_shrinkage <= 1.0):
            raise ValueError(f"StrategyConfig.blend_adaptive_shrinkage must be between 0 and 1, got {self.blend_adaptive_shrinkage}")
        if self.blend_max_assets_per_sector <= 0:
            raise ValueError(f"StrategyConfig.blend_max_assets_per_sector must be > 0, got {self.blend_max_assets_per_sector}")
        if not (0.0 <= float(self.blend_post_vol_alpha_tilt_gamma) <= 0.5):
            raise ValueError(
                f"StrategyConfig.blend_post_vol_alpha_tilt_gamma must be in [0.0, 0.5], got {self.blend_post_vol_alpha_tilt_gamma}"
            )

        for pfx in ("crb", "cfsb", "ccsb", "cfssb", "cdhb", "blend"):
            val = getattr(self, f"{pfx}_min_holding_bars", None)
            if val is not None and val < 0:
                raise ValueError(f"StrategyConfig.{pfx}_min_holding_bars must be >= 0, got {val}")
            entry_bars = getattr(self, f"{pfx}_min_entry_bars", None)
            if entry_bars is not None and entry_bars < 1:
                raise ValueError(f"StrategyConfig.{pfx}_min_entry_bars must be >= 1, got {entry_bars}")
            bonus = getattr(self, f"{pfx}_thrust_incumbent_bonus", None)
            if bonus is not None and bonus < 1.0:
                raise ValueError(f"StrategyConfig.{pfx}_thrust_incumbent_bonus must be >= 1.0, got {bonus}")

        valid_mrd_modes = {
            "raw_b1",
            "classic",
            "zero_axis",
            "failed_retest",
            "combined",
            "wyckoff_spring",
            "curvature_v_bottom",
            "spring_curvature_combined",
        }
        if self.chan_mrd_entry_mode not in valid_mrd_modes:
            raise ValueError(f"StrategyConfig.chan_mrd_entry_mode must be one of {sorted(valid_mrd_modes)}, got {self.chan_mrd_entry_mode!r}")

        if self.chan_vp_lookback <= 0:
            raise ValueError(f"StrategyConfig.chan_vp_lookback must be > 0, got {self.chan_vp_lookback}")
        if self.chan_vp_n_bins <= 0:
            raise ValueError(f"StrategyConfig.chan_vp_n_bins must be > 0, got {self.chan_vp_n_bins}")
        if not (0.0 < self.chan_vp_val_pct < 1.0):
            raise ValueError(f"StrategyConfig.chan_vp_val_pct must be between 0 and 1, got {self.chan_vp_val_pct}")
        if not (0.0 <= self.chan_vp_min_consolidation_density <= 1.0):
            raise ValueError(f"StrategyConfig.chan_vp_min_consolidation_density must be between 0 and 1, got {self.chan_vp_min_consolidation_density}")
        if self.chan_vp_min_gap_bars <= 0:
            raise ValueError(f"StrategyConfig.chan_vp_min_gap_bars must be > 0, got {self.chan_vp_min_gap_bars}")
        if self.chan_vp_min_strokes < 3:
            raise ValueError(f"StrategyConfig.chan_vp_min_strokes must be >= 3, got {self.chan_vp_min_strokes}")
        if self.chan_vp_stop_loss_pct <= 0.0:
            raise ValueError(f"StrategyConfig.chan_vp_stop_loss_pct must be > 0, got {self.chan_vp_stop_loss_pct}")
        if self.chan_vp_max_holding_days <= 0:
            raise ValueError(f"StrategyConfig.chan_vp_max_holding_days must be > 0, got {self.chan_vp_max_holding_days}")
        if self.chan_vp_position_size_pct <= 0.0:
            raise ValueError(f"StrategyConfig.chan_vp_position_size_pct must be > 0, got {self.chan_vp_position_size_pct}")

        if self.wyckoff_spring_max_penetration <= 0.0:
            raise ValueError(f"StrategyConfig.wyckoff_spring_max_penetration must be > 0, got {self.wyckoff_spring_max_penetration}")
        if self.wyckoff_spring_min_penetration < 0.0:
            raise ValueError(f"StrategyConfig.wyckoff_spring_min_penetration must be >= 0, got {self.wyckoff_spring_min_penetration}")
        if self.wyckoff_spring_min_penetration > self.wyckoff_spring_max_penetration:
            raise ValueError(
                f"StrategyConfig.wyckoff_spring_min_penetration ({self.wyckoff_spring_min_penetration}) "
                f"must be <= wyckoff_spring_max_penetration ({self.wyckoff_spring_max_penetration})"
            )
        if self.wyckoff_spring_min_curvature <= 0.0:
            raise ValueError(f"StrategyConfig.wyckoff_spring_min_curvature must be > 0, got {self.wyckoff_spring_min_curvature}")
        if self.wyckoff_spring_min_rel_vol < 0.0:
            raise ValueError(f"StrategyConfig.wyckoff_spring_min_rel_vol must be >= 0, got {self.wyckoff_spring_min_rel_vol}")
        if self.wyckoff_spring_stop_buffer_pct < 0.0:
            raise ValueError(f"StrategyConfig.wyckoff_spring_stop_buffer_pct must be >= 0, got {self.wyckoff_spring_stop_buffer_pct}")
        if self.wyckoff_spring_max_holding_days <= 0:
            raise ValueError(f"StrategyConfig.wyckoff_spring_max_holding_days must be > 0, got {self.wyckoff_spring_max_holding_days}")
        if self.wyckoff_spring_position_size_pct <= 0.0:
            raise ValueError(f"StrategyConfig.wyckoff_spring_position_size_pct must be > 0, got {self.wyckoff_spring_position_size_pct}")

        if not (0.0 <= self.blend_min_cyq_winner_ratio <= 1.0):
            raise ValueError(f"StrategyConfig.blend_min_cyq_winner_ratio must be between 0 and 1, got {self.blend_min_cyq_winner_ratio}")

    @classmethod
    def from_dict(cls, data: dict) -> "StrategyConfig":
        """Instantiates StrategyConfig from a dictionary, keeping only valid dataclass fields.
        Unknown keys are dropped (for forward-compatibility with newer config
        files) but a warning names them, rather than the previous total silence."""
        data_copy = dict(data)
        for alias, blend_attr in [
            ("weighting_mode", "blend_weighting_mode"),
            ("enable_orthogonalization", "blend_enable_orthogonalization"),
            ("enable_structural_regime", "blend_enable_structural_regime"),
            ("enable_cyq_quality_gate", "blend_enable_cyq_quality_gate"),
            ("min_cyq_winner_ratio", "blend_min_cyq_winner_ratio"),
            ("enable_vp_confluence_sizing", "blend_enable_vp_confluence_sizing"),
            ("enable_spring_fast_entry", "blend_enable_spring_fast_entry"),
            ("enable_structural_chandelier_stop", "blend_enable_structural_chandelier_stop"),
            ("enable_adaptive_stop_atr", "blend_enable_adaptive_stop_atr"),
            ("enable_low_beta_inertia", "blend_enable_low_beta_inertia"),
            ("max_assets_per_sector", "blend_max_assets_per_sector"),
        ]:
            if alias in data_copy and blend_attr not in data_copy:
                data_copy[blend_attr] = data_copy[alias]
            elif blend_attr in data_copy and alias not in data_copy:
                data_copy[alias] = data_copy[blend_attr]

        valid_fields = {f.name for f in fields(cls)}
        unknown_keys = set(data_copy.keys()) - valid_fields
        if unknown_keys:
            warnings.warn(f"StrategyConfig.from_dict: ignoring unknown key(s) {sorted(unknown_keys)}")
        filtered = {k: v for k, v in data_copy.items() if k in valid_fields}
        return cls(**filtered)


def load_strategies_config(json_path: Optional[str] = None) -> dict:
    """Loads the strategy configuration JSON file.
    Defaults to research_strategy/strategies_config.json if json_path is not specified.
    """
    if json_path is None:
        json_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "strategies_config.json")
    if not os.path.exists(json_path):
        raise FileNotFoundError(f"Strategy config file not found at '{json_path}'.")
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise ValueError(
            f"Strategy config file '{json_path}' must be a JSON object mapping strategy "
            f"keys to entry objects, got {type(data).__name__}."
        )
    for key, value in data.items():
        if not isinstance(value, dict):
            raise ValueError(
                f"strategies_config.json entry '{key}' must be a JSON object, got {type(value).__name__}."
            )
        unknown_factors = set(value.get("factors", [])) - set(FACTOR_CATEGORIES)
        if unknown_factors:
            warnings.warn(
                f"strategies_config.json entry '{key}': unrecognized factor tag(s) {sorted(unknown_factors)} "
                f"not in common.factor_taxonomy.FACTOR_CATEGORIES: {sorted(FACTOR_CATEGORIES)}"
            )

    return data

