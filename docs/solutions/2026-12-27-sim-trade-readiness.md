# sim-trade 账户优先启动与显式仿真账户确认（2026-12-27）

> **历史记录说明（superseded，2026-12-31）**：本文保留 2026-12-27 的方案与验收记录；其中按 Dockerfile 重建旧 Docker 镜像的步骤已随 Docker 部署路径退役，当前部署请遵循 [sim-trade sidecar 部署指南](../guides/sim-trade-setup.md)（Windows 原生自动安装 / macOS SSH）。

## 关键结果（KR）
- **KR1 授权**：保持 fail-closed 与可信 SDK 渠道证据；为已知 SDK 限制
  （`sdk_no_trusted_channel_type_api`）增加操作者显式本地确认绑定
  （`account_id`/`strategy_id`/`endpoint` 精确三元组），`check`/账本/生命周期/
  sidecar 全链路区分「证据已验证」与「授权允许交易」。
- **KR2 启动就绪**：真实 `once`/前台 `run`/受管 worker 在本地配置/时间、账户锁
  与生命周期控制/停止门禁后，先连接一次并严格校验账户身份、资金、持仓、委托、
  成交原始容器，再解析/冻结策略运行时、查交易日历/行情或启动前置；失败不触网、
  不写账本、不 ready、不发单并释放资源。首次账本同步仅在时效内复用启动快照，
  发单前仍重新查询重验。
- **KR3 兼容与文档**：保留 `--strategy`/`--workspace`/`--config`、快照冻结与
  生命周期校验；更新 owner 文档/skill/README，并保留原历史核查记录；不触真实
  账户、不提交、不部署（由 main 验收后执行）。

## 设计与数据流

```mermaid
flowchart TD
    A[CLI/worker 真实 run] --> B[本地配置/时间校验]
    B --> C[账户锁 + 生命周期所有权/停止门禁]
    C --> D[broker.connect 一次]
    D --> E[trust: SDK 证据 + 精确确认绑定]
    E -->|未授权/实盘/不匹配| X[AccountSnapshotError]
    E --> F[snapshot.query/validate: cash + positions + orders + executions]
    F -->|RPC 失败/畸形/身份不符| X
    F --> G[延迟解析/冻结策略运行时]
    G --> H[交易日历/行情/前置/账本]
    X --> R[记录结构化诊断/关闭 broker/释放锁与租约]
```

```mermaid
sequenceDiagram
    participant H as Host
    participant C as Config
    participant B as SidecarBroker
    participant S as Sidecar(gm)
    H->>C: load_config(env/CLI/file)
    C-->>H: effective tuple + confirmed binding?
    H->>B: connect (携带精确绑定)
    B->>S: login(inputs + simulation_binding)
    S->>S: 校验绑定三元组 vs 登录输入 + 返回资金账户
    S-->>B: simulation_evidence(known unverified) + capabilities
    B->>S: get_cash/positions/orders/executions
    S-->>B: 原始容器（缺失/畸形原样上报）
    B-->>H: 授权/证据/严格快照
    Note over H: 通过前不查日历/行情/不加载策略/不写账本
    H->>B: 发单前 fresh refresh + recheck
    B->>S: order_volume (仅一次)
    S->>S: 再次复核证据/绑定 + get_cash 账户 ID
```

### 设计要点
- 复用既有 broker 适配器 seam（`BrokerPort`/`JimengSidecarBroker`）与宿主显式
  `simulation_authorization` 参数；broker 自有 getter 只返回由本地配置派生的绑定，
  不把 sidecar 响应声明当授权。
- 复用 `trust.evaluate_simulation` 作为唯一评估入口，新增字段面向前向兼容；
  `public_simulation_evidence` 继续只输出稳定原因码与白名单字段。
- `sim_trade/snapshot.py` 抽取启动与 `check` 共用的四类原始查询/严格校验器，
  复用 ledger 的逐项校验函数；`ledger.refresh_broker_state` 支持传入已校验
  `prefetched` 与同一次仿真校验结果，避免首次同步重复 RPC。
- 配置绑定纳入既有受 `config` 资源锁保护的原子合并写入；生命周期与 worker
  复用 frozen 记录机制冻结授权身份，旧记录缺省未确认。
- sidecar 保持独立协议门禁：自身校验 login 绑定、重复 login 拒绝、下单前复核
  资金账户与绑定；通过 `configured_simulation_account_v1` 能力做版本协商。

### 取舍
- 仅靠 SDK 证据会因真实 gm 3.0.194 无公开渠道类型映射而永久阻断已由用户确认
  仿真的单配置账户；伪造或按账户名猜测证据不可接受。显式本地三段绑定把操作者
  授权与 SDK 观察分离：公开字段仍如实报告 `verified=false`，但明确暴露授权来源，
  任何实盘矛盾/错账号/畸形结构仍 fail-closed。
- 启动快照短时复用减少首次重复 RPC；超时/发单前必须重新查询，避免长时间等待后
  用陈旧快照决策。

## 测试与交付边界
- 新增/更新隔离测试见 `dragon_quant/tests/test_sim_trade_readiness.py`，覆盖配置
  确认与原子失效、公开证据/授权分离、sidecar 假 SDK 独立门禁、旧能力门禁、启动
  失败顺序与锁释放、快照时效与发单前重验、生命周期/worker 授权不匹配；执行
  `DQ_TEST_ALLOW_REAL_DATA=0 .venv/bin/python -m pytest dragon_quant/tests/test_sim_trade*.py dragon_quant/tests/e2e/test_sim_trade.py dragon_quant/tests/e2e/test_coverage_map.py dragon_quant/tests/test_skill_content.py dragon_quant/tests/test_skill_routes.py -q`。
- 真实终端连接、显式确认实际账户、镜像重建、CLI 安装与部署验收由 main 执行。

## 主验收记录（2026-12-27）

- 定向测试由 main 独立重跑，254 项通过。执行节点报告相关测试 365 项通过，
  全量离线单测 3838 项通过、2 项跳过；另有两个已存在的失败，涉及 scan/storage
  的 sqlite3 导入与 AccountPage 的旧 `Promise.allSettled` 文本断言，main 已复现并核对基线源码。
- 独立只读审查通过，无未解决阻断项。
- 本机按 Dockerfile 重建 gm 3.0.194 Sidecar，确认四项协议能力，保留旧镜像标签供回退。
  从 HEAD 加本次运行时改动构建本地 wheel 并更新既有 pipx 虚拟环境，仓库中其他未提交任务的代码未纳入 wheel。
- 用户确认的既有模拟账户完成精确三元组绑定。安装目录外执行全局 `dragon-quant sim-trade check --strategy builtin:bs_optimized --json`，返回 `ok=true`、`identity_ok=true`、`simulation_ok=true`、`simulation_authorization=confirmed_config`；SDK 证据仍如实为 `verified=false`。资金及净值均为 100000 元，持仓、委托、成交计数均为 0，无 issues/diagnostics。
- 掘金交易日历只读查询确认 2026-12-28 为交易日。三种工作区策略的 descriptor 均有效，当前选择 `builtin:bs_optimized`。进程仍处于 stopped，无活动交易锁；未实际启动自动交易或发送委托，盘中行情与真实成交有待交易日验证。
