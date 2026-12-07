# ml/alpha_mining (ML1) 跨截面两阶段 GP + LightGBM Alpha 因子挖掘体系与投研实操指南

> **单一真实信源（SSOT）说明**：
> 本指南为 `ml/alpha_mining`（`ML1` 族）跨截面 Alpha 挖掘子项目的架构、算法理论、挖掘流程、
> 命令行实操与准入门禁指南。所有量化研发任务拆解、状态追踪与排期一律集中于
> [`docs/development_plan.md`](file:///home/stone/Work/github/quant/docs/development_plan.md)
> （见 §2.15 Track M 与 §2.38 `ML2`–`ML8`），本文件不维护任何平行的任务列表。

---

## 1. 概述与核心架构隔离

`ml/alpha_mining` 是本量化工程在 `ml/` 目录下构建的独立跨截面 Alpha 挖掘子项目（代号 `ML1`），
采用**两阶段流水线架构**：
- **阶段一（符号化遗传规划因子挖掘，GP Formulaic Discovery）**：
  基于强类型表达式树自动挖掘高秩 IC、低相关性、抗拟合的显式 Alpha 公式。
- **阶段二（原生 LightGBM / 因果线性组合器，Stage-2 Combiner）**：
  支持原生 `lightgbm.train`（`lambdarank` 分段线性增益、高斯排序 `regression`、鲁棒 `huber` 目标，支持时间隔离早停 `--early-stopping-rounds`）以及严格因果滚动线性组合器（`rolling_ic_ir`、`ridge_ewm`、`hybrid_ridge_lgbm`），在严格净化交叉验证与时空禁运下融合多项弱相关符号化 Alpha。

```mermaid
flowchart LR
    A["[阶段一: GP 因子发现]\n(GP Discovery)"] -->|"间隔 gap(h + e)"| B["[阶段二: 净化时序交叉验证]\n(Purged WF CV -> OOF)"]
    B -->|"间隔 gap(h + e)"| C["[阶段三: 5 臂样本外检验]\n(Holdout Backtest & 9-Gate)"]
```

### 1.1 独立 `uv` 环境与绝对零污染生产护栏

1. **环境完全隔离**：
   `ml/alpha_mining/` 拥有独立的 `pyproject.toml`、`uv.lock` 与 `.venv` 虚拟环境。
   引入 `lightgbm>=4.3` 专用于非线性融合，**绝不安装进主投研环境 `pipeline/.venv`**。
   跨目录复用 `common/*` 基础设施时，通过 `common.cli_utils.bootstrap_project_paths`
   注入 `sys.path`，与 `ml/bnn_forecaster/` 保持完全一致的物理隔离标准。
2. **生产路径解耦护栏**：
   `ml/alpha_mining` 为独立的离线因子挖掘与策略研发引擎，**严禁直连**以下生产路径：
   - 不挂入全流水线调度器 `pipeline/run_pipeline.py`；
   - 不直连策略配置中心 `pipeline/research_strategy/strategies_config.json`；
   - 不修改静态模板注册表 `common/strategy_spec.py`；
   - 不接入基本面选股器 `run_screener.py` 与实盘下单器 `scripts/run_live_strategy.py`。
   仅当挖掘所得因子在独立的 `AlphaMiningStrategy` 中通过全套门禁后，才允许作为独立
   配置项进行后续工程化考量。

### 1.2 三段严格时空隔离（Zero Selection Leakage）

为从机制上彻底根除「从因子发现到组合学习」的选择性未来函数（Selection Leakage），
整段历史数据在时间轴上被机械切分为互不相交的三大区间，且区间之间必须插入宽度为
`gap = h + embargo` 个交易日（其中 $h = \text{holding\_period} + \text{exec\_lag}$，
默认 $5 + 1 = 6$；$\text{embargo} = 5$）的时空禁区：
- **第一段：`[GP Discovery]`**：仅用于阶段一符号化因子池的进化与适应度评估。
- **中间隔离带：`gap(h + e)`**：防止前瞻收益标签回流覆盖。
- **第二段：`[Purged WF CV]`**：仅用于阶段二 LightGBM 组合器的因果推演与袋外分数生成。
- **中间隔离带：`gap(h + e)`**：防止交叉验证测试集泄漏至样本外。
- **第三段：`[Holdout]`**：最终的盲测样本外对比窗口，严禁参与任何超参数调整或因子发现。

---

## 2. 算子库、终端特征与内置 9 项 Rule-9 门禁

### 2.1 基础终端、无量纲终端与 MS8 微观结构终端

阶段一 GP 表达式树的输入终端（Terminals）覆盖横截面基础价量、无量纲相对结构原语与微观流动性：

| 终端类别 | 终端符号 | 物理含义与构建规则 | 树深约束 |
| :--- | :--- | :--- | :--- |
| **基础终端** (8 个) | `open`, `high`, `low`, `close` | 每日 OHLC 基础价格（开启 `--dimensionless-terminals-only` 时剔除） | 默认 $\le 6$ |
| | `volume` | 每日成交量（开启 `--dimensionless-terminals-only` 时剔除） | 默认 $\le 6$ |
| | `vwap` | 成交量加权均价代理（`vwap_proxy`，`--dimensionless-terminals-only` 时剔除） | 默认 $\le 6$ |
| | `returns` | 当日日度收益率 (`close / ts_delay(close, 1) - 1`) | 默认 $\le 6$ |
| | `adv20` | 20 日平均成交金额 (`adv(20)`，`--dimensionless-terminals-only` 时剔除） | 默认 $\le 6$ |
| **无量纲终端** (`ML6`/`ML8`, 9 个) | `intraday_ret`, `hl_range`, `close_pos`, `vwap_dev`, `log_vol_ratio`, `log_adv20` | 尺度不变相对价量原语（`--dimensionless-terminals-only` 时保留，与 `returns` 共同构成纯无量纲基座） | 默认 $\le 6$ |
| | `info_discreteness`, `dist_52w_high`, `vcp_contraction` | 中期结构原语：Da-Gurun-Warachka 信息离散度、距 52 周高点距离、10d/60d 波动率收缩比 | 默认 $\le 6$ |
| **微观结构终端** (MS8, 4 个) | `ofi_norm_5m` | 5 分钟盘口订单流不平衡归一化均值（**虚设终端守卫**：未加载有效 5m 数据时自动剔除） | 强制约束 $\le 4$ |
| *(需开启 `--include-ms-terminals`)* | `cyq_cost_deviation` | 筹码平均持仓成本偏离度 | 强制约束 $\le 4$ |
| | `cyq_quantile_spread_90_10` | 筹码 90% 与 10% 分位数跨度（集中度） | 强制约束 $\le 4$ |
| | `peer_mom` | 申万行业/同行截面动量均值 | 强制约束 $\le 4$ |

> [!IMPORTANT]
> **微观特征防过拟合与虚设终端守卫 (`ML3`)**：
> 1. 传入 `--include-ms-terminals` 时，`amine/config.py` 自动将 GP 最大深度压低至 $\le 4$（`min(base.gp.max_depth, 4)`）；
> 2. 当 `intraday_5m_universe` 未加载（如 `synthetic` 或无 5m 缓存）或无有效有限值时，`build_terminals` 与 `GPFactorMiner.mine` 会显式剔除 `ofi_norm_5m`，彻底杜绝 `0/30` 虚设终端浪费搜索槽位。
> 3. **GP 退化公式与行业透传 (`ML4`/`ML6`)**：生成/交叉/变异/评估阶段拦截 `ts_corr(x, x)`、`ts_cov(x, x)`、`sub(x, x)`、`div(x, x)` 同子树退化公式；`benchmark.py` 通过 `_resolve_sector_groups` 透传真实行业分组至 `GPFactorMiner(..., sector_groups=...)`，保证 `cs_indneutralize` 真实生效；适应度函数按 `holding_period` 对 $k$-日换手率缩放，并支持 `--min-discovery-t`、`--require-half-sign-consistency` 与 `--sequential-residual`（顺序边际残差 GP）。

### 2.2 核心算子复用与单元级有效性掩码

本子项目直接复用 `common/alpha101_operators.py` 中的全部经典算子，零重复实现：
- **时序时相算子**：`ts_delay`, `ts_delta`, `ts_mean`, `ts_min`, `ts_max`, `ts_sum`,
  `ts_std`, `ts_rank`, `ts_decay_linear`, `ts_argmax`, `ts_argmin`
- **时序关联算子**：`ts_corr`, `ts_cov`
- **截面变换算子**：`cs_rank`, `cs_demean`, `cs_zscore`, `cs_scale`, `cs_indneutralize`
- **非线性数学映射**：`signed_power`, `sigmoid`, `signed_log`

**单元级有效性掩码机制（Validity Masking）**：
为防止算子中性填充（如 `cs_rank` 产生中位数 0.5、`ts_corr` 产生 0.0）掩盖真实的无效数据，
每个 GP 节点在计算时不仅将 $\pm\infty \to \text{NaN}$，还对其子节点的输入有效性执行
严格的按位与（AND）校验。若某个股票某日的 `volume` 缺失，则任何消费 `volume` 的子树在该格
强制置为 `NaN`，彻底隔绝虚假中性信号。

### 2.3 5 臂 Holdout 对照实验设计

样本外 Holdout 窗口通过 `common.allocation_backtester.run_allocation_backtest` 同步
跑通 5 个对照臂，严格计入真实滑点与佣金摩擦：
- **Arm (a) `lgbm_top_n`**：主实验臂。LightGBM 组合器模型打分 Top-N 等权持仓。
- **Arm (b) `equal_weight_universe`**：基准臂。全标的池等权买入持有。
  *注：常数打分截面不计算假 IC，报告中如实返回 `ic_summary: null`。*
- **Arm (c) `best_single_seed`**：单因子对照臂。阶段一在发现期表现最优的单一种子因子。
- **Arm (d) `equal_weight_gp_combo`**：线性组合对照臂。挖掘所得 Top-K 个 GP 因子 z-score 简单等权。
- **Arm (e) `lgbm_lowdin_on`**：正交消融臂。在输入 LightGBM 前施加 Löwdin 符号对称正交化变换。

### 2.4 内置 9 项 Rule-9 实证门禁（`evaluate_rule9_gate`）与 HAC / Rolling WF

根据 `AGENTS.md` Rule 9（策略或交易代码变更前必须证明正向增益），`amine/benchmark.py::evaluate_rule9_gate` 升级为以下 **9 项**硬门禁（全 True 判定为 `passed: true`）：

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│                      ML1 内置 Rule-9 实证检验准出 9 门禁                     │
├───────────────────────────────┬─────────────────────────────────────────────┤
│ 1. holdout_t_stat_ge_2        │ 样本外 RankIC t 统计量 >= 2.0 (HLZ 门槛)    │
│ 2. beats_seed_ic              │ 组合器 RankIC >= 最佳单因子 (a >= c)        │
│ 3. beats_seed_sharpe          │ 扣费后净夏普比率 >= 最佳单因子 (a >= c)     │
│ 4. beats_eq_gp_ic             │ 组合器 RankIC >= GP 因子简单等权平均 (a >= d)│
│ 5. beats_eq_gp_sharpe         │ 扣费后净夏普比率 >= GP 因子简单等权 (a >= d)│
│ 6. beats_ew_universe_sharpe   │ 扣费后净夏普 >= 全池等权基准 (a >= b)        │
│ 7. annual_turnover_le_24x     │ 年化换手率 <= 24.0x/yr (MS28 红线硬约束)    │
│ 8. non_starvation             │ 总调仓次数 > 0 且成交笔数 > 0 (反饥饿硬门禁) │
│ 9. no_monitoring_alarm        │ 对抗漂移 AUC <= 0.70、特征无衰减、无熔断告警 │
└───────────────────────────────┴─────────────────────────────────────────────┘
```

- **Newey-West HAC 修正 (`ML7`)**：当 `holding_period > 1` 时，`_clean_ic_summary` 同步调用 `compute_newey_west_t_stat(ic_series, lag=holding_period - 1)` 报告 `t_stat_hac`，消除重叠持有期带来的自相关虚高。
- **多折 Rolling Walk-Forward + 单次 ERS/DSR (`ML7`)**：开启 `--rolling-wf` 调用 `run_rolling_walkforward_benchmark`（基于 `generate_rolling_walkforward_splits`），在全量拼接 OOS 净值上执行**单次** `run_ers_validation`（Rule 4）与 `deflated_sharpe_ratio`（DSR）校正。
- **因果体制条件挖掘 (`ML8`)**：`amine/regime_cjm.py` 提供纯 numpy 单向因果连续跳跃模型 `OnlineCausalCJM` / `fit_causal_cjm` / `filter_regime_probs`（严格禁止倒序后向平滑，未来篡改 `< 1e-12` 不变），配合 `run_conditional_cjm_benchmark` 完成静态基线 vs 硬切片 vs CJM 软概率插值 3 臂对照。

---

## 3. 四阶段系统化挖掘推进计划

### 阶段 0：独立环境初始化与离线隔离校验

确保工程完全在 `ml/alpha_mining/` 专属环境运行，并验证宿主 `pipeline/.venv` 未受污染：

```bash
# 1. 激活并同步独立环境
cd /home/stone/Work/github/quant/ml/alpha_mining
uv sync

# 2. 运行快速离线单元测试
uv run pytest tests -v -m "not slow"

# 3. 严格验证 pipeline/.venv 零 lightgbm 污染 (退出码须为 0)
cd /home/stone/Work/github/quant/pipeline
uv run python -c "import importlib.util as u, sys; sys.exit(u.find_spec('lightgbm') is not None)"
```

### 阶段 1：样本池配置、多头非对称增益与标签构造

1. **标的池规模**：
   - 避免使用 $N \le 20$ 窄池，建议采用宽截面标的池（$N \ge 50 \sim 100$，例如
     `docs/universe/china/core_satellite_200k_stocks.txt` 或 A 股中证 500/800 宽池），
     保证截面排序学习有充分的样本深度。
2. **纯多头非对称增益、MAD 缩尾与防过拟合融合（`ML3`–`ML5`）**：
   - `--asymmetric-long-only` 在 `lambdarank` 下采用温和分段线性 `label_gain`（废除 `2**b - 1` 指数爆炸与 `sample_weight` 二次叠乘）；同时支持 `--objective huber`、时间隔离早停 `--early-stopping-rounds`、截面 `3 * 1.4826 * MAD` 缩尾（`--winsorize-mad`，默认 `True`）及因果动态组合器 `--combiner-type`（`lgbm` / `rolling_ic_ir` / `ridge_ewm` / `hybrid_ridge_lgbm`）。
3. **对抗漂移与概念漂移双门控（`--filter-adversarial-drift` / `--filter-concept-drift`）**：
   - `--filter-adversarial-drift` 在 Stage 2 前置比对“发现期”与“验证期”特征分布（含 `adv_max_feature_gain_share = 0.35` 单特征增益占比上限裁剪）；
   - `--filter-concept-drift` 调用 `check_concept_drift`（严格仅用 `discovery_dates` vs `combiner_dates`）前置剔除 IC 符号翻转因子，绝不窥探 Holdout。
4. **标签模式与组合构建控制（`ML2` / `ML8`）**：
   - `--label-mode` 支持 5 种模式：`raw_return`、`market_residual`、`specific_residual`、`cross_sectional_rank`、`vol_normalized_sector_excess`；
   - 组合构建支持 `--rebalance-every`、`--exit-rank-n`（Rank Hysteresis）、`--score-ema-span`、`--weighting-mode`（`equal` / `inv_vol`）与 `--max-sector-weight`。

### 阶段 2：多种子对照网格与表达式稳健性筛选

为防止遗传算法的随机性引入虚假 Alpha，必须运行多种子网格对照：

1. **种子对照网格**：
   - 纯量价基线：`--seed 42`、`--seed 101`、`--seed 2026`（基础 8 终端）；
   - 微观结构增强臂：相同 3 个随机种子，附加 `--include-ms-terminals`。
2. **稳定因子筛选标准**：
   - **跨种子复现度**：核心算子结构（如量价背离、波动率加权反转）在至少 2 个种子中自发涌现；
   - **紧凑性原则（Parsimony）**：公式节点数 $\le 15$，拒绝树深膨胀的冗余长公式；
   - **无漂移警报**：无对抗验证告警，且袋外（OOF）RankIC 与训练集无断崖式衰减（$< 50\%$）。

### 阶段 3：双层严格准出与 MS28 红线防范

挖掘所得候选方案必须历经“内置门禁 + 深度复审”双层过滤：

1. **第一层：ML1 内置 Rule-9 门禁**：
   - 必须在生成的 `alpha_mining_report.json` 中达到 `rule9_gate.passed == true`。
2. **第二层：`backtest-deep-review` 6-Gate 准出复审**：
   - 利用 `amine/strategy.py` 中的 `AlphaMiningStrategy`（当前 `version = "1.2.0"`，
     支持 `exit_rank_n`、`score_ema_span`、`weighting_mode="inv_vol"` 与 `max_sector_weight`，
     且借助 PEP 562 延迟加载实现了**对 `lightgbm` 的零依赖**）；
   - 驱动其进入 `common/allocation_backtester.py` 与 18 折因果步进回测框架，接受
     Option B 步进配对 $t$ 检验（$t \ge 2.0$）、ERS 等效随机搜索（$\ge 80\%$）、0/25/50 bps
     成本压力测试以及 5 票 LOO 脆弱性测试。
3. **MS28 红线教训警示（The Boundary Churn Trap）**：
   - 详见 `docs/version.md` §66：硬性将无滞后缓冲的高频/短周期微观因子嵌入长周期
     组合（如 CFSB），极易导致调仓边界反复震荡（Flip-Flop），换手率剧增至 $>24\times/\text{yr}$，
     最终被交易印花税与滑点彻底吞噬超额。
   - **铁律**：严禁未经平滑缓冲直接将短周期微观 Alpha 因子与主航道波段策略生硬融合。

### 3.4 AlphaMiningStrategy 信号更新机制与双频解耦实践（低频重训 + 每日增量推理）

1. **`AlphaMiningStrategy` 是无状态只读消费壳**：
   - `AlphaMiningStrategy`（`v1.2.0`，零 `lightgbm` 导入）本身不触发任何训练或因子挖掘；
   - 重跑 `run_alpha_mining.py` 永不修改策略源码，仅向 `--output-dir` 输出新的 `oof_scores.csv` 与 `alpha_mining_report.json`。

2. **重跑确定性与区间滚动规律**：

   | 重跑条件 | 输出行为与 `score_panel` 变化 |
   | :--- | :--- |
   | 同数据区间 + 同参数 + 同 `--seed` | 100% 确定性逐位复现，因子组合、组合器权重与 `oof_scores.csv` 完全一致 |
   | 同区间换 `--seed` | 遗传编程进化出不同的因子组合与全新的 `score_panel` |
   | 更换或滚动扩展数据区间 | 三段切分 / Rolling WF 窗口整体前移，重新挖掘因子并拟合组合器，生成全新 `score_panel` 快照 |

   > 仅当把新生成的 `score_panel` 注入 `AlphaMiningStrategy(score_panel=...)` 时，策略的信号输入与目标持仓才会随之更新。

3. **正确做法（双频解耦，严禁每日重跑 GP 进化）**：
   - **低频重训（如每季度 / 每半年）**：在隔离环境 `ml/alpha_mining/.venv` 中重跑 GP 进化与 Stage-2 组合器拟合，经 Rule-9 门禁验证通过后，冻结因子公式库与组合器权重；
   - **每日增量推理（Stage-0）**：每日收盘后仅使用已冻结的因子公式与组合器，对最新行情推理出当日横截面打分并追加至 `score_panel`（校验 `max_score_date >= as_of_date`），再交由主环境 `pipeline/.venv` 中的 `AlphaMiningStrategy` 结合 Rank Hysteresis（`15 -> 30`）生成稀疏目标权重与实盘订单。

---

## 4. 可直接执行的命令行实操手册

所有命令执行均应在 `ml/alpha_mining/` 目录下完成。

### 4.1 100% 离线合成数据极速冒烟验证

使用内置紧凑配置 `--small-data`，完全断网运行端到端流水线（约 15~30 秒完成）：

```bash
cd /home/stone/Work/github/quant/ml/alpha_mining

uv run python run_alpha_mining.py \
  --data-provider synthetic \
  --small-data \
  --seed 42 \
  --output-dir results/smoke_test
```

### 4.2 A 股 100 股宽截面真实交易研究命令（1M RMB + `ML2`–`ML7` 防线）

> [!CAUTION]
> **本地缓存安全与隔离 DuckDB 副本规范**：
> 1. `run_alpha_mining.py` 默认开启 `--cache-read-only`（`True`），严禁写入生产 DuckDB；
> 2. 宽截面（100 股 `core_satellite_200k_stocks.txt`）建议配置 **`--initial-capital 1000000`（100 万 RMB）**，避免 10 万/20 万在 100 股整手 (`--min-shares 100`) 下因单票最小下单额过高导致严重截断失真；
> 3. 若需针对特定研究库文件（如隔离 DuckDB 只读副本 `/tmp/opencode/alpha_mining_100_1m/cache/cache.duckdb`）执行实验，应通过临时 runner 脚本以 `load_universe(..., cache_dir=..., cache_read_only=True)` 加载并在运行前后校验 `md5sum`。

```bash
cd /home/stone/Work/github/quant/ml/alpha_mining

uv run python run_alpha_mining.py \
  --data-provider fuyao \
  --universe-file /home/stone/Work/github/quant/docs/universe/china/core_satellite_200k_stocks.txt \
  --start 2021-01-01 \
  --end 2026-11-20 \
  --k 10 \
  --exec-lag 1 \
  --top-n 15 \
  --exit-rank-n 30 \
  --weighting-mode inv_vol \
  --dimensionless-terminals-only \
  --sequential-residual \
  --china-trading \
  --min-shares 100 \
  --initial-capital 1000000 \
  --cache-read-only \
  --seed 42 \
  --output-dir results/china_core100_1m_baseline
```

### 4.3 本地缓存 A 股微观结构、因果组合器与 Rolling WF 挖掘臂

启用 MS8 微观特征（无 5m 缓存时自动剔除 `ofi_norm_5m`）、`ridge_ewm` 因果组合器、概念漂移过滤与 Rolling Walk-Forward 终审：

```bash
cd /home/stone/Work/github/quant/ml/alpha_mining

uv run python run_alpha_mining.py \
  --data-provider fuyao \
  --universe-file /home/stone/Work/github/quant/docs/universe/china/core_satellite_200k_stocks.txt \
  --start 2021-01-01 \
  --end 2026-11-20 \
  --k 10 \
  --exec-lag 1 \
  --top-n 15 \
  --exit-rank-n 30 \
  --weighting-mode inv_vol \
  --label-mode vol_normalized_sector_excess \
  --include-ms-terminals \
  --asymmetric-long-only \
  --combiner-type ridge_ewm \
  --filter-adversarial-drift \
  --filter-concept-drift \
  --china-trading \
  --min-shares 100 \
  --initial-capital 1000000 \
  --rolling-wf \
  --cache-read-only \
  --seed 42 \
  --output-dir results/china_core100_1m_rolling_wf
```

### 4.4 自动化报告解析脚本

运行后利用 Python 快速提取评估核心指标与门禁裁决：

```bash
python -c '
import json, sys
report_path = "results/china_core100_1m_baseline/alpha_mining_report.json"
with open(report_path) as f:
    r = json.load(f)

print("=== 1. 窗口对齐情况 ===")
print(json.dumps(r.get("window_alignment", {}), indent=2))

print("\n=== 2. 挖掘出的 Top 因子 ===")
for fac in r.get("stage1_gp", {}).get("factors", []):
    ic_s = fac.get("discovery_ic_summary") or {}
    print(f"[{fac.get(\"name\")}] IC: {ic_s.get(\"mean_ic\", 0.0):.4f}, IR: {ic_s.get(\"ic_ir\", 0.0):.2f} -> {fac.get(\"expression\")}")

print("\n=== 3. Holdout 5 臂核心表现 ===")
for arm_name, arm in r.get("holdout_arms", {}).items():
    ic = (arm.get("ic_summary") or {}).get("mean_ic", "N/A")
    print(f"Arm {arm_name:22s} | Sharpe: {arm.get(\"sharpe_ratio\"):.4f} | CAGR: {arm.get(\"cagr\")*100:.2f}% | IC: {ic}")

print("\n=== 4. Rule-9 准出门禁裁决 ===")
gate = r.get("rule9_gate", {})
print(f"Final Status: {\"PASS 🟢\" if gate.get(\"passed\") else \"FAIL 🔴\"}")
for k, v in gate.get("checks", {}).items():
    print(f"  - {k:22s}: {v}")
'
```

> [!TIP]
> **100 股 / 1M RMB 实证调参经验（2026-12-06）**：
> 1. **浅树强正则显著提升多折泛化**：在 `objective="huber"` 下采用 `max_depth=3, num_leaves=7, lambda_l2=10.0, feature_fraction=0.6, min_child_samples=200, early_stopping_rounds=20`（`R1`），可将 3-Fold Rolling WF OOS 夏普从无强正则基线的 `1.178` 提升至 **`1.614`**（CAGR `25.39% → 40.43%`，`DSR=1.0000`，`ERS=1.00/trusted`）。
> 2. **长周期 `k=20` 配合 `OnlineCausalCJM` 收益显著**：在 `k=20` 下使用 `OnlineCausalCJM` 的 `hard_regime_slice`，可将 2-Fold OOS 夏普从静态基线 `0.970` 提至 **`1.780`**（CAGR **`60.12%`**，年化换手 **`10.39x`**）。
> 3. **标签模式避坑**：`vol_normalized_sector_excess` 在 100 股实测中出现显著退化（Holdout Sharpe `0.581`、IC `-0.0070`），不建议替代 `raw_return`。

---

## 5. CLI 核心参数速查表

| 参数名称 | 命令行参数 | 默认值 | 作用说明与调优建议 |
| :--- | :--- | :---: | :--- |
| **标的池指定** | `--universe` / `--universe-file` | 12 US tickers | 支持直接传代码列表或 `txt` 文件路径 |
| **数据源** | `--data-provider` | `synthetic` | 默认离线测试；实盘研究使用 `fuyao` |
| **历史日期** | `--start` / `--end` | `2018-01-01` / `2024-12-31` | 格式 `YYYY-MM-DD` |
| **K 线周期** | `--interval` | `1d` | 行情 Bar 周期 |
| **前瞻预测周期** | `--k`, `--holding-period` | `5` | 收益标签跨度（交易日） |
| **执行延迟** | `--exec-lag` | `1` | 隔夜下单设为 1，确保次日收盘进入，防盘中偷价 |
| **时空禁运天数** | `--embargo-days` | `5` | 交叉验证与阶段切割时的禁运天数 |
| **收益标签模式** | `--label-mode` | `raw_return` | `raw_return`、`market_residual`、`specific_residual`、`cross_sectional_rank`、`vol_normalized_sector_excess` |
| **行业中性化** | `--sector-neutral` | `False` | 是否在行业截面内通过 `cs_indneutralize` 去均值 |
| **融合目标函数** | `--objective` | `lambdarank` | `lambdarank`、`regression` 或 `huber` |
| **Stage-2 组合器** | `--combiner-type` | `lgbm` | `lgbm`、`rolling_ic_ir`、`ridge_ewm` 或 `hybrid_ridge_lgbm` |
| **早停轮数** | `--early-stopping-rounds` | `None` | LightGBM 纯训练期尾部隔离早停轮数 |
| **MAD 缩尾** | `--winsorize-mad` / `--no-winsorize-mad` | `True` | 截面 z-score 前执行 `3 * 1.4826 * MAD` 缩尾 |
| **种群规模** | `--gp-population` | `200` (`30`)* | GP 每一代个体数量 |
| **进化代数** | `--gp-generations` | `20` (`3`)* | GP 迭代轮数 |
| **精选因子数** | `--top-k-factors` | `10` (`5`)* | 经去重与低相关约束后入选的最大因子数 |
| **发现期 t 门槛** | `--min-discovery-t` | `0.0` | GP 入选最低发现期 `|t_stat|` 门禁 |
| **边际残差 GP** | `--sequential-residual` | `False` | 开启 Sequential Marginal-Residual GP 搜索 |
| **半期同号门禁** | `--require-half-sign-consistency` | `False` | 要求发现期前后两半段 RankIC 同号 |
| **纯无量纲终端** | `--dimensionless-terminals-only` | `False` | 剔除裸 OHLC/量/VWAP/ADV20 绝对水平终端 |
| **净化 CV 折数** | `--n-splits` | `5` (`3`)* | 时序步进交叉验证折数 |
| **持仓标的数** | `--top-n` | `5` | 回测时持有的前 N 只标的 |
| **调仓步长** | `--rebalance-every` | `None` (`holding_period`) | 组合调仓周期（交易日） |
| **滞后缓冲带** | `--exit-rank-n` | `None` | Rank Hysteresis 在位者保留排名上限（`>= top_n`） |
| **评分 EMA 平滑** | `--score-ema-span` | `None` | 组合构建前对打分面板做严格因果 EMA 平滑 |
| **组合加权方式** | `--weighting-mode` | `equal` | `equal`（等权）或 `inv_vol`（20d 逆波动率加权） |
| **单行业上限** | `--max-sector-weight` | `None` | 单一行业权重上限，范围 `(0, 1]` |
| **Löwdin 正交化** | `--lowdin-combiner` | `False` | 组合器输入前是否施加对称正交化 |
| **微观结构终端** | `--include-ms-terminals` | `False` | 纳入 MS 微观特征，自动锁树深 $\le 4$（无 5m 时剔除 `ofi_norm_5m`） |
| **微观回看窗口** | `--ms-lookback` | `20` | Track-MS 终端回看窗口长度 |
| **纯多头增益** | `--asymmetric-long-only` | `False` | 开启分段线性 `label_gain` 多头偏向权重 |
| **多头增益倍数** | `--long-leg-weight-multiplier` | `2.0` | 多头端 `label_gain` 放大系数 |
| **对抗漂移过滤** | `--filter-adversarial-drift` | `False` | 自动剔除发现期与检验期分布漂移特征 |
| **概念漂移过滤** | `--filter-concept-drift` | `False` | 自动剔除发现期与组合期间 RankIC 符号翻转特征 |
| **A 股真实制度** | `--china-trading` | `False` | 开启 A 股 T+1、印花税、整手取整与涨跌停 |
| **最小股数/整手** | `--min-shares` | `1` | 最小交易股数（A 股宽截面设为 `100`） |
| **初始资金** | `--initial-capital` | `100000.0` | 回测初始资金（100 股 A 股池建议 `1000000`） |
| **滚动 WF 评估** | `--rolling-wf` | `False` | 开启多折 Rolling Walk-Forward + 单次 ERS/DSR |
| **只读缓存开关** | `--cache-read-only` / `--no-cache-read-only` | `True` | DuckDB 缓存默认只读打开，严防污染生产库 |
| **禁用缓存** | `--no-cache` | `False` | 彻底禁用共享 DuckDB OHLCV 缓存 |
| **预设配置档** | `--profile` | `default` | 可选 `default`、`small_data`、`china_1m_optimal`（固化 P3 最优 100 股 1M RMB 参数） |
| **Bagging 种子数** | `--n-bagging-seeds` | `None` (`1`/`5`) | LightGBM 每折多种子 Bagging 数量（`china_1m_optimal` 默认 `5`） |
| **提升树轮数** | `--num-boost-round` | `None` (`300`/`50`) | LightGBM 固定迭代轮数 |
| **树深 / 叶数** | `--max-depth` / `--num-leaves` | `None` | LightGBM 树深与最大叶数上限 |
| **L2 正则 / 列采样** | `--lambda-l2` / `--feature-fraction` | `None` | LightGBM L2 正则系数与列采样比例 |
| **轻量冒烟配置** | `--small-data` | `False` | 快速离线冒烟参数缩减配置 |
| **确定性种子** | `--seed` | `42` | 随机数发生器种子，保证 100% 实验可复现 |
| **输出目录** | `--output-dir` | `ml/alpha_mining/results` | `alpha_mining_report.json` 与 `oof_scores.csv` 输出目录 |

*\*注：括号内为开启 `--small-data` 时的自动覆盖值。*

---

## 6. 常见陷阱与避坑清单

1. **绝对禁止在主环境安装 LightGBM**：
   切记不要在项目根目录或 `pipeline/` 下运行 `pip install lightgbm`。所有涉及 LightGBM 的
   命令必须通过 `cd ml/alpha_mining && uv run ...` 调用。
2. **Holdout 测试集与 IC 统计窗口的末尾差分（Disclosed Mismatch）**：
   由于前瞻回报标签需要 $h = \text{holding\_period} + \text{exec\_lag}$ 天进行未来收益结算，
   Holdout 窗口最后 $h$ 个交易日的标签为 `NaN`。因此，回测净值曲线会走到最后一天，而
   RankIC 计算会比回测少 $h$ 个有效 Bar。报告中的 `window_alignment` 已完全披露该差异，
   此为数学固有特性，绝非时间轴对齐 Bug。
3. **等权基准 Arm (b) 报 `ic_summary: null` 属预期行为**：
   全市场等权基准的打分截面为恒定值，数学上不存在相关性。系统如实赋予 `null`，避免伪造
   零 IC；Rule-9 门禁中的 `beats_ew_universe_sharpe` **会读取** Arm (b) 的 `sharpe_ratio`（`sr_a >= sr_b`），仅不读取其为 `null` 的 `ic_summary`。
4. **DuckDB 跨源写库锁冲突**：
   多 Agent 或并发脚本在同一数据目录运行时，避免在未加参数的情况下同时发起 DuckDB 写操作。
   离线因子挖掘请保持默认 `--cache-read-only`（默认 `True`）或使用隔离的只读 DuckDB 副本，防止锁争用与写库污染。
5. **MS28 红线重申：绝不硬融未平滑的高频因子**：
   在挖掘微观结构 Alpha 时，切记高频因子的生命周期与换手损耗。未经过进出缓冲带（Hysteresis）
   和低频滤波的因子，绝不可直接接入中低频波段体系。
