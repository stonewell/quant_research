"""Offline tests for OnlineCausalCJM (ML8)."""

from __future__ import annotations

import os
import sys

import numpy as np
import pandas as pd

_ML_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(os.path.dirname(_ML_DIR))
for _p in (_REPO_ROOT, _ML_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from amine.regime_cjm import OnlineCausalCJM, filter_regime_probs


def _make_close_panel(n_dates: int = 120, n_syms: int = 6, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2022-01-03", periods=n_dates)
    cols = [f"S{i}" for i in range(n_syms)]
    rets = rng.normal(0.0, 0.012, size=(n_dates, n_syms))
    # Bull first half, Bear second half
    rets[: n_dates // 2] += 0.004
    rets[n_dates // 2 :] -= 0.005
    closes = 100.0 * np.exp(np.cumsum(rets, axis=0))
    return pd.DataFrame(closes, index=dates, columns=cols)


def test_cjm_probability_simplex_and_jump_penalty_smoothing():
    close = _make_close_panel(n_dates=120, n_syms=6, seed=17)
    p_low = filter_regime_probs(close, n_states=3, jump_penalty=0.5)
    p_high = filter_regime_probs(close, n_states=3, jump_penalty=10.0)

    assert p_low.shape == (120, 3)
    assert np.allclose(p_low.sum(axis=1), 1.0, atol=1e-12)
    assert np.allclose(p_high.sum(axis=1), 1.0, atol=1e-12)
    assert (p_low.to_numpy() >= 0.0).all() and (p_low.to_numpy() <= 1.0).all()

    # Higher jump_penalty yields smoother probability trajectories (lower L1 variation)
    tv_low = float(p_low.diff().abs().sum().sum())
    tv_high = float(p_high.diff().abs().sum().sum())
    assert tv_high < tv_low


def test_cjm_strict_causal_zero_leakage_under_future_tampering():
    close = _make_close_panel(n_dates=100, n_syms=5, seed=99)
    cutoff = 60
    fit_d = close.index[:40]

    p_orig = filter_regime_probs(close, n_states=3, jump_penalty=4.0, fit_dates=fit_d)

    # Tamper severely with future bars > cutoff
    close_tampered = close.copy()
    close_tampered.iloc[cutoff + 1 :] *= 3.5
    p_tamp = filter_regime_probs(
        close_tampered, n_states=3, jump_penalty=4.0, fit_dates=fit_d
    )

    max_diff = float((p_orig.iloc[: cutoff + 1] - p_tamp.iloc[: cutoff + 1]).abs().max().max())
    assert max_diff < 1e-12


def _make_v_bottom_panels(n_syms: int = 8, seed: int = 123):
    """Build synthetic bull -> sharp bear -> sharp V-bottom rebound close & volume panels."""
    rng = np.random.default_rng(seed)
    n_bull, n_bear, n_reb = 70, 35, 35
    n_total = n_bull + n_bear + n_reb
    dates = pd.bdate_range("2022-01-03", periods=n_total)
    cols = [f"S{i}" for i in range(n_syms)]

    rets = rng.normal(0.0, 0.008, size=(n_total, n_syms))
    rets[:n_bull] += 0.003
    rets[n_bull : n_bull + n_bear] -= 0.015
    rets[n_bull + n_bear :] += 0.020
    closes = 100.0 * np.exp(np.cumsum(rets, axis=0))
    vols = rng.uniform(1e6, 2e6, size=(n_total, n_syms))
    vols[n_bull + n_bear : n_bull + n_bear + 10] *= 2.5

    return (
        pd.DataFrame(closes, index=dates, columns=cols, dtype=float),
        pd.DataFrame(vols, index=dates, columns=cols, dtype=float),
        n_bull + n_bear,  # bottom index
    )


def test_ml10_asymmetric_cjm_faster_v_bottom_recovery():
    """Asymmetric jump_penalty_up < jump_penalty_down recovers faster from a V-bottom."""
    close, vol, bottom_idx = _make_v_bottom_panels()
    fit_d = close.index[:bottom_idx]

    p_sym = filter_regime_probs(
        close,
        n_states=3,
        jump_penalty=5.0,
        jump_penalty_up=5.0,
        jump_penalty_down=5.0,
        use_fast_slow_features=True,
        volume_panel=vol,
        fit_dates=fit_d,
    )
    p_asym = filter_regime_probs(
        close,
        n_states=3,
        jump_penalty=5.0,
        jump_penalty_up=1.5,
        jump_penalty_down=5.0,
        use_fast_slow_features=True,
        volume_panel=vol,
        fit_dates=fit_d,
    )

    # First day after bottom where defensive state_0 probability drops below 0.50
    def _recovery_lag(probs: pd.DataFrame) -> int:
        post = probs["state_0"].iloc[bottom_idx:].to_numpy(dtype=float)
        hits = np.flatnonzero(post < 0.50)
        return int(hits[0]) if len(hits) > 0 else len(post)

    lag_sym = _recovery_lag(p_sym)
    lag_asym = _recovery_lag(p_asym)
    assert lag_asym < lag_sym, f"Expected asymmetric lag ({lag_asym}) < symmetric lag ({lag_sym})"


def test_ml10_fast_slow_cjm_strict_causal_zero_leakage():
    """Fast-slow features + asymmetric CJM must have < 1e-12 pre-cutoff diff under 1.5x future tamper."""
    close, vol, _ = _make_v_bottom_panels(seed=77)
    cutoff = 85
    fit_d = close.index[:60]

    feats_orig = OnlineCausalCJM.extract_fast_slow_market_features(close, volume_panel=vol)
    p_orig = filter_regime_probs(
        close,
        n_states=3,
        jump_penalty=5.0,
        jump_penalty_up=1.5,
        jump_penalty_down=5.0,
        use_fast_slow_features=True,
        volume_panel=vol,
        fit_dates=fit_d,
    )

    close_tamp = close.copy()
    vol_tamp = vol.copy()
    close_tamp.iloc[cutoff + 1 :] *= 1.5
    vol_tamp.iloc[cutoff + 1 :] *= 1.5

    feats_tamp = OnlineCausalCJM.extract_fast_slow_market_features(close_tamp, volume_panel=vol_tamp)
    p_tamp = filter_regime_probs(
        close_tamp,
        n_states=3,
        jump_penalty=5.0,
        jump_penalty_up=1.5,
        jump_penalty_down=5.0,
        use_fast_slow_features=True,
        volume_panel=vol_tamp,
        fit_dates=fit_d,
    )

    feat_diff = float((feats_orig.iloc[: cutoff + 1] - feats_tamp.iloc[: cutoff + 1]).abs().max().max())
    prob_diff = float((p_orig.iloc[: cutoff + 1] - p_tamp.iloc[: cutoff + 1]).abs().max().max())
    assert feat_diff < 1e-12
    assert prob_diff < 1e-12


def test_ml10_cjm_defaults_bit_identical_to_legacy():
    """Default jump_penalty_up=None, jump_penalty_down=None, use_fast_slow_features=False matches legacy."""
    close = _make_close_panel(n_dates=110, n_syms=6, seed=31)
    fit_d = close.index[:50]

    p_default = filter_regime_probs(close, n_states=3, jump_penalty=5.0, fit_dates=fit_d)
    p_explicit = filter_regime_probs(
        close,
        n_states=3,
        jump_penalty=5.0,
        jump_penalty_up=None,
        jump_penalty_down=None,
        use_fast_slow_features=False,
        volume_panel=None,
        fit_dates=fit_d,
    )
    pd.testing.assert_frame_equal(p_default, p_explicit)
