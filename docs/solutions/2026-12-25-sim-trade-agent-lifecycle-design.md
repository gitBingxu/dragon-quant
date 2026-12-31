# Agent 模拟交易生命周期与账户配置

用户已确认实施（2026-12-25）。基线 `c75b8f4`，本任务沿用已完成的实时模拟交易与真实成交账本。启动/停止的操作范围仅为用户明确选择的掘金仿真账户。

> **历史记录说明（superseded，2026-12-31）**：文中提及的 Docker 官方本地 sidecar 配置与镜像验证是当时记录；Docker 部署路径已退役且不提供可运行回退。当前部署与排错请遵循 [sim-trade sidecar 部署指南](../guides/sim-trade-setup.md)（Windows 原生自动安装 / macOS SSH，显式自定义 `sidecar_cmd` 仍受支持）。

## 验收目标

| KR | 可验收结果 |
|---|---|
| KR1 | Agent 能按用户明确指令配置、脱敏查看及只读验证模拟账户。现有配置部分更新和优先级保持兼容，凭证不进入命令参数、报告、日志或运行状态。旧 CLI 缺失新叶子能力时准确提示。 |
| KR2 | `sim-trade start [--workspace ...] [--strategy ...] [--config ...] [--poll-seconds ...] [--json]` 非阻塞地启动当日自动交易，独立于 Agent 会话存活，只有确认子进程已取得账户锁且登录/读取正确账户后才报告 running；初始化中可报 starting，失败可追溯。重复启动同账户不新开运行进程。 |
| KR3 | `sim-trade status [--account-id ...] [--json]` 查询该账户的实际运行生命周期及最近安全诊断/日志路径，跨 Agent 会话可用。进程已退出、被杀、损坏/陈旧状态、仍在启动/停止和正常完成可辨识；未配置/不存在的状态只读无副作用。 |
| KR4 | `sim-trade stop [--account-id ...] [--json]` 协作停止当前账户的明确运行实例，阻止新的交易决策与提交，清理 sidecar，保留已有委托/持仓和账本，等待退出并明确停止成功/尚在停止/无法验证；不误停其他账户、无关 PID 或新实例。可重复调用，支持异常和并发启动/停止。 |
| KR5 | Agent Skill 意图路由、T0/T1 矩阵及执行步骤完整，明确选择仿真账户后用户说开启/关闭/配置就是该动作授权；跨日不会自动重启，不在研究/复盘等无关请求中隐式开启，不直接发个股委托。账户实际下单由既有 `sim-trade run` 执行。 |
| KR6 | 隔离测试证明生命周期、失效恢复、并发、账户隔离、凭证安全、交易时点及停止门禁、真实 CLI/技能路由、原有交易和 legacy 命令、Node 打包/安装契约。实账户不在本次实现中发单。 |

## 技术方向

Skill 只作为 Facade，复用 CLI 的配置和实时运行服务。单纯让 Agent 保存终端会话 ID 或 PID 的方案依赖宿主且无法可靠跨会话停止；采用本地账户作用域 lifecycle 控制器与协作停止协议。控制器不复制交易规则，CLI `run` 仍是唯一交易执行入口，CLI `start` 使用同一 Python 解释器启动受管子进程。`status/stop/config/check` 不构造行情 provider，start 的行情与交易日校验由原有 run 执行。用 Adapter 隔离子进程启动与测试注入，用显式状态机表述进程生命周期，无需新增依赖或数据库表。

```mermaid
flowchart LR
    U[用户明确指令] --> S[dragon-quant Skill]
    S --> C[config show/set / check]
    S --> L[start/status/stop]
    L --> R[账户级运行状态与协作停止请求]
    L --> W[受管 run 子进程]
    W --> A[原有账户锁与实时交易调度]
    R --> A
    A --> B[掘金仿真 sidecar]
    A --> J[既有委托/成交账本]
    W --> G[脱敏状态和运行日志]
    G --> L
```

### CLI 与控制行为

- `sim-trade start` 使用当前生效账户配置，显式策略/workspace/config 参数按现有含义传递。保留 `run`、`recover`、`config` 原有默认行为；不新增隐式自启/跨日调度。启动窗口支持交易日开盘前与盘中，15:00 后不允许 start 开启新交易；交易日历失败时明确终止。无需 agent 后台 shell 能力；父进程快速返回且子进程保持独立（POSIX/Windows 支持，必要时说明实际验证范围）。迁移无需改旧业务数据库。
- `sim-trade status` 按有效账户或显式 `--account-id` 确定唯一对象。没有配置且未指定账户时清楚报告未配置；只读状态无需 token、无需访问券商或业务库，不建目录、零持久写入。输出结构化 `ok/state/account_id/run_id/trade_date/pid/ready/stop_requested/log_path/last_update/error` 等实际可验证字段；显示最近状态和有限脱敏日志摘要，不将过期日志当活跃证明。状态至少区分 starting/running/stopping/stopped/completed/failed/stale 或 unmanaged。
- `sim-trade stop` 以每次运行生成的随机 `run_id` 为标识，写入仅该运行可接受的停止请求；严禁 `killall`、`pkill`、任意 PID kill 或只凭历史 PID 识别。用户指令停止时立即设置协作标记；run 在启动、等待、每轮开始、前置启动、发单预检和真正的 `broker.order_volume` 前观察标记，发现停止则停止新决策/发单，已有 RPC 完成后退出并清理 sidecar。缩短睡眠以便及时观察停止；启动/查询超时或阻塞时 stop 有界等待，不能谎称已停止。成功仅在真实账户运行锁释放并且实例已终止/确认关闭后回报。已发送的市场委托可能仍成交，停止不自动撤单、清仓或重新提交；停机时最佳努力刷新并保留未结果状态，不将盘中停机当收盘。主/子进程异常留下陈旧状态时不破坏实际运行锁或在途委托。
- 每账户使用独立已有交易锁和额外生命周期控制锁/原子状态文件（私有数据目录，安全账户键可复用 existing `_lock_for` 或哈希确保无碰撞），不会泄漏秘密。父进程的启动预留、子进程注册和停止请求应以 nonce 匹配进行序列化，启动中 stop 不允许子进程随后交易。PID 只展示或辅助证据，账户锁、真实子进程握手、run_id 共同提供身份验证，避免并发启动接管与 PID 重用。常驻前台 `run` 最好同样登记并响应 stop；dry-run / once 维持既有语义，若不纳管则 status 明示，不对不明进程发信号。启动时校验冻结配置账户与子进程一致，不因并发 config 修改切换到错误账户；凭证留在既有安全配置/环境，禁止传入 token argv、状态文件/日志或命令模板。
- `sim-trade check [--json]` 使用既有 broker adapter 只读登录并获取资金/持仓/委托/成交，复用账户锁及已存在的原始字段校验，禁止调用写账本的 refresh 函数或真实下单；校验账户身份，返回脱敏状态和可选资金/计数，不展示 token。运行中已占锁则提示忙及可用状态，不并开 sidecar。配置使用 `config show`/`config set --token-stdin`；部分更新直接读取脱敏现状、复核来源；非秘密字段由 agent 填写，token 由支持无回显/安全 stdin 的宿主输入，若无安全输入渠道则用户在本地交互输入一次而 Agent 继续用 `check` 核对；不要求用户在聊天发明文 token，不反复重输已存在 token。不得将 `sidecar_cmd` 任意推荐为 shell 指令，使用现有官方本地 Docker 配置。

### Skill 及分发

新增第十二类「自动模拟交易管理」；白名单只开放本任务叶子 `start/status/stop/check/config set/config show`（如使用 dry-run 仅显式相应白名单，不开放真实下单或清配置/恢复等未请求高影响动作）。更新 references/commands、safety、operations 或新增一份按需加载短 reference，修订与新能力冲突的旧「不开放下单」说法，保持实盘与模拟明确。查询 T0（只读 check 可能长时间连接），启动、停止、配置 T1；明确用户指令已授权动作范围，不额外问确认。用户只说「开启量化交易」且上下文明确有仿真配置时直接选择当前仿真账户；账户不清楚或实盘意图时不擅自启动。`start` / `status` / `stop` 的退出和实际结果同时核实，stop 未完成如实汇报。Skill 本身不负责长期调度与持有进程句柄。

Skill 与 npm package 版本独立，新增能力适用 minor `1.1.0`，同步 package.json 与 frontmatter；保留最低既有 CLI 要求，使用真实叶子探测识别未发行新能力，doctor 增加新叶子探测并保留旧能力。更新 README、模块 owner 文档、覆盖映射及配套检查；本地仓库实现不直接发布 npm/PyPI、升级全局 CLI 或修改用户已安装 Skill。用户已授权本任务独立提交，由 main 验收后创建 commit。

## 验证边界

假时钟、fake broker/行情源、隔离数据目录、真实子进程或可靠注入。覆盖 09:25 前启动、登录失败、收盘后启动拒绝、即时重复 start、并发 start/stop、停止时 broker RPC 在途、状态缺失/损坏、账号切换、多账户锁隔离、前台 run/dry-run、启动父进程退出后独立 status/stop、stop 最终不调用新下单、已有委托保留、无凭证落盘/日志泄漏、旧版本叶子缺失及 skill 命令白名单。全量 E2E、针对受影响的单元/集成测试、npm test，其他全量离线测试在可行时执行。不要对真实掘金账户启动自动交易，也不改变当前用户的模拟账户设置或本机 Docker 镜像。

## Main 终审记录（2026-12-25）

- 独立生命周期审查（`cb-20261225T041707Z-4bb7e700`）发现的 10 项问题由原执行会话 `cb-20261225T032916Z-5d813209` 第 1 轮续接修复，Bridge 契约通过，自审 `SAFE_TO_MERGE`，未解决 BLOCKER 0。修复覆盖控制失效关闭、专属运行租约、启动预留期限、并发身份校验、严格停止证据、锁内清理、真实交易日绑定、CLI 就绪语义与凭证安全。
- 执行者返修后全量隔离 Python 单元/集成 3711 passed、2 skipped、1611 subtests passed；全量 E2E 375 passed；harness self-check OK；npm 175 passed。Main 定向复测 183 passed，随后补充无登记记录且账户锁状态未知的停止门禁及回归断言，重跑生命周期/Skill/模拟交易 E2E 119 passed。该局部修复将未知锁状态明确标 `unverified`，禁止误报停止成功，不改变交易逻辑。
- 本机现有账户实测 `sim-trade status --json` 返回 `stopped`（有配置、账户锁未占用），`sim-trade check --json` 返回 `ok=true`、`state=verified`、`identity_ok=true`、`verified=true` 且无校验问题。只读查询结束后未启动自动交易，无任何委托发送或交易数据库写入。后台启动/停止由隔离 helper 子进程和 fake broker 验证，实际 Windows 生命周期分支及现场自动委托尚未验证。
