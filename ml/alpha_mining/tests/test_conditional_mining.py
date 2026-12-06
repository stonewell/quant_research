"""Offline tests for ML8 medium-horizon primitives and conditional CJM benchmark."""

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

from common.testing import make_ohlcv_from_closes

from amine.benchmark import ohlcv_dict_from_universe, run_conditional_cjm_benchmark
from amine.config import AlphaMiningConfig, CombinerConfig, GPConfig, PurgedCVConfig
from amine.fitness import check_episode_sign_consistency, evaluate_factor_fitness
from amine.gp import build_terminals
from amine.labels import build_forward_labels


def _make_synthetic_universe(n_dates: int = 220, n_syms: int = 8, seed: int = 42):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2021-01-04", periods=n_dates)
    universe = {}
    for i in range(n_syms):
        rets = rng.normal(0.0003, 0.015, size=n_dates)
        if i % 2 == 0:
            rets[: n_dates // 2] += 0.002
        else:
            rets[n_dates // 2 :] += 0.002
        closes = 100.0 * np.exp(np.cumsum(rets))
        df = make_ohlcv_from_closes(closes)
        df.index = dates
        universe[f"S{i}"] = df
    return universe


def test_medium_horizon_primitives_and_vol_normalized_labels():
    cfg = AlphaMiningConfig.medium_horizon(seed=42)
    assert cfg.holding_period == 20
    assert cfg.gp.windows == (10, 20, 40, 60, 120, 240)

    universe = _make_synthetic_universe(n_dates=120, n_syms=6, seed=11)
    ohlcv = ohlcv_dict_from_universe(universe)
    terms, _ = build_terminals(ohlcv, dimensionless_terminals_only=True)
    for name in ("info_discreteness", "dist_52w_high", "vcp_contraction"):
        assert name in terms
        assert np.isfinite(terms[name].iloc[65:].to_numpy(dtype=float)).sum() > 0

    lbl = build_forward_labels(
        ohlcv["close"],
        holding_period=10,
        exec_lag=1,
        mode="vol_normalized_sector_excess",
        sector_fallback="auto",
        drop_trailing_nan=False,
    )
    assert lbl.iloc[-11:].isna().all().all()
    assert np.isfinite(lbl.iloc[25:-11].to_numpy(dtype=float)).sum() > 0


def test_regime_weighted_fitness_and_episode_sign_consistency():
    rng = np.random.default_rng(73)
    dates = pd.bdate_range("2022-01-03", periods=60)
    cols = [f"S{i}" for i in range(6)]
    fac = pd.DataFrame(rng.normal(size=(60, 6)), index=dates, columns=cols)
    # Positive IC in first 30 days (regime A), negative in last 30 days (regime B)
    ret = fac.copy()
    ret.iloc[30:] = -fac.iloc[30:]

    w_a = pd.Series([1.0] * 30 + [0.0] * 30, index=dates)
    w_b = pd.Series([0.0] * 30 + [1.0] * 30, index=dates)
    res_a = evaluate_factor_fitness(fac, ret, node_count=4, regime_weights=w_a)
    res_b = evaluate_factor_fitness(fac, ret, node_count=4, regime_weights=w_b)
    assert res_a.mean_ic > 0.5
    assert res_b.mean_ic < -0.5

    # Episode consistency fails when 2/3 episodes don't match
    assert check_episode_sign_consistency(fac, ret, n_episodes=3, min_consistent=3) is False
    assert check_episode_sign_consistency(fac, fac, n_episodes=3, min_consistent=2) is True


def test_conditional_cjm_3arm_benchmark_offline():
    universe = _make_synthetic_universe(n_dates=200, n_syms=8, seed=101)
    cfg = AlphaMiningConfig.medium_horizon(
        seed=101,
        holding_period=5,
        rebalance_every=5,
        exit_rank_n=6,
        top_n=3,
        gp=GPConfig(
            population_size=12,
            n_generations=2,
            tournament_size=3,
            top_k=3,
            dimensionless_terminals_only=True,
            seed=101,
        ),
        cv=PurgedCVConfig(n_splits=2, embargo_days=3, min_train_dates=15, min_test_dates=8),
        combiner=CombinerConfig.small_data(seed=101),
    )
    report = run_conditional_cjm_benchmark(
        universe, cfg, n_states=2, jump_penalty=4.0, n_wf_folds=2
    )
    assert report["mode"] == "conditional_cjm"
    assert set(report["arms"].keys()) == {
        "static_baseline",
        "hard_regime_slice",
        "cjm_soft_interpolation",
    }
    for arm_res in report["arms"].values():
        assert "sharpe_ratio" in arm_res
        assert "crowding" in arm_res
        assert arm_res["total_rebalances"] > 0
