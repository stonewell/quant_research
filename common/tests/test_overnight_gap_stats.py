"""Offline unit tests for `common/overnight_gap_stats.py` (Task `OG4`)."""

from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pandas as pd
import pytest

from common.overnight_gap_stats import (
    PRIMARY_STRATA,
    REPORT_STRATA,
    STATUS_ADJUDICATED,
    STATUS_UNADJUDICATED_ZERO_DELTA,
    build_legs_from_weights_and_prices,
    classify_delta_days,
    compare_close_vs_next_open_legs,
    compute_delta_days,
    compute_leg_metrics,
    compute_unfilled_weight,
    evaluate_rebalance_legs,
    exec_gap_cost,
    format_leg_probe_report,
    is_holiday_6d,
    is_long_holiday,
    limit_fill_flag,
    overnight_gap,
    summarize_legs_by_stratum,
)


class TestDeltaDaysStratification:
    """Verify `delta_days` computation and stratification (`1`, `2-3`, `>=4`, `>=6`)."""

    @pytest.mark.parametrize(
        ("delta_days", "expected_stratum", "expected_long_holiday"),
        [
            (1, "weekday", False),
            (2, "weekend", False),
            (3, "weekend", False),
            (4, "holiday", False),
            (5, "holiday", False),
            (6, "holiday", True),
            (7, "holiday", True),
            (10, "holiday", True),
        ],
    )
    def test_classify_delta_days_and_long_holiday_flags(
        self, delta_days: int, expected_stratum: str, expected_long_holiday: bool
    ) -> None:
        assert classify_delta_days(delta_days) == expected_stratum
        assert is_long_holiday(delta_days) is expected_long_holiday
        assert is_holiday_6d(delta_days) is expected_long_holiday

    def test_split_long_holiday_option(self) -> None:
        assert classify_delta_days(4, split_long_holiday=True) == "holiday"
        assert classify_delta_days(5, split_long_holiday=True) == "holiday"
        assert classify_delta_days(6, split_long_holiday=True) == "long_holiday"
        assert classify_delta_days(9, split_long_holiday=True) == "long_holiday"

    def test_compute_delta_days_across_date_representations(self) -> None:
        # Weekday: Thu -> Fri (1 day)
        assert compute_delta_days("2026-03-05", "2026-03-06") == 1
        # Weekend: Fri -> Mon (3 days)
        assert compute_delta_days(dt.date(2026, 3, 6), dt.date(2026, 3, 9)) == 3
        # Short holiday: Wed -> Mon (5 days)
        assert compute_delta_days(pd.Timestamp("2026-04-01"), pd.Timestamp("2026-04-06")) == 5
        # National Day long holiday: >= 6 days
        assert compute_delta_days("2026-09-30", "2026-10-08") == 8

    @pytest.mark.parametrize("bad_delta", [0, -1, -3, True, False, 1.5, "3"])
    def test_invalid_delta_days_rejected(self, bad_delta) -> None:
        with pytest.raises(ValueError):
            classify_delta_days(bad_delta)  # type: ignore[arg-type]

    def test_non_increasing_session_dates_rejected(self) -> None:
        with pytest.raises(ValueError, match="strictly after"):
            compute_delta_days("2026-03-06", "2026-03-06")
        with pytest.raises(ValueError, match="strictly after"):
            compute_delta_days("2026-03-09", "2026-03-06")


class TestPerLegGapAndFillMetrics:
    """Verify `gap_i`, `exec_gap_cost_i`, `limit_fill_flag(buffer)` boundaries, and `unfilled_weight`."""

    def test_exec_gap_cost_sign_conventions(self) -> None:
        # Buy (+0.15) into +2% gap-up => adverse cost +0.003
        g_up = overnight_gap(100.0, 102.0)
        assert math.isclose(g_up, 0.02, rel_tol=1e-12)
        assert math.isclose(exec_gap_cost(0.15, g_up), 0.003, rel_tol=1e-12)

        # Buy (+0.15) into -2% gap-down => price improvement -0.003
        g_dn = overnight_gap(100.0, 98.0)
        assert math.isclose(g_dn, -0.02, rel_tol=1e-12)
        assert math.isclose(exec_gap_cost(0.15, g_dn), -0.003, rel_tol=1e-12)

        # Sell (-0.20) into -3% gap-down => adverse cost +0.006
        g_dn3 = overnight_gap(100.0, 97.0)
        assert math.isclose(exec_gap_cost(-0.20, g_dn3), 0.006, rel_tol=1e-12)

        # Sell (-0.20) into +1% gap-up => price improvement -0.002
        g_up1 = overnight_gap(100.0, 101.0)
        assert math.isclose(exec_gap_cost(-0.20, g_up1), -0.002, rel_tol=1e-12)

        # Zero gap on a sell leg must canonicalize -0.0 to +0.0
        g_zero = overnight_gap(50.0, 50.0)
        c_zero = exec_gap_cost(-0.25, g_zero)
        assert math.copysign(1.0, c_zero) == 1.0

    def test_limit_fill_flag_buy_boundaries(self) -> None:
        # Buy limit = prev_close * (1 + buffer)
        # Include 100.0 * (1 + 0.003) = 100.29999999999998 IEEE-754 boundary case
        assert limit_fill_flag(0.10, 100.0, 99.5, buffer=0.003) is True
        assert limit_fill_flag(0.10, 100.0, 100.3, buffer=0.003) is True
        assert limit_fill_flag(0.10, 100.0, 100.3001, buffer=0.003) is False

        assert limit_fill_flag(0.10, 50.0, 50.10, buffer=0.002) is True
        assert limit_fill_flag(0.10, 50.0, 50.1001, buffer=0.002) is False

    def test_limit_fill_flag_sell_boundaries(self) -> None:
        # Sell limit = prev_close * (1 - buffer)
        assert limit_fill_flag(-0.10, 100.0, 100.5, buffer=0.003) is True
        assert limit_fill_flag(-0.10, 100.0, 99.7, buffer=0.003) is True
        assert limit_fill_flag(-0.10, 100.0, 99.6999, buffer=0.003) is False

        assert limit_fill_flag(-0.15, 50.0, 49.90, buffer=0.002) is True
        assert limit_fill_flag(-0.15, 50.0, 49.8999, buffer=0.002) is False

    def test_unfilled_weight_and_single_leg_bundle(self) -> None:
        # Unfilled buy leg
        leg_buy_unfilled = compute_leg_metrics(
            delta_w=0.12,
            prev_close=100.0,
            open_exec=101.0,
            buffer=0.005,
            prev_date="2026-03-06",
            exec_date="2026-03-09",
            symbol="600519.SH",
        )
        assert leg_buy_unfilled["stratum"] == "weekend"
        assert leg_buy_unfilled["delta_days"] == 3
        assert leg_buy_unfilled["long_holiday"] is False
        assert leg_buy_unfilled["holiday_6d"] is False
        assert leg_buy_unfilled["limit_fill_flag"] is False
        assert math.isclose(leg_buy_unfilled["unfilled_weight"], 0.12, rel_tol=1e-12)
        assert math.isclose(leg_buy_unfilled["exec_gap_cost"], 0.0012, rel_tol=1e-12)

        # Unfilled sell leg (negative delta_w -> positive abs unfilled_weight)
        leg_sell_unfilled = compute_leg_metrics(
            delta_w=-0.08,
            prev_close=100.0,
            open_exec=99.0,
            buffer=0.005,
            delta_days=7,
            symbol="000858.SZ",
        )
        assert leg_sell_unfilled["stratum"] == "holiday"
        assert leg_sell_unfilled["long_holiday"] is True
        assert leg_sell_unfilled["holiday_6d"] is True
        assert leg_sell_unfilled["limit_fill_flag"] is False
        assert math.isclose(leg_sell_unfilled["unfilled_weight"], 0.08, rel_tol=1e-12)

        # Filled sell leg -> unfilled_weight == 0.0
        leg_sell_filled = compute_leg_metrics(
            delta_w=-0.08,
            prev_close=100.0,
            open_exec=99.6,
            buffer=0.005,
            delta_days=1,
            symbol="000858.SZ",
        )
        assert leg_sell_filled["stratum"] == "weekday"
        assert leg_sell_filled["limit_fill_flag"] is True
        assert leg_sell_filled["unfilled_weight"] == 0.0
        assert compute_unfilled_weight(-0.08, True) == 0.0


class TestRule10DiscriminatingProbe:
    """Verify `compare_close_vs_next_open_legs` for both zero-delta and gapped arms."""

    @staticmethod
    def _build_synthetic_leg_arms():
        # 4 rebalance legs covering weekday (1d), weekend (3d), holiday (4d), long_holiday (7d)
        base_specs = [
            # Weekday buy: +0.10, +0.1% gap (fills under 0.2% buffer)
            ("AAA", "2026-03-05", "2026-03-06", 0.10, 100.0, 100.1),
            # Weekend buy: +0.20, +1.0% gap (unfilled under 0.2% buffer)
            ("BBB", "2026-03-06", "2026-03-09", 0.20, 50.0, 50.5),
            # 4-day holiday sell: -0.15, -0.5% gap (unfilled under 0.2% buffer)
            ("CCC", "2026-04-02", "2026-04-06", -0.15, 200.0, 199.0),
            # 7-day long holiday sell: -0.10, +0.4% gap (fills under 0.2% buffer)
            ("DDD", "2026-09-30", "2026-10-07", -0.10, 80.0, 80.32),
        ]
        close_legs = [
            {
                "symbol": sym,
                "prev_date": p_dt,
                "exec_date": e_dt,
                "delta_w": dw,
                "prev_close": pc,
                "open_exec": pc,  # close arm executes at prev_close
            }
            for sym, p_dt, e_dt, dw, pc, _ in base_specs
        ]
        next_open_legs = [
            {
                "symbol": sym,
                "prev_date": p_dt,
                "exec_date": e_dt,
                "delta_w": dw,
                "prev_close": pc,
                "open_exec": oe,
            }
            for sym, p_dt, e_dt, dw, pc, oe in base_specs
        ]
        return close_legs, next_open_legs

    def test_identical_arms_flagged_unadjudicated_zero_delta(self) -> None:
        close_legs, _ = self._build_synthetic_leg_arms()
        # Simulate a broken A/B harness that accidentally fed close fills to both arms
        probe = compare_close_vs_next_open_legs(
            close_legs=close_legs,
            next_open_legs=list(close_legs),
            buffer=0.002,
            close_sharpe=1.42,
            next_open_sharpe=1.42,
        )

        assert probe["status"] == STATUS_UNADJUDICATED_ZERO_DELTA
        assert probe["adjudicated"] is False
        assert probe["bitwise_identical"] is True
        assert probe["secondary_global_sharpe"]["usable_for_verdict"] is False
        assert "UNADJUDICATED_ZERO_DELTA" in probe["report_text"]
        assert "ZERO discriminating power" in probe["report_text"]

        for key in REPORT_STRATA:
            diff = probe["arm_diff"][key]
            assert diff["leg_count"] == 0
            assert diff["sum_exec_gap_cost"] == 0.0
            assert diff["mean_exec_gap_cost"] == 0.0
            assert diff["unfilled_weight"] == 0.0
            if diff["fill_rate"] is not None:
                assert diff["fill_rate"] == 0.0

    def test_empty_arms_flagged_unadjudicated_zero_delta(self) -> None:
        probe = compare_close_vs_next_open_legs([], [], buffer=0.002)
        assert probe["status"] == STATUS_UNADJUDICATED_ZERO_DELTA
        assert probe["adjudicated"] is False
        assert probe["bitwise_identical"] is True
        assert probe["strata"]["all"]["close"]["leg_count"] == 0
        assert probe["strata"]["all"]["next_open"]["fill_rate"] is None

    def test_gapped_arms_adjudicated_with_exact_stratum_diffs_and_report_ordering(self) -> None:
        close_legs, next_open_legs = self._build_synthetic_leg_arms()
        probe = compare_close_vs_next_open_legs(
            close_legs=close_legs,
            next_open_legs=next_open_legs,
            buffer=0.002,
            close_sharpe=1.55,
            next_open_sharpe=1.41,
        )

        assert probe["status"] == STATUS_ADJUDICATED
        assert probe["adjudicated"] is True
        assert probe["bitwise_identical"] is False
        assert probe["secondary_global_sharpe"]["usable_for_verdict"] is True

        # Verify Rule 10 ordering: isolated leg probe appears strictly BEFORE global Sharpe
        keys = list(probe.keys())
        assert keys.index("isolated_leg_probe") < keys.index("secondary_global_sharpe")
        assert keys.index("strata") < keys.index("secondary_global_sharpe")
        report_txt = format_leg_probe_report(probe)
        sec1_pos = report_txt.index("Section 1: Isolated Rebalance Leg Probe")
        sec2_pos = report_txt.index("Section 2: Secondary Global Sharpe Sanity Check")
        assert sec1_pos < sec2_pos

        # Stratum counts: weekday=1, weekend=1, holiday=2 (of which long_holiday=1), all=4
        s = probe["strata"]
        assert s["weekday"]["next_open"]["leg_count"] == 1
        assert s["weekend"]["next_open"]["leg_count"] == 1
        assert s["holiday"]["next_open"]["leg_count"] == 2
        assert s["long_holiday"]["next_open"]["leg_count"] == 1
        assert s["holiday_6d"]["next_open"]["leg_count"] == 1
        assert s["all"]["next_open"]["leg_count"] == 4
        assert (
            sum(s[k]["next_open"]["leg_count"] for k in PRIMARY_STRATA)
            == s["all"]["next_open"]["leg_count"]
        )

        # Close arm has 0 gap cost, 100% fill rate, 0 unfilled weight everywhere
        assert s["all"]["close"]["sum_exec_gap_cost"] == 0.0
        assert s["all"]["close"]["fill_rate"] == 1.0
        assert s["all"]["close"]["unfilled_weight"] == 0.0

        # Next-open arm exact math:
        # AAA: +0.10 * (+0.001) = +0.0001 (filled)
        # BBB: +0.20 * (+0.01)  = +0.0020 (unfilled, wt 0.20)
        # CCC: -0.15 * (-0.005) = +0.00075 (unfilled, wt 0.15)
        # DDD: -0.10 * (+0.004) = -0.0004 (filled)
        # Total sum_exec_gap_cost = 0.00245, fill_rate = 2/4 = 0.5, unfilled_weight = 0.35
        all_open = s["all"]["next_open"]
        all_diff = s["all"]["diff"]
        assert math.isclose(all_open["sum_exec_gap_cost"], 0.00245, rel_tol=1e-12)
        assert math.isclose(all_open["mean_exec_gap_cost"], 0.00245 / 4.0, rel_tol=1e-12)
        assert math.isclose(all_open["fill_rate"], 0.5, rel_tol=1e-12)
        assert math.isclose(all_open["unfilled_weight"], 0.35, rel_tol=1e-12)

        assert math.isclose(all_diff["sum_exec_gap_cost"], 0.00245, rel_tol=1e-12)
        assert math.isclose(all_diff["fill_rate"], -0.5, rel_tol=1e-12)
        assert math.isclose(all_diff["unfilled_weight"], 0.35, rel_tol=1e-12)
        assert math.isclose(probe["secondary_global_sharpe"]["sharpe_diff"], -0.14, rel_tol=1e-12)

    def test_weight_and_price_series_mode_with_sparse_weights_contract(self) -> None:
        # Sessions spanning weekday (Thu->Fri, 1d), weekend (Fri->Mon, 3d), long holiday (Mon->next Tue, 8d)
        idx = pd.to_datetime(["2026-03-05", "2026-03-06", "2026-03-09", "2026-03-17"])
        closes = pd.DataFrame(
            {"SYM_A": [100.0, 100.0, 100.0, 100.0], "SYM_B": [50.0, 50.0, 50.0, 50.0]},
            index=idx,
        )
        opens_gapped = pd.DataFrame(
            {"SYM_A": [100.0, 101.0, 100.5, 99.0], "SYM_B": [50.0, 50.0, 51.0, 49.5]},
            index=idx,
        )
        # Rule 3 sparse weights:
        # - Row 0 (Thu): rebalance into SYM_A=0.5, SYM_B=0.0
        # - Row 1 (Fri): non-rebalance (all NaN) -> must emit NO leg!
        # - Row 2 (Mon): rebalance SYM_A=0.0 (explicit exit!), SYM_B=0.4 (entry)
        # - Row 3 (next Tue): non-rebalance
        sparse_w = pd.DataFrame(
            {
                "SYM_A": [0.5, np.nan, 0.0, np.nan],
                "SYM_B": [0.0, np.nan, 0.4, np.nan],
            },
            index=idx,
        )

        # 1) Zero-gap opens (opens[t+1] == closes[t]) -> UNADJUDICATED_ZERO_DELTA
        probe_zero = compare_close_vs_next_open_legs(
            sparse_weights=sparse_w,
            closes=closes,
            opens=closes.copy(),
            buffer=0.002,
        )
        assert probe_zero["status"] == STATUS_UNADJUDICATED_ZERO_DELTA
        assert probe_zero["adjudicated"] is False

        # 2) Gapped opens -> ADJUDICATED
        probe_gap = compare_close_vs_next_open_legs(
            sparse_weights=sparse_w,
            closes=closes,
            opens=opens_gapped,
            buffer=0.005,
        )
        assert probe_gap["status"] == STATUS_ADJUDICATED
        assert probe_gap["adjudicated"] is True
        # Row 0 (Thu->Fri, 1d weekday): SYM_A +0.5 at Fri open 101 vs Thu close 100 (+1% gap)
        # Row 2 (Mon->next Tue, 8d long holiday): SYM_A -0.5 at 99 (-1% gap), SYM_B +0.4 at 49.5 (-1% gap)
        assert probe_gap["strata"]["weekday"]["next_open"]["leg_count"] == 1
        assert probe_gap["strata"]["weekend"]["next_open"]["leg_count"] == 0
        assert probe_gap["strata"]["holiday"]["next_open"]["leg_count"] == 2
        assert probe_gap["strata"]["long_holiday"]["next_open"]["leg_count"] == 2
        assert probe_gap["strata"]["all"]["next_open"]["leg_count"] == 3

        # Verify evaluate_rebalance_legs & summarize_legs_by_stratum roundtrip
        legs_df = build_legs_from_weights_and_prices(
            sparse_w, closes, opens_gapped, arm="next_open", buffer=0.005
        )
        summary = summarize_legs_by_stratum(evaluate_rebalance_legs(legs_df, buffer=0.005))
        assert summary["all"]["leg_count"] == 3
