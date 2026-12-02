"""Whole-lot delivery disclosure (D2-a) and the opt-in nearest-lot BUY mode (D2-b).

FORENSIC CONTEXT (2026-11-30 live round, ~200k RMB A-share account)
-------------------------------------------------------------------
`300394.SZ` closed at `163.27`, so ONE board lot (100 shares) is 16,327 RMB = 8.14% of a
200,585.06 NAV.  The model asked for 13.81% (169.68 shares); whole-lot flooring can only
deliver 100 shares (8.14%), i.e. 5.7pp of intended exposure silently vanishes.  The
ticket's own numbers showed it -- `delivered_equity_sum = 0.47585` against
`post_lifecycle_equity_sum = 0.55006`, a 7.4pp / 14,886 RMB gap -- but no row said WHY.

WHAT IS PINNED HERE (100% offline, pure functions + plain row dicts, no data/network)
------------------------------------------------------------------------------------
1. (D2-a) `lot_rounding_disclosure` reports the lot quantum in NAV terms (0.081397 /
   8.14%) and, above the 5% threshold, the "1 lot or 2 lots" prose with the real numbers;
2. (D2-b) default BUY rounding is the pre-D2-b floor: 169.68 raw shares -> 100;
3. (D2-b) `--lot-round-nearest` turns the same request into 200, while the SELL leg keeps
   its whole-lot CEIL (30.32 -> 100, i.e. `delta_shares = -100`);
4. (D2-b) `LIVETRADING_DISABLE_LOT_ROUND_NEAREST=1` forces the floor even when the flag
   was requested;
5. (D2-b) the existing `reconcile_delivered_weight_budget` still claws back an over-buy
   that nearest rounding created, and `budget_ok` stays true.

The disclosure is ADDITIVE: no `shares` / `delta_shares` / `trade_value` /
`target_weight*` field reads it back.
"""

import os
import sys

import numpy as np
import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.run_live_strategy import (  # noqa: E402
    LOT_WEIGHT_DISCLOSURE_NOTE_THRESHOLD,
    guard_nearest_buy_lots_against_vol_ceiling,
    lot_round_nearest_enabled,
    lot_rounding_disclosure,
    reconcile_delivered_weight_budget,
    round_buy_shares_to_lot,
    round_sell_shares_to_lot,
)

#: The archived 2026-11-30 round.
NAV = 200_585.06
PRICE = 163.27
LOT = 100
RAW_SHARES = 169.68           # 13.81% of NAV at 163.27
MODEL_TARGET_WEIGHT = 0.1381
LOT_QUANTUM = 16327.0 / NAV   # 0.08139688967862313


# ---------------------------------------------------------------------------------------
# 1. (D2-a) disclosure
# ---------------------------------------------------------------------------------------
def test_disclosure_reports_lot_quantum_and_delivery_note():
    out = lot_rounding_disclosure(
        lot_size=LOT,
        price=PRICE,
        portfolio_value=NAV,
        target_weight=MODEL_TARGET_WEIGHT,
    )
    # Exact value is 16327 / 200585.06 = 0.0813969; the brief quotes 0.081393, so compare
    # at 6-dp precision rather than pinning a rounded literal.
    assert out["min_expressible_weight"] == pytest.approx(0.081393, rel=1e-3)
    assert out["min_expressible_weight"] == pytest.approx(round(LOT_QUANTUM, 6), abs=0.0)
    assert out["lot_weight_pct_nav"] == 8.14
    assert LOT_QUANTUM > LOT_WEIGHT_DISCLOSURE_NOTE_THRESHOLD

    note = out["delivery_note"]
    # "该名单手可表达权重 8.14%（模型目标 13.81%），实际只能取 8.14%(1手) 或 16.28%(2手)"
    assert "8.14" in note
    assert "16.28" in note
    assert "13.81" in note
    assert "(1手)" in note and "(2手)" in note


def test_disclosure_omits_note_below_threshold_and_without_a_target():
    # A cheap US line: 1 share x 10 / 200,585 -> 0.005% of NAV, no note.
    small = lot_rounding_disclosure(
        lot_size=1, price=10.0, portfolio_value=NAV, target_weight=0.10
    )
    assert small["min_expressible_weight"] == pytest.approx(round(10.0 / NAV, 6), abs=0.0)
    assert "delivery_note" not in small

    # A HOLD row (no intended trade) carries the quantum but no "1 lot or 2 lots" prose.
    hold = lot_rounding_disclosure(
        lot_size=LOT, price=PRICE, portfolio_value=NAV, target_weight=0.0
    )
    assert hold["lot_weight_pct_nav"] == 8.14
    assert "delivery_note" not in hold


def test_disclosure_is_inert_inputs_wise():
    # No usable price / NAV -> no keys at all (never a NaN/ZeroDivision into JSON).
    assert lot_rounding_disclosure(lot_size=LOT, price=0.0, portfolio_value=NAV, target_weight=0.1) == {}
    assert lot_rounding_disclosure(lot_size=LOT, price=PRICE, portfolio_value=0.0, target_weight=0.1) == {}


# ---------------------------------------------------------------------------------------
# 2. (D2-b) default OFF == the pre-D2-b floor
# ---------------------------------------------------------------------------------------
def test_default_buy_rounding_matches_legacy_floor():
    legacy = int(np.floor(RAW_SHARES / LOT) * LOT)  # the exact pre-D2-b expression
    assert legacy == 100
    assert round_buy_shares_to_lot(RAW_SHARES, LOT) == legacy
    assert round_buy_shares_to_lot(RAW_SHARES, LOT, nearest=False) == 100


# ---------------------------------------------------------------------------------------
# 3. (D2-b) nearest BUY, CEIL SELL
# ---------------------------------------------------------------------------------------
def test_nearest_buy_rounding_picks_the_closer_lot():
    assert round_buy_shares_to_lot(RAW_SHARES, LOT, nearest=True) == 200
    # Half-up, deterministic (banker's rounding would return 100 for 150/100).
    assert round_buy_shares_to_lot(150.0, LOT, nearest=True) == 200
    assert round_buy_shares_to_lot(149.99, LOT, nearest=True) == 100


def test_sell_leg_keeps_whole_lot_ceil():
    # 30.32 raw shares -> one whole lot sold, i.e. `delta_shares = -100`.
    assert round_sell_shares_to_lot(30.32, LOT) == 100
    assert -round_sell_shares_to_lot(30.32, LOT) == -100
    # And it is genuinely a CEIL, not a floor: 100.01 -> 200.
    assert round_sell_shares_to_lot(100.01, LOT) == 200
    # `--lot-round-nearest` has no handle on this leg.
    with pytest.raises(TypeError):
        round_sell_shares_to_lot(30.32, LOT, nearest=True)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------------------
# 4. (D2-b) env kill-switch wins over the CLI flag
# ---------------------------------------------------------------------------------------
def test_env_kill_switch_forces_floor(monkeypatch):
    monkeypatch.delenv("LIVETRADING_DISABLE_LOT_ROUND_NEAREST", raising=False)
    assert lot_round_nearest_enabled(True) is True
    assert lot_round_nearest_enabled(False) is False
    assert lot_round_nearest_enabled(None) is False

    monkeypatch.setenv("LIVETRADING_DISABLE_LOT_ROUND_NEAREST", "1")
    assert lot_round_nearest_enabled(True) is False
    # The gate only decides WHICH rounding runs; with it off the floor answer is the
    # legacy one.
    assert round_buy_shares_to_lot(
        RAW_SHARES, LOT, nearest=lot_round_nearest_enabled(True)
    ) == 100


# ---------------------------------------------------------------------------------------
# 5. (D2-b) an over-buy created by nearest rounding is still clawed back
# ---------------------------------------------------------------------------------------
def _buy_row(symbol, *, price, current, target, delta):
    return {
        "symbol": symbol,
        "action": "BUY",
        "price": price,
        "current_shares": current,
        "target_shares": target,
        "delta_shares": delta,
        "shares": abs(delta),
        "trade_value": delta * price,
        "trade_value_rmb": delta * price,
        "target_weight": target * price / 100_000.0,
        "detail_reason": {
            "lot_rounding": {
                "target_shares_raw": float(delta),
                "shares": abs(delta),
                "lot_size": 100,
            }
        },
    }


def test_nearest_overbuy_is_reconciled_and_budget_stays_ok():
    # NAV 100,000, price 100, lot 100 -> one lot = 10% of NAV.
    # `X.SZ`: raw 550 shares -> nearest 600 (60%). `Y.SZ`: raw 450 -> nearest 500 (50%).
    # Together 110%, so the existing budget pass must shave the SMALLEST delivered row.
    rows = [
        _buy_row("600000.SH", price=100.0, current=0, target=600, delta=600),
        _buy_row("000001.SZ", price=100.0, current=0, target=500, delta=500),
    ]
    summary = reconcile_delivered_weight_budget(
        rows, portfolio_value=100_000.0, cash_proxy=None
    )
    assert summary["rounding_rebalanced"] is True
    assert summary["shaved_rows"] == ["000001.SZ"]
    assert summary["budget_ok"] is True
    assert summary["equity_weight_sum"] == pytest.approx(1.0)

    # The shaved row's order fields moved by exactly one whole lot, and the lot_rounding
    # audit key follows the delivered quantity (unchanged semantics).
    shaved = rows[1]
    assert shaved["delta_shares"] == 400
    assert shaved["shares"] == 400
    assert shaved["trade_value"] == 40_000.0
    assert shaved["detail_reason"]["lot_rounding"]["shares"] == 400
    # The untouched row keeps its nearest-rounded 600.
    assert rows[0]["delta_shares"] == 600


# ---------------------------------------------------------------------------------------
# 6. Med #7: `guard_nearest_buy_lots_against_vol_ceiling`
# ---------------------------------------------------------------------------------------
def _nearest_buy_row(symbol, *, price, current, target, delta, raw_shares):
    row = _buy_row(symbol, price=price, current=current, target=target, delta=delta)
    row["detail_reason"]["lot_rounding"]["target_shares_raw"] = float(raw_shares)
    return row


def test_guard_nearest_buy_lots_clamps_rounded_up_buys_when_vol_ceiling_binds():
    """(a) Binding vol ceiling (`0.40`) breached by `--lot-round-nearest` upward rounding
    (`255 -> 300` + `160 -> 200` = `0.50` of 100k NAV) pulls rounded-up BUY lots back to
    floor (`200` + `100` = `0.30 <= 0.40`, stopping after 1 lot on `160 -> 200` once
    `0.40 <= 0.40`), setting `vol_ceiling_clamped=True`.
    """
    rows = [
        # overshoot = (300 - 255)/100 = 0.45 lots; floor = 200
        _nearest_buy_row("600000.SH", price=100.0, current=0, target=300, delta=300, raw_shares=255.0),
        # overshoot = (200 - 160)/100 = 0.40 lots; floor = 100
        _nearest_buy_row("000001.SZ", price=100.0, current=0, target=200, delta=200, raw_shares=160.0),
    ]
    out = guard_nearest_buy_lots_against_vol_ceiling(
        rows,
        capped_equity_sum=0.40,
        binding=True,
        portfolio_value=100_000.0,
    )
    assert out["applied"] is True
    # Highest overshoot (`600000.SH`, +0.45 lot) pulled back first: 300 -> 200 brings Σ eff to 0.40!
    assert out["clamped_rows"] == ["600000.SH"]
    assert out["equity_weight_sum_after"] <= 0.40 + 1e-9
    assert rows[0]["delta_shares"] == 200
    assert rows[0]["target_shares"] == 200
    assert rows[0]["shares"] == 200
    assert rows[0]["detail_reason"]["lot_rounding"]["shares"] == 200
    assert rows[0]["detail_reason"]["lot_rounding"]["vol_ceiling_clamped"] is True
    # Second row stayed at 200 since 0.20 + 0.20 == 0.40 already fits `capped_equity_sum`.
    assert rows[1]["delta_shares"] == 200
    assert "vol_ceiling_clamped" not in rows[1]["detail_reason"]["lot_rounding"]


def test_guard_nearest_buy_lots_noop_when_not_binding_and_never_shaves_floor_rows():
    """(b) Non-binding ceiling leaves rounded-up BUY rows untouched;
    (c) Floor-rounded BUY rows (`delta_shares <= floor_shares`) are never shaved even
        when Σ eff exceeds `capped_equity_sum`.
    """
    # (b) binding=False -> strict no-op
    rows_nb = [
        _nearest_buy_row("600000.SH", price=100.0, current=0, target=200, delta=200, raw_shares=160.0),
    ]
    out_nb = guard_nearest_buy_lots_against_vol_ceiling(
        rows_nb,
        capped_equity_sum=0.10,
        binding=False,
        portfolio_value=100_000.0,
    )
    assert out_nb["applied"] is False
    assert rows_nb[0]["delta_shares"] == 200

    # (c) Floor-rounded BUY (`raw_shares=240 -> delta=200 == floor_shares`) + existing holding:
    rows_floor = [
        _nearest_buy_row("600000.SH", price=100.0, current=200, target=400, delta=200, raw_shares=240.0),
    ]
    out_floor = guard_nearest_buy_lots_against_vol_ceiling(
        rows_floor,
        capped_equity_sum=0.30,
        binding=True,
        portfolio_value=100_000.0,
    )
    assert out_floor["applied"] is False
    assert rows_floor[0]["delta_shares"] == 200
    assert "vol_ceiling_clamped" not in rows_floor[0]["detail_reason"]["lot_rounding"]


def test_guard_nearest_buy_lots_zero_to_one_lot_pullback_downgrades_to_hold_filtered():
    """(d) A new entry rounded up from `0 -> 100` (`raw_shares=60.0`, `floor_shares=0`)
    that breaches `capped_equity_sum` is pulled back to `0` shares, downgraded from
    `BUY` to `HOLD_FILTERED`, and reported in `reverted_to_flat`.
    """
    rows = [
        _nearest_buy_row("300394.SZ", price=160.0, current=0, target=100, delta=100, raw_shares=60.0),
    ]
    out = guard_nearest_buy_lots_against_vol_ceiling(
        rows,
        capped_equity_sum=0.12,
        binding=True,
        portfolio_value=100_000.0,
    )
    assert out["applied"] is True
    assert out["reverted_to_flat"] == ["300394.SZ"]
    assert rows[0]["action"] == "HOLD_FILTERED"
    assert rows[0]["target_shares"] == 0
    assert rows[0]["delta_shares"] == 0
    assert rows[0]["shares"] == 0
    assert rows[0]["trade_value"] == 0.0
    assert rows[0]["detail_reason"]["lot_rounding"]["shares"] == 0
    assert rows[0]["detail_reason"]["lot_rounding"]["vol_ceiling_clamped"] is True
