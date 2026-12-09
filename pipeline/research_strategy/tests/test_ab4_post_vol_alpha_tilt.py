"""Offline tests for AB4 post-vol bounded pure-formula alpha tilt in BaseBlendAllocationStrategy."""

from __future__ import annotations

import sys
import numpy as np
import pandas as pd
import pytest

from common.testing import make_random_walk_df
from pipeline.research.blend.blend_base import _compute_post_vol_alpha_tilt_z
from pipeline.research.blend.chan_four_state_blend import ChanFourStateBlendStrategy
from pipeline.research_strategy.rs.config import StrategyConfig


@pytest.fixture(autouse=True)
def _synthetic_operator_cost_basis(monkeypatch):
    """Supply the `BASE_VERSION 3.0.0` mandatory stop anchor for held symbols.

    `entry_cost_basis` is now MANDATORY for a held symbol, so this module supplies a
    SYNTHETIC basis (each symbol's first close -- deterministic, so the AB4 ON/OFF
    bit-identity assertions compare the tilt switch and nothing else). The ENGINE IS
    NOT RELAXED: a held symbol with no basis still raises `ValueError`
    (pinned by `test_blend_entry_cost_basis.py`).
    """
    from pipeline.research.blend.blend_base import BaseBlendAllocationStrategy

    orig = BaseBlendAllocationStrategy.generate_weights

    def _wrapped(self, universe, params=None):
        p = dict(params or {})
        if not p.get("entry_cost_basis"):
            p["entry_cost_basis"] = {
                sym: float(df["Close"].dropna().iloc[0])
                for sym, df in (universe or {}).items()
                if df is not None and not df.empty and len(df["Close"].dropna())
            }
        return orig(self, universe, p)

    monkeypatch.setattr(BaseBlendAllocationStrategy, "generate_weights", _wrapped)


def _build_synthetic_blend_universe(seed: int = 42, n_days: int = 220) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    universe: dict[str, pd.DataFrame] = {}
    for idx, sym in enumerate(["600001.SH", "600002.SH", "600003.SH", "600004.SH", "600005.SH", "600006.SH"]):
        df = make_random_walk_df(n=n_days, seed=seed + idx, start="2024-01-02")
        # Ensure diverse positive volume so ADV20 differs across symbols
        df["Volume"] = (1_000_000.0 * (1.0 + 0.5 * idx)) * (1.0 + 0.1 * rng.standard_normal(n_days)).clip(min=0.2)
        universe[sym] = df
    cash_df = make_random_walk_df(n=n_days, seed=seed + 99, start="2024-01-02")
    cash_df["Close"] = 100.0 + np.arange(n_days) * 0.005
    cash_df["Open"] = cash_df["Close"]
    cash_df["High"] = cash_df["Close"] * 1.0005
    cash_df["Low"] = cash_df["Close"] * 0.9995
    universe["511880.SH"] = cash_df
    return universe


def test_ab4_no_lightgbm_import_and_config_validation():
    assert "lightgbm" not in sys.modules
    cfg = StrategyConfig()
    assert cfg.blend_enable_post_vol_alpha_tilt is False
    assert cfg.blend_post_vol_alpha_tilt_gamma == 0.20

    try:
        StrategyConfig(blend_post_vol_alpha_tilt_gamma=0.60)
        raise AssertionError("Expected ValueError for gamma > 0.5")
    except ValueError:
        pass

    try:
        StrategyConfig(blend_post_vol_alpha_tilt_gamma=-0.05)
        raise AssertionError("Expected ValueError for gamma < 0.0")
    except ValueError:
        pass


def test_ab4_default_off_and_gamma_zero_bitwise_identity():
    universe = _build_synthetic_blend_universe(seed=11)
    strat = ChanFourStateBlendStrategy()

    base_params = {
        "blend_weighting_mode": "regime_ic_ir_hybrid",
        "blend_cash_proxy": "511880.SH",
    }
    w_default = strat.generate_weights(universe, params=dict(base_params))
    w_off = strat.generate_weights(
        universe,
        params={**base_params, "blend_enable_post_vol_alpha_tilt": False, "blend_post_vol_alpha_tilt_gamma": 0.20},
    )
    w_gamma_zero = strat.generate_weights(
        universe,
        params={**base_params, "blend_enable_post_vol_alpha_tilt": True, "blend_post_vol_alpha_tilt_gamma": 0.0},
    )

    assert not w_default.empty
    assert float((w_default.fillna(0.0) - w_off.fillna(0.0)).abs().max().max()) == 0.0
    assert float((w_default.fillna(0.0) - w_gamma_zero.fillna(0.0)).abs().max().max()) == 0.0
    # Strict sparse contract: NaN mask identical
    assert w_default.isna().equals(w_off.isna())
    assert w_default.isna().equals(w_gamma_zero.isna())


def test_ab4_on_produces_discriminating_diff_and_respects_bounds():
    universe = _build_synthetic_blend_universe(seed=22)
    strat = ChanFourStateBlendStrategy()
    base_params = {
        "blend_weighting_mode": "regime_ic_ir_hybrid",
        "blend_cash_proxy": "511880.SH",
        "blend_max_single_weight": 0.30,
    }
    w_off = strat.generate_weights(
        universe,
        params={**base_params, "blend_enable_post_vol_alpha_tilt": False},
    )
    w_on = strat.generate_weights(
        universe,
        params={**base_params, "blend_enable_post_vol_alpha_tilt": True, "blend_post_vol_alpha_tilt_gamma": 0.20},
    )

    max_diff = float((w_on.fillna(0.0) - w_off.fillna(0.0)).abs().max().max())
    assert max_diff > 1e-4, f"Expected non-zero Rule 10 weight diff when ON, got {max_diff}"

    # Verify strict sparse contract, single-asset cap, and valid cash leg on rebalance rows
    reb_rows = w_on.dropna(how="all")
    assert len(reb_rows) > 0
    risky_cols = [c for c in w_on.columns if c != "511880.SH"]
    assert float(reb_rows[risky_cols].max().max()) <= 0.30 + 1e-9
    assert float(reb_rows.min().min()) >= -1e-12
    row_sums = reb_rows.sum(axis=1)
    assert ((row_sums >= 0.0) & (row_sums <= 1.0 + 1e-6)).all()
    assert "lightgbm" not in sys.modules


def test_ab4_causal_zero_future_leakage_probe():
    universe = _build_synthetic_blend_universe(seed=33, n_days=200)
    risky_symbols = [s for s in universe if s != "511880.SH"]
    master_index = universe[risky_symbols[0]].index
    cutoff_idx = 140

    z_orig = _compute_post_vol_alpha_tilt_z(universe, master_index, risky_symbols)

    # Perturb future bars strictly after cutoff_idx
    universe_perturbed = {}
    for sym, df in universe.items():
        df_p = df.copy()
        df_p.iloc[cutoff_idx + 1 :, df_p.columns.get_loc("Close")] *= 2.5
        df_p.iloc[cutoff_idx + 1 :, df_p.columns.get_loc("High")] *= 2.5
        if "Volume" in df_p.columns:
            df_p.iloc[cutoff_idx + 1 :, df_p.columns.get_loc("Volume")] *= 4.0
        universe_perturbed[sym] = df_p

    z_pert = _compute_post_vol_alpha_tilt_z(universe_perturbed, master_index, risky_symbols)
    prefix_diff = float((z_orig.iloc[: cutoff_idx + 1] - z_pert.iloc[: cutoff_idx + 1]).abs().max().max())
    assert prefix_diff < 1e-12, f"Future perturbation leaked into causal prefix: {prefix_diff}"


def test_ab4_formula_parity_with_ab1_ab2_reference():
    from common.alpha101_operators import cs_zscore

    universe = _build_synthetic_blend_universe(seed=55, n_days=280)
    risky_symbols = [s for s in universe if s != "511880.SH"]
    master_index = universe[risky_symbols[0]].index

    actual = _compute_post_vol_alpha_tilt_z(universe, master_index, risky_symbols)

    close = pd.DataFrame({s: universe[s]["Close"].reindex(master_index) for s in risky_symbols}, index=master_index, dtype=float)
    high = pd.DataFrame({s: universe[s]["High"].reindex(master_index) for s in risky_symbols}, index=master_index, dtype=float)
    vol = pd.DataFrame({s: universe[s]["Volume"].reindex(master_index) for s in risky_symbols}, index=master_index, dtype=float)

    adv20 = (vol * close).rolling(20, min_periods=5).mean().clip(lower=0.0)
    log_adv20 = np.log1p(adv20)
    ret = close.pct_change()
    std_10 = ret.rolling(10, min_periods=5).std(ddof=1)
    std_60 = ret.rolling(60, min_periods=20).std(ddof=1)
    vcp = std_10 / std_60.where(std_60 > 1e-12)
    high_240 = high.rolling(240, min_periods=20).max()
    dist_52w = close / high_240.where(high_240.abs() > 1e-12) - 1.0

    comp = -cs_zscore(log_adv20) + cs_zscore(vcp) + cs_zscore(dist_52w)
    ema_comp = comp.ewm(span=10, adjust=False, min_periods=1).mean()
    expected = cs_zscore(ema_comp).clip(lower=-2.0, upper=2.0).fillna(0.0)

    max_diff = float((actual - expected).abs().max().max())
    assert max_diff < 1e-12, f"AB4 formula diverged from AB1/AB2 reference: max_diff={max_diff}"
