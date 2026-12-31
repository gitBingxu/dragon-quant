# Astra 市场预算与跌停家数边界研究（KR1–KR5）

日期：2026-12-29 · 分支 `feat/simu-account` · 基线 `efba370` · 模式：仅缓存、隔离历史模拟研究；非实盘、非投资建议。

> 本轮只新增本文档。所有脚本、隔离副本、日志、结果与证据均在 `/private/tmp/astra-breadth-1229/work/`；未修改仓库代码、正式数据库/缓存/workspace、策略/选择/快照或既有研究文件；未联网补数、未启动交易/服务/定时任务、未提交。研究输入为冻结缓存 `run19-depth12000-20261227-131230`（cache_id `c5a93f298d394eadbc07f8979327a312`，anchor `2026-12-25`），仅 `provider=None, only=True`。

## 0. 结论摘要（先看）

- **KR1 通过**：隔离 A 基准复现 `final_equity=256960.462872`、收益 `156.960462872%`、最大回撤 `-17.3164018%`、104 成交 / 51 平仓 / 127 日、费用 `5594.06`；`input_digest=ed97555e106c1dd205c39391744a175b58aa012eee8a2d9e70625aa230092076` 与既有基线一致。交易/持仓原始 JSON 只差隔离 workspace 的 `strategy_ref.workspace` 路径元数据；除去该路径后逐笔、逐日、事件、快照及 digest 全等。所有运行 `mode=only`、0 TDX 调用、0 unknown gap、0 daily fallback、0 网络阻断命中。所有成功运行无未知缓存缺口；已知缓存未返回 3 次（600825 新华传媒 10-13/14/15，沿用既有审计口径）。
- **KR2 覆盖不足且分层高度受限**：127 个交易日 → 严格 T-1 匹配 43 → 可信可用 **13** → 边界可变更日（20-29 或 30-39）**1**（仅 2026-12-23，30-39）。20-29 可信日为 0；30-39 仅 12/23，且为 `market_budget_zero`（3 个预算前正仓位候选被清零，0 入池/信号/成交）。历史 A 中 84/127 日无前一交易日快照（走 legacy），只有 13 日达到本轮“严格 T-1、开盘前已写、非回填、v0.8、字段/原始市场输入齐全”的可信标准；实际历史 A 大部分成交与盈亏在未分组日，不能把它们归因到跌停家数分层。当前可用 v0.8 快照（12/22–12/25 等）连续出现 30–96 家跌停并触发零预算，和这段历史 A 的 legacy/回填混合路径明显不同。
- **KR3 严格组无法测出可执行收益**：
  - `T_strict`：可信 T-1 20-29 且非零预算日 **0 天**；与 A 完全一致（无变更对照通过）。
  - `L_strict`：仅 2026-12-23 可干预；回退 12/22 快照预算后恢复 3 个 `market_budget_zero` 候选（000795 英洛华 4%、002406 远东传动 2%、603069 海汽集团 1%，合计 7% ≤ 30% 轻仓上限）。但 3 个候选在冻结缓存中完全未缓存（日K/5min/历史 0 行），首个精确缺口为 **2026-12-23 / 000795 / period=day（missing_daily_coverage）**；按规则不删标的、不拼接，L 当日不可回放，不产出/虚构 L 收益。无 L-all。
  - `C_strict`：严格可信轻仓 0.30 日 3 天（11/03、11/09、12/22）；30% 现金硬上限只在 11/03 有 1 笔成交且原预算已低于上限，结果与 A 逐位一致（无成交变化）。
  - 因此按预注册要求执行诊断性 `T_all` / `C_all`（允许晚写/回填但仍是严格 T-1 日期、字段显式、明确标注为事后压力，不可作为当时可实现证据）：`T_all` 4 个触发日（10/27、11/04、12/18、12/21）把宽口径收益降到 **135.37%**（A 156.96%，回撤不变 -17.32%，102 成交/50 平仓，最低平仓 -13.24%）；`C_all` 14 个触发日（其中 5 个实际改变持仓数量）把宽口径收益降到 **144.60%**（A 156.96%，回撤不变 -17.32%，104 成交/51 平仓）。两者归因高度集中：T_all 主要来自 12/18 电科网安盈利单（+20,158.86）被挡掉，C_all 主要来自 12/18 电科网安买入 8,600→2,600 股（-14,064.32，占绝对贡献 81.5%）。
- **KR4 决策**：没有任何严格组同时满足“可完整回放 + 有成交改变 + 及时证据 ≥5 日”；按预注册不机械跑压力网格。宽口径事后诊断均为负贡献且集中在单一日期/标的，不能进入前瞻候选。**结论：保留正式 A，不推进 T/L/C 任何变体，不改变正式策略/选择/快照，不把历史回放或回填当独立 OOS。**

## 1. 隔离、数据与审计边界

### 1.1 输入与隔离副本

- 输入源：前轮冻结数据 `/private/tmp/astra-account-path-20261229/data/`（`dragon.db`、`assets.db`、缓存 `run19-depth12000-20261227-131230.sqlite3`）和校验 workspace `/private/tmp/astra-planA.fP6obTFf/validation/workspace/`。所有复制使用 SQLite 在线 backup 得到一致副本；workspace 复制后适配 `workspace_id` 为 `ws_f34fc7b0c11d`（原 `ws_a8c40ab65a41`），快照 `afe3cc8e1ae03a83` 校验通过。
- 隔离根：`/private/tmp/astra-breadth-1229/work/isolated/`；所有 `.venv/bin/python -B` 运行前 `DQ_DATA_DIR` 指向该目录。缓存元数据核对：`name=run19-depth12000-20261227-131230`、`cache_id=c5a93f298d394eadbc07f8979327a312`、`anchor_date=2026-12-25`、bars `1,243,905`、quick_check `ok`、日/5m 元数据与源一致；源码/DB 计数与源一致。证据：`evidence/kr1_isolation_audit.json`、`evidence/kr1_isolation_protection.json`。
- 正式策略 SHA 复核：`strategy.py` `5bf358f38bcfea533af70270747f4ccc9afdac352caee4f2254be176e8512bed`，`strategy.json` `04c2ab2a58ecd193b22642adc7bd312b92a28feb2e6e0fb08b6f019028092891`；正式目录、源 workspace 与冻结快照三者一致。复制前后及全部实验后，源冻结源与正式策略/缓存的 SHA/大小/manifest 未变。
- 所有隔离运行使用真实 `AccountSimulator` / `TradingEngine` / `AstraStrategy` 冻结快照；仅在进程内通过稀疏源码替换注入 KR3 钩子（`breadth_step.diff` / `breadth_step_edit_manifest.json`），未复制撮合内核，无仓库文件改动。网络阻断为 socket + TDX tripwire，全运行命中 0。

### 1.2 可信 T-1 与分层定义（KR2 预注册）

- 消费日 T 的“严格 T-1 快照”= 快照 `trade_date` 等于隔离 run19 交易日历中 T 的**前一交易日**，而不是“最近可得快照”。
- **可信**需同时满足：`source=v2`；版本 `>= 0.8`；非 `reconstructed` 回填；`created_at` 晚于源日 15:00 且严格早于消费日 09:30；`sentiment.limit_down_cnt` / `limit_up_cnt` / `review_candidates` 字段存在且一致；原始 `market_breadth` 资产在消费日开盘前存在。字段缺失/不一致记 `unknown_fields`，不猜、不当作 0。原始 `fg_boards`、`ths_limit_up_pool`、`ths_block_top` 可用性与窗口降级单独统计。
- 分层只用源日快照的原始 `sentiment.limit_down_cnt`（`market_breadth.limit_down` 列表长度）：`<10`、`10-19`、`20-29`、`30-39`、`>=40`、`unknown`。`position_input_fg_t1` 等回退来源在可用性表中单列；本轮可信日全部为 `breadth_t` / `ths_t`，无 FG T-1 回退混入。
- 未分组原因：`no_snapshot`（无前一交易日快照）、`late_write`（非回填但写入晚于消费日开盘）、`backfill_reconstructed`（`reconstructed.retrospective=true` 的 12/20 回填批次）、`old_version`、`unknown_fields`。未把缺失或晚写当 0；未用当天或事后行情分组。

```mermaid
flowchart TD
    A["日历交易日 127"] --> B{"存在前一交易日 source=v2 快照?"}
    B -- 否 --> U["未分组 no_snapshot: 84"]
    B -- 是 --> C["严格 T-1 匹配: 43"]
    C --> D{"非回填 / 开盘前已写 / v0.8 / 字段+原始市场输入齐全?"}
    D -- 否 --> E["未分组 late_write: 9<br/>backfill_reconstructed: 21"]
    D -- 是 --> F["可信可用: 13"]
    F --> G{"跌停家数分层<br/><10 / 10-19 / 20-29 / 30-39 / >=40 / unknown"}
    G --> H["可变更边界日: 1 (12/23, 30-39)<br/>T 严格可干预: 0；L 严格可干预: 1"]
```

## 2. KR1：A 基准复现

| 项目 | 本轮隔离 A | 验收/既有基线 | 结果 |
|---|---:|---:|---|
| 期末权益 | 256,960.462872 | 256,960.46 | 一致 |
| 扣费总收益 | 156.960462872% | 156.96% | 一致 |
| 最大回撤 | -17.3164018% | -17.32% | 一致 |
| 成交 / 平仓 / 交易日 | 104 / 51 / 127 | 104 / 51 / 127 | 一致 |
| 费用 | 5,594.057128 | 5,594.06 | 一致 |
| `input_digest` | `ed97555e106c1dd205c39391744a175b58aa012eee8a2d9e70625aa230092076` | 同左 | 一致 |
| 成交/持仓/快照/事件 JSON | 规范化 workspace 路径后与既有 A 全等 | 逐笔逐日对齐 | 一致（仅路径元数据差异） |

- 对照 `/private/tmp/astra-account-path-20261229/p2/results/A.json` 与第一轮 `/private/tmp/astra-account-path-20261229/baseline/full_A_harness.json`：数值、trades/positions 的每一项数值、snapshots、events、digest 全部一致；原始 JSON 唯一差异是每条 `signal.strategy_ref.workspace`（及持仓 entry/exit signal）记录的隔离 workspace 路径字符串不同，不是交易/路径/价格/股数/费用差异。
- 所有运行（A、T_strict、C_strict、C_all、T_all）均 `mode=only`、`cache_id=c5a93f…`、`anchor=2026-12-25`、`tdx_daily_calls=0`、`tdx_intraday_calls=0`、tripwire=0、unknown_gaps=0、daily_fallback=0；`observed_unavailable=3`（600825 新华传媒 10-13/14/15，known not returned）。L_strict 因首个未知缺口停止（见 §4.2），未产生结果文件。

## 3. KR2：覆盖漏斗、分层与受限机会

### 3.1 覆盖漏斗

| 阶段 | 天数/数量 | 说明 |
|---|---:|---|
| 日历交易日（2026-06-22~12-23） | 127 | 隔离 run19 交易日历 |
| 严格 T-1 快照匹配（source=v2） | 43 | 只按真正前一交易日匹配；84 日无快照 |
| 其中可信可用 | **13** | 非回填、开盘前已写、v0.8、字段与原始市场输入完整一致 |
| 未分组：late_write | 9 | 10/21–10/30 区间、11/19 等晚写；原始市场/板输入可用但消费时尚未写 |
| 未分组：backfill_reconstructed | 21 | 11/23–12/21 多为 2026-12-20 回填 `retrospective=true` |
| 未分组：no_snapshot | 84 | 走 legacy 5 日真龙；无 T-1 情绪/预算快照 |
| 边界可变更日（可信 20-29 或 30-39） | **1** | 仅 12/23（30-39） |
| 可信入池日/候选（正池） | 12 日 / 125 只 | 12 日 pool>0；总计按快照 review pool 候选 |
| 可信信号日/信号 | 5 日 / 7 个 | 仅实际 A 决策帧统计 |
| 可信成交日/成交 | 8 日 / 9 笔 | 其中 2 日含买卖混合；5 笔平仓 |
| 未分组日实际 A | 114 日；95 日有池（1,160 候选）；71 日有信号（169）；79 日有成交（95）；46 笔平仓 | 不能把未分组日归因到跌停家数分层 |

### 3.2 可信分层明细（只统计 strict T-1、可信 13 日）

| 分层 | 天数 | 日期 | 跌停家数 | 情绪建议/仓位 | 预算状态 | 降级 | 正池日/候选 | 预算前正仓位（已知/未知日） | 最终 eligible 正仓位 | `market_budget_zero` | 信号日/信号 | 成交日/成交 | 平仓/实际盈亏 | 费用 |
|---|---:|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `<10` | 5 | 11/06,11/10,11/11,11/12,11/13 | 0,1,2,3,5 | 重仓3/正常2；0.8/0.5 | 无预算对象(data=5) | `dragons_partial`×3 | 5 / 55 | 0 / 5（字段未知） | 55 | 0 | 2 / 2 | 4 / 5 | 3 / +20,862.53 | 389.39 |
| `10-19` | 3 | 11/03,11/09,12/22 | 11,15,19 | 轻仓3；0.3 | 无预算对象(data=3) | `dragons_partial`×1 | 3 / 43 | 0 / 3（字段未知） | 43 | 0 | 2 / 4 | 2 / 2 | 1 / -28.26 | 19.83 |
| `20-29` | 0 | — | — | — | — | — | — | — | — | — | — | — | — | — |
| `30-39` | 1 | 12/23 | 30 | 空仓1；0.0 | zero(limit 0) | 无 | 0 / 0 | 3 / 0 | 0 | 3 | 0 / 0 | 0 / 0 | 0 / 0.00 | 0.00 |
| `>=40` | 4 | 11/02,11/16,11/17,11/18 | 46,74,84,95 | 空仓4；0.0 | 无预算对象(data=4) | 无 | 4 / 27 | 0 / 4（字段未知） | 27 | 0 | 1 / 1 | 2 / 2 | 1 / -266.22 | 69.96 |
| `unknown` | 0 | — | — | — | — | — | — | — | — | — | — | — | — | — |

- 注 1：11/02–12/22 的可信早版快照尚无 `review.position_budget` 字段（预算前正仓位的 `position_pct_pre_budget` 也未写入），所以表中“字段未知”为 `unknown`，**不当作 0**；这些日子的候选由 review 池直接给出（最终正仓位 55/43/27 只），直到 12/22 晚版/12/23 才出现显式预算对象和 `market_budget_zero`。因此不能把这 7, 8, 3 个“预算前正仓位未知日”误读为无受限机会。
- 注 2：可信 13 日平均日收益与风险受单一交易日主导：`<10` 桶均日收益 +1.51%（含 11/11 大晟文化盈利 +17,080）；`>=40` 桶均日收益 +0.93%，但实际成交 2 笔、平仓盈亏 -266.22（11/16 吉视传媒首日止损）；`10-19` 桶 12/22 诚邦股份平仓 -28.26。以上为很小样本的观测，不是因果或显著性。
- 注 3：可信 13 日的原始 `market_breadth`、`fg_boards`、`ths_limit_up_pool`、`ths_block_top` 资产均存在且写入时间在消费日开盘前，字段与快照 `market_breadth`/review 市场输入一致；`sentiment.degraded` 仅在 11/06、11/09、11/10、11/11 出现 `dragons_partial`（4 日，533-534 行等窗口输入局部降级），无 `market_breadth`/`ths_limit_up_pool` 降级，无 `dragons_scan_missing` 窗口降级。窗口缺日 `dragons_scan_missing` 仅出现在未分组回填/晚写快照（如 11/20–11/24 回填、12/25 anchor 外）和 10/20–10/26 晚写快照的其它降级标记中；已与可信组分开统计（明细见 `evidence/kr2_coverage.json` 与 `results/kr2_days.csv`）。

### 3.3 未分组（114 日）的实际活动

| 未分组原因 | 日数 | 正池日 | 池候选 | 信号总数 | 成交数 | 平仓数 | 平仓盈亏 | 费用 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `no_snapshot` | 84 | 76 | 946 | 152 | 78 | 37 | +99,787.96 | 3,770.75 |
| `late_write` | 9 | 4 | 30 | 1 | 4 | 3 | -4,034.51 | 353.96 |
| `backfill_reconstructed` | 21 | 15 | 184 | 16 | 13 | 6 | +40,638.96 | 990.18 |
| **合计** | **114** | **95** | **1,160** | **169** | **95** | **46** | **+136,392.41** | **5,114.88** |

- A 基准的池来源：`pool_source=legacy` 84 日，`prep` 43 日；未分组 114 日包含 legacy 84 日 + 回填/晚写 30 日。A 历史回放在这些回填/晚写日仍直接按 `trade_date` 读取快照，**不是严格当时可知**；本轮将它们单列，未用来判定可信分层或计算严格组。
- **历史 A 与当前差别**：历史上 84/127 日没有前一交易日快照，走 legacy 5 日真龙；即使有快照的 43 日中仅 13 日为本轮可信、12/23 才出现明确的 `market_budget_zero` 清零；早版快照虽然给出空仓/仓位建议，但 `review.position_budget` 尚未落地，且 A 的 `sentiment_sizing_enabled` 默认关闭，实际历史 A 在 `>=40` 桶仍有成交（例如 11/18 有研新材买入）。当前版本 v0.8 的快照已经在 12/22–12/25 连续出现 30–96 家跌停并把 review 候选清零（12/23 3 只 `market_budget_zero`），意味着当前状态下“跌停≥30 即空仓”的门槛比历史 A 频繁且直接作用于 review 池。这是历史回放不能代表当前前瞻状态的关键原因；详见前序冻结观察文档 12/24–12/29 空池记录（仅作现状背景，不作为本轮新 OOS）。

## 4. KR3：预注册 T / L / C

### 4.1 预注册与执行清单

| 组 | 预注册条件 | 严格日期（可信） | 宽口径诊断日期（允许晚写/回填，仅事后） |
|---|---|---|---|
| A | 原样基线 | 全区间 | — |
| T（收紧） | 可信 T-1 20–29 且实际非零预算；当日禁所有新买/取消待撮合买单，卖出与原持仓不变 | **[]（0 天）** | `T_all`: 10/27, 11/04, 12/18, 12/21（4 天；10/27、11/04 来自晚写早版，12/18、12/21 来自 12/20 回填） |
| L（放宽+轻仓） | 可信 T-1 30–39 且明确 `market_budget_zero`；仅恢复预算前正仓位行，`allocate_budget(0.30)`，策略消费一致候选，保留 Astra 风险/双证据，日新买预算 ≤ 可用现金 30% 且 ≤ 原 A 允许额 | **12/23（1 天，不可回放）** | 不执行/不拼接 L-all（未获预注册要求；禁止选择性删标的） |
| C（独立对照） | 及时可证 review v0.8 轻仓 0.30 日：A 候选不变，每次买入预算硬上限 30% 可用现金，保留更低限制 | 11/03、11/09、12/22（3 天；按显式 `sentiment.position_pct=0.30`/轻仓字段；这些早版快照无 `review.position_budget` 对象，因此若内部分母要求预算对象则严格 C 为 0 天，结论同样是及时数据不足） | `C_all`: 10/26,10/27,11/03,11/04,11/09,12/02,12/04,12/09,12/10,12/14,12/15,12/18,12/21,12/22（14 天） |

- 表中严格/宽口径日期列表来自 `evidence/kr2_coverage.json` 的 `prereg_lists`；在读取结果前已写入 `work/plan_and_hypotheses.md`，未按结果调阈值。
- 预注册规则校验：
  - `T` 在 `T_all` 仅影响目标日买入窗：`_p2_generation_blocked` 在目标日禁用买入生成，`_p2_pending_block_reason` 取消目标日待成交 BUY；卖出链未改。fixture 1/2/3 验证 T 日买入被禁、待成交买单取消、卖出仍成交、非 T 日行为不变。
  - `L` 的候选恢复仅取 `reason_code=market_budget_zero` 且 `position_pct_pre_budget>0` 的行；用项目原 `allocate_budget`（同一 `review_baseline_v2` 配置 hash `5a259e87556e`）以 `0.30` 重算；未恢复任何 illiquid/not_mainline/grade_no_position 等其它拒绝原因，未回落 legacy，未编造竞价；恢复后的快照在进程内同时供 candidate pool 与策略只读 `get_previous_prep_snapshot` 使用（fixture 7 验证两个读取函数一致）、写入 `diagnostics` 仅隔离 JSON，不改库。12/22 原快照 3 个正仓位恢复后合计 7% < 30%，`allocate_budget` 返回 `within_limit`、`scale_factor=1.0`、`limit_pct=30`（`evidence/kr3_l_override_audit.json`）；非恢复行逐字段不变（`non_recovered_unchanged=true`）。
  - `C` 的 30% 现金上限与更低策略/风险限制取较小值；fixture 4/5/6 验证费用、整手、下限保留、L 轻仓组合不超 30% 且无违规（`evidence/kr3_fixtures.json`，7/7 通过）。
  - 无变更对照：`T_strict`（空目标集）与 A 的 trades/positions/snapshots/events/digest 全等；`C_strict` 与 A 同样全等；`A` 在隔离环境重放与既有基线一致（§2）。

### 4.2 L_strict 精确缺口与完整覆盖预检

- 2026-12-23 的唯一严格 L 日需要恢复 3 个候选：000795 英洛华（4.0%）、002406 远东传动（2.0%）、603069 海汽集团（1.0%）；预算报告 `status=within_limit, limit_pct=30.0, final_sum_pct=7.0, unallocated_pct=23.0`。
- 实际执行 L_strict 在 2026-12-23 首个未知缺口立即停止：
  `MarketCacheGapError: 命名缓存 run19-depth12000-20261227-131230 仅缓存模式缺少日K覆盖：code=000795 period=day date=2026-12-23（未知缺口，拒绝触网/写缓存）`（完整栈 `evidence/kr3_l_run_failure.txt`）。
- 完整预检确认 3 个候选全部缺失：`daily_coverage` 无行、`bars` 0 行/日K与5m均 0、`intraday_coverage` 无 12/23 记录、日K历史 0 天（<20 预热）；第一个缺口记录为 `2026-12-23 / 000795 / period=day / missing_daily_coverage`（`evidence/kr3_l_coverage_precheck.json`）。按“不选择性删除标的、不拼接 L”规则，L_strict 当日不可回放，不能给出 L 收益/回撤/成交/费用；不能以删掉 000795 只跑剩余股票替代。12/23 A 基线下无持仓/卖出（空仓），故缺口仅来自恢复候选，不涉及旧持仓退出链，但候选侧全部 3 只均不可用，整日仍不可回放。
- **不将 L 换成部分可回放的拼接结果**；报告只保留上述缺口与预算前/后审计，不虚构 L 指标。

### 4.3 严格组与宽口径诊断结果

| 组 | 日期/触发数 | 结果性质 | 期末权益 | 收益% | 最大回撤% | 成交/平仓 | 费用 | 最低单笔平仓收益%/金额 | 说明 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| A | 原样 | 严格基线 | 256,960.46 | 156.9605 | -17.3164 | 104/51 | 5,594.06 | -12.106% / -10,811.24 | 验收基线 |
| T_strict | 0 可干预日 | 严格不变对照 | 256,960.46 | 156.9605 | -17.3164 | 104/51 | 5,594.06 | 同 A | 与 A 全等 |
| C_strict | 3（11/03,11/09,12/22） | 严格可执行 | 256,960.46 | 156.9605 | -17.3164 | 104/51 | 5,594.06 | 同 A | 3 个 cap 日仅 11/03 有 1 笔 BUY，原策略 25% 预算低于 30% 现金上限，未改变股数；逐位与 A 全等 |
| L_strict | 1（12/23） | 严格不可回放 | — | — | — | — | — | — | 首个缺口 `000795/2026-12-23/day`；不产出收益 |
| T_all | 4（10/27,11/04,12/18,12/21） | **事后宽口径诊断（含晚写/回填，非当时可实现）** | 235,369.92 | 135.3699 | -17.3164 | 102/50 | 5,323.41 | -13.235% / -10,811.24 | 4 个触发日仅 12/18、12/21 A 有买入；两者被禁后路径改变 |
| C_all | 14（见 §4.1） | **事后宽口径诊断（含晚写/回填，非当时可实现）** | 244,601.98 | 144.6020 | -17.3164 | 104/51 | 5,258.72 | -12.106% / -10,811.24 | 14 日触发；5 个买入数量改变，7 笔 cap fill（含 2 笔数量未变/路径自然变化），0 超限 |

- 所有结果文件均通过相同缓存/零 TDX/零 tripwire/零未知缺口/shape 校验；`p2_violations=0`。C_all 的 7 笔 cap fill 全部满足 `total_spend <= frozen_cap <= 30% decision_cash` 且 `<= shared_budget/decision allowed`（`evidence/kr4_analysis.json` 的 `A_cap_fill_audit`）；C_strict 仅 1 笔 cap fill，未改变数量。
- 严格组为何没有压力网格：按 KR4，只有“有效可回放且有成交改变的严格组”才跑 5 万/20 万/0.4% 滑点/09-01 起压力。T_strict 无可干预日；L_strict 不可回放；C_strict 无成交改变。按预注册“若无可变日期给实证，不机械空跑”没有执行空转压力；T_all/C_all 属允许晚写/回填的事后诊断，不计入严格压力准入，也未拿它们冒充 OOS。

### 4.4 触发日与实际预算变化

**T_all（4 日）**：

| 触发日 | 来源快照（T-1） | 状态 | A 当日实际交易 | T_all 当日实际交易/效果 |
|---|---|---|---|---|
| 2026-10-27 | 10-26 ld=27（晚写 10-30） | 宽口径；A 无成交 | 无 | 禁用买入窗；无成交路径变化 |
| 2026-11-04 | 11-03 ld=24（晚写 11-05） | 宽口径；A 无成交 | 无 | 禁用买入窗；无成交路径变化 |
| 2026-12-18 | 12-17 ld=25（12-20 回填） | 宽口径；A 有 BUY | BUY 002268 电科网安 8,600 股，金额 234,904.70，费 70.47 | 禁买；无当日成交；该盈利单（后于 12/21 卖 +20,158.86）缺席 |
| 2026-12-21 | 12-18 ld=22（12-20 回填） | 宽口径；A 有 BUY+SELL | BUY 603316 诚邦股份 100 股 1,400.80；SELL 002268 8,600 股 255,338.30（+20,158.86） | 禁当日新买 603316；002268 卖单因 12/18 买入已被禁而不存在（不是卖出规则被改） |
| 2026-12-22（路径后续） | — | 路径变化 | SELL 603316 100 股（-28.26） | 12/22 未被禁，出现新增 BUY 600797 浙大网新 1,200 股 11,025.96；12/23 SELL -1,459.95 |

**C_all（14 个触发日中的实际变化）**：

| 日期 | 快照（ld/来源） | A 当日/预算 | C_all 实际 cap/成交 | 实际预算变化（含费用） |
|---|---|---|---|---|
| 2026-11-03 | 11-02 ld=11（可信，10-19） | BUY 002181 4,500 股 47,119.05；原 shared 47,842.34 | BUY 002181 4,500 股 47,133.19；cap_cash 57,410.81 | 未触发上限，股数/费用不变（仅记录 cap fill） |
| 2026-12-04 | 12-03 ld=16（12-20 回填） | BUY 002131 利欧股份 55,800 股 248,248.62；shared 248,686.84 | BUY 16,700 股 74,296.63；spend 74,318.92；frozen 74,606.05（30% 现金） | 数量大幅缩小；后续 12/07 平仓 PnL -3,490.16→-1,044.55（+2,445.61） |
| 2026-12-09 | 12-08 ld=10（回填） | BUY 002045 6,700 股 60,420.60；shared 61,910.57 | BUY 6,800 股 61,322.40；spend 61,340.80 | 上限未直接压低（shared 61,910.57 < cap 74,292.69）；差异来自此前 C 路径现金变化 |
| 2026-12-10 | 12-09 ld=12（回填） | BUY 000066 3,200 股 45,627.20 | BUY 000066 3,200 股 45,640.89；shared 46,575.38 | 数量不变 |
| 2026-12-15 | 12-14 ld=16（回填） | BUY 603169 9,700 股 60,163.28 | BUY 9,800 股 60,783.52；spend 60,801.76 | 数量略增，来自路径现金；上限未直接约束（shared 61,122.21 < cap 73,346.65） |
| 2026-12-18 | 12-17 ld=25（回填） | BUY 002268 电科网安 8,600 股 234,904.70；shared 239,194.93 | BUY 2,600 股 71,017.70；spend 71,039.01；frozen 71,758.48（30% 现金） | 上限硬约束；12/21 平仓 PnL +20,158.86→+6,094.54（-14,064.32） |
| 2026-12-21 | 12-18 ld=22（回填） | BUY 603316 100 股 1,400.80；shared 168,155.92（因 002268 占用现金） | BUY 3,600 股 50,428.80；spend 50,443.93；frozen 50,446.78（30% 现金） | 上限触发的相对规模放大（因 C 的 002268 买入较小剩余现金更多）；12/22 平仓 PnL -28.26→-687.49（-659.22） |
| 2026-12-22 | 12-21 ld=19 可信 | SELL 603316 100 股 -28.26 | SELL 603316 3,600 股 -687.49 | 前日持仓数量路径差异 |

- C_all 其余触发日（10/26、10/27、11/04、11/09、12/02、12/14、12/22 等）当日无买入成交或仅卖出/空仓，未产生额外实际预算变化；`results/trigger_days.csv` 与 `evidence/kr4_analysis.json` 有逐日完整记录。
- T_all 中 12/18 与 12/21 的禁买直接改变了 12/18 002268 的盈利路径和 12/22 的新买 600797；没有把 T 作用于已有 SELL 规则。fixture 1 已证明卖出仍可生成与成交。

### 4.5 归因、替代路径与贡献集中度

| 组 | 差异来源 | 金额 | 说明 |
|---|---|---:|---|
| C_all | 共同持仓数量改变（5 笔） | **-12,358.48** | 46 笔共同持仓完全同量（0 差异）；5 笔数量/后续卖出改变：002268 -14,064.32、002131 +2,445.61、603316 -659.22、603169 -54.02、002045 -26.53；归因残差约 0 |
| T_all | 原盈利缺席 | **-20,158.86** | 002268 电科网安 12/18 买入、12/21 卖出被禁 |
| T_all | 原亏损避免 | **+28.26** | 603316 12/21 买入、12/22 亏损被禁 |
| T_all | 新增替代持仓 | **-1,459.95** | 600797 浙大网新 12/22 买入、12/23 首日止损（因 12/22 无 A 的 603316 卖出导致 `sold_today` 路径变化） |
| T_all | 共同持仓数量改变 | 0 | 其余 49 笔共同持仓完全相同 |

- **贡献集中度**：C_all 单一持仓 002268 占全部绝对差异 **81.5%**（前 3 持仓 99.5%，前 2 交易日 95.2%）；T_all 单一持仓 002268 占 **93.1%**（前 3 持仓 100%，前 2 交易日 99.6%）。均为路径依赖的事后归因，**不是独立单日贡献，不能相加为可恢复收益**；本轮没有做恢复单日干预/撤销，因为严格准入不成立；这也说明即使强行看宽口径结果，收益变化也几乎完全由 12/18 一只标的与 12/20–12/23 路径决定，不具备稳健正向证据。
- 费用分摊与总费用核对：C_all 费用 5,258.72（比 A -335.34），T_all 5,323.41（比 A -270.64）；交易级差异与归因残差均在浮点误差内（`evidence/kr4_analysis.json`）。所有成交股数为 100 股整手，价格/费用/滑点/整手/T+1/涨跌停均沿用原引擎，未改变正式策略。

## 5. KR4 研究决策与限制

- **决策**：按预注册标准，进入前瞻候选需“完整同口径、费用后收益提高且回撤不恶化、跨压力方向稳定、非单日贡献、及时证据充足”。本轮严格组均不满足可测性；宽口径事后诊断 T_all/C_all 均降低收益、回撤未改善、贡献高度集中在单一标的/日期，且含晚写/回填（非当时可实现）。因此**保留正式 A，不推进任何变体到前瞻候选**。
- **历史与当前差异必须明确**：A 的 156.96% 历史记录中绝大多数日期（84/127）没有严格 T-1 快照、走 legacy 回退；只有 13/127 日满足可信时序/字段要求。当前正式 `webui-20261229-postclose`/前序观察已出现连续跌停≥30 零预算空池（前序文档记录 12/24–12/29 空池），这是当前机制直接生效的区域，不能用 A 的混合历史回放外推当前收益。H+/S 仍保持冻结，本轮未参与、未改变其结论。
- **限制**：
  - 单一历史区间 2026-06-22~12-23，127 个交易日、51 笔平仓，路径依赖很强；所有指标均为同一历史，不是独立 OOS，也不构成显著性检验。
  - 本轮可信时序快照仅 13 日，缺少严格的 20-29 边界样本；L 唯一严格日因 3 个恢复候选在冻结缓存中完全无覆盖不可执行；严格 C 的 3 日上限未改变实际成交。因此本轮的严格结论是“**无法测出可复现的边界收益**”，不是“边界规则已被证伪/已证实”。
  - C_all/T_all 的晚写/回填包括 `reconstructed.retrospective=true` 及晚写早版快照；即使满足严格 T-1 日期与显式字段，仍不能视为当时可实现的决策信息；结果只能作为压力诊断，不能用于证明缺失数据或独立 OOS。
  - 首次 L_strict 失败发生在 000795/2026-12-23 日K缺口；按预注册已停止该情景，未自动补数、未删除该标的、未把部分日期拼成 L；如需未来评估 L，需先有包含 000795、002406、603069 及完整退出链的冻结缓存，或由 main 明确授权新预注册。

## 6. KR5：可复跑命令、结果与证据索引

所有命令均从仓库根目录运行，使用现有 `.venv/bin/python -B`，无安装、无网络、无正式写入：

```bash
cd /Users/bing/Repo/dragon-quant
W=/private/tmp/astra-breadth-1229/work
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/01_prepare_isolated.py
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/02_scan_coverage.py
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/03_build_l_override.py
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/04_l_coverage_precheck.py
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/05_fixtures.py
# 每个场景由 run_scenario.py 读取对应 config/spec_*.json（L_strict 预期在首个缺口停止）
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/run_scenario.py A $W/config/spec_A.json
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/run_scenario.py T_strict $W/config/spec_T_strict.json
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/run_scenario.py C_strict $W/config/spec_C_strict.json
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/run_scenario.py C_all $W/config/spec_C_all.json
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/run_scenario.py T_all $W/config/spec_T_all.json
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/run_scenario.py L_strict $W/config/spec_L_strict.json   # 预期 MarketCacheGapError: 000795/2026-12-23/day
DQ_DATA_DIR=$W/isolated PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B $W/scripts/06_analyze_results.py
git status --short
```

实际执行结果摘要：

| 命令/脚本 | 结果 |
|---|---|
| `01_prepare_isolated.py` | exit 0；隔离副本断言全部通过，源/正式未变 |
| `02_scan_coverage.py` | exit 0；127→43→13→1 funnel，可信 13 日、无严格 20-29；写入 `evidence/kr2_coverage.json`、`results/kr2_days.csv`、`results/kr2_ungrouped.csv` |
| `03_build_l_override.py` | exit 0；恢复 3 行、预算 `within_limit 30%`、非恢复行不变；写入 `config/l_snapshot_overrides.json`、`evidence/kr3_l_override_audit.json` |
| `04_l_coverage_precheck.py` | exit 0；首个缺口 `2026-12-23 / 000795 / day`，3 个恢复候选均不可回放；写入 `evidence/kr3_l_coverage_precheck.json` |
| `05_fixtures.py` | exit 0；7/7 fixture 通过（T 禁买/卖保持/待买取消/非 T 不变、C 30% 费用整手与下限、L 轻仓 cap、快照双读一致） |
| `run_scenario.py A` | exit 0；256,960.462872 / 156.960462872% / -17.3164% / 104/51 / digest `ed9755…`；与既有 A 规范化路径后全等 |
| `run_scenario.py T_strict` | exit 0；与 A 全等（无变更对照） |
| `run_scenario.py C_strict` | exit 0；与 A 全等（cap 未约束成交） |
| `run_scenario.py C_all` | exit 0；244,601.980564 / 144.601980564% / -17.3164% / 104/51；0 违规 |
| `run_scenario.py T_all` | exit 0；235,369.916137 / 135.369916137% / -17.3164% / 102/50；0 违规 |
| `run_scenario.py L_strict` | exit 1（预期）；`MarketCacheGapError` 000795 2026-12-23 day，无结果 JSON、无虚构收益 |
| `06_analyze_results.py` | exit 0；生成 `evidence/kr4_analysis.json`、`results/group_metrics.csv`、`results/trigger_days.csv`、`results/attribution_detail.csv` |

证据路径（均在 `/private/tmp/astra-breadth-1229/work/`）：

- 预注册：`plan_and_hypotheses.md`；脚本：`scripts/{01_prepare_isolated,02_scan_coverage,03_build_l_override,04_l_coverage_precheck,05_fixtures,06_analyze_results,run_scenario,astra_harness,breadth_harness}.py`；进程内源码替换：`scripts/breadth_step.diff`、`scripts/breadth_step_edit_manifest.json`。
- 证据 JSON：`evidence/{kr1_isolation_audit,kr1_isolation_protection,kr2_coverage,kr3_l_override_audit,kr3_l_coverage_precheck,kr3_fixtures,kr4_analysis}.json`、`evidence/kr3_l_run_failure.txt`。
- 结果：`results/{A,T_strict,C_strict,C_all,T_all}.json`、`results/{group_metrics,kr2_days,kr2_ungrouped,trigger_days,attribution_detail}.csv`。
- 日志：`logs/{01_prepare_isolated,02_scan_coverage,03_build_l_override,04_l_coverage_precheck,05_fixtures,06_analyze_results,run_A,run_T_strict,run_C_strict,run_C_all,run_T_all,run_L_strict}.log`。
- 隔离副本：`isolated/{dragon.db,assets.db,workspace/,cache/account-market/run19-depth12000-20261227-131230.sqlite3}`；原/正式保护：`evidence/kr1_isolation_protection.json` 与最终验证记录 `evidence/final_verify.json`。
- `git status --short`：仅既有 8 个已修改文件、既有 3 个未跟踪研究文档，加本轮新增 `docs/research/2026-12-29-astra-market-budget.md`；无代码改动、无 commit/push。

## 7. 自审（研究 / 脚本）

- **研究自审（SELF，round 1）**：`APPROVE`（0 BLOCKER）。逐项核对：KR1 验收字段/逐笔逐日/digest 与既有 A 一致并把 workspace 路径元数据差异单列；KR2 严格 T-1、开盘前写入、非回填、v0.8、原始市场/板输入与窗口降级分开，未知不填 0，未用当天/事后行情分层；KR3 三组预注册日期在读取结果前生成，T/L/C 严格条件与宽口径诊断明确分离，L 首缺口停止且未删标的/拼接，C cap 费用/整手/下限有 fixture 与全量审计；KR4 严格准入未满足故不跑空压力，宽口径负收益/单一标的集中不能进入前瞻候选；KR5 原输入与正式隔离保护、结果与证据路径齐全，未把历史回放当 OOS。记录的非阻断限制：严格样本仅 13 可信日，20-29 为 0，L 当日候选全无缓存；L 的 Astra 双证据未在真实成交上验证（由一致快照读取 fixture/最终验证覆盖，未虚构竞价/收益）；C/T 严格/宽口径日期边界已在 §4.1 披露。自审中已修正：A 对照工作区路径规范化比较、KR2/KR4 平仓盈亏按 exit_date 归集避免重复计买入费用、保护性去重/路径清单校验。
- **代码/脚本自审（SELF，round 1）**：`SAFE_TO_MERGE`（仅隔离研究脚本，无生产合入；`unresolved_blockers=0`）。验证：`05_fixtures.py` 7/7；`07_final_verify.py` 15/15（源/正式未变、L 候选池与 sentiment=0.30 一致、无 L_strict JSON、A 规范化全等、T/C 严格对照与 A 全等、全部缓存/TDX/tripwire/缺口/预算违规为 0、`git status --short` 仅预期 12 项）。已知非阻断项：L 因缓存缺口未完成端到端成交回放；分析脚本只读隔离根；未运行生产测试（无生产代码改动）。完整记录见 `/private/tmp/astra-breadth-1229/work/self_review.md`。

## 8. 未解决项 / 后续

- 严格样本仍不足：可信 T-1 13 日、20-29 桶 0 日、30-39 桶仅 12/23；L_strict 因 3 个候选全部未缓存不可回放。L 的 Astra 双证据/风险规则在候选池与策略读取一致性上通过最终验证，但因当日无任何行情，未在真实成交上触发；不得据此声称已验证 L 完整交易语义。若后续要验证 L/C/T，需等新的完整交易日缓存且先确认候选及退出链全量覆盖，再重新预注册；不得用回填/晚写结果替代。
- 当前正式状态保留 A；H+/S 保持冻结；前序前瞻观察仍是独立未完成工作，本轮历史结果不构成新前瞻样本/OOS。
- 无生产代码/策略/选择/快照/数据库/缓存/workspace 修改；所有实验仅在隔离根完成。
