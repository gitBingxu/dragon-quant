# sim-trade 策略按需竞价采集（可选 `auction_optional`，2026-12-28）

## 目标与 KR

- **KR1 声明式按需采集**：`StrategyDescriptor.data_requirements`（字符串列表）显式 `auction_optional`；sim-trade 仅从当前生效冻结策略 `runtime.descriptor` 提取（不硬编码策略 ID、不读活动策略文件/猜源码/执行 explain）。未声明或旧策略保持原行为。
- **KR2 采集与排序/否决解耦**：09:25 起沿用既有后台 prep 管道、`run_auction(pool="prep", require_verified=True, cancel=...)`、`verify_auction_evidence`、协作取消/共享锁/批次复用。`mandatory`（`auction_ranking_enabled` 或 `auction_veto_enabled` 或原显式参数）保持严格门禁；`optional-only` 失败/部分缺失/锁忙/失效清晰降级、不阻断原允许的新买、不把 `failed_codes` 当阻断、不伪报采集成功，策略读取时缺证据跳过双证据预算上限；`off` 不采集。mandatory 与 optional 同开只执行一轮；`factor_ranking_enabled` 门禁独立生效。pending 可选任务不长期拦住主循环/once，停止/取消有界，避免请求风暴与回补过期决策。排序/否决、信号、仓位、成交、数据源、API 默认语义不改。
- **KR3 缓存与状态可信**：prep 身份加入数据需求与契约版本，隔离旧成功跳过记录；核验批次/请求/日期，失效有限重试；可选失败不持久冒充成功，旧库表结构不变。`status.business.prep`、监控与 `logs --follow` 分开展示采集、竞价排序、竞价否决、因子排序状态（如「竞价采集=策略按需·已核验 / 竞价排序=关闭 / 竞价否决=关闭 / 因子排序=关闭」），含失败/缺失/准备中/旧记录不编造；事件白名单兼容新字段；不把已入库等同于策略已消费/已降仓。默认关闭、dry-run、`buy/sell --live`、回测、`status/check` 不启动采集。
- **KR4 验证**：临时根隔离下覆盖冻结 descriptor→sim-trade 后台 prep→fake auction 采集与真实批次核验、旧缓存隔离、复用/失效、部分/失败/锁忙降级、有限重试与取消、mandatory/因子/默认关闭/dry-run 不放宽、状态/事件人读，以及本地 Astra 策略脚本。

## 设计动机

原先 `prepare_live_inputs` 只有「全局竞价排序/否决开」与「全关」两态：策略自己按需读取当日竞价证据（如 Astra 的双证据仓位上限）时，若全局开关保持关闭，sim-trade 不会自动采集；若打开全局开关又会改变排序/否决语义。本次把「**采集**」与「**全局排序/否决**」分离：声明只触发统一采集与核验，是否严格阻断新买仍由全局开关/必需门禁决定，监控分别如实展示。

```mermaid
flowchart TD
    A[strategy.json data_requirements 含 auction_optional] --> B[冻结快照 runtime.descriptor]
    C[全局 auction_ranking_enabled / auction_veto_enabled] --> D{模式判定}
    B --> D
    D -->|任一全局开| E[mandatory: 严格门禁]
    D -->|仅策略声明| F[optional-only: 降级不阻断]
    D -->|均无| G[off: 不采集]
    E --> H[既有后台 prep 管道]
    F --> H
    H --> I[run_auction pool=prep require_verified=True + 取消/共享锁/批次复用]
    I --> J[verify_auction_evidence 核验批次/请求/日期]
    J -->|成功| K[auction 快照入库 + day_prep 身份隔离]
    J -->|失败/部分/忙/失效| L[清晰降级 + 有限重试; 失败不持久冒充成功]
    K --> M[策略到达时点只读库证据; 缺证据跳过双证据预算上限]
    L --> M
    K --> N[status.business.prep / 监控 / 事件白名单分开展示]
    L --> N
    N --> O[竞价采集 / 竞价排序 / 竞价否决 / 因子排序 各自状态]
```

### 风险与缺失回退

- **可选失败**：不阻断原允许的新买，但 `auction_ok`/采集状态如实为失败/未核验，策略缺证据时按原样跳过双证据上限；必需因子门禁仍独立阻断。
- **缓存失效/旧记录**：身份含声明与契约版本，旧 skipped 成功记录不复用；批次被替代/失效只触发会话内有限重试，不无限请求风暴。
- **主循环不阻塞**：可选任务仍后台运行；买入窗口 pending 时纯可选采集不占住前置门禁，once/冷启动/挂起均有界取消，不补做过期决策。
- **兼容**：保留原 prep 字段与 `status/check`、dry-run、live/回测只读不采集语义；新增字段只增不改。
