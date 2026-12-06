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
