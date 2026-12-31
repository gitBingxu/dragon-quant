# sim-trade 终端实时监控与候选池诊断（2026-12-28）

## 关键结果（KR）

- **KR1 CLI 可见性**：普通 human TTY 的 `sim-trade start` 在启动阶段立即 flush 一条准确的握手等待进度；仅在原 `start_run` 成功且 `running/ready` 且账户/`run_id`/交易日可用时进入只读监控，已有匹配就绪运行走同一观察入口。失败/不一致/超时/未就绪的既有处理与退出码保持不变。`--detach`（human TTY）、non-TTY 默认与 `--json` 保持一次性启动语义（`--detach --json` 合法）；非跟踪人类输出追加一条 `logs --follow` 提示，JSON 不追加任何输出。就绪后立即展示有效策略、账户就绪、盘前检查（竞价/因子开关）、运行摘要、Ctrl+C 仅退出监控提示与重连命令。
- **KR2 只读重连与安全退出**：复用 `logs --follow`（human）作为已有运行的重连入口并提供中文输出；`start` 自动跟随严格锁定握手返回的 `account_id/run_id/trade_date`，不串账户、不自动跟随新 run。复用 `observability.follow_events` 的安全读取、轮转、partial、终态语义，不新增 tail；监控只读 `status_account` 与事件日志，不触券商/provider/交易锁控制/发单/停止 worker。Ctrl+C 仅退出观察（130）；正常完成、停止、失败、陈旧/进程失联、换 run、日志读取失败与状态读取失败分别明确展示；`logs --json`（含 NDJSON）与非 follow 查询/过滤语义不变（JSON --follow Ctrl+C 仅 130 退出且不写非 JSON stdout，错误文案保持既有契约），human follow 有显式过滤时逐条展示匹配事件，未知事件按原信息兜底；心跳/轮询回调发现输出已关闭时立即终止只读跟随，初始回放 emit 异常不泄漏已打开 fd。
- **KR3 中文实时反馈**：每分钟以一条核心摘要展示循环轮次、耗时、真实 `status.health` 的委托/已应用成交/在途/持仓（缺失显示未知）、买卖结论、行情、对账、健康、账户与下一次预定检查/午休等待；区分决策（意图）、发送委托、券商回执与 `fill.applied`（已应用成交/账本入账），警告/异常/过滤不被静默。旧运行无新事件时仍可基于真实旧事件与 `status.business` 显示（如 `pool_empty=候选池为空`），深层原因缺证据显示未知。45s 无新输出按只读 status 给出等待/健康反馈；疑似卡死/陈旧明确警告，不伪造心跳成功。状态读取限频（默认 1s TTL），事件路径不每 0.1s 重扫完整状态日志，历史复播的 `cycle.end` 也不逐条强制重读；心跳不阻塞终态退出。`strategy.no_signal`/`strategy.blocked` 等 `cycle.end` 后置事件仍按事件周期去重展示中文原因（`lunch_break` 等常见 phase/idle/no-signal code 有中文翻译，缺失评估数不写“评估 未知 只”）。`status` 快照必须匹配本轮绑定 account/run/交易日，不匹配则不投射并提示切换/结束；历史事件按其自身证据展示，当前累计/持仓明确标“当前（最新，非本周期）”，仅当 `progress.cycle`/交易时间确认匹配事件周期时才用作该周期结论。
- **KR4 今日根因可见**：在实际买入决策消费的 `collect_candidates_ex` 同一 `snap` 与最终 `pool` 上生成限长 `ctx["candidate_diagnostic"]`，主循环仅在真实 context 计算后发送只读旁路事件 `candidate.pool_diagnostic`（并在 `tick` JSON 增可选字段）；携带复盘快照日期/来源（`pool_source`）、复盘原始候选数、实际有效候选数、实际市场状态/评分与仓位预算（若存在；优先实际执行预算 `review.position_budget.limit_pct`，报告 `unknown` 不用其他猜测覆盖，报告缺失回退情绪仓位时以 `budget_source=sentiment_estimate` 标注来源）、固定排除原因计数（`not_mainline`/`market_budget_zero`/`illiquid`/`grade_no_position` 等及 `other`）与 `fallback_reason`。不新增网络/读库，不改变候选、风控、消息、时序或源码选择；缺失/旧版/关闭过滤/review disabled/缺失或损坏明示不可用，绝不因空池推断市场冰点。诊断构造异常不影响交易。
- **KR5 验证**：新增 monitor/诊断定向测试并保持既有 sim-trade/候选池/observability/lifecycle/JSON golden 通过；使用项目隔离数据目录，不触真实库/凭据/网络。

## 设计

选择既有观察者模式：后台受管 worker 生命周期独立，事件日志增量脱敏，CLI 只读 monitor 消费 JSONL follow + lifecycle status。相对直接 tail 旧文本，保留结构化角色/诊断与旧日志兼容；相对把交易循环搬回前台，终端关闭/监控退出不影响后台交易。

```mermaid
flowchart LR
    A[交易 Agent] --> B[结构化事件日志]
    A --> S[只读生命周期与健康状态]
    B --> C[只读终端监控]
    S --> C
    C --> D[实时中文输出]
```

```mermaid
flowchart TD
    M[market.collect_candidates_ex 实际 snap + pool] --> D[candidate_diagnostic 限长诊断]
    D --> E[main 循环真实 context 后旁路事件]
    E --> L[events.jsonl 白名单/脱敏]
    L --> V[monitor 中文投影 + 周期摘要]
    S2[status_account 只读/限频] --> V
```

### 兼容与边界

- 事件/JSON 只增可选字段与事件；不改 `start --json`、`logs --json`、非 follow `logs`、过滤精确语义与既有 golden。
- 监控独立只读，不调用 `stop`/交易锁控制/发单/券商；Ctrl+C 退出码 130，读取失败区分路径/安全（2）与一般 I/O（1）。
- `reason_counts` 为固定受控 keys + `other`，事件 writer 丢弃未知 key/字段；不写完整快照、raw、账户明文或 token；诊断值缺失以缺键/null 表达，不填假 0。
- 新增 CLI flag 仅 `sim-trade start --detach`（additive，不改 parser node/顶级命令）。

## 验证

- 定向单元/集成：`test_sim_trade_monitor.py`、`test_candidate_pool_diagnostic.py` 与既有 `test_sim_trade*.py`（171 passed）；候选池定向 `test_verdicts/test_priority/test_auction_pool/test_p2_integration/test_live_trade`（153 passed）；`test_two_core_remediation.py -k "not test_account_page_binds_response_to_run_and_splits_aux_failures"`（54 passed, 1 deselected；该前端断言为基线既有失败，本包未触 `web_ui`）。
- E2E：`dragon_quant/tests/e2e/test_sim_trade.py`（11 passed，含 help/`--detach`/dry-run/golden 兼容）。
- 安全/架构：`e2e/harness/runner.py --self-check`（SELF-CHECK OK）、`test_harness_safety.py` + `test_architecture_rules.py`（71 passed）、`test_architecture_rules.py` + `test_cli.py`（95 passed）。
