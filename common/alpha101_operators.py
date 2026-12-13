"""Vectorized mathematical operators for WorldQuant 101 Formulaic Alphas.

Academic Grounding:
Kakushadze, Zura. "101 Formulaic Alphas." Wilmott Magazine 2016.84 (2016): 72-81.
arXiv:1601.00991 (2015).

This module implements the complete mathematical operator algebra described in
Section A.1 of Kakushadze (2015):
1. Time-series operators (ts_*): rolling windows along the time axis (rows) for each symbol.
2. Cross-sectional operators (cs_*): cross-sectional ranking, scaling, demeaning,
   and industry neutralization across symbols (columns) for each timestamp.
3. Element-wise math operators: signed_power, ternary conditional, VWAP proxy, ADV.

Implementation Philosophy:
- High performance: Fully vectorized Pandas and NumPy expressions with zero row loops.
- Numerical safety: Safeguarded against zero division, negative base fractional powers,
  and flat/constant price series.
- Seamless DataFrame contract: Preserves DatetimeIndex and symbol columns throughout.
"""

from typing import Dict, List, Optional, Sequence, Union
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
import pandas as pd
from scipy.ndimage import maximum_filter1d, minimum_filter1d


# =============================================================================
# Pure-NumPy 2D Array Kernels (Single Source of Truth)
# =============================================================================

def _first_finite_per_col(arr: np.ndarray) -> np.ndarray:
    """Strictly causal per-column shift: first finite value in each column (else 0.0)."""
    finite = np.isfinite(arr)
    has_any = finite.any(axis=0)
    first_idx = np.argmax(finite, axis=0)
    return np.where(has_any, arr[first_idx, np.arange(arr.shape[1])], 0.0)


def _np_ts_delay(arr: np.ndarray, w: int) -> np.ndarray:
    w = max(1, int(w))
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if w < arr.shape[0]:
        out[w:] = arr[:-w]
    return out


def _np_ts_delta(arr: np.ndarray, w: int) -> np.ndarray:
    w = max(1, int(w))
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if w < arr.shape[0]:
        out[w:] = arr[w:] - arr[:-w]
    return out


def _apply_causal_inf_fallback_unary(
    arr: np.ndarray,
    out: np.ndarray,
    w: int,
    op_name: str,
) -> np.ndarray:
    """Apply pandas rolling fallback ONLY on columns with ±inf and rows >= first ±inf."""
    inf_mask = np.isinf(arr)
    if not inf_mask.any():
        return out
    inf_cols = np.flatnonzero(inf_mask.any(axis=0))
    sub_df = pd.DataFrame(arr[:, inf_cols], copy=False)
    if op_name == "max":
        pd_res = sub_df.rolling(w, min_periods=1).max().to_numpy(dtype=np.float64)
    elif op_name == "min":
        pd_res = sub_df.rolling(w, min_periods=1).min().to_numpy(dtype=np.float64)
    elif op_name == "sum":
        pd_res = sub_df.rolling(w, min_periods=1).sum().to_numpy(dtype=np.float64)
    elif op_name == "mean":
        pd_res = sub_df.rolling(w, min_periods=1).mean().to_numpy(dtype=np.float64)
    elif op_name == "std":
        pd_res = sub_df.rolling(w, min_periods=2).std().fillna(0.0).to_numpy(dtype=np.float64)
    else:
        raise ValueError(f"Unknown op_name: {op_name!r}")
    for k, j in enumerate(inf_cols):
        first_t = int(np.argmax(inf_mask[:, j]))
        out[first_t:, j] = pd_res[first_t:, k]
    return out


def _apply_causal_inf_fallback_binary(
    x: np.ndarray,
    y: np.ndarray,
    out: np.ndarray,
    w: int,
    mode: str,
) -> np.ndarray:
    """Apply pandas rolling corr/cov fallback ONLY on columns with ±inf and rows >= first ±inf."""
    inf_mask = np.isinf(x) | np.isinf(y)
    if not inf_mask.any():
        return out
    inf_cols = np.flatnonzero(inf_mask.any(axis=0))
    df_x = pd.DataFrame(x[:, inf_cols], copy=False)
    df_y = pd.DataFrame(y[:, inf_cols], copy=False)
    min_p = min(w, 2)
    if mode == "corr":
        pd_res = df_x.rolling(w, min_periods=min_p).corr(df_y).fillna(0.0).to_numpy(dtype=np.float64)
    else:
        pd_res = df_x.rolling(w, min_periods=min_p).cov(df_y).fillna(0.0).to_numpy(dtype=np.float64)
    for k, j in enumerate(inf_cols):
        first_t = int(np.argmax(inf_mask[:, j]))
        out[first_t:, j] = pd_res[first_t:, k]
    return out


def _np_ts_max(arr: np.ndarray, w: int) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0 or w <= 1:
        return arr.astype(np.float64, copy=True)
    filled = np.where(np.isfinite(arr), arr, -np.inf)
    res = maximum_filter1d(
        filled, size=w, axis=0, mode="constant", cval=-np.inf, origin=(w - 1) // 2
    )
    out = np.where(np.isneginf(res), np.nan, res)
    return _apply_causal_inf_fallback_unary(arr, out, w, "max")


def _np_ts_min(arr: np.ndarray, w: int) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0 or w <= 1:
        return arr.astype(np.float64, copy=True)
    filled = np.where(np.isfinite(arr), arr, np.inf)
    res = minimum_filter1d(
        filled, size=w, axis=0, mode="constant", cval=np.inf, origin=(w - 1) // 2
    )
    out = np.where(np.isposinf(res), np.nan, res)
    return _apply_causal_inf_fallback_unary(arr, out, w, "min")


def _np_ts_sum_mean(arr: np.ndarray, w: int, *, is_mean: bool) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0 or w <= 1:
        return arr.astype(np.float64, copy=True)
    valid = np.isfinite(arr)
    s = _first_finite_per_col(arr)
    with np.errstate(over="ignore", invalid="ignore"):
        xs = np.where(valid, arr - s[None, :], 0.0)
        cs_x = np.empty((T + 1, N), dtype=np.float64)
        cs_x[0] = 0.0
        np.cumsum(xs, axis=0, out=cs_x[1:])
        cs_abs = np.empty((T + 1, N), dtype=np.float64)
        cs_abs[0] = 0.0
        np.cumsum(np.abs(xs), axis=0, out=cs_abs[1:])
        cs_c = np.empty((T + 1, N), dtype=np.int64)
        cs_c[0] = 0
        np.cumsum(valid, axis=0, out=cs_c[1:])

        idx_lo = np.maximum(0, np.arange(T) - w + 1)
        cnt = cs_c[1:] - cs_c[idx_lo]
        win_xs = cs_x[1:] - cs_x[idx_lo]
        if is_mean:
            out = np.where(cnt >= 1, win_xs / np.maximum(cnt, 1.0) + s[None, :], np.nan)
        else:
            out = np.where(cnt >= 1, win_xs + cnt * s[None, :], np.nan)

        bad = (cnt >= 1) & (
            (~np.isfinite(win_xs))
            | (~np.isfinite(out))
            | ((cs_abs[1:] > 0.0) & (np.abs(win_xs) <= 1e-3 * cs_abs[1:]))
        )

    n_bad = int(bad.sum())
    if n_bad > 0:
        if n_bad <= 2000 or T < w:
            ts_idx, js_idx = np.nonzero(bad)
            for t, j in zip(ts_idx, js_idx):
                sub = arr[max(0, t - w + 1) : t + 1, j]
                sub = sub[np.isfinite(sub)]
                if sub.size >= 1:
                    out[t, j] = float(sub.mean()) if is_mean else float(sub.sum())
                else:
                    out[t, j] = np.nan
        else:
            if bad[: w - 1].any():
                ts_idx, js_idx = np.nonzero(bad[: w - 1])
                for t, j in zip(ts_idx, js_idx):
                    sub = arr[: t + 1, j]
                    sub = sub[np.isfinite(sub)]
                    if sub.size >= 1:
                        out[t, j] = float(sub.mean()) if is_mean else float(sub.sum())
                    else:
                        out[t, j] = np.nan
            bad_rows = np.flatnonzero(bad[w - 1 :].any(axis=1))
            if bad_rows.size > 0:
                w_view = sliding_window_view(arr, w, axis=0)
                chunk = max(16, 4_000_000 // max(N * w, 1))
                for start in range(0, bad_rows.size, chunk):
                    r_idx = bad_rows[start : start + chunk]
                    win = w_view[r_idx]
                    vm = np.isfinite(win)
                    c_w = vm.sum(axis=2)
                    s_w = np.where(vm, win, 0.0).sum(axis=2)
                    if is_mean:
                        val_w = np.where(c_w >= 1, s_w / np.maximum(c_w, 1.0), np.nan)
                    else:
                        val_w = np.where(c_w >= 1, s_w, np.nan)
                    row_mask = bad[r_idx + (w - 1)]
                    out_slice = out[r_idx + (w - 1)]
                    out_slice[row_mask] = val_w[row_mask]
                    out[r_idx + (w - 1)] = out_slice

    return _apply_causal_inf_fallback_unary(arr, out, w, "mean" if is_mean else "sum")


def _np_ts_sum(arr: np.ndarray, w: int) -> np.ndarray:
    return _np_ts_sum_mean(arr, w, is_mean=False)


def _np_ts_mean(arr: np.ndarray, w: int) -> np.ndarray:
    return _np_ts_sum_mean(arr, w, is_mean=True)


def _np_ts_std(arr: np.ndarray, w: int) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0 or w < 2:
        return np.zeros((T, N), dtype=np.float64)
    valid = np.isfinite(arr)
    s = _first_finite_per_col(arr)
    with np.errstate(over="ignore", invalid="ignore"):
        xs = np.where(valid, arr - s[None, :], 0.0)
        cs_x = np.empty((T + 1, N), dtype=np.float64)
        cs_x[0] = 0.0
        np.cumsum(xs, axis=0, out=cs_x[1:])
        cs_xx = np.empty((T + 1, N), dtype=np.float64)
        cs_xx[0] = 0.0
        np.cumsum(xs * xs, axis=0, out=cs_xx[1:])
        cs_c = np.empty((T + 1, N), dtype=np.int64)
        cs_c[0] = 0
        np.cumsum(valid, axis=0, out=cs_c[1:])

        idx_lo = np.maximum(0, np.arange(T) - w + 1)
        cnt = cs_c[1:] - cs_c[idx_lo]
        sx = cs_x[1:] - cs_x[idx_lo]
        sxx_raw = cs_xx[1:] - cs_xx[idx_lo]
        sxx = sxx_raw - (sx * sx) / np.maximum(cnt, 1.0)

        out = np.where(cnt >= 2, np.sqrt(np.maximum(sxx, 0.0) / np.maximum(cnt - 1.0, 1.0)), 0.0)

        bad = (cnt >= 2) & (
            (~np.isfinite(sxx))
            | (~np.isfinite(out))
            | ((cs_xx[1:] > 0.0) & (sxx <= 1e-3 * cs_xx[1:]))
        )

    n_bad = int(bad.sum())
    if n_bad > 0:
        if n_bad <= 2000 or T < w:
            ts_idx, js_idx = np.nonzero(bad)
            for t, j in zip(ts_idx, js_idx):
                sub = arr[max(0, t - w + 1) : t + 1, j]
                sub = sub[np.isfinite(sub)]
                if sub.size < 2 or float(sub.min()) == float(sub.max()):
                    out[t, j] = 0.0
                else:
                    d = sub - sub.mean()
                    scale = float(np.max(np.abs(d)))
                    if scale == 0.0:
                        out[t, j] = 0.0
                    else:
                        ds = d / scale
                        out[t, j] = scale * np.sqrt(float(np.dot(ds, ds)) / float(sub.size - 1))
        else:
            if bad[: w - 1].any():
                ts_idx, js_idx = np.nonzero(bad[: w - 1])
                for t, j in zip(ts_idx, js_idx):
                    sub = arr[: t + 1, j]
                    sub = sub[np.isfinite(sub)]
                    if sub.size < 2 or float(sub.min()) == float(sub.max()):
                        out[t, j] = 0.0
                    else:
                        d = sub - sub.mean()
                        scale = float(np.max(np.abs(d)))
                        if scale == 0.0:
                            out[t, j] = 0.0
                        else:
                            ds = d / scale
                            out[t, j] = scale * np.sqrt(float(np.dot(ds, ds)) / float(sub.size - 1))
            bad_rows = np.flatnonzero(bad[w - 1 :].any(axis=1))
            if bad_rows.size > 0:
                w_view = sliding_window_view(arr, w, axis=0)
                chunk = max(16, 4_000_000 // max(N * w, 1))
                for start in range(0, bad_rows.size, chunk):
                    r_idx = bad_rows[start : start + chunk]
                    win = w_view[r_idx]  # (B, N, w)
                    vm = np.isfinite(win)
                    c_w = vm.sum(axis=2, keepdims=True)
                    w_min = np.where(vm, win, np.inf).min(axis=2)
                    w_max = np.where(vm, win, -np.inf).max(axis=2)
                    is_const = w_min == w_max
                    m_w = np.where(vm, win, 0.0).sum(axis=2, keepdims=True) / np.maximum(c_w, 1.0)
                    d_w = np.where(vm, win - m_w, 0.0)
                    scale = np.max(np.abs(d_w), axis=2, keepdims=True)
                    safe_scale = np.where(scale > 0.0, scale, 1.0)
                    ds_w = d_w / safe_scale
                    ss_w = (ds_w * ds_w).sum(axis=2)
                    c2 = c_w[:, :, 0]
                    ok_w = (c2 >= 2) & (~is_const) & (scale[:, :, 0] > 0.0)
                    std_w = np.where(
                        ok_w,
                        scale[:, :, 0] * np.sqrt(ss_w / np.maximum(c2 - 1.0, 1.0)),
                        0.0,
                    )
                    row_mask = bad[r_idx + (w - 1)]
                    out_slice = out[r_idx + (w - 1)]
                    out_slice[row_mask] = std_w[row_mask]
                    out[r_idx + (w - 1)] = out_slice
    return _apply_causal_inf_fallback_unary(arr, out, w, "std")


def _np_ts_corr_cov(x: np.ndarray, y: np.ndarray, w: int, *, mode: str) -> np.ndarray:
    T, N = x.shape
    if T == 0 or N == 0 or w < 2:
        return np.zeros((T, N), dtype=np.float64)

    valid = np.isfinite(x) & np.isfinite(y)
    x_v = np.where(valid, x, np.nan)
    y_v = np.where(valid, y, np.nan)
    sx0 = _first_finite_per_col(x_v)
    sy0 = _first_finite_per_col(y_v)
    with np.errstate(over="ignore", invalid="ignore"):
        xs = np.where(valid, x - sx0[None, :], 0.0)
        ys = np.where(valid, y - sy0[None, :], 0.0)

        cs_x = np.empty((T + 1, N), dtype=np.float64)
        cs_y = np.empty((T + 1, N), dtype=np.float64)
        cs_xx = np.empty((T + 1, N), dtype=np.float64)
        cs_yy = np.empty((T + 1, N), dtype=np.float64)
        cs_xy = np.empty((T + 1, N), dtype=np.float64)
        cs_c = np.empty((T + 1, N), dtype=np.int64)
        cs_x[0] = 0.0
        cs_y[0] = 0.0
        cs_xx[0] = 0.0
        cs_yy[0] = 0.0
        cs_xy[0] = 0.0
        cs_c[0] = 0
        np.cumsum(xs, axis=0, out=cs_x[1:])
        np.cumsum(ys, axis=0, out=cs_y[1:])
        np.cumsum(xs * xs, axis=0, out=cs_xx[1:])
        np.cumsum(ys * ys, axis=0, out=cs_yy[1:])
        np.cumsum(xs * ys, axis=0, out=cs_xy[1:])
        np.cumsum(valid, axis=0, out=cs_c[1:])

        idx_lo = np.maximum(0, np.arange(T) - w + 1)
        cnt = cs_c[1:] - cs_c[idx_lo]
        inv_cnt = 1.0 / np.maximum(cnt, 1.0)
        sx = cs_x[1:] - cs_x[idx_lo]
        sy = cs_y[1:] - cs_y[idx_lo]
        sxy = (cs_xy[1:] - cs_xy[idx_lo]) - sx * sy * inv_cnt

        scale_xy = np.sqrt(cs_xx[1:] * cs_yy[1:])
        if mode == "cov":
            out = np.where(cnt >= 2, sxy / np.maximum(cnt - 1.0, 1.0), 0.0)
            bad = (cnt >= 2) & (
                (~np.isfinite(sxy))
                | (~np.isfinite(out))
                | ((scale_xy > 0.0) & (np.abs(sxy) <= 1e-3 * scale_xy))
            )
        else:
            sxx = (cs_xx[1:] - cs_xx[idx_lo]) - sx * sx * inv_cnt
            syy = (cs_yy[1:] - cs_yy[idx_lo]) - sy * sy * inv_cnt
            denom = np.sqrt(np.maximum(sxx, 0.0) * np.maximum(syy, 0.0))
            ok = (cnt >= 2) & (denom > 0.0) & np.isfinite(denom) & np.isfinite(sxy)
            out = np.where(ok, np.clip(sxy / np.where(ok, denom, 1.0), -1.0, 1.0), 0.0)
            bad = (cnt >= 2) & (
                (~np.isfinite(sxx))
                | (~np.isfinite(syy))
                | (~np.isfinite(sxy))
                | ((cs_xx[1:] > 0.0) & (sxx <= 1e-3 * cs_xx[1:]))
                | ((cs_yy[1:] > 0.0) & (syy <= 1e-3 * cs_yy[1:]))
                | ((scale_xy > 0.0) & (np.abs(sxy) <= 1e-3 * scale_xy))
            )

    def _scalar_cell(lo: int, t: int, j: int) -> float:
        sub_x = x[lo : t + 1, j]
        sub_y = y[lo : t + 1, j]
        m = np.isfinite(sub_x) & np.isfinite(sub_y)
        c_ij = int(m.sum())
        if c_ij < 2:
            return 0.0
        xv = sub_x[m]
        yv = sub_y[m]
        if float(xv.min()) == float(xv.max()) or float(yv.min()) == float(yv.max()):
            return 0.0
        dx = xv - xv.mean()
        dy = yv - yv.mean()
        if mode == "cov":
            return float(np.dot(dx, dy)) / float(c_ij - 1)
        sc_x = float(np.max(np.abs(dx)))
        sc_y = float(np.max(np.abs(dy)))
        if sc_x == 0.0 or sc_y == 0.0:
            return 0.0
        dx_s = dx / sc_x
        dy_s = dy / sc_y
        d_xy = float(np.sqrt(np.dot(dx_s, dx_s) * np.dot(dy_s, dy_s)))
        return float(np.clip(np.dot(dx_s, dy_s) / d_xy, -1.0, 1.0)) if d_xy > 0.0 else 0.0

    n_bad = int(bad.sum())
    if n_bad > 0:
        if n_bad <= 2000 or T < w:
            ts_idx, js_idx = np.nonzero(bad)
            for t, j in zip(ts_idx, js_idx):
                out[t, j] = _scalar_cell(max(0, t - w + 1), t, j)
        else:
            if bad[: w - 1].any():
                ts_idx, js_idx = np.nonzero(bad[: w - 1])
                for t, j in zip(ts_idx, js_idx):
                    out[t, j] = _scalar_cell(0, t, j)
            bad_rows = np.flatnonzero(bad[w - 1 :].any(axis=1))
            if bad_rows.size > 0:
                wx_view = sliding_window_view(x, w, axis=0)
                wy_view = sliding_window_view(y, w, axis=0)
                chunk = max(16, 4_000_000 // max(N * w, 1))
                for start in range(0, bad_rows.size, chunk):
                    r_idx = bad_rows[start : start + chunk]
                    wx = wx_view[r_idx]
                    wy = wy_view[r_idx]
                    vm = np.isfinite(wx) & np.isfinite(wy)
                    c_w = vm.sum(axis=2, keepdims=True)
                    wx_min = np.where(vm, wx, np.inf).min(axis=2)
                    wx_max = np.where(vm, wx, -np.inf).max(axis=2)
                    wy_min = np.where(vm, wy, np.inf).min(axis=2)
                    wy_max = np.where(vm, wy, -np.inf).max(axis=2)
                    is_const = (wx_min == wx_max) | (wy_min == wy_max)

                    inv_c = 1.0 / np.maximum(c_w, 1.0)
                    mx = np.where(vm, wx, 0.0).sum(axis=2, keepdims=True) * inv_c
                    my = np.where(vm, wy, 0.0).sum(axis=2, keepdims=True) * inv_c
                    dx = np.where(vm, wx - mx, 0.0)
                    dy = np.where(vm, wy - my, 0.0)
                    c2 = c_w[:, :, 0]
                    if mode == "cov":
                        cov_w = (dx * dy).sum(axis=2)
                        val_w = np.where((c2 >= 2) & (~is_const), cov_w / np.maximum(c2 - 1.0, 1.0), 0.0)
                    else:
                        sc_x = np.max(np.abs(dx), axis=2, keepdims=True)
                        sc_y = np.max(np.abs(dy), axis=2, keepdims=True)
                        dx_s = dx / np.where(sc_x > 0.0, sc_x, 1.0)
                        dy_s = dy / np.where(sc_y > 0.0, sc_y, 1.0)
                        cov_w = (dx_s * dy_s).sum(axis=2)
                        d_w = np.sqrt((dx_s * dx_s).sum(axis=2) * (dy_s * dy_s).sum(axis=2))
                        ok_w = (c2 >= 2) & (~is_const) & (sc_x[:, :, 0] > 0.0) & (sc_y[:, :, 0] > 0.0) & (d_w > 0.0)
                        val_w = np.where(ok_w, np.clip(cov_w / np.where(ok_w, d_w, 1.0), -1.0, 1.0), 0.0)
                    row_mask = bad[r_idx + (w - 1)]
                    out_slice = out[r_idx + (w - 1)]
                    out_slice[row_mask] = val_w[row_mask]
                    out[r_idx + (w - 1)] = out_slice
    return _apply_causal_inf_fallback_binary(x, y, out, w, mode)


def _np_ts_corr(x: np.ndarray, y: np.ndarray, w: int) -> np.ndarray:
    return _np_ts_corr_cov(x, y, w, mode="corr")


def _np_ts_cov(x: np.ndarray, y: np.ndarray, w: int) -> np.ndarray:
    return _np_ts_corr_cov(x, y, w, mode="cov")


def _np_ts_rank(arr: np.ndarray, w: int) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0 or w <= 1:
        return np.full((T, N), 0.5, dtype=np.float64)
    out = np.full((T, N), 0.5, dtype=np.float64)
    n_lead = min(w - 1, T)
    for t in range(n_lead):
        win = arr[: t + 1]
        cur = arr[t]
        n_valid = (~np.isnan(win)).sum(axis=0)
        n_less = (win < cur[None, :]).sum(axis=0)
        n_eq = (win == cur[None, :]).sum(axis=0)
        ok = (~np.isnan(cur)) & (n_valid > 0)
        out[t] = np.where(ok, (n_less + 0.5 * (n_eq + 1.0)) / np.maximum(n_valid, 1), 0.5)
    if T >= w:
        n_win = T - w + 1
        chunk = max(16, 4_000_000 // max(N * w, 1))
        for start in range(0, n_win, chunk):
            end = min(start + chunk, n_win)
            win = sliding_window_view(arr[start : end + w - 1], w, axis=0)
            cur = win[:, :, -1:]
            n_valid = (~np.isnan(win)).sum(axis=2)
            n_less = (win < cur).sum(axis=2)
            n_eq = (win == cur).sum(axis=2)
            ok = (~np.isnan(cur[:, :, 0])) & (n_valid > 0)
            out[w - 1 + start : w - 1 + end] = np.where(
                ok, (n_less + 0.5 * (n_eq + 1.0)) / np.maximum(n_valid, 1), 0.5
            )
    return out


def _np_ts_argmax(arr: np.ndarray, w: int) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0 or w <= 1:
        return np.ones((T, N), dtype=np.float64)
    out = np.empty((T, N), dtype=np.float64)
    n_lead = min(w - 1, T)
    for t in range(n_lead):
        out[t] = np.argmax(arr[: t + 1], axis=0) + 1.0
    if T >= w:
        n_win = T - w + 1
        chunk = max(16, 4_000_000 // max(N * w, 1))
        for start in range(0, n_win, chunk):
            end = min(start + chunk, n_win)
            win = sliding_window_view(arr[start : end + w - 1], w, axis=0)
            out[w - 1 + start : w - 1 + end] = np.argmax(win, axis=2) + 1.0
    return out


def _np_ts_argmin(arr: np.ndarray, w: int) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0 or w <= 1:
        return np.ones((T, N), dtype=np.float64)
    out = np.empty((T, N), dtype=np.float64)
    n_lead = min(w - 1, T)
    for t in range(n_lead):
        out[t] = np.argmin(arr[: t + 1], axis=0) + 1.0
    if T >= w:
        n_win = T - w + 1
        chunk = max(16, 4_000_000 // max(N * w, 1))
        for start in range(0, n_win, chunk):
            end = min(start + chunk, n_win)
            win = sliding_window_view(arr[start : end + w - 1], w, axis=0)
            out[w - 1 + start : w - 1 + end] = np.argmin(win, axis=2) + 1.0
    return out


def _np_ts_decay_linear(arr: np.ndarray, w: int) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0 or w <= 1:
        return arr.astype(np.float64, copy=True)
    # Pure-NumPy forward-fill along axis=0 followed by 0.0 fill for leading NaNs
    mask = np.isnan(arr)
    if mask.any():
        idx = np.where(~mask, np.arange(T)[:, None], 0)
        np.maximum.accumulate(idx, axis=0, out=idx)
        clean = arr[idx, np.arange(N)[None, :]]
        clean = np.where(np.isnan(clean), 0.0, clean)
    else:
        clean = arr

    weights = np.arange(1, w + 1, dtype=np.float64)
    weights /= weights.sum()
    out = np.empty((T, N), dtype=np.float64)
    n_lead = min(w - 1, T)
    for i in range(n_lead):
        sub_w = np.arange(1, i + 2, dtype=np.float64)
        sub_w /= sub_w.sum()
        out[i] = sub_w @ clean[: i + 1]
    if T >= w:
        n_win = T - w + 1
        acc = np.zeros((n_win, N), dtype=np.float64)
        for k in range(w):
            acc += weights[k] * clean[k : n_win + k]
        out[w - 1 :] = acc
    return out


def _np_cs_rank(arr: np.ndarray) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0:
        return np.full((T, N), 0.5, dtype=np.float64)
    ranked = pd.DataFrame(arr, copy=False).rank(
        axis=1, pct=True, method="average"
    ).to_numpy(dtype=np.float64)
    return np.where(np.isnan(ranked), 0.5, ranked)


def _np_cs_demean(arr: np.ndarray) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0:
        return arr.astype(np.float64, copy=True)
    valid = ~np.isnan(arr)
    cnt = valid.sum(axis=1, keepdims=True)
    s = np.where(valid, arr, 0.0).sum(axis=1, keepdims=True)
    mean = np.where(cnt > 0, s / np.maximum(cnt, 1.0), np.nan)
    return arr - mean


def _np_cs_scale(arr: np.ndarray, a: float = 1.0) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0:
        return np.zeros((T, N), dtype=np.float64)
    valid = ~np.isnan(arr)
    denom = np.where(valid, np.abs(arr), 0.0).sum(axis=1, keepdims=True)
    ok = valid & (denom > 0.0) & np.isfinite(denom)
    scaled = np.where(ok, arr / np.where(ok, denom, 1.0) * float(a), 0.0)
    return np.where(np.isnan(scaled), 0.0, scaled)


def _np_cs_zscore(arr: np.ndarray) -> np.ndarray:
    T, N = arr.shape
    if T == 0 or N == 0:
        return np.zeros((T, N), dtype=np.float64)
    if np.isinf(arr).any():
        df = pd.DataFrame(arr, copy=False)
        mean_val = df.mean(axis=1)
        std_val = df.std(axis=1).replace(0.0, np.nan)
        return df.sub(mean_val, axis=0).div(std_val, axis=0).fillna(0.0).to_numpy(dtype=np.float64)
    valid = ~np.isnan(arr)
    cnt = valid.sum(axis=1, keepdims=True)
    s = np.where(valid, arr, 0.0).sum(axis=1, keepdims=True)
    mean = np.where(cnt > 0, s / np.maximum(cnt, 1.0), np.nan)
    diff = np.where(valid, arr - mean, 0.0)
    var = (diff * diff).sum(axis=1, keepdims=True) / np.maximum(cnt - 1.0, 1.0)
    std = np.sqrt(var)
    ok = valid & (cnt >= 2) & (std > 0.0)
    return np.where(ok, diff / np.where(ok, std, 1.0), 0.0)


def _build_group_idx_list(
    columns: Sequence,
    groups: Optional[Dict[str, str]],
) -> Optional[List[np.ndarray]]:
    """Precompute per-group ``np.intp`` column index arrays for ``_np_cs_indneutralize``.

    Returns ``None`` when ``groups`` is None/empty (meaning fall back to full
    cross-sectional demean), or a (possibly empty) list of index arrays when
    ``groups`` is provided.
    """
    if not groups:
        return None
    group_map: Dict[str, List[int]] = {}
    for idx, col in enumerate(columns):
        g = groups.get(col)
        if g is not None:
            group_map.setdefault(g, []).append(idx)
    return [np.asarray(idxs, dtype=np.intp) for idxs in group_map.values()]


def _np_cs_group_demean(
    arr: np.ndarray,
    group_idx_list: Optional[List[np.ndarray]] = None,
) -> np.ndarray:
    if group_idx_list is None:
        return _np_cs_demean(arr)
    out = arr.astype(np.float64, copy=True)
    for idxs in group_idx_list:
        sub = arr[:, idxs]
        valid = ~np.isnan(sub)
        cnt = valid.sum(axis=1, keepdims=True)
        s = np.where(valid, sub, 0.0).sum(axis=1, keepdims=True)
        mean = np.where(cnt > 0, s / np.maximum(cnt, 1.0), np.nan)
        out[:, idxs] = sub - mean
    return out


def _np_signed_power(arr: np.ndarray, a: Union[float, np.ndarray]) -> np.ndarray:
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        res = np.sign(arr) * (np.abs(arr) ** a)
    return np.where(np.isnan(res), 0.0, res)


def _np_sigmoid(arr: np.ndarray) -> np.ndarray:
    e = np.exp(-np.abs(arr))
    return np.where(arr >= 0.0, 1.0 / (1.0 + e), e / (1.0 + e))


def _np_signed_log(arr: np.ndarray) -> np.ndarray:
    return np.sign(arr) * np.log1p(np.abs(arr))


# =============================================================================
# Helper Utilities
# =============================================================================

def _to_int_days(d: Union[int, float]) -> int:
    """Converts a day parameter to an integer >= 1 per Kakushadze (2015) Section A.1:
    'non-integer number of days d is converted to floor(d)'."""
    val = int(np.floor(d))
    return max(1, val)


def vwap_proxy(
    high: pd.DataFrame,
    low: pd.DataFrame,
    close: pd.DataFrame,
    volume: Optional[pd.DataFrame] = None,
    vwap: Optional[Union[pd.DataFrame, pd.Series]] = None,
) -> Union[pd.DataFrame, pd.Series]:
    """Computes typical price proxy for VWAP when intraday tick data is unavailable:
    (High + Low + Close) / 3. If real intraday vwap is provided, falls back to typical
    price only where vwap is NaN.
    """
    typical = (high + low + close) / 3.0
    if vwap is not None:
        return vwap.fillna(typical)
    return typical


def adv(volume: pd.DataFrame, close: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """Average Daily Volume over past d days per Section A.2:
    adv{d} = average daily dollar volume for past d days: rolling_mean(volume * close, d).
    Falls back to volume if close is not provided.
    """
    w = _to_int_days(d)
    dollar_vol = volume * close
    return dollar_vol.rolling(w, min_periods=1).mean()


# =============================================================================
# Time-Series Operators (Section A.1)
# =============================================================================

def ts_delay(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """delay(x, d) = value of x d days ago."""
    w = _to_int_days(d)
    return df.shift(w)


def ts_delta(df: pd.DataFrame, d: Union[int, float] = 1) -> pd.DataFrame:
    """delta(x, d) = today's value of x minus the value of x d days ago: x_t - x_{t-d}."""
    w = _to_int_days(d)
    return df.diff(w)


def ts_min(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """ts_min(x, d) = time-series minimum over the past d days."""
    w = _to_int_days(d)
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_ts_min(df.to_numpy(dtype=np.float64, copy=False), w)
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    return df.rolling(w, min_periods=1).min()


def ts_max(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """ts_max(x, d) = time-series maximum over the past d days."""
    w = _to_int_days(d)
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_ts_max(df.to_numpy(dtype=np.float64, copy=False), w)
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    return df.rolling(w, min_periods=1).max()


def ts_sum(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """sum(x, d) = time-series sum over the past d days."""
    w = _to_int_days(d)
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_ts_sum(df.to_numpy(dtype=np.float64, copy=False), w)
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    return df.rolling(w, min_periods=1).sum()


def ts_mean(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """sma(x, d) = time-series simple moving average over past d days."""
    w = _to_int_days(d)
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_ts_mean(df.to_numpy(dtype=np.float64, copy=False), w)
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    return df.rolling(w, min_periods=1).mean()


def ts_prod(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """product(x, d) = time-series product over the past d days."""
    w = _to_int_days(d)
    # Using exp(rolling_sum(log(abs))) to avoid overflow and preserve speed
    # For small windows, rolling apply with np.prod is robust
    return df.rolling(w, min_periods=1).apply(np.prod, raw=True)


def ts_std(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """stddev(x, d) = moving time-series sample standard deviation over past d days."""
    w = _to_int_days(d)
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_ts_std(df.to_numpy(dtype=np.float64, copy=False), w)
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    return df.rolling(w, min_periods=2).std().fillna(0.0)


def ts_corr(x: pd.DataFrame, y: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """correlation(x, y, d) = time-serial Pearson correlation of x and y for past d days."""
    w = _to_int_days(d)
    if (
        isinstance(x, pd.DataFrame)
        and isinstance(y, pd.DataFrame)
        and x.shape[0] > 0
        and x.shape[1] > 0
        and x.index.equals(y.index)
        and x.columns.equals(y.columns)
    ):
        out = _np_ts_corr(
            x.to_numpy(dtype=np.float64, copy=False),
            y.to_numpy(dtype=np.float64, copy=False),
            w,
        )
        return pd.DataFrame(out, index=x.index, columns=x.columns)
    corr = x.rolling(w, min_periods=min(w, 2)).corr(y)
    return corr.fillna(0.0)


def ts_cov(x: pd.DataFrame, y: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """covariance(x, y, d) = time-serial covariance of x and y for past d days."""
    w = _to_int_days(d)
    if (
        isinstance(x, pd.DataFrame)
        and isinstance(y, pd.DataFrame)
        and x.shape[0] > 0
        and x.shape[1] > 0
        and x.index.equals(y.index)
        and x.columns.equals(y.columns)
    ):
        out = _np_ts_cov(
            x.to_numpy(dtype=np.float64, copy=False),
            y.to_numpy(dtype=np.float64, copy=False),
            w,
        )
        return pd.DataFrame(out, index=x.index, columns=x.columns)
    cov = x.rolling(w, min_periods=min(w, 2)).cov(y)
    return cov.fillna(0.0)


def ts_rank(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """ts_rank(x, d) = time-series percentile rank in the past d days in [0.0, 1.0]."""
    w = _to_int_days(d)
    if isinstance(df, pd.DataFrame):
        if w <= 1:
            return pd.DataFrame(0.5, index=df.index, columns=df.columns)
        if df.shape[0] > 0 and df.shape[1] > 0:
            out = _np_ts_rank(df.to_numpy(dtype=np.float64, copy=False), w)
            return pd.DataFrame(out, index=df.index, columns=df.columns)
    if w <= 1:
        return pd.Series(0.5, index=df.index, name=df.name) if isinstance(df, pd.Series) else pd.DataFrame(0.5, index=df.index, columns=df.columns)
    ranked = df.rolling(w, min_periods=1).rank(pct=True)
    return ranked.fillna(0.5)


def ts_argmax(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """ts_argmax(x, d) = which day ts_max(x, d) occurred on.
    Returns 1-based index (1 to d) within the trailing window, where d is today.
    """
    w = _to_int_days(d)
    if isinstance(df, pd.DataFrame):
        if w <= 1:
            return pd.DataFrame(1.0, index=df.index, columns=df.columns)
        if df.shape[0] > 0 and df.shape[1] > 0:
            out = _np_ts_argmax(df.to_numpy(dtype=np.float64, copy=False), w)
            return pd.DataFrame(out, index=df.index, columns=df.columns)
    if w <= 1:
        return pd.Series(1.0, index=df.index, name=df.name) if isinstance(df, pd.Series) else pd.DataFrame(1.0, index=df.index, columns=df.columns)
    res = df.rolling(w, min_periods=1).apply(np.argmax, raw=True) + 1.0
    return res.fillna(1.0)


def ts_argmin(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """ts_argmin(x, d) = which day ts_min(x, d) occurred on.
    Returns 1-based index (1 to d) within the trailing window, where d is today.
    """
    w = _to_int_days(d)
    if isinstance(df, pd.DataFrame):
        if w <= 1:
            return pd.DataFrame(1.0, index=df.index, columns=df.columns)
        if df.shape[0] > 0 and df.shape[1] > 0:
            out = _np_ts_argmin(df.to_numpy(dtype=np.float64, copy=False), w)
            return pd.DataFrame(out, index=df.index, columns=df.columns)
    if w <= 1:
        return pd.Series(1.0, index=df.index, name=df.name) if isinstance(df, pd.Series) else pd.DataFrame(1.0, index=df.index, columns=df.columns)
    res = df.rolling(w, min_periods=1).apply(np.argmin, raw=True) + 1.0
    return res.fillna(1.0)


def ts_decay_linear(df: pd.DataFrame, d: Union[int, float]) -> pd.DataFrame:
    """decay_linear(x, d) = weighted moving average over past d days with linearly
    decaying weights d, d-1, ..., 1 (rescaled to sum to 1).
    """
    w = _to_int_days(d)
    if w <= 1:
        return df.copy()
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_ts_decay_linear(df.to_numpy(dtype=np.float64, copy=False), w)
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    weights = np.arange(1, w + 1, dtype=float)
    weights /= weights.sum()

    clean_df = df.ffill().fillna(0.0)
    arr = clean_df.values
    out = np.empty_like(arr)
    for i in range(min(w - 1, len(arr))):
        sub_w = np.arange(1, i + 2, dtype=float)
        sub_w /= sub_w.sum()
        out[i] = np.dot(sub_w, arr[:i + 1])

    if arr.ndim == 2:
        for col in range(arr.shape[1]):
            out[w - 1:, col] = np.convolve(arr[:, col], weights[::-1], mode='valid')
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    out[w - 1:] = np.convolve(arr, weights[::-1], mode='valid')
    return pd.Series(out, index=df.index, name=df.name)


# =============================================================================
# Cross-Sectional Operators (Section A.1)
# =============================================================================

def cs_rank(df: pd.DataFrame) -> pd.DataFrame:
    """rank(x) = cross-sectional percentile rank across columns, scaled to [0.0, 1.0]."""
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_cs_rank(df.to_numpy(dtype=np.float64, copy=False))
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    ranked = df.rank(axis=1, pct=True, method="average")
    return ranked.fillna(0.5)


def cs_scale(df: pd.DataFrame, a: float = 1.0) -> pd.DataFrame:
    """scale(x, a) = rescaled x such that sum(abs(x)) = a (default a=1.0)."""
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_cs_scale(df.to_numpy(dtype=np.float64, copy=False), a=a)
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    denom = df.abs().sum(axis=1).replace(0.0, np.nan)
    scaled = df.div(denom, axis=0).mul(a)
    return scaled.fillna(0.0)


def cs_demean(df: pd.DataFrame) -> pd.DataFrame:
    """Cross-sectional demeaning: x - mean(x) across assets on each date."""
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_cs_demean(df.to_numpy(dtype=np.float64, copy=False))
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    mean_val = df.mean(axis=1)
    return df.sub(mean_val, axis=0)


def cs_zscore(df: pd.DataFrame) -> pd.DataFrame:
    """Cross-sectional standardization: (x - mean(x)) / std(x) across assets."""
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        out = _np_cs_zscore(df.to_numpy(dtype=np.float64, copy=False))
        return pd.DataFrame(out, index=df.index, columns=df.columns)
    mean_val = df.mean(axis=1)
    std_val = df.std(axis=1).replace(0.0, np.nan)
    z = df.sub(mean_val, axis=0).div(std_val, axis=0)
    return z.fillna(0.0)


def cs_indneutralize(df: pd.DataFrame,
                     groups: Optional[Dict[str, str]] = None) -> pd.DataFrame:
    """indneutralize(x, g) = x cross-sectionally neutralized against groups g
    (demeaned within each industry/sector group). If groups is None or all assets
    share one group, reduces to cross-sectional demeaning across all assets.
    """
    if not groups:
        return cs_demean(df)
    if isinstance(df, pd.DataFrame) and df.shape[0] > 0 and df.shape[1] > 0:
        group_idx_list = _build_group_idx_list(df.columns, groups)
        out = _np_cs_group_demean(df.to_numpy(dtype=np.float64, copy=False), group_idx_list)
        return pd.DataFrame(out, index=df.index, columns=df.columns)

    res = df.copy()
    unique_groups = set(groups.values())
    for g in unique_groups:
        cols = [c for c in df.columns if groups.get(c) == g]
        if cols:
            sub = df[cols]
            res[cols] = sub.sub(sub.mean(axis=1), axis=0)
    return res


# =============================================================================
# Mathematical Primitives & Logic
# =============================================================================

def signed_power(df: pd.DataFrame, a: Union[float, int, pd.DataFrame]) -> pd.DataFrame:
    """signedpower(x, a) = sign(x) * |x|^a."""
    sign = np.sign(df)
    abs_val = np.abs(df)
    if isinstance(a, pd.DataFrame):
        powered = abs_val ** a
    else:
        powered = abs_val ** float(a)
    return (sign * powered).fillna(0.0)


def ternary(cond: Union[pd.DataFrame, pd.Series],
            a: Union[pd.DataFrame, pd.Series, float, int],
            b: Union[pd.DataFrame, pd.Series, float, int]) -> pd.DataFrame:
    """cond ? a : b element-wise conditional evaluation."""
    if isinstance(cond, pd.Series):
        cond_df = cond.to_frame()
    else:
        cond_df = cond

    bool_mask = cond_df.fillna(False).values

    val_a = a.values if isinstance(a, (pd.DataFrame, pd.Series)) else a
    val_b = b.values if isinstance(b, (pd.DataFrame, pd.Series)) else b

    res = np.where(bool_mask, val_a, val_b)
    return pd.DataFrame(res, index=cond_df.index, columns=cond_df.columns)


def _wrap_like(
    x: Union[pd.DataFrame, pd.Series, np.ndarray],
    values: np.ndarray,
) -> Union[pd.DataFrame, pd.Series, np.ndarray]:
    """Wrap a numpy result back into the input container type and axes."""
    if isinstance(x, pd.DataFrame):
        return pd.DataFrame(values, index=x.index, columns=x.columns)
    if isinstance(x, pd.Series):
        return pd.Series(values, index=x.index, name=x.name)
    return values


def sigmoid(
    x: Union[pd.DataFrame, pd.Series, np.ndarray],
) -> Union[pd.DataFrame, pd.Series, np.ndarray]:
    """Element-wise numerically stable logistic sigmoid: 1 / (1 + exp(-x)).

    Uses ``exp(-|x|)`` so both positive and negative extreme inputs (e.g. ±1000)
    evaluate without overflow warnings. Preserves input container type, axes,
    and ``NaN`` entries (deliberately not zero-filled).
    """
    a = np.asarray(x, dtype=float)
    e = np.exp(-np.abs(a))
    out = np.where(a >= 0.0, 1.0 / (1.0 + e), e / (1.0 + e))
    return _wrap_like(x, out)


def signed_log(
    x: Union[pd.DataFrame, pd.Series, np.ndarray],
) -> Union[pd.DataFrame, pd.Series, np.ndarray]:
    """Element-wise signed log transform: sign(x) * log(1 + |x|).

    Odd, strictly monotone, smooth at zero (``signed_log(0) == 0``), and
    compresses heavy-tailed factor distributions without discarding sign.
    Preserves input container type, axes, and ``NaN`` entries (deliberately
    not zero-filled).
    """
    a = np.asarray(x, dtype=float)
    out = np.sign(a) * np.log1p(np.abs(a))
    return _wrap_like(x, out)
