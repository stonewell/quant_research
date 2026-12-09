"""`params["risk_book_source"]` -- one stop path, two state sources (`BASE_VERSION 3.3.0`).

The owner directive is "回测与实盘必须走同一条风控状态路径，只有「状态来源」不同". This
file pins that contract:

  1. `caller_book` DOES NOT REPLAY HISTORY -- a name the simulated book stopped and put
     into a long cooldown still receives a non-zero target on the decision bar, because
     the historical risk-state transitions never ran. The `engine_ledger` arm on the SAME
     fixture is zeroed by that historical stop, so the two arms are observably different
     BECAUSE OF the state source (Rule 10: both sides quoted).
  2. DECISION-BAR STOP -- `live_book[A] = {cost: 100, peak: 100}`: a last close of 90
     (below 100*0.92) clears A; 95 does not.
  3. MISSING COST -- a `live_book` entry without `cost` raises the existing
     `no operator cost basis for held symbol` ValueError naming A.
  4. EMPTY BOOK -- `live_book={}` returns normally (a normal ticket, no anchor).
  5. BACKTEST UNCHANGED -- omitting `risk_book_source` keeps `engine_ledger`.
  6. PARITY -- on a fixture whose history never triggered a stop/cooldown, the engine
     ledger's final-bar state equals `live_book`'s (same holding, cost, peak), and the
     two arms' final-bar target weights are `check_exact=True` identical. That is the
     machine check for "backtest and live agree".

100% offline: synthetic OHLCV only (`common.testing.make_ohlcv_from_closes`).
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

_SUBJECT = "600519.SH"  # the declining / flat-then-drop name under test
_N_DAYS = 40


def _dates(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2021-01-04", periods=n)


def _universe(subject_closes: np.ndarray) -> dict:
    steady = np.full(len(subject_closes), 100.0)
    universe = {
        _SUBJECT: make_ohlcv_from_closes(subject_closes),
        "600000.SH": make_ohlcv_from_closes(steady),
        "601857.SH": make_ohlcv_from_closes(steady),
        "BIL": make_ohlcv_from_closes(steady),
    }
    dates = _dates(len(subject_closes))
    for df in universe.values():
        df.index = dates
    return universe


def _decline_universe(n_days: int = _N_DAYS) -> dict:
    t = np.arange(n_days)
    subject = np.empty(n_days, dtype=float)
    subject[0] = 100.0
    subject[1] = 100.0
    subject[2:] = 100.0 * np.power(0.98, np.arange(1, n_days - 1))
    return _universe(subject)


def _flat_then(last_close: float, n_days: int = _N_DAYS) -> dict:
    subject = np.full(n_days, 100.0)
    subject[-1] = last_close
    return _universe(subject)


def _make_cfg(stop_cooldown_bars: int = 5) -> StrategyConfig:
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
    cfg.blend_asset_stop_cooldown_bars = int(stop_cooldown_bars)
    return cfg


class _ConstantHoldingSub:
    def __init__(self, symbol: str, weight: float):
        self._symbol = symbol
        self._weight = weight

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(np.nan, index=idx, columns=list(universe.keys()))
        out.iloc[0] = 0.0
        out.loc[idx[0], self._symbol] = self._weight
        return out


class _SingleNameBlend(BaseBlendAllocationStrategy):
    def __init__(self, config=None):
        super().__init__(name="risk_book_source_blend", param_prefix="blend", config=config)

    def get_sub_strategies(self, universe, params=None):
        return {"const": _ConstantHoldingSub(_SUBJECT, 0.30)}

    def get_sub_strategy_weights(self, params=None):
        return {"const": 1.0}


def _dense_book(sparse: pd.DataFrame) -> pd.DataFrame:
    return sparse.ffill().fillna(0.0)


def _close_series(universe: dict) -> dict:
    return {_SUBJECT: universe[_SUBJECT]["Close"].copy()}


# ---------------------------------------------------------------------------
# 1. caller_book: history's stop + cooldown are NOT replayed on the live path
# ---------------------------------------------------------------------------


def test_caller_book_ignores_historical_stop_and_cooldown():
    universe = _decline_universe()
    # A very long cooldown: ONE historical stop removes the name for the whole sample,
    # so the engine arm can only end at zero if the stop really ran.
    cfg = _make_cfg(stop_cooldown_bars=10_000)

    engine = _SingleNameBlend(config=cfg).generate_weights(
        universe, {"entry_cost_basis": _close_series(universe)}
    )
    caller = _SingleNameBlend(config=cfg).generate_weights(
        universe,
        {
            "risk_book_source": "caller_book",
            # cost far below the final close (~46.4) => the decision-bar stop cannot fire
            "live_book": {_SUBJECT: {"cost": 40.0, "peak": 100.0}},
        },
    )

    engine_last = float(_dense_book(engine)[_SUBJECT].iloc[-1])
    caller_last = float(_dense_book(caller)[_SUBJECT].iloc[-1])
    # Non-vacuity + discrimination: the historical stop zeroed the engine arm, while the
    # caller_book arm carries the same sub-strategy target into the decision bar.
    assert engine_last == 0.0, "fixture error: the historical stop did not fire"
    assert caller_last > 1e-4, (
        "caller_book replayed the historical stop/cooldown: the decision bar is "
        f"{caller_last!r} instead of a live target"
    )


# ---------------------------------------------------------------------------
# 2. decision bar: the seeded live book IS stop-checked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "last_close, expect_zero",
    [(90.0, True), (95.0, False)],
)
def test_decision_bar_stop_uses_live_book(last_close, expect_zero):
    universe = _flat_then(last_close)
    out = _SingleNameBlend(config=_make_cfg()).generate_weights(
        universe,
        {
            "risk_book_source": "caller_book",
            "live_book": {_SUBJECT: {"cost": 100.0, "peak": 100.0}},
        },
    )
    last = float(_dense_book(out)[_SUBJECT].iloc[-1])
    if expect_zero:
        # 90 < 100 * 0.92 => stopped; the existing emergency rule clears the weight.
        assert last == 0.0
    else:
        # 95 >= 92 => held.
        assert last > 1e-4


# ---------------------------------------------------------------------------
# 3. missing cost in live_book => the existing fail-closed ValueError
# ---------------------------------------------------------------------------


def test_live_book_missing_cost_raises_naming_the_symbol():
    universe = _flat_then(100.0)
    with pytest.raises(ValueError, match="no operator cost basis for held symbol") as excinfo:
        _SingleNameBlend(config=_make_cfg()).generate_weights(
            universe,
            {
                "risk_book_source": "caller_book",
                "live_book": {_SUBJECT: {"peak": 100.0}},
            },
        )
    assert _SUBJECT in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. empty live_book => normal return, no anchor
# ---------------------------------------------------------------------------


def test_empty_live_book_returns_normally():
    universe = _flat_then(100.0)
    out = _SingleNameBlend(config=_make_cfg()).generate_weights(
        universe, {"risk_book_source": "caller_book", "live_book": {}}
    )
    assert isinstance(out, pd.DataFrame)
    # The simulated book still holds the sub-strategy target; no error was raised.
    assert float(_dense_book(out)[_SUBJECT].abs().max()) > 1e-4


# ---------------------------------------------------------------------------
# 5. unknown source value fails closed
# ---------------------------------------------------------------------------


def test_unknown_risk_book_source_raises():
    universe = _flat_then(100.0)
    with pytest.raises(ValueError, match="unknown risk_book_source"):
        _SingleNameBlend(config=_make_cfg()).generate_weights(
            universe, {"risk_book_source": "broker_tape"}
        )


# ---------------------------------------------------------------------------
# 6. PARITY: the two sources are the same path when the state agrees
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("last_close", [95.0, 90.0])
def test_engine_ledger_and_caller_book_final_bar_are_bit_identical(last_close):
    universe = _flat_then(last_close)
    # Flat history never stops and never cools down, so the engine ledger's final-bar
    # state (holding A, anchored at 100, peak 100) is exactly `live_book`.
    engine = _SingleNameBlend(config=_make_cfg()).generate_weights(
        universe, {"entry_cost_basis": {_SUBJECT: 100.0}}
    )
    caller = _SingleNameBlend(config=_make_cfg()).generate_weights(
        universe,
        {
            "risk_book_source": "caller_book",
            "live_book": {_SUBJECT: {"cost": 100.0, "peak": 100.0}},
        },
    )
    engine_last = _dense_book(engine).iloc[-1]
    caller_last = _dense_book(caller).iloc[-1]
    # Non-vacuity: the final bar carries a real position in both arms.
    assert float(engine_last.abs().sum()) > 1e-4
    pd.testing.assert_series_equal(engine_last, caller_last, check_exact=True)
