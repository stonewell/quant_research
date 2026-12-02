"""Unit tests for Unified Position Lifecycle State Machine (UPLSM) and inertia fixes."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile

# Ensure project root is in sys.path
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import numpy as np
import pandas as pd
import pytest

from common import position_lifecycle as _live_lifecycle
from common.allocation_templates import apply_asset_inertia
from common.position_lifecycle import (
    AssetLifecycleState,
    BlockingReason,
    ExitType,
    LifecycleDecision,
    PositionLifecycleConfig,
    PositionState,
    blocking_reason_label,
    coerce_blocking_reason,
    is_liquidation_event,
    resolve_position_lifecycle_config,
    step_position_lifecycle,
)
from common.position_policy import (
    # Single source of truth for the gate-5 confluence label (split from the
    # super-volume label on 2026-11-20): a re-merge turns `_SURGE_REASON` users red.
    GATE5_BREADTH_CONFLUENCE_FAST_PATH,
    GATE5_BREADTH_CONFLUENCE_REASON,
)


def test_normal_lifecycle_transitions():
    """Verifies standard progression: FLAT -> PENDING_ENTRY -> HELD_GESTATION -> HELD_ACTIVE -> PENDING_EXIT -> COOLDOWN -> FLAT."""
    cfg = PositionLifecycleConfig(
        guard_latency_bars=2,
        min_holding_bars=1,
        normal_cooldown_bars=1,
        inertia_threshold=0.05,
    )
    state = AssetLifecycleState(symbol="600519")
    assert state.state == PositionState.FLAT
    assert not state.is_holding()

    # Bar 1: raw target 0.20 -> pending entry (streak = 1 / 2)
    d1 = step_position_lifecycle(state, raw_target_weight=0.20, current_price=100.0, cfg=cfg)
    assert d1.action == "HOLD_FILTERED"
    assert d1.target_weight == 0.0
    assert state.state == PositionState.PENDING_ENTRY
    assert state.entry_streak == 1

    # Bar 2: raw target 0.20 confirmed (streak = 2 / 2) -> BUY into gestation
    d2 = step_position_lifecycle(state, raw_target_weight=0.20, current_price=102.0, cfg=cfg)
    assert d2.action == "BUY"
    assert d2.target_weight == 0.20
    assert state.state == PositionState.HELD_GESTATION
    assert state.held_bars == 0
    assert state.entry_price == 102.0
    assert state.peak_price == 102.0
    assert state.current_weight == 0.20
    assert state.is_holding()

    # Bar 3: holding continues, held_bars reaches 1 >= min_holding_bars -> HELD_ACTIVE
    d3 = step_position_lifecycle(state, raw_target_weight=0.20, current_price=105.0, cfg=cfg)
    assert d3.action == "HOLD"
    assert d3.target_weight == 0.20
    assert state.state == PositionState.HELD_ACTIVE
    assert state.held_bars == 1
    assert state.peak_price == 105.0

    # Bar 4: strategy signals 0.0 weight -> pending exit (exit_streak = 1 / 2)
    d4 = step_position_lifecycle(state, raw_target_weight=0.0, current_price=104.0, cfg=cfg)
    assert d4.action == "HOLD_FILTERED"
    assert d4.target_weight == 0.20
    assert state.state == PositionState.PENDING_EXIT
    assert state.exit_streak == 1

    # Bar 5: strategy signals 0.0 weight again (exit_streak = 2 / 2) -> SELL
    d5 = step_position_lifecycle(state, raw_target_weight=0.0, current_price=103.0, cfg=cfg)
    assert d5.action == "SELL"
    assert d5.target_weight == 0.0
    assert state.state == PositionState.COOLDOWN
    assert state.cooldown_remaining == 1
    assert state.last_exit_type == ExitType.NORMAL.value
    assert state.current_weight == 0.0

    # Bar 6: cooldown expires -> transitions to FLAT
    d6 = step_position_lifecycle(state, raw_target_weight=0.0, current_price=103.0, cfg=cfg)
    assert d6.action == "HOLD"
    assert d6.target_weight == 0.0
    assert state.state == PositionState.FLAT
    assert state.cooldown_remaining == 0


def test_volume_breakout_fast_path_entry():
    """Verifies that strict confluence (volume surge + macro thrust) or super volume surge triggers entry bypass."""
    cfg = PositionLifecycleConfig(
        guard_latency_bars=2,
        volume_surge_multiplier=1.5,
        breadth_thrust_threshold=0.60,
        enable_entry_fast_path=True,
    )
    # Case A: Strict confluence (Volume surge 2.0x >= 1.5x AND macro breadth 0.65 >= 0.60) triggers fast path
    state1 = AssetLifecycleState(symbol="NVDA")
    d1 = step_position_lifecycle(
        state1,
        raw_target_weight=0.15,
        current_price=120.0,
        cfg=cfg,
        current_volume=2000000.0,
        ma20_volume=1000000.0,
        market_breadth=0.65,
    )
    assert d1.action == "BUY"
    assert d1.target_weight == 0.15
    assert d1.fast_path_triggered == "BREADTH_CONFLUENCE"
    assert state1.state == PositionState.HELD_GESTATION
    assert state1.entry_price == 120.0

    # Case B: Extreme standalone super volume surge (3.0x >= 2.5x) triggers fast path even with weak breadth
    state2 = AssetLifecycleState(symbol="AAPL")
    d2 = step_position_lifecycle(
        state2,
        raw_target_weight=0.10,
        current_price=180.0,
        cfg=cfg,
        current_volume=3000000.0,
        ma20_volume=1000000.0,
        market_breadth=0.30,
    )
    assert d2.action == "BUY"
    assert d2.fast_path_triggered == "SUPER_VOLUME"
    assert state2.state == PositionState.HELD_GESTATION

    # Case C: Volume surge alone (2.0x >= 1.5x) without macro thrust (breadth 0.40 < 0.60) does NOT bypass
    state3 = AssetLifecycleState(symbol="GOOGL")
    d3 = step_position_lifecycle(
        state3,
        raw_target_weight=0.12,
        current_price=150.0,
        cfg=cfg,
        current_volume=2000000.0,
        ma20_volume=1000000.0,
        market_breadth=0.40,
    )
    assert d3.action == "HOLD_FILTERED"
    assert state3.state == PositionState.PENDING_ENTRY

    # Case D: Macro breadth thrust alone (0.75 >= 0.60) without volume surge (1.0x < 1.5x) does NOT bypass
    state4 = AssetLifecycleState(symbol="AMZN")
    d4 = step_position_lifecycle(
        state4,
        raw_target_weight=0.12,
        current_price=175.0,
        cfg=cfg,
        current_volume=1000000.0,
        ma20_volume=1000000.0,
        market_breadth=0.75,
    )
    assert d4.action == "HOLD_FILTERED"
    assert state4.state == PositionState.PENDING_ENTRY

    # Case E: a config that DISABLES the entry fast path is REJECTED (M4.4 D3).
    # "fast path disabled" was a legacy-body toggle; that body is gone, and the
    # kernel's entry fast path is unconditional. Silently running it would turn the
    # requested policy into a different one, so the adapter raises -- naming the
    # config key and the version that removed the legacy path -- and evaluates
    # nothing (the state is untouched, so no counter is credited).
    cfg_disabled = PositionLifecycleConfig(
        guard_latency_bars=2,
        volume_surge_multiplier=1.5,
        breadth_thrust_threshold=0.60,
        enable_entry_fast_path=False,
    )
    state5 = AssetLifecycleState(symbol="MSFT")
    with pytest.raises(ValueError, match="enable_entry_fast_path=False"):
        step_position_lifecycle(
            state5,
            raw_target_weight=0.15,
            current_price=400.0,
            cfg=cfg_disabled,
            current_volume=3000000.0,
            ma20_volume=1000000.0,
            market_breadth=0.70,
        )
    assert state5.state == PositionState.FLAT
    assert state5.entry_streak == 0


def test_hard_stop_loss_fast_path_exit():
    """Verifies hard stop-loss and ATR trailing stops trigger immediate emergency exit."""
    cfg = PositionLifecycleConfig(
        hard_stop_loss_pct=0.08,
        atr_multiplier=4.5,
        stop_cooldown_bars=5,
        enable_exit_fast_path=True,
    )
    # Case A: Hard stop triggered by loss_pct <= -8%
    state = AssetLifecycleState(
        symbol="TSLA",
        state=PositionState.HELD_ACTIVE,
        held_bars=5,
        entry_price=200.0,
        peak_price=210.0,
        current_weight=0.20,
    )
    # Price falls to 182.0 (loss = -9% <= -8%)
    d = step_position_lifecycle(
        state,
        raw_target_weight=0.20,
        current_price=182.0,
        cfg=cfg,
    )
    assert d.action == "SELL"
    assert d.target_weight == 0.0
    assert d.fast_path_triggered == "STOP_LOSS"
    assert state.state == PositionState.COOLDOWN
    assert state.cooldown_remaining == 5
    assert state.last_exit_type == ExitType.HARD_STOP.value
    assert state.current_weight == 0.0

    # Case B: Trailing stop triggered by ATR drawdown
    state_ts = AssetLifecycleState(
        symbol="GOOGL",
        state=PositionState.HELD_ACTIVE,
        held_bars=10,
        entry_price=100.0,
        peak_price=150.0,
        current_weight=0.15,
    )
    # peak = 150.0, atr = 5.0, trailing stop = 150 - 4.5 * 5 = 127.5
    # Current price drops to 125.0 (< 127.5)
    d_ts = step_position_lifecycle(
        state_ts,
        raw_target_weight=0.15,
        current_price=125.0,
        cfg=cfg,
        atr=5.0,
    )
    assert d_ts.action == "SELL"
    assert d_ts.target_weight == 0.0
    assert d_ts.fast_path_triggered == "STOP_LOSS"
    assert state_ts.state == PositionState.COOLDOWN
    assert state_ts.cooldown_remaining == 5
    assert state_ts.last_exit_type == ExitType.TRAILING_STOP.value


def test_china_t_plus_one_gestation():
    """Verifies that China market blocks selling before min_holding_bars tenure elapses."""
    cfg = PositionLifecycleConfig(
        guard_latency_bars=1,
        min_holding_bars=2,
        hard_stop_loss_pct=0.08,
    )
    # Day 0: Buy executes in China market
    state = AssetLifecycleState(symbol="600036")
    d_buy = step_position_lifecycle(state, raw_target_weight=0.10, current_price=30.0, cfg=cfg, market="china")
    assert d_buy.action == "BUY"
    assert state.state == PositionState.HELD_GESTATION
    assert state.held_bars == 0

    # Day 1: held_bars increments to 1 (< 2). A SIGNAL-driven full exit must still be
    # blocked. NOTE (2026-10-22 incident, safety fix): the price here is deliberately
    # a mild -0.67% drift rather than the old 30.0 -> 25.0 (-16.7%) move, because a
    # -16.7% move trips `hard_stop_loss_pct=8%` and the tenure lock is now EXEMPTED
    # for stop-loss / emergency-halt liquidations (a 2-bar anti-whipsaw lock must
    # never block a risk exit). See
    # `test_tenure_lock_exempted_for_stop_loss_but_not_signal_exits` for that path.
    d_blocked = step_position_lifecycle(state, raw_target_weight=0.0, current_price=29.8, cfg=cfg, market="china")
    assert d_blocked.action == "HOLD_FILTERED"
    assert d_blocked.target_weight == 0.10
    assert "未满最低持仓周期" in d_blocked.reason
    assert state.held_bars == 1

    # Day 2: held_bars increments to 2 (>= 2). Selling is now allowed!
    d_allowed = step_position_lifecycle(state, raw_target_weight=0.0, current_price=29.8, cfg=cfg, market="china")
    assert d_allowed.action == "SELL"
    assert d_allowed.target_weight == 0.0

    # In contrast, US market allows intraday / Day-0 selling without tenure block
    state_us = AssetLifecycleState(symbol="SPY")
    d_us_buy = step_position_lifecycle(state_us, raw_target_weight=0.10, current_price=500.0, cfg=cfg, market="us")
    assert d_us_buy.action == "BUY"
    # Immediate sell signal on bar 1 (guard latency = 1) is allowed in US
    d_us_sell = step_position_lifecycle(state_us, raw_target_weight=0.0, current_price=490.0, cfg=cfg, market="us")
    assert d_us_sell.action == "SELL"


def test_asymmetric_cooldown():
    """Verifies stop loss enforces a multi-bar protective freeze whereas normal exits unfreeze rapidly."""
    cfg = PositionLifecycleConfig(
        normal_cooldown_bars=1,
        stop_cooldown_bars=5,
        guard_latency_bars=2,
    )
    # Stop loss exit creates 5-bar cooldown
    state_stop = AssetLifecycleState(
        symbol="SYM1",
        state=PositionState.COOLDOWN,
        cooldown_remaining=5,
        last_exit_type=ExitType.HARD_STOP.value,
    )
    # Bars 1 to 4: strictly blocked (remaining: 4, 3, 2, 1)
    for expected_rem in [4, 3, 2, 1]:
        dec = step_position_lifecycle(state_stop, raw_target_weight=0.20, current_price=50.0, cfg=cfg)
        assert dec.action == "COOLDOWN_BLOCKED"
        assert dec.target_weight == 0.0
        assert state_stop.cooldown_remaining == expected_rem

    # Bar 5: cooldown expires, transitions to FLAT, begins pending entry streak
    dec_flat = step_position_lifecycle(state_stop, raw_target_weight=0.20, current_price=50.0, cfg=cfg)
    assert dec_flat.action == "HOLD_FILTERED"
    assert state_stop.state == PositionState.PENDING_ENTRY

    # Normal exit creates 1-bar cooldown
    state_norm = AssetLifecycleState(
        symbol="SYM2",
        state=PositionState.COOLDOWN,
        cooldown_remaining=1,
        last_exit_type=ExitType.NORMAL.value,
    )
    dec_norm = step_position_lifecycle(state_norm, raw_target_weight=0.20, current_price=50.0, cfg=cfg)
    # 1 - 1 = 0 -> transitions immediately to FLAT on bar 1
    assert dec_norm.action == "HOLD_FILTERED"
    assert state_norm.state == PositionState.PENDING_ENTRY


def test_inertia_deadband():
    """Verifies that rebalancing weight changes below inertia_threshold are suppressed to prevent churn."""
    cfg = PositionLifecycleConfig(
        inertia_threshold=0.05,
        min_holding_bars=1,
    )
    state = AssetLifecycleState(
        symbol="NVDA",
        state=PositionState.HELD_ACTIVE,
        held_bars=5,
        entry_price=100.0,
        peak_price=110.0,
        current_weight=0.20,
    )

    # 1. Delta = 0.03 (< 0.05) -> HOLD, weight stays 0.20
    d1 = step_position_lifecycle(state, raw_target_weight=0.23, current_price=105.0, cfg=cfg)
    assert d1.action == "HOLD"
    assert d1.target_weight == 0.20
    assert state.current_weight == 0.20

    # 2. Delta = 0.08 (>= 0.05) -> BUY, weight updates to 0.28
    d2 = step_position_lifecycle(state, raw_target_weight=0.28, current_price=105.0, cfg=cfg)
    assert d2.action == "BUY"
    assert d2.target_weight == 0.28
    assert state.current_weight == 0.28

    # 3. Delta = 0.02 (< 0.05) -> HOLD, weight stays 0.28
    d3 = step_position_lifecycle(state, raw_target_weight=0.26, current_price=105.0, cfg=cfg)
    assert d3.action == "HOLD"
    assert d3.target_weight == 0.28
    assert state.current_weight == 0.28

    # 4. Delta = 0.18 (>= 0.05) -> SELL, weight updates to 0.10
    d4 = step_position_lifecycle(state, raw_target_weight=0.10, current_price=105.0, cfg=cfg)
    assert d4.action == "SELL"
    assert d4.target_weight == 0.10
    assert state.current_weight == 0.10


def test_serialization_roundtrip():
    """Verifies JSON serialization and deserialization of AssetLifecycleState."""
    state = AssetLifecycleState(
        symbol="601318",
        state=PositionState.HELD_ACTIVE,
        held_bars=7,
        entry_streak=2,
        exit_streak=0,
        cooldown_remaining=0,
        entry_price=45.5,
        peak_price=49.8,
        current_weight=0.12,
        last_exit_type="NORMAL",
    )
    d = state.to_dict()
    assert d["symbol"] == "601318"
    assert d["state"] == "HELD_ACTIVE"
    assert d["held_bars"] == 7
    assert d["entry_price"] == 45.5
    assert d["peak_price"] == 49.8
    assert d["current_weight"] == 0.12
    assert d["last_exit_type"] == "NORMAL"

    json_str = json.dumps(d)
    restored_d = json.loads(json_str)
    restored = AssetLifecycleState.from_dict(restored_d)

    assert restored.symbol == "601318"
    assert restored.state == PositionState.HELD_ACTIVE
    assert isinstance(restored.state, PositionState)
    assert restored.held_bars == 7
    assert restored.entry_price == 45.5
    assert restored.peak_price == 49.8
    assert restored.current_weight == 0.12
    assert restored.last_exit_type == "NORMAL"


def test_allocation_templates_incremental_add_does_not_lock_mother_position():
    """Verifies that an incremental add to an existing position does not reset tenure lock on mother position."""
    # 8-bar test
    # Bar 0: BUY A with 0.20
    # Bar 1-4: HOLD A at 0.20 (holding_age reaches 5)
    # Bar 5: Incremental BUY to 0.35 (last_buy_bar becomes 5)
    # Bar 6: Strategy exits to 0.0 (holding_age = 6 >= min_holding_bars = 3)
    # Prior bug: (6 - last_buy_bar = 1 < 3) suppressed selling.
    # Fix: holding_age = 6 >= 3 allows clean exit.
    dates = pd.date_range("2025-01-01", periods=8, freq="B")
    ideal_df = pd.DataFrame(
        {
            "A": [0.20, 0.20, 0.20, 0.20, 0.20, 0.35, 0.0, 0.0],
            "CASH": [0.80, 0.80, 0.80, 0.80, 0.80, 0.65, 1.0, 1.0],
        },
        index=dates,
    )
    result = apply_asset_inertia(
        ideal_df,
        min_weight_change=0.02,
        min_holding_bars=3,
        cash_proxy="CASH",
    )
    # At Bar 5 (2025-01-08): weight increased to 0.35
    assert result.loc[dates[5], "A"] == 0.35
    # At Bar 6 (2025-01-09): weight must drop cleanly to 0.0 without lock
    assert result.loc[dates[6], "A"] == 0.0
    assert result.loc[dates[6], "CASH"] == 1.0


def test_entry_below_inertia_threshold_filtered():
    """Verifies that an entry signal with raw target weight below inertia/entry threshold is filtered."""
    cfg = PositionLifecycleConfig(
        guard_latency_bars=2,
        inertia_threshold=0.05,
    )
    state = AssetLifecycleState(symbol="601899")

    # Raw target 0.043 < 0.05 default threshold -> HOLD_FILTERED, entry_streak stays 0
    d1 = step_position_lifecycle(state, raw_target_weight=0.043, current_price=10.0, cfg=cfg)
    assert d1.action == "HOLD_FILTERED"
    assert d1.target_weight == 0.0
    assert "未达最低建仓/调仓门槛" in d1.reason
    assert state.state == PositionState.FLAT
    assert state.entry_streak == 0

    # With explicit min_entry_threshold=0.03, raw target 0.043 passes gate -> PENDING_ENTRY, streak = 1
    cfg_relaxed = PositionLifecycleConfig(
        guard_latency_bars=2,
        inertia_threshold=0.05,
        min_entry_threshold=0.03,
    )
    d2 = step_position_lifecycle(state, raw_target_weight=0.043, current_price=10.0, cfg=cfg_relaxed)
    assert d2.action == "HOLD_FILTERED"
    assert "进入确认期" in d2.reason
    assert state.state == PositionState.PENDING_ENTRY
    assert state.entry_streak == 1


def test_market_closed_freezes_lifecycle():
    """Verifies that non-trading days (is_market_open=False) completely freeze all lifecycle counters."""
    cfg = PositionLifecycleConfig(guard_latency_bars=2, min_holding_bars=2, normal_cooldown_bars=2)

    # 1. FLAT state with pending signal: entry_streak does not increment
    state_flat = AssetLifecycleState(symbol="A", state=PositionState.FLAT, entry_streak=1)
    d_flat = step_position_lifecycle(
        state_flat, raw_target_weight=0.10, current_price=50.0, cfg=cfg, is_market_open=False
    )
    assert d_flat.action == "HOLD_FILTERED"
    assert d_flat.target_weight == 0.0
    assert "休市日" in d_flat.reason
    assert state_flat.entry_streak == 1
    assert state_flat.state == PositionState.FLAT

    # 2. HELD_GESTATION state: held_bars does not increment
    state_held = AssetLifecycleState(
        symbol="B",
        state=PositionState.HELD_GESTATION,
        held_bars=1,
        current_weight=0.15,
        entry_price=100.0,
        peak_price=100.0,
    )
    d_held = step_position_lifecycle(
        state_held, raw_target_weight=0.15, current_price=102.0, cfg=cfg, is_market_open=False
    )
    assert d_held.action == "HOLD_FILTERED"
    assert d_held.target_weight == 0.15
    assert state_held.held_bars == 1
    assert state_held.state == PositionState.HELD_GESTATION

    # 3. PENDING_EXIT state: exit_streak does not increment
    state_exit = AssetLifecycleState(
        symbol="C",
        state=PositionState.PENDING_EXIT,
        held_bars=2,
        exit_streak=1,
        current_weight=0.15,
        entry_price=100.0,
        peak_price=105.0,
    )
    d_exit = step_position_lifecycle(
        state_exit, raw_target_weight=0.0, current_price=101.0, cfg=cfg, is_market_open=False
    )
    assert d_exit.action == "HOLD_FILTERED"
    assert d_exit.target_weight == 0.15
    assert state_exit.exit_streak == 1
    assert state_exit.held_bars == 2
    assert state_exit.state == PositionState.PENDING_EXIT

    # 4. COOLDOWN state: cooldown_remaining does not decrement
    state_cd = AssetLifecycleState(
        symbol="D",
        state=PositionState.COOLDOWN,
        cooldown_remaining=2,
    )
    d_cd = step_position_lifecycle(
        state_cd, raw_target_weight=0.20, current_price=80.0, cfg=cfg, is_market_open=False
    )
    assert d_cd.action == "HOLD_FILTERED"
    assert d_cd.target_weight == 0.0
    assert state_cd.cooldown_remaining == 2
    assert state_cd.state == PositionState.COOLDOWN


def test_entry_resets_exit_streak():
    """Fix 3: Asserts that when transitioning to HELD_GESTATION (both confirmation and fast-path),
    exit_streak is strictly reset to 0 even if it held a non-zero residual count before.
    """
    cfg = PositionLifecycleConfig(
        guard_latency_bars=2,
        min_holding_bars=1,
        volume_surge_multiplier=1.5,
        breadth_thrust_threshold=0.60,
        enable_entry_fast_path=True,
    )

    # 1. Standard 2-day entry confirmation path with residual exit_streak
    state_conf = AssetLifecycleState(
        symbol="601857.SH",
        state=PositionState.FLAT,
        exit_streak=2,  # Residual exit streak from prior liquidation
        entry_streak=0,
    )
    # Day 1: First buy signal -> PENDING_ENTRY
    d1 = step_position_lifecycle(state_conf, raw_target_weight=0.10, current_price=10.0, cfg=cfg)
    assert d1.action == "HOLD_FILTERED"
    assert state_conf.state == PositionState.PENDING_ENTRY
    assert state_conf.entry_streak == 1

    # Day 2: Second buy signal -> BUY into HELD_GESTATION
    d2 = step_position_lifecycle(state_conf, raw_target_weight=0.10, current_price=10.2, cfg=cfg)
    assert d2.action == "BUY"
    assert state_conf.state == PositionState.HELD_GESTATION
    assert state_conf.entry_streak == 2
    assert state_conf.exit_streak == 0, "exit_streak must be reset to 0 on entry confirmation"

    # 2. Fast-path volume breakout entry with residual exit_streak
    state_fast = AssetLifecycleState(
        symbol="601857.SH",
        state=PositionState.FLAT,
        exit_streak=3,  # Residual exit streak
        entry_streak=0,
    )
    d_fast = step_position_lifecycle(
        state_fast,
        raw_target_weight=0.15,
        current_price=10.5,
        cfg=cfg,
        current_volume=3000.0,
        ma20_volume=1000.0,  # 3.0x > 2.5x super surge
        market_breadth=0.50,
    )
    assert d_fast.action == "BUY"
    # 3.0x >= the 2.5x standalone hurdle and breadth 0.50 < 0.60: SUPER_VOLUME leg.
    assert d_fast.fast_path_triggered == "SUPER_VOLUME"
    assert state_fast.state == PositionState.HELD_GESTATION
    assert state_fast.exit_streak == 0, "exit_streak must be reset to 0 on fast-path entry"


def test_locked_partial_trim_sell_blocked():
    """Fix 1 (P0): partial-trim SELL during min-holding lock downgrades to HOLD_FILTERED.

    Regression for 000999.SZ / 600900.SH being sold at held_bars=1 < min_holding_bars=2.
    """
    cfg = PositionLifecycleConfig(
        guard_latency_bars=1,
        min_holding_bars=2,
        inertia_threshold=0.05,
    )
    state = AssetLifecycleState(
        symbol="000999.SZ",
        state=PositionState.HELD_GESTATION,
        held_bars=0,
        entry_price=10.0,
        peak_price=10.0,
        current_weight=0.20,
    )
    # held_bars increments to 1 (< 2). Strategy trims 0.20 -> 0.13 (delta -0.07 >= 0.05).
    d = step_position_lifecycle(state, raw_target_weight=0.13, current_price=10.0, cfg=cfg, market="china")
    assert d.action == "HOLD_FILTERED"
    assert d.target_weight == 0.20
    assert "未满最低持仓周期" in d.reason
    assert state.current_weight == 0.20  # weight must NOT advance to the trim target


def test_locked_partial_trim_buy_allowed():
    """Fix 1 (P0): BUY-direction rebalance during min-holding lock remains allowed."""
    cfg = PositionLifecycleConfig(
        guard_latency_bars=1,
        min_holding_bars=2,
        inertia_threshold=0.05,
    )
    state = AssetLifecycleState(
        symbol="000999.SZ",
        state=PositionState.HELD_GESTATION,
        held_bars=0,
        entry_price=10.0,
        peak_price=10.0,
        current_weight=0.10,
    )
    # held_bars increments to 1 (< 2). Strategy adds 0.10 -> 0.25 (delta +0.15 >= 0.05).
    d = step_position_lifecycle(state, raw_target_weight=0.25, current_price=10.0, cfg=cfg, market="china")
    assert d.action == "BUY"
    assert d.target_weight == 0.25
    assert state.current_weight == 0.25


def test_tenure_lock_exempted_for_stop_loss_but_not_signal_exits():
    """Fix 3 (P0 safety): the min-holding tenure lock must never block a risk exit.

    A China position bought yesterday (held_bars becomes 1 < min_holding_bars=2)
    that trips a hard stop / emergency halt must still liquidate today — otherwise
    the anti-whipsaw lock converts a bounded stop into an unbounded tail loss. In
    contrast, SIGNAL-driven full exits and partial trims remain locked.
    """
    cfg = PositionLifecycleConfig(
        guard_latency_bars=1,
        min_holding_bars=2,
        inertia_threshold=0.05,
        hard_stop_loss_pct=0.08,
        atr_multiplier=4.5,
        stop_cooldown_bars=5,
        enable_exit_fast_path=True,
    )

    # (a) locked position + hard stop -> liquidation ALLOWED despite the lock
    state_stop = AssetLifecycleState(
        symbol="000999.SZ",
        state=PositionState.HELD_GESTATION,
        held_bars=0,   # increments to 1 < 2 -> tenure locked
        entry_price=20.0,
        peak_price=20.0,
        current_weight=0.1393,
    )
    # price collapses to 18.0 (loss -10% <= -8%) -> stop trips despite the lock
    d_stop = step_position_lifecycle(
        state_stop, raw_target_weight=0.067310, current_price=18.0, cfg=cfg, market="china"
    )
    assert d_stop.action == "SELL"
    assert d_stop.target_weight == 0.0
    assert d_stop.fast_path_triggered == "STOP_LOSS"
    assert state_stop.state == PositionState.COOLDOWN

    # (b) locked position + signal-driven full exit -> still BLOCKED
    state_full = AssetLifecycleState(
        symbol="600900.SH",
        state=PositionState.HELD_GESTATION,
        held_bars=0,   # increments to 1 < 2 -> tenure locked
        entry_price=20.0,
        peak_price=20.0,
        current_weight=0.1948,
    )
    d_full = step_position_lifecycle(
        state_full, raw_target_weight=0.0, current_price=19.5, cfg=cfg, market="china"
    )
    assert d_full.action == "HOLD_FILTERED"
    assert d_full.target_weight == 0.1948
    assert "未满最低持仓周期" in d_full.reason

    # (c) locked position + partial trim SELL -> still BLOCKED
    state_trim = AssetLifecycleState(
        symbol="000999.SZ",
        state=PositionState.HELD_GESTATION,
        held_bars=0,   # increments to 1 < 2 -> tenure locked
        entry_price=20.0,
        peak_price=20.0,
        current_weight=0.1393,
    )
    # trim 0.1393 -> 0.067310 (delta -0.07199 >= 0.05) -> SELL direction, but locked
    d_trim = step_position_lifecycle(
        state_trim, raw_target_weight=0.067310, current_price=19.5, cfg=cfg, market="china"
    )
    assert d_trim.action == "HOLD_FILTERED"
    assert d_trim.target_weight == 0.1393
    assert state_trim.current_weight == 0.1393


def test_signed_delta_w_convention():
    """Fix 6 (P2): delta_w is signed (raw_target - current), consistent with inertia_check."""
    cfg = PositionLifecycleConfig(inertia_threshold=0.05, min_holding_bars=1)
    state = AssetLifecycleState(
        symbol="SYM",
        state=PositionState.HELD_ACTIVE,
        held_bars=5,
        entry_price=10.0,
        peak_price=11.0,
        current_weight=0.20,
    )
    d = step_position_lifecycle(state, raw_target_weight=0.13, current_price=10.5, cfg=cfg)
    assert d.action == "SELL"
    assert d.detail_reason["delta_w"] == pytest.approx(-0.07)


def test_broker_weight_serialization_roundtrip():
    """Fix 6 (P2): broker_weight snapshot survives serialization independently of current_weight.

    Regression: account_state.json persisted the TARGET (0.06731049) as if it were
    the broker weight (0.13934551) because current_weight was mutated before to_dict().
    """
    state = AssetLifecycleState(
        symbol="000999.SZ",
        state=PositionState.HELD_ACTIVE,
        held_bars=1,
        current_weight=0.06731049,
        broker_weight=0.13934551,
    )
    d = state.to_dict()
    assert d["broker_weight"] == pytest.approx(0.13934551)
    assert d["current_weight"] == pytest.approx(0.06731049)

    restored = AssetLifecycleState.from_dict(json.loads(json.dumps(d)))
    assert restored.broker_weight == pytest.approx(0.13934551)
    assert restored.current_weight == pytest.approx(0.06731049)

    # Backward compatibility: a persisted state without broker_weight defaults to 0.0
    legacy = AssetLifecycleState.from_dict({"symbol": "SYM", "state": "HELD_ACTIVE", "current_weight": 0.10})
    assert legacy.broker_weight == 0.0


def test_relative_trim_side_inertia_threshold():
    """Fix 7 (P2): SELL trim must clear max(inertia_threshold, ratio * current_weight)."""
    cfg = PositionLifecycleConfig(
        inertia_threshold=0.05,
        inertia_relative_ratio=0.30,
        min_holding_bars=1,
    )
    state = AssetLifecycleState(
        symbol="600660.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=17,
        entry_price=10.0,
        peak_price=12.0,
        current_weight=0.40,
    )
    # delta -0.10: abs(0.10) >= 0.05 (absolute passes) but 0.10 < 0.30*0.40=0.12 -> HOLD
    d1 = step_position_lifecycle(state, raw_target_weight=0.30, current_price=11.0, cfg=cfg)
    assert d1.action == "HOLD"
    assert d1.detail_reason["effective_threshold"] == pytest.approx(0.12)
    assert state.current_weight == 0.40  # unchanged

    # delta -0.15: abs(0.15) >= max(0.05, 0.12) -> SELL
    d2 = step_position_lifecycle(state, raw_target_weight=0.25, current_price=11.0, cfg=cfg)
    assert d2.action == "SELL"
    assert state.current_weight == 0.25


def test_relative_trim_side_inertia_threshold_at_position_cap():
    """Fix 7 (P2, re-parameterized): at the 0.20 single-position cap, ratio 0.30
    yields hurdle 0.06 (> the 0.05 absolute floor), proving the 0.25 ratio was a
    mathematical no-op (0.25*0.20 == 0.05 exactly)."""
    cfg = PositionLifecycleConfig(
        inertia_threshold=0.05,
        inertia_relative_ratio=0.30,
        min_holding_bars=1,
    )
    state = AssetLifecycleState(
        symbol="SYM",
        state=PositionState.HELD_ACTIVE,
        held_bars=5,
        entry_price=10.0,
        peak_price=12.0,
        current_weight=0.20,
    )
    # delta -0.055: abs(0.055) >= 0.05 (absolute passes) but 0.055 < 0.30*0.20=0.06 -> HOLD
    d1 = step_position_lifecycle(state, raw_target_weight=0.145, current_price=11.0, cfg=cfg)
    assert d1.action == "HOLD"
    assert d1.detail_reason["effective_threshold"] == pytest.approx(0.06)
    assert state.current_weight == 0.20  # unchanged

    # delta -0.065: abs(0.065) >= max(0.05, 0.06) -> SELL
    d2 = step_position_lifecycle(state, raw_target_weight=0.135, current_price=11.0, cfg=cfg)
    assert d2.action == "SELL"
    assert state.current_weight == 0.135


def test_relative_trim_side_inertia_threshold_600660_incident():
    """Fix 7 (P2, re-parameterized): the actual 600660 incident micro-trim
    (held 17 bars, delta 0.0501) is filtered under ratio 0.30 because the hurdle
    0.30*0.1819=0.05457 exceeds the 0.0501 trim. Under the old 0.25 ratio the
    hurdle was 0.25*0.1819=0.0455 < 0.05, so the absolute 0.05 floor let it pass."""
    cfg = PositionLifecycleConfig(
        inertia_threshold=0.05,
        inertia_relative_ratio=0.30,
        min_holding_bars=1,
    )
    state = AssetLifecycleState(
        symbol="600660.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=17,
        entry_price=10.0,
        peak_price=12.0,
        current_weight=0.1819,
    )
    # delta = 0.131807 - 0.1819 = -0.050093
    d = step_position_lifecycle(state, raw_target_weight=0.131807, current_price=11.0, cfg=cfg)
    assert d.action == "HOLD"
    assert d.action != "SELL"  # the live run emitted ~10,256 RMB of sells here
    assert d.detail_reason["effective_threshold"] == pytest.approx(0.30 * 0.1819, abs=1e-4)
    assert state.current_weight == 0.1819  # unchanged (no micro-trim emitted)


def test_detail_reason_current_weight_is_pre_trade_broker_weight():
    """Fix 8 (P2, ticket-level audit artifact): `detail_reason["current_weight"]`
    must report the PRE-TRADE broker weight, never the post-rebalance target.

    Regression (2026-10-22 live incident, 600660.SH): the partial-trim branch did
    `state.current_weight = raw_target_weight` BEFORE building `detail_reason`, so
    the serialized ticket's `lifecycle_decision` block showed
    `current_weight == raw_target_weight` (0.131807) next to a NON-ZERO `delta_w`
    (-0.050093) — a self-contradictory audit record that made the trim
    un-auditable by hand. `AssetLifecycleState.broker_weight` was the persisted-state
    half of that fix; this asserts the ticket half. The state mutation itself is
    unchanged (the backtester and the next bar still need the target), so the fix
    is a pure observability change: snapshot before mutating, report the snapshot.
    """
    cfg = PositionLifecycleConfig(
        inertia_threshold=0.05,
        min_holding_bars=1,
    )

    # (a) partial-trim SELL branch (the branch that mutated before reporting).
    # 600660.SH: held 17 bars, broker weight 0.1819, target 0.131807,
    # delta -0.050093 >= 0.05 floor -> a real trim.
    state_trim = AssetLifecycleState(
        symbol="600660.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=17,
        entry_price=10.0,
        peak_price=12.0,
        current_weight=0.1819,
        broker_weight=0.1819,
    )
    d_trim = step_position_lifecycle(state_trim, raw_target_weight=0.131807, current_price=11.0, cfg=cfg)
    assert d_trim.action == "SELL"
    assert d_trim.target_weight == pytest.approx(0.131807)
    # current_weight now reads the broker weight, NOT the target ...
    assert d_trim.detail_reason["current_weight"] == pytest.approx(0.1819)
    assert d_trim.detail_reason["raw_target_weight"] == pytest.approx(0.131807)
    assert abs(d_trim.detail_reason["current_weight"] - d_trim.detail_reason["raw_target_weight"]) > 1e-6
    # ... and delta_w stays internally consistent with that pair.
    assert d_trim.detail_reason["delta_w"] == pytest.approx(
        d_trim.detail_reason["raw_target_weight"] - d_trim.detail_reason["current_weight"]
    )
    # No behavioural change: the state still advances to the target, and the
    # machine never touches the caller-supplied broker snapshot.
    assert state_trim.current_weight == pytest.approx(0.131807)
    assert state_trim.broker_weight == pytest.approx(0.1819)

    # (b) HOLD / inertia deadband branch — verified already correct (no mutation
    # precedes its detail_reason), pinned here so a future refactor cannot regress
    # it into the same target-as-current bug. Same 600660-style figures with a
    # 0.0482 delta, which sits below the 0.05 absolute floor.
    state_hold = AssetLifecycleState(
        symbol="600660.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=17,
        entry_price=10.0,
        peak_price=12.0,
        current_weight=0.18,
        broker_weight=0.18,
    )
    d_hold = step_position_lifecycle(state_hold, raw_target_weight=0.1318, current_price=11.0, cfg=cfg)
    assert d_hold.action == "HOLD"
    assert d_hold.detail_reason["current_weight"] == pytest.approx(0.18)
    assert d_hold.detail_reason["raw_target_weight"] == pytest.approx(0.1318)
    assert d_hold.detail_reason["delta_w"] == pytest.approx(0.1318 - 0.18)
    assert state_hold.current_weight == pytest.approx(0.18)  # unchanged




# ---------------------------------------------------------------------------
# L2.23 -- market-closed freeze semantics must be explicit, not a "filter"
# ---------------------------------------------------------------------------


def test_market_closed_freeze_declares_nothing_was_evaluated():
    """A freeze row must read as "not evaluated", never as "signal filtered".

    Regression target (`docs/development_plan.md` L2.23): the old wording was
    "非交易日/休市日，状态机与门禁计数器冻结维持", and the ticket rendered the row
    as "⚪ HOLD 维持仓位 0.0%" for a flat symbol -- i.e. an ordinary "the market
    was shut" note was indistinguishable from a deliberate decision to keep (or
    flat) a position. It is also NOT a liquidation: `target_weight` is just the
    carried-over current weight.
    """
    cfg = PositionLifecycleConfig(guard_latency_bars=2, min_holding_bars=2)
    state = AssetLifecycleState(symbol="A", state=PositionState.FLAT, entry_streak=1)

    d = step_position_lifecycle(
        state, raw_target_weight=0.10, current_price=50.0, cfg=cfg, is_market_open=False
    )

    assert d.action == "HOLD_FILTERED"
    assert d.blocking_reason is BlockingReason.MARKET_CLOSED_FREEZE
    # Machine-readable + human-readable: both must say "nothing was evaluated".
    assert d.detail_reason["signals_evaluated"] is False
    assert d.detail_reason["is_market_open"] is False
    assert d.detail_reason["blocking_reason"] == "MARKET_CLOSED_FREEZE"
    assert "未评估任何信号" in d.reason
    assert "未评估任何信号" in d.detail_reason["note"]
    # The old "维持" wording is what made the row read as a hold decision.
    assert "维持" not in d.reason
    # Frozen: nothing advanced, and no trade is implied.
    assert d.target_weight == 0.0
    assert state.entry_streak == 1
    assert state.state == PositionState.FLAT


def test_market_closed_freeze_is_never_a_liquidation_event():
    """A flat freeze row carries a 0.0 target but did NOT liquidate anything.

    This is the phantom-anchor shape (`docs/version.md` §11) that `L2.21`
    removed from the cooldown heuristic; `L2.24` makes it un-inferable by
    construction.
    """
    assert is_liquidation_event("HOLD_FILTERED", BlockingReason.MARKET_CLOSED_FREEZE) is False
    assert is_liquidation_event("HOLD_FILTERED", None) is False
    assert is_liquidation_event("SELL", BlockingReason.NONE) is True


# ---------------------------------------------------------------------------
# L2.24 -- BlockingReason: one exact label per producer branch
# ---------------------------------------------------------------------------


def _branch_decision(case):
    """Drive exactly ONE lifecycle branch and return its decision."""
    cfg = PositionLifecycleConfig(
        guard_latency_bars=2,
        min_holding_bars=2,
        normal_cooldown_bars=1,
        stop_cooldown_bars=5,
        inertia_threshold=0.05,
    )
    held = dict(state=PositionState.HELD_ACTIVE, held_bars=5, entry_price=10.0, peak_price=11.0,
                current_weight=0.20)

    if case == "market_closed_freeze":
        state = AssetLifecycleState(symbol="A", state=PositionState.FLAT, entry_streak=1)
        return step_position_lifecycle(state, raw_target_weight=0.10, current_price=50.0,
                                       cfg=cfg, is_market_open=False)
    if case == "cooldown_blocked":
        state = AssetLifecycleState(symbol="A", state=PositionState.COOLDOWN, cooldown_remaining=3)
        return step_position_lifecycle(state, raw_target_weight=0.20, current_price=50.0, cfg=cfg)
    if case == "exit_confirming":
        state = AssetLifecycleState(symbol="A", **held)
        return step_position_lifecycle(state, raw_target_weight=0.0, current_price=10.5, cfg=cfg)
    if case == "tenure_locked_full_exit":
        state = AssetLifecycleState(symbol="A", state=PositionState.HELD_GESTATION, held_bars=0,
                                    entry_price=10.0, peak_price=10.0, current_weight=0.20)
        return step_position_lifecycle(state, raw_target_weight=0.0, current_price=10.0,
                                       cfg=cfg, market="china")
    if case == "tenure_locked_partial_trim":
        state = AssetLifecycleState(symbol="A", state=PositionState.HELD_GESTATION, held_bars=0,
                                    entry_price=10.0, peak_price=10.0, current_weight=0.20)
        return step_position_lifecycle(state, raw_target_weight=0.10, current_price=10.0,
                                       cfg=cfg, market="china")
    if case == "min_entry_threshold":
        state = AssetLifecycleState(symbol="A")  # FLAT
        return step_position_lifecycle(state, raw_target_weight=0.02, current_price=10.0, cfg=cfg)
    if case == "pending_entry_confirm":
        state = AssetLifecycleState(symbol="A")  # FLAT
        return step_position_lifecycle(state, raw_target_weight=0.20, current_price=10.0, cfg=cfg)
    if case == "inertia":
        state = AssetLifecycleState(symbol="A", **held)
        return step_position_lifecycle(state, raw_target_weight=0.22, current_price=10.5, cfg=cfg)
    if case == "none_buy":
        cfg_instant = PositionLifecycleConfig(guard_latency_bars=1, min_holding_bars=1,
                                             inertia_threshold=0.05)
        state = AssetLifecycleState(symbol="A")  # FLAT
        return step_position_lifecycle(state, raw_target_weight=0.20, current_price=10.0,
                                       cfg=cfg_instant)
    raise AssertionError(f"unknown branch case: {case}")


@pytest.mark.parametrize(
    "case, expected_action, expected_reason",
    [
        # 6 HOLD_FILTERED producers inside the state machine ...
        ("market_closed_freeze", "HOLD_FILTERED", BlockingReason.MARKET_CLOSED_FREEZE),
        ("exit_confirming", "HOLD_FILTERED", BlockingReason.EXIT_CONFIRMING),
        ("tenure_locked_full_exit", "HOLD_FILTERED", BlockingReason.TENURE_LOCKED),
        ("tenure_locked_partial_trim", "HOLD_FILTERED", BlockingReason.TENURE_LOCKED),
        ("min_entry_threshold", "HOLD_FILTERED", BlockingReason.MIN_ENTRY_THRESHOLD),
        ("pending_entry_confirm", "HOLD_FILTERED", BlockingReason.PENDING_ENTRY_CONFIRM),
        # ... plus the two non-HOLD_FILTERED gates that share the enum.
        ("cooldown_blocked", "COOLDOWN_BLOCKED", BlockingReason.COOLDOWN_BLOCKED),
        ("inertia", "HOLD", BlockingReason.INERTIA),
        # Control: a real order carries no block at all.
        ("none_buy", "BUY", BlockingReason.NONE),
    ],
    ids=[
        "market_closed_freeze",
        "exit_confirming",
        "tenure_locked_full_exit",
        "tenure_locked_partial_trim",
        "min_entry_threshold",
        "pending_entry_confirm",
        "cooldown_blocked",
        "inertia",
        "none_buy",
    ],
)
def test_blocking_reason_is_exact_per_branch(case, expected_action, expected_reason):
    """Every branch must emit its OWN label -- not merely "something non-NONE".

    Distinguishing power: `HOLD_FILTERED` alone cannot tell "no signal was
    evaluated" (freeze) from "the entry gate rejected a tiny target"
    (min-entry) from "a risk gate vetoed a real order" (tenure lock / limit-up /
    cooldown) -- that ambiguity is exactly what `L2.24` removes. Asserting the
    exact enum (and not `!= NONE`) is what makes a copy-pasted wrong label fail.
    """
    d = _branch_decision(case)

    assert d.action == expected_action
    assert d.blocking_reason is expected_reason, f"{case}: got {d.blocking_reason}"
    # ... and the label survives serialization verbatim (JSON-safe string value).
    assert d.to_dict()["blocking_reason"] == expected_reason.value


def test_blocking_reason_defaults_to_none_and_is_serialized():
    """`LifecycleDecision` gains the field with a NONE default (no ctor churn)."""
    bare = LifecycleDecision(action="HOLD", target_weight=0.0, reason="空仓维持")
    assert bare.blocking_reason is BlockingReason.NONE
    d = bare.to_dict()
    assert d["blocking_reason"] == "NONE"
    # Serialized as a plain string, never as "BlockingReason.NONE" -- the ticket
    # CSV/JSON must carry the enum VALUE.
    assert json.loads(json.dumps(d))["blocking_reason"] == "NONE"


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, BlockingReason.NONE),           # pre-L2.24 archive: column absent
        ("", BlockingReason.NONE),             # CSV empty cell
        ("nan", BlockingReason.NONE),          # CSV round-trip of a NaN column
        ("NONE", BlockingReason.NONE),
        ("TENURE_LOCKED", BlockingReason.TENURE_LOCKED),
        (BlockingReason.MARKET_CLOSED_FREEZE, BlockingReason.MARKET_CLOSED_FREEZE),
        ("SOMETHING_UNKNOWN", BlockingReason.NONE),  # fail open, never raise
    ],
)
def test_coerce_blocking_reason_tolerates_legacy_and_garbage(raw, expected):
    """Historical archives lack the column; readers must degrade to NONE, not raise."""
    assert coerce_blocking_reason(raw) is expected
    assert blocking_reason_label(raw)  # always renderable, never an empty label


def test_policy_sequencer_l2_38_entry_threshold_alignment():
    """L2.38: a NEW entry is gated by `entry_threshold` DIRECTLY, not `min(thresh_t, ...)`.

    Re-pointed in M4.4 D2: the original test drove the private
    `common.allocation_templates._step_asset_inertia`, which D1 deleted once the
    kernel became the only engine. `PortfolioSequencer.sequence` /
    `AssetPolicy.inertia_step` is that engine now, and it must carry the same
    L2.38 property: a fresh entry (`current <= 1e-4`) uses `cfg.entry_threshold`
    verbatim, so adaptive inertia lowering the per-symbol threshold (0.02) can
    never lower the entry hurdle below the configured 0.05 either.

    The two boundary cases the original pinned are preserved exactly: 0.035
    (above `thresh_t`, below `entry_threshold`) must NOT enter, 0.055 must.
    """
    from common.position_policy import PolicyContext, PositionPolicyConfig, PortfolioSequencer

    symbols = ["SYM_A", "CASH"]
    risky_symbols = ["SYM_A"]
    thresh_t = pd.Series({"SYM_A": 0.02})  # adaptive thresh lower than entry_threshold 0.05
    current_w = pd.Series({"SYM_A": 0.0, "CASH": 1.0})
    ideal_w = pd.Series({"SYM_A": 0.035, "CASH": 0.65})  # 0.02 <= 0.035 < 0.05

    sequencer = PortfolioSequencer()
    cfg = PositionPolicyConfig(entry_threshold=0.05)

    def _step(ideal: pd.Series) -> pd.Series:
        return sequencer.sequence(
            ideal_w=ideal,
            current_w=current_w,
            ctx=PolicyContext(bar_index=1),
            risky_symbols=risky_symbols,
            symbols=symbols,
            thresh_t=thresh_t,
            holding_age={"SYM_A": 0},       # FLAT: the entry, not a tenure case
            last_buy_bar={"SYM_A": -999},
            cfg=cfg,
            cash_proxy="CASH",
            em_row=pd.Series(False, index=risky_symbols),
        )

    res = _step(ideal_w)

    # Since entry_threshold=0.05 and ideal_w is 0.035 < 0.05, new entry must NOT be
    # permitted (remains 0.0) -- and with no trade the row is the untouched
    # `current_w` copy, i.e. the cash proxy keeps its full weight.
    assert res["SYM_A"] == 0.0
    assert res["CASH"] == 1.0

    # If ideal_w is 0.055 >= 0.05, entry proceeds
    ideal_w2 = pd.Series({"SYM_A": 0.055, "CASH": 0.45})
    res2 = _step(ideal_w2)
    assert res2["SYM_A"] == pytest.approx(0.055)
    # ... and the buys are followed by the kernel's cash-residual routing
    # (`1 - sum(risky)` into the cash proxy), which is why the column reads 0.945
    # rather than the ideal's 0.45. Pinned so a future "tidy up" cannot quietly
    # stop residualising freed cash.
    assert res2["CASH"] == pytest.approx(0.945)


def test_step_position_lifecycle_l2_40_portfolio_deleverage_bypasses_inertia_and_tenure():
    """L2.40: Portfolio-level drawdown deleveraging bypasses per-asset inertia threshold and tenure lock."""
    cfg = PositionLifecycleConfig(
        inertia_threshold=0.05,
        min_holding_bars=2,
    )

    def _make_state():
        return AssetLifecycleState(
            symbol="600519.SH",
            state=PositionState.HELD_GESTATION,
            held_bars=0,
            current_weight=0.20,
            entry_price=100.0,
            peak_price=100.0,
        )

    # 1. Normal rebalance with small trim: delta = -0.02 (< inertia_threshold 0.05)
    # Without is_portfolio_deleverage: blocked by inertia -> HOLD
    d_normal = step_position_lifecycle(
        state=_make_state(),
        raw_target_weight=0.18,
        current_price=100.0,
        cfg=cfg,
        market="china",
        is_portfolio_deleverage=False,
    )
    assert d_normal.action == "HOLD"
    assert d_normal.target_weight == pytest.approx(0.20)
    assert d_normal.blocking_reason == BlockingReason.INERTIA

    # 2. Portfolio-level deleveraging active:
    # Bypasses inertia check AND partial trim tenure lock -> SELL trim
    state_del = _make_state()
    d_del = step_position_lifecycle(
        state=state_del,
        raw_target_weight=0.18,
        current_price=100.0,
        cfg=cfg,
        market="china",
        is_portfolio_deleverage=True,
    )
    assert d_del.action == "SELL"
    assert d_del.target_weight == pytest.approx(0.18)
    assert "组合级去杠杆风控减仓" in d_del.reason
    assert d_del.detail_reason.get("is_portfolio_deleverage") is True
    assert state_del.current_weight == pytest.approx(0.18)

    # 3. Defense-in-depth: if raw_target_weight > current_weight, is_portfolio_deleverage is reset
    state_buy = _make_state()
    d_buy = step_position_lifecycle(
        state=state_buy,
        raw_target_weight=0.22,  # increase, not deleverage
        current_price=100.0,
        cfg=cfg,
        market="china",
        is_portfolio_deleverage=True,
    )
    # Delta is +0.02 < inertia_threshold 0.05 -> blocked by inertia
    assert d_buy.action == "HOLD"
    assert d_buy.blocking_reason == BlockingReason.INERTIA


# --------------------------------------------------------------------------- #
# (F1 / F2 / F3) Resolver defaults aligned with the LIVE deployment + live-key
# aliases. Root cause: `resolve_position_lifecycle_config` used to default to
# `normal_cooldown_bars=1` / `inertia_relative_ratio=0.50` (live deploys 2 / 0.0)
# AND read only `lifecycle_<field>` keys, so a strategy whose params carry the
# live spellings (`reentry_cooldown_bars`, `min_entry_bars`, `min_hold_bars`,
# `cfsb_inertia_relative_ratio`, ...) silently backtested a DIFFERENT state
# machine than the one actually traded.
# --------------------------------------------------------------------------- #

def _live_default_lifecycle_config():
    """Mirror of `scripts/run_live_strategy.py:1538-1573` for a strategy that
    carries no lifecycle params and a CLI with no lifecycle overrides.

    Every value is computed through the LIVE runner's OWN resolvers (imported,
    never re-spelled), so this mirror follows the deployed defaults if they move.
    """
    from scripts.run_live_strategy import (
        resolve_blend_param,
        resolve_min_entry_bars,
        resolve_min_holding_bars,
        resolve_trade_inertia_threshold,
    )

    params = {}
    min_trade_thresh = resolve_trade_inertia_threshold(params, default=0.05)
    min_entry_thresh = resolve_blend_param(params, "entry_threshold", None, float) or min_trade_thresh
    guard_latency_bars = 2
    if "guard_latency_bars" in params:
        guard_latency_bars = int(params["guard_latency_bars"])
    elif "min_entry_bars" in params or "cfsb_min_entry_bars" in params or "cfssb_min_entry_bars" in params:
        guard_latency_bars = resolve_min_entry_bars(params, default=guard_latency_bars)
    reentry_cooldown_bars = 2  # arg default of `--reentry-cooldown-bars`

    return PositionLifecycleConfig(
        guard_latency_bars=guard_latency_bars,
        min_holding_bars=resolve_min_holding_bars(params, None, default=2),
        normal_cooldown_bars=reentry_cooldown_bars,
        stop_cooldown_bars=max(5, reentry_cooldown_bars),
        inertia_threshold=min_trade_thresh,
        inertia_relative_ratio=resolve_blend_param(params, "inertia_relative_ratio", 0.0, float),
        min_entry_threshold=min_entry_thresh,
        hard_stop_loss_pct=0.08,
        atr_multiplier=4.5,
        volume_surge_multiplier=1.5,
        breadth_thrust_threshold=0.60,
        enable_entry_fast_path=True,
        enable_exit_fast_path=True,
    )


def test_resolve_position_lifecycle_config_matches_live_deployment_defaults():
    """F1: the resolver's no-arg result equals the LIVE default path field by field."""
    cfg = resolve_position_lifecycle_config()
    live = _live_default_lifecycle_config()

    # The four fields named explicitly in the ticket, first (readable failures).
    assert cfg.normal_cooldown_bars == 2          # was 1
    assert cfg.inertia_relative_ratio == 0.0      # was 0.50
    assert cfg.min_holding_bars == 2
    assert cfg.guard_latency_bars == 2

    fields = [
        "guard_latency_bars",
        "min_holding_bars",
        "normal_cooldown_bars",
        "stop_cooldown_bars",
        "inertia_threshold",
        "inertia_relative_ratio",
        "hard_stop_loss_pct",
        "atr_multiplier",
        "volume_surge_multiplier",
        "breadth_thrust_threshold",
        "enable_entry_fast_path",
        "enable_exit_fast_path",
    ]
    for f in fields:
        assert getattr(cfg, f) == getattr(live, f), f"{f}: resolver={getattr(cfg, f)!r} live={getattr(live, f)!r}"

    # The ONE deliberate divergence, pinned so it can never drift silently: the
    # live ticket derives `min_entry_threshold` from the inertia threshold (0.05),
    # the resolver keeps `None`. Adopting 0.05 would TIGHTEN entry gating for
    # every backtest that never set the field -- a behavioural change, not a
    # default-alignment fix. See `resolve_position_lifecycle_config`'s docstring.
    assert cfg.min_entry_threshold is None
    assert live.min_entry_threshold == cfg.inertia_threshold == 0.05


def test_position_lifecycle_config_dataclass_defaults_are_the_live_ones():
    """F3: a bare `PositionLifecycleConfig()` must equal the deployed config too.

    `min_holding_bars` was the odd one out: the dataclass default said 1 while
    both resolvers said 2, so every caller that built a config by hand (tests,
    parity harness) modelled a 1-bar tenure lock.
    """
    bare = PositionLifecycleConfig()
    live = _live_default_lifecycle_config()
    assert bare.min_holding_bars == 2
    assert bare.normal_cooldown_bars == 2
    assert bare.guard_latency_bars == 2
    assert bare.stop_cooldown_bars == 5
    assert bare.inertia_threshold == 0.05
    assert bare.inertia_relative_ratio == 0.0
    assert bare.hard_stop_loss_pct == 0.08
    assert bare.atr_multiplier == 4.5
    assert bare.volume_surge_multiplier == live.volume_surge_multiplier
    assert bare.breadth_thrust_threshold == live.breadth_thrust_threshold
    assert bare.enable_entry_fast_path is live.enable_entry_fast_path is True
    assert bare.enable_exit_fast_path is live.enable_exit_fast_path is True


def _Namespace(**kwargs):
    """Tiny argparse.Namespace stand-in (keeps this module's import list unchanged)."""
    import argparse
    return argparse.Namespace(**kwargs)


def test_resolver_accepts_live_keys_as_aliases_of_the_lifecycle_prefix():
    """F2: a strategy carrying the live-runner spellings resolves identically.

    `params={"reentry_cooldown_bars": 3}` and
    `params={"lifecycle_normal_cooldown_bars": 3}` must be the SAME config --
    that equivalence is the whole point: the backtest has to evaluate what the
    live ticket would have executed.
    """
    via_alias = resolve_position_lifecycle_config(params={"reentry_cooldown_bars": 3})
    via_prefix = resolve_position_lifecycle_config(params={"lifecycle_normal_cooldown_bars": 3})
    assert via_alias.to_dict() == via_prefix.to_dict()
    assert via_alias.normal_cooldown_bars == 3
    # Live floor: the stop-loss cooling period is never SHORTER than the
    # voluntary one (`max(5, reentry_cooldown_bars)`).
    assert via_alias.stop_cooldown_bars == 5
    assert resolve_position_lifecycle_config(
        params={"reentry_cooldown_bars": 9}
    ).stop_cooldown_bars == 9

    # `lifecycle_*` WINS over the bare live key, whichever order they appear in.
    both = resolve_position_lifecycle_config(
        params={"reentry_cooldown_bars": 9, "lifecycle_normal_cooldown_bars": 3}
    )
    assert both.normal_cooldown_bars == 3

    # ... and the CLI namespace wins over both (`run_backtest.py` exposes only
    # the `--lifecycle-*` flags, so this is the documented highest priority).
    args = _Namespace(lifecycle_normal_cooldown_bars=4)
    top = resolve_position_lifecycle_config(
        params={"reentry_cooldown_bars": 9, "lifecycle_normal_cooldown_bars": 3}, args=args
    )
    assert top.normal_cooldown_bars == 4

    # min_holding_bars <- min_hold_bars, through the LIVE resolver (so the
    # `_min_holding_bars` / `_min_hold_bars` suffix compat, L2.39, comes along).
    assert resolve_position_lifecycle_config(params={"min_hold_bars": 4}).min_holding_bars == 4
    assert resolve_position_lifecycle_config(params={"cfsb_min_hold_bars": 5}).min_holding_bars == 5
    assert resolve_position_lifecycle_config(
        params={"lifecycle_min_holding_bars": 3, "min_hold_bars": 9}
    ).min_holding_bars == 3

    # guard_latency_bars <- min_entry_bars (+ blend prefixes).
    assert resolve_position_lifecycle_config(params={"min_entry_bars": 3}).guard_latency_bars == 3
    assert resolve_position_lifecycle_config(params={"cfsb_min_entry_bars": 4}).guard_latency_bars == 4
    assert resolve_position_lifecycle_config(
        params={"lifecycle_guard_latency_bars": 1, "min_entry_bars": 3}
    ).guard_latency_bars == 1

    # inertia_threshold <- the min_weight_change family.
    assert resolve_position_lifecycle_config(
        params={"min_weight_change": 0.02}
    ).inertia_threshold == pytest.approx(0.02)
    assert resolve_position_lifecycle_config(
        params={"cfsb_min_weight_change": 0.03}
    ).inertia_threshold == pytest.approx(0.03)
    assert resolve_position_lifecycle_config(
        params={"lifecycle_inertia_threshold": 0.08, "min_weight_change": 0.02}
    ).inertia_threshold == pytest.approx(0.08)

    # inertia_relative_ratio <- cfsb_inertia_relative_ratio, ONLY when present.
    assert resolve_position_lifecycle_config(
        params={"cfsb_inertia_relative_ratio": 0.35}
    ).inertia_relative_ratio == pytest.approx(0.35)
    # A blend strategy that does NOT carry the key stays at the live 0.0 (never
    # the old 0.50 default that quietly doubled the trim hurdle).
    assert resolve_position_lifecycle_config(
        params={"cfsb_vol_model": "garman_klass", "cfsb_rebalance_freq_days": 21}
    ).inertia_relative_ratio == 0.0

    # A bare `stop_cooldown_bars` is honoured (lifecycle_* still wins over it).
    assert resolve_position_lifecycle_config(
        params={"stop_cooldown_bars": 7}
    ).stop_cooldown_bars == 7
    assert resolve_position_lifecycle_config(
        params={"stop_cooldown_bars": 7, "lifecycle_stop_cooldown_bars": 6}
    ).stop_cooldown_bars == 6


def test_forced_exits_simulator_exits_sub_band_position_and_none_is_noop():
    """`simulate_position_lifecycle(forced_exits=...)` reaches the policy per bar.

    THE SWALLOW THIS PINS (2026-11-20 audit, §16.15.16 family). The position is
    opened at 5%, the target goes to 0.0, and the exit band is 6%: `delta_w` is
    -0.05 against a 0.06 band, so the sell is never even a CANDIDATE and the
    engine keeps holding. A `forced_exits` set containing the symbol on that bar
    must release it as an explicit `0.0`; `None` must leave the frame and the
    decisions byte-identical.
    """
    from common.position_lifecycle import simulate_position_lifecycle
    from common.testing import make_ohlcv_from_closes as make_df

    dates = pd.bdate_range("2020-01-01", periods=8)
    universe = {"A": make_df([100.0] * 8, start="2020-01-01")}
    weights = pd.DataFrame(np.nan, index=dates, columns=["A"])
    weights.loc[dates[0], "A"] = 0.05      # enter at 5%
    weights.loc[dates[4], "A"] = 0.0       # ONE bar of zero target
    weights.loc[dates[5]:, "A"] = 0.05     # model re-targets the same 5%

    cfg = PositionLifecycleConfig(
        guard_latency_bars=2,                # one zero bar is not an exit
        min_holding_bars=1,
        normal_cooldown_bars=1,
        stop_cooldown_bars=1,
        inertia_threshold=0.06,              # the adaptive band that swallows -0.05
        min_entry_threshold=0.01,            # ...but a 5% entry still clears gate 4
    )

    # (1) NO forced exits: the 5% drop never clears the 6% band -> still held.
    baseline, baseline_records = simulate_position_lifecycle(universe, weights, cfg=cfg)
    book = baseline.ffill().fillna(0.0)
    assert float(book["A"].iloc[-1]) == pytest.approx(0.05), "the sub-band sell should be swallowed"

    # (2) `forced_exits=None` is a strict no-op: byte-identical frame + records.
    none_frame, none_records = simulate_position_lifecycle(
        universe, weights, cfg=cfg, forced_exits=None
    )
    pd.testing.assert_frame_equal(baseline, none_frame, check_exact=True)
    assert none_records == baseline_records

    # (3) A forced exit on bar 4 releases the position as a concrete 0.0.
    forced, forced_records = simulate_position_lifecycle(
        universe, weights, cfg=cfg, forced_exits={dates[4]: {"A"}}
    )
    assert not pd.isna(forced.loc[dates[4], "A"]), "Rule 3: an exit is a 0.0 row, never NaN"
    assert float(forced.loc[dates[4], "A"]) == 0.0
    forced_book = forced.ffill().fillna(0.0)
    baseline_book = baseline.ffill().fillna(0.0)
    assert float(forced_book["A"].iloc[4]) == 0.0
    assert float(forced_book["A"].iloc[5]) == 0.0   # stays released on the next bar
    assert float(baseline_book["A"].iloc[4]) == pytest.approx(0.05)  # the swallow
    sell = [r for r in forced_records if r["date"] == str(dates[4]) and r["symbol"] == "A"]
    assert sell and sell[0]["action"] == "SELL"

    # (4) A mapping that never names this symbol is inert.
    off_date, _ = simulate_position_lifecycle(
        universe, weights, cfg=cfg, forced_exits={dates[6]: {"ZZZ"}}
    )
    assert float(off_date.ffill().fillna(0.0)["A"].iloc[-1]) == pytest.approx(0.05)


def test_simulate_position_lifecycle_warns_once_when_cash_proxy_is_not_in_the_universe():
    """F5: a cash_proxy outside the universe is DISCLOSED, not silently inert.

    The residual-cash sleeve can only be lifecycle-exempt-but-cost-bearing if it
    is a real universe column; otherwise the appended all-NaN column carried the
    residual into a symbol the caller's ledger never saw. The accounting is
    deliberately unchanged here (see the docstring) -- only the silence is.
    """
    from common.position_lifecycle import simulate_position_lifecycle
    from common.testing import make_ohlcv_from_closes as make_df

    dates = pd.bdate_range("2020-01-01", periods=6)
    universe = {"A": make_df([100.0] * 6, start="2020-01-01")}
    weights = pd.DataFrame(np.nan, index=dates, columns=["A"])
    weights.loc[dates[0], "A"] = 0.50

    cfg = PositionLifecycleConfig(guard_latency_bars=1)

    with pytest.warns(RuntimeWarning, match="cash_proxy='BIL' is not a column"):
        simulate_position_lifecycle(universe, weights, cfg=cfg, cash_proxy="BIL")

    # A proxy the universe actually carries is silent.
    import warnings as _warnings
    with _warnings.catch_warnings():
        _warnings.simplefilter("error")
        universe_with_cash = dict(universe, BIL=make_df([1.0] * 6, start="2020-01-01"))
        weights_with_cash = weights.copy()
        weights_with_cash["BIL"] = np.nan
        simulate_position_lifecycle(universe_with_cash, weights_with_cash, cfg=cfg, cash_proxy="BIL")


# --------------------------------------------------------------------------- #
# (M4.3) `common.position_policy` adapter -- kernel engine behind
# `step_position_lifecycle` (DEFAULT ON since M4.4 D2). The gate: the kernel must
# produce the same (action, target_weight, reason, blocking_reason) decision as the
# legacy body plus the same persisted state trajectory, while
# `live_use_policy_kernel=False` still runs the legacy body BYTE FOR BYTE. Both are
# asserted here; the multi-symbol / multi-seed differential lives in
# `pipeline/tests/test_policy_parity.py`.
# --------------------------------------------------------------------------- #

from common.position_lifecycle import (  # noqa: E402  (M4.3 test-only import)
    position_policy_config_from_lifecycle,
    resolve_position_policy_config,
)
from common.position_policy import PositionPolicyConfig  # noqa: E402


def test_policy_kernel_flag_defaults_on_and_false_is_an_inert_legacy_key(monkeypatch, caplog):
    """A bare config says ON; an explicit `False` no longer selects anything (D3).

    M4.4 stage D3 deleted the legacy body, so `live_use_policy_kernel` survives
    only as a RECOGNISABLE LEGACY KEY: it is still resolved (a persisted strategy
    JSON or `account_state.json` may carry it) but it cannot route to a deleted
    path. What is pinned here:

      * the default stays True (a default that drifted would be re-introducing a
        selection nobody asked for);
      * `False` still RESOLVES to False -- dropping the key would be a silent
        schema change -- and the field is carried on the config untouched;
      * but a step with `False` runs the KERNEL and logs one loud removal warning
        naming the flag and `BASE_VERSION 2.0.0`. It does NOT raise: failing a live
        run closed over a dead key is a bigger behaviour change than the removal.
    """
    assert PositionLifecycleConfig().live_use_policy_kernel is True
    assert resolve_position_lifecycle_config().live_use_policy_kernel is True
    assert resolve_position_lifecycle_config(params={}, args=None).live_use_policy_kernel is True

    # The key is still resolvable through the dataclass field, the resolver's
    # params and its `lifecycle_*` alias -- it is inert, not deleted.
    assert PositionLifecycleConfig(live_use_policy_kernel=False).live_use_policy_kernel is False
    assert (
        resolve_position_lifecycle_config(params={"live_use_policy_kernel": False}).live_use_policy_kernel
        is False
    )
    assert (
        resolve_position_lifecycle_config(params={"lifecycle_live_use_policy_kernel": False}).live_use_policy_kernel
        is False
    )

    # ... and it selects NOTHING: the kernel runs, the decision is the kernel's,
    # and the removal is announced exactly once (the module caches the emission so
    # a backtest does not repeat it on every per-asset step).
    monkeypatch.setattr(_live_lifecycle, "_REMOVED_KERNEL_FLAG_WARNED", False)
    off_cfg = PositionLifecycleConfig(live_use_policy_kernel=False)
    state_warned = AssetLifecycleState(symbol="A")
    with caplog.at_level("WARNING", logger="common.position_lifecycle"):
        warned = step_position_lifecycle(state_warned, 0.30, 100.0, off_cfg)
    removal_warnings = [
        r for r in caplog.records if "live_use_policy_kernel=False" in r.getMessage()
    ]
    assert len(removal_warnings) == 1, [r.getMessage() for r in caplog.records]
    assert "BASE_VERSION 2.0.0" in removal_warnings[0].getMessage()

    baseline = step_position_lifecycle(AssetLifecycleState(symbol="A"), 0.30, 100.0, PositionLifecycleConfig())
    assert warned.to_dict() == baseline.to_dict()
    # Second step: no duplicate warning (per process, not per step).
    caplog.clear()
    with caplog.at_level("WARNING", logger="common.position_lifecycle"):
        step_position_lifecycle(AssetLifecycleState(symbol="A"), 0.30, 100.0, off_cfg)
    assert not [r for r in caplog.records if "live_use_policy_kernel" in r.getMessage()]

    # ... and the six M1.1 knobs default to the KERNEL's own defaults (both gates
    # OFF), so an unflagged config is semantically inert rather than "on by
    # accident through a default that drifted".
    bare, kernel = PositionLifecycleConfig(), PositionPolicyConfig()
    for f in (
        "two_day_breakdown_rule",
        "breakdown_days",
        "breakdown_vol_shrink_pct",
        "price_reentry_gate",
        "price_reentry_pct",
        "reentry_vwap_lookback",
    ):
        assert getattr(bare, f) == getattr(kernel, f), f
        assert getattr(resolve_position_lifecycle_config(), f) == getattr(kernel, f), f
    assert bare.two_day_breakdown_rule is False
    assert bare.price_reentry_gate is False


def test_resolve_position_policy_config_maps_the_live_resolution_onto_the_kernel():
    """`resolve_position_policy_config` == legacy resolver + the ONE mapping.

    The mapping is pinned field by field, including the two documented
    divergences: the rename `stop_cooldown_bars -> asset_stop_cooldown_bars` (the
    legacy field is the PER-ASSET cooldown, NOT blend_base's portfolio-level 21),
    and `min_entry_threshold=None -> entry_threshold=None` (the backtest-side
    resolver deliberately keeps `None`; the live driver's 0.05 is the driver's
    own choice and must not leak into this shared bridge).
    """
    params = {
        "lifecycle_guard_latency_bars": 3,
        "min_hold_bars": 4,
        "reentry_cooldown_bars": 6,
        "min_weight_change": 0.07,
        "cfsb_inertia_relative_ratio": 0.25,
        "lifecycle_hard_stop_loss_pct": 0.11,
        "lifecycle_atr_multiplier": 3.5,
        "lifecycle_volume_surge_multiplier": 2.5,
        "lifecycle_breadth_thrust_threshold": 0.45,
        "live_use_policy_kernel": True,
        "two_day_breakdown_rule": True,
        "breakdown_days": 3,
        "breakdown_vol_shrink_pct": 0.5,
        "price_reentry_gate": True,
        "price_reentry_pct": 0.03,
        "reentry_vwap_lookback": 10,
    }
    legacy = resolve_position_lifecycle_config(params=params)
    mapped = resolve_position_policy_config(params=params)
    assert isinstance(mapped, PositionPolicyConfig)
    assert mapped == position_policy_config_from_lifecycle(legacy)

    assert mapped.guard_latency_bars == 3
    assert mapped.min_holding_bars == 4
    assert mapped.normal_cooldown_bars == 6
    assert mapped.asset_stop_cooldown_bars == legacy.stop_cooldown_bars == 6
    assert mapped.inertia_threshold == pytest.approx(0.07)
    assert mapped.inertia_relative_ratio == pytest.approx(0.25)
    assert mapped.entry_threshold is None                 # documented divergence
    assert mapped.hard_stop_loss_pct == pytest.approx(0.11)
    assert mapped.atr_multiplier == pytest.approx(3.5)
    assert mapped.volume_surge_multiplier == pytest.approx(2.5)
    assert mapped.breadth_thrust_threshold == pytest.approx(0.45)
    # the six M1.1 knobs
    assert mapped.two_day_breakdown_rule is True
    assert mapped.breakdown_days == 3
    assert mapped.breakdown_vol_shrink_pct == pytest.approx(0.5)
    assert mapped.price_reentry_gate is True
    assert mapped.price_reentry_pct == pytest.approx(0.03)
    assert mapped.reentry_vwap_lookback == 10

    # An EXPLICIT entry threshold is carried, not discarded.
    assert resolve_position_policy_config(
        params={"lifecycle_min_entry_threshold": 0.05}
    ).entry_threshold == pytest.approx(0.05)


# --------------------------------------------------------------------------- #
# M4.4 D3: the pinned PRE-deletion legacy body (the parity reference)
# --------------------------------------------------------------------------- #
# `step_position_lifecycle` has no legacy branch any more -- D3 deleted it in
# `BASE_VERSION 2.0.0`. The parity claim that licensed the deletion must stay
# executable, so the "legacy" arm runs from a PINNED git blob: `a415450`, the
# commit before the deletion landed (a `HEAD:`-based reference would track the
# deletion and go vacuous the moment it is committed). This is the same pattern
# `common/tests/test_position_policy.py` uses for `apply_asset_inertia`.
_LEGACY_LIFECYCLE_COMMIT = "a415450"
_LEGACY_LIFECYCLE_PATH = "common/position_lifecycle.py"
_LEGACY_LIFECYCLE_MODULE = None

#: The state fields BOTH engines carry. The kernel-only additions
#: (`breakdown_streak`, `expansion_streak`, `last_exit_price`, `cold_start`,
#: `entry_price_approx`) are asserted separately -- folding them into the equality
#: would turn a documented representation difference into a permanent failure.
_SHARED_STATE_KEYS = (
    "symbol",
    "state",
    "held_bars",
    "entry_streak",
    "exit_streak",
    "cooldown_remaining",
    "entry_price",
    "peak_price",
    "current_weight",
    "broker_weight",
    "last_exit_type",
)


def _legacy_lifecycle_module():
    """Load the pre-D3 `common/position_lifecycle.py` from the pinned git blob.

    Not a skip on failure: this is a primary bit-identity gate, and a skip would
    let the differential disappear silently.
    """
    global _LEGACY_LIFECYCLE_MODULE
    if _LEGACY_LIFECYCLE_MODULE is not None:
        return _LEGACY_LIFECYCLE_MODULE

    try:
        proc = subprocess.run(
            ["git", "show", f"{_LEGACY_LIFECYCLE_COMMIT}:{_LEGACY_LIFECYCLE_PATH}"],
            cwd=_PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        pytest.fail(
            f"cannot read the pre-D3 lifecycle blob "
            f"({_LEGACY_LIFECYCLE_COMMIT}:{_LEGACY_LIFECYCLE_PATH}) from git: {exc}"
        )

    src = proc.stdout
    assert src.strip(), "git show returned an empty position_lifecycle source"
    assert "def step_position_lifecycle(" in src, (
        "the pinned lifecycle blob no longer defines `step_position_lifecycle` -- "
        "the legacy arm would be vacuous"
    )
    assert "AssetPolicy" not in src and "live_use_policy_kernel" not in src, (
        "the pinned lifecycle blob already contains the M4.3 kernel adapter -- the "
        "reference must be the PRE-deletion legacy body"
    )

    tmpdir = tempfile.mkdtemp(prefix="m4_4_d3_legacy_lifecycle_")
    module_path = os.path.join(tmpdir, "position_lifecycle_pre_d3.py")
    with open(module_path, "w", encoding="utf-8") as fh:
        fh.write(src)

    spec = importlib.util.spec_from_file_location(
        "_parity_position_lifecycle_pre_d3", module_path
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _LEGACY_LIFECYCLE_MODULE = module
    return module


_SCRIPTED_STEPS = [
    # (raw_target, price, volume, ma20_volume, breadth, atr, kwargs)
    (0.20, 100.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),          # pending entry 1/2
    (0.20, 101.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),          # confirmed -> BUY gestation
    (0.20, 102.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),          # tenure lock
    (0.20, 103.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),          # held active
    (0.18, 104.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),          # sub-inertia trim -> HOLD
    (0.10, 105.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),          # real trim -> SELL
    (0.10, 105.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {"is_market_open": False}),  # freeze
    (0.10, 88.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),           # hard stop (8%)
    (0.10, 88.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),           # cooldown blocked
    (0.10, 88.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),
    (0.10, 88.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),
    (0.10, 88.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),
    (0.10, 88.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),
    (0.10, 88.0, 1_000_000.0, 1_000_000.0, 0.50, 1.0, {}),           # cooldown expiring
    (0.30, 95.0, 3_000_000.0, 1_000_000.0, 0.70, 1.0, {}),           # volume breakout entry
    (0.30, 96.0, 1_000_000.0, 1_000_000.0, 0.70, 1.0, {"is_emergency_halt": True}),
    (0.05, 97.0, 1_000_000.0, 1_000_000.0, 0.70, 1.0, {"is_portfolio_deleverage": True}),
    (0.00, 98.0, 1_000_000.0, 1_000_000.0, 0.70, 1.0, {}),
    (0.00, 98.0, 1_000_000.0, 1_000_000.0, 0.70, 1.0, {}),
]


def _run_scripted(cfg: PositionLifecycleConfig, module=None):
    """Run `_SCRIPTED_STEPS` through ONE state; return decisions + trajectories.

    `module` is `common.position_lifecycle` by default (the LIVE kernel adapter)
    and the PINNED pre-D3 module (see `_legacy_lifecycle_module`) for the legacy
    arm of the parity gate -- the script is the same, so the two runs are directly
    comparable.

    The decision tuple deliberately INCLUDES the human-readable `reason`: the two
    engines must not merely agree on the number, they must explain it the same
    way (the ticket prints `reason` verbatim). `detail_reason` is compared on its
    `blocking_reason` key only -- the legacy body and the kernel carry different
    extra detail keys BY DESIGN (the kernel travels counters in `detail`).
    """
    module = module or _live_lifecycle
    state = module.AssetLifecycleState(symbol="600000.SH")
    decisions, states, last_exit_prices = [], [], []
    for raw_target, price, vol, ma_vol, breadth, atr, kwargs in _SCRIPTED_STEPS:
        d = module.step_position_lifecycle(
            state,
            raw_target_weight=raw_target,
            current_price=price,
            cfg=cfg,
            market="china",
            current_volume=vol,
            ma20_volume=ma_vol,
            market_breadth=breadth,
            atr=atr,
            **kwargs,
        )
        decisions.append(
            (
                d.action,
                d.target_weight,
                d.reason,
                d.state_before,
                d.state_after,
                d.fast_path_triggered,
                d.cancelled_entry_streak,
                coerce_blocking_reason(d.blocking_reason),
                coerce_blocking_reason(d.detail_reason.get("blocking_reason")),
            )
        )
        # The in-place mutation contract every caller depends on.
        assert d.state_after == state.state
        snapshot = state.to_dict()
        # `last_exit_price` is the ONE state field the two engines deliberately do
        # NOT share: it is the kernel's gate-3b anchor (written on every exit), and
        # the legacy body never maintains it because gate 3b is unreachable there.
        # It travels separately so the comparison below stays a pure equality on
        # the shared state.
        last_exit_prices.append(snapshot.pop("last_exit_price", 0.0))
        states.append({k: snapshot.get(k) for k in _SHARED_STATE_KEYS})
    return decisions, states, last_exit_prices


def test_kernel_adapter_decision_and_state_trajectory_match_the_pinned_legacy_body():
    """Live kernel vs the PINNED pre-D3 legacy body: identical decisions AND state.

    M4.4 stage D3 deleted the legacy 6-state body from `common/position_lifecycle.py`
    (`BASE_VERSION 2.0.0`), so the "OFF" arm is now executed from a pinned git blob
    -- `a415450`, the commit before the deletion -- instead of from a config flag.
    That keeps the gate that licensed the deletion executable: an OFF arm that
    silently ran the kernel would compare the kernel with itself and prove nothing.

    State is compared through the SHARED state fields after EVERY step --
    `LifecycleDecision` does not carry the counters, so a harness that only
    compared decisions would miss a `held_bars`/`cooldown_remaining` drift until it
    surfaced as a different action days later.
    """
    legacy_module = _legacy_lifecycle_module()
    off_dec, off_states, off_exit_px = _run_scripted(
        # A bare config: the legacy body has no kernel key at all (that key was
        # added WITH the adapter), so `live_use_policy_kernel` is not a concept
        # here. Pinned explicitly because this test's whole point is
        # legacy-vs-kernel.
        legacy_module.PositionLifecycleConfig(),
        module=legacy_module,
    )
    on_dec, on_states, on_exit_px = _run_scripted(PositionLifecycleConfig())

    assert len(off_dec) == len(on_dec) == len(_SCRIPTED_STEPS)
    for i, (a, b) in enumerate(zip(off_dec, on_dec)):
        assert a == b, f"step {i} diverged:\n legacy={a}\n kernel={b}"

    for i, (a, b) in enumerate(zip(off_states, on_states)):
        assert a == b, f"step {i} state diverged:\n legacy={a}\n kernel={b}"

    # Non-vacuity: the script really traverses the interesting branches, so the
    # equality above is not "both sides did nothing".
    actions = {d[0] for d in off_dec}
    assert {"BUY", "SELL", "HOLD", "HOLD_FILTERED"} <= actions, actions
    assert any(d[5] == "STOP_LOSS" for d in off_dec), "the hard-stop fast path never fired"
    assert any(d[7] == BlockingReason.COOLDOWN_BLOCKED for d in off_dec), "cooldown never blocked"
    assert any(s["state"] == PositionState.COOLDOWN.value for s in off_states)

    # ... and the documented state divergence, pinned: ONLY the kernel maintains
    # the gate-3b anchor. The legacy body must keep writing 0.0 (it never had one),
    # so this field can never be used to claim the ON path is byte-identical.
    assert all(v == 0.0 for v in off_exit_px)
    stop_idx = next(i for i, d in enumerate(off_dec) if d[5] == "STOP_LOSS")
    assert on_exit_px[stop_idx] == pytest.approx(_SCRIPTED_STEPS[stop_idx][1])
    assert all(v == 0.0 for v in on_exit_px[:stop_idx])


def test_kernel_adapter_keeps_the_in_place_mutation_contract():
    """The kernel is pure; the ADAPTER must still mutate `state` (design invariant).

    `run_live_strategy` reads `state.is_holding()`, `state.held_bars` and finally
    persists `state.to_dict()` AFTER the call. A pure-kernel adapter that forgot to
    write the snapshot back would silently freeze every live position.
    """
    state = AssetLifecycleState(symbol="600519.SH")
    cfg = PositionLifecycleConfig(guard_latency_bars=1, live_use_policy_kernel=True)
    d1 = step_position_lifecycle(state, 0.30, 100.0, cfg)
    assert d1.action == "BUY"
    assert state.state == PositionState.HELD_GESTATION
    assert state.is_holding()
    assert state.entry_price == 100.0
    assert state.current_weight == pytest.approx(0.30)

    d2 = step_position_lifecycle(state, 0.30, 101.0, cfg)
    assert state.held_bars == 1, "held_bars did not advance through the adapter"
    assert d2.state_after == state.state


def test_kernel_adapter_rejects_a_disabled_fast_path():
    """`enable_*_fast_path=False` is a HARD PRECONDITION failure (M4.4 D3).

    The kernel's stop-loss / entry fast paths are unconditional; "disabled" was a
    legacy-body toggle and that body was deleted in `BASE_VERSION 2.0.0`. Silently
    running an always-on stop for a config that asked for a disabled one would be
    the exact silent behaviour change the adapter exists to prevent, so the step
    raises -- naming the key and the version -- before touching the state.
    """
    for key in ("enable_exit_fast_path", "enable_entry_fast_path"):
        cfg = PositionLifecycleConfig(**{key: False, "min_holding_bars": 0})
        st = AssetLifecycleState(
            symbol="A", state=PositionState.HELD_ACTIVE, held_bars=10,
            entry_price=100.0, peak_price=100.0, current_weight=0.30,
        )
        before = st.to_dict()
        with pytest.raises(ValueError, match=f"{key}=False"):
            step_position_lifecycle(st, 0.30, 80.0, cfg)
        with pytest.raises(ValueError, match="BASE_VERSION 2.0.0"):
            step_position_lifecycle(st, 0.30, 80.0, cfg)
        assert st.to_dict() == before, "a rejected config must not mutate the state"

    # BOTH keys disabled is reported as one error naming both, so the operator
    # does not have to fix them one run at a time.
    cfg_both = PositionLifecycleConfig(
        enable_entry_fast_path=False, enable_exit_fast_path=False
    )
    with pytest.raises(ValueError) as excinfo:
        step_position_lifecycle(AssetLifecycleState(symbol="A"), 0.10, 100.0, cfg_both)
    assert "enable_entry_fast_path" in str(excinfo.value)
    assert "enable_exit_fast_path" in str(excinfo.value)


def test_kernel_adapter_two_day_breakdown_rule_is_a_noop_without_ma20_close():
    """`two_day_breakdown_rule=True` cannot fire through this signature.

    `step_position_lifecycle` carries no `ma20_close`, so gate 2b's structural
    break can never be evaluated and the gate degrades to a strict no-op (the
    kernel treats a missing anchor as "cannot evaluate", never as 0.0). Pinned so
    a future context-plumbing change is a deliberate decision, not a surprise.
    """
    base = PositionLifecycleConfig(live_use_policy_kernel=True)
    armed = PositionLifecycleConfig(live_use_policy_kernel=True, two_day_breakdown_rule=True)
    assert _run_scripted(base) == _run_scripted(armed)


def test_cold_start_state_fields_roundtrip_and_legacy_defaults():
    """The five M4.3 state fields survive serialization; older dicts load inert."""
    st = AssetLifecycleState(
        symbol="600519.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=3,
        breakdown_streak=2,
        expansion_streak=1,
        last_exit_price=92.5,
        cold_start=True,
        entry_price_approx=True,
        entry_price=95.0,
    )
    restored = AssetLifecycleState.from_dict(json.loads(json.dumps(st.to_dict())))
    assert restored.to_dict() == st.to_dict()
    assert restored.cold_start is True
    assert restored.entry_price_approx is True
    assert restored.breakdown_streak == 2
    assert restored.expansion_streak == 1
    assert restored.last_exit_price == pytest.approx(92.5)

    # An archived `account_state.json` written before M4.3 carries none of these
    # keys; every one must fall back to the inert value (never raise, never True).
    legacy = {
        "symbol": "A",
        "state": "HELD_ACTIVE",
        "held_bars": 4,
        "entry_streak": 0,
        "exit_streak": 0,
        "cooldown_remaining": 0,
        "entry_price": 10.0,
        "peak_price": 11.0,
        "current_weight": 0.2,
        "broker_weight": 0.2,
        "last_exit_type": None,
    }
    old = AssetLifecycleState.from_dict(legacy)
    assert old.cold_start is False
    assert old.entry_price_approx is False
    assert old.breakdown_streak == 0
    assert old.expansion_streak == 0
    assert old.last_exit_price == 0.0


def test_cold_start_lifecycle_state_zeroes_history_and_restricts_states():
    """M4.3 cold start: no persisted state -> NOTHING is fabricated.

    The legacy hydration branch invents `HELD_GESTATION` (from a broker
    holding-bar guess) and `PENDING_ENTRY` (from a model signal streak). Those
    states were never observed, so the kernel's very first step would credit
    tenure/confirmation the position did not earn. The cold-start rule instead
    zeroes every counter and restricts the state to
    {HELD_ACTIVE, COOLDOWN, FLAT}. `held_bars` is the one exception: it is broker
    fact (the account ledger), not a lifecycle counter.
    """
    from common.position_lifecycle import cold_start_lifecycle_state

    # --- held lot, WITH a recorded cost basis ------------------------------
    held = cold_start_lifecycle_state(
        "600519.SH",
        is_held=True,
        held_bars=7,
        bars_since_exit=99,
        reentry_cooldown_bars=2,
        entry_price=1500.0,
        price=1600.0,
        current_weight=0.20,
    )
    assert held.state == PositionState.HELD_ACTIVE          # never HELD_GESTATION
    assert held.held_bars == 7                              # broker fact, kept
    assert held.entry_streak == held.exit_streak == 0
    assert held.breakdown_streak == held.expansion_streak == 0
    assert held.cooldown_remaining == 0
    assert held.entry_price == pytest.approx(1500.0)
    assert held.peak_price == pytest.approx(1600.0)
    assert held.entry_price_approx is False
    assert held.cold_start is True
    assert held.last_exit_price == 0.0
    assert held.current_weight == pytest.approx(0.20)
    assert held.broker_weight == pytest.approx(0.20)

    # --- held lot, NO recorded cost basis: price is the anchor + flagged -----
    approx = cold_start_lifecycle_state(
        "600519.SH",
        is_held=True,
        held_bars=0,
        bars_since_exit=99,
        reentry_cooldown_bars=2,
        entry_price=0.0,
        price=1600.0,
        current_weight=0.20,
    )
    assert approx.entry_price == pytest.approx(1600.0)
    assert approx.entry_price_approx is True, "an approximated stop anchor must be marked"
    assert approx.peak_price == pytest.approx(1600.0)

    # --- inside the re-entry cooldown ---------------------------------------
    cooling = cold_start_lifecycle_state(
        "A", is_held=False, held_bars=0, bars_since_exit=1, reentry_cooldown_bars=4
    )
    assert cooling.state == PositionState.COOLDOWN
    assert cooling.cooldown_remaining == 3
    assert cooling.last_exit_price == 0.0, "no fabricated anchor -> gate 3b ALLOWS, never locks"

    # --- a signal streak for a FLAT symbol must NOT fabricate PENDING_ENTRY --
    flat = cold_start_lifecycle_state(
        "A", is_held=False, held_bars=0, bars_since_exit=99, reentry_cooldown_bars=2
    )
    assert flat.state == PositionState.FLAT
    assert flat.entry_streak == 0
    assert flat.entry_price == 0.0 and flat.entry_price_approx is False


def test_cold_start_state_is_never_produced_by_a_persisted_legacy_state():
    """Provenance guard: `cold_start`/`entry_price_approx` are only ever set on purpose.

    `cold_start_lifecycle_state` is the ONLY producer of `cold_start=True` (the
    legacy hydration branch that used to compete with it was deleted in M4.4 D3),
    so a state built by the dataclass default -- or hydrated from a persisted
    dict -- cannot accidentally carry `cold_start=True`, which would be a lie about
    how it was created.
    """
    default_state = AssetLifecycleState(symbol="A")
    assert default_state.cold_start is False
    assert default_state.entry_price_approx is False

    hydrated = AssetLifecycleState.from_dict({"symbol": "A", "state": "HELD_ACTIVE"})
    assert hydrated.cold_start is False
    assert hydrated.entry_price_approx is False


# --------------------------------------------------------------------------- #
# L2.63 -- gate 5 「宏观冲力爆量突破」 is fed a real `market_breadths` series
# --------------------------------------------------------------------------- #
#
# `simulate_position_lifecycle(market_breadths=...)` always existed, but NO
# backtest caller passed a value, so `breadth_val` was `None` on every bar,
# `is_breadth` was permanently False and the confluence leg
# (`is_breadth and is_vol`) could only ever fire in live trading. These tests
# drive the simulator end-to-end (no mocks of the policy kernel) with a synthetic
# 5-symbol universe: a +150% volume surge on ONE bar, breadth >= 0.60, and a
# 0.30 model target on that same bar.
#
# The volume ratio is deliberately 1.9x-2.3x -- above `volume_surge_multiplier`
# (1.5) but below the STANDALONE `is_super_volume_surge` (2.5) leg, so a BUY can
# only be the CONFLUENCE leg. A 3x-triggering surge would fire even with
# `breadth=None` and would make these tests unable to see the defect.

N_BARS = 60
SURGE_BAR = 52
_SURGE_REASON = GATE5_BREADTH_CONFLUENCE_REASON


def _gate5_universe(volume_surge_at=None, surge_volume=2500.0, n=N_BARS):
    """5 symbols, all strictly rising (breadth 1.0 from bar 49 on), Volume=1000.

    `volume_surge_at` raises ONLY that symbol's volume on `SURGE_BAR`. The
    simulator's own `ma20_volume` (`rolling(20, min_periods=1)`) then prints
    `(19 * 1000 + 2500) / 20 = 1075` -> ratio 2.33x: over the 1.5x confluence
    hurdle, under the 2.5x standalone-surge hurdle.
    """
    from common.testing import make_ohlcv_from_closes as make_df

    universe = {}
    for i in range(5):
        sym = f"S{i}"
        closes = np.linspace(100.0, 159.0, n) + i
        df = make_df(closes, start="2020-01-01")
        df["Volume"] = 1000.0
        if sym == volume_surge_at:
            df.iloc[SURGE_BAR, df.columns.get_loc("Volume")] = surge_volume
        universe[sym] = df
    return universe


def _gate5_weights(n=N_BARS):
    """One 0.30 model target on `SURGE_BAR`, NaN everywhere else (sparse contract)."""
    dates = pd.bdate_range("2020-01-01", periods=n)
    weights = pd.DataFrame(np.nan, index=dates, columns=[f"S{i}" for i in range(5)])
    weights.loc[dates[SURGE_BAR], "S0"] = 0.30
    return weights


def _gate5_cfg():
    return PositionLifecycleConfig(
        guard_latency_bars=2,       # without the fast path the entry needs 2 bars
        min_holding_bars=2,
        normal_cooldown_bars=2,
        stop_cooldown_bars=5,
        inertia_threshold=0.05,
        min_entry_threshold=None,
        volume_surge_multiplier=1.5,
        breadth_thrust_threshold=0.60,
    )


def _records_at(records, symbol, bar_index, start="2020-01-01"):
    date = str(pd.bdate_range(start, periods=N_BARS)[bar_index])
    return [r for r in records if r["symbol"] == symbol and r["date"] == date]


def test_gate5_thrust_confluence_fires_with_breadth_and_volume_surge():
    """Breadth >= 0.60 AND volume/ma20 >= 1.5 => BUY on the FIRST bar.

    Without the confluence fast path this bar can only open the 2-bar
    confirmation window (`HOLD_FILTERED` / PENDING_ENTRY), so a BUY here is
    proof the fast path ran -- not that the ladder was merely slow.
    """
    from common.indicators import lifecycle_market_breadth
    from common.position_lifecycle import simulate_position_lifecycle

    universe = _gate5_universe(volume_surge_at="S0")
    breadth = lifecycle_market_breadth(universe, cash_proxy=None)
    breadth_at_surge = float(breadth.loc[pd.bdate_range("2020-01-01", periods=N_BARS)[SURGE_BAR]])
    assert breadth_at_surge >= 0.60, "fixture precondition: breadth must clear the hurdle"

    _, records = simulate_position_lifecycle(
        universe,
        _gate5_weights(),
        cfg=_gate5_cfg(),
        market_breadths=breadth,
    )

    rows = _records_at(records, "S0", SURGE_BAR)
    assert rows, "the surge bar must have a decision record for S0"
    decision = rows[0]
    assert decision["action"] == "BUY", decision
    assert _SURGE_REASON in decision["reason"], decision["reason"]
    assert decision["target_weight"] == pytest.approx(0.30)
    # The decision carries its own evidence -- this is what makes the gate
    # auditable after the fact instead of "read the code".
    detail = decision["detail_reason"]
    assert detail["fast_path_triggered"] == GATE5_BREADTH_CONFLUENCE_FAST_PATH
    assert detail["market_breadth"] == pytest.approx(breadth_at_surge)
    assert detail["vol_ratio"] == pytest.approx(2500.0 / 1075.0)
    assert 1.5 <= detail["vol_ratio"] < 2.5, "confluence leg only, not the standalone surge"


def test_gate5_does_not_fire_without_breadth():
    """Same surge, no breadth series -- and below-threshold breadth must both be inert.

    This is the DEFECT itself: `market_breadths=None` reproduces the pre-L2.63
    behaviour, where the leg could never fire. It is asserted, not assumed, so a
    future change that starts fabricating breadth (a `fillna(0.0)`, a 0.50
    placeholder) turns this red.
    """
    from common.indicators import lifecycle_market_breadth
    from common.position_lifecycle import simulate_position_lifecycle

    universe = _gate5_universe(volume_surge_at="S0")
    weights = _gate5_weights()
    cfg = _gate5_cfg()

    # (1) `market_breadths=None` -- the pre-L2.63 state of every backtest.
    _, no_breadth = simulate_position_lifecycle(universe, weights, cfg=cfg, market_breadths=None)
    rows = _records_at(no_breadth, "S0", SURGE_BAR)
    assert rows and rows[0]["action"] == "HOLD_FILTERED"
    assert _SURGE_REASON not in rows[0]["reason"]
    assert rows[0]["state_after"] == PositionState.PENDING_ENTRY.value

    # (2) A breadth series below the 0.60 hurdle: a measurement exists, but the
    #     confluence leg must still be short-circuited.
    real = lifecycle_market_breadth(universe, cash_proxy=None)
    sub_threshold = real.where(real < 0.60, 0.30)
    assert float(sub_threshold.loc[real.index[SURGE_BAR]]) == pytest.approx(0.30)
    _, sub_breadth = simulate_position_lifecycle(
        universe, weights, cfg=cfg, market_breadths=sub_threshold
    )
    rows = _records_at(sub_breadth, "S0", SURGE_BAR)
    assert rows and rows[0]["action"] == "HOLD_FILTERED"
    assert _SURGE_REASON not in rows[0]["reason"]

    # (3) A NaN breadth series (warmup-only universe) is a STRICT NO-OP: it must
    #     produce the identical frame and identical decisions as `None`.
    all_nan = pd.Series(np.nan, index=real.index)
    nan_frame, nan_records = simulate_position_lifecycle(
        universe, weights, cfg=cfg, market_breadths=all_nan
    )
    none_frame, none_records = simulate_position_lifecycle(
        universe, weights, cfg=cfg, market_breadths=None
    )
    pd.testing.assert_frame_equal(nan_frame, none_frame, check_exact=True)
    assert nan_records == none_records


def test_resolver_threads_enable_market_breadth_and_keeps_it_out_of_the_kernel():
    """L2.63: the flag threads through the resolver exactly like its neighbours.

    `breadth_thrust_threshold` (the gate's THRESHOLD) already lived on
    `PositionLifecycleConfig`; the missing half was the DATA switch. It must
    resolve from the CLI namespace and from a strategy JSON, default to `True`
    (AGENTS Rule 11 backtest/live parity -- the live runner always supplies this
    input), and must NOT appear on `PositionPolicyConfig` -- the policy is
    unchanged, only its input used to be missing.
    """
    from common.position_lifecycle import resolve_position_policy_config

    # ON by default: a bare resolve supplies the series, like live does.
    assert resolve_position_lifecycle_config().enable_market_breadth is True
    assert resolve_position_lifecycle_config(params={}).enable_market_breadth is True
    assert (
        resolve_position_lifecycle_config(
            args=_Namespace(lifecycle_enable_market_breadth=True)
        ).enable_market_breadth
        is True
    )
    # ... and the symmetric opt-out (`--no-...` -> False) still wins.
    assert (
        resolve_position_lifecycle_config(
            args=_Namespace(lifecycle_enable_market_breadth=False)
        ).enable_market_breadth
        is False
    )
    assert (
        resolve_position_lifecycle_config(
            params={"lifecycle_enable_market_breadth": True}
        ).enable_market_breadth
        is True
    )
    # Bare (strategy-JSON) spelling is accepted too, and the prefixed key wins.
    assert (
        resolve_position_lifecycle_config(
            params={"enable_market_breadth": True}
        ).enable_market_breadth
        is True
    )
    assert (
        resolve_position_lifecycle_config(
            params={"enable_market_breadth": True, "lifecycle_enable_market_breadth": False}
        ).enable_market_breadth
        is False
    )
    # A strategy JSON can opt out on its own, without the CLI flag.
    assert (
        resolve_position_lifecycle_config(
            params={"enable_market_breadth": False}
        ).enable_market_breadth
        is False
    )

    # NOT a kernel policy field: enabling the data supply must not imply (or
    # silently acquire) a policy change.
    kernel_cfg = resolve_position_policy_config(
        params={"lifecycle_enable_market_breadth": True}
    )
    assert not hasattr(kernel_cfg, "enable_market_breadth")


def test_apply_kernel_state_clears_cost_basis_annotations_on_exit_and_peak_recovery():
    """Low #6: `_apply_kernel_state` must clear Phase B cost-basis annotations when
    a position exits (`not state.is_holding()`) and clear `peak_below_cost` once
    `peak_price >= entry_price` while still holding.
    """
    from common.position_lifecycle import _apply_kernel_state

    # 1. Held position with underwater cost basis (`peak_below_cost=True`) rallies
    #    above cost (`peak_price >= entry_price`): `peak_below_cost` clears while
    #    cost-basis provenance stays intact on the still-held position.
    st_held = AssetLifecycleState(
        symbol="600900.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=3,
        entry_price=100.0,
        peak_price=95.0,
        current_weight=0.10,
        broker_weight=0.10,
        entry_cost_basis_applied=True,
        entry_cost_basis_source="operator_fill",
        entry_cost_basis_source_date="2026-11-28",
        peak_below_cost=True,
    )
    _apply_kernel_state(
        st_held,
        {
            "state": PositionState.HELD_ACTIVE.value,
            "held_bars": 4,
            "entry_price": 100.0,
            "peak_price": 102.5,
            "current_weight": 0.10,
        },
    )
    assert st_held.is_holding()
    assert st_held.peak_below_cost is False
    assert st_held.entry_cost_basis_applied is True
    assert st_held.entry_cost_basis_source == "operator_fill"
    assert st_held.entry_cost_basis_source_date == "2026-11-28"
    assert "peak_below_cost" not in st_held.to_dict()

    # 2. Full SELL exit into COOLDOWN (or FLAT): all four Phase B annotations clear
    #    so persisted `to_dict()` does not carry stale cost-basis provenance onto a
    #    closed position.
    st_exit = AssetLifecycleState(
        symbol="600900.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=5,
        entry_price=100.0,
        peak_price=94.0,
        current_weight=0.10,
        broker_weight=0.10,
        entry_cost_basis_applied=True,
        entry_cost_basis_source="prior_state",
        entry_cost_basis_source_date="2026-11-27",
        peak_below_cost=True,
    )
    _apply_kernel_state(
        st_exit,
        {
            "state": PositionState.COOLDOWN.value,
            "held_bars": 0,
            "cooldown_remaining": 5,
            "entry_price": 0.0,
            "peak_price": 0.0,
            "current_weight": 0.0,
            "last_exit_type": "HARD_STOP",
            "last_exit_price": 91.0,
        },
    )
    assert not st_exit.is_holding()
    assert st_exit.entry_cost_basis_applied is False
    assert st_exit.entry_cost_basis_source is None
    assert st_exit.entry_cost_basis_source_date is None
    assert st_exit.peak_below_cost is False
    dumped = st_exit.to_dict()
    assert "entry_cost_basis_applied" not in dumped
    assert "entry_cost_basis_source" not in dumped
    assert "entry_cost_basis_source_date" not in dumped
    assert "peak_below_cost" not in dumped
