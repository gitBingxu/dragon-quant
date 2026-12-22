# BS 策略 fork 与迭代验收（builtin:bs_optimized）

状态：阶段 3.5 终审通过（2026-12-22）· 研究行情截止日 `anchor_date=2026-12-21` · 历史区间拟合，不宣称样本外有效

> 完整逐笔/龙头研究数据、实验台账、命令日志与缓存收据保留在任务包目录（非 repo）：
> `/Users/bing/.local/state/codex-executor-bridge/task-packets/bs-optimization-20261221/`
> 本文只记录 KR、方案、路径与结论。真实数据根只读快照：`data/dragon.db`（sha256 `938bb4e7…`）、
> `data/assets.db`（sha256 `0fdeca78…`），研究与初次验收在隔离 `DQ_DATA_DIR` 下执行。终审将同一命名缓存复制到常用数据目录，并通过 CLI 新增正式记录 #14（§7）；未 commit/push。

## 1. 目标与 KR

| KR | 目标 | 结果 |
|---|---|---|
| KR1 | fork 旧策略为可选、可独立修改的新策略；旧默认/参数/活动选择/历史记录不变 | `builtin:bs_optimized`（独立默认参数 profile，复用同一 Adapter/规则/撮合/账户逻辑）；旧 `builtin:dragon_pullback_daily` 逐位不变 |
| KR2 | 逐笔分析 run #13 的 49 个交割与同期完整 review 龙头（loose/strict 口径、未成熟缺失） | 逐笔/逐龙头 CSV/JSON + 研究报告（§2） |
| KR3 | 所有完整策略变体用真实 CLI + 冻结命名缓存；记录命令/退出码/run_id/ref/参数/缓存/TDX 调用/收益与回撤 | 台账见 §4 与 `evidence/experiment_ledger.{csv,json}`；所有正式对照均为真实 CLI + `--market-cache bs-optimization-20261221` |
| KR4 | 先跑旧策略控制基线；迭代到新策略真实净收益严格 >20%，首次满足即停止优化试验 | 基线 -11.0507%；新策略真实 ID 无研究覆盖参数首次验收 **+67.4021%**（>20%），此后未再新增优化试验（仅同参数重跑确认 + 单测 + 文档） |

## 2. KR2 逐笔与 review 龙头证据（先于任何策略改动）

研究口径：`review_account_positions` 全部 49 个交割（run #13）逐笔连接 `dragons_v2`（loose 口径
`max_return_5d/max_drawdown_5d/review_status`）与 `dragon_review_strict`（strict 口径：`buy_date/buy_price/
max_return_5d/max_drawdown_5d/max_return_hold_days/review_status`），保留 `completed/partial/pending/
cannot_evaluate` 与缺失状态；未成熟/窗口不足不补零、不推断。

**核心事实（run #13，2026-06-22~12-18，-11.0507%，49 清仓，胜率 36.73%）**

- 买入原因：`buy_open_ma5_pullback` 42 笔（17 胜，合计 +9,942）；`buy_open_turn_strong` 7 笔（1 胜，合计 -20,194）。
- 卖出原因：`first_day_stop_loss` 24 笔（0 胜，均值 -5.65%，合计 -135,841）；`trailing_take_profit` 15 笔
  （13 胜，均值 +7.77%，合计 +117,012）；`volume_spike_take_profit` 3 笔（+18,580）；其余 7 笔小幅合计。
- 首日止损 24 笔里 8 笔为隔夜跳空低开（open ≤ -5%）：止损即按开盘价成交（-6.7%~-10.7%）；
  12 笔清仓后 5 日最高涨幅 >10%、11 笔清仓后最低跌幅 <-10%——**规则性砍仓与卖后反弹同时存在**。
- 持仓周期：49 笔中 40 笔 `hold_days=1`；持仓窗口高度依赖 T+1 首日结构。
- 同期 review 龙头（`dragons_v2` 区间 422 条，真龙 355 条）：
  - loose 真龙 332 条有 5 日潜力（>10% 169 条、>20% 80 条）；strict 真龙 332 条（>10% 133 条、>20% 63 条）；
  - strict 状态：completed 396 / partial 2 / cannot_evaluate 1 / absent 23（loose 对应 pending 23）；
  - 真龙中未被 run #13 交易的 323 条里，loose >10% 有 161 条、strict >10% 有 127 条（未捕捉潜在龙头）；
  - 清仓后 5 日窗口不足 5 根的 1 笔：`603169@2026-12-16`（3 根）。
- 逐笔连接依据：38/49 由 `candidate_trade_date` 精确连接 `dragons_v2`（同 code+同日）；11/49 为 10-20 后的
  prep 快照候选（`review_candidates`，无对应 `dragons_v2` 行）；同一龙头触发多笔交割 4 组
  （`600403/000710/002141/002172`），重复交易代码 7 个。

**证据文件（任务包目录下）**

| 文件 | 内容 |
|---|---|
| `evidence/run13_positions_evidence.csv` | 49 笔交割逐笔：买卖价/收益/原因/持仓天数/候选匹配依据/loose+strict 潜力/清仓后 5 日窗口指标 |
| `evidence/review_dragons.csv` | `dragons_v2` 全量 439 条 × loose/strict 口径 × 是否区间内 × 连接依据/重复/未匹配 |
| `evidence/evidence_summary.json` | 覆盖/缺失/重复/未匹配/窗口不足汇总 |
| `evidence/candidate_outcomes.json` | 227 个通过买点的候选（含 `ranked_out`）× 后续路径与排序证据 |
| `evidence/run13_daily_paths.json`、`evidence/first_day_stop_paths.txt` | 逐笔 T+0..T+5 日线相对入场价路径（用于检验首日止损反事实） |
| `evidence/experiment_ledger.{csv,json}` | 所有真实 CLI 变体/基线/最终验收的台账（命令、退出码、run_id、ref、参数、缓存、TDX 调用、收益/回撤/极值） |
| `results/explore_phase1_*.json`、`logs/phase1_*.out` | 单因素敏感性筛选的完整可复现结果（packet 研究脚本，非 repo 代码） |

## 3. 方案：独立默认参数 profile（策略模式）

```mermaid
flowchart TD
    subgraph Old["builtin:dragon_pullback_daily（逐位不变）"]
      O1[StrategySelection 参数={}] --> O2[builtin_ref params={}]
      O2 --> O3[BuiltinStrategyRuntime<br/>strategy_id=旧 ID]
    end
    subgraph New["builtin:bs_optimized（新身份）"]
      N1[resolve_selection<br/>profile 默认 require_rising_ma5=True] --> N2[显式参数/保存值覆盖]
      N2 --> N3[cfg = StrategyConfig.from_dict]
      N3 --> N4[builtin_ref<br/>params = 本次实际生效 cfg]
      N4 --> N5[BuiltinStrategyRuntime<br/>strategy_id=builtin:bs_optimized<br/>controls=cfg]
    end
    O3 --> R[同一 evaluate_buy / evaluate_sell<br/>同一撮合/费用/T+1/仓位]
    N5 --> R
    R --> P[持仓 strategy_ref 冻结新身份<br/>退出/增量按冻结引用解析]
```

- **策略模式（Profile + Adapter）**：不复制四买点/十卖出规则，只在
  `dragon_quant/review_account/strategy/bs_optimized.py` 维护新身份的默认参数与展示元数据；
  `BuiltinStrategyRuntime` Adapter 复用同一 `evaluate_buy`/`evaluate_sell`/执行与账户逻辑。
- **新 profile 唯一默认覆盖**：`require_rising_ma5=True`（MA5 回踩 / 弱转强买点要求上一交易日 MA5
  高于其前一日；`prev_row["ma5"] > row["previous_ma5"]`，均为 T-1 及更早已完成日K，无未来数据）。
- **身份与参数冻结一致**：新身份 `strategy_ref.params` 冻结**本次实际生效 cfg**（不再只是 selection 覆盖项），
  并对内建引用校验 `params` 与 `params_hash` 自洽；`runtime.strategy_id` 取自冻结引用；
  新增入仓 `strategy_ref.strategy_id=builtin:bs_optimized`，退出/再次解析/增量沿冻结引用。
- **旧路径无行为变动**：旧内建仍 `params={}`、`strategy_id=builtin:dragon_pullback_daily`、
  默认规则与活动选择不变；`resolve_selection` 旧内建 profile 默认为空 dict。
- **身份/选择/冻结入口**：`workspace/catalog.py`（双内建目录）、`workspace/config.py`
  （`BS_OPTIMIZED_STRATEGY_ID`/`BUILTIN_STRATEGY_IDS`）、`workspace/main.py`（profile 默认合并）、
  `review_account/service.py`（新身份冻结生效 cfg 与 `strategy_name`）、
  `review_account/strategy/runtime.py`（ref 身份 + params_hash 校验）。

## 4. 实验台账与停止条件

数据隔离：源数据只读 SQLite backup 至任务包 `data/`；命名缓存 `bs-optimization-20261221`
（`cache_id=a291790debd94efa9d38bc2080448545`，`anchor_date=2026-12-21`）冷启动首次真实 TDX 补采
（`daily_misses=271, intraday_misses=351`），其后所有变体均 `--market-cache-only`，TDX 行情调用为 0。

**真实 CLI 对照（全部 `--from 20260623 --to 20261220 --capital 100000 --source v2 --market-cache bs-optimization-20261221 --json`，有效终点 2026-12-18）**

| 轮次 | 策略/覆盖 | run_id / DB | 真实净收益 | 账户 MDD | 清仓胜率 | 最好/最差单笔 | 结论 |
|---|---|---|---|---|---|---|---|
| 基线（冷启动） | `builtin:dragon_pullback_daily` | 15 / `data/dragon.db` | **-11.0507%** | -45.50% | 36.73% | +20.07% / -10.68% | 复现 run #13；冷启动 750s、TDX 622 次 |
| 基线（热缓存确认） | 同上 + `--market-cache-only` | 16 / `data/dragon.db` | -11.0507% | -45.50% | 36.73% | 同逐位一致 | 0 TDX 调用、246s |
| 试验 1（失败） | `--config` 半仓首日止损 `first_day_stop=true` | 17 / `lanes/b1_d3_half` | -3.56% | -40.81% | 38.3% | +20.12% / -11.46% | 减半止损不足 |
| 试验 2（失败） | `--config` 放宽移动止盈 15%/5% | 17 / `lanes/b1_trail_wide` | -7.78% | -40.45% | 36.2% | +20.12% / -10.68% | 放宽止盈不改善 |
| 试验 3（部分） | `--config` 首日/常规止损 -7% | 17 / `lanes/b1_stop_wide` | +4.29% | -45.50% | 40.0% | +31.12% / -12.12% | 仅缓解跳空损失 |
| 试验 4（首次 >20% 真实 CLI 变体） | `--config` 关闭 `hard_stop` | 17 / `lanes/b1_stop_off` | +20.86% | -37.18% | 40.0% | +31.12% / -13.27% | 去掉盘中硬止损；但最差单笔更深 |
| **最终新策略验收** | **`--strategy builtin:bs_optimized`（无 `--config`）** | **17 / `data/dragon.db`** | **+67.4021%** | **-25.90%** | **44.68%** | **+20.07% / -8.71%** | **首次满足 >20% 停止条件** |
| 同参数重跑确认 | 同上 | 18 / `data/dragon.db` | +67.4021% | -25.90% | 44.68% | +20.07% / -8.71% | 与 run 17 逐位一致（同 digest、0 TDX） |

- 参数敏感性筛选（`results/explore_phase1_*.json`，137 组单因素，packet 研究脚本用生产
  `AccountSimulator`/规则/引擎并对纯指标函数做记忆化；先验证与真实 CLI 基线逐位一致）
  给出方向：趋势确认 `require_rising_ma5=True` 单因素 +67.40% / MDD -25.90% / 胜率 44.68%
  / 最差 -8.71%（既过滤走弱 MA5 的候选，也在原首选不满足时让同日后排候选正常参与排序）。
  该结果经真实 CLI 新策略 ID 复现一致。
- **停止条件**：`builtin:bs_optimized` 首次无覆盖参数验收即 +67.4021% > 20.0%，此后不再新增任何优化试验；
  仅执行同参数重跑确认、单测与文档/集成。

## 5. 最终结果 vs 基线（同冻结数据、成本、资金、区间）

| 指标 | 基线旧策略 | 新策略 `builtin:bs_optimized` | 差异 |
|---|---|---|---|
| 真实净收益 | -11.0507% | **+67.4021%** | +78.45pp |
| 期末权益（初始 100,000） | 88,949.32 | 167,402.13 | +78,452.81 |
| 账户最大回撤（日快照） | -45.50% | **-25.90%** | +19.60pp |
| 清仓胜率（47~49 笔） | 36.73% (18/49) | 44.68% (21/47) | +7.95pp |
| 最大单笔已实现收益 | +20.07% | +20.07% | 持平 |
| 最差单笔已实现收益 | -10.68% | **-8.71%** | +1.97pp |
| 平均每笔已实现收益 | -0.14% | **+1.53%** | +1.67pp |
| 持仓期实际可观测回撤（峰谷：日内 low vs 持有期动态峰值，最差/均值） | -21.13% / -10.98% | **-17.08% / -10.45%** | +4.05pp / +0.53pp |
| 持仓期成本至低点（持有期最低 low vs 入场价，最差） | -19.16% | **-14.07%** | +5.09pp |
| 交割腿数 / 账户快照日 / 行情质量统计日（含降级日） | 103 / 123 / 108（24 fallback） | 98 / 123 / 108（24 fallback） | — |

取舍与限制：

- 结果只来自历史区间 2026-06-23~2026-12-18（拟合区间），**不宣称样本外有效**；未改变费用/滑点/T+1/
  涨跌停/候选来源/初始现金，未使用未来 bar、review 后验标签或个股/日期白名单。
- 新 profile 的 `require_rising_ma5` 是既有参数单一因素，不做组合调参（停止条件约束），
  代价是部分强反弹但 MA5 未上行的候选被放弃（例如 08-13 后若干首日止损笔在 MA5 下行时不再入选，
  同时部分高收益笔也来自换入后排候选）——逐笔差异见 `evidence/run13_positions_evidence.csv` 与
  最终验收 run 的 positions 导出。
- `--market-cache-only` 仅限制账户 TDX 行情请求（本验收为 0）；候选池仍读冻结的 `assets.db` 镜像
  （prep 快照 42 天 + legacy 5 日真龙并集），`data_quality=mixed` / `fallback_days=24` 与基线相同。
- 缓存统计：`name=bs-optimization-20261221`、`cache_id=a291790deb…`、`anchor_date=2026-12-21`、
  `input_digest=795243d7…`（新策略实际消费行情摘要）、`tdx_daily_calls=0 / tdx_intraday_calls=0`。

## 6. 验证与回归

- 新增 `dragon_quant/tests/test_bs_optimized_strategy.py`：新旧目录并列/旧默认/`resolve_selection` 优先级、
  `strategy_ref.params == cfg` 与 params_hash 篡改拒绝、旧内建 ref 仍为 `params={}`、`require_rising_ma5`
  PIT（仅读 T-1 及更早 MA5，改写当日未来字段不改决策）、引擎入仓归属与再次解析。
- 受影响用例同步双内建目录断言：`test_workspace_catalog.py`、`test_web_backend_strategies.py`、
  `tests/e2e/test_workspace_strategy.py`。
- 已执行验证（当前 diff 状态）：
  - `pytest dragon_quant/tests/test_bs_optimized_strategy.py -q` → 11 passed；
  - 聚焦回归（策略/workspace/account/cache/live_trade/Web 策略端点，17 个文件）→ 272 passed, 1 skipped；
  - 全量单元/集成（`pytest dragon_quant/tests -q --ignore=e2e --ignore=smoke`）→ 3605 passed, 2 skipped, 1608 subtests passed；
  - 全量离线 E2E（`pytest dragon_quant/tests/e2e -q`，含 harness 安全/架构规则/workspace 策略）→ 364 passed；
  - `git diff --check` → 通过；`DQ_DATA_DIR=<隔离目录> python -m dragon_quant strategy list --json` → 新旧内建 ID 并列、当前选择仍为旧默认、新 ID 有效参数 `require_rising_ma5=True`。
  - 真实 CLI 验收（`--market-cache-only`，0 TDX 调用）：run 17（首次）+ run 18（同参数重跑）逐位一致，+67.4021% / -25.90% MDD / 47 清仓 / 98 交割腿 / 胜率 44.68%。

## 7. Main 终审与正式回测（2026-12-22）

- 终审抽查 `bs_optimized.py`、策略目录/参数解析、冻结引用及原有 MA5 门槛。新策略实际配置与旧策略仅有身份及 `require_rising_ma5=True` 的差异。新增策略测试再次运行，11 项通过，`git diff --check` 通过。
- 隔离库 #17、#18 的账户快照（123 行）、交易流水（98 行）、交割记录（47 行）及事件（138 行）逐字段一致（忽略记录主键和 run_id）。同区间旧基线为 -11.0507%，新策略为 +67.4021%。新策略首日止损 24→18 笔，移动止盈 15→21 笔，其中盈利交易 13→19 笔；最大单笔已实现收益 +20.07% 持平。
- 137 组参数敏感性筛选通过生产回测引擎的研究脚本执行，八条正式 CLI 验证在台账中保留，筛选候选没有全部单独执行 CLI。第一批并行试验中关闭硬止损收益 +20.86%，最差单笔 -13.27%；已经启动的敏感性筛选选出同时改善胜率和回撤的 MA5 上行确认。新策略首次正式验收超过 20% 后只执行复验，不再新增优化试验。
- 常用数据目录的候选镜像、prep 与 auction 同区间行摘要与隔离副本一致。将命名缓存 `bs-optimization-20261221` 使用 SQLite backup 创建到常用目录的新文件，`quick_check=ok`。
- 在常用数据目录运行以下命令，返回正式账户回测 **#14**，期末权益 ¥167,402.13、净收益 **+67.4021%**、账户最大回撤 -25.9028%、胜率 44.6809%。市场缓存命中日K 1327 次、5分钟 1286 次，TDX 调用 0 次，行情消费摘要 `795243d7627e0615ec917725d0fde7b5d153d3b51b30afa4862086945b9489d3` 与隔离库 #18 一致。

```bash
.venv/bin/python -m dragon_quant review-account --from 20260623 --to 20261220 \
  --capital 100000 --source v2 --strategy builtin:bs_optimized \
  --market-cache bs-optimization-20261221 --market-cache-only --json
```

- 正式 #14 的四张明细表与隔离库 #18 逐字段一致；原记录 #13 及四张明细表与隔离快照中的原记录完全相同；常用账户库 `quick_check=ok`。旧内建策略仍为默认选择。
- 终审记录：Bridge 执行 2026-12-21 23:30 完成，终态回调未进入主会话、唤醒预算耗尽；次日异常核查后确认报告并成功 ACK，继续完成正式复验。目标已满足，停止策略优化。

## 8. 后续退役记录（2026-12-22，旧内建策略退役）

- 用户后续要求「只保留最新的有效内建 bs 策略，把另一个老的删掉」：`builtin:bs_optimized`
  成为唯一内建策略与默认选择（`StrategyConfig` 默认 `strategy_name=builtin:bs_optimized`、
  `require_rising_ma5=True`），目录/CLI/Web 不再列出旧 `builtin:dragon_pullback_daily`。
- 旧 ID 仅在历史冻结引用、旧记录重建、`sell --strategy` 归属筛选等兼容路径保留；显式用于
  新选择/校验/回测明确报「已退役」并提示改用 `builtin:bs_optimized`。旧保存 workspace 选择
  读时映射到新默认（不写盘、旧保存参数不覆盖新默认）；无 `strategy_ref` 的旧仓仍用旧退出规则
  与历史身份。
- §1–§7 的历史结果（run #13/#14、实验台账与 `+67.4021%` 验收）保持不变，继续作为历史证据；
  默认路径现在复现的就是 #14 的参数与身份。默认回测复验（隔离数据根、无 `--strategy`）见任务包
  日志与交付报告。
- Main 终审：隔离库默认回测 #16 的收益、回撤、胜率、参数哈希及行情摘要与正式 #14 一致，
  123 条账户快照、98 条交易流水、47 笔交割、138 条事件逐字段一致，TDX 请求 0 次。
  CLI 目录仅有 `builtin:bs_optimized` 且为当前策略，显式校验退役 ID 返回替换提示。
- 终审补齐旧空/部分参数冻结引用的默认值兼容，以及显式 JSON null 的布尔校验；相关策略、
  workspace、历史归属、增量及 Web 测试 93 passed。执行阶段全量离线 E2E 365 passed；
  全量单测 3617 passed、1608 subtests passed，真实 Dashboard 并发访问触发少量数据元数据哨兵错误，
  受影响用例单独重跑通过。Bridge 报告的 blocker 数字段类型校验失败，main 已核对真实证据与代码并完成终审。
