#!/usr/bin/env python
"""CLI entry point for the ML1 two-stage GP + LightGBM Alpha Mining pipeline.

Runs the 3-segment temporally isolated workflow:
1. ``[GP discovery]``: typed Genetic Programming factor mining on discovery dates.
2. ``gap(h + embargo)`` -> ``[Combiner]``: native LightGBM under Purged Walk-Forward CV.
3. ``gap(h + embargo)`` -> ``[Holdout]``: 5-arm comparison through
   ``common.allocation_backtester.run_allocation_backtest`` plus report-only
   monitoring diagnostics and Rule-9 empirical gate evaluation.

**Not wired into ``run_pipeline.py``.** Requires this project's own isolated
``uv`` environment (``ml/alpha_mining/pyproject.toml`` / ``.venv``) so
``lightgbm`` never pollutes ``pipeline/.venv``.

Example (100% offline default):
    uv run python run_alpha_mining.py --data-provider synthetic --small-data
"""

from __future__ import annotations

import argparse
import os
import sys

# Ensure the repo root is in sys.path to allow importing from common
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common.cli_utils import (
    add_data_provider_cli_args,
    bootstrap_project_paths,
    build_data_kwargs,
    default_results_dir,
    load_universe_with_banner,
    shared_data_dir,
)
from common.reporting import utc_timestamp, write_json_report
from common.universe import add_universe_cli_args, resolve_universe_from_args

bootstrap_project_paths(_REPO_ROOT, __file__)

from amine.benchmark import run_alpha_mining_benchmark, run_rolling_walkforward_benchmark
from amine.config import (
    AlphaMiningConfig,
    CombinerConfig,
    GPConfig,
    PurgedCVConfig,
    VALID_COMBINER_TYPES,
    VALID_LABEL_MODES,
    VALID_OBJECTIVES,
)

DEFAULT_UNIVERSE = [
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA",
    "JPM", "BAC", "XOM", "CVX", "JNJ", "PG",
]

RESULTS_DIR = default_results_dir(__file__)
DATA_DIR = shared_data_dir()


class _TrackingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that records which destinations were explicitly set on CLI."""

    def parse_known_args(self, args=None, namespace=None):
        ns, rem = super().parse_known_args(args=args, namespace=namespace)
        sup_ns = argparse.Namespace()
        orig_defaults = {a.dest: a.default for a in self._actions}
        try:
            for a in self._actions:
                if a.dest != "help":
                    a.default = argparse.SUPPRESS
            sup_ns, _ = super().parse_known_args(args=args, namespace=sup_ns)
        finally:
            for a in self._actions:
                if a.dest in orig_defaults:
                    a.default = orig_defaults[a.dest]
        setattr(ns, "_explicit_dests", frozenset(vars(sup_ns).keys()))
        return ns, rem


def build_arg_parser() -> argparse.ArgumentParser:
    p = _TrackingArgumentParser(
        description="ML1 Two-Stage Genetic Programming + LightGBM Alpha Mining Pipeline"
    )
    add_universe_cli_args(p, default_universe=DEFAULT_UNIVERSE)
    add_data_provider_cli_args(
        p,
        default_provider="synthetic",
        no_cache_help="Disable local DuckDB caching of OHLCV history",
    )
    p.add_argument("--start", default="2018-01-01", help="History start date (YYYY-MM-DD)")
    p.add_argument("--end", default="2024-12-31", help="History end date (YYYY-MM-DD)")
    p.add_argument("--interval", default="1d", help="Bar interval (default: 1d)")
    p.add_argument("--k", "--holding-period", dest="holding_period", type=int, default=5,
                   help="Forward label holding period k in trading bars (default: 5)")
    p.add_argument("--exec-lag", type=int, default=1,
                   help="Execution delay in trading bars (default: 1, next-close entry)")
    p.add_argument("--embargo-days", type=int, default=5,
                   help="Post-test embargo in trading bars (default: 5)")
    p.add_argument("--label-mode", choices=list(VALID_LABEL_MODES), default="raw_return",
                   help="Label construction mode (default: raw_return)")
    p.add_argument("--sector-neutral", action="store_true",
                   help="Cross-sectionally demean labels within sectors via cs_indneutralize")
    p.add_argument("--objective", choices=list(VALID_OBJECTIVES), default="lambdarank",
                   help="LightGBM combiner objective (default: lambdarank)")
    p.add_argument("--combiner-type", choices=list(VALID_COMBINER_TYPES), default="lgbm",
                   help="Stage-2 combiner type (default: lgbm)")
    p.add_argument("--early-stopping-rounds", type=int, default=None,
                   help="Optional time-isolated LightGBM early stopping rounds (default: None)")
    p.add_argument("--winsorize-mad", action=argparse.BooleanOptionalAction, default=True,
                   help="Apply cross-sectional 3*1.4826*MAD winsorization before z-scoring (default: True)")
    p.add_argument("--min-discovery-t", type=float, default=0.0,
                   help="Minimum discovery RankIC |t_stat| gate for GP factor selection (default: 0.0)")
    p.add_argument("--sequential-residual", action="store_true", default=False,
                   help="Enable sequential marginal-residual GP factor selection (ML6)")
    p.add_argument("--require-half-sign-consistency", action="store_true", default=False,
                   help="Require discovery first-half vs second-half RankIC sign consistency (ML6)")
    p.add_argument("--dimensionless-terminals-only", action="store_true", default=False,
                   help="Use only dimensionless scale-invariant GP terminals (ML6)")
    p.add_argument("--china-trading", action="store_true", default=False,
                   help="Enable China A-share trading rules (T+1, stamp tax, lot rounding, price limits) (ML7)")
    p.add_argument("--min-shares", type=int, default=1,
                   help="Minimum share lot size in backtest (default: 1; set 100 for A-share lot rounding)")
    p.add_argument("--initial-capital", type=float, default=100_000.0,
                   help="Initial portfolio capital in backtest (default: 100000.0)")
    p.add_argument("--rolling-wf", action="store_true", default=False,
                   help="Run multi-fold Rolling Walk-Forward OOS benchmark with single ERS & DSR (ML7)")
    p.add_argument("--filter-concept-drift", action="store_true", default=False,
                   help="Drop GP factors whose RankIC sign flips between discovery and combiner before Stage-2 fitting")
    p.add_argument("--gp-population", type=int, default=None,
                   help="GP population size (default: 200, or 30 with --small-data)")
    p.add_argument("--gp-generations", type=int, default=None,
                   help="GP number of generations (default: 20, or 3 with --small-data)")
    p.add_argument("--top-k-factors", type=int, default=None,
                   help="Max non-redundant GP factors selected (default: 10, or 5 with --small-data)")
    p.add_argument("--n-splits", type=int, default=None,
                   help="Number of Purged WF CV splits (default: 5, or 3 with --small-data)")
    p.add_argument("--top-n", type=int, default=5,
                   help="Top-N assets held in backtest book (default: 5)")
    p.add_argument("--rebalance-every", type=int, default=None,
                   help="Rebalance cadence in trading bars (default: holding_period)")
    p.add_argument("--exit-rank-n", type=int, default=None,
                   help="Rank hysteresis exit threshold >= top_n (default: None, disabled)")
    p.add_argument("--score-ema-span", type=int, default=None,
                   help="Optional causal EMA span on score panel (default: None, disabled)")
    p.add_argument("--weighting-mode", choices=["equal", "inv_vol"], default="equal",
                   help="Portfolio weighting mode across selected top-N assets (default: equal)")
    p.add_argument("--max-sector-weight", type=float, default=None,
                   help="Optional single-sector weight cap in (0, 1] (default: None)")
    p.add_argument("--cache-read-only", action=argparse.BooleanOptionalAction, default=True,
                   help="Open DuckDB cache in read-only mode so production DB is never written (default: True)")
    p.add_argument("--lowdin-combiner", action="store_true",
                   help="Enable signed Löwdin orthogonalization before LightGBM combiner")
    p.add_argument("--include-ms-terminals", action=argparse.BooleanOptionalAction, default=False,
                   help="(MS8) Include 6 Track-MS microstructure terminals in GP discovery (default: False; auto-caps GP max_depth <= 4 when enabled)")
    p.add_argument("--ms-lookback", type=int, default=20,
                   help="(MS8) Lookback window for Track-MS GP terminals (default: 20)")
    p.add_argument("--asymmetric-long-only", action="store_true", default=False,
                   help="(MS8) Enable asymmetric long-only LightGBM lambdarank label gains (up-weights top-quantile labels)")
    p.add_argument("--long-leg-weight-multiplier", type=float, default=2.0,
                   help="(MS8) Top-quantile label gain multiplier when --asymmetric-long-only is enabled (default: 2.0)")
    p.add_argument("--filter-adversarial-drift", action="store_true", default=False,
                   help="(MS8) Automatically drop GP features with adversarial drift AUC > threshold (discovery vs combiner ONLY, never peeking at holdout) before Stage-2 fitting")
    p.add_argument("--n-bagging-seeds", type=int, default=None,
                   help="Number of LightGBM bagging seeds per fold (default: profile default, 1 or 5)")
    p.add_argument("--num-boost-round", type=int, default=None,
                   help="LightGBM boosting rounds (default: profile default, 300 or 50)")
    p.add_argument("--max-depth", type=int, default=None,
                   help="LightGBM max tree depth (default: profile default)")
    p.add_argument("--num-leaves", type=int, default=None,
                   help="LightGBM max leaves per tree (default: profile default)")
    p.add_argument("--lambda-l2", type=float, default=None,
                   help="LightGBM L2 regularization weight (default: profile default)")
    p.add_argument("--feature-fraction", type=float, default=None,
                   help="LightGBM column subsampling fraction (default: profile default)")
    p.add_argument("--profile", choices=["default", "small_data", "china_1m_optimal"], default="default",
                   help="Named configuration profile (default: default; small_data or china_1m_optimal)")
    p.add_argument("--small-data", action="store_true",
                   help="Use compact GP/LightGBM/CV profile for fast synthetic runs")
    p.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42)")
    p.add_argument("--output-dir", default=RESULTS_DIR,
                   help=f"Output directory for alpha_mining_report.json and oof_scores.csv (default: {RESULTS_DIR})")
    return p


def build_config_from_args(args: argparse.Namespace) -> AlphaMiningConfig:
    profile = "small_data" if getattr(args, "small_data", False) else getattr(args, "profile", "default")
    explicit = getattr(args, "_explicit_dests", None)
    parser_defaults = build_arg_parser() if explicit is None else None

    def _pick(dest: str, base_val):
        val = getattr(args, dest, None)
        if explicit is not None:
            return val if dest in explicit else base_val
        if profile == "china_1m_optimal" and parser_defaults is not None:
            dflt = parser_defaults.get_default(dest)
            return base_val if val == dflt else val
        return base_val if val is None else val

    if profile == "small_data":
        base = AlphaMiningConfig.small_data(seed=args.seed)
    elif profile == "china_1m_optimal":
        k_val = int(_pick("holding_period", 10))
        base = AlphaMiningConfig.china_1m_optimal(seed=args.seed, holding_period=k_val)
    else:
        base = AlphaMiningConfig(seed=args.seed)

    include_ms = bool(getattr(args, "include_ms_terminals", False))
    gp_max_depth = min(base.gp.max_depth, 4) if include_ms else base.gp.max_depth
    gp_cfg = GPConfig(
        population_size=args.gp_population if args.gp_population is not None else base.gp.population_size,
        n_generations=args.gp_generations if args.gp_generations is not None else base.gp.n_generations,
        tournament_size=min(
            base.gp.tournament_size,
            args.gp_population if args.gp_population is not None else base.gp.population_size,
        ),
        max_depth=gp_max_depth,
        top_k=args.top_k_factors if args.top_k_factors is not None else base.gp.top_k,
        include_ms_terminals=include_ms,
        ms_lookback=int(getattr(args, "ms_lookback", base.gp.ms_lookback)),
        min_discovery_t=float(_pick("min_discovery_t", base.gp.min_discovery_t)),
        sequential_residual=bool(_pick("sequential_residual", base.gp.sequential_residual)),
        require_half_sign_consistency=bool(
            _pick("require_half_sign_consistency", base.gp.require_half_sign_consistency)
        ),
        dimensionless_terminals_only=bool(
            _pick("dimensionless_terminals_only", base.gp.dimensionless_terminals_only)
        ),
        seed=args.seed,
    )
    cv_cfg = PurgedCVConfig(
        n_splits=args.n_splits if args.n_splits is not None else base.cv.n_splits,
        embargo_days=int(_pick("embargo_days", base.cv.embargo_days)),
        train_side=base.cv.train_side,
        min_train_dates=base.cv.min_train_dates,
        min_test_dates=base.cv.min_test_dates,
    )
    comb_cfg = CombinerConfig(
        objective=str(_pick("objective", base.combiner.objective)),
        max_depth=int(args.max_depth) if getattr(args, "max_depth", None) is not None else base.combiner.max_depth,
        num_leaves=int(args.num_leaves) if getattr(args, "num_leaves", None) is not None else base.combiner.num_leaves,
        learning_rate=base.combiner.learning_rate,
        num_boost_round=int(args.num_boost_round) if getattr(args, "num_boost_round", None) is not None else base.combiner.num_boost_round,
        feature_fraction=float(args.feature_fraction) if getattr(args, "feature_fraction", None) is not None else base.combiner.feature_fraction,
        lambda_l2=float(args.lambda_l2) if getattr(args, "lambda_l2", None) is not None else base.combiner.lambda_l2,
        min_child_samples=base.combiner.min_child_samples,
        asymmetric_long_only=bool(getattr(args, "asymmetric_long_only", False)),
        long_leg_weight_multiplier=float(
            getattr(args, "long_leg_weight_multiplier", base.combiner.long_leg_weight_multiplier)
        ),
        combiner_type=str(_pick("combiner_type", base.combiner.combiner_type)),
        winsorize_mad=bool(_pick("winsorize_mad", base.combiner.winsorize_mad)),
        early_stopping_rounds=_pick("early_stopping_rounds", base.combiner.early_stopping_rounds),
        n_bagging_seeds=int(args.n_bagging_seeds) if getattr(args, "n_bagging_seeds", None) is not None else base.combiner.n_bagging_seeds,
        seed=args.seed,
    )
    return AlphaMiningConfig(
        holding_period=int(_pick("holding_period", base.holding_period)),
        exec_lag=int(_pick("exec_lag", base.exec_lag)),
        label_mode=str(_pick("label_mode", base.label_mode)),
        sector_neutral=bool(args.sector_neutral),
        residual_min_obs=base.residual_min_obs,
        lowdin_for_gp_library=base.lowdin_for_gp_library,
        lowdin_for_combiner=bool(args.lowdin_combiner),
        filter_adversarial_drift=bool(getattr(args, "filter_adversarial_drift", False)),
        filter_concept_drift=bool(_pick("filter_concept_drift", base.filter_concept_drift)),
        top_n=int(_pick("top_n", base.top_n)),
        rebalance_every=_pick("rebalance_every", base.rebalance_every),
        exit_rank_n=_pick("exit_rank_n", base.exit_rank_n),
        score_ema_span=_pick("score_ema_span", base.score_ema_span),
        weighting_mode=str(_pick("weighting_mode", base.weighting_mode)),
        max_sector_weight=_pick("max_sector_weight", base.max_sector_weight),
        china_trading=bool(_pick("china_trading", base.china_trading)),
        min_shares=int(_pick("min_shares", base.min_shares)),
        initial_capital=float(_pick("initial_capital", base.initial_capital)),
        rolling_wf=bool(_pick("rolling_wf", base.rolling_wf)),
        seed=args.seed,
        gp=gp_cfg,
        cv=cv_cfg,
        combiner=comb_cfg,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = build_config_from_args(args)

    universe_symbols = resolve_universe_from_args(args, default_symbols=DEFAULT_UNIVERSE)
    data_kwargs = build_data_kwargs(args)
    if args.data_provider == "synthetic":
        data_kwargs["seed"] = args.seed

    cache_ro = bool(getattr(args, "cache_read_only", True))
    price_universe = load_universe_with_banner(
        universe_symbols,
        args.start,
        args.end,
        args.interval,
        use_cache=not args.no_cache,
        cache_dir=DATA_DIR,
        cache_read_only=cache_ro,
        data_kwargs=data_kwargs,
        require_nonempty=True,
        loading_msg=(
            f"Loading {len(universe_symbols)} symbols via provider '{args.data_provider}' "
            f"({args.start} to {args.end}) ..."
        ),
    )

    intraday_5m_universe = None
    if cfg.gp.include_ms_terminals and args.data_provider != "synthetic":
        try:
            intraday_5m_universe = load_universe_with_banner(
                universe_symbols,
                args.start,
                args.end,
                "5m",
                use_cache=not args.no_cache,
                cache_dir=DATA_DIR,
                cache_read_only=cache_ro,
                data_kwargs=data_kwargs,
                require_nonempty=False,
                loading_msg=(
                    f"Loading 5m intraday bars for {len(universe_symbols)} symbols "
                    f"(cache_read_only={cache_ro}) ..."
                ),
            )
            if not intraday_5m_universe:
                intraday_5m_universe = None
        except Exception:
            intraday_5m_universe = None

    if cfg.rolling_wf:
        report, oof_scores = run_rolling_walkforward_benchmark(
            price_universe,
            cfg,
            intraday_5m_universe=intraday_5m_universe,
        )
    else:
        report, oof_scores = run_alpha_mining_benchmark(
            price_universe,
            cfg,
            intraday_5m_universe=intraday_5m_universe,
        )
    report["run_context"] = {
        "data_provider": args.data_provider,
        "start": args.start,
        "end": args.end,
        "interval": args.interval,
        "n_symbols": len(price_universe),
        "symbols": list(price_universe.keys()),
        "generated_at": utc_timestamp(),
    }

    os.makedirs(args.output_dir, exist_ok=True)
    report_path = os.path.join(args.output_dir, "alpha_mining_report.json")
    oof_path = os.path.join(args.output_dir, "oof_scores.csv")
    write_json_report(report, report_path)
    oof_scores.to_csv(oof_path)

    oof_ic = report["stage2_combiner_oof"]["ic_summary"]
    print(f"\nSaved alpha mining report to {report_path}")
    print(f"Saved OOF score panel to     {oof_path}")
    print(
        f"\nStage 1 GP: selected {report['stage1_gp']['n_selected']} factors "
        f"(fallback_to_seeds={report['stage1_gp']['fallback_to_seeds']})"
    )
    print(
        f"Stage 2 OOF: mean_ic={oof_ic['mean_ic']:.4f}, t_stat={oof_ic['t_stat']:.2f}, "
        f"ic_ir={oof_ic['ic_ir']:.2f} (n_obs={oof_ic['n_obs']})"
    )
    print("\n=== Holdout 5-Arm Comparison ===")
    for arm_key, arm in report["holdout_arms"].items():
        ic_s = arm["ic_summary"]
        # Arm (b) (equal-weight universe) is a constant panel and reports ic_summary: null.
        ic_txt = (
            "IC=n/a      (no IC)  "
            if ic_s is None
            else f"IC={ic_s['mean_ic']:+.4f} (t={ic_s['t_stat']:+.2f})"
        )
        print(
            f"  {arm_key:24s} | {ic_txt} "
            f"| Sharpe={arm['sharpe_ratio']:+.2f} | CAGR={arm['cagr']*100:+.1f}% "
            f"| Rebal={arm['total_rebalances']} Trades={arm['total_trades']}"
        )

    mon = report["monitoring"]
    print(
        f"\nMonitoring (report-only): adv_auc={mon['adversarial_validation']['auc']} "
        f"(alarm={mon['adversarial_validation']['alarm']}), "
        f"imp_decay_alarm={mon['importance_decay']['alarm']}, "
        f"turnover_alarm={mon['turnover_breaker']['alarm']} "
        f"(action={mon['turnover_breaker']['recommended_action']})"
    )
    print(f"Rule-9 Gate: {'PASS' if report['rule9_gate']['passed'] else 'FAIL'} {report['rule9_gate']['checks']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
