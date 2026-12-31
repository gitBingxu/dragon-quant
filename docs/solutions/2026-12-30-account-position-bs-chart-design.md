# 账户单票 BS 买卖点图设计（2026-12-30，2026-12-30 前复权/均价/锚点修订）

## 目标与边界

`/account → 交易明细 → 单票收益汇总` 的每个已平仓持仓新增「BS点 / 展示买卖点」入口，在单层
约 960px 响应式 Popover 中展示上/下联动投资图（Dragon Quant 主题，不引入第三方品牌/指标）：

* **上图日K（前复权 / QFQ，仅可视化）**：`买入前 10 根可用日K + 买入日至最终卖出日全部可用日K +
  卖出后 10 根可用日K`（不超已完成收盘交易日，15:05 口径；`POSITION_CHART_PRE_BARS/
  POSITION_CHART_POST_BARS=10` 单一口径，截断显示真实可用数与 10 目标）。标准蜡烛：涨（close>open）红空心、
  跌（close<open）绿实心、十字星横线 + 影线；**日K不再绘制成交量副图/几何/轴**。叠加 MA5/MA10/
  MA60 三色线及选中日值；日K窗口仍按未复权原始日历/覆盖判定，但绘制的 OHLC 必须来自
  真实前复权（TDX `fq_type="before"`），明确标注前复权，不静默回退原始价。
* **下图分时（原始未复权；默认真实 1 分钟 OHLC，回退 5 分钟）**：跟随选中交易日，优先通过新增
  `TdxProvider.get_1min_kline_for_date`（SDK `MacClient.get_stock_kline(period=MIN_1,start=...,
  count<=700,adjust=NONE)` 有界偏移定位，最多 6 次/200k offset、按原始日K日期估算+返回日期范围
  校正）取得完整 240 根真实 1 分钟 OHLC（endpoint 归一 09:31–11:30 / 13:01–15:00），存入独立
  `position-chart-1min` 可视化缓存（含 provider/version/unadjusted/date，读取时重新校验，不缓存
  不完整/失败）；1 分钟不可用（旧日期深度/缺失/不完整/错误）时显式回退现有完整 5 分钟路径（48 根
  09:35…11:30 / 13:05…15:00，命名缓存优先/普通行情），头部/来源明细显式标 `5分 · 分钟数据不可用`
  且模式/轴/提示/覆盖/时间戳均按实际 5 分钟显示，不把 5 分钟标成 1 分钟，也不由 5 分钟伪造 1 分钟。
  两种分辨率均保留午休压缩、蓝色价格线 + 金色累计成交额/成交量均价线、量柱、可切对应分辨率 K 线、
  左价格/右相对未复权前收有符号 % 对称轴与 0% 前收虚线；无有效前收取省略基准/百分比。图下提供
  前/后**可用交易日**按钮（边界禁用，上下同步，不按自然日跳）。完整实际分辨率数据时优先读取
  `assets.db` 只读 09:25 opening print（miss 时有界调用 TDX `get_opening_print` 补取），校验并
  交叉核对原始日K开盘/高低后，按原始日总额 vs 实际分辨率 bar 合计 vs +竞价合计对账（1 分钟按
  240 根、5 分钟按 48 根）分类 included/excluded/unknown，在 09:30 绘制真实独立集合竞价量柱
  （金色，含 title/悬停信息），并按分类处理首根展示量额、均价种子/独立点与蓝线起点；无有效记录
  保持原分辨率图并在来源明细显式不可用，不伪造。弹层高度 `min(940px,calc(100dvh - 2rem))`，
  上方日K尺寸/源码/QFQ 行为保持不变。
* **买卖点**：全部来自保存的账户交割单（含部分卖出）；同代码后续往返、其他 run/子 run 不混入；
  继承持仓按有界 `base_run_id` 链回溯同生命周期成交腿。历史腿不可用时使用已记录持仓兜底，
  明确标注未知数量/时间，不臆造部分卖出腿。
* **只读**：不改交易表/引擎/策略/账户盈亏，不改写/复用命名账户行情缓存为前复权，不触真实交易
  DB（测试全隔离）。
* **布局与交互**：弹层主视图为上下紧邻的日K与选定日5分钟双图，图高按内容压缩、按真实像素宽度
  生成 viewBox（字号/标记不随容器缩小）；桌面 1440x900 与 1280x800 在默认选中买入日及点击 S
  后无需滚动即可见两图完整价量/坐标轴与日期/模式头部，移动端 390x844 响应式几何保持标签可读。
  完整生命周期/选定日成交明细与技术来源口径收进图下折叠区；点击/悬停 B/S 在图表信息条展示该笔
  实际成交明细（含同日部分卖出重叠标记与仅日期兜底），不改变蜡烛选日语义。指标行与 B/S 明细槽
  采用固定高度（桌面单行明细槽、移动两行明细槽；长原因/说明单行省略并保留 title，完整原因在底部
  折叠明细），悬停/移出/重复悬停/点击选中与不同长度标记均不引起信息行、图表、弹层或滚动位置重排。
  弹层采用视口受限固定高度（`min(860px, 100dvh - 2rem)`），5 分钟区域以持久信息槽、固定高度图表帧、
  常驻导航/折叠摘要承载加载/错误/不可用/成功状态；未缓存日期切换立即显示同位置同尺寸的
  `Skeleton` 图表形骨架与可访问「正在加载 YYYY-MM-DD 的 5 分钟行情」，缓存日期同步命中不闪骨架，
  加载/响应/重试/日期切换期间弹层、上图、预留下图帧与导航几何稳定（<=1px）。
* **数据口径分离**：命名历史账户行情缓存严格为**不复权**，只用于原始日历/覆盖判定、原始前收与
  既有 5 分钟来源；前复权日K走独立可视化 QFQ 取数与独立缓存，二者不混用。

## 端点与接口分层

| 层 | 文件 | 职责 |
|----|------|------|
| 路由 | `web_ui/backend/routers/account.py` | 薄转发 `GET /api/account/position-chart` 与 `.../intraday` |
| 服务 | `web_ui/backend/presenters/position_chart.py` | 参数/精确持仓校验、base 链成交腿归集、`fill_timestamp` 精度、窗口/覆盖、QFQ 均线、前收与均价投影 |
| 行情适配 | `web_ui/backend/presenters/position_chart_market.py` | 命名缓存只读校验命中 / 普通行情显式回退 / 5 分钟可用性 / 可视化 QFQ 取数与独立缓存 |
| DI | `web_ui/backend/deps.py` | `position_chart_market_source`、`position_chart_service` 惰性构造，测试可覆盖 |
| 前端 | `web_ui/frontend/src/api/account.ts` + `pages/account/Position*.tsx` + `positionChart.ts` | 类型契约、前复权蜡烛/均线、5 分钟价量/均价/前收轴、锚点与弹层状态 |

错误按新端点约定 `{error, detail}`：非法参数/日期/歧义持仓 400；run/精确持仓不存在 404；
非 v2 run 400；原始行情 provider 异常 502 `market_data_unavailable`；QFQ 不可用/缺少窗口交易日
显式 502 `qfq_data_unavailable`（不静默回退原始价）；5 分钟缺失/不完整返回 200
`status="unavailable"` + `error`，前端局部展示并可重试。

## 流程与来源优先级

```mermaid
flowchart TD
    A[点击 展示买卖点] --> B[校验 run_id/code/entry_date/exit_date]
    B -->|非法/歧义/不存在| E[400/404 不请求行情]
    B --> C[当前 run + 有界 base_run 链读取同生命周期 trades]
    C --> D[标记生成: fill_timestamp / 日K兜底降级 / 持仓记录兜底]
    D --> F{run_meta.market_cache}
    F -->|存在| G[只读校验 name/cache_id/anchor/provider]
    G -->|命中且窗口在 anchor 内| H[原始未复权日K: 命名缓存]
    G -->|缺失/不匹配/超 anchor/覆盖不足| I[整段回退普通 MarketData 不复权]
    F -->|不存在| I
    I --> J[TDX fq_type=normal 不复权日K + 既有账户本地缓存]
    H --> R[原始不支持: 日历/覆盖/未复权前收]
    J --> R
    R --> Q[TDX QFQ provider fq_type=before + fetched 完整历史]
    Q --> V[校验有限 OHLC / 仅已完成 / 去重 / 有界扩展]
    V --> W[独立 position-chart-qfq 缓存: provider/adjust/data_version/retrieval_date/window]
    W --> K[GET /position-chart: 前复权 OHLC + MA5/10/60 + 原始标记/覆盖/双来源]
    K --> L[默认选买入日; 点击/键盘选日]
    L --> M[GET /position-chart/intraday?date=... （窗口校验复用同一图表日期/QFQ 缓存）]
    M --> P2[未复权前收: 原始日K序列前一根]
    M --> M1[默认 1min: provider.get_1min_kline_for_date 有界定位 MIN_1]
    M1 --> M2{完整240根endpoint网格?}
    M2 -->|是| M3[独立 position-chart-1min 缓存/复核 + resolution=1min]
    M2 -->|否| N{回退: 命名缓存当日 5min}
    N -->|complete 48根| O[只读返回 named_cache]
    N -->|complete 48根| O[只读返回 named_cache]
    N -->|observed_unavailable| P[尝试普通行情事后补取]
    N -->|缺失/其余| Q2[尝试普通行情]
    P --> R2[完整则标 ordinary_market_post_hoc; 否则 unavailable]
    Q2 --> S[完整则 ordinary_market; 否则显式 unavailable]
    M3 --> A1
    R2 --> A1
    S --> A1
    A1 --> A2[校验记录/原始日K开盘与高低核对/独立 positive 缓存; 对账日总额 vs 48根 vs +竞价]
    A2 --> A3{overlap: included / excluded / unknown}
    A3 --> T[均价种子/首根拆分或不拆分/独立点 + 量额校验 + display_first_bar]
    P2 --> U[响应: 5min bars/opening_auction/display_first_bar/average/previous_close]
    T --> U
```

* **命名缓存只读**：`AccountMarketStore(name, cache_root=..., readonly=True)`；校验 metadata 的
  `name/cache_id/anchor_date/provider` 与 `run_meta.market_cache` 一致；不复用不匹配 cache_id，
  不补采、不建目录/文件、不改 WAL/内容；账户缓存 ABI/行为保持不变。10+10 覆盖契约下，命名缓存
  买入前/卖出后可用的真正历史不足 10 根且非 `history_exhausted` 时整段回退普通行情尝试补齐
  （reason `pre_history_insufficient`/`post_beyond_anchor`）；若 `history_exhausted=true` 属上市/
  历史确实耗尽则不重复回退、直接命中并按真实可用数截断展示。
* **日K原始支持整段回退**：命名缓存在生命周期越过 anchor、需要 anchor 后收盘日或买入日早于缓存
  历史首日时，不逐段拼接，整段改用普通 `MarketData`（`fq_type="normal"`）并标明 `fallback_reason`；
  该原始序列只用于日历/覆盖/前收等支持信息，不直接绘制为图表前复权 K 线。
* **QFQ 可视化取数**：独立调用 provider `get_kline_history(..., fq_type="before", end_date=...)`
  （兼容仅提供 `get_kline(..., fq_type="before")` 的适配器），按真实像素/时间范围保守估计请求根数
  （覆盖最早可见日前至少 59 根历史 + 窗口 + 缓冲），若返回达到请求容量仍不足预热则有限扩展
  （最多 3 次尝试 / 2000 根上限）；兼容 listing/suspension 稀疏历史。校验：有限且合法 OHLC（>0、
  满足 high/low 约束）、仅已完成交易日（15:05 口径）、按日期去重（保留后出现行）。QFQ 不可用或
  缺少窗口交易日时显式 `qfq_data_unavailable`，不回退原始价。
* **QFQ 独立缓存**：`cache_root/position-chart-qfq` 独立目录 + `DataCache` 交易日命名空间，key
  包含 provider、`adjust=before`、`data_version=position-chart-qfq-v1`、检索完成日
  `retrieved=<YYYY-MM-DD>`、历史窗口 `start/end`；不触碰 `account-market` 命名缓存。仅在校验成功、
  非空且覆盖全部必选窗口交易日后写入/替换缓存；缓存命中前同样校验覆盖，残缺或损坏候选绕过并走
  正常有界取数，新错误不覆盖已成功缓存。同一窗口的日K请求与后续分时窗口校验复用缓存，不按选中
  日重复请求 provider（无新 TDX 请求洪泛）。
* **5 分钟事后补取**：命名缓存记录 `observed_unavailable` 时，事后普通行情即使补到完整 48 根，
  来源单独标 `ordinary_market_post_hoc`；成交时间精度仍按原始持久化信号，不做升级。
* **Opening print 证据缓存**：优先读取 `assets.db` `auction_opening_prints`（只读、不建库/不改资产库）；
  本地无记录时调用 provider `get_opening_print`（有界页数）。仅在独立
  `cache_root/position-chart-opening-print`（DataCache 交易日命名空间，key 含 code/date/version）
  缓存校验通过的 positive record，跨请求/新 source 实例复用，避免重复 TDX 命中；缺失/冲突/
  失败/无效不写 positive 缓存（后续可重试），独立于命名账户行情缓存。

## 指标与口径

* **均线**：MA5/MA10/MA60 为尾随 N 个前复权收盘价的算术均值（含当日），在完整前复权时间序列上
  按日计算后再按 10+生命周期+10 图表窗口切片；不使用未来数据；历史不足 N 根返回 `null`，前端
  显示 `--` 且不连线，不发明预热值；QFQ 预热不足按新的最早实际图表日之前历史计算。日K价格域包含蜡烛高低与可用的 MA5/10/60 极值；日K短线不使用原始成交价扩展价格域。
* **成交量单位（界面/审计）**：API/计算内部 KBar/序列化 `volume` 始终保持**股**、`amount` 元、
  auction `lots` **手**（1 手=100 股），VWAP/竞价重叠/回测/缓存计算不变；仅前端展示层按
  `shares / 100` 换算为手并以显式 `手/万手/亿手` 输出（例：8,793,000 股→8.79万手；6000 股→60手；
  非整手保留小数如 1.23手，不伪造整数手）。1min/5min 价格线+K线、09:30 集合竞价、紧凑移动头部与
  悬停信息统一用「手」；原始股数与显示手数同时保留在 title/aria/来源审计与调整首根说明中；
  坐标轴标 `成交量(手)`。TDX provider 模块文档仅澄清 KBar volume=股（`_turnover_pct` 实测），
  不把其他盘口/逐笔字段全局重分类。
* **5 分钟均价**：按后端规则 `TDX vol=股、amount=元`，累计均价 = `累计 amount / 累计 volume`
  （不除以 100、不按手数换算）。逐根检查 volume/amount 有限非负、零量必须零额，且正量时
  `amount/volume` 落在该 bar 高低价的合理宽区间（`[low*0.5, high*1.5]`）；任一无效/不合理则该段
  均价显式 `unavailable` 并显示提示，零量无有效成交时也不伪造均价线。09:25 竞价的 `lots*100`
  为股、`amount` 为元；`included` 时以竞价量额为种子，再累加“首根展示量额（原始首根减竞价）+
  其余实际分辨率 bar（1min=240 / 5min=48）”，首根后的累计均价与原始同分辨率 bar 累计一致
  （5min 09:35 起/1min 09:31 起）；`excluded` 时以竞价量额为种子后累加全部原始 bar；
  `unknown` 时首根后仍用原始 bar 累计，09:30 竞价均价仅作独立点不连线，严禁在无法确认量额
  重叠时相减/合并。
* **竞价与日总额对账**：原始日总额（未复权日K volume/amount）、48 根原始 5 分钟合计、加竞价合计
  三者比较；量容差 `max(1 股, 日量*1e-6)`，额容差 `max(0.05 元, 日额*5e-8)`，仅覆盖数值舍入精度。
  `48根≈日总额` 且 `48根+竞价≠日总额` 判 `included`；`48根+竞价≈日总额` 且 `48根≠日总额` 判
  `excluded`；两者同时成立/都不成立/日额缺失或非正/首根不足以安全扣减或扣减后价格不合理均判
  `unknown`。`included` 可行时 `display_first_bar` 明确展示量/额与原始量/额，原始 `bars` 始终
  不可变；首根扣减后可为零量（不画 0 量柱、不产生负量）。`unknown` 独立竞价量柱显示
  「竞价独立量，首根是否包含未确认」，只作信息展示不改 48 根。
* **分时前收/涨跌幅**：`previous_close` 取选中日之前原始未复权日K序列最后一根收盘（`basis=
  prior_unadjusted_close`，`label="前收（未复权）"`），不使用当前实时行情或 QFQ 前收；若遇除权
  除息，未复权前收可能不同于官方参考价，故界面/来源说明明确标注「涨跌幅相对该未复权前收」。
  无有效前收时 `value=null`，不绘制 0% 基准线、不输出右轴百分比刻度与涨跌幅。
* **分时默认线/1min与5min坐标**：蓝色价格线由真实首根 5 分钟开盘作为 09:30 锚点 + 各 5 分钟收盘点组成（不伪造
  额外 tick）；若存在已验证 09:25 竞价价，则 09:30 起点与均价种子采用竞价价（与首根 5 分钟开盘
  不同时在来源明细明确约定，成交价/标记时间不变）；金色均价线按累计均价点绘制（included /
  excluded 含 09:30 点与连续种子；unknown 独立点不连线）；午休压缩；量柱保留 48 根并加入独立
  09:30 集合竞价量柱（计入量柱尺度；included 时首根显示量已拆出竞价并可在头部显示 `量显示（原…）`；
  无效量额时仍由后端校验约束/前端提示）。

## 成交时间精度与标记

* 成交时间取 `signal.fill_timestamp`（毫秒，Asia/Shanghai），**不取** `decision_timestamp`。
* `time_precision="intraday"`：时间戳合法、与成交日一致、非日K兜底合成时间；明细展示记录成交
  时刻（含毫秒）与 `Asia/Shanghai`；与 5 分钟 bar 区间（09:35…15:00）区分，不吸附到别的 bar/日期。
* `time_precision="day_only"`：缺失/非法/日期不一致时间戳或日K兜底合成时间（`data_quality=
  daily_fallback`，或尾盘 15:00:00.001 合成偏移，或 mixed 模式下无质量字段的可疑开盘偏移），
  日K按日期标注，下图不绘入价格线/5分K，仅保留「当日级别标记」紧凑提示及明细（原因 + 原始时间戳）。
* **日K B/S**：前复权蜡烛图上的 B/S 仅为**按成交日期的蜡烛标注**（小实心字母标签 + 指向对应日
  蜡烛高/低的引线，不把实际未复权成交价映射到前复权轴，也不做汇率/仿射换算）；同日同方向多笔
  沿标签横向错位并用引线触及同一蜡烛；明细/紧凑信息条展示实际未复权成交价、数量、时间与原因。
* **5 分钟 B/S**：盘中精确标记锚定在**显示数据**上：默认线模式将记录成交时间戳按压缩会话分钟
  映射到 x，y 取蓝色价格折线的分段线性插值（边界取端点；首根 09:30 开盘点真实存在）；用锚点
  圆点 + 引线 + 小实心字母标签，不把实际成交价用于扩展 y 轴；K线模式锚定到包含该时间戳的
  5 分钟 K 蜡烛可见锚点（`bar.timestamp >= 成交时间` 的首根，绝不错配日期/bar）。同日同向临近
  标记标签错位、引线汇聚到锚点；提示/紧凑明细展示实际记录时间（含毫秒）与实际成交价（可能
  不同于曲线显示价）及 5min 分辨率说明。同日同方向多笔（部分卖出）逐笔列出。
* 若某腿来自持仓记录兜底，标注 `source=position_record` 与未知/记录数量来源。

## 验证与截图

* API/服务测试：`dragon_quant/tests/test_web_account_position_chart.py`（命名缓存只读且不变、
  同代码多生命周期、部分卖出、继承/base 链与 legacy 兜底、有界环、cache_id 不匹配、跨 run 结束
  日窗口、前后截断、5 分钟事后补取/不完整、provider 异常 502；新增 QFQ provider `fq_type=before`
  与独立缓存目录/key 校验、账户缓存 hash 不变、分时复用 QFQ 缓存不重复请求、MA5/10/60 全量预热
  与不足不伪造、QFQ 明确 502 不回退、原始未复权前收 vs QFQ、累计均价正确/无效比例/零量、缺前收
  省略基准）。
* 浏览器隔离验证：`dragon_quant/tests/e2e/fixtures/account_bs_chart_ui_check.py`（真实构建
  dist + 真实图表 presenter + fake 仓储/行情/provider；覆盖打开、5+5+5、标记数、初始买入日、
  点击 S 与非交易日、前复权蜡烛/空心-实心-十字星/无日K成交量/MA 三线及选中值、日K标记日期锚点、
  5 分钟蓝线/金均价/量柱/左右轴/前收虚线与对称 >10% 区间、B/S 曲线锚点几何、K线模式锚点与均价、
  前后可用交易日导航/边界、明细折叠、缓存/快速切换、失败重试、Escape/外点关闭/焦点返回、
  1440x900 / 1280x800 / 390x844 深色双图无滚动可见）。
* 09:25 竞价/重叠/VWAP 定向测试：本地只读命中无 provider 且缓存不写命名库、provider fallback
  正缓存与失败不缓存、lots×100、included/excluded/unknown/首根不足/零拆分首根、金额舍入容差、
  missing/invalid/conflict/原始日K开盘冲突、无 5 分钟不请求 opening print、09:30/09:35 VWAP
  精确值、原始 bars 不可变。
* 1min 定向测试：`TdxProvider.get_1min_kline_for_date`（fake offset 搜索/校正、start/endpoint
  精确网格与盲 +1 禁止、partial/mixed/malformed/empty/error/unavailable/槽位上限与停止）、
  默认1min真实路径不请求5min源、独立1min缓存跨 source 复用/读取复核/失败不写、1min included/
  excluded/unknown/missing 与 240点 VWAP精确、partial/error/malformed 回退5min；既有5min语义全部保留。
* 10+10 窗口与成交量手单位定向测试：边界裁剪（>10 前后历史仅取 10）、真实可用 9+9 截断计数与
  notes、命名缓存 pre/post 不足且未 exhausted 回退普通行情 vs exhausted 直接命中不重复请求、
  current-day cutoff、MA 预热随新最早图表日、导航第6-10根可用日与边界禁用；fixture 注入 10+10
  窗口（25根日K）+ fake 1min/5min/auction，验证 included/excluded、09:30 竞价 6000股→60手、
  09:35 样本 8,793,000股→8.79万手（原始股数保留 title/aria/审计）、调整首根同时显示手数原/显、
  1min/5min line+candle、移动端、加载/悬停/骨架布局稳定（全量 514 项）。
* 本机实跑截图保存于 `/tmp/dq-account-bs-10day-volume-final/`（临时目录，不入库）：25根日K桌面、
  成交量手单位悬停（8.79万手）桌面、1min桌面/移动端与candle、fallback/unknown/missing及既有
  加载/悬停/auction截图（真实格式合成数据）。
* 只读实际样本核对（非测试夹具、未改真实库）：读取本机 `assets.db` 2026-12-29
  `auction_opening_prints` 与 `account-market/webui-20261229-postclose.sqlite3` 只读样本，抽查
  000026/000066/000555/000888：原始日 volume/amount 与 48 根 5 分钟合计仅差 16~48 股 /
  4~50.5 元（相对约 1e-8 量级），加竞价后超出日总额（竞价股数/额量级显著）；按本实现容差分类
  均为 included。限制：仅单日/单缓存 4 个样本，不能证明所有标的/日期/数据源均同一口径；运行时
  仍按每日日总额与 5 分钟合计现场对账，不满足/冲突时保守 unknown，不把样本结论当全局假设。
* 真实 TDX 1min 只读探测（2 组 code/day，有界最多4次/组，不写库/不缓存）：601020 @
  2026-12-29 返回 `status=ok`、240 根、09:31–15:00 endpoint 网格、requests=1/offset=0、
  latency≈103ms、首根 volume=309000 / amount=3437502（vol/amount 同 KBar 口径）；601020 @
  2026-06-24（用户截图日期）估计 offset=32160 请求1次返回 `empty`，未取得 1min 数据，故明确回退
  5min，不宣称旧日期 1min 可用。限制：仅此两探针；更早历史深度/权限/临时网络失败交由运行时
  显式 unavailable + 5min 回退。
