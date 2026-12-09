"""Operator cost basis as the ONLY stop anchor (`BASE_VERSION 3.0.0`, 2026-12-08).

What this file pins, in one place:

  1. THE ANCHOR IS THE OPERATOR'S COST, NOT THE CLOSE -- on a held symbol the
     risk-control entry anchor comes from `params["entry_cost_basis"]`. The probe
     is the exact bar the `fixed_pct` stop fires on: with `cost=90` on a 2%/bar
     decline from 100, the stop can only land on bar 11; a close-derived anchor
     (100) would land on bar 6. Quotes both, so the two anchors are not
     interchangeable (Rule 10).
  2. HELD + NO USABLE BASIS => `ValueError` (fail closed) -- absent, `None`,
     `0.0` and negative all raise, and the message names the symbol and the bar.
     There is no close fallback, no zero fallback, no warn-and-continue.
  3. NO POSITION => NO ANCHOR DEMAND => NO ERROR -- an all-zero book (cold start,
     fresh pool entry, yesterday's target 0) returns normally with no basis at all.

100% offline: synthetic OHLCV only (`common.testing.make_ohlcv_from_closes`),
no network, no real market data.
"""

import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
_REPO_ROOT = os.path.dirname(_PROJECT_ROOT)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import numpy as np
import pandas as pd
import pytest

from common.testing import make_ohlcv_from_closes
from pipeline.research.blend.blend_base import BaseBlendAllocationStrategy
from pipeline.research_strategy.rs.config import StrategyConfig

_SUBJECT = "600519.SH"
_N_DAYS = 40
_COST = 90.0  # deliberately different from every close in the fixture


# ---------------------------------------------------------------------------
# synthetic universe (offline)
# ---------------------------------------------------------------------------


def _dates(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2021-01-04", periods=n)


def _decline_universe(n_days: int = _N_DAYS) -> dict:
    """`_SUBJECT` closes 100, 100, then -2%/bar. Every other name is flat at 100.

    Bar 0 -> 100 and bar 1 -> 100 make the FIRST anchor bar (t=1, the first bar
    with a prior-day holding) close at exactly 100.0, so "anchor == cost (90)" and
    "anchor == close (100)" predict different stop bars.
    """
    t = np.arange(n_days)
    subject = np.empty(n_days, dtype=float)
    subject[0] = 100.0
    subject[1] = 100.0
    subject[2:] = 100.0 * np.power(0.98, np.arange(1, n_days - 1))
    steady = np.full(n_days, 100.0)
    universe = {
        _SUBJECT: make_ohlcv_from_closes(subject),
        "600000.SH": make_ohlcv_from_closes(steady),
        "601857.SH": make_ohlcv_from_closes(steady),
        "BIL": make_ohlcv_from_closes(steady),
    }
    dates = _dates(n_days)
    for df in universe.values():
        df.index = dates
    return universe


# ---------------------------------------------------------------------------
# engines under test
# ---------------------------------------------------------------------------


def _make_cfg() -> StrategyConfig:
    """Deterministic engine: fixed-percent stop, no vol targeting, no structural gates.

    Inertia stays ON (`min_holding_bars=200`) so the `asset_emergency_df` write is
    the ONLY thing that can release the held name -- that is what makes the stop
    bar observable in the delivered weights.
    """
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


class _ConstantHoldingSub:
    """A sub-strategy that holds `_SUBJECT` at a fixed weight from bar 0 on."""

    def __init__(self, symbol: str, weight: float):
        self._symbol = symbol
        self._weight = weight

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(np.nan, index=idx, columns=list(universe.keys()))
        out.iloc[0] = 0.0
        out.loc[idx[0], self._symbol] = self._weight
        return out


class _ZeroHoldingSub:
    """A sub-strategy that holds NOTHING (every cell `0.0` on the first row)."""

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(np.nan, index=idx, columns=list(universe.keys()))
        out.iloc[0] = 0.0
        return out


class _HoldingBlend(BaseBlendAllocationStrategy):
    def __init__(self, config=None):
        super().__init__(name="cost_basis_blend", param_prefix="blend", config=config)

    def get_sub_strategies(self, universe, params=None):
        return {"const": _ConstantHoldingSub(_SUBJECT, 0.30)}

    def get_sub_strategy_weights(self, params=None):
        return {"const": 1.0}


class _EmptyBlend(BaseBlendAllocationStrategy):
    def __init__(self, config=None):
        super().__init__(name="cost_basis_empty", param_prefix="blend", config=config)

    def get_sub_strategies(self, universe, params=None):
        return {"zero": _ZeroHoldingSub()}

    def get_sub_strategy_weights(self, params=None):
        return {"zero": 1.0}


def _dense_book(sparse: pd.DataFrame) -> pd.DataFrame:
    return sparse.ffill().fillna(0.0)


# ---------------------------------------------------------------------------
# 1. anchor == operator cost (and demonstrably NOT the anchor-bar close)
# ---------------------------------------------------------------------------


def test_anchor_uses_operator_cost_basis_not_close():
    universe = _decline_universe()
    sparse = _HoldingBlend(config=_make_cfg()).generate_weights(
        universe, {"entry_cost_basis": {_SUBJECT: _COST}}
    )
    book = _dense_book(sparse)
    held = book[_SUBJECT]

    # Non-vacuity: the name IS held from the first bar, so an anchor is demanded.
    assert float(held.iloc[0]) > 1e-4, "fixture error: nothing was ever held"

    # The stop bar is a closed-form function of the anchor:
    #   cost anchor  (90.0) -> threshold 0.92*90 = 82.80  -> first bar below it is
    #                         index 11 (81.71; index 10 is 83.37)
    #   close anchor (100)  -> threshold 0.92*100 = 92.00 -> first bar below is
    #                         index 6 (90.39; index 5 is 92.24)
    closes = universe[_SUBJECT]["Close"].reindex(book.index)
    below_cost = closes[closes < 0.92 * _COST]
    below_close = closes[closes < 0.92 * float(closes.iloc[1])]
    assert below_cost.index[0] != below_close.index[0], "fixture error: anchors not separable"
    expected_stop = book.index.get_loc(below_cost.index[0])
    assert expected_stop != book.index.get_loc(below_close.index[0])

    # Held up to (but not including) the stop bar, flat from the stop bar on...
    assert float(held.iloc[expected_stop - 1]) > 1e-4
    assert float(held.iloc[expected_stop]) == 0.0, (
        f"stop fired at {held[held <= 0.0].index[0]!s} instead of "
        f"{book.index[expected_stop]!s} -- the anchor is not the operator cost"
    )


# ---------------------------------------------------------------------------
# 2. held + missing / non-positive basis => fail closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "basis",
    [
        {},                    # absent entirely
        {_SUBJECT: None},      # present but unset
        {_SUBJECT: 0.0},       # zero
        {_SUBJECT: -12.5},     # negative
    ],
    ids=["absent", "none", "zero", "negative"],
)
def test_held_symbol_without_cost_basis_raises(basis):
    universe = _decline_universe()
    with pytest.raises(ValueError, match="no operator cost basis for held symbol"):
        _HoldingBlend(config=_make_cfg()).generate_weights(universe, {"entry_cost_basis": basis})


def test_error_names_symbol_and_bar():
    universe = _decline_universe()
    with pytest.raises(ValueError) as excinfo:
        _HoldingBlend(config=_make_cfg()).generate_weights(universe, {})
    msg = str(excinfo.value)
    # The anchor is first demanded on the second bar (the first with a prior-day
    # holding); the operator needs both the symbol and the date to locate it.
    assert _SUBJECT in msg
    assert str(_dates(_N_DAYS)[1]) in msg


# ---------------------------------------------------------------------------
# 3. no position => no anchor demand => no error
# ---------------------------------------------------------------------------


def test_no_position_requires_no_cost_basis():
    universe = _decline_universe()
    # Non-vacuity: this fixture really is an all-zero book, so no anchor is due.
    dense = _dense_book(
        _EmptyBlend(config=_make_cfg()).generate_weights(universe, {})
    )
    risky = [c for c in dense.columns if c != "BIL"]
    assert float(dense[risky].abs().to_numpy().max()) == 0.0, "fixture error: something was held"

    # No `entry_cost_basis` key at all -- must return normally, not raise.
    out = _EmptyBlend(config=_make_cfg()).generate_weights(universe, {})
    assert isinstance(out, pd.DataFrame)
    assert len(out) > 0
