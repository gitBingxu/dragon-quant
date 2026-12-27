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

- **命名历史行情缓存（CLI 显式 opt-in；Web 全量生成自动命名见下条）**：`review-account --market-cache NAME` 在本地优先、按需补采；`--market-cache-only` 必须同时给出 NAME，只读已有缓存、不触网/不写盘，遇到未知覆盖缺口明确报错（报错含 code/period/date 且不会被日K兜底或事后指标补算吞掉）。CLI 默认、Web 增量回测与 `buy`/`sell` 未指定该选项时保持原路径。独立 SQLite 文件位于 `$DQ_DATA_DIR/cache/account-market/<NAME>.sqlite3`（安全文件名字符，导入/`-h` 不创建目录，首次真实访问惰性初始化；可被现有清理命令删除，清理前先结束使用进程）。缓存只存账户不复权日K / 5 分钟K（`turnover-v2`、Asia/Shanghai、含 provider/market/instrument_kind/adjust/data_version 身份，`SH000001` 指数与裸 `000001` 严格区分），不消费 `stock_daily`、旧雪球或旧换手率数据。创建时固定 `anchor_date`（上证指数日历中最近完整收盘交易日，当日需过 15:05 门限），数据截断在该日 15:00；显式命名晚于截止日的 `--to`/取数明确报错，重新采集用新名称（Web 自动模式的 calendar 结束日收敛例外见下条）。日K 按固定 anchor 套原请求根数公式切片，响应首根 `pct/chg=0` 按旧窗口语义保留且不作为冲突；日K 命中按持久化冻结视图分档（identity+anchor 的请求根数上界 + 不可变首末边界/根数，不复制行情行）提供对应 N 根切片：短响应只在同等/更小已观测请求窗口内稳定复用，扩大请求按需补采并追加新档而不改变旧档视图，并发/新实例/warm/only 消费一致；响应末端未覆盖 anchor 的陈旧/截短尾部与不相交/成员变化响应被拒绝且不视为停牌（未验证边界外缺行保守报错，仅缓存模式报 `MarketCacheGapError`，补采模式报 `MarketCacheFetchError`）；`historical_events` 的当日/历史分类对命名缓存按 metadata `created_at` 的上海自然日固定（普通 `MarketData`/live 仍用 wall-clock）。5 分钟有界历史响应按上海交易日拆分完整 48 根入库，通过逐根数值/时间戳校验但不足 48 根的部分响应与未返回日记稳定 `observed_unavailable`（沿用既有日K兜底），已观测缺失不可被后续 `complete` 无声升级（冲突保留旧状态、记 `conflicts` 并指引新建名称），完整日不降级；非法数值/时间戳响应不作观测缺失，空响应/网络/解析失败重试后仍失败显式终止且不形成永久负缓存。同一名称保留已验证旧值；发现数值/成员/观测状态冲突、损坏或 schema 与契约版本不兼容时显式报错并指引新建缓存名。`run_meta.market_cache` 与 `--json` 回执记录 `name/cache_id/anchor_date`、`daily_hits/misses`、`intraday_hits/misses`、`tdx_daily_calls/tdx_intraday_calls`（逻辑 provider 历史请求次数，SDK 内部页数不计）、`coverage/missing` 计数、`input_digest`（实际消费行情与缺失状态摘要）及 `elapsed_ms`。仅缓存模式不保证用户策略代码或其它数据源自身 I/O，验收对象是账户 TDX 行情请求。
- **Web 自动命名行情缓存（`POST /api/account/runs` 的 `use_market_cache`）**：`/account`「生成回测记录」弹窗在策略选择/说明之后提供原生可访问 checkbox「使用个股 K 线缓存」（每次打开初始化为 `true`，提交中 `disabled`，提示优先使用本地日K/5分钟K、缺失时自动补采），并显式把当前布尔值经 `CreateAccountRunInput` / `POST /api/account/runs` 的 `use_market_cache` 传给后端。API 仅当该字段为 JSON `true` 时启用自动命名缓存；`false` 或省略保持当前普通 `MarketData` 路径，且不向注入调用方新增 kwargs（兼容旧调用者）；`null`/字符串/数字/数组/对象等非 bool 以 `ValueError` → 400 拒绝（`web_ui/backend/compat.py` 解析）；现有依赖闭包仍以 `use_worker=True` 调用服务，策略选择、跨站校验与单飞锁契约不变。服务层 `run_review_account(..., use_market_cache=True)` 复用同一 `CachedAccountMarket` 适配器与按需 Cache-Aside（优先命中本地日K/5分钟K，缺失时经 TDX 校验自动补采，不新增存储模型）；缓存名按统一 `infra.clock.now(SHANGHAI)` 生成 `webui-YYYYMMDD-preclose` 或 `webui-YYYYMMDD-postclose`（以 15:05 为门，与 anchor 收盘门禁共用实现），同自然日同阶段跨策略、日期范围、初始资金共用，跨自然日或 15:05 之后选择新名字，避免永远命中固定旧截止日；自动命名不使用也不复用用户 CLI 自定义名称，缓存文件按名称隔离。自动模式是唯一允许 `calendar` 把晚于已验证 `anchor_date` 的请求结束日收敛到 `anchor_date` 的场景（覆盖盘中当日、周末、节假日与将来结束日），落库按实际最后快照并保留 `run_meta.requested_date_to`/`run_meta.date_to_clamped` 与显示名改写；请求区间无交易日明确失败；其他 `daily`/`intraday` 严格 cutoff、固定 anchor、已观测缺失/冲突与冻结视图契约完全复用，显式 `--market-cache`/`--market-cache-only` 的截止日错误与零网络语义不弱化。`use_market_cache` 与显式 `market_cache`/`market_cache_only` 互斥（冲突明确报错）；严格错误经现有 API error 返回，不无声回退普通路径；`run_meta.market_cache` 复用现有统计。自动缓存仅覆盖「生成回测记录」全量入口，Web 增量回测保持既有行为，其历史 `run_meta.market_cache` 只对应首次全量生成；取消勾选退回普通 `MarketData`（原有按日期 `DataCache` 行为）。
- 候选池优先读**盘后复盘快照**（`prep_snapshots`，`prep` 命令产出）；快照消费仅对 `source=="v2"` 生效。`version=0.8`：直接取 `review_candidates` 中 `eligibility=="eligible" ∧ position_pct>0`，不叠加旧 `min_score`/旧身份/旧 verdict；有效决策的空池不回落 legacy。`version<=0.7` 历史快照仍按旧规则：`prep_verdict_filter_enabled=True` 时 `verdict=ignore` 出池；推荐集（strong/light）为空/快照缺失/读取异常/无资格时回退旧逻辑（0.8 的空池不回落）——取之前 **5** 个真实交易日的**全部真龙**并集（`assets.db.dragons` 镜像经 `candidate_loader("v2")`；`--source v1` 例外读 `dragons_v1`），共享层过滤否决/低于50分，按 code 去重保留综合分更高者。回退池**不再应用 ignore 过滤**，P 按快照 verdict 如实标注（ignore→False、无该 code→Unknown），输出 `fallback_reason`。回测额外加载区间前交易日，首日可开仓。**研究基线声明**：`candidate_lookback_days` 默认 3→5 是策略默认参数变更，历史 run 与本基线**不可直接比较**；复现旧基线请显式 `candidate_lookback_days=3`（prep 命中路径不受该参数影响）。

- Asia/Shanghai 时序与四类买点判定（开盘回踩 MA5、首根 5 分钟 K 突破确认、分歧买龙、龙回头）的阈值与窗口见 [策略规则 §8](../../dragon_quant/review_account/strategy/STRATEGY.md)。硬性约束：**不允许用未来信号倒选**；日K兜底日不触发首根 5 分钟 K 突破确认。

- 择优（P/A 三值）与竞价排序/否决开关由 `priority.rank_key` 单一实现、`TradingEngine` 与 `SignalEngine` 共用，语义与默认值见 [策略规则 §7](../../dragon_quant/review_account/strategy/STRATEGY.md)。产品层契约：`buy` 保持 buy-all（排序只影响 pending 顺序）；`buy` / `review-account` 共用排序，输出 `ranking_mode` 与 `fallback_reason`，被否决但本可买入的标的在 `details` 带 `vetoed_signal`。

- 信号待下一可执行事件成交，实时需更晚的新鲜报价；封死涨跌停不假定成交，跳空不能补填止损或成本线。T+1不卖当日仓，但跟踪买入后峰值；同一根K的高点不能反向激活该根K内的保护。

- 卖出为 10 条 `SellRule` 责任链（顺序即优先级、命中短路），规则清单、默认开关与 `sell_rule_toggles` 语义见 [策略规则 §1/§2](../../dragon_quant/review_account/strategy/STRATEGY.md)。硬性时序：15:00 只估值与更新峰值，不以最终收盘价补成交。

- **首日止损 `first_day_stop`（D3 首日浮亏减半，默认关）**：半仓减仓、灾难线优先整清、`took_profit_half` 单一半仓腿、`first_day_risk_distance_pct()` 风险距离口径见 [策略规则 §1.1](../../dragon_quant/review_account/strategy/STRATEGY.md)。**运维契约：开启后 T+1 必须至少运行一次 `sell`**（`buy` 不评估卖出），否则首日窗口静默错过。

- 当天卖出后不买入；不因下午卖出而取消早上交易。默认每日最多买一次，仓位基线仍使用可用现金；共享配置可开启单票25%/风险1%、MA5距离/趋势、ATR移动止盈实验，未验证参数不自动推广。
- `--config` JSON 原样传给共享 StrategyConfig；滑点0.2%、佣金0.03%、卖出印花税0.05%、每笔最低佣金5元。`evaluation.compare_strategies` 按60/20/20时间划分、最少交易数与双倍滑点验证，不自动换默认参数。

- 择时与仓位/组合风控/`entry_veto`/龙回头由共享 `StrategyConfig` 字段驱动，字段与默认值见 [策略规则 §3/§4](../../dragon_quant/review_account/strategy/STRATEGY.md)。**基线声明**：`dragon_comeback_enabled` 默认开启（显式 `false` 可复现旧基线），默认开启后历史回测结果不可直接与旧基线比较；其余改造 default-off，未验证参数不自动推广。

- **行情来源与缓存隔离（雪球退役后）**：`MarketData` 的日 K 与 5 分钟 K 全部由 **TDX**（`TdxProvider`，`tmdx`/`easy_tdx`，无 Cookie）提供（`review-account` / `buy` / `sell` 的注入 seam 取 `services.providers.tdx`）；日 K 与 5 分钟 K 一律按**不复权**（`fq_type="normal"` → `Adjust.NONE`）拉取，指数（`SH000001` 交易日历）恒不复权。缓存键含**实际 provider 身份 + 复权 + 周期**（`kline:day:tdx:normal:<code>:<days>`、`kline:5min:tdx:normal:<code>`）：旧雪球缓存**既不复用、也不删除/迁移**（价格口径与时间戳语义不同，命中即为错数据）。5 分钟 K 必须凑齐当日 **48 根已完成 bar**（`09:35…11:30`、`13:05…15:00`）才走严格盘中撮合，且只消费 ≤ as-of 的已完成 bar（无前视）；5 分钟历史请求按目标日距当前日期动态计算，普通时点回溯与命名缓存共用 12,000 根安全上限（约 250 个交易日，2026-12-27 实测可返回；旧命名缓存中既有观测缺失需换新名称补采）。TDX 的 5 分钟历史深度**有限且随服务端变化**，**不构成固定覆盖承诺**（单标的短样本观察不能外推为普遍保障）。超出深度时 provider 诚实返回空（不用近期 bar 重贴时间戳），沿用既有 `DataCoverageError` → `data_quality=daily_fallback` 降级与 `data_degraded` / `fallback_days` 指标如实暴露，不伪造成交。**显式市场前缀与日历日**：`/api/account/benchmark?code=` 尊重显式 `SH`/`SZ`/`BJ` 前缀（如 `SH000300` / `SH000905` 按沪市指数解析、恒不复权；`SH000001` 仍映射 `999999`，裸 `000001` 仍是深市个股），基准曲线的交易日按 **Asia/Shanghai** 反解日 K 时间戳（日 K 为当日 00:00 上海时间）。**换手率口径**：个股 K 线 `turnover% = vol(股) / |float_shares(万股)| / 100`，逐 bar 用该行自身 `float_shares`（实测 MAC 偶发负号＝字段标记，取幅值；不做最新股本替代/前向填充；缺失/零/非有限分母或非法成交量保持既有未知 `0.0`）；指数与板块无公司股本，换手率恒 `0`。TDX 账户缓存键带口径版本 `turnover-v2`（`kline:day:tdx:normal:turnover-v2:…` / `kline:5min:tdx:normal:turnover-v2:…`）：旧零换手 TDX 缓存不再命中（离线也不复用），也不迁移/删除；非 TDX provider 的键契约不变。历史已落盘的 `stock_daily` 资产（旧批量日 K 口径把百分数放大 100 倍）与由此派生的研究/回测结果**不会随本次修复回写**，需要时另做定向重算。

- 数据分级：历史交易日按 code 三态判定——完整 48 根 5 分钟 K → 严格盘中撮合；无分时但当日日K有效 → 整日**日K兜底**（开盘价买、当日 OHLC 判卖，分时相关规则自然跳过）；当日日K缺行或 `volume` / `amount` 双零且无分时 → **停牌**（不进 `rows`、不评估买卖、按最近可得收盘价估值）。剔除停牌后再判整日兜底；分时可用但当日日K缺行记 `daily_unavailable`（不建行、不静默消失）。日K无历史/预热不足/无效 OHLC 仍报 `DataCoverageError`，不持久化部分结果；当日（盘中与收盘后）不做停牌分类，保持旧契约硬报错。兜底成交价保守近似，结果标 `data_quality`（`strict_5min` / `mixed` / `daily_fallback`）、`fallback_days`、`suspended_days` / `suspended_codes` / `suspended_days_count` / `unavailable_days` / `data_degraded`；停牌候选仍在 `details` 带 `reason_code=suspended`。行情按日期/周期/不复权口径隔离缓存；`SH000001` 用于交易日历，个股 `000001` 仍是平安银行。状态机与回测↔实盘一致性见 [策略规则 §5](../../dragon_quant/review_account/strategy/STRATEGY.md)。

- `/account` 生成/删除和历史批次查询保持不变；API可传 `strategy_params`，快照增量补 `positions_json` 存全部持仓（查询返回 `positions`），旧数据仍可读取；已平仓表保持原语义。完整规则见 `review_account/strategy/STRATEGY.md`。
- **回测落库完整性（全量 / 增量共用，硬约束）**：每条 `review_account_runs` 行的 `date_to` 必须等于该 run 最后一条快照的 `trade_date`。全量回测的请求结束日若为「当日 15:05 前 / 非交易日 / 休市日」，`MarketData.calendar` 不含该日，落库时收敛到实际最后快照日，原始请求日写入 `run_meta.requested_date_to`，并置 `run_meta.date_to_clamped=true`（历史交易日数据缺失同样收敛，后续增量会补齐该日；默认名 `起点 ~ 终点` 同步改写为真实终点）；增量路径仍以 `_assert_snapshot_end` 严格拒绝不一致。`_persist_result` 在写库前二次断言该不变量，不一致抛中文域错误「回测快照终点（X）与结束日期（Y）不一致，拒绝落库」。run 行与 snapshots / trades / positions / events 在**同一 SQLite 事务**内提交，任一子表失败整体回滚，不留下空 run（否则增量会以「基准记录快照与结束日期不一致」拒绝续算）。
- **增量回测（`POST /api/account/runs/incremental`）**：请求 `{"run_id": N}`，从基准 run 的最后收盘快照恢复 `cash` / `positions` / 峰值 / 连亏，在**原有 `TradingEngine` 与买卖成交规则**上续算基准 `date_to` 之后、`infra.clock` 15:05 口径下最近已收盘交易日之间的交易日，并把新快照 / 交割单 / 持仓 / 事件**原地追加到同一条 run**（不新建记录；单事务提交，失败整体回滚）。成功后 201 `{data, run_id}`，`run_id` 即基准 run：`date_from` 与 `display_name` 不变，`date_to` 推进到增量终点，`final_equity` 为新最后快照权益，`total_return = final_equity / initial_cash - 1`（整条 run 口径），`max_drawdown` 取全部快照最小值，`trade_count` 为基准 + 本段，`win_rate` 按全部已平仓行重算，`run_meta.incremental_segments` 记录每段 `{date_from, date_to}` 并合并 data_quality / 回退 / 停牌等字段。首条新快照必须晚于既有最后快照，否则 400「增量快照与既有快照日期重叠，拒绝追加」。基准必须是 `source=="v2"`，否则 400「仅支持对 v2 回测记录做增量」；其余域错误一律 400 中文文案（快照缺失/不一致/旧数据缺持仓明细/策略快照缺失/初始资金无效/无新增交易日「基准记录已覆盖最近已收盘交易日（YYYY-MM-DD），无新增数据」/落库前行情未覆盖解析终点「增量日历与行情快照不一致（终点 X，最后快照 Y），请重试」，这些场景不写入任何子表），基准不存在 404，生成与增量共用单飞锁（并发 409）。峰值 = 基准快照权益最大值与 `drawdown` 反推峰值的较大者。**已知限制**：基准期盘中峰值未落库，`streak_delevel_enabled` / `drawdown_delevel_pct` 默认关时无影响；旧版独立增量 run（`base_equity` 非空、名称带「· 增量」）保留可读，但再次增量会 400「旧版增量记录不支持继续增量，请在对应的全量记录上操作」，新版本不再产生该类记录。
- **`review_account_runs.base_equity`**：可空列（幂等 ALTER 迁移）。2026-11-06 之前的旧版增量 run 写入基准最后快照 `total_equity`；新版本增量改为原地追加，不再写该列（全量与追加后的 run 均为 NULL）。`/api/account/runs` 行继续返回该键（旧 run 为 null），`/api/account/benchmark` 的指数等效权益起点为 `base_equity or initial_cash`，旧数据逐位不变。
- `/account` 前端：`PageHeader` 在「生成回测记录」后提供「增量回测」按钮（问号提示内嵌在按钮内、逐字「在当前回测记录与操盘策略的基础上对增量数据执行回测」），成功后自动选中新记录，失败在独立 `actionError` 条展示；按钮无选中记录或运行中禁用。
- **清仓后窗口指标**：回测结束后由 `service.run_review_account` 调用 `simulator.annotate_post_exit`（**不在 `AccountSimulator.run()` 内**，回测核心保持纯 as-of），对每条已平仓记录按 code 取一次日K计算 `post_exit_max_return` / `post_exit_max_drawdown` / `post_exit_window_days`，失败逐条降级为 NULL/0、不中断回测。窗口为清仓日**之后**的 5 根有效日K（停牌占位行不计入、不足按实际、无 bar 为 NULL/0 天），允许越出 `date_to`（事后评估）；最高盈利 =（窗口最高−卖出）/卖出×100，最大回撤 = min(0,（窗口最低−卖出）/卖出×100)。旧 run 不回溯，三列为 NULL。
- **买点统计**：`evaluation.entry_reason_stats(positions, initial_cash)` 按 `BUY_SIGNAL_CODES` 四类（开盘回踩MA5/弱转强/分歧买龙/龙回头，0 笔也输出）+ 未知 code + 合计行，输出笔数/盈利笔数/胜率/平均每笔收益/累计贡献；胜率与 `_result()["win_rate"]` 同源（`realized_return > 0`）。累计贡献为近似值 `Σ(realized_return/100×entry_price×qty)/initial_cash×100`（忽略买入佣金）。`GET /api/account/positions` 返回 `{"data": [...], "stats": {...}}`（只增键），旧 run 也可实时聚合。
- `/account` 前端：`AccountStats` 之后新增「买点统计」卡片；「单票收益汇总」新增「清仓5日内最高盈利」「清仓5日内最大回撤」两列（NULL 显示 `—`，窗口不足 5 根标注实际天数，表头提示可能含回测区间外数据）。

## 共享账户分析（2026-12-27）

- 行情质量提示由账户摘要与共享分析统一生成：`strict_5min` 为正常行情质量，`mixed` 提示部分交易日使用日 K 兜底（记录有有效 `fallback_days` / `total_days` 时给天数及占统计天数比例），`daily_fallback` 明示日 K 近似撮合。这两种兜底质量均令 `meta.data_quality=degraded`；损坏与截断等独立告警仍生效。
- 新增只读用例 `research account --run-id N --view analysis [--compare-run-id M] [--benchmark-source local|tdx] [--json]` 与 Web `GET /api/research/account-analysis`（参数 `run_id` / `compare_run_id` / `benchmark_source`，可选 `include_raw=false` 省略大数组供前端局部刷新），返回同一 `research_v1` envelope；实现位于 `dragon_quant/research/account_analysis.py`（纯函数+组装）与 `review_account/research_reads.py::account_bundle`（单只读连接 `BEGIN` 事务内读取 run/snapshots/trades/positions/events，避免同 ID 增量并发造成跨表混版本；超上限截断显式 `ledger_truncated`）。
- CLI/API 默认 `benchmark_source=local` 不构造 provider、不触网；当前无本地可信上证指数资产，明确返回 `available=false / reason=local_index_source_unavailable`，不猜数据也不建新表。Web 无 URL 参数默认 TDX（核心主事务固定 `local` 先呈现，再显式 `benchmark_source=tdx` 补充真实指数基准；显式 `?benchmark_source=local` 深链离线），来源写入 URL 并在跨 run/浏览器前进后退保持一致；慢/失败 TDX 不阻塞核心内容，compact 补充仅在 `data_version` 与当前主分析完全一致时合并 `benchmark` 字段，不混合新旧 `groups`/`summary`/索引，失败不冒充其他来源。
- 显式 `tdx` 经既有 `TdxProvider` 无复权指数请求读取**实际收盘**：历史批次使用 `get_kline_history(end_date=实际最后快照日, days=覆盖真实快照日距)` 并消费显式 `status`（不退回仅最近 N 根的 `get_kline`），只接受有限正数 close，不造日期、不向前填充缺日；coverage 列实际/缺失日期与 `provider_status`/`invalid_close_count`，缺首/尾真实收盘时 `benchmark.available=false` 且 `comparison.available=false`、不输出差值。
- 输出复用既有 TS camelCase 形状供前端直接消费，`analysis_version=account_analysis_v1` 并带事务内 `data_version`：`summary`（复用 `evaluation.metrics_from_rows`）、`monthlyReturns`、`drawdownEpisode`、`benchmark.{source,available,reason,coverage,points,comparison,same_start,same_start_display}`、`contribution.{highlights,ranking,reconciliation,contributionBasis,periodComplete,unknownRows}`、`groups.{buy,sell,hold,stock}`、`groupDrilldowns`（按维度:key 给出原始持仓索引与服务器配对交割索引/ambiguous/reason）、`diagnosis.topNegativeBuyGroup`、`comparison`（可选批次比较）及原始 `snapshots/trades/positions/events` 证据。`include_raw=false` 省略原始证据数组、引用下标的 `groupDrilldowns` 与 `summary.ledger_rows`，并标记 `meta.include_raw=false`。字段单位在 `units` 以真实路径声明（`summary.total_return` 等为 percent，`benchmark.comparison.diffPctPoints` 为 percentage_point，`groups.<buy|sell|hold|stock>[]` 分维度，`1.0=1%`、金额元、夏普年化 252 日无风险 0 不可算 null）；缺失/损坏/截断显式降级到 `meta.data_quality`（不仅 warning），损坏 JSON 标 `corrupt_json_fields`，截断时不输出精确归因排名。
- 历史对比只有在区间、实际快照日期覆盖、期初状态（继承仓是否已知/一致）、冻结 `strategy_ref` 版本、费用假设与行情质量可核实同口径时才 `comparable=true` 并给差值；任一账本截断或关键字段损坏时禁止声称同口径并保留并列与原因；`differences` 除格式化 `current/other/difference` 外提供可机读 `currentValue/otherValue/differenceValue/valueUnit/differenceUnit`（不可比 `differenceValue=null`）。`compare_run_id` 与 `run_id` 相同按输入校验拒绝。既有 `research experiments list/show` 只读报告、账户 `summary/positions` 旧端点与历史数据读回契约保持不变（前端 `/account` 已改用共享分析接口，仍保留旧 HTTP 契约）。

## 实盘辅助交易（buy / sell）

```bash
python -m dragon_quant buy --date 20260907 --at 10:00
python -m dragon_quant buy --json        # 完整 JSON（details[].checks 含四类买点诊断）
python -m dragon_quant sell --date 20260908 --at 14:55
python -m dragon_quant buy --force      # 非交易时段强制跑当日回放（09:30 前仍拒绝）
python -m dragon_quant sell --force
```
`buy/sell` 底层与 `review-account` 完全复用同一 `review_account` 策略与成交函数（`evaluate_buy`/`evaluate_sell`/`fill_price`/`fee`/`apply_sell_fill`/`track_peak` 等），只做信号记账、**不维护真实账户**：只要候选池标的触发买点就记一条买入（buy-all，不再择优取第一只）；`sell` 从 `buy_sell_signals` 筛出「买入日之前且 as-of 未平仓」的信号，回放当日行情判定卖出。策略调参只需改 `review_account` + 回测，`buy/sell` 自动跟随。`buy` 与 `review-account` 共用 P/A 三值排序与否决；输出 `ranking_mode`（`auction`/`auction_unverified`/`prep_only`/`legacy`）、`fallback_reason`，被否决但本可买入的标的在 `details` 中带 `vetoed_signal`。

- **`--live`（2026-12-24）**：`buy --live` / `sell --live` 调用与 `sim-trade` 共用的只读实时决策服务（`review_account/live_trade/live_engine.py`），按当日已确认 1 分钟 K（5 分钟规则等价聚合，尾盘规则保留 14:55）输出实时意图计划（数量/仓位/策略归属/决策时间/原因/数据质量），不发送委托、不修改 `buy_sell_signals`/持仓/委托/成交/账本；可只读券商资金与持仓，配置不可用则显式降级。live 模式拒绝 `--date`/`--at`/`--force`/`--source v1`，传统回放与 golden 不变。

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

## 自动模拟交易（sim-trade · 掘金仿真 gm SDK）

核对 BS 策略与仿真交易行为时，先读 [BS 账户回测与掘金仿真交易核查](../../dragon_quant/review_account/BS_SIM_TRADE.md)，其中记录了基线版本、可复现的差异、SDK 证据和验收清单。

```bash
python -m dragon_quant sim-trade config set --account-id ID --token-stdin --strategy-id SID --endpoint HOST:7001
python -m dragon_quant sim-trade config show [--json]
python -m dragon_quant sim-trade check --json             # 只读登录+身份/原始字段校验；不下单不写账本
python -m dragon_quant sim-trade start [--workspace ...] [--strategy ...] [--config ...] [--poll-seconds ...] --json
python -m dragon_quant sim-trade status [--account-id ID] --json
python -m dragon_quant sim-trade logs [--account-id ID] [--run-id RUN] [--date YYYY-MM-DD] [--level error] [--event NAME] [--order-id N] [--tail N] [--follow] [--json]
python -m dragon_quant sim-trade stop [--account-id ID] --json
python -m dragon_quant sim-trade run --once --dry-run   # 真正隔离：不连券商/不发单/不写信号·委托·成交·账本
python -m dragon_quant sim-trade run --once              # 单次 tick，与常驻共用同一策略/时段门禁
python -m dragon_quant sim-trade run [--poll-seconds 60] # 分钟槽位调度；15:00 最终刷新后退出
python -m dragon_quant sim-trade recover --order-id N --broker-order-id BID
python -m dragon_quant sim-trade recover --order-id N --confirm-not-sent --note "..."
python -m dragon_quant buy --live --json                 # 独立只读实时意图计划（不发单/不写状态）
python -m dragon_quant sell --live --json
```

- **生命周期控制（2026-12-25）**：`sim-trade start/status/stop/check/logs` 按**账户作用域**运行，状态文件 `<DQ_DATA_DIR>/sim_trade/lifecycle/<sha256(account)[:24]>.json`、停止标记同目录 `.stop.json`、控制锁同目录 `.lock`、每次运行专属租约锁同目录 `.lease-<run_id>.lock`，日志 `logs/<key>-<run_id>.log`；POSIX 目录 0700 / 文件 0600。记录仅含非敏感字段、`nonce_hash`（不含 token）、有效本地策略 ID/参数指纹与 `startup_deadline_at`；`run_id` 随机生成，子进程经隐藏 worker 入口（`python -m dragon_quant.sim_trade.worker`）启动，先只读预检再取得运行专属租约并校验 run_id+nonce/当前记录/deadline 后才登记 PID；真实身份同时由账户交易锁（原有 `locks/sim_trade_<safe>.lock`）、运行专属租约、进程存活、run_id 与握手共同验证；启动参数/环境不携带 token。凭证始终只从既有配置/环境（`DQ_JIMENG_*`）读取，worker 启动时复核生效配置与冻结配置（含账户/策略/终端/sidecar）一致；若凭证值出现在 strategy_params/selection/sidecar_cmd 等冻结数据中，在写记录/启动前拒绝且错误不包含凭证值；日志/异常/NDJSON 输出按已知 token 值及常见 token 字段脱敏。POSIX 使用 `start_new_session` 脱离会话；Windows 实现使用 `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP|CREATE_NO_WINDOW` 与 `msvcrt` 锁分支，本期仅在 POSIX 实测，Windows 未实测。
- **start/status/stop 语义**：`start` 校验有效配置/时间（15:00 后拒绝）、冻结非秘密账户/策略/终端/参数/策略选择与本地策略 ID/参数指纹；在生命周期控制锁下先确认记录非活跃且账户交易锁/旧运行租约确定空闲才备份/清理/预留，并在同一控制锁内完成短 Popen+PID 持久化（期间无外部网络），持有/未知锁直接拒绝覆盖与新开；仅当子进程取得账户交易锁与专属租约、登录并读取正确账户（身份、仿真授权与原始账户快照校验通过）且未被停止/替代/过期时才标 `running`/`process_ready=true`；父命令等待有界握手后返回，子进程独立存活；重复 start：同一策略且有效参数（显式/默认/选择参数归一）一致且掘金策略 ID/终端/sidecar 配置一致的就绪 running 幂等成功；策略/参数不同返回 `strategy_mismatch=true`，掘金策略 ID/终端/配置不同返回 `config_mismatch=true`，user 策略源码/冻结快照变化返回 `source_mismatch=true`、无法核验冻结引用返回 `source_unverified=true`（均 `ok=false`、明确旧实例仍运行旧版本且不自动替换、不新开进程；只读复用既有快照摘要/校验，不为 status/check 创建快照或导入用户代码），`starting/stopping/timed_out` 返回未就绪（不报 running、不新开进程），启动失败/超时可追溯；超时写取消标记使旧子进程不得稍后就绪交易。foreground 非 dry-run 常驻 run 也持专属租约并登记，存在活跃 managed 预留/停止控制异常时拒绝覆盖。`status` 纯只读、不 mkdir、不构造 provider/broker，默认只解析 `account_id`（保留 env>file 优先与安全权限检查，不校验/输出 token 值，也不要求完整配置），显式 `--account-id` 绕过配置解析；有效状态含 `unconfigured/starting/running/stopping/stopped/completed/failed/stale/unmanaged/unverified`，并给出 `process_ready`（进程/身份/仿真就绪）与 `business_status`/`tradable`/`buy_allowed`/`sell_allowed`、有效本地策略 ID、参数指纹、掘金策略 ID、`business.market_calendar/market/prep/reconciliation` 及 `business.warnings`（缺失前提、隔夜持仓、在途委托、异常）；业务状态按实际时段（盘前/午休/14:57 后/收盘）、账户门禁、**本轮实际买卖评估读取的行情证据**（开盘/5 分钟/卖出、unavailable/stale/未评估/空池/部分失败汇总，不依赖声明的就绪布尔）计算；正常空池不误报行情源故障，部分失败展示失败标的且不阻断其他有行情持仓的保护性卖出；盘前/午休/14:57 后/终态/全阻断/无有效行情证据时顶层与嵌套买卖权限及 warnings/market 一致为 false，未知不冒充就绪；`stale` 覆盖进程退出/被杀/锁或租约缺失/启动预留过期/状态损坏，`unmanaged` 表示账户锁被未登记进程占用，`unverified` 表示无记录且账户锁状态无法确认（此时 stop 仍未核验）；不将过期日志当活跃证据，仅返回有限脱敏 `log_tail`。`stop` 校验当前记录后写仅匹配该 `run_id` 的协作停止标记并展示 `pending_stop`；等待期间目标记录缺失/被替换、控制锁/锁/租约状态未知、无 PID 或 PID 重用/仍存活、标记损坏/属于其他运行等均不返回成功；陈旧清理需控制锁成功、目标记录仍有精确 `run_id`、账户锁与目标租约均确定空闲且最终复核通过，且只删除属于该目标的停止标记。仅 `ok=true && verified_stopped=true`（目标终态且账户锁+专属租约均释放）报成功，否则返回 `pending/state=stopping` 与可操作错误；可重复调用；不误停其他账户/无关进程，从不按 PID 发信号。
- **停止门禁与资源**：`run`（含常驻前台非 dry-run 运行同样登记生命周期并持专属租约）在启动、等待（生产睡眠分段）、每轮开始、前置启动/完成、发单预检与真正 `broker.order_volume` 前观察停止标记，且记录缺失/损坏/身份或 nonce 不匹配/状态非法/停止标记损坏或不可读/处理器异常/租约丢失时**失败关闭**视为需停止；发现停止后不再产生新决策/新委托（未发委托记 `skipped(stop_requested)`），已有在途 RPC 完成后退出并释放 sidecar/账本资源；不撤销已有委托、不清仓、不改账本/持仓状态，已发送委托可能仍成交。账户交易锁覆盖终态清理（prep 后台关闭、broker/sidecar 关闭、resolver 关闭）与生命周期终态发布，资源关闭后才发布终态并在锁释放前释放租约；终态写入失败或目标记录被新运行替换时不覆盖新记录且摘要 `ok=false`。用户停机仅在真实交易日且券商账户身份与仿真授权确认通过时做最佳-effort 账户视图刷新，不执行收盘 `mark_close_unresolved`、不把盘中停机当收盘；`--once`/`--dry-run` 维持既有语义且不纳管。`check`（可选 `--workspace/--strategy/--config`）在账户锁内只读登录，校验资金账户身份、仿真授权与持仓/委托/成交原始字段（复用 ledger 原始校验，不调用 refresh 写库、不发单），策略身份按当前有效选择/参数计算（不得用历史运行记录或内建默认冒充）；仿真证据必须绑定有效配置账户且只读一次并复用同一次校验结果；本地确认授权与 SDK 证据分别公开，详见 2026-12-27 账户优先启动与显式仿真账户确认；锁忙返回 `busy` 并提示状态，结果脱敏且可含资金与计数；无新依赖/新表。父进程异常退出留下的陈旧记录按真实锁/租约/进程/deadline 判定为 `stale`，不破坏实际运行锁或在途委托。
- **可观测性（sim-trade 事件日志与 health）**：受管/前台/非 dry-run `once` 运行在既有生命周期之外旁路写脱敏结构化 JSONL：`<DQ_DATA_DIR>/sim_trade/lifecycle/logs/<sha256(account)[:24]>-<YYYYMMDD>-<run_id>.events.jsonl`（`schema=1`、`kind=control/intent/fact/applied`、字段白名单+按值脱敏，不写账户明文/token/配置/raw/堆栈；单行≤4KiB、单文件 4MiB 轮转保留当前+`.1`；本账户 30 天过期事件仅在确认非当前运行、租约空闲时清理，不碰旧 `.log`）。有界队列单写者使 `emit` 非阻塞/不抛，写失败/丢弃/轮转/清理计数写入记录 `observability`；`fill.applied`/恢复成功仅在账本事务 commit 后消费返回值记录。旧 `.log`/`status.log_tail`/既有 JSON/NDJSON 契约保留。`sim-trade status` 新增只读 `health`（阶段/进度/最近成功/错误恢复/阻断原因/时钟/日志异常，旧记录 `legacy_unknown`），**不改变既有业务权限字段语义**；诊断异常仅通过 `health.permissions_stale` 与提示展示；`health` 同时给出运行时长、`last_cycle_duration_ms`、本轮去重非 skipped 委托/commit 后已应用 fill/成交量（唯一计数）与原视图 `inflight`（缺数据为 null，已知 0 与缺失区分），及账户/行情/对账结论。主循环在阶段边界有界发布进展（发单临界点不阻塞、发布失败不改控制状态），单轮失败以 error 级 `error.runtime` 记录且健康降级、连续≥3轮或对账未解决为异常、活跃期超过 180s 无进展为 `stalled`，行情异常/策略报错不作成功或恢复；`logs` 为 T0 只读查询（按账户 key+日期+run 隔离、`--level/--event/--order-id(local_order_id 精确)/--tail/--follow/--json`），拒绝符号链接/父目录链/穿越/跨账户并校验/投影事件归属，损坏/截断/轮转安全处理，follow 保留 cursor/半行并在无文件时绑定当前活跃 run 等待（有界超时/终态宽限/Ctrl-C），不 mkdir/不写/不清理/不构造 provider/broker，日志不驱动重试或门禁（实现见 `sim_trade/observability.py` 与 `sim_trade/main.py/lifecycle.py`）。
- **配置**：`<DQ_DATA_DIR>/secrets/sim_trade.json`（POSIX 0600；`account_id`/`token`/`strategy_id`/`endpoint`/`sidecar_cmd`）；优先级 CLI flag > 环境变量（`DQ_JIMENG_*`）> 配置文件 > 默认；`config show` 只显 token 掩码（末 4 位）；`config clear` 只删配置文件、不动数据库；`config` 动作不构造 provider；`import`/`-h` 不创建目录或文件（B1）。`config set/run/recover` 拒绝 `--token` argv（凭证不进 shell history/回执）；token 只经 `--token-stdin`（TTY 用 getpass 无回显）或交互无回显输入，读后不输出；`status/check/start` 展示生效账户与来源，worker 启动时复核生效配置与冻结配置一致。
- **sidecar 接入**：掘金 gm SDK 3.0.194 仅运行在独立 sidecar 子进程（JSON Lines stdin/stdout，主进程不 import gm），经 Windows 掘金终端 `HOST:7001` 连接。登录/查询/下单错误码稳定（`sdk_missing`/`login_failed`/`timeout`/`sidecar_exit`/`transport` 等）；token 只经 stdin login 传入，不进 argv/日志/DB。`order_volume` 可携带本地稳定 `cl_ord_id`（`dq` + 哈希），并兼容不支持该参数的 gm 版本回退调用。sidecar 必须声明 `simulation_evidence_v1`/`trading_dates_v1` 能力，确认绑定生效时还须声明 `configured_simulation_account_v1`；缺少所需能力返回 `sidecar_outdated` 并提示按 `docker/jimeng-sidecar/Dockerfile` 重建；登录返回结构化 `simulation_evidence`；可信 SDK 渠道证据与显式本地确认绑定的校验规则见 2026-12-27 账户优先启动与显式仿真账户确认。sidecar 自身在 `order_volume` 前再次复核授权及资金账户。真实 gm 3.0.194 Python SDK 无公开接口将 `channel_id` 唯一映射到可信 `AccountChannel.Type`，如实返回未验证证据。
- **共享实时决策服务**：`review_account/live_trade/live_engine.py` 是 `buy/sell --live` 与 `sim-trade` 的唯一决策实现（纯读无副作用）：`build_live_config` 默认与回测 `StrategyConfig`/`builtin:bs_optimized` 逐位一致（竞价/因子排序默认关闭，显式策略参数或 builtin 选择参数覆盖优先，不改变历史路径）；买入复用冻结 strategy runtime / `evaluate_buy` / `buy_quantity` / `planned_buy_quantity` / `rank_key` / `risk_governor`；每轮先评估全部合格候选再按共享 `rank_key` 只选最优（不因候选顺序/剩余仓位提前截断，也不在本轮失败后自动补买次优）；卖出复用冻结持仓 runtime / `evaluate_sell` / `sell_quantity`。`--live` 拒绝 `--date`/`--at`/`--force`/`--source v1`，只读账本与可选只读券商快照，输出意图（`code/side/leg/qty/ref_price/position_pct/strategy_id/decision_ts/reason_code/reason_text/data_quality/status`）及 `difference_reasons`（资金/预留约束、保护性卖出等）；绝不发送委托或写信号/持仓状态。
- **行情与策略时点**：实时只消费**当日已确认 1 分钟 K**（显式当日、严格前缀连续、OHLCV/量额校验、禁止跨日/缺根/未完成 bar；TDX 适配层仅过滤同日之前的历史 bar，未来日期/畸形当日数据仍拒绝）；5 分钟确认型规则由完整 1 分钟 K 等价聚合为 5 分钟 K（`09:35` 首根、`10:00` 分歧窗口等）仅作为 `intraday_bars` 供确认规则使用；价格触发规则（止损/移动止盈/保本等）始终使用当前 1 分钟 bar 的 high/low/close/observed_at，尾盘 `late_only` 规则保留在 `14:55`（延迟数据可到 `14:56` 用已确认 14:55 特征评估，参考价/观察时间取当前新鲜分钟），同一 14:55 特征只消费一次（`late_eval_ts`）。峰值先用前一观察值评估当前分钟，再用当前已完成分钟更新（且分钟起始不得早于实际成交时间，禁止同根/买入前行情前视）；`14:57–15:00` 仅继续捕获持仓/T+1 已确认高点且不发市价单，15:00 最终刷新/审计。T+1 由账本 `entry_date` 与券商可卖双重约束。行情缺失/无效标 `unavailable` 并跳过该标的，不阻断其他持仓卖出；不使用全天日K兜底。
- **前置与调度**：交易日历确认（行情日历或 sidecar `get_trading_dates`，假期判断必须有可信窗口前后有效交易日期佐证，单边/空/无效日期一律待确认；盘前未确认只等待 `trading_day_unconfirmed`、已确认非交易日拒绝且未确认/非交易日禁止下单）；真实交易日 `09:25` 起仅按需执行公共用例 `auction.run_auction`（仅竞价排序/否决开启）与 `factor.service.build`（仅因子排序开启），BS 默认两者关闭时不再被无关前置阻断，但启用增强或必需行情/候选池缺失仍保护并阻断买入；输出记录竞价/因子实际结果、空池与降级。前置在后台 worker 中运行并在子步骤间协作取消（关闭时有界 join，取消后不写成功/会话/存储），失败有界重试并明确阻止新买入，**卖出仍每分钟独立评估**（即使无候选/前置失败；买入被对账/前置阻断时保护性卖出保留并在 `difference_reasons` 标注）。`--once` 在有效买入窗口内若前置失败/未完成，摘要 `incomplete` 明示且 CLI 非零退出；合法空池/无信号不算失败；策略错误、流资金拦截、候选/上下文不可用同样进入 `incomplete`/`errors`。`09:25–09:30` 生成 `planned` 开盘买入计划；`09:30` 后必须用新鲜已完成数据重新校验报价时效/窗口/资金再发单；`09:30–09:35` 持续确认开盘买点，5 分钟窗口内持续确认 5 分钟买点（含分歧确认窗口），关闭后不补单；冷启动/晚启动/重启不重放陈旧开盘信号。市价单仅允许 `09:30–11:30`、`13:00–14:57`（边界不发新单），`14:57` 后禁发，`15:00` 只做最终刷新/对账/摘要。每次发送前重新读取实际时钟校验窗口/报价时效/账户/仿真授权/在途状态；循环按绝对分钟槽位调度，不因耗时漂移或补发陈旧槽位。
- **因子/竞价口径**：live 默认与回测一致关闭 `auction_ranking_enabled` 与 `factor_ranking_enabled`（显式策略参数/builtin 选择参数覆盖优先；`auction_veto_enabled` 既有可选否决语义不变）；关闭时前置不读取/不阻断对应增强，启用后仍按原门禁保护；因子读取按候选自身 `trade_date` 且只保留 `available_at <= 决策时刻` 的 PIT 值；模型快照/必需因子/覆盖率缺失显式降级并禁止伪造分数，自定义策略必要因子缺失不产生信号。
- **真实账户账本（按账户隔离）**：券商原始资金/持仓/委托/成交记录在关联或入账前按原始字段严格校验（账户身份、仿真授权、`gm_symbol(code)==symbol`、精确整数数量、显式 `available`/`available_now`（不猜测 T+1 可卖）、状态/成交量/费用/时间一致；畸形/矛盾/同 `exec_id` 内容冲突持久隔离，不静默应用/清告警；账户身份或仿真授权未通过时不写委托/成交/账本/峰值，不执行启动恢复或收盘状态标记）；`sim_trade_ledger_positions` 由券商已确认成交（`sim_trade_fills.account_id + exec_id` 幂等、`applied` 事务内应用）驱动，记录实际数量/成本（含实际佣金）/开仓时间戳/峰值/半仓腿/冻结 `strategy_ref` 与策略归属；拒绝、跳过、空返回、部分成交只按实际成交量更新，未成交不记虚假持仓，半仓部分成交不假定剩余已卖。`sim_trade_account_state` 按账户保存 `trade_date`/`realized_today`/`sold_today`/`consecutive_losses`/`peak_equity`；`risk_governor`、`max_daily_buys`、`max_positions`、`sold_today` 与 `rank_key` 直接复用。`buys_today`/重复保护按当日**有真实成交（含终态部分成交）或在途**的买入委托按委托 ID 去重，零成交撤单/过期释放，重启/重复回报不重复计数。券商 `available`/`nav`/持仓为执行约束，买入按实际可分配可用资金（扣在途买单保留与 1% 缓冲）与 NAV 用共享 `buy_quantity` 计算，委托发单前再校验。旧 `buy_sell_signals` 保持原语义、sim-trade 不再写入；旧 `sim_trade_*` 行迁移为 `account_id=''` 保留可读，不猜测归属。
- **委托状态机与去重**：`pending→accepted→partial→filled/cancelled/rejected/expired`，本地预检未发 `skipped`，传输异常/空返回/无 ID `unknown`；终态不倒退、成交按 `exec_id` 幂等、状态与账本可跨重启重建。同一 `(account_id, trade_date, decision_ts, code, side)` 幂等；同账户同 code/side 在途、`unknown` 或已有真实成交（含部成后 cancelled/expired）跨分钟/跨日禁止重复发单；零成交 cancelled/expired 释放当日买入额度与重复保护；`unknown` 不自动撤单/重试。启动时把滞留 `pending`：未写 `submitted_at` 标 `skipped(recovered_before_submit)`，已尝试提交无回执标 `unknown(recovered_unconfirmed_submit)`，均落 `sim_trade_recovery_audit`。
- **对账与门禁**：账本持仓 vs 券商持仓逐 code 对账；只有 `accepted/partial` 委托的剩余未成交量可作为在途解释（`filled` 不屏蔽差异），未解释差异（外部/未归属持仓、账本缺券商持仓、数量不符）、`unknown` 委托、账户身份不符、仿真授权未通过/实盘与旧库未归属未终态委托均进入 `unresolved` 并阻断**新增买入**（身份/仿真/券商不可用同时 `block_all`）；已明确归属且券商可卖的持仓保护性卖出仍可执行（数量受券商 `available` 限制，终态剩余按新鲜评估重算且半仓腿不重复）。所有差异与诊断输出可执行提示，不虚构策略归属。
- **恢复**：`sim-trade recover` 统一使用**原始券商快照契约**（不在入口预规范化委托），`--order-id N --broker-order-id BID` 仅在只读券商快照精确命中唯一委托 ID，且账户/代码/方向/数量/时间（同日且不早于本地提交超过 2 分钟容忍）一致时关联并更新真实状态/成交量；`--confirm-not-sent` 必须提供已验证账户、查询交易日等于委托交易日的只读券商快照（查询失败或跨日空查询不能证明未发单）、人工 `--note`，并排除已知客户端 ID 与同代码/方向/数量/时段潜在委托/成交后才把 `pending/unknown` 标 `cancelled` 并审计；`accepted/partial` 永不允许。禁止按代码/方向模糊匹配或自动猜测；存在歧义/不匹配一律拒绝。对未归属外部持仓需在券商端核对/处理后再重新对账，不自动归因。
- **收盘摘要**：`15:00–15:06` 有界多次最终刷新券商资金/持仓/委托/成交（未终态可跨刷新转为终态；截止仍未终态标记 `closed_unresolved` 并保持在途保护/可恢复、不解冻），从数据库重读最终委托状态统计，输出 `order_status_counts`、`reconciliation`、`unresolved`/`closed_unresolved`、`incomplete`、`diagnostics/errors`，存在未解决项/前置未完成则 `ok=false` 且 CLI 非零；`--json` 每周期 NDJSON 最后一行 `{"type":"summary",...}`，`--once --json` 输出单对象。dry-run 使用隔离内存账户与只读行情缓存（无文件落盘），不写任何信号/委托/成交/账本；涉及用户策略冻结快照等副作用显式拒绝/限制；未执行 auction/factor 构建时在 `degraded` 明示只读输入限制，不伪造。

## 账户侧与信号表契约

| 表 | 用途 | 关键点 |
|----|------|--------|
| `review_account_runs` | 账户级 review 批次 | 保存 UI 记录名称、策略参数、区间、初始资金、最终权益、收益率、最大回撤 |
| `review_account_snapshots` | 账户每日快照 | 保存现金、市值、总权益、收益曲线、当前持仓 |
| `review_account_trades` | 账户交割单 | 每笔买卖含 `reason_code` / `reason_text` / `signal_json` |
| `review_account_positions` | 已平仓持仓 | 保存买入/卖出价、退出原因、持有天数、实现收益；`post_exit_max_return` / `post_exit_max_drawdown` / `post_exit_window_days` 为清仓后 5 个交易日的窗口指标（事后评估，不参与交易决策；窗口可越出回测区间；旧记录三列为 NULL，不回溯重算） |
| `review_account_events` | 账户决策时间线 | 保存买入、卖出、持仓和空仓原因，供 UI 解释每日决策 |
| `buy_sell_signals` | 实盘辅助买卖信号 | buy 记录买入、sell 按规则平仓；未平仓 code 唯一（部分唯一索引 `idx_buy_sell_open`），含最高浮盈/价、`qty`（买入日冻结）、半仓腿（`half_exit_date/price/qty/reason_*/signal_json`）、平仓原因与持有天数 |
| `sim_trade_orders` | sim-trade 决策→委托映射 | 账户作用域唯一键 `(account_id, trade_date, decision_ts, code, side)`；`leg`（buy/half_sell/sell）、`symbol`、`qty/ref_price`、`reason_code/reason_text/strategy_id/strategy_ref_json`、`status`（pending/accepted/partial/filled/cancelled/rejected/expired/unknown/skipped）、`local_skip_reason`、`cl_ord_id/client_order_id/broker_order_id`、`submitted_at`、`filled_qty/filled_vwap/commission`、`reject_reason`、`raw_json`；旧库无 `account_id` 行迁移为 `''` 保留可读 |
| `sim_trade_fills` | sim-trade 券商成交回报 | `(account_id, exec_id)` 唯一去重；`order_id` 指向 `sim_trade_orders.id`；`exec_type==15` 成交；`price/volume/amount/commission/executed_at/applied/raw_json` |
| `sim_trade_ledger_positions` | 真实成交驱动的账户持仓账本 | `account_id` 作用域；实际 `qty/entry_price/cost（含实际佣金）/entry_date/entry_ts/highest_price/highest_return/took_profit_half/half_exit_*/strategy_ref_json/strategy_id/opened_order_id/status/realized_pnl` |
| `sim_trade_account_state` | 账户风险/日状态 | 每 `account_id`：`trade_date/realized_today/sold_today/consecutive_losses/peak_equity` |
| `sim_trade_recovery_audit` | 委托恢复审计 | `account_id/order_id/action/detail_json/created_at` |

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

## 2026-12-25 并发治理

- 旧 `buy`/`sell`/`run_cycle` 共用 `signal_ledger:global` 锁，从读状态到最终信号写入全程持有（`--live` 只读计划不加锁）；超时默认 10s，CLI `--json` 输出 `error_type=lock_busy` + 脱敏 `lock` 字段并退出非零。
- `sim-trade` 账户级运行/控制锁保留；`config set/clear` 用 `config:global`（5s）覆盖读取→合并→原子替换/清除；`prepare_live_inputs` 后台前置等待可协作取消、不把 exit 0 当成功，竞价/因子证据失效会重新核验；保护性卖出与 status/stop 独立。BS 参数/账户身份门禁/凭证不变。

## 2026-12-25 主验收增量返修（F1/F2/F3）

- `prepare_live_inputs` 竞价证据严格核验确切 `batch_id`、`request_key`、`mode=collect` 与当前快照摘要；无证据、二次读取失败、损坏、重算成功、被后续 `--force` 新成功替代均阻断依赖项买入并给 `degraded` 原因。因子构建期间/后再核验一次；无需 factor 的返回同样校验。
- 持久化 `sim_trade_day_prep` 与运行中 `session.prep` 复用改为 `wait=False` 即时共享锁核验：绑定确切批次/快照/请求及全部已产出依赖因子的行数（不是保留某一行即放行）；被 force/重算/pull 等失效后清空会话前置并允许重新准备（主循环不等待长锁、不作网络获取），健康持仓保护性卖出/status/stop 独立；默认关闭竞价增强路径不引入强制校验。

## 2026-12-25 增量修正 W1

- 回归固化了四进程场景：两条同根 `auction`（一条持锁采集、一条等待）与两账户 `sim-trade start`；停第一个账户成功时持锁采集仍在运行，另一账户等待；放行后仅一次采集、一个成功批次，无任何订单，两账户均 `verified_stopped`。持久化 `day_prep` 与运行中 `session.prep` 在 force/重算/恢复后失效拒用，默认关闭增强不强制校验。

## 2026-12-27 账户优先启动与显式仿真账户确认（sim-trade）

- **信任策略与证据/授权分离**：可信 SDK 渠道证据（`gm_account_channel` + `Type_Simulate` 且渠道 ID 非空）仍是唯一能证明仿真类型的证据；真实 gm 3.0.194 仅返回已知未验证结构（`reason=sdk_no_trusted_channel_type_api`），不得伪造渠道类型证据。新增本地显式确认绑定作为**操作者授权**：仅当有效配置的（`account_id`、`strategy_id`、`endpoint`）与本地持久化的已确认三元组精确匹配、且 broker 自有 getter/宿主显式 seam 校验通过时，才允许已知 SDK 限制结构继续；实盘矛盾、错账号、缺失/畸形/未知原因、空 ID 或 env/CLI 覆盖导致生效三元组不匹配一律 fail-closed。`check`/状态公开结果区分 `simulation_evidence.verified`（SDK 证据，已知限制下仍为 `false`）与 `simulation_authorized`/`simulation_authorization=confirmed_config`/`trust_basis=confirmed_config_with_known_sdk_limitation`；不伪造 `gm_account_channel`/`Type_Simulate`。
- **配置绑定**：`sim-trade config set --confirm-simulation-account` 只确认当前配置完整三元组（不新增叶子命令、无需重新输入已有 token），绑定写入同一受 `config` 锁保护的原子合并文件（POSIX 0600，不存 token/秘密）；任一绑定字段变更若未在同次写入显式确认则原子清除绑定，token/其他字段变更不破坏仍匹配的绑定；`config show`（人读/JSON）暴露 `simulation_account_confirmed`/`simulation_authorization`/`simulation_binding` 但不泄露凭据。配置优先级仍为 CLI > env > file；生效值与绑定不一致时 `load_config` 直接视为未确认，旧配置/旧运行记录缺省未确认；生命周期 `start_run`/`begin_foreground`/worker 冻结授权身份并在重复启动/worker 复核不匹配时失败关闭（`authorization_mismatch`/`simulation_authorization`）。
- **sidecar 独立门禁与兼容**：sidecar 新增能力 `configured_simulation_account_v1`，主机仅在绑定生效时要求该能力（旧镜像/旧 sidecar 报 `sidecar_outdated`，提示重建 `docker/jimeng-sidecar/Dockerfile` 并更新 `sidecar_cmd`），未启用绑定且真实正 SDK 证据的旧调用保持兼容。sidecar 对 login 私有 JSON 的绑定做精确三元组与格式校验，拒绝重复 login 更改账户/策略/终端/绑定（`login_conflict`）；未确认仍允许只读查询但 `order_volume` 拒绝（`simulation_unverified`），确认绑定也仅接受已知 SDK 限制结构并要求登录返回资金账户与登录输入/绑定一致；每次发单前独立复核当前 `get_cash` 资金账户及绑定（`simulation_account_mismatch`/`broker_error`），一次提交不重试/不投机发送。
- **严格原始容器与启动顺序**：`JimengSidecarBroker` 与 sidecar 不再把缺失/畸形容器 coerce 为空列表/字典；`snapshot.py` 统一四类只读查询与严格校验（资金须为 dict、精确账户 ID、有限 available/nav；positions/orders/execution_reports 必须为 list 且逐项走既有账本校验器，合法空列表保留、畸形/RPC 失败 fail-closed 并给稳定诊断码）。真实 `run`/`--once`/受管 worker 在本地配置/时间、账户锁、生命周期所有权/停止门禁之后，先连接一次并完成仿真授权、账户身份与原始快照校验，之后才解析策略运行时、查询交易日历/行情、启动前置或写账本；失败不触网（不查日历/行情）、不加载/冻结用户策略、不写账本、不 ready、不发单，并释放 broker/resolver/prep/锁/生命周期租约；已确认非交易日在只读账户校验后才判定。启动校验快照仅在 60s 时效内用于首次账本同步，超时或时间异常重新严格查询；每笔发单前仍会重新刷新账户并复核证据/身份/资金，`check` 保持只读不写账本，dry-run 完全不连接 broker。
- **迁移/验收**：现有部署需重建含新 sidecar 源码的镜像并更新 `sidecar_cmd`；已有配置文件升级后仍为未确认，需核对 `config show --json` 的生效三元组后显式执行一次 `config set --confirm-simulation-account`（无需重输 token）再跑只读 `check`。真实终端连接与部署由 main 执行；离线验收见 `dragon_quant/tests/test_sim_trade_readiness.py` 及 [方案](../solutions/2026-12-27-sim-trade-readiness.md)。
