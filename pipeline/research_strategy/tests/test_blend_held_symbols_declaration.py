"""The CALLER declares what "held" means: `params["held_symbols"]` (`BASE_VERSION 3.2.0`).

`params["entry_cost_basis"]` is an OPERATOR input -- it can only describe real broker
positions, because only a real position has a weighted fill cost and a stop ladder that
matters. The engine used to infer "held" exclusively from its own simulated book
(`prev_w > 1e-4`), so on the live path a `600900.SH on 2024-02-23` historical shadow
position demanded an operator cost nobody could supply (hard `ValueError`). This file
pins the declaration contract that fixes it:

  1. LIVE SEMANTICS: `held_symbols={"A"}`, cost only for A, the simulated book holds B on
     a historical bar => NO error, and B's entry anchor is that bar's CLOSE
     (`reference` basis). The probe is the exact stop bar: B declines 2%/bar from a
     close of 100, so a close anchor stops at bar 6 while a cost anchor (90) stops at
     bar 11 -- both bars are quoted, so the two anchors are not interchangeable
     (Rule 10).
  2. LIVE MISSING COST: A declared symbol with no cost still fails closed, message
     names A.
  3. BACKTEST UNCHANGED: omitting `held_symbols` keeps the 3.1.0 behaviour -- a
     simulated holding with no cost STILL raises (regression guard against using the
     declaration to bypass the mandatory input).
  4. EMPTY BOOK: `held_symbols=[]` + empty cost map returns normally (the empty
     iterable is the explicit declaration "no current holdings", not "backtest").
  5. DISCRIMINATING: same universe, same fixture -- `held_symbols=None` raises while a
     full declaration (with cost == close on every bar) does not, and the two arms'
     FINAL-BAR target weights are bit-identical, proving the historical-shadow
     reference anchor moves nothing on the live decision.

100% offline: synthetic OHLCV only (`common.testing.make_ohlcv_from_closes`), no
network, no real market data.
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

_SUBJECT = "600519.SH"   # the declining name (its anchor bar / stop bar is observable)
_DECLARED = "600000.SH"  # the genuinely held broker position in the "live" fixtures
_N_DAYS = 40
_COST = 90.0             # deliberately different from every close in the fixture


# ---------------------------------------------------------------------------
# synthetic universe (offline)
# ---------------------------------------------------------------------------


def _dates(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2021-01-04", periods=n)


def _decline_universe(n_days: int = _N_DAYS) -> dict:
    """`_SUBJECT` closes 100, 100, then -2%/bar. Every other name is flat at 100.

    Bar 0 -> 100 and bar 1 -> 100 make the FIRST anchor bar (t=1, the first bar with a
    prior-day holding) close at exactly 100.0, so "anchor == cost (90)" and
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
        _DECLARED: make_ohlcv_from_closes(steady),
        "601857.SH": make_ohlcv_from_closes(steady),
        "BIL": make_ohlcv_from_closes(steady),
    }
    dates = _dates(n_days)
    for df in universe.values():
        df.index = dates
    return universe


# ---------------------------------------------------------------------------
# engines under test (same deterministic shape as `test_blend_entry_cost_basis.py`)
# ---------------------------------------------------------------------------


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


class _TwoNameHoldingSub:
    """Holds BOTH `_SUBJECT` and `_DECLARED` from bar 0 on (a two-leg simulated book)."""

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(np.nan, index=idx, columns=list(universe.keys()))
        out.iloc[0] = 0.0
        out.loc[idx[0], _SUBJECT] = 0.30
        out.loc[idx[0], _DECLARED] = 0.30
        return out


class _TwoNameBlend(BaseBlendAllocationStrategy):
    def __init__(self, config=None):
        super().__init__(name="held_declaration_blend", param_prefix="blend", config=config)

    def get_sub_strategies(self, universe, params=None):
        return {"const": _TwoNameHoldingSub()}

    def get_sub_strategy_weights(self, params=None):
        return {"const": 1.0}


def _dense_book(sparse: pd.DataFrame) -> pd.DataFrame:
    return sparse.ffill().fillna(0.0)


def _close_series(universe: dict) -> dict:
    """`entry_cost_basis` in SERIES shape: every bar's close as that bar's cost."""
    return {sym: df["Close"].copy() for sym, df in universe.items()}


# ---------------------------------------------------------------------------
# 1. live semantics: an undeclared (historical shadow) holding anchors on the close
# ---------------------------------------------------------------------------


def test_undeclared_shadow_position_anchors_on_close_and_never_raises():
    universe = _decline_universe()
    # ONLY the declared broker position has an operator cost; `_SUBJECT` is the
    # historical simulated leg the broker does not hold.
    sparse = _TwoNameBlend(config=_make_cfg()).generate_weights(
        universe,
        {"entry_cost_basis": {_DECLARED: 100.0}, "held_symbols": {_DECLARED}},
    )
    book = _dense_book(sparse)
    held_shadow = book[_SUBJECT]
    held_declared = book[_DECLARED]

    # Non-vacuity: BOTH names are held from the first bar, so both anchors are due.
    assert float(held_shadow.iloc[0]) > 1e-4, "fixture error: shadow leg was never held"
    assert float(held_declared.iloc[0]) > 1e-4, "fixture error: declared leg was never held"

    closes = universe[_SUBJECT]["Close"].reindex(book.index)
    # Closed-form stop bars for the two candidate anchors:
    #   close anchor (100) -> threshold 0.92*100 = 92.00 -> index 6  (90.39; idx 5 = 92.24)
    #   cost anchor  (90)  -> threshold 0.92*90  = 82.80 -> index 11 (81.71; idx 10 = 83.37)
    below_close = closes[closes < 0.92 * float(closes.iloc[1])]
    below_cost = closes[closes < 0.92 * _COST]
    expected_stop = book.index.get_loc(below_close.index[0])
    cost_stop = book.index.get_loc(below_cost.index[0])
    assert expected_stop != cost_stop, "fixture error: the two anchors are not separable"

    # The shadow leg is still held on the bar before the close-anchored stop...
    assert float(held_shadow.iloc[expected_stop - 1]) > 1e-4
    # ...and released ON it: the anchor is that bar's CLOSE (`reference` basis), not
    # an operator cost, and DEFINITELY not the later cost-anchored bar.
    assert float(held_shadow.iloc[expected_stop]) == 0.0, (
        f"shadow leg released at {held_shadow[held_shadow <= 0.0].index[0]!s} instead of "
        f"{book.index[expected_stop]!s} -- the reference anchor is not the anchor-bar close"
    )
    assert float(held_shadow.iloc[cost_stop - 1]) == 0.0
    # The declared leg (cost == close == 100, flat price) is never stopped.
    assert float(held_declared.iloc[-1]) > 1e-4


# ---------------------------------------------------------------------------
# 2. live + declared symbol missing its cost => still fail closed, naming it
# ---------------------------------------------------------------------------


def test_declared_symbol_without_cost_still_raises():
    universe = _decline_universe()
    with pytest.raises(ValueError, match="no operator cost basis for held symbol") as excinfo:
        _TwoNameBlend(config=_make_cfg()).generate_weights(
            universe, {"entry_cost_basis": {}, "held_symbols": {_DECLARED}}
        )
    assert _DECLARED in str(excinfo.value)


# ---------------------------------------------------------------------------
# 3. backtest semantics unchanged: no declaration => simulated book still owes costs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("absent_declaration", [None, "omitted"])
def test_backtest_path_without_declaration_still_raises(absent_declaration):
    """Regression guard: `held_symbols` is a live-path declaration, never an escape."""
    universe = _decline_universe()
    params = {"entry_cost_basis": {_DECLARED: 100.0}}
    if absent_declaration is None:
        params["held_symbols"] = None
    with pytest.raises(ValueError, match="no operator cost basis for held symbol"):
        _TwoNameBlend(config=_make_cfg()).generate_weights(universe, params)


# ---------------------------------------------------------------------------
# 4. empty book declaration + empty cost map => normal return
# ---------------------------------------------------------------------------


def test_empty_declaration_with_empty_cost_map_returns():
    universe = _decline_universe()
    out = _TwoNameBlend(config=_make_cfg()).generate_weights(
        universe, {"entry_cost_basis": {}, "held_symbols": []}
    )
    assert isinstance(out, pd.DataFrame)
    assert len(out) > 0
    # Non-vacuity: the simulated book WAS holding both names, so this really is the
    # "every holding is a historical shadow" case and not a trivially empty run.
    dense = _dense_book(out)
    assert float(dense[_SUBJECT].abs().max()) > 1e-4


# ---------------------------------------------------------------------------
# 5. discriminating: declaration alone is what separates the arms; weights identical
# ---------------------------------------------------------------------------


def test_declaration_is_the_only_difference_and_weights_match_bit_for_bit():
    universe = _decline_universe()

    # Arm 1 -- backtest semantics on the same fixture: raises, so the arms are observably
    # different BECAUSE OF the declaration (Rule 10: quote both sides).
    with pytest.raises(ValueError):
        _TwoNameBlend(config=_make_cfg()).generate_weights(
            universe, {"entry_cost_basis": {_DECLARED: 100.0}}
        )

    # Arm 2 -- full declaration, costs supplied as each bar's own close: the cost anchor
    # is numerically identical to the reference anchor, so every downstream weight must
    # be too. Any difference would mean the shadow branch moved a live decision.
    declared_cost = _close_series(universe)
    out_declared = _TwoNameBlend(config=_make_cfg()).generate_weights(
        universe,
        {"entry_cost_basis": declared_cost, "held_symbols": list(declared_cost)},
    )

    # Reference arm: every holding is a shadow, i.e. ALL of them use the close anchor
    # with no cost map at all.
    out_reference = _TwoNameBlend(config=_make_cfg()).generate_weights(
        universe, {"held_symbols": []}
    )

    pd.testing.assert_frame_equal(out_declared, out_reference, check_exact=True)
    last = out_reference.iloc[-1].fillna(0.0)
    assert float(last.abs().sum()) > 1e-4, "fixture error: the final bar is an empty book"
