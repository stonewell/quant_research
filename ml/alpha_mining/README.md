# alpha_mining

Two-stage **Genetic Programming (GP) + LightGBM** cross-sectional alpha mining
sub-project (`ML1`), built as a standalone, isolated `uv` project under `ml/`.

- **Stage 1 (GP Formulaic Discovery)**: Strongly-typed expression trees
  (`panel` vs `window ∈ {3, 5, 10, 20, 40, 60}`) reusing operators directly from
  `common/alpha101_operators.py` (plus `sigmoid` and `signed_log`), optimized on
  a multi-objective fitness (`|IC| * sqrt(|IR_daily|)` net of turnover, library
  correlation, and parsimony penalties).
- **Stage 2 (Combiner: Native LightGBM & Causal Linear Shrinkage)**:
  Combines discovered factors using either `lightgbm.train` (`lambdarank` with
  piecewise-linear `label_gain`, Gaussian-rank `regression`, or `huber`, with
  optional purged validation `early_stopping_rounds`) or strictly causal linear
  combiners (`rolling_ic_ir`, `ridge_ewm`, `hybrid_ridge_lgbm`) under strict
  **Purged Group TimeSeries CV + Embargo**.
- **Production Guardrail**: **Not wired into `run_pipeline.py`,
  `strategies_config.json`, `common/strategy_spec.py`, `run_screener.py`, or
  `scripts/run_live_strategy.py`.** See `docs/development_plan.md` §2.38 for the
  SSOT task ledger (`ML2`–`ML8`).

## Isolated `uv` Environment

`ml/alpha_mining/` maintains its own `pyproject.toml`, `uv.lock`, and `.venv`
so `lightgbm>=4.3` is **never** installed into `pipeline/.venv`. Shared repo
modules (`common/*`) are reached via the standard repo-root `sys.path`
injection (`common.cli_utils.bootstrap_project_paths`), identical to
`ml/bnn_forecaster/`.

```bash
cd ml/alpha_mining
uv sync                          # one-time setup, creates ml/alpha_mining/.venv
```

Core dependencies: `pandas>=2.0`, `numpy>=1.24`, `scipy>=1.10`, `lightgbm>=4.3`,
`duckdb>=1.1`, `yfinance>=0.2` (dev: `pytest>=7.0`). No `scikit-learn`, `DEAP`,
or `gplearn`.

## Temporal Isolation & 3-Segment Split

To eliminate GP-to-combiner selection leakage, the timeline is strictly
partitioned into three non-overlapping segments separated by `gap = h + embargo`
trading bars (`h = holding_period + exec_lag`, default `5 + 1 = 6`,
`embargo = 5`):

```text
[GP Discovery] -> gap(h + e) -> [Combiner: Purged WF CV -> OOF] -> gap(h + e) -> [Holdout]
```

- **Purged CV (`amine/purged_cv.py`)**: Pure `numpy`/`pandas` (zero ML-library
  imports) with exact closed-interval symmetry:
  - Sample `i` spans closed label window `[i, i + h]`.
  - For contiguous test block `[a, b]`, pre-test training indices
    `i ∈ [a - h, a - 1]` are purged (max allowed pre-test index `a - h - 1`).
  - When `train_side="both"`, post-test indices `i ∈ [b + 1, b + h + e]` are
    purged/embargoed (min allowed post-test index `b + h + e + 1`, strictly
    disjoint from `b + h` even at `e = 0`).
  - Default `train_side="past"` (strictly causal expanding walk-forward).

## Operator Reuse & Module Layout

All 12 core time-series/cross-sectional operators (`ts_sum`, `ts_std`,
`ts_corr`, `ts_cov`, `ts_rank`, `ts_argmax`, `ts_argmin`, `ts_decay_linear`,
`cs_rank`, `cs_demean`, `cs_zscore`, `signed_power`) plus `ts_delay`,
`ts_delta`, `ts_mean`, `ts_min`, `ts_max`, `cs_scale`, `cs_indneutralize`,
`sigmoid`, and `signed_log` are imported directly from
`common/alpha101_operators.py` without reimplementation. Every GP node
immediately maps `±inf -> NaN`, re-applies the tradability availability mask
(`Close` finite), and applies a **per-node validity mask**: a terminal's mask is
`isfinite(terminal)`, a derived node's mask is the AND of its panel children's
masks (further AND-ed with the node's own finiteness). Cells whose contributing
inputs were non-finite are therefore forced to `NaN` even when a shared operator
fabricated a neutral fill (`cs_rank` -> 0.5, `cs_zscore`/`ts_corr` -> 0.0). This
matters when, e.g., `volume` is NaN while `close` is finite: the cell is
tradable, but any expression consuming `volume` there is not.

| File | Responsibility |
| :--- | :--- |
| `amine/config.py` | Validated dataclasses (`AlphaMiningConfig`, `GPConfig`, `PurgedCVConfig`, `CombinerConfig`, `MonitoringConfig`) + `small_data()` & `medium_horizon()` profiles |
| `amine/labels.py` | Execution-lagged `raw_return` (default, `exec_lag=1`), `market_residual`, `specific_residual`, `cross_sectional_rank`, `vol_normalized_sector_excess`, optional `sector_neutral` |
| `amine/purged_cv.py` | Pure `numpy`/`pandas` `PurgedGroupTimeSeriesCV`, `assert_no_leakage`, `split_timeline_three_way`, and `generate_rolling_walkforward_splits` |
| `amine/orthogonalize.py` | Signed cross-sectional Löwdin orthogonalization with optional `3*1.4826*MAD` winsorization (`n_valid < m + 2` fallback, `max(λ)*1e-6` floor, `NaN` preservation) |
| `amine/gp.py` | Strongly-typed GP trees (`GPNode`, `GPFactorMiner`), dimensionless & MS8 terminals (auto-drops `ofi_norm_5m` when 5m data absent), degenerate `op(x, x)` guard, `sequential_residual` |
| `amine/fitness.py` | Vectorized `fast_rank_ic`, `compute_newey_west_t_stat`, holding-period-scaled turnover, `regime_weights`, `sequential_residual`, `check_episode_sign_consistency` |
| `amine/combiner.py` | Native `lightgbm.train` (`lambdarank`/`regression`/`huber`, purged early stopping) + causal `rolling_ic_ir` / `ridge_ewm` / `hybrid_ridge_lgbm`, MAD winsorization |
| `amine/monitoring.py` | Adversarial validation (`AUC > 0.70`, `adv_max_feature_gain_share = 0.35`), importance decay, `rebalance_every`-aligned turnover breaker, `check_concept_drift` |
| `amine/regime_cjm.py` | Pure `numpy`/`pandas` `OnlineCausalCJM`, `fit_causal_cjm`, `filter_regime_probs` (strictly forward-only filtering, zero backward smoothing) |
| `amine/strategy.py` | Standalone `AlphaMiningStrategy(AllocationTemplate)` (`version = "1.2.0"`), **zero `lightgbm` imports**, Rank Hysteresis, causal EMA, `inv_vol`, `max_sector_weight`, strict sparse weights |
| `amine/benchmark.py` | 5-arm holdout comparison, 9-check `evaluate_rule9_gate`, `_resolve_sector_groups`, `run_rolling_walkforward_benchmark` (single ERS + DSR), `run_conditional_cjm_benchmark` |
| `run_alpha_mining.py` | Offline-default CLI (`--cache-read-only` default `True`) writing `alpha_mining_report.json` and `oof_scores.csv` |

## Standalone `AlphaMiningStrategy` (`version = "1.2.0"`)

`amine/strategy.py` exposes `AlphaMiningStrategy(AllocationTemplate)` with
`version = "1.2.0"` and **zero `lightgbm` imports** (even transitively, thanks
to lazy PEP 562 `__getattr__` in `amine/__init__.py`). It consumes a precomputed
OOF/holdout score panel without in-backtest training, rebalances every `rebalance_every`
(default `holding_period`) trading bars with optional Rank Hysteresis (`exit_rank_n >= top_n`),
causal Score EMA (`score_ema_span`), `equal` or trailing 20d `inv_vol` weighting,
and `max_sector_weight` cap, writes **explicit `0.0`** for excluded symbols on
rebalance rows, and leaves non-rebalance rows strictly `NaN` (no `ffill`).

`warmup` is a `warmup_bars()`-only knob: it exists so external walkforward
drivers can prepend a fold warmup buffer (`common/allocation_search.py`'s
`run_walkforward` already does this). `generate_weights` deliberately does
**not** skip leading bars from `warmup` -- the score panel is pre-warmed over
full history, so skipping again would double-count the warmup.

### Holdout Window vs. IC Window (disclosed mismatch)

The holdout backtest window runs to the last data row, while forward labels
leave the trailing `h = holding_period + exec_lag` rows `NaN`. Holdout
Sharpe/CAGR therefore cover `h` bars more than the holdout RankIC/`t_stat`
validation window. The report's `window_alignment` block makes this explicit
(`holdout_backtest_bars`, `holdout_ic_valid_bars`, `holdout_trailing_unlabeled_bars`,
plus first/last dates for each window); the trailing-unlabeled count always
equals `holding_period + exec_lag`. The window itself is intentionally unchanged.

### Holdout Arm (b) IC

`equal_weight_universe` uses a constant score panel, so its `holdout_arms`
entry reports `ic_summary: null` instead of a degenerate
`mean_ic=0.0 / t_stat=0.0` fabricated by `factor_ic_summary`'s constant-input
handling. In the Rule-9 gate, `beats_ew_universe_sharpe` **reads** Arm (b)'s
`sharpe_ratio` (`sr_a >= sr_b`), while its `ic_summary` (`null`) is never read.

## CLI Usage (100% Offline Synthetic Default)

The CLI defaults to `--data-provider synthetic` (zero network access):

```bash
cd ml/alpha_mining

# Fast synthetic smoke run (writes results/alpha_mining_report.json & oof_scores.csv)
uv run python run_alpha_mining.py --data-provider synthetic --small-data

# Custom GP / CV budget and output directory
uv run python run_alpha_mining.py \
  --data-provider synthetic \
  --gp-population 30 \
  --gp-generations 3 \
  --n-splits 3 \
  --output-dir /tmp/am
```

Outputs written to `--output-dir`:
- `alpha_mining_report.json`: timeline boundaries, Stage-1 GP factors & IC
  summaries, Stage-2 OOF RankIC, 5-arm holdout comparison (`lgbm_top_n`,
  `equal_weight_universe`, `best_single_seed`, `equal_weight_gp_combo`,
  `lgbm_lowdin_on`), report-only monitoring diagnostics, and Rule-9 gate status.
- `oof_scores.csv`: date × symbol out-of-fold combiner score panel.

### CLI Options Reference

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--universe` | 12 US tickers | Candidate symbol list (also supports `--universe-file` / `--universe-provider`) |
| `--data-provider` | `synthetic` | Market data provider (`synthetic` offline default, `yfinance`, `csv`) |
| `--start` / `--end` | `2018-01-01` / `2024-12-31` | History date range (`YYYY-MM-DD`) |
| `--interval` | `1d` | Bar interval |
| `--k` / `--holding-period` | `5` | Forward label holding period `k` in trading bars |
| `--exec-lag` | `1` | Execution delay in trading bars (`1` = enter at next close) |
| `--embargo-days` | `5` | Post-test embargo length in trading bars |
| `--label-mode` | `raw_return` | `raw_return`, `market_residual`, `specific_residual`, `cross_sectional_rank`, or `vol_normalized_sector_excess` |
| `--sector-neutral` | `false` | Cross-sectionally demean labels within sectors via `cs_indneutralize` |
| `--objective` | `lambdarank` | LightGBM objective: `lambdarank`, `regression`, or `huber` |
| `--combiner-type` | `lgbm` | Stage-2 combiner: `lgbm`, `rolling_ic_ir`, `ridge_ewm`, or `hybrid_ridge_lgbm` |
| `--early-stopping-rounds` | `None` | Optional time-isolated LightGBM early stopping rounds |
| `--winsorize-mad` / `--no-winsorize-mad` | `true` | Apply cross-sectional `3 * 1.4826 * MAD` winsorization before z-scoring |
| `--gp-population` | `200` (`30` with `--small-data`) | Stage-1 GP population size |
| `--gp-generations` | `20` (`3` with `--small-data`) | Stage-1 GP number of generations |
| `--top-k-factors` | `10` (`5` with `--small-data`) | Maximum non-redundant GP factors selected (`C <= 0.6`) |
| `--min-discovery-t` | `0.0` | Minimum discovery RankIC `|t_stat|` gate for GP factor selection |
| `--sequential-residual` | `false` | Enable Sequential Marginal-Residual GP factor selection |
| `--require-half-sign-consistency` | `false` | Require first-half vs second-half discovery RankIC sign consistency |
| `--dimensionless-terminals-only` | `false` | Use only dimensionless scale-invariant GP terminals |
| `--n-splits` | `5` (`3` with `--small-data`) | Number of Purged Walk-Forward CV splits |
| `--top-n` | `5` | Top-N holdings in the backtest book |
| `--rebalance-every` | `None` (`holding_period`) | Rebalance cadence in trading bars |
| `--exit-rank-n` | `None` | Rank hysteresis exit threshold (`>= top_n`) |
| `--score-ema-span` | `None` | Optional causal EMA span on score panel |
| `--weighting-mode` | `equal` | Portfolio weighting across top-N: `equal` or `inv_vol` |
| `--max-sector-weight` | `None` | Optional single-sector weight cap in `(0, 1]` |
| `--lowdin-combiner` | `false` | Enable signed Löwdin orthogonalization before LightGBM combiner |
| `--include-ms-terminals` | `false` | Include Track-MS microstructure terminals (caps GP `max_depth <= 4`; omits `ofi_norm_5m` if 5m data absent) |
| `--ms-lookback` | `20` | Lookback window for Track-MS GP terminals |
| `--asymmetric-long-only` | `false` | Enable piecewise-linear asymmetric long-only `label_gain` |
| `--long-leg-weight-multiplier` | `2.0` | Upper-tail `label_gain` multiplier when `--asymmetric-long-only` is set |
| `--filter-adversarial-drift` | `false` | Drop GP features with adversarial drift AUC > threshold before Stage-2 fitting |
| `--filter-concept-drift` | `false` | Drop GP features whose RankIC sign flips between discovery and combiner |
| `--china-trading` | `false` | Enable China A-share trading rules (T+1, stamp tax, lot rounding, price limits) |
| `--min-shares` | `1` | Minimum share lot size (`100` for A-share lot rounding) |
| `--initial-capital` | `100000.0` | Initial portfolio capital (`1000000` recommended for 100-stock A-share pools) |
| `--rolling-wf` | `false` | Run multi-fold Rolling Walk-Forward OOS benchmark with single ERS & DSR |
| `--cache-read-only` / `--no-cache-read-only` | `true` | Open DuckDB cache in read-only mode so production DB is never written |
| `--profile` | `default` | Named config profile: `default`, `small_data`, or `china_1m_optimal` (P3 100-stock/1M RMB optimal) |
| `--n-bagging-seeds` | `None` (`1`/`5`) | Number of LightGBM bagging seeds per fold (`5` in `china_1m_optimal`) |
| `--num-boost-round` | `None` (`300`/`50`) | LightGBM fixed boosting rounds |
| `--max-depth` / `--num-leaves` | `None` | LightGBM tree depth / max leaves override |
| `--lambda-l2` / `--feature-fraction` | `None` | LightGBM L2 regularization / column subsampling override |
| `--small-data` | `false` | Use compact GP/LightGBM/CV profile for fast synthetic runs |
| `--seed` | `42` | Deterministic RNG seed |
| `--no-cache` | `false` | Disable shared DuckDB OHLCV caching |
| `--output-dir` | `ml/alpha_mining/results` | Output directory for `alpha_mining_report.json` and `oof_scores.csv` |

## Offline Tests

All unit tests run 100% offline on synthetic data (no network, no `tests/__init__.py`):

```bash
cd ml/alpha_mining
uv run pytest tests -v -m "not slow"
```

Verify that `lightgbm` remains strictly absent from `pipeline/.venv`:

```bash
cd pipeline
uv run python -c "import importlib.util as u, sys; sys.exit(u.find_spec('lightgbm') is not None)"
```
