"""Typed Genetic Programming engine for formulaic alpha discovery (Stage 1).

Academic & Quantitative Grounding:
- Formulaic alpha operator algebra: Kakushadze (2016), "101 Formulaic Alphas",
  reused directly from ``common/alpha101_operators.py`` without reimplementation.
- Strongly-typed Genetic Programming (STGP): Montana (1995), separating
  ``panel`` (date x symbol DataFrame) and ``window`` (integer lookback from
  ``{3, 5, 10, 20, 40, 60}``) types so every generated tree is syntactically
  and dimensionally valid by construction.

Critical Safeguards:
1. **Strict NaN & Inf masking after EVERY node**: ``cs_rank`` fills 0.5 and
   ``cs_zscore``/``ts_corr``/``signed_power`` fill 0.0; ``ts_corr`` can also
   emit ``inf`` on constant windows. Every node evaluation immediately maps
   ``±inf -> NaN`` and re-applies the tradability availability mask
   (``NaN`` where ``Close`` is ``NaN``) so untradable assets never get
   fabricated values. Additionally a **per-node validity mask** is threaded
   through the tree: a terminal's mask is ``isfinite(terminal)``, a derived
   node's mask is the AND of its children's masks (further AND-ed with the
   node's own finiteness). Any cell whose contributing inputs were non-finite
   is therefore re-set to ``NaN``, even when the shared alpha101 operator
   fabricated a neutral fill (``cs_rank`` -> 0.5, ``cs_zscore`` -> 0.0). This
   matters when, e.g., ``volume`` is NaN while ``close`` is finite: the cell is
   tradable, but any expression consuming ``volume`` there is not.
2. **Causal prefix-invariance**: every terminal and operator is strictly
   backward-looking or same-day cross-sectional, so perturbing future rows
   never alters past node outputs.
3. **Deterministic RNG**: uses an explicit ``np.random.default_rng(seed)`` so
   identical seeds produce identical halls of fame.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from common.alpha101_operators import (
    _build_group_idx_list,
    _np_cs_demean,
    _np_cs_group_demean,
    _np_cs_rank,
    _np_cs_scale,
    _np_cs_zscore,
    _np_sigmoid,
    _np_signed_log,
    _np_signed_power,
    _np_ts_argmax,
    _np_ts_argmin,
    _np_ts_corr,
    _np_ts_cov,
    _np_ts_decay_linear,
    _np_ts_delay,
    _np_ts_delta,
    _np_ts_max,
    _np_ts_mean,
    _np_ts_min,
    _np_ts_rank,
    _np_ts_std,
    _np_ts_sum,
    adv,
    cs_demean,
    cs_indneutralize,
    cs_rank,
    cs_scale,
    cs_zscore,
    sigmoid,
    signed_log,
    signed_power,
    ts_argmax,
    ts_argmin,
    ts_corr,
    ts_cov,
    ts_decay_linear,
    ts_delay,
    ts_delta,
    ts_max,
    ts_mean,
    ts_min,
    ts_rank,
    ts_std,
    ts_sum,
    vwap_proxy,
)
from amine.config import DEFAULT_GP_WINDOWS, GPConfig
from amine.fitness import (
    FitnessResult,
    SelectedFactor,
    _FitnessContext,
    _RankedPanel,
    evaluate_factor_fitness,
    evaluate_factor_fitness_cached,
    select_top_k_factors,
)

BASE_TERMINAL_NAMES: Tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "vwap",
    "returns",
    "adv20",
)

# ML6: Dimensionless scale-invariant terminals
DIMENSIONLESS_TERMINAL_NAMES: Tuple[str, ...] = (
    "intraday_ret",
    "hl_range",
    "close_pos",
    "vwap_dev",
    "log_vol_ratio",
    "log_adv20",
    "info_discreteness",
    "dist_52w_high",
    "vcp_contraction",
    "returns",
)

RAW_LEVEL_TERMINAL_NAMES: Tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "vwap",
    "adv20",
)

# MS8 opt-in microstructure & peer-network terminals (requires GPConfig.include_ms_terminals=True)
MS_TERMINAL_NAMES: Tuple[str, ...] = (
    "ofi_norm_5m",
    "cyq_cost_deviation",
    "cyq_quantile_spread_90_10",
    "peer_mom",
)

# Backward-compatible default terminal set (identical to BASE_TERMINAL_NAMES)
TERMINAL_NAMES: Tuple[str, ...] = BASE_TERMINAL_NAMES

# Operator signature types:
# - "u_p"   : (panel) -> panel
# - "u_pw"  : (panel, window) -> panel
# - "b_pp"  : (panel, panel) -> panel
# - "b_ppw" : (panel, panel, window) -> panel
COMMUTATIVE_OPS = frozenset({"add", "mul", "ts_corr", "ts_cov"})


@dataclass(frozen=True)
class OpSpec:
    """Metadata and callable for a typed GP operator."""

    name: str
    arg_types: Tuple[str, ...]
    fn: Callable


def _safe_div(x: pd.DataFrame, y: pd.DataFrame) -> pd.DataFrame:
    return x / y.where(y.abs() > 1e-12)


def _signed_power_half(x: pd.DataFrame) -> pd.DataFrame:
    return signed_power(x, 0.5)


def _signed_power_sq(x: pd.DataFrame) -> pd.DataFrame:
    return signed_power(x, 2.0)


def _build_operator_table(
    sector_groups: Optional[Dict[str, str]] = None,
) -> Dict[str, OpSpec]:
    """Construct the typed operator table reusing ``common.alpha101_operators``."""
    specs = [
        # 12 core ML1 REUSE operators
        OpSpec("ts_sum", ("panel", "window"), ts_sum),
        OpSpec("ts_std", ("panel", "window"), ts_std),
        OpSpec("ts_corr", ("panel", "panel", "window"), ts_corr),
        OpSpec("ts_cov", ("panel", "panel", "window"), ts_cov),
        OpSpec("ts_rank", ("panel", "window"), ts_rank),
        OpSpec("ts_argmax", ("panel", "window"), ts_argmax),
        OpSpec("ts_argmin", ("panel", "window"), ts_argmin),
        OpSpec("ts_decay_linear", ("panel", "window"), ts_decay_linear),
        OpSpec("cs_rank", ("panel",), cs_rank),
        OpSpec("cs_demean", ("panel",), cs_demean),
        OpSpec("cs_zscore", ("panel",), cs_zscore),
        OpSpec("signed_power_half", ("panel",), _signed_power_half),
        OpSpec("signed_power_sq", ("panel",), _signed_power_sq),
        # Additional reused alpha101 operators
        OpSpec("ts_delay", ("panel", "window"), ts_delay),
        OpSpec("ts_delta", ("panel", "window"), ts_delta),
        OpSpec("ts_mean", ("panel", "window"), ts_mean),
        OpSpec("ts_min", ("panel", "window"), ts_min),
        OpSpec("ts_max", ("panel", "window"), ts_max),
        OpSpec("cs_scale", ("panel",), cs_scale),
        OpSpec("cs_indneutralize", ("panel",), lambda x: cs_indneutralize(x, sector_groups)),
        OpSpec("sigmoid", ("panel",), sigmoid),
        OpSpec("signed_log", ("panel",), signed_log),
        # Protected element-wise arithmetic
        OpSpec("add", ("panel", "panel"), lambda x, y: x + y),
        OpSpec("sub", ("panel", "panel"), lambda x, y: x - y),
        OpSpec("mul", ("panel", "panel"), lambda x, y: x * y),
        OpSpec("div", ("panel", "panel"), _safe_div),
        OpSpec("neg", ("panel",), lambda x: -x),
        OpSpec("abs", ("panel",), lambda x: x.abs()),
    ]
    return {s.name: s for s in specs}


OPERATOR_TABLE: Dict[str, OpSpec] = _build_operator_table()


@dataclass(frozen=True)
class GPNode:
    """Immutable node in a strongly-typed GP expression tree.

    - Panel terminal: ``op="term"``, ``value="<terminal_name>"``, ``children=()``
    - Window literal: ``op="win"``, ``value=<int>``, ``children=()``
    - Operator call: ``op="<op_name>"``, ``value=None``, ``children=(...)``
    """

    op: str
    children: Tuple["GPNode", ...] = ()
    value: Optional[object] = None

    def is_terminal(self) -> bool:
        return self.op == "term"

    def is_window(self) -> bool:
        return self.op == "win"

    def depth(self) -> int:
        if not self.children:
            return 1
        return 1 + max(c.depth() for c in self.children)

    def size(self) -> int:
        if not self.children:
            return 1
        return 1 + sum(c.size() for c in self.children)

    def max_window(self) -> int:
        if self.is_window():
            return int(self.value)  # type: ignore[arg-type]
        if self.is_terminal():
            if self.value == "adv20" or self.value in MS_TERMINAL_NAMES:
                return 20
            return 1
        return max((c.max_window() for c in self.children), default=1)

    def canonical(self) -> str:
        """Deterministic canonical string for memoization and deduplication."""
        if self.is_terminal():
            return str(self.value)
        if self.is_window():
            return str(self.value)
        child_strs = [c.canonical() for c in self.children]
        if self.op in COMMUTATIVE_OPS and len(child_strs) >= 2:
            # First two args are commutative panels (even for ts_corr/ts_cov).
            if child_strs[0] > child_strs[1]:
                child_strs[0], child_strs[1] = child_strs[1], child_strs[0]
        return f"{self.op}({', '.join(child_strs)})"


def build_terminals(
    ohlcv: Mapping[str, pd.DataFrame],
    *,
    include_ms_terminals: bool = False,
    ms_lookback: int = 20,
    intraday_5m_universe: Optional[Mapping[str, pd.DataFrame]] = None,
    dimensionless_terminals_only: bool = False,
) -> Tuple[Dict[str, pd.DataFrame], pd.DataFrame]:
    """Compute the standard GP terminal panels (plus opt-in MS8 microstructure terminals)
    and the tradability mask.

    Returns
    -------
    Tuple[Dict[str, pd.DataFrame], pd.DataFrame]
        ``(terminals, availability_mask)`` where ``availability_mask`` is True
        wherever ``close`` is finite (not NaN).
    """
    close = ohlcv["close"].astype(float)
    open_ = ohlcv.get("open", close).astype(float).reindex_like(close)
    high = ohlcv.get("high", close).astype(float).reindex_like(close)
    low = ohlcv.get("low", close).astype(float).reindex_like(close)
    volume = ohlcv.get("volume", pd.DataFrame(1.0, index=close.index, columns=close.columns)).astype(float).reindex_like(close)

    avail = pd.DataFrame(
        np.isfinite(close.to_numpy(dtype=float)),
        index=close.index,
        columns=close.columns,
    )

    def _mask(df: pd.DataFrame) -> pd.DataFrame:
        arr = df.to_numpy(dtype=float, copy=True)
        arr[~np.isfinite(arr)] = np.nan
        arr[~avail.to_numpy(dtype=bool)] = np.nan
        return pd.DataFrame(arr, index=close.index, columns=close.columns)

    vwap_df = vwap_proxy(high, low, close)
    adv20_df = adv(volume, close, 20)
    returns_df = close.pct_change()

    # ML6: Dimensionless scale-invariant terminals
    safe_open = open_.where(open_.abs() > 1e-12)
    safe_close = close.where(close.abs() > 1e-12)
    safe_hl = (high - low).where((high - low).abs() > 1e-12)
    safe_vwap = vwap_df.where(vwap_df.abs() > 1e-12)
    log_vol = np.log1p(volume.clip(lower=0.0))
    log_vol_ma20 = log_vol.rolling(20, min_periods=1).mean()

    # ML8: Medium-horizon dimensionless structural primitives (all strictly <= t)
    ret_20d = close / close.shift(20).where(close.shift(20).abs() > 1e-12) - 1.0
    pos_frac_20 = (returns_df > 0.0).astype(float).rolling(20, min_periods=5).mean()
    neg_frac_20 = (returns_df < 0.0).astype(float).rolling(20, min_periods=5).mean()
    info_discreteness = np.sign(ret_20d) * (neg_frac_20 - pos_frac_20)

    high_240 = high.rolling(240, min_periods=20).max()
    dist_52w_high = close / high_240.where(high_240.abs() > 1e-12) - 1.0

    std_10 = returns_df.rolling(10, min_periods=5).std(ddof=1)
    std_60 = returns_df.rolling(60, min_periods=20).std(ddof=1)
    vcp_contraction = std_10 / std_60.where(std_60 > 1e-12)

    terminals: Dict[str, pd.DataFrame] = {
        "returns": _mask(returns_df),
        "intraday_ret": _mask((close - open_) / safe_open),
        "hl_range": _mask((high - low) / safe_close),
        "close_pos": _mask((close - low) / safe_hl),
        "vwap_dev": _mask((close - vwap_df) / safe_vwap),
        "log_vol_ratio": _mask(log_vol - log_vol_ma20),
        "log_adv20": _mask(np.log1p(adv20_df.clip(lower=0.0))),
        "info_discreteness": _mask(info_discreteness),
        "dist_52w_high": _mask(dist_52w_high),
        "vcp_contraction": _mask(vcp_contraction),
    }
    if not dimensionless_terminals_only:
        terminals.update(
            {
                "open": _mask(open_),
                "high": _mask(high),
                "low": _mask(low),
                "close": _mask(close),
                "volume": _mask(volume),
                "vwap": _mask(vwap_df),
                "adv20": _mask(adv20_df),
            }
        )

    if include_ms_terminals:
        from common.intraday_features import compute_ofi_norm_5m
        from common.peer_network import compute_peer_momentum_spillover
        from common.structural_factors import (
            cyq_cost_deviation,
            cyq_quantile_spread_90_10,
        )

        has_5m = intraday_5m_universe is not None and any(
            df is not None and not df.empty for df in intraday_5m_universe.values()
        )
        ofi_cols: Dict[Any, pd.Series] = {}
        cyq_dev_cols: Dict[Any, pd.Series] = {}
        cyq_spread_cols: Dict[Any, pd.Series] = {}

        for sym in close.columns:
            sym_df = pd.DataFrame(
                {
                    "Open": open_[sym],
                    "High": high[sym],
                    "Low": low[sym],
                    "Close": close[sym],
                    "Volume": volume[sym],
                },
                index=close.index,
            )
            df_5m = intraday_5m_universe.get(sym) if intraday_5m_universe is not None else None
            if has_5m:
                ofi_s = compute_ofi_norm_5m(df_5m, daily_df=sym_df, symbol=str(sym))
                if isinstance(close.index, pd.DatetimeIndex):
                    ofi_cols[sym] = pd.Series(
                        ofi_s.reindex(close.index.normalize()).to_numpy(dtype=float),
                        index=close.index,
                        dtype=float,
                    )
                else:
                    ofi_cols[sym] = ofi_s.reindex(close.index)
            cyq_dev_cols[sym] = cyq_cost_deviation(
                sym_df, n_bins=50, intraday_5m_bars=df_5m
            ).reindex(close.index)
            cyq_spread_cols[sym] = cyq_quantile_spread_90_10(
                sym_df, n_bins=50, intraday_5m_bars=df_5m
            ).reindex(close.index)

        cyq_dev_df = pd.DataFrame(cyq_dev_cols, index=close.index, columns=close.columns, dtype=float)
        cyq_spread_df = pd.DataFrame(cyq_spread_cols, index=close.index, columns=close.columns, dtype=float)

        n_syms = len(close.columns)
        if n_syms >= 2:
            peer_top_k = max(1, min(5, n_syms - 1))
            peer_min_obs = max(2, min(10, int(ms_lookback) // 2))
            peer_df = compute_peer_momentum_spillover(
                terminals["returns"],
                window=int(ms_lookback),
                top_k=peer_top_k,
                adjacency_method="partial_corr",
                min_obs=peer_min_obs,
            ).reindex(index=close.index, columns=close.columns)
        else:
            peer_df = pd.DataFrame(np.nan, index=close.index, columns=close.columns, dtype=float)

        if has_5m:
            ofi_df = pd.DataFrame(ofi_cols, index=close.index, columns=close.columns, dtype=float)
            masked_ofi = _mask(ofi_df)
            if np.isfinite(masked_ofi.to_numpy(dtype=float)).any():
                terminals["ofi_norm_5m"] = masked_ofi
        terminals["cyq_cost_deviation"] = _mask(cyq_dev_df)
        terminals["cyq_quantile_spread_90_10"] = _mask(cyq_spread_df)
        terminals["peer_mom"] = _mask(peer_df)

    return terminals, avail


class _SubtreeLRUCache:
    """Memory-bounded LRU cache for evaluated GP subtrees ``(values, valid_mask)``."""

    def __init__(self, max_bytes: int = 256 * 1024 * 1024) -> None:
        self.max_bytes = max(0, int(max_bytes))
        self._cur_bytes = 0
        self._store: OrderedDict[str, Tuple[np.ndarray, np.ndarray, int]] = OrderedDict()

    def get(self, key: str) -> Optional[Tuple[np.ndarray, np.ndarray]]:
        entry = self._store.get(key)
        if entry is None:
            return None
        self._store.move_to_end(key)
        return entry[0], entry[1]

    def put(self, key: str, value: Tuple[np.ndarray, np.ndarray]) -> None:
        if self.max_bytes <= 0:
            return
        arr, mask = value
        nbytes = int(arr.nbytes) + int(mask.nbytes)
        if nbytes > self.max_bytes:
            return
        old = self._store.pop(key, None)
        if old is not None:
            self._cur_bytes -= old[2]
        while self._store and (self._cur_bytes + nbytes > self.max_bytes):
            _, evicted = self._store.popitem(last=False)
            self._cur_bytes -= evicted[2]
        self._store[key] = (arr, mask, nbytes)
        self._cur_bytes += nbytes

    def __len__(self) -> int:
        return len(self._store)

    @property
    def current_bytes(self) -> int:
        return self._cur_bytes


def _sanitize_array(
    arr: np.ndarray,
    avail_arr: np.ndarray,
    input_validity: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """Map ±inf -> NaN, re-apply tradability mask and input validity mask."""
    out = np.array(arr, dtype=np.float64, copy=True)
    valid = np.isfinite(out) & avail_arr
    if input_validity is not None:
        valid = valid & input_validity
    out[~valid] = np.nan
    return out, valid


def _sanitize_panel(
    df: pd.DataFrame,
    avail_arr: np.ndarray,
    index: pd.Index,
    columns: pd.Index,
    input_validity: Optional[np.ndarray] = None,
) -> pd.DataFrame:
    """Map ±inf -> NaN, re-apply the tradability mask, and drop invalid-input cells.

    ``input_validity`` carries the AND of the contributing children's validity
    masks; cells where any contributing input was non-finite are forced to
    ``NaN`` so an operator's neutral fill (``cs_rank`` -> 0.5,
    ``cs_zscore`` -> 0.0) can never masquerade as a real percentile/value.
    """
    arr, _ = _sanitize_array(
        df.to_numpy(dtype=np.float64, copy=False),
        avail_arr,
        input_validity=input_validity,
    )
    return pd.DataFrame(arr, index=index, columns=columns)


def _evaluate_node_numpy(
    node: GPNode,
    terminals_np: Mapping[str, np.ndarray],
    avail_arr: np.ndarray,
    *,
    group_idx_list: Optional[List[np.ndarray]] = None,
    subtree_cache: Optional[_SubtreeLRUCache] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """Pure-NumPy AST evaluator for all 28 standard operators in ``OPERATOR_TABLE``."""
    term_masks: Dict[str, np.ndarray] = {}

    def _eval(n: GPNode) -> Tuple[Any, Optional[np.ndarray]]:
        if n.is_window():
            return int(n.value), None  # type: ignore[arg-type]
        if n.is_terminal():
            name = str(n.value)
            arr = terminals_np[name]
            mask = term_masks.get(name)
            if mask is None:
                mask = np.isfinite(arr)
                term_masks[name] = mask
            return arr, mask

        canon: Optional[str] = None
        if subtree_cache is not None:
            canon = n.canonical()
            cached = subtree_cache.get(canon)
            if cached is not None:
                return cached

        args: List[Any] = []
        input_validity: Optional[np.ndarray] = None
        for c in n.children:
            val, mask = _eval(c)
            args.append(val)
            if mask is not None:
                input_validity = mask if input_validity is None else (input_validity & mask)

        op = n.op
        if op == "ts_sum":
            raw = _np_ts_sum(args[0], int(args[1]))
        elif op == "ts_std":
            raw = _np_ts_std(args[0], int(args[1]))
        elif op == "ts_corr":
            raw = _np_ts_corr(args[0], args[1], int(args[2]))
        elif op == "ts_cov":
            raw = _np_ts_cov(args[0], args[1], int(args[2]))
        elif op == "ts_rank":
            raw = _np_ts_rank(args[0], int(args[1]))
        elif op == "ts_argmax":
            raw = _np_ts_argmax(args[0], int(args[1]))
        elif op == "ts_argmin":
            raw = _np_ts_argmin(args[0], int(args[1]))
        elif op == "ts_decay_linear":
            raw = _np_ts_decay_linear(args[0], int(args[1]))
        elif op == "cs_rank":
            raw = _np_cs_rank(args[0])
        elif op == "cs_demean":
            raw = _np_cs_demean(args[0])
        elif op == "cs_zscore":
            raw = _np_cs_zscore(args[0])
        elif op == "signed_power_half":
            raw = _np_signed_power(args[0], 0.5)
        elif op == "signed_power_sq":
            raw = _np_signed_power(args[0], 2.0)
        elif op == "ts_delay":
            raw = _np_ts_delay(args[0], int(args[1]))
        elif op == "ts_delta":
            raw = _np_ts_delta(args[0], int(args[1]))
        elif op == "ts_mean":
            raw = _np_ts_mean(args[0], int(args[1]))
        elif op == "ts_min":
            raw = _np_ts_min(args[0], int(args[1]))
        elif op == "ts_max":
            raw = _np_ts_max(args[0], int(args[1]))
        elif op == "cs_scale":
            raw = _np_cs_scale(args[0], 1.0)
        elif op == "cs_indneutralize":
            raw = _np_cs_group_demean(args[0], group_idx_list)
        elif op == "sigmoid":
            raw = _np_sigmoid(args[0])
        elif op == "signed_log":
            raw = _np_signed_log(args[0])
        elif op == "add":
            raw = args[0] + args[1]
        elif op == "sub":
            raw = args[0] - args[1]
        elif op == "mul":
            raw = args[0] * args[1]
        elif op == "div":
            denom_ok = np.abs(args[1]) > 1e-12
            with np.errstate(divide="ignore", invalid="ignore"):
                raw = np.where(denom_ok, args[0] / np.where(denom_ok, args[1], 1.0), np.nan)
        elif op == "neg":
            raw = -args[0]
        elif op == "abs":
            raw = np.abs(args[0])
        else:
            raise KeyError(f"Unsupported operator for NumPy evaluation: {op!r}")

        sanitized, valid = _sanitize_array(raw, avail_arr, input_validity=input_validity)
        if subtree_cache is not None and canon is not None:
            subtree_cache.put(canon, (sanitized, valid))
        return sanitized, valid

    arr, valid = _eval(node)
    return arr, valid  # type: ignore[return-value]


def evaluate_node(
    node: GPNode,
    terminals: Mapping[str, pd.DataFrame],
    availability_mask: pd.DataFrame,
    *,
    op_table: Optional[Mapping[str, OpSpec]] = None,
) -> pd.DataFrame:
    """Evaluate a GP expression tree, sanitizing NaN/inf after every node.

    Validity masks are threaded through the recursion: ``terminal`` masks are
    ``isfinite(terminal)`` and derived-node masks are the AND of their panel
    children's masks (AND-ed with the node's own finiteness after sanitizing).
    This keeps neutral operator fills from re-introducing fabricated values on
    cells whose contributing inputs were non-finite (e.g. ``volume`` NaN while
    ``close`` is finite).
    """
    avail_arr = availability_mask.to_numpy(dtype=bool, copy=False)
    index = availability_mask.index
    columns = availability_mask.columns

    if op_table is None or op_table is OPERATOR_TABLE:
        terminals_np = {
            k: df.to_numpy(dtype=np.float64, copy=False)
            for k, df in terminals.items()
        }
        arr, _ = _evaluate_node_numpy(
            node, terminals_np, avail_arr, group_idx_list=None, subtree_cache=None
        )
        return pd.DataFrame(arr, index=index, columns=columns)

    table = op_table

    def _eval(n: GPNode):
        """Return ``(panel_or_window, validity_mask_or_None)`` for ``n``."""
        if n.is_window():
            return int(n.value), None  # type: ignore[arg-type]
        if n.is_terminal():
            panel = terminals[str(n.value)]
            return panel, np.isfinite(panel.to_numpy(dtype=float))
        spec = table[n.op]
        args: List[Any] = []
        child_masks: List[np.ndarray] = []
        for c in n.children:
            value, mask = _eval(c)
            args.append(value)
            if mask is not None:
                child_masks.append(mask)
        raw = spec.fn(*args)
        input_validity = None
        if child_masks:
            input_validity = child_masks[0]
            for mask in child_masks[1:]:
                input_validity = input_validity & mask
        panel = _sanitize_panel(
            raw, avail_arr, index, columns, input_validity=input_validity
        )
        return panel, np.isfinite(panel.to_numpy(dtype=float))

    panel, _ = _eval(node)
    return panel


# ---------------------------------------------------------------------------
# Tree generation & genetic operators
# ---------------------------------------------------------------------------

_SELF_IDENTICAL_BINARY_OPS = frozenset({"ts_corr", "ts_cov", "sub", "div"})


def _has_degenerate_identical_binary_subtree(node: GPNode) -> bool:
    """Return True if any subtree is a degenerate ``op(x, x)`` for self-trivial binary ops."""
    if node.op in _SELF_IDENTICAL_BINARY_OPS and len(node.children) >= 2:
        if node.children[0].canonical() == node.children[1].canonical():
            return True
    return any(_has_degenerate_identical_binary_subtree(ch) for ch in node.children)


def _random_tree(
    rng: np.random.Generator,
    *,
    max_depth: int,
    windows: Tuple[int, ...],
    op_names: Tuple[str, ...],
    op_table: Mapping[str, OpSpec],
    terminal_names: Tuple[str, ...] = TERMINAL_NAMES,
    grow: bool = True,
    force_non_terminal: bool = False,
) -> GPNode:
    """Recursively generate a random typed GP tree."""
    if max_depth <= 1 and not force_non_terminal:
        term = terminal_names[int(rng.integers(0, len(terminal_names)))]
        return GPNode(op="term", value=term)

    if grow and not force_non_terminal and rng.random() < 0.25:
        term = terminal_names[int(rng.integers(0, len(terminal_names)))]
        return GPNode(op="term", value=term)

    op_name = op_names[int(rng.integers(0, len(op_names)))]
    spec = op_table[op_name]
    children: List[GPNode] = []
    for arg_idx, arg_type in enumerate(spec.arg_types):
        if arg_type == "window":
            w = int(windows[int(rng.integers(0, len(windows)))])
            children.append(GPNode(op="win", value=w))
        else:
            child_node = _random_tree(
                rng,
                max_depth=max_depth - 1,
                windows=windows,
                op_names=op_names,
                op_table=op_table,
                terminal_names=terminal_names,
                grow=grow,
                force_non_terminal=False,
            )
            if (
                arg_idx == 1
                and op_name in _SELF_IDENTICAL_BINARY_OPS
                and children
                and child_node.canonical() == children[0].canonical()
            ):
                for _retry in range(5):
                    alt = _random_tree(
                        rng,
                        max_depth=max_depth - 1,
                        windows=windows,
                        op_names=op_names,
                        op_table=op_table,
                        terminal_names=terminal_names,
                        grow=grow,
                        force_non_terminal=False,
                    )
                    if alt.canonical() != children[0].canonical():
                        child_node = alt
                        break
            children.append(child_node)
    return GPNode(op=op_name, children=tuple(children))


def _collect_panel_paths(node: GPNode, path: Tuple[int, ...] = ()) -> List[Tuple[Tuple[int, ...], GPNode]]:
    """Collect (path, subnode) for all panel-typed nodes in ``node``."""
    if node.is_window():
        return []
    result: List[Tuple[Tuple[int, ...], GPNode]] = [(path, node)]
    for idx, child in enumerate(node.children):
        result.extend(_collect_panel_paths(child, path + (idx,)))
    return result


def _collect_all_paths(node: GPNode, path: Tuple[int, ...] = ()) -> List[Tuple[Tuple[int, ...], GPNode]]:
    """Collect (path, subnode) for every node (panel and window) in ``node``."""
    result: List[Tuple[Tuple[int, ...], GPNode]] = [(path, node)]
    for idx, child in enumerate(node.children):
        result.extend(_collect_all_paths(child, path + (idx,)))
    return result


def _replace_at_path(node: GPNode, path: Tuple[int, ...], replacement: GPNode) -> GPNode:
    """Return a new tree with the subtree at ``path`` replaced."""
    if not path:
        return replacement
    head, tail = path[0], path[1:]
    new_children = list(node.children)
    new_children[head] = _replace_at_path(node.children[head], tail, replacement)
    return GPNode(op=node.op, children=tuple(new_children), value=node.value)


def _crossover(
    parent_a: GPNode,
    parent_b: GPNode,
    rng: np.random.Generator,
    *,
    max_depth: int,
    max_nodes: int,
) -> GPNode:
    """Subtree crossover between two panel-typed nodes respecting bloat caps."""
    paths_a = _collect_panel_paths(parent_a)
    paths_b = _collect_panel_paths(parent_b)
    for _ in range(5):
        pa, _ = paths_a[int(rng.integers(0, len(paths_a)))]
        _, sub_b = paths_b[int(rng.integers(0, len(paths_b)))]
        child = _replace_at_path(parent_a, pa, sub_b)
        if (
            not child.is_terminal()
            and child.depth() <= max_depth
            and child.size() <= max_nodes
            and not _has_degenerate_identical_binary_subtree(child)
        ):
            return child
    return parent_a


def _mutate(
    node: GPNode,
    rng: np.random.Generator,
    *,
    max_depth: int,
    max_nodes: int,
    windows: Tuple[int, ...],
    op_names: Tuple[str, ...],
    op_table: Mapping[str, OpSpec],
    ops_by_sig: Mapping[Tuple[str, ...], Tuple[str, ...]],
    terminal_names: Tuple[str, ...] = TERMINAL_NAMES,
) -> GPNode:
    """Apply subtree, point, or hoist mutation respecting bloat caps."""
    mode = float(rng.random())
    if mode < 0.45:
        # Subtree mutation
        paths = _collect_panel_paths(node)
        path, _ = paths[int(rng.integers(0, len(paths)))]
        rem_depth = max(1, max_depth - len(path))
        sub = _random_tree(
            rng,
            max_depth=min(3, rem_depth),
            windows=windows,
            op_names=op_names,
            op_table=op_table,
            terminal_names=terminal_names,
            grow=True,
            force_non_terminal=(len(path) == 0),
        )
        cand = _replace_at_path(node, path, sub)
    elif mode < 0.85:
        # Point mutation
        paths = _collect_all_paths(node)
        path, target = paths[int(rng.integers(0, len(paths)))]
        if target.is_window():
            w = int(windows[int(rng.integers(0, len(windows)))])
            cand = _replace_at_path(node, path, GPNode(op="win", value=w))
        elif target.is_terminal():
            t = terminal_names[int(rng.integers(0, len(terminal_names)))]
            cand = _replace_at_path(node, path, GPNode(op="term", value=t))
        else:
            sig = op_table[target.op].arg_types
            same_sig = ops_by_sig[sig]
            new_op = same_sig[int(rng.integers(0, len(same_sig)))]
            cand = _replace_at_path(
                node, path, GPNode(op=new_op, children=target.children)
            )
    else:
        # Hoist mutation: promote a non-terminal subtree to root
        non_term = [
            sub for path, sub in _collect_panel_paths(node)
            if len(path) > 0 and not sub.is_terminal()
        ]
        cand = non_term[int(rng.integers(0, len(non_term)))] if non_term else node

    if (
        not cand.is_terminal()
        and cand.depth() <= max_depth
        and cand.size() <= max_nodes
        and not _has_degenerate_identical_binary_subtree(cand)
    ):
        return cand
    return node


@dataclass
class _EvalCacheEntry:
    node: GPNode
    canonical: str
    result: FitnessResult
    oriented_panel: Optional[pd.DataFrame]
    oriented_rp: Optional[_RankedPanel] = None


class GPFactorMiner:
    """Strongly-typed Genetic Programming miner for cross-sectional alpha factors."""

    def __init__(
        self,
        config: Optional[GPConfig] = None,
        *,
        sector_groups: Optional[Dict[str, str]] = None,
    ) -> None:
        self.config = config if config is not None else GPConfig()
        self._sector_groups = sector_groups
        base_terms = (
            DIMENSIONLESS_TERMINAL_NAMES
            if self.config.dimensionless_terminals_only
            else BASE_TERMINAL_NAMES
        )
        self.terminal_names: Tuple[str, ...] = (
            base_terms + MS_TERMINAL_NAMES
            if self.config.include_ms_terminals
            else base_terms
        )
        self.op_table = _build_operator_table(sector_groups=sector_groups)
        self.op_names = tuple(self.op_table.keys())
        ops_by_sig: Dict[Tuple[str, ...], List[str]] = {}
        for name, spec in self.op_table.items():
            ops_by_sig.setdefault(spec.arg_types, []).append(name)
        self.ops_by_sig: Dict[Tuple[str, ...], Tuple[str, ...]] = {
            sig: tuple(names) for sig, names in ops_by_sig.items()
        }

    def mine(
        self,
        ohlcv: Mapping[str, pd.DataFrame],
        forward_returns: pd.DataFrame,
        *,
        discovery_dates: Optional[pd.Index] = None,
        seed_library: Optional[Mapping[str, pd.DataFrame]] = None,
        intraday_5m_universe: Optional[Mapping[str, pd.DataFrame]] = None,
        holding_period: int = 1,
        regime_weights: Optional[pd.Series] = None,
    ) -> List[SelectedFactor]:
        """Run GP evolution strictly on ``discovery_dates`` and return top-K factors.

        Parameters
        ----------
        ohlcv : Mapping[str, pd.DataFrame]
            OHLCV panels (must contain ``"close"``; optional ``"open"``,
            ``"high"``, ``"low"``, ``"volume"``).
        forward_returns : pd.DataFrame
            Forward label panel aligned to signal dates.
        discovery_dates : Optional[pd.Index], default None
            Dates allowed for GP fitness evaluation. If provided, both OHLCV
            and ``forward_returns`` are sliced to ``discovery_dates`` BEFORE
            evaluating fitness so no future information can enter selection.
        seed_library : Optional[Mapping[str, pd.DataFrame]], default None
            Existing seed factors used for the correlation penalty and greedy
            top-K novelty filter.

        Returns
        -------
        List[SelectedFactor]
            Up to ``config.top_k`` oriented factors, each carrying its full
            discovery panel and ``factor_ic_summary`` diagnostics.
        """
        cfg = self.config
        rng = np.random.default_rng(cfg.seed)

        if discovery_dates is not None:
            ohlcv_disc = {
                k: v.loc[v.index.intersection(discovery_dates)]
                for k, v in ohlcv.items()
            }
            fwd_disc = forward_returns.loc[forward_returns.index.intersection(discovery_dates)]
            lib_disc = (
                {
                    k: v.loc[v.index.intersection(discovery_dates)]
                    for k, v in seed_library.items()
                }
                if seed_library
                else {}
            )
            if intraday_5m_universe is not None:
                disc_norm = (
                    discovery_dates.normalize()
                    if isinstance(discovery_dates, pd.DatetimeIndex)
                    else pd.to_datetime(discovery_dates).normalize()
                )
                intraday_disc: Optional[Mapping[str, pd.DataFrame]] = {
                    k: (
                        v.loc[v.index.normalize().isin(disc_norm)]
                        if (v is not None and not v.empty)
                        else v
                    )
                    for k, v in intraday_5m_universe.items()
                }
            else:
                intraday_disc = None
        else:
            ohlcv_disc = dict(ohlcv)
            fwd_disc = forward_returns
            lib_disc = dict(seed_library) if seed_library else {}
            intraday_disc = intraday_5m_universe

        terminals, avail_mask = build_terminals(
            ohlcv_disc,
            include_ms_terminals=cfg.include_ms_terminals,
            ms_lookback=cfg.ms_lookback,
            intraday_5m_universe=intraday_disc,
            dimensionless_terminals_only=cfg.dimensionless_terminals_only,
        )
        active_terminal_names = tuple(t for t in self.terminal_names if t in terminals)
        cache: Dict[str, _EvalCacheEntry] = {}

        disc_index = avail_mask.index
        disc_columns = avail_mask.columns
        avail_arr = avail_mask.to_numpy(dtype=bool, copy=False)
        terminals_np = {
            k: df.to_numpy(dtype=np.float64, copy=False)
            for k, df in terminals.items()
        }
        group_idx_list = _build_group_idx_list(disc_columns, self._sector_groups)
        fitness_ctx = _FitnessContext.build(
            disc_index,
            disc_columns,
            avail_arr,
            fwd_disc,
            library=lib_disc,
            regime_weights=regime_weights,
        )
        subtree_cache = _SubtreeLRUCache(max_bytes=256 * 1024 * 1024)

        def _evaluate(node: GPNode) -> _EvalCacheEntry:
            canon = node.canonical()
            if canon in cache:
                return cache[canon]

            if node.is_terminal() or node.size() <= 1 or _has_degenerate_identical_binary_subtree(node):
                res = FitnessResult(
                    fitness=-np.inf,
                    mean_ic=0.0,
                    std_ic=0.0,
                    daily_ir=0.0,
                    sign=1.0,
                    turnover=1.0,
                    max_corr=0.0,
                    node_count=node.size(),
                    n_obs=0,
                    rejected=True,
                    reject_reason=(
                        "degenerate_identical_subtree"
                        if _has_degenerate_identical_binary_subtree(node)
                        else "terminal_only"
                    ),
                )
                entry = _EvalCacheEntry(node=node, canonical=canon, result=res, oriented_panel=None)
                cache[canon] = entry
                return entry

            try:
                raw_arr, _ = _evaluate_node_numpy(
                    node,
                    terminals_np,
                    avail_arr,
                    group_idx_list=group_idx_list,
                    subtree_cache=subtree_cache,
                )
            except Exception:  # noqa: BLE001
                res = FitnessResult(
                    fitness=-np.inf,
                    mean_ic=0.0,
                    std_ic=0.0,
                    daily_ir=0.0,
                    sign=1.0,
                    turnover=1.0,
                    max_corr=0.0,
                    node_count=node.size(),
                    n_obs=0,
                    rejected=True,
                    reject_reason="eval_error",
                )
                entry = _EvalCacheEntry(node=node, canonical=canon, result=res, oriented_panel=None)
                cache[canon] = entry
                return entry

            res, raw_rp = evaluate_factor_fitness_cached(
                raw_arr,
                fitness_ctx,
                node_count=node.size(),
                lambda_turnover=cfg.lambda_turnover,
                lambda_corr=cfg.lambda_corr,
                lambda_length=cfg.lambda_length,
                max_abs_corr=cfg.max_abs_corr,
                max_nodes=cfg.max_nodes,
                min_assets=cfg.min_assets,
                max_nan_fraction=cfg.max_nan_fraction,
                max_zero_std_fraction=cfg.max_zero_std_fraction,
                holding_period=holding_period,
            )
            if np.isfinite(res.fitness):
                oriented = pd.DataFrame(
                    raw_arr * res.sign, index=disc_index, columns=disc_columns
                )
                oriented_rp = (
                    (raw_rp if res.sign >= 0.0 else raw_rp.negated())
                    if raw_rp is not None
                    else None
                )
            else:
                oriented = None
                oriented_rp = None
            entry = _EvalCacheEntry(
                node=node,
                canonical=canon,
                result=res,
                oriented_panel=oriented,
                oriented_rp=oriented_rp,
            )
            cache[canon] = entry
            return entry

        # Initial population: ramped half-and-half with bloat caps
        population: List[GPNode] = []
        init_max_d = min(4, cfg.max_depth)
        attempts = 0
        while len(population) < cfg.population_size and attempts < cfg.population_size * 10:
            attempts += 1
            d = int(rng.integers(2, max(3, init_max_d + 1)))
            grow = bool(len(population) % 2 == 0)
            tree = _random_tree(
                rng,
                max_depth=d,
                windows=cfg.windows,
                op_names=self.op_names,
                op_table=self.op_table,
                terminal_names=active_terminal_names,
                grow=grow,
                force_non_terminal=True,
            )
            if tree.depth() <= cfg.max_depth and tree.size() <= cfg.max_nodes:
                population.append(tree)

        n_elite = max(1, int(round(cfg.population_size * cfg.elitism_ratio)))

        for _gen in range(cfg.n_generations):
            evaluated = [_evaluate(ind) for ind in population]
            evaluated.sort(key=lambda e: (-e.result.fitness, e.canonical))

            next_pop: List[GPNode] = [e.node for e in evaluated[:n_elite]]
            t_size = min(cfg.tournament_size, len(evaluated))

            def _tournament() -> GPNode:
                idxs = rng.integers(0, len(evaluated), size=t_size)
                best = evaluated[int(idxs[0])]
                for idx in idxs[1:]:
                    cand = evaluated[int(idx)]
                    if cand.result.fitness > best.result.fitness:
                        best = cand
                return best.node

            while len(next_pop) < cfg.population_size:
                p1 = _tournament()
                if rng.random() < cfg.crossover_prob:
                    p2 = _tournament()
                    child = _crossover(
                        p1, p2, rng, max_depth=cfg.max_depth, max_nodes=cfg.max_nodes
                    )
                else:
                    child = p1

                if rng.random() < cfg.mutation_prob:
                    child = _mutate(
                        child,
                        rng,
                        max_depth=cfg.max_depth,
                        max_nodes=cfg.max_nodes,
                        windows=cfg.windows,
                        op_names=self.op_names,
                        op_table=self.op_table,
                        ops_by_sig=self.ops_by_sig,
                        terminal_names=active_terminal_names,
                    )
                next_pop.append(child)

            population = next_pop

        # Evaluate final population to populate cache completely
        for ind in population:
            _evaluate(ind)

        # Build deduplicated candidate list from cache
        candidates: List[SelectedFactor] = []
        precomputed_ranks: Dict[int, _RankedPanel] = {}
        for idx, entry in enumerate(
            sorted(cache.values(), key=lambda e: (-e.result.fitness, e.canonical))
        ):
            if entry.oriented_panel is None or not np.isfinite(entry.result.fitness):
                continue
            if entry.oriented_rp is not None:
                precomputed_ranks[id(entry.oriented_panel)] = entry.oriented_rp
            candidates.append(
                SelectedFactor(
                    name=f"gp_{idx:03d}",
                    expression=entry.canonical,
                    sign=entry.result.sign,
                    fitness=entry.result.fitness,
                    node_count=entry.node.size(),
                    max_window=entry.node.max_window(),
                    panel=entry.oriented_panel,
                    fitness_result=entry.result,
                    node=entry.node,
                )
            )

        selected = select_top_k_factors(
            candidates,
            top_k=cfg.top_k,
            max_abs_corr=cfg.max_abs_corr,
            seed_library=lib_disc,
            min_assets=cfg.min_assets,
            forward_returns_df=fwd_disc,
            min_discovery_t=cfg.min_discovery_t,
            sequential_residual=cfg.sequential_residual,
            require_half_sign_consistency=cfg.require_half_sign_consistency,
            _precomputed_ranks=precomputed_ranks,
        )
        # Re-number accepted factors cleanly gp_00 .. gp_{K-1}
        for rank_idx, factor in enumerate(selected):
            factor.name = f"gp_{rank_idx:02d}"
        return selected

    def evaluate_expression_on_panel(
        self,
        node: GPNode,
        ohlcv: Mapping[str, pd.DataFrame],
        *,
        sign: float = 1.0,
        intraday_5m_universe: Optional[Mapping[str, pd.DataFrame]] = None,
    ) -> pd.DataFrame:
        """Evaluate a discovered ``GPNode`` on any OHLCV panel (e.g. combiner/holdout)."""
        terminals, avail_mask = build_terminals(
            ohlcv,
            include_ms_terminals=self.config.include_ms_terminals,
            ms_lookback=self.config.ms_lookback,
            intraday_5m_universe=intraday_5m_universe,
            dimensionless_terminals_only=self.config.dimensionless_terminals_only,
        )
        avail_arr = avail_mask.to_numpy(dtype=bool, copy=False)
        terminals_np = {
            k: df.to_numpy(dtype=np.float64, copy=False)
            for k, df in terminals.items()
        }
        group_idx_list = _build_group_idx_list(avail_mask.columns, self._sector_groups)
        raw_arr, _ = _evaluate_node_numpy(
            node, terminals_np, avail_arr, group_idx_list=group_idx_list
        )
        return pd.DataFrame(
            raw_arr * float(sign), index=avail_mask.index, columns=avail_mask.columns
        )
