"""(`CD1` forensics) `caller_book` blend stop -> live re-entry cooldown parity.

WHY THIS FILE EXISTS
--------------------
`docs/development_plan.md` `CD1`: on the live path a stop that the blend engine decides
on `risk_book_source="caller_book"` reaches the lifecycle/policy kernel as a
`request_semantics="VETO"` + `veto_reason="caller_book_stop"` zero request. BEFORE the
fix, the kernel's gate 6 (exit confirmation) read `ctx.request_semantics` but never
`ctx.veto_reason`, and when the exit confirmed it unconditionally wrote

    st.cooldown_remaining = cfg.normal_cooldown_bars   # live default 2
    st.last_exit_type     = ExitType.NORMAL.value

(`common/position_policy.py`, gate 6). The backtest reference for the SAME stop is
`asset_cooldown_until[s] = t + asset_stop_cooldown_bars` (5) written beside the stop
verdict (`pipeline/research/blend/blend_base.py:1746`), which blocks `t+1..t+4` and
admits `t+5`. Direction of the deviation was: live 3 bars LOOSER -- it re-admitted the
name early, under a *normal* exit label instead of a *stop* one.

THE FIX (landed): gate 6 keys on `veto_reason == "caller_book_stop"` and writes
`cfg.asset_stop_cooldown_bars` + `ExitType.HARD_STOP` for that one reason only; every
other VETO reason keeps `normal_cooldown_bars` + `NORMAL`.

WHAT THIS FILE IS
-----------------
The acceptance spec for CD1. Every test here must pass AFTER the fix.

  * `test_caller_book_stop_should_cool_stop_cooldown_bars` -- the TARGET (AGENTS Rule 11
    backtest/live parity).
  * `test_live_stop_cools_stop_cooldown_not_normal_bars` -- was the recorded pin of the
    defect (2 / `NORMAL` / re-entry bar 2); INVERTED by the fix so a regression back to
    the defect value fails loudly.
  * `test_backtest_and_caller_book_cooldown_parity` -- the same requirement stated
    numerically as blocked-bar sets.
  * two `caller_book` contract guards (missing `cost` -> fail closed; empty book legal).

COUNTER SEMANTICS (pinned so the arithmetic is not re-derived by hand)
----------------------------------------------------------------------
`common/position_policy.py` gate 3: `cooldown_remaining -= 1` *then* block while `> 0`.
So a cooldown of `n` blocks `n-1` bars and admits re-entry on bar `n`, counted from the
exit bar. The backtest (`blend_base.py:1746` + the gate at `:2376`) writes
`asset_cooldown_until = t + 5` and blocks while `t < asset_cooldown_until`, i.e. it
blocks `{1,2,3,4}` and admits bar `5` -- the SAME convention, so the two arms are
directly comparable. `_drive_kernel` reports every offset from the bar the kernel
actually emitted `SELL` on.

HONEST SCOPE OF THE PROBE (Rule 10, discriminating power)
--------------------------------------------------------
The kernel is fed `_KERNEL_PRICE = 95.0` (a 5% loss against `entry_price=100`), which is
*above* the kernel's own `hard_stop_loss_pct=0.08` fast path. That is deliberate: the
caller-book stop is judged by the BLEND (on the caller's real `cost`/`peak`), and the
question under test is what cooldown gate 6 assigns to that exit. A kernel price of 90.0
trips gate 2's OWN hard stop first and yields 5 bars *from a different site*, which would
make the probe non-discriminating; `_control_bar_at_90` records that control arm (no
assertion, see `common/position_policy.py:1173` / `:1148-1167`) so the scope of the
defect is stated rather than hidden.

This also fixes the defect's population precisely: with `blend_stop_mode="fixed_pct"`
and `state.entry_price == live_book[sym]["cost"]`, the blend's `0.92` trigger
(`blend_base.py:200-202`) and the kernel's `-0.08` trigger fire on the SAME bar, so gate 2
covers it and live already cools 5. The divergence lives in `atr_trailing` (the
`StrategyConfig` default, `config.py:821`): the blend's stop is
`max(entry*0.92, peak - clip(mult*med/s_vol, 3.5, 7.5)*atr)` off the CALLER's `peak`
(`blend_base.py:167-184`) while the kernel's is `state.peak_price - 4.5*atr` with no
`0.92` floor (`position_policy.py:1148-1167`) -- the blend can fire on a bar the kernel
does not, and on that bar gate 6 is the only exit site, i.e. exactly the arm measured
below.

100% offline (AGENTS Rule 1): synthetic OHLCV only, no network, no real market data.
"""

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import numpy as np
import pandas as pd
import pytest

from common.position_lifecycle import (
    AssetLifecycleState,
    PositionLifecycleConfig,
    position_policy_config_from_lifecycle,
    step_position_lifecycle,
)
from common.position_policy import BlockingReason, PositionState
from common.testing import make_ohlcv_from_closes
from pipeline.research.blend.blend_base import BaseBlendAllocationStrategy
from pipeline.research_strategy.rs.config import StrategyConfig

_SYM = "600519.SH"
_N_DAYS = 40
_WEIGHT = 0.30
_STOP_COOLDOWN = 5
_NORMAL_COOLDOWN = 2
_KERNEL_PRICE = 95.0
#: The decision-bar close the blend sees: 90 < 100 * 0.92 -> `caller_book` stop.
_DECISION_CLOSE = 90.0

#: Module-level evidence store. Every test writes here so a failure message (and a
#: `-q` run of a sibling test) can quote the SAME recorded rows verbatim.
_EVIDENCE: dict = {}

# ---------------------------------------------------------------------------
# Fixture 1: a real `caller_book` stop out of the blend engine
# ---------------------------------------------------------------------------


def _dates(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2021-01-04", periods=n)


def _universe(decision_close: float = _DECISION_CLOSE) -> dict:
    """Four names, flat at 100 except the subject's DECISION bar at `decision_close`."""
    subject = np.full(_N_DAYS, 100.0)
    subject[-1] = float(decision_close)
    steady = np.full(_N_DAYS, 100.0)
    universe = {
        _SYM: make_ohlcv_from_closes(subject),
        "600000.SH": make_ohlcv_from_closes(steady),
        "601857.SH": make_ohlcv_from_closes(steady),
        "BIL": make_ohlcv_from_closes(steady),
    }
    idx = _dates(_N_DAYS)
    for df in universe.values():
        df.index = idx
    return universe


class _ConstantWeightSub:
    """Emits `_WEIGHT` on the subject, 0.0 elsewhere, on every bar."""

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(0.0, index=idx, columns=list(universe.keys()))
        out.loc[:, _SYM] = _WEIGHT
        return out


class _SingleNameBlend(BaseBlendAllocationStrategy):
    """Minimal blend: one sleeve at 1.0, one sub-strategy at a constant 0.30."""

    def __init__(self, config=None):
        super().__init__(name="cd1_caller_book_stop", param_prefix="blend", config=config)

    def get_sub_strategies(self, universe, params=None):
        return {"single": _ConstantWeightSub()}

    def get_sub_strategy_weights(self, params=None):
        return {"single": 1.0}


def _make_cfg() -> StrategyConfig:
    cfg = StrategyConfig(cash_proxy="BIL")
    cfg.blend_stop_mode = "fixed_pct"
    cfg.blend_enable_vol_targeting = False
    cfg.blend_enable_cyq_quality_gate = False
    cfg.blend_enable_structural_regime = False
    cfg.blend_min_entry_bars = 2
    cfg.blend_min_holding_bars = 2
    cfg.blend_min_weight_change = 0.05
    cfg.blend_max_single_position = 0.20
    cfg.blend_bull_max_single_position = 0.20
    cfg.blend_dynamic_cash_deployment = True
    cfg.blend_preemptive_thrust_deployment = False
    cfg.blend_weighting_mode = "static"
    # THE VALUE UNDER TEST on the backtest side: `blend_base.py:1213` resolves this and
    # `:1746` writes `asset_cooldown_until[s] = t + 5`. NOT 10_000 (the fixture value in
    # `test_blend_caller_book_confirmations.py`, which exists to observe other paths).
    cfg.blend_asset_stop_cooldown_bars = _STOP_COOLDOWN
    return cfg


def _run_caller_book_stop(live_book: dict):
    """Drive a real `caller_book` stop; return (strategy, sparse frame, decision date)."""
    universe = _universe()
    strat = _SingleNameBlend(config=_make_cfg())
    sparse = strat.generate_weights(
        universe,
        {"risk_book_source": "caller_book", "live_book": live_book},
    )
    return strat, sparse, universe[_SYM].index[-1]


# ---------------------------------------------------------------------------
# Fixture 2: the live kernel, fed the `caller_book_stop` zero request
# ---------------------------------------------------------------------------


def _kernel_lifecycle_config() -> PositionLifecycleConfig:
    """The deployed live defaults for the two cooldowns (`run_live_strategy:8663-8668`).

    `normal_cooldown_bars=2` (the model-signal / exit-confirmation cooldown) and
    `stop_cooldown_bars=max(5, ...)=5` (the per-asset post-stop cooldown). Built through
    the public fields rather than the CLI, so the mapping stays the one the adapter uses.
    """
    return PositionLifecycleConfig(
        guard_latency_bars=2,
        min_holding_bars=2,
        normal_cooldown_bars=_NORMAL_COOLDOWN,
        stop_cooldown_bars=_STOP_COOLDOWN,
    )


def _held_state() -> AssetLifecycleState:
    return AssetLifecycleState(
        symbol=_SYM,
        state=PositionState.HELD_ACTIVE,
        held_bars=5,  # >= min_holding_bars=2 -> `can_sell` is True
        entry_price=100.0,
        peak_price=100.0,
        current_weight=_WEIGHT,
    )


def _drive_kernel(request_meta, price: float = _KERNEL_PRICE, n_bars: int = 12) -> dict:
    """Feed `raw_target_weight=0.0` (+ `request_meta`) bar by bar; record everything.

    Returns a dict with:
      rows             -- one dict per bar: cooldown_remaining / last_exit_type / state
                          / action / blocked, in call order;
      exit_bar         -- first bar the kernel emitted `SELL` on (`None` if never);
      exit_cooldown    -- `state.cooldown_remaining` RIGHT AFTER that SELL;
      exit_type        -- `state.last_exit_type` right after that SELL;
      blocked_offsets  -- bar offsets (from the exit bar) the kernel answered
                          `COOLDOWN_BLOCKED` on;
      reentry_offset   -- first offset after the exit bar that is NOT blocked
                          (= gate 3 no longer refuses the name), `None` if none.
    """
    cfg = _kernel_lifecycle_config()
    # The mapping the live adapter and this probe must agree on (asserted, not assumed).
    mapped = position_policy_config_from_lifecycle(cfg)
    assert mapped.normal_cooldown_bars == _NORMAL_COOLDOWN
    assert mapped.asset_stop_cooldown_bars == _STOP_COOLDOWN

    state = _held_state()
    rows = []
    exit_bar = None
    exit_cooldown = None
    exit_type = None
    blocked_offsets = set()
    reentry_offset = None

    for bar in range(n_bars):
        decision = step_position_lifecycle(
            state,
            0.0,
            price,
            cfg,
            market="china",
            request_meta=request_meta,
        )
        blocked = (
            decision.action == "COOLDOWN_BLOCKED"
            or decision.blocking_reason == BlockingReason.COOLDOWN_BLOCKED
        )
        if exit_bar is None and decision.action == "SELL":
            exit_bar = bar
            exit_cooldown = int(state.cooldown_remaining)
            exit_type = state.last_exit_type
        elif exit_bar is not None and bar > exit_bar:
            offset = bar - exit_bar
            if blocked:
                blocked_offsets.add(offset)
            elif reentry_offset is None:
                reentry_offset = offset
        rows.append(
            {
                "bar": bar,
                "action": decision.action,
                "blocked": blocked,
                "target_weight": float(decision.target_weight),
                "state": getattr(state.state, "value", str(state.state)),
                "cooldown_remaining": int(state.cooldown_remaining),
                "last_exit_type": state.last_exit_type,
            }
        )

    result = {
        "price": float(price),
        "exit_bar": exit_bar,
        "exit_cooldown": exit_cooldown,
        "exit_type": exit_type,
        "blocked_offsets": sorted(blocked_offsets),
        "reentry_offset": reentry_offset,
        "rows": rows,
        "mapped_policy_config": {
            "normal_cooldown_bars": int(mapped.normal_cooldown_bars),
            "asset_stop_cooldown_bars": int(mapped.asset_stop_cooldown_bars),
        },
    }
    _EVIDENCE.setdefault("kernel_arms", {})[f"{price:g}"] = result
    return result


# ---------------------------------------------------------------------------
# Reporting helpers -- the recorded rows are the artifact, so render them verbatim
# ---------------------------------------------------------------------------


def _rows_text(arm: dict) -> str:
    lines = [
        f"kernel price={arm['price']:g}  exit_bar={arm['exit_bar']}  "
        f"exit_cooldown={arm['exit_cooldown']}  last_exit_type={arm['exit_type']!r}  "
        f"blocked_offsets={arm['blocked_offsets']}  reentry_offset={arm['reentry_offset']}"
    ]
    for row in arm["rows"]:
        lines.append(
            "  bar {bar:>2}  action={action:<16} blocked={blocked!s:<5} "
            "state={state:<14} cooldown_remaining={cooldown_remaining} "
            "last_exit_type={last_exit_type!r}".format(**row)
        )
    return "\n".join(lines)


def _backtest_reference(stop_bar: int = 0, cooldown_bars: int = _STOP_COOLDOWN):
    """The backtest blocked-bar set, mirroring `blend_base.py:1746` + the `:2376` gate.

    `asset_cooldown_until[s] = t + asset_stop_cooldown_bars` and the enforcement loop
    zeroes while `t < asset_cooldown_until[s]`. Offsets are reported from the stop bar so
    the two arms are comparable bar-for-bar.
    """
    cooldown_until = stop_bar + cooldown_bars
    horizon = cooldown_until + cooldown_bars  # comfortably past the expiry
    blocked = {b - stop_bar for b in range(stop_bar + 1, horizon) if b < cooldown_until}
    reentry = next(b - stop_bar for b in range(stop_bar + 1, horizon) if b >= cooldown_until)
    return blocked, reentry, cooldown_bars


def _control_bar_at_90() -> dict:
    """SCOPE CONTROL (no assertion): the same loop fed the decision close 90.0.

    At 90.0 the kernel's OWN `hard_stop_loss_pct` fast path (gate 2) fires first and
    writes `asset_stop_cooldown_bars` -- so a bar where BOTH the blend's caller-book stop
    and the kernel's own stop trigger is *not* the CD1 population. Recorded so the scope
    of the defect is stated, not hidden.
    """
    return _drive_kernel(_captured_request_meta(), price=_DECISION_CLOSE)


def _captured_request_meta() -> dict:
    """The `_last_request_meta` entry the blend published on the decision bar (cached)."""
    if "request_meta" not in _EVIDENCE:
        strat, _sparse, decision_date = _run_caller_book_stop(
            {_SYM: {"cost": 100.0, "peak": 100.0}}
        )
        meta_by_sym = strat._last_request_meta.get(decision_date) or {}
        _EVIDENCE["request_meta"] = dict(meta_by_sym.get(_SYM) or {})
        _EVIDENCE["request_meta_raw"] = meta_by_sym.get(_SYM)
        _EVIDENCE["decision_date"] = decision_date
    return _EVIDENCE["request_meta"]


# ---------------------------------------------------------------------------
# 1. `caller_book` contract guards (these two pass today)
# ---------------------------------------------------------------------------


def test_live_book_missing_cost_fails_closed_naming_the_symbol():
    """A held name with no `cost` aborts the round -- no reference-price fallback."""
    with pytest.raises((ValueError, KeyError), match=r"600519"):
        _run_caller_book_stop({_SYM: {"peak": 100.0}})


def test_empty_live_book_is_legal_and_starts_no_cooldown():
    """`live_book == {}` means "no position": no anchor demand, no stop, no cooldown."""
    strat, sparse, decision_date = _run_caller_book_stop({})
    dense = sparse.ffill().fillna(0.0)
    assert float(dense[_SYM].iloc[-1]) > 1e-12, "fixture error: the flat book lost the name"
    semantics = [
        meta.get("request_semantics")
        for by_sym in (strat._last_request_meta or {}).values()
        for meta in by_sym.values()
    ]
    assert "VETO" not in semantics, (
        "an empty live_book must not publish a veto: got "
        f"{strat._last_request_meta.get(decision_date)!r}"
    )

    # And with no request at all the kernel never enters a cooldown.
    cfg = _kernel_lifecycle_config()
    state = AssetLifecycleState(symbol=_SYM, state=PositionState.FLAT)
    for _ in range(6):
        decision = step_position_lifecycle(state, 0.0, 100.0, cfg, market="china")
        assert decision.action != "COOLDOWN_BLOCKED"
        assert int(state.cooldown_remaining) == 0


# ---------------------------------------------------------------------------
# 2. the blend's decision bar: the stop is real and the meta is exactly what the
#    live runner forwards into `request_meta=`
# ---------------------------------------------------------------------------


def test_decision_bar_stop_publishes_caller_book_stop_meta():
    strat, sparse, decision_date = _run_caller_book_stop(
        {_SYM: {"cost": 100.0, "peak": 100.0}}
    )
    dense = sparse.ffill().fillna(0.0)
    assert float(dense[_SYM].iloc[-1]) == 0.0, (
        "fixture error: close 90 vs cost 100 must breach the 0.92 stop on the decision bar"
    )
    meta = strat._last_request_meta.get(decision_date, {}).get(_SYM)
    assert meta is not None, (
        "the blend published no `_last_request_meta` for the stopping name; "
        f"published: {strat._last_request_meta!r}"
    )
    assert meta == {
        "request_semantics": "VETO",
        "pre_gate_weight": pytest.approx(_WEIGHT),
        "veto_reason": "caller_book_stop",
    }, f"decision-bar request meta drifted: {meta!r}"
    _EVIDENCE["request_meta"] = dict(meta)


# ---------------------------------------------------------------------------
# 3. TARGET: the live cooldown must equal the backtest 5-bar reference
# ---------------------------------------------------------------------------


def test_caller_book_stop_should_cool_stop_cooldown_bars():
    """AGENTS Rule 11: a live `caller_book_stop` must cool `asset_stop_cooldown_bars`."""
    meta = _captured_request_meta()
    arm = _drive_kernel(meta)
    rows_text = _rows_text(arm)

    assert arm["exit_bar"] is not None, (
        "the kernel never confirmed the exit; recorded rows:\n" + rows_text
    )
    assert arm["exit_cooldown"] == _STOP_COOLDOWN, (
        f"CD1 (TARGET, backtest/live parity): a `caller_book_stop` request must set "
        f"cooldown_remaining={_STOP_COOLDOWN} (the backtest's "
        f"`asset_stop_cooldown_bars`), got {arm['exit_cooldown']} "
        f"(`normal_cooldown_bars={_NORMAL_COOLDOWN}`).\n"
        f"request_meta fed to the kernel: {meta!r}\n"
        f"recorded rows:\n{rows_text}"
    )
    assert arm["reentry_offset"] == _STOP_COOLDOWN, (
        f"CD1 (TARGET): re-entry must be admitted on bar {_STOP_COOLDOWN} after the exit "
        f"(backtest: `asset_cooldown_until = t + {_STOP_COOLDOWN}` blocks "
        f"t+1..t+{_STOP_COOLDOWN - 1}), got bar {arm['reentry_offset']}.\n"
        f"recorded rows:\n{rows_text}"
    )
    assert arm["exit_type"] not in (None, "NORMAL"), (
        f"CD1 (TARGET): a stop exits under a stop label, not {arm['exit_type']!r} "
        f"(`common/position_policy.py:1482` writes `NORMAL` unconditionally).\n"
        f"recorded rows:\n{rows_text}"
    )
    _EVIDENCE["target_arm"] = arm


# ---------------------------------------------------------------------------
# 4. the fix, stated positively: the stop cools the STOP cooldown, never the
#    normal one (this test used to pin the defect's 2 / NORMAL / bar 2)
# ---------------------------------------------------------------------------


def test_live_stop_cools_stop_cooldown_not_normal_bars():
    """PINS THE FIX (was `test_current_live_stop_cools_only_normal_bars`).

    Before CD1 this test pinned the defect: `cooldown_remaining == 2`,
    `last_exit_type == "NORMAL"`, re-entry on bar 2. It is INVERTED, not deleted,
    so a regression that quietly restores the 2-bar/-NORMAL behaviour fails on the
    recorded numbers rather than passing under a renamed no-op.
    """
    meta = _captured_request_meta()
    arm = _drive_kernel(meta)
    rows_text = _rows_text(arm)

    assert arm["exit_cooldown"] == _STOP_COOLDOWN, (
        f"CD1: expected the stop cooldown `asset_stop_cooldown_bars={_STOP_COOLDOWN}`, "
        f"got {arm['exit_cooldown']}.\nrecorded rows:\n{rows_text}"
    )
    assert arm["exit_cooldown"] != _NORMAL_COOLDOWN, (
        f"CD1 regression: the live stop cools the NORMAL cooldown "
        f"({_NORMAL_COOLDOWN}) again.\nrecorded rows:\n{rows_text}"
    )
    assert arm["exit_type"] == "HARD_STOP", (
        f"CD1: expected a stop label, got {arm['exit_type']!r}.\n"
        f"recorded rows:\n{rows_text}"
    )
    assert arm["reentry_offset"] == _STOP_COOLDOWN, (
        f"CD1: expected re-entry on bar {_STOP_COOLDOWN}, got "
        f"{arm['reentry_offset']}.\nrecorded rows:\n{rows_text}"
    )
    control = _control_bar_at_90()
    _EVIDENCE["recorded_arm"] = arm
    _EVIDENCE["control_arm_90"] = control


# ---------------------------------------------------------------------------
# 5. PARITY, stated numerically as blocked-bar sets
# ---------------------------------------------------------------------------


def test_backtest_and_caller_book_cooldown_parity():
    """The two arms must match BAR FOR BAR: same blocked offsets, same re-entry bar.

    Backtest arm: `asset_stop_cooldown_bars = 5` -> `asset_cooldown_until = t+5` ->
    blocked `{1,2,3,4}`, admitted `5`.
    Live arm: whatever gate 6 wrote for the `caller_book_stop` request (after CD1:
    the same `{1,2,3,4}` / bar 5; before CD1 it was `{1}` / bar 2, i.e. 3 bars looser).
    """
    meta = _captured_request_meta()
    arm = _drive_kernel(meta)
    bt_blocked, bt_reentry, bt_cool = _backtest_reference()
    live_blocked = set(arm["blocked_offsets"])
    live_reentry = arm["reentry_offset"]

    assert live_blocked == bt_blocked and live_reentry == bt_reentry, (
        "CD1 PARITY (backtest vs live `caller_book` stop), offsets from the exit bar:\n"
        f"  backtest (asset_stop_cooldown_bars={bt_cool}): blocked={sorted(bt_blocked)} "
        f"re-entry=bar {bt_reentry}\n"
        f"  live (gate 6, request_meta={meta!r}): blocked={sorted(live_blocked)} "
        f"re-entry=bar {live_reentry}\n"
        f"  live is {len(bt_blocked) - len(live_blocked)} bars LOOSER "
        f"(re-enters {bt_reentry - (live_reentry or 0)} bars early)\n"
        f"recorded rows:\n{_rows_text(arm)}"
    )

