# BS 账户回测与掘金仿真交易核查

2026-12-25 核查基线为 `feat/simu-account` 的 `55d3638`。本文是后续处理模拟交易的入口。复现结果均对应这个基线，后续修复和验证单独登记在末节。规则以 [STRATEGY.md](strategy/STRATEGY.md) 为准，运维契约见 [trading.md](../../docs/agent/trading.md)，Agent 路由见 [sim-trade.md](../../skills/dragon-quant/references/sim-trade.md)。

## 目标与边界

让 Agent 能在已核验的仿真账户上启动、查询和停止 BS 交易。给两个引擎相同的有效配置、候选、已完成行情、决策时刻与账户状态，应得到相同的信号、排序、目标仓位与退出原因。实际委托受行情时效、资金、整手、可卖量、在途和对账约束，偏差要能解释。保留显式策略选择和旧持仓冻结归属。本轮不调收益参数，不改变历史回测口径，不承诺收益相同，不接实盘，不自动跨日续跑。

## 核查结论与可复现实验

当前工作区选择 `builtin:bs_optimized`，无保存参数。两条路径都通过 [service.py](service.py) 装配策略运行时，共享买卖规则、风控和仓位函数。差异主要出在引擎如何准备输入、选择信号、执行和记录成交。这里的 BS 基准是 `review-account` 的账户回测，不能用独立的 `bs-eval` 机会回放替代。

| 基线发现 | 证据和后果 |
|---|---|
| 默认排序不同 | 比较 [models.py](models.py) 与 [build_live_config](live_trade/live_engine.py)。仅竞价与因子排序两项从回测的关变成了实时的开。取同一上升历史、开盘 10.02、均触发 MA5 回踩的两个合成候选。600001 综合 90 且竞价弱，600002 综合 85 且竞价强。回测首选 600001，实时首选 600002。 |
| 候选截断先于排序 | 两边均打开上述两项，仅剩一个仓位。[TradingEngine.step](engine.py) 评估全部信号后选 600002。[live_buy_intents](live_trade/live_engine.py) 生成第一条意图后扣掉剩余仓位，600002 被标为 max_positions，实时选 600001。只改默认开关不能解决。 |
| 部成撤余释放当日额度 | 使用 [FakeBroker](../tests/test_sim_trade_live.py) 买入委托 9800 股，已成交 4900 股。状态从 partial 改为 cancelled 后刷新，[build_account_view](../sim_trade/ledger.py) 的 buys_today 从 1 降至 0。每日上限为 1 时，第二只股票 5000 股通过预检。只验证到预检，未发第二单。 |
| 同信号下成交不同 | 10 万元、开盘 10.02 的单候选实验，回测按 10.04 成交 9900 股，实时参考价 10.02、计划 9800 股。前者含默认滑点，后者受可用资金及 1% 预留约束。仿真委托量不能当成成交量。 |
| 时点与数据不同 | [历史事件](data.py) 用 5 分钟 K 和下一可执行价，部分日期允许日 K 兜底。[实时行情](live_trade/live_data.py) 用已完成分钟 K 聚合。开盘要等新鲜行情，盘中每分钟可卖，14:57 后禁止新市价委托。前置失败会阻止买入。缺行情、计划过期、成交延迟和部分成交均可能改变后续持仓。 |
| 账户身份与类型 | [gm 接入](../sim_trade/jimeng_sidecar.py) 使用 MODE_LIVE。能确认账户 ID 和资金不等于能证明仿真类型。未核实目标 SDK 是否提供可信账户属性，不能凭名称、ID 格式或运行模式放行。 |
| 启动和运行 | [生命周期](../sim_trade/lifecycle.py) 以账户判断重复启动，ready 不表示行情、前置任务或对账通过。状态缺少有效策略和参数核对。盘前若指数日 K 未发布，[交易日检查](../sim_trade/main.py) 可能拒绝当天启动，此项是静态风险，尚未在真实盘前验证。 |
| Agent 和凭证 | [Skill](../../skills/dragon-quant/SKILL.md) 有六个管理入口和停止验收。掘金策略 ID 与本地策略 ID 需分开核对。配置变更可能受环境覆盖。交互终端直接用 stdin.readline 读取 token 可能回显。停机保留持仓和已有委托，次日需重新启动。 |
| 安装差异 | 基线机器 PATH 与仓库均报告 0.8.4，前者的 start/stop 帮助报 sim-trade 不存在，后者支持。常用 Codex Skill 目录当时未发现已安装副本。安装验证需逐叶检查实际命令和 Skill 内容。 |

基线离线测试通过 Python 174 项、Node 33 项。额外用固定时间、假日历、独立数据目录、真实 CLI 和后台 worker、假 sidecar 验证 check → start → status → 再次 start → stop → status。同一 run_id，重复启动未新开进程，停止 verified_stopped=true，未提交股票委托。测试覆盖了生命周期，未证明真实终端连接、实际成交或未来收益。

## 架构与取舍

沿用策略模式共享 BS 规则，沿用 BrokerPort 适配器隔离掘金 SDK。将候选比较和名额裁决放在共享决策层，实时执行层只追加有依据的约束。避免给 gm 回调另写一套策略，也避免直接复用历史撮合生成虚假成交。保留主动查询对账，订单事件可触发刷新，重复、乱序、丢失回报均以已确认成交幂等入账。

```mermaid
flowchart TD
    A[Agent 与 CLI] --> B[校验仿真账户和有效策略]
    B --> C[交易日与行情准备]
    C --> D[共享 BS 规则和候选排序]
    H[同口径回测输入] --> D
    D --> I[历史撮合与对照记录]
    D --> E[实时资金与委托预检]
    E --> F[掘金仿真适配器]
    F --> G[委托和成交对账]
    G --> E
    G --> J[运行健康与差异说明]
    I --> J
    B -->|无法证明仿真| K[禁止发单并给出原因]
```

公开资料核查于 2026-12-25。[掘金撮合说明](https://sim.myquant.cn/sim/home) 区分盘口精准撮合与现价撮合。[东财掘金运行模式](https://emquant.18.cn/help/doc/python/python_concept.html) 说明实时模式覆盖仿真与实盘。[掘金仿真接口示例](https://sim.myquant.cn/sim/help/Python.html) 展示查询与回调，示例为 gmtrade，不能直接推断本项目 gm SDK 的字段。[LEAN 交易引擎](https://www.quantconnect.com/docs/v2/writing-algorithms/key-concepts/algorithm-engine) 与[同期对账](https://www.quantconnect.com/docs/v2/writing-algorithms/live-trading/reconciliation) 可作架构参考。

## 修复与验收清单

| 编号 | 工作范围与通过条件 |
|---|---|
| KR1 | 账户身份、安全和凭证。验证可信仿真证据，账号不符、实盘、未知均不得发单。check 给出原因，受管和前台交易采用同一门禁。交互输入无回显，凭证不进参数、日志或回执。 |
| KR2 | 对齐默认参数和决策。复用 BS 候选排序，先比较全部合格信号再裁决额度，每一决策时点按回测取优，保留显式覆盖。对照默认、开关、候选顺序、仓位不足、开盘、5 分钟确认、T+1、止损和尾盘。不得假设历史价格仍可下单。 |
| KR3 | 在途和已成交订单按同一买入委托去重。部成撤余或过期仍占用当日额度，零成交撤销释放，重复回报、重启和跨日不能多算或漏算。 |
| KR4 | 盘前区分等待和非交易日，未确认前禁止下单。状态区分进程就绪、行情、前置与对账，展示买卖权限、异常、剩余持仓和在途提醒。重复启动不能把旧实例说成新策略已生效。停止不撤单、不清仓。 |
| KR5 | Skill 和 CLI 核对策略、有效参数、仿真账户及运行实例，区分 pending 和已停。验证旧 CLI 降级、安装内容、叶子帮助，以及独立后台进程完整启停。 |
| KR6 | 隔离回放从 BS 买入、真实接口形状的仿真成交、次日退出到对账，核对委托和实际成交的数量、价格、费用与拒绝原因。事件和查询不能重复入账，异常可从本地状态发现。真实终端及同期收益单独记录，不能用离线测试代替。 |

## 掘金 SDK 核查与实施约束

2026-12-25 断网、只读检查本机 `dq-gm-sidecar:gm-3.0.194` 镜像（ID 前缀 `a1e21bec3c92`），未连接交易终端。当时项目使用的版本由 Dockerfile 固定；**历史记录说明（superseded，2026-12-31）**：Docker 部署路径已退役且 Dockerfile 已删除，当前部署请遵循 [sim-trade sidecar 部署指南](../../docs/guides/sim-trade-setup.md)（Windows 原生自动安装 / macOS SSH，固定 `gm==3.0.194` 与当前 canonical sidecar 源仍由安装包保证）。

- `gm/model/storage.py` 的 `_set_accounts` 从 Accounts 提取 ID 和名称，`gm/model/account.py` 的 Account 只保留 ID、名称、资金、持仓与连接状态。此对象不足以证明账户类型。
- `gm/pb/account_pb2.py` 定义了 AccountChannel.Type 的 Type_Simulate 和 Type_Live。AccountStatus 带 channel_id，AccountInfo 带 properties。尚未验证运行时能否以账户 ID 唯一关联到可信渠道类型。不能把枚举存在、Stage_Simulation、channel_type 的整数、名称或用户可写属性直接当成证明。若平台不提供可靠字段，需要明确记录独立的终端核验方式与失效条件，不得伪造 SDK 认证。
- `gm/api/query.py` 提供 get_trading_dates，返回按北京时间转换的日期字符串列表。优先用该接口核对盘前日历，保留已有可靠交易日证据。空结果、查询异常与假期需要区分，无法确认时禁止交易。尚未验证终端权限或盘前响应。
- 当时镜像构建会复制两个脚本，源文件修复不会自动更新已构建的镜像（历史记录；当前 Windows 原生安装包同样复制当前 canonical sidecar 源，更新源码后需重装，显式自定义 `sidecar_cmd` 需自行更新源）。验收要核对实际 CLI、Skill 和 sidecar 版本及能力，旧 sidecar 缺少必要能力时应明确提示。

## 进度与后续引用

基线审查已完成。修复时在本节维护实现位置、验证命令和残余风险。后续修改先核对本文件、策略规则与当前代码，不沿用过时的安装状态或账户数据。上线前另验实际版本、终端连接、仿真账户属性、交易日和交易回报。未核验前禁止把假券商结果描述为真实仿真交易成功。


## 2026-12-25 阶段 3 实现与验证记录

基线 `55d3638` 上按 KR1–6 实现并验证如下；未调整任何收益/风控阈值，未接入实盘，未提交/推送。

| KR | 实现位置与结果 |
|---|---|
| KR1 | `sim_trade/trust.py` 提供结构化仿真证据校验（schema/account/source/account_type/Type_Simulate/channel_id），`ledger`/`main`/`check`/`run`/`stop`/`live_plan`/sidecar `order_volume` 统一 fail-closed；`MODE_LIVE`、账户名、ID 格式、用户布尔值不再作为凭证。`sim-trade config set/run/recover` 拒绝 `--token` argv，token 仅经 `--token-stdin`/TTY getpass 无回显。check 在身份/仿真失败时输出 `issues` 原因。 |
| KR2 | `build_live_config` 默认与回测 `StrategyConfig`/`builtin:bs_optimized` 一致（竞价/因子排序默认关闭，显式参数/builtin 选择参数优先）；`live_buy_intents` 先评估全部合格候选再按共享 `rank_key` 只选最优一只，本轮失败不补买次优；`prepare_live_inputs` 仅在对应增强开启时执行 auction/factor，关闭时不阻断 BS；意图/订单/摘要含 `difference_reasons`（资金/预留、保护性卖出、过期/时段等执行归因）。增量测试见 `tests/test_sim_trade_contract.py`。 |
| KR3 | `ledger.daily_buy_orders`/`buy_order_occupies_daily_quota` 按委托 ID 去重：在途与 filled/终态 `filled_qty>0`（含部成撤余/过期）占用当日额度与重复保护，零成交 cancelled/expired 释放；重启重建视图一致。 |
| KR4 | `resolve_trading_day` 区分已确认交易日（行情日历或 sidecar `get_trading_dates`）、`non_trading_day` 与盘前 `unconfirmed` 等待；未确认/非交易日不运行前置且禁止下单。生命周期状态新增 `process_ready`/`business_status`/`tradable`/买卖权限/本地策略 ID/参数指纹/掘金策略 ID/`business.market_calendar+market+prep+reconciliation` 及缺失前提、隔夜持仓、在途委托告警；重复 start 核对已有实例实际策略/参数并返回 `strategy_mismatch`。stop 保持不撤单/不清仓。 |
| KR5 | Skill `references/sim-trade.md`、`commands.md`、README、trading/development 文档同步本地 `--strategy` 与掘金 `--strategy-id`、status/check 字段、凭据与旧版本/sidecar 降级；sidecar hello 要求 `simulation_evidence_v1`/`trading_dates_v1`，旧 sidecar 返回 `sidecar_outdated`。E2E harness 支持 stdin 输入以验证 `--token-stdin`。 |
| KR6 | 新增离线闭环测试：隔离 fake 券商 BS 买入成交到账→重复刷新幂等→次日卖出成交→最终对账无差异，并核对委托/成交数量、价格、费用与拒单原因；KR1 身份/仿真失败双边阻断、KR3 反例、KR4 日历等待/非交易日、KR5 凭据无回显均由同文件覆盖。 |

本轮验证命令（均在隔离 `DQ_DATA_DIR`/`DQ_TEST_ALLOW_REAL_DATA=0` 下执行）：

- `PYTHONDONTWRITEBYTECODE=1 DQ_TEST_ALLOW_REAL_DATA=0 .venv/bin/python -m pytest dragon_quant/tests/test_sim_trade*.py dragon_quant/tests/test_skill_content.py dragon_quant/tests/test_skill_routes.py dragon_quant/tests/e2e/test_sim_trade.py -q -p no:cacheprovider` → 187 passed。
- `npm test` → 175 passed。
- 全量离线单测（排除 e2e/smoke）：3724 passed, 2 skipped, 1611 subtests passed。
- 相关 e2e 门禁与架构规则（coverage-map/harness safety/helpers/architecture）：89 passed。
- `git diff --check` → 无输出。

未解决决策（KR1 真实 SDK 信任锚）：离线核查 `dq-gm-sidecar:gm-3.0.194`（gm 3.0.194 Python 包）确认 `gm.pb.account_pb2` 存在 `AccountChannel.Type_Simulate/Type_Live` 与 AccountStatus.channel_id，但 `gm.api.query`/`gm.model.storage`/`gm.csdk.c_sdk` 未暴露把账户/状态唯一映射到可信 `AccountChannel` 类型的公开调用；只有账户名/ID 格式、AccountInfo.properties、MODE_LIVE 可用，均不足以证明仿真。当前实现选择 fail-closed：真实 sidecar 返回 `simulation_evidence.account_type=unverified`（reason `sdk_no_trusted_channel_type_api`），`check` 报未通过、任何路径不发单，sidecar 自身也拒绝 `order_volume`。候选方案见阶段 3 交付报告；在 main 决策前不把离线 fake 结果描述为真实仿真交易成功。


## 2026-12-25 决策 A 与第二轮修复

main 决策选择 A：在获得独立信任来源前不做人工替代、不猜测账户类型、不对真实账户调用任何接口，真实 SDK 能力缺口作为外部限制保留，禁止宣称真实仿真已跑通。本轮修复如下：

- **策略身份/重复启动核对**：`strategy_identity` 将 `StrategySelection` 对象与 `selection.to_dict()` 归一（忽略 label/revision/None，规范化用户参数与有效 `StrategyConfig`）；同一策略同一有效参数（显式/默认/选择参数）指纹一致，用户策略包含 workspace 与规范化用户参数。重复 `start` 同时核对本地策略/参数与冻结的掘金策略 ID/终端/sidecar 配置，策略/参数不同报 `strategy_mismatch=true`，配置不同报 `config_mismatch=true`，均不误报幂等成功。`run_check` 按当前有效选择/参数计算策略身份（新增 `--workspace/--strategy/--config`），不再用历史运行记录或内建默认冒充。
- **业务状态严口径**：`_business_snapshot` 结合当前 tick 时间/时段、账户/仿真门禁、当前 tick 的 `market_data_ready`/refresh 结果与本轮真实数据计算权限；盘前、午休、14:57 后、终态、全阻断、行情未就绪或尚未评估均不得声称可交易，未知状态不冒充就绪；`lifecycle._public_payload` 保证顶层与嵌套 `tradable/buy_allowed/sell_allowed` 一致且非 running/ready 强制 false。
- **交易日历**：券商 `get_trading_dates` 使用 ±14 天窗口；只有返回集合包含 day 之前和之后的有效日期且 day 缺席时才判定假期；单边、空结果、无效日期一律待确认，不能证明休市。
- **KR2/KR3 资金与排序**：`live_buy_intents` 先对所有策略通过的候选按共享 `rank_key` 排序，最优选出后才按实时资金/数量检查；最优不足一手则本轮不补买入次优标的。`test_same_round_failed_top_buy` 使用真实两只候选且验证两只都通过策略；新增默认 `require_rising_ma5=True` 的回测/实时对照与完整仿真闭环。
- **真实 CLI/worker 隔离验证**：新增 `tests/test_sim_trade_cli_integration.py`，临时 HOME/DQ_DATA_DIR/sitecustomize（FixedClock 09:10、socket 禁网、行情日历昨/当日、fake sidecar）驱动真实 CLI 父进程与受管 worker：验证完全相同 `start --strategy builtin:bs_optimized --json` 连续两次幂等成功、同账户更换掘金策略 ID 报 `config_mismatch`、盘前状态 `pre_open_waiting` 且 `tradable/buy_allowed/sell_allowed` 全 false、停止 `verified_stopped=true`、`check` 报告当前策略而非历史记录。未改写/安装真实终端或真实账户。
- **真实限制**：仍使用决策 A 的 fail-closed；真实 gm 3.0.194 sidecar 返回 `simulation_evidence.account_type=unverified`，`check` 报未通过，任何真实路径不发单。离线 fake 结果只证明协议与门禁，不代表真实仿真交易成功。

第二轮验证（隔离数据目录/断网）：

- `PYTHONDONTWRITEBYTECODE=1 DQ_TEST_ALLOW_REAL_DATA=0 .venv/bin/python -m pytest dragon_quant/tests/test_sim_trade*.py dragon_quant/tests/test_skill_content.py dragon_quant/tests/test_skill_routes.py dragon_quant/tests/e2e/test_sim_trade.py -q -p no:cacheprovider` → 193 passed。
- `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest dragon_quant/tests/e2e/test_architecture_rules.py dragon_quant/tests/e2e/test_coverage_map.py dragon_quant/tests/e2e/test_harness_safety.py dragon_quant/tests/e2e/test_harness_helpers.py -q -p no:cacheprovider` → 89 passed。
- `npm test` → 175 pass, 0 fail。
- 全量离线单测（排除 e2e/smoke）：3730 passed, 2 skipped, 1611 subtests passed。
- `git diff --check` 与新增文件尾空白检查 → 无输出。


## 2026-12-25 独立审查 F1–F3 返修

- **F1 行情证据驱动业务状态**：`live_buy_intents`/`live_sell_intents` 返回逐次实际读取的 `quote_evidence`（开盘/5 分钟/卖出、ok/unavailable/stale/失败标的）；`main.summarize_quote_evidence` 汇总为 `market_evidence`（ready/partial/unavailable/stale/empty_no_quotes/not_evaluated），`_business_snapshot` 据此设置业务状态、顶层与嵌套 `tradable/buy_allowed/sell_allowed`、`warnings.anomalies`（含 `quote_*` 失败项）与 `market` 证据。正常空池标 `empty_pool`/`empty_no_quotes` 不误报行情源故障；部分失败标 `market_data_partial_failure`，展示失败标的且不阻断其他有行情持仓的保护性卖出；无行情证据/未评估/盘前/午休/14:57 后/收盘/全阻断均不声称就绪。测试走真实 `run_sim_trade` tick 生产路径（开盘/5 分钟失败、部分失败+健康持仓卖出成交、过期、空池、收盘）而非仅伪造就绪字段。
- **F2 仿真证据锚点单次读取**：`trust.public_simulation_evidence(evidence, account_id, ok=..., reason=...)` 强制有效配置账户锚点；`check_broker_simulation` 只读一次 broker 证据并复用同一次校验结果；`run_check`/`live_plan._optional_broker_snapshot` 均改用该入口。缺失/空白/类型异常/其他账号全部拒绝，失败摘要只返回稳定原因码，不回显任意原文；`simulation_ok`/`verified`/公开原因一致。真实 SDK 仍按决策 A 返回 unverified fail-closed。
- **F3 user 策略源码快照核对**：`strategy_source_identity` 只读复用既有 `collect_snapshot_files`/`compute_snapshot_id` 摘要（含相关因子），不创建快照、不导入用户代码；`start_run` 记录并核对 parent 冻结源码摘要；worker `mark_running` 持久化真正运行时 `runtime_strategy_ref`；重复 `start` 对 user 策略比较当前源码快照与运行时冻结引用并只读校验快照完整性，源码变化报 `source_mismatch=true`，引用缺失/快照不可核验报 `source_unverified=true`，明确提示旧实例仍运行旧版本、拒绝误报或自动替换；`status` 返回 `runtime_snapshot_id`/`source_snapshot_id`/`source_verifiable`。内建策略保持幂等；`status/check` 不为用户策略创建快照或导入代码。

本轮验证（隔离临时数据/断网）：

- `PYTHONDONTWRITEBYTECODE=1 DQ_TEST_ALLOW_REAL_DATA=0 .venv/bin/python -m pytest dragon_quant/tests/test_sim_trade*.py dragon_quant/tests/test_skill_content.py dragon_quant/tests/test_skill_routes.py dragon_quant/tests/e2e/test_sim_trade.py -q -p no:cacheprovider` → 200 passed。
- 受影响 live_trade/workspace/commands/dependency 与架构/覆盖/安全 e2e → 320 passed, 113 subtests passed。
- 全量离线单测（排除 e2e/smoke）→ 3737 passed, 2 skipped, 1611 subtests passed。
- `npm test` → 175 pass, 0 fail；`git diff --check` 与新增文件尾空白检查 → 无输出。

限制不变：按决策 A，真实 gm 3.0.194 无公开账户类型可信映射，真实 sidecar 返回 unverified fail-closed，真机无法通过 check/start/order_volume 发单；离线 fake 测试不代表真实仿真交易成功。

## 2026-12-25 增量验证（DQ-LOCK-01）

- 前置增强沿用默认关闭语义（BS 默认跳过关闭的 auction/factor）；`prepare_live_inputs` 绑定协作取消上下文、竞价 `require_verified=True`、批次失败/部分/证据失效不放行依赖买入且不构建依赖竞价的伪成功因子；健康持仓保护性卖出、status/stop 独立不变。
- 持久化 day_prep 复用前重新核验 auction 批次完整性与因子值存在性；`sim-trade config set/clear` 用 `config` 资源锁覆盖读-合并-原子替换/清除。独立子进程回归见 `dragon_quant/tests/test_cli_resource_locks.py`。


## 2026-12-26 可观测性（DQ-OBS-01）实现记录

- 新增 `dragon_quant/sim_trade/observability.py`：事件白名单/按值脱敏（账户明文只落 hash key、token/配置/raw/堆栈不落盘）、有界队列单写者 JSONL（单行≤4KiB、单文件 4MiB 轮转保留当前+`.1`、写失败/丢弃/轮转/30 天仅本账户已结束租约空闲清理计数可见）、只读 `query_events`/`follow_events` 与 `build_health`。
- 接线 `main.py`（受管/前台/非 dry-run once 注入 observer；阶段进度、cycle 耗时/调度延迟、prep、行情、策略原因、委托/成交/对账/恢复/错误与恢复/启动失败事件；`fill.applied` 仅消费 ledger commit 后返回值）、`ledger.py`（追加 commit 后 `applied_fills/quarantined_fills` 与真实 `order_updates`，不改 SQL/表/撮合）、`worker.py`（握手后最小 observer + 启动失败/配置失败/停止事件）、`lifecycle.py`（记录 `progress/observability`、health、启动失败事件；**不改既有业务权限字段语义**，仅 `health.permissions_stale` 诊断提示 + human 显式说明）、`commands/sim_trade.py` 与 `cli.py`（只读 `sim-trade logs`：日期/级别/事件/`local_order_id` 精确订单/尾部/NDJSON follow/轮转截断续航/Ctrl-C 130，零写入/零清理/不构造 provider/broker）。
- 测试：`tests/test_sim_trade_observability.py` 覆盖脱敏白名单/容量、队列丢弃与写失败、轮转与 30 天清理边界、事务提交/回滚/隔离成交、cycle 错误与恢复、main once 事件、health 状态机（waiting_market/180s stalled/degraded/连续 3 轮 unhealthy/恢复/clock/process_dead/ended/legacy/日志异常/权限字段不变）、查询过滤/跨账户/符号链接/损坏/截断/上限、follow 轮转与截断复位/终态/CLI Ctrl-C、worker/start 启动失败事件、dry-run/status/logs 零持久化；E2E 增加 `sim-trade logs` 帮助/只读/非法参数节点并同步 90/22 覆盖计数。
- 文档同步：`docs/agent/trading.md`、`docs/agent/development.md`、`README.md`、`skills/dragon-quant`（SKILL/commands/safety/sim-trade）与根 `AGENTS.md` 仅同步 90 节点硬性计数。
- 验证（隔离 `DQ_DATA_DIR`/`DQ_TEST_ALLOW_REAL_DATA=0`）：新增观测性单测 12 passed；全量离线单测 3773 passed, 2 skipped, 1696 subtests passed；全量离线 E2E 376 passed；harness self-check OK；`npm test` 175 pass/0 fail；`git diff --check` 无输出。未接真实账户/真实凭据/真实交易，不提交/不推送。


## 2026-12-26 可观测性验收返修（round 1）

- 状态健康补全：`build_health`/人读补运行时长、`last_cycle_duration_ms`、本轮唯一非 skipped 委托、commit 后唯一 applied fill/成交量、既有视图在途与账户/行情/对账结论（None 与 0 区分，不新增 DB/Broker 访问）；阶段边界 `ActiveRun.publish_progress` 有界发布且失败不改控制状态；单轮失败 error 级 `error.runtime`（`--level error` 可查）且健康 degraded，连续≥3 或未解决对账 unhealthy，等待不掩盖失败，行情异常/策略报错不虚假恢复，活跃期 >180s 无进展 stalled；等待后时钟倒退两分支记录 clock_anomaly。
- 日志健康/去重/安全：>8KiB 日志跳过窗口残行、活跃半行忽略/终态半行标截断、读取/截断/写失败/丢弃/序列化/初始化失败不重写 ok；连续去重+恢复重置+不按递增参数去重、预算/队列丢弃可重发、`pending` 锁内维护；`health.recovered.last_error_code` 白名单且正常 producer 无伪 dropped_fields；`log.anomaly` 不再复用 dropped_cycle_budget；解析类型/非有限/嵌套异常安全跳过；查询/跟随/健康核验归属并对数据白名单投影脱敏；健康读取检查父目录链符号链接；自由文本安全码优先。
- follow/终态/失败：follow 初始 cursor/半行不丢不重、回调追加/跨块续写、`matched` 同查询语义、活跃 run 无文件绑定等待（不跟旧文件）/超时/终态宽限/CTRL-C；终态事件仅在 `lifecycle.finish` 成功后确认，finish 失败如实 `finalize_failed`/失败不报 completed/stopped；启动/非 BrokerError/cleanup 失败计入 health.error 并显示 failed；异常路径 flush/close 在账户锁外；日志失败不改交易语义。
- 回归：观测性单测新增覆盖上述场景；`test_sim_trade_cli_integration.py` 补强真实 CLI start→status/logs→stop 同 run_id、无串号/无敏感泄漏；修正 `docs/agent/{trading,architecture}.md`、方案文档过时权限/阈值说明与无参用法 `logs`。

## 2026-12-27 显式仿真账户确认与启动就绪（KR1–KR3，历史证据保留）
- **历史 SDK 证据仍有效且不被伪造**：既有离线核查结论（真实 gm 3.0.194 无公开账户渠道类型映射，`_simulation_evidence` 只能返回 `source=unverified/account_type=unverified/channel_type=unknown/channel_id=""/reason=sdk_no_trusted_channel_type_api`，不能凭账户名/ID/`MODE_LIVE` 证明仿真）保留；真实 gm 的 SDK 证据仍为未验证，公开 `simulation_evidence.verified` 仍为 `false`，never forge `gm_account_channel`/`Type_Simulate`。本轮主验收在隔离现有镜像源只读实测登录成功、账户身份正确、资金 100000/100000、持仓/委托/成交均为 0，唯一失败原因即 `simulation_evidence_unverified`。
- **授权与证据分离**：由于只能 SDK 侧验证会永久阻断已由用户确认为仿真的单配置账户，新增显式本地确认绑定（`sim-trade config set --confirm-simulation-account`）作为操作者授权，仅精确匹配有效配置的（`account_id`、`strategy_id`、`endpoint`）三元组且 broker 自有 getter/宿主 seam 提供同一授权时允许上述已知 SDK 未验证结构；实盘矛盾/错账号/畸形/缺失/未知 reason/任意非精确结构/生效 env/flag 覆盖不匹配均 fail-closed。`simulation_ok=true` 表示允许交易，`simulation_evidence.verified=false` 如实保留 SDK 观察；`check` 额外输出 `simulation_authorized`、`simulation_authorization=confirmed_config`、`trust_basis=confirmed_config_with_known_sdk_limitation` 与 `simulation_evidence.authorized/authorization_source`。配置绑定为本地非秘密原子字段，绑定三元组变更未同时确认即清除；旧配置/旧运行记录默认未确认；生命周期/worker 冻结授权身份并拒绝不匹配。
- **sidecar 独立校验与兼容**：sidecar 仅接受 login 私有 JSON 中与登录输入精确匹配的绑定（重复 login 不得升级/换绑，返回 `login_conflict`），未确认允许只读查询但 `order_volume` 拒绝；确认绑定也仅接受已知 SDK 限制结构，并在每次发单前重新读取 `get_cash` 复核账户 ID 与绑定（不一致/失败拒绝，不调用 gm 下单、不重试）；发布能力 `configured_simulation_account_v1`，主机仅在配置绑定生效时要求该能力（旧 sidecar 报 `sidecar_outdated`；未绑定且真实正 SDK 证据调用兼容）。
- **账户优先启动（once/前台/受管）**：在本地配置/时间、账户锁与生命周期所有权/停止门禁后先连接一次并严格查询/校验账户身份、资金 available/nav、持仓/委托/成交原始容器（合法空列表接受，缺失/畸形/RPC 失败给稳定结构化诊断并失败），通过后才解析/冻结策略运行时、查交易日历/行情、启动前置或写账本；失败不触网（日历/行情）、不加载/冻结用户策略、不写账本、不 ready、不发单，清理 broker/resolver/prep/锁/租约。已确认非交易日在只读账户校验后判定；`check` 仍只读，dry-run 不连接；启动快照仅 60s 内复用于首次账本同步，发单前始终重新查询重验（Strict 原始容器由 `sim_trade/snapshot.py` 共用校验）。主验收与真实部署/镜像重建/CLI 安装由 main 执行；本轮只做仓库实现、隔离测试与文档，不宣称真实发单成功。
