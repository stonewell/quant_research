"""Unit and integration tests for run_alpha_mining.py CLI and benchmark pipeline.

100% offline: uses synthetic universes only.
"""

import json
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
_AM_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _AM_ROOT not in sys.path:
    sys.path.insert(0, _AM_ROOT)
_REPO_ROOT = os.path.dirname(_PROJECT_ROOT)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import numpy as np
import pandas as pd

from common.testing import make_ohlcv_from_closes
from amine.benchmark import _evaluate_arm, evaluate_rule9_gate, run_alpha_mining_benchmark
from amine.labels import build_forward_labels
from amine.config import AlphaMiningConfig, CombinerConfig, GPConfig, PurgedCVConfig
import run_alpha_mining


def test_cli_arg_parsing_and_config_builder():
    parser = run_alpha_mining.build_arg_parser()
    args = parser.parse_args(
        [
            "--data-provider", "synthetic",
            "--small-data",
            "--gp-population", "24",
            "--gp-generations", "2",
            "--n-splits", "3",
            "--objective", "regression",
            "--label-mode", "market_residual",
            "--sector-neutral",
            "--lowdin-combiner",
            "--k", "5",
            "--exec-lag", "1",
            "--embargo-days", "4",
            "--seed", "123",
        ]
    )
    cfg = run_alpha_mining.build_config_from_args(args)
    assert cfg.gp.population_size == 24
    assert cfg.gp.n_generations == 2
    assert cfg.cv.n_splits == 3
    assert cfg.cv.embargo_days == 4
    assert cfg.combiner.objective == "regression"
    assert cfg.label_mode == "market_residual"
    assert cfg.sector_neutral is True
    assert cfg.lowdin_for_combiner is True
    assert cfg.holding_period == 5
    assert cfg.exec_lag == 1
    assert cfg.seed == 123


def test_cli_end_to_end_synthetic_writes_report_and_oof(tmp_path):
    out_dir = str(tmp_path / "am_out")
    rc = run_alpha_mining.main(
        [
            "--data-provider", "synthetic",
            "--universe", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "JPM", "XOM",
            "--start", "2021-01-01",
            "--end", "2023-12-31",
            "--small-data",
            "--gp-population", "20",
            "--gp-generations", "2",
            "--n-splits", "3",
            "--output-dir", out_dir,
            "--seed", "42",
        ]
    )
    assert rc == 0

    report_path = os.path.join(out_dir, "alpha_mining_report.json")
    oof_path = os.path.join(out_dir, "oof_scores.csv")
    assert os.path.exists(report_path)
    assert os.path.exists(oof_path)

    with open(report_path, "r", encoding="utf-8") as fh:
        report = json.load(fh)

    assert report["strategy_version"] == "1.2.0"
    assert set(report["holdout_arms"].keys()) == {
        "lgbm_top_n",
        "equal_weight_universe",
        "best_single_seed",
        "equal_weight_gp_combo",
        "lgbm_lowdin_on",
    }
    assert report["monitoring"]["report_only"] is True
    assert "passed" in report["rule9_gate"]

    # FIX 2: the constant equal-weight arm must report a null IC, not a fabricated 0.0.
    assert report["holdout_arms"]["equal_weight_universe"]["ic_summary"] is None
    for arm_key in ("lgbm_top_n", "best_single_seed", "equal_weight_gp_combo", "lgbm_lowdin_on"):
        assert report["holdout_arms"][arm_key]["ic_summary"] is not None

    # FIX 3a: holdout backtest window extends exactly h = k + exec_lag bars past the
    # label-valid IC window (trailing forward labels are NaN).
    wa = report["window_alignment"]
    assert wa["label_horizon_h"] == 5 + 1
    assert wa["holdout_trailing_unlabeled_bars"] == wa["label_horizon_h"] == 6
    assert (
        wa["holdout_ic_valid_bars"] + wa["holdout_trailing_unlabeled_bars"]
        == wa["holdout_backtest_bars"]
    )
    assert wa["holdout_backtest_end"] > wa["holdout_ic_valid_end"]

    oof_df = pd.read_csv(oof_path, index_col=0)
    assert not oof_df.empty


def test_rule9_gate_pass_on_planted_signal_and_null_noise_check():
    # 1. Planted-signal gate pass verification via evaluate_rule9_gate
    arms_pass = {
        "lgbm_top_n": {
            "ic_summary": {"mean_ic": 0.12, "t_stat": 4.2},
            "sharpe_ratio": 1.8,
            "total_rebalances": 12,
            "total_trades": 24,
        },
        "best_single_seed": {
            "ic_summary": {"mean_ic": 0.05, "t_stat": 1.5},
            "sharpe_ratio": 0.7,
            "total_rebalances": 12,
            "total_trades": 20,
        },
        "equal_weight_gp_combo": {
            "ic_summary": {"mean_ic": 0.08, "t_stat": 2.4},
            "sharpe_ratio": 1.2,
            "total_rebalances": 12,
            "total_trades": 22,
        },
    }
    mon_clean = {
        "adversarial_validation": {"alarm": False},
        "importance_decay": {"alarm": False},
        "turnover_breaker": {"alarm": False},
    }
    gate_res = evaluate_rule9_gate(arms_pass, mon_clean)
    assert gate_res["passed"] is True
    assert all(gate_res["checks"].values())

    # 2. Pure-noise null panel check: pure iid random walk must NOT spuriously clear OOF t >= 2.0
    rng = np.random.default_rng(2026)
    n_dates = 320
    n_syms = 10
    dates = pd.bdate_range("2021-01-04", periods=n_dates)
    universe = {}
    for i in range(n_syms):
        rets = rng.normal(0.0, 0.015, size=n_dates)
        closes = 100.0 * np.exp(np.cumsum(rets))
        df = make_ohlcv_from_closes(closes)
        df.index = dates
        universe[f"N{i}"] = df

    cfg = AlphaMiningConfig(
        holding_period=5,
        exec_lag=1,
        residual_min_obs=5,
        top_n=4,
        seed=2026,
        gp=GPConfig(population_size=16, n_generations=2, tournament_size=3, top_k=4, seed=2026),
        cv=PurgedCVConfig(n_splits=3, embargo_days=3, min_train_dates=10, min_test_dates=5),
        combiner=CombinerConfig.small_data(seed=2026),
    )
    report, _ = run_alpha_mining_benchmark(universe, cfg)
    oof_t = float(report["stage2_combiner_oof"]["ic_summary"]["t_stat"])
    assert oof_t < 2.0, f"Pure-noise null panel unexpectedly produced OOF t={oof_t:.2f} >= 2.0"


def test_evaluate_arm_skips_degenerate_ic_for_constant_panel():
    """FIX 2: arm (b)'s constant panel must yield ``ic_summary is None``, not a fake IC."""
    dates = pd.bdate_range("2023-01-02", periods=30)
    symbols = ["A", "B", "C", "D", "E", "F"]
    universe = {}
    for i, sym in enumerate(symbols):
        closes = 100.0 + (i + 1) * np.linspace(0.0, 6.0, len(dates))
        df = make_ohlcv_from_closes(closes)
        df.index = dates
        universe[sym] = df
    scores = pd.DataFrame(1.0, index=dates, columns=symbols, dtype=float)
    close_panel = pd.DataFrame({s: universe[s]["Close"] for s in symbols}, index=dates)
    labels = build_forward_labels(close_panel, holding_period=5, exec_lag=1)

    kwargs = dict(
        top_n=len(symbols),
        rebalance_every=5,
        min_assets=3,
        commission_pct=0.0005,
        slippage_pct=0.0005,
        min_shares=1,
    )
    arm_null = _evaluate_arm(
        "equal_weight_universe", scores, universe, labels, compute_ic=False, **kwargs
    )
    assert arm_null["ic_summary"] is None

    # Regression guard: the legacy path routed this constant panel through
    # ``factor_ic_summary``, which hard-codes constant cross-sections to ic=0.0
    # (a degenerate statistic with full n_obs). Keep that path opt-in only.
    arm_legacy = _evaluate_arm(
        "equal_weight_universe", scores, universe, labels, compute_ic=True, **kwargs
    )
    assert arm_legacy["ic_summary"] is not None
    assert arm_legacy["ic_summary"]["mean_ic"] == 0.0

    # The IC flag changes diagnostics only -- backtest outcomes are byte-identical.
    for key in (
        "sharpe_ratio",
        "cagr",
        "total_return",
        "max_drawdown",
        "total_turnover",
        "total_rebalances",
        "total_trades",
    ):
        assert arm_null[key] == arm_legacy[key]


def test_rule9_gate_ignores_equal_weight_arm_ic_summary():
    """FIX 2: the Rule-9 gate must be unchanged when arm (b)'s IC becomes ``None``."""
    mon_clean = {
        "adversarial_validation": {"alarm": False},
        "importance_decay": {"alarm": False},
        "turnover_breaker": {"alarm": False},
    }
    arms_core = {
        "lgbm_top_n": {
            "ic_summary": {"mean_ic": 0.12, "t_stat": 4.2},
            "sharpe_ratio": 1.8,
            "total_rebalances": 12,
            "total_trades": 24,
        },
        "best_single_seed": {
            "ic_summary": {"mean_ic": 0.05, "t_stat": 1.5},
            "sharpe_ratio": 0.7,
            "total_rebalances": 12,
            "total_trades": 20,
        },
        "equal_weight_gp_combo": {
            "ic_summary": {"mean_ic": 0.08, "t_stat": 2.4},
            "sharpe_ratio": 1.2,
            "total_rebalances": 12,
            "total_trades": 22,
        },
    }
    eq_bt = {
        "sharpe_ratio": 1.83,
        "total_rebalances": 73,
        "total_trades": 350,
    }
    arms_null = {**arms_core, "equal_weight_universe": {"ic_summary": None, **eq_bt}}
    arms_degenerate = {
        **arms_core,
        "equal_weight_universe": {
            "ic_summary": {"mean_ic": 0.0, "t_stat": 0.0},
            **eq_bt,
        },
    }
    gate_null = evaluate_rule9_gate(arms_null, mon_clean, require_beat_ew=False)
    gate_degenerate = evaluate_rule9_gate(arms_degenerate, mon_clean, require_beat_ew=False)
    assert gate_null == gate_degenerate
    assert gate_null["passed"] is True
    assert gate_null["checks"]["beats_ew_universe_sharpe"] is False
    # With require_beat_ew=True (default), failing beats_ew_universe_sharpe fails the gate
    gate_strict = evaluate_rule9_gate(arms_null, mon_clean, require_beat_ew=True)
    assert gate_strict["passed"] is False


def test_w21_ms8_cli_flags_and_leak_free_adversarial_drift_filter():
    """W2.1 (MS8): verifies all 5 CLI flags, default bit-identity, max_depth<=4 auto-cap,
    and leak-free discovery-vs-combiner adversarial drift filtering (never touching holdout)."""
    parser = run_alpha_mining.build_arg_parser()

    # Default CLI aligns with GPConfig/CombinerConfig/AlphaMiningConfig defaults
    default_args = parser.parse_args([])
    default_cfg = run_alpha_mining.build_config_from_args(default_args)
    assert default_cfg.gp.include_ms_terminals is False
    assert default_cfg.gp.ms_lookback == 20
    assert default_cfg.combiner.asymmetric_long_only is False
    assert default_cfg.combiner.long_leg_weight_multiplier == 2.0
    assert default_cfg.filter_adversarial_drift is False

    # Explicit MS8 CLI flags
    ms8_args = parser.parse_args(
        [
            "--include-ms-terminals",
            "--ms-lookback", "15",
            "--asymmetric-long-only",
            "--long-leg-weight-multiplier", "3.0",
            "--filter-adversarial-drift",
        ]
    )
    ms8_cfg = run_alpha_mining.build_config_from_args(ms8_args)
    assert ms8_cfg.gp.include_ms_terminals is True
    assert ms8_cfg.gp.max_depth <= 4
    assert ms8_cfg.gp.ms_lookback == 15
    assert ms8_cfg.combiner.asymmetric_long_only is True
    assert ms8_cfg.combiner.long_leg_weight_multiplier == 3.0
    assert ms8_cfg.filter_adversarial_drift is True

    # End-to-end benchmark with filter_adversarial_drift=True on synthetic panel
    rng = np.random.default_rng(108)
    n_dates = 240
    dates = pd.bdate_range("2021-01-04", periods=n_dates)
    universe = {}
    for i in range(8):
        rets = rng.normal(0.0005, 0.015, size=n_dates)
        # Plant a strong regime shift in combiner window on volume/volatility
        rets[110:190] += 0.004 * (1 if i % 2 == 0 else -1)
        closes = 100.0 * np.exp(np.cumsum(rets))
        df = make_ohlcv_from_closes(closes)
        df.index = dates
        universe[f"S{i}"] = df

    cfg = AlphaMiningConfig.small_data(seed=108)
    cfg.filter_adversarial_drift = True
    report, _ = run_alpha_mining_benchmark(universe, cfg)
    assert report["ms_terminals_enabled"] is False
    aff = report["adversarial_feature_filter"]
    assert aff["enabled"] is True
    assert "surviving_features" in aff
    assert len(aff["surviving_features"]) >= 1
    assert set(report["stage2_combiner_oof"]["feature_names"]).issubset(
        set(aff["surviving_features"])
    )


def test_ml2_ml3_cli_flags_and_defaults():
    """Verify ML2 portfolio-construction flags and ML3 --cache-read-only default True."""
    parser = run_alpha_mining.build_arg_parser()
    defaults = parser.parse_args([])
    assert defaults.cache_read_only is True
    assert defaults.rebalance_every is None
    assert defaults.exit_rank_n is None
    assert defaults.score_ema_span is None
    assert defaults.weighting_mode == "equal"
    assert defaults.max_sector_weight is None

    args = parser.parse_args([
        "--holding-period", "10",
        "--top-n", "15",
        "--rebalance-every", "20",
        "--exit-rank-n", "25",
        "--score-ema-span", "5",
        "--weighting-mode", "inv_vol",
        "--max-sector-weight", "0.35",
        "--no-cache-read-only",
    ])
    assert args.cache_read_only is False
    cfg = run_alpha_mining.build_config_from_args(args)
    assert cfg.holding_period == 10
    assert cfg.top_n == 15
    assert cfg.rebalance_every == 20
    assert cfg.effective_rebalance_every == 20
    assert cfg.exit_rank_n == 25
    assert cfg.score_ema_span == 5
    assert cfg.weighting_mode == "inv_vol"
    assert cfg.max_sector_weight == 0.35


def test_ml4_ml5_cli_flags_and_sector_wiring():
    parser = run_alpha_mining.build_arg_parser()
    args = parser.parse_args([
        "--combiner-type", "ridge_ewm",
        "--early-stopping-rounds", "25",
        "--min-discovery-t", "2.0",
        "--no-winsorize-mad",
        "--filter-concept-drift",
        "--objective", "huber",
    ])
    cfg = run_alpha_mining.build_config_from_args(args)
    assert cfg.combiner.combiner_type == "ridge_ewm"
    assert cfg.combiner.early_stopping_rounds == 25
    assert cfg.combiner.winsorize_mad is False
    assert cfg.combiner.objective == "huber"
    assert cfg.gp.min_discovery_t == 2.0
    assert cfg.filter_concept_drift is True

    # End-to-end benchmark with sector_groups + filter_concept_drift + rolling_ic_ir
    rng = np.random.default_rng(204)
    dates = pd.bdate_range("2021-01-04", periods=220)
    universe = {}
    sector_groups = {}
    for i in range(8):
        rets = rng.normal(0.0004, 0.015, size=220)
        closes = 100.0 * np.exp(np.cumsum(rets))
        df = make_ohlcv_from_closes(closes)
        df.index = dates
        sym = f"S{i}"
        universe[sym] = df
        sector_groups[sym] = "SecA" if i < 4 else "SecB"

    cfg_b = AlphaMiningConfig.small_data(seed=204)
    cfg_b.combiner.combiner_type = "rolling_ic_ir"
    cfg_b.filter_concept_drift = True
    report, _ = run_alpha_mining_benchmark(universe, cfg_b, sector_groups=sector_groups)
    assert "concept_drift" in report["monitoring"]
    assert report["concept_drift_filter"]["enabled"] is True
    assert "beats_ew_universe_sharpe" in report["rule9_gate"]["checks"]
    assert "annual_turnover_le_24x" in report["rule9_gate"]["checks"]


def test_ml6_ml7_cli_flags_china_trading_and_rolling_wf_benchmark():
    from amine.benchmark import run_rolling_walkforward_benchmark

    parser = run_alpha_mining.build_arg_parser()
    args = parser.parse_args([
        "--sequential-residual",
        "--require-half-sign-consistency",
        "--dimensionless-terminals-only",
        "--china-trading",
        "--min-shares", "100",
        "--initial-capital", "200000",
        "--rolling-wf",
    ])
    cfg = run_alpha_mining.build_config_from_args(args)
    assert cfg.gp.sequential_residual is True
    assert cfg.gp.require_half_sign_consistency is True
    assert cfg.gp.dimensionless_terminals_only is True
    assert cfg.china_trading is True
    assert cfg.min_shares == 100
    assert cfg.initial_capital == 200_000.0
    assert cfg.rolling_wf is True

    rng = np.random.default_rng(305)
    dates = pd.bdate_range("2021-01-04", periods=220)
    universe = {}
    for i in range(8):
        rets = rng.normal(0.0005, 0.015, size=220)
        closes = 20.0 * np.exp(np.cumsum(rets))
        df = make_ohlcv_from_closes(closes)
        df.index = dates
        universe[f"60000{i}.SS"] = df

    cfg_wf = AlphaMiningConfig.small_data(seed=305)
    cfg_wf.china_trading = True
    cfg_wf.min_shares = 100
    cfg_wf.initial_capital = 200_000.0
    cfg_wf.gp.dimensionless_terminals_only = True
    cfg_wf.gp.sequential_residual = True
    wf_report, stitched_oos = run_rolling_walkforward_benchmark(
        universe, cfg_wf, n_wf_folds=2, n_ers_draws=12
    )
    assert wf_report["mode"] == "rolling_walkforward"
    assert wf_report["n_folds"] == 2
    assert not stitched_oos.empty
    oos = wf_report["stitched_oos"]
    assert "t_stat_hac" in oos["ic_summary"]
    assert 0.0 <= oos["dsr"] <= 1.0
    assert "ers_percentile" in oos["ers"]
    assert "ers_passed" in oos["ers"]


def test_p3_china_1m_optimal_profile_and_cli_flags():
    assert not hasattr(GPConfig, "china_1m_optimal")
    opt = AlphaMiningConfig.china_1m_optimal(seed=42)
    assert opt.initial_capital == 1_000_000.0
    assert opt.china_trading is True
    assert opt.min_shares == 100
    assert opt.holding_period == 10
    assert opt.rebalance_every == 10
    assert opt.top_n == 15
    assert opt.exit_rank_n == 30
    assert opt.weighting_mode == "inv_vol"
    assert opt.max_sector_weight == 0.25
    assert opt.filter_concept_drift is True
    assert opt.gp.dimensionless_terminals_only is True
    assert opt.gp.sequential_residual is True
    assert opt.gp.require_half_sign_consistency is True
    assert opt.gp.min_discovery_t == 2.0
    assert opt.combiner.objective == "huber"
    assert opt.combiner.max_depth == 3
    assert opt.combiner.num_leaves == 7
    assert opt.combiner.lambda_l2 == 20.0
    assert opt.combiner.feature_fraction == 0.8
    assert opt.combiner.min_child_samples == 200
    assert opt.combiner.num_boost_round == 50
    assert opt.combiner.early_stopping_rounds is None
    assert opt.combiner.n_bagging_seeds == 5

    parser = run_alpha_mining.build_arg_parser()
    args = parser.parse_args(["--profile", "china_1m_optimal"])
    cfg = run_alpha_mining.build_config_from_args(args)
    assert cfg.initial_capital == 1_000_000.0
    assert cfg.combiner.n_bagging_seeds == 5
    assert cfg.combiner.objective == "huber"
    assert cfg.top_n == 15

    args_ovr = parser.parse_args([
        "--profile", "china_1m_optimal",
        "--objective", "lambdarank",
        "--k", "5",
        "--top-n", "5",
        "--n-bagging-seeds", "3",
        "--num-boost-round", "40",
        "--max-depth", "2",
        "--num-leaves", "4",
        "--lambda-l2", "30.0",
        "--feature-fraction", "0.6",
    ])
    cfg_ovr = run_alpha_mining.build_config_from_args(args_ovr)
    assert cfg_ovr.combiner.objective == "lambdarank"
    assert cfg_ovr.holding_period == 5
    assert cfg_ovr.top_n == 5
    assert cfg_ovr.combiner.n_bagging_seeds == 3
    assert cfg_ovr.combiner.num_boost_round == 40
    assert cfg_ovr.combiner.max_depth == 2
    assert cfg_ovr.combiner.num_leaves == 4
    assert cfg_ovr.combiner.lambda_l2 == 30.0
    assert cfg_ovr.combiner.feature_fraction == 0.6
