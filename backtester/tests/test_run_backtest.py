import ast
import datetime
import inspect
import json
import os
import sys
import textwrap
import warnings
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

# Add backtester to path
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
for _group in ("pipeline", "ml"):
    _group_dir = os.path.join(_PROJECT_ROOT, _group)
    if _group_dir not in sys.path:
        sys.path.insert(0, _group_dir)

import common.cli_utils
from common.data import BaseDataProvider, register_provider
from common.strategy_spec import get_template, load_strategy_file
from common.testing import make_ohlcv_from_closes as make_df
import backtester.run_backtest
from backtester.run_backtest import (
    _align_universe,
    _compute_standard_comparison,
    _merge_baseline_folds,
    _resolve_baseline_params,
    _resolve_master_calendar,
    _run_baseline,
    _slice_universe_for_range,
    build_arg_parser,
    main,
    run_standard,
    run_walkforward,
)


def test_backtester_cannot_enrich_5m_for_blend_strategies():
    """(2026-11-17 owner ruling) The backtester can no longer load or enrich 5m data.

    Track-T is a refuted negative result (`docs/reports/china/ablation_intraday_5m_report.md`:
    M1 identical to the M0 baseline, M2/M3/M4 degrade Sharpe 0.210 -> 0.135, ERS
    `UNTRUSTED`), so the six blend 5m FEATURE switches and their read sites were deleted.
    `main()` therefore has no `has_track_t` branch left: `track_t_flags` (which also carried
    the now-removed `intraday_cutoff_time` fallback this test used to pin) is gone, and no
    code path calls `load_intraday_5m_universe` / `enrich_universe_with_intraday_features`.

    This is a DELIBERATE replacement for the old
    `test_intraday_cutoff_default_is_the_full_session`, which pinned a `cutoff_str` assignment
    that no longer exists. It asserts an ABSENCE, so it fails if anyone wires 5m enrichment
    back into the research path.

    re-break: add an `if has_track_t:` branch (or any 5m enrichment call) to `main` and this
    test fails naming the symbol.
    """
    src = textwrap.dedent(inspect.getsource(backtester.run_backtest.main))
    # `ast.unparse` DROPS comments on purpose: the retirement note above names the removed
    # symbols, and documentation is allowed to; only executable code is checked.
    code = ast.unparse(ast.parse(src))
    # Note (2026-11-22, W1.3 / MS23): opt-in `--enable-intraday-5m` (default False) may load raw
    # 5m bars transiently into `intraday_5m_universe` for 5m-aware strategies (e.g. MS7), without
    # enriching daily bars or touching any blend strategy. Track-T blend 5m enrichment remains
    # strictly forbidden (`track_t_flags`, `has_track_t`, `enrich_universe_with_intraday_features`).
    for forbidden in (
        "track_t_flags",
        "has_track_t",
        "enrich_universe_with_intraday_features",
    ):
        assert forbidden not in code, (
            f"`{forbidden}` reappeared in backtester.run_backtest.main -- the Track-T 5m "
            "switches were retired on 2026-11-17 and the research path must not enrich daily bars"
        )

    # ... and the module-level default the live runners share is still the full session.
    from common.intraday_features import IntradayFeatureConfig, _parse_time_cutoff

    assert _parse_time_cutoff(IntradayFeatureConfig().cutoff_time) is None


def test_align_universe():
    idx1 = pd.bdate_range("2020-01-01", periods=10)
    idx2 = pd.bdate_range("2020-01-05", periods=10)

    universe = {
        "A": pd.DataFrame({"Close": np.ones(10)}, index=idx1),
        "B": pd.DataFrame({"Close": np.ones(10)}, index=idx2),
    }

    aligned = _align_universe(universe)

    # Should be the intersection
    expected_idx = idx1.intersection(idx2)
    assert len(aligned["A"]) == len(expected_idx)
    assert len(aligned["B"]) == len(expected_idx)
    assert (aligned["A"].index == expected_idx).all()


def test_align_universe_warns_and_names_limiting_symbol():
    # "A" has a much shorter history than "B" -- the intersection must shrink to A's range,
    # and a warning must name "A" as the limiter (not just silently trim).
    idx_long = pd.bdate_range("2020-01-01", periods=300)
    idx_short = pd.bdate_range("2020-01-01", periods=100)

    universe = {
        "A": pd.DataFrame({"Close": np.ones(100)}, index=idx_short),
        "B": pd.DataFrame({"Close": np.ones(300)}, index=idx_long),
    }

    with pytest.warns(UserWarning, match=r"limiting the whole walk-forward range: \['A'\]"):
        aligned = _align_universe(universe)

    assert len(aligned["A"]) == 100
    assert len(aligned["B"]) == 100


def test_align_universe_no_warning_within_tolerance():
    # A one-day gap (e.g. a single missing bar) is well within the 7-day tolerance and must
    # NOT trigger the "limiting symbol" warning.
    idx1 = pd.bdate_range("2020-01-01", periods=100)
    idx2 = idx1[:-1]  # one bar shorter

    universe = {
        "A": pd.DataFrame({"Close": np.ones(len(idx2))}, index=idx2),
        "B": pd.DataFrame({"Close": np.ones(len(idx1))}, index=idx1),
    }

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _align_universe(universe)  # must not raise/warn


def test_align_universe_warns_and_names_late_listed_symbol():
    # "A" was listed late (starts 100 days after "B") -- the intersection must shrink
    # to A's start date, and a warning must name "A" as trimming the start date.
    idx_early = pd.bdate_range("2020-01-01", periods=300)
    idx_late = pd.bdate_range("2020-06-01", periods=200)

    universe = {
        "A": pd.DataFrame({"Close": np.ones(len(idx_late))}, index=idx_late),
        "B": pd.DataFrame({"Close": np.ones(len(idx_early))}, index=idx_early),
    }

    with pytest.warns(UserWarning, match=r"trimming the start date for the whole universe: \['A'\]"):
        aligned = _align_universe(universe)

    expected_len = len(idx_late.intersection(idx_early))
    assert len(aligned["A"]) == expected_len
    assert len(aligned["B"]) == expected_len



def test_data_dir_uses_shared_data_dir():
    # Regression test: DATA_DIR used to be a per-project default_data_dir(__file__)
    # (this project's own default_data_dir was removed in the shared OHLCV cache
    # consolidation); it must now resolve to the single, workspace-wide cache
    # directory shared by every project.
    assert backtester.run_backtest.DATA_DIR == common.cli_utils.shared_data_dir()



def test_arg_parser_min_shares_default_and_override():
    args = build_arg_parser().parse_args(["--strategy-file", "strategy.json"])
    assert args.min_shares == 1

    args = build_arg_parser().parse_args(["--strategy-file", "strategy.json", "--min-shares", "100"])
    assert args.min_shares == 100


def test_arg_parser_strategy_params_default_and_override():
    args = build_arg_parser().parse_args(["--strategy-file", "strategy.json"])
    assert args.strategy_params is None

    args = build_arg_parser().parse_args([
        "--strategy-file", "strategy.json",
        "--strategy-params", '{"blend_weighting_mode": "regime_adaptive"}'
    ])
    assert args.strategy_params == '{"blend_weighting_mode": "regime_adaptive"}'


def test_arg_parser_execution_price_default_and_override():
    """(B3.1) `--execution-price` defaults to `next_open` and accepts the next_* modes.

    `next_open` is the only supported fill convention since `close` (the pre-B3.1
    signal-day fill) was RETIRED on 2026-12-08, so the default is also the mode
    every existing result is comparable with.
    """
    args = build_arg_parser().parse_args(["--strategy-file", "strategy.json"])
    assert args.execution_price == "next_open"

    for mode in ("next_open", "next_vwap", "intraday_twap"):
        args = build_arg_parser().parse_args(
            ["--strategy-file", "strategy.json", "--execution-price", mode]
        )
        assert args.execution_price == mode

    with pytest.raises(SystemExit):
        build_arg_parser().parse_args(["--strategy-file", "strategy.json", "--execution-price", "twap"])
    # `close` is retired: the CLI refuses it outright rather than silently
    # falling back to `next_open`.
    with pytest.raises(SystemExit):
        build_arg_parser().parse_args(
            ["--strategy-file", "strategy.json", "--execution-price", "close"]
        )


def test_execution_price_is_threaded_into_both_backtest_modes(monkeypatch):
    """`--execution-price` must reach `run_allocation_backtest` in BOTH modes.

    A parse-only test would not catch the value being dropped on the floor
    between the CLI and the engine -- so this spies on the engine itself, from
    `run_standard` AND from the walkforward fold evaluator, and also pins that a
    legacy programmatic `args` object without the attribute still gets
    `next_open` (the CLI default).
    """
    seen = []
    real = backtester.run_backtest.run_allocation_backtest

    def spy(universe, target_weights, **kwargs):
        seen.append(kwargs.get("execution_price", "<<MISSING>>"))
        return real(universe, target_weights, **kwargs)

    monkeypatch.setattr(backtester.run_backtest, "run_allocation_backtest", spy)

    idx = pd.bdate_range("2020-01-01", periods=120)
    universe = {"A": make_df(np.linspace(100, 140, 120), start="2020-01-01")}
    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 10}

    run_standard(universe, template, params, MockArgs(execution_price="next_open"))
    assert seen and all(v == "next_open" for v in seen)

    seen.clear()
    folds = run_walkforward(
        universe, template, params,
        MockArgs(execution_price="next_open", window_years=0.4, step_years=0.2),
    )
    assert folds, "fixture must produce at least one fold"
    assert seen and all(v == "next_open" for v in seen), seen

    # A legacy caller (no attribute on its args namespace) gets the default.
    seen.clear()
    run_standard(universe, template, params, MockArgs())
    assert seen == ["next_open"]


class MockArgs:
    def __init__(self, **kwargs):
        self.initial_capital = 100_000.0
        self.commission_pct = 0.0
        self.slippage_pct = 0.0
        self.min_shares = 1
        self.window_years = 0.1
        self.step_years = 0.05
        for k, v in kwargs.items():
            setattr(self, k, v)


def test_run_standard():
    idx = pd.bdate_range("2020-01-01", periods=100)
    universe = {
        "A": make_df(np.linspace(100, 200, 100), start="2020-01-01"),
        "B": make_df(np.linspace(100, 50, 100), start="2020-01-01"),
    }

    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 10}
    args = MockArgs()

    result = run_standard(universe, template, params, args)

    assert "sharpe_ratio" in result
    assert "cagr" in result
    assert "max_drawdown" in result
    assert "calmar_ratio" in result
    assert "win_rate" in result
    assert "profit_factor" in result
    assert "equity_curve" in result
    assert not result["equity_curve"].empty


def test_run_standard_max_drawdown_is_a_positive_magnitude():
    # Regression test: run_allocation_backtest used to report max_drawdown as
    # a NEGATIVE number while common/metrics.py's max_drawdown() (used
    # elsewhere in this workspace, and previously ALSO recomputed inline
    # here) reports the same real-world quantity as POSITIVE -- so the same
    # backtest run could print "-18.00%" from one code path and "18.0%" from
    # another. A synthetic price path with a known, exact drawdown pins the
    # convention: it must come back positive and match the known magnitude.
    idx = pd.bdate_range("2020-01-01", periods=5)
    # Equal-weight, single asset A: up 25%, then down 20% (back to start),
    # then flat -- a textbook 20% drawdown from the day-2 peak.
    closes_a = [100.0, 125.0, 100.0, 100.0, 100.0]
    universe = {"A": make_df(closes_a, start="2020-01-01")}

    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 100}  # single allocation on day 0, never rebalanced again
    # Lifecycle OFF: this test pins the DRAWDOWN SIGN convention on a known path,
    # and the lifecycle's entry-confirmation gate would delay the entry past the
    # peak, leaving no drawdown to measure at all.
    args = MockArgs(enable_position_lifecycle=False)

    result = run_standard(universe, template, params, args)

    assert result["max_drawdown"] > 0
    np.testing.assert_allclose(result["max_drawdown"], 0.20, atol=1e-9)


def test_run_walkforward():
    # 1 year of data
    idx = pd.bdate_range("2020-01-01", periods=252)
    universe = {
        "A": make_df(np.linspace(100, 200, 252), start="2020-01-01"),
        "B": make_df(np.linspace(100, 50, 252), start="2020-01-01"),
    }

    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 10}
    # 0.5 year window, 0.25 year step
    args = MockArgs(window_years=0.5, step_years=0.25)

    folds = run_walkforward(universe, template, params, args)

    # Total 1 year. Window 0.5. Step 0.25.
    # Folds:
    # 0.0 to 0.5
    # 0.25 to 0.75
    # 0.5 to 1.0
    assert len(folds) == 3

    for fold in folds:
        assert "start_date" in fold
        assert "end_date" in fold
        assert "sharpe_ratio" in fold
        assert "max_drawdown" in fold
        assert "total_turnover" in fold
        assert "total_rebalances" in fold


def test_run_walkforward_raises_on_non_positive_step_years():
    # Regression test: step_bars = int(round(args.step_years * 252)) used to
    # be unvalidated, so a zero/negative --step-years never advanced
    # start_idx past the loop's termination condition, hanging the process
    # forever and growing `folds` unboundedly. Must raise promptly instead of
    # looping -- if this test doesn't raise, it will hang.
    idx = pd.bdate_range("2020-01-01", periods=252)
    universe = {
        "A": make_df(np.linspace(100, 200, 252), start="2020-01-01"),
    }
    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 10}
    args = MockArgs(window_years=0.5, step_years=0.0)

    with pytest.raises(ValueError, match="step-years"):
        run_walkforward(universe, template, params, args)


def test_run_walkforward_raises_on_non_positive_window_years():
    # Regression test: the old guard `if window_bars >= n_bars: raise ...`
    # never caught window_bars <= 0 (always false for non-positive vs
    # positive n_bars), so end_idx <= start_idx and
    # any_df.index[end_idx - 1] could silently wrap via negative indexing to
    # an unrelated date instead of raising a clean error.
    idx = pd.bdate_range("2020-01-01", periods=252)
    universe = {
        "A": make_df(np.linspace(100, 200, 252), start="2020-01-01"),
    }
    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 10}
    args = MockArgs(window_years=0.0, step_years=0.25)

    with pytest.raises(ValueError, match="window-years"):
        run_walkforward(universe, template, params, args)


def test_run_walkforward_warms_up_indicator_lookback_before_each_fold():
    # Regression test: InverseVolatility's realized_vol needs `vol_lookback`
    # bars of history before it stops returning NaN. A fold sliced to bare
    # [start_idx:end_idx) recomputes it from scratch, so every rebalance date
    # inside that cold period used to be silently dropped. A fold that has at
    # least `vol_lookback` bars of real history BEFORE its own start should
    # now get the full number of scheduled rebalances, not just the ones
    # after the window's own warmup period.
    idx = pd.bdate_range("2020-01-01", periods=252 * 2)
    rng = np.random.default_rng(0)
    closes_a = 100 + np.cumsum(rng.normal(0.05, 1.0, len(idx)))
    closes_b = 100 + np.cumsum(rng.normal(0.05, 1.0, len(idx)))
    universe = {
        "A": make_df(closes_a, start="2020-01-01"),
        "B": make_df(closes_b, start="2020-01-01"),
    }

    template = get_template("inverse_volatility")
    params = {"vol_lookback": 120, "rebalance_freq_days": 21}
    args = MockArgs(window_years=1.0, step_years=0.5, enable_position_lifecycle=False)

    folds = run_walkforward(universe, template, params, args)

    # Fold 0 starts at day 0 of the whole series -- there is no history
    # before it to draw a warmup buffer from, so it's expected to still lose
    # its first ~120 days' worth of rebalances (a genuine data-availability
    # limit, not a bug).
    assert folds[0]["total_rebalances"] < 12

    # Every later fold has >= 120 days of real history before its own start,
    # so it should now get the full ~252/21 = 12 scheduled rebalances instead
    # of only the ones after its own in-window warmup period.
    for fold in folds[1:]:
        assert fold["total_rebalances"] == 12


def _assert_fold_log_covers_window(fold) -> list:
    """Assert a fold carries one lifecycle record per (eval bar, symbol) -- and return it.

    WHY THIS IS ASSERTED IN THE WALKFORWARD-WARMUP TESTS: `eval_records` used to be
    filtered with `set(eval_index.astype(str))` (-> `'2021-12-06'`) against records
    stamped `rec["date"] = str(Timestamp)` (-> `'2021-12-06 00:00:00'`), so the
    filter matched NOTHING and every fold handed an EMPTY list to
    `run_allocation_backtest`. Empty now means "no records supplied", so the engine
    re-simulated the already-warmed weights and wiped the seeded day-0 row to 0.0.
    An empty log here is that bug, not a quiet fold -- hence a hard assertion, not
    a truthiness-forgiveness.
    """
    records = fold.get("lifecycle_records")
    assert records, (
        "fold lifecycle_records is EMPTY: the eval-window date filter dropped every "
        "record (timestamped record stamp vs bare-day eval key), so the engine "
        "re-simulated the already-filtered weights"
    )
    total_w = fold["actual_weights"].sum(axis=1)
    n_symbols = len(fold["actual_weights"].columns)
    assert len(records) == len(total_w) * n_symbols, (
        f"expected one record per (bar, symbol) = {len(total_w)}x{n_symbols}, got {len(records)}"
    )
    eval_days = {str(d)[:10] for d in total_w.index}
    assert {str(r.get("date"))[:10] for r in records} == eval_days, (
        "fold records and the fold's own bars cover different days"
    )
    return records


def test_run_walkforward_warms_up_indicator_lookback_with_lifecycle_on():
    """Lifecycle-ON variant: prebuffered warmup seeds positions without cold-start cash."""
    idx = pd.bdate_range("2020-01-01", periods=252 * 2)
    rng = np.random.default_rng(0)
    closes_a = 100 + np.cumsum(rng.normal(0.05, 1.0, len(idx)))
    closes_b = 100 + np.cumsum(rng.normal(0.05, 1.0, len(idx)))
    universe = {
        "A": make_df(closes_a, start="2020-01-01"),
        "B": make_df(closes_b, start="2020-01-01"),
    }

    template = get_template("inverse_volatility")
    params = {"vol_lookback": 120, "rebalance_freq_days": 21}
    args = MockArgs(window_years=1.0, step_years=0.5, enable_position_lifecycle=True)

    folds = run_walkforward(universe, template, params, args)
    assert folds[0]["total_rebalances"] < 12

    # Warmed folds have prebuffered state and execute scheduled rebalances
    for fold in folds[1:]:
        assert fold["total_rebalances"] >= 1
        _assert_fold_log_covers_window(fold)
    # Bar 0 of ANY run is all cash under `next_open` (the fold's first
    # instruction is only queued there; `close` was retired 2026-12-08), so the
    # discriminating bar is day 1: a warmed fold is invested on it, while a
    # re-simulated fold spends `guard_latency_bars` in PENDING_ENTRY_CONFIRM and
    # is still flat.
    w_df = folds[-1]["actual_weights"]
    total_w = w_df["A"] + w_df["B"]
    assert total_w.iloc[0] == pytest.approx(0.0)
    assert total_w.iloc[1] >= 0.95 and total_w.iloc[1] <= 1.05


def test_run_walkforward_fold1_uses_prebuffered_warmup_when_start_arg_provided():
    # When universe includes pre-buffered historical bars prior to args.start,
    # Fold 1 starts at args.start and uses the pre-buffered bars for warmup,
    # so even Fold 1 gets full scheduled rebalances.
    idx = pd.bdate_range("2020-01-01", periods=252 * 2)
    rng = np.random.default_rng(0)
    closes_a = 100 + np.cumsum(rng.normal(0.05, 1.0, len(idx)))
    closes_b = 100 + np.cumsum(rng.normal(0.05, 1.0, len(idx)))
    universe = {
        "A": make_df(closes_a, start="2020-01-01"),
        "B": make_df(closes_b, start="2020-01-01"),
    }

    template = get_template("inverse_volatility")
    params = {"vol_lookback": 120, "rebalance_freq_days": 21}
    start_date = idx[130].strftime("%Y-%m-%d")
    args = MockArgs(window_years=0.5, step_years=0.5, start=start_date, enable_position_lifecycle=False)

    folds = run_walkforward(universe, template, params, args)
    # Fold 1's start date matches the requested args.start
    assert folds[0]["start_date"] == start_date
    # And Fold 1 gets the full ~126/21 = 6 rebalances without warmup delay
    assert folds[0]["total_rebalances"] == 6


def test_run_walkforward_fold1_uses_prebuffered_warmup_when_start_arg_provided_with_lifecycle_on():
    """Lifecycle-ON variant: prebuffered warmup allows Fold 1 to start immediately invested."""
    idx = pd.bdate_range("2020-01-01", periods=252 * 2)
    rng = np.random.default_rng(0)
    closes_a = 100 + np.cumsum(rng.normal(0.05, 1.0, len(idx)))
    closes_b = 100 + np.cumsum(rng.normal(0.05, 1.0, len(idx)))
    universe = {
        "A": make_df(closes_a, start="2020-01-01"),
        "B": make_df(closes_b, start="2020-01-01"),
    }

    template = get_template("inverse_volatility")
    params = {"vol_lookback": 120, "rebalance_freq_days": 21}
    start_date = idx[130].strftime("%Y-%m-%d")
    args = MockArgs(window_years=0.5, step_years=0.5, start=start_date, enable_position_lifecycle=True)

    folds = run_walkforward(universe, template, params, args)
    assert folds[0]["start_date"] == start_date
    w_df = folds[0]["actual_weights"]
    total_w = w_df["A"] + w_df["B"]
    # Bar 0 is all cash under `next_open` (`close` retired 2026-12-08): the fold's
    # first instruction is queued there and fills on bar 1, so bar 1 is where the
    # seeded warmup shows up as fully invested.
    assert total_w.iloc[0] == pytest.approx(0.0)
    assert total_w.iloc[1] >= 0.95 and total_w.iloc[1] <= 1.05
    _assert_fold_log_covers_window(folds[0])



def _write_strategy_file(path, template_name="equal_weight", params=None, pattern_spec=None,
                          research_strategy_spec=None, composite_spec=None, fundamental_spec=None,
                          bnn_spec=None):
    strategy_def = {"template_name": template_name, "params": params or {"rebalance_freq_days": 10}}
    if pattern_spec is not None:
        strategy_def["pattern_spec"] = pattern_spec
    if research_strategy_spec is not None:
        strategy_def["research_strategy_spec"] = research_strategy_spec
    if composite_spec is not None:
        strategy_def["composite_spec"] = composite_spec
    if fundamental_spec is not None:
        strategy_def["fundamental_spec"] = fundamental_spec
    if bnn_spec is not None:
        strategy_def["bnn_spec"] = bnn_spec
    with open(path, "w") as f:
        json.dump(strategy_def, f)


def _permanent_portfolio_research_strategy_spec():
    # The exact raw pipeline/research_strategy/strategies_config.json["permanent_portfolio"]
    # entry -- a simple, deterministic, class-based, fixed-weight strategy
    # (25% SPY / 25% TLT / 25% BIL / 25% GLD, annual rebalance) that needs no
    # natural-language parsing and no lookback warmup, making it ideal for a
    # focused reconstruction test.
    return {
        "strategy_key": "permanent_portfolio",
        "entry_data": {
            "name": "Permanent Portfolio (Harry Browne)",
            "type": "class",
            "class_name": "PermanentPortfolioStrategy",
            "description": (
                "Static 25% SPY / 25% TLT / 25% BIL / 25% GLD allocation, annual "
                "rebalance. SPY substitutes for the canonical VTI."
            ),
            "parameters": {},
        },
    }


class _FlakySymbolProvider(BaseDataProvider):
    """Test-only provider that fails for one specific symbol, to exercise
    main()'s resilient (warn-and-skip) universe loading."""

    def fetch_ohlcv(self, symbol, start, end, interval="1d"):
        if symbol == "BAD":
            raise ValueError("simulated fetch failure")
        dates = pd.bdate_range(start or "2020-01-01", periods=60)
        closes = np.linspace(100, 110, len(dates))
        return make_df(closes, start=dates[0].strftime("%Y-%m-%d"))


register_provider("flaky_symbol_test_provider", _FlakySymbolProvider)


class _MomentumDivergenceProvider(BaseDataProvider):
    """Deterministic, noise-free synthetic provider (no network) used only by
    the --optimize success-scenario test below: one smoothly, strongly
    trending-UP symbol ("WIN") and three smoothly trending-DOWN symbols, so
    cross_sectional_momentum's top_n_fraction=0.25 (concentrate in the sole
    winner) clearly and reliably dominates every other grid combination
    (any mom_lookback, any rebalance_freq_days) -- a real, deterministic
    "one combo obviously wins" fixture instead of relying on GBM noise."""

    _SLOPES = {"WIN": 0.5, "L1": -0.10, "L2": -0.15, "L3": -0.20}

    def fetch_ohlcv(self, symbol, start, end, interval="1d"):
        n = 400
        slope = self._SLOPES[symbol]
        closes = 100.0 + slope * np.arange(n)
        return make_df(closes, start="2020-01-01")


register_provider("momentum_divergence_test_provider", _MomentumDivergenceProvider)


class _DivergentCalendarProvider(BaseDataProvider):
    """Test-only provider giving --baseline-symbol SPY a LONGER calendar (same start date, more
    bars) than the main --universe symbols -- reproducing the walk-forward baseline-always-NaN
    bug (main universe's aligned calendar and SPY's independently-loaded calendar don't cover
    the same date range, so fold-boundary bar-position arithmetic used to diverge)."""

    def fetch_ohlcv(self, symbol, start, end, interval="1d"):
        n = 900 if symbol == "SPY" else 600
        closes = np.linspace(100, 110, n)
        return make_df(closes, start="2020-01-01")


register_provider("divergent_calendar_test_provider", _DivergentCalendarProvider)


def test_main_skips_bad_symbol_and_continues(tmp_path, monkeypatch, capsys):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "GOOD1", "BAD", "GOOD2",
        "--data-provider", "flaky_symbol_test_provider",
        "--no-cache",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    captured = capsys.readouterr()
    assert "Loaded 2/3 symbols" in captured.out
    assert os.path.exists(results_dir / "backtest_equity.csv")


def test_main_results_dir_and_cache_dir_overrides(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "custom_results"
    cache_dir = tmp_path / "custom_cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "AAA", "BBB",
        "--data-provider", "divergent_calendar_test_provider",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--allow-cache-write",
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    assert os.path.exists(results_dir / "backtest_equity.csv")
    assert os.path.exists(results_dir / "backtest_weights.csv")
    assert (cache_dir / "cache.duckdb").exists()


def test_main_runs_pattern_based_strategy_end_to_end(tmp_path, monkeypatch):
    # A strategy.json carrying a pattern_spec (produced by strategy_generator's
    # --mine-patterns) must round-trip through main() exactly like a static
    # template does -- this is the integration point that lets a mined,
    # ERS-validated pattern actually be re-run/re-verified independently.
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(
        strategy_path,
        template_name="pattern_rsi_14_trough",
        params={"threshold_mult": 1.0, "hold_days": 21, "rebalance_freq_days": 21},
        pattern_spec={
            "feature_name": "rsi",
            "feature_lookback": 14,
            "threshold": 30.0,
            "comparison": "below",
            "event_type": "trough",
            "mined_p_value": 0.01,
            "mined_n_events": 15,
        },
    )
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "AAA", "BBB", "CCC",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    assert os.path.exists(results_dir / "backtest_equity.csv")
    assert os.path.exists(results_dir / "backtest_weights.csv")


def test_main_runs_research_strategy_strategy_end_to_end(tmp_path, monkeypatch):
    # A strategy.json carrying a research_strategy_spec (produced when
    # strategy_generator's search picks a research_strategy candidate as the
    # winner) must round-trip through main() exactly like a static template
    # or a mined pattern does.
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(
        strategy_path,
        template_name="permanent_portfolio",
        params={},
        research_strategy_spec=_permanent_portfolio_research_strategy_spec(),
    )
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "TLT", "BIL", "GLD",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    assert os.path.exists(results_dir / "backtest_equity.csv")
    assert os.path.exists(results_dir / "backtest_weights.csv")

    weights = pd.read_csv(results_dir / "backtest_weights.csv", index_col=0)
    for symbol in ("SPY", "TLT", "BIL", "GLD"):
        assert symbol in weights.columns


def test_main_runs_research_strategy_strategy_walkforward_end_to_end(tmp_path, monkeypatch):
    # The critical proof-of-concept: the SAME research_strategy_spec-bearing
    # strategy.json must also complete --mode walkforward without error and
    # produce real (non-all-NaN) per-fold metrics -- concrete evidence that
    # walk-forward fold warmup buffering (template.warmup_bars(params)) works
    # correctly for a research_strategy-sourced strategy, something
    # research_strategy's own CLI can never exercise (it has no walk-forward
    # mode at all).
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(
        strategy_path,
        template_name="permanent_portfolio",
        params={},
        research_strategy_spec=_permanent_portfolio_research_strategy_spec(),
    )
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "TLT", "BIL", "GLD",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    report_path = results_dir / "walkforward_report.csv"
    assert os.path.exists(report_path)
    folds_df = pd.read_csv(report_path)
    assert len(folds_df) > 0
    assert folds_df["sharpe_ratio"].notna().any()
    assert folds_df["cagr"].notna().any()


def test_main_standard_exports_detailed_rebalance_report(tmp_path, monkeypatch, capsys):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, params={"rebalance_freq_days": 21})
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "AAA", "BBB",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    rebal_path = results_dir / "rebalance_report.csv"
    assert os.path.exists(rebal_path)
    df = pd.read_csv(rebal_path)
    assert len(df) > 0
    from common.allocation_backtester import REBALANCE_REPORT_COLUMNS
    assert list(df.columns) == REBALANCE_REPORT_COLUMNS
    assert set(df["symbol"]).issubset({"AAA", "BBB"})
    assert set(df["action"]).issubset({"BUY", "SELL"})

    captured = capsys.readouterr()
    assert "Total Rebalance Trades:" in captured.out
    assert "Recent Rebalance Trades:" in captured.out


def test_main_walkforward_exports_detailed_rebalance_report(tmp_path, monkeypatch, capsys):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, params={"rebalance_freq_days": 21})
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "AAA", "BBB",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--window-years", "1.0",
        "--step-years", "0.5",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    wf_rebal_path = results_dir / "walkforward_rebalances.csv"
    assert os.path.exists(wf_rebal_path)
    df = pd.read_csv(wf_rebal_path)
    assert len(df) > 0
    from common.allocation_backtester import REBALANCE_REPORT_COLUMNS
    assert list(df.columns) == ["fold"] + REBALANCE_REPORT_COLUMNS
    assert df["fold"].min() >= 1

    captured = capsys.readouterr()
    assert "Total Walkforward Rebalance Trades:" in captured.out
    assert "Recent Walkforward Rebalance Trades:" in captured.out


# --- Feature 1/2/3: baseline comparison, walkforward summary, equity charting ---


def test_resolve_baseline_params_uses_given_json():
    template = get_template("equal_weight")
    params = _resolve_baseline_params(template, '{"rebalance_freq_days": 42}')
    assert params == {"rebalance_freq_days": 42}


def test_resolve_baseline_params_defaults_to_first_grid_value():
    template = get_template("equal_weight")
    params = _resolve_baseline_params(template, None)
    assert params == {k: v[0] for k, v in template.param_grid.items()}


def test_resolve_baseline_params_malformed_json_raises():
    template = get_template("equal_weight")
    with pytest.raises(ValueError, match="Failed to parse"):
        _resolve_baseline_params(template, "{not valid json")


def test_resolve_baseline_params_non_dict_json_raises():
    template = get_template("equal_weight")
    with pytest.raises(ValueError, match="JSON object"):
        _resolve_baseline_params(template, "[1,2,3]")


def test_compute_standard_comparison_identical_curves():
    idx = pd.bdate_range("2020-01-01", periods=60)
    rng = np.random.default_rng(3)
    equity = pd.Series(100 * np.exp(np.cumsum(rng.normal(0.0005, 0.01, len(idx)))), index=idx)
    eq_df = pd.DataFrame({"equity": equity})

    result = {"equity_curve": eq_df, "cagr": 0.12}
    baseline_result = {"equity_curve": eq_df, "cagr": 0.12}

    comparison = _compute_standard_comparison(result, baseline_result)

    assert comparison["overlap_bars"] == len(idx)
    np.testing.assert_allclose(comparison["alpha"], 0.0, atol=1e-9)
    np.testing.assert_allclose(comparison["beta"], 1.0, atol=1e-9)
    np.testing.assert_allclose(comparison["tracking_error"], 0.0, atol=1e-9)
    np.testing.assert_allclose(comparison["information_ratio"], 0.0, atol=1e-9)
    np.testing.assert_allclose(comparison["outperformance_cagr"], 0.0, atol=1e-9)


def test_compute_standard_comparison_disjoint_indexes_returns_nan_no_exception():
    idx1 = pd.bdate_range("2020-01-01", periods=10)
    idx2 = pd.bdate_range("2025-01-01", periods=10)

    result = {"equity_curve": pd.DataFrame({"equity": np.linspace(100, 110, 10)}, index=idx1), "cagr": 0.1}
    baseline_result = {"equity_curve": pd.DataFrame({"equity": np.linspace(100, 105, 10)}, index=idx2), "cagr": 0.05}

    comparison = _compute_standard_comparison(result, baseline_result)

    assert comparison["overlap_bars"] == 0
    for key in ("alpha", "beta", "tracking_error", "information_ratio", "outperformance_cagr"):
        assert np.isnan(comparison[key])


def test_merge_baseline_folds_pairs_by_date_not_position():
    # Deliberately different order between the two fold sets, plus a
    # strategy fold with no matching baseline (start_date, end_date) pair.
    folds_df = pd.DataFrame([
        {"start_date": "2020-01-01", "end_date": "2020-06-01", "sharpe_ratio": 1.0,
         "cagr": 0.10, "max_drawdown": 0.05, "calmar_ratio": 2.0},
        {"start_date": "2020-06-01", "end_date": "2020-12-01", "sharpe_ratio": 1.2,
         "cagr": 0.12, "max_drawdown": 0.06, "calmar_ratio": 2.0},
        {"start_date": "2021-01-01", "end_date": "2021-06-01", "sharpe_ratio": 0.8,
         "cagr": 0.08, "max_drawdown": 0.04, "calmar_ratio": 2.0},  # no baseline match
    ])
    baseline_folds_df = pd.DataFrame([
        {"start_date": "2020-06-01", "end_date": "2020-12-01", "sharpe_ratio": 0.5,
         "cagr": 0.05, "max_drawdown": 0.03, "calmar_ratio": 1.5},
        {"start_date": "2020-01-01", "end_date": "2020-06-01", "sharpe_ratio": 0.4,
         "cagr": 0.04, "max_drawdown": 0.02, "calmar_ratio": 1.8},
    ])

    merged, baseline_calendar_mismatch = _merge_baseline_folds(folds_df, baseline_folds_df)

    assert len(merged) == 3
    row0 = merged[merged["start_date"] == "2020-01-01"].iloc[0]
    assert row0["baseline_sharpe_ratio"] == 0.4
    np.testing.assert_allclose(row0["outperformance"], 0.10 - 0.04)

    row1 = merged[merged["start_date"] == "2020-06-01"].iloc[0]
    assert row1["baseline_sharpe_ratio"] == 0.5
    np.testing.assert_allclose(row1["outperformance"], 0.12 - 0.05)

    row2 = merged[merged["start_date"] == "2021-01-01"].iloc[0]
    assert pd.isna(row2["baseline_sharpe_ratio"])
    assert pd.isna(row2["outperformance"])

    # Only ONE of the three folds failed to match -- this is NOT the
    # degenerate "matched nothing at all" case, so no mismatch flag.
    assert baseline_calendar_mismatch is False


def test_merge_baseline_folds_detects_calendar_mismatch_and_warns(capsys):
    # Bug 3 regression test: both fold lists are non-empty, but share NO
    # (start_date, end_date) pairs at all -- e.g. because the main universe's
    # aligned calendar and --baseline-symbol's calendar cover different date
    # ranges (one of the main --universe symbols has a shorter history than
    # --baseline-symbol). The left-join then matches zero rows, and every
    # baseline_* column comes back all-NaN. This must be detected and
    # surfaced (a console warning, and a True `baseline_calendar_mismatch`
    # return value) instead of silently producing an all-NaN report.
    folds_df = pd.DataFrame([
        {"start_date": "2020-01-01", "end_date": "2020-06-01", "sharpe_ratio": 1.0,
         "cagr": 0.10, "max_drawdown": 0.05, "calmar_ratio": 2.0},
        {"start_date": "2020-06-01", "end_date": "2020-12-01", "sharpe_ratio": 1.2,
         "cagr": 0.12, "max_drawdown": 0.06, "calmar_ratio": 2.0},
    ])
    baseline_folds_df = pd.DataFrame([
        {"start_date": "2021-01-01", "end_date": "2021-06-01", "sharpe_ratio": 0.5,
         "cagr": 0.05, "max_drawdown": 0.03, "calmar_ratio": 1.5},
        {"start_date": "2021-06-01", "end_date": "2021-12-01", "sharpe_ratio": 0.4,
         "cagr": 0.04, "max_drawdown": 0.02, "calmar_ratio": 1.8},
    ])

    merged, baseline_calendar_mismatch = _merge_baseline_folds(folds_df, baseline_folds_df)

    assert baseline_calendar_mismatch is True
    assert merged["baseline_sharpe_ratio"].notna().sum() == 0

    captured = capsys.readouterr()
    assert "WARNING" in captured.out
    assert "calendar" in captured.out.lower()


def test_merge_baseline_folds_empty_fold_lists_not_flagged_as_mismatch():
    # An empty fold list on either side is a totally different (and already
    # otherwise-handled) situation -- must not be conflated with the
    # "both non-empty but joined nothing" degenerate case.
    empty_df = pd.DataFrame(columns=["start_date", "end_date", "sharpe_ratio", "cagr", "max_drawdown", "calmar_ratio"])
    non_empty_df = pd.DataFrame([
        {"start_date": "2020-01-01", "end_date": "2020-06-01", "sharpe_ratio": 1.0,
         "cagr": 0.10, "max_drawdown": 0.05, "calmar_ratio": 2.0},
    ])

    _, mismatch_1 = _merge_baseline_folds(empty_df, non_empty_df)
    assert mismatch_1 is False

    _, mismatch_2 = _merge_baseline_folds(non_empty_df, empty_df)
    assert mismatch_2 is False


def test_main_baseline_symbol_standard_mode_writes_comparison_files(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--baseline-symbol", "SPY",
        "--mode", "standard",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    assert os.path.exists(results_dir / "baseline_equity.csv")
    assert os.path.exists(results_dir / "comparison_report.json")
    assert os.path.exists(results_dir / "backtest_equity.csv")
    assert os.path.exists(results_dir / "backtest_weights.csv")

    with open(results_dir / "comparison_report.json") as f:
        report = json.load(f)
    assert report["baseline_symbol"] == "SPY"
    for key in ("overlap_bars", "alpha", "beta", "tracking_error", "information_ratio", "outperformance_cagr",
                "baseline_sharpe_ratio", "baseline_cagr", "baseline_max_drawdown", "baseline_calmar_ratio",
                "strategy_sharpe_ratio", "strategy_cagr"):
        assert key in report


def test_main_baseline_symbol_walkforward_mode_adds_columns(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--baseline-symbol", "SPY",
        "--mode", "walkforward",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    folds_df = pd.read_csv(results_dir / "walkforward_report.csv")
    for col in ("baseline_sharpe_ratio", "baseline_cagr", "baseline_max_drawdown",
                "baseline_calmar_ratio", "outperformance"):
        assert col in folds_df.columns

    assert os.path.exists(results_dir / "comparison_report.json")
    with open(results_dir / "comparison_report.json") as f:
        report = json.load(f)
    assert "mean_baseline_sharpe_ratio" in report
    assert "mean_baseline_cagr" in report
    assert "mean_outperformance_cagr" in report

    assert os.path.exists(results_dir / "walkforward_summary.json")


def test_run_baseline_trims_to_aligned_index(tmp_path):
    """_run_baseline must trim the loaded baseline universe onto the given aligned_index before
    running it through run_walkforward/run_standard, so its fold boundaries land on the exact
    same dates as the main run's."""
    idx_short = pd.bdate_range("2020-01-01", periods=200)

    class Args:
        baseline_symbol = "SPY"
        baseline_template = "equal_weight"
        baseline_params = None
        start = "2020-01-01"
        end = "2024-12-31"
        interval = "1d"
        no_cache = True
        mode = "walkforward"
        window_years = 0.5
        step_years = 0.25
        initial_capital = 100_000.0
        commission_pct = 0.0
        slippage_pct = 0.0

    baseline_folds, _ = _run_baseline(
        Args(), cache_dir=str(tmp_path / "cache"), data_kwargs={"provider": "divergent_calendar_test_provider"},
        aligned_index=idx_short,
    )

    # SPY's own loaded calendar is 900 bars (see _DivergentCalendarProvider); trimmed to
    # idx_short (200 bars), the last fold must never extend past idx_short's own last date.
    last_fold_end = pd.Timestamp(baseline_folds[-1]["end_date"])
    assert last_fold_end <= idx_short[-1]


def test_main_baseline_symbol_walkforward_mode_not_all_nan_with_divergent_calendars(tmp_path, monkeypatch):
    """Regression test for the reported bug: --baseline-symbol SPY was always NaN in walk-forward
    mode whenever SPY's own independently-loaded calendar didn't happen to exactly match the main
    universe's aligned calendar (the common case with real market data). _DivergentCalendarProvider
    gives SPY a longer history than A/B to reproduce that mismatch deterministically offline."""
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--baseline-symbol", "SPY",
        "--mode", "walkforward",
        "--data-provider", "divergent_calendar_test_provider",
        "--no-cache",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    folds_df = pd.read_csv(results_dir / "walkforward_report.csv")
    assert len(folds_df) > 1  # sanity: more than one fold, so a real merge is being exercised
    assert folds_df["baseline_sharpe_ratio"].notna().all()
    assert folds_df["baseline_cagr"].notna().all()

    with open(results_dir / "comparison_report.json") as f:
        comparison_report = json.load(f)
    assert comparison_report["baseline_calendar_mismatch"] is False


def test_main_without_baseline_symbol_is_unchanged(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)

    # Standard mode
    results_dir_std = tmp_path / "results_std"
    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "standard",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir_std),
        "--cache-dir", str(tmp_path / "cache_std"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    assert not os.path.exists(results_dir_std / "baseline_equity.csv")
    assert not os.path.exists(results_dir_std / "comparison_report.json")

    # Walkforward mode
    results_dir_wf = tmp_path / "results_wf"
    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "walkforward",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir_wf),
        "--cache-dir", str(tmp_path / "cache_wf"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    assert not os.path.exists(results_dir_wf / "baseline_equity.csv")
    assert not os.path.exists(results_dir_wf / "comparison_report.json")

    folds_df = pd.read_csv(results_dir_wf / "walkforward_report.csv")
    assert list(folds_df.columns) == [
        "start_date", "end_date", "sharpe_ratio", "cagr", "max_drawdown", "calmar_ratio",
        "win_rate", "profit_factor", "total_turnover", "total_rebalances",
    ]


def test_main_walkforward_writes_summary_json(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "walkforward",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir),
        "--cache-dir", str(tmp_path / "cache"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    summary_path = results_dir / "walkforward_summary.json"
    assert os.path.exists(summary_path)
    with open(summary_path) as f:
        summary = json.load(f)
    for key in ("mean_sharpe_ratio", "mean_cagr", "mean_max_drawdown", "mean_calmar_ratio",
                "n_folds", "n_valid_folds", "fold_sharpe_std", "deflated_sharpe_ratio",
                "requested_start", "requested_end", "actual_first_fold_start", "actual_last_fold_end",
                "rolling_window_performance", "strategy", "strategy_name"):
        assert key in summary
    assert summary["strategy"] == "equal_weight"
    assert summary["strategy_name"] == "equal_weight"
    assert isinstance(summary["rolling_window_performance"], list)
    assert len(summary["rolling_window_performance"]) == summary["n_folds"]
    assert summary["requested_start"] == "2015-01-01"
    assert summary["requested_end"] == "2024-12-31"


def test_main_walkforward_prints_deflated_sharpe_ratio_in_console(tmp_path, monkeypatch, capsys):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "walkforward",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir),
        "--cache-dir", str(tmp_path / "cache"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    captured = capsys.readouterr()
    assert "Deflated Sharpe Ratio:" in captured.out
    assert "n_trials=" in captured.out
    assert "fold Sharpe std=" in captured.out


def test_main_walkforward_prints_shortfall_note_when_data_falls_short_of_end(tmp_path, monkeypatch, capsys):
    """--end far beyond what the (synthetic, fixed-length) loaded universe actually reaches must
    print an explicit NOTE naming the shortfall, instead of silently under-running with no signal."""
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "walkforward",
        "--data-provider", "flaky_symbol_test_provider",  # fixed 60 synthetic bars from --start
        "--start", "2020-01-01",
        "--end", "2026-01-01",  # far beyond the 60 bars _FlakySymbolProvider actually returns
        "--window-years", "0.1",
        "--step-years", "0.05",
        "--no-cache",
        "--results-dir", str(results_dir),
        "--cache-dir", str(tmp_path / "cache"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    captured = capsys.readouterr()
    assert "NOTE: the last walk-forward fold ends" in captured.out
    assert "short of the requested --end 2026-01-01" in captured.out

    with open(results_dir / "walkforward_summary.json") as f:
        summary = json.load(f)
    assert summary["requested_end"] == "2026-01-01"
    assert summary["actual_last_fold_end"] < "2026-01-01"


def test_main_walkforward_summary_dsr_is_null_with_fewer_than_two_folds(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "walkforward",
        "--data-provider", "synthetic",
        "--start", "2020-01-01",
        "--end", "2020-06-01",
        "--window-years", "0.3",
        "--step-years", "5.0",
        "--results-dir", str(results_dir),
        "--cache-dir", str(tmp_path / "cache"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    with open(results_dir / "walkforward_summary.json") as f:
        summary = json.load(f)

    assert summary["n_valid_folds"] < 2
    assert summary["deflated_sharpe_ratio"] is None
    assert summary["fold_sharpe_std"] is None


def test_main_standard_mode_writes_equity_chart_by_default(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "standard",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir),
        "--cache-dir", str(tmp_path / "cache"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    chart_path = results_dir / "equity_curve.png"
    assert os.path.exists(chart_path)
    assert os.path.getsize(chart_path) > 0


def test_main_standard_mode_no_plots_skips_chart(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "standard",
        "--data-provider", "synthetic",
        "--no-plots",
        "--results-dir", str(results_dir),
        "--cache-dir", str(tmp_path / "cache"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    assert not os.path.exists(results_dir / "equity_curve.png")


@patch("backtester.run_backtest.plotting.plot_equity_curve")
def test_main_walkforward_mode_never_calls_plotting(mock_plot, tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path)
    results_dir = tmp_path / "results"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--mode", "walkforward",
        "--data-provider", "synthetic",
        "--results-dir", str(results_dir),
        "--cache-dir", str(tmp_path / "cache"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    mock_plot.assert_not_called()


# --- Feature 4: --optimize (shared grid-search + ERS validation via common/allocation_search.py) ---


def test_optimize_arg_parser_defaults_and_overrides():
    args = build_arg_parser().parse_args(["--strategy-file", "strategy.json"])
    assert args.optimize is False
    assert args.n_random_search == 200
    assert args.ers_percentile_threshold == 0.90
    assert args.min_rebalances_for_trust == 4

    args = build_arg_parser().parse_args([
        "--strategy-file", "strategy.json",
        "--optimize",
        "--n-random-search", "10",
        "--ers-percentile-threshold", "0.5",
        "--min-rebalances-for-trust", "2",
    ])
    assert args.optimize is True
    assert args.n_random_search == 10
    assert args.ers_percentile_threshold == 0.5
    assert args.min_rebalances_for_trust == 2


def test_main_optimize_success_scenario_tunes_and_uses_best_params(tmp_path, monkeypatch):
    # cross_sectional_momentum's top_n_fraction=0.25 (concentrate in the sole
    # trending-up winner) must clearly dominate every other grid combination
    # on this deterministic fixture, clear ERS at a lenient threshold, and --
    # critically -- the FINAL backtest (not just the tuning search) must
    # actually run with those tuned params, not the strategy file's original.
    strategy_path = tmp_path / "strategy.json"
    original_params = {"mom_lookback": 252, "top_n_fraction": 0.5, "rebalance_freq_days": 63}
    _write_strategy_file(strategy_path, template_name="cross_sectional_momentum", params=original_params)
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "WIN", "L1", "L2", "L3",
        "--data-provider", "momentum_divergence_test_provider",
        "--no-cache",
        "--mode", "standard",
        "--optimize",
        "--n-random-search", "20",
        "--ers-percentile-threshold", "0.5",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--no-plots",
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)

    with patch("backtester.run_backtest.run_standard", wraps=backtester.run_backtest.run_standard) as mock_run_standard:
        main()

    report_path = results_dir / "optimize_report.json"
    assert os.path.exists(report_path)
    with open(report_path) as f:
        report = json.load(f)

    assert report["status"] == "success"
    assert report["trusted"] is True
    assert report["ers_passed"] is True
    assert report["reason"] is None
    assert report["best_params"] != original_params
    assert report["best_params"]["top_n_fraction"] == 0.25

    # Bug 4 regression check: total run_standard calls = 1 (original_result)
    # + 12 grid combinations (cross_sectional_momentum's 3x2x2 param_grid) +
    # 20 ERS random-search draws -- NOT one more for a redundant "final"
    # backtest that just re-derives score_fn(template, best_params)'s
    # already-known answer (opt["best_result"], reused directly as `result`).
    n_grid_combinations = 3 * 2 * 2
    n_random_search = 20
    expected_calls = 1 + n_grid_combinations + n_random_search
    assert mock_run_standard.call_count == expected_calls

    # And the winning combo's params really were scored at some point (i.e.
    # the tuned result actually reflects best_params, not just that the call
    # count dropped).
    assert any(call[0][2] == report["best_params"] for call in mock_run_standard.call_args_list)

    assert os.path.exists(results_dir / "backtest_equity.csv")


def test_main_optimize_failure_falls_back_to_original_params(tmp_path, monkeypatch):
    # An unreachable --ers-percentile-threshold (> 1.0, the max possible
    # percentile) guarantees ERS validation fails deterministically,
    # regardless of the underlying data -- exercising the fallback path
    # without relying on data-dependent luck.
    strategy_path = tmp_path / "strategy.json"
    original_params = {"rebalance_freq_days": 21}
    _write_strategy_file(strategy_path, template_name="equal_weight", params=original_params)
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--optimize",
        "--n-random-search", "10",
        "--ers-percentile-threshold", "1.1",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--no-plots",
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)

    with patch("backtester.run_backtest.run_standard", wraps=backtester.run_backtest.run_standard) as mock_run_standard:
        main()

    report_path = results_dir / "optimize_report.json"
    assert os.path.exists(report_path)
    with open(report_path) as f:
        report = json.load(f)

    assert report["status"] == "failed"
    assert report["trusted"] is False
    assert report["ers_passed"] is False
    assert report["reason"] is not None
    assert "ERS percentile" in report["reason"]

    # Bug 4 regression check: total run_standard calls = 1 (original_result)
    # + 3 grid combinations (equal_weight's rebalance_freq_days param_grid) +
    # 10 ERS random-search draws -- NOT one more for a redundant "final"
    # backtest re-deriving the fallback result that's already in hand as
    # original_result (reused directly as `result`).
    n_grid_combinations = 3
    n_random_search = 10
    expected_calls = 1 + n_grid_combinations + n_random_search
    assert mock_run_standard.call_count == expected_calls

    # And the original params really were used for the final output (i.e.
    # the fallback actually reflects original_params, not just that the call
    # count dropped).
    assert any(call[0][2] == original_params for call in mock_run_standard.call_args_list)

    assert os.path.exists(results_dir / "backtest_equity.csv")


def test_main_optimize_walkforward_mode_exercises_walkforward_score_fn(tmp_path, monkeypatch):
    # --optimize under --mode walkforward must score every candidate via
    # run_walkforward (the walkforward-specific score_fn), not run_standard --
    # verified by counting actual run_walkforward calls: 1 for the original
    # params, one per grid combination, one per random-search draw. Bug 4
    # regression: NOT one more on top of that for a redundant "final" run --
    # opt["best_result"]["folds"]/original_result["folds"] (run_walkforward's
    # own unmodified return value, per _walkforward_score_fn) is reused
    # directly as `folds` instead.
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, template_name="equal_weight", params={"rebalance_freq_days": 21})
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    n_random_search = 5
    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--window-years", "0.5",
        "--step-years", "0.25",
        "--optimize",
        "--n-random-search", str(n_random_search),
        "--ers-percentile-threshold", "0.5",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    with patch("backtester.run_backtest.run_walkforward", wraps=backtester.run_backtest.run_walkforward) as mock_run_walkforward:
        main()

    n_grid_combinations = 3  # equal_weight's param_grid: rebalance_freq_days has 3 values
    expected_calls = 1 + n_grid_combinations + n_random_search  # original + grid + random (no redundant final run)
    assert mock_run_walkforward.call_count == expected_calls

    assert os.path.exists(results_dir / "optimize_report.json")
    assert os.path.exists(results_dir / "walkforward_report.csv")

    with open(results_dir / "optimize_report.json") as f:
        report = json.load(f)
    assert "folds" in report["original_result"]
    assert "folds" in report["best_result"]
    assert "deflated_sharpe_ratio" in report["original_result"]
    assert "deflated_sharpe_ratio" in report["best_result"]


def test_main_optimize_walkforward_mode_improvement_cagr_is_finite(tmp_path, monkeypatch):
    # Bug 1 regression test: _walkforward_score_fn's result dict used to
    # carry no "cagr" key at all, so optimize_report.json's
    # "improvement.cagr" (best_result.get("cagr", nan) - original_result.get(
    # "cagr", nan)) was always nan - nan under --optimize --mode walkforward,
    # every single time, regardless of the actual data. With the fix, both
    # original_result and best_result carry a mean-fold "cagr" key, so
    # improvement.cagr must be a real, finite number here.
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, template_name="equal_weight", params={"rebalance_freq_days": 21})
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--window-years", "0.5",
        "--step-years", "0.25",
        "--optimize",
        "--n-random-search", "5",
        "--ers-percentile-threshold", "0.5",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    with open(results_dir / "optimize_report.json") as f:
        report = json.load(f)

    assert "cagr" in report["original_result"]
    assert "cagr" in report["best_result"]
    assert report["original_result"]["cagr"] is not None
    assert report["best_result"]["cagr"] is not None
    assert np.isfinite(report["original_result"]["cagr"])
    assert np.isfinite(report["best_result"]["cagr"])

    assert report["improvement"]["cagr"] is not None
    assert np.isfinite(report["improvement"]["cagr"])
    np.testing.assert_allclose(
        report["improvement"]["cagr"],
        report["best_result"]["cagr"] - report["original_result"]["cagr"],
    )


def test_main_optimize_not_set_calls_run_standard_and_run_walkforward_exactly_once(tmp_path, monkeypatch):
    # Bug 4 zero-behavior-change check: when --optimize is NOT passed, main()
    # must still call run_standard/run_walkforward exactly once, same as
    # always -- the reuse-the-already-computed-result path introduced for
    # --optimize must never engage otherwise.
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, template_name="equal_weight", params={"rebalance_freq_days": 21})

    # Standard mode.
    results_dir_std = tmp_path / "results_std"
    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--results-dir", str(results_dir_std),
        "--cache-dir", str(tmp_path / "cache_std"),
        "--no-plots",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with patch("backtester.run_backtest.run_standard", wraps=backtester.run_backtest.run_standard) as mock_run_standard:
        main()
    assert mock_run_standard.call_count == 1

    # Walkforward mode.
    results_dir_wf = tmp_path / "results_wf"
    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "A", "B",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--results-dir", str(results_dir_wf),
        "--cache-dir", str(tmp_path / "cache_wf"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with patch("backtester.run_backtest.run_walkforward", wraps=backtester.run_backtest.run_walkforward) as mock_run_walkforward:
        main()
    assert mock_run_walkforward.call_count == 1


def test_main_optimize_research_strategy_spec_empty_param_grid(tmp_path, monkeypatch):
    # A research_strategy_spec-sourced template (param_grid={}) needs no
    # special-casing -- optimize_template's degenerate single-combination
    # path must flow through cleanly, with best_params staying {}.
    # _write_strategy_file's `params or {"rebalance_freq_days": 10}` default
    # treats an explicit {} as falsy, so it's written directly here instead --
    # this test specifically needs a genuinely empty params dict on disk.
    strategy_path = tmp_path / "strategy.json"
    with open(strategy_path, "w") as f:
        json.dump({
            "template_name": "permanent_portfolio",
            "params": {},
            "research_strategy_spec": _permanent_portfolio_research_strategy_spec(),
        }, f)
    results_dir = tmp_path / "results"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "TLT", "BIL", "GLD",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--optimize",
        "--n-random-search", "5",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--no-plots",
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)

    main()  # must not crash

    with open(results_dir / "optimize_report.json") as f:
        report = json.load(f)

    assert report["best_params"] == {}
    assert report["original_params"] == {}
    assert os.path.exists(results_dir / "backtest_equity.csv")


def test_resolve_master_calendar_20pct_rule():
    # Universe of 10 assets:
    # Asset 0 starts on 2020-01-01
    # Asset 1 starts on 2020-02-03 (10% on 2020-01-01, 20% reached on 2020-02-03: 2/10 = 20%)
    # Assets 2..9 start on 2020-03-02
    idx1 = pd.bdate_range("2020-01-01", "2020-04-01")
    idx2 = pd.bdate_range("2020-02-03", "2020-04-01")
    idx_rest = pd.bdate_range("2020-03-02", "2020-04-01")
    universe = {
        "A0": make_df(np.ones(len(idx1)), start=str(idx1[0].date())),
        "A1": make_df(np.ones(len(idx2)), start=str(idx2[0].date())),
    }
    for i in range(2, 10):
        universe[f"A{i}"] = make_df(np.ones(len(idx_rest)), start=str(idx_rest[0].date()))

    # Case 1: Start date requested as 2020-01-01 -> should warn and move to 2020-02-03 (where 20% coverage is reached)
    with pytest.warns(UserWarning, match=r"precedes earliest date where at least 20% of universe assets"):
        cal, eff_start = _resolve_master_calendar(universe, start="2020-01-01")
    assert eff_start == idx2[0]
    assert cal[0] == idx2[0]

    # Case 2: Start date requested as 2020-02-15 -> after 2020-02-03, no warning, eff_start is 2020-02-15
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        cal2, eff_start2 = _resolve_master_calendar(universe, start="2020-02-15")
    assert eff_start2 == pd.Timestamp("2020-02-15")
    # cal2 still includes pre-buffered dates from 2020-02-03 for warmup
    assert cal2[0] == idx2[0]


def test_slice_universe_for_range_temporary_removal():
    idx1 = pd.bdate_range("2020-01-01", periods=50)
    idx2 = pd.bdate_range("2020-03-15", periods=50)  # starts later, after idx1 ends
    universe = {
        "A": make_df(np.ones(len(idx1)), start=str(idx1[0].date())),
        "B": make_df(np.ones(len(idx2)), start=str(idx2[0].date())),
    }

    # Range covering only idx1
    range1 = idx1[:20]
    sliced1 = _slice_universe_for_range(universe, range1)
    assert "A" in sliced1
    assert "B" not in sliced1  # temporarily removed!
    assert len(sliced1["A"]) == 20

    # Range covering idx2
    range2 = idx2[:20]
    sliced2 = _slice_universe_for_range(universe, range2)
    assert "A" not in sliced2  # temporarily removed!
    assert "B" in sliced2
    assert len(sliced2["B"]) == 20


def test_run_walkforward_dynamic_universe_with_late_listed_symbol():
    # Universe of 5 assets:
    # Assets 0..3 have 252 bars (1 year)
    # Asset 4 lists halfway through (at bar 126)
    idx_full = pd.bdate_range("2020-01-01", periods=252)
    idx_late = idx_full[126:]
    universe = {}
    for i in range(4):
        universe[f"A{i}"] = make_df(np.linspace(100, 200, 252), start="2020-01-01")
    universe["LATE"] = make_df(np.linspace(50, 100, len(idx_late)), start=str(idx_late[0].date()))

    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 10}
    # 0.25 year window, 0.25 year step -> 4 folds
    args = MockArgs(window_years=0.25, step_years=0.25, start="2020-01-01")

    folds = run_walkforward(universe, template, params, args)
    # Must evaluate all folds cleanly without truncating early folds!
    assert len(folds) >= 3
    # Check that Fold 0 (where LATE has no bars) ran successfully with finite metrics
    assert np.isfinite(folds[0]["sharpe_ratio"])
    assert folds[0]["total_rebalances"] > 0
    # Fold where LATE is trading should also run successfully
    assert np.isfinite(folds[-1]["sharpe_ratio"])
    assert folds[-1]["total_rebalances"] > 0


# --- L2.34: the baseline arm's deliberate frictionless-trading overrides ---


def _baseline_arm_args(**overrides):
    """An args object shaped like `_run_baseline`'s `baseline_args`
    (`backtester/run_backtest.py:950-959`): a market index bought as a
    frictionless single instrument -- no board lots (`min_shares=0`), no venue
    circuit breakers / T+1 / stamp duty (all three `*_trading` flags False) --
    but still charged the caller's real commission and slippage
    (`--commission-pct` / `--slippage-pct` are deliberately NOT overridden).
    """
    kwargs = dict(
        initial_capital=100_000.0,
        commission_pct=0.0005,
        slippage_pct=0.0005,
        min_shares=0,
        min_weight_change=0.0,
        china_trading=False,
        us_trading=False,
        hk_trading=False,
        window_years=0.2,
        step_years=0.2,
    )
    kwargs.update(overrides)
    return MockArgs(**kwargs)


def _single_symbol_baseline_universe(n_bars=120):
    """A synthetic single-symbol universe -- the exact shape `_run_baseline`
    hands the runner: `load_universe_with_banner([args.baseline_symbol], ...)`
    (`run_backtest.py:932-937`), i.e. ONE column."""
    rng = np.random.default_rng(7)
    closes = 100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, n_bars)))
    return {"IDX": make_df(closes, start="2020-01-01")}


def _sorted_rebalance_report(report):
    return report.sort_values(["date", "symbol"], kind="mergesort").reset_index(drop=True)


def test_baseline_min_weight_change_override_is_inert_for_single_symbol_equal_weight():
    """L2.34: `baseline_args.min_weight_change = 0.0` (`run_backtest.py:956`) is
    INERT for the baseline's actual configuration, and this test pins that fact
    so nobody has to re-derive it by hand.

    The baseline universe is a single symbol, so `equal_weight` targets a
    CONSTANT 1.0, and a fully invested single-asset book's drifted weight is
    also 1.0 (`cur_w = held*price / (cash + held*price)` with cash residual
    ~1e-11 from the fee), hence `delta_w ~ 0` at every rebalance. Both guards
    that could consume the threshold -- the template layer's
    `apply_asset_inertia`/`_sparse_from_daily` and the executor's
    `if min_weight_change > 0.0 and prior_s != 0 and abs(delta_w) < ...`
    (`common/allocation_backtester.py:1571`, `:2151`) -- therefore have nothing
    to suppress. Setting it to 0.05 must change NOTHING, bit for bit.

    Exactness (not `approx`) is the point: the claim being tested is "no change
    at all", so a loose tolerance would be able to pass on a real difference.
    """
    universe = _single_symbol_baseline_universe()
    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 10}

    thresholds = (0.0, 0.05)

    # --- standard mode ---
    std = [
        run_standard(universe, template, params,
                     _baseline_arm_args(min_weight_change=thr))
        for thr in thresholds
    ]
    pd.testing.assert_frame_equal(std[0]["equity_curve"], std[1]["equity_curve"])
    pd.testing.assert_frame_equal(
        _sorted_rebalance_report(std[0]["rebalance_report"]),
        _sorted_rebalance_report(std[1]["rebalance_report"]),
    )
    for key in ("cagr", "sharpe_ratio", "total_turnover"):
        assert std[0][key] == std[1][key], (key, std[0][key], std[1][key])

    # Sanity: the fixture genuinely trades (the entry buy), so the equality
    # above is not vacuous. With `min_shares=0` + a single all-in asset, every
    # later scheduled rebalance is a ~0 delta and fills nothing.
    assert not std[0]["rebalance_report"].empty
    assert (std[0]["rebalance_report"]["symbol"] == "IDX").all()

    # --- walk-forward mode ---
    wf = [
        run_walkforward(universe, template, params,
                        _baseline_arm_args(min_weight_change=thr))
        for thr in thresholds
    ]
    assert len(wf[0]) == len(wf[1]) >= 2, "fixture must produce at least two folds"
    for fold_off, fold_on in zip(wf[0], wf[1]):
        assert fold_off["start_date"] == fold_on["start_date"]
        assert fold_off["end_date"] == fold_on["end_date"]
        for key in ("cagr", "sharpe_ratio", "total_turnover", "total_rebalances"):
            assert fold_off[key] == fold_on[key], (key, fold_off[key], fold_on[key])
        pd.testing.assert_frame_equal(
            _sorted_rebalance_report(fold_off["rebalance_report"]),
            _sorted_rebalance_report(fold_on["rebalance_report"]),
        )

    # The two settings must also agree on the exact trade VALUES, not just the
    # row count -- a report with identical dates but different notionals would
    # mean the threshold did bite somewhere.
    assert wf[0][0]["rebalance_report"]["trade_value"].tolist() == \
        wf[1][0]["rebalance_report"]["trade_value"].tolist()
    assert not wf[0][0]["rebalance_report"].empty


@pytest.mark.parametrize("mode", ["standard", "walkforward"])
def test_baseline_arm_forces_frictionless_trading_but_keeps_commission_and_slippage(
        mode, tmp_path, monkeypatch):
    """L2.34 guardrail: pin the FIVE deliberate overrides `_run_baseline` applies
    to the baseline arm (`run_backtest.py:950-959`) so they cannot drift
    silently, while also pinning what it must NOT touch.

    The five (`min_shares=0`, `min_weight_change=0.0`, `china_trading=False`,
    `us_trading=False`, `hk_trading=False`) exist so a market index quoted in
    thousands of points is actually buyable: board lots / circuit breakers /
    T+1 / stamp duty would otherwise block the trade or manufacture cash drag.
    If someone later "aligns" `min_weight_change` to the main 0.05, this test
    stays GREEN on purpose -- 0.0 is the intended, documented value (and
    `test_baseline_min_weight_change_override_is_inert_for_single_symbol_equal_weight`
    proves it is numerically inert here). But flipping `china_trading` back on,
    restoring board lots, or zeroing commission/slippage for the baseline turns
    it RED: those would change what "excess return vs. the index" means.

    The runner is monkeypatched only to CAPTURE `baseline_args`; the real
    universe load still runs (offline synthetic provider), and `_run_baseline`'s
    own `copy.copy` is asserted not to leak into the main `args`.
    """
    captured = {}

    def fake_runner(universe, template, params, args):
        captured["args"] = args
        captured["universe"] = universe
        return []

    monkeypatch.setattr(backtester.run_backtest, "run_standard", fake_runner)
    monkeypatch.setattr(backtester.run_backtest, "run_walkforward", fake_runner)

    class Args:
        baseline_symbol = "SPY"
        baseline_template = "equal_weight"
        baseline_params = None
        start = "2020-01-01"
        end = "2024-12-31"
        interval = "1d"
        no_cache = True
        initial_capital = 100_000.0
        # The MAIN run's real settings -- deliberately NOT the baseline's.
        min_shares = 100
        min_weight_change = 0.02
        china_trading = True
        us_trading = False
        hk_trading = False
        commission_pct = 0.0005
        slippage_pct = 0.0005

    main_args = Args()
    # Class bodies don't close over the enclosing function's locals, so the
    # parametrized mode is attached afterwards.
    main_args.mode = mode
    _run_baseline(
        main_args, cache_dir=str(tmp_path / "cache"),
        data_kwargs={"provider": "divergent_calendar_test_provider"},
    )

    baseline_args = captured["args"]
    assert baseline_args is not main_args, "baseline must run on a copy, not mutate the main args"

    # 1. No discrete board lots.
    assert baseline_args.min_shares == 0
    # 2. No passive-drift suppression (documented as 0.0; inert for this universe).
    assert baseline_args.min_weight_change == 0.0
    # 3. No market-specific circuit breakers / T+1 / stamp duty.
    assert baseline_args.china_trading is False
    assert baseline_args.us_trading is False
    assert baseline_args.hk_trading is False
    # 4. Friction is NOT zeroed -- the baseline still pays for its fills.
    assert baseline_args.commission_pct == main_args.commission_pct == 0.0005
    assert baseline_args.slippage_pct == main_args.slippage_pct == 0.0005

    # And the overrides never leaked back into the caller's namespace.
    assert main_args.min_shares == 100
    assert main_args.min_weight_change == 0.02
    assert main_args.china_trading is True

    # The captured universe is the single baseline symbol, trimmed to one column.
    assert list(captured["universe"].keys()) == ["SPY"]


# --- L2.37: Persist post-execution actual_weights in walkforward backtests ---


def test_nan_fold_metrics_includes_empty_actual_weights():
    """L2.37: _nan_fold_metrics includes actual_weights DataFrame."""
    from backtester.run_backtest import _nan_fold_metrics
    metrics = _nan_fold_metrics()
    assert "actual_weights" in metrics
    assert isinstance(metrics["actual_weights"], pd.DataFrame)
    assert metrics["actual_weights"].empty


def test_run_walkforward_includes_actual_weights_in_folds():
    """L2.37: run_walkforward returns fold dictionaries containing actual_weights."""
    universe = {
        "A": make_df(np.linspace(100, 200, 252), start="2020-01-01"),
        "B": make_df(np.linspace(100, 150, 252), start="2020-01-01"),
    }
    template = get_template("equal_weight")
    params = {"rebalance_freq_days": 10}
    args = MockArgs(window_years=0.5, step_years=0.25, start="2020-01-01")
    folds = run_walkforward(universe, template, params, args)
    assert len(folds) >= 2
    for f in folds:
        assert "actual_weights" in f
        assert isinstance(f["actual_weights"], pd.DataFrame)
        assert not f["actual_weights"].empty
        assert "A" in f["actual_weights"].columns
        assert "B" in f["actual_weights"].columns


def test_walkforward_writes_walkforward_weights_csv(tmp_path, monkeypatch):
    """L2.37: Walkforward backtest exports post-execution actual_weights to walkforward_weights.csv."""
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, template_name="equal_weight", params={"rebalance_freq_days": 21})
    results_dir = tmp_path / "results_wf"
    cache_dir = tmp_path / "cache_wf"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "AAPL", "MSFT",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--window-years", "0.5",
        "--step-years", "0.25",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    # 1. Verify walkforward_weights.csv exists
    weights_path = results_dir / "walkforward_weights.csv"
    assert weights_path.exists()

    # 2. Load walkforward_weights.csv and verify structure
    df_weights = pd.read_csv(weights_path)
    assert "date" in df_weights.columns
    assert "fold" in df_weights.columns
    assert "AAPL" in df_weights.columns
    assert "MSFT" in df_weights.columns
    assert len(df_weights) > 0

    # 3. Verify folds are ordered 1..N
    unique_folds = list(df_weights["fold"].unique())
    assert unique_folds == list(range(1, len(unique_folds) + 1))

    # 4. Verify post-execution weights sum to approximately 1.0. The FIRST bar
    #    of every fold is all cash: under `next_open` the fold's day-0
    #    instruction is queued and fills on day 1 (`close` was retired
    #    2026-12-08).
    for fold in unique_folds:
        fold_rows = df_weights[df_weights["fold"] == fold]
        assert len(fold_rows) > 0
        total_w = fold_rows["AAPL"] + fold_rows["MSFT"]
        assert total_w.iloc[0] == pytest.approx(0.0)
        assert (total_w.iloc[1:] >= 0.95).all() and (total_w.iloc[1:] <= 1.05).all()

    # 5. Verify scalar metrics in walkforward_report.csv remain scalar
    report_path = results_dir / "walkforward_report.csv"
    assert report_path.exists()
    df_report = pd.read_csv(report_path)
    assert "actual_weights" not in df_report.columns
    assert "rebalance_report" not in df_report.columns
    assert "sharpe_ratio" in df_report.columns
    assert "cagr" in df_report.columns
    assert "total_rebalances" in df_report.columns


def test_walkforward_writes_walkforward_weights_csv_with_lifecycle_on(tmp_path, monkeypatch):
    """Lifecycle-ON variant: prebuffered warmup seeds positions; warmed folds stay fully invested."""
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, template_name="equal_weight", params={"rebalance_freq_days": 21})
    results_dir = tmp_path / "results_wf_pl"
    cache_dir = tmp_path / "cache_wf_pl"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "AAPL", "MSFT",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--window-years", "0.5",
        "--step-years", "0.25",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--enable-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    weights_path = results_dir / "walkforward_weights.csv"
    assert weights_path.exists()
    df_weights = pd.read_csv(weights_path)
    unique_folds = list(df_weights["fold"].unique())
    assert len(unique_folds) >= 2

    # Bar 0 is all cash on EVERY fold: under `next_open` the day-0 instruction is
    # queued and fills on day 1 (`close` was retired 2026-12-08).
    #   * Fold 1 has no warmup AND has to clear the lifecycle entry-confirmation
    #     gate, so it is still flat on day 1 and invested from day 2.
    #   * Fold 2+ has prebuffered warmup: the state machine is already seeded, so
    #     day 1 -- the first bar the queued order can fill on -- is invested.
    # That day-1 difference is exactly what a DOUBLE-simulated fold cannot
    # produce: re-running the state machine over the already-filtered weights
    # re-enters PENDING_ENTRY_CONFIRM and leaves day 1 at 0.0 as well.
    for fold in unique_folds:
        fold_rows = df_weights[df_weights["fold"] == fold]
        assert len(fold_rows) > 0
        total_w = fold_rows["AAPL"] + fold_rows["MSFT"]
        assert (total_w >= 0.0).all() and (total_w <= 1.05).all()
        assert total_w.iloc[0] == pytest.approx(0.0)
        if fold == 1:
            assert total_w.iloc[1] == pytest.approx(0.0)
            assert total_w.iloc[2] > 0.45
        else:
            # Warmed folds are actively invested on the first FILLABLE bar.
            assert total_w.iloc[1] >= 0.45

    # The roll-up lifecycle log must exist AND be populated: one record per
    # (fold bar, symbol). It used to be a header-only file because `eval_records`
    # never survived the eval-window date filter (see `_assert_fold_log_covers_window`).
    lc_path = results_dir / "walkforward_lifecycle_records.csv"
    assert lc_path.exists()
    df_lc = pd.read_csv(lc_path)
    assert len(df_lc) > 0, "walkforward_lifecycle_records.csv is empty -- eval_records filter regression"
    assert len(df_lc) == 2 * len(df_weights), (
        f"expected one record per (fold bar, symbol) = 2x{len(df_weights)}, got {len(df_lc)}"
    )
    assert set(df_lc["fold"].unique()) == set(unique_folds)
    for fold in unique_folds:
        assert len(df_lc[df_lc["fold"] == fold]) == 2 * len(df_weights[df_weights["fold"] == fold])

    # Also verify lifecycle_ab_comparison.csv was generated
    ab_path = results_dir / "lifecycle_ab_comparison.csv"
    assert ab_path.exists()
    df_ab = pd.read_csv(ab_path)
    assert len(df_ab) == len(unique_folds)
    assert "sharpe_on" in df_ab.columns
    assert "sharpe_off" in df_ab.columns
    assert "sharpe_sign_reversal" in df_ab.columns


def test_walkforward_fold_weights_are_simulated_exactly_once(tmp_path, monkeypatch):
    """ROOT-CAUSE REGRESSION: one lifecycle simulation per fold, not two.

    The bug: `eval_records` was built by comparing two different date spellings --
    `set(eval_index.astype(str))` -> `{'2021-12-06'}` against
    `str(rec["date"])` -> `'2021-12-06 00:00:00'` -- so the filter always matched
    NOTHING and every fold passed an EMPTY list to `run_allocation_backtest`.
    Empty means "no records supplied" (F4), so the engine RE-SIMULATED the already
    pre-buffer-warmed weights: a second `guard_latency_bars` confirmation pass that
    cleared the seeded day-0 row to 0.0 and left `walkforward_lifecycle_records.csv`
    header-only.

    This test distinguishes "simulated once" from "simulated twice" positively, from
    the engine's own inputs, instead of trusting the resulting numbers:
      1. every lifecycle-ON fold must hand the engine a NON-EMPTY record list whose
         day set is exactly the fold's own bar window;
      2. replaying the state machine over the very weights the engine received must
         CHANGE them (otherwise this fixture cannot tell 1x from 2x and the test
         would be vacuous) -- and the fold's published weights must show the
         SINGLE-simulation shape (invested on day 0), not the re-simulated one
         (0.0 on day 0);
      3. `walkforward_lifecycle_records.csv` must carry exactly one row per
         (fold bar, symbol) -- the number the fold logs add up to.
    """
    from common.position_lifecycle import resolve_position_lifecycle_config, simulate_position_lifecycle

    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(
        strategy_path,
        template_name="inverse_volatility",
        params={"vol_lookback": 120, "rebalance_freq_days": 21},
    )
    results_dir = tmp_path / "results_once"
    cache_dir = tmp_path / "cache_once"
    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "AAPL", "MSFT",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--window-years", "1.0",
        "--step-years", "0.5",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--enable-position-lifecycle",
        # Serial on purpose: the spy below must observe the real fold calls.
        "--n-jobs", "1",
    ]

    calls = []
    real_run_allocation_backtest = backtester.run_backtest.run_allocation_backtest

    def _spy(universe, weights, **kwargs):
        calls.append({
            "universe": universe,
            "weights": weights.copy(),
            "enable": kwargs.get("enable_position_lifecycle", False),
            "records": kwargs.get("lifecycle_records"),
        })
        return real_run_allocation_backtest(universe, weights, **kwargs)

    monkeypatch.setattr(backtester.run_backtest, "run_allocation_backtest", _spy)
    monkeypatch.setattr(sys, "argv", argv)
    main()

    df_weights = pd.read_csv(results_dir / "walkforward_weights.csv")
    n_folds = int(df_weights["fold"].max())
    on_calls = [c for c in calls if c["enable"]]
    assert len(on_calls) == n_folds, (
        f"expected exactly one lifecycle-ON engine call per fold (no A/B arm), got "
        f"{len(on_calls)} for {n_folds} folds"
    )

    # (1) Every fold's log survives the eval-window filter, and covers that window.
    for c in on_calls:
        records = c["records"]
        assert records, (
            "a fold handed an EMPTY lifecycle record list to the engine: the eval-window "
            "date filter dropped every record, so the engine re-simulates the weights"
        )
        fold_days = {str(d)[:10] for d in c["weights"].index}
        assert {str(r["date"])[:10] for r in records} == fold_days
        assert len(records) == c["weights"].shape[0] * c["weights"].shape[1]

    # (2) 1x vs 2x is distinguishable on THIS fixture, and the published weights are 1x.
    probe = on_calls[-1]
    half = probe["weights"].sum(axis=1)
    cfg = resolve_position_lifecycle_config({"vol_lookback": 120, "rebalance_freq_days": 21})
    re_simulated, _ = simulate_position_lifecycle(
        universe=probe["universe"],
        target_weights=probe["weights"],
        cfg=cfg,
        market="other",  # no --china/--us/--hk-trading in argv
    )
    re_sim_total = re_simulated.sum(axis=1).reindex(half.index)
    assert not re_sim_total.empty
    assert (re_sim_total - half).abs().max() > 0.05, (
        "fixture cannot distinguish single from double simulation -- the assertion below "
        "would be meaningless"
    )

    last_fold = df_weights[df_weights["fold"] == n_folds]
    last_total = last_fold["AAPL"] + last_fold["MSFT"]
    # Single simulation: the WARMED WEIGHTS are invested on day 0. Double: the
    # state machine re-enters PENDING_ENTRY_CONFIRM and they start at (or near) 0.
    assert half.iloc[0] >= 0.95
    assert re_sim_total.iloc[0] < 0.05
    # The published fold's first FILLABLE bar is day 1 -- day 0 is always cash
    # under `next_open` (`close` retired 2026-12-08) -- so that is the bar the
    # double-simulation signature shows up on.
    assert last_total.iloc[0] == pytest.approx(0.0)
    assert last_total.iloc[1] >= 0.90, (
        "the published fold is flat on its first fillable bar -- that is the "
        "double-simulation signature (seeded row wiped by a second "
        "entry-confirmation pass)"
    )

    # (3) The roll-up artifact carries exactly the fold logs' rows.
    df_lc = pd.read_csv(results_dir / "walkforward_lifecycle_records.csv")
    assert len(df_lc) > 0
    assert len(df_lc) == 2 * len(df_weights)
    assert len(df_lc) == sum(len(c["records"]) for c in on_calls)


# --- §3 backtest_research_impl.md: strategy dump & run manifest test suite ---


def test_run_backtest_dumps_effective_strategy_json_in_results_dir(tmp_path, monkeypatch):
    dump_source = os.path.join(
        _PROJECT_ROOT,
        "pipeline",
        "research_strategy",
        "results",
        "strategy_dumps",
        "chan_four_state_blend_strategy.json",
    )
    if os.path.exists(dump_source):
        with open(dump_source, "r", encoding="utf-8") as f:
            strategy_content = json.load(f)
    else:
        strategy_content = {
            "template_name": "chan_four_state_blend",
            "params": {"cfsb_target_vol": 0.12},
            "research_strategy_spec": {
                "strategy_key": "chan_four_state_blend",
                "entry_data": {
                    "name": "Chan Four-State Risk-Managed Blend Strategy",
                    "type": "class",
                    "class_name": "ChanFourStateBlendStrategy",
                    "parameters": {"cfsb_target_vol": 0.12},
                },
            },
        }

    strategy_path = tmp_path / "strategy.json"
    with open(strategy_path, "w", encoding="utf-8") as f:
        json.dump(strategy_content, f)

    with open(strategy_path, "rb") as f:
        original_bytes = f.read()

    results_dir = tmp_path / "results_dump"
    cache_dir = tmp_path / "cache"

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--strategy-params", '{"cfsb_target_vol": 0.99, "blend_max_assets_per_sector": 20}',
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--data-provider", "synthetic",
        "--universe", "SPY", "QQQ",
        "--start", "2023-01-01",
        "--end", "2023-06-30",
        "--no-plots",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    dump_path = results_dir / "strategy_dump.json"
    assert dump_path.exists()

    with open(dump_path, "r", encoding="utf-8") as f:
        dump_data = json.load(f)

    assert dump_data["params"]["cfsb_target_vol"] == 0.99
    assert dump_data["research_strategy_spec"]["entry_data"]["parameters"]["cfsb_target_vol"] == 0.99
    # `research_strategy` was a duplicate of `research_strategy_spec` that nothing read
    # (`load_strategy_file` validates the `_spec` key only) -- it must not come back.
    assert "research_strategy" not in dump_data
    assert dump_data["cli_strategy_params_override"] == {
        "cfsb_target_vol": 0.99,
        "blend_max_assets_per_sector": 20,
    }

    # Original input strategy.json on disk was NOT mutated
    with open(strategy_path, "rb") as f:
        assert f.read() == original_bytes

    # Assert dump can be loaded again as --strategy-file
    loaded_dump = load_strategy_file(str(dump_path))
    assert loaded_dump["params"]["cfsb_target_vol"] == 0.99


def test_main_optimize_dumps_best_params(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(
        strategy_path,
        template_name="equal_weight",
        params={"lookback": 10, "rebalance_freq_days": 21},
    )
    results_dir = tmp_path / "results_opt"
    cache_dir = tmp_path / "cache"

    best_params = {"lookback": 63, "top_k": 2, "rebalance_freq_days": 10}
    from common.allocation_backtester import REBALANCE_REPORT_COLUMNS

    dummy_opt_result = {
        "trusted": True,
        "best_params": best_params,
        "best_result": {
            "sharpe_ratio": 2.1,
            "cagr": 0.25,
            "max_drawdown": 0.05,
            "calmar_ratio": 5.0,
            "win_rate": 0.6,
            "profit_factor": 1.5,
            "total_rebalances": 8,
            "total_turnover": 1.2,
            "equity_curve": pd.DataFrame(
                {"equity": [100.0, 105.0]},
                index=pd.bdate_range("2023-01-01", periods=2),
            ),
            "actual_weights": pd.DataFrame(
                {"SPY": [0.5, 0.5], "QQQ": [0.5, 0.5]},
                index=pd.bdate_range("2023-01-01", periods=2),
            ),
            "rebalance_report": pd.DataFrame(columns=REBALANCE_REPORT_COLUMNS),
        },
        "ers_percentile": 0.98,
        "ers_passed": True,
        "n_trials": 12,
        "ers": {"p_value": 0.01},
    }

    monkeypatch.setattr(
        backtester.run_backtest,
        "optimize_template",
        lambda *args, **kwargs: dummy_opt_result,
    )
    monkeypatch.setattr(
        backtester.run_backtest,
        "optimize_allocation_params",
        lambda *args, **kwargs: dummy_opt_result,
        raising=False,
    )

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "QQQ",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--start", "2023-01-01",
        "--end", "2023-06-30",
        "--optimize",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--no-plots",
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    dump_path = results_dir / "strategy_dump.json"
    assert dump_path.exists()
    with open(dump_path, "r", encoding="utf-8") as f:
        dump_data = json.load(f)

    assert dump_data["params"] == best_params
    assert dump_data["cli_strategy_params_override"] == {}

    manifest_path = results_dir / "run_manifest.json"
    assert manifest_path.exists()
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    # No `effective_params_subset` field exists in the manifest schema (§1) -- effective params
    # live in strategy_dump.json, which the assertion above already pins to best_params.
    assert "effective_params_subset" not in manifest


def test_run_manifest_written_for_standard_and_walkforward(tmp_path, monkeypatch):
    import hashlib
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(
        strategy_path,
        template_name="equal_weight",
        params={"rebalance_freq_days": 21},
    )

    # 1. Standard mode
    results_dir_std = tmp_path / "20261025_091500" / "06_ablate" / "baseline"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # HERMETIC CACHE FINGERPRINT (the point of this fixture setup):
    # `main()` records the *configured* cache file -- `<--cache-dir>/cache.duckdb` if that
    # file exists, else `<DATA_DIR>/cache.duckdb` -- plus `db_used`, which says whether this
    # run actually read/wrote it (False for a synthetic provider, which never constructs
    # `DuckDBCache`). Under pytest the DuckDBCache writable-open
    # guard (`common/duckdb_cache.py::refuse_production_cache_path`) forbids opening the
    # production cache, AND a synthetic-provider run never constructs DuckDBCache at all
    # (`CachedDataProvider.__init__` skips it when `is_synthetic_provider` is true), so nothing
    # ever materializes a `cache.duckdb` under `--cache-dir`. Without a stand-in file the
    # manifest would stat the REAL repo cache -- gitignored and absent on CI/fresh clones --
    # which is both non-hermetic and a hard failure there.
    # So: pre-create a genuine (empty) DuckDB database at `<--cache-dir>/cache.duckdb`. It is
    # chosen as `db_path` by `main()`'s existence check, and it is never opened by this run
    # (synthetic provider bypasses the cache), so an unreadable stand-in could not mask a bug --
    # it is a real DuckDB file anyway. DATA_DIR is simultaneously pointed at an empty tmp dir so
    # that if the stand-in is ever no longer picked up, the assertions below fail loudly instead
    # of silently reading the developer's real cache.
    import duckdb
    stand_in_db = cache_dir / "cache.duckdb"
    duckdb.connect(str(stand_in_db)).close()
    monkeypatch.setattr(backtester.run_backtest, "DATA_DIR", str(tmp_path / "no_real_cache_here"))

    argv_std = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "QQQ",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--start", "2023-01-01",
        "--end", "2023-06-30",
        "--results-dir", str(results_dir_std),
        "--cache-dir", str(cache_dir),
        "--no-plots",
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv_std)
    main()

    manifest_std_path = results_dir_std / "run_manifest.json"
    assert manifest_std_path.exists()
    with open(manifest_std_path, "r", encoding="utf-8") as f:
        man_std = json.load(f)

    assert man_std["schema_version"] in (1, "1.0", "1")
    assert man_std["status"] == "completed"
    assert man_std["completed_at_utc"] is not None
    assert man_std["run_ts"] == "20261025_091500"
    assert man_std["group"] == "06_ablate"
    assert man_std["mode"] == "standard"

    with open(results_dir_std / "strategy_dump.json", "rb") as f:
        expected_sha_std = hashlib.sha256(f.read()).hexdigest()
    assert man_std["strategy_dump_sha256"] == expected_sha_std

    # The recorded cache fingerprint must describe the stand-in cache actually used by this
    # run (hermetic `tmp_path`), not the developer's real `data/cache.duckdb`.
    assert man_std["db_path"] == str(cache_dir / "cache.duckdb")
    db_size_std = man_std.get("db_size_bytes") if "db_size_bytes" in man_std else man_std.get("data_source", {}).get("db_size_bytes")
    db_mtime_std = man_std.get("db_mtime_iso") if "db_mtime_iso" in man_std else man_std.get("data_source", {}).get("db_mtime_iso")
    assert isinstance(db_size_std, int) and db_size_std > 0, db_size_std
    assert db_size_std == os.path.getsize(cache_dir / "cache.duckdb")
    assert isinstance(db_mtime_std, str) and db_mtime_std
    # ISO-8601, e.g. "2026-10-25T09:15:00.123456"
    assert datetime.datetime.fromisoformat(db_mtime_std) is not None

    std_artifact_names = [a["name"] for a in man_std["artifacts"]]
    assert "run.log" not in std_artifact_names
    # The manifest must not list itself: a file cannot truthfully report its own post-write
    # size from a pre-write scan, so it is excluded by contract (same design rationale as
    # run.log -- see docs/backtest_research_impl.md §1 Phase-2 rules).
    assert "run_manifest.json" not in std_artifact_names
    assert "strategy_dump.json" in std_artifact_names
    assert "backtest_equity.csv" in std_artifact_names
    for a in man_std["artifacts"]:
        assert a["bytes"] == os.path.getsize(results_dir_std / a["name"]), a["name"]

    # `db_path` / `db_size_bytes` / `db_mtime_iso` describe the *configured* cache file;
    # `db_used` says whether this run actually touched it. A synthetic run constructs no
    # DuckDBCache at all, so the honest combination is "configured and non-null, but unused".
    assert man_std["db_used"] is False

    # Standard metrics must have all 6 keys with value None
    assert man_std["metrics"] == {
        "sharpe": None,
        "cagr": None,
        "max_drawdown": None,
        "calmar": None,
        "n_folds": None,
        "deflated_sharpe": None,
    }

    # 2. Walkforward mode
    results_dir_wf = tmp_path / "20261025_091500" / "06_ablate" / "wf_run"
    argv_wf = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "QQQ",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--start", "2022-01-01",
        "--end", "2024-06-30",
        "--window-years", "1.0",
        "--step-years", "0.5",
        "--results-dir", str(results_dir_wf),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv_wf)
    main()

    manifest_wf_path = results_dir_wf / "run_manifest.json"
    assert manifest_wf_path.exists()
    with open(manifest_wf_path, "r", encoding="utf-8") as f:
        man_wf = json.load(f)

    assert man_wf["schema_version"] in (1, "1.0", "1")
    assert man_wf["status"] == "completed"
    assert man_wf["completed_at_utc"] is not None
    assert man_wf["run_ts"] == "20261025_091500"
    assert man_wf["group"] == "06_ablate"
    assert man_wf["mode"] == "walkforward"

    with open(results_dir_wf / "strategy_dump.json", "rb") as f:
        expected_sha_wf = hashlib.sha256(f.read()).hexdigest()
    assert man_wf["strategy_dump_sha256"] == expected_sha_wf

    wf_artifact_names = [a["name"] for a in man_wf["artifacts"]]
    assert "run.log" not in wf_artifact_names
    assert "run_manifest.json" not in wf_artifact_names
    assert "strategy_dump.json" in wf_artifact_names
    assert "walkforward_summary.json" in wf_artifact_names
    for a in man_wf["artifacts"]:
        assert a["bytes"] == os.path.getsize(results_dir_wf / a["name"]), a["name"]

    # `db_used` survives Phase 2 (read-modify-write of the same manifest object).
    assert man_wf["db_used"] is False

    # Walkforward metrics: all 6 keys non-null and matching walkforward_summary.json
    with open(results_dir_wf / "walkforward_summary.json", "r", encoding="utf-8") as f:
        wf_summary = json.load(f)

    for k in ("sharpe", "cagr", "max_drawdown", "calmar", "n_folds", "deflated_sharpe"):
        assert man_wf["metrics"][k] is not None, f"metric {k} was unexpectedly None"

    assert man_wf["metrics"]["sharpe"] == wf_summary["mean_sharpe_ratio"]
    assert man_wf["metrics"]["cagr"] == wf_summary["mean_cagr"]
    assert man_wf["metrics"]["max_drawdown"] == wf_summary["mean_max_drawdown"]
    assert man_wf["metrics"]["calmar"] == wf_summary["mean_calmar_ratio"]
    assert man_wf["metrics"]["n_folds"] == wf_summary["n_folds"]
    assert man_wf["metrics"]["deflated_sharpe"] == wf_summary["deflated_sharpe_ratio"]


def test_run_manifest_skeleton_survives_midrun_failure(tmp_path, monkeypatch):
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(
        strategy_path,
        template_name="equal_weight",
        params={"rebalance_freq_days": 21},
    )
    results_dir = tmp_path / "20261025_091500" / "06_ablate" / "crash_test"
    cache_dir = tmp_path / "cache"

    def _crash_walkforward(*args, **kwargs):
        raise RuntimeError("synthetic crash")

    monkeypatch.setattr(backtester.run_backtest, "run_walkforward", _crash_walkforward)

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "QQQ",
        "--data-provider", "synthetic",
        "--mode", "walkforward",
        "--start", "2023-01-01",
        "--end", "2023-06-30",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
    ]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(RuntimeError, match="synthetic crash"):
        main()

    # Skeleton files must survive on disk
    dump_path = results_dir / "strategy_dump.json"
    manifest_path = results_dir / "run_manifest.json"
    assert dump_path.exists()
    assert manifest_path.exists()

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    assert manifest["status"] == "running"
    assert manifest["completed_at_utc"] is None
    # Phase 1 lists the one artifact that already exists at skeleton time -- the effective
    # strategy dump -- with its real byte count (run.log is never listed: shell `tee` writes
    # it after this process exits; see docs/backtest_research_impl.md §1 Phase-2 rule 4).
    assert [a["name"] for a in manifest["artifacts"]] == ["strategy_dump.json"]
    assert manifest["artifacts"][0]["bytes"] == os.path.getsize(dump_path)
    assert manifest["artifacts"][0]["bytes"] > 0
    assert manifest["metrics"] == {
        "sharpe": None,
        "cagr": None,
        "max_drawdown": None,
        "calmar": None,
        "n_folds": None,
        "deflated_sharpe": None,
    }
    assert manifest["db_path"] is not None
    assert manifest["db_used"] is False
    assert manifest["cli_overrides"] == {}
    assert manifest["strategy_dump_sha256"] is not None


def test_run_manifest_records_cli_args(tmp_path, monkeypatch):
    """The manifest must record the CLI that produced the run (`cli_args.argv` +
    `cli_args.options`), because `--cash-sweep-rate 0.015` was previously echoed by NO
    artifact at all: a 1.5%-vs-0% cash-yield difference between two arms could only be
    asserted in prose, never verified from disk.

    Hermetic pattern copied from `test_run_manifest_written_for_standard_and_walkforward`:
    stand-in DuckDB at `<--cache-dir>/cache.duckdb` + `DATA_DIR` pointed at an empty tmp dir,
    synthetic provider, no network.
    """
    import duckdb

    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, template_name="equal_weight", params={"rebalance_freq_days": 21})
    results_dir = tmp_path / "20261025_091500" / "06_ablate" / "cli_args"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    duckdb.connect(str(cache_dir / "cache.duckdb")).close()
    monkeypatch.setattr(backtester.run_backtest, "DATA_DIR", str(tmp_path / "no_real_cache_here"))

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "QQQ",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--start", "2023-01-01",
        "--end", "2023-06-30",
        "--cash-sweep-rate", "0.015",
        "--strategy-params", '{"cfsb_dd_reduce_thresh": 10.0}',
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--no-plots",
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)

    # Snapshot the Phase-1 skeleton *before* Phase 2 rewrites the same file, so the
    # "both phases carry the same cli_args" assertion compares real on-disk artifacts
    # rather than two in-memory readings of the final file.
    snapshots = {}
    real_finalize = backtester.run_backtest._finalize_run_manifest

    def _spy_finalize(manifest_path, **kwargs):
        path = (
            os.path.join(manifest_path, "run_manifest.json")
            if os.path.isdir(manifest_path)
            else manifest_path
        )
        with open(path, "r", encoding="utf-8") as f:
            snapshots["phase1"] = json.load(f)
        return real_finalize(manifest_path, **kwargs)

    monkeypatch.setattr(backtester.run_backtest, "_finalize_run_manifest", _spy_finalize)

    main()

    manifest_path = results_dir / "run_manifest.json"
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    cli_args = manifest["cli_args"]
    options = cli_args["options"]

    # 1. argv is the verbatim fallback of record.
    assert cli_args["argv"] == argv[1:]

    # 2. The exact gap this field closes: the cash-sweep assumption is now on disk, as a
    #    JSON *number* (not the string "0.015" the operator typed on the command line).
    assert options["cash_sweep_rate"] == 0.015
    assert isinstance(options["cash_sweep_rate"], float)
    assert not isinstance(options["cash_sweep_rate"], str)
    assert json.dumps(options["cash_sweep_rate"]) == "0.015"

    # 3. Types survive: numbers stay numbers, booleans stay booleans, nulls stay null.
    assert options["mode"] == "standard" and isinstance(options["mode"], str)
    assert options["window_years"] == 1.0 and isinstance(options["window_years"], float)
    assert options["step_years"] == 0.5 and isinstance(options["step_years"], float)
    assert options["data_provider"] == "synthetic"
    assert options["start"] == "2023-01-01"
    assert options["end"] == "2023-06-30"
    assert options["min_shares"] == 1 and isinstance(options["min_shares"], int)
    assert options["china_trading"] is False
    assert options["baseline_symbol"] is None
    assert options["universe"] == ["SPY", "QQQ"]

    # 4. `--strategy-params` is a JSON string on the CLI and must round-trip as an OBJECT.
    assert options["strategy_params"] == {"cfsb_dd_reduce_thresh": 10.0}

    # Derivation is mechanical (sorted `vars(namespace)`), so keys cannot drift from flags.
    assert list(options) == sorted(options)

    # 5. Phase 1 and Phase 2 must record the identical block -- `cli_args` is known before
    #    the run, so Phase 2 only preserves it (read-modify-write), never re-derives it.
    assert snapshots["phase1"]["status"] == "running"
    assert snapshots["phase1"]["cli_args"] == cli_args

    # 6. `_artifact_sizes` exclusions are untouched by this addition.
    artifact_names = [a["name"] for a in manifest["artifacts"]]
    assert "run.log" not in artifact_names
    assert "run_manifest.json" not in artifact_names


def test_run_manifest_cli_args_defaults_and_malformed_strategy_params(tmp_path, monkeypatch):
    """Two facts that must both hold, and that a "record only what was passed" design would
    get wrong:

    (a) an OMITTED flag is still recorded, with its real default (`None` = cash yield off) --
        otherwise "0% cash yield" and "manifest from an older build" look identical;
    (b) malformed `--strategy-params` never crashes the manifest writer and is stored as the
        raw string. DISCLOSED: `main()` itself rejects malformed `--strategy-params` earlier
        with `ValueError("Failed to parse --strategy-params JSON string: ...")` (a
        pre-existing CLI guard, deliberately unchanged here), so (b) is exercised at the
        manifest-writer level -- which is the level `cli_args` guarantees.
    """
    import argparse
    import duckdb

    from backtester.run_backtest import (
        _cli_args_payload,
        _dump_run_manifest,
        _finalize_run_manifest,
    )

    # (a) real run, `--cash-sweep-rate` / `--borrow-fee-annual` omitted.
    strategy_path = tmp_path / "strategy.json"
    _write_strategy_file(strategy_path, template_name="equal_weight", params={"rebalance_freq_days": 21})
    results_dir = tmp_path / "20261025_091500" / "06_ablate" / "cli_args_defaults"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    duckdb.connect(str(cache_dir / "cache.duckdb")).close()
    monkeypatch.setattr(backtester.run_backtest, "DATA_DIR", str(tmp_path / "no_real_cache_here"))

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "QQQ",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--start", "2023-01-01",
        "--end", "2023-06-30",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--no-plots",
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    with open(results_dir / "run_manifest.json", "r", encoding="utf-8") as f:
        manifest = json.load(f)

    options = manifest["cli_args"]["options"]
    assert "cash_sweep_rate" in options
    assert options["cash_sweep_rate"] is None
    assert "borrow_fee_annual" in options and options["borrow_fee_annual"] is None
    assert options["strategy_params"] is None
    assert manifest["status"] == "completed"

    # (b) malformed JSON -> raw string, no exception, and it survives Phase 2.
    malformed = "{cfsb_dd_reduce_thresh: not json"
    ns = argparse.Namespace(strategy_params=malformed, cash_sweep_rate=0.015, mode="standard")
    payload = _cli_args_payload(ns)
    assert payload["options"]["strategy_params"] == malformed
    assert payload["options"]["cash_sweep_rate"] == 0.015

    bad_dir = str(tmp_path / "20261025_091500" / "06_ablate" / "malformed")
    path = _dump_run_manifest(
        bad_dir,
        mode="standard",
        group="06_ablate",
        strategy_name="probe",
        strategy_file=str(strategy_path),
        strategy_dump_path=os.path.join(bad_dir, "missing_dump.json"),
        db_path=str(cache_dir / "cache.duckdb"),
        db_used=False,
        cli_args=payload,
    )
    _finalize_run_manifest(path, metrics=None, artifacts=[])
    with open(path, "r", encoding="utf-8") as f:
        bad_manifest = json.load(f)
    assert bad_manifest["cli_args"]["options"]["strategy_params"] == malformed
    assert bad_manifest["status"] == "completed"


def test_main_optimize_empty_param_grid_keeps_original_params(tmp_path, monkeypatch, capsys):
    from common.allocation_backtester import REBALANCE_REPORT_COLUMNS

    strategy_path = tmp_path / "strategy.json"
    original_params = {"cfsb_target_vol": 0.42}
    _write_strategy_file(
        strategy_path,
        template_name="chan_four_state_blend",
        params=original_params,
        research_strategy_spec={
            "strategy_key": "chan_four_state_blend",
            "entry_data": {
                "name": "Chan Four-State Risk-Managed Blend Strategy",
                "type": "class",
                "class_name": "ChanFourStateBlendStrategy",
                "parameters": original_params,
            },
        },
    )
    results_dir = tmp_path / "results_empty_grid"
    cache_dir = tmp_path / "cache"

    dummy_opt_result = {
        "trusted": True,
        "best_params": {},
        "best_result": {
            "sharpe_ratio": 1.2,
            "cagr": 0.15,
            "total_rebalances": 5,
            "total_turnover": 0.8,
            "equity_curve": pd.DataFrame(
                {"equity": [100.0, 105.0]},
                index=pd.bdate_range("2023-01-01", periods=2),
            ),
            "actual_weights": pd.DataFrame(
                {"SPY": [0.5, 0.5], "QQQ": [0.5, 0.5]},
                index=pd.bdate_range("2023-01-01", periods=2),
            ),
            "rebalance_report": pd.DataFrame(columns=REBALANCE_REPORT_COLUMNS),
        },
        "ers_percentile": 0.95,
        "ers_passed": True,
        "n_trials": 1,
        "ers": {"p_value": 0.01},
    }

    monkeypatch.setattr(
        backtester.run_backtest,
        "optimize_template",
        lambda *args, **kwargs: dummy_opt_result,
    )
    monkeypatch.setattr(
        backtester.run_backtest,
        "optimize_allocation_params",
        lambda *args, **kwargs: dummy_opt_result,
        raising=False,
    )

    argv = [
        "run_backtest.py",
        "--strategy-file", str(strategy_path),
        "--universe", "SPY", "QQQ",
        "--data-provider", "synthetic",
        "--mode", "standard",
        "--start", "2023-01-01",
        "--end", "2023-06-30",
        "--optimize",
        "--results-dir", str(results_dir),
        "--cache-dir", str(cache_dir),
        "--no-plots",
        "--no-position-lifecycle",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    dump_path = results_dir / "strategy_dump.json"
    assert dump_path.exists()
    with open(dump_path, "r", encoding="utf-8") as f:
        dump_data = json.load(f)

    # Effective params must NOT be wiped to {}
    assert dump_data["params"]["cfsb_target_vol"] == 0.42

    # optimize_report.json must be written with best_params == {}
    opt_report_path = results_dir / "optimize_report.json"
    assert opt_report_path.exists()
    with open(opt_report_path, "r", encoding="utf-8") as f:
        opt_report = json.load(f)
    assert opt_report["best_params"] == {}

    captured = capsys.readouterr()
    assert "WARNING: --optimize produced an empty best_params" in captured.out





# --------------------------------------------------------------------------- #
# L2.63 -- `--lifecycle-enable-market-breadth` (parity: ON by default, `--no-` opt-out)
# --------------------------------------------------------------------------- #
#
# Gate 5 (「宏观冲力爆量突破」) needs THREE things: a breadth value >= 0.60, a
# volume/ma20 ratio >= 1.5, and a positive model target on a FLAT/PENDING_ENTRY
# asset. The backtest data path used to supply NONE of the first (no
# `market_breadths` argument was ever passed), so the confluence leg was dead
# code in every backtest while `scripts/run_live_strategy.py:7881` fed it on
# every bar. That is a backtest/live parity DEFECT (AGENTS Rule 11), so the
# supply is now ON by default and the divergence is opt-in. These tests pin both
# halves of the contract:
#   * ON (the default) -- a non-None series reaches the simulator and a real
#     confluence BUY appears end-to-end through `run_standard`;
#   * `--no-lifecycle-enable-market-breadth` (=`lifecycle_enable_market_breadth
#     False`) -- the series is `None`, the builder is never even called, gate 5
#     stays inert and the run reproduces the pre-alignment baseline exactly.


class _OneShotTargetTemplate:
    """Emits exactly ONE 0.30 target row (S0 on `bar`), NaN everywhere else."""

    name = "one_shot"

    def __init__(self, bar: int):
        self.bar = bar

    def generate_weights(self, universe, params):
        n = len(next(iter(universe.values())))
        dates = next(iter(universe.values())).index
        weights = pd.DataFrame(np.nan, index=dates, columns=list(universe.keys()))
        weights.loc[dates[self.bar], "S0"] = 0.30
        return weights

    def explain_weights(self, params):        # pragma: no cover - not used here
        return "one-shot target"

    def warmup_bars(self, params):
        return 0


def _breadth_universe(n=70, surge_bar=60, with_volume=True):
    """5 strictly rising symbols; S0 gets a 2.33x volume surge on `surge_bar`.

    Rising closes keep breadth at 1.0 from bar 49 on (all five above their SMA50),
    and `(19 * 1000 + 2500) / 20 = 1075` gives a 2.33x ratio: over the 1.5x
    confluence hurdle, under the 2.5x STANDALONE-surge hurdle, so any gate-5 BUY
    observed here is provably the confluence leg.
    """
    universe = {}
    for i in range(5):
        sym = f"S{i}"
        df = make_df(np.linspace(100.0, 159.0, n) + i, start="2020-01-01")
        if with_volume:
            df["Volume"] = 1000.0
            if sym == "S0":
                df.iloc[surge_bar, df.columns.get_loc("Volume")] = 2500.0
        universe[sym] = df
    return universe


def _gate5_reasons(result):
    return [
        rec for rec in (result.get("lifecycle_records") or [])
        if "宏观冲力爆量突破" in str(rec.get("reason", ""))
    ]


def _strip_cost_anchor_audit(records):
    """Drop the (Phase C) `entry_anchor_*` audit keys from lifecycle records.

    `--cost-anchor` stamps `entry_anchor_price` / `entry_anchor_source` on EVERY
    BUY record, in both arms, so a decision log produced without the knob is no
    longer byte-identical to one produced with it -- the difference is exactly
    those two additive keys. Comparisons that pin WEIGHTS/DECISIONS therefore
    strip them; `_cost_anchor_values` below checks that they still agree on the
    number (which is why the bare-simulator baseline in
    `test_no_flag_restores_previous_behaviour` is handed the same fill anchor --
    the retired `close` mode is gone, so the decision close is NOT the fill).
    """
    return [
        {k: v for k, v in rec.items() if not str(k).startswith("entry_anchor_")}
        for rec in records
    ]


def _cost_anchor_values(records):
    return [rec.get("entry_anchor_price") for rec in records if rec.get("action") == "BUY"]


def run_allocation_backtest_for_test(universe, weights, records):
    """Run the engine directly with the pre-alignment data supply pinned off."""
    from common.allocation_backtester import run_allocation_backtest

    return run_allocation_backtest(
        universe,
        weights,
        initial_capital=100_000.0,
        commission_pct=0.0,
        slippage_pct=0.0,
        min_shares=1,
        min_weight_change=0.0,
        enable_position_lifecycle=True,
        lifecycle_records=records,
        enable_market_breadth=False,
    )


def test_market_breadth_on_by_default_supplies_series(monkeypatch):
    """Default run (`args` with NO breadth attribute at all) supplies a real series.

    The point of the parity default: an operator who passes nothing gets the
    same class of input the live runner passes on every bar, so gate 5 is
    evaluable -- not silently inert.
    """
    import common.position_lifecycle as pl

    seen = []
    real_sim = pl.simulate_position_lifecycle

    def spy(*args, **kwargs):
        seen.append(kwargs.get("market_breadths", "<<MISSING>>"))
        return real_sim(*args, **kwargs)

    monkeypatch.setattr(pl, "simulate_position_lifecycle", spy)

    universe = _breadth_universe()
    template = _OneShotTargetTemplate(bar=60)

    # An args namespace that predates this flag entirely (no attribute at all):
    # the resolved default is the one that matters.
    default_on = run_standard(universe, template, {}, MockArgs())

    assert len(seen) == 1
    series = seen[0]
    assert series is not None, "the default must supply the series, not None"
    assert isinstance(series, pd.Series), f"expected a breadth Series, got {type(series)}"
    assert not series.empty
    # Breadth is 1.0 on the entry bar (all five symbols above their SMA50).
    assert float(series.iloc[60]) == pytest.approx(1.0)

    # ... and gate 5's confluence leg can therefore fire on the default path.
    buys = _gate5_reasons(default_on)
    assert buys, "gate 5 must be reachable without any opt-in flag"
    assert buys[0]["action"] == "BUY"
    assert buys[0]["symbol"] == "S0"
    assert buys[0]["detail_reason"]["market_breadth"] == pytest.approx(1.0)
    assert 1.5 <= buys[0]["detail_reason"]["vol_ratio"] < 2.5


def test_no_flag_restores_previous_behaviour(monkeypatch):
    """`--no-lifecycle-enable-market-breadth` reproduces the pre-alignment baseline.

    The opt-out must be EXACT, not "close enough": the builder is never called,
    `market_breadths=None` reaches the simulator, gate 5's reasons are empty,
    and the equity curve / decision records match a pre-L2.63 call (the
    simulator invoked WITHOUT the `market_breadths` argument at all) cell for
    cell. The default run must differ, or the flag would be inert.
    """
    import common.position_lifecycle as pl

    seen = []
    real_sim = pl.simulate_position_lifecycle

    def spy(*args, **kwargs):
        seen.append(kwargs.get("market_breadths", "<<MISSING>>"))
        return real_sim(*args, **kwargs)

    builder_calls = []
    real_builder = pl.build_lifecycle_market_breadths

    def builder_spy(*args, **kwargs):
        builder_calls.append(1)
        return real_builder(*args, **kwargs)

    monkeypatch.setattr(pl, "simulate_position_lifecycle", spy)
    monkeypatch.setattr(pl, "build_lifecycle_market_breadths", builder_spy)

    universe = _breadth_universe()
    template = _OneShotTargetTemplate(bar=60)
    weights = template.generate_weights(universe, {})

    default_on = run_standard(universe, template, {}, MockArgs())

    seen.clear()
    builder_calls.clear()
    explicit_off = run_standard(
        universe, template, {},
        MockArgs(lifecycle_enable_market_breadth=False),
    )

    # (1) The divergent behaviour is restored exactly: nothing is built, and the
    #     simulator receives `None` (never a fabricated / filled series).
    assert builder_calls == [], "no breadth series may be built under the opt-out"
    assert seen == [None], f"the simulator must receive market_breadths=None, got {seen}"
    assert _gate5_reasons(explicit_off) == [], "gate 5 cannot fire without a breadth series"

    # (2) The pre-L2.63 baseline: the SAME simulator call, with the
    #     `market_breadths` keyword absent entirely (the historical signature).
    cfg = pl.resolve_position_lifecycle_config({}, MockArgs(lifecycle_enable_market_breadth=False))
    # The anchor the engine would supply: `--cost-anchor fill` under the default
    # `next_open` (the next session's execution price). Without it the bare
    # simulator would anchor on the DECISION close, which is the `reference`
    # ablation arm -- a different number, not a different flag behaviour.
    from common.allocation_backtester import build_entry_anchor_prices

    baseline_weights, baseline_records = pl.simulate_position_lifecycle(
        universe=universe,
        target_weights=weights,
        cfg=cfg,
        market="other",
        cash_proxy=None,
        entry_anchor_prices=build_entry_anchor_prices(
            universe, weights.index, list(weights.columns)
        ),
        entry_anchor_source="fill",
    )
    assert _strip_cost_anchor_audit(explicit_off["lifecycle_records"]) == _strip_cost_anchor_audit(baseline_records)
    # (Phase C) ...and the audit keys that were stripped agree on the number.
    # Under the retired `close` mode both sides anchored on the decision close, so
    # this only proved the LABEL differed; under `next_open` the baseline had to be
    # given the same fill anchor above for the numbers to agree at all.
    assert _cost_anchor_values(explicit_off["lifecycle_records"]) == _cost_anchor_values(baseline_records)
    _baseline_result = run_allocation_backtest_for_test(universe, baseline_weights, baseline_records)
    pd.testing.assert_frame_equal(
        explicit_off["equity_curve"], _baseline_result["equity_curve"], check_exact=True
    )

    # (3) The same opt-out spelled from a strategy JSON agrees cell for cell.
    param_off = run_standard(
        universe, template,
        {"lifecycle_enable_market_breadth": False},
        MockArgs(),
    )
    pd.testing.assert_frame_equal(
        explicit_off["equity_curve"], param_off["equity_curve"], check_exact=True
    )
    assert _strip_cost_anchor_audit(explicit_off["lifecycle_records"]) == _strip_cost_anchor_audit(param_off["lifecycle_records"])

    # (4) ... and the flag is NOT inert: the default run really differs.
    assert _gate5_reasons(default_on) != []
    assert not explicit_off["equity_curve"].equals(default_on["equity_curve"])



def test_market_breadth_flag_supplies_the_series_and_gate5_fires_end_to_end(monkeypatch):
    """Flag ON: the series reaches the simulator and the confluence BUY really happens."""
    import common.position_lifecycle as pl

    seen = []
    real_sim = pl.simulate_position_lifecycle

    def spy(*args, **kwargs):
        seen.append(kwargs.get("market_breadths", "<<MISSING>>"))
        return real_sim(*args, **kwargs)

    monkeypatch.setattr(pl, "simulate_position_lifecycle", spy)

    universe = _breadth_universe()
    template = _OneShotTargetTemplate(bar=60)
    on = run_standard(
        universe, template, {},
        MockArgs(lifecycle_enable_market_breadth=True),
    )

    assert len(seen) == 1
    series = seen[0]
    assert isinstance(series, pd.Series), f"expected a breadth Series, got {type(series)}"
    assert not series.empty
    # Breadth is 1.0 on the entry bar (all five symbols above their SMA50).
    assert float(series.iloc[60]) == pytest.approx(1.0)

    buys = _gate5_reasons(on)
    assert buys, "the confluence leg must fire end-to-end through run_standard"
    record = buys[0]
    assert record["action"] == "BUY"
    assert record["symbol"] == "S0"
    assert record["detail_reason"]["market_breadth"] == pytest.approx(1.0)
    assert 1.5 <= record["detail_reason"]["vol_ratio"] < 2.5


def test_market_breadth_flag_is_inert_without_a_volume_column(monkeypatch):
    """No `Volume` => the volume legs stay False, so gate 5 still cannot fire.

    The warning (one per context) is the whole point: a run that opted in but fed
    a price-only universe must SAY that the gate is still unreachable instead of
    looking enabled and doing nothing.

    The once-per-context suppression is module-global, so the ledger is reset
    here: an earlier test in the same session may already have consumed the
    `market_breadths` warning (the default is ON now), which would make this
    assertion order-dependent instead of behaviour-dependent.
    """
    import common.position_lifecycle as pl

    monkeypatch.setattr(pl, "_VOLUME_WARNED_CONTEXTS", set())

    price_only = _breadth_universe(with_volume=False)
    template = _OneShotTargetTemplate(bar=60)

    with pytest.warns(RuntimeWarning, match="no universe frame carries a `Volume` column"):
        result = run_standard(
            price_only, template, {},
            MockArgs(lifecycle_enable_market_breadth=True),
        )
    assert _gate5_reasons(result) == []
    assert pl.lifecycle_volume_available(price_only) is False


def test_market_breadth_flag_is_threaded_by_the_walkforward_path_too(monkeypatch):
    """The walkforward fold evaluator must pass the series as well (2nd call site).

    Pinned separately because the two `simulate_position_lifecycle` calls are
    independent statement blocks: wiring only `run_standard` would leave every
    walkforward fold -- i.e. the measurement that decides the flag's fate --
    still dead.
    """
    import common.position_lifecycle as pl

    seen = []
    real_sim = pl.simulate_position_lifecycle

    def spy(*args, **kwargs):
        seen.append(kwargs.get("market_breadths", "<<MISSING>>"))
        return real_sim(*args, **kwargs)

    monkeypatch.setattr(pl, "simulate_position_lifecycle", spy)

    universe = _breadth_universe(n=140, surge_bar=60)
    folds = run_walkforward(
        universe,
        _OneShotTargetTemplate(bar=60),
        {},
        MockArgs(lifecycle_enable_market_breadth=True, window_years=0.4, step_years=0.2),
    )
    assert folds, "fixture must produce at least one fold"
    assert seen, "the walkforward path must run the lifecycle simulator"
    assert all(isinstance(value, pd.Series) and not value.empty for value in seen), seen

    # ... and the opt-out remains `None` (the pre-alignment fold behaviour).
    seen.clear()
    run_walkforward(
        universe,
        _OneShotTargetTemplate(bar=60),
        {},
        MockArgs(
            lifecycle_enable_market_breadth=False, window_years=0.4, step_years=0.2,
        ),
    )
    assert seen and all(value is None for value in seen), seen


def test_w12_w13_cli_include_turn_and_enable_intraday_5m_and_manifest(tmp_path):
    """W1.2 / W1.3: verifies --include-turn / --no-include-turn (default True),
    --enable-intraday-5m / --no-enable-intraday-5m (default False), and Rule 11 opt-out
    recording in run_manifest.json only when include_turn=False."""
    from backtester.run_backtest import _dump_run_manifest, build_arg_parser

    parser = build_arg_parser()
    base_argv = ["--strategy-file", "dummy.json"]

    args_default = parser.parse_args(base_argv)
    assert args_default.include_turn is True
    assert args_default.enable_intraday_5m is False

    args_no_turn = parser.parse_args(base_argv + ["--no-include-turn"])
    assert args_no_turn.include_turn is False

    args_turn_on = parser.parse_args(base_argv + ["--no-include-turn", "--include-turn"])
    assert args_turn_on.include_turn is True

    args_5m = parser.parse_args(base_argv + ["--enable-intraday-5m", "--intraday-5m-provider", "baostock"])
    assert args_5m.enable_intraday_5m is True
    assert args_5m.intraday_5m_provider == "baostock"

    args_5m_off = parser.parse_args(base_argv + ["--enable-intraday-5m", "--no-enable-intraday-5m"])
    assert args_5m_off.enable_intraday_5m is False

    # Manifest omits top-level include_turn when True (default), records False on opt-out
    m_on_path = _dump_run_manifest(
        str(tmp_path / "m_on"),
        mode="standard",
        group="",
        strategy_name="test",
        strategy_file="dummy.json",
        strategy_dump_path="",
        db_path="",
        db_used=False,
        include_turn=True,
    )
    with open(m_on_path, encoding="utf-8") as fh:
        m_on = json.load(fh)
    assert "include_turn" not in m_on

    m_off_path = _dump_run_manifest(
        str(tmp_path / "m_off"),
        mode="standard",
        group="",
        strategy_name="test",
        strategy_file="dummy.json",
        strategy_dump_path="",
        db_path="",
        db_used=False,
        include_turn=False,
    )
    with open(m_off_path, encoding="utf-8") as fh:
        m_off = json.load(fh)
    assert m_off["include_turn"] is False
