"""Vectorized RankIC, multi-objective GP fitness, and greedy factor selection.

Academic & Quantitative Grounding:
- Cross-sectional Spearman RankIC and Harvey-Liu-Zhu (2016) significance
  testing: ``common/factor_analyzer.py`` (``compute_rank_ic``, ``factor_ic_summary``).
- Multi-objective GP fitness combining predictive power with turnover,
  collinearity, and parsimony penalties:
  ``F = |IC| * sqrt(|IR_daily|) - lambda_1 * TO - lambda_2 * max(0, C - C_max) / (1 - C_max) - lambda_3 * (nodes / max_nodes)``.

Design Notes:
- **Daily IR scale**: ``factor_ic_summary["ic_ir"]`` is annualized (x sqrt(252)),
  which would swamp the penalty terms inside ``sqrt(ICIR)``. Fitness uses
  daily ``IR = mean(IC) / std(IC)`` instead.
- **Vectorized speed**: ``fast_rank_ic`` vectorizes per-date average-ranking
  and row-wise Pearson correlation to match ``compute_rank_ic`` within ``1e-10``
  while running ~100x faster inside the GP loop. Every reported/gate summary
  still delegates to ``common.factor_analyzer.factor_ic_summary``.
- **Sign orientation**: ``s = sign(IC)`` is stored and applied as ``s * expr``
  so negative-IC trees are not discarded and ``sqrt(|IR|)`` is always real.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from common.alpha101_operators import (
    _np_cs_rank,
    cs_demean,
    cs_rank,
    cs_scale,
    ts_corr,
    ts_delay,
    ts_delta,
)
from common.daily_factors import momentum_1m_1w
from common.factor_analyzer import _vectorized_spearman_rows, factor_ic_summary


@dataclass
class _RankedPanel:
    """Pre-ranked 2D panel cache for zero-resort cross-sectional Spearman & turnover."""

    values: np.ndarray
    valid: np.ndarray
    n_valid: np.ndarray
    ranks: np.ndarray
    z_ranks: np.ndarray
    non_const: np.ndarray
    order: np.ndarray
    g_start: np.ndarray
    g_end_p1: np.ndarray
    has_ties: bool
    sign: float = 1.0

    def negated(self) -> "_RankedPanel":
        """Exact O(T*N) rank panel for ``-values`` with zero re-sorting."""
        ranks_neg = np.where(
            self.valid,
            (self.n_valid[:, None].astype(np.float64) + 1.0) - self.ranks,
            np.nan,
        )
        return _RankedPanel(
            values=-self.values,
            valid=self.valid,
            n_valid=self.n_valid,
            ranks=ranks_neg,
            z_ranks=-self.z_ranks,
            non_const=self.non_const,
            order=self.order,
            g_start=self.g_start,
            g_end_p1=self.g_end_p1,
            has_ties=self.has_ties,
            sign=-self.sign,
        )


def _build_ranked_panel(
    values: np.ndarray,
    valid: Optional[np.ndarray] = None,
) -> _RankedPanel:
    """Build a ``_RankedPanel`` once with presorted O(N) subset-reranking metadata."""
    arr = np.asarray(values, dtype=np.float64)
    v = np.isfinite(arr) if valid is None else (np.asarray(valid, dtype=bool) & np.isfinite(arr))
    T, N = arr.shape
    n_valid = v.sum(axis=1)
    ranks = np.full((T, N), np.nan, dtype=np.float64)
    z_ranks = np.zeros((T, N), dtype=np.float64)
    non_const = np.zeros(T, dtype=bool)

    if T == 0 or N == 0:
        empty_i32 = np.empty((T, N), dtype=np.int32)
        return _RankedPanel(
            values=arr,
            valid=v,
            n_valid=n_valid,
            ranks=ranks,
            z_ranks=z_ranks,
            non_const=non_const,
            order=empty_i32,
            g_start=empty_i32,
            g_end_p1=empty_i32,
            has_ties=False,
            sign=1.0,
        )

    x_fill = np.where(v, arr, np.inf)
    order = np.argsort(x_fill, axis=1, kind="quicksort").astype(np.int32)
    vs = np.take_along_axis(x_fill, order, axis=1)

    same_prev = np.zeros((T, N), dtype=bool)
    if N > 1:
        same_prev[:, 1:] = (vs[:, 1:] == vs[:, :-1]) & np.isfinite(vs[:, 1:])
    has_ties = bool(same_prev.any())

    idx_grid = np.broadcast_to(np.arange(N, dtype=np.int32), (T, N))
    if has_ties:
        g_start = np.where(same_prev, 0, idx_grid)
        np.maximum.accumulate(g_start, axis=1, out=g_start)
        same_next = np.zeros((T, N), dtype=bool)
        same_next[:, :-1] = same_prev[:, 1:]
        g_end = np.where(same_next, N - 1, idx_grid)
        g_end = np.minimum.accumulate(g_end[:, ::-1], axis=1)[:, ::-1]
        g_end_p1 = (g_end + 1).astype(np.int32)
        r_sorted = 0.5 * (g_start.astype(np.float64) + 1.0 + g_end_p1.astype(np.float64))
    else:
        g_start = np.empty((0, 0), dtype=np.int32)
        g_end_p1 = np.empty((0, 0), dtype=np.int32)
        r_sorted = np.broadcast_to(np.arange(1, N + 1, dtype=np.float64), (T, N))

    has_any = n_valid > 0
    if has_any.any():
        r_full = np.empty((T, N), dtype=np.float64)
        np.put_along_axis(r_full, order, r_sorted, axis=1)
        ranks = np.where(v, r_full, np.nan)

        na = n_valid[has_any].astype(np.float64)
        mean_r = (0.5 * (na + 1.0))[:, None]
        va = v[has_any]
        da = np.where(va, ranks[has_any] - mean_r, 0.0)
        ss = np.einsum("ij,ij->i", da, da)
        nc = ss > 1e-15
        za = np.zeros_like(da)
        if nc.any():
            za[nc] = da[nc] / np.sqrt(ss[nc])[:, None]
        z_ranks[has_any] = za
        non_const[has_any] = nc

    return _RankedPanel(
        values=arr,
        valid=v,
        n_valid=n_valid,
        ranks=ranks,
        z_ranks=z_ranks,
        non_const=non_const,
        order=order,
        g_start=g_start,
        g_end_p1=g_end_p1,
        has_ties=has_ties,
        sign=1.0,
    )


def _rerank_centered_on_joint(
    px: _RankedPanel,
    row_mask: np.ndarray,
    joint_rows: np.ndarray,
    n_joint_rows: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray]:
    """O(M*N) exact centered average ranks on ``joint_rows`` using presorted ``px.order``.

    Returns ``(dx, ss_x)`` where ``dx`` has shape ``(M, N)`` with ``0.0`` outside
    ``joint_rows``, and ``ss_x`` is row-wise sum of squares ``(M,)``.
    """
    M, N = joint_rows.shape
    ord_sub = px.order[row_mask]
    keep_s = np.take_along_axis(joint_rows, ord_sub, axis=1)
    c_pad = np.empty((M, N + 1), dtype=np.int32)
    c_pad[:, 0] = 0
    np.cumsum(keep_s, axis=1, out=c_pad[:, 1:])

    if px.has_ties:
        r_s = 0.5 * (
            np.take_along_axis(c_pad, px.g_start[row_mask], axis=1)
            + 1.0
            + np.take_along_axis(c_pad, px.g_end_p1[row_mask], axis=1)
        )
    else:
        r_s = c_pad[:, 1:].astype(np.float64)

    mean_r = (0.5 * (n_joint_rows.astype(np.float64) + 1.0))[:, None]
    dx_s = np.where(keep_s, r_s - mean_r, 0.0)
    if px.sign < 0.0:
        dx_s = -dx_s
    ss_x = np.einsum("ij,ij->i", dx_s, dx_s)

    dx = np.empty((M, N), dtype=np.float64)
    np.put_along_axis(dx, ord_sub, dx_s, axis=1)
    return dx, ss_x


def _spearman_rows_cached(
    px: _RankedPanel,
    py: _RankedPanel,
    *,
    min_assets: int = 3,
    constant_value: float = 0.0,
) -> np.ndarray:
    """Exact mask-aware row-wise Spearman correlation using cached ``_RankedPanel``s.

    Uses O(M*N) presorted rank updates (zero re-sorting) on rows with partial
    mask overlap and direct L2-normalized dot products on rows with identical
    valid masks.
    """
    T = px.values.shape[0]
    out = np.full(T, np.nan, dtype=np.float64)
    if T == 0 or px.values.shape[1] < min_assets:
        return out

    joint = px.valid & py.valid
    n_joint = joint.sum(axis=1)
    active = n_joint >= min_assets
    if not active.any():
        return out

    reuse_x = ~np.any(px.valid & ~py.valid, axis=1)
    reuse_y = ~np.any(py.valid & ~px.valid, axis=1)

    both = active & reuse_x & reuse_y
    if both.any():
        nc = px.non_const[both] & py.non_const[both]
        vals = np.full(int(both.sum()), constant_value, dtype=np.float64)
        if nc.any():
            dots = np.einsum("ij,ij->i", px.z_ranks[both][nc], py.z_ranks[both][nc])
            vals[nc] = np.clip(dots, -1.0, 1.0)
        out[both] = vals

    only_y = active & (~reuse_x) & reuse_y
    if only_y.any():
        dx, ss_x = _rerank_centered_on_joint(px, only_y, joint[only_y], n_joint[only_y])
        nc = (ss_x > 1e-15) & py.non_const[only_y]
        vals = np.full(int(only_y.sum()), constant_value, dtype=np.float64)
        if nc.any():
            dots = np.einsum("ij,ij->i", dx[nc], py.z_ranks[only_y][nc]) / np.sqrt(ss_x[nc])
            vals[nc] = np.clip(dots, -1.0, 1.0)
        out[only_y] = vals

    only_x = active & reuse_x & (~reuse_y)
    if only_x.any():
        dy, ss_y = _rerank_centered_on_joint(py, only_x, joint[only_x], n_joint[only_x])
        nc = (ss_y > 1e-15) & px.non_const[only_x]
        vals = np.full(int(only_x.sum()), constant_value, dtype=np.float64)
        if nc.any():
            dots = np.einsum("ij,ij->i", px.z_ranks[only_x][nc], dy[nc]) / np.sqrt(ss_y[nc])
            vals[nc] = np.clip(dots, -1.0, 1.0)
        out[only_x] = vals

    neither = active & (~reuse_x) & (~reuse_y)
    if neither.any():
        jm = joint[neither]
        nj = n_joint[neither]
        dx, ss_x = _rerank_centered_on_joint(px, neither, jm, nj)
        dy, ss_y = _rerank_centered_on_joint(py, neither, jm, nj)
        denom = np.sqrt(ss_x * ss_y)
        nc = denom > 1e-15
        vals = np.full(int(neither.sum()), constant_value, dtype=np.float64)
        if nc.any():
            cov = np.einsum("ij,ij->i", dx[nc], dy[nc])
            vals[nc] = np.clip(cov / denom[nc], -1.0, 1.0)
        out[neither] = vals

    return out


def _turnover_from_ranked(
    px: _RankedPanel,
    *,
    holding_period: int = 1,
) -> float:
    """Compute mean daily one-way turnover directly from cached ``_RankedPanel``."""
    k = max(1, int(holding_period))
    valid_rows = px.n_valid > 0
    if int(valid_rows.sum()) < 2:
        return 0.0

    v_sub = px.valid[valid_rows]
    r_sub = px.ranks[valid_rows]
    n_sub = px.n_valid[valid_rows].astype(np.float64)[:, None]
    pct = np.where(v_sub, r_sub / n_sub, 0.5)
    dm = pct - pct.mean(axis=1, keepdims=True)
    denom = np.abs(dm).sum(axis=1, keepdims=True)
    w = np.where(denom > 1e-12, dm / np.where(denom > 1e-12, denom, 1.0), 0.0)

    if k > 1 and w.shape[0] > k:
        step_w = w[::k]
        if step_w.shape[0] < 2:
            return 0.0
        val = float(0.5 * np.abs(np.diff(step_w, axis=0)).sum(axis=1).mean()) / float(k)
    else:
        if w.shape[0] < 2:
            return 0.0
        val = float(0.5 * np.abs(np.diff(w, axis=0)).sum(axis=1).mean())

    if not np.isfinite(val):
        return 1.0
    return float(np.clip(val, 0.0, 1.0))


@dataclass
class FitnessResult:
    """Multi-objective fitness evaluation for a single candidate factor."""

    fitness: float
    mean_ic: float
    std_ic: float
    daily_ir: float
    sign: float
    turnover: float
    max_corr: float
    node_count: int
    n_obs: int
    rejected: bool = False
    reject_reason: str = ""


@dataclass
class SelectedFactor:
    """An accepted GP factor with its orientation sign, panel, and IC summary."""

    name: str
    expression: str
    sign: float
    fitness: float
    node_count: int
    max_window: int
    panel: pd.DataFrame
    fitness_result: FitnessResult
    node: Optional[Any] = None
    ic_summary: Dict[str, Any] = field(default_factory=dict)


def fast_rank_ic(
    factor_df: pd.DataFrame,
    forward_returns_df: pd.DataFrame,
    min_assets: int = 3,
) -> pd.Series:
    """Vectorized daily cross-sectional Spearman Rank IC.

    Matches ``common.factor_analyzer.compute_rank_ic`` to within ``1e-10``:
    - Aligns on intersection of index and columns.
    - Masks out any cell where either input is ``NaN`` or non-finite.
    - Dates with fewer than ``min_assets`` valid pairs return ``NaN``.
    - Dates where either valid cross-section is constant return ``0.0``.
    - Uses average ranks for ties, identical to ``scipy.stats.spearmanr``.
    """
    if (
        factor_df.index.equals(forward_returns_df.index)
        and factor_df.columns.equals(forward_returns_df.columns)
    ):
        common_idx = factor_df.index
        common_cols = factor_df.columns
        if len(common_idx) == 0 or len(common_cols) < min_assets:
            return pd.Series(dtype=float, index=common_idx, name="rank_ic")
        f_arr = factor_df.to_numpy(dtype=np.float64, copy=False)
        r_arr = forward_returns_df.to_numpy(dtype=np.float64, copy=False)
    else:
        common_idx = factor_df.index.intersection(forward_returns_df.index)
        common_cols = factor_df.columns.intersection(forward_returns_df.columns)
        if len(common_idx) == 0 or len(common_cols) < min_assets:
            return pd.Series(dtype=float, index=common_idx, name="rank_ic")
        f_arr = factor_df.loc[common_idx, common_cols].to_numpy(dtype=np.float64, copy=False)
        r_arr = forward_returns_df.loc[common_idx, common_cols].to_numpy(dtype=np.float64, copy=False)

    corr = _vectorized_spearman_rows(
        f_arr,
        r_arr,
        min_assets=min_assets,
        constant_value=0.0,
        require_finite=True,
    )
    return pd.Series(corr, index=common_idx, name="rank_ic")


def compute_newey_west_t_stat(series: pd.Series, *, lag: int = 0) -> float:
    """Compute Newey-West HAC t-statistic using a Bartlett kernel up to ``lag``."""
    vals = pd.Series(series).dropna().to_numpy(dtype=float)
    n = len(vals)
    if n < 2:
        return 0.0
    mean_v = float(np.mean(vals))
    centered = vals - mean_v
    gamma0 = float(np.dot(centered, centered)) / float(n)
    nw_var = gamma0
    max_lag = min(max(0, int(lag)), n - 1)
    for ell in range(1, max_lag + 1):
        weight = 1.0 - float(ell) / float(max_lag + 1)
        cov_ell = float(np.dot(centered[ell:], centered[:-ell])) / float(n)
        nw_var += 2.0 * weight * cov_ell
    nw_var = max(nw_var, 1e-15)
    se = float(np.sqrt(nw_var / float(n)))
    if not np.isfinite(se) or se <= 1e-15:
        return 0.0
    return float(mean_v / se)


def compute_factor_turnover(
    factor_df: pd.DataFrame,
    *,
    holding_period: int = 1,
) -> float:
    """Compute mean daily one-way portfolio turnover of a long-short rank book.

    Constructs dollar-neutral unit-gross weights ``w = cs_scale(cs_demean(cs_rank(f)))``
    on dates with at least one finite observation. When ``holding_period > 1``,
    evaluates k-day rebalance steps ``w[::holding_period]`` and divides by
    ``holding_period`` so the daily-equivalent turnover matches the holding cadence.
    """
    k = max(1, int(holding_period))
    arr = factor_df.to_numpy(dtype=np.float64, copy=False)
    valid_rows = np.isfinite(arr).any(axis=1)
    if int(valid_rows.sum()) < 2:
        return 0.0

    sub_arr = arr[valid_rows]
    pct = _np_cs_rank(sub_arr)
    dm = pct - pct.mean(axis=1, keepdims=True)
    denom = np.abs(dm).sum(axis=1, keepdims=True)
    w = np.where(denom > 1e-12, dm / np.where(denom > 1e-12, denom, 1.0), 0.0)

    if k > 1 and w.shape[0] > k:
        step_w = w[::k]
        if step_w.shape[0] < 2:
            return 0.0
        val = float(0.5 * np.abs(np.diff(step_w, axis=0)).sum(axis=1).mean()) / float(k)
    else:
        if w.shape[0] < 2:
            return 0.0
        val = float(0.5 * np.abs(np.diff(w, axis=0)).sum(axis=1).mean())
    if not np.isfinite(val):
        return 1.0
    return float(np.clip(val, 0.0, 1.0))


def compute_pairwise_abs_rank_corr(
    factor_a: pd.DataFrame,
    factor_b: pd.DataFrame,
    min_assets: int = 3,
) -> float:
    """Compute time-mean cross-sectional ``|Spearman rho(a_t, b_t)|``."""
    rho = fast_rank_ic(factor_a, factor_b, min_assets=min_assets).dropna()
    if rho.empty:
        return 0.0
    val = float(rho.abs().mean())
    return val if np.isfinite(val) else 0.0


def compute_max_library_corr(
    factor_df: pd.DataFrame,
    library: Mapping[str, pd.DataFrame],
    min_assets: int = 3,
) -> float:
    """Maximum time-mean cross-sectional Spearman ``|rho|`` against a factor library."""
    if not library:
        return 0.0
    max_c = 0.0
    for lib_df in library.values():
        c = compute_pairwise_abs_rank_corr(factor_df, lib_df, min_assets=min_assets)
        if c > max_c:
            max_c = c
    return max_c


def _check_factor_degenerate_array(
    arr: np.ndarray,
    avail_arr: Optional[np.ndarray] = None,
    *,
    max_nan_fraction: float = 0.5,
    max_zero_std_fraction: float = 0.5,
) -> Optional[str]:
    """Vectorized degeneracy check on an aligned 2D float array."""
    if arr.size == 0:
        return "empty_panel"

    finite = np.isfinite(arr)
    if avail_arr is not None:
        denom = int(avail_arr.sum())
        if denom == 0:
            return "no_available_cells"
        nan_frac = 1.0 - float((finite & avail_arr).sum()) / float(denom)
    else:
        nan_frac = 1.0 - float(finite.sum()) / float(arr.size)

    if nan_frac > max_nan_fraction:
        return f"nan_fraction={nan_frac:.3f}>{max_nan_fraction}"

    finite_vals = arr[finite]
    if finite_vals.size < 2 or float(np.std(finite_vals)) <= 1e-12:
        return "constant_panel"

    n_dates = arr.shape[0]
    row_cnt = finite.sum(axis=1)
    row_sum = np.where(finite, arr, 0.0).sum(axis=1)
    row_mean = np.where(row_cnt >= 2, row_sum / np.maximum(row_cnt, 1), 0.0)
    diff = np.where(finite, arr - row_mean[:, None], 0.0)
    row_var = np.where(
        row_cnt >= 2,
        np.einsum("ij,ij->i", diff, diff) / np.maximum(row_cnt, 1),
        0.0,
    )
    zero_std_dates = int(((row_cnt < 2) | (np.sqrt(row_var) <= 1e-12)).sum())

    zero_std_frac = float(zero_std_dates) / float(n_dates)
    if zero_std_frac > max_zero_std_fraction:
        return f"zero_std_fraction={zero_std_frac:.3f}>{max_zero_std_fraction}"

    return None


def check_factor_degenerate(
    factor_df: pd.DataFrame,
    availability_mask: Optional[pd.DataFrame] = None,
    *,
    max_nan_fraction: float = 0.5,
    max_zero_std_fraction: float = 0.5,
) -> Optional[str]:
    """Return a non-empty rejection reason if ``factor_df`` is degenerate, else None."""
    arr = factor_df.to_numpy(dtype=np.float64, copy=False)
    avail_arr: Optional[np.ndarray] = None
    if availability_mask is not None:
        if (
            availability_mask.index.equals(factor_df.index)
            and availability_mask.columns.equals(factor_df.columns)
        ):
            avail_arr = availability_mask.to_numpy(dtype=bool, copy=False)
        else:
            avail_arr = (
                availability_mask.reindex(
                    index=factor_df.index, columns=factor_df.columns
                )
                .fillna(False)
                .to_numpy(dtype=bool)
            )
    return _check_factor_degenerate_array(
        arr,
        avail_arr,
        max_nan_fraction=max_nan_fraction,
        max_zero_std_fraction=max_zero_std_fraction,
    )


@dataclass
class _FitnessContext:
    """Pre-aligned, pre-ranked discovery context shared across all GP candidates."""

    index: pd.Index
    columns: pd.Index
    avail_arr: np.ndarray
    fwd_rp: _RankedPanel
    lib_rps: List[_RankedPanel]
    regime_weights_arr: Optional[np.ndarray]

    @classmethod
    def build(
        cls,
        index: pd.Index,
        columns: pd.Index,
        avail_arr: np.ndarray,
        forward_returns_df: pd.DataFrame,
        library: Optional[Mapping[str, pd.DataFrame]] = None,
        regime_weights: Optional[pd.Series] = None,
    ) -> "_FitnessContext":
        if (
            forward_returns_df.index.equals(index)
            and forward_returns_df.columns.equals(columns)
        ):
            fwd_arr = forward_returns_df.to_numpy(dtype=np.float64, copy=False)
        else:
            fwd_arr = forward_returns_df.reindex(index=index, columns=columns).to_numpy(
                dtype=np.float64, copy=False
            )
        fwd_rp = _build_ranked_panel(fwd_arr)

        lib_rps: List[_RankedPanel] = []
        if library:
            for lib_df in library.values():
                if lib_df.index.equals(index) and lib_df.columns.equals(columns):
                    lib_arr = lib_df.to_numpy(dtype=np.float64, copy=False)
                else:
                    lib_arr = lib_df.reindex(index=index, columns=columns).to_numpy(
                        dtype=np.float64, copy=False
                    )
                lib_rps.append(_build_ranked_panel(lib_arr))

        rw_arr: Optional[np.ndarray] = None
        if regime_weights is not None:
            rw_arr = np.clip(
                regime_weights.reindex(index).fillna(0.0).to_numpy(dtype=np.float64),
                0.0,
                np.inf,
            )

        return cls(
            index=index,
            columns=columns,
            avail_arr=avail_arr,
            fwd_rp=fwd_rp,
            lib_rps=lib_rps,
            regime_weights_arr=rw_arr,
        )


def evaluate_factor_fitness_cached(
    factor_arr: np.ndarray,
    ctx: _FitnessContext,
    *,
    node_count: int,
    lambda_turnover: float = 0.5,
    lambda_corr: float = 1.0,
    lambda_length: float = 0.05,
    max_abs_corr: float = 0.6,
    max_nodes: int = 30,
    min_assets: int = 3,
    max_nan_fraction: float = 0.5,
    max_zero_std_fraction: float = 0.5,
    holding_period: int = 1,
) -> Tuple[FitnessResult, Optional[_RankedPanel]]:
    """Fast cached fitness evaluation operating directly on aligned 2D NumPy arrays."""
    reason = _check_factor_degenerate_array(
        factor_arr,
        ctx.avail_arr,
        max_nan_fraction=max_nan_fraction,
        max_zero_std_fraction=max_zero_std_fraction,
    )
    if reason is not None:
        return (
            FitnessResult(
                fitness=-np.inf,
                mean_ic=0.0,
                std_ic=0.0,
                daily_ir=0.0,
                sign=1.0,
                turnover=1.0,
                max_corr=0.0,
                node_count=int(node_count),
                n_obs=0,
                rejected=True,
                reject_reason=reason,
            ),
            None,
        )

    cand_rp = _build_ranked_panel(factor_arr)
    ic_arr = _spearman_rows_cached(
        cand_rp, ctx.fwd_rp, min_assets=min_assets, constant_value=0.0
    )
    ic_mask = np.isfinite(ic_arr)
    ic_vals = ic_arr[ic_mask]
    n_obs = int(ic_vals.size)
    if n_obs < 2:
        return (
            FitnessResult(
                fitness=-np.inf,
                mean_ic=0.0,
                std_ic=0.0,
                daily_ir=0.0,
                sign=1.0,
                turnover=1.0,
                max_corr=0.0,
                node_count=int(node_count),
                n_obs=n_obs,
                rejected=True,
                reject_reason="insufficient_ic_obs",
            ),
            None,
        )

    if ctx.regime_weights_arr is not None:
        rw = ctx.regime_weights_arr[ic_mask]
        w_sum = float(rw.sum())
        if w_sum > 1e-12:
            rw_norm = rw / w_sum
            mean_ic = float(np.dot(rw_norm, ic_vals))
            var_ic = float(np.dot(rw_norm, (ic_vals - mean_ic) ** 2))
            std_ic = float(np.sqrt(max(var_ic, 0.0)))
        else:
            mean_ic = float(np.mean(ic_vals))
            std_ic = float(np.std(ic_vals, ddof=1))
    else:
        mean_ic = float(np.mean(ic_vals))
        std_ic = float(np.std(ic_vals, ddof=1))

    daily_ir = float(mean_ic / std_ic) if std_ic > 1e-12 else 0.0
    sign = 1.0 if mean_ic >= 0.0 else -1.0

    turnover = _turnover_from_ranked(cand_rp, holding_period=holding_period)

    max_corr = 0.0
    for lib_rp in ctx.lib_rps:
        rho = _spearman_rows_cached(
            cand_rp, lib_rp, min_assets=min_assets, constant_value=0.0
        )
        valid_rho = rho[np.isfinite(rho)]
        c = float(np.abs(valid_rho).mean()) if valid_rho.size > 0 else 0.0
        if np.isfinite(c) and c > max_corr:
            max_corr = c

    corr_denom = max(1.0 - float(max_abs_corr), 1e-9)
    corr_pen = max(0.0, max_corr - float(max_abs_corr)) / corr_denom
    len_pen = float(node_count) / float(max(max_nodes, 1))

    fitness = (
        abs(mean_ic) * float(np.sqrt(abs(daily_ir)))
        - float(lambda_turnover) * turnover
        - float(lambda_corr) * corr_pen
        - float(lambda_length) * len_pen
    )
    if not np.isfinite(fitness):
        fitness = -np.inf

    res = FitnessResult(
        fitness=float(fitness),
        mean_ic=mean_ic,
        std_ic=std_ic,
        daily_ir=daily_ir,
        sign=sign,
        turnover=turnover,
        max_corr=max_corr,
        node_count=int(node_count),
        n_obs=n_obs,
        rejected=not np.isfinite(fitness),
        reject_reason="" if np.isfinite(fitness) else "non_finite_fitness",
    )
    return res, (cand_rp if np.isfinite(fitness) else None)


def evaluate_factor_fitness(
    factor_df: pd.DataFrame,
    forward_returns_df: pd.DataFrame,
    *,
    node_count: int,
    library: Optional[Mapping[str, pd.DataFrame]] = None,
    availability_mask: Optional[pd.DataFrame] = None,
    lambda_turnover: float = 0.5,
    lambda_corr: float = 1.0,
    lambda_length: float = 0.05,
    max_abs_corr: float = 0.6,
    max_nodes: int = 30,
    min_assets: int = 3,
    max_nan_fraction: float = 0.5,
    max_zero_std_fraction: float = 0.5,
    holding_period: int = 1,
    regime_weights: Optional[pd.Series] = None,
) -> FitnessResult:
    """Evaluate multi-objective GP fitness on discovery dates.

    Formula::

        F = |IC| * sqrt(|IR_daily|)
            - lambda_turnover * TO
            - lambda_corr * max(0, C - max_abs_corr) / (1 - max_abs_corr)
            - lambda_length * (node_count / max_nodes)
    """
    reason = check_factor_degenerate(
        factor_df,
        availability_mask=availability_mask,
        max_nan_fraction=max_nan_fraction,
        max_zero_std_fraction=max_zero_std_fraction,
    )
    if reason is not None:
        return FitnessResult(
            fitness=-np.inf,
            mean_ic=0.0,
            std_ic=0.0,
            daily_ir=0.0,
            sign=1.0,
            turnover=1.0,
            max_corr=0.0,
            node_count=int(node_count),
            n_obs=0,
            rejected=True,
            reject_reason=reason,
        )

    ic_series = fast_rank_ic(factor_df, forward_returns_df, min_assets=min_assets).dropna()
    n_obs = len(ic_series)
    if n_obs < 2:
        return FitnessResult(
            fitness=-np.inf,
            mean_ic=0.0,
            std_ic=0.0,
            daily_ir=0.0,
            sign=1.0,
            turnover=1.0,
            max_corr=0.0,
            node_count=int(node_count),
            n_obs=n_obs,
            rejected=True,
            reject_reason="insufficient_ic_obs",
        )

    if regime_weights is not None:
        rw = regime_weights.reindex(ic_series.index).fillna(0.0).to_numpy(dtype=float)
        rw = np.clip(rw, 0.0, np.inf)
        w_sum = float(rw.sum())
        if w_sum > 1e-12:
            rw_norm = rw / w_sum
            ic_vals = ic_series.to_numpy(dtype=float)
            mean_ic = float(np.dot(rw_norm, ic_vals))
            var_ic = float(np.dot(rw_norm, (ic_vals - mean_ic) ** 2))
            std_ic = float(np.sqrt(max(var_ic, 0.0)))
        else:
            mean_ic = float(ic_series.mean())
            std_ic = float(ic_series.std(ddof=1))
    else:
        mean_ic = float(ic_series.mean())
        std_ic = float(ic_series.std(ddof=1))
    daily_ir = float(mean_ic / std_ic) if std_ic > 1e-12 else 0.0
    sign = 1.0 if mean_ic >= 0.0 else -1.0

    turnover = compute_factor_turnover(factor_df, holding_period=holding_period)
    max_corr = compute_max_library_corr(factor_df, library or {}, min_assets=min_assets)

    corr_denom = max(1.0 - float(max_abs_corr), 1e-9)
    corr_pen = max(0.0, max_corr - float(max_abs_corr)) / corr_denom
    len_pen = float(node_count) / float(max(max_nodes, 1))

    fitness = (
        abs(mean_ic) * float(np.sqrt(abs(daily_ir)))
        - float(lambda_turnover) * turnover
        - float(lambda_corr) * corr_pen
        - float(lambda_length) * len_pen
    )
    if not np.isfinite(fitness):
        fitness = -np.inf

    return FitnessResult(
        fitness=float(fitness),
        mean_ic=mean_ic,
        std_ic=std_ic,
        daily_ir=daily_ir,
        sign=sign,
        turnover=turnover,
        max_corr=max_corr,
        node_count=int(node_count),
        n_obs=n_obs,
        rejected=not np.isfinite(fitness),
        reject_reason="" if np.isfinite(fitness) else "non_finite_fitness",
    )


def build_seed_library(ohlcv: Mapping[str, pd.DataFrame]) -> Dict[str, pd.DataFrame]:
    """Build baseline seed factors for GP novelty/correlation regularization.

    Includes ``momentum_1m_1w`` (``common.daily_factors``) plus two classic
    WorldQuant-style price/volume signals from ``common.alpha101_operators``.
    """
    close = ohlcv["close"].astype(float)
    volume = ohlcv["volume"].astype(float)
    avail = close.notna()

    def _mask(df: pd.DataFrame) -> pd.DataFrame:
        out = df.replace([np.inf, -np.inf], np.nan)
        return out.where(avail)

    prev_c5 = ts_delay(close, 5)
    rev_5d = -ts_delta(close, 5) / prev_c5.where(prev_c5.abs() > 1e-12)
    vp_corr10 = -ts_corr(cs_rank(close), cs_rank(volume), 10)

    return {
        "seed_momentum_1m_1w": _mask(momentum_1m_1w(close)),
        "seed_reversal_5d": _mask(rev_5d),
        "seed_vp_corr_10d": _mask(vp_corr10),
    }


def _cross_sectional_residualize_array(
    y_mat: np.ndarray,
    x_mat: np.ndarray,
    *,
    min_assets: int = 3,
) -> np.ndarray:
    """Vectorized per-date cross-sectional OLS residualization of ``y_mat`` on ``x_mat``."""
    out = np.array(y_mat, dtype=np.float64, copy=True)
    m = np.isfinite(out) & np.isfinite(x_mat)
    cnt = m.sum(axis=1)
    active = cnt >= min_assets
    if not active.any():
        return out
    ma = m[active]
    ya = out[active]
    xa = x_mat[active]
    ca = cnt[active].astype(np.float64)[:, None]
    mean_x = np.where(ma, xa, 0.0).sum(axis=1, keepdims=True) / ca
    mean_y = np.where(ma, ya, 0.0).sum(axis=1, keepdims=True) / ca
    xm = np.where(ma, xa - mean_x, 0.0)
    ym = np.where(ma, ya - mean_y, 0.0)
    denom = np.einsum("ij,ij->i", xm, xm)
    good = denom > 1e-15
    if good.any():
        beta = np.zeros(denom.shape[0], dtype=np.float64)
        beta[good] = np.einsum("ij,ij->i", xm[good], ym[good]) / denom[good]
        ya = np.where(ma & good[:, None], ya - beta[:, None] * xm, ya)
        out[active] = ya
    return out


def _cross_sectional_residualize(
    target_df: pd.DataFrame,
    factor_df: pd.DataFrame,
    *,
    min_assets: int = 3,
) -> pd.DataFrame:
    """Cross-sectionally regress out ``factor_df`` from ``target_df`` per date."""
    if (
        target_df.index.equals(factor_df.index)
        and target_df.columns.equals(factor_df.columns)
    ):
        y_res = _cross_sectional_residualize_array(
            target_df.to_numpy(dtype=np.float64, copy=False),
            factor_df.to_numpy(dtype=np.float64, copy=False),
            min_assets=min_assets,
        )
        return pd.DataFrame(y_res, index=target_df.index, columns=target_df.columns)

    common_idx = target_df.index.intersection(factor_df.index)
    common_cols = target_df.columns.intersection(factor_df.columns)
    y_mat = target_df.loc[common_idx, common_cols].to_numpy(dtype=np.float64, copy=False)
    x_mat = factor_df.loc[common_idx, common_cols].to_numpy(dtype=np.float64, copy=False)
    y_res = _cross_sectional_residualize_array(y_mat, x_mat, min_assets=min_assets)
    out = target_df.copy()
    out.loc[common_idx, common_cols] = y_res
    return out


def select_top_k_factors(
    candidates: Sequence[SelectedFactor],
    *,
    top_k: int = 10,
    max_abs_corr: float = 0.6,
    seed_library: Optional[Mapping[str, pd.DataFrame]] = None,
    min_assets: int = 3,
    forward_returns_df: Optional[pd.DataFrame] = None,
    min_discovery_t: float = 0.0,
    sequential_residual: bool = False,
    require_half_sign_consistency: bool = False,
    _precomputed_ranks: Optional[Mapping[int, _RankedPanel]] = None,
) -> List[SelectedFactor]:
    """Greedily select up to ``top_k`` non-redundant factors with ``C <= max_abs_corr``.

    Supports:
    - ``min_discovery_t``: minimum discovery ``|t_stat|`` gate.
    - ``require_half_sign_consistency``: require first-half and second-half discovery
      mean RankIC to share the same non-zero sign.
    - ``sequential_residual``: after each accepted factor, cross-sectionally
      residualize ``forward_returns_df`` against that factor before scoring/picking
      the next factor, and penalize collinearity against the growing ``active_lib``.
    """
    valid = [c for c in candidates if np.isfinite(c.fitness)]
    ranked = sorted(valid, key=lambda c: (-c.fitness, c.expression))

    if not ranked:
        return []

    if forward_returns_df is not None:
        ref_index = forward_returns_df.index
        ref_columns = forward_returns_df.columns
    else:
        ref_index = ranked[0].panel.index
        ref_columns = ranked[0].panel.columns

    rp_cache: Dict[int, _RankedPanel] = (
        dict(_precomputed_ranks) if _precomputed_ranks is not None else {}
    )

    def _get_rp(panel: pd.DataFrame) -> Optional[_RankedPanel]:
        pid = id(panel)
        cached = rp_cache.get(pid)
        if cached is not None:
            if panel.index.equals(ref_index) and panel.columns.equals(ref_columns):
                return cached
            return None
        if panel.index.equals(ref_index) and panel.columns.equals(ref_columns):
            rp = _build_ranked_panel(panel.to_numpy(dtype=np.float64, copy=False))
            rp_cache[pid] = rp
            return rp
        return None

    def _pairwise_abs_corr(
        panel_a: pd.DataFrame,
        rp_a: Optional[_RankedPanel],
        panel_b: pd.DataFrame,
        rp_b: Optional[_RankedPanel],
    ) -> float:
        if rp_a is not None and rp_b is not None:
            rho = _spearman_rows_cached(
                rp_a, rp_b, min_assets=min_assets, constant_value=0.0
            )
            valid_rho = rho[np.isfinite(rho)]
            if valid_rho.size == 0:
                return 0.0
            val = float(np.abs(valid_rho).mean())
            return val if np.isfinite(val) else 0.0
        return compute_pairwise_abs_rank_corr(panel_a, panel_b, min_assets=min_assets)

    if require_half_sign_consistency and forward_returns_df is not None and len(forward_returns_df) >= 4:
        mid = len(forward_returns_df) // 2
        d1 = forward_returns_df.iloc[:mid]
        d2 = forward_returns_df.iloc[mid:]
        fwd_rp = _get_rp(forward_returns_df)
        filtered: List[SelectedFactor] = []
        for cand in ranked:
            cand_rp = _get_rp(cand.panel)
            if cand_rp is not None and fwd_rp is not None:
                ic_full = _spearman_rows_cached(
                    cand_rp, fwd_rp, min_assets=min_assets, constant_value=0.0
                )
                ic1 = ic_full[:mid]
                ic1 = ic1[np.isfinite(ic1)]
                ic2 = ic_full[mid:]
                ic2 = ic2[np.isfinite(ic2)]
                m1 = float(ic1.mean()) if ic1.size > 0 else 0.0
                m2 = float(ic2.mean()) if ic2.size > 0 else 0.0
            else:
                ic1_s = fast_rank_ic(cand.panel, d1, min_assets=min_assets).dropna()
                ic2_s = fast_rank_ic(cand.panel, d2, min_assets=min_assets).dropna()
                m1 = float(ic1_s.mean()) if not ic1_s.empty else 0.0
                m2 = float(ic2_s.mean()) if not ic2_s.empty else 0.0
            if m1 * m2 > 0.0:
                filtered.append(cand)
        ranked = filtered

    accepted: List[SelectedFactor] = []
    active_lib_items: List[Tuple[pd.DataFrame, Optional[_RankedPanel]]] = (
        [(lib_df, _get_rp(lib_df)) for lib_df in seed_library.values()]
        if seed_library
        else []
    )

    if sequential_residual and forward_returns_df is not None:
        # Step 1: Pre-filter pool against seed_library ONCE with permanent monotonic pruning
        pool: List[SelectedFactor] = []
        for cand in ranked:
            cand_rp = _get_rp(cand.panel)
            redundant = False
            for lib_df, lib_rp in active_lib_items:
                if _pairwise_abs_corr(cand.panel, cand_rp, lib_df, lib_rp) > max_abs_corr:
                    redundant = True
                    break
            if not redundant:
                pool.append(cand)

        residual_y_arr = forward_returns_df.to_numpy(dtype=np.float64, copy=True)
        residual_y_df: Optional[pd.DataFrame] = None
        scores_dirty = True
        pool_scores: List[float] = []

        while pool and len(accepted) < top_k:
            if scores_dirty:
                res_y_rp = _build_ranked_panel(residual_y_arr)
                pool_scores = []
                for cand in pool:
                    cand_rp = _get_rp(cand.panel)
                    if cand_rp is not None:
                        ic_arr = _spearman_rows_cached(
                            cand_rp, res_y_rp, min_assets=min_assets, constant_value=0.0
                        )
                        ic_vals = ic_arr[np.isfinite(ic_arr)]
                    else:
                        if residual_y_df is None:
                            residual_y_df = pd.DataFrame(
                                residual_y_arr, index=ref_index, columns=ref_columns
                            )
                        ic_vals = (
                            fast_rank_ic(cand.panel, residual_y_df, min_assets=min_assets)
                            .dropna()
                            .to_numpy(dtype=np.float64)
                        )
                    if ic_vals.size < 2:
                        pool_scores.append(-np.inf)
                        continue
                    m_ic = float(np.mean(ic_vals))
                    sd_ic = float(np.std(ic_vals, ddof=1))
                    ir = abs(m_ic / sd_ic) if sd_ic > 1e-12 else 0.0
                    pool_scores.append(abs(m_ic) * float(np.sqrt(ir)))
                scores_dirty = False

            best_idx: Optional[int] = None
            best_score = -np.inf
            for idx, score in enumerate(pool_scores):
                if score > best_score:
                    best_score = score
                    best_idx = idx
            if best_idx is None:
                break

            chosen = pool.pop(best_idx)
            pool_scores.pop(best_idx)
            ic_sum = factor_ic_summary(chosen.panel, forward_returns_df, min_assets=min_assets)
            if min_discovery_t > 0.0 and abs(float(ic_sum.get("t_stat", 0.0))) < float(min_discovery_t):
                continue

            chosen.ic_summary = ic_sum
            accepted.append(chosen)
            if len(accepted) >= top_k or not pool:
                break

            chosen_rp = _get_rp(chosen.panel)
            # Prune surviving pool ONLY against the newly accepted factor
            next_pool: List[SelectedFactor] = []
            for cand in pool:
                if _pairwise_abs_corr(cand.panel, _get_rp(cand.panel), chosen.panel, chosen_rp) <= max_abs_corr:
                    next_pool.append(cand)
            pool = next_pool

            if chosen_rp is not None:
                residual_y_arr = _cross_sectional_residualize_array(
                    residual_y_arr, chosen_rp.values, min_assets=min_assets
                )
                residual_y_df = None
            else:
                residual_y_df = _cross_sectional_residualize(
                    pd.DataFrame(residual_y_arr, index=ref_index, columns=ref_columns),
                    chosen.panel,
                    min_assets=min_assets,
                )
                residual_y_arr = residual_y_df.to_numpy(dtype=np.float64, copy=True)
            scores_dirty = True

        return accepted

    for cand in ranked:
        if len(accepted) >= top_k:
            break
        cand_rp = _get_rp(cand.panel)
        redundant = False
        for lib_df, lib_rp in active_lib_items:
            if _pairwise_abs_corr(cand.panel, cand_rp, lib_df, lib_rp) > max_abs_corr:
                redundant = True
                break
        if redundant:
            continue
        if forward_returns_df is not None:
            ic_sum = factor_ic_summary(
                cand.panel, forward_returns_df, min_assets=min_assets
            )
            if min_discovery_t > 0.0 and abs(float(ic_sum.get("t_stat", 0.0))) < float(min_discovery_t):
                continue
            cand.ic_summary = ic_sum
        elif min_discovery_t > 0.0 and cand.fitness_result is not None:
            approx_t = abs(float(cand.fitness_result.daily_ir)) * float(
                np.sqrt(max(cand.fitness_result.n_obs, 1))
            )
            if approx_t < float(min_discovery_t):
                continue
        accepted.append(cand)
        active_lib_items.append((cand.panel, cand_rp))

    return accepted


def check_episode_sign_consistency(
    factor_df: pd.DataFrame,
    forward_returns_df: pd.DataFrame,
    *,
    n_episodes: int = 3,
    min_consistent: int = 2,
    min_assets: int = 3,
) -> bool:
    """Verify factor RankIC maintains consistent sign across >= ``min_consistent`` episodes (ML8)."""
    ic_s = fast_rank_ic(factor_df, forward_returns_df, min_assets=min_assets).dropna()
    if len(ic_s) < max(4, n_episodes * 2):
        return False
    overall_mean = float(ic_s.mean())
    if abs(overall_mean) <= 1e-12:
        return False
    overall_sign = 1.0 if overall_mean > 0.0 else -1.0
    chunks = np.array_split(ic_s.to_numpy(dtype=float), max(1, int(n_episodes)))
    consistent = sum(
        1 for ch in chunks
        if len(ch) > 0 and (float(np.mean(ch)) * overall_sign > 0.0)
    )
    return consistent >= int(min_consistent)
