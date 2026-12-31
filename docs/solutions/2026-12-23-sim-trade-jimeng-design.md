# 自动模拟交易（sim-trade）接入掘金仿真 — 技术方案

状态：已实现（2026-12-24）· 日期：2026-12-23 · 作者：main
相关：`docs/research/2026-12-23-sim-account-broker-research.md`、`docs/agent/trading.md`

> **历史方案说明（superseded，2026-12-31）**：本文保留 2026-12-23 的方案与调研记录。文中 Docker sidecar 构建/运行和 `docker/jimeng-sidecar/Dockerfile`、`scripts/setup_jimeng_sidecar.sh` 已随 Docker 部署路径退役（相关文件已删除），不再可作为当前操作指引；当前部署请遵循 [sim-trade sidecar 部署指南](../guides/sim-trade-setup.md)（Windows 原生自动安装 / macOS SSH，显式自定义 `sidecar_cmd` 仍受支持）。

> **实现落地说明（2026-12-24，以本节为准）**：
> - 掘金接入最终采用 **gm SDK 3.0.194 sidecar + Windows 掘金终端 `HOST:7001`**（`gmtrade 3.0.6` 与当前终端不兼容：login 成功但 `get_cash` 报 1013；旧云地址 `api.myquant.cn:9000` 报 1001 不可用；gm 3.0.194 只读查询已实测正常）。文档后续 §4.3 的 JSON Lines 协议、`BrokerPort` 方法名不变，SDK 实现以 `dragon_quant/sim_trade/jimeng_sidecar.py` 为准（主线程 `gm.api.basic.run(strategy_id, filename=gm_strategy_stub, mode=MODE_LIVE, token, serv_addr)` + 后台线程 RPC；`order_volume` 市价单；`get_cash/get_position` 走 `gm.api.query`）。
> - CLI 最终形态：`sim-trade {run,config}`；`config set` 字段为 `account_id/token/strategy_id/endpoint/sidecar_cmd`（局部更新、token 隐藏输入/`--token-stdin`、文件 0600、show 掩码）；`run` 支持 `--once/--dry-run/--poll-seconds/--config/--workspace/--strategy/--json/--account-id/--token/--strategy-id/--endpoint/--sidecar-cmd`。
> - 实现新增：`sim_trade/config.py`（配置）、`loop.py`（相位/最新 bar）、`jimeng_sidecar.py`（gm 桥）+ `gm_strategy_stub.py`、`docker/jimeng-sidecar/Dockerfile`、`scripts/setup_jimeng_sidecar.sh`、`infra/storage/lock.py`；`sim_trade_orders/sim_trade_fills` 两表；`review_account.live_trade.run_cycle`。
> - 补充规则：首根 5 分钟 K（09:35）完成后 6 分钟内首周期补发 09:30 开盘阶段已成交信号（`_open_phase_decisions`）；循环仅处理距当前 ≤4 分钟的刚完成 bar；`initial_cash` 默认取券商 `cum_inout`（显式 config 优先）；E2E 因 procguard 禁子进程，真实 sidecar 子进程由单测 fake sidecar 覆盖，E2E 覆盖 config/dry-run/时间闸门/缺配置。
> - 验收：单测 + E2E 全量通过；coverage-map 84 节点 / 22 顶层命令。

## 1. 目标与边界（KR）

| KR | 目标 | 验收 |
|---|---|---|
| KR1 | 新增顶层 CLI 命令 `sim-trade`，开启**自动化模拟交易**：实时盯盘（5 分钟 K 事件驱动）→ 自动评估 → 自动向**掘金量化仿真账户**下单 → 跟踪委托/成交 → 对账 | `python -m dragon_quant sim-trade` 可常驻盯盘至收盘；`--once` 可单周期冒烟；`--dry-run` 不连券商 |
| KR2 | 在项目内接入掘金量化模拟交易（`gmtrade` 官方在线仿真，无需掘金终端） | 通过独立 sidecar 进程调用 `gmtrade`；主包不新增依赖；本机 macOS/Python 3.14 可经 Docker 运行 |
| KR3 | 不破坏既有契约 | `buy`/`sell` 输出、`buy_sell_signals` 语义、E2E golden 全部不变；新增表/命令的契约文档与覆盖映射同步 |

**非目标（v1 不做）**：
- 不接实盘、不接其他券商/平台（`BrokerPort` 留扩展点）；不接 `gm` 终端模式。
- 不改策略规则、仓位公式、费用/滑点口径；不改回测、`buy`/`sell` 行为。
- 不自动换仓/自动重试/自动补单/自动撤单；不做 Web UI；不做跨交易日无人值守（单交易日会话，收盘自动退出）。
- 不提供 tick 级盯盘（策略原生口径是 5 分钟 K；"实时"= 每根 5 分钟 K 完成后自动评估与下单）。

## 2. 现状证据与关键决策

### 2.1 仓库事实（已读源码/文档）

- `buy`/`sell` 是**纯信号记账**：`LiveTrader._run_buy/_run_sell` 回放当日事件流，复用 `SignalEngine`（`evaluate_buy`/`evaluate_sell`/`fill_price`/`fee`），写 `buy_sell_signals`；不接券商。
- `SignalEngine` 的时序（`review_account/data.py::_intraday_events` + `signal_engine.py::step`）：
  - 决策事件在**每根 5 分钟 K 收盘时点**（`09:35, 09:40, …, 15:00`）：卖出评估 → 买入评估；产生 `pending` 委托（`result["pending"]`）。
  - `pending` 在**下一事件**成交，成交价为**下一根 K 的开盘价**（即决策时点的价格）；`fill_timestamp` 为下一根 K 的 fill 事件时点（+1ms）。
  - 因此：**决策**在 bar T 收盘出现，**账本成交**要到下一个 5 分钟周期才落库（价格仍用 T 时点的下一根开盘价，与实时下单成交价近似）。
  - `sold_today`：同一 bar 出现卖出决策时，下一事件先成交卖出并置 `sold_today=True`，同一 bar 的买入 pending 会被丢弃（`buy_pending_expired`）。
- `buy`/`sell` 返回的 `buys`/`sells` 是**成交**结果（不是决策）；`sells` 含 `partial/qty`；`details` 里有 `buy_pending_unfilled` 但无卖出 pending 信息 → **现有输出不足以在决策时点实时发单**，需要一个新"cycle"入口。
- `MarketData.intraday()` 对当日每次调用重新拉取 5 分钟 K（不缓存当日），`validate_bars(until)` 要求截至最新已完成 bar 的**连续完整 bar**；TDX 数据迟到会抛 `DataCoverageError`（可重试）。
- 运行环境：macOS arm64；开发 `.venv` 为 **Python 3.14.8**；`pyproject` 要求 `>=3.10`。
- 项目约束：`-h`/import 惰性（B1）；`app.py` 是唯一 Composition Root，feature 不 import `app`；E2E 沙箱隔离网络/凭证/真实数据；`coverage-map.json` 当前 **78 parser 节点 / 21 顶层命令**；golden 仅在批准行为变更时更新。
- 项目已有进程锁实现：`research/experiments.py::process_lock`（fcntl/msvcrt）。

### 2.2 掘金侧事实（官方文档 + 本机可逆探针，2026-12-23）

- 掘金仿真（`gmtrade`）：`set_token` / `set_endpoint("api.myquant.cn:9000")` / `account(account_id=...)` / `login()`；`get_cash`、`get_positions`、`get_orders`、`get_unfinished_orders`、`get_execution_reports`、`order_volume(symbol, volume, side, order_type, position_effect, price=0, order_duration=0, order_qualifier=0, account=None)`、`order_cancel`、`order_cancel_all`、`order_close_all`；**仿真不需要掘金终端，直接线上仿真**；`order_*` 同步返回。
- 掘金仿真支持股票账户（沪深两市股票/基金）；市价单 `OrderType_Market` 按对手盘逐档撮合；限价单需价格有效。
- 返回对象是 **protobuf Message**（`gmtrade.api.Order/ExecRpt/Account`、`gmtrade.api.callback.Cash/Position`），字段可枚举（`DESCRIPTOR.fields`）；`ExecRpt.exec_type=15` 为成交。
- **平台限制**：`gmtrade` 最新 3.0.6（2023-10），wheel 仅 cp36–cp310（Windows / manylinux x86_64），**无 macOS wheel**；`Order`/`ExecRpt` 等 API 与文档一致。
- **本机探针（可逆，2026-12-23）**：`docker run --rm --platform linux/amd64 python:3.10-slim` → `pip install gmtrade==3.0.6` 成功；`from gmtrade import api` 成功；上述函数与枚举全部存在。本机已装 Docker 29.4 / OrbStack（linux/aarch64 守护进程，`--platform linux/amd64` 可跑）。
- **结论**：采用 `gmtrade`（在线仿真、无终端）+ **独立 sidecar**（Python 3.10 容器/解释器）+ JSON-lines stdio 协议；主包零新依赖。

### 2.3 关键取舍

| 选择 | 采用 | 放弃的替代 | 理由 |
|---|---|---|---|
| 掘金接入方式 | `gmtrade` 在线仿真 | `gm` SDK + 掘金终端；手写 gRPC | 不要 Windows 终端/策略 ID；官方仿真 API 完整；已有可逆探针 |
| 进程形态 | sidecar（独立进程，stdio JSONL） | 直接装进主 venv | 主 venv py3.14/macOS 与 gmtrade 不兼容；隔离 token/依赖/崩溃 |
| 决策时点 | 新 `run_cycle` 暴露 bar 决策（pending） | 复用 `buy`/`sell` 的成交输出 | 成交输出晚一根 bar（5 分钟），不是实时；卖出 pending 不可见 |
| 账本角色 | `buy_sell_signals` 仍是策略账本；券商成交独立记 `sim_trade_*` | 用券商回报改写 `buy_sell_signals` | 不改既有回测/信号契约；对账显式暴露差异 |
| 下单类型 | 市价单（`OrderType_Market`） | 限价单 | 贴近策略"下一可执行事件成交"语义；限价可能挂单不成交；QMT 模拟才强制限价 |
| 委托数量 | 决策时参考价 `bar_close` 按策略口径计算 | 按券商可用资金裁剪 | 不改策略仓位口径；不足时跳过并记录 `skipped_insufficient_cash`（提示调 `max_position_pct`/`initial_cash`） |
| 调度节拍 | 5 分钟 K 收盘触发（每根一次）+ 每 tick 只刷新券商状态 | 秒级重跑全量评估 | 策略原生口径；避免重复拉 TDX 全量 5 分钟 K |

## 3. 方案总览

```mermaid
flowchart LR
  subgraph CLI["CLI / Commands"]
    P["cli.py: sim-trade parser"] --> H["commands/sim_trade.py<br/>handle(args, services)"]
  end
  subgraph ST["dragon_quant/sim_trade（新 feature）"]
    M["main.py<br/>run_sim_trade / run_once"] --> L["loop.py<br/>bar 调度 / 重试 / 退出"]
    L --> R["review_account.live_trade<br/>run_cycle（新增）"]
    L --> BR["broker.py<br/>BrokerPort + JSONL 客户端"]
    BR --> JS
    L --> S["storage.py<br/>sim_trade_orders / sim_trade_fills"]
    S --> DB[("dragon.db")]
  end
  subgraph Live["review_account/live_trade（扩展，不改 buy/sell）"]
    R --> TR["LiveTrader.cycle + SignalEngine<br/>（同一 evaluate/fill/fee）"]
    TR --> SIG[("buy_sell_signals（既有账本）")]
  end
  JS["jimeng_sidecar.py（独立脚本）<br/>gmtrade 官方 SDK"] -->|"JSON Lines over stdin/stdout"| API["掘金仿真 API<br/>api.myquant.cn:9000"]
  L -->|"services.providers (TDX)"| TDX["MarketData / 5min K"]
```

### 3.1 放置与依赖

- 新增 `dragon_quant/sim_trade/`（feature 包）：`__init__.py` 惰性门面，`main.py`（用例）、`loop.py`（调度）、`broker.py`（Port/模型/错误）、`jimeng.py`（sidecar 客户端适配）、`storage.py`、`locks.py` 或复用 `infra.storage.lock`。
- 新增 `dragon_quant/sim_trade/jimeng_sidecar.py`：**独立可执行脚本**（仅 stdlib + `gmtrade`，不 import `dragon_quant`，可被 Docker 直接运行）。
- 扩展 `dragon_quant/review_account/live_trade/`：`trader.py` + `service.py` + `main.py` 增加 `cycle` / `run_cycle`；`strategy/execution.py` 抽取一个共享 `planned_buy_quantity`（`_fill_buy` 改用它，行为不变）。
- 修改 `cli.py`、`commands/__init__.py`（`COMMANDS["sim-trade"]`）、`infra/storage/schema.py`（新表）、`infra/storage/lock.py`（新共享锁；`research/experiments.py` 保留兼容 re-export）。
- 新增 `docker/jimeng-sidecar/Dockerfile`（`python:3.10-slim` + `pip install gmtrade==3.0.6` + 拷贝 sidecar 脚本），`scripts/setup_jimeng_sidecar.sh`（可选：一条命令 build + 打印 `--sidecar-cmd`）。
- 依赖方向：`commands → sim_trade → review_account.live_trade / infra.storage / infra.clock`；`sim_trade` **不 import `app`**、不直接 import provider（用 `services.providers`）；`jimeng_sidecar.py` 零项目依赖；主包 `pyproject` **不新增依赖**。

## 4. 接口与行为契约

### 4.1 CLI：`dragon-quant sim-trade {run,config}`

```
python -m dragon_quant sim-trade run [options]
python -m dragon_quant sim-trade config {set,show,clear} [options]
```

（`sim-trade` 为带 action 的命令组；bare `sim-trade` 按项目惯例（`workspace`/`factor` 同款）：不执行、打印用法并 exit 2；`-h` 打印子命令帮助。）

**`sim-trade run` 参数**：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--account-id ID` | env `DQ_JIMENG_ACCOUNT_ID` → 配置文件 | 掘金仿真股票账户 ID；读写（非 dry-run）必填 |
| `--token TOKEN` | env `DQ_JIMENG_TOKEN` → 配置文件 | 掘金仿真 token；推荐 `config set` 存 0600 文件或 env；不打印、不写日志/DB |
| `--endpoint HOST:PORT` | env `DQ_JIMENG_ENDPOINT` → 配置文件 → `api.myquant.cn:9000` | 仿真服务地址 |
| `--sidecar-cmd CMD` | env `DQ_JIMENG_SIDECAR_CMD` → 配置文件 → `<当前python> <jimeng_sidecar.py>` | 启动 sidecar 的命令，`shlex.split` 后 `Popen`（`shell=False`）；macOS Docker 示例见 §4.3 |
| `--dry-run` | off | 不连券商、不发单、不需要凭证/sidecar；仍运行策略并写 `buy_sell_signals`（与 buy/sell 一致），输出"本应发送"的委托 |
| `--once` | off | 只执行一个周期（立即评估当前时点 + 发单 + 刷新回报）后退出；用于冒烟/外部调度/E2E |
| `--poll-seconds N` | `60` | 盯盘心跳间隔（秒，≥5，默认 60=分时级别）；每个 tick 刷新券商账户/委托/成交 + 1 分钟行情盯盘；**策略决策与发单仍按 5 分钟 K 完成触发**（不改策略口径） |
| `--config FILE` | — | 同 buy/sell：`StrategyConfig` 参数 JSON（含 `initial_cash`/`max_position_pct` 等） |
| `--workspace PATH` / `--strategy ID` | — | 同 buy：策略选择与归属 |
| `--json` | off | `--once` 输出单 JSON 对象；循环模式每周期一行 JSON（NDJSON）+ 最后一行 `{"type":"summary",...}` |

**模拟账户配置（落项目数据目录，不进仓库）**：

- 文件：`<DQ_DATA_DIR>/secrets/sim_trade.json`（POSIX **0600**，与 `assets_sync.json` 同一 secrets 约定；导入/`-h` 不创建目录/文件，仅 `config set` 首次写入时懒创建 `secrets/`）。
- 内容（v1 单账户；JSON 对象）：`{"account_id":"...","token":"...","endpoint":"api.myquant.cn:9000","sidecar_cmd":"可选"}`。
- **优先级**：CLI 显式 flag > 环境变量 `DQ_JIMENG_*` > 配置文件 > 默认值（`endpoint=api.myquant.cn:9000`、sidecar 默认 current python + sidecar 脚本）。
- **权限**：加载时校验 POSIX 0600（过宽报错提示 `chmod 600`）；写入原子 + `os.chmod(0o600)`；token 绝不回显完整值（`config show` 只显示掩码/末 4 位与 `token_set`）、不写日志/DB/错误信息。
- **`sim-trade config set`**：`[--account-id ID] [--token TOKEN | --token-stdin] [--endpoint HOST:PORT] [--sidecar-cmd CMD] [--json]`；只覆盖传入字段（局部更新，保留其余）；未传 `--token` 且 stdin 为 TTY 时用 `getpass` 隐藏输入（非 TTY 必须 `--token`/`--token-stdin`）；写入后输出文件路径与掩码摘要（不打印完整 token）。
- **`sim-trade config show [--json]`**：显示 `account_id`、`endpoint`、`token_set`+掩码 tail、`sidecar_cmd`、生效来源（file/env/flag）、配置文件路径；不连接券商。
- **`sim-trade config clear [--json]`**：删除配置文件（不存在也返回 ok=true），不删除 `buy_sell_signals` / `sim_trade_*` 数据。

**其它约定**：

- 固定 `source="v2"`（不提供 `--source`）。
- 启动前校验：非交易日 / 已收盘（≥15:06）→ 中文错误 + exit 1（与 buy/sell 文案一致）；开盘前/午休启动 → 等待至下一可交易时点（循环模式）；`--once` 沿用 buy/sell 的时间闸门（09:30 前、午休、收盘后报错）。
- 循环结束：处理完 15:00 最后一个 bar 的 cycle + 最终券商刷新后 exit 0；Ctrl-C/SIGTERM 清理 sidecar 后 exit 0（打印 summary）。
- 单实例：同一 `$DQ_DATA_DIR` 下按 `account_id` 取进程锁 `locks/sim_trade_<account_id>.lock`，冲突 → 明确报错 exit 1；`--dry-run` 不取锁/不连券商（仍写账本，文档提示勿与真实 run 并行）。

### 4.2 新增 live_trade 公共入口：`run_cycle`

`review_account/live_trade/trader.py::LiveTrader.cycle(trade_date, as_of=None)` + `service.py::run_cycle(...)` + `main.py` 重导出（签名/装配方式同 `run_buy`）。

- 一次回放同时评估卖出与买入（`SignalEngine(..., evaluate_sells=True)`），与 `TradingEngine` 事件顺序一致（卖出评估在买入之前，`sold_today` 门禁生效）。
- 持久化与 `_run_buy`/`_run_sell` 完全同构：`buys → insert_signal`；`sells → half_close_signal/close_signal`；`update_signal_peaks`；只增加 `run_cycle`，不改 `run_buy`/`run_sell` 输出与落库。
- 返回 dict（新增稳定契约）：
  ```
  { ok, mode:"cycle", trade_date, as_of, bar_ts,
    decisions: [ { code, name, side:"BUY"|"SELL", leg:"buy"|"half_sell"|"sell",
                   decision_ts, bar_ts, reason_code, reason_text,
                   ref_price, qty, position_pct, exit_fraction, strategy_id } ],
    buys: [...], sells: [...], held: [...], details: [...],
    sentiment_pct, data_quality, degraded, suspended_codes, unavailable_codes,
    fired_gate, buy_eval_skipped, ranking_mode, pool_source, fallback_reason,
    pool_empty, prep_snapshot_date, auction_rows, priority_degraded, reason_text }
  ```
- **`decisions` 只包含最新已完成 bar（`bar_ts`）决策事件新产生的 `pending` 订单**：
  - BUY：`qty = planned_buy_quantity(cfg, ref_price, position_pct)`（与 `_fill_buy` 同公式；`ref_price = 决策 bar 的 bar_close`）；`leg="buy"`。
  - SELL：`qty = sell_quantity(position, reason_code, cfg, exit_fraction)`（与 `apply_sell_fill` 同函数）；`exit_fraction ∈ (0,1)` → `leg="half_sell"`，否则 `"sell"`；`ref_price = bar_close`。
  - 早于最新 bar 的历史 pending 在本周期若成交，只进账本（`buys`/`sells`，`persisted` 语义同 buy/sell），**不进 `decisions`**（盘中晚启动不补单）。
- 时间闸门/数据分级与 `_run` 相同（复用同一窗口解析与 `_usable` 逻辑）；`forced` 概念不暴露（循环只在交易时段运行）。
- 复用共享公式：在 `strategy/execution.py` 增加 `planned_buy_quantity(cfg, price, position_pct)`；`SignalEngine._fill_buy` 改调它（结果逐位不变，现有单测覆盖）。

### 4.3 BrokerPort 与 sidecar 协议

**BrokerPort（`sim_trade/broker.py`，Protocol + 值对象）**：

```python
class BrokerPort(Protocol):
    def hello(self) -> dict: ...
    def login(self) -> None: ...                          # 凭证由适配器构造时注入，不进日志
    def get_cash(self) -> dict: ...                       # {available, nav, frozen, ...}
    def get_positions(self) -> list[dict]: ...            # [{symbol, volume, available, vwap, ...}]
    def get_orders(self) -> list[dict]: ...
    def get_execution_reports(self) -> list[dict]: ...
    def order_volume(self, *, symbol, volume, side, order_type="market",
                     position_effect="open", price=0.0) -> dict: ...
    def close(self) -> None: ...
```
- 错误类型：`BrokerError(code, message, detail)`，`code ∈ {sdk_missing, auth_failed, not_logged_in, broker_error, bad_response, timeout, sidecar_exit}`；中文映射在 `sim_trade/main.py`。
- **符号映射**（项目 6 位 → 掘金）：`6xxxxx/688xxx → SHSE.<code>`；`0xxxxx/3xxxxx → SZSE.<code>`；其他（北交所等）→ 本地 `skipped`（`unsupported_symbol`）。
- **sidecar 协议（JSON Lines，UTF-8，单请求串行）**：
  - 请求 `{"id": 1, "method": "login", "params": {...}}`；响应 `{"id":1,"ok":true,"result":{...}}` 或 `{"id":1,"ok":false,"error":{"code":"...","message":"..."}}`。
  - 方法：`hello`（返回 `{protocol:1, gmtrade_version, python}`）、`login {token, account_id, endpoint}`、`get_cash`、`get_positions`、`get_orders`、`get_execution_reports`、`order_volume {symbol, volume, side, order_type, position_effect, price}`、`shutdown`。
  - sidecar 侧：`from gmtrade.api import *` 仅在启动后延迟导入；protobuf 消息用 `MessageToDict(..., preserving_proto_field_name=True)` 或逐字段 getattr 序列化（datetime → `"%Y-%m-%d %H:%M:%S"`）；日志只写 stderr（前缀 `[jimeng-sidecar]`），**不打印 token**；stdin EOF → 退出。
  - 主进程侧：`Popen(shlex.split(cmd), stdin/stdout=PIPE, stderr=PIPE, text=True, bufsize=1)`；后台线程 drain stderr 保留尾部；单请求超时（默认 20s，`hello`/`login` 30s）；超时/退出 → `BrokerError`（含 stderr 尾部）；`close()` 先发 `shutdown`，再 terminate/kill。**不自动重试下单**。
  - 失败语义：`sdk_missing`（sidecar 未装 gmtrade）→ 中文提示安装/Docker 命令；`auth_failed` → 提示检查 token/account_id；sidecar 崩溃 → 退出循环（exit 1），不自动重启（避免重复下单风险）。

### 4.4 5 分钟 bar 循环与状态机

```mermaid
sequenceDiagram
  participant L as loop.py
  participant C as run_cycle (live_trade)
  participant B as JimengBroker (sidecar)
  participant D as dragon.db
  L->>B: login + get_cash/get_positions（启动一次）
  loop 每 poll-seconds tick
    L->>B: get_orders / get_execution_reports（刷新在途委托/成交）
    L->>D: 更新 sim_trade_orders / sim_trade_fills
    alt 出现新的已完成 5min bar（bar_ts > last_bar_ts）且未处理
      L->>C: run_cycle(today, as_of=now)
      C-->>L: buys/sells（账本成交）+ decisions（当前 bar 新决策）
      L->>D: 落账本（run_cycle 内部）+ 为每个 decision 预落 sim_trade_orders(pending)
      L->>B: order_volume(market)（先 SELL 决策；按资金/持仓预检）
      B-->>L: Order 对象 → 更新 cl_ord_id/status/reject_reason
    end
    L->>L: 若已处理 15:00 bar → 最终刷新 → exit 0
  end
```

**调度规则**：
- bar 边界来自 `review_account.market.bar_times(day)`（48 根：`09:35…11:30`、`13:05…15:00`）。`bar_ts` = 最后一个 `<= now` 的 bar 时间戳。
- **分时级盯盘心跳（`--poll-seconds` 默认 60s）**：每个 tick 先刷新券商账户/持仓/委托/成交（对账用），并用 TDX 的 1 分钟 K/实时行情（`get_minute_kline`/`get_quote`）刷新持仓与最近一轮候选的最新价/浮盈展示（仅展示与告警，**不参与买卖决策**）；再检查是否出现新完成的 5 分钟 bar。
- **决策口径不变**：买卖评估与发单仍只在 5 分钟 K 完成（`bar_ts` 前进）时触发；`分时K` 不用于信号/成交规则（否则与回测口径不一致）。
- 新 bar：调用 `run_cycle(day, as_of=now HH:MM)`；若抛 `DataCoverageError`（TDX 5 分钟 K 未齐）→ 记警告，保留 `last_bar_ts` 不变，下一 tick 重试（直到下一 bar 到来；下一 bar 的首个成功 cycle 会把遗漏 bar 的成交补进账本，但更早 bar 的 decisions 不再补单，输出 `stale_fills` 计数）。
- 成功后 `last_bar_ts = result["bar_ts"]`，处理 `decisions`（见 4.5）。
- 09:35 前启动：等待；午休：等待；≥15:06 启动：错误退出。15:00 bar 的 cycle 只可能产生账本成交（`phase=="close"` 不产生新买卖决策）；处理完并刷新一次后退出。
- **同一 bar 同时出现 SELL 与 BUY 决策**：只发送 SELL 订单；BUY 决策写 `sim_trade_orders(status='skipped', local_skip_reason='sold_today')`（与 `SignalEngine` 下一事件 `sold_today` 丢弃一致）。
- 重启幂等：`sim_trade_orders` 唯一键 `(trade_date, decision_ts, code, side)`；重复 run_cycle 产生的同一 decision 不会重复下单。
- 晚启动/补账：首次 cycle 只对当前最新 bar 的 `decisions` 发单；更早的账本成交只进 `buy_sell_signals`，不补单（输出注明）。

### 4.5 下单、落库与对账

- 发单前顺序（每个 decision）：
  1. 本地过滤：`qty <= 0` → `skipped/zero_qty`；symbol 不支持 → `skipped/unsupported_symbol`；存在 SELL 决策时 BUY → `skipped/sold_today`。
  2. 预检（非 dry-run）：BUY 需 `cash.available ≥ qty*ref_price + fee_buffer`（按策略费率估算 + 1% 缓冲）否则 `skipped/insufficient_cash`；SELL 需券商持仓 `available ≥ qty` 否则 `skipped/insufficient_position`。同一 cycle 多个 BUY 依次扣减本地可用资金估计。
  3. **先落库** `sim_trade_orders(status='pending', ...)`（唯一键冲突 = 已处理，跳过）。
  4. 调 `order_volume`：`side`（BUY=1 / SELL=2）、`order_type=OrderType_Market(2)`、`position_effect`（BUY=Open(1) / SELL=Close(2)）、`price=0`、`account=account_id`；按返回 Order 更新 `cl_ord_id/broker_order_id/status`；broker 拒绝 → `rejected` + `reject_reason`（`ord_rej_reason` + detail）。
  5. 传输异常/超时：状态记 `unknown`（**绝不自动重发**）；下一 tick 用 `get_orders` 按 `cl_ord_id/order_id` 匹配；若匹配不到留 `unknown` 并在 cycle 输出 warning（对账提示）。
- 状态映射（`sim_trade_orders.status`）：`pending`（本地落库待发）/ `accepted`（掘金 `New/PendingNew` = 1/10）/ `partial`（2）/ `filled`（3）/ `cancelled`（5）/ `rejected`（8）/ `expired`（12）/ `unknown` / `skipped`（本地未发，含 `local_skip_reason`）。收盘终态：会话结束最后一次刷新后仍非终态的订单标 `closed_unresolved`（不重发）。
- 成交：`get_execution_reports()` 中 `exec_type==15` 的回报写入 `sim_trade_fills`（`exec_id` 唯一去重，幂等）；订单的 `filled_qty/filled_vwap/commission` 由回报聚合（或 Order 字段交叉核对）。`ExecRpt` 的 `price/volume/amount/commission` 全部保留 `raw_json`。
- 对账（每 cycle 输出，不改账本）：比较 `buy_sell_signals` 引擎持仓（`run_cycle.held`：code→qty）与券商持仓（symbol→volume/available），输出 `reconciliation`: `{code, ledger_qty, broker_volume, broker_available, diff}` 列表；带未终态本地订单（pending/accepted/partial）的 code 标 `pending_ledger` 抑制误报。差异只告警，不自动修正。
- dry-run：跳过 1–4 与券商刷新，仅打印"将发送"的决策（不写 `sim_trade_orders`）。
- 手续费/费用：**不读不改掘金仿真账户设置**（用户已在终端配好）；`sim_trade_fills.commission` 记录实际值；与项目 `fee()` 口径的差异进对账输出提示（不改策略）。
- **资金/初始资金**：用户已在掘金终端配置期初资金；`sim-trade run`（非 dry-run）启动时读取券商账户 `cash.cum_inout`/`nav` 用于展示、对账、预检；`initial_cash` 取值顺序 = 显式 `--config`/策略参数 > 券商 `cum_inout`（>0，作为本次会话基准，日志打印取值来源）> `StrategyConfig` 默认 100000；`--dry-run` 无券商时用显式值或默认 100000。不写回/不修改券商配置。

### 4.6 数据表（dragon.db，`schema.py` 幂等新增；owner：`docs/agent/trading.md`）

```sql
CREATE TABLE IF NOT EXISTS sim_trade_orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_date TEXT NOT NULL, decision_ts INTEGER NOT NULL,
  code TEXT NOT NULL, name TEXT, symbol TEXT NOT NULL,
  side TEXT NOT NULL, leg TEXT NOT NULL,             -- buy / half_sell / sell
  qty INTEGER NOT NULL, ref_price REAL,
  order_type TEXT NOT NULL DEFAULT 'market',
  reason_code TEXT, reason_text TEXT, strategy_id TEXT,
  status TEXT NOT NULL, local_skip_reason TEXT,
  cl_ord_id TEXT, broker_order_id TEXT,
  filled_qty INTEGER NOT NULL DEFAULT 0, filled_vwap REAL, commission REAL,
  reject_reason TEXT, raw_json TEXT,
  created_at TEXT DEFAULT (datetime('now','localtime')),
  updated_at TEXT DEFAULT (datetime('now','localtime')),
  UNIQUE(trade_date, decision_ts, code, side)
);
CREATE INDEX IF NOT EXISTS idx_sim_trade_orders_date ON sim_trade_orders(trade_date, status);

CREATE TABLE IF NOT EXISTS sim_trade_fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id INTEGER NOT NULL, trade_date TEXT NOT NULL,
  exec_id TEXT NOT NULL UNIQUE, exec_type INTEGER,
  price REAL NOT NULL, volume INTEGER NOT NULL, amount REAL, commission REAL,
  executed_at TEXT, raw_json TEXT,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_sim_trade_fills_order ON sim_trade_fills(order_id);
```

- 建表走既有 `schema.py` 幂等建表（旧 DB 连接时自动补建）；无迁移/回填。
- 所有写入只在真实命令执行时发生（B1：`-h`/import 零 I/O）。

## 5. 改动范围与文件清单

**新增**
- `dragon_quant/sim_trade/__init__.py`（惰性门面）
- `dragon_quant/sim_trade/main.py`（`run_sim_trade`：会话编排/输出/JSON/summary）
- `dragon_quant/sim_trade/loop.py`（tick 调度、bar 判定、重试、退出、锁）
- `dragon_quant/sim_trade/broker.py`（Protocol/模型/错误/映射）
- `dragon_quant/sim_trade/jimeng.py`（subprocess sidecar 客户端 + 协议常量）
- `dragon_quant/sim_trade/jimeng_sidecar.py`（独立 stdlib+gmtrade 脚本）
- `dragon_quant/sim_trade/storage.py`（orders/fills 读写、状态映射、对账读）
- `dragon_quant/sim_trade/config.py`（`<DQ_DATA_DIR>/secrets/sim_trade.json` 读写、0600 校验、env/CLI 覆盖、token 掩码）
- `dragon_quant/commands/sim_trade.py`（薄 handler）
- `docker/jimeng-sidecar/Dockerfile`（+ 可选 `scripts/setup_jimeng_sidecar.sh`）
- `dragon_quant/infra/storage/lock.py`（从 `research/experiments.py::process_lock` 抽出；`experiments.py` re-export 兼容）
- 测试：`dragon_quant/tests/test_live_trade_cycle.py`、`test_sim_trade_broker.py`、`test_sim_trade_loop.py`、`dragon_quant/tests/e2e/test_sim_trade.py`、`tests/e2e/fixtures/fake_jimeng_sidecar.py`

**修改**
- `dragon_quant/review_account/live_trade/trader.py`（`LiveTrader.cycle`，共享窗口/数据分级 helper）
- `dragon_quant/review_account/live_trade/service.py`、`main.py`（`run_cycle` 装配与重导出）
- `dragon_quant/review_account/strategy/execution.py`（`planned_buy_quantity`；`SignalEngine._fill_buy` 调用）
- `dragon_quant/cli.py`（`sim-trade` parser）、`dragon_quant/commands/__init__.py`（`COMMANDS["sim-trade"]`）
- `dragon_quant/infra/storage/schema.py`（两表 + 索引）
- `dragon_quant/tests/e2e/coverage-map.json`（新增 6 个 parser 节点：`sim-trade`、`sim-trade run`、`sim-trade config`、`sim-trade config set`、`sim-trade config show`、`sim-trade config clear`；`node_count 78→84`、`top_level_count 21→22`；coverage entry 指向 `test_sim_trade.py` 用例；`tests/test_commands.py`、`tests/e2e/test_cli_global.py` 的 `TOP_LEVEL_COMMANDS` 同步加入 `sim-trade`，`group_without_action` 覆盖 `sim-trade`）
- 文档：`docs/agent/trading.md`（sim-trade/sim-account 配置契约/表/sidecar/限制）、`docs/agent/architecture.md`（目录树、命令导航、表清单、顶层命令计数 22）、`docs/agent/development.md`（覆盖率计数 84/22 + 新映射说明）、`README.md`（使用与 Docker sidecar 步骤）、根 `AGENTS.md`（coverage-map 计数 78→84 / 21→22）

**不改**：`buy`/`sell` 的输出与落库、`SignalEngine` 现有字段、golden、`pyproject.toml` 依赖、Skill 白名单（`references/commands.md` 不加入 `sim-trade`）。

## 6. 风险点与缓解

| 风险 | 缓解 |
|---|---|
| 主 venv（py3.14/macOS）装不了 gmtrade | sidecar 隔离；本机用 Docker（已验证 `--platform linux/amd64 python:3.10-slim + gmtrade==3.0.6` 可安装/导入）；`sdk_missing` 给明确中文指引 |
| gmtrade 3.0.6 较旧（2023-10），接口行为可能漂移 | 只用文档核心函数；sidecar 输出 protobuf 原始字段；上线前用户用真实 token 做 `--once --dry-run` 与 `--once` 冒烟；失败可切 `gm` 终端 adapter（端口不变） |
| 重复下单 | 唯一键先落库再发送；同一 decision 只发一次；进程崩溃留下的 `pending/unknown` 不自动重发，对账暴露 |
| 网络超时/响应丢失 | `unknown` 状态不重试；用 `get_orders` 对账；sidecar 崩溃 → 退出循环（不自动重启） |
| 资金/持仓不足或策略满仓 notional | 预检跳过并记录 `skipped_*`；文档要求 `--config`/策略参数设 `initial_cash` 与 `max_position_pct` 对齐仿真账户；不改仓位规则 |
| 真实成交 ≠ 账本模拟成交（价格/数量/未成交） | 券商回报独立记 `sim_trade_fills`；账本不变；每 cycle 对账；文档明确模拟≠实盘 |
| TDX 5 分钟 K 迟到/缺 bar | `DataCoverageError` 在 bar 窗口内重试；下一 bar 成功后补账本成交并报告 `stale_fills`，不补陈旧单 |
| 盘中启动/重启 | 只对当前 bar 决策发单；早于当前 bar 不补单；唯一键保证重启不重复 |
| 与手工 buy/sell 并行写乱账本 | 文档禁止同日并行运行；sim-trade 自身按 account 互斥锁；`--dry-run` 不取锁但提示 |
| 凭证泄露 | token 存 `<DQ_DATA_DIR>/secrets/sim_trade.json`（0600 校验）或 env/CLI→stdin login；不写库/日志/输出；show 掩码；错误信息脱敏；E2E 不继承凭证 |
| 新命令破坏 E2E 门禁 | 同步 coverage-map 计数/节点/测试映射；golden 不变；按全量测试门禁验证 |
| sidecar 在 E2E 沙箱中触发网络 | E2E 用 fake sidecar 脚本（无网络），netguard 仍开启；真实 sidecar 只在用户环境运行 |

## 7. 工作包（建议顺序）

| WP | 内容 | 文件归属 | 依赖 |
|---|---|---|---|
| WP1 | `planned_buy_quantity` 抽取；`LiveTrader.cycle` + `service.run_cycle` + `main` 重导出；单测（决策/成交/时序/同 bar 买卖/sold_today） | `review_account/live_trade/*`, `strategy/execution.py`, `tests/test_live_trade_cycle.py` | — |
| WP2 | storage 两表 + 读写/状态映射；`infra.storage.lock` 抽取 + `experiments.py` 兼容 | `infra/storage/*`, `sim_trade/storage.py`, `tests/test_sim_trade_storage.py` | — |
| WP3 | `broker.py` + `jimeng.py`（sidecar 客户端）+ `jimeng_sidecar.py` + Dockerfile + 单测（fake gmtrade/sidecar） | `sim_trade/broker.py|jimeng.py|jimeng_sidecar.py`, `docker/…`, `tests/test_sim_trade_broker.py` | WP2 可并行 |
| WP4 | `config.py` + `loop.py` + `main.py`（配置/调度/预检/发单/对账/输出/锁）+ `commands/sim_trade.py` + `cli.py`（`sim-trade run` / `sim-trade config set|show|clear`）+ `commands/__init__.py` + 单测 | `sim_trade/*`, `commands/*`, `cli.py`, `tests/test_sim_trade_loop.py|test_sim_trade_config.py` | WP1–3 |
| WP5 | E2E `test_sim_trade.py` + fake sidecar fixture + coverage-map 更新 + 文档（trading/architecture/development/README/AGENTS） | `tests/e2e/*`, docs | WP4 |

## 8. 验证与完成标准

- 单测：`pytest dragon_quant/tests/test_live_trade_cycle.py dragon_quant/tests/test_sim_trade_*.py -q`
- 回归：`.venv/bin/python -m pytest dragon_quant/tests -q --ignore=dragon_quant/tests/e2e --ignore=dragon_quant/tests/smoke`
- E2E：`.venv/bin/python dragon_quant/tests/e2e/harness/runner.py --self-check`、`pytest dragon_quant/tests/e2e -q`（含 `test_coverage_map.py` 计数 84/22 通过）
- 关键场景（E2E/单测至少覆盖）：
  1. `sim-trade -h` 解析（flag 全量入 coverage-map）；import/`-h` 零 I/O（B1 既有测试覆盖）。
  2. `--once --dry-run` 在固定时钟（如 `2026-09-07T10:00:30+08:00` + `scenario_account.json`）输出当前 bar 决策；不写 `sim_trade_orders`、不连券商。
  3. `--once` + fake sidecar：登录/查资金持仓/市价下单/落库 `pending→accepted/filled`/回报去重；token 不出现在输出/DB。
  4. 幂等：同一时刻重复 `--once` 不重复下单（broker 调用次数 1 / 唯一键冲突跳过）。
  5. 预检：资金不足/持仓不足/不支持市场/同 bar 卖出+买入 → `skipped` 行与原因，不调用 `order_volume`。
  6. 错误：缺少凭证（非 dry-run）→ exit 1 提示；sidecar 缺失 gmtrade → `sdk_missing` 中文提示；sidecar 崩溃 → exit 1 + stderr 尾部。
  7. 调度单测：bar 边界触发、`DataCoverageError` 重试、15:00 后退出、跨午休等待、盘中晚启动不补陈旧单。
  8. 账本回归：`buy`/`sell` E2E 全部通过、golden 不改。
- 人工冒烟（用户环境，需 token）：建 Docker 镜像 → `sim-trade --once --dry-run` → `sim-trade --once`（确认账户与委托）→ `sim-trade` 盘中时段运行 ≥1 个 bar。

## 8.5 前置：掘金仿真账户开通路径（2026-12-23 核实）

- **官方当前路径（可靠）**：仿真账户在 **掘金终端（仅 Windows）** 创建——`账户管理 → 仿真账户 → 添加仿真账户`（账户名、期初资金、柜台类型=股票、撮合方式：精准撮合/模拟撮合）；账户 ID 在 `账户管理` 复制；token 在 `系统设置 → 密钥管理` 复制。官方 FAQ（2026-09）明确终端仅支持 Windows；官方论坛对 Mac 的建议是 Windows 虚拟机（2021）。
- **旧网页版路径（不保证可用）**：`sim.myquant.cn`「掘金线上仿真」网页曾可新建股票仿真账户并获取 token/账户 ID，配套 `gmtrade` 直连 `api.myquant.cn:9000`（不需要终端）；文档仓库 `myquant/paper-trading-doc` 自 2021-03 后未更新。**2026-12-23 本机实测：`sim.myquant.cn` 的 80/443 连接均被重置（无法打开网页）；`api.myquant.cn:9000` TCP 可连通**。因此不把它作为唯一开通路径。
- **API 是否需终端**：官方 FAQ（2026-04）明确 `gmtrade`「仿真不需要接入掘金终端，直接可以线上仿真」，实盘才必须接终端。因此预期：**终端只用于一次性开号/取账户 ID 与 token；日常交易由 Mac 上 Docker sidecar 的 `gmtrade` 直连 `api.myquant.cn:9000`**。该兼容性（终端所建仿真账户能否被线上仿真 API 登录）需用户用真实凭证做一次 `login/get_cash` 冒烟确认。
- **若上述不成立（fallback 方案 B）**：改为 Windows 常驻跑掘金终端 + `gm` SDK（新增 `gm_sidecar`，`serv_addr='Windows内网IP:7001'`，仅同局域网；或整个 sidecar 放 Windows）。`BrokerPort` 不变。注意：2026-10 有券商定制版终端公告禁止在虚拟机/公有云启动终端（官方免费版限制需向掘金确认）；若必须实体机，则需一台真实 Windows 机器。

## 8.6 实测结论与方案切换（2026-12-24）

- **gmtrade 3.0.6 不可用**：连终端 `192.168.9.128:7001` 时 `py_gmi_login` 返回 status=0 且 `ctx.logined_accounts` 登记成功，但后续 `get_cash` 报 `1013 交易服务调用错误`（官方说明：检查/重启终端）；多次重试仍 1013 → 判定为 2023 年的 gmtrade 老 SDK 与当前掘金终端（3.23）不兼容。旧云地址 `api.myquant.cn:9000` 返回 `1001 无法连接到终端服务`（线上仿真已不可用）。
- **gm SDK 3.0.194 可用**：`set_token` + `set_serv_addr('192.168.9.128:7001')` + `gm.api.query.get_cash(account_id)` / `get_position(account_id)` 返回正常：`nav=100000.0`、`available=100000.0`、`cum_inout=100000.0`、持仓 0。`gm==3.0.194` 在 Linux/Python 3.10 与 3.14（manylinux）及 Windows（cp314）均有 wheel。
- **方案变更**：sidecar 改用 **gm SDK**（不再是 gmtrade）：
  - 主线程 `run(strategy_id=..., filename=<stub 策略>, mode=MODE_LIVE, token=..., serv_addr='<VM_IP>:7001')`（gm 的 `run()` 内部 `while running: gmi_poll()`，且 `_register_signal` 必须主线程）；
  - 后台线程提供 JSONL RPC（方法与 `BrokerPort` 不变）；下单/委托/成交查询走 `gm.api.trade`（`order_volume`/`order_cancel`/`get_orders`/`get_unfinished_orders`/`get_execution_reports`，依赖 `context.accounts`）；资金/持仓走 `gm.api.query`（`get_cash`/`get_position`）；
  - **需要用户在掘金终端新建一个策略并拿到策略 ID**（关联仿真账户、切到量化交易），否则 `run()` 无法建立策略上下文；
  - `initial_cash` 取券商 `cum_inout`（当前实测 100000.0，与默认一致）；手续费仍以终端为准；
  - 交易时段需保持 VM + 掘金终端运行、终端已登录且仿真账户已连接（`<VM_IP>:7001` 可达）。

## 9. 已确认决策与剩余待办（2026-12-24）

用户已确认：

1. **仿真账户**：已在 Windows 虚拟机装好掘金终端并建好股票仿真账户；撮合方式 = **精准撮合**。
2. **仓位口径**：保持 `max_position_pct=100%`（不改默认），沿用 `initial_cash` notional 口径（默认 10 万）；资金/持仓不足时**跳过该信号并记录 `skipped_*`，不自动裁剪数量**。
3. **盯盘节拍 vs 决策口径**：盯盘心跳可降到**分时（1 分钟）级别**（每 tick 刷新券商账户/委托/成交 + 1 分钟 K/实时行情展示）；**买卖决策与发单仍按 5 分钟 K 完成触发**（策略与回测口径不变；1 分钟 K 决策属策略口径变更，不在本次范围）。会话先做**单交易日**（收盘自动退出）。
4. **下单类型**：v1 固定**市价单**（不提供 `--order-type limit`）。
5. **凭证/账户配置**：用户要求放到项目配置文件并用 CLI 管理 → `<DQ_DATA_DIR>/secrets/sim_trade.json`（0600）+ `sim-trade config set/show/clear`；`sim-trade` 改为 `sim-trade run` / `sim-trade config` 动作组；优先级 CLI flag > env > 文件；`--dry-run` 不连券商。
6. **初始资金/手续费**：用户已在掘金终端配置；不重复配置手续费；`initial_cash` 默认从券商 `cum_inout` 读取（显式 `--config` 优先，dry-run 用默认 100000）。

**最新进展（2026-12-24）**：探针已确认 gmtrade 3.0.6 不可用（1013/1001），gm SDK 3.0.194 只读查询正常（资金 100000）；已切方案 B（gm SDK sidecar + VM 终端常驻 + 策略上下文）。

**剩余待办**：用户在掘金终端新建一个 Python 策略 → 提供策略 ID（env `GM_STRATEGY_ID`，不要贴 token）并把策略关联到仿真账户（切到量化交易），随后跑 `/tmp/gm_probe2.py` 验证 `run()` 上下文 + `get_orders/get_execution_reports` 可读；通过后开始实现。
