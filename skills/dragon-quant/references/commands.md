# commands — 唯一命令白名单

**何时读我**：需要把意图落到具体命令、确认关键参数、判断写类或输出模式时。

**总则**：本表是 Skill 侧唯一命令白名单。`research` 是本地只读研究 Facade；除 `research experiments run` 外都不写业务表、不构造 provider、不触网。实验必须用户 `--confirm`，查看不重算。参数以对应叶子命令的 `-h` 为准；本表只列最常用参数，不抄默认值与完整 help。不在本表的命令一律走通用未开放话术。

<!-- routes:start -->
| intent | command | key_flags | write_class | output | notes |
|---|---|---|---|---|---|
| 个股实时行情 | dragon-quant data quote | --code --source | T0 | human/json | 默认腾讯；失败字符串不等于成功 |
| 个股日K | dragon-quant data kline | --code --days --source | T0 | json-lines | 默认 tdx；空输出可改 --source tencent |
| 个股分时 | dragon-quant data minute | --code --source | T0 | json-lines | 默认 tdx；空行表示无数据 |
| 批量行情 | dragon-quant data batch-quote | --codes --source | T0 | json-lines | 多只票优先批量；逐只核对缺失 |
| 当日扫描 | dragon-quant scan | --top | T1 | human | 日常默认 --top 5；15:00 前禁止；不加 --force |
| 历史扫描/本次核验 | dragon-quant scan --date | --date --top | T0 | json | 读回同一 scan_id 与原始候选；不是去重回测池 |
| 新增回测池 | dragon-quant dragons | --date --true-only | T0 | json | 5 日去重池；只报新增数量，不当扫描原始名单 |
| 龙头回测 | dragon-quant review | --date --top | T1 | human | 只处理成熟 pending；failed>0 要如实报告 |
| 可视化面板 | dragon-quant dashboard | --port --no-browser --bs-autogen --no-bs-autogen --workspace-writes --no-workspace-writes | T0 | url | 长驻；启动不回测、不写业务记录；默认不生成 BS 派生数据（显式 --bs-autogen/DQ_BS_AUTOGEN=1 才生成，按 T1 确认）；本机默认允许显式选择/执行用户策略（--no-workspace-writes / DQ_DASHBOARD_WORKSPACE_WRITES=0 优先关闭）；URL 取自启动日志；禁止 --yes 自动安装 |
| 盘后复盘 | dragon-quant prep | --date --recompute --force --json | T1 | human/json | 当日 ≥16:40（历史 --date 不受当日门禁）；--force 不绕门禁；--recompute 需明确授权 |
| 集合竞价 | dragon-quant auction | --force --recompute --json | T1 | human/json | 当日 ≥09:25；命中快照本次只读；无 --date；历史只读用 research query auction_snapshots --from T --to T --fields trade_date,analysis（T 为竞价目标交易日，同日多行按 schema 含 code），不用当日采集补历史，重算/--force 需明确授权 |
| 盘前预案 | dragon-quant premarket | --date --json | T0 | human/json | 只读；不写库；缺数据降级 exit0；不触网；不接受未来日期；partial 按逐票可用性、缺失不强制补采 |
| 因子构建 | dragon-quant factor build | --date --only --json --workspace | T1 | human/json | 默认构建全部注册因子；--all 为兼容等价；构建≠策略/模型消费 |
| 因子注册表 | dragon-quant factor list | --json --workspace | T0 | human/json | 只读注册表快照；--workspace 用 AST 元数据列用户因子，不导入 |
| 因子状态 | dragon-quant factor status | --json | T0 | human/json | 只读内建覆盖/构建状态；缺失不等于 0；不支持 --workspace |
| 因子读回 | dragon-quant factor query | --date --from --to --code --name --version --json --workspace | T0 | human/json | 本地只读；用户因子已注册名 ws_<id>.<local> |
| 因子导出 | dragon-quant factor export | --from --to --name --code --version --format --out --json --workspace | T1 | human/json | 写明确 --out 路径；sidecar meta 同批 |
| 因子评估 | dragon-quant factor eval | --from --to --name --version --horizon --json --workspace | T1 | human/json | 可能触网并写本地数据缓存；如实说明，不宣称纯离线 |
| 决策结果回测 | dragon-quant factor decision-review | --source --from --to --horizon --cost-bps --json | T1 | human/json | 只读冻结快照但可能触网/写缓存；insufficient_data 是有效结论 |
| 工作区初始化 | dragon-quant workspace init | --json | T1 | human/json | 显式创建 workspace 并登记活动选择；不覆盖已有文件 |
| 工作区检查 | dragon-quant workspace check | --workspace --json | T0 | human/json | 显式验证路径；导入用户策略/因子，只读 |
| 策略清单 | dragon-quant strategy list | --workspace --json | T0 | human/json | 只读 descriptor，不导入用户代码；含真实 ws_<id> 因子名 |
| 当前策略 | dragon-quant strategy current | --workspace --json | T0 | human/json | 读取保存选择，不导入用户代码 |
| 校验策略 | dragon-quant strategy validate | --workspace --json | T0 | human/json | 显式导入并调用 create_strategy；只读 |
| 切换策略 | dragon-quant strategy use | --workspace --json | T1 | human/json | 持久切换（revision CAS）；只在用户明确要求时执行 |
| 账户回测 | dragon-quant review-account | --from --to --capital --strategy --workspace --json | T1 | human/json | --json 输出 run_id/汇总/strategy_ref；省略 --strategy 沿用保存选择；不传 --config |
| 研究数据集 | dragon-quant research datasets | --json | T0 | human/json | 只读元信息；列可用性与缺口 |
| 研究字段契约 | dragon-quant research schema | --dataset --json | T0 | human/json | 字段/单位/过滤/排序契约；不输出 DDL |
| 研究查询 | dragon-quant research query | --dataset --from --to --code --scan-id --run-id --fields --limit --cursor --json | T0 | human/json | 只查注册表过滤器；cursor 绑定过滤器 |
| 扫描质量 | dragon-quant research scan-quality | --from --to --include-samples --sample-limit --sample-cursor --json | T0 | human/json | 与 Web 同一算法；含 1/3/5 日 horizon_views；分母/成熟度/版本可见 |
| 最终榜单趋势 | dragon-quant research selection | --from --to --caliber --code --name --score-min --score-max --return-min --return-max --drawdown-min --drawdown-max --version-min --version-max --json | T0 | human/json | 只读；严格/宽松成熟分母；状态筛选不裁剪趋势；与 Web 同源 |
| 账户读回 | dragon-quant research account | --run-id --view --compare-run-id --benchmark-source --limit --cursor --json | T0 | human/json | 只读不触发回测；summary/analysis/原始表；CLI/API analysis 默认 local 离线，显式 tdx 才联网（Web 默认 TDX）；缺 run 是空态 |
| 信号读回 | dragon-quant research signals | --from --to --code --status --limit --cursor --json | T0 | human/json | 不是券商成交；未存诊断标 unavailable |
| 快照读回 | dragon-quant research snapshots | --kind --date --from --to --code --limit --cursor --json | T0 | human/json | 不采集、不重算；大 payload 需显式字段 |
| 规则元信息 | dragon-quant research strategy | --kind --run-id --json | T0 | human/json | current 与 historical 分清；不补历史 |
| 实验列表 | dragon-quant research experiments list | --run-id --limit --cursor --json | T0 | human/json | 只读已存报告，不重算 |
| 实验详情 | dragon-quant research experiments show | --experiment-id --run-id --json | T0 | human/json | 只读已存报告，不重算 |
| 运行对照实验 | dragon-quant research experiments run | --run-id --confirm --sell-rule --strategy-param --json | T1 | human/json | 必须真实 run_id 与 --confirm；未知 sell-rule 报错；单飞 |
| 自动模拟交易启动 | dragon-quant sim-trade start | --workspace --strategy --config --poll-seconds --detach --yes --json | T1 | human/json | 仅仿真账户；独立子进程；仅退出 0 且 ok=true、state=running、process_ready=true 才报已启动（process_ready 不等于可交易，看 business_status/tradable）；确认取得账户锁/租约、登录正确账户与仿真证据才 running；重复就绪幂等（不同策略/参数报 strategy_mismatch，不把旧实例说成新策略）；锁/预留占用或未知时不覆盖；盘前未确认只等待不下单；15:00 后拒绝；Skill 按单日运行说明，不开放跨日连续运行/自动重启/影子参数，已有连续实例可只读 status、不误报次日不会运行；Windows 无显式 sidecar_cmd 时交互 TTY 默认 Y 或非交互/--json 必须显式 `--yes` 授权才安装/修复本地隔离 gm sidecar（需同时具备启动与安装修复授权；T1 安装授权仅此项；日志只到 stderr，失败不启动 worker）；macOS 无显式配置返回 `sidecar_setup_required` 并按部署文档配置 Windows SSH 或显式自定义 sidecar_cmd（可让用户按文档/Agent 协助），不隐式改 endpoint/sidecar_cmd/绑定；显式 sidecar_cmd 始终优先 |
| 自动模拟交易状态 | dragon-quant sim-trade status | --account-id --json | T0 | human/json | 只读零 mkdir/零写入；无需 token（只解析 account_id，不校验/输出 token 值）；不构造 provider；区分 starting/running/stopping/stopped/completed/failed/stale/unmanaged；展示 process_ready 与 business_status/tradable/本地策略/参数指纹/缺失/隔夜与在途提醒 |
| 自动模拟交易停止 | dragon-quant sim-trade stop | --account-id --json | T1 | human/json | 协作停止当前实例；不撤单不清仓；仅目标记录终态且账户锁/专属租约释放且 verified_stopped=true 时报已停止；目标缺失/被替换、锁/租约未知、无 PID/PID 重用、标记异常均 pending |
| 自动模拟交易事件日志 | dragon-quant sim-trade logs | --account-id --run-id --date --level --event --order-id --tail --follow --json | T0 | human/json/ndjson | 只读查询按运行/账户隔离的结构化事件 JSONL；缺省选最近运行；支持级别/事件/本地订单号精确过滤与 --follow 跟踪；零 mkdir/零写入/不清理；损坏/截断/轮转安全跳过并计数；日志不驱动重试/不改交易许可 |
| 自动模拟交易核对 | dragon-quant sim-trade check | --workspace --strategy --config --json | T0 | human/json | 只读登录+账户身份/仿真证据/原始字段校验；可能较慢；不安装、不下单不写账本；锁忙报 busy；策略身份按当前选择/有效参数计算不拿历史记录冒充；任一身份/仿真失败列 issues |
| 模拟账户配置查看 | dragon-quant sim-trade config show | --json | T0 | human/json | 仅 token 掩码与来源；展示 sources/account_id/strategy_id/endpoint/sidecar_cmd/token_set/simulation_account_confirmed/authorization/binding；不构造 provider |
| 模拟账户配置更新 | dragon-quant sim-trade config set | --account-id --token-stdin --strategy-id --endpoint --sidecar-cmd --confirm-simulation-account --json | T1 | human/json | 局部更新；token 仅经安全无回显 stdin/getpass（--token-stdin），不接受 --token argv；不进入聊天/日志；`--confirm-simulation-account` 仅在用户明确确认生效 account_id/strategy_id/endpoint 三元组确属仿真后执行，不以配置或启动意图代替确认 |
<!-- routes:end -->

## 关键约定

- **scan 实时模式没有 `--json`**：核验本次扫描用 `scan --date D --top N` 读回同一 `scan_id` 与原始候选；要全部历史候选与否决原因也用 `scan --date`。
- **`dragons --true-only`** 是 5 日去重后的回测池，只用于另报「新增回测池数量」；不能替代本次扫描记录核验，也不能用其数量解释“当日只有 N 只真龙”。
- **`scan --date` 的错误 JSON** 要区分“无记录”和 `available_top_n` 不匹配；不能只看退出码。
- **`quote` 的失败字符串** “获取行情失败”按失败处理，即使 exit 0；`kline`/`minute` 的空输出表示无数据。
- **`prep` 当日门禁 16:40**，`--force` 不绕过；`--recompute` 不触网但仍写快照。
- **`auction` 没有 `--date`**；快照命中时本次只读，`--force` 才重采，`--recompute DATE` 用已存资产重算。
- **`factor build` 的 exit 0 不等于全部成功**：必须解析 `reports[0].factors[].status` 并逐因子核对。
- **`dashboard` 启动本身不回测、不写业务记录**，默认不生成 BS 派生数据；只有显式 `--bs-autogen` / `DQ_BS_AUTOGEN=1` 才增量生成 `bs_*`，`--no-bs-autogen` / `DQ_BS_AUTOGEN=0` 始终优先。页面「重新计算买卖点」是显式写操作。本机 CLI 默认允许用户显式保存策略选择与执行 workspace 用户策略；`--no-workspace-writes` / `DQ_DASHBOARD_WORKSPACE_WRITES=0` 优先关闭（程序化入口仍默认关闭）。缺 `[web]` 依赖时给出手动安装指令，不要加 `--yes`。
- **复合意图“回测并打开面板”** 默认按 CLI 正常行为尝试打开浏览器；只有用户明确只要 URL/不要浏览器，或宿主无浏览器能力时才加 `--no-browser`。
- **`review-account --json` 是执行回执**：含 `run_id`、汇总与 `strategy_ref`（冻结身份/参数/必要因子版本）；详细结果用 `research account --run-id N --view ...` 读回；不要把终端摘要当机器契约；`--config` 不接受用户自定义参数。生命周期胜率与本段权益贡献不可混读；旧批次精确归因缺失时显示 unknown/legacy。
- **workspace / strategy**：`workspace init` 写 workspace 文件并登记活动选择；`check` 与 `strategy validate` 会导入用户策略（只读）；`strategy list/current` 只读 descriptor。`strategy use` 是持久切换，`--strategy` 只覆盖单次命令。用户因子构建必须用 `factor list --workspace` 给出的精确注册名 `ws_<id>.<local>` 配 `--only`；完整流程见 [workspace.md](workspace.md)。
- **`research` 参数纪律**：`research selection` 与 `research account --view analysis` 输出同源共享分析（`analysis_version` 标注版本、`data_version` 事务快照；`units` 以真实路径声明 `1.0=1%` 与百分点差，`comparison.differences` 带可机读原始值与单位，不可比为 null）；`--benchmark-source tdx` 是唯一联网例外（只有显式指定才读取真实不复权指数，历史批次用 end_date 与状态、只收正数 close，缺日不向前填充；CLI/API 默认 local，Web 默认 TDX、显式 `benchmark_source=local` 离线深链）。只用注册表声明的 dataset/filter/field；未知项 exit 2。`--json` stdout 只有一个 `research_v1` envelope；缺库/缺表/空集 exit 0 且有 `empty_reason`，只读不可用等真实故障才非零。
- **实验纪律**：`research experiments run` 需要真实 `--run-id` 与 `--confirm`；先冻结期初与上游，再运行；与 Web 同一单飞；`no_change` / `insufficient_evidence` 不能当改进。
- **自动模拟交易**：只开放 `sim-trade start/status/stop/check/logs/config show/config set --token-stdin`；纯仿真账户，不提供实盘/手工下单/清配置/恢复路由。`config set --confirm-simulation-account` 只在用户明确确认生效三元组确属仿真后执行；`check` 为 T0 只读、不安装。`start --yes` 仅作 Windows 本地默认 sidecar 隔离安装/修复的非交互授权（需同时具备启动与安装修复授权；不在聊天索取 token；失败/拒绝如实报告，不假成功）；macOS 无显式 sidecar_cmd 报 `sidecar_setup_required` 时指向完整部署文档 `https://github.com/gitBingxu/dragon-quant/blob/main/docs/guides/sim-trade-setup.md`，不擅自改配置/绑定或操作 SSH/密钥/防火墙。`start` 仅在退出 0 且 `ok=true`、`state=running`、`process_ready=true` 报已运行（进程就绪不等于可交易，看 `business_status`/`tradable`）；`status` 只读且无需完整配置；`stop` 仅在 `ok=true && verified_stopped=true` 报已停止，否则按 `stopping` pending 继续核对；Skill 按单日限制说明、不开放跨日连续运行/自动重启/影子参数，已有连续实例只读 `status` 如实说明；不因回测/复盘隐式启动。详见 [sim-trade.md](sim-trade.md)。
