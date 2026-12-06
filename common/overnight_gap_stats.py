"""Isolated overnight/weekend/holiday rebalance-leg statistics and Rule 10 probe (`OG4`).

Pure-function offline analytics module for stratifying actual rebalance legs by
calendar session gap (`delta_days`), quantifying per-leg overnight execution gap
cost and limit-order fill feasibility, and adjudicating `close` vs `next_open`
comparative experiments under AGENTS.md Rule 10.

Design guarantees:
- **100% offline pure functions**: zero network calls, zero database reads/writes,
  zero wall-clock (`datetime.now`) dependencies, zero global state mutation.
- **Zero version-axis coupling**: standalone statistical/probe utility; touches no
  `AllocationTemplate` or `BaseBlendAllocationStrategy` class.
- **AGENTS.md Rule 10 discriminating-power gate**:
  - Compares isolated rebalance legs FIRST (stratified into `weekday`, `weekend`,
    `holiday`, `long_holiday` / `holiday_6d`, and `all`).
  - Explicitly flags `status = "UNADJUDICATED_ZERO_DELTA"` (`adjudicated = False`)
    whenever the two arms are bitwise identical on the isolated leg metrics (or
    both arms contain zero executable legs), preventing silent zero-delta A/B runs
    from being misreported as harmless.
  - Reports any global Sharpe comparison strictly AFTER the isolated leg probe as
    a secondary sanity check.
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

__all__ = [
    "PRIMARY_STRATA",
    "REPORT_STRATA",
    "LEG_COLUMNS",
    "STATUS_ADJUDICATED",
    "STATUS_UNADJUDICATED_ZERO_DELTA",
    "compute_delta_days",
    "classify_delta_days",
    "is_long_holiday",
    "is_holiday_6d",
    "overnight_gap",
    "exec_gap_cost",
    "limit_fill_flag",
    "compute_unfilled_weight",
    "compute_leg_metrics",
    "evaluate_rebalance_legs",
    "build_legs_from_weights_and_prices",
    "summarize_legs_by_stratum",
    "compare_close_vs_next_open_legs",
    "format_leg_probe_report",
]

PRIMARY_STRATA: Tuple[str, ...] = ("weekday", "weekend", "holiday")
REPORT_STRATA: Tuple[str, ...] = (
    "weekday",
    "weekend",
    "holiday",
    "long_holiday",
    "holiday_6d",
    "all",
)

STATUS_ADJUDICATED = "ADJUDICATED"
STATUS_UNADJUDICATED_ZERO_DELTA = "UNADJUDICATED_ZERO_DELTA"

LEG_COLUMNS: Tuple[str, ...] = (
    "symbol",
    "prev_date",
    "exec_date",
    "delta_days",
    "stratum",
    "long_holiday",
    "holiday_6d",
    "delta_w",
    "prev_close",
    "open_exec",
    "buffer",
    "gap",
    "exec_gap_cost",
    "limit_fill_flag",
    "unfilled_weight",
)


def _canonical_zero(val: float) -> float:
    """Normalize IEEE-754 `-0.0` to `+0.0` for deterministic bitwise comparisons."""
    f = float(val)
    return 0.0 if f == 0.0 else f


def _validate_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _validate_positive_price(name: str, value: Any) -> float:
    out = _validate_finite_float(name, value)
    if out <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return out


def _validate_non_negative_float(name: str, value: Any) -> float:
    out = _validate_finite_float(name, value)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return out


def _to_calendar_date(value: Any, name: str = "date") -> dt.date:
    """Convert date-like input (`date`, `datetime`, `Timestamp`, `datetime64`, ISO `str`) to `dt.date`."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        raise ValueError(f"{name} cannot be None/NaN")
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            raise ValueError(f"{name} cannot be NaT")
        return value.date()
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, np.datetime64):
        ts = pd.Timestamp(value)
        if pd.isna(ts):
            raise ValueError(f"{name} cannot be NaT")
        return ts.date()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{name} cannot be an empty string")
        ts = pd.Timestamp(text)
        if pd.isna(ts):
            raise ValueError(f"Cannot parse {name} from {value!r}")
        return ts.date()
    raise ValueError(f"Unsupported {name} type {type(value).__name__}: {value!r}")


def compute_delta_days(prev_session: Any, exec_session: Any) -> int:
    """Compute calendar-day gap `(exec_session - prev_session).days` (`>= 1`)."""
    prev_d = _to_calendar_date(prev_session, "prev_session")
    exec_d = _to_calendar_date(exec_session, "exec_session")
    delta = (exec_d - prev_d).days
    if delta < 1:
        raise ValueError(
            f"exec_session ({exec_d.isoformat()}) must be strictly after "
            f"prev_session ({prev_d.isoformat()}); got delta_days={delta}"
        )
    return int(delta)


def _validate_delta_days(delta_days: Any) -> int:
    if isinstance(delta_days, bool) or not isinstance(delta_days, (int, np.integer)):
        if isinstance(delta_days, (float, np.floating)) and math.isfinite(float(delta_days)) and float(delta_days).is_integer():
            delta_days = int(delta_days)
        else:
            raise ValueError(f"delta_days must be an integer >= 1, got {delta_days!r}")
    d = int(delta_days)
    if d < 1:
        raise ValueError(f"delta_days must be >= 1, got {d}")
    return d


def classify_delta_days(delta_days: int, *, split_long_holiday: bool = False) -> str:
    """Stratify calendar session gap `delta_days`:
    - `weekday`: `delta_days == 1`
    - `weekend`: `2 <= delta_days <= 3` (Fri->Mon `3`, or 2-3 day non-holiday weekend)
    - `holiday`: `delta_days >= 4` (or `long_holiday` for `delta_days >= 6` if `split_long_holiday=True`)
    """
    d = _validate_delta_days(delta_days)
    if d == 1:
        return "weekday"
    if d <= 3:
        return "weekend"
    if split_long_holiday and d >= 6:
        return "long_holiday"
    return "holiday"


def is_long_holiday(delta_days: int) -> bool:
    """Return True when `delta_days >= 6` (e.g., National Day / Spring Festival long holiday)."""
    d = _validate_delta_days(delta_days)
    return bool(d >= 6)


def is_holiday_6d(delta_days: int) -> bool:
    """Alias for `is_long_holiday` (`delta_days >= 6`)."""
    return is_long_holiday(delta_days)


def overnight_gap(prev_close: float, open_exec: float) -> float:
    """Compute per-leg overnight gap `(open_exec - prev_close) / prev_close`."""
    pc = _validate_positive_price("prev_close", prev_close)
    oe = _validate_positive_price("open_exec", open_exec)
    return _canonical_zero((oe - pc) / pc)


def exec_gap_cost(delta_w: float, gap: float) -> float:
    """Compute signed execution gap cost `delta_w_i * gap_i`.

    Positive values indicate adverse overnight execution slippage relative to `prev_close`
    (buying into a gap-up `delta_w > 0, gap > 0`, or selling into a gap-down `delta_w < 0, gap < 0`).
    """
    dw = _validate_finite_float("delta_w", delta_w)
    g = _validate_finite_float("gap", gap)
    return _canonical_zero(dw * g)


def limit_fill_flag(
    delta_w: float,
    prev_close: float,
    open_exec: float,
    buffer: float = 0.002,
    *,
    rtol: float = 1e-12,
) -> bool:
    """Evaluate whether a limit order anchored on `prev_close * (1 +/- buffer)` fills at `open_exec`.

    - Buy (`delta_w > 0`): fills iff `open_exec <= prev_close * (1 + buffer)`
    - Sell (`delta_w < 0`): fills iff `open_exec >= prev_close * (1 - buffer)`
    - Zero change (`delta_w == 0`): trivially True.

    Uses a tiny IEEE-754 ULP guard (`rtol`, default `1e-12`) so exact decimal boundaries such as
    `prev_close=100.0, buffer=0.003, open_exec=100.3` (`100.0 * 1.003 == 100.29999999999998`)
    are honored as inclusive boundaries without admitting real tick violations.
    """
    dw = _validate_finite_float("delta_w", delta_w)
    pc = _validate_positive_price("prev_close", prev_close)
    oe = _validate_positive_price("open_exec", open_exec)
    buf = _validate_non_negative_float("buffer", buffer)
    tol_scale = _validate_non_negative_float("rtol", rtol)

    if dw > 0.0:
        limit_px = pc * (1.0 + buf)
        eps = tol_scale * max(1.0, abs(limit_px))
        return bool(oe <= limit_px + eps)
    if dw < 0.0:
        limit_px = pc * (1.0 - buf)
        eps = tol_scale * max(1.0, abs(limit_px))
        return bool(oe >= limit_px - eps)
    return True


def compute_unfilled_weight(delta_w: float, filled: bool) -> float:
    """Return `abs(delta_w)` when `not filled`, else `0.0`."""
    dw = _validate_finite_float("delta_w", delta_w)
    if not isinstance(filled, (bool, np.bool_)):
        raise ValueError(f"filled must be a bool, got {filled!r}")
    return _canonical_zero(0.0 if bool(filled) else abs(dw))


def compute_leg_metrics(
    delta_w: float,
    prev_close: float,
    open_exec: float,
    buffer: float = 0.002,
    *,
    delta_days: Optional[int] = None,
    prev_date: Any = None,
    exec_date: Any = None,
    symbol: str = "",
    rtol: float = 1e-12,
) -> Dict[str, Any]:
    """Compute full stratified gap & fill metrics for a single rebalance leg."""
    prev_iso = ""
    exec_iso = ""
    if prev_date is not None and exec_date is not None:
        p_d = _to_calendar_date(prev_date, "prev_date")
        e_d = _to_calendar_date(exec_date, "exec_date")
        inferred_days = compute_delta_days(p_d, e_d)
        if delta_days is not None:
            explicit_days = _validate_delta_days(delta_days)
            if explicit_days != inferred_days:
                raise ValueError(
                    f"Inconsistent delta_days={explicit_days} vs (exec_date - prev_date)={inferred_days}"
                )
        d_days = inferred_days
        prev_iso = p_d.isoformat()
        exec_iso = e_d.isoformat()
    elif delta_days is not None:
        d_days = _validate_delta_days(delta_days)
        if prev_date is not None:
            prev_iso = _to_calendar_date(prev_date, "prev_date").isoformat()
        if exec_date is not None:
            exec_iso = _to_calendar_date(exec_date, "exec_date").isoformat()
    else:
        raise ValueError("Either delta_days or both (prev_date, exec_date) must be provided")

    dw = _canonical_zero(_validate_finite_float("delta_w", delta_w))
    pc = _validate_positive_price("prev_close", prev_close)
    oe = _validate_positive_price("open_exec", open_exec)
    buf = _validate_non_negative_float("buffer", buffer)

    stratum = classify_delta_days(d_days)
    long_hol = is_long_holiday(d_days)
    gap_val = overnight_gap(pc, oe)
    cost_val = exec_gap_cost(dw, gap_val)
    filled = limit_fill_flag(dw, pc, oe, buf, rtol=rtol)
    unfilled_w = compute_unfilled_weight(dw, filled)

    return {
        "symbol": str(symbol) if symbol is not None else "",
        "prev_date": prev_iso,
        "exec_date": exec_iso,
        "delta_days": d_days,
        "stratum": stratum,
        "long_holiday": long_hol,
        "holiday_6d": long_hol,
        "delta_w": dw,
        "prev_close": pc,
        "open_exec": oe,
        "buffer": buf,
        "gap": gap_val,
        "exec_gap_cost": cost_val,
        "limit_fill_flag": filled,
        "unfilled_weight": unfilled_w,
    }


def evaluate_rebalance_legs(
    legs: Union[pd.DataFrame, Sequence[Mapping[str, Any]]],
    *,
    buffer: float = 0.002,
    rtol: float = 1e-12,
) -> pd.DataFrame:
    """Evaluate a table or sequence of rebalance legs into a canonical `LEG_COLUMNS` DataFrame.

    Accepted input fields per leg:
    - `delta_w` (or `weight_change`)
    - `prev_close`
    - `open_exec` (or `exec_price`)
    - `delta_days` OR (`prev_date`/`decision_date` and `exec_date`/`next_date`)
    - Optional `symbol`, `buffer` (per-leg override of default `buffer`)
    """
    default_buf = _validate_non_negative_float("buffer", buffer)
    if isinstance(legs, pd.DataFrame):
        if legs.empty:
            return pd.DataFrame(columns=list(LEG_COLUMNS))
        records: Sequence[Mapping[str, Any]] = legs.to_dict(orient="records")
    elif isinstance(legs, Sequence):
        if len(legs) == 0:
            return pd.DataFrame(columns=list(LEG_COLUMNS))
        records = legs
    else:
        raise ValueError(f"legs must be a DataFrame or Sequence of mappings, got {type(legs).__name__}")

    out_rows: List[Dict[str, Any]] = []
    for idx, row in enumerate(records):
        if not isinstance(row, Mapping):
            raise ValueError(f"Leg at index {idx} must be a mapping, got {type(row).__name__}")

        if "delta_w" in row and row["delta_w"] is not None:
            dw = row["delta_w"]
        elif "weight_change" in row and row["weight_change"] is not None:
            dw = row["weight_change"]
        else:
            raise ValueError(f"Leg at index {idx} missing 'delta_w' (or 'weight_change')")

        if "prev_close" not in row or row["prev_close"] is None:
            raise ValueError(f"Leg at index {idx} missing 'prev_close'")
        pc = row["prev_close"]

        if "open_exec" in row and row["open_exec"] is not None:
            oe = row["open_exec"]
        elif "exec_price" in row and row["exec_price"] is not None:
            oe = row["exec_price"]
        else:
            raise ValueError(f"Leg at index {idx} missing 'open_exec' (or 'exec_price')")

        prev_dt = row.get("prev_date", row.get("decision_date"))
        exec_dt = row.get("exec_date", row.get("next_date"))
        d_days = row.get("delta_days")
        if d_days is not None and isinstance(d_days, float) and math.isnan(d_days):
            d_days = None

        row_buf = row.get("buffer")
        if row_buf is None or (isinstance(row_buf, float) and math.isnan(row_buf)):
            row_buf = default_buf

        sym = row.get("symbol", "")
        out_rows.append(
            compute_leg_metrics(
                delta_w=dw,
                prev_close=pc,
                open_exec=oe,
                buffer=row_buf,
                delta_days=d_days,
                prev_date=prev_dt,
                exec_date=exec_dt,
                symbol="" if sym is None else str(sym),
                rtol=rtol,
            )
        )

    return pd.DataFrame(out_rows, columns=list(LEG_COLUMNS))


def build_legs_from_weights_and_prices(
    sparse_weights: pd.DataFrame,
    closes: pd.DataFrame,
    exec_prices: Optional[pd.DataFrame] = None,
    *,
    arm: str = "next_open",
    buffer: Union[float, pd.DataFrame, pd.Series] = 0.002,
    drift_prior_weights: bool = True,
    weight_tol: float = 1e-12,
    rtol: float = 1e-12,
) -> pd.DataFrame:
    """Extract isolated rebalance legs from sparse target weights and session prices.

    Honors AGENTS.md Rule 3 (Sparse weights contract & cell-level NaN vs. 0.0):
    - Only rows of `sparse_weights` that are not all-NaN are rebalance decision dates `T`.
    - Inside a rebalance row, a `NaN` cell carries forward that symbol's prior target weight,
      while `0.0` explicitly exits/de-risks the symbol.
    - Every rebalance decision date `T` that has a next session `T+1` in `closes.index` is
      stratified by `delta_days = (T_{t+1} - T_t).days`, ensuring `close` and `next_open`
      arms share the exact same `(T -> T+1)` calendar stratification:
      - `arm == "close"`: fills at `exec_prices.loc[T]` (defaults to `closes.loc[T]`).
      - `arm == "next_open"`: fills at `exec_prices.loc[T+1]` (requires `exec_prices`, e.g. `opens`).
    """
    if arm not in ("close", "next_open"):
        raise ValueError(f"arm must be 'close' or 'next_open', got {arm!r}")
    if not isinstance(sparse_weights, pd.DataFrame) or not isinstance(closes, pd.DataFrame):
        raise ValueError("sparse_weights and closes must be pandas DataFrames")
    if arm == "next_open" and exec_prices is None:
        raise ValueError("exec_prices (e.g. session Open prices) is required when arm='next_open'")

    common_idx = closes.index.intersection(sparse_weights.index)
    if len(common_idx) < 2:
        return pd.DataFrame(columns=list(LEG_COLUMNS))

    symbols = [c for c in sparse_weights.columns if c in closes.columns]
    if not symbols:
        return pd.DataFrame(columns=list(LEG_COLUMNS))

    close_panel = closes.reindex(index=common_idx, columns=symbols).astype(float)
    sparse_panel = sparse_weights.reindex(index=common_idx, columns=symbols).astype(float)
    is_rebalance = sparse_panel.notna().any(axis=1).to_numpy()
    effective_targets = sparse_panel.ffill().fillna(0.0).to_numpy(dtype=float)
    close_arr = close_panel.to_numpy(dtype=float)

    if exec_prices is None:
        exec_arr = close_arr
    else:
        exec_arr = exec_prices.reindex(index=common_idx, columns=symbols).to_numpy(dtype=float)

    w_tol = _validate_non_negative_float("weight_tol", weight_tol)
    scalar_buf: Optional[float] = None
    if isinstance(buffer, (int, float, np.integer, np.floating)) and not isinstance(buffer, bool):
        scalar_buf = _validate_non_negative_float("buffer", buffer)

    n_bars, n_syms = close_arr.shape
    curr_w = np.zeros(n_syms, dtype=float)
    raw_legs: List[Dict[str, Any]] = []

    for t in range(n_bars):
        if t > 0 and drift_prior_weights:
            prev_px = close_arr[t - 1]
            curr_px = close_arr[t]
            valid = np.isfinite(prev_px) & (prev_px > 0.0) & np.isfinite(curr_px)
            asset_ret = np.zeros(n_syms, dtype=float)
            asset_ret[valid] = (curr_px[valid] - prev_px[valid]) / prev_px[valid]
            port_ret = float(np.sum(curr_w * asset_ret))
            denom = 1.0 + port_ret
            if denom > 0.0 and math.isfinite(denom):
                curr_w = curr_w * (1.0 + asset_ret) / denom

        if not is_rebalance[t]:
            continue

        target_w = effective_targets[t]
        # Terminal bar has no T+1 session to pair for next_open comparison
        if t + 1 >= n_bars:
            curr_w = target_w.copy()
            continue

        prev_dt = common_idx[t]
        exec_dt = common_idx[t + 1]
        for j, sym in enumerate(symbols):
            dw = float(target_w[j] - curr_w[j])
            if abs(dw) <= w_tol:
                continue
            pc = float(close_arr[t, j])
            oe = float(exec_arr[t, j] if arm == "close" else exec_arr[t + 1, j])
            if scalar_buf is not None:
                leg_buf = scalar_buf
            elif isinstance(buffer, pd.DataFrame):
                leg_buf = float(buffer.loc[prev_dt, sym])
            elif isinstance(buffer, pd.Series):
                leg_buf = float(buffer.loc[sym] if sym in buffer.index else buffer.loc[prev_dt])
            else:
                raise ValueError(f"Unsupported buffer type: {type(buffer).__name__}")

            raw_legs.append(
                {
                    "symbol": sym,
                    "prev_date": prev_dt,
                    "exec_date": exec_dt,
                    "delta_w": dw,
                    "prev_close": pc,
                    "open_exec": oe,
                    "buffer": leg_buf,
                }
            )
        curr_w = target_w.copy()

    return evaluate_rebalance_legs(
        raw_legs,
        buffer=0.002 if scalar_buf is None else scalar_buf,
        rtol=rtol,
    )


def _summarize_slice(df: pd.DataFrame) -> Dict[str, Any]:
    n = int(len(df))
    if n == 0:
        return {
            "leg_count": 0,
            "buy_leg_count": 0,
            "sell_leg_count": 0,
            "filled_leg_count": 0,
            "unfilled_leg_count": 0,
            "gross_turnover": 0.0,
            "mean_gap": 0.0,
            "mean_exec_gap_cost": 0.0,
            "sum_exec_gap_cost": 0.0,
            "fill_rate": None,
            "buy_fill_rate": None,
            "sell_fill_rate": None,
            "unfilled_weight": 0.0,
            "mean_unfilled_weight": 0.0,
        }

    dw = df["delta_w"].to_numpy(dtype=float)
    gaps = df["gap"].to_numpy(dtype=float)
    costs = df["exec_gap_cost"].to_numpy(dtype=float)
    fills = df["limit_fill_flag"].to_numpy(dtype=bool)
    unfilled_w = df["unfilled_weight"].to_numpy(dtype=float)

    buy_mask = dw > 0.0
    sell_mask = dw < 0.0
    n_buy = int(np.sum(buy_mask))
    n_sell = int(np.sum(sell_mask))
    n_filled = int(np.sum(fills))

    return {
        "leg_count": n,
        "buy_leg_count": n_buy,
        "sell_leg_count": n_sell,
        "filled_leg_count": n_filled,
        "unfilled_leg_count": int(n - n_filled),
        "gross_turnover": _canonical_zero(float(np.sum(np.abs(dw)))),
        "mean_gap": _canonical_zero(float(np.mean(gaps))),
        "mean_exec_gap_cost": _canonical_zero(float(np.mean(costs))),
        "sum_exec_gap_cost": _canonical_zero(float(np.sum(costs))),
        "fill_rate": _canonical_zero(float(np.mean(fills))),
        "buy_fill_rate": _canonical_zero(float(np.mean(fills[buy_mask]))) if n_buy > 0 else None,
        "sell_fill_rate": _canonical_zero(float(np.mean(fills[sell_mask]))) if n_sell > 0 else None,
        "unfilled_weight": _canonical_zero(float(np.sum(unfilled_w))),
        "mean_unfilled_weight": _canonical_zero(float(np.mean(unfilled_w))),
    }


def summarize_legs_by_stratum(legs_df: pd.DataFrame) -> Dict[str, Dict[str, Any]]:
    """Aggregate evaluated leg metrics across `weekday`, `weekend`, `holiday`, `long_holiday`, `holiday_6d`, and `all`."""
    if not isinstance(legs_df, pd.DataFrame):
        legs_df = evaluate_rebalance_legs(legs_df)
    elif not set(LEG_COLUMNS).issubset(legs_df.columns):
        legs_df = evaluate_rebalance_legs(legs_df)

    long_hol_slice = _summarize_slice(legs_df[legs_df["long_holiday"]])
    return {
        "weekday": _summarize_slice(legs_df[legs_df["stratum"] == "weekday"]),
        "weekend": _summarize_slice(legs_df[legs_df["stratum"] == "weekend"]),
        "holiday": _summarize_slice(legs_df[legs_df["stratum"] == "holiday"]),
        "long_holiday": dict(long_hol_slice),
        "holiday_6d": dict(long_hol_slice),
        "all": _summarize_slice(legs_df),
    }


def _diff_optional_float(next_val: Optional[float], close_val: Optional[float]) -> Optional[float]:
    if next_val is None or close_val is None:
        return None
    return _canonical_zero(float(next_val) - float(close_val))


def _compute_stratum_diff(
    close_stats: Mapping[str, Any],
    next_open_stats: Mapping[str, Any],
) -> Dict[str, Any]:
    """Compute `next_open - close` differences for one stratum."""
    return {
        "leg_count": int(next_open_stats["leg_count"]) - int(close_stats["leg_count"]),
        "buy_leg_count": int(next_open_stats["buy_leg_count"]) - int(close_stats["buy_leg_count"]),
        "sell_leg_count": int(next_open_stats["sell_leg_count"]) - int(close_stats["sell_leg_count"]),
        "filled_leg_count": int(next_open_stats["filled_leg_count"]) - int(close_stats["filled_leg_count"]),
        "unfilled_leg_count": int(next_open_stats["unfilled_leg_count"]) - int(close_stats["unfilled_leg_count"]),
        "gross_turnover": _canonical_zero(
            float(next_open_stats["gross_turnover"]) - float(close_stats["gross_turnover"])
        ),
        "mean_gap": _canonical_zero(
            float(next_open_stats["mean_gap"]) - float(close_stats["mean_gap"])
        ),
        "mean_exec_gap_cost": _canonical_zero(
            float(next_open_stats["mean_exec_gap_cost"]) - float(close_stats["mean_exec_gap_cost"])
        ),
        "sum_exec_gap_cost": _canonical_zero(
            float(next_open_stats["sum_exec_gap_cost"]) - float(close_stats["sum_exec_gap_cost"])
        ),
        "fill_rate": _diff_optional_float(next_open_stats["fill_rate"], close_stats["fill_rate"]),
        "buy_fill_rate": _diff_optional_float(
            next_open_stats["buy_fill_rate"], close_stats["buy_fill_rate"]
        ),
        "sell_fill_rate": _diff_optional_float(
            next_open_stats["sell_fill_rate"], close_stats["sell_fill_rate"]
        ),
        "unfilled_weight": _canonical_zero(
            float(next_open_stats["unfilled_weight"]) - float(close_stats["unfilled_weight"])
        ),
        "mean_unfilled_weight": _canonical_zero(
            float(next_open_stats["mean_unfilled_weight"]) - float(close_stats["mean_unfilled_weight"])
        ),
    }


def _float_array_bitwise_equal(a: np.ndarray, b: np.ndarray) -> bool:
    if a.shape != b.shape:
        return False
    a_c = np.where(a == 0.0, 0.0, a).astype(np.float64, copy=False)
    b_c = np.where(b == 0.0, 0.0, b).astype(np.float64, copy=False)
    return bool(np.array_equal(a_c.view(np.uint64), b_c.view(np.uint64)))


def _legs_are_bitwise_identical(close_df: pd.DataFrame, next_open_df: pd.DataFrame) -> bool:
    """Check IEEE-754 bitwise identity across isolated leg metrics of the two arms."""
    if len(close_df) != len(next_open_df):
        return False
    if len(close_df) == 0:
        return True

    if not np.array_equal(
        close_df["delta_days"].to_numpy(dtype=np.int64),
        next_open_df["delta_days"].to_numpy(dtype=np.int64),
    ):
        return False
    if not np.array_equal(
        close_df["limit_fill_flag"].to_numpy(dtype=bool),
        next_open_df["limit_fill_flag"].to_numpy(dtype=bool),
    ):
        return False

    for col in ("delta_w", "prev_close", "open_exec", "gap", "exec_gap_cost", "unfilled_weight"):
        if not _float_array_bitwise_equal(
            close_df[col].to_numpy(dtype=np.float64),
            next_open_df[col].to_numpy(dtype=np.float64),
        ):
            return False

    return True


def format_leg_probe_report(comparison: Mapping[str, Any]) -> str:
    """Format the Rule 10 probe report with isolated leg metrics strictly preceding global Sharpe."""
    status = comparison["status"]
    adjudicated = comparison["adjudicated"]
    buf = comparison["buffer"]
    strata = comparison["strata"]

    lines: List[str] = [
        "=== Section 1: Isolated Rebalance Leg Probe (Primary Rule 10 Evidence) ===",
        f"Status: {status} (adjudicated={adjudicated}, buffer={buf:.4%})",
    ]
    if not adjudicated:
        lines.append(
            "WARNING [Rule 10]: Arms are bitwise identical on isolated leg metrics "
            "(or empty). Experiment has ZERO discriminating power; do NOT draw "
            "acceptance/rejection conclusions."
        )

    lines.append(
        "Stratum       | Close Legs | Open Legs | SumGapCost(C) | SumGapCost(O) | "
        "DiffSumCost   | FillRate(O) | UnfilledWt(O)"
    )
    lines.append("-" * 108)
    for key in ("weekday", "weekend", "holiday", "long_holiday", "all"):
        entry = strata[key]
        c_s = entry["close"]
        o_s = entry["next_open"]
        d_s = entry["diff"]
        fr_str = "N/A" if o_s["fill_rate"] is None else f"{o_s['fill_rate']:.2%}"
        lines.append(
            f"{key:<13} | {c_s['leg_count']:>10d} | {o_s['leg_count']:>9d} | "
            f"{c_s['sum_exec_gap_cost']:>+13.6f} | {o_s['sum_exec_gap_cost']:>+13.6f} | "
            f"{d_s['sum_exec_gap_cost']:>+13.6f} | {fr_str:>11} | {o_s['unfilled_weight']:>13.6f}"
        )

    sec = comparison.get("secondary_global_sharpe")
    if sec is not None:
        lines.append("")
        lines.append("=== Section 2: Secondary Global Sharpe Sanity Check ===")
        if not sec.get("usable_for_verdict", False):
            lines.append(
                "SUPPRESSED FOR VERDICT: Primary isolated leg probe is UNADJUDICATED_ZERO_DELTA "
                "(or global Sharpe not supplied)."
            )
        c_sr = sec.get("close_sharpe")
        o_sr = sec.get("next_open_sharpe")
        d_sr = sec.get("sharpe_diff")
        if c_sr is not None and o_sr is not None and d_sr is not None:
            lines.append(
                f"close_sharpe={c_sr:.4f} | next_open_sharpe={o_sr:.4f} | "
                f"delta_sharpe={d_sr:+.4f} (secondary sanity check only)"
            )
        else:
            lines.append("Global Sharpe not provided.")

    return "\n".join(lines)


def compare_close_vs_next_open_legs(
    close_legs: Optional[Union[pd.DataFrame, Sequence[Mapping[str, Any]]]] = None,
    next_open_legs: Optional[Union[pd.DataFrame, Sequence[Mapping[str, Any]]]] = None,
    *,
    sparse_weights: Optional[pd.DataFrame] = None,
    closes: Optional[pd.DataFrame] = None,
    opens: Optional[pd.DataFrame] = None,
    close_exec_prices: Optional[pd.DataFrame] = None,
    next_open_exec_prices: Optional[pd.DataFrame] = None,
    buffer: float = 0.002,
    close_sharpe: Optional[float] = None,
    next_open_sharpe: Optional[float] = None,
    drift_prior_weights: bool = True,
    weight_tol: float = 1e-12,
    rtol: float = 1e-12,
) -> Dict[str, Any]:
    """Rule 10 discriminating probe comparing `close` vs `next_open` rebalance arms.

    Supports two input modes:
    1. **Leg-table mode**: pass `close_legs` and `next_open_legs` (DataFrames or sequences of
       leg dicts).
    2. **Weight/price-series mode**: pass `sparse_weights` and `closes`, plus `opens` (or
       explicit `close_exec_prices` / `next_open_exec_prices`).

    Returns an insertion-ordered dictionary reporting:
    1. Rule 10 adjudication status (`"ADJUDICATED"` vs `"UNADJUDICATED_ZERO_DELTA"`,
       `adjudicated: bool`, `bitwise_identical: bool`).
    2. Isolated per-stratum (`weekday`, `weekend`, `holiday`, `long_holiday`, `holiday_6d`,
       `all`) leg counts, mean/sum `exec_gap_cost`, fill rates, `unfilled_weight`, and
       `next_open - close` arm differences — ALWAYS reported BEFORE any global Sharpe summary.
    3. Optional `secondary_global_sharpe` block at the tail, explicitly marked secondary and
       barred from adjudication if `adjudicated` is False.
    """
    buf = _validate_non_negative_float("buffer", buffer)

    if close_legs is not None or next_open_legs is not None:
        if close_legs is None or next_open_legs is None:
            raise ValueError("Both close_legs and next_open_legs must be provided in leg-table mode")
        if sparse_weights is not None:
            raise ValueError("Pass either (close_legs, next_open_legs) OR sparse_weights, not both")
        close_df = evaluate_rebalance_legs(close_legs, buffer=buf, rtol=rtol)
        next_open_df = evaluate_rebalance_legs(next_open_legs, buffer=buf, rtol=rtol)
    elif sparse_weights is not None:
        if closes is None:
            raise ValueError("closes DataFrame is required when sparse_weights is provided")
        open_panel = next_open_exec_prices if next_open_exec_prices is not None else opens
        if open_panel is None:
            raise ValueError(
                "opens (or next_open_exec_prices) DataFrame is required when sparse_weights is provided"
            )
        close_panel = close_exec_prices if close_exec_prices is not None else closes
        close_df = build_legs_from_weights_and_prices(
            sparse_weights=sparse_weights,
            closes=closes,
            exec_prices=close_panel,
            arm="close",
            buffer=buf,
            drift_prior_weights=drift_prior_weights,
            weight_tol=weight_tol,
            rtol=rtol,
        )
        next_open_df = build_legs_from_weights_and_prices(
            sparse_weights=sparse_weights,
            closes=closes,
            exec_prices=open_panel,
            arm="next_open",
            buffer=buf,
            drift_prior_weights=drift_prior_weights,
            weight_tol=weight_tol,
            rtol=rtol,
        )
    else:
        raise ValueError(
            "Provide either (close_legs, next_open_legs) or (sparse_weights, closes, opens)"
        )

    close_by_stratum = summarize_legs_by_stratum(close_df)
    next_open_by_stratum = summarize_legs_by_stratum(next_open_df)

    strata_comparison: Dict[str, Dict[str, Any]] = {}
    arm_diff_by_stratum: Dict[str, Dict[str, Any]] = {}
    for key in REPORT_STRATA:
        diff_stats = _compute_stratum_diff(close_by_stratum[key], next_open_by_stratum[key])
        arm_diff_by_stratum[key] = diff_stats
        strata_comparison[key] = {
            "close": close_by_stratum[key],
            "next_open": next_open_by_stratum[key],
            "diff": diff_stats,
        }

    bitwise_identical = _legs_are_bitwise_identical(close_df, next_open_df)
    adjudicated = not bitwise_identical
    status = STATUS_ADJUDICATED if adjudicated else STATUS_UNADJUDICATED_ZERO_DELTA

    c_sr = _validate_finite_float("close_sharpe", close_sharpe) if close_sharpe is not None else None
    o_sr = (
        _validate_finite_float("next_open_sharpe", next_open_sharpe)
        if next_open_sharpe is not None
        else None
    )
    sr_diff = _diff_optional_float(o_sr, c_sr)

    # Insertion order enforces Rule 10: isolated leg probe FIRST, global Sharpe LAST.
    result: Dict[str, Any] = {
        "status": status,
        "adjudicated": adjudicated,
        "bitwise_identical": bitwise_identical,
        "probe_name": "close_vs_next_open_rebalance_legs",
        "buffer": buf,
        "isolated_leg_probe": {
            "strata": strata_comparison,
            "close_arm": close_by_stratum,
            "next_open_arm": next_open_by_stratum,
            "arm_diff": arm_diff_by_stratum,
        },
        "strata": strata_comparison,
        "close_arm": close_by_stratum,
        "next_open_arm": next_open_by_stratum,
        "arm_diff": arm_diff_by_stratum,
        "close_legs": close_df,
        "next_open_legs": next_open_df,
        "secondary_global_sharpe": {
            "role": "secondary_sanity_check",
            "usable_for_verdict": bool(adjudicated and c_sr is not None and o_sr is not None),
            "close_sharpe": c_sr,
            "next_open_sharpe": o_sr,
            "sharpe_diff": sr_diff,
        },
    }
    result["report_text"] = format_leg_probe_report(result)
    return result
