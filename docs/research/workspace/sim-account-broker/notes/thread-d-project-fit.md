---
task_id: d
role: Project Fit Analyst
objective: 把候选方案映射到 dragon-quant 现有 live_trade/信号账本结构与运行环境
status: complete
confidence: high (仓库事实) / medium (方案推断)
sources_found: 3 (仓库文档/代码)
acceptance_met: yes
---

## Sources
[P1] docs/agent/trading.md — review-account 与 buy/sell 契约（项目文档）
[P2] dragon_quant/review_account/live_trade/{trader.py,shadow.py,storage.py,service.py} — 代码
[P3] docs/agent/architecture.md — 模块导航（未细读，按需）

## Findings (facts only)
- `buy`/`sell` 当前是"实盘辅助信号记账"：`LiveTrader` 回放当日事件流、复用 `SignalEngine`，把 buys/sells 写入 `buy_sell_signals`（SQLite）；没有任何外部券商调用。[P1][P2]
- 影子状态（`shadow.py`）从 `buy_sell_signals` 重建 notional 账户：`equity = initial_cash + Σ已实现盈亏 − Σ剩余成本 + Σ剩余qty×mark`；"现金不是真实约束"，buy-all 敞口可超 100%。[P2 shadow.py 文档串]
- 买卖/成交规则与回测共用：`evaluate_buy`/`evaluate_sell`/`fill_price`/`fee`（`strategy/execution.py`），佣金 0.03% 最低 5 元、印花税 0.05%、滑点 0.2%。[P1]
- 项目 `pyproject.toml`: requires-python >=3.10；本机 `.venv` Python 3.14.8；开发机为 darwin-arm64。
- 运行时数据源：TDX（`tmdx`）提供日 K/5 分钟 K，无雪球/Cookie 依赖。[P1]

## Analysis
- 需要新增"执行适配层"（Ports & Adapters）：`BrokerPort`（query_account / query_positions / place_order / cancel_order / query_orders / callbacks）+ 每方案一个 Adapter；策略与信号层不改。
- 外部 SDK 不能装进主 venv（Python 3.14 + 非 Windows 约束）→ 用独立 sidecar 进程/容器（Python 3.10 给 gmtrade；Windows 主机或容器跑 xtquant 需要 Windows，不能容器化 Windows？需 Windows VM/主机）。
- 当前 notional 仓位口径要切换为真实账户现金约束（或明确"固定初始资金 + 按信号下单，超限拒单/裁剪"）；需要幂等键（signal id + side + trade_date）与 `broker_orders` 映射表、持仓/成交对账任务。
- 模拟盘不可能 100% 按项目 `fill_price` 成交（限价排队、涨跌停、QMT 模拟不支持市价单）→ 项目侧要以"券商回报"为准更新 entry/exit 价与 qty，而不是假定成交。
- 建议测试用 FakeBrokerAdapter 复用现有 `simulator` 验证；真实接入先生成 dry-run/只读对账，再放开下单。

## Gaps
- 未读 `signal_engine.py` 全部细节（是否有 pending 单状态可复用为委托状态机）；落地前需精读。
