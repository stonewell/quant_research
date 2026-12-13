"""Unit tests for amine/strategy.py AlphaMiningStrategy.

100% offline: uses synthetic universes and precomputed score panels only.
Verifies sparse weights contract, explicit 0.0 for excluded symbols,
semantic version == "1.3.0", and ZERO lightgbm import dependency.
"""

import builtins
import importlib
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

from common.testing import make_ohlcv_from_closes


def _make_universe(n_dates: int = 25, symbols=("A", "B", "C", "D")):
    dates = pd.bdate_range("2023-01-02", periods=n_dates)
    universe = {}
    for i, sym in enumerate(symbols):
        closes = 100.0 + (i + 1) * np.linspace(0.0, 10.0, n_dates)
        df = make_ohlcv_from_closes(closes)
        df.index = dates
        universe[sym] = df
    return universe, dates


def test_strategy_imports_without_lightgbm(monkeypatch):
    """Verify `import amine.strategy` never touches or requires `lightgbm`."""
    saved_modules = {}
    for mod_name in list(sys.modules.keys()):
        if mod_name == "lightgbm" or mod_name.startswith("lightgbm.") or mod_name in ("amine", "amine.strategy"):
            saved_modules[mod_name] = sys.modules.pop(mod_name)

    real_import = builtins.__import__

    def _block_lgb(name, *args, **kwargs):
        if name == "lightgbm" or name.startswith("lightgbm."):
            raise ImportError("lightgbm is intentionally blocked in this test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_lgb)
    try:
        mod = importlib.import_module("amine.strategy")
        assert mod.AlphaMiningStrategy.version == "1.3.0"
        assert "lightgbm" not in sys.modules
    finally:
        # Restore original module state cleanly
        for mod_name in ("amine", "amine.strategy"):
            sys.modules.pop(mod_name, None)
        sys.modules.update(saved_modules)


def test_strategy_sparse_weights_explicit_zeros_and_cadence():
    from amine.strategy import AlphaMiningStrategy

    universe, dates = _make_universe(n_dates=20, symbols=("A", "B", "C", "D"))
    # First 2 rows have NaN scores; rebalance starts at bar index 2, then every k=5 bars (2, 7, 12, 17)
    scores = pd.DataFrame(np.nan, index=dates, columns=["A", "B", "C", "D"], dtype=float)
    scores.iloc[2:10] = [10.0, 8.0, 2.0, 1.0]   # top-2: A, B
    scores.iloc[10:] = [1.0, 2.0, 8.0, 10.0]    # top-2: D, C (A, B now excluded -> explicit 0.0)

    strat = AlphaMiningStrategy(score_panel=scores, top_n=2, rebalance_every=5, warmup=10)
    assert strat.version == "1.3.0"
    assert strat.warmup_bars() == 10
    assert "AlphaMiningStrategy v1.3.0" in strat.explain_weights()

    weights = strat.generate_weights(universe)
    expected_rebal_pos = {2, 7, 12, 17}

    for pos in range(len(dates)):
        row = weights.iloc[pos]
        if pos in expected_rebal_pos:
            # No NaN on rebalance rows: excluded symbols MUST be explicit 0.0
            assert row.notna().all()
            assert np.isclose(row.sum(), 1.0, atol=1e-12)
            if pos in (2, 7):
                assert np.isclose(row["A"], 0.5)
                assert np.isclose(row["B"], 0.5)
                assert row["C"] == 0.0
                assert row["D"] == 0.0
            else:
                # Previously held A, B must explicitly reset to 0.0
                assert row["A"] == 0.0
                assert row["B"] == 0.0
                assert np.isclose(row["C"], 0.5)
                assert np.isclose(row["D"], 0.5)
        else:
            # Strict sparse weights: non-rebalance days are all NaN (no ffill)
            assert row.isna().all()


def test_warmup_does_not_skip_leading_bars():
    """``warmup`` is a ``warmup_bars()``-only knob: it must NOT move the first rebalance bar.

    INTENTIONAL: ``generate_weights`` never skips leading bars from ``warmup`` because the
    score panel is pre-warmed over full history and ``common.allocation_search.run_walkforward``
    already prepends a warmup fold buffer -- skipping again would double-count the warmup.
    """
    from amine.strategy import AlphaMiningStrategy

    universe, dates = _make_universe(n_dates=20, symbols=("A", "B", "C", "D"))
    scores = pd.DataFrame(np.nan, index=dates, columns=["A", "B", "C", "D"], dtype=float)
    # First bar with finite scores is index 3; keep all later bars scored.
    scores.iloc[3:] = [4.0, 3.0, 2.0, 1.0]

    w_no_warmup = AlphaMiningStrategy(
        score_panel=scores, top_n=2, rebalance_every=4, warmup=0
    )
    w_warmup_10 = AlphaMiningStrategy(
        score_panel=scores, top_n=2, rebalance_every=4, warmup=10
    )
    assert w_warmup_10.warmup_bars() == 10

    weights_0 = w_no_warmup.generate_weights(universe)
    weights_10 = w_warmup_10.generate_weights(universe)

    expected_first = dates[3]
    assert weights_0.first_valid_index() == expected_first
    assert weights_10.first_valid_index() == expected_first
    # Identical sparse panels: warmup changes nothing in weight generation.
    pd.testing.assert_frame_equal(weights_0, weights_10)


def test_ml2_rank_hysteresis_reduces_turnover():
    from amine.strategy import AlphaMiningStrategy

    universe, dates = _make_universe(n_dates=15, symbols=("A", "B", "C", "D", "E"))
    scores = pd.DataFrame(index=dates, columns=["A", "B", "C", "D", "E"], dtype=float)
    # Bar 0: A, B are top-2 (scores 10, 9)
    scores.iloc[0:] = [10.0, 9.0, 5.0, 4.0, 1.0]
    # Bar 5: C, D overtake slightly (scores 9.5, 9.2), while A, B drop to rank 3 & 4 (8.5, 8.0)
    scores.iloc[5:10] = [8.5, 8.0, 9.5, 9.2, 1.0]
    # Bar 10: A, B drop to rank 5 (score 0.5, 0.4) -> must exit even with exit_rank_n=4
    scores.iloc[10:] = [0.5, 0.4, 9.5, 9.2, 5.0]

    w_no_hyst = AlphaMiningStrategy(score_panel=scores, top_n=2, rebalance_every=5).generate_weights(universe)
    w_hyst = AlphaMiningStrategy(
        score_panel=scores, top_n=2, rebalance_every=5, exit_rank_n=4
    ).generate_weights(universe)

    # Without hysteresis: bar 5 switches completely from {A, B} to {C, D}
    assert w_no_hyst.iloc[5]["A"] == 0.0 and w_no_hyst.iloc[5]["C"] == 0.5
    # With hysteresis (exit_rank_n=4): bar 5 retains {A, B} at 0.5 each, C/D stay 0.0
    assert w_hyst.iloc[5]["A"] == 0.5 and w_hyst.iloc[5]["B"] == 0.5
    assert w_hyst.iloc[5]["C"] == 0.0 and w_hyst.iloc[5]["D"] == 0.0
    # Bar 10: A, B fell to rank 4 & 5 (> exit_rank_n? A is rank 4 so kept, B is rank 5 so exited!)
    assert w_hyst.iloc[10]["B"] == 0.0
    assert w_hyst.iloc[10]["A"] == 0.5
    assert w_hyst.iloc[10]["C"] == 0.5

    to_no = float(w_no_hyst.dropna().diff().abs().sum().sum())
    to_hyst = float(w_hyst.dropna().diff().abs().sum().sum())
    assert to_hyst < to_no


def test_ml2_causal_score_ema_smoothing():
    from amine.strategy import AlphaMiningStrategy

    universe, dates = _make_universe(n_dates=12, symbols=("A", "B", "C"))
    scores = pd.DataFrame(
        [[10.0, 5.0, 1.0]] * 6 + [[0.0, 6.0, 1.0]] + [[10.0, 5.0, 1.0]] * 5,
        index=dates,
        columns=["A", "B", "C"],
        dtype=float,
    )
    # Without EMA, single-day blip at bar 6 flips top-1 from A to B
    w_raw = AlphaMiningStrategy(score_panel=scores, top_n=1, rebalance_every=6).generate_weights(universe)
    assert w_raw.iloc[6]["B"] == 1.0

    # With causal EMA(span=5), smoothed A stays above B at bar 6
    w_ema = AlphaMiningStrategy(
        score_panel=scores, top_n=1, rebalance_every=6, score_ema_span=5
    ).generate_weights(universe)
    assert w_ema.iloc[6]["A"] == 1.0
    assert w_ema.iloc[6]["B"] == 0.0

    # Causality check: modifying future scores at bar 10 must not change bar 6 weights
    scores_fut = scores.copy()
    scores_fut.iloc[10:] = -999.0
    w_ema_fut = AlphaMiningStrategy(
        score_panel=scores_fut, top_n=1, rebalance_every=6, score_ema_span=5
    ).generate_weights(universe)
    pd.testing.assert_series_equal(w_ema.iloc[6], w_ema_fut.iloc[6])


def test_ml2_inv_vol_weighting_and_sector_cap():
    from amine.strategy import AlphaMiningStrategy

    dates = pd.bdate_range("2023-01-02", periods=30)
    rng = np.random.default_rng(7)
    # A has 3x lower vol than B; C, D are in same sector as A
    rets_low = rng.normal(0.0, 0.005, size=30)
    rets_high = rng.normal(0.0, 0.030, size=30)
    universe = {}
    for sym, r in [("A", rets_low), ("B", rets_high), ("C", rets_low), ("D", rets_high)]:
        c = 100.0 * np.cumprod(1.0 + r)
        universe[sym] = pd.DataFrame(
            {"Open": c, "High": c, "Low": c, "Close": c, "Volume": 1000.0}, index=dates
        )
    scores = pd.DataFrame(
        np.tile([10.0, 9.0, 8.0, 1.0], (30, 1)),
        index=dates,
        columns=["A", "B", "C", "D"],
        dtype=float,
    )
    strat_iv = AlphaMiningStrategy(
        score_panel=scores,
        top_n=2,
        rebalance_every=25,
        weighting_mode="inv_vol",
    )
    w_iv = strat_iv.generate_weights(universe).iloc[25]
    assert np.isclose(w_iv.sum(), 1.0)
    assert w_iv["A"] > w_iv["B"] * 2.0

    # Sector cap: A and C both in "Tech", B in "Fin", max_sector_weight=0.50
    strat_cap = AlphaMiningStrategy(
        score_panel=scores,
        top_n=3,
        rebalance_every=25,
        weighting_mode="equal",
        max_sector_weight=0.50,
        sector_groups={"A": "Tech", "C": "Tech", "B": "Fin", "D": "Fin"},
    )
    w_cap = strat_cap.generate_weights(universe).iloc[25]
    assert np.isclose(w_cap["A"] + w_cap["C"], 0.50, atol=1e-10)
    assert np.isclose(w_cap["B"], 0.50, atol=1e-10)
    assert w_cap["D"] == 0.0


def test_ml10_max_single_weight_alone_and_joint_sector_cap():
    """ML10: verify opt-in max_single_weight alone, jointly with max_sector_weight, and legacy parity."""
    from amine.strategy import AlphaMiningStrategy

    dates = pd.bdate_range("2023-01-02", periods=30)
    rng = np.random.default_rng(11)
    symbols = [f"S{i:02d}" for i in range(18)]
    universe = {}
    for i, sym in enumerate(symbols):
        # Give S00/S01 much lower vol so inv_vol tries to overweight them well above 0.08
        vol = 0.002 if i < 2 else 0.025
        c = 100.0 * np.cumprod(1.0 + rng.normal(0.0, vol, size=len(dates)))
        universe[sym] = pd.DataFrame(
            {"Open": c, "High": c, "Low": c, "Close": c, "Volume": 1000.0}, index=dates
        )

    base_scores = np.linspace(18.0, 1.0, len(symbols))
    scores = pd.DataFrame(
        np.tile(base_scores, (len(dates), 1)), index=dates, columns=symbols, dtype=float
    )
    sector_groups = {sym: f"sec_{i % 4}" for i, sym in enumerate(symbols)}

    # 1. Legacy parity when max_single_weight=None
    w_legacy_a = AlphaMiningStrategy(
        score_panel=scores, top_n=15, rebalance_every=10, weighting_mode="inv_vol"
    ).generate_weights(universe)
    w_legacy_b = AlphaMiningStrategy(
        score_panel=scores,
        top_n=15,
        rebalance_every=10,
        weighting_mode="inv_vol",
        max_single_weight=None,
    ).generate_weights(universe)
    pd.testing.assert_frame_equal(w_legacy_a, w_legacy_b)
    # Without cap, low-vol S00 exceeds 0.08
    assert float(w_legacy_a.iloc[20]["S00"]) > 0.08

    # 2. max_single_weight=0.08 alone (top_n=15 => 15 * 0.08 = 1.20 >= 1.0)
    strat_single = AlphaMiningStrategy(
        score_panel=scores,
        top_n=15,
        rebalance_every=10,
        weighting_mode="inv_vol",
        max_single_weight=0.08,
    )
    assert "max_single_weight=0.08" in strat_single.explain_weights()
    w_single = strat_single.generate_weights(universe)
    for pos in range(len(dates)):
        row = w_single.iloc[pos]
        if pos % 10 == 0:
            assert row.notna().all()
            assert float(row.max()) <= 0.08 + 1e-12
            assert float(row.sum()) <= 1.0 + 1e-12
            assert np.isclose(float(row.sum()), 1.0, atol=1e-9)
            # Excluded symbols S15..S17 must be explicit 0.0
            for ex in ("S15", "S16", "S17"):
                assert row[ex] == 0.0
        else:
            assert row.isna().all()

    # 3. Joint max_single_weight=0.08 + max_sector_weight=0.25
    strat_joint = AlphaMiningStrategy(
        score_panel=scores,
        top_n=15,
        rebalance_every=10,
        weighting_mode="inv_vol",
        max_single_weight=0.08,
        max_sector_weight=0.25,
        sector_groups=sector_groups,
    )
    w_joint = strat_joint.generate_weights(universe)
    row20 = w_joint.iloc[20]
    assert row20.notna().all()
    assert float(row20.max()) <= 0.08 + 1e-12
    assert float(row20.sum()) <= 1.0 + 1e-12
    for sec in ("sec_0", "sec_1", "sec_2", "sec_3"):
        sec_sum = float(sum(row20[s] for s in symbols if sector_groups[s] == sec))
        assert sec_sum <= 0.25 + 1e-12
    for ex in ("S15", "S16", "S17"):
        assert row20[ex] == 0.0
    assert w_joint.iloc[21].isna().all()
