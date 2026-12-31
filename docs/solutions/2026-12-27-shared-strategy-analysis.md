# Dashboard 与 Agent 共享策略分析

2026-12-27 · feat/simu-account · 基线 99d1242

## 目标与验收

用户需要 Agent 从已保存的选股和账户回测证据中直接获得 Dashboard 的分析结果，使用一致的计算口径。

| KR | 可观察验收 |
|---|---|
| KR1 | 选股研究可读 1/3/5 日候选分组及差值、成熟度和最终榜单周/月趋势，严格/宽松与页面相同，状态筛选只影响详情。CLI 与 HTTP 真实样例逐值对照。 |
| KR2 | 指定 run_id 可读账户核心指标、月度收益、最大回撤峰谷及修复区间、上证比较与覆盖、贡献质量与排名、买点/卖点/持有天数/个股诊断及对应持仓/交割证据。空态、缺失、继承仓及失败对账如实返回。 |
| KR3 | 指定两个历史批次可读相同口径检查、并列指标、冻结策略版本及可比较差值；既有实验报告读回可直接导航到对应数据，查看不执行实验。 |
| KR4 | Dashboard 两中心的数据分析实际消费共享 Python 结果；不再由 TS 独立维护业务统计公式。原有筛选、深链、图表、分组下钻、加载状态、主题保留。 |
| KR5 | 发布用 Skill 及 references 提供能力目录、可复制的查询、字段/单位、缺数语义和来源。默认所有查询不触网、不写业务数据、不创建 schema、不启动回测。显式 TDX 基准查询可联网，明确标注来源和实际覆盖。 |
| KR6 | 隔离 fixture 下 CLI JSON / HTTP / Dashboard 消费契约验证、历史兼容和缺数据覆盖，前端重建 dist；既有查询契约和回归测试通过。 |

## 设计选择

复用 research 只读用例及各领域仓储，先把原前端纯业务计算迁为 Python。采用共享用例 + Ports/Adapters 模式，CLI 和 HTTP 负责输入/输出转换，分析函数接收规范化记录，UI 保留选择、过滤、格式化、绘图与交互。另一方案是保留 TypeScript 作为唯一计算引擎由 Python 启动 Node 来查询，增加运行时依赖与打包复杂度，因此选择 Python。

```mermaid
flowchart TD
  R[已有本地只读仓储] --> S[research 共享策略分析用例]
  B[显式 TDX 上证行情 / 已存本地基准] --> S
  S --> C[research CLI JSON]
  S --> H[HTTP 分析接口]
  H --> D[Dashboard 展示和交互]
  K[Skill 能力目录与调用实例] --> C
```

- 选股：保留已有 scan-quality 的候选母集及 1/3/5 日固定窗口契约，补齐页面消费的窗口分组差值；最终榜单趋势由共享计算从同一已筛选但未按状态裁剪的行集生成。新增 `research selection --from D --to D --caliber strict|loose --json`，输出周/月趋势及汇总，必要时支持页面相同的过滤参数。HTTP 可用 `/api/research/selection` 或 `/api/dragons` 显式 opt-in 返回分析（默认冻结响应契约）；尽量避免重复查询/前端请求竞态。选股候选与最终榜单分母分开。
- 操盘：扩展 `research account --run-id N --view analysis [--compare-run-id M] [--benchmark-source local|tdx] --json`。新增 `GET /api/research/account-analysis`，输入同义，返回同一 research envelope。CLI/API 默认 `local` 只读离线；Web Dashboard 无 URL 参数默认 TDX（显式 `?benchmark_source=local` 深链离线且跨 run/前进后退一致）：主请求固定 local 事务先呈现核心，再以 `benchmark_source=tdx&include_raw=false` 补充；compact 响应仅在 `data_version` 与当前主分析一致、run/来源仍为当前时合并 `benchmark` 字段，不混合新分析组/summary/索引与旧 raw；慢/失败 TDX 不阻塞核心也不覆盖新选择。历史 TDX 读取使用 `get_kline_history(end_date=实际最后快照日, days=覆盖快照真实日距)` 与显式 `status`，只接受正数实际 close，不造日期、不退回最近 N 根的 `get_kline`；缺首/尾真实收盘明确不可算，不以前向填充冒充。若现有本地没有可信指数资产，local 明确返回不可用，不猜数据或引入新表。历史比较必须核实实际快照日期、期初状态、冻结身份、费用和数据质量；任一账本截断或关键字段损坏时不声称同口径、禁止输出批次差值（保留并列与原因），对比自身 run_id 按输入校验拒绝。已有 experiments list/show、历史明细和数据集读回继续复用。
- 输出可复用现有 TS 字段形状以减少迁移风险，版本化（`analysis_version` + 事务内 `data_version`）、在 `units` 以真实路径明确百分数/百分点/金额/夏普（`1.0=1%`，含 `benchmark.comparison.diffPctPoints` 与分组分维度）；`comparison.differences` 同时提供格式化文本与可机读 `currentValue/otherValue/differenceValue/valueUnit/differenceUnit`（不可比为 null）。兼容现有 summary、positions、dragons 等消费者和测试；新增接口不得以不完整账本给精确排名，数据质量降级反映在 `meta.data_quality` 等 metadata 而不只 warning；`include_raw=false` 省略原始数组及依赖其下标的 `groupDrilldowns`/`summary.ledger_rows`。使用现有 evaluation 计算，避免再写一份既有指标。只读查询优先以单个读事务取得一致快照（尤其同 ID 增量或跨表账本），若无法保证必须显式检测/标注，勿把混合版本视为可靠结果。数据截断显式降级。
- UI 原有图表和局部失败重试保留。共享结果与已应用日期/口径或 run_id 同步刷新，慢请求不得覆盖新选择；基准来源写入 URL 并跨 run/浏览器前进后退一致，不默默回退到不同统计口径；`analysis.available=false` 显示明确原因而非 0/普通空账户。格式化、展示标签、图表坐标和局部明细筛选可留 TS。已有纯 TS 业务实现与调用点及测试应迁移为 Python 对照证据，避免双维护。
- 文件范围：dragon_quant/research、必要的只读 owner 仓储及 evaluation、CLI research adapter/parser、web_ui/backend、相关两中心前端和 dist、关联测试/coverage-map、README、owner 文档、发布 skill。非目标：改动扫描/回测/实盘策略、业务表 schema、添加依赖、重新设计页面、真实数据重算/写入、提交推送发布。

## 验证

沿用双中心 2026-12-26 方案数值验收（110/99/108/110 等权益样例），以旧 TypeScript 实际函数和现有 fixtures 为基线，先固定 oracle 再迁移共用计算。覆盖宽松/严格、partial/pending/invalid、周跨月、跨年、无样本、零波动/零收益组、未修复/无回撤、区间外前高、继承仓、未平/重复开仓/部分平仓原始证据、未知精确贡献、比较不可比、基准缺首尾、查询缺库及只读。另以真实反例回归历史日期 TDX `end_date/days/status` 与缺实际端点/非正 close、单位与可机读差值契约、截断/损坏比较 gate 与 metadata 降级、Web 默认 TDX/显式 local 深链、慢/失败 TDX 核心先行、快速切源/版本不一致不合并及同 ID 增量。若原实现与产品契约冲突，交 main 决策。使用隔离数据真实 CLI JSON 和 TestClient 比较同样输入，验证 UI 真实消费，测试前端构建、node 现有/迁移用例、research facade/parity、dual center/frontend、E2E research/dashboard/web_api/coverage-map；更新新 parser 节点真实覆盖，不随意更新 golden。必要时运行隔离浏览器验证。

## 实施与终审结果

六项 KR 已通过离线验收。共享计算位于 `research/scan_analysis.py` 与 `research/account_analysis.py`，CLI 与 HTTP 共用只读用例及统计口径，选股与操盘两中心消费共享结果。返修恢复了 Web 默认 TDX 基准、本地主分析先呈现及基准版本校验，修正历史指数取数、单位与截断比较门禁。CLI/API 默认 local；本地暂无可信上证指数资产，显式 TDX 才提供指数比较。

- 最终返修测试 65 项通过，Skill 路由 22 项通过，隔离浏览器 340/340 检查通过，前端构建成功。
- main 复核覆盖 research、文档、前端和 E2E 共 165 项。首次运行 140 项通过，1 项旧实现形态断言及 24 项受沙箱 socket bind 限制的用例失败。修正断言后在隔离授权环境复跑相关 37 项全部通过。
- 独立只读审查结论 `SAFE_TO_MERGE`，未发现阻断项。本轮未连接真实行情服务或重算真实历史数据。
- 决策时间线保留独立读回与局部重试，若恰遇同 ID 并发增量，时间线与核心事务版本可能暂时不同。主分析及基准合并仍有事务与版本门禁。大型账本数据版本哈希有线性序列化开销。
