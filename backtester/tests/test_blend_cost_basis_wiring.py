"""CA2 (2026-12-08) -- the blend risk-control stop anchor on the BACKTEST side.

WHY THIS FILE EXISTS
--------------------
`BaseBlendAllocationStrategy` `BASE_VERSION 3.0.0` made
`params["entry_cost_basis"]` the ONLY source of a held symbol's hard-stop /
ATR-trailing anchor, and 3.1.0 extended that input to accept a date-indexed
`pandas.Series`. Nothing on the backtest side supplied it, so every blend run
failed closed. This file pins the WIRING that now supplies it, end to end:

1. DEFAULT ARM = THE FILL PRICE, NOT THE CLOSE. A default `run_standard` under
   `--execution-price next_open` hands the template a basis whose value on the
   entry bar is that session's OPEN -- and the fixture makes open and close
   deliberately different so the two are separable (Rule 10: quote both).
2. `cost_anchor="reference"` goes back to the CLOSE basis: same bar, the close.
3. THE SERIES CONTRACT (BASE_VERSION 3.1.0): a Series basis is resolved on the
   ANCHOR BAR (exact date, else the most recent already-priced bar), and the
   SCALAR path is byte-identical to the pre-3.1.0 engine -- same stop bar, same
   fail-closed `ValueError` when no usable value exists at or before that bar.

100% offline (AGENTS Rule 1): hand-built OHLCV frames, no network, no cache.
"""

from __future__ import annotations

import os
import sys

import numpy as np
import pandas as pd
import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
for _grp in ("pipeline", "ml"):
    _gdir = os.path.join(_REPO_ROOT, _grp)
    if _gdir not in sys.path:
        sys.path.insert(0, _gdir)

from common.testing import make_ohlcv_from_closes  # noqa: E402
from backtester.run_backtest import run_standard  # noqa: E402
from pipeline.research.blend.blend_base import BaseBlendAllocationStrategy  # noqa: E402
from pipeline.research_strategy.rs.config import StrategyConfig  # noqa: E402

_N_BARS = 40
_SUBJECT = "AAA"
#: The entry bar: the first bar with a prior-bar holding, i.e. the bar the blend
#: kernel anchors the stop on. Its open and close are made 10 apart.
_ANCHOR_BAR = 1
_CLOSE_AT_ANCHOR = 100.0
_OPEN_AT_ANCHOR = 90.0


def _dates(n: int = _N_BARS) -> pd.DatetimeIndex:
    return pd.bdate_range("2021-01-04", periods=n)


def _frame(closes: np.ndarray, opens: np.ndarray | None = None, idx=None) -> pd.DataFrame:
    closes = np.asarray(closes, dtype=float)
    opens = closes.copy() if opens is None else np.asarray(opens, dtype=float)
    idx = _dates(len(closes)) if idx is None else idx
    return pd.DataFrame(
        {
            "Open": opens,
            "High": np.maximum(opens, closes) * 1.001,
            "Low": np.minimum(opens, closes) * 0.999,
            "Close": closes,
            "Volume": np.full(len(closes), 1_000_000.0),
        },
        index=idx,
    )


def _gap_universe() -> dict:
    """`AAA` flat at 100, but its OPEN on the anchor bar is 90 (a 10% gap up).

    Every other name is flat at 100 with open == close, so any basis they receive
    is the close either way -- `AAA` is the only discriminator.
    """
    n = _N_BARS
    closes = np.full(n, _CLOSE_AT_ANCHOR, dtype=float)
    opens = closes.copy()
    opens[_ANCHOR_BAR] = _OPEN_AT_ANCHOR
    steady = np.full(n, _CLOSE_AT_ANCHOR, dtype=float)
    dates = _dates(n)
    return {
        _SUBJECT: _frame(closes, opens, dates),
        "BBB": _frame(steady, None, dates),
        "BIL": _frame(steady, None, dates),
    }


# ---------------------------------------------------------------------------
# engine fixtures: a real blend strategy that HOLDS `AAA` and records its params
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


class _ConstantHoldingSub:
    """Holds `_SUBJECT` at a fixed weight from bar 0 on (no other name)."""

    def __init__(self, symbol: str, weight: float):
        self._symbol = symbol
        self._weight = weight

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(np.nan, index=idx, columns=list(universe.keys()))
        out.iloc[0] = 0.0
        out.loc[idx[0], self._symbol] = self._weight
        return out


class _RecordingBlend(BaseBlendAllocationStrategy):
    """Real blend engine + a probe on the params it was actually handed.

    `seen_entry_cost_basis` is the side channel under test; `dense_book` proves
    the position really was held (so the anchor really was demanded -- if the
    basis had been missing, `generate_weights` would have raised instead).
    """

    def __init__(self, config=None):
        super().__init__(name="ca2_wiring_blend", param_prefix="blend", config=config)
        self.seen_entry_cost_basis = None
        self.dense_book = None

    def get_sub_strategies(self, universe, params=None):
        self.seen_entry_cost_basis = (params or {}).get("entry_cost_basis")
        return {"const": _ConstantHoldingSub(_SUBJECT, 0.30)}

    def get_sub_strategy_weights(self, params=None):
        return {"const": 1.0}

    def generate_weights(self, universe, params=None):
        out = super().generate_weights(universe, params)
        if isinstance(out, pd.DataFrame) and not out.empty:
            self.dense_book = out.ffill().fillna(0.0)
        return out


class MockArgs:
    """The subset of CLI args `run_standard` reads (same shape as test_run_backtest)."""

    def __init__(self, **kwargs):
        self.initial_capital = 100_000.0
        self.commission_pct = 0.0
        self.slippage_pct = 0.0
        self.min_shares = 1
        self.window_years = 0.1
        self.step_years = 0.05
        for k, v in kwargs.items():
            setattr(self, k, v)


# ---------------------------------------------------------------------------
# 1. DEFAULT ARM: the basis on the entry bar is the NEXT OPEN, not the close
# ---------------------------------------------------------------------------


def test_default_cost_anchor_feeds_the_blend_template_the_next_open_fill_price():
    universe = _gap_universe()
    idx = _dates()
    template = _RecordingBlend(_make_cfg())

    # NOTE: no `cost_anchor` kwarg -- this is the DEFAULT arm.
    run_standard(universe, template, {}, MockArgs(execution_price="next_open"))

    basis = template.seen_entry_cost_basis
    assert basis is not None, "the blend template received no entry_cost_basis at all"
    assert _SUBJECT in basis, f"no basis for the held symbol: {sorted(basis)}"

    # Non-vacuity: the fixture really held the name from bar 0, so the anchor was
    # demanded on the NEXT bar (a missing basis would have raised there).
    assert template.dense_book is not None
    assert float(template.dense_book[_SUBJECT].iloc[0]) > 1e-4, "fixture error: nothing held"

    series = basis[_SUBJECT]
    assert isinstance(series, pd.Series), "the backtest path must supply the per-bar Series form"
    anchor_bar = idx[_ANCHOR_BAR]

    # Rule 10 probe: the SAME bar's open and close, both quoted.
    open_price = float(universe[_SUBJECT]["Open"].loc[anchor_bar])
    close_price = float(universe[_SUBJECT]["Close"].loc[anchor_bar])
    assert open_price == pytest.approx(_OPEN_AT_ANCHOR)
    assert close_price == pytest.approx(_CLOSE_AT_ANCHOR)
    assert open_price != pytest.approx(close_price), "fixture error: the two prices are equal"

    # The anchor is the fill (the session's OPEN), never the decision close.
    assert float(series.loc[anchor_bar]) == pytest.approx(open_price)
    assert float(series.loc[anchor_bar]) != pytest.approx(close_price)


def test_explicit_reference_cost_anchor_returns_to_the_close_basis():
    universe = _gap_universe()
    idx = _dates()
    template = _RecordingBlend(_make_cfg())

    run_standard(
        universe,
        template,
        {},
        MockArgs(execution_price="next_open", cost_anchor="reference"),
    )

    basis = template.seen_entry_cost_basis
    assert basis is not None
    assert template.dense_book is not None
    assert float(template.dense_book[_SUBJECT].iloc[0]) > 1e-4, "fixture error: nothing held"

    anchor_bar = idx[_ANCHOR_BAR]
    series = basis[_SUBJECT]
    assert float(series.loc[anchor_bar]) == pytest.approx(_CLOSE_AT_ANCHOR)
    assert float(series.loc[anchor_bar]) != pytest.approx(_OPEN_AT_ANCHOR)


# ---------------------------------------------------------------------------
# 2. THE SERIES CONTRACT (BASE_VERSION 3.1.0) on the kernel itself
# ---------------------------------------------------------------------------

_COST = 90.0  # scalar arm: deliberately below every close in the decline fixture
_DECLINE_N = 40


def _decline_universe() -> dict:
    """`_SUBJECT` closes 100, 100, then -2%/bar; everything else flat at 100."""
    n = _DECLINE_N
    subject = np.empty(n, dtype=float)
    subject[0] = 100.0
    subject[1] = 100.0
    subject[2:] = 100.0 * np.power(0.98, np.arange(1, n - 1))
    steady = np.full(n, 100.0)
    dates = _dates(n)
    return {
        _SUBJECT: make_ohlcv_from_closes(subject).set_axis(dates),
        "BBB": make_ohlcv_from_closes(steady).set_axis(dates),
        "BIL": make_ohlcv_from_closes(steady).set_axis(dates),
    }


def _dense(sparse: pd.DataFrame) -> pd.DataFrame:
    return sparse.ffill().fillna(0.0)


def _stop_bar(basis) -> int:
    """Run the engine once on the decline fixture and return the stop's bar index."""
    universe = _decline_universe()
    sparse = _RecordingBlend(_make_cfg()).generate_weights(
        universe, {"entry_cost_basis": {_SUBJECT: basis}}
    )
    held = _dense(sparse)[_SUBJECT]
    assert float(held.iloc[0]) > 1e-4, "fixture error: nothing held"
    flat = held[held <= 0.0]
    return len(held) if flat.empty else int(held.index.get_loc(flat.index[0]))


def test_scalar_basis_keeps_the_pre_3_1_0_behaviour():
    # Closed form: 100 * 0.98**(k-1) first drops below 0.92 * 90 = 82.8 at k = 11
    # (81.71; bar 10 is 83.37). A close-derived anchor (100 -> 92.0) would stop at
    # bar 6 instead, so the two are separable on this fixture.
    assert _stop_bar(_COST) == 11
    assert _stop_bar(100.0) == 6


def test_series_basis_is_resolved_on_the_anchor_bar_not_elsewhere():
    idx = _dates(_DECLINE_N)
    # Only the ANCHOR BAR carries a value: 90 -> the scalar arm's stop bar.
    assert _stop_bar(pd.Series({idx[_ANCHOR_BAR]: _COST})) == 11
    # A later, much lower value must NOT be what the anchor bar reads: had the
    # engine taken the Series' last/nearest value (50), the 0.92*50=46 stop would
    # have fired on the very first held bar (98.0), i.e. bar 2.
    assert _stop_bar(pd.Series({idx[_ANCHOR_BAR]: _COST, idx[10]: 50.0})) == 11
    # An anchor-bar value equal to the close reproduces the close arm exactly.
    assert _stop_bar(pd.Series({idx[_ANCHOR_BAR]: 100.0})) == 6


def test_series_basis_with_no_usable_value_still_fails_closed():
    universe = _decline_universe()
    idx = _dates(_DECLINE_N)
    for basis in (
        pd.Series(dtype=float),
        pd.Series({idx[3]: _COST}),  # first priced bar is AFTER the anchor bar
        pd.Series({idx[_ANCHOR_BAR]: np.nan}),
    ):
        with pytest.raises(ValueError, match="no operator cost basis for held symbol"):
            _RecordingBlend(_make_cfg()).generate_weights(
                universe, {"entry_cost_basis": {_SUBJECT: basis}}
            )
