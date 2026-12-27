# scan — 数据源、扫描编排、评分器与 cache 契约

> 触发：改动 `scan` 的阶段编排、五维评分器、cache 键、板块口径、数据源与回退、`scans_v2` 等扫描侧表时读本文。
> 本文权威：Phase A–F 编排、数据模型、评分器接口与聚合语义、cache 键命名、v2 物理分表、扫描侧表契约、数据源最小提示。
> 上游权威：AGENTS.md（硬约束与项目路由）；五维评分细则与数值以 [评分规范](../../archived_md/score/评分器Refactor.md) 为准，阈值/权重实现在 `scan/scores/registry.py`。

## 执行流程（Phase A–F）

编排器 `scan.orchestrator.main.scan()` 分 6 个阶段（最近交易日判定 `_get_trade_date` 为 TDX 指数K线（1 分 K 优先、日 K 兜底），失败回退自然日；scan 全链路无 Cookie）：

| Phase | 做什么 |
|-------|--------|
| **A** 板块排行 | TDX/THS 三维板块榜（行业/概念/地区）融合取 Top8 + **行业**领跌 Top20，过滤 DB 黑名单；逐维度 TDX→THS 回退，单维度失败标 `degraded`、不中断扫描 |
| **B** 候选筛选 | 每个入选板块取当日所有涨停股(pct≥9.9)，过滤 ST+双创+北交所；跨板块同 code 去重，`primary_sector` = 总榜排名最高板块 |
| **C** 连板+排序 | TDX 日K 算连板天数（无第二来源回退），写 `Candidate.fived_pct`，按(连板,概念数)降序，候选池全部评分 |
| **D** 并发加载 | 板块历史10日5分K + 板块当日1分K + 大盘1分K + 全候选1分K + 腾讯批量行情 |
| **E** 打分 | `_score_one` 调 `scan.scores.main.evaluate()`，五维门槛+加权 → DragonVerdict |
| **F** 输出+持久化 | 所有候选保留诊断分与明细，仅通过者排名；Top N 真龙报告/入库 + 5日去重，保留原始排名 |

总耗时约 40-80 秒（取决于网络、并发数、v2 拉取量更大）。

## 数据模型

核心类型全部在 `infra/models.py`：

- **KBar** — 一根 K 线（timestamp, OHLCV, 涨跌幅, 换手率, 成交额）
- **StockInfo** — 股票基本信息 + 当日快照（含 `five_day_return`）
- **Quote** — 实时行情快照（现价/涨跌幅/换手率/市值/PE/量比…）+ **收盘盘口 `bid1_price`/`bid1_volume`/`ask1_volume`**（gtimg f[9]/f[10]/f[20]，单位手）
- **SectorPerformance** — 板块行情（代码/名称/涨跌幅/振幅）
- **Candidate** — 候选股（code, concepts, board_count, **fived_pct**, primary_sector, score）
- **ScoreResult** — 单维度评分结果（dim, score 0-100, weight, details）
- **DragonVerdict**（`scan/scores/base.py`）— 五维聚合产物（is_true_dragon, composite, rank, dims, reject_reason）

## 板块口径

- **板块身份**为 `(source, category, code)`，缓存键按 `source:category:code` 命名空间隔离，由 `scan/sectors.py` 的 `sector_key` / `components_key` / `sector_1min_key` / `sector_5min_key` 统一构造。TDX 板块分类码为 `HY`（行业）/ `GN`（概念）/ `DQ`（地区）。
- 板块身份维度参与 innerCode 解析与进程内缓存键（行业 `clid` 即 code 本身，概念为 885xxx 映射，地区 `clid` 即 code）。

## 评分器接口约定

评分器统一签名，是 **cache 消费者**（只读 `cache.get(key)`，不发请求）：
```python
def score(code: str, cache: DataCache, **kwargs) -> ScoreResult
```
- `scan/scores/main.evaluate()` 统一调度五维 + 门槛聚合，产出 `DragonVerdict`；四大特征异常必须否决，资金承接异常降级 50 分且不否决。
- 所有候选保留诊断综合分，但 `rank_verdicts()` 只给通过者赋真龙排名（同分按代码排序），否决票 `rank=None`；`raw_output.ranking` 与 `scan_stocks_v2` 保存全部诊断结果，`dragons_v2` 和最终报告只收 Top N 真龙。无真龙仍保存扫描，不用否决票补位；五日去重后不重排 rank。
- `rebuild_dragons_for_date` 仅使用非明确否决、rank 非空且不超原扫描 Top N 的贡献；不改旧表名与 ID，不自动重算历史记录。盘后重新取数评分需 `scan --force --no-cache`。
- cache 键：`kline:1min:{code}` / `kline:1min:SH000001`（上证指数）/ `kline:1min:sector:{source}:{category}:{code}` / `kline:5min:sector:{source}:{category}:{code}`（10日历史）/ `quotes:batch`（`list[Quote]`，含盘口）/ `sector:components:{source}:{category}:{code}` / `sector:ranking:{source}:{category}`。板块键的 `category` ∈ `hy/gn/dq`、`source` ∈ `tdx/ths`，由 `dragon_quant/scan/sectors.py` 的 `sector_key`/`components_key`/`sector_1min_key`/`sector_5min_key` 统一构造（评分器通过 `primary_sector_key` 读取）。裸代码 `000001` 是平安银行，不得用于指数请求或缓存。
- 腾讯行情按代码排序、每批最多 200 只获取并合并，不截断成分股总数；封板池只用同板块主板涨停候选，记录有效样本与缺失情况。
- 稳定封板按最后开板后持续封至最后有效分钟的起点排名，同分钟并列；脉冲使用局部峰抑制，每次匹配只能判带动或跟风之一，同步启动不判方向；相关性 bonus 仅看首次触板前。分时缺失或全程平线时带动子项 40 分降级。
- 抗跌反弹必须确认基准及个股实际回升，个股横盘不获反弹奖励；分钟时序窗口不跨午休、隔夜或双方缺点区间。
- 封单强度需确认现价涨停且买一价在涨停价附近；未涨停买一量不能当封单，从未触板的完整分时稳定性为 0。价格容差统一为涨停价的 0.1%。
- 承接对手盘是扫描日领跌 Top20 行业；六根五分钟 K 必须同连续交易时段，允许累计缓跌达标，不设单根跌超 0.5% 隐藏门槛；每个出逃板块独立通过不晚于拉升且间隔不超十分钟的检查，至少两个有效板块。
- 承接单事件强度/广度/持续性为 60%/20%/20%，拉升满分参考 3%、出逃规模参考 10；重叠窗口（含链式重叠）同交易时段内合并，保留最高分代表，同分取较新窗口，取消次数奖励。按目标 K 线日期计算年龄，事件分 `50+(原始分-50)*2**(-年龄/3)` 向中性衰减，取最强的最多三个独立事件均值。details 保存原始窗口数、独立事件数、所选事件及原始分/年龄/衰减系数/调整分；不保留无效 multi_event_bonus 字段，不重算历史数据。
- 阈值/权重集中在 `scan/scores/registry.py`，便于回测调参。

## v2 物理分表兼容

- 新扫描的缓存、扫描明细、日志、龙头物化全部读写 `*_v2` 表。
- `scan_id` 继续使用 `v2_YYYYMMDD_topN` 格式；不要假设 `scan_id[:8]` 是日期。
- 5 日去重只看 `dragons_v2`，兼容历史 v2 数据。
- 运行时不创建旧无后缀 `scans` / `scan_stocks` / `scan_logs` / `dragons` 表；`source` 仍是版本路由字段，默认 `v2`。

## 扫描侧表契约

| 表 | 用途 | 关键点 |
|----|------|--------|
| `scans_v2` | 每轮扫描元信息 | 含 `raw_output` 完整结果 JSON；`scan` 固定读写 v2 |
| `scan_stocks_v2` | 每轮全部评分结果 | scan_id 关联；填充 `dim_liquidity` / `is_true_dragon` / `reject_reason` |
| `dragons_v2` | 入选龙头（最终物化）| `UNIQUE(trade_date, code)`；`version`=包版本号；review 字段写回此表 |
| `dragon_review_strict` | 严格口径 review 结果（侧表）| `UNIQUE(trade_date, code, source)`；`review_status` ∈ `completed`/`cannot_evaluate`，`reason` 记录 partial / 无法区分原因；**无行 = 尚未重算**，不写 0/中性值；`dragons_*` 宽松字段语义不变 |
| `scan_logs_v2` | 结构化日志 | `logs` 默认查询 v2 |
| `*_v1` | 历史旧表 | 不再由主流程写入，仅显式 `--source v1` 查询 |
| `vpa_analysis` | 量价分析 | 独立表，不复用 dragons |
| `sector_blacklist` | 板块黑名单 | 行业切换后默认种子为空 |

## 前置条件与 Cookie

板块数据用**同花顺**，**无需 Cookie**（HTTP GET + GBK 直取，无 Playwright/反爬）。个股 K 线/分时与 5 日去重日历**默认走 TDX**（`scan` 固定 TDX；`data kline/minute` 可显式 `--source tencent`），`scan` 与 `data kline/minute` **不需要任何 Cookie**。**雪球数据源已整体退役**（回测/账户/复盘/因子/VPA/Web benchmark 全部迁到 TDX），因此整条链路都不再需要任何 Cookie：

```bash
# 三个 cookie 子命令仅作为 parser 覆盖率的弃用墓碑保留（零 I/O）
python -m dragon_quant data cookie-status   # 输出弃用提示，不读 Cookie 文件
python -m dragon_quant data cookie-set --cookie "..."  # 不落盘、不回显凭据
python -m dragon_quant data cookie-fetch    # 不启浏览器、不访问网络、不写文件
```

历史 Cookie 文件（对照下方路径）**不会被读取、删除或迁移**，保留原状即可；新装环境无需创建：
- macOS：`~/Library/Application Support/dragon-quant/cookies/xueqiu`
- Windows：`%APPDATA%\dragon-quant\cookies\xueqiu`

> `playwright` 仍是声明必选依赖（独立包策略变更，不在本次迁移范围），但 Cookie 链路已不再使用它。

## 数据源与反爬最小提示

- **回退链**：TDX（`tmdx`，无 Cookie）承载个股 K 线/分时与交易日历 → 同花顺（板块）→ 腾讯（批量行情/收盘盘口）。个股链路无第二个来源可回退；TDX 个股数据失败只降级评分，单维度失败标 `degraded`、不中断扫描。
- **同花顺排行字段必须用 `zdf`（涨跌幅）**：旧 `tradezdf` 是资金流字段，会无视 order/page 返回固定 50 行资金流入板块（曾导致领跌榜全为正值的 bug）；网关有 403 频控，需退避重试 + 页间延迟，单页 DOM 非严格有序，须抓多页后本地按 pct 排序。
- **非 scan 链路同样无 Cookie**：`review-account` / `prep` / `vpa` / 因子评测 / Web benchmark 的 K 线均走 TDX；盘后封单改用腾讯收盘盘口（`Quote.bid1_volume`，买一量，单位手）。
- **TDX 个股 K 线换手率口径**：`KBar.turnover% = vol(股) / |float_shares(万股)| / 100`（逐 bar 用该行自身 `float_shares`；指数/板块恒 `0`）。scan 评分只消费 `Quote.turnover_rate`（行情快照）与 K 线价量，`kline:day/1min` 扫描缓存里的 K 线换手率不参与评分，故**不因口径修正做全局缓存失效**。
- **不要在文档重建实现细节**：反爬 URL、DOM 选择器、字段下标、Chrome UA 只留在 provider 实现与 Git 历史；大面积失效时更新 UA 版本号即可。

## 扫描运行态与日志（dashboard 只读投影，2026-11-01）

- dashboard 列表用**批量聚合**读取运行态：`scans.summarize_scan_stocks(ids)`（`stock_n` / `true_dragon_n`）与 `logs.summarize_scan_logs(ids)`（`log_entries` / `error_n` / `first_ts` / `last_ts`），**不逐行**调用 `log_summary`（避免 N+1）。
- 三态由日志聚合推导：`log_entries == 0 → 已完成·无日志`；`error_n > 0 → 已完成·有异常`；否则 `已完成`。不新增运行历史表；未落库的崩溃没有 `scans_v2` 行，页面不展示、不推断。
- 日志正文分页 `GET /api/scans/{id}/logs?level=&offset=&limit=`（`ORDER BY ts DESC`，默认 200、上限 500，级别白名单 info/warn/error），**不返回 `data_json`**；无日志返回 200 `available=false`，不是错误（日志可能已被 `storage clear --logs` 清理）。
- `scan/storage/{scans,logs}.py` 只新增只读函数（`summarize_scan_stocks` / `summarize_scan_logs` / `get_scan_logs_page` / `count_scan_logs_filtered`），表结构、写入路径与既有 `log_summary` 契约不变。

## review 成熟度与 scan 候选质量研究（2026-11-05）

- `review` 默认成熟度按实际入场 + 完整窗口派生（需 6 个交易日），partial 不入正式分母；
  详见 [review](review.md)。
- 新增只读研究入口 `GET /api/research/scan-quality?date_from=&date_to=`（dashboard `/research`）：
  以原始扫描候选为母集，按通过/否决、分数区间、rank、首次/重复入榜分组；每日同 code
  按 `min rank → max score → latest created_at` canonical 去重并保留原始贡献数；
  T+1 开盘入场、固定 1/3/5 持有期净收益；不改 dragons gate 与生产候选池。
  历史未持久化否决候选时明确 `coverage_gap`，不虚造召回率。

## 双中心选股策略展示（2026-12-26）

- `/` 选股策略中心首屏为扫描原始候选项研究（1/3/5 日窗口、通过/否决、综合分区间、排名区间、首次/重复入榜分组汇总）；独立请求 `/api/research/scan-quality`，失败仅影响诊断区，不清空最终入榜榜单。
- 最终入榜默认严格口径，严格/宽松各自成熟分母独立：命中条件与后端一致（五日最大潜在涨幅 > 0 且峰值前不利波动 > −5，NULL 不算命中）；严格已审 completed 排除 `PARTIAL_REASONS`，宽松命中分母是宽松 completed 与严格成熟交集。周/月趋势同时展示命中率与分母、平均最大潜在涨幅、峰值前不利波动，部分样本与待重算分列，并可下钻到榜单筛选。1/3/5 日窗口固定可切，非主窗口只展示该窗口指标；整体 3 日不足时 1 日有效样本仍可查看。缺否决候选保留 `coverage_gap`，不推断漏选率。
- 选股区间可一键查看日期重叠的历史回测（列出实际覆盖期供选择），日期重叠仅定位复查方向，不证明交易来源于扫描，也不计算机会转化率/漏买损失。

## 共享选股分析（2026-12-27）

- 业务计算集中在 `dragon_quant/research/scan_analysis.py`（纯函数，无 I/O）：`compute_horizon_view` 把 scan-quality 的 1/3/5 日分组换算为页面使用的有效样本/均值/正收益率/相对全候选均值差/mainWindowExtra，`compute_selection_trend` 计算最终入榜周/月趋势与严格/宽松成熟分母、部分/待重算分列；`build_selection_analysis` 统一组装带版本的分析对象。
- `scan_quality.build_scan_quality` 触发时附带 `horizon_options=[1,3,5]`、`primary_horizon=3`、`horizon_views`（每个窗口均为同一 TS 字段形状 camelCase）；Web `/api/research/scan-quality` 直接复用，前端不再计算窗口差值。主窗口额外指标只在 3 日窗口返回。
- CLI `research selection --from D --to D [--caliber strict|loose] [filters] [--json]` 从只读库用与 `/api/dragons` 相同的筛选/去重/成熟度/规范化口径（owner `query_dragons_readonly`，零 DDL/零 sidecar）生成周/月趋势与 summary；HTTP `/api/research/selection` 返回同一 envelope；`/api/dragons?include_analysis=1` 显式 opt-in 在同一响应追加 `analysis`，默认冻结响应键集不变。若请求带 `status`，趋势仍使用同一已应用筛选但未按状态截断的行集（状态只影响明细）。
- 字段/单位：`analysis_version=selection_analysis_v1`，`trends.{week,month}[]` 使用 TS 字段形状（`totalRows/matureCount/winCount/avgReturnCount/drawdownCount/pendingCount/pendingRecomputeCount/partialCount/otherCount/winRatePct/avgReturnPct/avgDrawdownPct`），胜率是 0–100 百分数、收益/回撤/差值为百分点；严格口径成熟=严格已审 completed 且排除 `PARTIAL_REASONS`，宽松成熟=宽松 completed ∩ 严格成熟；命中条件=收益 > 0 且峰值前不利波动 > -5（缺失不计命中）。`filters` 回显有效过滤（不含 status），`coverage.rows` 为最终行数；与 scan-quality 原始候选分母不同，不得相减推算。

## research 读回（2026-11-06）

- `scan/storage/research_reads.py` 是 owner 侧严格只读适配（`mode=ro`）：`scan_runs` / `scan_candidates` / `dragons` / `review_strict` / `scan_dates` / `contributions_by_date`。字段与既有 `scans.py` 投影一致，不建表、不写 WAL。
- `research scan-quality` 与 Web `GET /api/research/scan-quality` 共用 `dragon_quant/research/scan_quality.py::run_scan_quality`；只替换连接适配层，不复制算法。分母、成熟度、排除原因、版本与 Web 相同 fixture 必须一致。
- 数据源固定 v2；`scan_runs`/`scan_candidates` 的 `scan_id` 与 `scan_date` 是关联键；同日多次扫描的去重策略属于研究方，读回层不代为去重。

## 2026-12-25 并发治理

- scan 实时 Phase F 持久化按 `dragons:<source>:<scan_date>` 串行（不同 top 共享同一龙头日期源锁），主库 `dragons_v2` 写与 `assets.db.dragons` 锁外镜像在同一资源锁内依次完成，但不跨库持有底层 SQLite `_lock`；不同日期可并行。查询/历史读取不建锁文件。
