# sim-trade — 自动模拟交易生命周期（仅仿真账户）

**何时读我**：用户要求配置/查看/核对/开启/停止仿真自动交易时；或旧 CLI/旧 sidecar 缺少新能力需要准确降级时。
本文件只开放**仿真账户**的 `sim-trade start/status/stop/check/config show/config set --token-stdin`；实盘、手工个股委托、清配置与恢复不在白名单，也不把 `sidecar_cmd` 推荐为任意 shell 指令。

## 意图与授权

- 用户明确指定仿真账户后说“开启/关闭/配置/核对”即构成对应 T1 动作授权，**不重复确认**；授权按账户与动作持续有效，越界或撤回才补确认。
- 账户不清楚、或用户表达实盘/直接下单意图时**不擅自启动/配置**；先澄清账户与动作。
- 保留显式账户：默认账户之后可能被改，已知目标账户时 `status/stop` 传 `--account-id <ID>`；`start` 使用当前生效配置，启动前用 `config show --json` 核对账户，若与用户指定不一致先处理账户配置，不盲目 start。
- 区分两个策略 ID：`--strategy` / `--workspace` 是本地策略选择（如 `builtin:bs_optimized`），`config set --strategy-id` 是**掘金终端策略 ID**。`status` 的 `local_strategy_id`、`strategy_params_hash` 与 `jimeng_strategy_id` 不得混用；同一策略同一有效参数（不论显式/默认）指纹一致；重复 `start` 若策略/参数不同报 `strategy_mismatch=true`，若掘金策略 ID/终端/sidecar 配置不同报 `config_mismatch=true`，user 策略源码/冻结快照变化或无法核验报 `source_mismatch=true`/`source_unverified=true`（明确旧实例仍运行旧版本、不自动替换），均不把旧实例说成新源码/新配置已生效。
- 不在回测、分析、复盘、因子等无关请求中隐式 `start`；不创建长期调度、不跨日自动重启；次日不会自动续跑。盘前/日历未确认时可等待但**禁止下单**；已确认非交易日拒绝启动（券商日历需有前后有效交易日佐证才判断假期，单边/无效日期一律待确认）；15:00 后拒绝启动。
- Skill 只做路由与结果解释；实际账本/委托仍由既有 `run` 运行服务在模拟账户内执行，Skill 不直接发送个股委托。

## 执行前检查（含旧 CLI/旧 sidecar 降级）

1. `dragon-quant -v` 满足 `min-cli-version`；再对本次叶子取 `-h`（如 `sim-trade start -h`、`sim-trade status -h`），**不要用父级 `-h` 推断叶子存在**。
2. 旧 CLI 缺少新叶子时明确说明“该 CLI 版本暂不支持此新能力，可升级后使用”，只使用真实可用的旧能力；不要猜测参数或伪造 JSON 状态。`doctor` 的叶子探测只提示缺失，不代表旧能力失效或需要重装 Skill。
3. sidecar 必须声明 `simulation_evidence_v1`/`trading_dates_v1` 能力；旧镜像/旧 sidecar 报 `sidecar_outdated` 时提示按当前 `docker/jimeng-sidecar/Dockerfile` 重建镜像并更新 `sidecar_cmd`，不要继续交易。

## 配置（T1，凭证安全）

- 先 `sim-trade config show --json` 看当前 `account_id/strategy_id/endpoint/sidecar_cmd/token_set/token_mask/sources`；`token_set=true` 时**不要重复索取 token**，局部只更新用户要改的字段。
- 非秘密字段由 Agent 用明确参数填写；不接受 `--token` 参数（凭证不进入 argv/shell history）。token **只通过安全无回显 stdin**：`sim-trade config set ... --token-stdin --json`（TTY 使用 getpass 无回显），不得放进聊天明文、argv、日志、状态或命令模板。
- 宿主提供安全 stdin/无回显输入时直接经其输入；若没有安全渠道，请用户在本地终端执行一次无回显输入（不要把 token 发给 Agent），完成后 Agent 继续用 `check` 核对。
- 环境变量 `DQ_JIMENG_*` 优先于配置文件；`status/check/start` 展示生效账户，worker 启动时再次复核生效配置与冻结配置一致。
- `sidecar_cmd` 只用既有官方本地 Docker 镜像配置，不把其当任意 shell 工具推荐；配置动作不构造行情 provider。

## 只读核对 `check`（T0，可能较慢）

- `sim-trade check [--workspace ...] [--strategy ...] [--config ...] --json` 只读登录并验证账户身份/仿真证据/资金/持仓/委托/成交原始字段；**不下单、不写账本/持仓/委托**，但仍会占用账户锁，运行中返回 `state=busy` 时提示稍后或先 `status`。
- 校验返回 `ok`、`identity_ok`、`simulation_ok`、`simulation_evidence`、`verified`、`cash`、计数、`local_strategy_id/strategy_params_hash/jimeng_strategy_id` 与 `issues`；策略身份按**当前有效选择/参数**计算，不拿历史运行记录或内建默认冒充；证据只能以**有效配置账户**为锚点的可信 SDK 渠道证据且只读一次复用校验，缺失/空白/类型异常/其他账号均拒绝，公开摘要原因与 `simulation_ok/verified` 一致且不泄露原文。

## 开启 `start`（T1）

- `sim-trade start --json [--workspace ...] [--strategy ...] [--config ...] [--poll-seconds ...]`；独立子进程不依赖当前终端，父命令返回后继续运行。
- **只有**退出 0 且 JSON `ok=true`、`state=running`、`process_ready=true` 才报告已启动；`process_ready` 只表示进程/身份/仿真校验就绪，**不等于业务可交易**（看 `business_status`/`tradable`/`buy_allowed`/`sell_allowed`）。
- 重复 `start`：同一账户同一策略/参数的已就绪实例幂等成功（`already_running=true`）；策略/参数不同返回 `strategy_mismatch=true`、`ok=false` 且不新开进程；启动中返回未就绪（`ok=false, state=starting`）；失败/超时展示 `error`、`run_id`、`pid`、`log_path`，引导用 `status` 查看、必要时 `stop`；不得在已有活跃启动预留、账户锁被占用或状态未知时覆盖预留。

## 查询 `status`（T0，只读零写入）

- `sim-trade status [--account-id ID] --json` 无需 token：默认仅解析生效账户 `account_id`（仍检查配置文件权限，不校验/输出 token 值），不构造 provider/broker、不建目录；缺配置为 `unconfigured`，无记录为 `stopped`。
- 状态区分 `starting`/`running`/`stopping`/`stopped`/`completed`/`failed`/`stale`/`unmanaged`/`unverified` 与 `pending_stop`（进行中的停止请求不等于已停）；`process_ready=true` 仅在真实持有账户锁与专属租约且实例已验证时成立。
- 业务字段：`business_status`、`tradable`、`buy_allowed`、`sell_allowed`、`business.market_calendar/market/prep/reconciliation`、`business.positions`，`business.warnings` 含 `missing_prerequisites`/`overnight_positions`/`inflight_orders`/`anomalies`。行情状态按本轮实际买卖报价读取证据计算（`market.status`: ready/partial/unavailable/stale/empty_no_quotes/not_evaluated）；盘前/午休/14:57 后/收盘/全阻断/行情未就绪/无证据时顶层与嵌套买卖权限均为 false；部分失败展示失败标的，不阻断其他有行情持仓的保护性卖出；正常空池不被误报为行情源故障；盘前日历未确认标 `trading_day_unconfirmed`，假期需可信窗口前后有效日期佐证。
- `stale` 表示进程退出/被杀/锁或专属租约未持有/启动预留过期/状态损坏；`unmanaged` 表示账户锁被未登记进程占用；`unverified` 表示无法核验账户锁状态。不要把过期日志或历史 PID 当运行证明。展示 `run_id/trade_date/pid/process_ready/local_strategy_id/strategy_params_hash/jimeng_strategy_id/business/error` 与有限脱敏 `log_tail`。
- 启动中/停止中/超时未确认均不得报告 running 或就绪；控制证据丢失（记录/停止标记/租约异常）时 fail-closed 停止新决策/发单，如实报告失败/停止状态，可用 `status` 确认。

## 停止 `stop`（T1，协作）

- `sim-trade stop [--account-id ID] --json` 只针对该账户当前明确运行实例写入停止请求，可重复调用；不误停其他账户、无关 PID，也不按历史 PID 杀进程。
- 停止立即阻止新的决策/发单（启动、等待、前置、每轮和发单预检观察标记），清理 sidecar/运行锁；**不撤销已有委托、不清仓、不删账本**，已发出委托可能仍成交，保留原有持仓/委托状态。
- 只有退出 0 且 `ok=true`、`verified_stopped=true` 才报告已停止；`pending=true`/`state=stopping` 时明确说“尚未确认停止”，按其 `error`/`log_path` 继续 `status` 或再次 `stop`，不得谎称成功。无运行记录/陈旧记录按返回的 `state` 如实说明；目标记录被替换/缺失、锁或租约状态未知、无 PID 或 PID 重用、停止标记损坏/属于其他运行时均不得报成功。
- 停止与盘中自然完成不同：用户停机只做尽力刷新，不把盘中停机当作收盘，也不标记次日收盘未终态语义。

## 响应纪律

读取退出码与 JSON（`ok/state/error/busy/stale/pending/verified_stopped/already_running/strategy_mismatch/process_ready/business_status/tradable`），不只看一行文字；`busy`、`stale`、`starting`、`stopping`、`failed` 各有对应话术，不展示 token 或敏感原始记录，不承诺收益或已撤单/已清仓。
