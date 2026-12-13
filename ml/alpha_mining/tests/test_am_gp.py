"""Unit tests for amine/gp.py typed Genetic Programming factor miner.

100% offline: uses synthetic OHLCV panels only.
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

from amine.config import GPConfig
from amine.fitness import compute_pairwise_abs_rank_corr, evaluate_factor_fitness
from amine.gp import (
    GPFactorMiner,
    GPNode,
    build_terminals,
    evaluate_node,
)
from amine.labels import build_forward_labels


def _make_synthetic_ohlcv(n_dates: int = 120, n_syms: int = 10, seed: int = 42):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2021-01-04", periods=n_dates)
    cols = [f"S{i}" for i in range(n_syms)]
    rets = rng.normal(0.0004, 0.018, size=(n_dates, n_syms))
    close = pd.DataFrame(100.0 * np.exp(np.cumsum(rets, axis=0)), index=dates, columns=cols)
    open_ = close * (1.0 + rng.normal(0.0, 0.004, size=(n_dates, n_syms)))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.005, size=(n_dates, n_syms))))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.005, size=(n_dates, n_syms))))
    volume = pd.DataFrame(
        rng.uniform(1e5, 5e6, size=(n_dates, n_syms)), index=dates, columns=cols
    )
    return {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def test_gp_node_prefix_invariance():
    ohlcv = _make_synthetic_ohlcv(n_dates=80, n_syms=6, seed=10)
    # Build a multi-level causal tree combining ts_* and cs_* operators
    tree = GPNode(
        op="cs_zscore",
        children=(
            GPNode(
                op="ts_corr",
                children=(
                    GPNode(op="cs_rank", children=(GPNode(op="term", value="close"),)),
                    GPNode(op="ts_delta", children=(GPNode(op="term", value="volume"), GPNode(op="win", value=5))),
                    GPNode(op="win", value=10),
                ),
            ),
        ),
    )

    t_full, m_full = build_terminals(ohlcv)
    out_full = evaluate_node(tree, t_full, m_full)

    cutoff = 50
    ohlcv_pert = {k: v.copy() for k, v in ohlcv.items()}
    for k in ohlcv_pert:
        ohlcv_pert[k].iloc[cutoff:] *= 3.7

    t_pert, m_pert = build_terminals(ohlcv_pert)
    out_pert = evaluate_node(tree, t_pert, m_pert)

    # All dates strictly before cutoff must be bit-for-bit identical
    pd.testing.assert_frame_equal(out_full.iloc[:cutoff], out_pert.iloc[:cutoff])


def test_gp_seed_determinism():
    ohlcv = _make_synthetic_ohlcv(n_dates=90, n_syms=8, seed=13)
    labels = build_forward_labels(ohlcv["close"], holding_period=5, exec_lag=1)
    cfg = GPConfig(population_size=16, n_generations=2, tournament_size=3, top_k=3, seed=99)

    res1 = GPFactorMiner(cfg).mine(ohlcv, labels)
    res2 = GPFactorMiner(cfg).mine(ohlcv, labels)

    assert [f.expression for f in res1] == [f.expression for f in res2]
    assert [f.sign for f in res1] == [f.sign for f in res2]
    for f1, f2 in zip(res1, res2):
        assert np.isclose(f1.fitness, f2.fitness, atol=1e-12)


def test_gp_per_node_nan_and_inf_masking():
    ohlcv = _make_synthetic_ohlcv(n_dates=40, n_syms=6, seed=21)
    # Mark S0 untradable on rows 10..14 (NaN close) and S1 constant on rows 0..15 (ts_corr -> inf/0)
    ohlcv["close"].iloc[10:15, 0] = np.nan
    ohlcv["close"].iloc[:15, 1] = 100.0
    ohlcv["volume"].iloc[:15, 1] = 1000.0

    terminals, avail = build_terminals(ohlcv)

    # cs_rank normally fills NaN with 0.5; evaluate_node must re-mask untradable cells to NaN
    rank_node = GPNode(op="cs_rank", children=(GPNode(op="term", value="close"),))
    ranked = evaluate_node(rank_node, terminals, avail)
    assert ranked.iloc[10:15, 0].isna().all()
    assert not np.isinf(ranked.to_numpy(dtype=float)).any()

    # Division by zero / constant ts_corr must produce NaN, never ±inf
    zero_div = GPNode(
        op="div",
        children=(
            GPNode(op="term", value="close"),
            GPNode(op="sub", children=(GPNode(op="term", value="close"), GPNode(op="term", value="close"))),
        ),
    )
    div_out = evaluate_node(zero_div, terminals, avail)
    assert not np.isinf(div_out.to_numpy(dtype=float)).any()
    assert div_out.isna().all().all()


def test_gp_recovers_planted_factor():
    ohlcv = _make_synthetic_ohlcv(n_dates=110, n_syms=12, seed=55)
    # Plant a clean forward-return signal driven directly by 5-day price change (ts_delta(close, 5))
    planted = ohlcv["close"].diff(5)
    rng = np.random.default_rng(56)
    noise = pd.DataFrame(
        rng.normal(0.0, 0.05, size=planted.shape),
        index=planted.index,
        columns=planted.columns,
    )
    # Standardize planted cross-sectionally so forward returns are strongly aligned with it
    planted_z = planted.sub(planted.mean(axis=1), axis=0).div(planted.std(axis=1), axis=0)
    planted_labels = 0.04 * planted_z + 0.005 * noise
    planted_labels.iloc[-6:] = np.nan

    cfg = GPConfig(
        population_size=40,
        n_generations=4,
        tournament_size=5,
        top_k=5,
        windows=(3, 5, 10, 20),
        seed=7,
    )
    selected = GPFactorMiner(cfg).mine(ohlcv, planted_labels)
    assert len(selected) >= 1

    best_corr = max(
        compute_pairwise_abs_rank_corr(f.panel, planted, min_assets=3)
        for f in selected
    )
    assert best_corr > 0.5, f"Expected GP to recover planted factor (|corr| > 0.5), got {best_corr:.3f}"


def test_gp_rejects_degenerate_constant_and_terminal_only():
    ohlcv = _make_synthetic_ohlcv(n_dates=50, n_syms=6, seed=3)
    labels = build_forward_labels(ohlcv["close"], holding_period=5, exec_lag=1)
    _, avail = build_terminals(ohlcv)

    # Constant panel rejected with -inf
    const_df = pd.DataFrame(5.0, index=ohlcv["close"].index, columns=ohlcv["close"].columns)
    res_const = evaluate_factor_fitness(
        const_df, labels, node_count=3, availability_mask=avail
    )
    assert res_const.rejected is True
    assert res_const.fitness == -np.inf

    # Mostly-NaN panel rejected with -inf
    nan_df = pd.DataFrame(np.nan, index=ohlcv["close"].index, columns=ohlcv["close"].columns)
    res_nan = evaluate_factor_fitness(
        nan_df, labels, node_count=3, availability_mask=avail
    )
    assert res_nan.rejected is True
    assert res_nan.fitness == -np.inf

    # Terminal-only trees are never returned by GPFactorMiner
    cfg = GPConfig(population_size=12, n_generations=2, tournament_size=3, top_k=5, seed=11)
    selected = GPFactorMiner(cfg).mine(ohlcv, labels)
    for f in selected:
        assert f.node is not None
        assert not f.node.is_terminal()
        assert f.node_count > 1
        assert np.isfinite(f.fitness)


def test_gp_validity_mask_drops_neutral_fills_for_nonfinite_inputs():
    """A cell whose input terminal is non-finite must be NaN, never a fabricated 0.5/0.0.

    ``common/alpha101_operators.cs_rank`` fills missing cells with 0.5 and ``ts_*``
    operators fill with 0.0. When ``close`` is finite but ``volume`` is NaN the cell is
    tradable (availability mask True), so only the per-node validity mask can prevent the
    fabricated neutral value from entering GP fitness/IC.
    """
    ohlcv = _make_synthetic_ohlcv(n_dates=40, n_syms=6, seed=31)
    # Row 20 / column S2: close stays finite, but volume is non-finite.
    ohlcv["volume"].iloc[20, 2] = np.nan

    terminals, avail = build_terminals(ohlcv)
    assert bool(avail.iloc[20, 2]) is True
    assert np.isnan(terminals["volume"].iloc[20, 2])

    # (a) direct cross-sectional rank of volume
    rank_node = GPNode(op="cs_rank", children=(GPNode(op="term", value="volume"),))
    ranked = evaluate_node(rank_node, terminals, avail)
    assert np.isnan(ranked.iloc[20, 2]), "cs_rank NaN fill (0.5) must not survive"
    # Sibling cells in the same row/column remain valid
    assert np.isfinite(ranked.iloc[20, 3])
    assert np.isfinite(ranked.iloc[19, 2])

    # (b) NaN propagated through a nested derived node, then cross-sectionally ranked
    nested_rank = GPNode(
        op="cs_rank",
        children=(
            GPNode(
                op="div",
                children=(
                    GPNode(op="term", value="volume"),
                    GPNode(op="term", value="open"),
                ),
            ),
        ),
    )
    out = evaluate_node(nested_rank, terminals, avail)
    # div(volume, open) is NaN at the bad cell; cs_rank must not fabricate 0.5 there
    assert np.isnan(out.iloc[20, 2])
    assert np.isfinite(out.iloc[20, 3])
    assert np.isfinite(out.iloc[19, 2])
    assert not np.isinf(out.to_numpy(dtype=float)).any()


def test_ms8_gp_microstructure_terminals_and_depth_cap():
    """MS8: opt-in microstructure terminals, depth cap <= 4, NaN masking, and causality."""
    import pytest
    from amine.gp import BASE_TERMINAL_NAMES, MS_TERMINAL_NAMES

    # Depth > 4 with include_ms_terminals=True must be rejected
    with pytest.raises(ValueError, match="max_depth"):
        GPConfig(include_ms_terminals=True, max_depth=5)

    ms_cfg = GPConfig.ms8_microstructure(
        seed=42, population_size=14, n_generations=2, tournament_size=3, top_k=3
    )
    assert ms_cfg.include_ms_terminals is True
    assert ms_cfg.max_depth == 4

    ohlcv = _make_synthetic_ohlcv(n_dates=70, n_syms=6, seed=77)
    ohlcv["close"].iloc[30, 0] = np.nan

    terminals, avail = build_terminals(
        ohlcv, include_ms_terminals=True, ms_lookback=15
    )
    # ML3: without intraday_5m_universe, ofi_norm_5m must be excluded from GP terminals
    assert "ofi_norm_5m" not in terminals
    active_ms = [n for n in MS_TERMINAL_NAMES if n != "ofi_norm_5m"]
    for name in BASE_TERMINAL_NAMES + tuple(active_ms):
        assert name in terminals
        assert terminals[name].shape == ohlcv["close"].shape
        assert np.isnan(terminals[name].iloc[30, 0])
        assert not np.isinf(terminals[name].to_numpy(dtype=float)).any()

    # After warmup, active MS terminals must produce finite non-empty values
    for name in active_ms:
        tail = terminals[name].iloc[25:]
        assert np.isfinite(tail.to_numpy(dtype=float)).sum() > 0
        assert GPNode(op="term", value=name).max_window() == 20

    # When intraday_5m_universe IS supplied, ofi_norm_5m is included and finite
    intraday_5m = {}
    for sym in ohlcv["close"].columns:
        bars = []
        for dt in ohlcv["close"].index:
            c0 = float(ohlcv["close"].loc[dt, sym]) if np.isfinite(ohlcv["close"].loc[dt, sym]) else 100.0
            for hh, mm in [(9, 35), (10, 0), (14, 55)]:
                ts = pd.Timestamp(dt) + pd.Timedelta(hours=hh, minutes=mm)
                bars.append({"Date": ts, "Open": c0 * 0.999, "High": c0 * 1.002, "Low": c0 * 0.998, "Close": c0 * 1.001, "Volume": 1000.0})
        intraday_5m[sym] = pd.DataFrame(bars).set_index("Date")
    terminals_5m, _ = build_terminals(
        ohlcv, include_ms_terminals=True, ms_lookback=15, intraday_5m_universe=intraday_5m
    )
    assert "ofi_norm_5m" in terminals_5m
    assert np.isfinite(terminals_5m["ofi_norm_5m"].iloc[25:].to_numpy(dtype=float)).sum() > 0

    # Causal prefix-invariance of MS terminals when future rows are perturbed
    cutoff = 45
    ohlcv_pert = {k: v.copy() for k, v in ohlcv.items()}
    for k in ohlcv_pert:
        ohlcv_pert[k].iloc[cutoff:] *= 2.5
    t_pert, _ = build_terminals(
        ohlcv_pert, include_ms_terminals=True, ms_lookback=15
    )
    for name in active_ms:
        pd.testing.assert_frame_equal(
            terminals[name].iloc[:cutoff],
            t_pert[name].iloc[:cutoff],
            atol=1e-12,
        )

    # Mining with MS8 profile enforces depth <= 4 on all returned factors
    labels = build_forward_labels(ohlcv["close"], holding_period=5, exec_lag=1)
    miner = GPFactorMiner(ms_cfg)
    selected = miner.mine(ohlcv, labels)
    for f in selected:
        assert f.node is not None
        assert f.node.depth() <= 4
        eval_panel = miner.evaluate_expression_on_panel(f.node, ohlcv, sign=f.sign)
        assert eval_panel.shape == ohlcv["close"].shape


def test_ml4_forbids_identical_binary_subtrees_and_min_discovery_t():
    from amine.fitness import SelectedFactor, select_top_k_factors
    from amine.gp import _has_degenerate_identical_binary_subtree

    x = GPNode(op="term", value="close")
    w = GPNode(op="win", value=10)
    assert _has_degenerate_identical_binary_subtree(GPNode(op="ts_corr", children=(x, x, w))) is True
    assert _has_degenerate_identical_binary_subtree(GPNode(op="ts_cov", children=(x, x, w))) is True
    assert _has_degenerate_identical_binary_subtree(GPNode(op="sub", children=(x, x))) is True
    assert _has_degenerate_identical_binary_subtree(GPNode(op="div", children=(x, x))) is True

    y = GPNode(op="term", value="volume")
    assert _has_degenerate_identical_binary_subtree(GPNode(op="ts_corr", children=(x, y, w))) is False

    # min_discovery_t gate allows < top_k factors instead of stuffing noise
    dates = pd.bdate_range("2022-01-03", periods=40)
    cols = ["A", "B", "C", "D"]
    rng = np.random.default_rng(11)
    labels = pd.DataFrame(rng.normal(size=(40, 4)), index=dates, columns=cols)
    strong = labels + pd.DataFrame(rng.normal(scale=0.3, size=(40, 4)), index=dates, columns=cols)
    weak = pd.DataFrame(rng.normal(size=(40, 4)), index=dates, columns=cols)
    cands = [
        SelectedFactor("f_strong", "strong", 1.0, 2.0, 3, 1, strong, None),
        SelectedFactor("f_weak", "weak", 1.0, 0.1, 3, 1, weak, None),
    ]
    kept = select_top_k_factors(
        cands, top_k=2, forward_returns_df=labels, min_discovery_t=3.0
    )
    assert [f.name for f in kept] == ["f_strong"]


def test_ml6_dimensionless_terminals_only():
    from amine.gp import DIMENSIONLESS_TERMINAL_NAMES, RAW_LEVEL_TERMINAL_NAMES

    ohlcv = _make_synthetic_ohlcv(n_dates=50, n_syms=5, seed=88)
    terms, _ = build_terminals(ohlcv, dimensionless_terminals_only=True)
    for name in DIMENSIONLESS_TERMINAL_NAMES:
        assert name in terms
        assert np.isfinite(terms[name].iloc[25:].to_numpy(dtype=float)).sum() > 0
    for raw_name in RAW_LEVEL_TERMINAL_NAMES:
        assert raw_name not in terms

    cfg = GPConfig(
        population_size=12,
        n_generations=2,
        tournament_size=3,
        top_k=2,
        dimensionless_terminals_only=True,
        seed=88,
    )
    miner = GPFactorMiner(cfg)
    assert set(miner.terminal_names) == set(DIMENSIONLESS_TERMINAL_NAMES)
    labels = build_forward_labels(ohlcv["close"], holding_period=5, exec_lag=1)
    selected = miner.mine(ohlcv, labels)
    import re
    for f in selected:
        for raw_name in RAW_LEVEL_TERMINAL_NAMES:
            assert not re.search(rf"\b{re.escape(raw_name)}\b", f.expression)


def test_ml16_all_28_numpy_ops_parity_with_pandas_reference():
    """ML16: all 28 operators in _evaluate_node_numpy match pandas evaluate_node (< 1e-10)."""
    from common.alpha101_operators import _build_group_idx_list
    from amine.gp import (
        OPERATOR_TABLE,
        _build_operator_table,
        _evaluate_node_numpy,
    )

    assert len(OPERATOR_TABLE) == 28

    ohlcv = _make_synthetic_ohlcv(n_dates=55, n_syms=10, seed=1610)
    # Inject NaNs (both tradable-missing and volume-only-missing), ties, and a constant column
    ohlcv["close"].iloc[12:15, 0] = np.nan
    ohlcv["volume"].iloc[20:23, 2] = np.nan
    ohlcv["close"].iloc[:, 3] = 50.0  # constant column
    ohlcv["volume"].iloc[:, 3] = 2000.0
    ohlcv["high"].iloc[18, 4:7] = ohlcv["high"].iloc[18, 4]  # cross-sectional tie
    ohlcv["low"].iloc[25:30, 5] = ohlcv["low"].iloc[25, 5]  # time-series tie

    terminals, avail = build_terminals(ohlcv)
    avail_arr = avail.to_numpy(dtype=bool, copy=False)
    terminals_np = {k: df.to_numpy(dtype=np.float64, copy=False) for k, df in terminals.items()}

    cols = list(avail.columns)
    sector_groups = {sym: f"SEC_{i % 3}" for i, sym in enumerate(cols)}
    group_idx_list = _build_group_idx_list(avail.columns, sector_groups)
    # Custom op_table (not `OPERATOR_TABLE` identity) forces pandas fallback in evaluate_node
    pandas_op_table = dict(_build_operator_table(sector_groups))

    t_close = GPNode(op="term", value="close")
    t_vol = GPNode(op="term", value="volume")
    t_ret = GPNode(op="term", value="returns")

    tested_ops: set[str] = set()
    for op_name, spec in OPERATOR_TABLE.items():
        tested_ops.add(op_name)
        windows = (5, 6) if "window" in spec.arg_types else (None,)
        for w in windows:
            if spec.arg_types == ("panel",):
                node = GPNode(op=op_name, children=(t_ret if op_name in ("signed_power_half", "signed_power_sq", "signed_log", "sigmoid", "abs", "neg") else t_close,))
            elif spec.arg_types == ("panel", "window"):
                node = GPNode(op=op_name, children=(t_close, GPNode(op="win", value=w)))
            elif spec.arg_types == ("panel", "panel"):
                node = GPNode(op=op_name, children=(t_close, t_vol))
            elif spec.arg_types == ("panel", "panel", "window"):
                node = GPNode(op=op_name, children=(t_close, t_vol, GPNode(op="win", value=w)))
            else:
                raise AssertionError(f"Unexpected arg_types {spec.arg_types} for {op_name}")

            got_arr, _ = _evaluate_node_numpy(
                node,
                terminals_np,
                avail_arr,
                group_idx_list=group_idx_list,
                subtree_cache=None,
            )
            ref_df = evaluate_node(node, terminals, avail, op_table=pandas_op_table)
            ref_arr = ref_df.to_numpy(dtype=np.float64)

            assert np.array_equal(np.isnan(got_arr), np.isnan(ref_arr)), f"NaN mask mismatch for {op_name}(w={w})"
            ok = ~np.isnan(ref_arr)
            if ok.any():
                max_diff = float(np.max(np.abs(got_arr[ok] - ref_arr[ok])))
                assert max_diff < 1e-10, f"Parity failed for {op_name}(w={w}): max_diff={max_diff:.3e}"

    assert tested_ops == set(OPERATOR_TABLE.keys())


def test_ml16_catastrophic_cancellation_stress_ts_std_corr_cov():
    """ML16: catastrophic cancellation (100x rally + constant windows) for _np_ts_std/corr/cov."""
    from common.alpha101_operators import _np_ts_corr, _np_ts_cov, _np_ts_std

    rng = np.random.default_rng(1611)
    T, N = 120, 6
    x = np.empty((T, N), dtype=np.float64)
    y = np.empty((T, N), dtype=np.float64)

    # Col 0: 100x rally (1e2 -> 1e4) followed by tiny oscillations + flat constant window
    x[:40, 0] = np.linspace(100.0, 10_000.0, 40)
    x[40:80, 0] = 10_000.0 + rng.normal(0.0, 1e-3, size=40)
    x[80:, 0] = 10_000.0  # strictly constant window after huge rally

    # Col 1: huge offset (1e7) + tiny noise (1e-2)
    x[:, 1] = 1e7 + rng.normal(0.0, 1e-2, size=T)
    # Col 2: constant throughout
    x[:, 2] = 12345.0
    # Col 3: 100x rally with embedded NaNs
    x[:, 3] = np.exp(np.linspace(0.0, np.log(100.0), T)) + rng.normal(0.0, 1e-4, size=T)
    x[30:35, 3] = np.nan
    x[70:95, 3] = 50.0
    # Col 4-5: standard random walks
    x[:, 4] = 1000.0 + np.cumsum(rng.normal(0.0, 0.5, size=T))
    x[:, 5] = 500.0 + np.cumsum(rng.normal(0.0, 1.0, size=T))

    y[:, 0] = 1e6 + 0.5 * (x[:, 0] - 10_000.0) + rng.normal(0.0, 1e-3, size=T)
    y[80:, 0] = 1e6
    y[:, 1] = 2e7 - 0.3 * (x[:, 1] - 1e7) + rng.normal(0.0, 1e-2, size=T)
    y[:, 2] = 54321.0
    y[:, 3] = 2.0 * x[:, 3] + rng.normal(0.0, 1e-3, size=T)
    y[32:37, 3] = np.nan
    y[:, 4] = 1000.0 + np.cumsum(rng.normal(0.0, 0.5, size=T))
    y[:, 5] = -x[:, 5] + rng.normal(0.0, 0.2, size=T)

    df_x = pd.DataFrame(x)
    df_y = pd.DataFrame(y)

    for w in (5, 20):
        # Exact two-pass per-window references (immune to pandas rolling float64 drift on 1e7 + 1e-2)
        exact_std = np.zeros((T, N), dtype=np.float64)
        exact_cov = np.zeros((T, N), dtype=np.float64)
        exact_corr = np.zeros((T, N), dtype=np.float64)
        for t in range(T):
            lo = max(0, t - w + 1)
            for j in range(N):
                sx = x[lo : t + 1, j]
                sx_v = sx[~np.isnan(sx)]
                if sx_v.size >= 2:
                    dx_s = sx_v - sx_v.mean()
                    exact_std[t, j] = np.sqrt(float(np.dot(dx_s, dx_s)) / float(sx_v.size - 1))
                sy = y[lo : t + 1, j]
                m = (~np.isnan(sx)) & (~np.isnan(sy))
                if int(m.sum()) >= 2:
                    dx = sx[m] - sx[m].mean()
                    dy = sy[m] - sy[m].mean()
                    exact_cov[t, j] = float(np.dot(dx, dy)) / float(int(m.sum()) - 1)
                    d_xy = float(np.sqrt(np.dot(dx, dx) * np.dot(dy, dy)))
                    exact_corr[t, j] = float(np.clip(np.dot(dx, dy) / d_xy, -1.0, 1.0)) if d_xy > 0.0 else 0.0

        # ts_std: matches exact two-pass reference (< 1e-10) across all stress columns
        got_std = _np_ts_std(x, w)
        assert float(np.max(np.abs(got_std - exact_std))) < 1e-10
        # Also verify parity against pandas rolling on columns where pandas does not lose precision
        ref_std_pd = df_x.rolling(w, min_periods=min(w, 2)).std().fillna(0.0).to_numpy(dtype=np.float64)
        assert float(np.max(np.abs(got_std[:, [2, 3, 4, 5]] - ref_std_pd[:, [2, 3, 4, 5]]))) < 1e-10

        # ts_cov: matches exact two-pass reference (rtol/atol < 1e-10) across all stress columns
        got_cov = _np_ts_cov(x, y, w)
        np.testing.assert_allclose(got_cov, exact_cov, rtol=1e-10, atol=1e-10)
        ref_cov_pd = df_x.rolling(w, min_periods=min(w, 2)).cov(df_y).fillna(0.0).to_numpy(dtype=np.float64)
        np.testing.assert_allclose(got_cov[:, [2, 3, 4, 5]], ref_cov_pd[:, [2, 3, 4, 5]], rtol=1e-10, atol=1e-10)

        # ts_corr
        got_corr = _np_ts_corr(x, y, w)
        assert float(np.max(np.abs(got_corr - exact_corr))) < 1e-10
        # Strictly constant windows must be exact 0.0
        assert np.all(got_corr[:, 2] == 0.0)
        assert np.all(got_corr[80 + w :, 0] == 0.0)


def test_ml16_strict_causal_prefix_invariance_all_ts_kernels():
    """ML16: exact 0.0 diff on [:cutoff] when future rows [cutoff:] are perturbed for all ts_* ops."""
    from amine.gp import OPERATOR_TABLE, _evaluate_node_numpy

    ohlcv = _make_synthetic_ohlcv(n_dates=70, n_syms=8, seed=1612)
    ohlcv["close"].iloc[10:13, 1] = np.nan
    ohlcv["volume"].iloc[22:25, 2] = np.nan

    cutoff = 45
    ohlcv_pert = {k: v.copy() for k, v in ohlcv.items()}
    for k in ohlcv_pert:
        ohlcv_pert[k].iloc[cutoff:] = ohlcv_pert[k].iloc[cutoff:] * 4.2 + 77.0

    t_full, m_full = build_terminals(ohlcv)
    t_pert, m_pert = build_terminals(ohlcv_pert)

    t_full_np = {k: df.to_numpy(dtype=np.float64, copy=False) for k, df in t_full.items()}
    t_pert_np = {k: df.to_numpy(dtype=np.float64, copy=False) for k, df in t_pert.items()}
    m_full_arr = m_full.to_numpy(dtype=bool, copy=False)
    m_pert_arr = m_pert.to_numpy(dtype=bool, copy=False)

    ts_ops = [name for name in OPERATOR_TABLE if name.startswith("ts_")]
    assert len(ts_ops) == 13

    t_close = GPNode(op="term", value="close")
    t_vol = GPNode(op="term", value="volume")

    for op_name in ts_ops:
        spec = OPERATOR_TABLE[op_name]
        for w in (5, 10):
            if spec.arg_types == ("panel", "window"):
                node = GPNode(op=op_name, children=(t_close, GPNode(op="win", value=w)))
            elif spec.arg_types == ("panel", "panel", "window"):
                node = GPNode(op=op_name, children=(t_close, t_vol, GPNode(op="win", value=w)))
            else:
                raise AssertionError(f"Unexpected ts op signature: {op_name} {spec.arg_types}")

            out_full, _ = _evaluate_node_numpy(node, t_full_np, m_full_arr)
            out_pert, _ = _evaluate_node_numpy(node, t_pert_np, m_pert_arr)

            pre_full = out_full[:cutoff]
            pre_pert = out_pert[:cutoff]
            assert np.array_equal(np.isnan(pre_full), np.isnan(pre_pert)), f"NaN prefix drift in {op_name}(w={w})"
            ok = ~np.isnan(pre_full)
            assert np.array_equal(pre_full[ok], pre_pert[ok]), f"Non-zero prefix drift in {op_name}(w={w})"


def test_ml16_subtree_lru_cache_bounded_eviction_and_order():
    """ML16: _SubtreeLRUCache enforces max_bytes and true LRU eviction order."""
    from amine.gp import _SubtreeLRUCache

    def _entry(val: float, shape: tuple[int, int] = (4, 5)) -> tuple[np.ndarray, np.ndarray]:
        return np.full(shape, val, dtype=np.float64), np.ones(shape, dtype=bool)

    e1 = _entry(1.0)
    entry_bytes = e1[0].nbytes + e1[1].nbytes  # 4*5*8 + 4*5*1 = 180 bytes

    # Zero-byte cache never stores anything
    zero_cache = _SubtreeLRUCache(max_bytes=0)
    zero_cache.put("k1", e1)
    assert len(zero_cache) == 0
    assert zero_cache.current_bytes == 0
    assert zero_cache.get("k1") is None

    # Capacity for exactly 2 entries
    cache = _SubtreeLRUCache(max_bytes=2 * entry_bytes)
    cache.put("k1", _entry(1.0))
    cache.put("k2", _entry(2.0))
    assert len(cache) == 2
    assert cache.current_bytes == 2 * entry_bytes

    # Oversized entry must be ignored without evicting existing entries
    oversized = _entry(99.0, shape=(10, 10))
    cache.put("huge", oversized)
    assert cache.get("huge") is None
    assert len(cache) == 2
    assert cache.current_bytes <= cache.max_bytes

    # Touch k1 -> k2 becomes LRU; inserting k3 must evict k2 and keep k1 & k3
    assert cache.get("k1") is not None
    cache.put("k3", _entry(3.0))
    assert cache.current_bytes <= cache.max_bytes
    assert len(cache) == 2
    assert cache.get("k2") is None
    assert cache.get("k1") is not None
    assert cache.get("k3") is not None

    # Overwriting existing key k1 updates bytes cleanly without leaking
    cache.put("k1", _entry(10.0))
    assert len(cache) == 2
    assert cache.current_bytes == 2 * entry_bytes
    got_k1 = cache.get("k1")
    assert got_k1 is not None and got_k1[0][0, 0] == 10.0


def test_ml16_end_to_end_gp_mine_equivalence_and_determinism():
    """ML16: GPFactorMiner.mine() equivalence vs pandas reference & determinism (sector/regime/seq_res)."""
    from amine.fitness import build_seed_library
    from amine.gp import _build_operator_table

    ohlcv = _make_synthetic_ohlcv(n_dates=90, n_syms=10, seed=1615)
    ohlcv["close"].iloc[15:18, 0] = np.nan
    ohlcv["volume"].iloc[25:28, 1] = np.nan
    labels = build_forward_labels(ohlcv["close"], holding_period=5, exec_lag=1)
    seed_lib = build_seed_library(ohlcv)

    cols = list(ohlcv["close"].columns)
    sector_groups = {sym: f"SGRP_{i % 3}" for i, sym in enumerate(cols)}
    regime_weights = pd.Series(
        np.linspace(0.6, 1.4, len(ohlcv["close"].index)),
        index=ohlcv["close"].index,
    )

    terminals, avail = build_terminals(ohlcv)
    pandas_op_table = dict(_build_operator_table(sector_groups))

    for seq_res in (True, False):
        cfg = GPConfig(
            population_size=16,
            n_generations=2,
            tournament_size=3,
            top_k=3,
            seed=1615,
            sequential_residual=seq_res,
            require_half_sign_consistency=False,
        )
        res1 = GPFactorMiner(cfg, sector_groups=sector_groups).mine(
            ohlcv,
            labels,
            seed_library=seed_lib,
            holding_period=5,
            regime_weights=regime_weights,
        )
        res2 = GPFactorMiner(cfg, sector_groups=sector_groups).mine(
            ohlcv,
            labels,
            seed_library=seed_lib,
            holding_period=5,
            regime_weights=regime_weights,
        )
        assert len(res1) >= 1
        assert [f.expression for f in res1] == [f.expression for f in res2]
        assert [f.sign for f in res1] == [f.sign for f in res2]

        for f1, f2 in zip(res1, res2):
            assert abs(f1.fitness - f2.fitness) < 1e-12
            pd.testing.assert_frame_equal(f1.panel, f2.panel, atol=1e-12, rtol=0.0)

            # Verify equivalence against reference pandas evaluate_node & evaluate_factor_fitness
            assert f1.node is not None
            ref_raw = evaluate_node(f1.node, terminals, avail, op_table=pandas_op_table)
            ref_oriented = ref_raw * f1.sign
            pd.testing.assert_frame_equal(f1.panel, ref_oriented, atol=1e-10, rtol=0.0)

            ref_fit = evaluate_factor_fitness(
                ref_raw,
                labels,
                node_count=f1.node.size(),
                library=seed_lib,
                availability_mask=avail,
                lambda_turnover=cfg.lambda_turnover,
                lambda_corr=cfg.lambda_corr,
                lambda_length=cfg.lambda_length,
                max_abs_corr=cfg.max_abs_corr,
                max_nodes=cfg.max_nodes,
                min_assets=cfg.min_assets,
                max_nan_fraction=cfg.max_nan_fraction,
                max_zero_std_fraction=cfg.max_zero_std_fraction,
                holding_period=5,
                regime_weights=regime_weights,
            )
            assert ref_fit.sign == f1.sign
            assert abs(ref_fit.fitness - f1.fitness) < 1e-10


def test_ml16_review_regressions_constant_windows_overflow_cancellation_inf_and_clamp():
    """ML16 review regressions (#11/#14): constant decimals, 1e155 overflow, 1e17 spike, future ±inf, w<=0."""
    from common.alpha101_operators import (
        _np_ts_corr,
        _np_ts_cov,
        _np_ts_delay,
        _np_ts_delta,
        _np_ts_max,
        _np_ts_mean,
        _np_ts_min,
        _np_ts_std,
        _np_ts_sum,
    )

    # 1a. Constant decimal windows after a non-constant bar -> exact 0.0 on scalar (n_bad<=2000) & chunked (n_bad>2000)
    const_vals = [0.1, 0.3, 0.7, 1.0 / 3.0, 2.0 / 3.0]
    for T_c, N_c in ((30, len(const_vals)), (80, 40)):
        x = np.empty((T_c, N_c), dtype=np.float64)
        y = np.empty((T_c, N_c), dtype=np.float64)
        for j in range(N_c):
            v = const_vals[j % len(const_vals)]
            x[:, j] = v
            y[:, j] = v * 2.0
            x[0, j] = v + 1.0  # non-constant leading bar forces bad-window fallback
            y[0, j] = v * 2.0 - 0.5
        for w in (3, 5, 10):
            s_out = _np_ts_std(x, w)
            c_out = _np_ts_corr(x, y, w)
            v_out = _np_ts_cov(x, y, w)
            assert np.all(s_out[w:] == 0.0), f"_np_ts_std non-zero on constant decimals (T={T_c}, N={N_c}, w={w})"
            assert np.all(c_out[w:] == 0.0), f"_np_ts_corr non-zero on constant decimals (T={T_c}, N={N_c}, w={w})"
            assert np.all(v_out[w:] == 0.0), f"_np_ts_cov non-zero on constant decimals (T={T_c}, N={N_c}, w={w})"

    # 1b. Large finite overflow guard (1e155) -> no NaN leak in _np_ts_std / _np_ts_corr
    big = np.array([[1e155, 2e155], [1.5e155, 2e155], [2e155, 2e155], [2.5e155, 2e155], [3e155, 2e155]], dtype=np.float64)
    big_y = np.array([[1.0, 2.0], [2.0, 3.0], [3.0, 4.0], [4.0, 5.0], [5.0, 6.0]], dtype=np.float64)
    std_big = _np_ts_std(big, 3)
    corr_big = _np_ts_corr(big, big_y, 3)
    assert np.all(np.isfinite(std_big))
    assert np.all(np.isfinite(corr_big))
    assert np.all(std_big[:, 1] == 0.0)
    assert np.all(corr_big[:, 1] == 0.0)
    assert np.all(corr_big[1:, 0] > 0.999999)

    # 2. 1e17 single-bar spike catastrophic cancellation in _np_ts_sum & _np_ts_mean (< 1e-12 vs exact)
    rng = np.random.default_rng(1620)
    arr_spike = rng.uniform(0.5, 2.5, size=(50, 4))
    arr_spike[5, 0] = 1e17
    arr_spike[5, 1] = -1e17
    w_s = 5
    got_sum = _np_ts_sum(arr_spike, w_s)
    got_mean = _np_ts_mean(arr_spike, w_s)
    exact_sum = np.zeros_like(arr_spike)
    exact_mean = np.zeros_like(arr_spike)
    for t in range(arr_spike.shape[0]):
        lo = max(0, t - w_s + 1)
        exact_sum[t] = arr_spike[lo : t + 1].sum(axis=0)
        exact_mean[t] = arr_spike[lo : t + 1].mean(axis=0)
    # Post-spike windows (t >= 10) must match exact sum/mean to < 1e-12
    assert float(np.max(np.abs(got_sum[10:] - exact_sum[10:]))) < 1e-12
    assert float(np.max(np.abs(got_mean[10:] - exact_mean[10:]))) < 1e-12

    # 3. Future ±inf strict 0.0 causal prefix-invariance on [:cutoff]
    base_x = rng.normal(100.0, 2.0, size=(60, 6))
    base_y = rng.normal(50.0, 1.5, size=(60, 6))
    cutoff = 35
    inf_x = base_x.copy()
    inf_y = base_y.copy()
    inf_x[cutoff + 2, 0] = np.inf
    inf_x[cutoff + 5, 2] = -np.inf
    inf_y[cutoff + 3, 1] = np.inf
    inf_y[cutoff + 6, 2] = -np.inf

    for fn in (_np_ts_sum, _np_ts_mean, _np_ts_std, _np_ts_max, _np_ts_min):
        out_base = fn(base_x, 10)
        out_inf = fn(inf_x, 10)
        assert np.array_equal(out_base[:cutoff], out_inf[:cutoff]), f"Prefix drift on future ±inf in {fn.__name__}"
    for fn2 in (_np_ts_corr, _np_ts_cov):
        out_base = fn2(base_x, base_y, 10)
        out_inf = fn2(inf_x, inf_y, 10)
        assert np.array_equal(out_base[:cutoff], out_inf[:cutoff]), f"Prefix drift on future ±inf in {fn2.__name__}"

    # 4. w <= 0 clamp in _np_ts_delay & _np_ts_delta matches w=1
    ref_delay_1 = _np_ts_delay(base_x, 1)
    ref_delta_1 = _np_ts_delta(base_x, 1)
    for bad_w in (0, -1, -5):
        np.testing.assert_array_equal(_np_ts_delay(base_x, bad_w), ref_delay_1)
        np.testing.assert_array_equal(_np_ts_delta(base_x, bad_w), ref_delta_1)
