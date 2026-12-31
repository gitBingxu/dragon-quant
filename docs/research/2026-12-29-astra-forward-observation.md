# Astra 冻结 A/H+/S 前瞻观察（2026-12-24 ~ 2026-12-29）

更新于 2026-12-29 · 项目 `dragon-quant` · 分支 `feat/simu-account` · 基线 `efba370` · 模式：隔离只读复制 + 仅缓存实验 + 纯合成对照；非实盘、非投资建议

> 隔离工作根：`/private/tmp/astra-forward-1229-owner/work/`。本简报为任务允许新建的唯一仓库文档；未修改任何已有仓库文件、正式策略/选择/快照、正式 DB/缓存/workspace；未触网补行情、未访问券商、未启动服务/定时/交易；未 commit/push。所有可复核脚本、原始证据与日志均保存在隔离工作根内。

## 1. 结论摘要

- **KR1 核对通过**：正式策略两个 SHA-256 与交接/冻结快照 `afe3cc8e1ae03a83` 完全一致；正式 `webui-20261229-postclose`（cache_id `8ed13097a6cd4058addced9d2c524559`，anchor `2026-12-29`）含完整 12/29 数据（411 条日K、410 只完整 48 根 5m，conflicts=0）。按交接 §4.1 只读复制 `dragon.db`、`assets.db`、缓存与 workspace 到隔离根并适配 `workspace_id`；隔离后 `workspace_id` 由 `ws_d9c94f6a3baf` 适配为 `ws_974a9ff07286`，快照校验通过。
- **KR2 结果：新增完整日 2026-12-29 仍为空池，无任何新信号/成交/退出**。从 2026-12-24 空仓 10 万起，A、H+、S 三组至 2026-12-29 均为 `final_equity=100000.0`、`total_return=0.0`、`max_drawdown=0.0`、`trade_count=0`、`closed_count=0`、4 个每日快照；四个交易日全部 `pool_source=prep`、`fallback_reason=no_eligible`（候选池空）。
- **12/29 盘后复盘（单列，严禁用于 12/29）**：快照 DB id 67、写入时刻 `2026-12-29 16:48:17`（收盘后）；池层汇总原始候选 60、eligible 0、正仓位 0、eligible∩正仓位 0（原因：`market_budget_zero` 23、`not_mainline` 16、`illiquid` 14、`grade_no_position` 7；预算 `zero`、情绪仓位 0.0）。仅记录为下一交易日（12/30，缓存尚未覆盖）池层准备，不用于 12/29，也不提前计入 12/30。
- **自审**：research / code self-review 无 BLOCKER（见 `evidence/` 与 `work/self_review.md`）；已知非阻断项为“同刻改选仅合成包装层+源码核对”“缓存命中断言为空池下只读日历 1 次”与网络阻断为 Python 层 tripwire，均已在限制中披露。
- **KR3：未空跑压力**。本期无新增可比较信号、无风险未高开信号、无 H+/S 分歧日/成交、无已完成退出/闭环；仅登记 §5 固定压力口径与续接触发标准，继续保留正式 A。
- **H+/S 确实装载并验证**：三组运行均从冻结快照 `afe3cc8e1ae03a83/.../strategy.py` 构造真实 `AstraStrategy`/`UserStrategyRuntime`；H+/S 使用隔离进程内 `VariantRuntime` 包装（仅拦截 `evaluate_entry`）。另做 **13/13** 纯合成正反对照（含 H+ 跳过/S 保留、S 跳过/H+ 保留的分歧、高开正对照、分位比较边界、未触发价格风险、缺失数据保留 A、非 MA5 不变、同刻下一候选可选），不计入前瞻样本。

## 2. KR1：正式策略、正式数据与隔离副本

### 2.1 正式策略 SHA 与冻结快照

| 文件 | SHA-256 | 结论 |
|---|---|---|
| `/Users/bing/dragon/strategies/astra_with_data/strategy.py` | `5bf358f38bcfea533af70270747f4ccc9afdac352caee4f2254be176e8512bed` | 与交接一致 |
| `/Users/bing/dragon/strategies/astra_with_data/strategy.json` | `04c2ab2a58ecd193b22642adc7bd312b92a28feb2e6e0fb08b6f019028092891` | 与交接一致 |

- 正式策略目录、workspace 内策略文件、冻结快照 `afe3cc8e1ae03a83` 内策略文件与 manifest `files` 均逐一同哈希；`verify_snapshot` 通过（missing=[]、mismatched=[]）。

### 2.2 正式 DB/缓存只读核对与保护

- `webui-20261229-postclose` 元数据：`provider=tdx`、`schema_version=3`、`contract_version=account-market-v1`、`data_version=turnover-v2`、`created_at_iso=2026-12-29T17:19:05.234431+08:00`、`bars_total=1271735`（day 110855 / 5min 1160880）、`conflicts=0`、最大 bar 时间 `2026-12-29T15:00:00+08:00`；日线覆盖 411，5m 覆盖最新 12/29 完整 410 只×48 根（12/24、12/25、12/28、12/29 均为 410 complete×48）。正式各库 `-wal` 均为 0。
- 正式 `assets.db prep_snapshots`：最新为 id 67（2026-12-29 16:48:17，写入盘后）；12/23~12/28 快照均存在且写入时间为各自 16:47~16:48（盘后）。`dragon.db` 最新 `review_account_runs` 已有正式记录（未由本轮写入）；`sim_trade_orders=0`。
- 保护证据：所有正式访问均为只读（`mode=ro` / `immutable=1` 策略与 SQLite backup 源连接只读）；复制前后及全部实验结束后，正式 `dragon.db`、`assets.db`、`webui-20261229-postclose.sqlite3` 的 SHA-256/大小、正式 workspace 与策略目录清单均逐项未变（`evidence/kr1_protection.json`、`evidence/kr4_verification.json`）。
- 隔离副本：`isolated/dragon.db`、`isolated/assets.db`、`isolated/cache/account-market/webui-20261229-postclose.sqlite3`（SQLite 在线 backup 一致性副本，元数据与计数核对一致）、`isolated/workspace/`（`workspace_id` 适配为 `ws_974a9ff07286`）。**未复制/未使用 `run19-depth12000-20261227-131230` 或任何其它缓存**，未混用 #22/run19 全段 digest。所有运行 `DQ_DATA_DIR=/private/tmp/astra-forward-1229-owner/work/isolated`。

## 3. KR2：隔离运行结果与逐日台账

- 运行口径：固定 `2026-12-24` 空仓、本金 10 万、`source=v2`、原引擎/费用（佣金 0.03% 最低 5 元、印花税 0.05%、单边滑点 0.2%、100 股整手、T+1/涨跌停/下一可执行事件撮合）、`CachedAccountMarket(name="webui-20261229-postclose", provider=None, only=True)`、进程内网络阻断（socket + TdxProvider tripwire，命中 0）。
- 缓存与缺口证据（A/H+/S 三组完全一致）：`mode=only`、`daily_hits=1`、`daily_misses=0`、`intraday_hits=0`、`intraday_misses=0`、`tdx_daily_calls=0`、`tdx_intraday_calls=0`、`unknown_gaps=0`、`daily_missing=0`、`observed_unavailable=0`；实际 `input_digest=614904bd3e39b2183c510b73efba56e616d36ea042b9e51d55e899b707f77c2c`（三组一致；仅读取交易日历/指数日线用于日期轴，因候选池为空未请求任何个股日K/5m，不等同于 #22 全段 digest）。

> 空池路径说明：review 0.8 有效决策分支中 `eligibility=='eligible' ∧ position_pct>0` 交集为 0；`pool_source=prep`、`fallback_reason=no_eligible`；有效空池不回落 legacy 5 日真龙。四天均无候选、无信号，因此无个股行情行进入评估；`data_quality` 标记为 `strict_5min`、`fallback_days=0`，但 `total_days=0`（无行情行），不是对 12/29 盘中撮合的声称。

| 交易日 | 来源快照日 (DB id) | 写入时刻 | 原始候选 | eligible | 正仓位 | eligible∩正仓位 | 实际入池 | pool 源/原因 | 信号 | A/H+/S 决定 | 股数 | 成交/替代 | 次日退出 | 净值 |
|---|---|---|---:|---:|---:|---:|---:|---|---|---|---:|---|---|---:|
| 2026-12-24 | 2026-12-23 (id 62) | 2026-12-23 16:47:45 | 51 | 0 | 0 | 0 | 0 | prep / no_eligible | 0 | 三组均无机会（空池） | 0 | 无 | 不适用（无持仓/无信号） | 100000.00 |
| 2026-12-25 | 2026-12-24 (id 63) | 2026-12-24 16:48:19 | 60 | 0 | 0 | 0 | 0 | prep / no_eligible | 0 | 三组均无机会（空池） | 0 | 无 | 不适用（无持仓/无信号） | 100000.00 |
| 2026-12-28 | 2026-12-25 (id 64) | 2026-12-25 16:47:37 | 37 | 0 | 0 | 0 | 0 | prep / no_eligible | 0 | 三组均无机会（空池） | 0 | 无 | 不适用（无持仓/无信号） | 100000.00 |
| 2026-12-29（新增完整日） | 2026-12-28 (id 66) | 2026-12-28 16:47:23 | 53 | 0 | 0 | 0 | 0 | prep / no_eligible | 0 | 三组均无机会（空池） | 0 | 无 | 不适用（无持仓/无信号） | 100000.00 |

- **当时可知性核查**：四天来源快照写入时刻均晚于来源日收盘（`created_after_source_close=true`）且早于消费日 09:30 开盘（`created_before_consumer_open=true`），均为严格 T-1；无晚写/未来数据进入。逐日原因计数（来源快照）：12/23 与 12/24、12/25、12/28 均为 `market_budget_zero`/`not_mainline`/`illiquid`/`grade_no_position` 等（12/28 另含 `score_below_floor` 1）。空池分类为**无机会**（非“有信号未触发”、非“触发未成交”），未编造任何行情或退出；因无持仓，次日退出不适用；12/30 及以后行情不在当前缓存 anchor 内，后续观察需等新完整缓存，本报告不预测。
- **分列统计**：新增完整日 = 2026-12-29（另有 12/24、12/25、12/28 为上次已检查日的连续复跑核对）；可比较信号 = 0；风险未高开 = 0；H+/S 分歧日 = 0；H+/S 分歧成交 = 0；已完成退出 = 0。
- **复用上次实验**：上次 `forward.json` 使用 `webui-20261229-preclose`（cache_id `048db2c5dcd949c5aae28897babe9684`，anchor 12/28）；其对 12/24/25/28 四组均为 `no_eligible`、0 成交、100000，本轮 12/24/25/28 结果与之吻合；但本轮全部运行统一使用 `webui-20261229-postclose`，不混用上次 digest/缓存。
- **12/29 盘后复盘（下一交易日池层准备，单列，严禁用于 12/29）**：
  - 快照 DB id 67，`trade_date=2026-12-29`，`source=v2`，写入时刻 `2026-12-29 16:48:17`（收盘后）；原始候选 60、`review_candidates` 60、eligible 0、正仓位 0、eligible∩正仓位 0；原因计数：`market_budget_zero` 23、`not_mainline` 16、`illiquid` 14、`grade_no_position` 7（合计 60）；预算 `status=zero, limit_pct=0.0, final_sum_pct=0.0`，情绪仓位 0.0，市场 `neutral`（58.2）。
  - 该快照仅用于记录下一交易日（12/30，缓存尚未覆盖）的池层准备情况；`used_for_2026_12_29=false`，未参与 12/29 任何候选/信号/成交计算。

### 3.1 未触发时的 H+/S 装载与纯合成对照（不计样本）

- 装载证据：A 组为冻结快照运行时 `UserStrategyRuntime`（实例 `AstraStrategy`，模块文件位于隔离快照 `.../snapshots/afe3cc8e1ae03a83/strategies/astra_with_data/strategy.py`）；H+/S 组为同一冻结 A 运行时外的隔离进程内 `VariantRuntime`（`wrapper_active=true`、`variant=Hplus/S`），四天 `evaluate_calls=0`（空池），因此以纯合成用例独立验证规则。
- **13/13 通过**（`evidence/synthetic_fixtures.json`，所有用例 `counted_as_forward_sample=false`）：
  - 分歧正向：H+ 跳过而 S 保留（未高开、开盘 10.12 > 前三日成交额/成交量均值 10.00、昨日量 25m 不低于前日 20m）；S 跳过而 H+ 保留（未高开、昨日量 18m < 前日 20m、开盘 10.12 ≤ 前三日均值 19.12）。
  - 双跳/双不跳、高开正对照（开高于昨收 → 不跳过，即使其余条件成立）、开盘价按分比较边界（开盘=昨收不属高开；高 1 分属高开）、价格风险未触发（distance ≤1%、前日涨跌幅恰为 -5.0 边界）、缺失/不合法量额历史保留 A 并记录原因、非 MA5 信号不变。
  - 同刻改选：H+ 跳过候选 1（风险 MA5）后，同刻候选 2（未触发风险的 MA5）仍返回买入信号（包装层连续两次 `evaluate_entry` 验证；同时核对引擎候选循环对 `passed=False` 继续评估下一候选）；未做完整合成撮合回放。
- 规则实现与冻结定义一致：仅跳过本次 A 已触发的 `buy_open_ma5_pullback` 且 `price_risk_triggered` 的信号；开盘/昨收按分比较；前三日成交额/成交量取 `hist_rows` 最后 3 个完整交易日（排除当日）；前两日量比较使用昨日与前日；缺失/无效数据保守保留 A 并记录原因。

### 3.2 补充（round 1 增量）：`sentiment_degraded` 标记与零预算链路

前轮台账虽已保存快照字段，正文未展开 `sentiment.degraded`：12/24 快照（id 63，供 12/25）为 `degraded=[]`；12/25（id 64，供 12/28）、12/28（id 66，供 12/29）与 12/29 盘后（id 67，供 12/30 准备）均为 `["dragons_scan_missing"]`。本轮仅只读查询前轮隔离副本并窄读源码，未重算/补数据；增量证据见 `evidence/round1_delta_sentiment_degraded.json`。

| prep 快照 trade_date (id) | 消费/用途 | `sentiment.degraded` | dragons 5 日窗口缺失日 | sentiment 输入（涨停/跌停） | advice / `position_pct` | review预算（前→后） | 原始=review 候选分类（最终 reason） |
|---|---|---|---|---|---|---|---|
| 2026-12-23 (id 62) | 供 12/24 | `[]` | 无（12/17~12/23 均 ok） | 32 / 35 | 空仓 / 0.0 | 15.0 → 0.0（zero） | 51：`market_budget_zero` 8（预算前正仓位8只）、`illiquid` 13、`not_mainline` 25、`grade_no_position` 5 |
| 2026-12-24 (id 63) | 供 12/25 | `[]` | 无（12/18~12/24 均 ok） | 62 / 31 | 空仓 / 0.0 | 52.0 → 0.0（zero） | 60：`market_budget_zero` 17（预算前正仓位17只）、`not_mainline` 22、`grade_no_position` 13、`illiquid` 8 |
| 2026-12-25 (id 64) | 供 12/28 | `["dragons_scan_missing"]` | 2026-12-25（status=missing,count=0） | 24 / 96 | 空仓 / 0.0 | 10.5 → 0.0（zero） | 37：`market_budget_zero` 6（预算前正仓位6只，合计10.5）、`not_mainline` 25、`illiquid` 3、`grade_no_position` 3 |
| 2026-12-28 (id 66) | 供 12/29 | `["dragons_scan_missing"]` | 2026-12-25（仍在5日窗口内） | 44 / 61 | 空仓 / 0.0 | 23.0 → 0.0（zero） | 53：预算前正仓位 9 只（4.0%×3、2.0%×5、1.0%×1，合计23.0）全部 `market_budget_zero`；其余 44 只：`illiquid` 19、`not_mainline` 19、`grade_no_position` 5、`score_below_floor` 1 |
| 2026-12-29 (id 67) | 供 12/30 准备（不用于 12/29） | `["dragons_scan_missing"]` | 2026-12-25（仍在5日窗口内） | 60 / 31 | 空仓 / 0.0 | 65.0 → 0.0（zero） | 60：预算前正仓位 23 只（8.0%×1、5.0%×5、2.5%×10、1.0%×7，合计65.0）全部 `market_budget_zero`；其余 37 只：`not_mainline` 16、`illiquid` 14、`grade_no_position` 7 |

- `dragons_scan_missing` 含义（`dragon_quant/review_account/prep/collectors.py:1413` `_window_degradations`）：dragons 5 日窗口 `days` 任一日 `status=="missing"` 即产生该标记；`prep/service.py:420-423` 将 `_prepare_assets` 的窗口降级并入 `sentiment["degraded"]` 供可见性记录。实际 `dragons` 资产仅 2026-12-25 一日 `status=missing,count=0`（其余 4 日 ok 共 12 行；12/28 资产 10 行、12/29 资产 14 行），该日在其后 5 日窗口内持续存在，故 12/25、12/28、12/29 快照均带此标记；12/23、12/24 快照窗口不含 12/25，故无标记。
- 标记与零预算的关系：该标记是数据采集/扫描窗口降级，不是策略规则、不直接改写 `position_pct`。`compute_sentiment` 自身无 `ths_limit_up_pool`/`market_breadth`/`position_input_fg_t1` 降级，`position_input` 为 `ths_t`/`breadth_t`，`factor_errors=null`，`review.degraded=[]`、`compute_error=null`。快照可证实的零预算链路为：`position_advice(limit_up_cnt, limit_down_cnt)`（`prep/compute.py:95-105`）因 `limit_down_cnt>=30` 返回“空仓”`position_pct=0.0`（12/23~12/29 五份快照的 `limit_down_cnt` 分别 35/31/96/61/31 均满足）；`prep/service.py:437-439` 将 `sentiment.position_pct` 作为 review 的 `position_budget`；`prep/review/sizing.py` 的 `allocate_budget(budget_fraction=0)` 将预算前 `position_pct_pre_budget>0` 的候选统一改为 `eligibility=not_qualified`、`position_pct=0.0`、`reason_code=market_budget_zero`、`budget_scale_factor=0.0`，预算报告 `status=zero, limit_pct=0.0, scale_factor=0.0`。因此空池链路是“情绪建议仓位0 → review总预算0 → 候选预算闸门清零”；`dragons_scan_missing` 与零预算同处一份快照，但现有证据不支持“缺 12/25 扫描日直接导致零预算/空池”的因果推断（未做反事实重算，不补数据、不重跑）。
- 12/28→12/29 原始 53 只补充分类：即上表 id 66 的 53 条 `review_candidates`（与快照 `candidates` 同集合）；预算前正仓位 9 只全部因预算 0 被清为 `market_budget_zero`；其余 44 只预算前已为 0，分布为 `illiquid` 19、`not_mainline` 19、`grade_no_position` 5、`score_below_floor` 1；最终 eligible∩正仓位=0，`review.pool count=53, truncated=false`。
- 12/29 盘后→下一日准备（id 67，单列且不用于 12/29）：60 只中预算前正仓位 23 只全部 `market_budget_zero`；其余 37 只分布为 `not_mainline` 16、`illiquid` 14、`grade_no_position` 7；最终 eligible∩正仓位=0，`review.pool count=60, truncated=true`（上限截断）；预算 `status=zero, pre_budget_sum_pct=65.0, final_sum_pct=0.0`。
- 区分缓存/扫描降级与策略本身：`dragons_scan_missing` 表示 dragons 5 日扫描窗口缺 12/25 一日数据；零候选入池由情绪仓位/市场预算闸门及更早的资格闸门产生，且在空池下 A 策略本身没有候选被调用（前文 `evaluate_calls=0`）。不把空池归因于策略过滤，也不把扫描降级标记当作独立因果解释。
- 本轮增量核对命令：`PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B /private/tmp/astra-forward-1229-owner/work/scripts/05_round1_delta_check.py`（只读隔离副本与既有证据/文档，12/12 断言通过；日志 `work/logs/05_round1_delta.log`，增量证据 `work/evidence/round1_delta_sentiment_degraded.json`；未改动前轮产物）。

## 4. KR3：压力口径与续接标准（本轮未运行）

- 未运行原因：本期无新增可比较机会，也无 H+/S 分歧交易闭环（0 信号、0 成交、0 持仓/退出），按任务要求不空跑压力网格。
- 预登记固定口径（未来出现闭环时使用，不变更参数）：本金 5 万/10 万/20 万；单边滑点 0.4%；复盘晚写日禁开新仓；换起点；逐月禁开新仓；恢复贡献最大的 1–2 日。
- 续接触发：出现新增完整交易日上的可比信号，尤其 H+/S 分歧形成至少一笔可闭环交易时，**先报 main 决策**，获准后再按上述固定口径运行压力；若仍只有空池/无信号，仅延续记录台账，不跑压力。
- 样本规则：只有完全冻结 A/H+/S 后发生的前瞻记录才可计独立样本；2026-12-29 数据已因正式 postclose 缓存/修复与既有 #22 运行被查看，本轮 12/29 仅作**补记**，不计独立 OOS；#22、历史重放、合成对照均不计 OOS；继续保留正式 A，H+/S 冻结未部署。

## 5. KR4：可复跑方法、证据索引与限制

### 5.1 复跑命令（均用现有 `.venv/bin/python -B`，无安装）

```bash
cd /Users/bing/Repo/dragon-quant
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B /private/tmp/astra-forward-1229-owner/work/scripts/01_prepare_isolated.py
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B /private/tmp/astra-forward-1229-owner/work/scripts/02_forward_runs.py
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B /private/tmp/astra-forward-1229-owner/work/scripts/03_synthetic_fixtures.py
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B /private/tmp/astra-forward-1229-owner/work/scripts/04_verify_ledger.py
```

> 注：`01_prepare_isolated.py` 为防止覆盖已复制的隔离根，在隔离根非空时会拒绝重跑；需要完整复跑时请先将 `work/isolated` 移走或使用新工作根（脚本内常量）。脚本均不写入正式路径。
>
> **复用脚本前必须调整硬编码断言**：`02_forward_runs.py` 与 `04_verify_ledger.py` 固定了本轮缓存名/id/anchor（`webui-20261229-postclose` / `8ed13097a6cd4058addced9d2c524559` / `2026-12-29`）、四天日期与来源快照 id/写入时刻、预期 `input_digest`、空池/`no_eligible`、0 成交/0 持仓、12/29 盘后 60 只计数与 `postclose` 校验等。换用新缓存、新日期或遇到非空候选池时，须先按新数据更新这些常量与断言（含 `EXPECTED_DAYS`、`EXPECTED_SOURCE_DATES`、缓存元数据、事件/成交/净值预期），不可直接沿用旧断言，否则会误判失败或把新观察样本错误压成往期空池。

### 5.2 实际执行与输出摘要

| 命令 | 结果 |
|---|---|
| `01_prepare_isolated.py` | exit 0；策略 SHA/快照/缓存元数据/隔离副本/workspace 适配断言全部通过；正式文件复制后未变 |
| `02_forward_runs.py` | exit 0；A/H+/S `final_equity=100000.0`、`trade_count=0`、`fallback_days=0`；四天 `prep/no_eligible`；三组 `input_digest=614904bd3e39b2183c510b73efba56e616d36ea042b9e51d55e899b707f77c2c`；global assertions 全通过 |
| `03_synthetic_fixtures.py` | exit 0；13/13 用例通过（含 H+ 独跳、S 独跳等 3 个分歧用例） |
| `04_verify_ledger.py` | exit 0；54/54 检查通过（含台账来源快照与正式 DB 的 result_json SHA 一致）；正式 DB/缓存/workspace/策略未变；`git status --short` 仅保留既有修改/未跟踪文档及本简报 |

### 5.3 证据路径（均在 `/private/tmp/astra-forward-1229-owner/work/`）

- 脚本：`scripts/{variant_rules.py, 01_prepare_isolated.py, 02_forward_runs.py, 03_synthetic_fixtures.py, 04_verify_ledger.py}`
- 证据 JSON：`evidence/kr1_audit.json`、`evidence/kr1_protection.json`、`evidence/kr2_summary.json`、`evidence/kr2_ledger.json`、`evidence/synthetic_fixtures.json`、`evidence/kr4_verification.json`
- 运行结果：`results/variant_A.json`、`results/variant_Hplus.json`、`results/variant_S.json`；日志：`logs/{01_prepare,02_forward,03_synthetic,04_verify}.log`；汇总台账：`ledger.md`
- 隔离副本：`isolated/{dragon.db, assets.db, cache/account-market/webui-20261229-postclose.sqlite3, workspace/}`

### 5.4 限制与下次观察衔接

- 仅复跑 2026-12-24~2026-12-29 四个交易日（新增完整日仅 12/29），且四天候选池均为空（0 eligible∩正仓位）；因此没有新增逐信号字段（前收/开盘/前三日量额/前两日量/三组决定/股数/次日退出/替代成交/净值明细），只有池层与净值台账，不可据此评价 H+/S 优劣。
- 因候选池为空，缓存只实际读取交易日历指数日线 1 次（daily_hits=1），未触发个股日K/5m 读取或已知缺口；本报告不声称完成了 12/29 盘中撮合或全量 #22 等价回放。
- 12/29 与 12/29 盘后数据已被此前正式缓存修复/#22 流程查看，本轮仅补记；不是独立 OOS 样本。H+/S 仍只在隔离进程内存在，未部署、未改正式策略/选择/快照。
- 下次衔接：等待包含完整 12/30 及后续交易日的正式 postclose 缓存（或获准的新命名缓存）后，在隔离只读副本重复 `01→02`；记录 12/29 盘后快照（60 候选、0 eligible）是否在 12/30 转为有效池；若出现 H+/S 分歧且形成交易闭环，先报 main 决策，再按 §4 固定口径做压力与样本累积。
- 本轮 `git status --short` 与开始时一致（仅既有 8 个已改文件 + 既有 2 个未跟踪研究文档），另加本简报 1 个新文件；未 commit/push。
