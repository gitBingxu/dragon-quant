# Changelog

记录 dragon-quant 的主要功能、修复与发布变更，沿用 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) 分类与 [Semantic Versioning](https://semver.org/spec/v2.0.0.html) 版本格式。

## 记录口径

- 主分支为 `main`，本仓库没有 `master`；MR 按 `git log --first-parent --merges main` 核对，内容取各次合并相对第一父提交的净变更。
- 版本标题日期采用对应 Git 版本提交的北京时间；MR 合入日期另外注明。功能先合入、随后升版本时，归入包含该变更的版本，同时保留每次 MR 的记录。
- 本文依据 Git 历史与标签整理，不代表已经核验 PyPI 或 GitHub Release 的实际发布时间；历史条目描述当时行为，不代表当前版本仍保留该功能。
- 截至主分支 `aafe8e0`，覆盖 18 次 MR 合入（编号为 1～5、8～18、20～21）。`v0.2.3` 标签不在 main 历史中，不列作主分支发布；尚未合入 main 的分支提交不计入已发布版本。
- `0.1.0` 无对应 Git 标签，保留首版日期并按早期提交校正功能归属；后续版本均注明标签与版本提交。

## [0.9.0] - 2026-12-31

> 发布准备：本条目为 0.9.0 发布说明准备稿，当前 Python 包版本仍为 0.8.5；后续版本号升级与正式发布准备尚未执行。

### Added
- **自动模拟交易（`sim-trade`）**：接入掘金仿真账户，支持账户配置与只读校验、显式仿真账户绑定、启停与生命周期管理、单次/常驻调度、订单与成交闭环、人工恢复、收盘对账，以及结构化事件日志、运行健康和终端实时监控。账本、状态与日志按账户隔离；仅支持软件仿真账户，不包含真实资金或实盘交易。
- **跨平台掘金 sidecar 部署**：Windows 提供原生独立 Python 环境、gm SDK 与 sidecar 的准备/修复安装器，`sim-trade start`/`run` 可按需探测并自动准备（需交互确认或显式 `--yes` 授权）；macOS 可通过 SSH 使用 Windows 主机上的掘金终端。旧 Docker sidecar 部署路径退役，既有配置不自动改写；完整步骤见部署指南。
- **策略声明证据因子与连续模拟（含实验性 Astra 观察）**：用户策略可声明 `evidence_factors`，系统按冻结版本自动准备并校验严格 T-1 复盘与当日竞价证据；`sim-trade` 支持策略按需竞价采集和显式 `--continuous` 跨交易日连续运行（默认关闭，默认单日行为不变）。Astra 影子观察为实验性旁路观察，需显式 `--astra-shadow` 启用，使用独立虚拟账户记录观察结果，默认关闭且不改变实际交易路径，不构成收益保证或正式能力承诺。
- **账户单票 BS 买卖点图**：Dashboard 交易明细新增「展示买卖点」，按已平仓持仓展示前复权日 K、生命周期买卖点与选中日分时；分时优先真实 1 分钟数据，缺失时显式回退 5 分钟，并支持 09:25 集合竞价标记、均价/量价、日期切换与逐笔明细。
- **Web 账户回测行情缓存**：`/account` 生成回测记录时默认使用本地日 K/5 分钟缓存，缺失时按需补采；缓存名按自然日与 15:05 收盘前后阶段自动隔离，同一阶段内跨策略与日期范围复用。

### Changed
- **策略与用户因子冻结**：账户回测、模拟交易与连续交易日运行均按冻结的策略源码、参数和用户因子版本执行，重启或跨日不切换到最新代码；策略声明证据因子与所需因子一并冻结，切换当前策略只影响新开仓，历史持仓按原冻结身份退出。
- **统一 CLI 与 Dashboard 分析口径**：`research account --view analysis` 与 Dashboard 账户页复用同一套账户分析，统一收益、回撤、月度收益、基准对比、盈亏诊断、贡献归因与历史批次可比性校验，并新增只读 `GET /api/research/account-analysis`。

### Fixed
- 强化交易日历与竞价数据校验：未确认或非交易日禁止模拟交易下单，竞价批次、请求与证据需完整核验，缺失、冲突或过期数据显式降级/阻断，不误用旧批次。
- 治理 CLI 跨进程并发写入与资源竞争：为信号账本、配置、账户实验等资源加锁并明确锁忙反馈；模拟交易使用账户锁、运行租约与协作停止门禁，避免重复启动、并发覆盖和误停其他账户。
- 对齐模拟交易与回测/BS 的买卖点和排序决策；补强账户身份、仿真授权与启动状态校验，校验失败时不写账本、不启动、不伪装就绪。
- 隔离普通日 K 缓存的盘中与收盘后阶段（15:05 门限），避免旧缓存跨阶段或跨自然日误命中；模拟交易日志与状态按账户和运行隔离。

### Docs
- 重构 `README.md` 为面向用户的快速开始、Agent 使用、Dashboard 与交易日工作流指南；新增 `sim-trade` sidecar 部署与排错指南，更新 Agent Skill 的模拟交易、workspace、严格 T-1、证据门禁与安全边界说明，并同步相关 owner 文档。

## [0.8.5] - 2026-12-27

### Added
- **双中心 Web UI**：顶栏固定并排「选股策略」`/` 与「操盘策略」`/account`，手机同样可一键互切；`/scans` `/research` `/prep` `/auction` `/factors` 收入「研究工具」菜单，`/strategies` `/bs` 收入「操盘工具」，旧深链全部保留。统一明暗主题的设计 token（冷中性画布/石墨表面、钴蓝强调、红涨绿跌、`tabular-nums`）与共享 `PageHeader` / `Section` / `StatCard` / `Skeleton` 组件；选股/操盘页面级骨架覆盖加载、空态与失败，尊重 `prefers-reduced-motion`，不闪空态或伪 0。
- **选股策略中心**：默认近 60 天，首屏扫描质量分组对照（1/3/5 日窗口、通过/否决、综合分区间、排名区间、首次/重复入榜），诊断请求失败仅降级该区域不清空榜单；最终入榜保留严格/宽松切换与各自成熟分母，周/月趋势展示命中率、分母、平均最大潜在涨幅与峰值前不利波动；明细按服务端派生 `derived_status` 客户端过滤，状态默认「已完成」，显式查询/重置后草稿状态才生效；支持按日期重叠「查看同期」历史回测并保留返回位置。
- **操盘策略中心四页签**：表现概览（累计收益、最大回撤、年化夏普、相对上证收益差四指标 + 同起点基准/回撤图、最大回撤修复区间、月度收益、贡献集中度与覆盖）、盈亏诊断（买卖点/持有天数/个股分组与原始持仓/交割下钻）、交易明细（日期/股票/原因筛选与来源清除）、对比与实验（手选历史批次并列对比 + 分期实验报告）。`run_id`/`view`/`compare` 与筛选写入 URL，刷新与前进后退保持目标批次，失效 ID 明确提示不静默替换；缺阶段实验不以验证期回填。
- **纯计算与回归**：新增零 React 依赖计算模块 `accountCompute.ts` / `scanCompute.ts` / `experimentView.ts`，配套 Node 纯计算回归 `dual_center_logic.test.mjs`、隔离 Playwright 检查脚本 `dual_center_ui_check.py` 与源码/dist 契约测试 `test_web_frontend_dual_center.py`。

### Changed
- **`dashboard` 本机默认开启用户策略执行**：本机 CLI 逻辑默认允许 Web 保存策略选择与执行 workspace 用户策略，`--no-workspace-writes` 或 `DQ_DASHBOARD_WORKSPACE_WRITES=0/false/no/off` 优先关闭；程序化 `start_server` / `DashboardSettings` / `create_app` 仍默认关闭，`--workspace-writes` 保留为兼容开关。用户策略执行门禁错误文案统一说明默认开启与 opt-out 方式。
- **页面命名与导航**：`/strategies` 明确为「操盘策略配置」（按所选策略查看历史结果，浏览不改变已保存选择），`/bs` 改名「买卖点回放」并注明为假想信号研究；选股/操盘两中心共用筛选、图表与提示交互。
- **操盘口径**：权益主线按原批次累计收益红涨绿跌、零收益灰色，上证基准按首日收盘归一为同起点灰色虚线；回撤按历史前高定位最大回撤区间，继承 `start_peak_equity` 且缺区间外前高日期时标未知，0 回撤标「本段无回撤」不虚构峰谷/修复事件；夏普按相邻日权益收益、样本标准差、252 日、零无风险利率计算，`summary.sharpe=null` 显示不可算；贡献归因统一识别 `precise`/`period_pnl`，对账失败、`period_complete=false`、缺金额或 `not_provided` 时不输出精确排名，生命周期分组只用已平仓 `realized_pnl`；历史批次对比仅在同口径可核实时给出差值。
- **选股口径**：严格命中条件与后端对齐（五日最大潜在涨幅 > 0 且峰值前不利波动 > −5，`NULL` 不算命中），严格 completed 排除 `PARTIAL_REASONS`，宽松分母为宽松 completed 与严格成熟交集；`/api/dragons` 请求不传 status；收益字段为百分数、差值用百分点，缺首/尾指数不输出全段差额，分组缺行情不补零。

### Fixed
- 增量续算接口新增跨站 `Origin` 校验；读取基准后按 `run_meta.strategy_ref.strategy_id` 的 `user:` 身份检查用户策略执行开关，内建续算保留。
- 修复跨中心/失效深链状态恢复、同 ID 增量成功后强制重取详情、局部/辅助请求失败保留已成功内容并可重试，以及图表悬停明细固定高度与超长内容内部滚动。

### Docs
- 新增方案 `docs/solutions/2026-12-26-strategy-performance-dashboard.md`；同步 `README.md`、`docs/agent/{scan,review,trading,development,workspace,bs_eval}.md` owner 文档与 skills references（dashboard 默认写权限与双中心页面契约）。

## [0.8.4] - 2026-12-22

### Added
- **账户回测命名历史行情缓存**：`review-account` 新增 `--market-cache NAME` 与 `--market-cache-only`（须同时给出 NAME）。缓存为独立 SQLite 文件 `$DQ_DATA_DIR/cache/account-market/<NAME>.sqlite3`（惰性创建、可被现有缓存清理命令删除），首次按需向 TDX 补采，同一名称下换策略/参数/子区间与重启进程复用既有行情；创建时固定 `anchor_date`（最近一个已完整收盘交易日，当日需过 15:05 门限）并在该日 15:00 截断，晚于截止日的请求明确报错、刷新数据用新名称。缓存仅存账户不复权日 K 与 5 分钟 K（`turnover-v2`、Asia/Shanghai、区分 `SH000001` 指数与裸 `000001`），不消费 `stock_daily`/旧雪球/旧换手率数据；`--market-cache-only` 只读、不联网不写盘，未知覆盖缺口显式报错（含 code/period/date，不被日 K 兜底或事后指标补算吞掉）。`run_meta.market_cache` 与 `--json` 回执记录 `name/cache_id/anchor_date`、日K/5分钟命中与未命中、`tdx_daily_calls/tdx_intraday_calls`、覆盖/缺失计数、实际消费行情摘要 `input_digest` 与耗时。默认关闭，未指定时 CLI/Web/`buy`/`sell` 走原路径。
- **新内建策略身份 `builtin:bs_optimized`**：复用同一四类买点/十条卖出规则 Adapter、撮合与账户逻辑，仅在独立 profile 中开启 `require_rising_ma5`（MA5 回踩/弱转强买点要求 T-1 及更早 MA5 上行）作为默认参数。基于 run #13 的 49 笔交割与同期 review 龙头逐笔研究（拟合区间 2026-06-23~2026-12-18，不宣称样本外有效），同冻结数据下真实净收益由基线 -11.0507% 提升至 +67.4021%，账户最大回撤 -45.50% → -25.90%，清仓胜率 36.73% → 44.68%。

### Changed
- **唯一内建策略与默认选择**：内建策略只保留 `builtin:bs_optimized`，`StrategyConfig` 默认 `strategy_name=builtin:bs_optimized`、`require_rising_ma5=True`（单一真值）；`review-account` 不传 `--strategy`、`buy`/`sell` 服务默认、Web `/api/account/runs` 不传 `strategy_id`、`run_review_account`、`bs-eval` 与 `research` 的 `StrategyConfig()` 均实际运行新默认。CLI `--strategy` 默认改为 `None`，不再以旧策略名做默认值；`--config`/显式参数覆盖仍优先于 profile 默认。
- **旧内建 `builtin:dragon_pullback_daily` 退役**：新选择/校验/回测使用旧 ID（含裸旧名）明确报退役错误并提示改用 `builtin:bs_optimized`；策略目录、CLI、Web 不再列出旧身份。旧 ID 仅作为历史冻结引用、旧记录重建、`sell --strategy` 归属筛选等兼容身份保留，旧保存 workspace 选择在**读时**映射为新默认（不写盘、旧保存参数不静默覆盖新默认、revision 与后续 CAS 不变）；无 `strategy_ref` 的旧仓仍按旧退出规则与历史身份退出。
- **内建策略冻结引用携带生效配置**：`strategy_ref.params` 冻结本次实际生效 cfg（不再只是 selection 覆盖项），`strategy_name` 记录唯一身份，`runtime.strategy_id` 取自冻结引用；对内建引用校验 `params` 与 `params_hash` 自洽，篡改显式拒绝。
- **覆盖映射**：coverage-map 同步 `review-account` 新增解析参数，总数不变（78 个 parser 节点 / 21 个顶层命令）。

### Fixed
- 旧空/部分参数冻结引用补齐默认值兼容；显式 JSON `null` 布尔参数校验；重建旧配置缺 `require_rising_ma5` 时按旧默认 `False` 保留，不冒用当前 profile。
- 命名缓存边界与失败语义：`--market-cache ""` 按显式传入的非法名称拒绝（用法错误 exit 2，不静默走普通模式）；日 K 按冻结视图分档（identity+anchor 请求根数上界 + 不可变首末边界），后续扩大补采不改变旧窗口切片与首根 `pct/chg` 口径；响应末端未覆盖 `anchor` 的陈旧/截短尾部、不相交或成员变化响应被拒绝并保留旧值（记 `conflicts`，不判停牌）；未验证边界外缺日 K 保守报错（仅缓存模式 `MarketCacheGapError`，补采模式 `MarketCacheFetchError`）；5 分钟 48 根完整日入库，不足 48 根的观测缺失稳定记录且不可被后续完整响应无声升级，非法数值/时间戳与网络/解析失败重试后显式终止且不形成永久负缓存；当日/历史分类对命名缓存按 metadata `created_at` 的上海自然日固定，隔自然日 warm/only 重放一致；仅缓存模式不构造任何 provider。

### Docs
- 新增方案 `docs/solutions/2026-12-21-bs-strategy-optimization.md` 与 `docs/solutions/2026-12-21-bs-account-market-cache-design.md`（KR、实验台账、逐笔证据与终审记录）；`trading` / `workspace` owner 文档与 `README.md`、`STRATEGY.md` 同步唯一内建策略、默认参数与命名行情缓存语义；npm / Skill 版本保持 `1.0.4`。

## [0.8.3] - 2026-12-21

### Added
- **真实集合竞价成交证据**：从 TDX 读取 09:25 开盘成交，新增竞价成交额比和五日成交量比；支持历史证据离线导入、缺失与截断状态记录。
- **受控历史快照修复工具**：新增不复权日 K 与开盘成交证据导入，以及 prep/auction 快照原子写回；支持隔离预演、并发漂移检查和幂等重试。

### Changed
- **弃用雪球数据源**：个股行情链路统一使用 TDX，覆盖 CLI、账户回测、复盘、因子、VPA 和 Web；雪球 Cookie 命令保留为零 I/O 弃用提示，不再需要雪球 Cookie。
- **Prep/Auction 报告与快照**：规范 Skill 报告结构，修复建议仓位预算、主线角色映射、严格 T-1 计划校验及历史反馈口径。Premarket 无法证明昨日计划或计划晚于 09:25 写入时，只允许观察。
- **历史重算标记**：prep 与 auction 快照记录重建时间并保留原始写入时间；重新计算不改变 auction 强度及排序。
- **真实开盘反馈**：真实 09:25 成交数据用于额比与量比，价格冲突或历史证据不足时保持未知，不使用虚拟盘口值替代真实成交。

### Fixed
- 修复零仓位市场仍推荐建仓、建议仓位总和超过市场上限、主线角色与候选角色冲突，以及跨交易日使用陈旧计划的问题。
- 修复缺少当日扫描时默认重写上一交易日复盘、辅助成交证据被误当成完整 prep 资产、以及日 K 原始价格口径混用导致的反馈错误。

## [0.8.2] - 2026-11-15

### Added
- **用户策略 Workspace**：新增 `workspace init|check` 与 `strategy list|current|use|validate` 两个顶层命令组。workspace 独立于 site-packages，**显式 init 才创建**，含 `workspace.json`（内容 `revision` CAS，冲突保留原文件）、`strategies/<slug>/`、`helpers/`、`factors/`、`snapshots/`；路径优先级 `--workspace` > `DQ_WORKSPACE` > 本机登记（`DQ_DATA_DIR/workspace-selection.json`）；未初始化时所有内建行为不变。
- **稳定策略 SDK `dragon_quant.strategy_sdk`**：只读 `StrategyContext` 与 `StrategyIntent`（买入 / 退出意图、解释、排序建议、建议仓位）；随包提供 momentum / meanrev 两个示例策略与 agent 说明模板。T+1、下一可成交事件、手数、费用、涨跌停与同 code 幂等仍由系统执行层强制，策略返回值不可绕过；`exit_fraction` 只接受 0.5 / 1。
- **统一策略运行时**：`review_account/strategy/runtime.py` 以 Adapter 把内建规则包装成同一接口（逐位复用 `evaluate_buy` / `evaluate_sell`），用户策略经方向 / NaN / 越界 / 结构校验，非法输出显式失败、不静默退回内建。`buy` / `review-account` 支持 `--workspace/--strategy`；`sell --strategy` 只筛选该归属持仓，不替换退出规则。持仓 `strategy_ref` 冻结开仓策略与参数：切换只影响新开仓，旧持仓按开仓时版本退出，无 ref 的旧持仓走 legacy 内建。
- **Web `/strategies` 页与只读 API**：新增 `GET /api/strategies`、`GET /api/strategies/current`、`POST /api/strategies/selection`；页面展示内建 / 用户归属、校验状态、当前选择、参数、源码指纹、因子覆盖与最近回测摘要，并可「用于新开仓 / 按此策略新建回测」。默认只读；`dashboard --workspace-writes`（或 `DQ_DASHBOARD_WORKSPACE_WRITES=1`）显式启用 Web 选择 / 执行用户策略，用户代码在独立本地 worker 子进程运行，HTTP 进程不导入用户代码。
- **workspace 用户因子**：`factor build/query/list/eval/export` 支持 `--workspace`；用户因子命名 `ws_<short>.<local>`，注册表校验重名 / 悬空依赖 / 环路。`factor list --workspace` 与 Web 因子页只读 AST 静态元数据（字面量 `SPECS`），**不导入不执行用户 Python**；已构建值可经 `/api/factors/values` 查询，名称校验用静态白名单放行、版本仍由注册表解析。
- **策略参数表单**：策略参数 schema 增加 `label / help / unit / step` 与类型 / 有限性校验；前端 `ParamField` + `strategyParams` 按 schema 渲染数字 / 整数 / 布尔输入；参数优先级 descriptor 默认 < workspace 保存值 < 本次显式参数，保存只影响未来新开仓。
- **研究实验接入冻结策略**：`research experiments run` 在基准 run 记录 `strategy_ref` 时真正执行该策略的冻结运行时，报告写入 `frozen.strategy_ref`（身份 / 参数 / 因子版本），支持 `--strategy-param k=v` 变体。

### Changed
- **`factor build` 默认构建全部注册因子**（内建 + 当前 workspace 用户因子）：`default_enabled` 降级为 **deprecated / ignored** 兼容元数据，不再控制 build 或默认模型；`--all` 变为与默认等价的兼容参数，仍与 `--only` 互斥；`engine.build_date(names=None)` 同样构建全部。构建全部只表示物化数据：策略仍只读 `required_factors`，默认模型改用冻结常量 `DEFAULT_MODEL_FACTORS`（原 `default_enabled` 精选集，排除 `five_dim_composite`），新注册因子不会自动进入模型。默认构建纳入 `fin_*`：无本地财务原始数据时仍零网络、按 `missing_source` 落审计。
- **因子页重做**：删除「默认启用」列，新增「归属」（系统内建 / Workspace）并把 `source` 明确为「数据来源」；工具栏支持名称 / 标签 / 说明搜索、归属与数据来源筛选、清空筛选与「筛选结果 N / 共 M」；注册表复用共享 `PaginatedDataTable`（默认 10 条 / 页，超过 10 条才分页，筛选变化回第 1 页）；点击行（或 Enter / Space）只同步顶部查询因子，不自动发请求。
- **因子 Web API**：`/api/factors` 移除 `enabled` / `enabled_only`，新增 `origin`（`builtin` / `workspace`）与 `owner`；内建与 workspace 静态元数据按 name 去重稳定排序；未初始化 workspace 只列内建，损坏 `workspace.json` 显式 500。
- **CLI 人读输出**：`factor list` 删除「默认」列；`factor build -h` 说明默认构建全部、`--all` 为兼容等价；`factor list --json` 保留 `default_enabled`（deprecated / ignored）以兼容既有脚本与数据库列（不迁移）。
- **Agent Skill 扩到十一类能力**：新增 workspace / strategy 路由与 `references/workspace.md`；安全分级覆盖 `validate`（T0）与 init / use / Web 选择（T1），研究 / 实验成功不自动切换活动策略。
- **覆盖映射**：coverage-map 同步为 **78 个 parser 节点 / 21 个顶层命令**；E2E scan golden 的版本字段改为 `<DRAGON_QUANT_VERSION>` 占位并在比对时解析，版本升级不再引起 golden 漂移。

### Fixed
- 独立入口与 skill `min-cli-version` 断言改为跟随当前元数据，不再硬编码 `0.8.0` / 固定版本字符串。
- 策略参数保存与 Web 选择补全错误处理：非法参数类型 / 非有限数 / 越界步长显式拒绝；workspace CAS 冲突 Web 返回 409、CLI 非零退出。

### Docs
- 新增 `docs/agent/workspace.md` 与方案 `docs/solutions/2026-11-11-workspace-bs-strategies.md`；`factor` / `trading` / `development` owner 文档、`README.md` 与 skill references 同步 workspace、用户因子、策略冻结与全量构建语义。

## [0.8.1] - 2026-11-08

### Fixed
- `publish.sh` 输错发布密码时不再让原始异常冒泡：错误口令下 openssl 解出垃圾字节，`subprocess` 的严格 UTF-8 解码在 `returncode` 判断前抛 `UnicodeDecodeError` 绕过 `except ReleaseError` 裸冒 traceback。改为字节捕获 + 先判 `returncode` 再解码，解密失败统一收敛为「密码错误」干净报错（exit 1）；padding 巧合解出的垃圾按 `pypi-` 前缀拒收，不送进 twine；`main()` 顶层补兜底，未预期异常打印阶段与 `--resume` 提示。

### Changed
- `scan` 与 `data kline/minute` 个股链路去雪球，统一走 TDX（无 Cookie）：`_get_trade_date` 删雪球 600519 兜底；Phase B/C/D 个股日K与分时删雪球回退；5 日去重日历由雪球平安银行日K改为 TDX 上证指数日K（`tdx_trade_dates`），TDX 失败时 fail-open 不施加去重门；`data` 门面默认 source 改 `tdx`，未知 source 显式 `ValueError` 不再静默落雪球；CLI `quote`/`batch-quote` choices 收敛 `tencent`。雪球保留给 `review-account` / `prep` / `vpa` / Web benchmark 老链路（`fq_type` 复权口径独立）。

### Added
- Skill 新增 `references/schedule.md` 定时任务引导：scan→prep→auction→premarket 跨时点依赖链的 cron/launchd 编排模板（flock 防重入、独立日志）、时间窗表（以各命令运行时门禁为准）与 Agent 行为契约（显式触发 + 会话结尾主动建议一次；只生成配置不代写 crontab；`buy`/`sell` 资金操作红线不出无人值守模板）；README 新增「每日自动化」入口。npm / Skill 版本升至 `1.0.2`。

## [0.8.0] - 2026-11-08

### Added
- **只读研究 Facade `research`**：新增顶层命令 `dragon-quant research`（`datasets` / `schema` / `query` / `scan-quality` / `account` / `signals` / `snapshots` / `strategy` / `experiments list|show|run`）。17 个显式数据集、`research_v1` JSON envelope、注册表白名单过滤器、稳定分页 cursor 与可解释空态；全程本地、不构造 provider、不建目录/库/schema/sidecar/cache。
- **严格只读连接**：`infra/storage/readonly.py` 统一 `mode=ro`；非空 WAL 且无安全 sidecar 时返回 `readonly_unavailable`，不回退写连接、不用 `immutable` 丢弃已提交事务。
- **共享研究用例**：scan-quality 纯计算从 Web presenter 迁至 `research/scan_quality.py`，CLI 与 Web 复用同一实现；账户对照实验从 Web 路由提取为共享用例（冻结期初/上游、进程级单飞、异常释放）。
- **`review-account --json` 执行回执**：只新增 JSON 输出（`run_id` + 区间/汇总），人读默认格式不变；供 Agent 取得真实 run_id 后读回。
- **只读盘前预案 `premarket`**：新增 T0 顶层命令 `dragon-quant premarket [--date D] [--json]`，只读 `assets.db`（`mode=ro`、零 DDL、零 WAL/SHM sidecar、无 provider / 网络 / 重算 / 新表），完整嵌入严格早于 T 的最近 `prep_snapshots.result_json` 与 T 日 `auction_snapshots.analysis_json` + 存储 meta；输出 `premarket_sc_v1`（五个时点分离、`strictness=latest_strictly_before` + `proven_gap`、三锚投影、候选 join、行动上限、数据质量）。缺 prep / 缺竞价 / 损坏 / 未到 09:25 / 周末 / 旧 schema / 配置混合均结构化降级并 exit 0；参数错误 exit 2、运行错误 exit 1。
- **`bs-eval` 与 `/bs` 策略页**：对全部 `dragons_v2` 逐龙头回放四类买点与十条卖出规则，双口径入场（宽松=信号日最低价 / 严格=引擎成交价）+ 买后/卖后 5 日窗口指标，落库 `bs_runs` / `bs_signals`（幂等增量、`--force` 全量重算、策略哈希变更自动重算）；新增 `/bs` 页面（策略说明卡 + 汇总卡 + 买/卖列表），`dashboard` 启动后台自动增量生成（`--no-bs-autogen` / `DQ_BS_AUTOGEN=0` 可关），「重置买点」触发全量重算；子进程委派，Web 保持零写库。
- **Web 面板 `dashboard`**：新增长驻命令与只读 FastAPI 后端，P0 五页（总览 / 扫描 / 因子 / 复盘 / 账户）后扩展为八页（新增 `/auction` 竞价、`/bs` BS 策略、`/research` 研究）；`[web]` 可选 extra（fastapi + uvicorn），首次调用交互式安装，非 TTY / 失败降级为手动指令。
- **面板内运行入口**：新增 `/api/runs/{job}` 的 spec / eligibility / status / POST（参数白名单、Origin 校验、共享单飞、服务端复检），扫描 / 复盘 / 竞价三页提供快捷与自定义按钮，禁用时渲染原因；子进程执行，Web 层不写库；交易日复用 TDX 日历并按日缓存（15:05 前不采信「今日缺席」），失败降级工作日口径。
- **账户增量回测**：`POST /api/account/runs/incremental` 以选中记录为基准续算持仓/现金/连亏/峰值，生成新记录并自动选中；`review_account_runs` 新增可空 `base_equity` 列（幂等迁移），基准线改用 `base_equity or initial_cash`，旧记录逐位不变。
- **`stock_daily` 计划候选扩池**：`prep` 采集清单改为详细池 ∪ 近 10 个有快照交易日计划候选（池 code 存 120 根、扩池独有 code 存 20 根），修复出池后日 K 断更导致的 `missing_bar`；新增 `assets backfill-stock-daily [--dry-run] [--days N] [--codes]` 按 code 合并补采，不篡改历史行。
- **只读查询端点**：`GET /api/prep/calendar`、`GET /api/prep/{date}/review-context`、`GET /api/auction/calendar`、`GET /api/auction/{date}/effect`、`GET /api/scans/{id}/logs`、`GET /api/dragons/{trade_date}/{code}/performance`（入选后表现，宽松入场、窗口至最新有效日 K）、`GET /api/dragons/trade-dates` 增加 `items` 全量（`preview` 前三兼容）。
- **Agent Skill 交易日助手**：默认命令面由 15 个顶层命令收敛为七类白名单，随后逐版扩到十类（新增盘前预案 / 可视化面板 / 研究读回与对照实验）；新增 `references/reports.md`（prep 九段 / auction 七段）、`operations.md`、`safety.md`、`premarket.md`、`evidence.md`、`research.md`、`datasets.md`，未开放能力统一走固定话术 + issue 链接。
- **多 Agent 安装与交互多选**：安装器新增 `codex` / `openclaw` / `hermes` / `deepseek` / `pi` 五个 harness（保留 `claude-code` 默认与 `agents` 别名），支持 `--agent a,b`、`all`、项目级 / 用户级路径与三个官方 env 覆盖；裸 `npx dragon-quant-skills install` 在 TTY 下弹出六 harness 多选菜单（`↑`/`↓`、空格、`a`、Enter、`q`/`Ctrl+C`，取消 exit 0 零写入），`--agent` / `--json` / 非 TTY 完全跳过。

### Changed
- **`web_ui` 后端重写**：由 stdlib `http.server` 改为 FastAPI；`web_ui.start_server` 降级为 deprecated 薄壳，`review --ui` / `review-account --ui` 仅保留为弃用别名。
- **前端重做**：Kraken 暗色终端风 + system / light / dark 三态主题（首次绘制前内联设置 `data-theme`，无闪烁）；新增极简 pathname 路由与 AppShell，`vite base` 改为 `/` 以支持 `/scans/<id>` 深链；收益语义统一红涨绿跌（权益曲线分段着色），2K 以上取消 1600px 宽度上限。
- **dashboard 排版与语义**：统一 `html{font-size:14px}` + 六个 `--text-*` 令牌，可见文字最小 1rem；语义色收敛为 `danger/warning/normal/positive`（+soft/line/text），A 股 `up/down` 独立；复盘/竞价拆分，`/prep` 只保留盘后复盘（固定六段），删除原始 JSON 调试块（API/CLI 仍可查）。
- **近几日榜单**改读**原始扫描真龙榜**（`scans_v2` + `scan_stocks_v2`），展示被 `dragons_v2` 5 日去重排除的当日真龙；总览表 / `/api/summary` / 回测池仍只读 `dragons_v2`，5 日去重不变。
- **账户增量语义**：全量回测落库终点收敛到实际最后快照日，原始请求日写入 `run_meta`；run 与快照/交割单/持仓/事件同一事务提交，子表失败整体回滚；增量改为在基准 run 上原地追加（推进 `date_to`、整条重算、`run_meta.incremental_segments`），不新建 run。
- **盘前作战卡模板 v2**：`references/premarket.md` 改为按交易时间线的盘前作战卡（一页结论 / 市场与主线剧本 / 主线与角色地图 / 候选逐只作战卡 / 09:15–15:00 逐时点检查表 / 持仓与退出 / 不做什么与盘中更新纪律 / 盘后归因）；市场层三向剧本仅作叙述，动作仍只取个股 `allowed_actions` 与 `action_ceiling` 交集；09:25 前只出无竞价版并主动建议，09:25 后先检查竞价状态，缺失时建议运行 `auction`（T1，需本轮确认），不自动运行、不自动 `--force`。
- **存储只读 API**：`get_previous_prep_snapshot` / `list_auction_snapshots` / `dragons_mirror.list_dragon_trade_dates` 增加向后兼容的 `readonly=True` 路径（`_connect_readonly`，`busy_timeout=5000`，跳过 schema 建表）；默认行为不变。
- **资产日历**：按月分组（组间加大间距），图例改为「无（灰）/ 缺失（黄）/ 完整（绿）」文字化；三态 + 合法缺席豁免，所有日期可点击，完全缺失日返回 200 与全部应有资产缺失。
- **发布流程加固**：`scripts/publish.sh` 改为薄壳 + 标准库编排（版本经 argv、隔离构建/测试/包边界校验、精确提交、`HEAD:branch + vX` 原子推送、dry-run 零凭据零远端写入、`--resume` 校验工件哈希与远端事实）；`scripts/publish-skill.sh` 增加版本契约（package/skill/min-cli）、Python/Node 测试、`npm pack` 白名单与本地安装冒烟，同一 tarball 发布，临时 npmrc 0600 并全路径清理。
- **版本**：Python `0.8.0`；npm / Skill `1.0.1`；`metadata.min-cli-version` `0.8.0`。coverage-map 同步为 70 个 parser 节点 / 19 个顶层命令。

### Fixed
- `high_num` THS 打包值（如 `0x50005`）导致最高板显示为 327685：新增 `dragon_quant/infra/board_height.py` 共享纯解析器（`days = v>>16`、`boards = v&0xffff`，校验 `1 <= boards <= days <= 99`），5 个调用点统一接入；旧快照在 dashboard 展示解码板数并标「需重算」，不自动重算、不写库。
- 龙头明细与「入选后表现」在 `dragons_v2` 缺行时回退当日原始扫描贡献（五维经 `scan_stocks_v2`，绩效仅需扫描入选记录存在），两处都无才 404。
- `partial` 拆分 `partial_window`（窗口未走完）与 `partial_missing_bars`（停牌/缺 K 线）；CLI 汇总单列 `partial`，`failed` 只统计真错误；「待回测」只统计窗口已成熟且无严格结果的记录，未成熟进 `derived_pending_immature`。
- 账户回测落库原子性与增量续算修正；增量成功后前端显式刷新详情（runId 不变），旧版增量记录明确拒绝。
- research 收益/回撤/胜率 9 个字段统一为百分比点（1.0=1%）；prep `--code` 改为结构化股票身份匹配，未知旧结构显式 `code_filter_unsupported`。
- 严格只读连接在非空 WAL 缺 `-shm` 时直接 fail-closed，不再由 `mode=ro` 创建 sidecar；有 `-shm` 才读 WAL，无 WAL/SHM 才用 `immutable`。
- account/experiments/strategy 专用入口统一 `database_missing` / `table_missing` / `schema_mismatch` / `run_not_found` 与损坏 JSON 降级；实验列表有界分页且默认省略大 report，账户账本达上限标 `ledger_truncated`。
- 发布 `--resume` 校验 repo/base/release commit/branch、upstream（固定 `origin/<branch>`）、origin push URL 指纹、本地与远端 tag（含 annotated peeled）与工件 SHA256；旧状态缺 upstream/指纹 fail-closed；上传恢复按注册表文件名+sha256 只补缺失。
- E2E `test_g2_version_matches_package_version` 改为从 `dragon_quant._version` 读取版本，不再硬编码。

### Docs
- `docs/agent/development.md` 增补 research 契约、Skill 白名单、发布流程与 dashboard 双进程本地开发流程（后端 8765 + Vite 5173、`server.proxy`、macOS `localhost` 与 `dist` 两个坑）；`scan` / `factor` / `trading` / `review` / `bs_eval` / `prep-auction` / `assets` owner 文档同步。
- 新增 `docs/agent/bs_eval.md`；归档 BS 策略页 / 自动生成 / `stock_daily` 扩池、dashboard v2 主题、web_ui 重构等方案。
- README 重写为「交易日闭环 + 快速开始 + AI Agent + Web 面板 + 方案设计」五段式，新增 Dashboard 巡览 GIF 与扫描截图。

## [0.7.4] - 2026-10-30

> 草稿：覆盖 README 展示修正；合入 main 并完成版本提交后补记版本依据。

### Fixed
- 修复 PyPI 项目页无法显示 `scan` / `review` 截图的问题，图片引用改为与项目图标一致的 GitHub Raw 绝对地址。

### Docs
- 将「快速使用」移至「稳定性说明」之后，并同步调整 README 目录顺序。

## [0.7.3] - 2026-10-30

> 草稿：覆盖 `v0.7.2`（`e22d783`）至 `95e4580`，包含 MR #31～#33 与 `feat/auction-op` 后续提交；合入 main 并完成版本提交后补记版本依据。

### Added
- **review 双口径回测与面板筛选**：保留宽松最低价口径，新增严格开盘价口径及 `dragon_review_strict` 侧表，支持 `review --recompute-all` 历史双口径回填；回测面板同时展示双胜率，收益、回撤、状态筛选、排序、表格与指标卡片可统一切换严格/宽松口径，且卡片与筛选后的列表保持同源。
- **prep 六维决策与次日策略**：快照升级至 `version=0.8`，新增 `review_candidates` 六维评分、闸门、仓位与 `strategy_context` 明日操盘契约；支持 T+1 计划反馈、盘中冻结刻度对照和结果归因。`review_candidates` 成为唯一权威，`candidates[]` 仅保留同结果兼容投影。
- **auction 强度分析 v2 与盘中预案**：围绕 09:20–09:25 重建五维评分，分离强度、风险事件、数据质量与模型验证状态；新增 `auction_sc_v1` 条件化观察动作、17 个竞价因子及完整证据/配置血缘，缺失数据不再以 0 或中性分冒充有效结果。
- **决策结果回测**：新增只读 `factor decision-review --source prep|auction`，按决策分组统计 1/3/5 日扣费净收益、方向命中、覆盖率与分位指标，保留逐样本账本、版本过滤、剔除原因和小样本质量提示，不要求预先执行 `factor build`。
- **派生数据安全清理**：新增 `assets purge-derived`，默认 dry-run，`--apply --yes` 后在单事务内清理 prep 快照及相关派生因子/模型快照；支持按日期升序重放 prep、重建因子并复核决策结果。

### Changed
- **auction 重复执行改为快照优先**：当日已有可用快照时直接返回只读结果，零采集、零评分、零业务写入；`--force` 用于强制重采，`--recompute` 用于离线重算，两者互斥，损坏快照按行隔离并支持回退。
- **prep 下游候选语义统一**：`auction` / `buy` / `review-account` 直接消费 `eligible ∧ position_pct > 0` 的复盘候选；有效决策空池不再回落旧算法，旧 `prep_composite` / `prep_verdict` 因子退役。
- **项目结构按业务与基建边界重组**：收敛 `scan` / `review` / `review_account` / `vpa` 功能入口，provider、storage、factor、assets 统一迁入 `infra`，CLI 经 `commands` 分发；Python 测试迁入包内，建立覆盖 53 个 parser 节点、15 个顶层命令的全量离线 E2E 与真实数据隔离门禁。
- **README 面向人类读者精简**：突出多维量化龙头识别定位、稳定性、scan/review 截图与快速使用；完整命令参数改由 CLI `-h` 和模块文档承担。

### Fixed
- 修正 auction 正式开盘价、虚拟匹配量、未匹配方向与换手单位口径，避免错误行情语义进入评分。
- review 取消默认 20 个交易日回测上限，并修复默认 Web UI 端口占用时的启动回退。
- 清理现有检查范围内的类型错误，补齐架构、文档与离线行为回归门禁。

### Docs
- `AGENTS.md` 拆分为根约束与按需加载的模块文档，统一父级工作流来源；归档本轮架构、prep、auction、review 与决策回测方案。

## [0.7.2] - 2026-10-24

> 草稿：覆盖 `feat/skills` 分支的 `d71abcb` 与 `96dadc8`；合入 main 后补记 MR 编号。

### Added
- **Agent Skill 包（issue #29）**：新增单主 skill `skills/dragon-quant/`（`SKILL.md` + `references/{commands,outputs,playbooks,operations,safety}.md`）与根目录零运行时依赖安装器 `dragon-quant-skills`（`bin/` + `lib/`，Node ≥22.20）。`npx dragon-quant-skills install|doctor|uninstall` 默认安装到项目 `.claude/skills/dragon-quant`，`--global` 才写用户目录；manifest + 内容哈希做幂等/升级/冲突/卸载保护，`--force` 先备份。安装器与 Python CLI 诊断解耦：CLI 缺失只警告，`doctor` 才失败。skill 只做路由/预检/解读/异常/写操作门禁，不复制评分权重、策略参数或表结构；安全矩阵覆盖全部 15 个顶层命令。新增 `test/*.test.mjs` 与 `tests/test_skill_{package,content,routes}.py`，含 `npm pack` 白名单与本地 tarball E2E。npm 包已发布，官方 registry 与 npmmirror 的仓库外 `npx` dry-run 均已实测；通用 `npx skills add` 与 Windows 路径未实测。

### Docs
- **main–execute 自审工作流**：`AGENTS.md` 引入两角色阶段门禁（阶段 0 → 1 → 2 → 3 → 3.5），明确任务包、单次验收、self-review 门禁、节点报告与快速通道；新增对应方案文档。

## [0.7.1] - 2026-10-24

> 草稿：覆盖 `v0.7.0`（`f051fbd`）之后 `feat/factor-framework` 分支的 9 个提交（`4d58519..80668c7`）。因子层与资产同步均为**默认零影响**，升级后 `scan`/`review` 行为与 0.7.0 等价；但因 `prep` 窗口与候选池读源变更，历史回测结果不可直接与 0.7.0 比较。

### Added
- **量化因子框架（P0–P2）**：新增 `factors/` 包与 `factor` CLI 全家桶（`build`/`list`/`query`/`status`/`export`/`eval`/`fin`）。P0 以只读方式迁移五维 7 + vpa 5 共 12 因子到 `assets.db` 的 `factor_values` 长表（主键 `(trade_date, code, factor_name, factor_version)`，缺失即无行，绝不写 0/中性分），带内容哈希版本、`canonical_scan` 同日归并与 `recorded`/`derived`/`asof` 三套 PIT 语义；P0.5 打通 TDX 财务链路（`providers/tdx.py` 财务接口、`fin_*` 五表追加式 vintage 账本、法定截止日三桶 PIT、6 个财务因子默认关且 fail-closed 校准）；P1 提供 `factor export`（`date × code` 矩阵 + `.meta.json` sidecar、当日截面清洗）与 `factor eval`（RankIC/ICIR/Newey-West/分组/换手/覆盖率，`--pit-policy strict|research`）；P2 加入决策接入 `factor_ranking_enabled`（默认关，关闭时排序逐位等价）与 `EqualWeightRankModel` 模型快照、`sharpe_ratio`、`industry_exposure`、`compare_strategies` 因子 A/B 门禁。
- **prep / auction 因子化（P1.5）**：新增 prep 族 7 因子（verdict/composite/high_days/t_pct/t_turnover/limit_up_suc_rate/in_pool_today）与 auction 族 8 因子（strength/is_weak/direction/rank + 四维子分），全部 `default_enabled=False`、`pit_rule=derived`；因子注册表 18 → 33。`unverified`/明细缺失/真实否决路径按哨兵语义不写行，避免把未验证数据当有效信号。
- **`assets.db` 全表云端同步（M6）**：同步范围从 prep/auction 扩展到 `assets.db` 全部 15 张表（含 5 张 `factor_*` 与 5 张 `fin_*`），由 `assets_sync/tables.py` 的 `TableSpec` 注册表驱动 13 张表、14 个同步单元（`fin_report_files` 拆为元数据与原始 blob 两个单元）；新增 `date` / `fin-YYYY-MM-DD`（period）/ `finraw-*`（period_raw）/ `static-<domain>` 四类分区；`pull` 对新表改为行级合并（缺则补、冲突需 `--force`），`fin:report_raw.raw_blob` 走 NULL-fill；`status` 新增 `dates_drift` 弱信号与 `tables` 覆盖图。
- **`dragons` 镜像与 5 日复盘窗口**：`assets.db` 新增 `dragons` 表（与 `dragons_v2` 同构），写门面采用「锁内主写 dragon.db → 锁外 best-effort 镜像」，失败只告警不回滚主写；新增 `assets backfill-dragons [--from/--to/--dry-run/--prune/--json]` 幂等回填与逐日对账（`stale_dates` 单向下限）；`prep` 复盘窗口由 3 个交易日扩为 5 个，快照升至 `version=0.6`，旧资产按 `dragons_window_stale` 自动升级。
- **`factor build --all`**：一次性构建全部注册因子（含默认关因子），与 `--only` 互斥（exit 2）；无本地财务数据时跳过 TDX 日历加载，保持零触网。
- **测试隔离基建**：新增 `tests/conftest.py`（pytest 启动时把 `DQ_DATA_DIR` 重定向到临时目录）与 `tests/support.patch_storage_dbs()`（同时隔离 dragon.db 与 assets.db 连接），并补 `tests/test_isolation.py` 回归覆盖。

### Changed
- **候选池读源切换到 `assets.db.dragons` 镜像**：`prep` 采集器、`review-account` / `buy` / `sell` 回退池、`auction` legacy 池、`prep` 默认日期解析统一读镜像；`--source v1` 例外仍回源库，`review` 回测 / `dragons` CLI / Web UI 继续读 dragon.db。
- **回测基线变更**：`prep` 窗口 3 → 5 个交易日，`candidate_lookback_days` 默认值同步 3 → 5，历史 run 与新基线**不可直接比较**；复现旧基线需显式传 `candidate_lookback_days=3`（prep 命中路径不受该参数影响）。
- **`assets status` 输出语义**（脚本侧 breaking）：`not_synced` 恒为 `{}`（原按来源列出未同步项），新增 `summary.dates_drift` 与 `summary.tables`。
- **`assets push` 状态文件升级**：`state.json` 由 schema 1 迁至 schema 2（按 `(分区, 来源)` 记录水位与条目集合），旧状态在线迁移；`date` 分区 manifest 仍写 schema 1，其余分区写 schema 2。
- **`factor build` 默认集合**：不带 `--only` 时只构建 `default_enabled=True` 的因子，默认关因子（全部 `fin_*` / `prep_*` / `auction_*`）必须显式指定。
- **依赖约定**：`AGENTS.md` 解除「仅标准库」约束，改为「许可证 MIT 兼容 + 活跃维护 + 文档同步」三条底线（因子层零新增运行时依赖，pandas 仍由 tmdx 传递）。

### Fixed
- `scan` 交易日判定改为 TDX 上证指数（`SH000001`）优先、雪球降级兜底，消除每次扫描固定两次访问雪球导致的 Cookie 过期告警；全链路失败时补 stderr 提示，不再静默回退自然日。
- 单测写穿真实 `assets.db`：`save_dragons` 新增镜像 fan-out 后，只 patch `db._connect` 的用例把脏数据写进开发者真实库（清理 16 行孤儿并回填 285 行）；现已通过双连接隔离 + 进程级 `DQ_DATA_DIR` 重定向根治，并补回归测试。

### Docs
- `README.md` 增加居中图标与 6 枚 shields 徽章（PyPI 版本、Python `>=3.10`、License、下载量、Stars、稳定度），新增「成熟度声明」（当前仅 `scan` 与 `review` 稳定，其余功能处于探索验证阶段）；文档相对链接改为 GitHub 绝对地址，修复 PyPI 渲染无法打开的问题，评分规范链接同步到归档路径。
- 归档因子框架调研/方案、`assets.db` 全表同步方案、dragons 镜像与 5 日窗口方案；`AGENTS.md` 增补「算法演进约定」段（新增/修改选股与买卖规则前先查因子注册表）。

### 升级提示
- 首次升级到 0.7.1 后**必须执行一次** `python -m dragon_quant assets backfill-dragons`：`prep` / `review-account` / `buy` / `sell` / `auction` 已改读 `assets.db.dragons` 镜像，镜像缺行会触发 `DragonsMirrorStale` / `DragonsMirrorEmpty`。可先跑 `--dry-run` 体检（`missing_rows` / `orphan_rows`）。
- 就地 `pull` 后如需收敛，用 `assets backfill-dragons --prune`，不要在镜像上手工删行。
- 因子层保持默认关闭：不显式设置 `factor_ranking_enabled=True` 时排序与 0.7.0 逐位等价；`factor_values` 需自行 `factor build` 才有数据。

## [0.7.0] - 2026-10-22

> 草稿：覆盖 v0.6.2（`a94a907`）之后 `feat/reviewa-account-op` 与 `feat/assets-sync-m2` 分支的全部变更（提交 `3610e98`…`533df8d`）。按记录口径，合入 main 并完成版本提交后补记日期与 MR 编号。

### Added
- **盘后复盘 `prep`**：两段式架构（采集段按注册表逐类采集原始资产 → `assets.db/prep_assets`，计算段为资产纯函数 → `prep_snapshots`），默认增量语义（全健康零采集 / 失败补采 diff / `collection_report` 逐条合并），`--recompute` 用已存资产离线重算、`--force` 重采全部可采资产；复盘窗口为含 T 的近 3 个交易日龙头并集；资产覆盖 THS 涨停原因/题材主线、市场宽度五合一、昨日涨停溢价/晋级交叉、主力净额、巨潮公告、宏观扰动（日经225期指/富时A50 同日口径 + 美债10Y/黄金 T-1，TDX 扩展行情主链路 + Yahoo 回退）；逐只参与判定 `strong/light/ignore/unrated` + 维度明细；CLI 默认输出 4 行买入摘要（是否建议买入/仓位/等级/理由）+ 逐只标的清单；当日运行门禁 ≥16:40（A50 日盘收盘 + 缓冲），历史日 `same_day_only` 资产不补采按缺失降级。
- **集合竞价 `auction`**：采集 T-1 prep 推荐标的（strong/light；推荐集为空/快照缺失自动回退最近 3 日龙头并集，输出 `fallback_reason`）的当日竞价盘口与行情快照，落 `auction_assets`；四维加权强度评分（方向/供需/量价/末段抢筹 + 否决闸门）写 `auction_snapshots`；`--recompute DATE` 零触网重算；仅当日 9:25 后可采、无历史回看。
- **数据资产云端同步 `assets`**：`doctor`（门槛 A：PUT/GET/HEAD/LIST/DELETE + `x-amz-meta-*` 元数据回环）+ `push`/`pull`/`status`/`verify`（S3 兼容 R2/B2，自研 SigV4 签名，零新增运行时依赖）；云端布局 `blobs/<date>/...json.gz` + 每日 manifest（覆盖写、哈希身份为未压缩规范化 JSON）；`state.json` 增量水位 + 跨平台进程锁使 push 幂等（无变化零上传，仅采集时间变化只重写 manifest）；pull 默认 dry-run、内容冲突默认只报告不覆盖（`--force` 才覆盖、`--target-dir` 隔离恢复、新插入行还原源端 `created_at`、auction 远端 quote 为 null 不抹掉本地值）；凭据 `<DQ_DATA_DIR>/secrets/assets_sync.json`（0600）+ `DQ_ASSETS_*` 环境变量覆盖，凭据不进仓库/日志/manifest/state。M5（launchd 定时调度）尚未实现。
- **买入链路增强**：候选池由 prep 快照驱动（`verdict=ignore` 出池，快照缺失/推荐集为空回退 3 日真龙并集）；买入 P/A 三值优先级排序（tier → 综合分 → 买点得分 → 代码）与竞价否决（`auction_ranking_enabled`/`auction_veto_enabled`，均默认关、可按买点豁免）；`buy` 首行输出建议仓位（仅参考不参与下单），`--json` 输出四类买点逐条诊断 `checks`（passed/failed/pending/window_closed/unavailable/skipped）；`buy`/`sell` 新增 `--force` 放行午间休市与已收盘时段回放（09:30 前仍拒绝，不伪造收盘价成交，落库标记 `"forced": true`）。
- **策略与风控**：择时与仓位（复盘情绪 → sizing/禁买、组合风控日级熔断/净值回撤降仓/连亏降仓、`soft_time_stop`/`hard_time_stop` 时间止损、分级/ATR 移动止盈——除龙回头外均默认关，`sell_rule_toggles` 逐条开关供消融）；龙回头买点默认开启（显式 `false` 可复现旧基线）；新增首日止损减半 `first_day_stop`（默认关：盘中触及 -3.5% 先卖半仓、灾难线整仓优先、与次日涨停半仓共用唯一半仓腿守卫）。
- **review-account 评估**：已平仓持仓清仓后 5 日窗口指标（`post_exit_max_return`/`post_exit_max_drawdown`，事后评估不参与决策，可越出回测区间，旧记录为 NULL 不回溯）；买点统计 `entry_reason_stats`（四类买点 + 未知 + 合计：笔数/胜率/平均每笔收益/累计贡献），`GET /api/account/positions` 返回 `{data, stats}`，前端新增「买点统计」卡片与清仓窗口两列。
- **scan**：板块口径改为「行业 + 概念 + 地区」三维融合总榜 Top8（TDX `HY`/`GN`/`DQ`，THS 回退同支持三类；领跌 Top20 仍按行业），板块身份 `(source, category, code)`、缓存键按 `source:category:code` 命名空间隔离。
- **数据分级**：历史交易日按 code 三态判定（完整 48 根 5 分 K 严格盘中撮合 / 仅日K整日兜底 / 停牌冻结估值），结果带 `data_quality`、`suspended_codes` 等标记；兜底成交价保守近似。

### Changed
- 最低 Python 版本由 `>=3.9` 提升为 `>=3.10`（`requires-python` 与 `classifiers` 同步，新增 3.13/3.14 声明）。`tmdx` 随之变为无条件默认依赖，移除 `python_version >= '3.10'` 环境标记、空 `[tdx]` extra 及 `warn_if_unavailable()` 中 3.9 分支。Python 3.9 用户不再能安装新版本，将停留在 0.6.2（该版本仍含升级提示）。
- 存储层统一重构：旧 `prep.db` 并入 `assets.db` 并新建 `auction_assets`；数据资产（prep/auction 原始资产 + 算法快照）与 dragon.db 物理隔离，避免被 `storage clear --all` 连带清理；旧 prep.db 与 dragon.db 遗留竞价表保留但不再读写、不自动迁移。
- `buy`/`sell` 执行层完全对齐 review-account（保本线/半仓/影子风控/数据分级），提取 `apply_sell_fill`/`track_peak`/`notional_quantity` 共享原语，两引擎不复制规则；`SignalEngine` 卖出数量按回测首仓同口径冻结，`break_even_price` 与回测精确一致。
- `auction`/`prep` 输出开关统一为 `--json`（移除 `--verbose`，传旧参数由 argparse 以 exit 2 拒绝）；默认模式错误写 stderr 并非零退出。
- `buy` 信号记账改 buy-all（不再择优取第一只），排序只影响 pending 顺序；峰值跨日写回 `buy_sell_signals` 供移动止盈/保本判定。

### Fixed
- 修复 review-account 回测停牌标的缺日K崩溃（停牌按 code 冻结估值、不评估买卖，结果带 `suspended_codes`）。
- 修正 prep 维度碰撞后的 `degraded`/`sources` 归因并加固 THS 回退解析。
- prep 增量提示补充复盘日期与锚定原因说明。

### Docs
- 归档 15 份已消费调研/方案文档至 `archived_md/`（prep/scan/live_trade/auction/cli/assets_sync/review_account 分域），索引登记原路径；资产同步主设计文档因 M5 未实现暂不归档。

## [0.6.2] - 2026-10-13

### Changed
- `tmdx` 从可选依赖（`[tdx]` extra）改回**默认依赖**：`pip install dragon-quant` 在 Python ≥3.10 时自动安装（环境标记 `python_version >= '3.10'`）；Python 3.9 因 tmdx 自身要求被跳过，包仍可正常安装。同时新增运行时控制台提示：缺失 tmdx 时每次 CLI 命令（除 -h/--help/-v/--version）打印建议升级 Python（后续 review-account / buy / sell 将依赖 tmdx），并保留 `[tdx]` 空 extra 作向后兼容别名。

## [0.6.1] - 2026-10-13

### Fixed
- `tmdx` 从必装依赖改为可选依赖（`pip install dragon-quant[tdx]`，仅 Python≥3.10 可用），`requires-python` 由 `>=3.10` 放宽回 `>=3.9`：代码本身在缺失 `tmdx` 时已优雅回退老链路，硬性捆绑会阻断 Python 3.9 环境安装 v0.6.0。

## [0.6.0] - 2026-10-10

版本依据：`v0.6.0` → `159d81c`。

### Added
- 新增通达信 TDX 首选数据链路：`TdxProvider` 基于 `tmdx` 包（通达信 TCP 协议），无 Cookie、无反爬，覆盖板块排行、成分股、K 线、分时与五档行情；主链路失败自动回退老链路（板块链「链级一致」，个股链「endpoint 级」）。
- `tmdx` 设为必装依赖（Python ≥3.10）；指数映射 `SH000001` → TDX `999999`，`000001` 仍为平安银行。
- 新增 `dragons` 命令：从 `dragons_v2` 导出某交易日扫描物化的龙头 JSON，支持 `--date`（`YYYYMMDD` / `YYYY-MM-DD` / `YYYY/MM/DD`，默认最新有数据交易日）与 `--true-only`（仅真龙）；无数据输出 `error` 并以非零码退出。

### Changed
- 接入 pyright + ruff 工具链（类型检查 0 错误、ruff E/F 0 错误），全仓类型收窄与死代码清理。
- 发布流程：`publish.sh` 新增第 7 步，自动从 `CHANGELOG.md` 提取当前版本段并创建 GitHub Release。

### Docs
- `CHANGELOG.md` 补全 0.5.2 / 0.5.3 条目；`pyproject.toml` 增加 `Changelog` 链接指向 GitHub Releases。

## [0.5.3] - 2026-10-09

版本依据：`v0.5.3` → `2413d9d`。

合入记录：MR #21（2026-10-09，`aafe8e0`，`refactor`）。

### Added
- `cookie-fetch` 首次运行自动下载 chromium 内核（走国内镜像），并提供友好兜底提示。（MR #21）
- 补齐 `buy/sell` 与 `review-account` 编排层集成测试。（MR #21）

### Changed
- 移除东财 Provider，数据源收敛为通达信 TDX / 同花顺 / 雪球 / 腾讯；拆分 `db`、`cli` 巨型模块。（MR #21）

### Fixed
- 修复 `buy` 命令未按 code 去重的问题。（MR #21）
- 修复 `cookie-fetch` 缺少 playwright 时友好提示而非抛裸 traceback。（MR #21）
- 修复 Windows 兼容：文件写入补齐 UTF-8 编码，同花顺去除外部 curl 依赖。（MR #21）
- 同花顺取数失败日志去噪，按类别汇总而非逐条刷屏。（MR #21）

### Docs
- README 增加章节目录，快速开始补充雪球 Cookie 获取说明。（MR #21）

## [0.5.2] - 2026-10-07

版本依据：`v0.5.2` → `a26382c`。

合入记录：MR #20（2026-10-07，`e1c4401`，`feat/score-op`）。

### Added
- `buy/sell` 改为纯信号记账，复用 `review_account` 的买卖策略与成交函数（`evaluate_buy`/`evaluate_sell`/`fill_price`/`fee`），不再维护独立模拟账户；`SignalEngine` 复刻两段式决策与峰值跟踪。（MR #20）
- 新增可选「入场质量硬门槛」，默认关闭。（MR #20）
- 未触发买点时给出具体标的与逐条原因；优化买入选股逻辑并友好化 `buy/sell` 时段提示。（MR #20）
- 结构导航由 CODEMAP 切换为 codebase-memory 代码图索引。（MR #20）

### Changed
- `review-account` 与 `buy/sell` 统一到共享交易引擎，去除重复的买卖/成交规则。（MR #20）

### Fixed
- `review-account` 缺失分时数据时按日 K 兜底，恢复多月回测能力。（MR #20）
- 降低资金承接评分饱和并增强事件区分度；修正五维评分偏差并贯通真龙入选约束。（MR #20）

### Docs
- README 添加免责声明；补全主分支历次合并与版本变更记录（CHANGELOG）。（MR #20）

## [0.5.1] - 2026-09-07

版本依据：`v0.5.1` → `6bbaf58`。

合入记录：MR #18（2026-09-07，`4cde291`，`feat/review-refactor`）。

### Added
- 新增 `review-account` 账户级模拟回测，按现金、持仓、交割单和真实交易日推进，保存批次、每日快照、交易、已平仓持仓及决策时间线。（MR #18）
- 新增独立 `/account` 面板，展示持仓、交割单、权益/收益曲线、上证基准、持仓收益汇总和分页；买卖记录保留决策原因与单笔实现收益。（MR #18）
- 账户面板支持填写名称、日期范围和初始资金生成回测批次，提供记录删除、子表清理及首次使用空态引导。（MR #18）
- 新增“分歧买龙”买点：连续缩量一字板首次断板后，用开盘后五分钟 K 线确认承接；盘中数据不足则跳过。（MR #18）
- 新增 `buy`、`sell`、`account` 实盘辅助命令，复用账户回测策略，维护纸上账户与独立持仓/交割单表；支持日期覆盖和严格 T+1。（MR #18）
- 增加龙头数据 SQL 导出快照，便于本地数据备份与复现。（MR #18）

### Changed
- 账户回测支持多持仓、半仓止盈和卖出次日再使用释放现金开仓；候选取近三个交易日真龙池并集，按代码去重并保留更优排名。（MR #18）
- 开盘买点保留贴近 MA5 承接、突破前高弱转强；默认成交额门槛调整为 2 亿，候选综合分门槛调整为 50，分歧买点使用独立的承接确认条件。（MR #18）
- 卖出规则增加首个可卖日更紧的止损、移动止盈、弱势收盘容忍带、完整成本线保本及高开未封板的盘中窗口清仓。（MR #18）

### Fixed
- 回测按真实交易日而非数据库已有记录日期推进，缺候选记录时不回退更早日期开仓。（MR #18）
- 保本价计入买入费用、卖出费用和滑点；避免仅凭日线高低点虚构先盈利后回落的顺序，硬止损保持优先。（MR #18）
- 回测排除尚未收盘的当日数据，区间末未平仓持仓使用最后可得收盘价估值；雪球日 K 回看跨度随请求天数扩大。（MR #18）

### Docs
- 补全账户回测、实盘辅助命令、策略说明和代码地图，并在 README 增加免责声明。（MR #18）

## [0.4.2] - 2026-07-31

版本依据：`v0.4.2` → `18d3f42`。

合入记录：
- MR #16（2026-07-31，`e399865`，`fix/help`）：CLI 帮助与评分器主流程切换。
- MR #17（2026-07-31，`c576b40`，`fix/help`）：版本更新为 0.4.2，无额外业务功能。

### Added
- 增加 Linux 风格的 CLI 帮助提示，统一 `-h`、命令说明、参数分组与使用示例。（MR #16）

### Changed
- `scan` 默认且固定使用五维“识别真龙”评分器；`scorers_v2/` 统一更名为 `scorers/`，`scan_v2` 保留为隐藏兼容入口。（MR #16）
- 主流程、回测和日志默认使用 `*_v2`；保留物理表名与扫描 ID 格式，旧 `*_v1` 仅供显式 `--source v1` 查询。（MR #16）
- 移除旧四维评分器、旧编排分支与废弃的子进程分析入口，统一报告、测试和文档。（MR #16）

## [0.4.1] - 2026-06-28

版本依据：`v0.4.1` → `4669912`。

合入记录：
- MR #14（2026-06-28，`4124a4c`，`fix/score_version`）：评分体系分表、扫描诊断和 Provider 缓存。
- MR #15（2026-06-28，`b114d81`，`fix/score_version`）：版本更新为 0.4.1，无额外业务功能。

### Added
- 扫描元信息、明细、日志和龙头分别采用 `*_v1` / `*_v2` 物理表，使用 `source` 路由与带版本前缀的扫描 ID，避免两套体系互相覆盖。（MR #14）
- `dragons_v2` 持久化真龙标记；`review`、`logs` 和 Web UI 支持按评分体系查询、切换及展示。（MR #14）
- 增加按交易日保存的 Provider JSON 磁盘缓存及 dataclass 还原；新增 `--no-cache` 强制刷新行情缓存，与 `--force` 的结果缓存语义分离。（MR #14）
- 各扫描阶段按板块展示候选明细，按数据源和接口聚合失败提示，区分完整与部分加载成功。（MR #14）

### Changed
- 移除早期 `scorer_version` 并集合并方式，改为 v1/v2 数据、排名、回测状态及五日去重各自隔离。（MR #14）
- 删除评分链路未消费的领跌板块成分股请求；缓存命中跳过限流器，减少重复访问同花顺。（MR #14）

## [0.4.0] - 2026-06-22

版本依据：`v0.4.0` → `d5d3b55`。

合入记录：MR #13（2026-06-22，`f4f966f`，`feat/op-alg`）。

### Added
- 新增 `scorers_v2/` 五维评分：带动性 30%、领涨性 25%、抗跌性 15%、流动性 20%、资金承接 10%，采用四大特征门槛与加权综合判定。（MR #13）
- 新增 `scan_v2` 命令运行五维评分，当时 `scan` 仍保留旧四维路径；增加 CLI 版本参数。（MR #13）
- 新增板块当日原始一分钟分时、近十日历史五分钟 K 线及腾讯收盘盘口字段，为时序比较、封单质量和资金承接提供数据。（MR #13）
- 新增板块黑名单表及 `blacklist` 管理命令；龙头记录当时通过 `scorer_version` 保存与合并评分器版本。（MR #13）

### Changed
- 板块数据由同花顺概念板块切换为行业板块；五维候选从领涨 Top5 行业的当日涨停股中筛选。（MR #13）
- 对全部候选评分，移除固定 Top25 截断；`Candidate.fived_pct` 保存五日涨幅，报告补充封板、带动、跳水和承接事件证据。（MR #13）
- 资金承接强度改为目标拉升与出逃规模同向加分，封单使用腾讯买一量并与同源成交量比较。（MR #13）

### Fixed
- 同花顺排行改用 `zdf` 字段、多页抓取后本地排序并增加 403 退避，修复涨跌排行与分页失效。（MR #13）
- 成分股使用非 AJAX 路径翻页；同日重复入选不再被跨日五日去重条件拦截。（MR #13）

### Docs
- 增加 `/codemap` skill 及根目录、Provider、评分器、日志代码地图；更新 README、AGENTS 与文档同步规范。（MR #13）

## [0.3.1] - 2026-06-17

版本依据：`v0.3.1` → `5fb3be8`。

合入记录：MR #12（2026-06-17，`e1ba718`，`fix/cookie`）。

### Added
- 新增同花顺 Provider，提供当时的概念板块排行、成分股和板块分时聚合五分钟 K 线。（MR #12）
- 增加 CODEOWNERS，main 合入需要代码所有者审批。（MR #12）

### Changed
- 板块数据主链路从东财切换为同花顺；东财 Provider 保留备用，默认不参与扫描。（MR #12）
- Cookie 自动刷新默认仅处理雪球，东财需显式指定；移除不再依赖的 `fix-api` 命令及 API 模板配置模块。（MR #12）

### Fixed
- 改进 Cookie 获取，东财请求按 CDN 节点轮询并通过 DoH 扩充地址池，过滤空响应和网关错误，全节点失效时快速终止。（MR #12）

## [0.3.0] - 2026-06-12

版本依据：`v0.3.0` → `720f91a`。

合入记录：MR #11（2026-06-12，`078ef37`，`feat/review-refactor`）。

### Changed
- Review Web UI 使用 Vite、React、TypeScript 和 Mantine 重构，增加暗色主题、折叠筛选区、日期选择器及版本范围筛选。（MR #11）
- 版本范围按语义化数字和输入精度比较；表格支持红涨绿跌展示并调整买入日列位置。（MR #11）
- 构建产物提交至 `web_ui/dist` 随包分发，Python 标准库服务器托管静态资源，运行期不依赖 Node。（MR #11）

### Fixed
- 静态资源服务增加路径穿越防护，保留原有回测数据和汇总 API。（MR #11）

## [0.2.4] - 2026-06-11

版本依据：`v0.2.4` → `2dd0bf4`。

合入记录：MR #10（2026-06-11，`5292bd2`，`feat/bs-advice`）。

### Added
- 新增独立量价分析模块 `vpa/` 与 `vpa --code` 命令，输出量价健康度、方向信号及判断依据。（MR #10）
- 内置量额灵敏度、趋势量价验证、突破放量验证、量价背离四个插件式因子。（MR #10）
- Review 回测追加个股量价分析，结果写入独立 `vpa_analysis` 表；支持指定数据源、历史天数及 `--no-save`。（MR #10）

### Docs
- 同步量价分析用法、模块结构、数据表与开发说明。（MR #10）

## [0.2.2] - 2026-06-11

版本依据：`v0.2.2` → `750d82f`。

合入记录：MR #9（2026-06-11，`861e778`，`fix/east-cookie`）。

### Added
- 新增 `data cookie-set`，可手动设置东财 push2、push2his 和雪球 Cookie。（MR #9）

### Changed
- 东财请求重构为 curl 主通道与浏览器兜底，改进请求参数、动态 token 获取和重试；push2/push2his Cookie 分域保存。（MR #9）
- 限流支持按 Provider 配置随机延迟，东财接口串行访问；板块五分钟 K 拉取范围调整为领涨 8 个、领跌 20 个。（MR #9）

### Fixed
- 修复 Cookie 刷新遗漏 push2his 域的问题，改进验证完成检测和刷新后的 Cookie 获取。（MR #9）

## [0.2.1] - 2026-06-09

版本依据：`v0.2.1` → `f43f4f7`。

合入记录：MR #8（2026-06-09，`cb98051`，`release-202606280`）。

### Added
- 新增 API 请求模板本地持久化及 `fix-api` 浏览器辅助修复命令，支持模板验证、保存与请求失败回退。（MR #8）
- 扫描保留同日多次记录；`--force` 支持替换同日同 Top N 的旧扫描贡献，并按当日扫描并集重建龙头池。（MR #8）

### Changed
- 限流串行粒度收紧为 Provider 级，避免同数据源不同接口并发触发限制。（MR #8）
- 扩大资金承接历史观察和领跌板块范围，使用同窗口或前移窗口识别虹吸，并补充时序、回撤约束。（MR #8）
- Review 胜率改为已完成回测中“最大收益 >0 且最大回撤 >−5%”的占比，并补充说明。（MR #8）

### Fixed
- 修复抗跌性 K 线排序、日期对齐、前收盘与次日反弹取值，以及连续跳水段错配。（MR #8）
- 龙头写入改用 UPSERT，避免覆盖已有回测字段；改进五日去重统计。（MR #8）
- 修复东财板块成分股请求参数与稳定性、浏览器响应捕获及验证码检测复用问题。（MR #8）
- 修复错误日志重复，统一资金承接降级字段与报告文案。（MR #8）

## [0.2.0] - 2026-06-02

版本依据：`v0.2.0` → `2d4d5f4`（功能合入后升版本）。

合入记录：MR #5（2026-06-02，`2b5b463`，`feat/ui`）。

### Added
- 新增首版 Review Web UI、回测结果表格与汇总统计，提供 `review --ui`、`--ui-only` 及端口选择。（MR #5）

### Fixed
- 回撤统计改为买入日至最大收益出现日的窗口，避免把峰值后的走势计入该次收益对应的回撤。（MR #5）

### Docs
- 更新回测统计口径、历史成绩示例、UI 用法与模块说明。（MR #5）

## [0.1.11] - 2026-06-01

版本依据：`v0.1.11` → `c89fe26`（功能合入后升版本）。

合入记录：MR #4（2026-06-01，`de36db9`，`fix/storage`）。

### Fixed
- 修复龙头入库五日去重对排名提升的处理：同股近期已入选时，新排名更优允许更新，否则跳过，并分别统计更新与跳过数量。（MR #4）

## [0.1.10] - 2026-06-01

版本依据：`v0.1.10` → `ed5a44d`（功能合入后升版本）。

合入记录：MR #3（2026-06-01，`1344725`，`feat/review-report`）。

### Added
- 增加回测结果展示与最大收益对应的持有交易日数 `max_return_hold_days`，数据库查询和输出携带完整回测字段。（MR #3）

### Changed
- Review 日 K 使用不复权价格，改进回测参数及进度结果输出。（MR #3）

### Fixed
- 修复 `review --force` 未绕过回测状态过滤的问题，允许已处理记录重新计算。（MR #3）

## [0.1.9] - 2026-05-22

版本依据：`v0.1.9` → `c91f50d`。

合入记录：MR #2（2026-05-22，`431fdc9`，`feat/get-past-record`）。

### Added
- `scan --date YYYYMMDD` 支持查询历史扫描结果；新增按日期列出扫描记录的数据库接口。（MR #2）
- 指定 Top N 与历史记录不匹配时，提示该日期可用的 Top N 选项。（MR #2）

## [0.1.8] - 2026-05-21

版本依据：`v0.1.8` → `a6e8f36`（功能合入后升版本）。

合入记录：MR #1（2026-05-21，`1018171`，`feat/review-module`）。另含主分支此前于 2026-05-17 合入的 SQLite / review 基础提交 `f9ce2c8`、`f35f50f`、`ef098db`。

### Added
- 完成 SQLite 扫描与龙头持久化、扫描缓存读取、盘中执行拦截及回测状态保存。（MR #1 与前述主分支基础提交）
- 完成 `review` 命令和交易日历辅助逻辑，支持指定日期、Top N 与批量回测，并补充 14 个回测测试。（MR #1）
- 龙头记录新增 `version` 字段，`_version.py` 集中管理版本；发布脚本支持加密凭据与自动同步版本号。（MR #1）

### Changed
- 回测买入日按入选后的首个非一字板日（`high != low`）定位，以当日最低价买入；自动回测筛选约 5～20 交易日内的 pending 记录。（MR #1）
- 改进东财请求的 urllib/curl、TLS 和 DNS 多节点处理，共享限流通道并移除无效回退路径。（MR #1）

### Fixed
- 修复数据库使用问题、东财空响应重试和验证轮询阻塞，增加请求失败原因输出。（MR #1 与前述主分支基础提交）
- 修复动态 token 获取失败时未初始化变量及空响应未提示的问题；发布脚本不再要求预先手动修改版本号。（MR #1）

## [0.1.7] - 2026-05-16

版本依据：`v0.1.7` → `74c567d`；主分支直接提交 `f80bba2`，无 MR。

### Changed
- 补全腾讯请求头及 Referer，候选阶段的板块成分股请求接入限流器，串行队列增加调用间隔。
- 东财动态提取前端 token，并保留获取失败时的默认值；移除当时无效的 Playwright 请求降级路径。

## [0.1.6] - 2026-05-16

版本依据：`v0.1.6` → `e5477d2`；主分支直接提交 `375c090`、`1c4eca6`、`6f87f21`，无 MR。

### Added
- 候选筛选新增北交所（8/92 开头）过滤，`StockInfo` 增加 `five_day_return`。
- 增加覆盖评分器、编排、缓存、Provider、日志和存储的单元测试，当时共 140 个用例。

### Changed
- Phase B 按五日累计涨幅而非当日涨跌幅筛选；Phase C 改为连板优先、概念数次之。

### Fixed
- 修复连板计算中窗口过窄与过早截断导致最高连板数偏低的问题。

### Docs
- 新增 Keep a Changelog 格式的更新日志。

## [0.1.5] - 2026-05-13

版本依据：`v0.1.5` → `05a2069`；主分支直接提交，无 MR。

### Added
- 新增 `publish.sh` 一键发布脚本，包含版本校验、构建及上传流程。

### Changed
- 当时东财 push2/push2his 请求跳过无效的 urllib 尝试，直接使用 Playwright，减少失败重试耗时。

### Docs
- 评分器技术方案合并入技术方案文档。

## [0.1.4] - 2026-05-13

版本依据：`v0.1.4` → `3fcc69c`；主分支直接提交，无 MR。

### Fixed
- 修复 CLI `cookie-status`、`cookie-fetch`、`batch-quote` 因连字符与下划线命名不匹配而未执行 handler 的问题。

## [0.1.3] - 2026-05-13

版本依据：`v0.1.3` → `ecbb1c2`；主分支直接提交，无 MR。

### Changed
- `top_n` 仅控制输出范围，当时固定对前 25 只候选做四维评分。

## [0.1.2] - 2026-05-13

版本依据：`v0.1.2` → `2957a24`；主分支直接提交，无 MR。

### Fixed
- 领涨性 deviation 使用与板块排名一致的东财数据，避免腾讯与东财快照不一致造成假跑输。

## [0.1.1] - 2026-05-13

版本依据：`v0.1.1` → `64c9c7e`；主分支直接提交，无 MR。

### Added
- 增加 Programmatic API、原子数据查询能力、日志和存储 CLI、Cookie 刷新能力及 Agent 集成示例。
- 补齐全链路结构化日志、统一数据目录及扫描结果持久化。

### Fixed
- 修复领涨性 `_lead_lag_score` 调用 `_bar_return` 参数错误造成评分全部异常兜底的问题。
- 修复 Playwright 线程安全、CDF 与抗跌评分函数问题，过滤统计类概念板块并调整报告模板。
- license 改用 SPDX 字符串格式。

## [0.1.0] - 2026-05-10

早期首版记录，无 `v0.1.0` 标签；核心实现见 `d7914a0`、`7284612`、`5bbf58c`、`1e9eefe`。

### Added
- 建立东财、雪球、腾讯三个 Provider、RateLimiter、DataCache 和 Orchestrator 扫描架构。
- 实现带动性 35%、抗跌性 15%、领涨性 25%、资金承接 25% 的四维评分体系。
- 增加结构化日志、自然语言报告、CLI 和 Cookie 管理基础能力。

### Fixed
- 雪球 K 线查询由 `type=before` 改为 `type=after`，修复数据截断。
- 封板时间改为当日最早接近涨停价的分钟，修正报告中“开盘即涨停”的不准确表述。
