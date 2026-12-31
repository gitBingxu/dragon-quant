# Astra 影子观察（sim-trade 显式启用）技术方案

日期：2026-12-30 · 分支 `feat/simu-account` · 阶段 2 技术方案（round-01 main 验收修订）
适用：`user:astra_with_data` 已冻结策略 A 的 sim-trade 前瞻观察；**不是实盘、不是策略推广、不是独立 OOS 结论**。

> main 已确认：独立受管观察进程、固定 A 指纹/参数、`logs --shadow` 查询入口、人类+JSON 查询、活跃进程开关不匹配拒绝替换。本修订进一步区分“配置错误”与“影子设施故障”、收紧时间因果与成交口径、补实际 A 已确认净值对照、统一帧/队列预算与行片段完整性、补方案自审与 main 验收记录。

## 0. 背景、目标与非目标

### 0.1 背景

研究交接 `docs/research/2026-12-29-astra-with-data-handoff.md` §1/§5 记录：正式策略仍是 A（MA5 回踩价格风险预算收紧），H+、S 只在隔离研究运行过，尚未做任何前瞻观察；原交接未完成项就是等待新完整交易日并记录 A/H+/S 的逐信号/替代成交/退出/净值。`docs/research/2026-12-30-astra-volatility-ranking-trend.md` §3 给出同刻择优 R（3 分容差）：表观改善只来自 12-09 单日单笔且相邻阈值方向不稳定，**R 也不满足升级为策略的条件**。本方案只建立前瞻**影子观察**，不推广、不切换 A、不把虚拟收益混同为券商实际收益。

当前正式 A 源码位于仓库外 `/Users/bing/dragon/strategies/astra_with_data/strategy.py`（只窄读，不改外部）。本方案核实：
- `strategy.py` SHA-256 `5bf358f38bcfea533af70270747f4ccc9afdac352caee4f2254be176e8512bed`
- `strategy.json` SHA-256 `04c2ab2a58ecd193b22642adc7bd312b92a28feb2e6e0fb08b6f019028092891`
- 默认参数 `{require_rising_ma5:true,min_score:50.0,max_open_gap:7.0,stop_loss_pct:-5.0,take_profit_pct:12.0,max_hold_days:5,max_positions:5}`，`params_hash=5e4c90764a5b1ce600b1b940d5c48be1f789c0a268262229aaf66a39c08317db`
- A 的 `evaluate_entry` 对 MA5 买点输出 `evidence.price_risk_triggered` / `distance_to_ma5_pct` / `price_risk_factor` / `price_capped_pct`；非 MA5 不写该字段。A 的 `evaluate_entry` 不读取 `ctx.account`。

### 0.2 目标

仅在显式 `--astra-shadow` 开启且配置预检指向固定冻结 A 时：在 A 的既有 sim-trade 进程旁建立**有界非阻塞观察旁路**；共享同一 `as_of` 的只读候选/行情与 A 原始信号，另建虚拟 A / H+ / S / R 四个各 10 万元、空仓起的独立模拟账户，跨日延续，记录逐决策差异、挂单/成交/退出、独立净值/收益/回撤、费用与依据，并提供只读人类/JSON 查询。A 继续是唯一能向券商发单的既有策略。**影子设施故障只降级影子并明确告知“仅 A 运行”，绝不阻止/拖慢 A 原运行。**

### 0.3 非目标与硬边界

- 不改 A 的交易规则、排序、参数、冻结快照、默认选择；不把 H+/S/R 写入正式策略、信号表、委托表或持仓表。
- 影子不接券商、不构造 broker、不调用任何券商 RPC、不发单、不写 `buy_sell_signals` / `sim_trade_*` / `dragon.db` / `assets.db` / 正式 cache / workspace 快照。
- 不做自动定时任务、部署、Web UI、策略切换、历史回填；不补历史行情、不做回测补录/时间穿越。
- 影子账本独立 SQLite，惰性创建，脱敏隔离；原库无迁移。回滚=关闭开关/停止影子，不删除历史记录。
- 默认关闭且关闭路径不产生新目录/文件/事件字段；`-h`/普通 import/`check`/`dry-run` 零存储副作用。
- 观测样本只作前瞻记录，不宣称统计显著或收益预测；不把虚拟 A 当券商实际 A；不使用成交额/换手冒充净值。
- 不引入新技术依赖：仅 Python 标准库与仓库既有 `sim_trade`/`review_account`/`workspace`/`infra.storage` 设施。
- 优先简单：不改现有公共费用 API（`execution.fee/fill_price/buy_quantity/apply_sell_fill` 签名与数值不变）和策略公共接口（`evaluate_entry/evaluate_exit`/`StrategyConfig`/`strategy.runtime` 接口不变）。

## 1. 关键结果（KR）与验收口径

| KR | 验收结果（可执行/可验证） |
|---|---|
| **KR1 开关贯通与错误分层** | `sim-trade start --astra-shadow`、`sim-trade run --astra-shadow`（含 `--once` 真实运行）默认关闭；True 时写入受管 worker 冻结记录并贯通 foreground run。**配置错误**（请求的策略/源码指纹/参数不是固定 A，或已有活跃进程的开关/策略/配置/授权不一致）在启动前明确拒绝，不启动/不替换。**影子设施故障**（worker 无法启动、握手/存储/队列/行情只读仓库异常、超时/崩溃）不阻塞 A 原启动门禁与首 tick，异步握手/有界积压/后台降级，明确告知“仅 A 运行，影子未就绪/已降级”，绝不假装影子 ready。`check --astra-shadow`/`run --dry-run --astra-shadow` 只读无副作用；同开/同关重复启动保持既有幂等/就绪语义。 |
| **KR2 四账户分歧、时间因果与独立核算** | 虚拟 A/H+/S/R 各 10 万元空仓起、跨日延续、独立持仓/挂单/现金/费用/净值/收益/回撤；只替换 A 的买点过滤/同刻择优，不复制引擎。严格按实际 `as_of` 与分钟 bar 时间因果决定下一可执行（下一可执行 bar 开盘起点严格晚于决策、bar 已确认且未被部分观察）；缺帧不跨越虚构成交；开盘/盘中/尾盘/午休/收盘/跌停卖受限有实例与测试。逐信号记录 A 原始信号、变体动作、最终选择/未成交原因、费用、候选来源日与写入时刻、受限原因、`valid_sample`、输入摘要；同输入/版本/配置可复现。空池与缺失区分；**补读/候选池不完整绝不替代开仓**。 |
| **KR3 幂等、隔离、可见性** | 重复/旧/冲突帧/重启同 scope/`--once` 重跑/多 run 单事务去重；缺帧/掉队/worker 超时崩溃重启/慢 IO/存储写失败/行情缺失与晚写回填全部显式降级计数并可见。worker 无 broker 对象/真实配置/凭证环境/交易入口；环境变量白名单、独立 SQLite 0600/0700、account_key 哈希。不宣称 OS sandbox，以实际进程/环境/模块/只读路径测试证明边界。 |
| **KR4 只读人类/JSON 查询** | 复用 `sim-trade logs` 加 `--shadow`/`--shadow-account`/`--shadow-scope`（不新增 parser 节点）：按账户/日期读独立库，给虚拟账户汇总/逐信号差异/挂单成交/退出/降级；**实际 A 单独区块**，只从同一账户既有已确认可用 `view` 脱敏读取已确认 NAV（不增 broker 查询、不用成交额当净值），写清观察起点、缺失与现金流限制。`--json` 稳定 schema；human 中文分节；无库不创建；旧 logs 行为/参数/输出/退出码不变。 |
| **KR5 文档/测试/门禁** | 本方案含 KR、接口、边界、Mermaid、模式动机、风险/取舍、真实存在/明确新增的验证命令；实现阶段确定性离线测试覆盖多日全链路、零额外 broker 调用、真实 A 路径等价/决策对齐、失败注入（配置错误 vs 设施故障）、时间因果实例、help/B1、CLI/worker 贯通、隐私/环境/模块门禁、兼容/覆盖门禁；不运行真实账户/网络测试。 |

## 2. 方案取舍与模式

### 2.1 选择：独立受管观察进程 + 异步握手 + 有界队列 + 独立账本

```mermaid
flowchart LR
    A["A 交易主进程<br/>唯一 broker 通道<br/>原启动/交易门禁不变"] --> T["tick 捕获器<br/>只读共享片段 / 纯内存"]
    T --> Q["有界队列<br/>帧数2 + 总字节1MiB<br/>drop-oldest + gap计数"]
    Q --> S["supervisor 线程<br/>异步 init/handshake / JSONL / watchdog"]
    S --> W["影子 worker 子进程<br/>白名单env / 无broker / 独立SQLite单写者"]
    S --> H["observer_health.json + run状态<br/>degraded / A-only可见"]
    W --> V["冻结 A 变体运行时<br/>A / H+ / S / R 策略包装"]
    V --> E["4 个独立虚拟账户<br/>TradingEngine + execution(原API)"]
    E --> L[("独立影子 SQLite<br/>sim_trade/astra_shadow/")]
    L --> R["只读查询<br/>sim-trade logs --shadow"]
    M["ShadowMarketReader<br/>只读存储+只读LiveMarketData<br/>持仓优先/限时限量去重"] --> W
    A -. "A 已读数据按需片段（不含credential）" .-> T
```

**模式与动机**
- **Observer + 异步 supervisor/受管子进程**：把可能慢的只读行情/策略执行/数据库写入与 A tick 隔离；父 tick 只做纯内存有限拷贝+`put_nowait`，无文件/网络/DB/外部 IO；设施失败只降级影子并通知 A-only，不改变 A 原有启动门禁和下单/退出。
- **Decorator/Wrapper（策略）**：`ShadowVariantRuntime` 包装同一份冻结 A 运行时，只覆盖买点过滤（H+/S）与同刻选择（R），退出委托 A；不改 `evaluate_entry/evaluate_exit` 公共签名，不复制规则。
- **Strategy（策略族）**：`VirtualA`、`HPlus`、`S`、`R` 实现同一 `ShadowVariantPolicy` 接口，主循环无四套 if/else。
- **Repository/Adapter**：只读行情仓库、独立账本仓储、只读查询模型；共享输入用不可变/深拷贝片段，避免共享可变 session/broker。
- **单一写入者 + 只读查询**：worker 是影子 SQLite 唯一写者；CLI 用 `readonly.open_readonly`，查询不建库/建表/migrate。

### 2.2 比较过的替代方案

| 替代 | 结论 |
|---|---|
| 同步 hook 在 A tick 内直接算四账户/写库 | 拒绝：慢策略/慢 SQLite/慢行情会阻塞或中断 A；无法满足设施故障旁路降级。 |
| 赛后从事件日志/研究缓存回放 | 只能做测试/审计参考，不能做前瞻：A 因无持仓/已买/卖出优先/禁买/过滤/早退未读数据，事后回放引入时点污染且无法记录真实下一可执行事件。 |
| 进程内线程共享 `session`/`LiveMarketData` | 拒绝：共享可变状态/GIL/死锁、线程无法有界杀死；难以隔离慢读与资源竞争。 |
| 复制 A 策略/复制整套引擎 | 拒绝：版本漂移与两套规则；改为包装冻结 A + 复用 `TradingEngine`/`execution`/`priority`/`strategy.runtime`。 |
| 新增 `sim-trade shadow` 子命令 | 不采用：`--astra-shadow` 挂既有 start/run/check，查询挂既有 logs，避免新增 parser 节点与覆盖图改动。 |

## 3. 配置错误 vs 影子设施故障、冻结身份与生命周期

### 3.1 两类失败必须分开

| 类别 | 判定 | 行为（启动前/运行中） | 可见性 |
|---|---|---|---|
| **明确配置错误** | 请求 `--astra-shadow` 但 selection/源码指纹/参数不是固定 A；已有活跃进程的 `astra_shadow` 开关/策略/参数/配置/授权不一致；`check --astra-shadow` 身份不匹配；`logs --shadow` 参数互斥非法 | **启动前明确拒绝**（`ok:false`/非零退出/`start_failed`），不新开进程、不连接/不发单、不替换已有实例；A 原本启动不受影响 | CLI/JSON 明确错误码（`astra_shadow_target_mismatch`/`source_sha_mismatch`/`params_mismatch`/`shadow_mismatch`/`shadow_check_ineligible`） |
| **影子设施故障** | 影子 worker 无法启动/导入失败、初始化/握手超时或报错、只读快照加载失败、存储打开/权限/磁盘/写失败、队列/序列化异常、worker 崩溃/超时/重启耗尽、只读行情/查询只读不可用 | **旁路有界降级，不阻塞、不终止、不改写 A 原启动门禁/首 tick/订单/退出码**；异步握手不等待；积压/丢弃/降级记录；重试后台有界；关闭有界 | 明确告知 **`a_only_running=true`、影子 `state=starting/degraded/unavailable`**（CLI 摘要、lifecycle `astra_shadow` 字段、`logs --shadow`、健康 sidecar、影子事件日志）；绝不报 ready |

- 配置预检在 `start_run`/`run_sim_trade` 前置只读完成（基于 selection、workspace 源码 SHA/params、已有 active record）；不触发 snapshot publish/DB 写/网络。
- 运行中影子设施失败不改变 A `ok/exit code/orders/business`；只在 A 既有输出追加可选 `astra_shadow` 状态字段（默认关闭不追加）。A 主流程清理/发布终态时对影子 `close()` 仅做非阻塞信号+极短有界等待（≤200ms），超时 kill，绝不让影子拖住 A 退出或终态发布。

### 3.2 目标身份（不以名称认定 A）

`astra_shadow/identity.py` 定义只读验证 `verify_astra_target(selection, strategy_ref, cfg)`（配置预检读 selection/source files，冻结后 worker 再校验 strategy_ref/manifest）：
1. `strategy_ref.strategy_id == "user:astra_with_data"` 且 source=`user`，冻结 snapshot 通过 `snapshots.verify_snapshot` + `snapshot_compatible`；冻结 manifest `files` 的 `strategy.py`/`strategy.json` SHA-256 精确等于 0.1 固定指纹，不得夹带未审阅 helpers/factors。
2. `strategy_ref.params_hash` 等于冻结参数 canonical hash，且等于 A 基线参数 hash `5e4c9076...`；参数覆盖拒绝 `astra_shadow_params_mismatch`。
3. 版本隔离：`target_identity_digest = sha256(canonical_json({strategy_id, files_sha, params, params_hash, sdk_version, toolkit_version, schema_version}))`，**不含绝对 workspace 路径/workspace_id/snapshot_id**：复制 workspace 导致 snapshot_id 不同但同文件 SHA+参数+版本视为同一目标；不同目标/程序/配置新 scope，历史不混。
4. `program_identity_digest = sha256(canonical_json({shadow_schema_version, shadow_program_version, target_identity_digest, effective_shadow_cfg_digest, variant_rule_versions}))`；`effective_shadow_cfg` 是 A 当前 `StrategyConfig` 脱敏 canonical dict（费用/滑点/rank 开关/最大持仓等，`initial_cash` 归一 100000）；变化新 scope。
5. 能力校验：worker 异步初验冻结运行时实例可构造、id/ref/params 自洽、descriptor `entrypoint=create_strategy` 且 `data_requirements` 含 `1d/5m`；运行期 MA5 信号要求 `price_risk_triggered` 严格 bool；缺失/非 bool 记 `capability_missing/risk_field_invalid`，不当 False、不计有效样本。因子排序开启（默认关）时只读因子不可用记降级（不伪造）。

### 3.3 CLI 与生命周期贯通

```mermaid
sequenceDiagram
    participant CLI as CLI 启动器
    participant LC as lifecycle
    participant A as A run_sim_trade
    participant SO as Observer 异步supervisor
    participant SW as 影子worker
    participant DB as 影子SQLite

    CLI->>LC: start --astra-shadow
    LC->>LC: 只读配置预检(固定A/参数/活跃实例开关)
    alt 明确配置错误
        LC-->>CLI: ok:false/mismatch（启动前拒绝）
    else 配置通过
        LC->>LC: frozen.astra_shadow=true; spawn A worker
        LC-->>CLI: 原 A 启动握手（不等影子）
        A->>A: 原账户校验/策略冻结/原交易门禁
        A->>SO: start_async(init 入队, 立即返回)
        par A 首 tick 与交易继续
            A->>A: 每 tick 纯内存片段+enqueue(不等待)
        and supervisor 异步
            SO->>SW: spawn白名单env + init
            SW-->>SO: ack/error（超时→degraded/A-only）
            SO->>DB: worker 单事务幂等
        end
        A->>SO: close信号(≤200ms等待)
    end
```

- `cli.py` 仅既有 parser 节点加选项：`start/run/check --astra-shadow`、`logs --shadow [--shadow-account all|virtual_a|h_plus|s|r] [--shadow-scope ID]`（`--shadow` 与 `--follow/--level/--event/--order-id/--run-id` 互斥，冲突明确退出 2）。
- `commands/sim_trade.py` 转发 `astra_shadow`；`logs --shadow` 在解析账户后、读事件日志前转 `query_shadow`；旧分支不变。
- `lifecycle.start_run(..., astra_shadow: bool=False)`/`begin_foreground(..., astra_shadow: bool=False)`：`frozen["astra_shadow"]=bool`；活跃实例比较新增开关字段，仅开关不同返回 `ok:false, shadow_mismatch:true, existing_astra_shadow, requested_astra_shadow, existing_run`，绝不新开/替换/静默忽略；同开关重复启动保持既有幂等/就绪语义。
- `sim_trade/worker.py` 把 `frozen.get("astra_shadow")` 传入 `run_sim_trade(astra_shadow=...)`；`main.py` 参数默认 False。前台 `run` 同步传 flag 写 `begin_foreground` 冻结记录。`start` 已就绪运行/前台运行均不等待影子 ready；`start --json`/status 增加 `astra_shadow:{enabled, state, a_only_running, degraded_reasons, last_error_code}`（仅 requested/enabled/mismatch 时出现）。人类终端在影子未就绪/降级时明确打印“仅 A 运行，影子未就绪/已降级（原因）”，不写“影子已就绪”。
- `check --astra-shadow` 仍只读（不 publish snapshot、不建目录/DB/worker），返回 `astra_shadow:{requested,eligible,reason,target_identity_digest}`，身份不匹配加入 issues 并失败。
- `run --dry-run --astra-shadow` 保留 dry-run 隔离语义：不启 observer/不建库/不写影子事件，结果带 `astra_shadow:{requested:true,started:false,reason:"dry_run_readonly"}`。

### 3.4 影子 worker 生命周期、环境与只读边界

- `observer.start_async(...)` 只创建 supervisor 线程/有界内存队列并返回；**不在 A 启动/首 tick 路径等待握手、不等 worker 导入/快照/SQLite/行情**。supervisor 在后台 spawn `python -m dragon_quant.sim_trade.astra_shadow.worker`，发送 init（JSONL），带 `WORKER_READY_TIMEOUT_MS=1500` 与 `WORKER_HEARTBEAT_MS=2000`；超时/退出/错误→状态 `degraded/unavailable, a_only_running=true`，后台指数退避最多重启 3 次（只用同 scope/身份，不重放旧帧）；仍失败停用影子并保持健康/查询可见；A 完全不受影响。
- **帧积压有界**：`QUEUE_MAX_FRAMES=2`、`QUEUE_MAX_BYTES=1MiB`；入队前由父进程用纯内存序列化/裁剪（见 §4），超帧限裁剪、队列满丢最旧未处理帧并累加 `dropped_frames/last_dropped_as_of`；下一帧头带 `gap_before_ms`/`dropped_frames`；worker 落 `frame_queue_full/frame_gap`，不补造。父 tick 不写文件/DB/网络/管道阻塞；stdin/stdout 读写、health sidecar 原子写都在 supervisor 线程。
- **子进程环境白名单**：明确构造最小 env，不复用 `os.environ.copy()`；仅传 `PATH`、`PYTHONPATH`（仅仓库解析所需，规范化）、`PYTHONIOENCODING`、`PYTHONUNBUFFERED`、`LANG/LC_ALL`、`TZ`、`DQ_DATA_DIR`（解析后的隔离/正式根，供影子库/只读库定位）、测试显式隔离变量（仅测试注入时由测试白名单显式给）；**不继承** `DQ_JIMENG_TOKEN`/`DQ_JIMENG_ACCOUNT_ID`/`DQ_JIMENG_STRATEGY_ID`/`DQ_JIMENG_ENDPOINT`/任何 `*TOKEN*`/cookie/secret/代理凭证。argv 不含 token/account_id 明文；init JSON 只传 `account_key`（hash）、脱敏 config、冻结 A ref（含期望的只读快照定位）、program/scope 摘要；不传 broker 对象、`SimAccountConfig`、真实 token、交易入口、`run_sim_trade`/`_send_batch` 对象。
- **只读/懒加载边界**：worker 通过 `FrozenRuntimeProvider` 仅从已发布冻结快照读取 A 源码/descriptor，不读当前 workspace 源码、不 publish snapshot、不写 workspace/正式 DB/DataCache；用户策略只在 worker 内按冻结快照目录延迟 import，导入失败/超时→影子降级，不影响 A。**不宣称 OS sandbox**（A 用户代码是同一可信策略代码，仍有文件系统能力）；隔离边界由进程分离+无 broker/凭证/真实配置+模块/环境/只读测试证明（§11），不以“sandbox”口号替代测试。
- **关闭/跨日/重开**：`close(reason)` 发非阻塞关闭信号，supervisor 有界等待 ≤200ms 再 kill；worker 落 `run_end`、未成交挂单 `observer_closed_unfilled`、日状态 `interrupted/completed`；正常 final 帧 15:00 前落 `closed`；跨日状态持久化在 SQLite；重启同 scope 恢复状态，不重置资金/不重复费用/不删历史；上一日无 final 标 `incomplete_no_close`。

### 3.5 帧幂等与缺口

- 确定性 `frame_id = sha256(scope_id|trade_date|slot_ms|frame_kind|program_identity_digest)[:24]`，`slot_ms=floor(as_of/60_000)*60_000`，`frame_kind=decision/final`；`as_of_ms`、`bar_ts`、`phase`、`window` 入 payload。
- 同 `frame_id` 已存在：仅增 `duplicate_count`，不重复决策/成交；同 slot 不同 digest：`frame_conflict` 拒绝覆盖并记降级；`as_of < last_applied_as_of` 或 `trade_date` 回退：`frame_stale` 忽略记录；不重放/不补历史。
- 缺口判定：`gap_before = max(0, dropped_frames) > 0 or (as_of_ms - prev_applied_as_of_ms > MAX_CONTIGUOUS_GAP_MS)`（`MAX_CONTIGUOUS_GAP_MS=90_000` 或调度间隔+容差），以及 worker 重启/同日重开造成的未连续帧；记 `frame_gap`。**缺口期间存在的挂单不在后续帧跨越撮合**（§6.2），缺口帧 `valid_sample=false`；当日后续正常帧可继续独立决策，但记录缺口事件。
- 晚写/回填/时间穿越：候选快照 `created_at > as_of` 或 `reconstructed.retrospective` 或非严格 T-1，或 frame/quote 时间戳晚于 `as_of`、数据来自历史日期补读 → 该样本 `valid_sample=false`，不用于变体干预/不计样本；`ShadowMarketReader` 只接受同一 `trade_date` 且 `bar_end_ts <= as_of_ms` 的已确认 bar，不接受历史日补数。

## 4. 共享输入、按需行片段与 A 未读输入

### 4.1 共享捕获与统一预算/裁剪

`capture.py` 在开启影子时纯委托包装 `session.data` 为 `ShadowCapturingMarketData`：A 调 `daily/calendar/minutes/minute_bars/five_min_bars/live_row/five_min_row/opening_from_auction` 时委托原对象并把**已完成/已验证的数据**记录为纯数组片段（KBar→`[ts,open,high,low,close,volume,amount,turnover,...]` 深拷贝，不共享可变对象）；不额外调用 provider/DB。主流程在 `load_live_context` 返回后 `capture.note_context`、结果返回后 `capture.note_result`（A 决策/闸门/买卖意图紧凑签名）、final 帧 `note_final`。

**统一预算（单帧 512KiB、队列 2 帧/1MiB，消除初版帧与队列上限冲突）**：
```
FRAME_MAX_BYTES = 512 * 1024        # 单帧序列化后硬上限
QUEUE_MAX_FRAMES = 2
QUEUE_MAX_BYTES = 1024 * 1024       # == 2 * FRAME_MAX_BYTES
MAX_CANDIDATES = 50
MAX_HIST_BARS_PER_CODE = 30         # 需 >=20 预热；完整才可用
MAX_MINUTE_BARS_PER_CODE = 240      # 只到 as_of 的已确认1m
MAX_HELD_CODES = 20
MAX_EXTRA_CODES_PER_FRAME = 12
MARKET_READ_DEADLINE_MS = 750       # worker 内只读补读 deadline
MAX_CONTIGUOUS_GAP_MS = 90_000
```
**可裁剪内容与优先级**（父进程纯内存，溢出不阻塞）：① 先压缩/裁剪 `actual_a` 为决策签名+闸门+意图摘要；② 候选摘要保留排序前 `MAX_CANDIDATES`（超出记 `candidate_cap_exceeded` 且 `pool_incomplete=true`）；③ 非持仓代码的行情片段按优先级丢弃；④ 持仓代码（四账户并集）的退出必需最小片段保留到最后；⑤ 超限到连持仓最小片段都放不下→该帧只发 header+`frame_truncated`（不评估开仓、不伪造退出）。候选池被裁剪/不完整时**任何账户不得据残缺候选池做替代开仓**（`incomplete_pool_no_new_open`），持仓退出可独立继续（若其片段完整）。

`ShadowFrame` 字段：
```
frame_id, run_id, scope_id, as_of_ms, slot_ms, trade_date, phase, window, final,
gap_before_ms, dropped_frames,
calendar{status,confirmed,source,reason},
candidate_context{candidates[完整排序摘要], pool_source, pool_empty, fallback_reason,
 ranking_mode, factor_mode, auction_rows, prep_snapshot_date, sentiment_pct,
 degraded, candidate_diagnostic, pool_complete},
candidate_source{date, created_at, retrospective, late_write, source_digest},
fragments{code: RowFragment|FillBarFragment|{complete:false,missing:[...]}},
actual_a{decision_signature, gate/skipped_reason, buy_details[compact], intents, orders,
 sell_intents, view_nav{...}（仅已确认 view 脱敏标量）},
capture{from_a_cache, missing_codes, trimmed}, degrade:[codes]
```

### 4.2 按需片段必须足以构造 row（quotes 标量不够）

`RowFragment` 是构造既有 `build_row`/`live_engine` 行所需的**完整输入**，不是仅有 `open/prev_close` 标量：
```
RowFragment {
  code, day, as_of_ms, bar_ts(end label), bar_start_ts=bar_ts-60_000,
  phase, data_quality, observed_at,
  history_bars[{ts,open,high,low,close,volume,amount,turnover,chg,pct,price_basis}], # >=20 预热
  history_complete: bool, history_last_date,
  opening, opening_source("first_minute_open"|"auction_verified"|"official_open"|null),
  prev_close, limit_up, limit_down, limit_fields_defaulted,
  minute_bars[{bar_end_ts,bar_start_ts,o,h,l,c,volume,amount,turnover}], # 前缀完整到 as_of
  minute_prefix_complete: bool, unavailable_reason("suspended"|"no_daily"|...|null)
}
```
worker 用父片段或只读补读的片段，通过既有 `build_row(history, day, opening, bars, eval_ts, execution_price=None, limit_up, limit_down)` 并补齐 `phase/intraday_bars/bar_timestamp/observed_at/data_quality`（与 `live_engine._opening_row/_bar_row/live_row` 同口径）构造策略/退出行；`quotes` 标量仅用于展示，不满足完整行。**完整判定**：`history_complete ∧ opening 有效 ∧ minute_prefix_complete ∧ bar_end_ts<=as_of ∧ 可用字段有效`。任一缺失 → `RowFragment.complete=false, missing=[...]`：
- 持仓退出：记 `exit_data_missing`，不评估/不改价/不伪造卖单，按最后已知收盘盯市（`mark_stale`）；不得用其他账户/A 的行填充。
- 候选开仓：记 `quote_unavailable/row_incomplete`，**排除该候选**；若候选池任一需要影响排序/择优的候选行不完整或候选池被裁剪/读取失败 → 记 `pool_incomplete`，该帧所有账户禁止据此开新仓（`incomplete_pool_no_new_open`）；H+/S 只有在 A 原始信号完整且其比较所需日线/价格/量完整时才可按规则干预，否则保留 A 记录/降级为非有效样本，不把缺失当条件 False。

### 4.3 缺失时独立只读来源、优先顺序与去重

- **持仓优先**：每帧 worker 先取四账户持仓代码并集（去重），优先构造/补读其退出片段；再处理待成交/挂单所需 fill bar；最后才补候选池/候选行。四账户共享同一 `(day, code, as_of_minute, kind)` 片段/行情缓存，所有账户复用，**不按账户重复取行情**；补读预算用完则剩余候选记 `budget/deadline`，不替代开仓。
- A 因卖出优先/禁买/已持仓/满仓/风控/过滤/早退/非交易状态未读输入时，worker 用自己的 `ShadowMarketReader` 补齐：只读 SQLite（`infra.storage.readonly.open_readonly`/readonly 查询，缺库返回 None 不创建）+ 只读 `LiveMarketData(read_only=True)`（`_ReadOnlyCache` 不写 DataCache）+ 只读 loaders 传给既有 `collect_candidates_ex`；不调用 A 的 `live_buy_intents/live_sell_intents` 早退路径，不持有 broker/真实配置；每帧 deadline 750ms、`MAX_EXTRA_CODES=12`，只读当前 `trade_date` 且 `bar_end<=as_of` 的已确认 1m、当前日必要日K预热（最多 30 根），不补历史日/未来 bar；任何超时/超限/解析失败立即停补读并记码，worker 内部超时由 watchdog 有界重启，不拖 A。
- 候选池 `pool_source=prep` 且有效候选 0 → `pool_state=available_empty`（数据可用空池，有效样本）；`pool_source=unavailable`/读取错误/日历缺失/候选池不完整 → `unavailable_*` + `valid_sample=false`（缺失，不是空池）。
- **共享闸门/缺失行禁止伪造**：A 的卖出优先/禁买/风控/`sold_today`/已持仓/过滤等共享闸门记录为 `actual_a.gate/skipped_reason`，不复制成影子自身账户闸门，也不反推为“无信号”；影子只在片段完整、候选池完整时按各账户独立视图重决策；缺失行记 `quote_unavailable/row_incomplete`，不伪造为 `no_signal` 或 `condition_false`。

### 4.4 候选来源日、写入时刻与时点污染

- 取 `prep_snapshot_date`（严格 T-1）与只读 `prep_snapshots.created_at`；记录 `candidate_source_date/created_at`；`created_at` 无法解析记 `candidate_source_write_time_unknown`。
- `created_at` 晚于 frame `as_of`、`reconstructed.retrospective=true`、来源日非 T-1、或运行日不是真实当前上海交易日（禁止历史回填/时间穿越）→ 记 `candidate_snapshot_late_write/retrospective/time_travel`，该帧新开仓 `valid_sample=false` 且**变体不干预（fallback_a 记录）**；已持仓退出可用当时已确认行情继续但记帧降级。历史/回填数据永不进入有效样本。
- A 原始信号（每候选 `evaluate_entry`）由 worker 用冻结 A 运行时在同一 immutable 输入上按帧算一次缓存，四账户共享（`ctx.account` 对固定 A 版本已核验不读；任意共享结果深拷贝）；退出信号因各账户持仓/峰值不同按账户分别调用 A `evaluate_exit`。原始信号/关键标量入 `shadow_decisions`。

## 5. 变体规则与同刻择优

`ShadowVariantRuntime` 包装冻结 A（不改变公共策略接口）：`evaluate_entry` 取共享 A 原始信号→按策略对象过滤/标注；`evaluate_exit` 原样委托 A；记录 `entry_traces`/降级。`ShadowVariantPolicy` 固定 4 个：

- `virtual_a`：A 原规则（独立账户状态/100k 起）；单列虚拟账户，不与券商实际 A 混同。
- `h_plus`：仅 A 原信号 `buy_open_ma5_pullback` 且风险命中时应用 H+ 跳过；不叠加 S/R。
- `s`：同上应用 S；不叠加 H+/R。
- `r`：不改单候选 pass/fail，只在同刻择优替换第一选择；不叠加 H+/S。

通用数值：严格排除 bool/NaN/Inf；价格按分比较用 `Decimal(str(x)).quantize(0.01, ROUND_HALF_UP)` 转整数分；缺/失败=unknown（不当 False/0）。风险：`reason_code` 必须 MA5；`price_risk_triggered` 严格 bool；非 MA5=False（R 候选可用），MA5 缺失/非 bool=unknown（H+/S 保留 A+`valid_sample=false`；R 首名 unknown 不替换+降级，其他 unknown 不替换）。

### 5.1 H+ / S

仅当 `MA5 ∧ risk_triggered==True ∧ 当日未高开`：
- 未高开：`open_cents <= prev_close_cents`（缺/非正/非有限→unknown，保留 A 降级）。
- H+：`open > sum(amount[d-3..d-1])/sum(volume[d-3..d-1])`，日线同口径不复权、排除当日、恰好 3 个完整交易日；任一日缺/量额非正/非有限/不足 3 日→unknown 保留 A 降级；成立→跳过本次信号（不封锁后续），同刻其他完整合格候选正常排序/选择；严格 `>`。
- S：`volume[d-1] < volume[d-2]` 两日完整有效；缺/非法→unknown 保留 A 降级；成立→跳过本次信号，同刻其他候选可选。
- 条件不成立/非风险触发保持 A；跳过/保留/降级/依据全部写入决策，缺失不当作条件 False、不计有效样本。

### 5.2 R 同刻择优

**尽量不改现有公共接口**：不新增公共 strategy/selection 模块；在 `astra_shadow/variants.py` 实现 R 纯函数并用既有 `priority.key_components/rank_key`；`TradingEngine` 仅增加可选关键字 `buy_selector=None`（默认 None 严格走原排序/选第一逻辑，任何公共函数签名/行为不变；测试锁 A golden 等价）；若实现时决定零改 engine，则在影子内用同键重排并记录风险，需补更强对齐测试。R 在同刻合格集合内（按原 `rank_key` 含与 A 相同 cfg 开关排序）：
1. 首名非 MA5 或风险严格 False→不替换按 A；首名风险 unknown→`r_risk_unknown` fallback A，`valid_sample=false`。
2. 首名 MA5 且风险 True：替换候选须同时：`key_components` 前 4 分量 `(auction_order, prep_order, factor_rank, -factor_score)` 与首名完全相同（用同一实现，缺/非数值按既有未知语义不伪造相等）；`composite_score` 有效有限且 `>= first_composite - 3.0`（含等于；首名/composite 非法不替换降级）；风险严格 False（非 MA5=False；MA5 unknown 不合格）；按原排序顺序取第一个满足者。
3. 找到→`variant_action=replace`、原首名 `replaced_out`，存两候选 code/composite/四分量/风险证据；找不到→保留首名 `r_no_eligible_replacement`。替换后仍走 A 的资金/整手/现金/风控/持仓检查；新选择不足一手/不够现金→本次不成交、不回退次优（与 A 一致）；不跨帧/跨账户择优。

### 5.3 分歧、有效样本与无策略分歧对齐

每帧每账户每候选写 decision（including skipped/replaced/ranked_out/gated）；`valid_sample` 仅当：交易日真实确认、候选/行情在 as_of 合法非晚写回填、所需片段完整、帧非冲突/过期/缺口影响、数据可用空池可算有效样本。H/S/R 各自按自己规则决策，虚拟 A 与券商实际 A 分栏标注。
**对齐验证**：测试在干净 fake 数据/镜像账户状态下，同帧比较实际 A 的决策签名 `(decision_ts, phase, selected_code, side, reason_code, position_pct, exit_fraction)` 与 virtual_a 同帧未成交决策签名：无策略分歧时应逐帧相等（成交时点/价格按各自撮合模型可不同并单列）；不一致记 `virtual_a_decision_divergence` 并测试失败；H+/S/R 的分歧必须由其规则证据解释。真实 A 受券商/账户闸门影响时，分歧以 `actual_a_gate` 原因标注，不算策略不一致。

## 6. 四虚拟账户、时间因果与成交模拟

### 6.1 独立账户与复用

`accounts.py` 每账户独立 `Position/AccountState/TradingEngine` + 策略 wrapper；初始 `cash=peak_equity=100000`、空仓、`marks={}`；跨日持久化。配置是 A 当前 `StrategyConfig` 副本（`initial_cash=100000`，其余费用/滑点/风控/排序/toggle 与 A 一致；`effective_shadow_cfg_digest` 入 scope). 不使用 A 的 broker 仓位/现金/委托/可卖/`sold_today`，不读 A 早退结果；每账户用自身视图重决策。退出按账户持仓调用 `TradingEngine`/wrapper（委托 A），复用 `execution.track_peak/apply_sell_fill/sell_quantity/fee/fill_price/buy_quantity` 与 `risk_governor`/`rank_key`，不复制引擎。**不改 `execution.fee` 公共接口**：账本只存 `fee_total=fee(...)`；佣金/印花税拆分由影子私有纯函数按同一 cfg 公式计算并在测试断言 `commission+stamp==fee_total`（不改公共费用模块；若 main 不接受私有重复公式可只记总额+费率参数）。

### 6.2 时间因果：分钟 bar 标签、开盘起点与下一可执行

`live_data.minute_times` 的 1 分钟 bar 以**结束时刻**标记（09:31..15:00）；覆盖 `[label-60s, label)`。严格区分：
- `bar_end_ts = label`（收盘/确认时刻）；`bar_start_ts = label - 60_000`（该 bar 开盘价发生的起点时刻）。
- **未确认/部分观察的 bar 不得使用**：仅接受 `bar_end_ts <= frame.as_of_ms` 的已确认完整 bar；当前尚未收完的 bar 不进入决策/成交。
- **开盘早于决策的 bar 即使之后收盘也不得用其开盘价成交**：挂单 `created_at=decision_as_of_ms` 的下一可执行 bar 必须满足 `bar_start_ts > order.created_at`（严格晚于决策）且 `bar_end_ts <= frame.as_of_ms`；`row.execution_timestamp=bar_start_ts`，engine pending 条件 `execution_timestamp <= created_at` 跳过保证同事件/早开盘不成交。`TradingEngine` 决策事件 `execution_price=None` 不撮合新单。
- 例：决策 10:00:30。已确认 bar label 10:00（start 09:59）不用于成交；bar label 10:01（start 10:00:00 < 10:00:30）即使 10:01 收盘也不得用其开盘价；最早可执行是 bar label 10:02（start 10:01:00 > 10:00:30），且必须等 frame `as_of>=10:02` 确认后按该 bar open 经 `fill_price` 滑点/涨跌停成交。若决策 10:00:00，label 10:01 start 10:00 不满足严格 `>`，同样用 label 10:02 start 10:01。
- **缺帧不跨越虚构成交**：若 `gap_before`/`frame_gap`（队列丢帧、worker 重启/停止、`as_of` 不连续）发生，缺口期间仍 pending 的订单一律标 `gap_uncertain_no_fill` 并清除，不在后续帧用跨缺口 bar 补成交；缺口后的新帧只从当前 `as_of` 生成新决策；缺帧样本 `valid_sample=false`。
- **午休/收盘/开盘窗口**：见 6.3 映射；午休（11:30–13:00）不评估/不成交；14:57 后不新买、不评估卖（仅标记/峰值），15:00 final 只收尾；pending 挂单日终 `day_end_unfilled/expired_at_close`，不跨日沿用。
- **涨跌停/停牌**：`fill_price` 检查 limit（买涨停/卖跌停/超限不可成交）；买单不可成交 `untradable_price` 取消（与 engine 一致），卖单保留到后续可执行 bar 或日终 `day_end_unfilled`。例：持仓 T 日买，T 日不可卖（T+1）；T+1 日 09:31 触发卖出，若 09:33 候选 bar open 为跌停价→`limit_down_untradable` 不成交，后续 bar 仍跌停/停牌则保持 pending 至 15:00 `day_end_unfilled`，不按跌停价伪造成交。停牌/缺 bar 不出售、以最后已知收盘盯市（`mark_stale`）。
- 成交价：可执行 bar `open` 为原始价，经 `fill_price(row,side,cfg,raw=bar.open)` 应用滑点/涨跌停/四舍五入；记录 `raw_price/price/slippage/commission/stamp_tax/fee/executed_bar_ts/bar_start_ts/observed_at/delay_ms`。buy pending 超过 300000ms 按 engine `buy_order_expired`；`T+1/整手/现金/风控/日买上限/sold_today/最大持仓`全走原 engine。
- engine 事件时间戳：每帧 fill 事件须同时满足 `event.timestamp > state.last_event` 与 `row.execution_timestamp=bar_start_ts > order.created_at`，并在同帧 decision 事件（`event.timestamp=frame.as_of_ms`）前单调递增；若两者间无可用严格递增 ms 槽（例如 `state.last_event >= as_of_ms-1`）则本帧不撮合（保守延迟/记 `fill_timestamp_no_slot`），**绝不为撮合调早 engine 时间或放宽 `bar_start>created_at`**；decision 事件用 `execution_price=None` 只创建新挂单，新挂单 `created_at=frame.as_of_ms` 在下一帧才可能满足条件。

### 6.3 A 实时窗口与影子 TradingEngine 回测窗口衔接

| A 实时路径（`main.py`/`live_engine.py`） | 窗口/行为 | 影子映射（`ShadowAccountRunner`+`TradingEngine`） |
|---|---|---|
| 09:25–09:30 `buy_eval_window` plan_only | 生成计划信号，不发单 | 记录 plan-only 信号/对照，`executable=false`，不创建可成交挂单；不虚构成交 |
| 09:30–09:35 `phase=open` | 开盘形态新鲜重验/发单 | 决策事件 `phase=open`，`allow_buy=true`（若有完整候选行）；挂单等下一可执行 bar |
| 09:35–11:30、13:00–14:57 `phase=bar`（5m槽/1m回退） | 盘中评估/发单 | 决策事件 `phase=bar`（14:55 尾盘特征帧映射 `late`）；无新槽/午休不评估 |
| 11:30–13:00 午休 | 无新买/卖评估 | 不创建决策/成交事件；若有 pending 按 6.2 不跨越缺口/时间窗口，超过 300s 过期 |
| 13:00–14:57 下午 | 同盘中；卖独立每分钟 | 同 `bar` 映射；退出在每分钟已确认 bar 评估 |
| 14:57–15:00 | 买窗口关闭、卖只跟踪峰值不发单 | 不新建买单/卖单；只更新 marks/peak；pending 等到 final 清理 |
| ≥15:00 `final` | 只读对账/汇总；不发新单 | 仅 `phase=close` 收尾：不评估卖/买、日终盯市汇总、清理 `day_end_unfilled`、写日状态 |
| `_can_eval_sell` 每分钟 | 按账户可用/T+1/exit_blocked 评估 | 影子退出事件在相同已确认 bar/valid 窗口按独立账户状态评估，遵守 T+1/停牌/跌停/缺数据 |

- `TradingEngine` 本身不内置时钟窗口，窗口由 `ShadowAccountRunner` 按上表设置 `allow_buy/phase/candidates`；决策事件 `execution_price=None`，`phase=fill` 仅用于后续可执行 bar 撮合（`allow_buy=true,candidates=[]`），不产生新策略决策。
- 验证：相同输入/无策略分歧时，A 实际买卖决策签名与 virtual_a 决策签名逐帧对齐（§5.3）；H+/S/R 只在各自规则成立帧改变选择/跳过，不改变 A 实际路径；跨日重置 `sold_today/buys_today/realized_today`、日终/关闭清理按 §6.2 和 engine 原逻辑，测试覆盖开盘/盘中/尾盘/午休/收盘/停牌/涨跌停卖。

### 6.4 实际 A 观察与净值/收益/回撤（不与虚拟混算）

- **决策对照**：`actual_a` 仅从 A 当帧既有 `result`/`tick` 取紧凑决策签名与闸门/意图/订单状态摘要（不新增 broker RPC/不读额外账户）；`virtual_a` 从影子独立决策取签名；分栏并记录 `diff_reasons`（券商/账户闸门 vs 策略差异）。不把 A 实际订单/成交写成影子账户收益。
- **实际 A NAV/收益/回撤来源**：仅使用 A 主进程已经形成的已确认 `view`（`ledger.build_account_view`，来自已有的启动/刷新/final 券商快照，**不新增任何 broker 查询**）：要求 `broker_confirmed=True ∧ identity_ok=True ∧ simulation_ok=True ∧ refresh_error=False` 且 `view.equity`（或 `risk_equity`）有限；从 `view` 读取 `equity`（券商 NAV/或已有 available+market value fallback）、`cash`、`risk_equity`、`peak_equity`、`flow_status`、`flow_block_reason`、`available_cash`、positions 数量；只保存脱敏标量到 `shadow_actual_a_observations`，不存 raw/账户明文。**禁止把成交额/换手/资金流入当净值**。
- **起点与现金流限制**：`observation_start` = 本 scope 首次有效的已确认 `view` 观察时刻/值（记录 `baseline_equity`、`baseline_risk_equity`、`flow_status`、`baseline_at`）；实际 A 可能已有持仓/历史盈亏，指标只称 **观察期实际 A 变化**，不冒称账户全周期/初始本金收益。指标优先用 `flow_status` 未阻断时的 `risk_equity`（沿用 `compute_flow_state` 净流入调整）计算 `observation_return_pct` 与 `drawdown_pct`（peak 从 baseline 起只增；回撤=`risk_equity/peak-1`）；无 `risk_equity`/`flow_block_reason`（`nav_unavailable`/`cum_inout_unavailable*` 等）或 `equity` 缺失时指标写 `null` + `actual_a_nav_missing`/`actual_a_flow_block:<reason>`，**不把缺失 cum_inout 当 0、不插值、不编造**；后续恢复有效则继续记录，但标明 `series_incomplete=true` 与缺失区间；`peak_equity/risk_equity` 来自既有 view 不另行推断。只在 `shadow_actual_a_observations` 更新，虚拟账户收益/回撤永远只来自虚拟账户独立账本；查询分两栏汇总。

### 6.5 虚拟账户权益、日终、关闭与重启

- 虚拟权益 `cash + Σ qty×mark`；日终/日汇总按 `AccountSimulator` 同式从 100000 起算日收益/累计收益/峰值/最大回撤；首日中途启用标 `started_mid_day`，不补计此前历史/不虚构过去交易。日汇总含费用、成交笔数、已实现、持仓、`valid_sample`、降级码、候选来源日/写入时刻范围。
- 关闭重开：`close` 对 pending 标 `observer_closed_unfilled`，未收盘日 `interrupted/incomplete`；同日重启恢复账户状态/日跟踪，不补跑停摆期间信号或成交；worker 重启不重放已处理帧。

## 7. 独立账本、隐私与数据模型

### 7.1 存储隔离

- 路径 `<DQ_DATA_DIR>/sim_trade/astra_shadow/shadow_<account_key>.sqlite3`；`account_key=sha256(account_id)[:24]`（复用 `observability.account_key`）；路径/库不存 account_id 明文/token/券商 raw。目录 0700/文件 0600；路径检查拒绝符号链接/穿越。
- 惰性：仅 worker 首次处理真实帧时创建目录/库/schema；import/`-h`/关闭 `start`/`check`/`dry-run`/无库查询零创建。影子库 `busy_timeout=5000`/WAL（仅影子自有库）；worker 单写者每帧一个 `BEGIN IMMEDIATE` 事务；写失败 rollback、计数、降级，不影响 A。查询 `readonly.open_readonly` 缺库→None；只读不可用明确 `readonly_unavailable`，绝不打开写连接/建 sidecar。
- 回滚禁用/保留不删历史；无自动清理；查询有界分页/截断；磁盘增长由运维监控。查询无库不创建目录。

### 7.2 表结构（关键键；实现可补列不改语义/唯一键）

```sql
shadow_meta(key TEXT PK, value TEXT);
shadow_scopes(scope_id TEXT PK, account_key TEXT NOT NULL,
  target_identity_digest TEXT NOT NULL, program_identity_digest TEXT NOT NULL,
  target_identity_json TEXT NOT NULL, effective_cfg_digest TEXT NOT NULL,
  shadow_program_version TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(account_key,target_identity_digest,program_identity_digest));
shadow_runs(run_id TEXT PK, scope_id TEXT, account_key TEXT, trade_date TEXT,
  source TEXT, started_at TEXT, ended_at TEXT, status TEXT, close_reason TEXT,
  last_as_of_ms INTEGER, health_json TEXT);
shadow_days(scope_id TEXT, trade_date TEXT, first_as_of_ms INTEGER, last_as_of_ms INTEGER,
  status TEXT, started_mid_day INTEGER, closed_at TEXT, degraded_json TEXT,
  PRIMARY KEY(scope_id,trade_date)); -- open/closed/interrupted/incomplete_no_close
shadow_frames(frame_id TEXT PK, scope_id TEXT, run_id TEXT, trade_date TEXT,
  slot_ms INTEGER, frame_kind TEXT, as_of_ms INTEGER, phase TEXT, window TEXT,
  status TEXT, pool_state TEXT, pool_complete INTEGER, valid_sample INTEGER,
  candidate_source_date TEXT, candidate_source_created_at TEXT,
  candidate_source_flags TEXT, input_digest TEXT, degraded_json TEXT,
  actual_a_json TEXT, processed_at TEXT,
  UNIQUE(scope_id,trade_date,slot_ms,frame_kind));
shadow_decisions(id INTEGER PK, scope_id TEXT, account_id TEXT
  CHECK(account_id IN ('virtual_a','h_plus','s','r')), frame_id TEXT, trade_date TEXT,
  as_of_ms INTEGER, code TEXT, name TEXT, side TEXT, stage TEXT,
  raw_reason_code TEXT, raw_signal_json TEXT, variant_action TEXT,
  variant_reason_code TEXT, condition_evidence_json TEXT, selected INTEGER,
  rank_components_json TEXT, position_pct REAL, qty INTEGER, result_status TEXT,
  restricted_reason TEXT, valid_sample INTEGER, candidate_source_date TEXT,
  candidate_source_created_at TEXT, created_at TEXT,
  UNIQUE(scope_id,account_id,frame_id,code,side,stage));
shadow_orders(order_id INTEGER PK, scope_id TEXT, account_id TEXT, frame_id TEXT,
  trade_date TEXT, decision_ts INTEGER, code TEXT, side TEXT, leg TEXT,
  qty INTEGER, planned_qty INTEGER, ref_price REAL, reason_code TEXT,
  reason_text TEXT, variant_action TEXT, status TEXT, created_at TEXT,
  updated_at TEXT, executed_bar_ts INTEGER, restricted_reason TEXT,
  metadata_json TEXT,
  UNIQUE(scope_id,account_id,trade_date,decision_ts,code,side,leg));
shadow_fills(fill_id INTEGER PK, order_id INTEGER, scope_id TEXT, account_id TEXT,
  trade_date TEXT, code TEXT, side TEXT, leg TEXT, qty INTEGER, price REAL,
  raw_price REAL, amount REAL, commission REAL, stamp_tax REAL, fee_total REAL,
  realized_pnl REAL, executed_bar_ts INTEGER, bar_start_ts INTEGER,
  observed_at_ms INTEGER, delay_ms INTEGER, created_at TEXT,
  UNIQUE(order_id,executed_bar_ts,qty));
shadow_positions(id INTEGER PK, scope_id TEXT, account_id TEXT, code TEXT,
  name TEXT, entry_order_id INTEGER, entry_fill_id INTEGER, entry_date TEXT,
  entry_ts INTEGER, qty_opened INTEGER, qty_remaining INTEGER, entry_price REAL,
  cost_basis REAL, highest_price REAL, highest_return REAL,
  took_profit_half INTEGER, strategy_ref_digest TEXT, state TEXT, exit_date TEXT,
  exit_reason_code TEXT, realized_pnl REAL, closed_at TEXT, updated_at TEXT);
shadow_equity(id INTEGER PK, scope_id TEXT, account_id TEXT, frame_id TEXT,
  trade_date TEXT, as_of_ms INTEGER, cash REAL, market_value REAL, equity REAL,
  peak_equity REAL, drawdown_pct REAL, cumulative_return_pct REAL,
  UNIQUE(scope_id,account_id,frame_id));
shadow_day_accounts(scope_id TEXT, account_id TEXT, trade_date TEXT,
  started_mid_day INTEGER, status TEXT, valid_sample INTEGER,
  open_equity REAL, close_equity REAL, peak_equity REAL, day_return_pct REAL,
  cumulative_return_pct REAL, max_drawdown_pct REAL, fees_paid REAL,
  realized_pnl REAL, trade_count INTEGER, fill_count INTEGER,
  degraded_codes_json TEXT, candidate_source_dates_json TEXT,
  candidate_write_times_json TEXT, closed_at TEXT,
  PRIMARY KEY(scope_id,account_id,trade_date));
shadow_actual_a_observations(id INTEGER PK, scope_id TEXT, frame_id TEXT,
  trade_date TEXT, as_of_ms INTEGER, broker_confirmed INTEGER,
  identity_ok INTEGER, simulation_ok INTEGER, refresh_error TEXT,
  nav REAL, risk_equity REAL, available_cash REAL, positions_count INTEGER,
  peak_equity REAL, flow_status TEXT, flow_block_reason TEXT,
  cum_inout REAL, baseline_equity REAL, baseline_at TEXT,
  observation_return_pct REAL, drawdown_pct REAL, series_status TEXT,
  degraded_reason TEXT, created_at TEXT);
shadow_degradations(id INTEGER PK, scope_id TEXT, run_id TEXT, trade_date TEXT,
  as_of_ms INTEGER, account_id TEXT, stage TEXT, code TEXT, reason_code TEXT,
  valid_sample_effect INTEGER, detail_json TEXT, created_at TEXT);
shadow_accounts_state(scope_id TEXT, account_id TEXT, trade_date TEXT,
  state_json TEXT, last_applied_as_of_ms INTEGER, last_frame_id TEXT,
  updated_at TEXT, PRIMARY KEY(scope_id,account_id));
```

## 8. 只读查询接口（KR4）

```text
dragon-quant sim-trade logs --shadow [--account-id ID] [--date YYYY-MM-DD|YYYYMMDD]
    [--shadow-account all|virtual_a|h_plus|s|r] [--shadow-scope SCOPE_ID]
    [--tail N] [--json]
```
- 默认 `--shadow-account all`、日期缺省取最新交易日；`--tail` 1..1000 限制各明细列表；旧 logs 的 `--follow/--level/--event/--order-id/--run-id` 语义不变；`--shadow` 与它们互斥 exit 2。
- `query_shadow(account_id, *, trade_date=None, shadow_account=None, scope_id=None, tail=100) -> dict`：
  - 缺库返回 `ok:true, mode:"shadow", data_available:false, a_only_running:null, scopes:[], summary:[], signals:[], fills:[], exits:[], degradations:[], actual_a:[], actual_a_metrics:[]`，不创建路径。
  - 正常字段：`ok, mode, schema_version:1, account_key, scope_id, target_identity_digest, program_identity_digest, trade_date, data_available, a_only_running, observer_state, last_error_code, degraded_reasons[], scopes[], meta{truncated,has_more,row_caps,db_read_only:true}, summary[]（虚拟账户：初始/现金/市值/权益/日收益/累计/峰值/最大回撤/费用/成交/已实现/valid_sample/降级/候选来源日与写入时刻/最后写入）, signals[], fills[], exits[], degradations[]（空池 vs 缺失/晚写/回填/队列缺口/worker/存储/只读不可用）, actual_a[]（实际 A 决策签名/闸门/意图对照，明确“券商通道实际 A，非虚拟账户”）, actual_a_metrics[]（仅已确认 view 脱敏标量与观察期 return/drawdown/null 原因/flow_status/baseline）`。虚拟 summary 永不含实际 A 数值；实际 A 区块永不含虚拟账户数值。
  - JSON 禁 NaN/Inf、字段白名单/限长/脱敏；查询只读不调用 provider/broker、不写日志/文件。
- Human 分节：“仅 A 运行/影子降级状态（如适用）”“虚拟账户汇总（非券商实际）”“逐信号与差异”“挂单/成交”“退出”“降级/受限原因”“实际 A 券商通道观察（已确认 view，非虚拟）”。无数据明确“未启用或未产生”；空池=“空池（数据可用）”，缺失=“数据不可用（原因）”。

## 9. 实现文件与接口清单

新包 `dragon_quant/sim_trade/astra_shadow/`：

| 文件 | 职责与接口 |
|---|---|
| `__init__.py` | 常量/惰性导出；零 I/O、不 import broker/live/strategy 重模块直到调用。 |
| `identity.py` | `verify_astra_target`、`validate_shadow_request`（配置错误预检，只读）、身份/程序摘要、固定 A 指纹/参数 hash。 |
| `models.py` | `ShadowFrame`、`RowFragment`/`FillBarFragment`、`MarketMeta`、`DecisionRecord/OrderRecord/FillRecord/DegradeRecord/ObserverHealth/ActualAObservation`；预算裁剪/规范化。 |
| `capture.py` | `ShadowCapturingMarketData`（透明委托 `LiveMarketData`，无额外 IO）、`TickCapture.note_context/note_result/note_final/build_frame`（纯内存、片段完整标志/裁剪）。 |
| `observer.py` | `AstraShadowObserver.start_async/on_tick/close/health`、`NullAstraShadowObserver`；异步 supervisor/白名单 env/断言器、队列（2 帧/1MiB）、watchdog/重启、后半段健康 sidecar、A-only 状态；配置错误由 identity 在启动前处理。 |
| `worker.py` | `python -m ...worker`：stdin `init/frame/sync/close`，冻结 A 运行时，只读片段/四账户/存储；无 broker/真实配置/凭证。 |
| `market.py` | `ShadowMarketReader`：只读 SQLite/只读 `LiveMarketData`/只读 loaders；`load_context`、`load_fragment(code,day,as_of,kind)`、`load_fill_bars`；持仓优先/共享缓存/deadline/预算/去重/缺数据码；不写 cache/DB。 |
| `variants.py` | `ShadowVariantPolicy`（4 策略）、`ShadowVariantRuntime` 包装冻结 A/共享原始信号/`entry_traces`、H+/S/R 纯判断与证据；R selector 供 `TradingEngine(buy_selector=...)` 或等价私有路径。 |
| `accounts.py` | `ShadowAccountRunner`：四账户独立引擎、窗口映射、时间因果 fill 事件、gap 不跨越、日终/关闭/恢复、费用拆分私有辅助、日汇总/净值和实际 A 指标采样。 |
| `store.py` | `ShadowStore.open/frame/orders/fills/positions/equity/actual_a/degradations/state/close`；单写事务幂等/只读原语。 |
| `query.py` | `query_shadow`、human/JSON 投影、只读打开/路径校验/截断、实际 A 与虚拟分区。 |

修改既有文件（实现阶段；本方案阶段不改）：
- `dragon_quant/cli.py`：仅既有 parser 节点加 flags；不新增子命令/parser 节点。
- `dragon_quant/commands/sim_trade.py`：转发 `--astra-shadow`；`logs --shadow` 分支；旧分支不变。
- `dragon_quant/sim_trade/lifecycle.py`/`worker.py`/`main.py`：冻结记录/公开状态/`run_sim_trade(astra_shadow=False)`/capture hooks/异步 observer 启停；默认路径行为/输出/退出码不变。
- `dragon_quant/review_account/engine.py`：仅可选 `buy_selector=None` 关键字默认路径严格等价（若实现选零改 engine，则影子内私有选择并增加对齐测试，不增公共策略接口）。
- **不改** `review_account/strategy/execution.py` 公共费用/成交函数与 `strategy/runtime.py` 公共策略接口；影子费用拆分私有辅助+测试。
- 测试：新增 `dragon_quant/tests/test_astra_shadow.py`、`test_astra_shadow_integration.py`、`test_astra_shadow_cli.py`；`test_architecture_rules.py` 加影子包依赖/无 broker 规则；不改 `e2e/coverage-map.json` parser 节点/计数。

## 10. 失败隔离、降级与隐私

- **父 tick 不阻塞/无外部 IO**：`on_tick` 只做纯内存有限拷贝/裁剪/`queue.put_nowait`；入队满 drop-oldest + 计数；所有 JSONL 管道/sidecar 文件/超时等待在 supervisor 线程；`close` 仅发信号+≤200ms 等待后 kill。A 原启动/账户校验/策略/订单/退出码/首 tick 时序不受影子设施故障影响；默认关闭零变动。
- **A-only 可见**：parent/supervisor 状态 `disabled/starting/ready/degraded/unavailable`；`a_only_running=true` 当 requested 且非 ready（包括启动中/失败/重启耗尽）；通过 lifecycle `status/start` 的 `astra_shadow` 字段、可选 A 输出/事件摘要、`observer_health.json`、`logs --shadow` 可见；不打印“影子已就绪/已开始记录”除非 ack。
- **故障处理**：worker 内每账户/每代码 try/except；策略异常→`strategy_runtime_error`，保留状态/降级；SQLite 异常 rollback+`ledger_store_failed`，不阻塞 A；队列/序列化/片段/行情/时间窗异常→对应码；输入缺失/冲突/部分/陈旧→降级且不伪造；`virtual_a` 对齐失败→`virtual_a_decision_divergence`；实际 A view 缺失/flow 阻断→实际 A 指标 null + 原因，不编造。
- **隐私**：影子文件 0600/目录 0700；库/查询/健康 sidecar 无 account_id/token/券商 raw/订单券商号；自由文本白名单+截断；查询拒绝路径穿越/符号链接/超限；worker env 白名单见 §3.4；无 broker 对象/真实配置/交易入口。
- **架构门禁**：AST 测试锁定影子包不得 import `sim_trade.broker/jimeng/jimeng_sidecar/storage/ledger/main/worker`（自引用除外）、`review_account.live_trade.trader/storage`、`infra.provider` 直接构造 broker，禁止 broker RPC/发单/写正式库函数；worker 启动 env 测试断言无 secret 继承；冻结快照/当前 workspace 只读测试。

## 11. 测试矩阵与可执行命令

全部离线：`DQ_TEST_ISOLATED_DATA_DIR` 临时根、fake provider/broker/clock、无网络/真实账户。**新增测试文件为实现阶段创建；既有命令文件已核对存在。**

| 类别 | 必测场景 | 位置 |
|---|---|---|
| 配置错误 vs 设施故障 | 非 A/源码 SHA/参数/活跃实例开关不匹配：启动前明确失败不连接/不发单/不替换；spawn 失败/init 超时/worker 崩溃/存储权限/队列满/只读仓库异常：A 启动校验/首 tick 时长/订单/退出码与关闭影子一致，A-only/degraded 明确可见、不报 ready；worker 环境无 token/account_id 继承、无 broker 模块/对象；冻结源码只读/当前 workspace 变更不影响 worker、懒加载失败降级、不宣称 sandbox | `test_astra_shadow.py` + `test_astra_shadow_integration.py` |
| 身份/能力 | workspace 路径/snapshot_id 不同但文件 SHA+params 同接受；snapshot 缺失/损坏/不兼容拒绝；名称 A 但版本变拒绝；risk 字段缺失/bool/非法降级；config 变新 scope | `test_astra_shadow.py` |
| 规则/片段 | H+/S 精确条件/按分边界/缺 3 日或量额/NaN/bool；R 首名/四分量/composite 第一-3/unknown/不足一手不回退/不叠加；quotes 仅标量不能构造 row；缺片段不评估退出/不替代开仓；候选池裁剪/不完整禁止开新仓；持仓优先、四账户共享一次读取；空池 vs 缺失 | `test_astra_shadow.py` |
| 时间因果/成交 | bar 结束标签 vs 开盘起点：10:00:30 决策禁用 10:01 及之前 bar（含之后收盘）；严格 bar_start>created_at + bar_end<=as_of；未确认/部分观察不可用；开盘/盘中/尾盘/午休/14:57/15:00；跌停卖不可成交保留至日终；停牌/缺 bar；缺帧/丢帧/重启不跨越成交；pending 过期/日终/关闭清理；T+1/整手/费用/印花/滑点/风控；四账户分歧/跨日/净值回撤手算 | `test_astra_shadow.py` + `test_astra_shadow_integration.py` |
| 对齐/实际A | 相同输入/无策略分歧：actual A 决策签名 == virtual A 决策签名；H+/S/R 分歧由规则证据解释；实际 A 仅取已确认 view：缺失/stale/flow unknown/cash flow 阻断给 null+原因，不把成交额/换手当净值，不新增 broker 查询；实际 A 区块与虚拟账户永不混算 | `test_astra_shadow_integration.py` |
| CLI/worker/查询 | `start --astra-shadow` 贯通 frozen/worker/foreground/`--once`；重复/开关不匹配；`start/status` A-only 明确；`stop`/重启去重/历史保留；`check --astra-shadow`/`run --dry-run --astra-shadow` 只读零副作用；`logs --shadow` JSON/human/旧 logs 不变、无库不建；help/import/关闭零新目录/文件；读写权限/符号链接/secret 脱敏 | `test_astra_shadow_cli.py` + `test_sim_trade_cli_integration.py` |
| 门禁 | `test_lazy_storage.py`、`test_cli.py`、`test_architecture_rules.py` 影子导入/无 broker；`e2e/test_sim_trade.py`+`e2e/test_coverage_map.py` parser 节点计数不变；`e2e/test_harness_safety.py`、`e2e/test_architecture_rules.py` | 见命令 |

**验证命令（文件核对：标 `[已存在]` 的均为当前仓库真实路径；标 `[实现新增]` 的为实现阶段创建）**：

```bash
# [已存在] 当前基线文档/架构只读验证（本阶段已运行）
.venv/bin/python -B -m pytest dragon_quant/tests/test_docs_consistency.py dragon_quant/tests/test_lazy_storage.py dragon_quant/tests/test_cli.py dragon_quant/tests/test_architecture_rules.py -q
.venv/bin/python dragon_quant/tests/e2e/harness/runner.py --self-check
.venv/bin/python -m pytest dragon_quant/tests/e2e/test_harness_safety.py dragon_quant/tests/e2e/test_architecture_rules.py dragon_quant/tests/e2e/test_coverage_map.py dragon_quant/tests/e2e/test_sim_trade.py -q
# [已存在] sim-trade/CLI 回归基线
.venv/bin/python -m pytest dragon_quant/tests/test_sim_trade.py dragon_quant/tests/test_sim_trade_cli_integration.py dragon_quant/tests/test_sim_trade_lifecycle.py dragon_quant/tests/test_sim_trade_live.py dragon_quant/tests/test_sim_trade_optional_auction.py -q
# [实现新增] 影子定向测试（实现阶段需创建三文件）
.venv/bin/python -m pytest dragon_quant/tests/test_astra_shadow.py dragon_quant/tests/test_astra_shadow_integration.py dragon_quant/tests/test_astra_shadow_cli.py -q
# [已存在] 全量离线核心与 E2E（实现完成后执行）
.venv/bin/python -m pytest dragon_quant/tests -q --ignore=dragon_quant/tests/e2e --ignore=dragon_quant/tests/smoke
.venv/bin/python -m pytest dragon_quant/tests/e2e -q
```
所有测试离线 fake/临时根，不触真实 `DQ_DATA_DIR`/凭据/券商。

## 12. 风险、限制与已确认/剩余决策

### 12.1 限制
- 影子成交是**观察模型**（严格时间因果下一可执行 1 分钟 bar 开盘价+既有滑点/费用/涨跌停），不是券商真实成交；虚拟净值不能与券商实际合并；样本少/空池/降级多不构成推广依据。
- 数据覆盖/晚写/回填/停牌/缺行情只能显式降级；虚拟停牌盯市可能与真实有差异（`mark_stale`）；实际 A NAV 依赖 A 既有已确认 view，无 view/flow 未知时指标为 null 并标 incomplete。
- 影子设施故障不阻塞 A，但会丢失/降级样本（A-only 状态可见）；历史不自动删除，长期磁盘增长需运维监控/外部归档。
- A 源码更新需 main 批准后更新固定指纹，否则启动前明确拒绝（配置错误）。
- 不宣称 OS sandbox；用户策略代码为可信冻结 A，隔离为进程/无 broker-凭证-真实配置/只读路径+测试，不替代 OS 级隔离。

### 12.2 main 已确认与普通默认
已确认：独立受管观察进程；固定 A 指纹/参数；`logs --shadow`；人类+JSON；活跃进程开关不匹配拒绝替换；配置错误启动前拒绝 vs 设施故障旁路降级；A-only 明确可见；时间因果/片段完整性/实际 A 视图限制。
无阻塞 `NEED_DECISION`。剩余普通细节本方案已定默认：影子成交用满足 `bar_start>decision_as_of` 且已确认的下一 1m bar open 经既有 `fill_price`；若 main 要改为其他已确认成交口径需同步调整测试（不改变观察性质）。

## 13. 实施顺序（计划，本阶段不编码）

1. `identity/models/capture` 片段/预算/裁剪 + `selection` 对齐钩子与 A 默认等价测试（不改公共费用/策略接口）。
2. `market/store/query` 只读/幂等/schema/无库查询/脱敏测试。
3. `variants/accounts` H+/S/R、时间因果/窗口映射/下一可执行/gap/费用拆分/实际 A 视图指标、离线多日全链路与手算。
4. `observer/worker` 异步握手/队列/断连/环境白名单/无 broker/A-only 可见/失败注入。
5. `main/lifecycle/worker/commands/cli` 接入；配置错误 vs 设施故障测试、B1/help/架构/E2E/覆盖门禁；交 main 验收。

## 14. 阶段 3 实现记录：实际接口、偏离与已知限制（2026-12-30）

> 状态：实现完成并交 main 验收；本节同步实际接口与相对上文的最小偏离，避免方案与实现脱节。

### 14.1 新增包与既有文件接入（实际）
- 新包 `dragon_quant/sim_trade/astra_shadow/`：`__init__.py`（常量 + PEP 562 惰性导出，零 I/O）、`identity.py`、`models.py`、`capture.py`、`observer.py`、`worker.py`、`market.py`、`variants.py`、`accounts.py`、`store.py`、`query.py`。
- 既有文件最小接入：`cli.py`（start/run/check 增 `--astra-shadow`；logs 增 `--shadow/--shadow-account/--shadow-scope`，未新增 parser 节点/顶层命令）、`commands/sim_trade.py`（转发与 `logs --shadow` 分支、人类 A-only 提示）、`sim_trade/lifecycle.py`（`start_run/begin_foreground` 增 `astra_shadow=False`、frozen 记录、活跃实例开关不一致 `shadow_mismatch` 拒绝、status `astra_shadow` 只读字段与配置预检拒绝），`sim_trade/worker.py`（将 `frozen["astra_shadow"]` 传入 `run_sim_trade`）、`sim_trade/main.py`（`run_sim_trade(astra_shadow=False)`/`run_check(astra_shadow=False)`、启动前只读预检、捕获包装与 `_shadow_finish_tick` hooks、输出/人类提示、dry-run 字段）、`review_account/engine.py`（仅新增可选关键字 `buy_selector=None`，默认严格走原逻辑）、`review_account/live_trade/__init__.py`（改为 PEP 562 惰性重导出，导入 `live_data` 不再触发 trader/broker 链路）。
- 新增测试：`dragon_quant/tests/test_astra_shadow.py`、`test_astra_shadow_integration.py`、`test_astra_shadow_cli.py`；`test_architecture_rules.py` 增加影子包依赖/无 broker/无网络/无正式库写入/惰性根导出规则。
- 文档同步：`README.md`、`docs/agent/trading.md`、`docs/agent/architecture.md` 与本节；未改根 `AGENTS.md`/公共 SDK/默认策略行为/其它研究文档。

### 14.2 实际接口/契约细化
- **配置预检**：`verify_astra_target(selection=None, strategy_ref=None, cfg=None, strategy_params=None)` / `validate_shadow_request(...)` 只读返回 `{ok,eligible,code,reason,files_sha,params,params_hash,target_identity_digest,effective_cfg_digest,program_identity_digest,scope_id}`；错误码 `astra_shadow_target_mismatch`/`astra_shadow_source_sha_mismatch`/`astra_shadow_params_mismatch`/`astra_shadow_snapshot_invalid`/`astra_shadow_snapshot_incompatible`/`astra_shadow_source_unverifiable`。`scope_id = "scope_" + program_identity_digest[:24]`。
- **worker 协议**：stdin/stdout JSONL `init`/`frame`/`ping`/`close`/`health` → `ack`/`pong`；init 校验 target/effective cfg/program digest、scope、冻结快照固定 A 指纹/参数、`descriptor.entrypoint=create_strategy` 且 `data_requirements` 含 `1d/5m`、runtime 可构造；不能重试的配置/能力 init 错误立即 `unavailable` 并保留根因码（不等待超时/不重试）；首次真实帧才 `ShadowStore.open`（目录 0700/文件 0600），帧事务失败回滚并恢复 runner 内存快照、回 `ack ok:false`（`ledger_store_failed` 等）；observer 以 ping/pong+ack watchdog 检测卡死/崩溃并重启（最多 3 次，不重放旧帧）。
- **worker 环境白名单**：`PATH/LANG/LC_ALL/TZ/PYTHONIOENCODING/PYTHONUNBUFFERED/PYTHONPATH/DQ_DATA_DIR`；`DQ_TEST_*` 仅在显式 `extra_env_allowed` 白名单且不含 TOKEN/SECRET/COOKIE/JIMENG 时传入；永不继承 `DQ_JIMENG_*`/token/proxy/cookie。
- **只读行情补读（round-01 B1/B5/B6）**：父帧完整片段优先；缺失的持仓/挂单/候选按“持仓→挂单→候选”优先级由 worker 用 `ShadowMarketReader` 有界补读：`assets.db._connect_readonly` 精确查询严格日历 T-1 的 prep 快照/龙头/竞价（缺库/缺表/锁/损坏→`pool_source=unavailable`，绝不当作可用空池；legacy 池不借用旧快照元数据）；真实 `LiveMarketData(read_only=True)` + `MarketData(cache=_ReadOnlyCache)` + 延迟构造的既有 TDX provider（无券商凭证、不写普通缓存、不触 broker），分钟由 `_normalize_minute_bars` 归一化 start-label 并校验截至 `as_of` 的连续前缀与最新已确认 bar 新鲜度（`minute_stale`/`minute_prefix_incomplete` 降级），日线严格过滤 `< day`（截至 T-1）且需 ≥20 预热；每次 provider 调用有界 deadline（daemon 线程 join，超时记 `market_read_deadline`），同帧/同分钟结果缓存去重、每帧最多 12 个额外代码。
- **四账户与成交**：`ShadowAccountRunner` 复用 `TradingEngine`（`buy_selector` 仅 r 账户提供）、`execution.fee/planned_buy_quantity/sell_quantity/apply_sell_fill/track_peak`、`risk_governor`/`rank_key`；`shadow_orders/shadow_fills/shadow_positions/shadow_equity/shadow_day_accounts/shadow_actual_a_observations/shadow_degradations/shadow_accounts_state` 按 §7.2；`shadow_frames` 额外含 `duplicate_count`（§7.2 允许补列）。影子私有 `split_fee(amount, side, cfg)` 的 `commission + stamp_tax == execution.fee == fee_total`（测试断言）。
- **查询实际 schema**：`query_shadow(account_id, trade_date=None, shadow_account="all", scope_id=None, tail=100, data_dir=None)` 返回 §8 全套键，并额外包含 `orders`（挂单生命周期/状态/未成交原因/受限原因/脱敏 metadata，按账户/scope/date/tail 过滤）、`effective_cfg_digest`、`shadow_program_version`、`messages`、`pool_state_note`、`meta.health_sidecar`（不改变既有键语义）；只读连接 `open_readonly` + 本地 `sqlite3.Row` 投影；缺库不创建、路径符号链接拒绝 `path_symlink_rejected`、非空 WAL 缺 `-shm` 返回 `ok:false,error_code:"readonly_unavailable"` 且不创建 sidecar；人类输出中文分节（含挂单/成交、实际 A 单独区块与限制说明）。所有持久化/查询/健康/降级 detail 对实际 A view 做白名单脱敏（只留 `equity/risk_equity/available_cash/peak_equity/flow_status/flow_block_reason/cum_inout/positions_count/at` 等标量，严禁原始 `cash` 容器/账户明文），对信号 `strategy_ref`/错误文本去除 workspace 绝对路径与敏感键。
- **A 输出/人类提示**：仅请求 `--astra-shadow` 时在 `run/check` 结果与 loop summary 追加 `astra_shadow`；`start/status` 由 frozen `astra_shadow` 与只读健康 sidecar 生成 `enabled/state/a_only_running/degraded_reasons/last_error_code`（未 requested/未 enabled 时不出现，旧输出不变）；人类终端在非 ready 时打印“仅 A 运行，影子未就绪/已降级（原因）”。

### 14.3 与方案的最小偏离/明确口径
1. **`run --dry-run --astra-shadow` 不因非 A 目标失败**：dry-run 为只读预演，保留原 dry-run 隔离语义并返回 `astra_shadow:{requested:true,started:false,reason:"dry_run_readonly",eligible,code}`；非 dry-run `run/start` 仍在连接券商前以配置错误拒绝，`check --astra-shadow` 仍将不匹配加入 `issues` 并使 `ok:false`。
2. **`legacy pool`/无候选来源日**：当无 prep 快照来源日时不以 `candidate_source_write_time_unknown` 判无效（避免把无 lineage 的 legacy 空/池一律降级）；只有存在来源日却无法解析写入时刻才降级并 `fallback_a`。
3. **跨交易日连续缺口**：`MAX_CONTIGUOUS_GAP_MS` 仅在同一 `trade_date` 内判定；新交易日首帧不因隔夜时间差被判 `frame_gap`，上一日挂单不清洗到次日（标 `day_end_unfilled`/不跨日）。
4. **卖出优先落点**：同一帧若出现/存在等待中的 SELL 与新 BUY，则取消同帧新 BUY 并记 `sell_priority` 降级（不落委托），保留原 SELL；不改变共享 `TradingEngine` 既有默认排序/默认路径（`buy_selector=None` 逐位等价，回归测试锁定）。
5. **停牌/不完整持仓盯市**：片段不完整时按片段 `prev_close`/最后已知收盘写 marks（`mark_stale`），不评估退出、不改价、不伪造卖单；`exit_data_missing` 降级记录。
6. **R 替换记录**：R 选择器将原首名标 `replaced_out`、替换者标 `replace`（证据含原首名/替换者 code/composite/四排序分量/风险态与逐候选原因）；无合格替换保持首名 `r_no_eligible_replacement`。

### 14.4 已知限制（未改变观察性质）
- 本阶段未连接真实券商/真实行情网络、未启动真实交易或实际 Agent；真实验证采用离线 fake/临时根与合成冻结快照夹具，真实冻结 A（`/Users/bing/dragon/snapshots/afe3cc8e1ae03a83`）仅做只读 manifest/SHA 核对（见交付证据）；生产只读补读依赖本机已有 provider 交易日缓存/只读 `assets.db`，缺失即显式降级，不自动补行情。
- 实际 A NAV/回撤仅来自 A 主进程已有已确认 `view` 的脱敏标量，观察期外历史/现金流缺失不推断；SSE/真实券商成交与观察模型可能不同；影子历史不自动清理。
- 未宣称 OS sandbox；边界由独立进程、无 broker/凭证/真实配置、只读存储与测试证明。
- 09:25–09:30 `plan_only` 窗口影子不创建可成交挂单/不伪造虚拟信号；在缺少完整候选片段时按 `pool_incomplete` 降级（实际 A plan 摘要仍在 `actual_a` 可见）；如后续需逐条虚拟 plan-only 对照需扩展帧片段协议。

### 14.5 round-01 审查返修记录（B1–B6 / W1–W10）
- **B1**：默认只读补读改为真实 `LiveMarketData(read_only=True)` + `_ReadOnlyCache` + 延迟 TDX provider（`provider_factory` 可注入 fixture）；严格 T-1 日线与分钟前缀/新鲜度/start-label 归一化；父帧优先/持仓与挂单优先/缓存去重/预算/deadline；移除对从不落盘的 1 分钟文件缓存的依赖。`review_account/live_trade/__init__.py` 惰性化确保 worker 导入 `live_data` 不再级联 broker/trader。真实冻结 A 隔离 E2E 证据见 `implementation/round1/demo_real_a_*`。
- **B2/W6**：实际 A `view_nav` 白名单化（剔除原始 `cash` 容器/账户明文）；store/query/健康/降级 detail 递归脱敏（`account_id`/token/raw/cash/绝对路径）；决策 `raw_signal` 使用 `sanitize_signal` 去除 `strategy_ref.workspace`/敏感键。
- **B3/W4**：worker 新增 `ping`/`pong` 与 `close` ack 握手；observer 有 heartbeat/watchdog（超时杀进程并重启，耗尽→`unavailable`+根因码）、init 不可重试错误立即降级不超时重试；`close()` 有界等待 close ack/退出，超时/未 ack 记录 `close_ack=false`/`unacked_frames`/`final_incomplete=true` 且状态 `degraded`，不静默标 closed；`--once`/final 队列优先保留 final 帧。
- **B4**：worker 每帧处理前 `runner.snapshot_state()`，异常回滚内存状态/已加载标志/计数并补记降级；存储不可恢复时丢弃连接，后续帧从 SQLite 重新加载，防止 phantom 持仓/现金/成交。
- **B5/B6**：只读快照/龙头查询读取失败上抛或返回 `unavailable`（缺库/缺表/锁）；严格日历 T-1 精确查询，绝不读取 T-2/T-3 旧快照；legacy 池不携带 prep 来源元数据；非 T-1 来源/写入时刻未知/回填均降级并 `fallback_a`。新增只读 DB fixture 测试与账户接收测试。
- **W1**：`run --dry-run --astra-shadow` 对真实固定 A 仅做只读预检（`shadow_precheck_only`、`astra_shadow.eligible`、reason=`dry_run_readonly`），不连接券商/不运行用户策略/不发布快照；无 `--astra-shadow` 仍保持原 dry-run 用户策略拒绝。
- **W2**：`classify_frame` 对已存在 `frame_id` 比较 `input_digest`，同 slot 不同 payload 真实命中 `conflict` 并记 `frame_conflict`；同 payload 仍 `duplicate` 幂等。
- **W3**：`ShadowCapturingMarketData`/capture 按 `(len, first/last ts, last close)` 签名跳过未变化日线/分钟重复序列化与增量合并，仅收集本 tick 读取 + 持仓 + 候选代码片段，构建片段即套用 30 根历史/240 根分钟上限；`fit_frame` 浅拷贝避免整帧深拷贝。
- **W5**：`query_shadow` 增加 `orders` 字段与 human 挂单明细（status/restricted_reason/metadata 脱敏），可见 pending/expired/cancelled/gap/day_end/observer_closed 未成交原因。
- **W7**：14:57–15:00 `_marks_step` 在共享引擎 marks 更新外显式调用 `track_peak` 更新持仓最高价/最高收益，仍不发新单/不评估退出。
- **W8**：H+/S 通过交易日历校验“恰好最近 3/2 个交易日”完整窗口（不连续/缺日/零量/非有限均降级保留 A）；R 对开启的 auction/prep/factor 分量缺失或非数值不伪造相等（`r_component_unknown` 降级不替换）。
- **W9**：worker 每帧审计 `actual_a.decision_signature` 与 `virtual_a` 实际选择（SELL 优先；比较 side/code/reason/position_pct/exit_fraction）；实际 A 被账户/券商/前置闸门阻断时以 `actual_a_gate` 解释不记策略分歧；否则不一致记 `virtual_a_decision_divergence`、标记该帧 `valid_sample=false` 并将该帧 `virtual_a` 决策标无效。
- **W10**：新增可提交独立 fixture 真实 observer+真实子进程 worker+IPC+SQLite+query 端到端测试（真实 `LiveMarketData`+fake provider+合成冻结快照，不含真实 workspace 依赖）；真实冻结 A 隔离 E2E/CLI `run --once --astra-shadow`/CLI `logs --shadow` 人类+JSON/worker env+import 审计证据在 `implementation/round1/`；`live_trade/__init__.py` 惰性化、storage 单连接白名单（新增 shadow store 独立站点）与架构规则同步。

## 15. Round-02 账本/健康状态补丁（2026-12-31）

- **日收益与回撤口径**：`shadow_day_accounts` 增量列（幂等补列）`day_return_status/day_return_reason/prev_close_date/prev_close_equity/baseline_usable/baseline_reason/close_valid/day_complete/intraday_peak_equity/intraday_max_drawdown_pct/missing_marks`；完整连续交易日以 `open_equity=前一交易日有效收盘` 计算日收益（含隔夜），首日基准 100000；`peak_equity/max_drawdown_pct` 改为历史最高收盘净值/最大收盘回撤，跨日/跨进程/同日重启保留；日内峰值/回撤独立保存在 `intraday_*`（不改 `TradingEngine` 风控）。早收（<15:00）标 `interrupted` 且日收益 null/`early_close`；前一交易日未收盘（`previous_day_not_closed`）、缺失（`missing_previous_trading_day`）、收盘无效（`previous_close_incomplete`）、缺盯市（`missing_marks`）、中途启动（`started_mid_day`）均 `day_return_status=incomplete` + null，绝不拿首帧/非连续净值冒充完整日收益；`valid_sample`（信号有效性）与 `day_complete`（账户完整日）分离。
- **实际 A 观察基准**：只在确认且 flow 正常时以 `risk_equity` 建基准，绝不回退 `equity`；flow 阻断/缺失或 risk_equity 缺失时 `series_status=incomplete`（nav 全缺为 missing）、收益/回撤 null 并保留 degraded_reason；已有旧错误基线（无 `baseline_risk_equity`）不再沿用。
- **观察器健康/文案**：`health()` 增 `closed/shutdown_state/close_ack/final_incomplete`；`shutdown_state` 区分 `clean`（`closed`+ack+完整）、`interrupted`（已关闭但尾帧/ack 不完整）、`a_only`（运行中降级/未就绪）、`running`、`unknown`；`a_only_running` 仅在未关闭的降级/启动期 true。`query_shadow`、`_shadow_public`、CLI `run/start` 人类文案与 `logs --shadow` 人类输出统一：正常关闭显示“已正常关闭”，中断显示“中断关闭”，仅运行中降级才显示“仅 A 运行”，未知显示“未知/未运行”。
- **README**：示例显式 `--strategy user:astra_with_data`（默认 builtin），并注明启用影子需新实例、不支持热加载。
- **隔离基线复核**：见 `implementation/round2/baseline_isolation.md` 与 `baseline_unit_copy.txt`（HEAD+baseline.txt 列出的基线修改在独立无真实数据副本重建；README/docs 等非测试重叠内容无法逐字还原已说明；5 项原有失败复核结果）。
