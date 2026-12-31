# sim-trade — 自动模拟交易生命周期（仅仿真账户）

**何时读我**：用户要求部署/安装/配置/查看/核对/开启/停止仿真自动交易，问“帮我装/配置掘金仿真环境”“Mac 怎么连 Windows 掘金”“为什么启动不了”，或旧 CLI/旧 sidecar 缺少新能力需要准确降级时。本文件只开放**仿真账户**的 `sim-trade start/status/stop/check/logs/config show/config set --token-stdin`；实盘、手工个股委托、清配置与恢复不在白名单，也不把 `sidecar_cmd` 推荐为任意 shell 指令。

## 部署与配置流程（独立 npm 安装、无仓库文档时也可照做）

**有序列出**（除配置与最后一步启动外均为只读）：

1. **只读诊断**：先 `dragon-quant -v` 确认满足 `min-cli-version`；再对本次叶子取 `-h`（如 `sim-trade check -h`），**不要用父级 `-h` 推断叶子存在**。运行 `sim-trade config show --json` 看来源 `sources` 与当前 `account_id/strategy_id/endpoint/sidecar_cmd/token_set/token_mask/simulation_account_confirmed/simulation_authorization/simulation_binding`，以及 `sim-trade status --json`（两者只读、不构造 provider、不改配置）。确认平台（Windows/macOS）与 Windows 本机掘金终端是否已登录仿真账户。
2. **平台判断与前置**：
   - **显式非空 `sidecar_cmd`**（CLI/env/文件）始终优先并跳过本地安装检查（受信任 SSH 启动器或自定义命令）。
   - **Windows x64 本地**（CLI 与 sidecar 同机）：默认使用 `%LOCALAPPDATA%\dq-gm-sidecar` 独立 `.venv`；前置是 Windows 本机已安装并登录掘金终端（仿真账户），取得掘金策略 ID，并确认终端服务地址（通常 `127.0.0.1:7001`，以终端实际配置为准）。
   - **macOS**：不直接运行 gm，经 SSH 驱动 Windows 主机：Windows 侧需完成安装并由管理员人工配置 OpenSSH/防火墙/公钥；Mac 侧准备密钥并逐字核对主机指纹，**必须** `StrictHostKeyChecking=yes`，禁止 `StrictHostKeyChecking=no`；`endpoint` 填**相对 Windows 主机**的终端地址（`127.0.0.1:7001` 指 Windows 本机，不是 Mac 本机）。完整部署指南：<https://github.com/gitBingxu/dragon-quant/blob/main/docs/guides/sim-trade-setup.md>（不要擅自操作 SSH、密钥、防火墙或执行任意 shell）。
3. **按需配置**（T1，非秘密字段用明确参数；token 只经安全无回显 stdin）：
   ```bash
   dragon-quant sim-trade config show --json  # T0：看 token_set 与来源
   # 首次/新增 token（安全无回显 stdin；占位值 REPLACE_* 需替换为真实值）
   dragon-quant sim-trade config set --account-id REPLACE_SIM_ACCOUNT_ID --strategy-id REPLACE_JIMENG_STRATEGY_ID --endpoint REPLACE_HOST_PORT --token-stdin
   dragon-quant sim-trade config set --endpoint REPLACE_HOST_PORT --json  # 已有 token（token_set=true）局部更新：省略 --token-stdin，只传要改的非敏感字段
   dragon-quant sim-trade config set --sidecar-cmd 'ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes REPLACE_WINDOWS_USER@REPLACE_WINDOWS_HOST "cmd.exe /d /c call \"C:\Users\REPLACE_WINDOWS_USER\AppData\Local\dq-gm-sidecar\run-sidecar.cmd\""'  # Mac/跨机受信任 sidecar_cmd（整段单引号）
   ```
   `token_set=true` 时**不要重复索取** token，省略 `--token-stdin` 只局部更新要改的非敏感字段；不把 token 放进聊天、argv 或日志；没有安全 stdin 渠道时请用户在本机终端完成一次无回显输入，助手随后用 `check` 核对。具体占位值由执行者按用户明确提供内容替换后再使用。
4. **显式仿真绑定**：只有用户明确确认当前生效 `account_id`/`strategy_id`/`endpoint` 三元组确属仿真账户后，才执行 `dragon-quant sim-trade config set --confirm-simulation-account --json`（无需重输已有 token）；不能以配置完成或“准备启动”代替确认，不按账户名/ID 猜测；三元组任一字段变更若未在同次命令确认会原子清除绑定。用 `config show --json` 核对生效三元组匹配。
5. **只读 `check` 结合返回判断**（T0，可能较慢、不安装）：`dragon-quant sim-trade check [--workspace ...] [--strategy ...] [--config ...] --json`；按 `ok/identity_ok/simulation_ok/simulation_authorized/trust_basis/simulation_evidence` 与 `issues/diagnostics` 判断（见下方 `check` 段）。
6. **有单独启动授权才启动**：用户明确要求开启后执行 `dragon-quant sim-trade start --json`；只有退出 0 且 `ok=true`、`state=running`、`process_ready=true` 才报已启动，`process_ready` 只表示进程/身份/仿真校验就绪，不等于可交易（看 `business_status`/`tradable`）。

**Windows 安装与手工包**：Windows x64 本地默认安装缺失/不兼容/损坏时，`start` 先只读探测（仅 `hello`/`shutdown`，无 token/login）；交互 TTY 且非 `--json` 提示默认 Y，非交互或 `--json` **必须显式 `--yes`** 授权安装/修复。`start --yes` 需同时具备启动与安装修复授权，日志只到 stderr、stdout JSON 纯净，失败/拒绝/超时（含 UAC/网络/重启需求）稳定失败且不启动 worker。**用户只要准备环境/安装（不启动）**：只做只读检查环境并给出手工安装途径后即可结束，不必绑定账户、配置账户或启动；不用 `start --yes` 充当安装命令，`check` 也不安装。手工包下载：<https://github.com/gitBingxu/dragon-quant/raw/main/artifacts/dragon-quant-windows-sidecar.zip>；解压后双击 `setup_jimeng_sidecar_windows.cmd`，或运行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\setup_jimeng_sidecar_windows.ps1 [-InstallDir REPLACE_INSTALL_DIR]`；只支持 x64 Windows，默认装到 `%LOCALAPPDATA%\dq-gm-sidecar`（详见部署指南）。**macOS 无显式 `sidecar_cmd`** 会返回结构化 `sidecar_setup_required` 与部署文档链接：说明按文档配置 Windows 主机 SSH 作为 `sidecar_cmd`，或显式自定义受信任 `sidecar_cmd`；不擅自改配置/绑定。`status/stop/logs/config/help` 不探测/不安装；`check` 只读探测与账户验证、不安装。

## 常见错误 → 下一步

| 现象 / 返回 | 含义与下一步 |
|---|---|
| `config show` 字段缺失或 `sources` 来源不符 | 按生效来源补齐/核对 `account_id`/`strategy_id`/`endpoint`（token 仅 `--token-stdin` 或保留已设值）；不把 `config show` 字段缺失当作 `status` 的 `unconfigured`。 |
| `status` 返回 `unconfigured` | 生效配置未完整建立；需要账户配置时按需补齐并显式确认，仅准备环境则给出手工安装途径后结束。 |
| 绑定未确认（`simulation_account_confirmed=false` 或 `simulation_authorization` 不匹配） | 先排除身份/证据等失败；核对生效三元组确属仿真后，由用户明确确认再 `config set --confirm-simulation-account --json`；不以配置或启动意图代替确认。 |
| `check` 返回 `busy` 或已有运行实例 | 只读 `status` 核对，不强行启动/杀进程；已 `running` 且就绪不重启，稍后再 `check`。 |
| `check` 返回 `simulation_ok=false` 或身份/凭证/仿真失败（`issues` 非空） | 不得直接归类为未绑定，也不以手动绑定绕过；先按 `issues`/`diagnostics` 排除身份不一致、实盘账户、证据异常、未知原因或登录失败；核对 Windows 终端登录与账户/策略 ID，不在聊天索要 token、不输出原始敏感配置（`token_set=true` 不重复索取）。 |
| `sidecar_setup_required` | macOS 配 Windows SSH 或显式受信任 `sidecar_cmd`；Windows 默认安装缺失/不完整 → 手动 ZIP，或具备启动+安装修复授权后 `start --yes`；`check` 只报告不安装。 |
| `sidecar_setup_authorization_required` / `sidecar_setup_declined` | 非交互/`--json` 缺 `--yes` 或交互拒绝：确认双重授权后加 `--yes`，或改用上述手动安装。 |
| `sidecar_outdated` / `sdk_missing` / `sidecar_source_mismatch` / `sidecar_version_mismatch` | sidecar 缺 `simulation_evidence_v1`/`trading_dates_v1`/`configured_simulation_account_v1` 或版本不符：按部署指南更新/重装（或授权 `start --yes` 修复），不继续交易。 |
| `sidecar_probe_timeout`/`sidecar_install_timeout`/`sidecar_install_failed`/`sidecar_process_check_failed`/`sidecar_install_in_use`/`sidecar_platform_unsupported` | 权限/超时/占用/平台不兼容：按错误码与 stderr 日志排查，恢复后只复核不误启动；不自动覆盖安装、不反复重试。 |
| `strategy_mismatch`/`config_mismatch`/`authorization_mismatch`/`source_mismatch`/`source_unverified` | 旧实例运行旧策略/旧配置/旧源码：`status` 只读说明，不把旧实例说成新配置已生效；需切换先停止并确认 `verified_stopped=true`。 |
| 旧 CLI 缺叶子或缺参数（如无 `--confirm-simulation-account`） | 提示该 CLI 版本不支持此能力、建议升级；按真实 `-h` 只做可用旧能力，不猜测参数、不伪造 JSON 或绑定。 |
| `start` 未就绪（`starting`/`stopping`/`stale`/`unmanaged`/`unverified`/`pending`） | 按 `state`/`error`/`log_path` 如实报告；仅 `running`+`process_ready=true` 算启动成功，`stop` 仅 `verified_stopped=true` 报已停止。 |

## 意图与授权

- 用户明确指定仿真账户后说“开启/关闭/配置”即构成对应 T1 动作授权，**不重复确认**；授权按账户与动作持续有效，越界或撤回才补确认。只读 `status/check/logs/config show` 为 T0 可直接执行，`check` 无需授权；账户不清楚、或用户表达实盘/直接下单意图时**不擅自启动/配置**，先澄清账户与动作。
- 保留显式账户：默认账户之后可能被改，已知目标账户时 `status/stop` 传 `--account-id ACCOUNT_ID`；`start` 使用当前生效配置，启动前用 `config show --json` 核对账户，若与用户指定不一致先处理账户配置，不盲目 start。区分两个策略 ID：`--strategy` / `--workspace` 是本地策略选择（如 `builtin:bs_optimized`），`config set --strategy-id` 是**掘金终端策略 ID**。`status` 的 `local_strategy_id`、`strategy_params_hash` 与 `jimeng_strategy_id` 不得混用；同一策略同一有效参数（不论显式/默认）指纹一致；重复 `start` 若策略/参数不同报 `strategy_mismatch=true`，若掘金策略 ID/终端/sidecar 配置不同报 `config_mismatch=true`，user 策略源码/冻结快照变化或无法核验报 `source_mismatch=true`/`source_unverified=true`（明确旧实例仍运行旧版本、不自动替换），均不把旧实例说成新源码/新配置已生效。
- 不在回测、分析、复盘、因子等无关请求中隐式 `start`；不创建长期调度，Skill 按单日运行限制说明，不开放跨日连续运行、不跨日自动重启或影子参数；若用户已有跨日连续实例，只读 `status` 如实说明，不能误报次日不会运行。盘前/日历未确认时可等待但**禁止下单**；已确认非交易日拒绝启动（券商日历需有前后有效交易日佐证才判断假期，单边/无效日期一律待确认）；15:00 后拒绝启动。Skill 只做路由与结果解释；实际账本/委托仍由既有 `run` 运行服务在模拟账户内执行，Skill 不直接发送个股委托。

## 执行前检查（含旧 CLI/旧参数/旧 sidecar 降级）

1. `dragon-quant -v` 满足 `min-cli-version`；再对本次叶子取 `-h`（如 `sim-trade start -h`、`sim-trade status -h`），**不要用父级 `-h` 推断叶子存在**。旧 CLI 缺少新叶子或新参数（如 `--confirm-simulation-account`）时明确说明“该 CLI 版本暂不支持此新能力，可升级后使用”，只使用真实可用的旧能力；不要猜测参数或伪造 JSON 状态。`doctor` 的叶子探测只提示缺失，不代表旧能力失效或需要重装 Skill。sidecar 必须声明 `simulation_evidence_v1`/`trading_dates_v1` 能力；配置了显式仿真账户确认绑定时还必须声明 `configured_simulation_account_v1`。旧 sidecar 报 `sidecar_outdated` 时提示更新 Windows 原生 sidecar 安装包（重装以复制当前 `jimeng_sidecar.py`/`gm_strategy_stub.py`）或为显式 `sidecar_cmd` 更新到当前 sidecar 源，不要继续交易。

## 配置（T1，凭证安全）

- 先 `sim-trade config show --json` 看当前 `account_id/strategy_id/endpoint/sidecar_cmd/token_set/token_mask/sources`；`token_set=true` 时**不要重复索取 token**，局部只更新用户要改的字段。非秘密字段由 Agent 用明确参数填写；不接受 `--token` 参数（凭证不进入 argv/shell history）。token **只通过安全无回显 stdin**：`sim-trade config set ... --token-stdin --json`（TTY 使用 getpass 无回显），不得放进聊天明文、argv、日志、状态或命令模板。宿主提供安全 stdin/无回显输入时直接经其输入；若没有安全渠道，请用户在本地终端执行一次无回显输入（不要把 token 发给 Agent），完成后 Agent 继续用 `check` 核对。
- 显式仿真账户确认（2026-12-27）：用户确认当前配置确为仿真账户后，可执行 `sim-trade config set --confirm-simulation-account --json`（无需重输已有 token）把生效的 `account_id`/`strategy_id`/`endpoint` 精确三元组写入本地非秘密绑定；不会自动确认旧配置或按账户名/ID 猜测，任一绑定字段变更若未在同次命令确认会原子清除绑定（token 修改不影响绑定）。`config show --json` 的 `simulation_account_confirmed`/`simulation_authorization`/`simulation_binding` 反映当前生效三元组是否匹配；env/CLI 覆盖导致不匹配时绑定不生效，需先核对或重新确认。不以配置完成、配置来源或启动意图代替用户的明确确认。
- 环境变量 `DQ_JIMENG_*` 优先于配置文件；`status/check/start` 展示生效账户，worker 启动时再次复核生效配置与冻结配置/授权身份一致，重复 `start` 授权不一致报 `authorization_mismatch=true`（旧记录默认未确认）。`sidecar_cmd` 只用于配置受信任的 sidecar 启动命令（如 Windows 原生 `run-sidecar.cmd` 的 SSH 启动器或用户受信任的自定义命令），不把其当任意 shell 工具推荐；配置动作不构造行情 provider。

## 只读核对 `check`（T0，可能较慢、不安装）

- `sim-trade check [--workspace ...] [--strategy ...] [--config ...] --json` 只读登录并验证账户身份/仿真证据/资金/持仓/委托/成交原始字段；**不下单、不写账本/持仓/委托、不安装**，但仍会占用账户锁，运行中返回 `state=busy` 时提示稍后或先 `status`。校验返回 `ok`、`identity_ok`、`simulation_ok`、`simulation_authorized`、`simulation_authorization`、`trust_basis`、`simulation_evidence`、`verified`、`cash`、计数、`local_strategy_id/strategy_params_hash/jimeng_strategy_id` 与 `issues/diagnostics`；策略身份按**当前有效选择/参数**计算，不拿历史运行记录或内建默认冒充。**证据与授权分开解释**：`simulation_evidence.verified` 只反映可信 SDK 渠道证据（`gm_account_channel`/`Type_Simulate`）；真实 gm 3.0.194 已知限制（`sdk_no_trusted_channel_type_api`）下它保持 `false`，仅当精确本地确认绑定生效才 `simulation_ok=true`、`simulation_authorized=true`、`trust_basis=confirmed_config_with_known_sdk_limitation`；无绑定/错账号/实盘/畸形/未知原因均 fail-closed，不得把 `simulation_ok` 说成 SDK 已验证，也不得伪造证据来源或展示原始报错/token。

## 开启 `start`（T1）

- `sim-trade start --json [--workspace ...] [--strategy ...] [--config ...] [--poll-seconds ...]`；独立子进程不依赖当前终端，父命令返回后继续运行。
- **账户优先启动（2026-12-27）**：真实 `once/run/start` 在本地配置/时间、账户锁与生命周期控制/停止校验后，先一次连接并严格校验账户身份、资金 `available/nav`、持仓/委托/成交原始容器（合法空列表可接受；缺失/畸形/RPC 失败或仿真未授权即 fail-closed），通过后才解析/冻结策略运行时、查询交易日历/行情与启动前置；失败不触网（行情/日历）、不加载用户策略、不写账本、不发单、不 ready，并释放 broker/锁/租约。已确认非交易日在只读账户校验后拒绝；启动快照仅在短时时效内复用于首次账本同步，发单前仍会重新刷新校验。`check` 仍只读无账本写入，dry-run 不连接券商。
- **只有**退出 0 且 JSON `ok=true`、`state=running`、`process_ready=true` 才报告已启动；`process_ready` 只表示进程/身份/仿真校验就绪，**不等于业务可交易**（看 `business_status`/`tradable`/`buy_allowed`/`sell_allowed`）。重复 `start`：同一账户同一策略/参数的已就绪实例幂等成功（`already_running=true`）；策略/参数不同返回 `strategy_mismatch=true`、`ok=false` 且不新开进程；启动中返回未就绪（`ok=false, state=starting`）；失败/超时展示 `error`、`run_id`、`pid`、`log_path`，引导用 `status` 查看、必要时 `stop`；不得在已有活跃启动预留、账户锁被占用或状态未知时覆盖预留。

## 查询 `status`（T0，只读零写入）

- `sim-trade status [--account-id ID] --json` 无需 token：默认仅解析生效账户 `account_id`（仍检查配置文件权限，不校验/输出 token 值），不构造 provider/broker、不建目录；缺配置为 `unconfigured`，无记录为 `stopped`。状态区分 `starting`/`running`/`stopping`/`stopped`/`completed`/`failed`/`stale`/`unmanaged`/`unverified` 与 `pending_stop`（进行中的停止请求不等于已停）；`process_ready=true` 仅在真实持有账户锁与专属租约且实例已验证时成立。
- 业务字段：`business_status`、`tradable`、`buy_allowed`、`sell_allowed`、`business.market_calendar/market/prep/reconciliation`、`business.positions`，`business.warnings` 含 `missing_prerequisites`/`overnight_positions`/`inflight_orders`/`anomalies`。行情状态按本轮实际买卖报价读取证据计算（`market.status`: ready/partial/unavailable/stale/empty_no_quotes/not_evaluated）；盘前/午休/14:57 后/收盘/全阻断/行情未就绪/无证据时顶层与嵌套买卖权限均为 false；部分失败展示失败标的，不阻断其他有行情持仓的保护性卖出；正常空池不被误报为行情源故障；盘前日历未确认标 `trading_day_unconfirmed`，假期需可信窗口前后有效日期佐证。
- `stale` 表示进程退出/被杀/锁或专属租约未持有/启动预留过期/状态损坏；`unmanaged` 表示账户锁被未登记进程占用；`unverified` 表示无法核验账户锁状态。不要把过期日志或历史 PID 当运行证明。展示 `run_id/trade_date/pid/process_ready/local_strategy_id/strategy_params_hash/jimeng_strategy_id/business/error` 与有限脱敏 `log_tail`。
- `status --json` 新增只读 `health`：区分进程/业务/健康；展示当前阶段、最近成功、运行时长与最近周期耗时、本轮唯一非 skipped 委托/已应用成交/成交量/原视图在途（缺数据为未知、0 与缺失区分）、累计/连续错误与恢复时间、行情/连接/对账/交易阻断原因、日志异常与账户/行情/对账结论；`waiting/waiting_market/first_cycle` 等正常等待不误报，单轮失败 `degraded`，连续≥3轮或未解决对账异常 `unhealthy`，活跃交易期超过 180s 无进展 `stalled`；旧记录/无进度显示 `legacy_unknown`/`unknown`。**health 是诊断字段，不改变既有业务权限语义**；发生陈旧/异常时用 `health.permissions_stale=true` 与显眼提示标明，不得把健康状态当作交易许可或替用户判断可交易。启动中/停止中/超时未确认均不得报告 running 或就绪；控制证据丢失（记录/停止标记/租约异常）时 fail-closed 停止新决策/发单，如实报告失败/停止状态，可用 `status` 确认。

## 停止 `stop`（T1，协作）

- `sim-trade stop [--account-id ID] --json` 只针对该账户当前明确运行实例写入停止请求，可重复调用；不误停其他账户、无关 PID，也不按历史 PID 杀进程。
- 停止立即阻止新的决策/发单（启动、等待、前置、每轮和发单预检观察标记），清理 sidecar/运行锁；**不撤销已有委托、不清仓、不删账本**，已发出委托可能仍成交，保留原有持仓/委托状态。
- 只有退出 0 且 `ok=true`、`verified_stopped=true` 才报告已停止；`pending=true`/`state=stopping` 时明确说“尚未确认停止”，按其 `error`/`log_path` 继续 `status` 或再次 `stop`，不得谎称成功。无运行记录/陈旧记录按返回的 `state` 如实说明；目标记录被替换/缺失、锁或租约状态未知、无 PID 或 PID 重用、停止标记损坏/属于其他运行时均不得报成功。停止与盘中自然完成不同：用户停机只做尽力刷新，不把盘中停机当作收盘，也不标记次日收盘未终态语义。

## 只读事件日志 `logs`（T0）

- `sim-trade logs [--account-id ID] [--run-id RUN] [--date YYYY-MM-DD|YYYYMMDD] [--level debug|info|warn|error] [--event NAME]... [--order-id N] [--tail N] [--follow] [--json]`：只读查询按账户/日期/运行隔离的 `sim-trade/lifecycle/logs/<account_key>-<YYYYMMDD>-<run_id>.events.jsonl`；缺省按账户选最近运行，**绝不跨账户扫描或构造 provider/broker**，不 mkdir/不写入/不清理/不触发重试或恢复。`--level` 为最低级别（不区分大小写，默认 info）；`--event` 可重复表示 OR；`--order-id` **只按 `local_order_id` 精确匹配**（不把同数值 `fill_id` 当订单）；`--tail` 默认 100（1–1000）取匹配尾部并返回 `has_more/matched/returned`；`--json` 非 follow 返回单对象，`--follow --json` 输出 NDJSON 事件行与末尾 `summary`（无文件但当前活跃 run 匹配时绑定等待，有超时/终态宽限，Ctrl-C 安全退出），`stream_reset` 表示轮转/截断复位；Ctrl-C 清理后退出 130 无栈。
- 无数据/损坏行/截断/旧记录安全退出（exit 0，meta 标 `corrupted_lines/truncated/scan_limit_hit/legacy_log_path`）；旧 `.log` 仅提示路径不解析冒充结构化事件；参数/路径安全/权限错误非零（2/1）；符号链接、路径穿越、非法 `run_id`/日期均拒绝。日志只用于诊断与追溯：**不得**由日志驱动自动重试、补单、改门禁或传播权限；事件中不含账户明文/token/配置/原始券商报文/堆栈。

## 响应纪律

读取退出码与 JSON（`ok/state/error/busy/stale/pending/verified_stopped/already_running/strategy_mismatch/process_ready/business_status/tradable`），不只看一行文字；`busy`、`stale`、`starting`、`stopping`、`failed` 各有对应话术，不展示 token 或敏感原始记录，不承诺收益或已撤单/已清仓。
