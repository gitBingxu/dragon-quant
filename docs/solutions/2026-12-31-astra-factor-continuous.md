# 2026-12-31 Astra 因子化证据消费、09:25 定向构建与 `--continuous` 连续运行

> 阶段 3 实现记录（ASTRA-F01）· 基线 `feat/simu-account 2f0a3f0`
> 范围：KR1 策略证据迁移到因子层、KR2 sim-trade 09:25 证据门禁、KR3 显式 `--continuous`。
> 正式安装（Round-2，main 授权）：2026-12-31T11:32:38Z 已将候选三文件安装到 `/Users/bing/dragon/strategies/astra_with_data`，原文件备份于 `/Users/bing/dragon/backups/astra_with_data/20261231T113238Z`；默认选择/旧快照/参数/其余策略保持不变。
> 不包含：主机唤醒/自启、真实券商连接/实盘下单验证、commit/push。

## 总体结构

```mermaid
flowchart LR
  subgraph KR1["KR1 证据因子与策略适配"]
    S["user:astra_with_data 候选<br/>required=[] evidence=9"] --> FZ["freeze_strategy<br/>ref.evidence_factors + factor_versions"]
    FZ --> RT["UserStrategyRuntime<br/>按来源分日期读证据"]
    RT --> FR["FactorReader<br/>冻结版本/名称子集/invalidate"]
    FR --> FV[("assets.db factor_values")]
    RT --> ST["AstraStrategy<br/>ctx.factors 双证据预算"]
  end
  subgraph KR2["KR2 09:25 定向增量证据构建"]
    P["prepare_live_inputs<br/>evidence_factors + factor_versions"] --> A["竞价采集+批次核验"]
    A --> B["仅证据因子: auction@T + prep@严格T-1"]
    B --> V["verify_evidence_factors<br/>版本/行/来源meta/批次再核验"]
    V -->|成功或合法缺失| BUY["允许新买（策略按旧预算）"]
    V -->|基础设施失败| NOBUY["禁新买 可重试"]
    SELL["卖出/对账"] -.独立.-> BUY
  end
  subgraph KR3["KR3 显式 --continuous"]
    C["start/run --continuous"] --> CTL["ContinuousController<br/>进程内状态机 + 日历/休眠"]
    CTL --> DAY["每交易日新会话<br/>新 broker/账户复核/同一冻结ref新runtime"]
    DAY --> P
    DAY --> SET["15:00-15:06 结算"]
    SET --> L[("sim_trade_continuous_days")]
  end
```

## KR1：证据因子 + 冻结运行时

- 新增 `infra/factor/builtin/prep_evidence.py`（5 因子，不经 `review.config_hash` 门禁，保留 v1 快照原始字段；日期不符/重复/非数组 fail-closed）与 `auction_evidence_level/auction_evidence_written_at_ms`（2 因子，v2/无 error/unverified False/非明细缺失/`data_quality.status=="ok"`/日期==T；非法 strength 类型拒绝）。全部 `default_enabled=False`、`owner="factors"`、`pit_rule=derived`。
- `infra/factor/evidence.py`：`check_evidence_versions` 单一版本校验（冻结版本缺失/漂移/未知/非证据源拒绝）、`evidence_build_plan`（auction→T，prep→严格 T-1）、`ensure_evidence_factors`（按已有源快照日期增量补建缺失冻结版本，含区间首日前一 prep 快照；幂等并回读版本复验）。
- `workspace/catalog.py`/`main.py`/`snapshots.py`：`evidence_factors` 字段校验、冻结 ref 同时覆盖 required+evidence 版本（重名 required 优先）、参数变体与 `ref_identity` 保留/区分。
- `workspace/factors.py`：`FactorReader.values_for(names=..., versions=...)` 子集读取不修改实例版本；严格模式缺版本返回 `version_not_frozen` 不回退 latest；`invalidate(trade_date=None)`。
- `review_account/strategy/runtime.py`：`UserStrategyRuntime` 证据通道按 `source` 分日期读取（prep 严格 T-1 由引擎权威交易日历精确匹配/auction T）；读取异常、版本/reader 故障抛 `EvidenceFactorError` 显式阻断新买（历史/CLI 显式报错；实时整批不买单可恢复），仅合法单票缺失回落旧预算；`evaluate_exit` 不访问证据通道；`FrozenRuntimeProvider`/worker/shadow worker 注入只读 `FactorReader`；旧 ref 无 `evidence_factors` 视为 `[]`。
- 历史回测写入口：`review-account` 全量/增量对非空证据策略先调用 `ensure_evidence_factors` 并校验版本，失败 `evidence_factor_prepare_failed`；`factor build --evidence-strategy <id> --from/--to|--date [--workspace]` 为显式增量入口；只读查询/列表/状态不触发构建、不加载用户因子代码。
- 策略候选（隔离验收；Round-2 经 main 授权安装到正式目录）：`/private/tmp/astra-factor-plan.XtBtYqkH/implementation/candidate/astra_with_data/{strategy.py,strategy.json,test_astra_with_data.py}`
  - `strategy.py` SHA256 `378bb69acabc6d115f36e5c3aec3ad3b4d2f8b37a84e96f551e2a33cd73dbe53`
  - `strategy.json` SHA256 `b6657045d64a80f269b1ae9daacd63840a16699cd901ea891be6f2512617e4fa`
  - `test_astra_with_data.py` SHA256 `d140620e689d9547a05792cb324c7e2bf69ccda7e4214951dfd2b15157285c68`
  - 候选仅从 `ctx.factors` 读取 9 个证据因子（7 新增 + 既有 `auction_strength/auction_is_weak`），保留候选池/优先级/七参数/买卖链/价格风险/七参数；无 `assets.db` 直读；隔离测试 `ALL PASS`。
- 影子：`astra_shadow/identity.py` 固定 SHA 指向候选两文件并 bump `virtual_a=a-v2`；`worker.py` 注入只读 FactorReader。Round-2 安装候选后正式 workspace 两文件 SHA 与固定身份已一致（离线 `verify_astra_target`/`validate_shadow_request` 均 ok=true）。

### 隔离回放验收（`DQ_DATA_DIR` 指向隔离副本，cache-only，不写正式库）

- 输入：`/private/tmp/astra-account-path-20261229/data` 冻结副本 + `run19-depth12000-20261227-131230` 缓存；工作区副本 `implementation/replay/ws_old`（旧文件/旧快照 afe3）与 `ws_new`（候选文件/新快照 de6055）。
- **Round-1 返修后复跑（最终代码）**（`implementation/replay/evidence/round1_compare_{run19,ext_1225,1229}_final.json`）：`2026-06-22..2026-12-23` 旧/新均 `final_equity=256960.462872`（净收益 `156.960462872%`、104 笔、最大回撤 `-17.316401775506996`、127 快照）；规范化逐笔成交 0 差异、持仓 0 差异、每日权益/回撤快照 0 差异；**2026-11-13 601929 `buy_open_turn_strong` 预算 2.5%**（旧/新 `position_pct=2.5`、evidence 完全一致）；含非空证据字段交易 5/5 一致。
- 扩展：`2026-06-22..2026-12-25` 旧/新完全一致（129 快照，104 笔）。`2026-06-22..2026-12-29` 使用当时已有隔离修复数据与配套 cache（只读复制 `/private/tmp/astra-web-cache-repair-20261229/isolated/{post_repair assets/dragon, ui cache}` 到隔离根，未修改来源、未联网补数）成功复跑：旧/新均 `final_equity=256960.462872`、104 笔、131 快照、0 差异，11/13 601929 2.5% 一致（`round1_compare_1229.json`）。早前未修复缓存缺口仍记录于 `evidence/ext_1229_coverage_gap.json` 供审计。

## KR2：sim-trade 09:25 证据门禁

- `prepare_live_inputs(..., evidence_factors, factor_versions)`：策略声明独立触发（不依赖 `factor_ranking_enabled`），09:25 后复用既有竞价采集/批次核验/锁/取消/后台 prep；仅定向构建证据因子（auction@T + prep@严格 T-1），不构建其他因子/不跑盘后 prep。
- 新增 `evidence` 块与 `verify_evidence_factors`：冻结版本精确校验、构建报告行数 vs 实际行数、`source_meta_json` 对当前快照 created_at/version/日期绑定、构建后再次 `verify_auction_evidence`；基础设施失败/版本漂移/来源变更/构建异常，以及非空候选池下任一必需来源整批无有效语义证据行（含无 T-1 prep 快照/全为 v1 或未验证行等）→ `buy_allowed=false, factor_ok=false, evidence.ok=false`（可重试除版本漂移外）；仅来源整批有效时单票/单时点合法缺失 → 管道成功但策略按旧预算跳过双证据上限并记录 degraded。卖出/保护性减仓/对账始终独立。
- main 层：`_run_prep_job` 透传 evidence 参数；`prep_identity` 契约 bump 为 3 并纳入证据名+版本；`_invalidate_session_factor_cache` 在构建/失效后清运行时 FactorReader 缓存；`prep_identity` 不符/证据失效触发重建可重试；`_validate_factor_evidence` 识别证据块并复用二次校验。
- 回归测试：`test_sim_trade_evidence_factors.py`（定向构建/竞价失败禁买/版本漂移/日历不可用/构建异常重试/行缺失校验/prep identity/缓存失效）全部通过；既有 sim-trade/live_trade 测试通过。

## KR3：显式 `--continuous`

- `cli.py` + `commands/sim_trade.py`：`sim-trade start/run` 新增 `--continuous`；默认 `--once/--dry-run` 单日行为不变；`--once --continuous`、`--continuous --dry-run` 明确 exit 2；`start --continuous` 允许盘后/周末/盘前启动，活跃实例开关不一致报 `continuous_mismatch`。
- `sim_trade/continuous.py`：`next_wake_plan`（aware Asia/Shanghai，**09:25**/15:06 边界、绝对目标 09:25）、`ContinuousDayLedger`、`ContinuousController` 状态机（未知日历有界退避、非交易日睡眠、completed/failed/incomplete 日终不当日重跑、missed 不补历史、stop/control_lost 中断、日账本映射；休眠按绝对目标校时且每段 ≤2 秒检查控制，收盘/终态/非交易日发归属当日的 `continuous.sleep` 并持久化 next_wake_at）。`sim_trade/storage.py` + `schema.py` 新增 `sim_trade_continuous_days(account_id, trade_date PRIMARY KEY, status, run_id, started_at, finished_at, reconciliation_ok, final_equity, detail_json)` 惰性建表。
- `sim_trade/main.py`：`--continuous` 进程内分支持账户锁/租约，每日新建 `_Session`、`broker.connect()`、`startup_validate_account`、按同一冻结 `strategy_ref` 重建 runtime/新 FactorReader（`service.build_runtime_from_frozen_ref`），每交易日上海时间 09:25 唤醒并运行同一 `_execute_tick`，15:00–15:06 收盘结算写账本，日终关闭 broker/runtime/observer；跨日 database 去重与未决委托继续由既有账本/precheck 阻断新买；不撤单/不清仓/不自动重发。事件 `continuous.start/day_armed/day_started/late_wake/day_completed/day_skipped/calendar_unknown/sleep/stop/failed` 写入既有按日 run 事件日志；`status`/`continuous_state` 暴露连续状态。
- 生命周期/worker：`frozen.continuous` 冻结/校验；`begin_foreground(..., continuous)`；worker 在连续模式跳过启动日/15:00 拒绝并传 `continuous=True`；`ActiveRun.update` 允许 continuous 进度字段。
- 测试：`test_sim_trade_continuous.py`（纯状态机跨周末→周一、未知日历退避、已完成日跳过与睡眠中断、控制丢失、账本惰性创建/幂等、互斥校验、**真实编排+假时钟+假券商跨交易日集成**）全部通过。

## 验证命令与结果

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 DQ_DATA_DIR=<隔离空目录> .venv/bin/python -B -m dragon_quant factor list` | exit 0；65 因子含 7 新证据因子；隔离目录零新建文件（B1） |
| 候选策略隔离测试（`ASTRA_TEST_WORKSPACE=.../ws_candidate DQ_DATA_DIR=.../tmp_dq TZ=CST-8 .venv/bin/python -B .../candidate/astra_with_data/test_astra_with_data.py`） | `ALL PASS`（metadata 1 / turn_strong 152 / prep_auction 33 / lazy 1 / buy_equiv 8 / sell 17 / sell_candidate 50 / engine 4 / price_risk 1） |
| 隔离回放脚本（旧/新 6/22-12/23 与 6/22-12/25）与 compare 脚本 | summary/trades/positions/snapshots 全 0 差异；11/13 601929 `position_pct=2.5` 且 evidence 完全一致；三份机器可读证据见 `implementation/replay/evidence/` |
| `pytest dragon_quant/tests -q --ignore=dragon_quant/tests/e2e --ignore=dragon_quant/tests/smoke` | Round-1 最终：4085 passed, 2 skipped；8 failed 均为既有基线/环境问题。Round-2 基线 `git archive 2f0a3f0` 全量非 e2e/非 smoke 复核：4040 passed, 2 skipped, 8 failed；本仓当前全量复核：4093 passed, 2 skipped, 8 failed，失败集合与基线逐项一致（含 review_account 3 项顺序相关；单独运行通过），确认本工作未新增基线失败（`round2_baseline_full_unit.log` / `round2_pytest_unit_full.log`） |
| `pytest dragon_quant/tests/e2e -q` | Round-1 最终：374 passed；3 failed 均为既有 provider/fake/current-time 基线漂移（基线 2f0a3f0 同样失败） |
| `git diff --check` | exit 0（无空白错误） |
| 候选隔离测试 / 真实 CLI 入口 | 候选 `ALL PASS`；`factor build --evidence-strategy` 10/26–10/28 exit0 且 `no_valid_evidence=[{10-27: schema_v1_rows=5}]`、`unbuilt_after=[]`；`review-account --json` 11/12–11/13 exit0 且输出 `evidence_prepare`（built_dates 含 prior 11-11） |
| 新增/修改回归子集（factor/workspace/sim_trade/astra_shadow/lifecycle/commands/skill/architecture baseline） | 全部通过；含 3 个新测试文件 + 候选策略测试（隔离副本）；Round-2 相关集 289 项通过（`round2_target_tests1.log`） |

### Round-2（2026-12-31 终审增量返修与正式安装）

- **连续休眠响应/校时（终审阻塞项）**：`ContinuousController._interruptible_sleep` 改为上海 aware 绝对目标（`next_day_wake_target`/`datetime.fromisoformat` 目标）循环校时；每段上限 2 秒（`control_poll_seconds=2.0`，默认/长 poll 均不放大）检查 stop/控制/租约，不访问券商/行情；不再 `remaining -= chunk` 累计扣减，因此主机暂停或时钟向前跨越目标后直接按真实时刻继续，不累计漂移/不补睡；若注入假时钟一次 sleep 后未前进或倒退，立即返回 `clock_stalled`（`summary.clock_stalled=true`、`last_error_code=clock_not_advancing`）避免死循环。`_control_state` 先识别 stop 再检查 control，协作 stop 正确归类 `stopped` 而非控制丢失。
- **收盘/非交易日休眠状态与日志**：`_sleep_after_day` 与 after_close/preopen 路径均发出归属**当前日**的 `continuous.sleep` 事件（携带绝对 `next_wake_at`、duration、reason_code），`_emit_continuous` 显式采用事件 `next_wake_at` 并立即 `_persist_progress_only`；状态 `continuous_state.next_wake_at` 在收盘/非交易日显示次日上海 09:25，且不提前创建未来日事件日志（`_ensure_observer` 仅使用当前日）。
- **连续测试**：`test_sim_trade_continuous.py` 扩至 26 项，新增默认 60s/长 poll 3600s stop 与 control_lost 2 秒内响应、时钟向前跨越目标直接唤醒、不前进假时钟退出、after_close/non_trading sleep 事件归属当日与 next_wake_at、真实编排收盘休眠中 `status` 显示次日 09:25 并通过 `request_stop` 中断且无未来日日志。相关回归（continuous/lifecycle/monitor/observability/evidence/shadow/sim_trade 等 289 项）全部通过（`round2_target_tests1.log`）。
- **基线全量核实**：隔离 `git archive 2f0a3f0`（复用仓库 `.venv`、`PYTHONDONTWRITEBYTECODE=1 DQ_TEST_ALLOW_REAL_DATA=0`）全量非 e2e/非 smoke：`8 failed, 4040 passed, 2 skipped`；本仓当前全量复核：`8 failed, 4093 passed, 2 skipped`；失败集合逐项一致（含 `test_review_account` 3 项顺序相关失败），确认本工作未新增基线失败；未修改无关基线（日志 `round2_baseline_full_unit.log` / `round2_pytest_unit_full.log`）。
- **正式安装（main 授权）**：候选三文件 SHA 与上轮报告全量一致（`strategy.py 378bb69a…`、`strategy.json b6657045…`、`test_astra_with_data.py d140620e…`）；安装前正式原三文件 SHA 校验为 `5bf358f3…/04c2ab2a…/8a3b4da1…`，与旧副本一致，无人改动。原三文件完整备份到 `/Users/bing/dragon/backups/astra_with_data/20261231T113238Z`（含 `MANIFEST.json`，回滚命令见清单）；同文件系统 staging + `os.replace` 安装，安装后三文件 SHA 全匹配。安装前后正式 workspace 全量文件哈希比对（排除备份）：仅 `strategies/astra_with_data/{strategy.py,strategy.json,test_astra_with_data.py}` 三文件变化；`workspace.json` 默认仍 `builtin:bs_optimized`、旧 8 个快照/其余策略/参数未变。
- **安装后离线验证**（未运行真实 `sim-trade check`/交易进程/未触网）：`resolve_selection('/Users/bing/dragon','user:astra_with_data')` 得 user 策略 descriptor valid，`evidence_factors` 9 项、`required_factors=[]`；`_freeze_factor_versions` 9 项版本与注册表 `compute_version` 一致；`verify_astra_target`/`validate_shadow_request` 均 ok=true（源码 SHA=固定身份、7 参数默认且 params_hash 匹配）；隔离复制 workspace 上安装脚本 `test_astra_with_data.py` 全量 `ALL PASS`（metadata 1/turn_strong 152/prep_auction 33/lazy 1/buy_equiv 8/sell 17/sell_candidate 50/engine 4/price_risk 1），隔离冻结 ref 得 snapshot `de6055a37d19fac2`、ref/runtime 均 9 项证据、`required_factors=[]`。证据：`implementation/replay/evidence/round2_{install_manifest,installed_workspace_state,installed_offline_verify,installed_isolated_freeze_runtime}.json`、`logs/round2_installed_strategy_test.log`。
- **CLI 路径只读核对**：仓库 `.venv/bin/python -m dragon_quant` / `.venv/bin/dragon-quant` 指向 `/Users/bing/Repo/dragon-quant` 源码（0.8.5）；全局 `/Users/bing/.local/bin/dragon-quant` 为 pipx venv 中的 site-packages 副本（版本号同 0.8.5 但无 `sim_trade/continuous.py`，**不与仓库同源**）；`python3 -m dragon_quant` 在仓库 cwd 会因 sys.path 使用仓库源码但非项目 venv。用户验证/运行应使用显式仓库 `.venv/bin/python -m dragon_quant ... --workspace /Users/bing/dragon`（命令与 flags 已由 `round2_cli_help.txt` 核对）；禁止全局安装/改写全局 pipx。

### 本会话核对到的既有失败（未修改无关文件）

- 单测全量中 8 项失败：`test_dependency_matrix::test_commands_import_only_documented_public_entries`（既有 `commands/sim_trade.py` 的 `sim_trade.sidecar_setup` 深层 import）、`test_review_account` 3 项（单独运行通过，整套顺序/环境相关性）、`test_scan_persist_parity`（既有 `scan/storage/dragons.py` 直接 import sqlite3）、`test_sim_trade_sidecar_setup::test_real_cli_macos_missing_config...`（当前系统时间已过 15:00 的既有窗口失败）、`test_two_core_remediation::...Frontend...` 与 `test_web_frontend_ops::test_source_has_no_text_below_one_rem`（既有 Web 前端文件 11–13px 类名，未改 web_ui）。
- E2E 3 项失败：`test_architecture_rules::test_every_current_time_call_is_classified`（既有 tdx.py/sidecar_setup 时间调用清单漂移）、`test_provider_contract` 2 项（既有 fake_providers 缺 `get_1min_kline_for_date`/`normalize_1min_day_bars`）。均未触碰相关文件。

## 剩余缺口与回滚

- 正式 `/Users/bing/dragon/strategies/astra_with_data` 已于 Round-2 安装候选三文件（SHA 见上，备份 `/Users/bing/dragon/backups/astra_with_data/20261231T113238Z`）；回滚用备份三文件覆盖即可，未改默认策略/旧快照/参数。`astra_shadow` 固定身份现与正式文件一致。
- `2026-12-29` 扩展对照已在 Round-1 使用当时已有隔离修复数据与配套 cache 完成并通过（未修改来源、未触网补数）；早前原始缓存缺口证据保留审计。
- 未做真实券商/Windows 真机/实盘下单验证；未提交/推送/部署。
- 回滚：关闭 `--continuous` 恢复单日；回滚 `sim_trade` 改动（新增表为附加表可保留）；回滚 `evidence_factors` 默认关闭（仅候选策略声明）；恢复候选前旧策略两文件即可；旧快照/旧 ref 不受影响。

## 2026-12-31 Round-1 增量返修（main_acceptance F1–F5）

- **F1 读取/版本/reader 故障禁新买**：`UserStrategyRuntime._evidence_factors` 对 `values_for` 异常、`factor_reader=None`、冻结版本缺失/漂移、非法缺失原因（`version_not_frozen`/`factor_read_error`/`available_at 无法解析` 等）不再降级 MISSING，而是抛 `EvidenceFactorError`；历史回测/CLI 显式失败；`live_buy_intents` 捕获后整批中止新买（`evidence_blocked=true`/`skipped_reason=evidence_factor_error`/details+diagnostics 可观测），下一轮可恢复，卖出/对账独立。合法单票/单时点缺失仍按旧预算退化。
- **F3 实时非空候选整批必需证据失效禁买**：`_build_evidence_factors` 对非空候选池要求 prep/auction 任一来源至少一个语义证据因子有行（时间戳因子不算）；整批 `empty/missing_source` → `<source>_evidence_batch_empty`，`buy_allowed=false` 且可重试；`verify_evidence_factors` 校验冻结版本/行数/`source_meta_json` 与当前快照 created_at+version/竞价批次复核后才置 `evidence.ok=true`；仅来源整批有效时单票缺失才合法退化。
- **F4 历史无有效源 vs 实际未建**：`ensure_evidence_factors` 对无行日期核实来源：`2026-10-27`（仅 v1/unverified 竞价）进入 `no_valid_evidence`（含日期/来源/`schema_v1_rows=5` 等原因，不造数、`unbuilt_after=[]`）；有可用源却未产出/异常 → `ok=false`/`evidence_unbuilt:<date>`（service 抛 `evidence_factor_prepare_failed`）；结果/CLI `evidence_prepare` 显式携带 `no_valid_evidence`/`unbuilt_after`。
- **F5 严格 T-1**：`AccountSimulator`（`engine.runtime`）、`LiveTrader`、`live_buy_intents`、影子账户帧将权威交易日历注入 runtime；runtime 由日历计算严格前一交易日并与候选 `entry_priority.prep.source_date` 精确匹配，假期缺口/首日无前交易日/陈旧 T-2 不读库；回放使用真实引擎注入日历。
- **F2 连续运行真实时钟修复**：实际每日唤醒上海 09:25（`next_wake_plan`/`sleep_to_next_day_plan`/`next_wake_at` 同步）；周末/已确认非交易日先无券商日历预检，不创建/连接券商；completed/missed/failed/incomplete 日终后睡到次日 09:25，不在同一交易日按 poll 重跑或反复 emit；午休 11:30–13:00 可中断休眠无交易轮询；盘中/隔夜断线有限 3 次重连、重新 `startup_validate_account` 复核并 `_refresh_and_view` 对账后恢复，失败当日 failed 退出（无死会话/不重发未决单）；手动 stop/重启可凭日账本 resume 未完成日（completed/missed 不重跑）；`_final_tick_payload` 的 settled 要求账户已确认且无 refresh_error/block_all/未决/未解决，连续账本准确记录 `reconciliation_ok` 成功或失败。测试 `test_sim_trade_continuous.py` 全部改用按秒推进时钟（Round-1 18 项，Round-2 扩至 26 项），含周末无券商、09:25 唤醒、午休、失败日不重跑、断线重连复核事件/日志、completed 跳过一次、真实 lifecycle continuous 状态字段；Round-2 增补默认/长 poll 2 秒 stop 响应、绝对目标/时钟跨越/不前进假时钟、收盘/非交易日 sleep 状态与真实 stop 中断。
- **基线核实**：`git archive 2f0a3f0` 解包隔离根并复用 `.venv` 运行前轮 11 个失败：8 个为既有基线失败（依赖矩阵 sidecar 深层 import、scan/dragons sqlite3、macOS 侧当前时间窗口、前端 Promise/字号、E2E provider/fake/current-time 清单），review_account 3 项单独运行通过（整套顺序相关）；本轮未修改无关基线且无新增基线失败。日志 `implementation/replay/logs/baseline_2f0a3f0_11_failures.log`。
