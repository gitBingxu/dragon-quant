# sim-trade 自动模拟交易执行链路审查报告

- 审查日期：2026-12-24
- 代码基线：`c0c11bb`（新增 sim-trade 自动模拟交易并接入掘金仿真）
- 目标：核对 CLI 的实际执行过程、策略与券商接入的符合性，以及 2026-12-25 首次模拟交易的验收条件。
- 范围：CLI、策略装配、交易调度、委托预检、成交同步、账本对账和异常处理，以及本机配置与隔离测试。

> **历史记录说明（superseded，2026-12-31）**：本文为 2026-12-24 历史审查与实验记录；其中基于 Docker 镜像的 sidecar 打包/验证流程已随 Docker 部署路径退役（构建文件已删除）。当前部署与排错请遵循 [sim-trade sidecar 部署指南](../../docs/guides/sim-trade-setup.md)（Windows 原生自动安装 / macOS SSH）；历史实验证据原样保留。

## 1. 审查结论

当前版本已经具备自动发现交易机会、向掘金仿真账户提交委托、跟踪成交和记录结果的基本能力。适合进行首次人工监控下的模拟交易。连续多日的无人值守交易仍需解决策略账本与券商成交之间的状态一致性问题。

| 能力 | 结论 |
|---|---|
| 自动发现交易机会 | 符合预期 |
| 自动提交模拟委托 | 代码链路完整，目标环境下单待验证 |
| 委托与成交跟踪 | 基本符合预期 |
| 账户状态管理 | 策略账本与实际账户尚未闭环 |
| 异常恢复 | 基本防重，仍有时效与状态恢复缺口 |
| 无人值守自动交易 | 暂不满足预期 |

现有技术方案明确保留 `buy_sell_signals` 原有信号语义，并独立记录券商成交。该取舍符合当前版本设计范围，但限制了自动交易的账户管理能力。

## 2. CLI 入口与运行配置

`sim-trade` 提供 `run` 和 `config` 两组子命令。

| 命令 | 行为 |
|---|---|
| `sim-trade config set` | 保存或局部更新账户配置 |
| `sim-trade config show` | 查看配置，token 脱敏 |
| `sim-trade config clear` | 删除配置文件 |
| `sim-trade run` | 单交易日常驻，默认每 60 秒心跳 |
| `sim-trade run --once` | 执行单周期并退出，可能发单 |
| `sim-trade run --once --dry-run` | 计划委托，仍写策略信号账本 |
| `sim-trade run --json` | 输出每周期及汇总 NDJSON |

启动读取账户 ID、token、掘金终端策略 ID、服务地址及 sidecar 命令。配置优先级为 CLI 参数、环境变量、配置文件、默认值。配置文件位于 `<DQ_DATA_DIR>/secrets/sim_trade.json`，POSIX 权限为 0600。

交易策略通过 workspace 和 strategy 选项解析，支持共享策略参数 JSON。掘金策略 ID 用于终端连接，项目策略 ID 用于交易规则选择。`initial_cash` 优先采用显式策略参数，其次采用券商 `cum_inout`，最后采用 `StrategyConfig` 默认值。

## 3. 完整执行过程

```mermaid
flowchart TD
    A[sim-trade run] --> B[加载账户配置和交易策略]
    B --> C[获取账户级进程锁并登录掘金]
    C --> D[刷新资金、持仓、委托及成交]
    D --> E{交易时段且新的5分钟K已完成?}
    E -- 否 --> F[等待下一次心跳]
    F --> D
    E -- 是 --> G[加载TDX行情及候选池]
    G --> H[重建影子账户并运行SignalEngine]
    H --> I[记录模拟成交信号并提取当前决策]
    I --> J[委托去重、资金及可卖持仓检查]
    J --> K[提交掘金市价委托]
    K --> L[更新委托及实际成交记录]
    L --> M[对账及输出]
    M --> N{完成最后一个bar?}
    N -- 否 --> F
    N -- 是 --> O[输出汇总并关闭sidecar]
```

### 3.1 掘金连接与账户状态

主进程通过独立 sidecar 使用 gm SDK 3.0.194，经 JSON Lines 进行 RPC。macOS 支持通过 Docker 启动 sidecar，连接 Windows 掘金终端。主线程保持 `gm.api.basic.run(..., mode=MODE_LIVE)` 策略上下文，后台线程执行查询与下单 RPC。token 通过 stdin 登录请求传递。

每次刷新依次查询资金、持仓、委托和成交回报，并关联已有本地委托记录。相同账户使用进程锁防止重复启动。

### 3.2 调度时间

| 时间（北京时间） | 行为 |
|---|---|
| 09:30 前 | 登录账户、刷新账户状态、等待开盘 |
| 09:30–09:35 | 等待首根完整 5 分钟 K 线 |
| 09:35–09:36 | 首周期可补发 09:30 开盘阶段信号 |
| 09:35–11:30 | 每根已完成 5 分钟 K 触发评估 |
| 11:30:01–13:00 | 午休，暂停决策，继续账户刷新 |
| 13:05–15:00 | 继续评估交易机会 |
| 15:00–15:06 | 收盘处理宽限窗口，处理最终 bar 后退出 |

默认心跳间隔 60 秒，最小 5 秒。心跳展示持仓实时行情，交易决策仍由 5 分钟 K 驱动。常驻模式只处理距离当前时刻不超过 4 分钟的最新已完成 bar，防止盘中晚启动或午休后补发陈旧决策。行情覆盖不足时在窗口内重试。

### 3.3 策略评估

`review_account.live_trade.run_cycle()` 装配策略、TDX 数据与 `LiveTrader`。候选池优先消费严格 T−1 的 prep 快照，符合回退条件时使用 legacy 候选池，并按配置使用竞价和因子信息。

`LiveTrader` 从 `buy_sell_signals` 重建影子资金、持仓、成本和风控状态，再回放当日截至当前 bar 的事件。买卖逻辑复用 `SignalEngine` 和既有策略，模拟成交按策略撮合规则写入信号账本，当前事件产生的 pending 决策交给 `sim-trade` 下单。

开盘阶段信号最早在 09:35 获得完整 5 分钟 K 后评估，补发使用市价。

### 3.4 委托预检与发送

1. 同周期卖出优先，存在卖出决策时跳过买入，记录 `sold_today`。
2. 检查委托数量及股票市场映射（6 开头为沪市，0/3 开头为深市）。
3. 买入检查券商可用资金，按参考价格和股数预留 1% 缓冲。
4. 卖出检查券商实际可卖数量，结合策略 T+1 约束。
5. 先落库，以 `(trade_date, decision_ts, code, side)` 唯一键去重。
6. 通过 gm SDK `order_volume` 发送市价委托，买入使用 `open`，卖出使用 `close`。
7. 更新回传的委托状态、委托 ID、成交数量及价格。传输异常或空返回记录 `unknown`，同一决策禁止自动重发。

### 3.5 委托、成交及对账

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> skipped
    pending --> accepted
    pending --> partial
    pending --> filled
    pending --> rejected
    pending --> cancelled
    pending --> unknown
    accepted --> partial
    accepted --> filled
    accepted --> rejected
    accepted --> cancelled
    accepted --> expired
    partial --> filled
    partial --> cancelled
    partial --> expired
    unknown --> accepted: 已关联回报
    unknown --> filled: 已关联回报
```

| 表 | 作用 |
|---|---|
| `buy_sell_signals` | 策略模拟买卖成交、持仓及风险状态来源 |
| `sim_trade_orders` | 决策、实际委托映射及委托状态 |
| `sim_trade_fills` | 券商实际成交，按 `exec_id` 去重 |

成交回报 `exec_type == 15` 时记录实际价格、数量、金额及手续费，按委托汇总成交均价与累计量。对账比较策略返回的 `held` 与券商持仓，当前实现只输出差异。收盘后输出周期数、委托状态统计及最近一次对账结果，关闭 sidecar。

## 4. 符合预期的能力

| 检查项 | 结论与依据 |
|---|---|
| 策略复用 | `run_cycle` 复用既有买卖引擎与仓位规则 |
| 候选池 | 优先 T−1 prep，具有既有 legacy 回退机制 |
| 买卖优先级 | 同一周期先卖后买，并跳过买入决策 |
| 资金检查 | 券商可用资金和 1% 缓冲 |
| T+1 | 策略规则及券商可卖持仓检查 |
| 重复委托 | 唯一键和账户进程锁 |
| 成交跟踪 | 委托状态更新、成交唯一键和成交汇总 |
| 传输异常 | 不确定委托状态时避免同决策自动重发 |
| 收盘退出 | 单交易日运行与 sidecar 清理 |
| 依赖隔离 | gm SDK 在独立进程运行，主进程复用现有 Python 环境 |

## 5. 发现的问题与影响

严重程度以未来连续自动模拟交易的可靠性为衡量标准。以下问题均未在本次只读审查中修复。

### 5.1 高优先级：策略账本未由券商实际成交驱动

实现位置：`review_account/live_trade/trader.py::_run_cycle`、`review_account/live_trade/shadow.py::build_shadow_state`、`sim_trade/main.py::_refresh_broker`。

策略从 `buy_sell_signals` 重建账户状态，交易回报写入 `sim_trade_orders` / `sim_trade_fills`。拒单、跳过、部分成交和成交价差不会修正策略账本，因此成本、持仓、可用资金、风险指标和后续卖出决策可能偏离实际账户。

示例：策略模拟买入 1000 股，掘金只成交 600 股，次日策略计划卖出 1000 股。券商可卖数量检查可能跳过这笔卖单，但策略回放仍可能将其记录为模拟平仓，导致券商持有 600 股而策略认为已经离场。

建议：为模拟交易引入基于券商已确认成交的账户状态，区分决策、待成交委托与实际持仓。保留现有信号回放语义，复用策略接口与规则。

### 5.2 高优先级：对账抑制范围过宽

实现位置：`sim_trade/main.py::_reconcile`。

当日存在 `pending`、`accepted`、`partial`、`unknown` 或 `filled` 委托的股票都会被排除在持仓差异报告之外。已全部成交的委托仍可屏蔽真实差异，部分成交、未知状态也可能长期掩盖缺口。差异仅告警，没有阻止后续新增交易的门禁。

建议：使用未成交数量与成交时间解释短暂差异，完全成交后重新对账，收盘输出完整对账结果。发现未解释差异时暂停新增交易并保留人工处理入口。

### 5.3 中优先级：交易时点与最终状态边界

实现位置：`sim_trade/main.py::_decisions_for_cycle`、`_run_once`、`_run_loop`。

- 开盘补发条件为距离 09:30 不超过 6 分钟，首根 bar 在 09:35 完成，实际补发窗口只有约 1 分钟。行情迟到或账户查询耗时容易错过。
- `--once` 未使用常驻模式的 4 分钟最新 bar 时效检查。
- 15:00 bar 的新增决策可能在当日撮合结束后发送，应明确最终可成交时点和收盘决策处理规则。
- 常驻汇总累计保存各周期发单时的委托字典，后续刷新虽更新数据库，汇总计数仍可能使用旧委托状态。
- `unknown` 委托在没有任何券商 ID 的情况下难以自动关联后续回报，需要明确恢复路径。

建议：统一单次与常驻模式的交易窗口，发单前重新判断决策时效及券商状态，并基于最终刷新后的数据库记录输出收盘汇总。

### 5.4 中优先级：dry-run 具有持久化副作用

实现位置：`sim_trade/main.py::_run_once`、`_run_loop`，以及 `LiveTrader._run_cycle`。

Dry-run 不连接券商、不发委托，但会写 `buy_sell_signals`，并且不取得账户锁。使用同一个生产数据目录进行 dry-run 可能提前写入模拟买卖信号，影响后续正式模拟交易状态。

建议：提供真正的只读预演能力，或者使用隔离的数据目录验证 dry-run。

## 6. 本机环境与验证证据

| 检查项 | 2026-12-24 结果 |
|---|---|
| Git 基线 | `c0c11bb`，审查时工作区干净 |
| 模拟账户配置 | `load_config` / `validate_for_run` 通过 |
| 自定义 sidecar | 已配置 |
| 当前项目策略 | `builtin:bs_optimized` |
| `buy_sell_signals` | 0 条 |
| `sim_trade_orders` | 0 条 |
| `sim_trade_fills` | 0 条 |
| 仓库 `.venv` CLI | `sim-trade run -h` 正常 |
| 全局 `dragon-quant` | 当前安装版本不识别 `sim-trade` |
| 隔离单元与 E2E 测试 | 24 项通过，2.38 秒 |
| 目标环境下单和成交 | 本次未验证 |

实际测试命令：

```bash
env DQ_TEST_ALLOW_REAL_DATA=0 .venv/bin/python -m pytest \
  dragon_quant/tests/test_sim_trade.py \
  dragon_quant/tests/e2e/test_sim_trade.py -q
```

实际结果：

```text
24 passed in 2.38s
```

测试覆盖配置、账户字段规范化、委托及成交去重、fake sidecar RPC、单周期发单、买卖优先级、开盘补发窗口、dry-run、时间闸门以及收盘退出。其中 E2E 使用隔离数据和模拟依赖。掘金目标环境后台线程下单、真实撮合、回报时延以及完整交易日稳定性仍需首次模拟交易确认。

本机账本数量通过 SQLite 只读快照查询（检查时 WAL 文件为 0 字节）。本次审查未发送任何真实模拟委托，未修改交易数据库或账户配置，也未改动代码。

## 7. 首次模拟交易验收（2026-12-25）

由于全局安装入口尚不支持该命令，使用仓库虚拟环境启动。

```bash
cd /Users/bing/Repo/dragon-quant
.venv/bin/python -m dragon_quant sim-trade config show
.venv/bin/python -m dragon_quant sim-trade run --poll-seconds 60
```

| 阶段 | 观察与验收 |
|---|---|
| 开盘前 | 掘金终端保持登录且关联正确仿真账户，sidecar 能连接，券商资金与持仓正确 |
| 09:35 首周期 | 检查首根 5 分钟 K、策略 ID、候选池来源及开盘信号是否按预期处理 |
| 第一次委托 | 比较策略决策、委托方向、股票代码、股数、掘金委托 ID 及券商实际状态 |
| 第一次成交 | 比较实际成交数量、价格、手续费、本地成交记录与券商持仓 |
| 盘中 | 检查重复委托、部分成交、拒单、跳过、未知状态及策略与券商持仓差异 |
| 收盘 | 独立核对券商最终资金、持仓、委托和成交，核对本地三张表及汇总，确认 sidecar 退出 |

首次试交易需人工监控。当发现无法解释的委托或持仓差异时，应暂停自动交易并检查券商状态。当天避免并行手工运行 `buy` / `sell`，以及在同一数据目录执行 dry-run。

当天没有产生交易信号时，可验收行情调度、登录、查询和收盘退出，但下单与成交链路仍记为待验收。

## 8. 后续改进优先级

| 优先级 | 改进项 | 验收标准 |
|---|---|---|
| P0 | 券商成交驱动策略账户状态 | 拒单、未成交、部分成交及成交价差情况下，实际持仓、成本、资金和风控计算与券商状态一致 |
| P0 | 完整对账与差异门禁 | 已全部成交的股票仍参与对账，不能解释的差异阻止新增交易，收盘保留完整差异 |
| P1 | 决策时效及收盘交易边界 | 单次与常驻使用一致的发单门禁，迟到行情与最终 bar 不产生无效委托 |
| P1 | 委托恢复及最终汇总 | 未知委托可追溯，重启不会重复提交，收盘统计与最终委托和成交记录一致 |
| P1 | 真正的只读 dry-run | 预演前后信号账本、委托及成交数据保持一致 |

以上是审查建议，具体接口与数据迁移方案应在后续实现任务中确定。

## 9. 关联源码与设计文档

- [sim-trade 技术方案](../../docs/solutions/2026-12-23-sim-trade-jimeng-design.md)
- [交易模块契约](../../docs/agent/trading.md)
- [CLI 参数与分发](../../dragon_quant/cli.py)、[命令处理](../../dragon_quant/commands/sim_trade.py)
- [交易主循环与委托编排](../../dragon_quant/sim_trade/main.py)、[调度](../../dragon_quant/sim_trade/loop.py)
- [掘金客户端](../../dragon_quant/sim_trade/jimeng.py)、[gm SDK sidecar](../../dragon_quant/sim_trade/jimeng_sidecar.py)
- [策略回放](../../dragon_quant/review_account/live_trade/trader.py)、[影子账户](../../dragon_quant/review_account/live_trade/shadow.py)
- [候选池](../../dragon_quant/review_account/market.py)、[行情事件](../../dragon_quant/review_account/data.py)
- [委托与成交存储](../../dragon_quant/sim_trade/storage.py)、[数据库 schema](../../dragon_quant/infra/storage/schema.py)
- [单元测试](../../dragon_quant/tests/test_sim_trade.py)、[E2E 测试](../../dragon_quant/tests/e2e/test_sim_trade.py)

## 10. 实施闭环状态（2026-12-24 阶段 3 执行后追加）

本节仅追加对已核实修复的状态记录，不修改前述审查事实。

| 审查项 | 实施状态 | 核实证据 |
|---|---|---|
| 5.1 策略账本未由真实成交驱动 | 已闭环：新增 `sim_trade_ledger_positions`/`sim_trade_account_state`，账本只由 `sim_trade_fills`（`account_id + exec_id` 幂等）事务应用实际成交/佣金/数量/峰值/半仓腿；拒单/跳过/部分成交不产生虚假持仓；账户隔离与旧行迁移保留 | `test_sim_trade_live.py::test_ledger_partial_fill_reject_skip_restart_and_account_isolation`、`test_partial_half_leg_uses_actual_fill_and_no_duplicate_half`、`test_legacy_schema_migration_preserves_rows_and_scopes_accounts` |
| 5.2 对账抑制范围过宽 | 已闭环：仅 `accepted/partial` 剩余未成交量可解释在途差异，`filled` 不屏蔽差异；未解释差异、`unknown`、账户不符与旧库未归属未终态委托进入 `unresolved` 并阻断新买，已知归属保护性卖出继续 | `test_reconciliation_unexplained_blocks_buys_but_known_sell_allowed`、`test_unknown_order_blocks_duplicate_across_minutes`、`test_restart_recovery_pending_unknown_and_exact_id_only` |
| 5.3 交易时点与最终状态边界 | 已闭环：09:25 前置→09:30 后新鲜数据重验→窗口反复确认→每分钟独立卖出→14:57 禁市价单→15:00 最终刷新/重读统计；每次发单前重读时钟/窗口/报价/账户；启动恢复 pending 并保留 unknown 审计恢复 | `test_full_clock_progression_plan_revalidate_sell_minute_late_and_close`、`test_sell_runs_every_minute_even_when_prep_fails_and_no_candidates`、`test_minute_stop_between_5m_slots_uses_real_minute_bar_and_peak_ordering`、`test_late_rule_only_1455_and_no_market_order_after_1457_and_final_audit`、`test_sell_5min_rule_uses_5min_bars_and_late_rule_1455_window` |
| 5.4 dry-run 持久化副作用 | 已闭环：dry-run 使用隔离内存账户与只读缓存，不连券商/不需凭证/不发单，不写 `buy_sell_signals`/委托/成交/账本；未执行 auction/factor 时明确 degraded；用户策略冻结副作用显式拒绝 | `test_dry_run_isolated_no_credentials_no_writes_and_plans`、E2E `test_st2_once_dry_run_json_persists_signal_and_plans_open_buy`、`test_st3_once_dry_run_human_output` |
| 新增公共实时出口与恢复入口 | 已补：`buy/sell --live` 共享只读实时决策计划；`sim-trade recover` 精确券商 ID/人工确认未发单审计恢复，禁止模糊匹配 | `test_sell_live_and_buy_live_plan_readonly_and_legacy_rejection`、`test_restart_recovery_pending_unknown_and_exact_id_only`、E2E `test_st8_live_cli_rejects_legacy_and_never_writes_state` |
| 残差修复（2026-12-24 最终收口） | 已闭环：公开 `run_recover` 使用原始券商快照契约（不重复规范化），`--confirm-not-sent` 强制同日已验证只读快照/精确客户端 ID/潜在歧义阻断；分钟卖出价格规则改用当前 1 分钟 bar，5 分钟仅作确认/late 投影，延迟 14:55 可于 14:56 评估且参考价取当前分钟，14:55 特征仅消费一次，14:57–15:00 仅捕获持仓高点；券商原始字段严格校验/同 `exec_id` 内容冲突持久隔离/身份错误不写状态且跳过启动恢复与收盘标记；前置 worker 协作取消+有界 join，`--once` 前置失败/策略/流/候选失败进入 `incomplete` 非零；收盘 15:00–15:06 有界多次刷新并标记 `closed_unresolved` | `test_residual_public_recover_raw_contract_confirm_and_rejected_partial`、`test_residual_broker_raw_evidence_fail_closed_and_exec_conflicts`、`test_residual_identity_fail_skips_recovery_close_and_receipt_recheck`、`test_residual_sell_anchor_chronology_late_delay_replay_and_final_peaks`、`test_residual_crash_before_order_creation_does_not_consume_peak`、`test_residual_prep_cancel_summary_flow_and_candidate_failures`、`test_f5_final_refresh_partial_to_filled_and_unresolved_deadline` |
| 真实目标环境下单/成交 | 仍未验证：本次仅离线实现与隔离测试，未连接真实掘金终端/未发送真实委托；真实环境冒烟留待次日授权验收 | 无真实券商 I/O 执行记录 |

## 11. Main 终审与本机运行准备（2026-12-24）

- 独立审查发现 15 项问题，经两次定向返修处理，最后一轮 Pi 自审为 `SAFE_TO_MERGE`，未解决 BLOCKER 为 0；Bridge 交付契约校验通过（run `cb-20261224T132705Z-8f5b2b1b`）。
- 执行者最终全量隔离单元/集成测试 3688 passed、2 skipped、1611 subtests passed；全量 E2E 373 passed；harness self-check OK。
- Main 独立重复执行交易、CLI E2E、架构基线和存储连接定向测试，结果为 65 passed、1 skipped；`git diff --check` 通过。此前完整测试中的架构基线差异已修复；本机沙箱的回环监听权限造成的 S3 测试失败由执行者有权限的隔离全量验证覆盖。
- 已按现有本机模拟账户配置的标准 Docker 标签重新打包 sidecar，复用已安装的 gm SDK 3.0.194，禁网容器验证两个脚本 SHA256 与工作区完全一致，`hello` 返回 protocol 1、SDK 3.0.194，`shutdown` 正常。当前标签 `dq-gm-sidecar:gm-3.0.194` 指向 `sha256:a1e21bec3c9217c597ff00f56354024bf3ad3632d853e60ac1a8af9467a874d1`。旧镜像保留标签 `dq-gm-sidecar:gm-3.0.194-prelive-20261224`。
- 该镜像内实际 gm SDK `trade.order_volume` 的函数签名未提供 `cl_ord_id` 参数。因此 sidecar 提交前依据签名选择兼容调用，出现传输不确定结果时依靠本地审计与券商精确 ID 人工恢复，禁止自动重发。
- 本机配置字段校验通过，仍需保持 Windows 掘金终端登录并关联仿真账户。未连接券商发单、未验证真实 TDX 当日分钟行情或仿真撮合，因此首日仍作为目标环境验收执行。
- Main 最终修正 CLI 帮助中的旧 5 分钟调度描述及 `--live` / `recover` 用法，人工检查帮助输出，并复跑 `test_buy_sell.py`、`test_sim_trade.py`、`test_coverage_map.py` 三个 E2E 文件，36 passed。

## 12. 目标环境只读验证（2026-12-25）

- 10:49 以已安装 TDX provider 和当前 `LiveMarketData(read_only=True)` 调用真实行情，只读验证 `600519` 与 `000001`。两只股票均返回当日 09:31～10:49 共 79 根连续已完成 1 分钟 K，聚合为 15 根完整 5 分钟 K，验证了真实 TDX 滚动分钟数据在早盘的日期过滤、完成时点和聚合路径（仅两只样本）。
- 既有配置字段与新版 sidecar 镜像标签复核正常；在账户进程锁内尝试只读登录掘金仿真，返回 `login_failed`。进一步 3 秒 TCP 探针到已配置的终端 `HOST:PORT` 超时，无法确认券商实时资金、持仓、委托、成交响应与实际撮合。待 Windows 掘金终端和网络恢复后继续券商验收。
- 本次目标环境验证未发送任何委托，未改交易数据库。账户配置和凭证未在报告中披露。

### 掘金终端重试结果（2026-12-25）

配置终端 TCP 已恢复可达，使用新版 sidecar 只读登录成功（gm SDK 3.0.194）。券商资金账户 ID 与本机配置一致，`nav`、`available`、`cum_inout` 字段均存在，净值与可用资金均为 100000 元；持仓、委托、成交回报查询均成功，三类记录均为空。目标环境登录与查询验收通过；实际委托状态和成交回报的非空真实数据、撮合验收仍待首次模拟交易。本次未发送委托或修改交易数据库。
