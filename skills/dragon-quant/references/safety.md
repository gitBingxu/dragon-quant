# safety — 白名单写操作与确认门禁

**何时读我**：执行任何 T1 命令之前。默认假设“写”，除非下表明确标为 T0。

## 分级定义

- **T0 只读**：不写业务记录、不改远端业务状态，可直接执行。`dashboard` 虽为 T0，但会**长驻**会话，并可能初始化/校验本地 **schema**；启动本身不回测、不写业务记录，**默认不**生成 BS 派生数据，只有显式 `--bs-autogen` / `DQ_BS_AUTOGEN=1` 才增量生成 `bs_*` 派生表；本机 CLI 默认允许用户显式选择/执行 workspace 用户策略（`--no-workspace-writes` / `DQ_DASHBOARD_WORKSPACE_WRITES=0` 优先关闭）；启动前要说明。
- **T1 写本地状态**：写 `dragon.db` / `assets.db` / 用户指定文件，或可能触网并写本地数据缓存（`factor eval` / `decision-review`）。执行前必须得到用户明确授权。**授权按日期/动作/参数/副作用范围持续有效**：用户说「今天允许跑 prep 和因子 build」后，本会话内同一范围不再反复确认；只有范围变更、用户撤销或出现新的高风险副作用才补确认。
- 本 Skill **不开放外发、破坏性或高风险操作**；遇到时走通用未开放话术。

## 白名单矩阵

<!-- safety:start -->
| command | flags | tier | notes |
|---|---|---|---|
| scan | --top | T1 | 实时扫描写 v2 表并触网；15:00 前禁止 |
| scan | --date --top | T0 | 读历史扫描记录；错误 JSON 不等于无数据 |
| dragons | --date --true-only | T0 | 只读 JSON；scan 后核验真龙 |
| data | quote/kline/minute/batch-quote | T0 | 触网只读；失败字符串不等于成功 |
| prep | --date --recompute --force --json | T1 | 写 assets.db；当日需 16:40 后（历史 --date 不受当日门禁）；--recompute 需明确授权 |
| auction | --force --recompute --json | T1 | 写 assets.db；无 --date；命中当日快照时本次只读；当日需 09:25 后；历史竞价只读已存快照（research query auction_snapshots --from T --to T --fields trade_date,analysis，T 为竞价目标交易日、同日多行按 schema 含 code），不得用当日采集补历史；重采/重算需明确授权；premarket 可主动建议，执行需用户授权该动作 |
| premarket | --date --json | T0 | 只读；不写库；缺数据降级 exit0；不触网；不接受未来日期；partial 按逐票可用性且不外推，缺失不强制补采 |
| review | --date --top | T1 | 回写回测字段；failed>0 如实报告 |
| review-account | --from --to --capital --strategy --workspace --json | T1 | 写账户回测表；--json 回执含 run_id/汇总/strategy_ref；省略 --strategy 沿用保存选择 |
| workspace | init --json | T1 | 显式创建 workspace 文件并登记活动选择；不覆盖已有文件；源码编辑属开发任务 |
| workspace | check --workspace --json | T0 | 显式验证；导入用户策略；因子仅检查文件与语法 |
| strategy | list/current --workspace --json | T0 | 只读 descriptor；不导入用户代码 |
| strategy | validate --workspace --json | T0 | 显式导入并调用 create_strategy；只读 |
| strategy | use --workspace --json | T1 | 持久切换保存选择（revision CAS）；只在用户明确要求时执行 |
| dashboard | --port --no-browser --bs-autogen --no-bs-autogen --workspace-writes --no-workspace-writes | T0 | 长驻；启动不回测、不写业务记录；默认不生成 BS 派生数据，显式 --bs-autogen / DQ_BS_AUTOGEN=1 才生成（该分支按 T1 确认），--no-bs-autogen / DQ_BS_AUTOGEN=0 优先；本机默认允许显式选择/执行用户策略，--no-workspace-writes / DQ_DASHBOARD_WORKSPACE_WRITES=0 优先关闭；禁止 --yes 自动安装 |
| factor | build --date --only --json --workspace | T1 | 默认构建全部注册因子（--all 为兼容等价）；构建≠策略/模型消费 |
| factor | list --json --workspace / status --json / query --date --from --to --code --name --version --json --workspace | T0 | 本地只读；list 用 AST 元数据不导入用户因子；status 不支持 --workspace |
| factor | export --from --to --name --out --workspace | T1 | 写用户明确 --out 路径与 sidecar meta |
| factor | eval --from --to --name --json --workspace | T1 | 可能触网并写本地数据缓存；不宣称纯离线 |
| factor | decision-review --source --from --to --json | T1 | 只读冻结快照但可能触网/写缓存 |
| research | datasets/schema/query/scan-quality/selection/account/signals/snapshots/strategy --json | T0 | 本地只读、固定 v2、CLI/API 默认不构造 provider；仅 `account --view analysis --benchmark-source tdx` 显式读取指数真实收盘（只读不写；Web 无 URL 参数默认 TDX，显式 `benchmark_source=local` 离线） |
| research | experiments list/show --run-id/--experiment-id | T0 | 只读已存报告，不重算、不建锁 |
| research | experiments run --run-id --confirm --strategy-param | T1 | 冻结期初与上游、本地行情、单飞；必须真实 run_id 与 --confirm |
| sim-trade | status --account-id --json / logs --account-id --run-id --date --level --event --order-id --tail --follow --json / config show --json / check --workspace --strategy --config --json | T0 | 全部只读：status 零 mkdir/零写入、无需 token（只解析 account_id，不校验/输出 token 值）；check 只读登录与原始字段校验、可能较慢、不安装、不下单不写账本；config show 仅掩码与来源（sources/token_set/simulation_account_confirmed/authorization/binding）；logs 只读事件 JSONL、零写入零清理，日志不驱动重试/不改许可 |
| sim-trade | start --workspace --strategy --config --poll-seconds --detach --yes --json / stop --account-id --json | T1 | 仅仿真账户；显式开启/停止即本动作授权，不反复确认；`start --yes` 明确仅授权 Windows 本地默认 gm sidecar 隔离安装/修复（需同时具备启动与安装修复授权；非交互/--json 必需，交互 TTY 默认 Y，失败/拒绝不假成功、不启动 worker；不修改 endpoint/sidecar_cmd/授权绑定；check 不安装，不以 start --yes 充当仅准备环境的安装命令）；macOS 无显式 sidecar_cmd 报 `sidecar_setup_required` 时只按完整部署文档 https://github.com/gitBingxu/dragon-quant/blob/main/docs/guides/sim-trade-setup.md 指引配置 Windows SSH 或显式自定义 sidecar_cmd（可让 Agent 按文档协助，不在聊天索取 token；不擅自操作 SSH/密钥/防火墙/任意 shell）；start 仅退出 0 且 ok=true、state=running、process_ready=true 才报已启动（process_ready 仅进程/身份/仿真校验就绪，不等于业务可交易，看 business_status/tradable）；确认账户锁/专属租约与正确账户后才 running，starting 未就绪不新开，锁/预留占用或未知不覆盖；Skill 按单日限制说明，不开放跨日连续运行/自动重启/影子参数，已有连续实例可只读 status、不误报次日不会运行；stop 协作停止保留已有委托/持仓，仅精确目标终态且锁/租约释放并 verified_stopped 才报成功，否则 pending |
| sim-trade | config set --account-id --token-stdin --strategy-id --endpoint --sidecar-cmd --confirm-simulation-account --json | T1 | 局部更新配置；token 只能通过安全无回显 stdin 输入，不进聊天/argv/日志；已存在掩码 token 不重复索取；`--confirm-simulation-account` 仅在用户明确确认生效 account_id/strategy_id/endpoint 确属仿真后执行，不以配置或启动意图代替确认，绑定随三元组变化 |
<!-- safety:end -->

表外说明：

- `-h` / `-v` 为 T0。
- `dashboard` 面板只监听本机 `127.0.0.1`；不要建议任何公网/局域网暴露方式。
- 报告写用户指定路径属于 T1（本地文件）；默认不写仓库。
- **自动模拟交易**：仅仿真账户；用户明确选择账户后说开启/停止/配置即构成该动作 T1 授权，不额外重复确认；只读 `status/check/logs/config show` 为 T0 可直接执行；`config set --confirm-simulation-account` 需用户明确确认生效账户/策略/端地址三元组确属仿真；不开放实盘、手工下单、清配置或恢复；status/logs 只读且 health/permissions_stale 仅为诊断提示，不代表允许交易。`check` 虽为 T0，但可能长时间连接券商、不安装，需说明等待。已有跨日连续实例可只读 `status` 如实说明，不误报次日不会运行。

## 确认话术

- **T1**：`将执行 <command>，会写入本地数据库（dragon.db / assets.db）或 workspace 文件，范围 <日期/代码/workspace>。是否继续？`
- **workspace 开发任务**：用户明确要求写/改 workspace 策略或用户因子时，源码与 `workspace.json` 编辑、用户因子 build、回测与（明确要求的）持久切换属于同一任务范围，连续完成，不逐文件、逐步重复确认；越界或用户撤回才补确认。
- **持久切换**：`strategy use` 会改写保存选择（revision CAS）；只在用户明确要求切换活动策略时执行，研究/实验成功不自动切换。
- **面板**：`将启动本地 Web UI 面板 dashboard（长驻，可能需要初始化/校验本地 schema；启动本身不回测、不写业务记录、默认不生成 BS 派生数据），并默认尝试打开浏览器；是否继续？`
- **文件**：`将把报告写入 <path>（本地文件）。是否继续？`；用户指定仓库内路径时提示会影响 git 状态。
- 用户按日期/动作/参数给出的明确授权持续有效；不因「上一轮不算」反复确认，越界或撤销才补确认。
- 盘前预案流程可以主动建议运行 `auction`，但不得因用户要预案就默认执行；需用户明确授权该动作。
- 面板：`dashboard` 若交互询问是否安装 `[web]`，回答否，只转述手动安装指令；不要用 `--yes` 代替用户决定。
- 语义模糊（“看看今天的”“整理一下”）时先确认，不自行选择写操作。

## 禁止操作

- 未确认执行 `scan`（实时）/ `prep` / `auction` / `review` / `review-account` / `factor build` / `factor export` / `factor eval` / `factor decision-review` / `research experiments run` / `workspace init` / `strategy use`，或写用户指定文件。
- 在单能力请求里隐式追加写操作；默认执行每日复合 workflow。
- 把实验/回测成功当作用户授权，自动执行 `strategy use` 或推广参数。
- 用 `--force` 绕过盘中/盘后/竞价时点，或把它当成日常手段。
- 手工用 SQL 删除或修改业务表。
- 回显 Cookie、token 或同步凭据，或把它们写入日志/仓库。
- 把 `dashboard` 说成启动即“会回测/会写业务记录”，或伪造已经打开浏览器；启动本身不回测/不写业务记录，BS 派生数据生成需显式 opt-in 并按 T1 确认。
- 在显式关闭 `--workspace-writes`（`--no-workspace-writes` 或 `DQ_DASHBOARD_WORKSPACE_WRITES=0`）时声称 Web 可变更/执行用户策略；本机 CLI 默认允许，程序化入口仍默认关闭。
- 把 `research experiments run` 说成只读，或在没有真实 `run_id` 时猜「最新批次就是本次」。
- 自动安装/升级 Python 包（含 `dashboard --yes` 与 `DQ_WEB_AUTO_INSTALL=1`；`sim-trade start --yes` 仅限用户明确授权且同时具备启动与安装修复授权时的 Windows 本地 gm sidecar 隔离安装/修复，不得当作仅准备环境的安装命令或延伸为其它安装/升级；`check` 不安装），或执行 `npm publish`、`git commit`、`git push`、PR。
- 对 `sim-trade` 执行实盘账户、手工下单、代撤单/清仓、清配置或恢复等未开放动作；把 `start` 的 spawn 当成 running，把 `stop` 的 pending 说成已停止，或在回测/复盘/分析中隐式开启、跨日自动重启。
