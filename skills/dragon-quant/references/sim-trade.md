# sim-trade — 自动模拟交易生命周期（仅仿真账户）

**何时读我**：用户要求配置/查看/核对/开启/停止/查询仿真自动交易时；或旧 CLI 缺少新叶子需要准确降级时。
本文件只开放**仿真账户**的 `sim-trade start/status/stop/check/config show/config set --token-stdin`；实盘、手工个股委托、清配置与恢复不在白名单，也不把 `sidecar_cmd` 推荐为任意 shell 指令。

## 意图与授权

- 用户明确指定仿真账户后说“开启/关闭/配置/核对”即构成对应 T1 动作授权，**不重复确认**；授权按账户与动作持续有效，越界或撤回才补确认。
- 账户不清楚、或用户表达实盘/直接下单意图时**不擅自启动/配置**；先澄清账户与动作。
- 保留显式账户：默认账户之后可能被改，已知目标账户时 `status/stop` 传 `--account-id <ID>`；`start` 使用当前生效配置，启动前用 `config show --json` 核对账户，若与用户指定不一致先处理账户配置，不盲目 start。
- 不在回测、分析、复盘、因子等无关请求中隐式 `start`；不创建长期调度、不跨日自动重启；次日不会自动续跑。启动窗口支持交易日开盘前与盘中，**15:00 后**拒绝启动。
- Skill 只做路由与结果解释；实际账本/委托仍由既有 `run` 运行服务在模拟账户内执行，Skill 不直接发送个股委托。

## 执行前检查（含旧 CLI 降级）

1. `dragon-quant -v` 满足 `min-cli-version`；再对本次叶子取 `-h`（如 `sim-trade start -h`、`sim-trade status -h`），**不要用父级 `-h` 推断叶子存在**。
2. 旧 CLI 缺少新叶子时明确说明“该 CLI 版本暂不支持此新能力，可升级后使用”，只使用真实可用的旧能力；不要猜测参数或伪造 JSON 状态。`doctor` 的叶子探测只提示缺失，不代表旧能力失效或需要重装 Skill。

## 配置（T1，凭证安全）

- 先 `sim-trade config show --json` 看当前 `account_id/strategy_id/endpoint/sidecar_cmd/token_set/token_mask/sources`；`token_set=true` 时**不要重复索取 token**，局部只更新用户要改的字段。
- 非秘密字段由 Agent 用明确参数填写；token **只通过安全无回显 stdin**：`sim-trade config set ... --token-stdin --json`，不得放进聊天明文、argv、日志、状态或命令模板。
- 宿主提供安全 stdin/无回显输入时直接经其输入；若没有安全渠道，请用户在本地终端执行一次无回显输入（不要把 token 发给 Agent），完成后 Agent 继续用 `check` 核对。
- `sidecar_cmd` 只用既有官方本地 Docker 镜像配置，不把其当任意 shell 工具推荐；配置动作不构造行情 provider。

## 只读核对 `check`（T0，可能较慢）

- `sim-trade check --json` 只读登录并验证账户身份/资金/持仓/委托/成交原始字段；**不下单、不写账本/持仓/委托**，但仍会占用账户锁，运行中返回 `state=busy` 时提示稍后或先 `status`。
- 校验返回 `ok`、`identity_ok`、`verified`、`cash`、计数与 `issues`；`ok=false` 时按 `issues`/`error` 如实报告，不把连接失败或身份不一致说成账户正常。连接可能较久，先说明等待。

## 开启 `start`（T1）

- `sim-trade start --json [--workspace ...] [--strategy ...] [--config ...] [--poll-seconds ...]`；独立子进程不依赖当前终端，父命令返回后继续运行。
- **只有**退出 0 且 JSON `ok=true`、`state=running`、`ready=true` 才报告已启动；`starting`/`stopping`/`failed`/超时都不是 running。重复 `start`：仅已有就绪 running 时幂等成功（`already_running=true`）；启动中返回未就绪（`ok=false, state=starting`）且不新开进程，照实说明。
- 失败/超时展示 `error`、`run_id`、`pid`、`log_path`，引导用 `status` 查看、必要时 `stop`；不要凭 spawn 或 PID 宣称已运行；不得在已有活跃启动预留、账户锁被占用或状态未知时覆盖预留。

## 查询 `status`（T0，只读零写入）

- `sim-trade status [--account-id ID] --json` 无需 token：默认仅解析生效账户 `account_id`（仍检查配置文件权限，不校验/输出 token 值），不构造 provider/broker、不建目录；缺配置为 `unconfigured`，无记录为 `stopped`。
- 状态至少区分 `starting`/`running`/`stopping`/`stopped`/`completed`/`failed`/`stale`/`unmanaged`/`unverified`（以及未配置）；`ready=true` 仅在真实持有账户锁与专属租约且实例已验证时成立。
- `stale` 表示进程退出/被杀/锁或专属租约未持有/启动预留过期/状态损坏；`unmanaged` 表示账户锁被未登记进程占用；`unverified` 表示无法核验账户锁状态。不要把过期日志或历史 PID 当运行证明。展示 `run_id/trade_date/pid/ready/stop_requested/log_path/last_update/error` 与有限脱敏 `log_tail`。
- 启动中/停止中/超时未确认均不得报告 running 或就绪；控制证据丢失（记录/停止标记/租约异常）时 fail-closed 停止新决策/发单，如实报告失败/停止状态，可用 `status` 确认。

## 停止 `stop`（T1，协作）

- `sim-trade stop [--account-id ID] --json` 只针对该账户当前明确运行实例写入停止请求，可重复调用；不误停其他账户、无关 PID，也不按历史 PID 杀进程。
- 停止立即阻止新的决策/发单（启动、等待、前置、每轮和发单预检观察标记），清理 sidecar/运行锁；**不撤销已有委托、不清仓、不删账本**，已发出委托可能仍成交，保留原有持仓/委托状态。
- 只有退出 0 且 `ok=true`、`verified_stopped=true` 才报告已停止；`pending=true`/`state=stopping` 时明确说“尚未确认停止”，按其 `error`/`log_path` 继续 `status` 或再次 `stop`，不得谎称成功。无运行记录/陈旧记录按返回的 `state` 如实说明；目标记录被替换/缺失、锁或租约状态未知、无 PID 或 PID 重用、停止标记损坏/属于其他运行时均不得报成功。
- 停止与盘中自然完成不同：用户停机只做尽力刷新，不把盘中停机当作收盘，也不标记次日收盘未终态语义。

## 响应纪律

读取退出码与 JSON（`ok/state/error/busy/stale/pending/verified_stopped/already_running`），不只看一行文字；`busy`、`stale`、`starting`、`stopping`、`failed` 各有对应话术，不展示 token 或敏感原始记录，不承诺收益或已撤单/已清仓。
