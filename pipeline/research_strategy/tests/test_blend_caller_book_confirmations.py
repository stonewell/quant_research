"""`caller_book` confirmation-window replay (`BASE_VERSION 3.4.0`).

Owner correction: 实盘也必须由引擎做出场/入场确认 -- 3.3.0 switching the whole
confirmation block off on the live path was WRONG. The live (`caller_book`) path now
replays a window of `W = max(min_entry_bars, guard_latency_bars)` trailing bars of its
OWN raw targets (the same sleeve composition the main loop already computed) and
re-derives the entry / expansion / exit counters from it. Risk STATE (anchor, peak,
stop, `asset_cooldown_until`) is still NOT replayed -- the stop is judged once, on the
decision bar, from `live_book`.

Pinned here:

  1. ENTRY CONFIRMATION -- a candidate satisfying the entry condition only on the
     window's LAST bar is held at 0 on the decision bar (published as
     `ENTRY_PENDING`); satisfying `blend_min_entry_bars` consecutive bars enters.
  2. EXIT CONFIRMATION -- a `live_book` holding with ONE trailing zero-signal bar is
     frozen at its current weight on the decision bar; TWO consecutive zero bars clear
     it (`guard_latency_bars=2`).
  3. RISK STATE IS NOT REPLAYED -- a symbol whose history (before the window) would
     have triggered a stop, but which never breaches `cost * 0.92` inside the window or
     on the decision bar, is still held.
  4. DECISION-BAR STOP STILL APPLIES -- no breach inside the window, breach on the
     decision bar => cleared.
  5. INSUFFICIENT HISTORY (< W bars) -- no entry, no exception, no fake pending signal.
  6. PARITY -- omitting `risk_book_source` is byte-identical to `"engine_ledger"`.
  7. CD1 CONTRACT -- the decision-bar stop's published meta carries
     `veto_reason="caller_book_stop"` (the string `common/position_policy.py` gate 6
     keys its STOP cooldown on).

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

_SUBJECT = "600519.SH"
_N_DAYS = 40
_WEIGHT = 0.30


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


def _flat_then(last_close: float, n_days: int = _N_DAYS) -> dict:
    subject = np.full(n_days, 100.0)
    subject[-1] = last_close
    return _universe(subject)


def _decline_then_recover(n_days: int = _N_DAYS, recover_bars: int = 4) -> dict:
    """First `n - recover_bars` bars fall ~2%/bar (history MUST trip a stop), then flat."""
    subject = np.empty(n_days, dtype=float)
    subject[0] = 100.0
    decline = n_days - recover_bars
    for i in range(1, decline):
        subject[i] = subject[i - 1] * 0.98
    subject[decline:] = subject[decline - 1]
    return _universe(subject)


def _make_cfg(min_entry_bars: int = 2) -> StrategyConfig:
    cfg = StrategyConfig(cash_proxy="BIL")
    cfg.blend_stop_mode = "fixed_pct"
    cfg.blend_enable_vol_targeting = False
    cfg.blend_enable_cyq_quality_gate = False
    cfg.blend_enable_structural_regime = False
    cfg.blend_min_entry_bars = int(min_entry_bars)
    # A SHORT tenure lock: these fixtures must be able to observe the exit path at all
    # (the kernel tenure-suppresses every sell, a full exit included, while
    # `holding_age < min_holding_bars`).
    cfg.blend_min_holding_bars = 2
    cfg.blend_min_weight_change = 0.05
    cfg.blend_max_single_position = 0.20
    cfg.blend_bull_max_single_position = 0.20
    cfg.blend_dynamic_cash_deployment = True
    cfg.blend_preemptive_thrust_deployment = False
    cfg.blend_weighting_mode = "static"
    cfg.blend_asset_stop_cooldown_bars = 10_000
    return cfg


class _WindowSub:
    """Emits `_WEIGHT` on exactly the bar indices in `bars`, 0.0 elsewhere."""

    def __init__(self, bars):
        self._bars = set(int(b) for b in bars)

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(0.0, index=idx, columns=list(universe.keys()))
        for i in self._bars:
            out.loc[idx[i], _SUBJECT] = _WEIGHT
        return out


class _ScheduledBlend(BaseBlendAllocationStrategy):
    def __init__(self, bars, config=None):
        super().__init__(name="caller_confirm_blend", param_prefix="blend", config=config)
        self._bars = list(bars)

    def get_sub_strategies(self, universe, params=None):
        return {"sched": _WindowSub(self._bars)}

    def get_sub_strategy_weights(self, params=None):
        return {"sched": 1.0}


def _dense(sparse: pd.DataFrame) -> pd.DataFrame:
    return sparse.ffill().fillna(0.0)


def _run(bars, universe, cfg, extra_params=None):
    params = dict(extra_params or {})
    strat = _ScheduledBlend(bars, config=cfg)
    out = strat.generate_weights(universe, params)
    return strat, out


def _caller_params(**extra):
    params = {"risk_book_source": "caller_book"}
    params.update(extra)
    return params


def _all_request_semantics(strat) -> list:
    return [
        meta.get("request_semantics")
        for by_sym in strat._last_request_meta.values()
        for meta in by_sym.values()
    ]


# ---------------------------------------------------------------------------
# 1. entry confirmation
# ---------------------------------------------------------------------------


def test_entry_needs_consecutive_bars_and_is_pending_on_last_bar_only():
    """Only the window's last bar satisfies the entry condition => still pending."""
    universe = _flat_then(100.0)
    cfg = _make_cfg(min_entry_bars=2)  # W = max(2, 2) = 2
    strat, out = _run([_N_DAYS - 1], universe, cfg, _caller_params(live_book={}))

    assert float(_dense(out)[_SUBJECT].iloc[-1]) == 0.0
    assert "ENTRY_PENDING" in _all_request_semantics(strat), (
        "a candidate that only just satisfied the entry condition must be published "
        "as pending, not silently dropped"
    )


def test_entry_enters_after_min_entry_bars_consecutive_bars():
    universe = _flat_then(100.0)
    cfg = _make_cfg(min_entry_bars=2)
    strat, out = _run(
        [_N_DAYS - 2, _N_DAYS - 1], universe, cfg, _caller_params(live_book={})
    )

    assert float(_dense(out)[_SUBJECT].iloc[-1]) > 1e-4
    assert "ENTRY_PENDING" not in _all_request_semantics(strat)


# ---------------------------------------------------------------------------
# 2. exit confirmation
# ---------------------------------------------------------------------------


def test_one_trailing_zero_bar_freezes_a_live_holding():
    universe = _flat_then(100.0)
    cfg = _make_cfg(min_entry_bars=2)
    # held on every bar except the window's last one
    strat, out = _run(
        range(_N_DAYS - 1),
        universe,
        cfg,
        _caller_params(live_book={_SUBJECT: {"cost": 100.0, "peak": 100.0}}),
    )
    dense = _dense(out)
    assert float(dense[_SUBJECT].iloc[-2]) > 1e-4, "fixture error: not held before the decision bar"
    assert float(dense[_SUBJECT].iloc[-1]) > 1e-4, (
        "one zero bar must NOT liquidate a live holding (exit not yet confirmed)"
    )


def test_two_trailing_zero_bars_clear_a_live_holding():
    universe = _flat_then(100.0)
    cfg = _make_cfg(min_entry_bars=2)
    # held up to the window's first bar, zero on the last TWO bars
    strat, out = _run(
        range(_N_DAYS - 2),
        universe,
        cfg,
        _caller_params(live_book={_SUBJECT: {"cost": 100.0, "peak": 100.0}}),
    )
    dense = _dense(out)
    assert float(dense[_SUBJECT].iloc[-3]) > 1e-4, "fixture error: not held before the window"
    assert float(dense[_SUBJECT].iloc[-1]) == 0.0, (
        "guard_latency_bars=2 consecutive zero bars must clear the decision bar"
    )


# ---------------------------------------------------------------------------
# 3. risk state is NOT replayed (historical stop cannot kill a live holding)
# ---------------------------------------------------------------------------


def test_historical_stop_is_not_replayed_on_the_caller_book():
    universe = _decline_then_recover()
    cfg = _make_cfg(min_entry_bars=2)
    all_bars = range(_N_DAYS)

    engine = _ScheduledBlend(all_bars, config=cfg).generate_weights(
        universe, {"entry_cost_basis": {_SUBJECT: 100.0}}
    )
    caller = _ScheduledBlend(all_bars, config=cfg).generate_weights(
        universe,
        _caller_params(live_book={_SUBJECT: {"cost": 40.0, "peak": 100.0}}),
    )

    engine_last = float(_dense(engine)[_SUBJECT].iloc[-1])
    caller_last = float(_dense(caller)[_SUBJECT].iloc[-1])
    # Discrimination: the engine arm is zeroed by the historical stop (its cooldown is
    # the whole sample), the caller arm never replayed it.
    assert engine_last == 0.0, "fixture error: the historical stop did not fire"
    assert caller_last > 1e-4, (
        "caller_book replayed a historical risk-state transition: the live holding was "
        f"stopped by history (decision bar {caller_last!r})"
    )


# ---------------------------------------------------------------------------
# 4. decision-bar stop still applies
# ---------------------------------------------------------------------------


def test_decision_bar_stop_still_clears_a_live_holding():
    universe = _flat_then(90.0)  # 90 < 100 * 0.92 => breach on the decision bar only
    cfg = _make_cfg(min_entry_bars=2)
    _, out = _run(
        range(_N_DAYS),
        universe,
        cfg,
        _caller_params(live_book={_SUBJECT: {"cost": 100.0, "peak": 100.0}}),
    )
    assert float(_dense(out)[_SUBJECT].iloc[-1]) == 0.0


def test_decision_bar_stop_publishes_caller_book_stop_veto_reason():
    """CD1: the published meta names the stop with `veto_reason="caller_book_stop"`.

    `common/position_policy.py` gate 6 keys its STOP cooldown on exactly this string (it
    is the only thing that tells the blend's `caller_book` stop apart from every other
    VETO), so the producer side is pinned at the deployed 5-bar setting -- a rename or a
    silent reason drift here would put live back on the 2-bar `NORMAL` cooldown.
    """
    universe = _flat_then(90.0)  # breach on the decision bar only
    cfg = _make_cfg(min_entry_bars=2)
    cfg.blend_asset_stop_cooldown_bars = 5
    strat, out = _run(
        range(_N_DAYS),
        universe,
        cfg,
        _caller_params(live_book={_SUBJECT: {"cost": 100.0, "peak": 100.0}}),
    )
    assert float(_dense(out)[_SUBJECT].iloc[-1]) == 0.0, (
        "fixture error: the decision-bar stop did not clear the holding"
    )
    meta = strat._last_request_meta.get(out.index[-1], {}).get(_SUBJECT)
    assert meta is not None, (
        "the decision-bar stop published no request meta; the kernel would have no way "
        f"to tell a stop from any other veto. published: {strat._last_request_meta!r}"
    )
    assert meta.get("request_semantics") == "VETO"
    assert meta.get("veto_reason") == "caller_book_stop", (
        f"CD1 contract: expected veto_reason='caller_book_stop', got {meta!r}"
    )


def test_no_breach_inside_window_keeps_the_holding():
    universe = _flat_then(100.0)  # never below 92 inside the window or on the decision bar
    cfg = _make_cfg(min_entry_bars=2)
    _, out = _run(
        range(_N_DAYS),
        universe,
        cfg,
        _caller_params(live_book={_SUBJECT: {"cost": 100.0, "peak": 100.0}}),
    )
    assert float(_dense(out)[_SUBJECT].iloc[-1]) > 1e-4


# ---------------------------------------------------------------------------
# 5. insufficient history (< W bars) => fail-safe, no entry, no error
# ---------------------------------------------------------------------------


def test_insufficient_history_opens_no_position_and_does_not_raise():
    universe = _flat_then(100.0, n_days=3)
    cfg = _make_cfg(min_entry_bars=4)  # W = 4 > 3 bars of history
    strat, out = _run(
        [0, 1, 2],
        universe,
        cfg,
        _caller_params(live_book={}, guard_latency_bars=4),
    )
    assert float(_dense(out)[_SUBJECT].iloc[-1]) == 0.0
    assert "ENTRY_PENDING" not in _all_request_semantics(strat), (
        "with fewer than W bars there is no signal to confirm; publishing a pending "
        "claim would be a fake signal"
    )


# ---------------------------------------------------------------------------
# 6. parity: omitting `risk_book_source` keeps the backtest path identical
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bars", [range(_N_DAYS - 1), range(_N_DAYS - 2, _N_DAYS)])
def test_omitting_risk_book_source_equals_engine_ledger(bars):
    universe = _flat_then(100.0)
    cfg = _make_cfg(min_entry_bars=2)
    params = {"entry_cost_basis": {_SUBJECT: 100.0}}

    implicit = _ScheduledBlend(bars, config=cfg).generate_weights(universe, dict(params))
    explicit = _ScheduledBlend(bars, config=cfg).generate_weights(
        universe, dict(params, risk_book_source="engine_ledger")
    )
    pd.testing.assert_frame_equal(implicit, explicit, check_exact=True)
