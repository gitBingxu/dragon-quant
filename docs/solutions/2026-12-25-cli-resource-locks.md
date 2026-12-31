# 2026-12-25 共享资源并发治理（DQ-LOCK-01）

## 目标与边界

同一主机、同一物理数据目录下，cron `auction`、量化前置（`sim-trade` 后台 prep）与多账户
会共用 `assets.db` / `dragon.db`。目标是：**同一共享资源按实际存储根串行，独立日期/账户/
只读查询并行；消除慢进程覆盖快进程、失败被缓存洗白、崩溃遗留 running、锁外镜像绕过**。

不做：全 CLI 大锁、SQLite 跨网络长事务、进程内锁替代跨进程锁、新 CLI 参数、额外依赖、
修改策略/收益/账户门禁参数。不改变只读命中/帮助/查询零副作用（旧库无锁文件、无 DDL、
dry-run 无锁文件）。

## 统一门面（Facade + Context Manager + SingleFlight）

- **门面**：`dragon_quant/infra/storage/resource_locks.py`。业务模块只经 `resource_lock`
  / `multiple_resource_locks` 获取共享锁，不直接拼锁路径或操作 `flock`/`msvcrt`。
- **上下文管理器**：进入时按 `实际存储根 + 规范化资源键 + 日期/对象 ID` 加锁，退出只释放
  本次成功获取的句柄；业务体异常原样上抛。同线程同键可重入（计数管理），跨线程/跨进程
  仍互斥；不同资源按固定锁序获取，违反顺序抛 `LockOrderError`。
- **SingleFlight**：竞价用有效请求身份 + 可核验批次记录合并相同在途/已完成结果；等待者
  锁内复查，成功批次直接复用（不重复采集），失败/部分/损坏/血缘不同不复用；并发失败把
  先前标的与原因合并给等待者，单次调用只重试自身一轮，不形成失败复用死循环。
- **底层原语**：`dragon_quant/infra/storage/lock.py` 继续提供无等待 `process_lock`
  （research/sim-trade 账户运行锁兼容）；只有竞争 errno 映射 busy，权限/磁盘等真实 I/O
  错误原样抛出；失败路径不 unlock。锁文件稳定保留不删除；owner 元数据仅 pid/hostname/
  started_at/resource/identifier，无凭据；busy 错误 `ResourceLockBusy.as_dict()` 结构化，
  CLI/Web 输出 `error_type=lock_busy` + `lock` 字段并退出非零/HTTP 409。

锁路径：`<实际存储根>/locks/<resource>__<safe_identifier>.lock`（根用 `realpath` 归一，
支持符号链接/路径别名；`--target-dir` 与显式 db_path 用目标父目录；测试目录同理）。
等待使用单调时钟有界轮询，支持 Event/可调用协作取消（`cancellation_scope` 让深层锁等待
感知 prep 后台取消）。

### 实际锁键与等待预算

| 资源键 | identifier | 默认预算 | 模式 | 覆盖入口 |
|---|---|---|---|---|
| `derived_guard` | `global` | 180s | 写方共享 / purge 独占 | `prep` 运行与快照写、`auction` 采集/重算整轮共享、`factor build` 及因子 SQL 写、`assets pull --apply` 恢复 prep/factor、`assets purge-derived --apply` 独占 |
| `prep_input` | `<trade_date>` | 180s | 采集/发布共享；prep 写/恢复独占 | prep 快照内容写入与恢复（与依赖该 T-1 快照的 T 日竞价采集/发布互斥；按内容摘要在发布前复核） |
| `config` | `global` | 5s | 独占 | `sim_trade.config.save_config/clear_config`（读→合并→原子替换/清除） |
| `auction_v2` | `<trade_date>` | 60s | 独占（factor 读上游用共享） | `run_auction`（含 force）、`run_auction_recompute`、`save_auction_asset`/`replace_auction_snapshots` 直调、云端 auction 恢复、factor 构建读 auction |
| `prep` | `<trade_date>` | 180s | 独占 | `run_prep`（含 force/recompute/补采）、`save_prep_assets/save_prep_snapshot` 直调、`merge_auction_opening_prints`、`backfill-stock-daily`、云端 prep/snapshot 恢复 |
| `dragons` | `<source>:<trade_date>` | 120s | 独占 | scan Phase F 持久化、`scan.storage.dragons` 主写+镜像、review 回写、`dragons_mirror` 直接写、`assets backfill-dragons` |
| `signal_ledger` | `global` | 10s | 独占 | 旧 `buy`/`sell`/`run_cycle`（从读状态到最终信号写入；`--live` 只读计划不加锁） |
| `factor` | `<trade_date>` / `static:static-factor` / `fin:<partition>` / `fin:static-fin` | 120s | 独占 | `engine.build_date`（日期键 only/全量/区间/workspace/报告；区间逐日释放）、静态 registry/model 写与 fin/observed/report/xdxr 直接写、factor/fin 同步恢复与导出 |
| `scan`（保留序） | `<date>:<source>` | 120s | — | 扫描写实际经 `dragons` 日期源锁协调（不同 top 共享龙头） |
| `bs_eval` | `global` | 120s | 独占 | `run_bs_eval`（CLI/Web 子进程共用数据目录写锁） |
| `review_account_run` | `run:<run_id>` | 立即 busy | 独占 | `run_incremental_review_account`、增量追加、删除（含 Web DELETE）；全量不同 run 不持此锁 |

### 固定锁序

`derived_guard(10) < config(20) < auction_v2(30) < prep_input(35) < prep(40) <
dragons(50) < signal_ledger(60) < factor(70) < scan(80) < bs_eval(90) <
review_account_run(100)`

多锁一律经 `multiple_resource_locks` 按序进入；不在 SQLite 事务内等待资源锁（先在锁外
获取资源锁，再开连接/短事务）。

## 竞价批次证据（KR2/KR3）

`assets.db` 增量幂等新增本地协调表 `auction_runs`（写路径 `migrate=True` 才建表；旧库只读
命中不建表/无锁文件；**不进任何 assets_sync 单元**）。关键列：唯一 `batch_id`、
`trade_date`/`source`/`mode`、`request_key` + `request_json`、`input_digest`、
`status(running/success/partial/failed/interrupted)`、候选/保存/空/失败/行情缺失 JSON 与计数、
`failure_json`、`snapshot_saved_count/snapshot_ok/snapshot_digest/publish_error`、
`empty_pool/exit_code/result_payload_json`、起止时间、`invalidated_at/reason`。

- **流程**：读快照（普通 CLI 命中零锁文件，但当日已有非 `success`/失效批次时不返回
  `ok=true`/`failed=[]`；旧库无批次仍保留历史只读契约；交易前置
  `require_verified=True` 不走无锁快路径）→ 获取 `auction_v2:<date>` 锁 → 解析有效请求
  （候选/池语义/prep 依赖日期与 T-1 快照内容摘要；读候选期间持 `prep_input` 共享）→
  锁内复查成功采集批次（相同 request_key、`mode=collect`、snapshot_digest 与当前快照
  一致才复用）→ 新批次 `begin_auction_run`（旧 running 标 `interrupted`，旧完成证据
  标失效）→ 采集/逐股资产/评分 → 发布前在 `prep_input` 共享锁内复核 T-1 快照内容摘要
  仍一致（变化则批次 failed、不发布过期成功）→ 同事务替换快照与终态。
- **同一短事务**：快照整日替换（`replace_auction_snapshots`）与批次终态更新在同一
  `BEGIN IMMEDIATE` 事务；空池成功也会清空当日旧快照并记录 `empty_pool=true`；无可发布
  payload 时只更新批次失败/部分状态，不删除既有快照。
- **不完全即不可证明成功**：失败、空盘口、行情缺失、资产读取失败、评分失败、快照发布失败
  都使批次非 `success`（`partial`/`failed`）；旧库无批次记录的快照仍可历史/普通 CLI 只读
  查询，但交易前置不视为量化前置成功。
- **失效**：重算/强刷/新采集开始、失败、直接改资产/快照、云端 prep/auction 资产或快照恢复、
  T-1 prep 快照内容变化（同日期重算/恢复也按内容摘要在同一事务使依赖该日的批次失效）
  均使旧证据 `invalidated_at` 置位；`get_current_auction_batch` 还校验当前快照摘要一致，
  交易前置进一步校验 `batch_id`、`request_key`、`mode=collect` 与当前有效批次完全一致。
  `prep_input` 锁使采集窗口内不能并发修改对应 T-1 快照，发布前复核避免过期成功。
- **等待者**：并发失败保留标的与原因（去重合并）；部分/失败批次不复用，下一等待者重新
  尝试一次；全失败不会循环复用失败结果。

## 交易前置与共享写入口

- `prepare_live_inputs` 绑定取消上下文，竞价 `run_auction(require_verified=True,
  cancel=...)` 在锁内按真实候选/参数/池/血缘/`mode=collect` 核对并只复用匹配的完整采集
  批次；重算成功不可冒充采集成功。live 侧严格核验确切 `batch_id`/请求键/快照摘要/
  完整模式（`auction_runs + 当前快照`），无证据、二次读取失败、损坏、过期、无 batch_id
  旧记录均在交易前置阻断（未知不当作成功）；因子构建后再核验一次，无需 factor 的
  返回与持久化/运行中 session 复用同样按 `wait=False` 即时共享锁核验，不阻塞主循环、
  保护性卖出与 status/stop。因子证据要求全部 `produced_by` 因子的行数仍不少于已产出行数，
  不能保留某一行/单个因子就放行；默认关闭增强不做强制校验。在途/未完成/失败/证据失效不
  放行依赖前置的买入，auction 非成功时跳过依赖竞价的 factor 构建；因子构建参与上游
  `auction_v2` 共享锁，构建后失效重新核验。
- `prep` / `factor` / `scan` / `review` / 龙虎镜像 / `assets backfill-dragons` /
  `backfill-stock-daily` / `buy`/`sell`/`cycle` / `config set/clear` / `review-account`
  增量续算与删除 / `bs-eval` 均按上表加锁；读取/查询/dry-run/`--live` 计划不加锁不建锁文件。
- 静态因子/fin：`factor build` 与直接写 registry/model 使用 `factor:static:static-factor`
  排他锁；`fin` 的 observed/report/raw/xdxr/calibration 直接写与同步恢复/导出共用对应
  `fin:<partition>`/`fin:fin-<period>`/`fin:finraw-<period>`/`fin:static-fin` 键；不同日期
  普通构建只在静态注册表短事务串行，其余阶段并行。
- `assets push` 非 dry-run 按目标资源持共享读锁逐分区读取（源内 `BEGIN` 只读事务保证
  跨表一致快照）；`assets pull --apply` 恢复在业务写入口加锁并失效受影响竞价证据；
  `purge-derived --apply` 持 `derived_guard` 独占，与 prep/factor/auction 采集及重算的共享
  守护互斥；删除 `prep_snapshots` 与按请求中 prep 日期失效依赖竞价批次在同一条 SQLite
  事务内完成（若保护计数变化/异常回滚则两者均不变；旧库无 `auction_runs` 兼容；不删
  `auction_assets`/`auction_snapshots`/历史行；失效仅限实际依赖该被删日期的批次）；
  `plan_purge`/dry-run 只读无锁零副作用；该协调只用全局共享/独占守护，不为每日期占用
  大量句柄、不持 SQL 事务等待文件锁。
  `DataCache._persist` 同目录临时文件 + `os.replace`，避免半份缓存。

## 失败与恢复

```mermaid
flowchart TD
  A[调用方: auction/prep/factor/...] --> B{只读命中 / dry-run?}
  B -- 是 --> C[零锁文件只读返回]
  B -- 否 --> D[按实际存储根解析资源键]
  D --> E{等待预算内获取?}
  E -- 等待中取消 --> F[ResourceLockCancelled 上抛 / 后台取消]
  E -- 超时/立即忙 --> G[ResourceLockBusy 结构化诊断非零退出]
  E -- 已获取 --> H[业务写事务/计算]
  H --> I{竞价批次?}
  I -- 是 --> J[begin: running 标旧证据失效]
  J --> K[采集/评分/短事务发布快照+终态]
  K -- 崩溃/异常 --> L[后持有者标 interrupted; 重新尝试]
  K -- 成功 --> M[success + snapshot_digest]
  H --> N[退出仅释放成功获取句柄; 稳定锁文件保留]
```

崩溃释放依赖 OS 文件锁自动释放；后来持有者在 `begin_auction_run` 中把遗留 `running` 标为
`interrupted` 并写入 `failure_json={"reason":"process_interrupted"}`，随后可重新采集或
用重算恢复。显式取消不留下 running（终态 failed/cancelled，不发布伪成功）。

## 回退限制与已知边界

- `flock` 只在支持 POSIX 文件锁的平台提供共享读锁；Windows `msvcrt` 无共享锁，`shared=True`
  降级为独占（正确性优先，可能增加并行度损失）。
- 资源锁只约束本仓库写入口；外部脚本/手工直接写 SQLite 文件不受锁保护（仍受 SQLite
  WAL/事务约束，旧批次会因摘要/证据校验失效）。
- 单日业务锁内可能包含 provider 网络请求（auction/prep 当前设计）；放弃全局大锁换取日期/
  账户并行，等待预算按任务类型分级。
- 进程内 `process_lock`（research/sim-trade 账户运行锁）保持无等待语义，不与共享数据锁
  混用；Web 账户单飞 `ACCOUNT_HEAVY_LOCK` 保留。
- 运行协调表 `auction_runs` 只在本机，不进入云端同步；`assets purge-derived` 不删除它，
  但 `/api` 查询与旧库只读路径绝不创建锁文件或 DDL。

## 验证

- 新增 `dragon_quant/tests/test_cli_resource_locks.py`：独立子进程、同临时根/隔离 HOME+
  `DQ_DATA_DIR`、禁网假数据，覆盖跨进程等待/超时/取消/崩溃释放/锁序/IO 错误、竞价慢
  partial vs 快 complete、等待者复用、失败/空池/重算/强刷失效、live 阻断与 factor 跳过、
  旧库只读零锁文件、配置并发合并、run_id 续算/删除立即 busy、龙虎镜像锁、factor/prep
  同日串行异日并行、purge 派生互斥、bs-eval 写锁、DataCache 原子写；增量返修补充 F1-F5
  实际 CLI/脚本子进程反例（候选变化/legacy→prep/重算不冒充采集/二次读失败/force 替换
  批次/失败后真实成功恢复）、T-1 prep 快照内容变化与采集窗口复核、factor 静态/fin 锁键
  竞争、因子证据集合行数校验与锁等待取消；B1 回归（purge 后 current/verify 拒绝、同事务
  回滚、采集窗口与 purge 互斥、dry-run 只读无锁、非依赖批次/保护资产不动）与 W1 回归
  （saved-probe 持久化前置失效、运行中 session.prep 被 force/重算/恢复失效且默认关闭不
  受影响；同根两条 auction CLI + 两账户 sim-trade 受管 worker/fake sidecar 四进程场景，
  单次采集、无订单、两账户 verified_stopped）。
- 常规门禁：`PYTHONDONTWRITEBYTECODE=1 DQ_TEST_ALLOW_REAL_DATA=0 .venv/bin/python -m
  pytest dragon_quant/tests -q -p no:cacheprovider --ignore=dragon_quant/tests/e2e
  --ignore=dragon_quant/tests/smoke`、E2E self-check 与 `pytest dragon_quant/tests/e2e`、
  `npm test`、`git diff --check`。
