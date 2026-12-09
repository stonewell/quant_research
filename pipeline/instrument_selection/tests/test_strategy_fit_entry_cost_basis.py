"""Pillar-B screening supplies an EXPLICIT cost basis (`BASE_VERSION 3.1.0`).

`compute_strategy_simulation_fit` sweeps one asset at a time and its per-symbol
`except` turns any strategy exception into an all-zero row. Once
`BaseBlendAllocationStrategy` stopped self-deriving its stop anchor, every blend
symbol raised `ValueError: no operator cost basis ...` and was silently scored
`0.0` -- i.e. a blend strategy could not rank ANY instrument.

This screening path has no operator ledger, so the arm is chosen deliberately:
`reference` (decision-day close), the exact value the pre-3.1 kernel used, which
keeps every score bit-identical.

What is pinned:

  1. The raw call the pillar makes DOES raise without a basis (the defect).
  2. With the merge: no `Simulation fit failed` warning, the held symbol is
     actually traded, and the caller's `params` dict is not mutated.
  3. BIT-IDENTITY: the merged per-symbol run equals a run handed the explicit
     `{symbol: Close}` map up front (same numbers, same trades).
  4. Rule-10 probe: a DIFFERENT cost (`90.0` vs the ~100 closes) moves the
     result, so the equality above is not an insensitive-metric accident.

100% offline: synthetic OHLCV only (`common.testing.make_ohlcv_from_closes`).
"""

import os
import sys
import warnings

import numpy as np
import pandas as pd
import pytest

_PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
for _group in ("pipeline", "ml"):
    _group_dir = os.path.join(_PROJECT_ROOT, _group)
    if _group_dir not in sys.path:
        sys.path.insert(0, _group_dir)

from common.testing import make_ohlcv_from_closes

from selectorbot.strategy_fit import (
    _params_with_reference_cost_basis,
    _reference_entry_cost_basis,
    compute_strategy_simulation_fit,
)

from pipeline.research.blend.blend_base import BaseBlendAllocationStrategy
from research_strategy.rs.config import StrategyConfig

_SUBJECT = "AAA"
_FOREIGN_COST = 90.0
_N_BARS = 40


def _dates(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2021-01-04", periods=n)


def _universe(n_bars: int = _N_BARS) -> dict:
    """`AAA` declines 2%/bar after two flat bars (so a stop can fire); rest flat."""
    subject = np.empty(n_bars, dtype=float)
    subject[0] = 100.0
    subject[1] = 100.0
    subject[2:] = 100.0 * np.power(0.98, np.arange(1, n_bars - 1))
    steady = np.full(n_bars, 100.0)
    universe = {
        _SUBJECT: make_ohlcv_from_closes(subject),
        "BBB": make_ohlcv_from_closes(steady),
        "BIL": make_ohlcv_from_closes(steady),
    }
    dates = _dates(n_bars)
    for df in universe.values():
        df.index = dates
    return universe


def _make_cfg() -> StrategyConfig:
    cfg = StrategyConfig(cash_proxy="BIL")
    cfg.blend_stop_mode = "fixed_pct"
    cfg.blend_enable_vol_targeting = False
    cfg.blend_enable_cyq_quality_gate = False
    cfg.blend_enable_structural_regime = False
    cfg.blend_min_entry_bars = 1
    cfg.blend_min_holding_bars = 200
    cfg.blend_min_weight_change = 0.05
    cfg.blend_max_single_position = 0.20
    cfg.blend_bull_max_single_position = 0.20
    cfg.blend_dynamic_cash_deployment = True
    cfg.blend_preemptive_thrust_deployment = False
    cfg.blend_weighting_mode = "static"
    return cfg


class _HoldFirstRiskySub:
    """Holds the first non-cash name of whatever (mini) universe it is given."""

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(np.nan, index=idx, columns=list(universe.keys()))
        out.iloc[0] = 0.0
        risky = [s for s in universe if s not in ("BIL", "511880", "GC001")]
        if risky:
            out.loc[idx[0], risky[0]] = 0.30
        return out


class _HoldingBlend(BaseBlendAllocationStrategy):
    def __init__(self, config=None):
        super().__init__(name="selector_cost_basis_blend", param_prefix="blend", config=config)

    def get_sub_strategies(self, universe, params=None):
        return {"const": _HoldFirstRiskySub()}

    def get_sub_strategy_weights(self, params=None):
        return {"const": 1.0}

    def explain_weights(self, params):
        return "test fixture: constant 30% holding"

    def warmup_bars(self, params=None):
        return 1


def test_raw_pillar_call_without_basis_raises():
    """Non-vacuity: the exact call the pillar makes is the guard victim."""
    universe = _universe()
    blend = _HoldingBlend(config=_make_cfg())
    mini_u = {_SUBJECT: universe[_SUBJECT], "BIL": universe["BIL"]}
    with pytest.raises(ValueError, match="no operator cost basis"):
        blend.generate_weights(mini_u, {})


def test_simulation_fit_injects_reference_arm_without_mutating_params():
    universe = _universe()
    blend = _HoldingBlend(config=_make_cfg())
    params = {"rebalance_freq_days": 5}
    params_before = dict(params)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sim_df = compute_strategy_simulation_fit(
            universe, strategy_instance=blend, params=params, cash_proxy="BIL"
        )

    failures = [w for w in caught if "Simulation fit failed" in str(w.message)]
    assert not failures, [str(w.message) for w in failures]
    assert params == params_before, "compute_strategy_simulation_fit mutated params"

    row = sim_df.loc[_SUBJECT]
    assert bool(row["sim_traded"]), "held name never traded: the basis was not merged"
    assert int(row["sim_rebalances"]) > 0

    # the unit the loop actually hands over
    mini_u = {_SUBJECT: universe[_SUBJECT], "BIL": universe["BIL"]}
    merged = _params_with_reference_cost_basis(mini_u, params)
    reference = _reference_entry_cost_basis(mini_u)
    assert set(merged["entry_cost_basis"]) == set(reference) == set(mini_u)
    for symbol, series in reference.items():
        pd.testing.assert_series_equal(merged["entry_cost_basis"][symbol], series)
    assert params == params_before


def test_simulation_fit_is_bit_identical_to_an_explicit_close_map():
    """Merged per-mini run == run handed `{symbol: Close}` up front."""
    universe = _universe()
    blend = _HoldingBlend(config=_make_cfg())
    params = {"rebalance_freq_days": 5}
    explicit = dict(
        params, entry_cost_basis={s: df["Close"] for s, df in universe.items()}
    )

    merged_df = compute_strategy_simulation_fit(
        universe, strategy_instance=blend, params=params, cash_proxy="BIL"
    )
    explicit_df = compute_strategy_simulation_fit(
        universe, strategy_instance=blend, params=explicit, cash_proxy="BIL"
    )

    numeric = [c for c in merged_df.columns if c.startswith("sim_")]
    pd.testing.assert_frame_equal(
        merged_df[numeric].sort_index(), explicit_df[numeric].sort_index()
    )
    assert _params_with_reference_cost_basis(universe, explicit) is explicit


def test_a_different_cost_moves_the_result():
    """Rule 10: the equality above is a sensitive probe, not a flat metric."""
    full = _universe()
    # One risky leg + cash only: an explicit cost map for `_SUBJECT` must not also
    # have to cover `BBB` (an explicit input is authoritative, never widened here).
    universe = {_SUBJECT: full[_SUBJECT], "BIL": full["BIL"]}
    blend = _HoldingBlend(config=_make_cfg())
    explicit = {"rebalance_freq_days": 5, "entry_cost_basis": {_SUBJECT: _FOREIGN_COST}}

    merged_df = compute_strategy_simulation_fit(
        universe, strategy_instance=blend, params={}, cash_proxy="BIL"
    )
    foreign_df = compute_strategy_simulation_fit(
        universe, strategy_instance=blend, params=explicit, cash_proxy="BIL"
    )
    assert merged_df.loc[_SUBJECT, "sim_sharpe"] != foreign_df.loc[_SUBJECT, "sim_sharpe"]
