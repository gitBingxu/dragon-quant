<p align="center">
  <img src="https://raw.githubusercontent.com/gitBingxu/dragon-quant/main/assets/icon.png" width="120" alt="dragon-quant icon">
</p>

<h1 align="center">dragon-quant 缅A龙头识别工具</h1>

<p align="center">
  <a href="https://pypi.org/project/dragon-quant/"><img src="https://img.shields.io/pypi/v/dragon-quant" alt="PyPI version"></a>
  <a href="https://pypi.org/project/dragon-quant/"><img src="https://img.shields.io/badge/python-%3E%3D3.10-blue" alt="Python >= 3.10"></a>
  <a href="https://github.com/gitBingxu/dragon-quant/blob/main/LICENSE"><img src="https://img.shields.io/pypi/l/dragon-quant" alt="License"></a>
  <a href="https://pypi.org/project/dragon-quant/"><img src="https://img.shields.io/pypi/dm/dragon-quant" alt="Downloads"></a>
  <a href="https://github.com/gitBingxu/dragon-quant"><img src="https://img.shields.io/github/stars/gitBingxu/dragon-quant" alt="GitHub stars"></a>
  <img src="https://img.shields.io/badge/stable-scan%20%7C%20review-brightgreen" alt="Stability: scan and review">
</p>

从当日涨停榜出发，用五维量化评分识别市场**真龙**，并把复盘、竞价、盘前预案、模拟交易与回测归因串成完整的交易日闭环。数据全部来自免费公开源，本地 SQLite 优先，AI Agent 就绪。

![Dashboard 漫游](https://raw.githubusercontent.com/gitBingxu/dragon-quant/main/assets/dashboard-tour.gif)

## 交易日闭环

```mermaid
flowchart LR
    A[收盘后 scan<br>五维识别真龙] --> B[prep 盘后复盘<br>主线 / 情绪 / 候选池]
    B --> C[auction 次日 09:25<br>竞价强度判断]
    C --> D[premarket 盘前预案<br>只读上下文]
    D --> E[buy / sell<br>盘中信号记账]
    B --> F[review / review-account<br>龙头与账户回测]
    E --> F
    F --> G[bs-eval<br>买卖点假想回放]
    G --> H[dashboard / research<br>可视化与质量归因]
```

## 快速开始

要求 **Python ≥ 3.10**，推荐 `pipx`（或 `pip install "dragon-quant[web]"` 一次装好面板依赖）：

```bash
pipx install dragon-quant

dragon-quant scan --top 5     # 收盘后识别当日真龙
dragon-quant dashboard        # 本地可视化面板 http://localhost:8765
dragon-quant prep             # 盘后复盘：主线、情绪温度、候选池
dragon-quant auction          # 次日 09:25 后的集合竞价强度
```

[scan 模块文档](docs/agent/scan.md)。所有命令细节以 `dragon-quant -h` 为准。

## 让 AI Agent 替你使用（强烈推荐）

不用记命令：装上仓库内置的「交易日助手」Agent Skill，让 Claude Code、Codex 等 Agent 直接
替你跑全流程。安装器零运行时依赖：

```bash
npx dragon-quant-skills install                    # 交互式多选目标 harness（默认 claude-code）
npx dragon-quant-skills install --agent all        # 六个 harness 一次装齐
npx dragon-quant-skills doctor                     # 检查安装完整性与 CLI 版本
```

在 Agent 对话里，一句话一个场景：

| 你说 | Agent 做 |
|------|----------|
| 「今天有什么真龙？」 | `scan` 五维扫榜 → 汇报榜单、评分与否决原因 |
| 「帮我复盘今天」 | `prep` → 四段日常报告：今日主线、下一交易日建议总仓位、关注股票、次日验证与风险 |
| 「竞价怎么样？」 | `auction` → 四段：今日条件建仓建议、昨日关注股预期兑现对照、近五日龙头竞价强度榜、开盘确认与风险（随后 T0 `premarket --date T` 做计划 join） |
| 「明天买什么 / 明日操盘策略」 | 复用本次 `prep` 或 T0 读回已存复盘快照 → 冻结预期与四态条件 |
| 「给我盘前预案」 | `premarket`（只读）→ 盘前作战卡 |
| 「回测一下这批龙头」 | `review` → 双口径回测统计，打开面板 |
| 「跑 5 月账户回测」 | `review-account` → 权益、回撤、买点统计与逐笔交易 |
| 「识别质量最近有改善吗？」 | `research scan-quality` + 回测证据 → 口径与归因 |
| 「写个自己的因子/策略」 | `workspace init` → 用户因子 build/query → `strategy validate` → 账户回测 |
| 「买卖点胜率如何？」 | `bs-eval` 假想回放 → `/bs` 页面数据 |

安全边界：Agent 只开放**十一类白名单能力**，遵守时点门禁（如 `scan` 15:00 后才跑），写操作
必须先经你确认，不提供投资建议。prep / auction 日常报告默认都是同一套固定四段骨架（完整报告 =
同骨架 + 诊断明细），字段映射与降级口径见
[reports 模板](skills/dragon-quant/references/reports.md)。自定义策略/用户因子的完整流程见
[workspace 指南](skills/dragon-quant/references/workspace.md)。安装矩阵与交互协议详见
[development 模块文档](docs/agent/development.md)。

## Web 面板

`dragon-quant dashboard` 启动本地面板（上方 GIF 即真实运行画面）：

| 页面 | 看什么 |
|------|--------|
| `/` 选股策略 | 近 60 天扫描候选诊断（1/3/5 日窗口与分组对照）、最终入榜严格/宽松榜单、周/月趋势与明细 |
| `/account` 操盘策略 | 批次策略表现、四指标与同起点基准/回撤图、盈亏诊断下钻、交易明细（单票收益汇总支持「展示买卖点」BS 图：前复权日K 5+生命周期+5 含 MA5/10/60，与选定日未复权分时（默认真实 1 分钟 OHLC/价量/均价/前收涨跌幅，不可用回退 5 分钟）、09:25 集合竞价量柱/均价起点及买卖点锚点上下同屏，明细可折叠）、历史对比与实验 |
| `/strategies` `/bs` | 操盘策略配置（含所选策略历史结果）；买卖点回放（假想信号研究） |
| `/scans` `/research` | 扫描记录；筛选诊断完整页 |
| `/prep` `/auction` `/factors` | 复盘与竞价日历/准确率；因子检索（收进顶栏「研究工具」） |

明暗主题采用统一的冷中性画布/石墨表面、钴蓝交互强调色与红涨绿跌语义，数字统一等宽数字（`tabular-nums`），共享面板/指标条/分段控件；选股日期筛选下方第一张数据卡片为最终入榜龙头统计卡片，其后筛选诊断与趋势双列（桌面等高、右侧趋势内部滚动）；状态默认「已完成」，明细在客户端按服务端派生状态过滤，显式查询/重置后生效；操盘首屏保留累计收益与独立权益/基准/回撤图，权益曲线红涨绿跌、悬停日期明细固定高度，图表右侧展示回撤区间与贡献集中度，月度收益与胜率、费用、样本覆盖及当前持仓等统计紧随其后（统计卡片两列，当前持仓单独一行）；交易明细的单票收益汇总支持「展示买卖点」：打开单层 BS 弹层，上图为前复权日K（买入前 10 根可用 + 生命周期全量 + 卖出后 10 根可用，含 MA5/10/60 与按日期标注的实际未复权 B/S，含部分卖出/同日错位/明细），下图跟随选中日展示未复权真实 1 分钟 OHLC 价格线/成交量/K线（不可用时显式标 `5分 · 分钟数据不可用` 并回退 5 分钟）、午休压缩、前收对称百分比轴与 09:25 集合竞价量柱/均价起点，并区分精确成交时间与仅日期/日K兜底近似时间；界面成交量按 A 股「手」（100 股/手）显示（保留原始股数审计与工具提示），API/计算内部仍为原始股数；命名行情缓存只读优先，覆盖不足整段回退普通行情并显式标来源；选股/操盘主页面统一使用明暗适配骨架（主图预留约 300px、尊重 `prefers-reduced-motion`，区分加载/真实空态/失败并保留已知内容），移动端保持双中心并排切换与工具菜单可达。

面板**启动本身不回测、不写业务记录**，默认不生成 BS 派生数据：浏览页面不会触发任何命令；
扫描/复盘/竞价运行入口显式点击，并按交易日与时间窗判定可用性。本机 CLI `dashboard` 默认
允许用户在已配置 workspace 中显式选择/执行用户策略；`--no-workspace-writes` 或
`DQ_DASHBOARD_WORKSPACE_WRITES=0/false/no/off` 可显式关闭（优先于启用开关），程序化
`start_server` / `DashboardSettings` / `create_app` 仍默认关闭。

## 方案设计

### 五维「识别真龙」（scan）

**龙头不是预判出来的，而是根据盘面证据识别出来的。** 收盘后扫描涨停候选股，按五个维度评分：

| 维度 | 权重 | 回答的问题 |
|------|------|-----------|
| 带动性 | 30% | 板块上涨是否由它带动 |
| 领涨性 | 25% | 它是不是板块内最强 |
| 抗跌性 | 15% | 板块回调时它是否跌得少 |
| 流动性 | 20% | 大资金能否进出 |
| 资金承接 | 10% | 谁承接了对手盘出逃的资金 |

聚合采用**门槛 + 加权两段式**：四大核心维度任一低于门槛即一票否决，资金承接不否决、仅加权
贡献，避免单一高分掩盖明显短板。细则与数值见
[评分器规范](archived_md/score/评分器Refactor.md)，流程见 [scan 模块文档](docs/agent/scan.md)。

![scan 扫描输出示例](https://raw.githubusercontent.com/gitBingxu/dragon-quant/main/assets/scan.png)

### 盘后复盘与竞价强度（prep / auction / premarket）

`prep` 收盘后复盘市场：识别主线板块、量化情绪温度、生成候选池与次日计划快照；`auction` 在
次日 09:25 后采集近期真龙的集合竞价盘口，给出强度分级与方向判断；`premarket` 把两者拼成
只读盘前上下文。方法论来自对公开复盘/竞价知识的调研沉淀，见
[prep-auction](docs/agent/prep-auction.md) 与 [premarket](docs/agent/premarket.md)。

### 交易策略与 BS 假想回放（buy / sell / bs-eval）

策略层定义了四类买点（开盘回踩 MA5、弱转强、分歧买龙、龙回头）与十条卖出规则（移动止盈、
硬止损、保本止盈等），`buy` / `sell` 盘中给出信号并记账；`bs-eval` 在历史真龙上离线回放
这套规则，按宽松/严格双口径统计信号触发后 5 日表现，供 `/bs` 页消费。规则数值唯一权威是
[STRATEGY.md](dragon_quant/review_account/strategy/STRATEGY.md)，回放口径见
[bs_eval 模块文档](docs/agent/bs_eval.md)。

### 自定义策略与 Workspace

只装 PyPI 包也能在独立 workspace 里写 Python 策略，复用内建或自定义因子：

```bash
dragon-quant workspace init ~/my-workspace          # 生成模板 + agent 说明
dragon-quant strategy list --workspace ~/my-workspace
dragon-quant strategy use user:example_momentum --workspace ~/my-workspace
dragon-quant review-account --from 20260101 --to 20260201 --strategy user:example_momentum
```

内建策略只剩唯一身份 `builtin:bs_optimized`（默认，也是未显式选择时的当前策略）：复用四类买点
与十条卖出规则，默认开启 `require_rising_ma5` 趋势确认。旧内建 ID
`builtin:dragon_pullback_daily` 已退役（新选择/回测会明确拒绝；只保留为历史冻结引用与旧记录
的兼容身份）：

```bash
dragon-quant review-account --from 20260623 --to 20261220        # 默认即唯一内建策略
dragon-quant review-account --from 20260623 --to 20261220 --strategy builtin:bs_optimized
```

用户策略放在 `strategies/<slug>/`，通过 `dragon_quant.strategy_sdk` 的只读
`StrategyContext` / `StrategyIntent` 决策；成交、费用、T+1、手数与风控仍由系统处理。
切换只影响新开仓，旧持仓按开仓时冻结的版本退出。CLI 与 Web `/strategies` 页共读同一保存
选择，`--strategy` 只覆盖单次命令；未初始化 workspace 时 Web 仍展示内建策略但保持只读。Web 策略页按 descriptor 元数据动态生成参数表单（标签/
说明/单位/范围），保存前就地校验，无需手写 JSON。本机 `dragon-quant dashboard` 默认允许在已配置
workspace 中保存策略选择并执行用户策略回测/研究；`--no-workspace-writes` 或
`DQ_DASHBOARD_WORKSPACE_WRITES=0/false/no/off` 显式关闭（优先于 `--workspace-writes` 与环境真值），
`--workspace-writes` / `DQ_DASHBOARD_WORKSPACE_WRITES=1` 保留为兼容启用开关。程序化
`web_ui.server.start_server` / `DashboardSettings` / `create_app` 仍默认关闭；启动本身不回测、
不写业务记录，用户代码在独立本地 worker 进程执行。安全边界与冻结语义见 [workspace](docs/agent/workspace.md)。

### 双口径回测（review / review-account）

`review` 回测入选龙头：宽松口径按入选后首个非一字板交易日最低价买入，统计第 2~5 个交易日
最大潜在涨幅；严格口径另存侧表。`review-account` 则用统一候选池、买卖规则、费用与仓位约束
做账户级模拟交易，输出权益曲线、回撤与买点统计——目标不是展示选股收益，而是让决策链可
回放、可验证。见 [review](docs/agent/review.md) 与 [trading](docs/agent/trading.md)。

BS 策略反复回测可显式启用命名行情缓存（默认关闭，未指定时完全走原路径）：

```bash
dragon-quant review-account --from 20260622 --to 20261218 --market-cache bs-december
dragon-quant review-account --from 20260622 --to 20261218 --market-cache bs-december --market-cache-only --json
```

缓存文件为 `$DQ_DATA_DIR/cache/account-market/<NAME>.sqlite3`（首次真实访问惰性创建，可被现有缓存清理命令删除），固定创建时最新完整收盘交易日为研究截止日 `anchor_date`；晚于截止日的请求明确报错（重新采集用新名称），同一名称不无声覆盖已验证行情（数值/成员/观测状态冲突或陈旧截短响应会显式报错并保留旧视图；日K 已观测请求窗口按冻结视图分档，后续扩大补采不会改变此前窗口切片/首根口径），`--market-cache ""` 按非法名称拒绝而不静默走普通模式。`--market-cache-only` 只读、不联网/不写缓存，未知覆盖缺口与未验证边界外缺日K明确失败（不会当作停牌）。缓存不消费 `stock_daily` / 旧雪球/旧换手率数据，不改变普通账户回测、Web 或 `buy`/`sell`。语义与统计字段见 [trading](docs/agent/trading.md)。

### 数据与存储

行情链路 **TDX（`tmdx`，首选，个股 K 线/分时）+ 同花顺（板块）+ 腾讯（批量行情/收盘盘口）**，`scan`
与 `data` 命令无需 Cookie；`data kline/minute` 与 `vpa` 默认 TDX，也可显式 `--source tencent`；
雪球链路已整体退役（账户/复盘/VPA/Web 均已走 TDX）。TDX 个股 K 线换手率按 `vol / |float_shares| / 100` 逐根计算（指数/板块为 0），账户缓存键带口径版本（旧零换手缓存不复用、也不删除）；历史已落盘的 `stock_daily` 派生值不回溯重算。本地 SQLite 持久化
（惰性初始化、WAL、线程安全），数据资产支持云端双向同步。
架构见 [architecture](docs/agent/architecture.md)，同步见 [assets](docs/agent/assets.md)。

## 每日自动化

盘后 `scan` → `prep`，次日盘前 `auction` → `premarket` 是跨时点的依赖链，适合用
cron/launchd 定时运行（时间窗与模板见 [schedule.md](skills/dragon-quant/references/schedule.md)）。
用 Claude Code / Codex 的用户在会话里说「每天自动跑」，agent 会按 skill 生成配置；
资金操作（`buy`/`sell`）不做无人值守。

## 发布流程（维护者）

维护者只使用一个入口：

```bash
scripts/publish.sh                                  # 交互：选 PyPI / npm / 两者，确认版本
scripts/publish.sh --dry-run                        # 隔离预演：不读凭据、不访问 registry、不改源码/Git
scripts/publish.sh --resume                         # 恢复未完成批次：只对账真实状态并补缺失步骤

# 非交互完整参数（真实发布必须 --yes）
scripts/publish.sh --packages both --pypi-version 0.8.2 --npm-version 1.0.3 \
  --min-cli-version 0.8.2 --yes
```

- **唯一编排**：分支/远端预检、版本写入、精确提交、`vX.Y.Z` / `skills-vA.B.C` 标签、原子 push 与一份 GitHub Release 都由主流程负责；PyPI/npm 适配器只构建、校验与上传。
- **顺序**：全部所选工件先隔离构建并固化哈希，再 Git 写入；PyPI 上传并核验成功后才允许 npm 上传；Release 最后创建（gh 缺失/失败保持 pending，`--resume` 只补建）。
- **前置校验**：已发布的最低 CLI 可用性（未撤回）在任何 Git/registry 写入前检查；npm dist-tag 若已指向更高版本会在上传前拒绝降级。
- **运行进度**：预检、构建与上传会在 stderr 输出中文阶段、每 10 秒心跳和完成耗时；网络/构建/上传均有分级超时，失败后按提示使用 `--resume` 对账续跑。stdout 仍只保留最终结果。
- **凭据**：PyPI / npm 各一份密文（`scripts/publish_token.enc`、`scripts/npm_token.enc`）共用同一密码；`scripts/encrypt_token.sh` 交互加密，凭据与密码不进入 argv；输入被中断时自动恢复终端回显。也可用 `TWINE_PASSWORD` / `NPM_TOKEN` 覆盖，2FA 用 `NPM_OTP`。
- **恢复**：状态在 `.release/batches/<batch_id>/`（含持久 staging 与冻结工件），不靠 done 布尔；已记录成功的 commit/tag/push/上传/Release 若远端消失会 fail-closed，不会重复执行。仓库级活动指针写在 git common dir（跨 linked worktree、不受 `--status-dir` 影响）。
- **传播等待**：PyPI 按版本级 `/pypi/dragon-quant/<version>/json` 的 `urls` 精确核验；上传命令成功后先落「已接受上传」receipt，再进入只读核验。新鲜上传或带 receipt/done 的 `--resume` 遇到版本/工件暂不可见时，按 15 秒间隔有界等待（默认 960 秒，覆盖 PyPI 900 秒缓存窗口），超时失败仍可 `--resume`；绝不因传播延迟重复上传，hash/integrity 不一致或出现额外工件立即失败。整个等待上下文（含首次查询）共用一条 stderr 进度任务：立即输出开始行、运行期每 10 秒心跳，成功/失败/中断都停止，stdout 仍只有最终 JSON；预算/间隔必须是有限正数，env 非法值回退默认、显式非法策略直接拒绝。查询超时是单次 socket/子进程级上限，不构成慢速分段响应的整请求硬截止。
- **完成与预演**：已完成批次 `--resume` 只报告结果；失败的 `--dry-run` 可用 `--dry-run --resume` 继续，或直接再次预演（旧预演历史保留）。
- **版本契约**：npm 与 Skill 版本相等；Python `pyproject` 与 `_version` 相等；`min-cli-version` 是**最低依赖**，不得高于本次构建验证的 CLI，不再要求等于仓库当前版本。

详细契约见 [development](docs/agent/development.md)；方案与恢复矩阵见 [统一发布方案](archived_md/release/2026-11-14-unified-release.md)。

## 稳定性状态

| 功能 | 状态 | 预期稳定时间 |
|------|------|--------------|
| `scan` 龙头扫描 | 稳定 | — |
| `review` 龙头回测 | 稳定 | — |
| `prep` 盘后复盘 / `auction` 集合竞价 / `premarket` 盘前预案 | 快速迭代中 | 2026 年 12 月初 |
| `review-account` 账户模拟交易与回测 | 快速迭代中 | 2026 年 12 月初 |
| `bs-eval` BS 假想回放 / `dashboard` 面板 / `research` 研究读回 | 快速迭代中 | 2026 年 12 月中 |
| `agent-skill` 交易日助手 | 快速迭代中 | 2026 年 12 月中 |

## 目录结构

```text
dragon_quant/
├── commands/        # CLI 命令入口
├── scan/            # 龙头扫描、五维评分与结果持久化
├── review/          # 龙头回测
├── review_account/  # 盘后复盘、集合竞价、模拟账户与交易策略
├── bs_eval/         # BS 策略假想回放（bs-eval / bs_* 表 / /api/bs）
├── vpa/             # 量价分析
├── infra/           # 行情数据源、SQLite、缓存、因子与资产同步
└── tests/           # 单元、集成与离线 E2E 测试
web_ui/              # 可视化面板（FastAPI + React，dist 入库）
assets/              # 图标与 README 截图 / GIF
docs/                # 模块与开发文档
archived_md/         # 已落地的调研与技术方案
```

## 免责声明

本工具仅供学习交流，不提供任何个股买卖建议。评分、回测与模拟交易的所有输出均为技术研究结果，不构成投资建议；据此操作产生的盈亏由使用者自行承担。

## 欢迎共建

欢迎通过 Issues 分享使用反馈、讨论策略与提出改进，也欢迎提交 PR 参与共建。

## License

[MIT](LICENSE)

---

## 快照质量口径（2026-12-19）

- `prep`/`auction` 的市场总仓位预算（`sentiment.position_pct`）统一约束单票建议合计（0 → 无正推荐/`market_budget_zero`；null → `unknown`；正预算超限按比例缩减），`review.config_version="review_baseline_v2"`；角色 `role_map` 与 `review_candidates` 同源，严格 T-1 不跨日借计划。
- `auction` 引入真实 09:25 opening print（`opening_*`：真实开盘价/手数/额、真实额比 `opening_amount_ratio`、真实五日成交量比 `opening_volume_ratio_5d`）与旧 `volume_ratio_5d`（虚拟末笔匹配量比）分离；`prep` T+1 反馈优先真实额比，量比未知且无独立失效时 `unknown`（`opening_ratio_unknown`）。独立证据资产 `auction_opening_prints`/`auction_prep_lineage`；历史修复工具见 `scripts/repair_opening_prints.py`、`scripts/repair_stock_daily_raw.py`（默认 dry-run，仅隔离 `DQ_DATA_DIR`）。
- `stock_daily` 日 K 改为不复权（`price_basis="none"`），旧 QFQ/未知口径不与新 raw 混用；日K价基未知时反馈 gap 优先官方前收否则明确未知。
- `prep` 无 `--date` 默认今日盘后（非交易日/未过 16:40 拒绝并提示显式 `--date`，不重写旧快照；`--recompute` 无日期仅锚定最近真实 prep 资产/快照日）；aux-only 日期不可重算、prep 和 auction 历史重算均写 `reconstructed` provenance 并保留原始记录时间。
- `premarket`：`proven_gap=true` 时 `plan_usable=false`、候选最多 `observe_only`（`blocked_by=prep_not_strict_t_minus_1`）；缺足够日期证据 `strictness=unknown`；晚写/缺哈希/空 positions 血缘 fail closed（`prep_written_after_auction` / `prep_frozen_lineage_conflict`）。
- 历史修复/写回：`scripts/repair_opening_prints.py` 支持 JSONL 证据导入与严格期望核对；`scripts/repair_stock_daily_raw.py` 支持 JSONL 离线 raw 导入与逐日缺失报告；`scripts/apply_snapshot_repair.py` 三路径显式、默认 dry-run、唯一范围+CAS/drift abort+单事务读回+幂等写回（main 执行真实写回）。
