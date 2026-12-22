# BS 策略迭代：账户回测行情缓存方案

状态：阶段 3.5 终审通过 · 2026-12-21

## 1. 场景与验收目标

BS 策略需要在相同或相近的历史区间反复执行 `review-account`。买卖点、参数、仓位、候选范围可能改变，但已获取的历史行情可以共同使用。缓存应覆盖个股不复权日 K、5 分钟 K 以及上证指数交易日历，跨 CLI 进程和自然日共享。

| KR | 验收结果 |
|---|---|
| KR1 跨实验复用 | 同一缓存名称、行情覆盖不变、退出后指标所需数据已齐时，换配置或重启进程再回测，TDX 行情请求数为 0；隔自然日仍成立。 |
| KR2 冷启动降量 | 每次成功的日 K 请求保存可用历史区间；每次 5 分钟历史请求保存响应中所有已收盘且通过校验的交易日。用覆盖多个交易日的 fixture 验证，每只股票同一所需 5 分钟区间只有一次逻辑历史查询。扩大区间、出现新候选时按实际缺口补采。 |
| KR3 数据可信 | 保持不复权、上海时区、turnover-v2、48 根完整性和现行时点切片。相同输入及数据截止日下，冷/热/仅缓存的成交、持仓、净值、费用、数据质量及事后指标一致。 |
| KR4 可观测 | 回执和 run_meta 记录缓存名称、截止日、命中/未命中、日 K/5 分钟 TDX 调用数、缺失/降级原因及实际消费行情摘要；能比较冷、热回测耗时。 |
| KR5 失败可控 | 仅缓存模式中未知覆盖缺口明确终止，已有观测的分时缺失可沿用既有日 K 兜底；网络/解析失败不可成为长期负缓存，损坏数据不得视为命中。普通回测和实盘入口行为兼容。 |

范围限定为账户历史行情。策略、候选池、prep/auction/factor 快照、交易结果和现有资产库不纳入该缓存；若研究需要完整实验复现，策略及候选等输入仍需独立冻结。

## 2. 现状与证据

- `review_account/data.py::MarketData.daily` 的 key 带 `days`，磁盘又按查询当天存放。`days=max(260, 当前自然日-start+90)`；相同股票不同日期可能反复获取高度重叠的日 K。`AccountSimulator.run` 仍逐日调用 `historical_events`，虽然后者已有 `daily_start` 参数。
- `MarketData.intraday` 已按 `(code, day)` 持久化完整历史分时，但 `infra/provider/tdx.py::get_5min_kline_for` 为定位目标日会回溯一整段历史（现有 `_MAX_5MIN_BARS=4800`），只向调用方返回目标附近窗口，账户又仅保存目标日。重复回溯会下载大量重叠 K 线。已持久化当天分时有效时可直接复用；缓存缺失或不完整则可能重复触网。
- `TdxProvider.get_kline` 和 `get_5min_kline_for` 当前把异常和空结果统一表现为 `[]`。因此现有信息不能确认空结果是停牌、历史深度不足还是临时故障。
- 本机默认 `cache/provider` 只读统计（2026-12-21）：`turnover-v2` 账户日 K 509 份，38,493,437 bytes，全部落在同一个查询日期；5 分钟 K 963 份，13,271,223 bytes，覆盖 84 个不同目标日期。未测量实际 TDX 调用次数或耗时。
- `stock_daily` 是 prep 等业务消费的资产，已知历史存在旧换手率口径、价格口径未知及分时覆盖缺失问题。`research/local_account_market.py` 也是仅日 K 的实验适配器，不能直接替代严格盘中撮合的行情来源。

## 3. 方案选择

| 选项 | 优点 | 局限 |
|---|---|---|
| 延长 DataCache 响应缓存有效期 | 改动最小，复用已有 JSON | `days` 与请求日期仍造成重复；跨区间查询、覆盖记录及并发更新复杂。 |
| 每次研究预下载整个候选池，导出静态数据包 | 可直接离线计算，容易冻结输入 | 候选或持仓并集会随策略变化，必须提前猜测完整标的集合；无用下载多，增量补充困难。 |
| **命名的本地历史行情缓存（推荐）** | 首次按需下载，按标的和实际交易时点存储；重复实验共享、缺口可补、价格与数据截止日可追踪 | 需要新增覆盖记录及数据适配器。 |

推荐使用 Python 标准库 SQLite（独立缓存文件），因为需要范围查询、去重、按日原子写入，以及独立命令间共享。初期无需 Redis、云同步、额外三方依赖或批量预下载全市场。

## 4. 面向 BS 研究的使用方式

提议新增可选 `review-account --market-cache NAME`，为同一轮 BS 实验指定行情缓存，例如 `bs-december`。同名缓存第一次使用时自动建立，此后任意参数、策略版本和历史子区间使用同一份市场数据。提议 `--market-cache-only` 必须与名称一起传入，禁止账户行情层联网补采。所有选项位于回测请求层，不进入 StrategyConfig。

```bash
# 首轮基线：缺什么补什么，已有数据优先读盘
dragon-quant review-account --from 20260622 --to 20261218 \
  --market-cache bs-december --config baseline.json

# 第二轮：策略参数改变，行情继续复用
dragon-quant review-account --from 20260622 --to 20261218 \
  --market-cache bs-december --config experiment.json

# 批量对照：未知数据缺口报错，行情不触网
dragon-quant review-account --from 20260622 --to 20261218 \
  --market-cache bs-december --market-cache-only --config experiment.json
```

缓存建立时固定 `anchor_date`（上证指数日历中最近一个已完整收盘的交易日，当前日需达到既有 15:05 门限），整体数据截断在该交易日 15:00。日 K 的历史请求长度仍按原公式计算，以固定 anchor 取代变化的运行日期；读取历史时返回相应的最近 N 根，而非将任意更长历史直接交给策略。首次建立缓存、日历/预热以及清仓后 5 根有效日 K 指标均使用该截止日。同日历截止、同一原始数据时对照既有回测；与未来某日重新联网的回测可能不同，run_meta 必须标出研究行情截止日。

回测区间可向前扩展或在截止日之前改变；请求晚于截止日时明确报错并说明原因。要纳入新交易日或重新获取被供应商修订的数据，使用新缓存名称建立新一轮对照。首版命名缓存彼此独立，复制数据的成本由不同实验组承担；同一轮 BS 参数迭代始终使用同一名称。缓存通过现有 `DQ_DATA_DIR` 定位，后续可使用环境变量作为便捷默认值，首版以显式 CLI 选项为准。

## 5. 架构与存储

```mermaid
flowchart TD
    C[review-account CLI / Python service] --> S[AccountSimulator]
    S --> M[历史行情适配器 CachedAccountMarket]
    M --> L[进程内行情缓存]
    L -->|未命中| D[(命名 SQLite 缓存)]
    D -->|覆盖缺口，允许联网| P[TDX 历史行情查询]
    P --> V[校验、按交易日拆分]
    V -->|原子写入数据与覆盖记录| D
    D --> R[所需日期及 as-of 切片]
    L -->|命中| R
    R --> E[既有 historical_events / TradingEngine]
    D -->|仅缓存且未知缺口| F[明确报错]
```

**Adapter（适配器）+ Cache-Aside（旁路缓存）**。`CachedAccountMarket` 实现已有 `MarketData` 的 `daily/calendar/intraday/try_intraday` 契约，利用 `AccountSimulator(data=...)` 注入点接入。策略依然消费同一 `KBar`、`MarketEvent`；适配器根据请求范围先查本地，未命中才调用 TDX，然后将完整有效结果写入。`AccountMarketStore` 负责存储，取数细节归 TDX provider；校验复用 `market.validate_bars`、`_warmup_rows` 等既有约束。

建议文件归属：

| 文件/模块 | 责任 |
|---|---|
| `dragon_quant/review_account/cached_market.py`（新） | 固定截止日、缓存旁路、覆盖判断、行情适配和统计。 |
| `dragon_quant/review_account/market_cache_store.py`（新） | SQLite schema、事务、查询与内容校验；复用现有路径常量。 |
| `dragon_quant/infra/provider/tdx.py` | 提取现有真实历史取数部分，新增供账户缓存消费的完整响应与明确状态接口，原公开方法维持签名及兼容语义。 |
| `dragon_quant/review_account/service.py`、`cli.py`、`commands/review_account.py` | 显式模式选择，装配 `AccountSimulator(data=...)`，run_meta 和 JSON 回执统计。 |
| `docs/agent/trading.md`、`README.md` | 落地时同步入口与缓存语义说明。 |

存储路径 `$DQ_DATA_DIR/cache/account-market/<NAME>.sqlite3`（采用项目的 `CACHE_DIR` 默认解析；名称只允许安全文件名字符）。这是可重建缓存，会被现有缓存清理命令清理；清理前主动结束使用该缓存的回测进程。数据库懒初始化，`import`、`-h`、`-v` 不创建文件。

简要 schema（字段和索引为实现契约，具体 SQL 由实现阶段完善）：

- `metadata`：`schema_version`、`anchor_date`、创建时间、行情契约版本、缓存名称及唯一 ID。已存在名称与不兼容版本冲突时报错并指引新建，不能混用。
- `bars`：`provider, market, instrument_kind, code, period, adjust, data_version, timestamp_ms` 组成主键，同一根行情只存一次；保存完整 KBar 字段 (`open/high/low/close/volume/amount/pct/chg/turnover/price_basis`)。明确上海时区及 TDX 转换契约，`turnover-v2` 为现行数据口径。市场与品种必须与 provider 所解析身份一致，区分 `SH000001` 和裸 `000001`。
- `daily_coverage`：标的身份、抓取时间、实际返回的开始/结束日期、请求范围或根数、响应根数、经验证的覆盖边界。只凭首尾日期不能证明全部数据有效；不能将历史起点之前、近期尾部未验证的空白直接判为停牌。
- `intraday_coverage`：标的身份、交易日、观测时间、状态、根数、来源请求范围、缺失原因。48 根完整且有效 → `complete`；成功响应中的目标日部分或未返回 → `observed_unavailable`，记录 `partial` 或 `not_returned` 原因及实际范围。完全空响应且故障未排除、解析失败、传输错误保持未完成，不创建永久缺失记录。

分时以完整日作为最小可用单元；`bars` 与覆盖记录同一个事务写入。日 K 可一次保存跨度内有效原始 bar 并匹配覆盖记录；同一命名缓存的已验证内容保持稳定，后续只增补缺口，发现已有行值冲突时保留旧值、记录冲突并要求新建缓存进行刷新。覆盖记录不得把冲突或不连续区间合并成虚假完整历史。`pct/chg` 受响应首根缺少前收影响，必须保留来源并在切出与旧查询等价的窗口时按既有边界语义处理；用跨窗口逐字段对照验证，避免大窗口转出来的首根值被误认为同值或冲突。仅缓存读取采用只读数据库连接，未知缺口不写入磁盘。

## 6. 缺口补采与质量门禁

1. 日 K：固定截止日与请求起点计算所需 N 根，先查磁盘实际覆盖及有效预热历史。未满足时通过 TDX 取足够长的近期历史，再按截止日截断并保存有效前缀。SDK 暂无在本路径使用的精确历史缺口查询接口，因此允许重取重叠范围，不能承诺只传输缺失根数。请求量考虑抓取日到截止日的间隔；确认覆盖不了时明确报错。停牌判断仅在已验证的历史查询覆盖内按原规则进行，预热不足沿用既有错误。
2. 5 分钟 K：首次某标的缺分时时，按当前回测所需最早交易日估算整个区间需要的根数及窗口余量，复用 TDX 已有有界请求策略（当前上限 4800 根）；保留完整响应，转换一次，然后按上海交易日拆分。逐日通过 `validate_bars` 的 48 根时间及 OHLC/量额校验才持久化完整数据；过滤截止日后的行情及未完成当日。后续日期只从覆盖表和本地读，若成功响应的历史深度未触及请求的旧日，记录该请求范围的观测缺失，避免对每一天反复发送同一历史范围请求。该状态代表本次数据源观测，不能证明证券停牌或数据历史上不存在。
3. 成功响应中明确观测到的分时不可用日期在同名缓存内稳定复用，允许 `historical_events` 沿现有规则完成日 K 兜底；其状态会计入实际消费摘要。若 TDX 网关异常、空结果原因不明或解析异常，适配器显式报告未完成，可在下一次 `reuse` 重试。单次回测同一失败请求有限重试；仍失败终止，避免把网络状态当成策略效果。`--market-cache-only` 的未知覆盖缺口使用独立异常（不能被 `try_intraday` 对 `DataCoverageError` 的兜底捕获），已知观测缺失则返回既有 None。CLI 报告缺口的 code、period、date。
4. 预热数据、日历读取和事后指标共用上述存储。`historical_events` / `build_row` 继续按 T-1 历史和 `until` 切片；`annotate_post_exit` 保留事后统计语义且受固定截止日约束。仅缓存模式下事后指标的未知缓存缺口同样需要明确报告，不能被补算函数现有广泛捕获静默吞掉。由于候选范围受其他本地资产和持仓变化影响，按实际访问补采，新增候选或更早区间可能产生请求。
5. 原生 provider 调用路径仍可复用旧响应缓存。新缓存首版只考虑可信、口径明确的旧 `turnover-v2` 缓存作为可选导入来源：5 分钟 K 必须逐日重验；日 K 必须核对请求日、时间、实际边界及已完成交易日的覆盖证明，无法证明时重新补采。旧雪球、换手率版本不明、prep 的 `stock_daily` 不导入。导入采用显式工具或实现阶段可审计的惰性步骤，不清除原文件。

并发：SQLite WAL、busy_timeout、读写分连接和短事务；请求网络在事务之外。首次建立元数据原子确定截止日，并发补同一标的可使用单标的锁，进锁后重新查覆盖。首版若跨进程遇到重复冷下载可接受，请求完成后的唯一键、原子事务和冲突记录必须保证数据完整，避免持有 SQLite 写锁等待网络。进程内只缓存校验后的只读视图，返回策略消费的副本或隔离对象，避免策略意外改动原始行情。命名缓存写入异常要显式报错；普通模式保留现有路径作为回退。

## 7. 验证与交付

| 验收项 | 验证方式（实施后执行） |
|---|---|
| KR1 | 可计数 fake TDX，多进程/不同模拟日期运行同范围与不同参数，热缓存和仅缓存都断言无 provider 行情调用。 |
| KR2 | 一次返回多日 5 分钟数据，与未优化路径比较请求数；更早区间、新 code 增量补采，重复相交区间命中。验证日 K 请求变化时不会重复存同一根。 |
| KR3 | 固定收盘日期与同一份 provider fixture，对照旧路径及冷/热/only 路径的逐字段行情（含首根 pct/chg）、交易明细、快照、费用、data_quality、post_exit 指标；同样用历史深度不足、停牌、不同市场同编号、未收盘、旧换手率文件验证边界。 |
| KR4 | 检查 `--json` 与 `run_meta` 的 `market_cache` 对象，包括 `name/id/anchor_date`、`daily_hits/misses`、`intraday_hits/misses`、`tdx_daily_calls/tdx_intraday_calls`、覆盖和缺失计数、`input_digest`（规范化实际消费行情和缺失状态的摘要）、耗时。计数为逻辑 provider 查询次数，SDK 内部页数另计或标未知。 |
| KR5 | 模拟临时异常后恢复、部分分时、缓存损坏、读写竞态、only 未知缺口（包括事后指标）、版本与复权不符。普通账户回测、buy/sell 和旧注入接口回归检查。 |

实现工作包：先完成 provider 完整历史响应与 SQLite 存储契约，再接适配器及 `review-account` CLI/service；最后校验全链路结果一致性和实际请求量。保留现有注入接口并使未指定 `--market-cache` 默认走旧路径，先在 BS 研究显式试用。

建议验证命令（测试文件名以实现结果为准）：`.venv/bin/python -m pytest dragon_quant/tests/test_account_market_cache.py dragon_quant/tests/test_review_account.py dragon_quant/tests/test_account_turnover_flow.py -q`；TDX provider 相关测试、CLI E2E golden/覆盖以及惰性初始化检查按实际变更补充。再在隔离 `DQ_DATA_DIR`、固定相同候选数据和区间开展冷/热/only 三轮实际试跑，记录请求数及耗时，不提前承诺加速倍数。

本方案经用户确认，实施阶段需提供实际验收证据；性能与数据覆盖以实测为准。

## 8. 阶段 3 实现落地记录
- 实际文件与接口：新增 `review_account/market_cache_store.py`（SQLite schema/事务/只读连接/冲突与损坏校验）与 `review_account/cached_market.py`（Adapter+Cache-Aside，`CachedAccountMarket`）；`infra/provider/tdx.py` 提取共享取数 `_fetch_raw_records`，新增 `get_kline_history` / `get_5min_history` 返回 `HistoricalFetchResult(status=ok|empty|error, bars, requested_count, ...)` 与 `instrument_identity`，旧 `get_kline` / `get_5min_kline_for` 签名与 `[]` 兜底语义保持；`service.py`/`commands/review_account.py`/`cli.py` 接入 `--market-cache NAME` 与 `--market-cache-only`，统计写入 `run_meta.market_cache` 与 `--json` 回执；`simulator.annotate_post_exit` 显式重抛 `MarketCacheError`；`commands/__init__.py` 仅缓存模式不构造 provider；`tests/e2e/coverage-map.json` 同步 parser flags。
- 行为细节：硬窗口外请求报 `MarketCacheCutoffError`（仅周末请求在周五 anchor 后可被既有日历排除，工作日超界报错）；仅缓存读取用 SQLite `mode=ro`，缺失缓存不创建目录/文件；仅实现旧 provider 接口的注入走兼容回退（逐日请求，不据此断言其它交易日缺失）。

### 8.1 阶段 3 返修后的覆盖/稳定性契约（main 单次验收）
- **日历截短**：`CachedAccountMarket.calendar` 只允许日期转换异常，不再把 `DataCoverageError`（`ValueError` 子类）吞掉；历史起点超过 10 天与普通 `MarketData.calendar` 一样拒绝，不静默截短回测。
- **日K 覆盖规则与冻结视图（schema_version=3）**：`daily_coverage` 记录实际调用方请求窗口 `requested_days`、逻辑请求根数 `requested_count`、响应根数、已存储根数及验证过的首尾日期；`history_exhausted` 仅表示本次响应是否短于逻辑请求根数，不再解释为供应商历史耗尽，也不再跨响应永久 OR。新增 `daily_views` 表按 identity+anchor 持久化已验证请求窗口分档：每档保存请求根数上界 `requested_upper = max(请求根数, 当时已验证全量根数)` 与该次不可变视图边界（首/末时间戳、根数、首/末日），不复制行情行；命中按最小满足上界的档位读取该档边界内的 bars 并切出对应 N 根，旧档位不随后续补采改变。短响应可在同等/更小已观测请求窗口内稳定复用（兼容真实新股/长度不足，预热 20 根门禁照旧），更大请求必须再向 provider 补采并追加新档；响应末端未覆盖 anchor 的陈旧/截短响应被拒绝（不写入、不改旧视图）。并发补采按 SQLite 写事务串行发布：若请求窗口已被已发布视图覆盖则不再追加冲突档位，消费既有胜者视图；同窗口并发不同响应由先发布视图固定，较小窗口返回必须与该已发布视图一致；视图行与行情行读取同一只读事务校验边界/根数。请求日超出本次实际冻结视图首末边界（history 传入）的缺行不再判为停牌。
- **日K 增量合并**：已有历史时只允许带重叠证据的扩展（重叠区间日期成员一致、核心字段无冲突，新行只能位于旧窗口首/尾之外）；不相交响应、重叠区间新增旧窗口内部缺行（原停牌日）或旧行消失均写 `conflicts` 并保留旧值/旧视图，要求新建名称刷新；既有首根 `pct/chg=0` 边界语义按选定冻结视图切片规范化。
- **CLI 空名称**：`--market-cache ""` 按显式传入（`is not None`）处理，统一走 `validate_cache_name` 拒绝并返回用法错误码 2，不调用回测、不构造/请求 TDX；缺失 `--market-cache` 仍保持普通路径，`--market-cache-only` 缺失名称错误不变。
- **停牌分类边界**：`historical_events` 将本次实际交给策略的冻结视图切片传给 `verify_daily_missing`，仅在该实际视图 `[first_date, last_date]` 内（或存在当日有效停牌/占位行）沿用停牌分类；边界外未验证缺口保守报错（仅缓存模式 `MarketCacheGapError` 带 code/period/date，补采模式 `MarketCacheFetchError`），不捏造新股/停牌数据，也不因物理库后续向前补采把旧边界外缺行改判停牌。事后指标同样通过 `daily` 使用实际选定冻结视图，在验证末端内使用已取得的有效日K（截止日截断允许少于 5 根），末端未验证则显式报错。
- **分时观测稳定**：`observed_unavailable` 一旦观测即冻结；后续响应若返回该日完整数据视为冲突（保留旧状态、写 `conflicts`、抛 `MarketCacheConflictError` 提示新建名称），不无声升级；已有 `complete` 日不降级。只有逐根通过 `bar_is_valid`（OHLC/量额/换手率等全字段有限性）且时间戳属于当日合法 5 分钟槽、但不足 48 根的响应才记 `partial`；非法数值/时间戳整体按 fetch 错误重试且不落永久状态。`validate_bars` 复用同一 `bar_is_valid` 校验。
- **跨自然日分类固定**：命名缓存通过 `CachedAccountMarket.historical_day`（`data.py` 最小注入 seam）按 metadata `created_at` 的上海自然日固定“当日/历史”分类，创建当日与次日 warm/only 重放一致（含 anchor 当日停牌/缺日K与分时观测缺失）；普通 `MarketData`/live 仍用 wall-clock。
- **元数据建立重试**：`_ensure_metadata` 仅在两/一次尝试都通过日K校验后才初始化缓存；全部无效时抛 `MarketCacheFetchError`，不创建目录/数据库，后续正常请求可重新建立。
- **热路径优化**：日K/5分钟命中在内存保存已验证视图与覆盖摘要，避免逐日重开 SQLite；`load_intraday_bars` 用时间戳范围 SQL 只读本日行情，避免跨日 O(日数²) 解析与其他日数据污染。

- 已证实证据：`dragon_quant/tests/test_account_market_cache.py` 覆盖冷/热/only 跨自然日一致与零调用、字段级比对（首根 pct/chg、长窗口切片、股本换手率、停牌/周末/未收盘、market alias）、多日 5 分钟一次请求拆分与增量补采、历史深度/partial/not_returned 观测缺失复用、短响应窗口与扩大补采、冻结视图分档（A 旧窗口在更大 B 补采后逐字段/摘要/边界/错误与 only 稳定、多层分档及不同请求顺序）、并发不同/相同窗口补采发布一致、陈旧尾部/不相交/成员变化冲突、分时缺失不可升级、非法响应不落负缓存、跨自然日分类固定、元数据无效重试与恢复、schema v2 不兼容拒绝、范围查询隔离、重试与空响应、损坏/版本/冲突、并发原子性、惰性初始化、CLI/service/run_meta/JSON、CLI 空名称拒绝与 TDX 新接口；与既有账户/provider/CLI/惰性/架构/E2E 回归测试均通过。
- 验证缺口：未在真实网络环境对真实 TDX 服务做性能试跑（离线 fake provider 证据为准，不声称加速倍数）；旧 `turnover-v2` 缓存/5 分钟历史导入未实现（缺少对旧请求日/边界完整性证明，按方案默认不导入）。无可靠新股上市日/停牌占位上游证据时采取保守报错（边界外缺日K不判停牌），需依靠 provider 返回有效占位行或新建缓存名称重新采集。

## 9. 阶段 3.5 终审

- KR1、KR3：独立复现 A（50 根）→ B（300 根）→ A，最终 A 的字段、首末日期、摘要和回测结果一致，热缓存 TDX 行情请求为 0；only 重放一致，原未验证覆盖缺口继续报错。覆盖创建自然日变化与并发补采的回归用例通过。
- KR2：一次多日 5 分钟响应入库、增量日 K 分档、标的/区间变化补采与原始行去重均有聚焦验证。
- KR4、KR5：CLI 帮助可见新增参数；JSON/run_meta 暴露缓存统计，显式空名称拒绝，未知缺口、失败重试和版本/内容冲突按方案处理。
- 最终独立复核：聚焦回归 210 项和 131 个 subtests 通过；相关架构、存储、覆盖映射、harness 与账户 E2E 96 项通过；`git diff --check` 通过。首次实现时全量离线 E2E 364 项通过，后续返修重新执行受影响门禁与 E2E，未再次执行全量。既有惰性初始化并发用例曾偶发锁错误，单独重跑通过。
- 实现及返修报告契约已通过，独立审查 F1/F2 均已落实并重新验证，未解决 BLOCKER 为 0。终审接受当前显式试用范围与上述实际 TDX/旧缓存导入限制。未提交或推送。
