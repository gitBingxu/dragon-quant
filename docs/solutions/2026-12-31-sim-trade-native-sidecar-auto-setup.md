# sim-trade 跨平台原生 sidecar 自动准备（实现方案）

日期：2026-12-31；范围：`dragon_quant/sim_trade/sidecar_setup.py`、`jimeng.py`、`commands/sim_trade.py`、`cli.py`、包资源与发布测试。
目标：在不改变既有显式 `sidecar_cmd`、生命周期门禁与 BrokerPort/JSONL Adapter 的前提下，让 Windows 本地默认自动准备隔离 gm sidecar，macOS 明确指向 Windows SSH 部署文档，非 Windows/macOS 保持原默认。

> **2026-12-31 后续清理（Docker 部署路径退役）**：本方案落地后，用户确认清理仓库仍保留的 Docker 部署路径，故删除 `docker/jimeng-sidecar/Dockerfile` 与 `scripts/setup_jimeng_sidecar.sh`，并同步移除当前文档/Skill/运行时/错误与帮助文本中的 Docker 推荐，改为 Windows 原生安装/更新或 macOS SSH（通用显式 `sidecar_cmd` 与测试注入仍保留）。原因：仓库没有 Dedicated Docker 执行代码（只是通用命令示例），该路径长期未维护且与当前 Windows 原生自动安装重叠；历史日期文档保留实验记录并加 superseded 说明。

## KR 与实现

| KR | 实现要点 |
|----|----------|
| KR1 平台路由 | 新增 `sidecar_setup.resolve_sidecar_argv` 在命令执行时路由（import 零 I/O）：显式非空 `sidecar_cmd` 始终优先并保持 POSIX `shlex` 行为（通用 SSH/自定义/测试注入；后续清理已移除 Docker 推荐与构建文件）；Windows 默认 `%LOCALAPPDATA%\dq-gm-sidecar` 独立 `.venv\Scripts\python.exe -X utf8 -u ...\jimeng_sidecar.py` 直接 argv（不拼接/不经 shlex）；macOS 无显式配置抛 `BrokerError(code=sidecar_setup_required)`（含稳定文档链接）；Linux 等保留 `sys.executable + jimeng_sidecar.py`；Windows ARM64/32 位默认拒绝、显式自定义仍交给用户。不新增 gm 硬依赖，不改 endpoint/授权绑定。 |
| KR2 Windows 探测/安装 | `preflight_sidecar_setup` 仅在 `start` / 非 dry-run `run` 由 CLI 调用：健康探测只发 `hello`/`shutdown`（无 token/login、有界超时、忽略非 JSON 噪声），校验 protocol=1、sdk_available、三项能力、gm==3.0.194；健康直接启动不重装；缺失/旧/损坏按交互 TTY 默认 Y 或非交互/`--json` 必须 `--yes` 授权，复用包内 PowerShell 安装器（固定 argv、无 shell、无 pause、stdin DEVNULL、环境剥离凭证、日志仅 stderr、有界超时）；返回码 0 后独立复探测才继续；按安装目录外资源锁串行并复探测避免重复下载/覆盖，检测其他账户活跃默认安装使用时拒绝修复；活跃同账户生命周期语义优先跳过探测；安装完成后 CLI 重载配置/策略/时间再进入既有 `start_run`/worker 账户锁、租约、身份、仿真、原始快照门禁；失败/超时/拒绝不 spawn worker；安装耗时位于 worker 75s 预算之外。`check`/`recover`/`buy/sell --live`/worker 只做纯命令解析与适当缺失错误，不安装/不弹交互；只读与 dry-run 无探测副作用。 |
| KR3 单源发布 | CMD/PS1 canonical 源移至 `dragon_quant/sim_trade/` 并加入 `pyproject.toml` `package-data` 与 `MANIFEST.in`（与两条 sidecar 源同目录）；`scripts/setup_jimeng_sidecar_windows.{cmd,ps1}` 改为薄兼容 wrapper；`scripts/build_jimeng_sidecar_windows_bundle.py` 只读包资源重建 `artifacts/dragon-quant-windows-sidecar.zip`；运行时 `materialize_installer_bundle` 用 `importlib.resources` 落临时目录供 PowerShell 执行；ZIP 与 wheel/sdist 资源字节一致并有隔离 venv 验证。CLI 仅 `start`/`run` 两叶子新增 `--yes`，覆盖映射 flags 同步、91/22 节点不变。 |
| KR4 文档/Skill | 新增 `docs/guides/sim-trade-setup.md` 与本文；README、`docs/agent/trading.md`、`docs/agent/development.md`、`skills/dragon-quant/references/{sim-trade,commands,safety}.md` 同步（T1 `start --yes` 明确安装授权；macOS 指向部署文档/Agent；不在聊天索取 token）；后续清理移除当前文档/Skill/运行时中的 Docker 回退指引，保留一条明确的退役迁移说明，历史记录补 superseded 注记。 |

## 设计取舍

- **策略变化点 + 复用现有 Adapter/Port**：只新增 `sidecar_setup` 平台策略与 preflight 模块；`JimengSidecarBroker` 仍由现有 `BrokerPort`/JSONL 适配器驱动，`lifecycle.start_run`/worker 的锁/租约/身份/仿真/快照门禁不变。未引入新依赖、新表、常驻服务或新 broker 实现。
- **CLI preflight + 二次正常 gate**：安装慢阶段放在 `start_run`/`run_sim_trade` 之前，安装后再重载配置/策略/时间并由既有生命周期二次门禁检查；避免在账户生命周期短控制锁内等待网络，同时保留既有重复/冲突/停止语义。活跃同账户优先跳过 preflight。
- **安装目录外资源锁**：按 `sha256(normcase(install_dir))` 在安装目录父目录的 `.dq-sidecar-locks/` 下串行，退出即释放；取得锁后先重探测，健康则复用（单飞），再检查其他账户在用默认安装。
- **单源与兼容入口**：唯一实体在 `dragon_quant/sim_trade/`，ZIP 与 wheel/sdist 同源；旧脚本仅 wrapper，不破坏双击入口或既有静态契约。
- **简单分支**：显式 `sidecar_cmd` 直接短路所有平台默认/探测；Linux 等保持原默认；不隐式改写配置文件/绑定。

## 接口与数据流

```mermaid
flowchart TD
  A["CLI start / 非 dry-run run"] --> B["load+validate config, 收盘/策略前置检查"]
  B --> C["sidecar_setup.preflight_sidecar_setup(cfg, --yes, json)"]
  C -->|显式 sidecar_cmd| D["skipped: explicit_sidecar_cmd"]
  C -->|活跃同账户生命周期| E["skipped: lifecycle_*，交给既有 start_run 语义"]
  C -->|Linux/其他| F["skipped: platform_default_unchanged"]
  C -->|macOS 无显式| G["error sidecar_setup_required + doc_url"]
  C -->|Windows x64 默认| H{"probe hello/shutdown"}
  H -->|healthy| I["直接继续（不安装）"]
  H -->|缺失/旧/损坏| J{"交互TTY非JSON 或 --yes?"}
  J -->|否/拒绝| K["稳定失败（授权/拒绝），不 spawn worker"]
  J -->|是| L["安装目录外资源锁 → 重探测 → 在用检查 → PowerShell 安装器"]
  L --> M{"返回码=0 且独立复探测健康?"}
  M -->|否| N["稳定失败/可操作诊断，不 spawn worker"]
  M -->|是| O["重载配置/策略/时间 → 既有 start_run/run 生命周期锁/租约/账户身份/仿真/快照门禁"]
  I --> O
  D --> O
  E --> O
  F --> O
```

## 风险与缓解

- **误把网络/broker/登录错误当安装触发**：preflight 只用本地 `hello`/`shutdown` 探测；broker/login/身份/订单失败不经过安装路径。
- **安装与运行实例互相干扰**：按安装目录外资源锁串行 + 锁内重探测；其他账户活跃默认安装拒绝修复；同账户活跃跳过 preflight 保留原生命周期语义。
- **凭证泄露**：探测不传 token/不 login；安装/探测子进程环境剥离 `DQ_JIMENG_*` 与常见 secret 键；日志/错误按已知 token 值脱敏并只写 stderr；固定 argv 无 token。
- **假成功/超时**：有界探测/安装超时并 kill；安装返回码非零或复探测失败均失败，不启动 worker。
- **路径含空格/反斜杠**：Windows 默认直接 argv，不经 shlex/cmd.exe；包资源字节原样 materialize（保留 PS1 BOM）。
- **真机差异**：本轮仅离线验证；真实 Windows 安装与 SSH 连接待 main 评估后单独安全真机验证，不自动修改用户在用 Windows 配置。

## 验收矩阵（离线）

| 验收点 | 覆盖测试（`dragon_quant/tests/test_sim_trade_sidecar_setup.py` 等） |
|--------|------------------------------------------------------------|
| 显式 `sidecar_cmd` 优先（SSH/自定义/跨平台，保留引号参数与注入）、macOS `sidecar_setup_required` + 文档链接、Linux 原默认、Windows ARM64/32 拒绝且显式放行 | `test_platform_routing_explicit_priority_macos_error_linux_default`、`test_broker_default_windows_healthy_and_macos_structured_error` |
| Docker 部署路径退役（构建文件/脚本已删除；当前文档/技能/运行时无 Docker 推荐，历史文档有 superseded 说明且无悬空链接；显式自定义命令仍可用） | `test_docker_deployment_retired_no_live_references`、`test_sim_trade_skill_contract`、`test_documented_ssh_command_shlex_and_shell_quoting` |
| Windows 含空格路径直接 argv（不被 shlex 拆碎） | `test_windows_spaced_path_argv_is_direct_argv_not_shlex` |
| 探测 healthy/no login/无 token、缺失/旧能力/sdk 缺失/版本不符/损坏/噪声/超时 | `test_windows_probe_healthy_no_token_login_and_variants` |
| 健康不安装不改配置、交互默认 Y/拒绝/EOF、非交互与 `--json` 需 `--yes`、`--yes --json` 日志仅 stderr 且脱敏 | `test_preflight_windows_healthy_skips_install_no_config_change`、`test_preflight_interactive_default_yes_decline_and_eof`、`test_preflight_noninteractive_json_requires_yes_then_allows_yes_with_stderr` |
| 旧版修复成功、安装失败、返回 0 但复探测失败、不假成功 | `test_preflight_repair_install_failure_and_verify_failure` |
| 锁内重探测、并发单飞、安装目录外资源锁 | `test_preflight_reprobe_under_lock_concurrency_and_lock_outside_install` |
| 活跃同账户跳过、其他账户在用拒绝修复 | `test_preflight_active_same_account_and_in_use_other_account_do_not_install` |
| 安装器固定 argv/无 shell/DEVNULL/stdin/env 剥离凭证/日志脱敏/超时/无法启动 | `test_installer_bounded_argv_env_stdio_and_logs`、`test_installer_missing_powershell_is_actionable_failure` |
| 包资源 materialize 与 ZIP/wheel/sdist 一致、隔离 venv 其他 cwd 读取 | `test_materialize_installer_bundle_from_other_cwd`、`test_zip_bundle_matches_package_resources`、`test_wheel_and_sdist_include_sidecar_resources_and_isolated_venv_materialize` |
| CLI `start` 失败无 worker、收盘/无效配置不安装、慢安装先于 worker 计时、`run` dry-run 无探测、只读命令无探测、真实 CLI Windows 默认 fake sidecar start/check/stop、macOS 真实 CLI 错误 JSON | `test_cli_start_preflight_failure_blocks_worker_and_closed_or_invalid_no_install`、`test_cli_start_install_before_worker_timer_and_real_start_gate`、`test_cli_run_preflight_and_dry_run_no_probe`、`test_cli_readonly_commands_never_probe_or_install`、`test_real_cli_windows_default_check_start_stop_with_fake_sidecar`、`test_real_cli_macos_missing_config_has_structured_doc_error` |
| 未知/临时探测失败（超时/无 hello/不可读）不触发安装；锁内复探测同类拒绝 | `test_preflight_unknown_or_timeout_probe_never_installs`、`test_real_probe_timeout_with_yes_does_not_install` |
| canonical 两条 sidecar 源兼容证据（同 gm 3.0.194 旧 stub 源码判待修复；真实包资源 + fake gm）；check 只读源验证/不安装/不 login、保留显式 cmd/自定义 broker_factory/账户 busy | `test_source_compat_real_canonical_old_source_repair_and_check`、`test_check_windows_default_preserves_explicit_custom_and_busy` |
| 现有目录修复期 Windows 同用户进程只读检查（在用/未知拒绝、缺失新目录/健康跳过、解析只返回 PID 且无凭证）；超时/Ctrl+C 标记阻止覆盖与手动恢复；锁内复核同账户状态 | `test_preflight_process_check_in_use_unknown_and_missing_dir_skip`、`test_windows_sidecar_processes_runner_parsing`、`test_installer_timeout_interrupt_marker_and_recovery`、`test_preflight_rechecks_same_account_inside_lock` |
| run CLI 安装前校验 poll/时间窗口/影子策略；不可启动不安装；活跃/忙不安装；start 已知影子不匹配跳过 preflight | `test_cli_run_preflight_validation_blocks_install`、`test_cli_run_active_or_busy_does_not_install_and_start_shadow_skips_preflight` |
| 既有 sidecar/打包静态契约与回归 | `dragon_quant/tests/test_jimeng_windows_sidecar.py`、`test_sim_trade*.py`、`e2e/test_sim_trade.py`、`e2e/test_coverage_map.py`、`test_commands.py` |
