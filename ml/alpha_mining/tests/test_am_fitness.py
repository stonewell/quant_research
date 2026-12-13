"""Unit tests for amine/fitness.py vectorized RankIC and multi-objective fitness.

100% offline: uses synthetic factor & return panels only.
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

from common.factor_analyzer import compute_rank_ic
from amine.fitness import (
    compute_factor_turnover,
    evaluate_factor_fitness,
    fast_rank_ic,
)


def test_fast_rank_ic_parity_with_compute_rank_ic():
    rng = np.random.default_rng(42)
    dates = pd.bdate_range("2022-01-03", periods=40)
    cols = [f"A{i}" for i in range(10)]
    fac = pd.DataFrame(rng.normal(size=(40, 10)), index=dates, columns=cols)
    ret = pd.DataFrame(rng.normal(size=(40, 10)), index=dates, columns=cols)

    # Inject ties, NaNs, a constant row, and a < min_assets row
    fac.iloc[3, :4] = 1.5
    ret.iloc[3, 2:6] = -0.2
    fac.iloc[5, :3] = np.nan
    ret.iloc[5, 3:5] = np.nan
    fac.iloc[7, :] = 2.0  # constant row -> 0.0
    fac.iloc[9, 2:] = np.nan  # only 2 valid pairs < min_assets=3 -> NaN

    fast = fast_rank_ic(fac, ret, min_assets=3)
    ref = compute_rank_ic(fac, ret, min_assets=3)

    assert fast.index.equals(ref.index)
    # NaN locations must match identically
    assert (fast.isna() == ref.isna()).all()
    valid = fast.notna()
    np.testing.assert_allclose(fast[valid].to_numpy(), ref[valid].to_numpy(), atol=1e-10)
    assert fast.iloc[7] == 0.0
    assert np.isnan(fast.iloc[9])


def test_library_correlation_penalty_exactness_at_c_equals_1():
    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2022-01-03", periods=50)
    cols = [f"S{i}" for i in range(8)]
    fac = pd.DataFrame(rng.normal(size=(50, 8)), index=dates, columns=cols)
    ret = 0.3 * fac + pd.DataFrame(rng.normal(size=(50, 8)), index=dates, columns=cols)

    lambda_corr = 1.25
    res_no_lib = evaluate_factor_fitness(
        fac,
        ret,
        node_count=4,
        library={},
        lambda_turnover=0.5,
        lambda_corr=lambda_corr,
        lambda_length=0.05,
        max_abs_corr=0.6,
    )
    res_identical_lib = evaluate_factor_fitness(
        fac,
        ret,
        node_count=4,
        library={"self_dup": fac.copy()},
        lambda_turnover=0.5,
        lambda_corr=lambda_corr,
        lambda_length=0.05,
        max_abs_corr=0.6,
    )

    assert np.isclose(res_identical_lib.max_corr, 1.0, atol=1e-10)
    # At C = 1.0, penalty = lambda_corr * (1 - 0.6) / (1 - 0.6) == lambda_corr exactly
    assert np.isclose(res_no_lib.fitness - res_identical_lib.fitness, lambda_corr, atol=1e-10)


def test_turnover_bounds_and_negative_ic_orientation():
    rng = np.random.default_rng(19)
    dates = pd.bdate_range("2022-01-03", periods=60)
    cols = [f"S{i}" for i in range(10)]
    fac = pd.DataFrame(rng.normal(size=(60, 10)), index=dates, columns=cols)
    to = compute_factor_turnover(fac)
    assert 0.0 <= to <= 1.0

    # Constant cross-sectional ranks across time have 0 turnover
    static_row = np.arange(10, dtype=float)
    static_fac = pd.DataFrame(
        np.tile(static_row, (30, 1)), index=dates[:30], columns=cols
    )
    assert np.isclose(compute_factor_turnover(static_fac), 0.0, atol=1e-12)

    # Negative-IC factor gets sign = -1.0 and identical fitness to its negated version
    ret_pos = 0.5 * fac + pd.DataFrame(rng.normal(scale=0.3, size=fac.shape), index=dates, columns=cols)
    ret_neg = -ret_pos

    res_pos = evaluate_factor_fitness(fac, ret_pos, node_count=5)
    res_neg = evaluate_factor_fitness(fac, ret_neg, node_count=5)

    assert res_pos.mean_ic > 0.0
    assert res_pos.sign == 1.0
    assert res_neg.mean_ic < 0.0
    assert res_neg.sign == -1.0
    assert np.isclose(res_pos.fitness, res_neg.fitness, atol=1e-10)

    # Orienting by s * expr flips negative IC to positive IC
    oriented = fac * res_neg.sign
    assert float(fast_rank_ic(oriented, ret_neg).mean()) > 0.0


def test_ml2_holding_period_turnover_scaling():
    rng = np.random.default_rng(23)
    dates = pd.bdate_range("2022-01-03", periods=80)
    cols = [f"S{i}" for i in range(10)]
    fac = pd.DataFrame(rng.normal(size=(80, 10)), index=dates, columns=cols)
    ret = 0.3 * fac + pd.DataFrame(rng.normal(scale=0.5, size=fac.shape), index=dates, columns=cols)

    to_1 = compute_factor_turnover(fac, holding_period=1)
    to_5 = compute_factor_turnover(fac, holding_period=5)
    assert to_5 < to_1 * 0.4

    res_1 = evaluate_factor_fitness(fac, ret, node_count=4, holding_period=1)
    res_5 = evaluate_factor_fitness(fac, ret, node_count=4, holding_period=5)
    assert res_5.turnover < res_1.turnover
    assert res_5.fitness > res_1.fitness


def test_ml6_sequential_residual_and_half_sign_consistency():
    from amine.fitness import SelectedFactor, select_top_k_factors

    rng = np.random.default_rng(61)
    dates = pd.bdate_range("2022-01-03", periods=40)
    cols = [f"S{i}" for i in range(6)]
    f_a = pd.DataFrame(rng.normal(size=(40, 6)), index=dates, columns=cols)
    f_b = pd.DataFrame(rng.normal(size=(40, 6)), index=dates, columns=cols)
    # f_unstable has positive IC in first half, negative IC in second half
    labels = 0.6 * f_a + 0.4 * f_b + pd.DataFrame(rng.normal(scale=0.1, size=(40, 6)), index=dates, columns=cols)
    f_unstable = labels.copy()
    f_unstable.iloc[20:] = -labels.iloc[20:]

    cands = [
        SelectedFactor("f_a", "a", 1.0, 2.0, 3, 1, f_a, None),
        SelectedFactor("f_b", "b", 1.0, 1.5, 3, 1, f_b, None),
        SelectedFactor("f_unstable", "u", 1.0, 2.5, 3, 1, f_unstable, None),
    ]
    kept = select_top_k_factors(
        cands,
        top_k=3,
        forward_returns_df=labels,
        sequential_residual=True,
        require_half_sign_consistency=True,
    )
    names = [f.name for f in kept]
    assert "f_unstable" not in names
    assert "f_a" in names and "f_b" in names


def test_ml7_newey_west_hac_t_stat():
    from amine.fitness import compute_newey_west_t_stat

    # Positively autocorrelated IC series -> HAC t-stat must be strictly smaller than naive IID t-stat
    rng = np.random.default_rng(77)
    eps = rng.normal(0.05, 0.1, size=100)
    ar = np.zeros(100)
    ar[0] = eps[0]
    for i in range(1, 100):
        ar[i] = 0.7 * ar[i - 1] + eps[i]
    s = pd.Series(ar)
    t_lag0 = compute_newey_west_t_stat(s, lag=0)
    t_lag4 = compute_newey_west_t_stat(s, lag=4)
    assert abs(t_lag4) < abs(t_lag0)


def test_ml16_ranked_panel_negated_and_spearman_mask_branches():
    """ML16: _RankedPanel + .negated() + _spearman_rows_cached across all 4 mask branches."""
    from scipy import stats
    from amine.fitness import _build_ranked_panel, _spearman_rows_cached

    rng = np.random.default_rng(1601)
    T, N = 24, 10
    x = rng.normal(size=(T, N))
    y = rng.normal(size=(T, N))

    # Row 0-3: branch `both` (identical valid masks, incl. shared NaNs, ties, constant)
    x[0, 2:5] = 1.25  # ties in x
    y[0, 4:7] = -0.5  # ties in y
    x[1, [0, 9]] = np.nan
    y[1, [0, 9]] = np.nan
    x[1, 3:6] = 2.0
    x[2, :] = 3.14  # constant x -> constant_value
    y[3, :] = -7.0  # constant y -> constant_value

    # Row 4-7: branch `only_y` (x has extra valid cells not in y; y mask subset of x mask)
    y[4, [0, 1, 8]] = np.nan
    x[5, 2:6] = 0.5  # tie partially masked out by y's NaNs
    y[5, [2, 3, 9]] = np.nan
    x[6, 3:] = 4.0  # constant on the joint subset (cols 3..9), non-constant overall!
    y[6, :3] = np.nan
    y[7, :6] = np.nan  # 4 joint valid pairs

    # Row 8-11: branch `only_x` (y has extra valid cells not in x; x mask subset of y mask)
    x[8, [1, 4, 7]] = np.nan
    y[9, 1:5] = -1.0  # tie partially masked out by x's NaNs
    x[9, [1, 2]] = np.nan
    y[10, 4:] = 9.0  # constant on the joint subset (cols 4..9), non-constant overall!
    x[10, :4] = np.nan
    x[11, :6] = np.nan  # 4 joint valid pairs

    # Row 12-17: branch `neither` (x and y each have unique NaNs)
    x[12, [0, 1]] = np.nan
    y[12, [8, 9]] = np.nan
    x[13, [0, 2]] = np.nan
    y[13, [7, 9]] = np.nan
    x[13, 3:7] = 1.0  # ties in x
    y[13, 4:8] = 2.0  # ties in y (partially masked)
    x[14, [0, 1]] = np.nan
    y[14, [8, 9]] = np.nan
    x[14, 2:8] = 5.0  # constant on joint subset only
    x[15, [0, 1, 2]] = np.nan
    y[15, [7, 8, 9]] = np.nan
    # Row 16: < min_assets (only 2 joint valid pairs) -> NaN
    x[16, :4] = np.nan
    y[16, 6:] = np.nan
    # Row 17: 0 joint valid pairs -> NaN
    x[17, :5] = np.nan
    y[17, 5:] = np.nan

    px = _build_ranked_panel(x)
    py = _build_ranked_panel(y)

    # Verify all 4 branches are actually exercised
    joint = px.valid & py.valid
    active = joint.sum(axis=1) >= 3
    reuse_x = ~np.any(px.valid & ~py.valid, axis=1)
    reuse_y = ~np.any(py.valid & ~px.valid, axis=1)
    assert (active & reuse_x & reuse_y).any()
    assert (active & (~reuse_x) & reuse_y).any()
    assert (active & reuse_x & (~reuse_y)).any()
    assert (active & (~reuse_x) & (~reuse_y)).any()

    def _ref_spearman(xa: np.ndarray, ya: np.ndarray, const_val: float) -> np.ndarray:
        ref = np.full(xa.shape[0], np.nan, dtype=np.float64)
        for i in range(xa.shape[0]):
            m = np.isfinite(xa[i]) & np.isfinite(ya[i])
            if m.sum() < 3:
                continue
            xi, yi = xa[i, m], ya[i, m]
            if np.ptp(xi) == 0.0 or np.ptp(yi) == 0.0:
                ref[i] = const_val
            else:
                r = stats.spearmanr(xi, yi).statistic
                ref[i] = float(r) if np.isfinite(r) else const_val
        return ref

    for const_val in (0.0, np.nan):
        got = _spearman_rows_cached(px, py, min_assets=3, constant_value=const_val)
        ref = _ref_spearman(x, y, const_val)
        assert np.array_equal(np.isnan(got), np.isnan(ref))
        ok = ~np.isnan(ref)
        assert float(np.max(np.abs(got[ok] - ref[ok]))) < 1e-12

    # .negated() parity against fresh _build_ranked_panel(-x) and scipy
    px_neg = px.negated()
    px_neg_ref = _build_ranked_panel(-x)
    assert np.array_equal(np.isnan(px_neg.ranks), np.isnan(px_neg_ref.ranks))
    ok_r = ~np.isnan(px_neg_ref.ranks)
    np.testing.assert_allclose(px_neg.ranks[ok_r], px_neg_ref.ranks[ok_r], atol=1e-12)
    np.testing.assert_allclose(px_neg.z_ranks, px_neg_ref.z_ranks, atol=1e-12)

    py_neg = py.negated()
    for (p_a, p_b, arr_a, arr_b) in [
        (px_neg, py, -x, y),
        (px, py_neg, x, -y),
        (px_neg, py_neg, -x, -y),
    ]:
        got_n = _spearman_rows_cached(p_a, p_b, min_assets=3, constant_value=0.0)
        ref_n = _ref_spearman(arr_a, arr_b, 0.0)
        assert np.array_equal(np.isnan(got_n), np.isnan(ref_n))
        ok = ~np.isnan(ref_n)
        assert float(np.max(np.abs(got_n[ok] - ref_n[ok]))) < 1e-12


def test_ml16_turnover_from_ranked_partial_nan_parity():
    """ML16: _turnover_from_ranked exact 0.5-fill parity with compute_factor_turnover."""
    from common.alpha101_operators import cs_demean, cs_rank, cs_scale
    from amine.fitness import _build_ranked_panel, _turnover_from_ranked

    rng = np.random.default_rng(1602)
    dates = pd.bdate_range("2022-01-03", periods=45)
    cols = [f"S{i}" for i in range(12)]
    arr = rng.normal(size=(45, 12))
    # Inject partial NaNs, all-NaN rows, constant rows, and ties
    arr[rng.random(arr.shape) < 0.15] = np.nan
    arr[0, :] = np.nan
    arr[10, :] = np.nan
    arr[5, :] = 1.0  # constant row
    arr[15, :5] = 0.25  # ties alongside partial NaNs
    arr[15, 9:] = np.nan
    df = pd.DataFrame(arr, index=dates, columns=cols)

    # Dedicated 10-column constant-row panel (0.55 * 10 floating-point mean rounding regression)
    const10 = np.vstack([np.zeros((5, 10)), rng.normal(size=(15, 10))])
    const10_df = pd.DataFrame(const10, index=dates[:20], columns=cols[:10])
    const10_rp = _build_ranked_panel(const10)
    assert abs(_turnover_from_ranked(const10_rp, holding_period=5) - compute_factor_turnover(const10_df, holding_period=5)) < 1e-12

    def _ref_turnover(panel: pd.DataFrame, holding_period: int) -> float:
        valid_rows = panel.notna().any(axis=1)
        sub = panel.loc[valid_rows]
        if len(sub) < 2:
            return 0.0
        pct = sub.rank(axis=1, pct=True, method="average").fillna(0.5)
        dm = pct.sub(pct.mean(axis=1), axis=0)
        denom = dm.abs().sum(axis=1)
        w = dm.div(denom.where(denom > 1e-12), axis=0).fillna(0.0)
        k = max(1, int(holding_period))
        if k > 1 and len(w) > k:
            step_w = w.iloc[::k]
            return float(0.5 * step_w.diff().abs().sum(axis=1).iloc[1:].mean()) / float(k)
        return float(0.5 * w.diff().abs().sum(axis=1).iloc[1:].mean())

    rp = _build_ranked_panel(arr)
    rp_neg = rp.negated()
    for hp in (1, 3, 5, 10):
        got = _turnover_from_ranked(rp, holding_period=hp)
        pub = compute_factor_turnover(df, holding_period=hp)
        ref = _ref_turnover(df, holding_period=hp)
        assert abs(got - pub) < 1e-12
        assert abs(got - ref) < 1e-12
        # Negated ranked panel must match turnover of -df
        got_neg = _turnover_from_ranked(rp_neg, holding_period=hp)
        pub_neg = compute_factor_turnover(-df, holding_period=hp)
        assert abs(got_neg - pub_neg) < 1e-12


def test_ml16_degenerate_and_residualize_parity():
    """ML16: vectorized check_factor_degenerate & _cross_sectional_residualize vs row-wise ref."""
    from amine.fitness import (
        _cross_sectional_residualize,
        check_factor_degenerate,
    )

    rng = np.random.default_rng(1603)
    dates = pd.bdate_range("2022-01-03", periods=30)
    cols = [f"S{i}" for i in range(8)]

    def _ref_check_degenerate(
        factor_df: pd.DataFrame,
        availability_mask: pd.DataFrame | None = None,
        *,
        max_nan_fraction: float = 0.5,
        max_zero_std_fraction: float = 0.5,
    ) -> str | None:
        if factor_df.empty:
            return "empty_panel"
        arr = factor_df.to_numpy(dtype=float)
        finite = np.isfinite(arr)
        if availability_mask is not None:
            avail = (
                availability_mask.reindex(index=factor_df.index, columns=factor_df.columns)
                .fillna(False)
                .to_numpy(dtype=bool)
            )
            denom = int(avail.sum())
            if denom == 0:
                return "no_available_cells"
            nan_frac = 1.0 - float((finite & avail).sum()) / float(denom)
        else:
            nan_frac = 1.0 - float(finite.sum()) / float(arr.size)
        if nan_frac > max_nan_fraction:
            return f"nan_fraction={nan_frac:.3f}>{max_nan_fraction}"
        fv = arr[finite]
        if fv.size < 2 or float(np.std(fv)) <= 1e-12:
            return "constant_panel"
        zero_std_dates = 0
        for i in range(arr.shape[0]):
            row = arr[i, finite[i]]
            if row.size < 2 or float(np.std(row)) <= 1e-12:
                zero_std_dates += 1
        zero_std_frac = float(zero_std_dates) / float(arr.shape[0])
        if zero_std_frac > max_zero_std_fraction:
            return f"zero_std_fraction={zero_std_frac:.3f}>{max_zero_std_fraction}"
        return None

    # Test cases: valid, empty, no_available_cells, high_nan, constant, high_zero_std, unaligned mask
    base = pd.DataFrame(rng.normal(size=(30, 8)), index=dates, columns=cols)
    avail = pd.DataFrame(True, index=dates, columns=cols)
    avail.iloc[:4, :2] = False
    base_partial = base.copy()
    base_partial.iloc[:5, 0] = np.nan
    base_partial.iloc[6, :] = 2.0  # 1 constant row

    high_nan = base.copy()
    high_nan.iloc[:20, :] = np.nan

    const_df = pd.DataFrame(7.0, index=dates, columns=cols)

    high_zero_std = base.copy()
    high_zero_std.iloc[:18, :] = 1.0

    unaligned_avail = avail.iloc[2:].copy()
    unaligned_avail["EXTRA"] = True

    cases = [
        (pd.DataFrame(), None),
        (base, pd.DataFrame(False, index=dates, columns=cols)),
        (base_partial, None),
        (base_partial, avail),
        (base_partial, unaligned_avail),
        (high_nan, avail),
        (const_df, avail),
        (high_zero_std, avail),
    ]
    for df_case, mask_case in cases:
        assert check_factor_degenerate(df_case, mask_case) == _ref_check_degenerate(df_case, mask_case)

    # Cross-sectional residualization parity (aligned & unaligned)
    y_df = pd.DataFrame(rng.normal(size=(30, 8)), index=dates, columns=cols)
    x_df = pd.DataFrame(rng.normal(size=(30, 8)), index=dates, columns=cols)
    y_df.iloc[2, [0, 3]] = np.nan
    x_df.iloc[2, [1, 7]] = np.nan
    x_df.iloc[4, :] = 3.0  # constant x -> row unchanged
    x_df.iloc[6, 2:] = np.nan  # < min_assets=3 -> row unchanged

    def _ref_residualize(target: pd.DataFrame, fac: pd.DataFrame, min_assets: int = 3) -> pd.DataFrame:
        out = target.copy()
        common_idx = target.index.intersection(fac.index)
        common_cols = target.columns.intersection(fac.columns)
        for dt in common_idx:
            yv = target.loc[dt, common_cols].to_numpy(dtype=float)
            xv = fac.loc[dt, common_cols].to_numpy(dtype=float)
            m = np.isfinite(yv) & np.isfinite(xv)
            if m.sum() < min_assets:
                continue
            xm = xv[m] - np.mean(xv[m])
            ym = yv[m] - np.mean(yv[m])
            denom = float(np.dot(xm, xm))
            if denom <= 1e-15:
                continue
            beta = float(np.dot(xm, ym)) / denom
            yv_new = yv.copy()
            yv_new[m] = yv[m] - beta * xm
            out.loc[dt, common_cols] = yv_new
        return out

    got_aligned = _cross_sectional_residualize(y_df, x_df, min_assets=3)
    ref_aligned = _ref_residualize(y_df, x_df, min_assets=3)
    pd.testing.assert_frame_equal(got_aligned, ref_aligned, atol=1e-12, rtol=0.0)

    # Unaligned subset
    x_sub = x_df.iloc[3:25, 1:7].copy()
    got_unaligned = _cross_sectional_residualize(y_df, x_sub, min_assets=3)
    ref_unaligned = _ref_residualize(y_df, x_sub, min_assets=3)
    pd.testing.assert_frame_equal(got_unaligned, ref_unaligned, atol=1e-12, rtol=0.0)


def test_ml16_select_top_k_factors_precomputed_ranks_parity():
    """ML16: select_top_k_factors parity with _precomputed_ranks vs uncached (seq_res T/F + min_discovery_t)."""
    from amine.fitness import (
        SelectedFactor,
        _FitnessContext,
        _build_ranked_panel,
        evaluate_factor_fitness,
        evaluate_factor_fitness_cached,
        select_top_k_factors,
    )

    rng = np.random.default_rng(1604)
    dates = pd.bdate_range("2022-01-03", periods=60)
    cols = [f"S{i}" for i in range(10)]

    f_seed = pd.DataFrame(rng.normal(size=(60, 10)), index=dates, columns=cols)
    f_strong_1 = pd.DataFrame(rng.normal(size=(60, 10)), index=dates, columns=cols)
    f_strong_2 = pd.DataFrame(rng.normal(size=(60, 10)), index=dates, columns=cols)
    f_weak_t = pd.DataFrame(rng.normal(size=(60, 10)), index=dates, columns=cols)
    # Partial NaNs and ties
    f_strong_1.iloc[:5, 0] = np.nan
    f_strong_1.iloc[10, :3] = 0.0
    f_strong_2.iloc[8:12, 4] = np.nan

    # Labels driven strongly by f_strong_1 & f_strong_2, weakly by f_weak_t
    noise = pd.DataFrame(rng.normal(scale=0.15, size=(60, 10)), index=dates, columns=cols)
    labels = 0.65 * f_strong_1 + 0.45 * f_strong_2 + 0.04 * f_weak_t + noise
    labels.iloc[2, 5] = np.nan

    # f_redundant is near-duplicate of f_seed; f_unstable flips sign across halves
    f_redundant = f_seed + pd.DataFrame(rng.normal(scale=0.05, size=(60, 10)), index=dates, columns=cols)
    f_unstable = labels.copy()
    f_unstable.iloc[30:] = -labels.iloc[30:]
    # f_low_t has very small positive IC in both halves so it passes half-sign but fails min_discovery_t=3.5
    f_low_t = 0.08 * labels + pd.DataFrame(rng.normal(scale=1.0, size=(60, 10)), index=dates, columns=cols)
    # Ensure f_low_t has same sign in both halves if needed by nudging
    f_low_t = 0.12 * labels + pd.DataFrame(rng.normal(scale=0.9, size=(60, 10)), index=dates, columns=cols)

    seed_lib = {"seed_0": f_seed}
    regime_w = pd.Series(np.linspace(0.5, 1.5, len(dates)), index=dates)
    avail = pd.DataFrame(True, index=dates, columns=cols)

    # Also verify evaluate_factor_fitness_cached parity vs evaluate_factor_fitness
    ctx = _FitnessContext.build(dates, cols, avail.to_numpy(dtype=bool), labels, library=seed_lib, regime_weights=regime_w)
    res_cached, rp_cached = evaluate_factor_fitness_cached(
        f_strong_1.to_numpy(dtype=np.float64),
        ctx,
        node_count=5,
        holding_period=5,
    )
    res_ref = evaluate_factor_fitness(
        f_strong_1,
        labels,
        node_count=5,
        library=seed_lib,
        availability_mask=avail,
        holding_period=5,
        regime_weights=regime_w,
    )
    assert rp_cached is not None
    assert abs(res_cached.fitness - res_ref.fitness) < 1e-12
    assert abs(res_cached.mean_ic - res_ref.mean_ic) < 1e-12
    assert abs(res_cached.turnover - res_ref.turnover) < 1e-12
    assert abs(res_cached.max_corr - res_ref.max_corr) < 1e-12

    # Craft candidates where f_low_t has high fitness metadata (triggers min_discovery_t rejection
    # in sequential_residual=False, and also test a high-residual-score candidate rejected by min_discovery_t
    # in sequential_residual=True so cached pool_scores reuse is exercised).
    # Create a panel that correlates with labels enough to be popped before f_strong_2 if threshold is set carefully,
    # or set min_discovery_t between f_low_t's t_stat and f_strong_1/2's t_stat.
    from common.factor_analyzer import factor_ic_summary

    t_s1 = abs(float(factor_ic_summary(f_strong_1, labels)["t_stat"]))
    t_s2 = abs(float(factor_ic_summary(f_strong_2, labels)["t_stat"]))
    t_low = abs(float(factor_ic_summary(f_low_t, labels)["t_stat"]))
    # Pick threshold strictly between t_low and min(t_s1, t_s2)
    t_thresh = 0.5 * (t_low + min(t_s1, t_s2))
    assert t_low < t_thresh < min(t_s1, t_s2)

    # Also build a candidate whose residual correlation after f_strong_1 is moderate but overall t < t_thresh
    f_rej_after_s1 = (labels - 0.65 * f_strong_1) * 0.25 + pd.DataFrame(
        rng.normal(scale=1.2, size=(60, 10)), index=dates, columns=cols
    )

    def _make_cands() -> list[SelectedFactor]:
        return [
            SelectedFactor("f_low_t", "low_t", 1.0, 9.0, 3, 1, f_low_t, None),
            SelectedFactor("f_strong_1", "s1", 1.0, 4.0, 3, 1, f_strong_1, None),
            SelectedFactor("f_rej_res", "rej_res", 1.0, 3.5, 3, 1, f_rej_after_s1, None),
            SelectedFactor("f_strong_2", "s2", 1.0, 3.0, 3, 1, f_strong_2, None),
            SelectedFactor("f_redundant", "red", 1.0, 5.0, 3, 1, f_redundant, None),
            SelectedFactor("f_unstable", "unst", 1.0, 6.0, 3, 1, f_unstable, None),
        ]

    for seq_res in (True, False):
        cands_uncached = _make_cands()
        cands_cached = _make_cands()
        precomputed = {
            id(c.panel): _build_ranked_panel(c.panel.to_numpy(dtype=np.float64))
            for c in cands_cached
        }
        kept_uncached = select_top_k_factors(
            cands_uncached,
            top_k=4,
            max_abs_corr=0.6,
            seed_library=seed_lib,
            min_assets=3,
            forward_returns_df=labels,
            min_discovery_t=t_thresh,
            sequential_residual=seq_res,
            require_half_sign_consistency=True,
            _precomputed_ranks=None,
        )
        kept_cached = select_top_k_factors(
            cands_cached,
            top_k=4,
            max_abs_corr=0.6,
            seed_library=seed_lib,
            min_assets=3,
            forward_returns_df=labels,
            min_discovery_t=t_thresh,
            sequential_residual=seq_res,
            require_half_sign_consistency=True,
            _precomputed_ranks=precomputed,
        )
        assert [f.name for f in kept_cached] == [f.name for f in kept_uncached]
        assert "f_strong_1" in [f.name for f in kept_cached]
        assert "f_strong_2" in [f.name for f in kept_cached]
        assert "f_redundant" not in [f.name for f in kept_cached]
        assert "f_unstable" not in [f.name for f in kept_cached]
        assert "f_low_t" not in [f.name for f in kept_cached]
        for fc, fu in zip(kept_cached, kept_uncached):
            assert fc.expression == fu.expression
            assert fc.sign == fu.sign
            assert abs(fc.fitness - fu.fitness) < 1e-10
            for k in ("mean_ic", "std_ic", "ic_ir", "t_stat", "half_life"):
                vc, vu = float(fc.ic_summary[k]), float(fu.ic_summary[k])
                if np.isnan(vc) and np.isnan(vu):
                    continue
                assert abs(vc - vu) < 1e-10


def test_ml16_factor_analyzer_spearman_and_half_life_parity():
    """ML16: compute_rank_ic & compute_factor_autocorrelation_half_life parity vs scipy (const/NaN/±inf)."""
    import warnings
    from scipy import stats
    from common.factor_analyzer import (
        compute_factor_autocorrelation_half_life,
        compute_rank_ic,
    )

    rng = np.random.default_rng(1605)
    dates = pd.bdate_range("2022-01-03", periods=35)
    cols = [f"A{i}" for i in range(10)]
    # Build autocorrelated factor so half-life is finite and well-defined
    raw = np.zeros((35, 10), dtype=np.float64)
    raw[0] = rng.normal(size=10)
    for t in range(1, 35):
        raw[t] = 0.75 * raw[t - 1] + 0.5 * rng.normal(size=10)
    ret = rng.normal(size=(35, 10))

    # Inject ties, NaNs, ±inf, constant rows, and < min_assets rows
    raw[3, :4] = 1.0
    raw[5, [0, 1]] = np.nan
    ret[5, [1, 2]] = np.nan
    raw[7, :] = 4.2  # constant row -> rank_ic == 0.0, skipped in half_life without warning
    raw[8, :] = 4.2  # consecutive constant rows
    raw[10, 0] = np.inf
    raw[10, 1] = -np.inf
    ret[11, 2] = np.inf
    raw[12, 2:] = np.nan  # < min_assets=3 -> NaN

    fac_df = pd.DataFrame(raw, index=dates, columns=cols)
    ret_df = pd.DataFrame(ret, index=dates, columns=cols)

    # 1. compute_rank_ic parity vs scipy.stats.spearmanr
    got_ic = compute_rank_ic(fac_df, ret_df, min_assets=3)
    ref_ic = np.full(len(dates), np.nan, dtype=np.float64)
    for i in range(len(dates)):
        m = np.isfinite(raw[i]) & np.isfinite(ret[i])
        if m.sum() < 3:
            continue
        xi, yi = raw[i, m], ret[i, m]
        if np.ptp(xi) == 0.0 or np.ptp(yi) == 0.0:
            ref_ic[i] = 0.0
        else:
            r = stats.spearmanr(xi, yi).statistic
            ref_ic[i] = float(r) if np.isfinite(r) else 0.0

    got_arr = got_ic.to_numpy(dtype=np.float64)
    assert np.array_equal(np.isnan(got_arr), np.isnan(ref_ic))
    ok = ~np.isnan(ref_ic)
    assert float(np.max(np.abs(got_arr[ok] - ref_ic[ok]))) < 1e-12
    assert got_ic.iloc[7] == 0.0
    assert np.isnan(got_ic.iloc[12])

    # 2. compute_factor_autocorrelation_half_life parity vs scipy + zero ConstantInputWarning
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        got_hl = compute_factor_autocorrelation_half_life(fac_df, min_assets=3)
    const_warns = [
        w for w in caught
        if "ConstantInputWarning" in type(w.message).__name__
        or "constant" in str(w.message).lower()
    ]
    assert len(const_warns) == 0, f"Unexpected constant-input warnings: {const_warns}"

    # Reference lag-1 rank autocorrelation matching factor_df.rank(axis=1, pct=True) semantics
    ranks_ref = fac_df.rank(axis=1, pct=True)
    lag1_corrs = []
    for i in range(1, len(dates)):
        cur = ranks_ref.iloc[i]
        prev = ranks_ref.iloc[i - 1]
        valid = cur.notna() & prev.notna()
        if int(valid.sum()) >= 3:
            c_vals = cur[valid].to_numpy(dtype=np.float64)
            p_vals = prev[valid].to_numpy(dtype=np.float64)
            if np.ptp(c_vals) == 0.0 or np.ptp(p_vals) == 0.0:
                continue
            r = stats.spearmanr(c_vals, p_vals).statistic
            if np.isfinite(r):
                lag1_corrs.append(float(r))
    mean_rho = float(np.mean(lag1_corrs))
    ref_hl = float(-np.log(2.0) / np.log(mean_rho))
    assert abs(got_hl - ref_hl) < 1e-12
