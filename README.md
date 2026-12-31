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
| 「配置/开启/停止仿真自动交易」 | `sim-trade config show/set --token-stdin` → `check` → `start/status/stop`（仅仿真账户） |

安全边界：Agent 只开放**十二类白名单能力**，遵守时点门禁（如 `scan` 15:00 后才跑），写操作
必须先经你确认，不提供投资建议。prep / auction 日常报告默认都是同一套固定四段骨架（完整报告 =
同骨架 + 诊断明细），字段映射与降级口径见
[reports 模板](skills/dragon-quant/references/reports.md)。自定义策略/用户因子的完整流程见
[workspace 指南](skills/dragon-quant/references/workspace.md)。安装矩阵与交互协议详见
[development 模块文档](docs/agent/development.md)。

## Web 面板

`dragon-quant dashboard` 启动本地面板（上方 GIF 即真实运行画面）：

| 页面 | 看什么 |
|------|--------|
| `/` 选股策略 | 近 60 天扫描候选诊断（1/3/5 日窗口与分组对照）、最终入榜严格/宽松榜单、周/月趋势与明细（趋势/窗口差值来自共享 Python 分析） |
| `/account` 操盘策略 | 批次策略表现、四指标与同起点基准/回撤图、盈亏诊断下钻、交易明细（单票收益汇总支持「展示买卖点」BS 图：前复权日K 10+生命周期+10 含 MA5/10/60，与选定日未复权分时（默认真实 1 分钟 OHLC/价量/均价/前收涨跌幅，不可用回退 5 分钟）、09:25 集合竞价量柱/均价起点及买卖点锚点上下同屏，明细可折叠）、历史对比与实验（共享 Python 分析；CLI/API 基准默认 local 离线，Web 默认 TDX 且显式 `benchmark_source=local` 可离线） |
| `/strategies` `/bs` | 操盘策略配置（含所选策略历史结果）；买卖点回放（假想信号研究） |
| `/scans` `/research` | 扫描记录；筛选诊断完整页 |
| `/prep` `/auction` `/factors` | 复盘与竞价日历/准确率；因子检索（收进顶栏「研究工具」） |

明暗主题采用统一的冷中性画布/石墨表面、钴蓝交互强调色与红涨绿跌语义，数字统一等宽数字（`tabular-nums`），共享面板/指标条/分段控件；选股日期筛选下方第一张数据卡片为最终入榜龙头统计卡片，其后筛选诊断与趋势双列（桌面等高、右侧趋势内部滚动）；状态默认「已完成」，明细在客户端按服务端派生状态过滤，显式查询/重置后生效；操盘首屏保留累计收益与独立权益/基准/回撤图，权益曲线红涨绿跌、悬停日期明细固定高度，图表右侧展示回撤区间与贡献集中度，月度收益与胜率、费用、样本覆盖及当前持仓等统计紧随其后（统计卡片两列，当前持仓单独一行）；交易明细的单票收益汇总支持「展示买卖点」：打开单层 BS 弹层，上图为前复权日K（买入前 10 根可用 + 生命周期全量 + 卖出后 10 根可用，含 MA5/10/60 与按日期标注的实际未复权 B/S，含部分卖出/同日错位/明细），下图跟随选中日展示未复权真实 1 分钟 OHLC 价格线/成交量/K线（不可用时显式标 `5分 · 分钟数据不可用` 并回退 5 分钟）、午休压缩、前收对称百分比轴与 09:25 集合竞价量柱/均价起点，并区分精确成交时间与仅日期/日K兜底近似时间；界面成交量按 A 股「手」（100 股/手）显示（保留原始股数审计与工具提示），API/计算内部仍为原始股数；命名行情缓存只读优先，覆盖不足整段回退普通行情并显式标来源；选股/操盘主页面统一使用明暗适配骨架（主图预留约 300px、尊重 `prefers-reduced-motion`，区分加载/真实空态/失败并保留已知内容），移动端保持双中心并排切换与工具菜单可达。

操盘策略页将严格 5 分钟撮合显示为正常行情质量；存在日 K 兜底撮合时提示近似收益的影响，并在有覆盖统计时展示兜底天数和比例。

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

### 自动模拟交易（sim-trade · 掘金仿真 gm SDK）

`sim-trade` 把实时策略决策接到**掘金量化仿真账户**：确认交易日后，系统从 09:25 起按需准备数据。开启竞价排序或竞价否决时，竞价采集和核验是买入的必需条件。两项都关闭时，策略可在 `strategy.json` 的 `data_requirements` 中声明 `auction_optional`，系统仍会采集或复用当日竞价。可选采集失败时，监控显示降级，策略按缺少竞价证据的规则运行；但若策略声明 `evidence_factors`，竞价/前置证据整批失效或证据读取/版本/reader 故障仍阻断新买（合法单票缺失才按旧预算降级）。`evidence_factors` 证据构建与读取独立于 `factor_ranking_enabled`（排序开关只管增量排序，不决定证据因子是否构建/读取）；普通因子排序开关独立控制因子构建。终端分别显示竞价采集、竞价排序、竞价否决和因子排序。

09:30 后以新鲜已完成 1 分钟/开盘证据重新校验再发单；每轮先评估全部合格候选再按与回测相同的默认参数和 `rank_key` 只选最优（本轮失败不自动补买次优）；卖出**每分钟独立评估**（含前置失败/买入被对账阻断时仍保留保护性卖出并显示差异原因）；14:55 保留尾盘规则，14:57 后禁发市价单，15:00 仅最终刷新/对账/汇总。它使用券商实际资金/持仓/已确认成交驱动本地真实账户账本（`sim_trade_ledger_positions` / `sim_trade_account_state`），不再写 `buy_sell_signals`，也不做 5 分钟模拟撮合重放。盘前交易日历未确认可等待但禁止下单，已确认非交易日拒绝启动（显式 `--continuous` 为非交易日/盘后仅进程内休眠等待下一交易日，不启动日会话、不连券商）。

前置：Windows（实体机/虚拟机/云主机）上运行掘金终端并登录已注册账号，`账户管理 → 仿真账户 → 添加仿真账户`（柜台类型股票、**精准撮合**），并新建一个 Python 策略、切到「量化交易」关联该仿真账户；记下**仿真账户 ID**（账户管理→复制账户 ID）、**策略 ID**、**token**（系统设置→密钥管理）与终端所在机器的 `HOST:7001`。

**平台默认路由（2026-12-31）**：完整部署/排错手册见 [docs/guides/sim-trade-setup.md](docs/guides/sim-trade-setup.md)（Windows 本地自动安装、Windows x64/UAC/掘金终端人工前置、macOS+Windows SSH 可信指纹/配置/只读 check、手工 ZIP、显式自定义 `sidecar_cmd` 与 `--yes` 非交互）。显式非空 `sidecar_cmd` 始终优先并跳过本地安装检查；Windows x64 无显式配置默认使用 `%LOCALAPPDATA%\dq-gm-sidecar` 独立 `.venv\Scripts\python.exe -X utf8 -u ...\jimeng_sidecar.py` 直接 argv（无需 SSH/服务），`start`/非 dry-run `run` 会先只读探测（仅 `hello`/`shutdown`，无 token/login）——健康直接启动，缺失/不兼容/损坏时交互 TTY 提示默认 Y，或非交互/`--json` 必须 `--yes` 授权（`start --yes --json` / `run --yes --json`）才自动安装/修复，安装日志只到 stderr 且 stdout JSON 纯净；并发安装按安装目录外资源锁串行，完成后独立复探测通过才继续，失败/拒绝/超时不会启动 worker。Windows ARM64/32 位默认明确不支持（显式自定义仍交给用户）；macOS 无显式配置返回结构化 `sidecar_setup_required` 与上述文档链接（提示可让 Agent 按文档配置 Windows 主机 SSH）；Linux 等其他平台保留既有默认。`status/stop/logs/config/help/--dry-run` 不探测/不安装，`check`/`recover`/`buy/sell --live` 只解析命令并在缺配置时给明确错误，不自动安装。

**推荐部署：Windows 原生 gm sidecar + Mac SSH（Mac 不直接运行 gm、不 import gm）**。Windows 侧继续同机运行掘金终端（推荐 endpoint `127.0.0.1:7001`；若保留旧 `HOST:7001`，需确保 Windows 可访问）。Windows CLI 同机可用 `sim-trade start`（交互默认 Y 或 `--yes`）自动准备本地隔离 sidecar；也可把唯一 canonical 包资源（`dragon_quant/sim_trade/setup_jimeng_sidecar_windows.{cmd,ps1}` + 两条 sidecar 源，`scripts/` 仅保留同源薄 wrapper）打包成可携带 ZIP，Windows 无需克隆仓库：

```bash
.venv/bin/python scripts/build_jimeng_sidecar_windows_bundle.py
# 默认更新仓库内跟踪的分发制品 artifacts/dragon-quant-windows-sidecar.zip；也可显式 --output /path/to/dragon-quant-windows-sidecar.zip
```

仓库内可下载/定位的可分发包：[artifacts/dragon-quant-windows-sidecar.zip](artifacts/dragon-quant-windows-sidecar.zip)（由上述命令从唯一包资源重建，与 PyPI wheel/sdist 的 `dragon_quant.sim_trade` 包资源字节一致，任意 cwd 可 materialize；任何 sidecar/安装脚本改动都须同步重建保持一致）。把 ZIP 拷到 Windows 并解压，双击 `setup_jimeng_sidecar_windows.cmd`（可重跑；错误非零退出）或运行 PowerShell `-File .\setup_jimeng_sidecar_windows.ps1 [-InstallDir <目录>]`。脚本仅支持 x64 Windows（显式拒绝 32 位与 ARM64）：支持含空格安装路径；检测现有 CPython 3.10–3.13 x64（拒绝 PyPy/ARM64/32 位），缺少则从 python.org HTTPS 下载固定 `3.13.17` 安装包并核对官方发布页/Sigstore 的固定 SHA256 与 Python Software Foundation Authenticode，静默安装到 `<InstallDir>\python`（不改 PATH；默认 `<InstallDir>` 为 `%LOCALAPPDATA%\dq-gm-sidecar`）；创建独立 `.venv` 只安装固定 `gm==3.0.194`（仅二进制 wheel，拒绝 `--user`，不改系统 Python/PATH）；必要时校验并安装 Microsoft 官方 VC++ 2015-2022 x64 运行时（会提示 UAC）；复制当前 `jimeng_sidecar.py` / `gm_strategy_stub.py` 并执行离线 import/hello/shutdown 验证；最后打印建议的 Mac `sidecar_cmd`。**安装器不会启用/安装 SSH 服务、不会修改防火墙、authorized_keys、系统网络或凭证，也不会把 token 写入 argv/env/日志**；Windows 端需已有（或经用户另行授权后人工配置的）OpenSSH Server（默认 TCP 22）、用户公钥与所需防火墙/端口，首次连接前在 Windows/Mac 人工核验主机密钥指纹（例如 Windows `ssh-keygen -lf C:\ProgramData\ssh\ssh_host_ed25519_key.pub`）。ZIP 打包源与安装脚本均未在真实 Windows 上执行验证，实际 Windows/SSH 连接需待提供入口后验证。

```bash
# 1) 配置模拟账户（存 <DQ_DATA_DIR>/secrets/sim_trade.json，0600；也可用 DQ_JIMENG_* 环境变量）
#    不接受 --token argv；--token-stdin 在 TTY 下用 getpass 无回显，避免 token 进 shell history
dragon-quant sim-trade config set --account-id <账户ID> --token-stdin --strategy-id <策略ID> --endpoint 127.0.0.1:7001
dragon-quant sim-trade config show

# 2) 配置 Windows 原生 sidecar_cmd（推荐；占位 <user>@<windows-host> 与安装路径替换为实际值）
#    先用人工核验的 host key 加入 known_hosts；SSH 仅经加密 stdio，token 不进入命令行
#    Windows 默认 shell 为 cmd 或 PowerShell 时均使用显式 cmd.exe /d /c call 启动 .cmd
#    示例（Mac shell 单引号保护整个 sidecar_cmd，" 转义后由 shlex 还原为远端单参数）：
dragon-quant sim-trade config set --sidecar-cmd 'ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 user@win-host "cmd.exe /d /c call \"C:\Users\me\AppData\Local\dq-gm-sidecar\run-sidecar.cmd\""'
# 若 endpoint 从旧局域网地址改为 127.0.0.1:7001，绑定三元组变化会清除确认；核对后显式确认一次：
# dragon-quant sim-trade config show --json
# dragon-quant sim-trade config set --endpoint 127.0.0.1:7001 --confirm-simulation-account
# dragon-quant sim-trade config show --json

# 3) 只读核对仿真账户（登录+身份/仿真证据/原始字段校验；不下单不写账本，可能较慢）
dragon-quant sim-trade check --json

# 4) 冒烟：dry-run 真正隔离（不需凭证/不连券商/不发单/不写信号、委托、成交或账本）
dragon-quant sim-trade run --once --dry-run

# 5) 独立启停与状态（确认子进程取得账户锁/登录正确账户与仿真证据才报告运行）
dragon-quant sim-trade start                   # 人读终端：就绪后自动进入只读实时中文监控（Ctrl+C 仅退监控，后台交易继续）
dragon-quant sim-trade start --detach          # 人读终端：仅启动并返回，不进入监控；non-TTY/--json 默认一次性
dragon-quant sim-trade start --json            # 15:00 后拒绝；不同策略/参数重复 start 报 strategy_mismatch
dragon-quant sim-trade start --yes --json      # 非交互/JSON：授权自动安装/修复 Windows 本地 gm sidecar（日志仅 stderr）
dragon-quant sim-trade run --yes --json        # 仅非 dry-run 生效：同一 Windows 本地 preflight 授权
dragon-quant sim-trade status --json           # 只读零写入；区分 process_ready 与 business_status/tradable/买卖权限/提醒
dragon-quant sim-trade logs --json               # 只读查询结构化事件日志（按账户/日期/运行隔离）
dragon-quant sim-trade logs --follow             # 已有运行人工重连（human 中文只读监控；--json 保持 NDJSON）
dragon-quant sim-trade logs --date 2026-12-26 --level error --follow --json  # 过滤/跟踪 NDJSON
dragon-quant sim-trade logs --shadow --json          # 只读查询 Astra 影子观察独立账本（虚拟四账户+实际A分栏）
dragon-quant sim-trade start --strategy user:astra_with_data --astra-shadow --json  # 显式开启影子观察旁路（固定冻结 user:astra_with_data；默认关闭；需新实例，不支持热加载）
# 注意：不传 --strategy 时默认策略是内建策略（builtin），不是 user:astra_with_data；要对固定 A 开启影子必须显式指定 --strategy user:astra_with_data

dragon-quant sim-trade stop --json             # 协作停止：不撤单/不清仓；仅 verified_stopped 报成功

# 6) 盘中常驻调度（默认分钟槽位；--once 同一策略门禁，建议开盘前启动）
dragon-quant sim-trade run --poll-seconds 60
dragon-quant sim-trade run --continuous --poll-seconds 60   # 显式跨交易日：上海时间每日09:25唤醒/绝对目标休眠(≤2s检查stop/控制)/新会话/日账本去重（与 --once/--dry-run 互斥）
# 收盘/非交易日后也发归属当日的 continuous.sleep 并持久化 next_wake_at（次日09:25）；不提前写未来日日志、不做主机唤醒/自启
dragon-quant sim-trade start --continuous --json            # 允许盘后/周末/盘前启动，等下一交易日；不做主机唤醒/自启
# 策略声明 evidence_factors 时：09:25 竞价核验后定向增量构建证据因子；读取/版本/整批证据故障禁新买可重试且整批不买单，合法单票缺失回退旧预算，卖出/对账独立
# 历史回测：普通 review-account 写入口自动增量补齐冻结版本证据因子；显式预建：
# dragon-quant factor build --evidence-strategy user:astra_with_data --from 20260622 --to 20261223 --workspace <WS> --json

# 7) 独立实时计划（只读；不写信号/持仓、不发单）
dragon-quant buy --live --json
dragon-quant sell --live --json

# 8) 未知/滞留委托的人工审计恢复（精确 ID 校验或确认从未发送）
dragon-quant sim-trade recover --order-id 12 --broker-order-id <券商委托ID>
dragon-quant sim-trade recover --order-id 12 --confirm-not-sent --note "已核对券商无此单"
```

数据流（Windows 原生 sidecar 为主路径；Windows CLI 同机默认本地自动准备，Mac 侧经 SSH）：

```mermaid
flowchart LR
  MAC["Mac：sim-trade CLI/worker<br/>BrokerPort JSONL stdio<br/>不 import gm"]
  SSH["Mac 本地 ssh -T<br/>BatchMode=yes · StrictHostKeyChecking=yes<br/>ConnectTimeout/ServerAliveInterval"]
  WIN["Windows：run-sidecar.cmd<br/>独立 .venv Python + jimeng_sidecar.py"]
  GM["Windows 同机掘金终端<br/>127.0.0.1:7001（或可达 HOST:7001）"]
  MAC -->|JSON Lines stdin/stdout| SSH --> WIN --> GM
```

从旧部署迁移到 Windows 原生 / SSH（旧 Docker 部署已退役且不提供可运行回退；不允许双实例，不自动补单；不要改正在运行实例的配置）：

1. 先停旧 run：`dragon-quant sim-trade stop --json`，确认 `verified_stopped=true` / `status --json` 无活跃运行；旧 run 冻结了旧配置，不能直接热切换。
2. 在 Windows 解压并运行安装器，人工确认 Windows 已有 OpenSSH Server（默认 TCP 22，端口/防火墙需人工按既有授权配置；安装器只做只读 `sshd` 检测，不启用 SSH、不改防火墙/authorized_keys/网络）、用户公钥可用，并先在 Windows 端用 `ssh-keygen -lf C:\ProgramData\ssh\ssh_host_ed25519_key.pub` 人工比对主机密钥指纹后再加入 Mac known_hosts；确认 Windows 可访问终端 endpoint（同机推荐 `127.0.0.1:7001`）。
3. 在 Mac 只读核对 `config show --json`；写入新的 `sidecar_cmd`（上面的 SSH 示例，不含 token）。若 endpoint 改变（例如旧 `192.168.9.128:7001` → `127.0.0.1:7001`），绑定三元组变化会原子清除仿真确认，需核对后执行一次 `config set --endpoint 127.0.0.1:7001 --confirm-simulation-account`（无需重输 token）；再 `config show --json`。
4. 运行 `sim-trade check --json` 做只读登录/身份/原始字段验证；通过后 `start` / `run` / `recover` / `buy --live` / `sell --live` 自动复用现有配置、策略、风险、授权与账本；Mac 侧无 gm import。
5. 已退役的旧 Docker 部署不作为回退选项；如需调整到其他受支持部署（显式自定义 `sidecar_cmd` 或不同 Windows 主机 SSH），同样先 `sim-trade stop --json` 确认 `verified_stopped=true`，再更新配置并 `check --json`。不会双实例并发；未决委托仍走人工 `recover` 流程。

事件日志与健康诊断：受管/前台/非 dry-run `once` 运行会把脱敏结构化事件写入 `<DQ_DATA_DIR>/sim_trade/lifecycle/logs/<sha256(account)[:24]>-<YYYYMMDD>-<run_id>.events.jsonl`
（0600/目录 0700，单文件 4 MiB 轮转保留当前+.1，本账户 30 天过期且确认租约空闲才清理；旧 `.log` 原样保留）。`sim-trade status` 在既有字段外新增只读 `health`（阶段/进展/运行与最近周期耗时/本轮唯一非 skipped 委托、已应用成交与在途/最近成功/错误恢复/阻断原因/日志异常/账户-行情-对账结论，缺数据与 0 区分），`permissions_stale` 仅标记健康/进度陈旧，不改变既有 `tradable/buy_allowed/sell_allowed` 语义；`sim-trade logs` 只读查询 JSONL（支持级别/事件/`--order-id` 精确本地订单/尾数/`--follow` 含活跃 run 绑定等待与超时/终态宽限），不写库/不建目录/不清理。

**终端实时监控（2026-12-28）**：普通交互式终端 `sim-trade start` 就绪后自动进入只读中文监控（严格绑定握手返回账户/`run_id`/交易日，`Ctrl+C` 仅退出观察、不停止后台受管交易；重连用 `logs --follow`；`--detach`/non-TTY/`--json` 保持一次性启动，且 `--detach --json` 兼容）。监控每分钟输出循环耗时、真实委托/已应用成交/在途/持仓、买卖结论、行情/对账/健康与等待（午休/下一次预定检查），区分决策、发送、券商回执与 `fill.applied`（已应用成交），缺失显示未知；45s 无新输出按只读 status 给等待/健康反馈，疑似卡死/陈旧明确警告；状态读取限频。实际买入消费的候选上下文会旁路发出 `candidate.pool_diagnostic`（同一快照/实际池，携带复盘日期、原始候选数、有效候选数、实际市场状态/评分/预算与固定排除原因计数，如 `market_budget_zero`/`not_mainline`/`illiquid`/`grade_no_position` 与 `fallback_reason`；缺失/旧版/关闭过滤明确不可用，不因空池推断市场冰点）。详见 [方案](docs/solutions/2026-12-28-sim-trade-terminal-monitor.md) 与 [trading](docs/agent/trading.md)。

约束与边界：新增生命周期控制（`start/status/stop/check`）按账户使用私有原子运行记录/协作停止标记/每次运行专属租约锁、启动预留 deadline 与真实进程+nonce+账户锁共同验证；所有真实下单路径均须通过账户身份与仿真授权校验。真实 gm 3.0.194 Python SDK 未提供可信渠道类型查询接口（见 [BS_SIM_TRADE.md](dragon_quant/review_account/BS_SIM_TRADE.md)），已知限制下允许使用下文的精确本地确认绑定。父 start 在控制锁内完成预留+短启动+PID 持久化，已存在 active 预留/租约或账户锁被占用/未知时拒绝覆盖或新开；foreground 常驻 run 不得覆盖活跃 managed 预留；控制丢失/损坏/标记异常/租约丢失时失败关闭并停止新决策/发单。状态文件/租约/日志仅在数据目录下且 POSIX 0600，token 永不进入 argv、状态、日志或输出（`config set/run/recover` 均拒绝 `--token` argv，参数/选择/sidecar 命令内嵌凭证在写入/启动前拒绝）；`status` 只读零 mkdir/零写入、不构造 provider/broker，默认只解析 `account_id`（保持 env>file 优先与安全权限检查）而不校验/输出 token 值，并展示有效本地策略 ID、参数指纹、掘金策略 ID、`process_ready` 与 `business_status/tradable/buy_allowed/sell_allowed`、缺失前提、隔夜持仓/在途委托提醒；行情状态按本轮实际买卖报价读取证据汇总（覆盖开盘、5 分钟、卖出、过期、未评估、空池及部分失败；部分失败展示失败标的且不阻断其他有行情持仓的保护性卖出，正常空池不误报故障），盘前/午休/14:57 后/终态/全阻断/无行情证据时顶层与嵌套权限及异常一致且不得声称已就绪；交易日历需有前后有效日期佐证才判断假期；重复 `start` 核对已有实例实际策略/参数（同一策略同一有效参数不论显式/默认指纹一致）、掘金策略 ID/终端/sidecar 配置与 user 策略冻结源码快照（只读复用既有摘要/校验，不为 status/check 创建快照或导入用户代码）；不一致分别返回 `strategy_mismatch` / `config_mismatch` / `source_mismatch`，冻结快照无法核验返回 `source_unverified`，均明确旧实例仍运行旧版本、不自动替换；`check`（支持 `--workspace/--strategy/--config`）持账户锁只读登录并校验身份、仿真授权与原始字段，不写账本不发单，策略身份按当前选择/有效参数计算而不拿历史记录或内建默认冒充；`start` 独立子进程跨会话存活，仅握手确认已取得账户锁/租约且登录/读取正确账户、验证原始快照和仿真授权后才 `running`，`15:00` 后拒绝（显式 `--continuous` 允许盘后/周末启动等待下一交易日），启动失败/超时/过期可追溯；`stop` 写仅当前 `run_id` 可接受的停止标记并在所有发单关口观察，不撤销已有委托/不清仓，仅目标记录终态且账户锁+专属租约均确认释放才报成功，否则如实返回 `pending/stopping`；停机仅在真实交易日/已验证账户上做最佳-effort 刷新，不当作收盘标记；默认不提供隐式自启/跨日重启/长期调度；显式 `--continuous` 仅进程内跨日状态机（不注册主机唤醒/自启/系统服务）。保证金/手续费以掘金仿真账户设置为准，实际可分配可用资金按券商可用资金扣减在途保留估算；同一（账户,交易日,决策,代码,方向）幂等且同标的同方向在途/未知委托跨分钟/跨日禁止重复发送；每日买入额度按“有真实成交（含终态部分成交）或在途”的买入委托按 ID 去重，零成交撤单释放；先落库审计再发单，传输异常/空返回记 `unknown` 不自动撤单重试；未解释账实差异或未知委托暂停新增买入，已确认归属的保护性卖出仍可执行；精确 ID 恢复不匹配账户/代码/方向/数量/时间即拒绝，禁止模糊自动匹配；`--confirm-not-sent` 需已验证账户、同一委托交易日的只读券商快照（查询失败/跨日空查询不足为证）与人工 `--note`；`--once` 在有效买入窗口内必需前置失败/未完成或必需因子门禁未满足、策略/流资金/候选失败或收盘仍有未解决项时摘要 `ok=false` 且非零退出（合法可选竞价降级不阻断买入评估）。sidecar 必须声明 `simulation_evidence_v1`/`trading_dates_v1` 能力，启用确认绑定时另须声明 `configured_simulation_account_v1`；缺少所需能力返回 `sidecar_outdated` 并提示更新 Windows 原生 sidecar 安装包（或为显式 `sidecar_cmd` 更新到当前包内 sidecar 源）。真实账户已完成只读连接检查，实际委托及成交仍待交易日验证。`--dry-run` 使用隔离内存账户与只读行情缓存，涉及用户策略冻结快照等副作用时显式拒绝/限制；`sim-trade` 运行当天不要再手工并行 `buy`/`sell`（`--live` 计划只读可并行但仍不发送）。完整契约与表结构见 [trading](docs/agent/trading.md)。

**Astra 因子化证据与正式安装状态（2026-12-31）**：固定冻结 A 的候选三文件已按 main 授权安装到 `/Users/bing/dragon/strategies/astra_with_data`（`user:astra_with_data`，9 项 `evidence_factors`、7 项默认参数；默认选择仍 `builtin:bs_optimized`、旧快照/参数/其余策略未变；原文件备份 `/Users/bing/dragon/backups/astra_with_data/20261231T113238Z`）。在仓库内请用显式项目 venv 与 workspace：`.venv/bin/python -m dragon_quant strategy validate user:astra_with_data --workspace /Users/bing/dragon --json`、`.venv/bin/python -m dragon_quant review-account --workspace /Users/bing/dragon --strategy user:astra_with_data --from 20260622 --to 20261223 --json`、`.venv/bin/python -m dragon_quant factor build --workspace /Users/bing/dragon --evidence-strategy user:astra_with_data --from 20260622 --to 20261223 --json`、`.venv/bin/python -m dragon_quant sim-trade start --workspace /Users/bing/dragon --strategy user:astra_with_data --astra-shadow --continuous --json`；全局 `dragon-quant` pipx 副本不与仓库源码同源，不要用它验证本轮改动。

**Astra 影子观察（显式 `--astra-shadow`，默认关闭；仅观察不推广）**：`sim-trade start/run/check --astra-shadow`（`check`/`run --dry-run` 只读零副作用；真实固定 A 的 dry-run 仅做只读预检，不连接券商/不运行策略/不写快照）在固定冻结 `user:astra_with_data`（源码 SHA/7 项默认参数指纹精确匹配，不匹配即启动前配置错误拒绝）时，A 主进程旁路启动独立受限观察 worker（异步握手/watchdog/关闭 ack、不阻塞启动/首 tick/发单/退出码、无 broker 凭证、白名单环境；超时显式 `final_incomplete`）。worker 使用同一冻结 A 运行时与既有 `TradingEngine`/`execution` 模拟四个独立 10 万元虚拟账户 `virtual_a / h_plus / s / r`（跨日状态、费用/净值/回撤，虚拟 A 与实际券商 A 分栏并运行时对齐审计）；父帧完整片段优先，影子独占持仓/挂单/候选按严格 T-1 与截至 `as_of` 分钟完整性由 worker 用真实 `LiveMarketData(read_only=True)`+既有只读 TDX provider 有界补读（不写普通缓存、不触券商/不补历史），严格按 `bar_start > 决策时刻` 的下一已确认 1 分钟 bar 成交、缺口不跨越成交；失败只降级影子并在 CLI/status/健康 sidecar 明确“仅 A 运行，影子未就绪/已降级”；健康状态区分 clean 关闭 / interrupted 关闭 / 当前仅 A 运行 / 未知，正常收盘后不再显示“仅 A 运行”。启用 `--astra-shadow` 必须新开实例（已有运行实例开关不一致会拒绝，不支持热加载），且必须显式传 `--strategy user:astra_with_data`（默认策略为 builtin）。日收益在完整连续交易日使用前一交易日有效收盘为基准（含隔夜跳空），历史最高收盘净值与最大收盘回撤跨日/跨进程保留；早收未到 15:00、前一交易日未完整收盘/缺失、缺盯市或中途启动显式标为不完整（日收益可为 null + 原因），不拿首帧或非连续净值冒充完整日收益；实际 A 观察基准只取已确认可比的 risk_equity，flow 阻断/缺失记录 series incomplete 且不回退未调整 equity。影子账本独立 SQLite（`<DQ_DATA_DIR>/sim_trade/astra_shadow/`，惰性创建、0600/0700、脱敏不含 raw cash/账户明文/workspace 路径、单写者），只读查询 `sim-trade logs --shadow [--shadow-account all|virtual_a|h_plus|s|r] [--shadow-scope ID] [--account-id ID] [--date ...] [--tail N] [--json]`（与旧日志过滤互斥；缺库不创建；人类中文分节/JSON 稳定 schema 含虚拟汇总/逐信号/挂单/成交/退出/降级与实际 A 分栏；实际 A 仅展示同一账户既有已确认 view 的观察期脱敏标量，缺失/flow 阻断为 null 并说明）。H+/S 仅对 MA5 回踩且风险严格命中过滤（严格最近交易日窗口）、R 同刻择优替换（未知分量不伪造相等），四者不叠加，缺数据显式降级不伪造。详见 [方案](docs/solutions/2026-12-30-astra-shadow-observation.md) 与 [trading](docs/agent/trading.md)。

**账户优先启动与显式仿真账户确认（2026-12-27）**：`sim-trade config set --confirm-simulation-account` 可把当前本地配置的（`account_id`、`strategy_id`、`endpoint`）精确三元组显式确认为仿真账户绑定；不会自动确认旧配置或按账户名猜测，任一绑定字段变更会原子清除确认（同次带 `--confirm-simulation-account` 可确认新三元组），token 修改不影响绑定，也不需要重新输入已有 token。`config show --json` 暴露 `simulation_account_confirmed`/`simulation_authorization`/`simulation_binding`（不含凭据）。`check` 将 SDK 证据与授权分开：`simulation_evidence.verified` 仍只反映可信 SDK 渠道证据，已知限制下保持 `false`；`simulation_authorized`/`simulation_authorization=confirmed_config` 与 `trust_basis` 说明允许依据。真实 `once/run/start` 在本地配置/时间、账户锁与生命周期控制校验后，先一次连接并严格校验账户身份、资金、持仓、委托与成交原始容器，之后才解析交易日历/行情、启动前置或加载策略运行时；失败不写账本/不发单/不加载市场与运行时就快速失败并释放资源。首次账本同步仅在时效内复用启动快照，发单前始终重新查询校验。需要最新 sidecar 能力 `configured_simulation_account_v1`（旧 sidecar 包需更新/重装；旧配置默认仍未确认）。详见 [trading](docs/agent/trading.md) 与 [方案](docs/solutions/2026-12-27-sim-trade-readiness.md)。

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

账户 TDX 5 分钟历史请求按目标日距当前日期动态计算，单次最多 12,000 根（约 250 个交易日）；实际覆盖以服务端返回为准。旧缓存已记录的行情缺失需用新缓存名重新采集。

BS 策略反复回测可显式启用命名行情缓存（CLI 默认关闭，未指定时完全走原路径）：

```bash
dragon-quant review-account --from 20260622 --to 20261218 --market-cache bs-december
dragon-quant review-account --from 20260622 --to 20261218 --market-cache bs-december --market-cache-only --json
```

Web `/account`「生成回测记录」默认勾选「使用个股 K 线缓存」（每次弹窗打开初始化为 true，提交中禁用）：优先命中本地日K/5分钟K，缺失时经 TDX 校验自动补采，并按上海自然日与 15:05 收盘门限自动命名 `webui-YYYYMMDD-preclose` / `webui-YYYYMMDD-postclose`（同自然日同阶段跨策略、日期范围、初始资金共用；跨自然日或 15:05 后换新名称，不复用用户 CLI 自定义名称；不同名称的缓存文件相互隔离）；自动模式允许 calendar 将晚于已验证 `anchor_date` 的请求结束日收敛到该最近已收盘交易日（落库与显示名同普通 Web 按实际最后快照，保留 `requested_date_to`/`date_to_clamped`），无交易日明确报错；取消勾选则退回普通 `MarketData`（按上海自然日 + 15:05 preclose/postclose 阶段隔离的 `DataCache`；preclose 可保留未收盘当日 provisional 日K，postclose 使用独立 finalized 命名空间且不读 preclose/旧无阶段缓存；离线缺安全缓存 fail-closed）。该自动缓存仅覆盖「生成回测记录」全量入口，增量回测保持既有行为，其历史 `run_meta.market_cache` 只对应首次全量生成。

缓存文件为 `$DQ_DATA_DIR/cache/account-market/<NAME>.sqlite3`（首次真实访问惰性创建，可被现有缓存清理命令删除），固定创建时最新完整收盘交易日为研究截止日 `anchor_date`；显式命名晚于截止日的请求明确报错（重新采集用新名称），同一名称不无声覆盖已验证行情（数值/成员/观测状态冲突或陈旧截短响应会显式报错并保留旧视图；日K 已观测请求窗口按冻结视图分档，后续扩大补采不会改变此前窗口切片/首根口径），`--market-cache ""` 按非法名称拒绝而不静默走普通模式。`--market-cache-only` 只读、不联网/不写缓存，未知覆盖缺口与未验证边界外缺日K明确失败（不会当作停牌）。缓存不消费 `stock_daily` / 旧雪球/旧换手率数据，不改变普通账户回测、CLI 默认路径或 `buy`/`sell`（CLI 原有 opt-in 语义不变）。语义与统计字段见 [trading](docs/agent/trading.md)。

### 共享策略分析（Dashboard 与 Agent 同源）

Dashboard 两中心的业务统计与 Agent 读回共用同一 Python 分析实现，前端只做展示、筛选与交互：

```bash
dragon-quant research scan-quality --from 20261101 --to 20261231 --json   # 原始候选 1/3/5 日窗口差值
dragon-quant research selection --from 20261101 --to 20261231 --caliber strict --json
dragon-quant research account --run-id N --view analysis --compare-run-id M --json
dragon-quant research account --run-id N --view analysis --benchmark-source tdx --json
```

- 选股：`scan-quality`/`selection` 与 Web `/api/research/selection`、`/api/dragons?include_analysis=1` 同源；最终榜单趋势严格/宽松各自成熟分母，状态筛选只影响明细，不裁剪趋势分母；与原始候选研究分母不同。
- 操盘：`account --view analysis` 与 Web `GET /api/research/account-analysis` 返回同一 `research_v1` envelope（核心指标、月度收益、最大回撤区间、基准比较与覆盖、贡献质量/排名、四维分组与证据索引、可选历史批次比较和原始快照/交割/持仓）。CLI/API 默认 `benchmark_source=local` 只读离线，当前无本地可信指数资产时明确 `local_index_source_unavailable`；Web Dashboard 无 URL 参数默认 TDX（核心分析先由 local 主事务呈现，再以 `benchmark_source=tdx` 补充真实指数基准），显式 `?benchmark_source=local` 深链可离线查看。TDX 历史读取使用 `get_kline_history(end_date=实际末日, days=覆盖快照真实日距)` 与显式状态、校验正数实际收盘；缺日不向前填充、缺首/尾不输出差值。
- 单位与对比：每项字段单位在 `data.units` 以真实路径声明（`1.0 = 1%`；`benchmark.comparison.diffPctPoints` 与分组字段分维度），历史 `comparison.differences` 同时含可机读 `currentValue/otherValue/differenceValue/valueUnit/differenceUnit`（不可比时 `differenceValue=null`）。账本截断或关键字段损坏会禁止宣称同口径批次差值并降级 `meta.data_quality`；对比自身 `run_id` 按输入校验拒绝；`include_raw=false` 省略原始数组、索引型 `groupDrilldowns` 与 `summary.ledger_rows`。缺失/截断/损坏字段显式降级，不用 0 冒充，也不输出精确排名。历史比较只有在区间、快照日期覆盖、期初状态、冻结版本/费用假设与行情质量可核实同口径时才计算差值；实验报告仍用 `research experiments list/show` 只读查看。
- 实现细节与字段/单位以 [scan 模块文档](docs/agent/scan.md)、[trading 模块文档](docs/agent/trading.md) 和 `research schema` / `-h` 为准。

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

## 2026-12-25 共享资源并发治理

- 同一数据目录下的 `auction`/`prep`/`factor build`/`scan`/`review`/`assets` 回填与同步/`buy`/`sell`/`sim-trade config`/`review-account` 增量续算与删除/`bs-eval` 按资源日期/对象串行（锁在 `<DQ_DATA_DIR>/locks/`，等待预算分级：auction 60s、prep 180s、factor/scan 120s、信号 10s、配置 5s、续算立即 busy；busy 输出结构化 `lock_busy` 并非零退出）；独立日期/账户/只读查询并行，旧库只读命中与 dry-run 不建锁文件。
- `assets.db` 新增本地竞价批次证据表 `auction_runs`（不进云端同步）；竞价失败/空盘口/行情缺失/证据失效不放行交易买入依赖，空池合法且清旧快照。设计与锁键表见 `docs/solutions/2026-12-25-cli-resource-locks.md`。

## 2026-12-25 主验收返修补充

- 交易前置严格校验确切竞价采集批次（batch_id/请求键/采集 mode/快照摘要/全部已产出依赖因子）；无证据、读失败、重算成功、被新 force 批次替代均阻断依赖买入；持久化/运行中 prep 同口径重新核验且不阻塞主循环。T-1 prep 快照内容变化使依赖 T 日批次失效，采集发布前复核。
