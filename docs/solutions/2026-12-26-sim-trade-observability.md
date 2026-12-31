# sim-trade 可观测性（结构化事件日志 + status health + 只读 logs）

日期：2026-12-26 · 基线：`feat/simu-account` `c470b6f`（当前干净） · 阶段：阶段 2（仅方案文档，未编码）

## 0. 范围与不变量

- 目标：让用户和 Agent 能回答「sim-trade 是否在正常推进、中途发生过哪些错误、哪一轮/哪一笔发生了什么」，并保留事后只查看证据的能力。
- 固定方向（不重新讨论）：保留生命周期 PID/锁/租约、状态与业务快照、旧 `.log`/`status.log_tail`、既有 CLI JSON/NDJSON 形状；采用**每次运行注入的观察者 + 记录门面**，只消费已有结果；仅标准库；不改 DB schema、不新增 DB 事务、不新增行情/券商调用。
- 新建 `dragon_quant/sim_trade/observability.py`（新增模块，下文简称 `observability`）承载事件白名单/脱敏、异步有界 JSONL writer、读取/查询与 health 纯函数；其它文件只做接线与读模型。依赖方向固定为 `main/worker/commands -> lifecycle -> observability`（`observability` 不反向 import `lifecycle/main`；路径/租约/记录探测由调用方传参或由 `lifecycle` 提供，避免循环依赖）。
- 明确不做：不改 BS 参数/交易规则/账户门禁/资金计算，不接 Web/外部通知，不自动恢复进程/重试委托，不让日志驱动下单；`import`/`-h`/`check`/`status`/`dry-run` 不新增写入或目录；不把日志健康当作交易许可。

## 1. 现状取证与候选对比

### 1.1 实际源码事实（用于设计约束，不是猜测）

| 事实域 | 源码依据 | 对设计的影响 |
|---|---|---|
| 旧日志是子进程 stdout 捕获 | `lifecycle.default_launcher` 将 worker stdout+stderr 合并重定向到 `logs/<account_key>-<run_id>.log`（`lifecycle.py:1199-1237`）；`start_run` 创建/截断该文件（`lifecycle.py:1527-1530`）；`begin_foreground` 的 `log_path` 为空（`lifecycle.py:2123`） | 旧 `.log` 是安全兜底与尾行兼容面，不是结构化事件源；前台 run 目前没有 `.log`，新 JSONL 要覆盖它和 `--once` |
| 生命周期状态只写业务快照与 `updated_at` | `_report_lifecycle` 每 tick 调 `ActiveRun.update(business=...)`（`main.py:1378-1405`，`lifecycle.py:1033-1067`）；`_public_payload` 只读记录/锁/租约/`business`/`_safe_log_tail`（`lifecycle.py:549-575, 627-787`） | 现有 `status` 无法区分「在正常等待」「卡死」「首轮未跑」；不能靠 `updated_at` 或旁路线程，必须由主循环显式写进度 |
| 已有结果足够喂事件 | `_execute_tick` 返回 `prep/buy_status/sells/buys/buy_details/sell_details/orders/quote_evidence/market_evidence/reconciliation/errors/diagnostics`（`main.py:1564-1970`）；`_send_batch` 已有 skip/hard-block/unknown/回执状态更新（`main.py:380-625`）；`_summary_payload` 已汇总状态计数/未解决/错误（`main.py:1985-2095`） | 观察者只消费这些结果与订单/成交返回，不重算行情/策略，不额外读库；`tick_seq` 由 session 维护即可关联 |
| 成交应用有明确事务边界 | `_apply_unapplied_fills` 在一个 `BEGIN IMMEDIATE` 事务内应用有效成交、隔离畸形成交并 `commit()`（`ledger.py:398-628`），当前只返回 `applied_fill_ids`；`refresh_broker_state` 在其后返回（`ledger.py:776-1174`） | 需在 ledger 事务 commit 成功后额外返回结构化 `applied_fills`（仅加返回值），观察者在 commit 后记录 `fill.applied`；回滚/异常不得记录 |
| 调度/等待/停止钩子已集中 | 主循环以分钟槽调度、等待 `_sleep_interruptible` 分段观察停止（`main.py:118-136, 2290-2630`）；`_execute_tick` 合成异常结果为 diagnostics（主循环 `except BrokerError`）；`_maybe_prep`/`_poll_prep_job` 在主线程收取后台前置结果（`main.py:944-1020`） | 事件统一由主线程/控制线程调用 observer；后台 prep 线程不直接写日志，避免顺序与生命周期旁路线程问题 |
| 现有 scan 日志是共享 SQLite 表 | `scan/storage/logs.py` 的 `scan_logs`（写入/查询/清理 `delete_old_scan_logs`），`scan.logger.query` 默认 `clear_logs(days=7)` 清除全局旧日志；`ScanLogger` 为内存列表+同步锁 | 直接复用会引入 DB/迁移/清理语义冲突与跨账户混存，不满足按账户/run 文件隔离与状态零写入 |

### 1.2 候选方案对比（至少包含反直觉路径）

| 候选 | 做法 | 主要缺陷/结论 |
|---|---|---|
| A 直接复用 `scan.logger` SQLite | 在 `scan_logs` 加 account/run 或复用 `ScanLogger` | 共享表无账户/运行文件隔离；需 DDL/迁移与 `status` 读库（违背 status 只读零写/零 DB 构造风险）；交易循环同步 DB 写与 ledger WAL 事务争锁；`clear_logs` 默认 7 天会清扫描日志且不区分归属；`ScanLogger._entries` 无界内存；无路径/符号链接安全边界；启动失败早于 scan logger 生命周期。**否决** |
| B 只解析旧 `.log`/stdout/NDJSON | logs 命令读取 `.log`，正则/逐行解析文本或只取 `--json` 行 | 只有 cycle/summary 的面向人输出，缺事件/严重级/本地订单号/事务边界；文案一改即断；无法证明「已落库/已应用」还是「意图」；崩溃/截断/并发写不可靠；无法做字段白名单脱敏、去重、丢弃可见、health 连续失败统计；无法关联订单与成交。**否决** |
| C 反直觉：不新增日志文件，只在生命周期 JSON 内嵌环形事件 | 把最近 N 条事件塞进 `record.json`，status 直接读 | 每次事件或每 tick 原子重写 JSON 放大写量/锁竞争；事件历史有界丢失、无 tail/follow/日期查询；崩溃/写失败会与生命周期控制共用同一失败面，风险外溢到交易门禁；无法按 level/event/order 查询。**否决** |
| D 推荐：注入观察者 + 有界异步 JSONL 记录门面 | 每次运行创建 `RunObserver`（`NullObserver` 给 dry-run），事件写账户键+日期+run_id 隔离的 `.events.jsonl`，独立有界 writer；status 读生命周期记录进度 + 有界读日志元数据；`sim-trade logs` 只读查询 | 标准库、零 DB 修改、零额外行情/券商调用；可按事件/订单/级别/日期查询；不阻塞主循环/stop；旧 `.log`/JSON/NDJSON/生命周期控制完全不改。**采用** |

设计模式：Observer（运行期注入观察者，隔离交易流程与记录副作用）+ Facade（`RunObserver.emit` 统一白名单/脱敏/入队，调用方不感知 JSONL/轮转）+ Null Object（dry-run/只读路径零写入）+ 单写者有界队列（业务线程只做非阻塞投递）。动机是消除交易逻辑与日志 IO 的耦合，不引入新框架/依赖。

```mermaid
flowchart LR
    subgraph P["运行进程（managed worker / 前台 run / 非 dry-run once）"]
        M["sim_trade.main 主循环<br/>tick/prep/order/summary"]
        WK["sim_trade.worker<br/>握手/启动失败/退出"]
        L["sim_trade.ledger<br/>commit 后 applied_fills"]
        M --> O["RunObserver 门面<br/>字段白名单+脱敏+去重"]
        WK --> O
        L --> O
        O --> Q["有界队列 Queue(256)<br/>emit 非阻塞"]
        Q --> WR["单 writer 线程<br/>批次写/轮转/30天清理"]
        WR --> F["logs/<account_key>-<YYYYMMDD>-<run_id>.events.jsonl(.1)"]
        WR --> C["计数 counters<br/>written/dropped/failed"]
    end
    subgraph R["只读消费者"]
        ST["sim-trade status<br/>lifecycle record 进度 + 有界日志元数据"]
        LG["sim-trade logs<br/>只读查询/跟随"]
    end
    REC["lifecycle record.json<br/>progress + observability 快照"] --> ST
    F --> ST
    F --> LG
    C -.随已有 tick update 写入.-> REC
```

### 1.3 事件与事务/健康的数据流

```mermaid
sequenceDiagram
    participant Loop as 主循环/句柄
    participant DB as 本地账本(事务)
    participant Obs as RunObserver(队列)
    participant File as events.jsonl
    participant St as status/logs 只读
    Loop->>Obs: cycle.start(tick_seq, slot, now)
    Loop->>DB: 刷新/决策/发单/应用成交（既有事务）
    DB-->>Loop: commit 成功 + applied_fills/order_updates
    Loop->>Obs: fill.applied / order.*（仅 commit/落库后, kind=applied/fact）
    Loop->>Obs: cycle.end(duration_ms, errors, blocking)
    Obs-->>File: writer 线程批量 append（可轮转，失败只计数）
    Loop->>DB: 既有 ActiveRun.update(含 progress/observability)
    St->>File: 有界 stat/tail（不跟随符号链接）
    St-->>用户: health + 最近错误/日志异常 + 既有业务字段
```

## 2. 推荐设计

### 2.1 新模块 `sim_trade/observability.py` 公共接口

只使用标准库（`json/os/pathlib/queue/threading/time/re/hashlib` 等，时间统一走 `infra.clock` + `time.monotonic`）。

```python
SCHEMA = 1
class EventRefused(ValueError): ...            # 测试/内部可见，不把异常抛进交易路径

class RunObserver:                              # 记录门面 + Observer 具体实现
    def __init__(self, *, account_id: str, run_id: str, trade_date: str,
                 source: str, secret_values=(), clock_obj=None,
                 writer=None, queue_size: int = 256): ...
    def emit(self, event: str, *, kind: str, level: str = "info",
             tick_seq: int | None = None, order_id: int | None = None,
             phase: str = "", data: dict | None = None) -> None: ...  # 永不阻塞/抛给调用方
    def bind_tick(self, tick_seq: int, slot_ts_ms: int | None = None) -> None: ...
    def stats(self) -> dict: ...                 # 纯内存计数快照（给 lifecycle progress/observability）
    def flush(self, timeout: float = 0.2) -> None: ...
    def close(self, timeout: float = 0.5) -> None: ...  # 有界排空，超时记 dropped 后停止

class NullObserver:                              # dry-run/测试/未启用：全部 no-op，stats 全零
    ...

def open_observer(*, account_id: str, run_id: str, trade_date: str,
                  source: str, secret_values=()) -> RunObserver | NullObserver: ...
def observer_from_lifecycle(session, *, source: str) -> RunObserver | NullObserver: ...
def event_log_path(account_id: str, trade_date: str, run_id: str) -> Path: ...
def query_events(*, account_id: str, run_id: str | None, date: str | None,
                 min_level: str, event: tuple[str, ...] | None,
                 order_id: int | None, tail: int,
                 follow: bool, clock_obj=None, out=None) -> dict: ...
def build_health(record: dict | None, *, account_id: str,
                 effective: dict, clock_obj=None,
                 legacy_log_path: str | None = None) -> dict: ...
def cleanup_own_event_logs(account_id: str, *, now, retention_days: int = 30,
                           max_files: int = 50, max_seconds: float = 0.2) -> dict: ...
```

- 注入方式：`run_sim_trade(..., observer=None)`，`_Session.observer` 默认 `NullObserver`；`worker.execute` 在 `accept_worker_start` 取得 run_id/account/trade_date 后创建并传入，握手/配置/启动失败路径用最小 `RunObserver` 记录 `run.start_failed`（不伪造 running/终态）；前台 `run` 在 `begin_foreground` 后创建；非 dry-run `--once` 生成 `run_id="once-"+hex12` 的临时 observer（不登记生命周期）；dry-run 固定 `NullObserver`；测试可注入 `FakeObserver` 或 `observer_factory`。`start_run` 只在**子进程尚未启动/已确认不存在**时写 `run.start_failed`（超时但子进程仍活时只更新现有生命周期记录/取消标记并由 worker 记录自身退出，避免父子进程并发写同一文件）。
- 观察者不得读配置明文/token；`secret_values` 只传已知 token 值用于按值替换，不写入事件。`emit()` 内部全程 `try/except`：格式化/序列化/入队失败只增计数，绝不向上抛出，不改变交易返回值/退出码/控制流；`emit` 只按白名单键做 O(白名单) 浅拷贝，对长列表先截取前 20 项（扫描上限 50 项）再入队，避免调用方大对象阻塞；`close()` 最坏 ≤0.5s 且不持有账户锁/生命周期控制锁。
- 消费已有结果：`main.py` 在各既有钩子处调用（`_execute_tick`、`_send_batch`、`_maybe_prep`/`_poll_prep_job`、`_report_lifecycle`、主循环等待/摘要、`worker.execute`），`ledger.py` 只在既有函数返回值上追加 `applied_fills`/`order_updates`，不新增行情/券商/DB 查询。观察者只由主线程（以及 worker 控制路径）调用；prep 后台线程只返回结果，由主线程 `_poll_prep_job` 记录，保证事件顺序。

### 2.2 文件、隔离、轮转与保留

- 路径：`<DQ_DATA_DIR>/sim_trade/lifecycle/logs/<account_key>-<YYYYMMDD>-<run_id>.events.jsonl`，轮转为同目录 `.events.jsonl.1`（最多保留当前+1 个轮转文件，单文件 4 MiB，总计 ≤8 MiB）；沿用 `lifecycle.log_dir()`（POSIX 目录 0700、文件 0600）。`account_key` 用既有 `lifecycle.account_key(account_id)`（sha256 前 24 位），`run_id` 仅 `[A-Za-z0-9_.-]{1,64}`，文件名中的日期为规范化紧凑 `YYYYMMDD`（`event_log_path` 将记录/事件里的 `YYYY-MM-DD` 归一化）。事件文件**永不出现账户明文/凭证/配置**；旧 `logs/<key>-<run_id>.log` 路径、写入方式、内容、`status.log_path/log_tail` 全部保留（新事件文件是旁路，旧 `.log` 不迁移不删除）。
- 写入门限/上限：单行 JSON UTF-8 ≤4 KiB（超限截断字段并增 `truncated_fields`），单事件 `data` 仅允许白名单键/标量/长度受限列表（≤20 项，深度≤2），字符串≤240/消息≤500；每 tick 最多 60 条事件（超出合并到 `cycle.overflow` 计数，保留 `error` 级与首尾）；队列 256 条，满则 `put_nowait` 失败增 `queue_dropped` 且不阻塞；按 `(event, code, reason, phase)` 去重，同一 key 连续重复只在首次/状态变化时写，重复次数累计到 `suppressed_duplicates` 并在 `cycle.end`/`run.summary` 聚合（避免告警风暴）。
- 轮转：writer 在追加前若当前文件将超过 4 MiB，则 `os.replace(current, current+".1")` 后重开新当前文件（旧 `.1` 被覆盖，保持总大小有界）；轮转失败则关闭写入、`write_failed/rotation_failed` 计数可见，不重试阻塞交易。`follow` reader 需处理该轮转。
- 30 天保留清理：仅在 writer 启动时（新 run 开始后）异步执行一次 `cleanup_own_event_logs(account_id, now, retention_days=30)`，有界（最多 50 文件/0.2s），只删除**本账户 key** 且文件名为 `.events.jsonl`/`.events.jsonl.1`、mtime 早于 30 天、对应 run_id 不是当前生命周期记录 run_id 且该 run 的专属租约确认空闲（`lease_busy(...) is False`）的已结束运行日志；不删除旧 `.log`、其他账户、审计/配置/锁文件；无法确认租约或失败只计数并在 `observability`/摘要中可见；`status`/`logs`/`check`/dry-run 永不触发清理。
- 写失败/丢弃可见：`stats()` 至少含 `enabled/event_log_path/queued/written/dropped_queue_full/dropped_cycle_budget/suppressed_duplicates/truncated_fields/serialize_failed/write_failed/rotate_count/rotation_failed/bytes_written/retention_deleted/retention_failed/last_error_code/last_error_at`。该快照随既有 `_report_lifecycle` 的单次 `ActiveRun.update` 写入记录新增字段 `observability`（不新增第二次控制写、不改控制失败语义），并在 `--once`/摘要 JSON 新增 `observability` 字段（仅新增键）；若 JSON 输出仍要求告警，则 stderr 打印一行脱敏 `事件日志异常：...`，旧 stdout 行保持兼容。写失败本身不再递归写日志，计数仍可见。

### 2.3 事件契约（字段白名单、真实状态与意图）

统一 envelope（`kind` 必须显式，杜绝把意图说成事实）：

```json
{"schema":1,"ts_ms":1766...,"run_id":"...","account_key":"<sha256[:24]>",
 "trade_date":"2026-12-26","seq":17,"source":"worker|foreground|once|start",
 "tick_seq":3,"event":"fill.applied","level":"info","kind":"applied",
 "phase":"morning","local_order_id":12,
 "data":{"code":"600519","side":"BUY","qty":100,"price":1450.2,
         "commission":5.0,"fill_id":31}}
```

- 禁止：`account_id`/token/`DQ_JIMENG_*` 值、`endpoint`/`sidecar_cmd`/策略参数/selection/`raw_json`/券商原始报文/异常 traceback/自由堆栈/任意配置转储/文件绝对路径含明文。白名单字段仅：`code`、`side`、`leg`、`qty`、`price/ref_price`、`filled_qty/vwap/commission`、`local_order_id`、`fill_id`、`status`、`reason_code/reason_text`(≤240 脱敏)、`block_reason`、`local_skip_reason`、`event count`、`duration_ms`、`delay_ms`、`attempts`、`counts`、`codes`(≤20)、`issue/reason` 类别、`ok/allow` 布尔、`phase/stage/window`、`strategy_id`(本地公开 ID，可空；不含参数)、`error_code`/`message`(≤240 脱敏，仅类型名+安全消息，无栈)。`kind` 枚举：`control`（生命周期/停止/恢复控制）、`intent`（策略/预检/计划，未落库或未发单）、`fact`（本地 DB 已成功写入或券商回执/快照观察）、`applied`（事务已 commit 的真实账本应用/恢复结果）。另在 `data` 中可带 `status_source`（`precheck|local_db|broker_receipt|broker_snapshot|ledger_tx`）与 `persisted`(bool)。所有文本先按已知凭证值替换再走既有 `lifecycle.redact_text`，并额外将账户明文替换为 `account_key`；白名单外键直接丢弃（增 `dropped_fields` 计数）。
- 事件目录与钩子（实现时逐项覆盖）：

| 事件 | kind / 级别 | 触发点（消费已有结果） | 关键字段 |
|---|---|---|---|
| `run.starting` / `run.ready` / `run.start_failed` | control / info,warn,error | start_run 预留+launch 失败；worker `peek/accept` 成功/失败；前台/once 开始 | `stage`,`error_code`,`message`(安全),`owner_kind`,`persisted`；启动失败早于交易不写 running |
| `loop.start` / `loop.end` / `stop.requested` / `run.stopped` / `run.completed` / `run.exit` | control / info,warn,error | 主循环起止、观察停止、资源清理后 `finish` 实际终态、worker 捕获异常/非零退出 | `duration_ms`,`outcome`,`cleanup_ok`,`control_lost`,`error_code`；**异常中断/被杀不补写终态事件** |
| `cycle.start` / `cycle.end` / `schedule.wait` | control / info | 主循环每个分钟槽、`_sleep_interruptible` 返回 | `tick_seq`,`slot_ts`,`started_at`,`duration_ms`,`schedule_delay_ms`=实际开始-槽位、`wait_ms`,`stop_interrupted`；loop 总耗时 |
| `prep.waiting` / `prep.start` / `prep.done` / `prep.failed` | control / info,warn,error | `_maybe_prep` 窗口等待/启动尝试；`_poll_prep_job` 收取结果 | `attempts`,`window/reason`,`ok`,`buy_allowed`,`auction_required/factor_required/skipped`,`degraded`(截断脱敏)，无结果不伪造成功 |
| `market.evidence` / `market.degraded` / `market.unavailable` | fact / info,warn,error | `_execute_tick` 末尾 `market_evidence/quote_evidence` 与 `result.errors/diagnostics` 汇总 | `status(ready/partial/unavailable/stale/empty_no_quotes/not_evaluated)`,`buy/sell ok/failed/stale/unavailable` 计数、`failures` 仅 `code/side/reason`(≤20) |
| `decision.buy` / `decision.sell` | intent / info | `_execute_tick` 的 `buys/sells`（含 `buy_details/sell_details` 原因） | `code,side,leg,qty,reason_code,reason_text,status,selected,data_quality`；`local_order_id` 在同 tick `_send_batch` 返回后回填关联（按 `decision_ts+code+side` 匹配本地订单） |
| `strategy.no_signal` / `strategy.blocked` | intent / info,warn | 窗口/prop 状态、`buy_status`、`sell_details`、策略原因 `reason_code`/`difference_reasons`/`skipped_reason` 汇总（无信号/被拦截原因） | `reason_code(s)`,`block_reason`,`evaluated` 计数、`codes`(≤20)；只记录已有结果原因，不重新评估策略 |
| `order.skipped` / `order.submit_attempt` / `order.sent` / `order.rejected` / `order.unknown` / `order.status_changed` | fact（预检硬阻断未落库时为 intent，`persisted=false`）/ info,warn,error | `_send_batch` 落库 `create_order`/`update_order(submitted_at/status)` 成功后；`refresh_broker_state` 返回的 `order_updates`（增量追加） | `local_order_id`(id 可空仅硬阻断),`client_order_id` 哈希（不含 broker raw），`status/prev_status`,`local_skip_reason`,`filled_qty/vwap`,`reject_reason` 脱敏(≤120),`status_source`；本地 skip/预拒绝映射 `order.skipped`，券商状态 `rejected` 映射 `order.rejected`，其余真实状态变化映射 `order.status_changed`；transport error/空回执/非法回执 → `order.unknown` 不伪造 rejected/sent；`order.sent` 仅回执处理且 DB 更新成功后 |
| `fill.applied` / `fill.quarantined` | applied / info,warn | `ledger._apply_unapplied_fills` 事务 **commit 成功后**返回 `applied_fills`/`quarantined_fills`；观察者在 `refresh_broker_state` 返回后消费 | `fill_id`,`local_order_id`,`code,side,leg`,`qty,price,commission`,`applied_date`；仅 commit 后存在；事务回滚/异常无事件；隔离成交记录 kind=fact 级别 warn，仅原因类别不含 raw |
| `reconcile.result` | fact / info,warn,error | `_execute_tick` 末尾/`_summary_payload` 的 `view.reconciliation/unresolved/block_*`（按变更摘要，避免每 tick 重复） | `ok`,`block_all`,`block_new_buys`,`unresolved_count`,`diffs` 仅 `code/ledger_qty/broker_volume/reason/explained`(≤20),`diagnostics` 类别 |
| `recovery.startup` / `recovery.audited` | applied / info,warn | `_execute_tick` 的 `recovered`（`recover_stale_pending` 返回值）与 `prior_day_unresolved`；跳过原因 `startup_recovery_skipped_*` | `local_order_id`,`action/status_before/status_after`,`code`,`source=startup`；只在恢复函数成功返回后记录，不触发重发/重试 |
| `error.runtime` / `log.anomaly` | control/fact / warn,error | `result.errors`、`tick_errors`、`diagnostics` 的异常/日志计数（`log.anomaly` 在可写时聚合；写失败以 counters/记录/摘要呈现） | `error_code`,`message`≤240 脱敏、`phase`,`consecutive`、`counts`；同 key 去重聚合 |
| `run.summary` | control / info,warn,error | 现有 `_summary_payload` 真正返回时（once 立即；常驻实际退出路径；资源清理+终态后） | `ok,cycles,duration_ms,order_status_counts,reconciliation_ok,unresolved_count,incomplete_count,errors_count,stopped,control_lost,log_stats`；不复制全量 orders/positions/raw |

- 「事务成功后才记录应用」：`ledger._apply_unapplied_fills` 在 `conn.commit()` 之后才填充并返回 `applied_fills`/`quarantined_fills`（含 order_id/code/side/qty/price/commission/fill_id，限白名单）；`refresh_broker_state` 把已成功 `storage.update_order` 的增量放入 `order_updates`；observer 仅消费这些返回，不在 SQL 执行前后凭意图发 `applied` 事件。异常/回滚时函数抛出，观察者不写任何 `fill.applied`/恢复成功事件；中断后没有 `run.summary`/终态事件，health 依据进度缺失与真实进程/锁判定未完成，不伪造终态。

### 2.4 `status` 增量 health（KR2）

在生命周期记录增加两个**只由主线程同步更新**的字段（`ActiveRun.update` 白名单扩展 `progress`、`observability`，随后 `_public_payload` 兼容旧记录无字段）：

```json
"progress": {
  "schema": 1, "run_id": "...", "trade_date": "2026-12-26",
  "started_at": "09:25:01", "loop_started_at": "09:25:02",
  "tick_seq": 12, "cycle_started_at": "10:01:03", "cycle_started_mono_ms": 1823012,
  "stage": "prep|sell|buy|reconcile|sleep|wait|final|starting|ended",
  "stage_started_at": "10:01:04", "last_loop_at": "10:01:05",
  "waiting": {"reason":"slot_sleep|pre_open|lunch|non_trading|prep","until_at":"10:02:01"},
  "last_cycle_duration_ms": 812, "last_schedule_delay_ms": 120,
  "last_success_at": "10:01:05", "last_error_at": null,
  "consecutive_failures": 0, "error_total": 0, "recovery_count": 1,
  "last_recovered_at": "09:41:00", "last_error": {"code":"...","phase":"...","at":"...","message":"≤120 脱敏"},
  "by_error_code": {"broker_unavailable": 2}, "clock_ok": true, "clock_skew_ms": 0
}
```

- 进度只在主循环边界（tick 开始/阶段切换/等待开始/等待返回/cycle 结束/摘要）更新，**不启动旁路线程**、不以 `updated_at` 或旧 `.log` mtime 作为进度证据。时间由主循环同时记 `wall`（`infra.clock.now(SHANGHAI)`）与 `time.monotonic()`；若相邻等待/周期的墙钟差与单调钟差偏离 >5s，记 `clock_ok=false`、`clock_skew_ms`，事件 `clock.anomaly`（error/warn），status 不再据此推断健康/stalled。`status` 使用自身可信 `clock_obj`（默认 `infra.clock.now(SHANGHAI)`）与记录时间比较，仅作只读计算。
- `status` JSON 新增 `health` 对象（既有顶层/嵌套键保留，旧记录无新字段时 `health.available=false,status=legacy_unknown`，`log_tail/log_path` 照旧，不报错）：

```json
"health": {
  "schema": 1, "available": true, "status": "healthy|waiting|waiting_market|first_cycle|stalled|clock_anomaly|process_dead|ended|unknown|legacy_unknown",
  "progress": {"cycle":12,"stage":"buy","last_loop_at":"...","last_success_at":"...","waiting_until":"...","schedule_delay_ms":120},
  "error": {"last":{"code":"...","at":"...","phase":"...","message":"..."},"total":2,
            "by_code":{"broker_unavailable":2},"consecutive_failures":0,
            "last_recovered_at":"09:41:00","recovery_count":1},
  "blocking_reasons": ["reconciliation_block","market_data_unavailable"],
  "clock": {"status":"ok","skew_ms":0,"checked_at":"..."},
  "log": {"available":true,"event_log_path":"...events.jsonl","size_bytes":1234,
          "rotated":1,"corrupted_lines":0,"truncated":false,
          "estimated_dropped":0,"estimated_write_failed":0,"queue_dropped":0,
          "last_write_error_at":null,"status":"ok|missing|anomaly|legacy"},
  "reasons": ["..."],
  "permissions_stale": false
}
```

- 判定语义（全部只读、有界）：
  - `ended`：生命周期有效状态为 `stopped/completed/failed`，保留终态/最近成功/最近错误；不更改既有终态权限 false。
  - `process_dead`：有效生命周期为 `stale`（进程死/锁或租约未持有/损坏），直接沿用既有 `_evaluate` 证据，不报告 healthy。
  - `clock_anomaly`：`clock_ok=false` 或记录 progress 时间戳落在未来 >60s / `now_ms + 60s < last_progress_ts`（时钟回拨/损坏）；此时不推断 stall/healthy。
  - `first_cycle`：`ready/running` 但 `tick_seq==0` 且距 `loop_started_at` 未超过启动宽限（`max(60s, 2*poll_seconds)`）；超过则 `stalled`（首轮卡住）。
  - `waiting_market`：当前处于开盘前/午休/已收盘/非交易日的真实时段，且 `waiting.until_at` 在未来宽限内或 `trading_day` 已确认非交易日/未确认；只展示市场等待原因，不因无交易判 stall；`blocking_reasons` 同步体现。
  - `waiting`：正常槽位休眠/前置等待中，`now <= waiting.until_at + grace`（grace=`max(15s, poll_seconds)`）；无 `waiting` 且处于活跃阶段时用 `stage_started_at`：I/O 未超过 `stall_threshold=max(180s, 3*poll_seconds, 2*poll_seconds+60)` 视为推进中（`healthy` 若上一 cycle 成功）；等待过期同样不超过分钟级上界，等待不掩盖本轮失败；
  - `stalled`：活跃阶段超过阈值、或正常等待已超过 `until_at + grace`、或首轮超过宽限；给出 `reasons`（stage/耗时/最后成功/最后错误），不凭 `updated_at`；
  - `unknown`：进度/时间/记录不自洽（非旧记录，如缺关键字段/字段类型异常）；`legacy_unknown`：旧记录/无新日志字段，兼容展示但 `available=false`。
- 错误/成功/恢复口径：cycle 成功 = 该 cycle 正常返回且 `result.errors` 为空、无新 `tick_errors`、无 `session.refresh_error`、无 `strategy_runtime_error`/策略报错，且本轮行情非 `unavailable/partial/stale`（正常无信号/合法空池/停牌/被阻断/等待不是失败，只进 `blocking_reasons`/warnings）；失败 cycle 均以 error 级 `error.runtime` 记录（单次 `--level error` 可查，健康单轮 `degraded`），增 `error_total`/`consecutive_failures` 并写 `last_error`（安全错误码，短消息只存安全标识，不落任意异常/策略/配置文本）；下一次成功更新 `last_success_at`，若此前连续失败>0 则 `last_recovered_at=now`、`recovery_count+=1`、重置连续重复去重并写 `health.recovered` 事件（`last_error_code` 在字段白名单内，不产生伪 `dropped_fields`）；`by_error_code` 保留 top 10。去重仅合并连续重复（不按递增参数），故障→恢复→同故障→恢复保留两次独立完整记录；预算/队列丢弃不记入去重允许重发；`log.anomaly` 不复用 `dropped_cycle_budget` 为 `corrupted_lines`。
- **不误导交易许可**：health 是诊断字段，不单独赋予任何权限，且**不覆写既有业务权限字段语义**；`_public_payload` 保持既有「非 running/非 ready 强制 false」与业务计算，仅在诊断陈旧/异常时置 `health.permissions_stale=true` 并在 human 输出显眼提示「健康状态为诊断，不代表允许交易」；`logs`/日志内容不影响权限计算。health 额外输出运行时长、`progress.last_cycle_duration_ms`、活动统计（本轮去重非 skipped 委托、commit 后唯一 applied fill/成交量；当前在途来自既有视图，不新增 DB/Broker 访问；缺数据 None 与 0 区分）及账户/行情/对账结论；hard 失败条件含本轮行情异常/策略报错。
- 有界只读：`_public_payload` 不 mkdir、不取 token、不构造 provider/broker；日志检查只用 `lstat`（拒绝符号链接/非普通文件）与最多读尾部 8 KiB / 前 4 KiB（限 50 行）判断缺失/损坏/截断/轮转文件大小，不扫描全文件、不写任何内容；活跃 run 读到未闭合的末尾行按「正在写入」忽略，不误计损坏，只有完整行非法 JSON/UTF-8/schema 才计 `corrupted_lines`，终态 run 的未闭合尾行才标记截断/异常；旧 `.log` 尾行 `log_tail` 逻辑（4 KiB/8 行）保持。human 输出在既有字段后新增「健康/进展/最近成功/最近错误与累计/连续失败与恢复/当前阶段/阻断原因/日志异常」行；旧字段顺序/键不变。

### 2.5 `sim-trade logs` 只读查询（KR3）

CLI（`cli.py` 的 `sim-trade` 子命令新增 `logs`，parser flags 固定）：

```text
dragon-quant sim-trade logs [--account-id ID] [--run-id RUN_ID | --date YYYYMMDD|YYYY-MM-DD]
                            [--level debug|info|warn|error] [--event NAME]...
                            [--order-id N] [--tail N] [--follow] [--json]
```

- 解析规则：`--account-id` 缺省同 `status`（只读解析有效 `account_id`，不校验/输出 token，不构造 provider/broker）；`--date` 归一化为 `YYYYMMDD` 严格校验；`--run-id` 严格 `[A-Za-z0-9_.-]{1,64}`（默认在账户+日期范围内选最近 run：事件文件名按日期/最近 mtime + run_id 稳定排序，不跨账户扫描）；`--level` 为最低级别（`debug<info<warn<error`，默认 info）；`--event` 可重复，OR 精确匹配事件名；`--order-id` 正整数，匹配 envelope `local_order_id` 或 `data.local_order_id/fill_id` 对应的本地订单关联（只读日志字段，不查 DB、不推断跨账户归属）；`--tail` 默认 100、范围 1–1000，过滤后取尾部，返回 `has_more/truncated`。
- 输出：非 follow 的 `--json` 返回单对象 `{ok, account_id, account_key?, run_id, trade_date, events:[...], meta:{data_available,matched,returned,has_more,corrupted_lines,rotated_files,truncated,scan_limit_hit,legacy_log_path?}}`（`account_key` 可选脱敏键，绝不含 token/原始报文）；human 每条一行 `ts level event tick/order 摘要`，无数据打印「无事件日志数据」且 `exit 0`；`--follow --json` 输出 NDJSON：事件行 `{"type":"event",...}`，结束带 `{"type":"summary",...}`；human 逐行打印，Ctrl-C 清理后 `exit 130` 无栈。错误参数/路径安全/权限错误非零（2/1），查询无数据/损坏/截断仍 `ok=true` 退出 0 并带 meta 告警。
- 安全与健壮性：只从 `lifecycle.account_key(account_id)` + 严格日期/run_id 构造路径，禁止 `..`、绝对路径、通配符和目录递归；打开前 `lstat` 检查父目录链/文件不是符号链接且是普通文件，POSIX `os.open(O_RDONLY|O_NOFOLLOW)` + `fstat` 复核，拒绝越界/符号链接；跨账户：只搜索请求账户的 key 文件，若 `run_id` 属于其他账户不会命中也不探测其他目录/不报存在性；无数据返回空；损坏（非法 UTF/JSON/schema/超长行）逐行跳过计 `corrupted_lines`，不崩溃；截断/超大文件按 4 KiB 行上限、16 MiB 扫描上限停止并置 `truncated/scan_limit_hit`；轮转读取 `.1` 后当前文件，follow 轮询监测 inode/size：轮转时读完旧 inode 再开新当前文件、截断同 inode 复位 offset 并输出 `stream_reset` 元事件；follow 在所选 run 变为终态（只读生命周期记录）且读完尾部并静默宽限（1s）后退出，不因无日志/记录缺失死循环；Ctrl-C 正常退出。全程不写入/不 mkdir/不清理/不改状态/不建 provider/broker/不调用券商/不触发重试或恢复；日志查询结果绝不反馈到下单/门禁。
- 兼容：旧 `.log` 与现有 `status.log_tail` 不改；旧 run 无新事件文件时 `data_available=false`（meta 可给出旧 `log_path` 提示），不解析旧文本冒充结构化事件；`run --json` NDJSON 格式/字段不改（如需暴露 `run_id/observability` 仅新增键）；`import`/`-h`/`check`/`status`/`dry-run` 路径不实例化 writer、不创建目录/文件。

## 3. 文件范围、实现顺序与文档同步

| 文件 | 改动（仅方案，不编码） |
|---|---|
| `dragon_quant/sim_trade/observability.py`（新增） | schema/白名单/脱敏、`RunObserver`/`NullObserver`/异步 writer、轮转/计数/清理、`event_log_path`、只读 `query_events`/`build_health`；只依赖标准库/`infra.clock`/`infra.storage.paths`，不 import `lifecycle/main`（路径/租约/记录由调用方注入），纯函数便于隔离测试 |
| `dragon_quant/sim_trade/main.py` | `_Session.observer` + `run_sim_trade(observer=...)` 注入；主循环/`_execute_tick`/`_send_batch`/`_maybe_prep`/`_poll_prep_job`/`_report_lifecycle`/摘要钩子；主线程 `progress`/`observability` 写入既有 update；once 临时 run_id；错误/成功/恢复计数；不改交易/门禁/策略/输出语义 |
| `dragon_quant/sim_trade/lifecycle.py` | `event_log_path` 同目录路径规则；`ActiveRun.update` 允许 `progress`/`observability`（不改变控制失败语义）；`_public_payload` 只读 `health` 与 `permissions_stale` 诊断标记（不覆写业务权限）；`status_account` 只读有界日志检查；`start_run`/`begin_foreground` 注入点与启动失败最小事件；不删旧 `.log` 逻辑 |
| `dragon_quant/sim_trade/worker.py` | 握手/配置/启动失败安全事件；成功后创建 observer 传入 `run_sim_trade`；`finally` 有界 `close()`/lease 顺序保持；不改变退出码/控制丢失失败关闭语义 |
| `dragon_quant/sim_trade/ledger.py` | `_apply_unapplied_fills` commit 后追加返回 `applied_fills/quarantined_fills`（白名单字段）；`refresh_broker_state` 追加 `order_updates`（实际成功本地状态变更）；不动 SQL/表结构/撮合与恢复语义 |
| `dragon_quant/cli.py` | `sim-trade logs` parser/usage/epilog（默认 help/参数校验，不增加顶层命令） |
| `dragon_quant/commands/sim_trade.py` | `_handle_logs` 只读调用；`_handle_status` human 输出 health；既有 JSON 仅增量键；参数错误退出码约定 |
| 测试 | 新增 `tests/test_sim_trade_observability.py`（必要时按主题拆分）；扩展 `test_sim_trade_lifecycle.py`/`test_sim_trade_cli_integration.py`/`test_sim_trade_live.py`/`test_sim_trade_round3.py`；新增 e2e `test_sim_trade.py` 的 `sim-trade logs` help/只读用例；更新 `tests/e2e/coverage-map.json`（parser 90 节点/22 顶层，新增 `sim-trade logs` 节点与测试映射）及计数断言/文档 |
| Skill/文档 | 见第 4 节同步计划 |

实现顺序：1) `observability.py` 白名单/writer/query/health 纯函数与单测 → 2) `ledger.py` 追加 commit 后返回字段与测试 → 3) `main.py` 注入/事件/进度/计数 → 4) `worker.py`/`lifecycle.py` 启动与终态/status health → 5) `commands/sim_trade.py` + `cli.py` logs → 6) e2e coverage-map/计数、Skill/README/owner 文档同步 → 7) 回归与故障矩阵。

## 4. Skill / README / owner 文档同步计划（实施时同一 commit）

- Owner 文档 `docs/agent/trading.md`：sim-trade 段新增事件 JSONL 路径/格式/保留/失败可见、status `health` 字段、`permissions_stale` 诊断（不覆写既有业务权限）与活动统计、`sim-trade logs` 参数/只读/安全/退出语义；保持旧 `.log`/JSON/NDJSON 兼容说明。
- `docs/agent/development.md`：覆盖映射计数由 89/22 更新为 90/22（新增 `sim-trade logs` 节点）；如 package/Skill 版本策略因新增 T0 路由需调整，按该文档规则同步并在交付记录。
- `README.md`：sim-trade 快速使用加入 `sim-trade logs` 示例、status health 说明、事件日志位置与 30 天保留/仅自身清理边界。
- Skill：`skills/dragon-quant/references/sim-trade.md` 增补只读 `logs` 查询/健康解读与「日志不驱动重试/不改许可」；`references/commands.md` 路由表新增 T0 `sim-trade logs`（唯一命令真源），`references/safety.md` 将 `logs` 列入 T0 只读白名单；必要时按 `SKILL.md` 路由与 `docs/agent/development.md` 版本规则同步（不在方案阶段改 Skill 文件）。
- 其他 owner：`docs/agent/architecture.md` 仅当命令导航链/公共入口表需要列出新子命令时补一行；不新增第二份路由表，根 `AGENTS.md` 无须改（无跨模块硬约束变化）。

## 5. 测试矩阵与命令（实施阶段执行；本阶段不运行交易/全套测试）

| 测试域 | 隔离 fixture/注入 | 关键断言 |
|---|---|---|
| 脱敏/白名单/体积 | 临时 `DQ_DATA_DIR` + fake clock + 注入 fake observer；已知 token/账户名/`config`/raw 报文/异常栈/超长字段 | 事件文件无 token/账户明文/配置/raw/traceback；白名单外键丢弃计数；单行≤4KiB、列表/字符串截断；客户端/错误消息按值脱敏；`account_key` 文件名一致 |
| 事件覆盖/事务边界 | fake broker 故障注入（超时/空回执/非法回执/拒绝/部分成交）、可控事务失败、fake clock/sleep | 启动失败、loop/cycle 起止耗时/调度延迟、wait/prep、行情降级、无信号/被拦截、委托 skip/sent/rejected/unknown、实际成交 `fill.applied` 仅在 commit 后、隔离/对账、启动恢复、停止/异常退出/总结；`kind` 区分意图/事实/应用；`tick_seq+local_order_id` 可关联；事务回滚无 applied；被杀/异常无伪造终态 |
| 有界 IO/失败可见/去重 | 满队列/慢写/只读目录/磁盘写失败/fake writer；重复同一诊断多 tick | `emit`/`close` 有界且不抛；交易/stop 路径不因日志阻塞；`queue_dropped/write_failed/rotation_failed/suppressed` 计数在 status/摘要/记录可见；重复告警合并；轮转 4MiB/总 8MiB 上限 |
| 保留清理 | 多账户/旧 `.log`/活跃租约/当前记录/30 天边界/符号链接 | 仅删本账户已结束 `.events.jsonl(.1)` 且 >30 天；不删旧 `.log`/活跃/其他账户/链接；清理有界、失败可见；status/logs/check/dry-run 零清理零写入 |
| 兼容/回归 | 旧 record 无 progress/observability；旧 `.log`；旧 JSON/NDJSON golden；foreground/once/managed/dry-run | 旧 status 字段与 `log_tail` 保留、health `legacy_unknown` 不报错；旧 `.log` 不迁移不改；JSON/NDJSON 既有键不变；dry-run/check/status/import/help 零新增文件目录；三种实际运行均产生按账户+run 隔离事件 |
| health 状态机 | fake clock（回拨/跳变/超时）、fake 生命周期锁/租约/pid、可控主循环卡点 | healthy/waiting/waiting_market/first_cycle/stalled/clock_anomaly/process_dead/ended/unknown/legacy；午休/盘前/非交易日不误报 stall；连续失败→恢复计数/时间；异常 health 仅 permissions_stale 诊断且不覆写业务权限；大文件 >8KiB 跳过窗口残行/损坏日志仅尾部有界读取；不靠 `updated_at` |
| logs 查询/安全/follow | 临时日志文件、损坏行、截断/轮转/inode 变化、符号链接、路径穿越/非法 run_id/date、跨账户 run_id | 默认最近运行、run_id/date/level/event/order-id/tail、JSON/human/NDJSON follow；跨账户不泄露/不探测；符号链接/穿越拒绝；无数据/损坏/截断安全退出；follow 轮转/截断/终态退出/Ctrl-C 无栈；日志不影响交易/无重试；help/import 零写 |
| e2e/契约回归 | 既有 test harness fake provider/broker、coverage-map、architecture rules | 更新 90/22 计数与 `sim-trade logs` 节点映射；`sim-trade` 生命周期/停止失败语义/账本/CLI 集成/round3/live 测试通过；golden 只在批准行为变化时更新（本设计不改现有 stdout golden） |

实施阶段验证命令（示例，届时按 `.venv` 实际环境执行并记录输出）：

```bash
.venv/bin/python -m pytest dragon_quant/tests/test_sim_trade_observability.py -q
.venv/bin/python -m pytest dragon_quant/tests/test_sim_trade.py dragon_quant/tests/test_sim_trade_lifecycle.py dragon_quant/tests/test_sim_trade_cli_integration.py dragon_quant/tests/test_sim_trade_live.py dragon_quant/tests/test_sim_trade_round3.py -q
.venv/bin/python -m pytest dragon_quant/tests/e2e/test_coverage_map.py dragon_quant/tests/e2e/test_sim_trade.py -q
.venv/bin/python dragon_quant/tests/e2e/harness/runner.py --self-check
.venv/bin/python -m pytest dragon_quant/tests/e2e/test_harness_safety.py dragon_quant/tests/e2e/test_architecture_rules.py -q
git diff --check
```

（最终验收前按根 AGENTS.md 决定是否跑全量离线 E2E；本阶段方案只做文档/源码参照验证，不执行交易命令、不触碰真实账户/数据目录。）

## 6. 风险、回退与阶段 2 验证

- 主要风险与缓解：
  1. 日志 IO 影响交易/stop → 单写者+有界队列+非阻塞 emit+close 0.5s 上限+所有异常吞并计数；writer 不持账户锁；关闭顺序仍在资源清理/终态发布语义内，不改变既有 `finish`/lease 顺序。
  2. 敏感信息泄露 → 字段白名单而非黑名单、已知 token 按值替换+`redact_text`、账户明文替换为 hash key、不记录 raw/配置/参数/traceback、日志文件 0600/目录 0700、logs 只读安全路径。
  3. status 健康误判/误导 → 不依赖 `updated_at`/旁路线程；显式主循环进度+墙钟/单调钟校验；等待/午休/盘前/非交易日不误判；异常健康仅 `permissions_stale` 诊断提示并保留既有业务字段语义；旧记录 `legacy_unknown` 只读兼容。
  4. 轮转/清理误删或 follow 卡死 → 文件名严格 account_key+日期+run_id 正则，只清理已结束且 30 天本账户事件文件，不碰旧 `.log`/活跃租约；follow 有终态+静默退出与 Ctrl-C，损坏/截断跳过计数。
  5. 生命周期记录膨胀/写入竞争 → `progress/observability` 只放定长摘要/by_code top10，随既有 tick update 合并写，不新增 DB 或第二次控制写；旧控制失败语义不变。
- 回退：本设计无 DB schema/迁移，新增模块与 CLI 子命令可整体 revert；旧 `.log`、生命周期记录、JSON/NDJSON 协议保持向后兼容；若需紧急降级，仅停止调度 `observer`（注入 `NullObserver`）即可恢复旧行为，遗留 `.events.jsonl` 不被旧代码读取且不影响旧控制/账本；回退不触碰真实账户数据/委托。
- 阶段 2 验证（本节点实际执行）：源码对照（上述 `main/lifecycle/worker/ledger/cli/commands/scan.logger` 行号与接口）、文档引用/路径与空白检查、`git diff --check`、仅新增本文件的 `git status` 检查；不运行交易、不跑全套测试、不修改代码/配置/Git。

## 7. Main 验收要点

- 代码实现前确认本方案的事件目录覆盖 KR1 全部场景、`fill.applied` 仅在 commit 后、异常不伪造终态、字段白名单/脱敏/容量/重复告警/30 天仅自身清理与旧 `.log`/JSON/NDJSON 兼容。
- 确认 KR2 status `health` 的进度来源、时钟/等待/首轮/卡住/进程死/旧记录/日志异常语义及「健康不赋予/不误导交易许可、不覆写既有业务权限」的 `permissions_stale` 诊断规则。
- 确认 KR3 `sim-trade logs` 的参数、默认最近运行、跨账户/路径/符号链接/截断/损坏/轮转/follow 退出与只读零写入契约。
- 确认文件范围不越界（不改 BS 参数/账户门禁/交易逻辑、不接 Web/通知/自动恢复）、测试矩阵与文档同步计划、e2e coverage 90/22 计数更新及回退路径。

## 8. 阶段 3 实现记录（2026-12-26）

按 main 验收决策实施并同步 owner 文档/Skill/E2E 覆盖计数（90 parser 节点/22 顶层）：新增 `sim_trade/observability.py`；接线 `main/lifecycle/worker/ledger/commands/cli` 与针对性单测、E2E、coverage-map、README、`docs/agent/{trading,development}.md`、`skills/dragon-quant`、`BS_SIM_TRADE.md`。实现与方案差异按 main 决策：`health.permissions_stale` 仅诊断提示、不覆写既有业务权限字段；连续失败≥3/未解决对账判 `unhealthy`、单轮 `degraded`、活跃交易期超过 180s 无进展判 `stalled`；`--order-id` 仅精确匹配 `local_order_id`（不误用同数值 `fill_id`）；伪代码按真实实现简化（如 follow/health 细节），未改变范围外交易逻辑、DB schema、依赖与全局治理文件（根 `AGENTS.md` 仅同步 parser 节点计数）。


## 9. 阶段 3 验收返修（round 1）

- 状态观测完整性：`health`/人读补充运行时长、`progress.last_cycle_duration_ms`、本轮唯一非 skipped 委托/已 applied 唯一成交/成交量、原视图在途与账户/行情/对账结论（None 与 0 区分，不新增 DB/Broker 访问）；阶段边界经 `ActiveRun.publish_progress` 有界发布进展（短锁、失败不改控制状态、发单临界点不写）；单轮失败用 error 级 `error.runtime` 且健康 `degraded`，行情 `unavailable/partial/stale` 与 `strategy_runtime_error` 计失败不虚假恢复，等待不掩盖失败；活跃期 >180s（且 `poll_seconds>60` 按分钟上界）判 `stalled`；等待后时钟倒退两分支均记录 `clock_anomaly`。
- 日志健康/去重/并发：`_inspect_event_log` 对 >8192 字节跳过窗口首段残行、活跃半行忽略/终态半行标截断，读取异常/截断/写失败/丢弃/序列化/初始化失败不被重写为 ok；`_dedup_seen` 改为连续合并+成功恢复重置且不按递增参数去重，预算/队列丢弃后可重发；`_pending` 在 put 同一锁内维护；`health.recovered.last_error_code` 在字段白名单（正常 producer `dropped_fields=0`）；`log.anomaly` 不再复用 `dropped_cycle_budget`。
- 读路径安全：事件解析类型/非有限值/嵌套异常安全跳过计数；查询/跟随/健康统一核对 `account_key/run_id/trade_date` 并做白名单字段投影/脱敏；健康读取检查父目录链符号链接；新增自由文本与控制码只用安全码/可信短消息；健康结论文本脱敏短账户/端点/路径；伪造行不能透传账户/token/raw。
- follow：初始保留 cursor 与半行，`out` 回调追加/跨块续写不丢不重；初始筛选与 `matched/returned` 同语义；无文件且当前活跃 starting/running 且日期/run 匹配时绑定该 run 等待文件出现（不跟旧文件），支持超时/终态宽限/CTRL-C；无活跃实例且无文件直接空 summary。
- 终态与失败：终态事件在 `lifecycle.finish` 成功后确认（失败只发 `persisted=false` 的 `finalize_failed` 并如实返回失败，不报 completed/stopped）；启动/非 BrokerError/cleanup 失败计入 `health.error` 并显示失败终态；异常路径 flush/close 移出账户锁；日志失败不改交易语义。
- 回归与文档：新增观测性回归覆盖 >8KiB 正常日志、部分/损坏/读取异常、单次失败 error 级查询、多轮故障恢复、伪造行投影、follow 半行/追加/活跃等待/超时、终态 finish 失败、非 BrokerError/cleanup 失败、阶段发布、时钟倒退两分支、预算/队列重试与 pending；受管 fake sidecar 集成补强 CLI start→status/logs→stop 同一 run_id/旧 run 不串号断言；同步 `docs/agent/trading.md`/`architecture.md`、根命令用法 `logs`、测试与 Skill 文档。
