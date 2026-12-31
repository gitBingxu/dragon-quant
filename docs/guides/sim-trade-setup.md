# sim-trade sidecar 部署与排错指南（Windows 原生 / macOS SSH）

> 适用：`dragon-quant sim-trade` 的 gm SDK sidecar 部署、首次安装、只读核对与排错。
> 稳定链接（错误提示/Agent 引用）：<https://github.com/gitBingxu/dragon-quant/blob/main/docs/guides/sim-trade-setup.md>
>
> 凭证纪律：不要在聊天、命令行 argv、日志、仓库或工单里粘贴 token。token 只经
> `dragon-quant sim-trade config set --token-stdin` 的安全无回显 stdin 输入。

## 平台路由（默认行为）

| 场景 | 行为 |
|------|------|
| 任意平台显式非空 `sidecar_cmd`（CLI/env/文件） | **始终优先**，沿用原有 `shlex` 解析；跳过本地安装检查与探测（包含 SSH、自定义命令、测试注入） |
| Windows x64 无显式 `sidecar_cmd` | 使用 `%LOCALAPPDATA%\dq-gm-sidecar` 独立 `.venv\Scripts\python.exe -X utf8 -u ...\jimeng_sidecar.py` 直接 argv 启动（不经 cmd.exe/shlex）；本地子进程随 broker 生命周期关闭，**无需常驻服务/SSH** |
| Windows ARM64 / 32 位无显式 `sidecar_cmd` | 明确拒绝（`sidecar_platform_unsupported`）；如自行提供显式 `sidecar_cmd` 则交给用户自行验证 |
| macOS 无显式 `sidecar_cmd` | 不再默认使用本机 Python：返回结构化错误 `sidecar_setup_required` 与本文档链接，提示配置 Windows 主机 SSH（可让 Agent 按文档协助）或显式自定义 `sidecar_cmd`；不隐式改 `sidecar_cmd`/`endpoint`/授权绑定 |
| Linux 等其他平台无显式 `sidecar_cmd` | 保留既有默认：当前 CLI 解释器 + `jimeng_sidecar.py`（gm 需自行兼容该解释器） |

`sim-trade start`（以及非 `--dry-run` 的 `sim-trade run`）会在进入既有生命周期/账户锁门禁前运行同一个 preflight：
Windows 默认安装已健康则直接启动（不调用安装脚本、不改安装/配置）；缺失、明确不兼容或可确认的损坏才允许安装/修复。
`status`/`stop`/`logs`/`config`/帮助/`--dry-run` **不探测、不安装**；`check`、`recover`、`buy/sell --live`
只走同一个纯 broker 命令解析，缺失时返回明确错误，不自动安装。worker 与普通 `broker.connect` 也只解析默认/检查启动状态，
不会自动安装或弹交互提示。

## Windows 本地：自动安装与已有安装

### 自动准备（推荐）

在 Windows 上（CLI 与 sidecar 同机）无需 SSH：

```bash
# 交互终端（stdin/stdout 均为 TTY 且非 --json）：检测缺失/损坏后会提示，回车默认 Y 安装/修复
dragon-quant sim-trade start

# 非交互 / --json：必须显式 --yes 授权安装（stdout 保持纯净 JSON，安装日志只到 stderr）
dragon-quant sim-trade start --yes --json
dragon-quant sim-trade run --yes --json          # 仅非 dry-run 生效
```

自动安装流程：

1. 只读健康/版本/源兼容探测：先比对默认安装的两条 sidecar 源（`jimeng_sidecar.py`/`gm_strategy_stub.py`）与当前包内
   canonical 源的字节/hash，再启动默认安装的 sidecar 仅发送 `hello`/`shutdown`（**不发 token、不 login、不连接券商/交易**，
   有界超时，安全解析 JSONL）。校验 `protocol=1`、`sdk_available=true`、能力 `simulation_evidence_v1` /
   `trading_dates_v1` / `configured_simulation_account_v1` 与固定 `gm==3.0.194` 版本。
   **源一致 + hello/shutdown 通过才算健康**（不以文件 hash 为唯一健康依据）；同 `gm==3.0.194` 但旧版 stub 路径缺陷源码
   会因源不一致被判为待修复，而不是误报健康。
2. 已存在且健康：直接启动，不重装、不改配置；重复/活跃同账户 `start` 优先保留原有生命周期语义（幂等/冲突/停止状态），
   不因探测或安装扰动正在运行的实例。
3. 只在**确证缺失 / 已知不兼容（旧能力/版本/协议/旧源）/ 确证损坏**时才按交互确认或 `--yes` 授权安装/修复；探测超时、
   启动权限异常、无有效 hello 响应、源不可读等未知/临时失败会返回结构化错误（保留诊断与文档链接）并**禁止自动安装/修改**。
   安装复用现行 PowerShell 实体安装器（来自包资源 materialize 到临时目录，不从互联网下载脚本），固定 argv 调用
   （`-NoProfile -NonInteractive -ExecutionPolicy Bypass -File ... -InstallDir ...`），`stdin=DEVNULL`、无 shell 拼接、
   子进程环境移除 `DQ_JIMENG_*`/token/secret、无暂停。
4. 安装日志只写 stderr；校验安装返回码后**独立重新探测（源一致 + hello/shutdown）**通过才继续；失败/超时/UAC 取消/
   网络错误均稳定失败，不假成功、不启动 worker。
5. 安装并发按**用户安装目录**串行（锁在安装目录外的 `%LOCALAPPDATA%\.dq-sidecar-locks\`），等待者取得锁后重新探测：
   若已被其他进程装好则复用，不重复下载/覆盖；锁内复核同账户生命周期状态，且在现有目录需修复时只读检查 Windows
   同用户进程是否正使用该默认安装（精确匹配默认 `.venv` 解释器/sidecar 脚本，仅回传 PID，不杀进程、不读取/打印命令行或
   凭证；若检测到在用或进程检查失败/未知则拒绝修复并给可操作提示）。确认缺失且目录尚不存在时无需进程检查。
   超时/Ctrl+C 会终止直接安装进程并保留未完成标记，后续自动安装会被阻止，确认无残留后删除标记可恢复（或按文档手动处理）。
6. 安装耗时在 worker 75s 启动计时/预留之外；安装完成后重新检查时间/配置/活跃状态，再进入既有账户锁、专属租约、
   账户身份、仿真授权与原始账户快照门禁（不绕过停止门禁）。不改变 `endpoint`、授权绑定或配置文件。

### 已有安装 / 手工 ZIP（双击或 PowerShell）

仓库跟踪的可分发包：[`artifacts/dragon-quant-windows-sidecar.zip`](../../artifacts/dragon-quant-windows-sidecar.zip)
（唯一源与 PyPI wheel/sdist 的 `dragon_quant/sim_trade` 包资源同源：`.cmd`、`.ps1`、`jimeng_sidecar.py`、`gm_strategy_stub.py`）。
重建：`.venv/bin/python scripts/build_jimeng_sidecar_windows_bundle.py`。

1. 把 ZIP 解压到 Windows 本地目录（可含空格）。
2. 双击 `setup_jimeng_sidecar_windows.cmd`（或运行
   `powershell -NoProfile -ExecutionPolicy Bypass -File .\setup_jimeng_sidecar_windows.ps1 [-InstallDir <目录>]`）。
   `scripts/setup_jimeng_sidecar_windows.{cmd,ps1}` 仅为仓库旧入口薄兼容 wrapper，指向同一 canonical 包资源。
3. 安装器仅支持 **x64 Windows**（拒绝 32 位/ARM64/PyPy），安装到 `<InstallDir>`（默认 `%LOCALAPPDATA%\dq-gm-sidecar`，支持含空格路径）：
   - 独立 `.venv`（复用已有 3.10–3.13 x64 CPython；缺失时从 python.org 下载固定 `3.13.17` x64 安装包，核对固定 SHA256 与
     Python Software Foundation Authenticode 后静默安装到 `<InstallDir>\python`，`InstallAllUsers=0`/`PrependPath=0`，不改 PATH/系统 Python）；
   - 缺少 VC++ 2015-2022 x64 时下载 Microsoft 官方 `vc_redist.x64.exe`、校验 Microsoft Authenticode 后静默安装（会请求 **UAC**）；
   - 独立 `.venv` 只安装固定 `gm==3.0.194`（`--only-binary=:all:`、`PIP_USER=0`，禁止 `--user`）；
   - 复制两条 sidecar 源并生成 `run-sidecar.cmd`（用相对 `%~dp0`，不依赖 PATH）；离线执行 `import gm`、`hello`、`shutdown` 验证；
   - 不启用/修改 SSH、防火墙、authorized_keys、网络或凭证；任何错误非零退出。
4. 已有可用安装直接启动即可；不要手动修改独立 `.venv`/sidecar 源（升级请用 `start --yes` 或重跑安装器）。

### Windows 掘金终端人工前置

1. 在 Windows 本机安装并登录掘金终端（仿真账户），确认策略 ID（`sim-trade config set --strategy-id ...`）。
2. `endpoint` 填 Windows 本机终端服务地址（通常 `127.0.0.1:7001`），确保本机可访问；端口以掘金终端实际配置为准。
3. 仿真账户确认：配置完整三元组后显式执行一次 `dragon-quant sim-trade config set --confirm-simulation-account`；
   真实 gm 3.0.194 的已知 SDK 限制下这是操作者授权，`check` 会区分 `simulation_evidence.verified` 与 `simulation_authorized`。
4. token 只经 `dragon-quant sim-trade config set --token-stdin` 无回显输入，不写入 shell 历史/聊天。

## macOS 通过 SSH 使用 Windows 主机（推荐跨机形态）

Mac 侧不直接运行 gm、不 `import gm`；`JimengSidecarBroker` 通过 SSH 的 stdin/stdout 驱动 Windows `run-sidecar.cmd`。
SSH 前置（Windows OpenSSH Server、端口/防火墙、用户公钥）需**人工另行获得授权配置**；安装器不会自动启用/修改。
本指南提供的命令仅用于配置与只读核对，不自动修改系统服务/防火墙/网络。

### 1. Windows 侧准备

- 完成上面的 Windows 原生安装（自动或 ZIP 双击），确认 `%LOCALAPPDATA%\dq-gm-sidecar\run-sidecar.cmd` 存在。
- 由有权限的管理员人工配置 Windows OpenSSH Server、所需防火墙端口与你的公钥（`authorized_keys`）。
- 在 Windows 本机人工读取并核对主机密钥指纹（示例）：
  `ssh-keygen -lf C:\ProgramData\ssh\ssh_host_ed25519_key.pub`

### 2. Mac 侧可信 host fingerprint 与 key

- 将公钥交给 Windows 人工加入对应用户，不通过聊天传输私钥/token。
- 首次连接前人工把 Windows 主机指纹与 Mac `~/.ssh/known_hosts`（或 `ssh-keyscan` 结果）逐字比对；
  **必须**使用 `StrictHostKeyChecking=yes`，禁止 `StrictHostKeyChecking=no`。
- 确认非交互登录可用（`BatchMode=yes`）：`ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 <user>@<windows-host> ...`。

### 3. Mac 配置与只读核对

```bash
# 1) 配置账户/掘金策略/终端地址/token（token 只经 --token-stdin 安全输入，不要在聊天里发）
dragon-quant sim-trade config set --account-id <ACCOUNT_ID> --token-stdin --strategy-id <STRATEGY_ID> --endpoint 127.0.0.1:7001

# 2) 配置 Windows SSH sidecar_cmd（整段单引号；内层路径引号用 \" 交给 Mac shlex 还原）
dragon-quant sim-trade config set --sidecar-cmd 'ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 <user>@<windows-host> "cmd.exe /d /c call \"C:\Users\<user>\AppData\Local\dq-gm-sidecar\run-sidecar.cmd\""'

# 3) endpoint 若变化（例如改为 Windows 本机 127.0.0.1:7001）会清除仿真绑定：核对后显式重新确认（无需重输 token）
dragon-quant sim-trade config set --confirm-simulation-account
dragon-quant sim-trade config show --json

# 4) 只读核对（不安装、不下单、不写账本/持仓/委托）
dragon-quant sim-trade check --json

# 5) 启动 / 状态 / 停止
dragon-quant sim-trade start --json
dragon-quant sim-trade status --json
dragon-quant sim-trade stop --json
```

- `endpoint`、`sidecar_cmd`、授权绑定不会被隐式改写；任何三元组变更都需显式确认。
- 含空格安装路径的 `sidecar_cmd` 示例：
  `"cmd.exe /d /c call \"C:\Users\John Doe\AppData\Local\dq-gm-sidecar\run-sidecar.cmd\""`。
- 不通过 HTTP/TCP 暴露 sidecar 服务；token 仍只经 SSH 加密 stdin 的 `login` JSON 传输，不进命令行/环境变量/日志。
- 如回到本地 Windows CLI 形态：**新配置**不写 `sidecar_cmd`（且未设置环境变量 `DQ_JIMENG_SIDECAR_CMD`）时自动走 Windows 本地默认自动准备。注意当前 `config set` 不接受空值，也没有单字段删除 CLI；**不要**用 `config clear` 试图清空 `sidecar_cmd`（它会删除整份配置，连带 token 与仿真账户确认绑定，需要重新配置/确认）。已有配置若已写死 SSH/旧自定义 `sidecar_cmd`，可把 `sidecar_cmd` 显式改为本机默认安装的等价路径（含空格路径需保留引号，Windows PowerShell 示例）：
  ```powershell
  $py = "$env:LOCALAPPDATA\dq-gm-sidecar\.venv\Scripts\python.exe"
  $script = "$env:LOCALAPPDATA\dq-gm-sidecar\jimeng_sidecar.py"
  dragon-quant sim-trade config set --sidecar-cmd "`"$py`" -X utf8 -u `"$script`""
  ```
  之后 `config show --json` 核对；此变更只改 `sidecar_cmd`，token 与已确认三元组绑定不变（`endpoint` 不变时）。如环境变量 `DQ_JIMENG_SIDECAR_CMD` 仍设置，它会继续优先于默认（需在启动环境中取消该变量）。

## 手工 ZIP、显式自定义 sidecar_cmd 与旧部署迁移

- 手工 ZIP：解压后双击 `setup_jimeng_sidecar_windows.cmd`；或按上文 PowerShell 命令带 `-InstallDir` 安装。
- 显式自定义 `sidecar_cmd`：任何平台只要显式设置 `sidecar_cmd` 就优先使用（沿用 `shlex` 解析，支持带引号参数），不再触发默认路由/本地安装探测；例如 SSH 启动器或用户信任的自定义 sidecar 命令。该扩展点保持通用，不绑定特定实现。
- 切换部署前先 `dragon-quant sim-trade stop --json` 确认 `verified_stopped=true`，禁止双实例；切换后再 `check --json`。

> **迁移说明（旧 Docker 部署已退役）**：仓库不再提供 Docker 镜像定义或构建脚本，Docker 部署路径已退役且不提供可运行回退；既有用户配置不会被自动改写。若已有旧的 Docker `sidecar_cmd`，请先 `dragon-quant sim-trade stop --json` 确认 `verified_stopped=true`，再按本指南迁移到 Windows 原生安装 + macOS SSH（或你自行维护的受信任显式自定义命令），不要继续把旧 Docker 命令当作受支持路径。

## 非交互/`--yes` 与 stdout/stderr 契约

- 交互安装授权：仅当 `stdin` 与 `stdout` 都是 TTY 且非 `--json` 时提示，回车（空输入）默认 **Y**，`n/no` 拒绝。
- 非交互或 `--json`：没有 `--yes` 稳定失败 `sidecar_setup_authorization_required`（含可操作提示与本文档链接）；
  `--yes` 可单独使用，也可与 `--json` 同用（`--yes --json`）。
- `--yes` 仅授权 Windows 本地默认 sidecar 的隔离安装/修复；不适用于 macOS 默认错误，也不会改动 `sidecar_cmd`/`endpoint`。
- 安装日志与提示只写 **stderr**；`--json` 的 stdout 始终是单一合法 JSON 文档（失败时为结构化错误 JSON）。

## 排错与稳定错误码

| 错误码/现象 | 含义与处理 |
|-------------|------------|
| `sidecar_setup_required` | macOS 无显式 `sidecar_cmd`（按上文配置 Windows SSH 或显式自定义 `sidecar_cmd`），或 Windows 默认安装缺失/不完整（`start --yes` 自动准备或手工 ZIP；`check` 只读返回该诊断，不安装/不 login） |
| `sidecar_source_mismatch` | Windows 默认安装的 canonical 两条 sidecar 源内容/版本不一致（例如同 gm 3.0.194 的旧 stub 路径缺陷源码）；`start` 经交互/`--yes` 修复，`check` 只读拒绝且不 login/不安装 |
| `sidecar_probe_timeout` / `sidecar_probe_failed` / `sidecar_source_unreadable` | 未知或临时性探测失败（超时、启动权限异常、无有效 hello、源不可读）；不会自动重装/修改，请检查安装目录权限、残留进程和重试或按文档手动排查 |
| `sidecar_process_check_failed` / `sidecar_install_incomplete` | 无法确认是否有同用户进程在用默认安装，或上次安装被超时/中断仍有未完成标记；拒绝自动覆盖，按提示确认无残留并清理标记后重试或手动处理 |
| `sidecar_platform_unsupported` | Windows ARM64/32 位默认安装被拒；使用 x64 Windows，或自行显式提供 `sidecar_cmd` |
| `sidecar_setup_path_unavailable` | 无法确定 `%LOCALAPPDATA%`/默认安装目录；显式设置 `sidecar_cmd` 或手工安装 |
| `sidecar_setup_authorization_required` | 非交互/`--json` 未加 `--yes`；按提示加 `--yes`（例如 `sim-trade start --yes --json`） |
| `sidecar_setup_declined` | 交互输入拒绝或 EOF；重试并确认 Y，或用 `--yes`，或手工安装 |
| `sidecar_install_failed` | 安装器非零退出/无法启动 PowerShell；查看 stderr 安装日志，检查 UAC、网络、VC++ 重启需求后重试 |
| `sidecar_install_timeout` | 安装超时（有界）已终止子进程；检查网络/UAC/磁盘后重试或手工安装 |
| `sidecar_install_verify_failed` | 安装器返回 0 但独立复探测未通过；不允许假成功，按探测原因/日志排查或重装 |
| `sidecar_install_in_use` | 其他账户活跃运行正在使用默认本地安装；先停止该运行，或改用显式 `sidecar_cmd`/隔离安装目录 |
| `sidecar_setup_busy` | 同一安装目录的安装资源锁等待超时；稍后重试 |
| `sdk_missing` / `sidecar_outdated` / `sidecar_version_mismatch` | 探测发现 gm 缺失/旧能力/版本不符（期望 `gm==3.0.194`）；通过 `start --yes` 修复或手工重装 |
| `check` 返回失败但未安装 | `check` 只读探测与账户验证，不安装；确认先完成 Windows 安装/SSH 配置 |

排错补充：

- `status/stop/logs/config/help/--dry-run` 无探测/安装副作用；`check` 可能连接券商较慢，运行中账户锁忙返回 `busy`。
- 本地探测只发 `hello`/`shutdown`，不登录、不发 token、不交易；网络超时、broker/login/身份/订单失败不会被当作安装触发。
- 安装/修复并发按安装目录串行；安装完成后重新检查时间/配置/活跃状态，再走原有生命周期锁/租约/身份/仿真/原始快照门禁。
- 任何输出、日志、状态与错误都不得包含 token；如发现疑似泄露请立即停止并轮换 token。

## 架构示意

```mermaid
flowchart LR
  CLI["dragon-quant sim-trade start/run"] --> ROUTE{"sidecar_cmd 非空?"}
  ROUTE -->|是| EXPLICIT["显式命令（shlex 解析）<br/>SSH / 自定义 / 测试注入"]
  ROUTE -->|否| PLAT{"平台"}
  PLAT -->|Windows x64| WINPRE["preflight: hello/shutdown 探测<br/>健康→直接启动；缺失/不兼容→授权后安装→复探测"]
  WINPRE --> LOCAL["%LOCALAPPDATA%\\dq-gm-sidecar<br/>.venv python 直接 argv"]
  PLAT -->|macOS| MACERR["sidecar_setup_required<br/>+ 部署文档链接"]
  PLAT -->|Linux/其他| POSIX["既有默认：当前 python + jimeng_sidecar.py"]
  EXPLICIT --> BROKER["JimengSidecarBroker JSONL stdio"]
  LOCAL --> BROKER
  POSIX --> BROKER
  BROKER --> GM["掘金终端 / gm SDK"]
```

> 验证说明：以上流程由离线测试覆盖（平台路由、探测、授权、安装器 argv/环境/超时、并发锁、真实 CLI fake sidecar 集成与
> wheel/sdist 包资源）；真实 Windows 真机安装与 SSH 真机连接尚未在本环境执行，由后续单独安全真机验证评估。
