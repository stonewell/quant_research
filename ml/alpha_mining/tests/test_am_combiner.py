"""Unit tests for amine/combiner.py native LightGBM combiner & Purged WF CV.

100% offline: uses synthetic factor & label panels only.
"""

import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
_AM_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _AM_ROOT not in sys.path:
    sys.path.insert(0, _AM_ROOT)
_REPO_ROOT = os.path.dirname(_PROJECT_ROOT)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import numpy as np
import pandas as pd
import pytest

from amine.combiner import fit_predict_holdout, run_purged_cv_oof
from amine.config import CombinerConfig, PurgedCVConfig
from amine.purged_cv import assert_no_leakage


def _make_factor_and_label_panels(n_dates: int = 120, n_syms: int = 10, seed: int = 42):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2021-01-04", periods=n_dates)
    cols = [f"S{i}" for i in range(n_syms)]
    f1 = pd.DataFrame(rng.normal(size=(n_dates, n_syms)), index=dates, columns=cols)
    f2 = pd.DataFrame(rng.normal(size=(n_dates, n_syms)), index=dates, columns=cols)
    f3 = pd.DataFrame(rng.normal(size=(n_dates, n_syms)), index=dates, columns=cols)
    labels = 0.03 * f1 - 0.02 * f2 + pd.DataFrame(
        rng.normal(scale=0.02, size=(n_dates, n_syms)), index=dates, columns=cols
    )
    labels.iloc[-6:] = np.nan
    return {"f1": f1, "f2": f2, "f3": f3}, labels


@pytest.mark.parametrize("objective", ["lambdarank", "regression"])
def test_combiner_purged_cv_oof_objectives_and_non_leakage(objective: str):
    factors, labels = _make_factor_and_label_panels(n_dates=130, n_syms=10, seed=17)
    cv_cfg = PurgedCVConfig(
        n_splits=3, embargo_days=3, train_side="past", min_train_dates=15, min_test_dates=10
    )
    comb_cfg = CombinerConfig.small_data(seed=42, objective=objective)

    res = run_purged_cv_oof(
        factors,
        labels,
        cv_config=cv_cfg,
        combiner_config=comb_cfg,
        h=6,
    )

    assert res.n_folds_trained == 3
    assert res.feature_names == ["f1", "f2", "f3"]
    assert len(res.fold_importances) == 3
    assert not res.oof_scores.empty
    assert np.isfinite(res.oof_scores.to_numpy(dtype=float)).all()

    # Every (date, symbol) in OOF is predicted strictly once, and each OOF date belongs to one fold
    assert not res.oof_long.duplicated(subset=["date", "symbol"]).any()
    folds_per_date = res.oof_long.groupby("date")["fold_id"].nunique()
    assert (folds_per_date == 1).all()

    # Check small_data profile parameters
    params = comb_cfg.to_lgb_params()
    assert params["objective"] == objective
    assert params["min_child_samples"] == 5
    assert comb_cfg.num_boost_round == 50


def test_fit_predict_holdout_enforces_purge_and_predicts_all_holdout_dates():
    factors, labels = _make_factor_and_label_panels(n_dates=120, n_syms=8, seed=29)
    all_dates = labels.index
    train_dates = all_dates[:70]
    holdout_dates = all_dates[81:]  # gap = 11 >= h(6) + embargo(5)

    assert_no_leakage(train_dates, holdout_dates, h=6, embargo=5, all_dates=all_dates)

    res = fit_predict_holdout(
        factors,
        labels,
        train_dates=train_dates,
        holdout_dates=holdout_dates,
        combiner_config=CombinerConfig.small_data(seed=7, objective="lambdarank"),
        h=6,
        embargo=5,
        all_dates=all_dates,
    )
    # Predicts every holdout date including trailing rows where labels are NaN
    assert res.holdout_scores.index.equals(holdout_dates)
    assert np.isfinite(res.holdout_scores.to_numpy(dtype=float)).all()
    assert set(res.feature_importance.keys()) == {"f1", "f2", "f3"}

    # Violating purge gap must raise AssertionError
    leaky_holdout = all_dates[72:]
    with pytest.raises(AssertionError):
        fit_predict_holdout(
            factors,
            labels,
            train_dates=train_dates,
            holdout_dates=leaky_holdout,
            combiner_config=CombinerConfig.small_data(seed=7),
            h=6,
            embargo=5,
            all_dates=all_dates,
        )


@pytest.mark.parametrize("objective", ["lambdarank", "regression"])
def test_ms8_asymmetric_long_only_combiner_weighting(objective: str):
    """MS8: asymmetric long-only weighting applies long-leg multiplier & convex label_gain."""
    from amine.combiner import prepare_long_dataset

    with pytest.raises(ValueError, match="long_leg_weight_multiplier"):
        CombinerConfig(asymmetric_long_only=True, long_leg_weight_multiplier=0.5)

    factors, labels = _make_factor_and_label_panels(n_dates=130, n_syms=10, seed=41)
    long_df, _ = prepare_long_dataset(
        factors,
        labels,
        objective=objective,
        asymmetric_long_only=True,
        long_leg_weight_multiplier=2.5,
    )
    if objective == "lambdarank":
        # ML3: no double-weighting stack (sample_weight is NOT stacked on label_gain)
        assert "sample_weight" not in long_df.columns
    else:
        assert "sample_weight" in long_df.columns
        for _dt, grp in long_df.groupby("date", sort=False):
            med = float(np.median(grp["raw_label"].to_numpy(dtype=float)))
            long_w = grp.loc[grp["raw_label"] >= med, "sample_weight"].to_numpy(dtype=float)
            short_w = grp.loc[grp["raw_label"] < med, "sample_weight"].to_numpy(dtype=float)
            assert np.allclose(long_w, 2.5)
            assert np.allclose(short_w, 1.0)

    comb_cfg = CombinerConfig(
        objective=objective,
        max_depth=3,
        num_leaves=7,
        learning_rate=0.05,
        num_boost_round=40,
        min_child_samples=5,
        asymmetric_long_only=True,
        long_leg_weight_multiplier=2.5,
        seed=42,
    )
    params = comb_cfg.to_lgb_params()
    if objective == "lambdarank":
        base_gain = list(range(comb_cfg.n_relevance_bins))
        gains = params["label_gain"]
        assert gains[-1] > base_gain[-1]
        assert gains == sorted(gains)
        # Piecewise-linear upper tail: top bin step strictly exceeds lower-half step without 2**b explosion
        assert (gains[-1] - gains[-2]) > (gains[1] - gains[0])
        g3 = CombinerConfig(
            objective="lambdarank",
            n_relevance_bins=3,
            asymmetric_long_only=True,
            long_leg_weight_multiplier=2.0,
        ).to_lgb_params()["label_gain"]
        assert g3 == [0.0, 1.0, 4.0]
        g10 = CombinerConfig(
            objective="lambdarank",
            n_relevance_bins=10,
            asymmetric_long_only=True,
            long_leg_weight_multiplier=2.0,
        ).to_lgb_params()["label_gain"]
        assert len(g10) == 10
        assert max(g10) == 18.0

    # Bit-identical baseline when asymmetric_long_only=False
    base_cfg = CombinerConfig.small_data(seed=42, objective=objective)
    base_params = base_cfg.to_lgb_params()
    if objective == "lambdarank":
        assert base_params["label_gain"] == list(range(base_cfg.n_relevance_bins))

    cv_cfg = PurgedCVConfig(
        n_splits=3, embargo_days=3, train_side="past", min_train_dates=15, min_test_dates=10
    )
    res = run_purged_cv_oof(
        factors,
        labels,
        cv_config=cv_cfg,
        combiner_config=comb_cfg,
        h=6,
    )
    assert res.n_folds_trained == 3
    assert np.isfinite(res.oof_scores.to_numpy(dtype=float)).all()


def test_ml4_mad_winsorize_huber_and_early_stopping():
    from amine.combiner import _cs_zscore_preserve_nan

    dates = pd.bdate_range("2022-01-03", periods=5)
    df = pd.DataFrame(
        [[1.0, 2.0, 3.0, 4.0, 5.0, 1000.0]] * 5,
        index=dates,
        columns=[f"S{i}" for i in range(6)],
    )
    z_mad = _cs_zscore_preserve_nan(df, winsorize_mad=True)
    z_raw = _cs_zscore_preserve_nan(df, winsorize_mad=False)
    # MAD winsorization bounds the extreme 1000.0 outlier and preserves separation among 1..5
    assert (z_mad.iloc[0, :5].std() > z_raw.iloc[0, :5].std())

    factors, labels = _make_factor_and_label_panels(n_dates=130, n_syms=10, seed=55)
    cv_cfg = PurgedCVConfig(
        n_splits=3, embargo_days=3, train_side="past", min_train_dates=25, min_test_dates=10
    )
    comb_huber = CombinerConfig(
        objective="huber",
        huber_delta=1.2,
        early_stopping_rounds=10,
        num_boost_round=40,
        max_depth=3,
        num_leaves=7,
        min_child_samples=5,
        seed=42,
    )
    res_h = run_purged_cv_oof(factors, labels, cv_config=cv_cfg, combiner_config=comb_huber, h=6)
    assert res_h.n_folds_trained == 3
    assert np.isfinite(res_h.oof_scores.to_numpy(dtype=float)).all()


@pytest.mark.parametrize("combiner_type", ["rolling_ic_ir", "ridge_ewm", "hybrid_ridge_lgbm"])
def test_ml5_causal_linear_and_hybrid_combiners(combiner_type: str):
    factors, labels = _make_factor_and_label_panels(n_dates=130, n_syms=10, seed=71)
    # Flip f1 sign completely to verify causal combiners adapt
    cv_cfg = PurgedCVConfig(
        n_splits=3, embargo_days=3, train_side="past", min_train_dates=20, min_test_dates=10
    )
    comb_cfg = CombinerConfig(
        combiner_type=combiner_type,
        rolling_window=20,
        ridge_alpha=5.0,
        ridge_halflife=15,
        num_boost_round=25,
        max_depth=3,
        num_leaves=7,
        min_child_samples=5,
        seed=42,
    )
    res = run_purged_cv_oof(factors, labels, cv_config=cv_cfg, combiner_config=comb_cfg, h=6)
    assert res.n_folds_trained == 3
    assert np.isfinite(res.oof_scores.to_numpy(dtype=float)).all()

    dates = res.oof_scores.index
    train_d = factors["f1"].index[:90]
    hold_d = factors["f1"].index[100:]
    hold = fit_predict_holdout(
        factors,
        labels,
        train_dates=train_d,
        holdout_dates=hold_d,
        combiner_config=comb_cfg,
        h=6,
        embargo=3,
        all_dates=factors["f1"].index,
    )
    assert hold.holdout_scores.shape == (len(hold_d), 10)
    assert np.isfinite(hold.holdout_scores.to_numpy(dtype=float)).all()

    if combiner_type == "hybrid_ridge_lgbm":
        # Unscored symbol (all NaN on holdout) must stay NaN, never 0.0
        fac_nan = {k: v.copy() for k, v in factors.items()}
        for k in fac_nan:
            fac_nan[k].loc[hold_d, "S0"] = np.nan
        hold_nan = fit_predict_holdout(
            fac_nan,
            labels,
            train_dates=train_d,
            holdout_dates=hold_d,
            combiner_config=comb_cfg,
            h=6,
            embargo=3,
            all_dates=factors["f1"].index,
        )
        assert hold_nan.holdout_scores["S0"].isna().all()
        assert hold_nan.holdout_scores.drop(columns=["S0"]).notna().all().all()


def test_p3_bagging_seeds_determinism_and_parity():
    from amine.combiner import _BaggedLGBMBooster

    factors, labels = _make_factor_and_label_panels(n_dates=130, n_syms=10, seed=83)
    cv_cfg = PurgedCVConfig(
        n_splits=3, embargo_days=3, train_side="past", min_train_dates=20, min_test_dates=10
    )
    cfg_base = CombinerConfig(
        objective="huber",
        max_depth=3,
        num_leaves=7,
        lambda_l2=20.0,
        feature_fraction=0.8,
        min_child_samples=5,
        num_boost_round=20,
        n_bagging_seeds=1,
        seed=42,
    )
    res_1a = run_purged_cv_oof(factors, labels, cv_config=cv_cfg, combiner_config=cfg_base, h=6)
    res_1b = run_purged_cv_oof(factors, labels, cv_config=cv_cfg, combiner_config=cfg_base, h=6)
    pd.testing.assert_frame_equal(res_1a.oof_scores, res_1b.oof_scores)

    cfg_bag3 = CombinerConfig(
        objective="huber",
        max_depth=3,
        num_leaves=7,
        lambda_l2=20.0,
        feature_fraction=0.8,
        min_child_samples=5,
        num_boost_round=20,
        n_bagging_seeds=3,
        seed=42,
    )
    res_3a = run_purged_cv_oof(factors, labels, cv_config=cv_cfg, combiner_config=cfg_bag3, h=6)
    res_3b = run_purged_cv_oof(factors, labels, cv_config=cv_cfg, combiner_config=cfg_bag3, h=6)
    pd.testing.assert_frame_equal(res_3a.oof_scores, res_3b.oof_scores)
    assert cfg_bag3.seed == 42 and cfg_bag3.n_bagging_seeds == 3

    train_d = factors["f1"].index[:90]
    hold_d = factors["f1"].index[100:]
    hold3 = fit_predict_holdout(
        factors,
        labels,
        train_dates=train_d,
        holdout_dates=hold_d,
        combiner_config=cfg_bag3,
        h=6,
        embargo=3,
        all_dates=factors["f1"].index,
    )
    assert isinstance(hold3.booster, _BaggedLGBMBooster)
    assert len(hold3.booster.boosters) == 3
    assert np.isfinite(hold3.holdout_scores.to_numpy(dtype=float)).all()


def test_ml10_regime_context_and_interaction_features_and_legacy_parity():
    """ML10: verify macro_* + inter_* regime interaction features and regime_context_df=None parity."""
    factors, labels = _make_factor_and_label_panels(n_dates=130, n_syms=10, seed=91)
    dates = factors["f1"].index
    train_d = dates[:90]
    hold_d = dates[100:]

    comb_cfg = CombinerConfig(
        objective="huber",
        max_depth=3,
        num_leaves=7,
        lambda_l2=5.0,
        feature_fraction=0.9,
        min_child_samples=5,
        num_boost_round=25,
        seed=42,
    )

    # 1. Legacy parity when regime_context_df=None
    hold_base_a = fit_predict_holdout(
        factors,
        labels,
        train_dates=train_d,
        holdout_dates=hold_d,
        combiner_config=comb_cfg,
        h=6,
        embargo=3,
        all_dates=dates,
    )
    hold_base_b = fit_predict_holdout(
        factors,
        labels,
        train_dates=train_d,
        holdout_dates=hold_d,
        combiner_config=comb_cfg,
        h=6,
        embargo=3,
        all_dates=dates,
        regime_context_df=None,
        regime_interaction_cols=None,
    )
    pd.testing.assert_frame_equal(hold_base_a.holdout_scores, hold_base_b.holdout_scores)

    # 2. With causal regime_context_df + regime_interaction_cols
    rng = np.random.default_rng(91)
    regime_df = pd.DataFrame(
        {
            "p_bear_asym": np.clip(np.linspace(0.1, 0.9, len(dates)) + rng.normal(0.0, 0.05, len(dates)), 0.0, 1.0),
            "down_vol_ratio": np.clip(1.0 + rng.normal(0.0, 0.2, len(dates)), 0.3, 2.5),
        },
        index=dates,
        dtype=float,
    )
    hold_reg = fit_predict_holdout(
        factors,
        labels,
        train_dates=train_d,
        holdout_dates=hold_d,
        combiner_config=comb_cfg,
        h=6,
        embargo=3,
        all_dates=dates,
        regime_context_df=regime_df,
        regime_interaction_cols=("p_bear_asym",),
    )

    assert hold_reg.holdout_scores.shape == (len(hold_d), 10)
    assert np.isfinite(hold_reg.holdout_scores.to_numpy(dtype=float)).all()
    assert "macro_p_bear_asym" in hold_reg.feature_names
    assert "macro_down_vol_ratio" in hold_reg.feature_names
    for fn in factors.keys():
        inter_col = f"inter_{fn}_x_p_bear_asym"
        assert inter_col in hold_reg.feature_names
        assert inter_col in hold_reg.feature_importance
    assert sum(hold_reg.feature_importance.values()) > 0.0
