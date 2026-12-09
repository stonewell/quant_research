"""Unit tests for universal live strategy runner (scripts/run_live_strategy.py)."""

import importlib.util
import json
import os
import sys
import pytest
import pandas as pd

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from scripts.run_live_strategy import (
    pad_east_asian,
    resolve_lot_size,
    resolve_trade_inertia_threshold,
    resolve_min_entry_bars,
    resolve_min_holding_bars,
    resolve_holding_bars,
    resolve_exit_cooldown,
    resolve_strategy_definition,
    resolve_holdings_weights_and_shares,
    load_symbol_names,
    parse_args,
    apply_intraday_distribution_gate,
    ALLOW_DEGRADED_GATE_ENV,
    LiveGateDegradedError,
    main,
)
from scripts.live_paths import DEFAULT_STRATEGY_KEY, default_live_output_dir
from common.live_execution_timing import ticket_order_rows

# (2026-12-08, `BASE_VERSION 3.0.0`) `account_state.entry_cost_basis` is now a MANDATORY
# model input: a HELD symbol with no positive weighted fill cost refuses the ticket
# (`OperatorCostBasisRequiredError`, and the engine itself raises at the anchor bar).
# These fixtures are about unrelated execution behaviour (exit confirmation, lot
# rounding, degraded-gate refusals...), so they supply the DECISION-DAY REFERENCE CLOSE
# of the synthetic universe below -- the exact price the pre-contract engine hydrated
# `entry_price` from -- which keeps every assertion in this module bit-unchanged.
# The numbers are the `synthetic` provider's own `2024-05-10` closes (deterministic,
# offline); a fixture that needs a DIFFERENT anchor (e.g. a -8% hard-stop scenario)
# overrides the value at that fixture instead of relying on these.
_SYNTHETIC_REFERENCE_CLOSE = {
    "600000.SH": 94.3782,
    "601398.SH": 96.6017,
    "601088.SH": 85.7460,
}


def test_pad_east_asian():
    # ASCII text
    assert len(pad_east_asian("ABC", 6)) == 6
    # Chinese text (each character has display width 2)
    s = pad_east_asian("中国", 6)
    # "中国" takes 4 display width, so 2 spaces added -> string length is 4 (2 chars + 2 spaces)
    assert len(s) == 4
    assert s == "中国  "


def test_resolve_lot_size():
    assert resolve_lot_size("601872.SH") == 100
    assert resolve_lot_size("000938.SZ") == 100
    assert resolve_lot_size("AAPL") == 1
    assert resolve_lot_size("SPY") == 1
    assert resolve_lot_size("BIL") == 1
    # Override
    assert resolve_lot_size("601872.SH", override_lot=50) == 50


def test_resolve_trade_inertia_threshold():
    # Direct keys
    assert resolve_trade_inertia_threshold({"min_weight_change": 0.04}) == pytest.approx(0.04)
    assert resolve_trade_inertia_threshold({"inertia_threshold": 0.03}) == pytest.approx(0.03)

    # Strategy prefixes
    assert resolve_trade_inertia_threshold({"cfsb_min_weight_change": 0.05}) == pytest.approx(0.05)
    assert resolve_trade_inertia_threshold({"turtle_min_weight_change": 0.02}) == pytest.approx(0.02)
    assert resolve_trade_inertia_threshold({"aaa_min_weight_pct": 0.025}) == pytest.approx(0.025)
    assert resolve_trade_inertia_threshold({"wq_min_weight_change": 0.01}) == pytest.approx(0.01)

    # Fallback default
    assert resolve_trade_inertia_threshold({}, default=0.05) == pytest.approx(0.05)
    assert resolve_trade_inertia_threshold({"unrelated_param": 10}, default=0.08) == pytest.approx(0.08)


def test_resolve_strategy_definition_static_templates():
    # Equal weight
    s_def, s_key, s_desc, template = resolve_strategy_definition(strategy_arg="equal_weight")
    assert s_key == "equal_weight"
    assert template.name == "equal_weight"
    assert "rebalance_freq_days" in s_def["params"]

    # Alias: risk_parity -> hierarchical_risk_parity
    s_def, s_key, s_desc, template = resolve_strategy_definition(strategy_arg="risk_parity")
    assert s_key == "hierarchical_risk_parity"
    assert template.name == "hierarchical_risk_parity"
    assert "cov_lookback" in s_def["params"]


def test_resolve_strategy_definition_dumps_and_config():
    # chan_four_state_blend
    s_def, s_key, s_desc, template = resolve_strategy_definition(strategy_arg="chan_four_state_blend")
    assert s_key == "chan_four_state_blend"
    assert template.name == "chan_four_state_blend"
    assert "cfsb_min_weight_change" in s_def["params"]

    # turtle_breakout
    s_def, s_key, s_desc, template = resolve_strategy_definition(strategy_arg="turtle_breakout")
    assert s_key == "turtle_breakout"
    assert template.name == "turtle_breakout"
    assert "turtle_min_weight_change" in s_def["params"]


def test_resolve_strategy_definition_invalid():
    with pytest.raises(ValueError, match="Could not resolve strategy"):
        resolve_strategy_definition(strategy_arg="non_existent_crazy_strategy_xyz")


def test_parse_args_dynamic_output_dir(tmp_path):
    # Case 1: Custom output dir
    custom_dir = str(tmp_path / "custom_orders")
    args = parse_args(["--strategy", "turtle_breakout", "--output-dir", custom_dir])
    assert args.output_dir == os.path.abspath(custom_dir)
    assert args.account_state_file == os.path.join(os.path.abspath(custom_dir), "account_state.json")
    assert args.health_report_file == os.path.join(os.path.abspath(custom_dir), "stage1_health_report.json")
    assert args._strategy_key == "turtle_breakout"

    # Case 2: Default output dir binding based on strategy key
    args_default = parse_args(["--strategy", "equal_weight"])
    # Was `<repo>/docs/ruleset/equal_weight` until 2026-10-23. The default now comes
    # from the shared resolver in `scripts/live_paths.py` (the same one Stage 1's
    # `check_live_portfolio_health.py` uses), never from a literal in this script.
    expected_default_dir = default_live_output_dir("equal_weight")
    assert args_default.output_dir == expected_default_dir
    assert args_default.account_state_file == os.path.join(expected_default_dir, "account_state.json")
    assert args_default.health_report_file == os.path.join(expected_default_dir, "stage1_health_report.json")


def test_default_output_dir_is_not_under_docs():
    """Regression guard: a live run's default output must never land in `docs/`.

    Before 2026-10-23 `--output-dir` defaulted to `<repo>/docs/ruleset/<strategy_key>`.
    That tree holds the hand-authored operating manuals (`rules.md` / `rules_cn.md` /
    PDFs), yet it was also where a live run dropped its generated order tickets,
    `account_state.json` and the Stage-1 health report -- and any invocation that
    forgot `--output-dir` therefore CREATED `docs/ruleset/` by default. This asserts
    no strategy key can reintroduce that.
    """
    docs_root = os.path.join(_PROJECT_ROOT, "docs")

    for strategy_key in (DEFAULT_STRATEGY_KEY, "equal_weight", "turtle_breakout"):
        out_dir = default_live_output_dir(strategy_key)
        assert os.path.isabs(out_dir), out_dir
        # `os.path.relpath` (not `commonpath`) so a cross-drive Windows path cannot
        # raise here and masquerade as a failure of something else.
        assert os.path.relpath(os.path.abspath(out_dir), docs_root).startswith(".."), out_dir
        assert "ruleset" not in os.path.normpath(out_dir).split(os.sep), out_dir
        # ... and the CLI's own binding agrees with the resolver (no second literal).
        assert parse_args(["--strategy", strategy_key]).output_dir == out_dir


def test_default_output_dir_created_only_when_a_ticket_is_written(tmp_path, monkeypatch):
    """`parse_args` must resolve the default without materializing it on disk.

    The directory is an ordinary workspace artifact directory now, but it must still
    be created lazily -- by the single write site in `main`
    (`os.makedirs(args.output_dir, exist_ok=True)`) -- so that merely parsing the CLI
    (or a run that aborts at the market-window gate) leaves nothing behind. The
    default is redirected under `tmp_path`: no test may write into the real
    `scripts/results/live/` tree.
    """
    from scripts import run_live_strategy as rls

    live_root = tmp_path / "live"
    monkeypatch.setattr(
        rls,
        "default_live_output_dir",
        lambda strategy_key=None: os.path.join(str(live_root), strategy_key or "default"),
    )

    # 1. Parsing resolves the default and creates nothing.
    parsed = rls.parse_args(["--strategy", "equal_weight"])
    assert parsed.output_dir == os.path.join(str(live_root), "equal_weight")
    assert not os.path.exists(parsed.output_dir)

    # 2. Running to completion writes the ticket and creates it then.
    universe_file = str(tmp_path / "univ.txt")
    with open(universe_file, "w", encoding="utf-8") as f:
        f.write("600000.SH\n601398.SH\n")

    real_default_dir = default_live_output_dir(DEFAULT_STRATEGY_KEY)
    real_default_existed = os.path.exists(real_default_dir)

    order_df = rls.main([
        "--strategy", "equal_weight",
        "--universe-file", universe_file,
        "--as-of-date", "2024-05-10",
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
        "--no-cache",
    ])

    assert not order_df.empty
    assert os.path.isdir(parsed.output_dir)
    assert os.path.isfile(os.path.join(parsed.output_dir, "live_trading_ticket.csv"))
    assert os.path.isfile(os.path.join(parsed.output_dir, "live_trading_ticket.json"))
    # The run must not have touched the real (unredirected) default tree.
    assert os.path.exists(real_default_dir) == real_default_existed


def test_resolve_min_entry_bars():
    # CLI override has highest priority
    assert resolve_min_entry_bars({"cfsb_min_entry_bars": 3}, cli_override=4) == 4
    # Prefixed blend params
    assert resolve_min_entry_bars({"cfsb_min_entry_bars": 2}) == 2
    assert resolve_min_entry_bars({"cfssb_min_entry_bars": 3}) == 3
    assert resolve_min_entry_bars({"crb_min_entry_bars": 4}) == 4
    assert resolve_min_entry_bars({"blend_min_entry_bars": 2}) == 2
    assert resolve_min_entry_bars({"min_entry_bars": 3}) == 3
    # Fallback default
    assert resolve_min_entry_bars({}) == 2
    assert resolve_min_entry_bars({}, default=1) == 1


def test_resolve_min_holding_bars():
    # CLI override has highest priority
    assert resolve_min_holding_bars({"cfsb_min_holding_bars": 3}, cli_override=5) == 5
    assert resolve_min_holding_bars({"chan_fse_min_hold_bars": 5}, cli_override=3) == 3
    # Prefixed blend params and short suffix (L2.39)
    assert resolve_min_holding_bars({"cfsb_min_holding_bars": 4}) == 4
    assert resolve_min_holding_bars({"chan_fse_min_hold_bars": 5}) == 5
    assert resolve_min_holding_bars({"cfssb_min_holding_bars": 4}) == 4
    assert resolve_min_holding_bars({"crb_min_holding_bars": 4}) == 4
    assert resolve_min_holding_bars({"blend_min_holding_bars": 2}) == 2
    assert resolve_min_holding_bars({"min_holding_bars": 3}) == 3
    assert resolve_min_holding_bars({"min_hold_bars": 3}) == 3
    # Fallback default
    assert resolve_min_holding_bars({}) == 2
    assert resolve_min_holding_bars({}, default=1) == 1


def test_resolve_holding_bars_account_state():
    account_state = {"holding_bars": {"601872.SH": 1, "600941.SH": 3}}
    holdings = {"601872.SH": 700, "600941.SH": 100, "000938.SZ": 300}
    res = resolve_holding_bars(holdings, account_state=account_state, default_bars=1)
    assert res["601872.SH"] == 1
    assert res["600941.SH"] == 3
    assert res["000938.SZ"] == 1


def test_resolve_holding_bars_history_directory(tmp_path):
    # Simulate hierarchical date folders: <run_dir>/2026-10-11/ and <run_dir>/2026-10-12/
    base_dir = tmp_path / "runs" / "test_strat" / "test_univ"
    d1 = base_dir / "2026-10-11"
    d2 = base_dir / "2026-10-12"
    d1.mkdir(parents=True)
    d2.mkdir(parents=True)

    # In 2026-10-11: 601872.SH was freshly BOUGHT (cur_shares=0, tgt_shares=700)
    ticket_csv_11 = (
        "symbol,name,action,price,current_weight,target_weight,delta_weight,current_shares,target_shares,delta_shares,trade_value,trade_value_rmb\n"
        "601872.SH,招商轮船,BUY,22.0,0.0,0.08,0.08,0,700,700,15400,15400\n"
        "601288.SH,农业银行,HOLD_FILTERED,7.0,0.1,0.1,0.0,3300,3300,0,0,0\n"
    )
    with open(d1 / "live_trading_ticket.csv", "w", encoding="utf-8") as f:
        f.write(ticket_csv_11)

    holdings_12 = {"601872.SH": 700, "601288.SH": 3300}
    res = resolve_holding_bars(holdings_12, output_dir=str(d2), as_of_date="2026-10-12")

    # 601872.SH was entered on 2026-10-11, so on 2026-10-12 it has held 1 bar
    assert res["601872.SH"] == 1
    # 601288.SH was held on 2026-10-11
    assert res["601288.SH"] >= 1


def test_apply_intraday_distribution_gate_scaling():
    """Verifies that CAUTION_INTRADAY_DISTRIBUTION scales buy increments down by intraday_buy_scale
    while leaving all sell orders and holds 100% untouched.
    """
    target = pd.Series({"SYM_SELL": 0.10, "SYM_BUY": 0.20, "SYM_ADD": 0.30, "SYM_HOLD": 0.15, "BIL": 0.25})
    current = pd.Series({"SYM_SELL": 0.20, "SYM_BUY": 0.00, "SYM_ADD": 0.10, "SYM_HOLD": 0.15, "BIL": 0.55})

    # Case 1: Normal gate_code -> no scaling applied
    normal_report = {"gate_code": "NORMAL"}
    res_normal = apply_intraday_distribution_gate(target, current, cash_proxy="BIL", health_report=normal_report)
    pd.testing.assert_series_equal(res_normal, target)

    # Case 2: CAUTION_INTRADAY_DISTRIBUTION with intraday_buy_scale = 0.50 from health_report
    dist_report = {"gate_code": "CAUTION_INTRADAY_DISTRIBUTION", "intraday_buy_scale": 0.50}
    res_dist = apply_intraday_distribution_gate(target, current, cash_proxy="BIL", health_report=dist_report)

    # SYM_SELL: current 0.20 -> target 0.10 (sell order) must be 100% UNTOUCHED
    assert res_dist["SYM_SELL"] == pytest.approx(0.10)
    # SYM_BUY: current 0.00 -> target 0.20 (buy increment +0.20) scaled by 50% -> 0.00 + 0.20 * 0.5 = 0.10
    assert res_dist["SYM_BUY"] == pytest.approx(0.10)
    # SYM_ADD: current 0.10 -> target 0.30 (buy increment +0.20) scaled by 50% -> 0.10 + 0.20 * 0.5 = 0.20
    assert res_dist["SYM_ADD"] == pytest.approx(0.20)
    # SYM_HOLD: current 0.15 -> target 0.15 (no change) remains 0.15
    assert res_dist["SYM_HOLD"] == pytest.approx(0.15)
    # BIL: cash proxy remains untouched by the asset loop
    assert res_dist["BIL"] == pytest.approx(0.25)


def test_apply_intraday_distribution_gate_cash_sweep():
    """Verifies that unallocated buying weight from intraday distribution scaling
    sweeps 100% into implied cash.
    """
    cash_proxy = "BIL"
    current = pd.Series({"SYM_SELL": 0.20, "SYM_BUY": 0.00, "SYM_ADD": 0.10, "SYM_HOLD": 0.15, cash_proxy: 0.55})
    target = pd.Series({"SYM_SELL": 0.10, "SYM_BUY": 0.20, "SYM_ADD": 0.30, "SYM_HOLD": 0.15})

    # Un-gated implied cash:
    # equity_weight_sum = 0.10 + 0.20 + 0.30 + 0.15 = 0.75 -> implied cash = 0.25
    dist_report = {"gate_code": "CAUTION_INTRADAY_DISTRIBUTION", "intraday_buy_scale": 0.50}
    gated_target = apply_intraday_distribution_gate(target, current, cash_proxy=cash_proxy, health_report=dist_report)

    # Compute implied cash weight as done in Stage 2 runner:
    equity_weight_sum = sum(float(gated_target[s]) for s in gated_target.index if s != cash_proxy)
    implied_cash_weight = max(0.0, 1.0 - equity_weight_sum)
    gated_target[cash_proxy] = implied_cash_weight

    # Gated equity sum: 0.10 + 0.10 + 0.20 + 0.15 = 0.55
    assert equity_weight_sum == pytest.approx(0.55)
    # Implied cash weight must absorb the freed 0.20 weight -> 1.0 - 0.55 = 0.45
    assert gated_target[cash_proxy] == pytest.approx(0.45)
    # Total portfolio weight must sum to 1.0
    assert sum(gated_target.values) == pytest.approx(1.0)


def test_apply_intraday_distribution_gate_account_state_fallback():
    """Verifies fallback to account_state when health_report has no gate_code."""
    current = pd.Series({"A": 0.0, "BIL": 1.0})
    target = pd.Series({"A": 0.40})
    account_state = {"gate_code": "CAUTION_INTRADAY_DISTRIBUTION", "intraday_buy_scale": 0.25}

    gated = apply_intraday_distribution_gate(target, current, cash_proxy="BIL", account_state=account_state)
    # Buy increment 0.40 scaled by 0.25 -> 0.10
    assert gated["A"] == pytest.approx(0.10)


def test_health_report_file_parsing(tmp_path):
    """Verifies that health_report_file JSON path is parsed and loaded correctly."""
    report_file = tmp_path / "stage1_health_report.json"
    data = {
        "gate_code": "CAUTION_INTRADAY_DISTRIBUTION",
        "intraday_buy_scale": 0.50,
        "circuit_breaker_tier": "TIER_1_WARNING",
    }
    with open(report_file, "w", encoding="utf-8") as f:
        json.dump(data, f)

    args = parse_args(["--strategy", "equal_weight", "--health-report-file", str(report_file)])
    assert os.path.exists(args.health_report_file)
    with open(args.health_report_file, "r", encoding="utf-8") as f:
        loaded = json.load(f)
    assert loaded["gate_code"] == "CAUTION_INTRADAY_DISTRIBUTION"
    assert loaded["intraday_buy_scale"] == 0.50
    assert loaded["circuit_breaker_tier"] == "TIER_1_WARNING"


def test_resolve_exit_cooldown():
    """Verify resolve_exit_cooldown calculates elapsed trading days accurately."""
    account_state = {
        "last_exit_date": {
            "601872.SH": "2025-08-20",
            "000938.SZ": "2025-08-22",
        }
    }
    # As of 2025-08-22 (Friday)
    cooldowns = resolve_exit_cooldown(
        ["601872.SH", "000938.SZ", "NEW_SYM"],
        account_state=account_state,
        as_of_date="2025-08-22",
    )
    # 2025-08-20 -> 2025-08-22 is 2 trading days (21st, 22nd)
    assert cooldowns["601872.SH"] == 2
    # Exited on 2025-08-22 as of 2025-08-22 is 0 days elapsed
    assert cooldowns["000938.SZ"] == 0
    # Not in last_exit_date returns default 999
    assert cooldowns["NEW_SYM"] == 999


def test_parse_args_anti_whipsaw_options():
    """Verify new anti-whipsaw CLI arguments in parse_args."""
    args = parse_args([
        "--strategy", "equal_weight",
        "--start-date", "2024-01-01",
        "--entry-confirm-bars", "3",
        "--exit-confirm-bars", "3",
        "--reentry-cooldown-bars", "4",
        "--min-entry-threshold", "0.05",
        "--volume-breakout-mult", "2.0",
    ])
    assert args.start_date == "2024-01-01"
    assert args.entry_confirm_bars == 3
    assert args.exit_confirm_bars == 3
    assert args.reentry_cooldown_bars == 4
    assert args.min_entry_threshold == pytest.approx(0.05)
    assert args.volume_breakout_mult == pytest.approx(2.0)
    assert args.guard_latency_bars == 3

    # Direct --guard-latency-bars sets both entry and exit confirm bars
    args2 = parse_args([
        "--strategy", "equal_weight",
        "--guard-latency-bars", "4",
    ])
    assert args2.guard_latency_bars == 4
    assert args2.entry_confirm_bars == 4
    assert args2.exit_confirm_bars == 4


def _seed_flat_prior_archive(root):
    """Declare a FLAT prior session so the live run can resolve the peak-window start.

    (2026-12-08) The trailing-stop `peak` window starts at the CURRENT batch's first
    session, read back from the run archive (`resolve_current_batch_start_dates`); a round
    that cannot find the 0 -> positive boundary REFUSES to ticket
    (`BatchStartUndeterminedError`). These fixtures pin unrelated execution behaviour, so
    they declare the book flat on an old session: the batch visibly starts at `as_of`.

    `account_state.json` ONLY -- a `post_holdings.json` here would also be picked up by
    `resolve_holding_bars` and change the `holding_bars` these tests assert on. The gate's
    own contract, including both fail-closed cases, is pinned in
    `pipeline/tests/test_live_peak_window_batch_start.py`.
    """
    absolute = os.path.abspath(str(root))
    base = os.path.basename(absolute)
    is_date_dir = len(base) == 10 and base[4] == "-" and base[7] == "-"
    seed_dir = os.path.join(os.path.dirname(absolute) if is_date_dir else absolute, "2000-01-03")
    os.makedirs(seed_dir, exist_ok=True)
    with open(os.path.join(seed_dir, "account_state.json"), "w", encoding="utf-8") as f:
        json.dump({"as_of_date": "2000-01-03", "holdings": {}}, f)


@pytest.fixture(autouse=True)
def _flat_prior_archive(tmp_path):
    """Every live run in this module gets a readable archive (see the helper above)."""
    _seed_flat_prior_archive(tmp_path)


def test_exit_confirmation_streak_protection_and_hard_stop(tmp_path, monkeypatch):
    """Verifies that 2-day exit confirmation uniformly protects held positions (> 5% weight)
    on Day 1 (HOLD_FILTERED) and only triggers SELL on Day 2, while -8% hard stop loss
    immediately penetrates on Day 1.
    """
    from unittest.mock import patch
    from common.allocation_templates import EqualWeightAllocation
    from scripts.run_live_strategy import main

    univ_file = str(tmp_path / "univ.txt")
    with open(univ_file, "w", encoding="utf-8") as f:
        f.write("600000.SH\n601398.SH\n")

    holdings_file = str(tmp_path / "holdings.json")
    with open(holdings_file, "w", encoding="utf-8") as f:
        json.dump({"600000.SH": 1000, "601398.SH": 1700}, f)

    state_file = str(tmp_path / "account_state.json")
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({
            "holding_bars": {"600000.SH": 5, "601398.SH": 5},
            "zero_target_streak": {},
            # (`BASE_VERSION 3.0.0`) held => the operator cost is mandatory. Reference
            # close here == what the engine used to hydrate `entry_price`, so no hard
            # stop fires and the exit-confirmation assertions below are unchanged.
            "entry_cost_basis": {
                "600000.SH": _SYNTHETIC_REFERENCE_CLOSE["600000.SH"],
                "601398.SH": _SYNTHETIC_REFERENCE_CLOSE["601398.SH"],
            },
        }, f)

    cmd_args = [
        "run_live_strategy.py",
        "--strategy", "equal_weight",
        "--universe-file", univ_file,
        "--current-holdings-file", holdings_file,
        "--account-state-file", state_file,
        "--output-dir", str(tmp_path),
        "--as-of-date", "2024-05-10",
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
        "--exit-confirm-bars", "2",
    ]
    monkeypatch.setattr(sys, "argv", cmd_args)

    orig_gen = EqualWeightAllocation.generate_weights
    def mock_gen(self, universe, params):
        df = orig_gen(self, universe, params)
        df["601398.SH"] = 0.0
        return df

    # --- Day 1 Execution: zero_target_streak is 0 -> increments to 1 (< 2) ---
    with patch.object(EqualWeightAllocation, "generate_weights", mock_gen):
        main()

    # (LV2) the ticket is a versioned envelope now; `ticket_order_rows` also accepts the
    # pre-LV2 bare list, which is what every archived run still holds.
    with open(tmp_path / "live_trading_ticket.json", "r", encoding="utf-8") as f:
        tickets_d1 = ticket_order_rows(json.load(f))

    icbc_d1 = next(t for t in tickets_d1 if t["symbol"] == "601398.SH")
    assert icbc_d1["action"] == "HOLD_FILTERED"
    assert icbc_d1["target_shares"] == 1700
    assert "平仓信号进入确认期 (第 1/2 日待确认，防单日脉冲假平仓)" in icbc_d1["reason"]

    with open(state_file, "r", encoding="utf-8") as f:
        st_d1 = json.load(f)
    assert st_d1["zero_target_streak"]["601398.SH"] == 1
    assert "lifecycle_states" in st_d1
    assert st_d1["lifecycle_states"]["601398.SH"]["state"] == "PENDING_EXIT"
    assert st_d1["lifecycle_states"]["601398.SH"]["exit_streak"] == 1

    # --- Day 2 Execution: zero_target_streak is 1 -> increments to 2 (>= 2) ---
    with patch.object(EqualWeightAllocation, "generate_weights", mock_gen):
        main()

    # (LV2) the ticket is a versioned envelope now; `ticket_order_rows` also accepts the
    # pre-LV2 bare list, which is what every archived run still holds.
    with open(tmp_path / "live_trading_ticket.json", "r", encoding="utf-8") as f:
        tickets_d2 = ticket_order_rows(json.load(f))

    icbc_d2 = next(t for t in tickets_d2 if t["symbol"] == "601398.SH")
    assert icbc_d2["action"] == "SELL"
    assert icbc_d2["target_shares"] == 0
    assert icbc_d2["delta_shares"] == -1700
    assert "策略模型平仓信号持续 2 日确认生效" in icbc_d2["reason"]

    with open(state_file, "r", encoding="utf-8") as f:
        st_d2 = json.load(f)
    assert "601398.SH" not in st_d2["zero_target_streak"]
    assert "lifecycle_states" in st_d2
    assert st_d2["lifecycle_states"]["601398.SH"]["state"] == "COOLDOWN"
    assert st_d2["lifecycle_states"]["601398.SH"]["last_exit_type"] == "NORMAL"

    # --- Hard Stop Scenario: -8% loss penetrates confirmation immediately on Day 1 ---
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({
            "holding_bars": {"601398.SH": 5},
            "entry_prices": {"601398.SH": 120.0},  # Price is ~96.6 -> -19.5% loss
            # (`BASE_VERSION 3.0.0`) both ledger legs are still in the holdings file, so
            # both need an operator cost. 601398.SH's cost IS the fixture's 120.0 anchor
            # (a real operator lot bought there), so the -19.5% loss the stop must
            # penetrate is unchanged; 600000.SH keeps the reference close.
            "entry_cost_basis": {
                "600000.SH": _SYNTHETIC_REFERENCE_CLOSE["600000.SH"],
                "601398.SH": 120.0,
            },
            "zero_target_streak": {},
        }, f)

    with patch.object(EqualWeightAllocation, "generate_weights", mock_gen):
        main()

    # (LV2) the ticket is a versioned envelope now; `ticket_order_rows` also accepts the
    # pre-LV2 bare list, which is what every archived run still holds.
    with open(tmp_path / "live_trading_ticket.json", "r", encoding="utf-8") as f:
        tickets_stop = ticket_order_rows(json.load(f))

    icbc_stop = next(t for t in tickets_stop if t["symbol"] == "601398.SH")
    assert icbc_stop["action"] == "SELL"
    assert icbc_stop["target_shares"] == 0
    assert "触发个股 -8% 硬止损风控" in icbc_stop["reason"]


def test_phantom_held_position_reconciliation_when_zero_shares(tmp_path, monkeypatch):
    """Fix 2 (Part a): Verifies that if broker account has 0 shares (current_shares == 0)
    but prior account_state / UPLSM had it as HELD_ACTIVE with held_bars,
    pre-execution brokerage reconciliation resets it to FLAT (held_bars = 0)
    so it is not blocked or phantom-locked under min_holding_bars.
    """
    from scripts.run_live_strategy import main

    univ_file = str(tmp_path / "univ.txt")
    with open(univ_file, "w", encoding="utf-8") as f:
        f.write("600000.SH\n601088.SH\n")

    # Broker holdings: 601088.SH is 0 shares (physically flat)
    holdings_file = str(tmp_path / "holdings.json")
    with open(holdings_file, "w", encoding="utf-8") as f:
        json.dump({"600000.SH": 1000, "601088.SH": 0}, f)

    # Prior state had 601088.SH as HELD_ACTIVE (phantom held position)
    state_file = str(tmp_path / "account_state.json")
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({
            "holding_bars": {"600000.SH": 5, "601088.SH": 1},
            # (`BASE_VERSION 3.0.0`) only 600000.SH actually carries shares in the
            # holdings file (601088.SH is the phantom 0-share leg), so only it needs an
            # operator cost -- the reference close, i.e. the price the engine used to
            # hydrate `entry_price`.
            "entry_cost_basis": {"600000.SH": _SYNTHETIC_REFERENCE_CLOSE["600000.SH"]},
            "lifecycle_states": {
                "600000.SH": {
                    "symbol": "600000.SH",
                    "state": "HELD_ACTIVE",
                    "held_bars": 5,
                    "entry_streak": 2,
                    "exit_streak": 0,
                    "cooldown_remaining": 0,
                    "entry_price": 10.0,
                    "peak_price": 11.0,
                    "current_weight": 0.5,
                    "last_exit_type": None,
                },
                "601088.SH": {
                    "symbol": "601088.SH",
                    "state": "HELD_ACTIVE",
                    "held_bars": 1,
                    "entry_streak": 2,
                    "exit_streak": 0,
                    "cooldown_remaining": 0,
                    "entry_price": 50.0,
                    "peak_price": 52.0,
                    "current_weight": 0.1,
                    "last_exit_type": None,
                },
            },
            "zero_target_streak": {},
        }, f)

    cmd_args = [
        "run_live_strategy.py",
        "--strategy", "equal_weight",
        "--universe-file", univ_file,
        "--current-holdings-file", holdings_file,
        "--account-state-file", state_file,
        "--output-dir", str(tmp_path),
        "--as-of-date", "2024-05-10",
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
        "--min-holding-bars", "3",
    ]
    monkeypatch.setattr(sys, "argv", cmd_args)

    main()

    with open(state_file, "r", encoding="utf-8") as f:
        st = json.load(f)

    # Pre-execution reconciliation must have cleared phantom holding
    lc_601088 = st["lifecycle_states"]["601088.SH"]
    assert lc_601088["state"] != "HELD_ACTIVE"
    # And dual holding bars must not report 601088 as held
    assert "601088.SH" not in st.get("holding_bars", {})


def test_lot_rounding_zero_shares_liquidation_to_cooldown(tmp_path, monkeypatch):
    """Fix 2 (Part b & c): Verifies that when an asset is held (current_shares > 0)
    and strategy target weight is small (> 0) such that lot rounding rounds target_shares to 0,
    the position is completely liquidated and transitions to COOLDOWN with held_bars = 0,
    and all tracking dicts (holding_bars, zero_target_streak, entry_prices) are purged.
    """
    from unittest.mock import patch
    from common.allocation_templates import EqualWeightAllocation
    from scripts.run_live_strategy import main

    univ_file = str(tmp_path / "univ.txt")
    with open(univ_file, "w", encoding="utf-8") as f:
        f.write("600000.SH\n601088.SH\n")

    # Current holdings: 601088.SH has 400 shares
    holdings_file = str(tmp_path / "holdings.json")
    with open(holdings_file, "w", encoding="utf-8") as f:
        json.dump({"600000.SH": 1000, "601088.SH": 400}, f)

    state_file = str(tmp_path / "account_state.json")
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({
            "holding_bars": {"600000.SH": 5, "601088.SH": 2},
            "entry_prices": {"601088.SH": 50.0},
            # (`BASE_VERSION 3.0.0`) both legs are held, so both need an operator cost.
            # 601088.SH keeps its fixture entry price (far below the ~85.7 close, so no
            # hard stop fires and the lot-rounding liquidation below still decides);
            # 600000.SH uses the reference close.
            "entry_cost_basis": {
                "600000.SH": _SYNTHETIC_REFERENCE_CLOSE["600000.SH"],
                "601088.SH": 50.0,
            },
            "zero_target_streak": {},
        }, f)

    cmd_args = [
        "run_live_strategy.py",
        "--strategy", "equal_weight",
        "--universe-file", univ_file,
        "--current-holdings-file", holdings_file,
        "--account-state-file", state_file,
        "--output-dir", str(tmp_path),
        "--as-of-date", "2024-05-10",
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
        "--reentry-cooldown-bars", "2",
    ]
    monkeypatch.setattr(sys, "argv", cmd_args)

    orig_gen = EqualWeightAllocation.generate_weights
    def mock_gen(self, universe, params):
        df = orig_gen(self, universe, params)
        # Allocate tiny target weight 0.005 (0.5% = 500 RMB < 100 shares * price)
        df["601088.SH"] = 0.005
        return df

    with patch.object(EqualWeightAllocation, "generate_weights", mock_gen):
        main()

    # (LV2) the ticket is a versioned envelope now; `ticket_order_rows` also accepts the
    # pre-LV2 bare list, which is what every archived run still holds.
    with open(tmp_path / "live_trading_ticket.json", "r", encoding="utf-8") as f:
        tickets = ticket_order_rows(json.load(f))

    r_601088 = next(t for t in tickets if t["symbol"] == "601088.SH")
    assert r_601088["action"] == "SELL"
    assert r_601088["target_shares"] == 0
    assert r_601088["delta_shares"] == -400

    with open(state_file, "r", encoding="utf-8") as f:
        st = json.load(f)

    lc = st["lifecycle_states"]["601088.SH"]
    assert lc["state"] == "COOLDOWN"
    assert lc["held_bars"] == 0
    assert lc["current_weight"] == 0.0
    assert lc["cooldown_remaining"] == 2
    assert lc["last_exit_type"] == "NORMAL"

    assert "601088.SH" not in st.get("holding_bars", {})
    assert "601088.SH" not in st.get("entry_prices", {})
    assert "601088.SH" not in st.get("zero_target_streak", {})
    assert st["last_exit_date"]["601088.SH"] == "2024-05-10"
    assert st["exit_bars_ago"]["601088.SH"] == 0


def _degraded_gate_cmd_args(tmp_path, out_dir, account_state, monkeypatch):
    """Minimal real argv whose account_state carries a DEGRADED gate verdict.

    `main()` loads `--account-state-file` and `--health-report-file` before any order math,
    which is where the fail-closed check lives -- so the fixture only has to make the run
    reach that point (a one-symbol synthetic universe does it offline).
    """
    univ_file = str(tmp_path / "univ_degraded.txt")
    with open(univ_file, "w", encoding="utf-8") as f:
        f.write("600000.SH\n")

    holdings_file = str(tmp_path / "holdings_degraded.json")
    with open(holdings_file, "w", encoding="utf-8") as f:
        json.dump({"600000.SH": 1000}, f)

    state_file = str(out_dir / "account_state.json")
    state = {
        "as_of_date": "2024-05-10",
        "holding_bars": {"600000.SH": 5},
        "zero_target_streak": {},
        "nav_source": "form_fallback_refused",
        "nav_mtm": None,
        # (`BASE_VERSION 3.0.0`) the held leg needs an operator cost before the run may
        # reach ANY order math -- including the degraded-gate refusal this fixture pins.
        # Reference close: the anchor the engine used to hydrate from.
        "entry_cost_basis": {"600000.SH": _SYNTHETIC_REFERENCE_CLOSE["600000.SH"]},
    }
    state.update(account_state)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f)

    return [
        "run_live_strategy.py",
        "--strategy", "equal_weight",
        "--universe-file", univ_file,
        "--current-holdings-file", holdings_file,
        "--account-state-file", state_file,
        "--output-dir", str(out_dir),
        "--as-of-date", "2024-05-10",
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
    ]


def test_degraded_gate_refuses_to_issue_a_ticket(tmp_path, monkeypatch):
    """(LV11 item 6/7) An UNKNOWN breaker is NOT a passing breaker: refuse, write no ticket.

    Two archived vintages are pinned here because BOTH must refuse:

    * `circuit_breaker_tier="UNKNOWN"` -- what Stage 1 persists since LV11;
    * `circuit_breaker_tier="NORMAL"` + `tier_status="UNKNOWN"` -- every archive written
      BEFORE LV11, which is exactly the "report says UNKNOWN, JSON says NORMAL" state that
      let a degraded run order anyway. A fix that only reads the tier enum would leave the
      whole existing archive silent, so the check must consult the status fields too.
    """
    monkeypatch.delenv(ALLOW_DEGRADED_GATE_ENV, raising=False)
    for state in (
        {"circuit_breaker_tier": "UNKNOWN", "tier_status": "UNKNOWN"},
        {"circuit_breaker_tier": "NORMAL", "tier_status": "UNKNOWN"},
        {"circuit_breaker_tier": "NORMAL", "nav_gate_status": "DEGRADED_NAV_UNAVAILABLE"},
    ):
        out_dir = tmp_path / ("run_" + str(abs(hash(tuple(sorted(state.items()))))))
        out_dir.mkdir()
        cmd_args = _degraded_gate_cmd_args(tmp_path, out_dir, state, monkeypatch)
        monkeypatch.setattr(sys, "argv", cmd_args)

        with pytest.raises(LiveGateDegradedError) as excinfo:
            main()

        assert "缺失 ≠ 未触发" in str(excinfo.value)
        # No order artifacts at all -- not even an empty ticket a downstream UI might read
        # as "nothing to do today".
        assert not os.path.exists(os.path.join(str(out_dir), "live_trading_ticket.json"))
        assert not os.path.exists(os.path.join(str(out_dir), "live_trading_ticket.csv"))


def test_acknowledged_degraded_gate_proceeds_and_records_the_acknowledgement(tmp_path, monkeypatch):
    """The ONE documented escape (bootstrap): explicit operator acknowledgement, on the record.

    Stage 2 takes the ack from `LIVETRADING_ALLOW_DEGRADED_GATE`; the web layer sets it only
    when the operator checked "人工覆盖净值". Proceeding must be AUDITABLE -- the archive keeps
    the tier as UNKNOWN and marks the acknowledgement, so it can never be mistaken later for
    "the breaker was evaluated and did not trigger".
    """
    monkeypatch.setenv(ALLOW_DEGRADED_GATE_ENV, "1")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    cmd_args = _degraded_gate_cmd_args(
        tmp_path, out_dir, {"circuit_breaker_tier": "UNKNOWN", "tier_status": "UNKNOWN"}, monkeypatch
    )
    monkeypatch.setattr(sys, "argv", cmd_args)

    main()

    with open(out_dir / "summary.json", "r", encoding="utf-8") as f:
        summary = json.load(f)
    assert summary["gate_degraded_acknowledged"] is True
    assert summary["gate_degraded_ack_env"] == ALLOW_DEGRADED_GATE_ENV
    # Still no false verdict: the acknowledgement does not launder UNKNOWN into NORMAL.
    assert summary.get("run_mode")
    assert os.path.exists(out_dir / "live_trading_ticket.json")


def test_buy_resets_zero_target_streak_and_exit_streak(tmp_path, monkeypatch):
    """Fix 3: Verifies that when an asset executes BUY, dual_zero_target_streak.pop(sym, None)
    and lifecycle_states[sym]["exit_streak"] = 0 ensure no stale zero target streak persists.
    """
    from scripts.run_live_strategy import main

    univ_file = str(tmp_path / "univ.txt")
    with open(univ_file, "w", encoding="utf-8") as f:
        f.write("600000.SH\n601857.SH\n")

    holdings_file = str(tmp_path / "holdings.json")
    with open(holdings_file, "w", encoding="utf-8") as f:
        json.dump({"600000.SH": 1000, "601857.SH": 0}, f)

    state_file = str(tmp_path / "account_state.json")
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({
            "holding_bars": {"600000.SH": 5},
            # (`BASE_VERSION 3.0.0`) 601857.SH is a 0-share bookkeeping remnant, so only
            # the genuinely held 600000.SH needs an operator cost (reference close).
            "entry_cost_basis": {"600000.SH": _SYNTHETIC_REFERENCE_CLOSE["600000.SH"]},
            "zero_target_streak": {"601857.SH": 1},
            "entry_signal_streak": {"601857.SH": 1},
            "lifecycle_states": {
                "601857.SH": {
                    "symbol": "601857.SH",
                    "state": "PENDING_ENTRY",
                    "held_bars": 0,
                    "entry_streak": 1,
                    "exit_streak": 1,
                    "cooldown_remaining": 0,
                    "entry_price": 0.0,
                    "peak_price": 0.0,
                    "current_weight": 0.0,
                    "last_exit_type": None,
                }
            },
        }, f)

    cmd_args = [
        "run_live_strategy.py",
        "--strategy", "equal_weight",
        "--universe-file", univ_file,
        "--current-holdings-file", holdings_file,
        "--account-state-file", state_file,
        "--output-dir", str(tmp_path),
        "--as-of-date", "2024-05-10",
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
        "--entry-confirm-bars", "2",
    ]
    monkeypatch.setattr(sys, "argv", cmd_args)

    main()

    with open(state_file, "r", encoding="utf-8") as f:
        st = json.load(f)

    # 601857.SH should have completed entry streak (1 -> 2) -> BUY into gestation
    assert "601857.SH" not in st.get("zero_target_streak", {})
    lc = st["lifecycle_states"]["601857.SH"]
    assert lc["exit_streak"] == 0
    assert lc["state"] == "HELD_GESTATION"





