# trading — review-account 与 buy/sell 的产品与运维契约

> 触发：改动 `review-account` 回测、`buy` / `sell` 实盘辅助、候选池消费、数据分级、`buy_sell_signals` 信号表、`/account` API、费用与评估口径时读本文。
> 本文权威：账户回测与实盘辅助的产品/CLI/运维契约（候选池消费、数据分级、信号表语义、`/account` API、费用与评估口径）。
> 上游权威：AGENTS.md（硬约束与项目路由）；策略规则、参数、卖出链、P/A、买点诊断的判定与数值以 [策略规则](../../dragon_quant/review_account/strategy/STRATEGY.md) 为准（本文只引用、不复制）。

## 账户级模拟交易

```bash
python -m dragon_quant review-account --from 20260501 --to 20260601
python -m dragon_quant review-account --from 20260501 --to 20260601 --capital 200000 --ui
python -m dragon_quant review-account --ui-only --source v2
```
`review-account` 不替代 `review`。统一实现位于 `review_account/`：`market.py` 负责候选与时间/指标切片，`data.py` 校验日K和完整5分钟K，`strategy/` 产生信号（`buy.py` 买点、`checks.py` 诊断、`sell.py` 责任链、`execution.py` 撮合/仓位/费用），`engine.py` 顺序推进账户。`simulator.py` 与 `review_account/live_trade/signal_engine.py` 必须复用同一 `evaluate_buy`/`evaluate_sell`/`fill_price`/`fee`，不得复制买卖/成交规则。

- **命名历史行情缓存（显式试用，opt-in）**：`review-account --market-cache NAME` 在本地优先、按需补采；`--market-cache-only` 必须同时给出 NAME，只读已有缓存、不触网/不写盘，遇到未知覆盖缺口明确报错（报错含 code/period/date 且不会被日K兜底或事后指标补算吞掉）。默认 CLI、Web 与 `buy`/`sell` 未指定该选项时保持原路径。独立 SQLite 文件位于 `$DQ_DATA_DIR/cache/account-market/<NAME>.sqlite3`（安全文件名字符，导入/`-h` 不创建目录，首次真实访问惰性初始化；可被现有清理命令删除，清理前先结束使用进程）。缓存只存账户不复权日K / 5 分钟K（`turnover-v2`、Asia/Shanghai、含 provider/market/instrument_kind/adjust/data_version 身份，`SH000001` 指数与裸 `000001` 严格区分），不消费 `stock_daily`、旧雪球或旧换手率数据。创建时固定 `anchor_date`（上证指数日历中最近完整收盘交易日，当日需过 15:05 门限），数据截断在该日 15:00；晚于截止日的 `--to`/取数明确报错，重新采集用新名称。日K 按固定 anchor 套原请求根数公式切片，响应首根 `pct/chg=0` 按旧窗口语义保留且不作为冲突；日K 命中按持久化冻结视图分档（identity+anchor 的请求根数上界 + 不可变首末边界/根数，不复制行情行）提供对应 N 根切片：短响应只在同等/更小已观测请求窗口内稳定复用，扩大请求按需补采并追加新档而不改变旧档视图，并发/新实例/warm/only 消费一致；响应末端未覆盖 anchor 的陈旧/截短尾部与不相交/成员变化响应被拒绝且不视为停牌（未验证边界外缺行保守报错，仅缓存模式报 `MarketCacheGapError`，补采模式报 `MarketCacheFetchError`）；`historical_events` 的当日/历史分类对命名缓存按 metadata `created_at` 的上海自然日固定（普通 `MarketData`/live 仍用 wall-clock）。5 分钟有界历史响应按上海交易日拆分完整 48 根入库，通过逐根数值/时间戳校验但不足 48 根的部分响应与未返回日记稳定 `observed_unavailable`（沿用既有日K兜底），已观测缺失不可被后续 `complete` 无声升级（冲突保留旧状态、记 `conflicts` 并指引新建名称），完整日不降级；非法数值/时间戳响应不作观测缺失，空响应/网络/解析失败重试后仍失败显式终止且不形成永久负缓存。同一名称保留已验证旧值；发现数值/成员/观测状态冲突、损坏或 schema 与契约版本不兼容时显式报错并指引新建缓存名。`run_meta.market_cache` 与 `--json` 回执记录 `name/cache_id/anchor_date`、`daily_hits/misses`、`intraday_hits/misses`、`tdx_daily_calls/tdx_intraday_calls`（逻辑 provider 历史请求次数，SDK 内部页数不计）、`coverage/missing` 计数、`input_digest`（实际消费行情与缺失状态摘要）及 `elapsed_ms`。仅缓存模式不保证用户策略代码或其它数据源自身 I/O，验收对象是账户 TDX 行情请求。
- 候选池优先读**盘后复盘快照**（`prep_snapshots`，`prep` 命令产出）；快照消费仅对 `source=="v2"` 生效。`version=0.8`：直接取 `review_candidates` 中 `eligibility=="eligible" ∧ position_pct>0`，不叠加旧 `min_score`/旧身份/旧 verdict；有效决策的空池不回落 legacy。`version<=0.7` 历史快照仍按旧规则：`prep_verdict_filter_enabled=True` 时 `verdict=ignore` 出池；推荐集（strong/light）为空/快照缺失/读取异常/无资格时回退旧逻辑（0.8 的空池不回落）——取之前 **5** 个真实交易日的**全部真龙**并集（`assets.db.dragons` 镜像经 `candidate_loader("v2")`；`--source v1` 例外读 `dragons_v1`），共享层过滤否决/低于50分，按 code 去重保留综合分更高者。回退池**不再应用 ignore 过滤**，P 按快照 verdict 如实标注（ignore→False、无该 code→Unknown），输出 `fallback_reason`。回测额外加载区间前交易日，首日可开仓。**研究基线声明**：`candidate_lookback_days` 默认 3→5 是策略默认参数变更，历史 run 与本基线**不可直接比较**；复现旧基线请显式 `candidate_lookback_days=3`（prep 命中路径不受该参数影响）。

- Asia/Shanghai 时序与四类买点判定（开盘回踩 MA5、首根 5 分钟 K 突破确认、分歧买龙、龙回头）的阈值与窗口见 [策略规则 §8](../../dragon_quant/review_account/strategy/STRATEGY.md)。硬性约束：**不允许用未来信号倒选**；日K兜底日不触发首根 5 分钟 K 突破确认。

- 择优（P/A 三值）与竞价排序/否决开关由 `priority.rank_key` 单一实现、`TradingEngine` 与 `SignalEngine` 共用，语义与默认值见 [策略规则 §7](../../dragon_quant/review_account/strategy/STRATEGY.md)。产品层契约：`buy` 保持 buy-all（排序只影响 pending 顺序）；`buy` / `review-account` 共用排序，输出 `ranking_mode` 与 `fallback_reason`，被否决但本可买入的标的在 `details` 带 `vetoed_signal`。

- 信号待下一可执行事件成交，实时需更晚的新鲜报价；封死涨跌停不假定成交，跳空不能补填止损或成本线。T+1不卖当日仓，但跟踪买入后峰值；同一根K的高点不能反向激活该根K内的保护。

- 卖出为 10 条 `SellRule` 责任链（顺序即优先级、命中短路），规则清单、默认开关与 `sell_rule_toggles` 语义见 [策略规则 §1/§2](../../dragon_quant/review_account/strategy/STRATEGY.md)。硬性时序：15:00 只估值与更新峰值，不以最终收盘价补成交。

- **首日止损 `first_day_stop`（D3 首日浮亏减半，默认关）**：半仓减仓、灾难线优先整清、`took_profit_half` 单一半仓腿、`first_day_risk_distance_pct()` 风险距离口径见 [策略规则 §1.1](../../dragon_quant/review_account/strategy/STRATEGY.md)。**运维契约：开启后 T+1 必须至少运行一次 `sell`**（`buy` 不评估卖出），否则首日窗口静默错过。

- 当天卖出后不买入；不因下午卖出而取消早上交易。默认每日最多买一次，仓位基线仍使用可用现金；共享配置可开启单票25%/风险1%、MA5距离/趋势、ATR移动止盈实验，未验证参数不自动推广。
- `--config` JSON 原样传给共享 StrategyConfig；滑点0.2%、佣金0.03%、卖出印花税0.05%、每笔最低佣金5元。`evaluation.compare_strategies` 按60/20/20时间划分、最少交易数与双倍滑点验证，不自动换默认参数。

- 择时与仓位/组合风控/`entry_veto`/龙回头由共享 `StrategyConfig` 字段驱动，字段与默认值见 [策略规则 §3/§4](../../dragon_quant/review_account/strategy/STRATEGY.md)。**基线声明**：`dragon_comeback_enabled` 默认开启（显式 `false` 可复现旧基线），默认开启后历史回测结果不可直接与旧基线比较；其余改造 default-off，未验证参数不自动推广。

- **行情来源与缓存隔离（雪球退役后）**：`MarketData` 的日 K 与 5 分钟 K 全部由 **TDX**（`TdxProvider`，`tmdx`/`easy_tdx`，无 Cookie）提供（`review-account` / `buy` / `sell` 的注入 seam 取 `services.providers.tdx`）；日 K 与 5 分钟 K 一律按**不复权**（`fq_type="normal"` → `Adjust.NONE`）拉取，指数（`SH000001` 交易日历）恒不复权。缓存键含**实际 provider 身份 + 复权 + 周期**（`kline:day:tdx:normal:<code>:<days>`、`kline:5min:tdx:normal:<code>`）：旧雪球缓存**既不复用、也不删除/迁移**（价格口径与时间戳语义不同，命中即为错数据）。5 分钟 K 必须凑齐当日 **48 根已完成 bar**（`09:35…11:30`、`13:05…15:00`）才走严格盘中撮合，且只消费 ≤ as-of 的已完成 bar（无前视）；TDX 的 5 分钟历史深度**有限且随服务端变化**，**不构成固定覆盖承诺**（单标的短样本观察不能外推为普遍保障）。超出深度时 provider 诚实返回空（不用近期 bar 重贴时间戳），沿用既有 `DataCoverageError` → `data_quality=daily_fallback` 降级与 `data_degraded` / `fallback_days` 指标如实暴露，不伪造成交。**显式市场前缀与日历日**：`/api/account/benchmark?code=` 尊重显式 `SH`/`SZ`/`BJ` 前缀（如 `SH000300` / `SH000905` 按沪市指数解析、恒不复权；`SH000001` 仍映射 `999999`，裸 `000001` 仍是深市个股），基准曲线的交易日按 **Asia/Shanghai** 反解日 K 时间戳（日 K 为当日 00:00 上海时间）。**换手率口径**：个股 K 线 `turnover% = vol(股) / |float_shares(万股)| / 100`，逐 bar 用该行自身 `float_shares`（实测 MAC 偶发负号＝字段标记，取幅值；不做最新股本替代/前向填充；缺失/零/非有限分母或非法成交量保持既有未知 `0.0`）；指数与板块无公司股本，换手率恒 `0`。TDX 账户缓存键带口径版本 `turnover-v2`（`kline:day:tdx:normal:turnover-v2:…` / `kline:5min:tdx:normal:turnover-v2:…`）：旧零换手 TDX 缓存不再命中（离线也不复用），也不迁移/删除；非 TDX provider 的键契约不变。历史已落盘的 `stock_daily` 资产（旧批量日 K 口径把百分数放大 100 倍）与由此派生的研究/回测结果**不会随本次修复回写**，需要时另做定向重算。

- 数据分级：历史交易日按 code 三态判定——完整 48 根 5 分钟 K → 严格盘中撮合；无分时但当日日K有效 → 整日**日K兜底**（开盘价买、当日 OHLC 判卖，分时相关规则自然跳过）；当日日K缺行或 `volume` / `amount` 双零且无分时 → **停牌**（不进 `rows`、不评估买卖、按最近可得收盘价估值）。剔除停牌后再判整日兜底；分时可用但当日日K缺行记 `daily_unavailable`（不建行、不静默消失）。日K无历史/预热不足/无效 OHLC 仍报 `DataCoverageError`，不持久化部分结果；当日（盘中与收盘后）不做停牌分类，保持旧契约硬报错。兜底成交价保守近似，结果标 `data_quality`（`strict_5min` / `mixed` / `daily_fallback`）、`fallback_days`、`suspended_days` / `suspended_codes` / `suspended_days_count` / `unavailable_days` / `data_degraded`；停牌候选仍在 `details` 带 `reason_code=suspended`。行情按日期/周期/不复权口径隔离缓存；`SH000001` 用于交易日历，个股 `000001` 仍是平安银行。状态机与回测↔实盘一致性见 [策略规则 §5](../../dragon_quant/review_account/strategy/STRATEGY.md)。

- `/account` 生成/删除和历史批次查询保持不变；API可传 `strategy_params`，快照增量补 `positions_json` 存全部持仓（查询返回 `positions`），旧数据仍可读取；已平仓表保持原语义。完整规则见 `review_account/strategy/STRATEGY.md`。
- **回测落库完整性（全量 / 增量共用，硬约束）**：每条 `review_account_runs` 行的 `date_to` 必须等于该 run 最后一条快照的 `trade_date`。全量回测的请求结束日若为「当日 15:05 前 / 非交易日 / 休市日」，`MarketData.calendar` 不含该日，落库时收敛到实际最后快照日，原始请求日写入 `run_meta.requested_date_to`，并置 `run_meta.date_to_clamped=true`（历史交易日数据缺失同样收敛，后续增量会补齐该日；默认名 `起点 ~ 终点` 同步改写为真实终点）；增量路径仍以 `_assert_snapshot_end` 严格拒绝不一致。`_persist_result` 在写库前二次断言该不变量，不一致抛中文域错误「回测快照终点（X）与结束日期（Y）不一致，拒绝落库」。run 行与 snapshots / trades / positions / events 在**同一 SQLite 事务**内提交，任一子表失败整体回滚，不留下空 run（否则增量会以「基准记录快照与结束日期不一致」拒绝续算）。
- **增量回测（`POST /api/account/runs/incremental`）**：请求 `{"run_id": N}`，从基准 run 的最后收盘快照恢复 `cash` / `positions` / 峰值 / 连亏，在**原有 `TradingEngine` 与买卖成交规则**上续算基准 `date_to` 之后、`infra.clock` 15:05 口径下最近已收盘交易日之间的交易日，并把新快照 / 交割单 / 持仓 / 事件**原地追加到同一条 run**（不新建记录；单事务提交，失败整体回滚）。成功后 201 `{data, run_id}`，`run_id` 即基准 run：`date_from` 与 `display_name` 不变，`date_to` 推进到增量终点，`final_equity` 为新最后快照权益，`total_return = final_equity / initial_cash - 1`（整条 run 口径），`max_drawdown` 取全部快照最小值，`trade_count` 为基准 + 本段，`win_rate` 按全部已平仓行重算，`run_meta.incremental_segments` 记录每段 `{date_from, date_to}` 并合并 data_quality / 回退 / 停牌等字段。首条新快照必须晚于既有最后快照，否则 400「增量快照与既有快照日期重叠，拒绝追加」。基准必须是 `source=="v2"`，否则 400「仅支持对 v2 回测记录做增量」；其余域错误一律 400 中文文案（快照缺失/不一致/旧数据缺持仓明细/策略快照缺失/初始资金无效/无新增交易日「基准记录已覆盖最近已收盘交易日（YYYY-MM-DD），无新增数据」/落库前行情未覆盖解析终点「增量日历与行情快照不一致（终点 X，最后快照 Y），请重试」，这些场景不写入任何子表），基准不存在 404，生成与增量共用单飞锁（并发 409）。峰值 = 基准快照权益最大值与 `drawdown` 反推峰值的较大者。**已知限制**：基准期盘中峰值未落库，`streak_delevel_enabled` / `drawdown_delevel_pct` 默认关时无影响；旧版独立增量 run（`base_equity` 非空、名称带「· 增量」）保留可读，但再次增量会 400「旧版增量记录不支持继续增量，请在对应的全量记录上操作」，新版本不再产生该类记录。
- **`review_account_runs.base_equity`**：可空列（幂等 ALTER 迁移）。2026-11-06 之前的旧版增量 run 写入基准最后快照 `total_equity`；新版本增量改为原地追加，不再写该列（全量与追加后的 run 均为 NULL）。`/api/account/runs` 行继续返回该键（旧 run 为 null），`/api/account/benchmark` 的指数等效权益起点为 `base_equity or initial_cash`，旧数据逐位不变。
- `/account` 前端：`PageHeader` 在「生成回测记录」后提供「增量回测」按钮（问号提示内嵌在按钮内、逐字「在当前回测记录与操盘策略的基础上对增量数据执行回测」），成功后自动选中新记录，失败在独立 `actionError` 条展示；按钮无选中记录或运行中禁用。
- **清仓后窗口指标**：回测结束后由 `service.run_review_account` 调用 `simulator.annotate_post_exit`（**不在 `AccountSimulator.run()` 内**，回测核心保持纯 as-of），对每条已平仓记录按 code 取一次日K计算 `post_exit_max_return` / `post_exit_max_drawdown` / `post_exit_window_days`，失败逐条降级为 NULL/0、不中断回测。窗口为清仓日**之后**的 5 根有效日K（停牌占位行不计入、不足按实际、无 bar 为 NULL/0 天），允许越出 `date_to`（事后评估）；最高盈利 =（窗口最高−卖出）/卖出×100，最大回撤 = min(0,（窗口最低−卖出）/卖出×100)。旧 run 不回溯，三列为 NULL。
- **买点统计**：`evaluation.entry_reason_stats(positions, initial_cash)` 按 `BUY_SIGNAL_CODES` 四类（开盘回踩MA5/弱转强/分歧买龙/龙回头，0 笔也输出）+ 未知 code + 合计行，输出笔数/盈利笔数/胜率/平均每笔收益/累计贡献；胜率与 `_result()["win_rate"]` 同源（`realized_return > 0`）。累计贡献为近似值 `Σ(realized_return/100×entry_price×qty)/initial_cash×100`（忽略买入佣金）。`GET /api/account/positions` 返回 `{"data": [...], "stats": {...}}`（只增键），旧 run 也可实时聚合。
- `/account` 前端：`AccountStats` 之后新增「买点统计」卡片；「单票收益汇总」新增「清仓5日内最高盈利」「清仓5日内最大回撤」两列（NULL 显示 `—`，窗口不足 5 根标注实际天数，表头提示可能含回测区间外数据）。

## 实盘辅助交易（buy / sell）

```bash
python -m dragon_quant buy --date 20260907 --at 10:00
python -m dragon_quant buy --json        # 完整 JSON（details[].checks 含四类买点诊断）
python -m dragon_quant sell --date 20260908 --at 14:55
python -m dragon_quant buy --force      # 非交易时段强制跑当日回放（09:30 前仍拒绝）
python -m dragon_quant sell --force
```
`buy/sell` 底层与 `review-account` 完全复用同一 `review_account` 策略与成交函数（`evaluate_buy`/`evaluate_sell`/`fill_price`/`fee`/`apply_sell_fill`/`track_peak` 等），只做信号记账、**不维护真实账户**：只要候选池标的触发买点就记一条买入（buy-all，不再择优取第一只）；`sell` 从 `buy_sell_signals` 筛出「买入日之前且 as-of 未平仓」的信号，回放当日行情判定卖出。策略调参只需改 `review_account` + 回测，`buy/sell` 自动跟随。`buy` 与 `review-account` 共用 P/A 三值排序与否决；输出 `ranking_mode`（`auction`/`auction_unverified`/`prep_only`/`legacy`）、`fallback_reason`，被否决但本可买入的标的在 `details` 中带 `vetoed_signal`。

- **四类买点诊断（checks）**：`buy` 对每个候选（买入与未买入）逐条输出 ① 开盘回踩MA5 / ② 弱转强 / ③ 分歧买龙 / ④ 龙回头 的状态与带数值原因；状态枚举 `passed` / `failed` / `pending` / `window_closed` / `unavailable` / `skipped`（不伪造失败）。判定窗口、阈值与取帧/去重语义见 [策略规则 §8](../../dragon_quant/review_account/strategy/STRATEGY.md)。产品契约：`checks` 为 detail 的只增字段，不写入 `buy_sell_signals`；`buy --json` 的 `details[].checks` 每项含 `rule` / `label` / `window` / `status` / `selected` / `reason`，detail 另带 `observed_at` / `phase`；事件级闸门（风控/已卖出）输出 `buy_eval_skipped` + 四条 `skipped`，买点命中但未成交（不可成交价/超时/预算不足/回放结束）仍展示四类并标 `selected`。

- **buy 前置闸门（0.8）**：`review_pool is True` 且 `review_eligible is not True` → 直接拒绝 `review_not_eligible`；`review_eligible is True` 跳过旧 `is_true_dragon`/`min_score`；其余（0.7/legacy）保持原逻辑。形态、卖出、费用与优先级本体不变。
- `SignalEngine`（`review_account/live_trade/signal_engine.py`）复刻 `TradingEngine.step` 的「决策 → 下一可执行事件成交」两段式与峰值跟踪，去掉资金/仓位/次数限制；卖出数量用 `notional_quantity`（`initial_cash × max_position_pct`，与回测首仓同口径）落库冻结，保证 `break_even_price` 与回测精确一致；买入不足一手时与回测一样不建仓。卖出/半仓的仓位记账经共享 `apply_sell_fill`，峰值经共享 `track_peak`，两引擎不复制规则。
- **半仓记账**：`next_day_limit_up_half` 或 `first_day_stop_half` 触发时 `half_close_signal` 冻结 `half_exit_qty/price/reason_*`（`half_exit_reason_code` 区分止盈/止损减半）且保持 `status='open'`，剩余半仓继续跟踪；后续规则可再次触发 `close_signal` 全清。`took_profit_half` 是「该信号已完成一条半仓腿（不分盈亏）」的唯一性守卫，两条半仓原因码共用 → 同一信号不会出现两条半仓腿。
- **影子风控**：`review_account/live_trade/shadow.py` 从 `buy_sell_signals` 全量记录按回放时点（`as_of=target`）重建 `AccountState`，逐事件调用同一 `risk_governor`；日级熔断/连亏熔断跟随，`equity<=0` 额外触发破产闸；delevel 降仓在无 sizing 场景不适用。`build_shadow_state` 的 `cash` 是净值轧差项（不是现金主张），run 内买入同步扣减。
- 数据分级：buy/sell 的 `codes` 均为「候选 ∪ as-of 持仓」，任一分时缺失即整日走日K兜底；结果带 `data_quality` 与 `degraded` 提示。历史交易日停牌标的（当日日K缺行或双零量且无分时）按 code 跳过：停牌持仓冻结（不评估卖出、按最近可得收盘价保持净值），结果带 `suspended_codes`，`degraded` 增加停牌说明；当日不做停牌分类。
- 历史日期必须同时传 `--date YYYYMMDD --at HH:MM`（重放当日截至该时点的5分钟K，as-of 过滤也以该时点为准）；实时今日回放截至当前已完成的5分钟K。绝不使用当前腾讯报价。
- **非交易时段 `--force`**：`buy`/`sell` 均支持，放行「午间休市（11:30–13:00）」与「已收盘（≥15:06）」两个时段闸门；**09:30 前仍拒绝**（无完整5分钟K，强制无意义，保留原「当前尚未开盘」报错）。15:00–15:06 属既有收盘宽限窗口（本来就允许运行），`--force` 在该窗口不生效，日K兜底仍按收盘价成交。`--force` 不解除任何数据/日期校验（非交易日、历史日期缺 `--at`、无完整5分钟K 照常报错）；与 `--at` 同给时 `--at` 优先、force 静默无效。强制模式的事件流截断到最后一个已完成5分钟K（午休=11:30、收盘=15:00），影子状态 as-of 仍取真实当前时点，**不伪造收盘价成交**（日K兜底日的 15:00:00.001 收盘成交腿被截断，15:00 的 late 决策事件仍执行但不成交）。强制运行照常写 `buy_sell_signals`：`signal_json` 带 `"forced": true` 便于事后辨认，人读输出打印一行强制模式提示（交易时段内加 `--force` 不打印、不标记）。
- 信号表 `buy_sell_signals`：`insert_signal` 对同一未平仓 code 幂等（部分唯一索引 `idx_buy_sell_open`），返回 `(id, created)`；`list_open_signals(before_date=...)` 只取买入日早于目标日的持仓，`list_all_signals` 供影子重建；峰值经 `update_signal_peaks` 跨日写回供移动止盈/保本判定。
- 运维契约：峰值新鲜度依赖每个交易日至少运行一次 `buy` 或 `sell`（buy 也会写回既有持仓峰值）；历史重放会写库，幂等命中时输出标注「未落库」。
- 同输入/参数/信号状态下买卖决策与回测一致；实时延迟与成交条件仍可能导致结果不同，不保证收益。
- `buy` 输出首行显示**建议仓位**（来自盘后复盘快照 `sentiment.position_pct`，`load_market_sentiment` 读取，缺失时显示 `—`）。该值**仅供人工参考，不参与下单**：`SignalEngine` 不维护真实账户（仅有影子状态），只把它用于禁买判定（`sentiment_ban_enabled` 开启且 `position_pct==0` 时否决买入）。`sell` 不显示仓位。

## 账户侧与信号表契约

| 表 | 用途 | 关键点 |
|----|------|--------|
| `review_account_runs` | 账户级 review 批次 | 保存 UI 记录名称、策略参数、区间、初始资金、最终权益、收益率、最大回撤 |
| `review_account_snapshots` | 账户每日快照 | 保存现金、市值、总权益、收益曲线、当前持仓 |
| `review_account_trades` | 账户交割单 | 每笔买卖含 `reason_code` / `reason_text` / `signal_json` |
| `review_account_positions` | 已平仓持仓 | 保存买入/卖出价、退出原因、持有天数、实现收益；`post_exit_max_return` / `post_exit_max_drawdown` / `post_exit_window_days` 为清仓后 5 个交易日的窗口指标（事后评估，不参与交易决策；窗口可越出回测区间；旧记录三列为 NULL，不回溯重算） |
| `review_account_events` | 账户决策时间线 | 保存买入、卖出、持仓和空仓原因，供 UI 解释每日决策 |
| `buy_sell_signals` | 实盘辅助买卖信号 | buy 记录买入、sell 按规则平仓；未平仓 code 唯一（部分唯一索引 `idx_buy_sell_open`），含最高浮盈/价、`qty`（买入日冻结）、半仓腿（`half_exit_date/price/qty/reason_*/signal_json`）、平仓原因与持有天数 |

> **边界**：`bs_*`（`bs_runs` / `bs_signals`）是 BS 策略假想回放的派生表，与
> `buy_sell_signals` 完全隔离；`bs-eval` 不改实盘/回测行为、不写本表。契约见
> [bs_eval](bs_eval.md)。

## 运行追溯与本段归因（2026-11-05，A7/A8/D2）

- `review_account_runs` 幂等新增可空列：`base_run_id` / `start_equity` /
  `start_positions_json` / `start_realized_pnl` / `run_meta_json`。旧 run 保持 NULL（unknown），
  不推断历史业务值。
- `review_account_positions` 新增 `initial_cost` / `realized_pnl` / `period_pnl` /
  `period_start_value` / `inherited`。继承持仓以**期初盯市价值**为成本基准计算本段盈亏；
  本段新仓取含费用整笔净盈亏。旧批次无金额字段时贡献显式标 `legacy_approximation`。
- 生命周期胜率（整笔 `realized_return>0`）与「本段权益贡献」（分母 = 本段起点权益）分区；
  `/api/account/positions` 的 `stats.start_equity/contribution_basis` 与
  `GET /api/account/summary` 提供已平仓/未平仓、平均盈亏、净盈亏比、期望、费用、
  已实现/未实现、最大单笔亏损、Sharpe；0/全赢/全亏返回不可计算（None）。
- 链式增量沿 `base_run_id` 保留追溯与期初状态；旧快照缺盯市价时
  `attribution_quality=legacy_approximation`。
- **旧 run 缺字段（2026-11-05 修复）**：旧版本 `positions_json` 可能没有 `mark` 字段，
  期末盯市价值未知。`period_ledger` 遇到 `end_value is None` 时把该批次 `unrealized_part /
  period_pnl` 置 `None`、整段 `quality="unknown"`，**绝不与浮点相减、也绝不 fill 0**；
  `/api/account/positions` 与 `/api/account/summary` 对旧 run 均返回 200，前端明确显示
  「未知（旧数据缺期初估值 / 盯市价）」与「旧数据近似」。`AccountPage` 的四个核心请求
  改为 `Promise.allSettled` 逐项降级：单个统计端点失败只显示「部分数据暂不可用」，
  已加载的快照/交割单/持仓不被清空；请求序号仍防串批。

## research 账户读回与对照实验（2026-11-06）

- `review_account/research_reads.py` 提供专用只读查询（runs / snapshots / trades / positions / events / signals / experiments），`mode=ro`、不触发回测、不建 schema。研究 `account --view summary` 复用既有 `evaluation.metrics_from_rows`；胜率分母与贡献口径不变，缺 run 是空态而非 0 账户。
- `review-account --json` 是兼容回执：只新增 JSON 输出（`run_id` + 区间/汇总），人读默认格式不变。Agent 必须先取真实 `run_id`，再用 `research account --run-id` 读回；禁止猜“最新批次就是本次”。
- 对照实验的共享用例在 `dragon_quant/research/experiments.py`：Web 与 CLI 共用冻结期初/上游、未知 sell-rule 参数错误、进程内锁 + `locks/account_experiment.lock` 进程级互斥与异常释放；`list/show` 只读且不建锁文件。`no_change` / `insufficient_evidence` 不是改进。

## 双中心 Web UI 与操盘四视图（2026-12-26）

- `/account` 操盘策略中心重新组织为四页签：表现概览（四指标 + 同起点基准/回撤图 + 回撤修复区间 + 月度收益/贡献/覆盖，快照覆盖及持仓摘要合并到月度收益旁的统计卡片）、盈亏诊断（买卖点/持有天数/个股分组 + 原始持仓/交割下钻）、交易明细（日期/股票/原因筛选与来源清除）、对比与实验（手选历史批次并列对比 + 分期实验报告）。
- 深链保存 `run_id`/`view`/`compare`/筛选参数；失效批次明确提示而不静默切换，同 ID 增量成功后强制重取详情。
- 回撤区间按历史前高到谷底的最大回撤定位（非全期最低权益），与原始 `snapshot.drawdown`/`run.max_drawdown` 同源，继承 `start_peak_equity` 时缺区间外前高日期不猜测；0 回撤明确标「本段无回撤」不虚构事件；月度收益首月用期初权益、后续用上月末，标实际日期范围。
- 相对上证收益差按双方首末同日收盘收益率相减（百分点），缺首/尾指数不展示；权益基准按首日收盘归一为同起点灰色虚线，与全期初始累计收益分开。账户主线、标记点与面积填充按原批次累计收益红涨绿跌、零收益灰色，跨零点分色；回撤为独立面积图。悬停/锁定的日期与交割明细使用固定高度区域，超出时内部滚动。夏普按相邻日权益收益/样本标准差/252 日/零无风险利率，零波动或样本不足不可算；`summary.sharpe=null` 不回退本地重算。
- 贡献口径统一识别 `precise`/`period_pnl`；对账失败、`period_complete=false`、缺金额或 `not_provided` 不输出精确排名。分组金额只用已平仓 `realized_pnl`，不混入 `period_pnl`；交割按持仓期间配对，无法可靠归属时仅展示原始持仓。
- 实验报告分开验证期/测试期/压力期；缺测试不与验证期回填；缺阶段变体保留原始原因（不足/门禁失败/与基线相同）；旧报告单列历史口径。用户策略不展示无效内建卖出规则优化。

## workspace 策略接入（2026-11-11）

- `buy` / `sell` / `review-account` 新增 `--workspace`、`--strategy`；`review-account` 另在 Web 表单与 `/api/account/runs` 接受 `strategy_id`。
- 选择优先级：显式 `--strategy` > 已保存选择 > 唯一内建默认 `builtin:bs_optimized`（CLI `--strategy` 默认 `None`，不再用旧策略名做默认值）。`sell --strategy ID` 只筛选该归属持仓，不替换退出规则；旧持仓无 `strategy_ref` 走 legacy 内建退出规则（保留历史身份，不冒用当前 profile）。
- 引擎经 `review_account/strategy/runtime.py` 统一决策；T+1、成交、费用、手数、仓位与同 code 幂等仍由系统执行。详见 [workspace](workspace.md)。
- **唯一内建策略（2026-12-22 退役旧 ID）**：内建策略只剩 `builtin:bs_optimized`（默认参数由 `StrategyConfig` 单一承载：`strategy_name=builtin:bs_optimized`、`require_rising_ma5=True`；复用同一规则 Adapter/撮合/账户逻辑）。`review-account` 不传 `--strategy`/无 workspace、`buy`/`sell` 服务默认、Web `/api/account/runs` 不传 `strategy_id`、Python `run_review_account` 与 `bs-eval`/research 的 `StrategyConfig()` 默认均实际运行 `require_rising_ma5=True`。`strategy_ref.params` 冻结本次实际生效 cfg（与 `strategy_params_json` 一致），`strategy_name` 列记录唯一身份；`--config`/显式参数覆盖仍优先。旧 `builtin:dragon_pullback_daily` 显式用于新选择/回测会明确报退役错误并提示替换；旧保存 workspace 选择读时映射为新默认（不写盘、旧保存参数不覆盖新默认）；旧冻结引用与历史记录保留原身份/参数，重建旧配置缺 `require_rising_ma5` 时按旧默认 `False`。方案与实测见 [BS 策略优化方案](../solutions/2026-12-21-bs-strategy-optimization.md)。

## 2026-12-19 总仓位预算与角色/日期语义（快照质量修复）

- `sentiment.position_pct` 语义为市场**总建仓预算上限**（0–1）：`review` 编排统一缩减后 `review_candidates[].eligibility/position_pct`、`strategy_context.positions[]`、`feedback_plans[]`、兼容 `candidates[]`、`review-account`/`buy` 消费同源。`0` 不再出现正单票推荐（`market_budget_zero`）；`null` 时正候选转 `unknown`（`market_budget_unknown`）；正预算下合计 ≤ 上限（沿用 0.5% step / 0.5% min，余额不强行分配）；`portfolio.sum_pct` 为最终合计，旧 `sum_exceeds_100` 仅旧快照兼容告警。预算记录见 `review.position_budget`/`strategy_context.position_budget` 与候选 `position_pct_pre_budget`/`budget_scale_factor`/`position_budget_pct`。
- `review.config_version="review_baseline_v2"`（hash 同步变化），旧版快照默认不可直接比较；角色 `mainlines[].role_map` 与同 code `review_candidates[].role` 同源一致，`role_observations[]` 是主线观察标注不改变候选池/推荐资格。
- 严格 T-1：无法确认紧邻交易日时不使用更早快照充当昨日计划（11-20 不用 11-18）；`dragons.days[]` 区分 `empty`（scan 成功零真龙）与 `missing`（无 scan 记录）。
- 真实 09:25 opening print 与 `auction`/`prep` 真实额比字段见 `prep-auction.md`；T+1 反馈缺真实额比但满足独立失效仍 `invalidated`，gap 达标且无独立负条件但量比未知 → `unknown`（`opening_ratio_unknown`）；日K价基未知且缺 `official_prev_close` 时 gap 未知 `prev_close_basis_unknown`。
- `prep` 无 `--date` 默认今日盘后（非交易日/未过 16:40 拒绝并提示 `--date`，不重写旧快照）；premarket 对 `proven_gap=true` 或晚写/血缘冲突计划给 `plan_usable=false`、候选最多 `observe_only`；详见 `prep-auction.md` / `premarket.md`。
## 账户单票 BS 买卖点图（2026-12-30）
- `/account` 交易明细的「单票收益汇总」新增「BS点 / 展示买卖点」：按已平仓持仓精确身份（`run_id + code + entry_date + exit_date`，固定 `source=v2`）打开约 960px 响应式单层 Popover；Escape/打开外部/关闭按钮关闭并归还焦点，run/持仓变更重置弹层状态，未打开不请求 K 线/分时，不在打开时预取全部日期分时。
- 端点：`GET /api/account/position-chart?run_id=&code=&entry_date=&exit_date=`（前复权日K+MA5/10/60+全部生命周期标记+原始来源/覆盖）与 `GET /api/account/position-chart/intraday?同参数&date=`（选定日未复权5分钟+均价+未复权前收）；错误形状沿用 `{error, detail}`：非法参数/日期/歧义持仓 400，run/精确持仓不存在 404，非 v2 400，原始行情异常 502 `market_data_unavailable`，QFQ 不可用/缺窗口交易日显式 502 `qfq_data_unavailable`（不静默回退原始价）。最小日期范围/不在图表窗口内/非法日期在行情访问前拒绝。
- 日K窗口为 `买入日前最多10根可用 + 生命周期全部 + 卖出后最多10根可用`（共享 `POSITION_CHART_PRE_BARS/POST_BARS=10`，只含 15:05 后已完成交易日，可超回测结束日）；窗口/截断/缺K判定使用原始未复权日K日历与覆盖并按10目标显示真实可用数，图中 OHLC 绘制使用**可视化前复权（QFQ，TDX `fq_type="before"`），MA 预热按新最早实际图表日前历史计算**；清仓后5日内最高盈利/最大回撤统计与模拟器策略 lookback 不变；命名缓存前后不足10根且非 history_exhausted 时整段回退普通行情补齐， exhausted 的真实短历史直接命中不重复请求。标准蜡烛：涨红空心、跌绿实心、十字星横线+影线；**不再绘制日K成交量副图/几何/轴**；叠加 MA5/MA10/MA60 三色线与选中日值（尾随 N 个前复权收盘均值，全量历史先算后切窗，含最早可见日前至少 59 根可用预热；不足则 `null`/`--`、不连线不伪造；日K价格域含蜡烛高低与可用 MA 极值）。
- QFQ 仅可视化且与账户未复权缓存严格隔离：命名缓存 `run_meta.market_cache` 只读校验后仅作原始日历/覆盖/前收支持（覆盖不足整段回退普通 `MarketData` 不复权 + 既有账户缓存）；QFQ 独立取数并写独立 `cache_root/position-chart-qfq` 缓存（key 含 provider/`adjust=before`/data version/检索完成日/历史窗口；校验有限合法 OHLC、仅已完成、按日去重；保守请求 + 至多 3 次/2000 根有界扩展；同窗口日K与分时校验复用，不按选中日重复请求 provider，不修改/不复用账户命名缓存为 QFQ）。
- 成交腿来自当前 run 的有序交割单（含部分卖出），继承持仓按有界 `base_run_id` 链回溯同生命周期成交腿（禁环/上限 32，不混入更早或后续同 code 往返、其它子 run/批次）；历史腿不可用时用已记录持仓兜底并明确数量/时间未知，不臆造部分卖出腿。
- 成交时间只取 `signal.fill_timestamp`（毫秒、Asia/Shanghai），不取 `decision_timestamp`；缺失/非法/日期不符或日K兜底合成时间（`daily_fallback` 等）降级 `time_precision=day_only`，不绘入 5 分钟线/蜡烛，仅保留「当日级别标记」紧凑提示、原因与原始时间戳。日K上的 B/S 仅为**按日期/蜡烛标注**（小实心字母标签+引线指向对应蜡烛高低，同日同向错位；**不把实际未复权成交价映射到 QFQ 轴**）；5 分钟盘中 B/S 锚定显示数据（默认线按时间戳映射 x 并在蓝色折线分段线性插值/边界取端点，真实首根开盘作为 09:30 锚点；K线模式锚定包含时间戳的 5 分钟 candle），圆点+引线+标签，不据实际成交价扩展 y 轴；同日多笔错位/逐笔明细，紧凑明细展示实际记录成交时间/价与 5min 锚点说明。
- 5 分钟图默认蓝色价格线 + 金色累计成交量加权均价（`TDX vol=股、amount=元`，均价=累计 `amount`/累计 `volume`，不 /100 不按手；量额有限非负/零量零额/比例合理才绘制，否则显式 `average.status=unavailable` 并显示原因，零量不伪造）；保留 48 根量柱与午休压缩，可切 5 分钟K线（K线模式仍保留均价线）。前收取选中日前一根**原始未复权**日K收盘（`prior_unadjusted_close`，仅标注「前收（未复权）」；明确涨跌幅相对它，除权日可能不同于官方参考价），有有效前收时以它为中心左右对称覆盖观察价（无固定 ±10% 限制）并画 0% 同轴虚线，左价格刻度/右有符号 % 刻度；无有效前收则省略基准与百分比刻度。紧凑头部显示末根/悬停的收盘、涨跌幅、均价、前收、量；图下提供前/后**可用交易日**按钮（边界禁用、上下图同步、不按自然日跳）。
- 5 分钟图 09:25 集合竞价：完整 48 根时优先只读读取 `assets.db` `auction_opening_prints`（未建库/不改资产库），miss 时有界调用 `TDX.get_opening_print`；按 `opening_prints.validate_record` 校验真实记录（trade_date/code/time=09:25:/price/lots>0/amount=price*lots*100/source/retrieved_at）并与原始日K开盘/高低交叉核对，冲突不绘假值；仅在独立 `position-chart-opening-print` 缓存目录保存验证通过的 positive record（跨请求复用，失败/缺失不写不永久缓存，独立于命名/账户缓存）。按原始日额/量与 48 根原始 5 分钟合计/加竞价合计对账（量容差 max(1股,日量*1e-6)，额容差 max(0.05元,日额*5e-8)）：`included` 则 09:30 画独立金色竞价量柱、首根 09:35 展示量/额拆出竞价、VWAP 以竞价种子+拆分首根+其余48根（09:35起=原始48根累计）；`excluded` 则首根保持原始、VWAP 竞价种子+全部48根；`unknown` 则首根不改、09:35起仍原始48根累计、09:30竞价均价仅独立点不连线，竞价柱标「竞价独立量，首根是否包含未确认」。无有效记录保持原 5 分钟图，来源明细显式不可用，不伪造。验证通过的竞价价用于 09:30 蓝线与均价起点（与首根5分开盘不同时来源明细说明）；新增 `opening_auction`（record/evidence/cross_check/price_sanity/overlap/display）、`display_first_bar` 与 `average.basis/auction_point/connected_from_auction`，原始 `bars` 不可变；竞价量柱支持悬停/键盘焦点显示真实 09:25 记录（绘制于09:30 的价/股/额）并计入量柱尺度。详见设计文档。
- 下方分时默认真实 1 分钟 OHLC（`TdxProvider.get_1min_kline_for_date`，SDK MIN_1 起始偏移有界定位/按原始日K日期估算+返回范围校正，最多6次/200k偏移、每次≤700单页；只接受完整 240 根 endpoint 网格 09:31–11:30/13:01–15:00 或精确 start-grid 整体+1归一，完整才写独立 `position-chart-1min` 缓存、读取再校验，失败不缓存/不伪造）；不可用时显式回退现有完整 5 分钟路径（48根 09:35–11:30/13:05–15:00），头部/来源明细标 `5分 · 分钟数据不可用`、模式按钮与坐标/覆盖/时间戳按实际分辨率显示；默认1min完整时不请求5min，两者均保留午休压缩/蓝线+金均价/量柱/对应分辨率K线/前收对称%/导航/骨架/锚点/布局稳定。下方0分时 x 区整高（价格线/量区/极小竞价柱）统一按竞价伪点 vs 真实bar竞争 hover，09:30显示真实竞价记录/交叉线在09:30，缺记录显示开盘价+`竞价量/额缺失`；桌面 09:31 可选、移动端有界放宽命中。弹层高度 `min(940px,calc(100dvh - 2rem))`，上方日K源码/几何/QFQ不变。
- 成交量单位：API/计算内部 KBar/序列化 `volume` 永久为**股**、amount 元、竞价 evidence `lots` 为**手**；VWAP/竞价重叠/回测/缓存/调整关系不变。界面展示层统一按 `shares/100` 换算为手并显式标 `手/万手/亿手`（1min/5min line+K、09:30 竞价柱/悬停、移动头部、坐标轴 `成交量(手)`），非整手保留小数手，原始股数/显示手数同时保留在 title/aria/来源审计与调整首根标签中（例 6000股→60手，8,793,000股→8.79万手）。TDX provider 文档仅澄清 KBar volume=股（`_turnover_pct` 实测），不全局重分类其他盘口字段。
- 弹层主视图上下紧邻日K与选定日分时双图（320–960px 响应式宽度生成真实像素几何，桌面 1440x900 / 1280x800 打开与点击 S 后两图及日期/模式头无需滚动同时可见；移动端 390x844 标签/标记可读），完整生命周期/选定日明细与技术来源口径收进图下折叠区；点击/悬停 B/S 在信息条展示该笔实际成交明细，不破坏蜡烛选日。
- 设计与调用流见 [账户单票 BS 图设计](../solutions/2026-12-30-account-position-bs-chart-design.md)；API 服务测试 `dragon_quant/tests/test_web_account_position_chart.py`，隔离浏览器验证脚本 `dragon_quant/tests/e2e/fixtures/account_bs_chart_ui_check.py`。
