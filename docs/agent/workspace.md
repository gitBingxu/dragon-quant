# workspace —— 用户策略工作区（M1–M4 契约）

> 触发：改 `workspace init/check`、`strategy list/current/use/validate`、策略 SDK、`--workspace/--strategy`、策略冻结/归属，或 Web `/strategies` 页。
> 本文权威：workspace 契约 / 选择持久化 / 统一运行时 / 快照与因子。
> 上游权威：[`docs/solutions/2026-11-11-workspace-bs-strategies.md`](../solutions/2026-11-11-workspace-bs-strategies.md) 第 13 节（执行契约优先）；根 `AGENTS.md` 硬约束。

## 边界与目录

workspace 独立于 site-packages，**显式 `workspace init` 才创建**；`list` / `-h` / 普通 import 不导入用户代码、不创建存储。

```
workspace.json            # schema_version=1 / workspace_id / revision / 策略清单 / 当前选择
strategies/<slug>/        # strategy.json + strategy.py（导出 create_strategy(params)）
helpers/                  # 共享代码（修改使快照版本变化）
factors/                  # 用户因子模块（SPECS = [FactorSpec, ...]）
snapshots/                # 运行时冻结快照（<sha256>/manifest.json + 源码）
```

- 稳定 ID：唯一内建 `builtin:bs_optimized`（默认，规则 Adapter 执行；默认参数由 `StrategyConfig` 单一承载）；用户 `user:<slug>`（与目录名一致）。旧 `builtin:dragon_pullback_daily` / 裸旧名 `dragon_pullback_daily` 已退役：新选择/校验/回测明确拒绝并提示替换；仅作为历史冻结引用/旧记录/旧保存选择的兼容身份。`workspace.json` 里旧的保存选择在**读时**映射到 `builtin:bs_optimized` 默认（旧保存参数不静默覆盖新默认，不读时写盘，revision 与后续 CAS 不变）。
- 路径优先级：显式 `--workspace` > `DQ_WORKSPACE` > 本机登记 `DQ_DATA_DIR/workspace-selection.json`。
- `workspace.json` 修改用内容 `revision` CAS；冲突保留原文件（Web 409，CLI 非零退出）。
- `strategy.json` 的 `data_requirements` 为字符串列表（既有 `1d` / `5m` 或需声明的数据级别）；约定显式 `auction_optional` 表示策略按需使用当日竞价证据，仅由 sim-trade 从已冻结 `runtime.descriptor` 提取并触发可选后台采集，不改变全局竞价排序/否决默认语义；未声明或旧策略保持原行为。

## 选择与参数

- `strategy use ID` 持久切换；`--strategy` 只覆盖单次命令，不改保存默认。
- 参数优先级：descriptor 默认 < workspace 保存值 < 本次显式参数。
- 内建默认：`StrategyConfig` 默认为 `strategy_name=builtin:bs_optimized`、`require_rising_ma5=True`（单一真值）；`resolve_selection` 只合并 workspace 保存覆盖项 < 本次显式参数（不再维护第二份 profile 默认）。生效 `cfg` 与冻结引用始终一致（内建冻结本次生效 cfg 的 `params`/`params_hash`）。重建旧配置/退役策略名且缺 `require_rising_ma5` 时保留旧默认 `False`。
- 每次任务启动时解析并冻结一次；运行中切换不影响本次任务。

## 账户默认参数（account_defaults）

- `strategy.json` 顶层可选对象，用于为新启动的账户引擎任务提供默认账户配置；方案见 [2027-01-01-strategy-account-defaults](../solutions/2027-01-01-strategy-account-defaults.md)。
- 首期 schema 严格：仅允许 `max_daily_buys`，值必须为严格正整数（拒绝 `true`/`false`、`null`、数字字符串、浮点如 `2.0`、`0`、负数与未知键）；`account_defaults` 缺失或 `{}` 合法且等价于未声明（沿用 `StrategyConfig.max_daily_buys` 默认 `1`）。校验在 `load_user_descriptor` 只读 JSON 完成，不导入用户 Python；错误进入 descriptor `errors`，`workspace check` / `strategy list` / `resolve_selection` 显式失败。
- 最小示例：

```json
{
  "id": "user:my_strategy",
  "label": "My Strategy",
  "sdk_version": 1,
  "account_defaults": {"max_daily_buys": 2}
}
```

- 它只作为账户引擎默认层，不是策略实例参数：不进入 `selection.parameters`、`strategy_ref.params` / `params_hash` / `manifest.params`，也不传给 `create_strategy(params)`。普通 `parameters` schema 默认、workspace `selected_parameters` 与 Web `strategy_parameters` 仍只作策略参数，**不映射**为账户配置；不按策略 ID 硬编码默认。
- 优先级（`workspace/account_defaults.py::resolve_account_params` 唯一真值）：内建保持既有 `selection.parameters < 显式 strategy_params` 分支且忽略 `account_defaults`；用户策略为 `descriptor.account_defaults < 显式 strategy_params`（CLI `--config`、API `strategy_params`），显式非法值仍由 `StrategyConfig.from_dict` 报错，不被默认层掩盖；显式 `max_daily_buys: 1` 可覆盖策略默认 `2`。CLI/Web 新任务与 `review-account`、`buy` / `sell` 共享配置、`sim-trade` 新实例共用该解析。
- `StrategyDescriptor.account_defaults` 缺省 `{}`；仅非空时在 descriptor / `StrategySelection.to_dict()` 输出，旧策略与旧冻结记录形状不变。`freeze_strategy` 冻结整个 `strategy.json`，因此新增/修改该字段会改变文件哈希并产生新 `snapshot_id`；旧快照缺字段按 `{}` 兼容，旧 `strategy_ref` 与增量续算仍按基准 run 的 `strategy_params_json` 及冻结引用执行，不读取当前 `account_defaults`。只影响新任务，运行中会话不热切换（sim-trade 修改后须停止旧实例并重新 start/run）。

## 执行接入（统一运行时）

- `TradingEngine` / `SignalEngine` 通过 `review_account/strategy/runtime.py` 拿决策：
  - 内建：Adapter 逐位复用 `evaluate_buy` / `evaluate_sell`，默认行为不变；
  - 用户：深度只读 `StrategyContext`，`StrategyIntent` 做有限校验（方向/NaN/越界/结构），非法输出**显式失败**不退内建。
- `position_pct` 是建议上限，仍受共享仓位/现金/风险预算约束；`exit_fraction` 仅 0.5 或 1。
- 系统 T+1、下一可成交事件、手数、费用、涨跌停与同 code 幂等不可被返回值绕过。
- 持仓 `strategy_ref` 冻结开仓策略；退出按归属路由。无 ref 的旧持仓走 legacy 内建；切换策略不接管旧仓。
- `sell --strategy ID` 只筛选该归属持仓，不替换退出规则。

## 冻结与增量

- 首次执行前冻结 descriptor、有效参数、策略源码/helpers/用户因子到 `snapshots/<id>/`，原子发布并回读校验。
- `strategy_ref` schema_version=1：strategy_id / workspace_id / snapshot_id / params / params_hash / factor_versions / sdk_version / toolkit_version / python_version。
- 增量续算沿用基准冻结身份；快照缺失、SDK/工具版本不兼容、内容哈希不一致明确拒绝，不换用当前源码。
- 查看历史只验证 manifest，不导入历史代码。

## 因子

- 用户因子注册名 `ws_<短 workspace_id>.<local>`；组合注册表检测重复/悬空/循环；版本纳入 spec、模块与 helpers 哈希。
- `infra.factor` 不 import workspace；装配在命令层（`commands/factor.py:_workspace_specs`）。
- `FactorReader` 强制 `available_at <= 决策时点`；缺失与未来不可用返回明确状态，不补零。

## Web

- `GET /api/strategies` / `GET /api/strategies/current` 只读 descriptor；`POST /api/strategies/selection` 变更选择（同源 + `workspace_writes_enabled`，冲突 409、非法 400；本机 CLI 默认开，显式关闭优先）。
- 只读策略查询遇到尚未初始化的 workspace 路径时回退为内建默认（`workspace/revision = null`），因此首次使用仍可浏览内建策略；若 `workspace.json` 已存在但损坏则继续显式失败。写入、校验与执行路径不做该回退。
- 不从请求接受宿主任意绝对路径或 Python 源码；workspace 由服务端设置/CLI 解析决定。
- 账户回测表单可选策略并真正发送 `strategy_id`；省略时消费同一保存选择。
- `/strategies` 页左侧卡片只负责选择策略，右侧按 `StrategyDescriptor.parameters` 元数据动态渲染参数表单（number/int → 数字输入，bool → 开关，string+enum → 下拉，string → 文本框）；不再手写 JSON 或维护第二份策略下拉框。
- parameter spec 可选的展示字段 `label` / `help` / `unit` / `step` 只影响展示，不改变保存数据形状；缺失时以参数键名兜底。静态校验覆盖字段类型、`step` 为正数、`min`/`max` 为数值且 `min <= max`、`enum` 值类型与 `type` 相容、默认值在 `enum` 内；校验只读 JSON，不导入用户 Python。
- 前端保存前按与后端一致的规则就地校验并转换 JSON 类型；通过后仍调用 `POST /api/strategies/selection`，后端 `merge_parameters` 是最终权威。未配置 workspace 或所选策略校验失败时保存禁用；保存只影响未来新开仓，旧仓冻结配置不变。

## 冻结运行时与 Web 执行（main 验收修订）

- **统一按冻结身份解析**：`(workspace_id, strategy_id, snapshot_id, params_hash, factor_versions)` 是运行时缓存键；即使 strategy_id 与活动选择相同，也只用快照执行。`FrozenRuntimeProvider` 从 `snapshots/<id>/` 加载源码与 descriptor，校验 manifest 身份、文件哈希、SDK 与工具版本。
- **缺失即拒绝**：已知归属的快照缺失/损坏/不兼容抛 `FrozenReferenceError`（`ValueError` 子类），本次写操作整体中止；只有真正无 `strategy_ref` 的旧仓走 legacy 内建。
- **内建旧仓冻结参数**：`BuiltinStrategyRuntime.controls` 使用持仓冻结的 `strategy_ref.params`，不用当前 cfg 的止损/退出；新内建运行（含无 workspace）同样冻结身份与有效参数，并写入每笔 `entry_signal`。
- **首次运行也从快照执行**：先发布快照，再由 provider 从快照构造运行时，消除 freeze 后读当前源码的竞态。
- **PIT Context**：日K兜底的开盘事件使用可知字段白名单，不公开当日最终 OHLCV 或其派生指标；历史均线等读取 `row.prev_row`。分时事件保留由已完成 K 线计算的可知累计值，`intraday_bars` 按事件时间切片；KBar 转纯 dict 并深度冻结（不共享可变引用）。内建引擎仍读原始 row，golden 不变。
- **用户因子**：必要因子名映射到 `ws_<short>.<local>`；任务开始冻结 `factor_versions`，`FactorReader` 显式按版本读取；候选因子用候选 `code` 与入选 `trade_date`，退出用持仓 `code` 与事件日。读取故障向上抛，不缓存成缺失。
- **用户因子元数据**：`factor list --workspace` 用 AST 提取 `SPECS` 常量元数据（`factor status` 仍只报告内建状态，不接受 `--workspace`），不导入用户 Python；`build/query/eval/export` 才导入并可在 `specs` 注入下评估用户因子。供策略冻结/消费的 `SPECS` 元数据须按模板用字面量声明；动态拼装的声明会明确拒绝，以保证 Web 装配阶段不执行用户因子模块。workspace 公共门面 `list_factor_metadata(path)` 暴露同一静态清单（`owner="workspace"`、命名空间 `ws_<short>.<local>`、静态版本）；未初始化返回空列表，损坏 `workspace.json` 显式失败。
- **Web 因子目录**：`GET /api/factors` 合并内建 `service.list_factors()` 与当前 workspace 静态元数据，按 name 去重排序；新增 `origin`（`builtin` / `workspace`）与可选 `owner`，`source` 明确表示**数据来源**；未初始化 workspace 只列内建，损坏 workspace 显式 500。`GET /api/factors/values` 查询用户因子时只把静态名称作为窄接口 `known_names` 放行名称校验，版本仍由存储层按注册表解析，**不导入/执行用户 Python**。因子页工具栏提供搜索（name/label/description）、归属与数据来源筛选、清空与结果计数，默认 10 条分页（复用 `PaginatedDataTable` / `usePagination`），筛选变化回到第 1 页；点击行只同步查询下拉，不自动发请求。
- **Web 本地执行**：程序化 `DashboardSettings.workspace_writes_enabled` / `web_ui.server.start_server` / `create_app` 默认 False；本机 CLI `dashboard` 默认开启（`--workspace-writes` / `DQ_DASHBOARD_WORKSPACE_WRITES=1` 保留为兼容启用）。`--no-workspace-writes` 或 `DQ_DASHBOARD_WORKSPACE_WRITES=0/false/no/off` 优先关闭（包括双方同时指定）。启动本身不回测、不写业务记录，默认不自动生成 BS 派生数据。账户生成/增量/策略选择/研究执行在 Origin 校验之后才检查该开关；禁用或跨站时完全不进入用户代码执行。增量续算以基准 `run_meta.strategy_ref.strategy_id` 的 `user:` 身份判定用户策略，在基准读取后、调用续算服务前阻断；缺失/非法 ref 的旧 run 仍由服务层按原合同拒绝或处理，内建续算保留。启用后用户策略经 `workspace/worker.py` 独立子进程（版本化 JSON、超时、坏输出/异常清理）执行，HTTP 进程不导入用户代码。
- **研究接入**：`review_account.experiments` 的 variant runner 可注入冻结 runtime；基准 run 有 `strategy_ref` 时 `research experiments run` 真正执行该策略，报告 `frozen.strategy_ref` 记录身份/参数/因子版本；无 ref 的旧 run 不冒用当前规则。

## D1–D4 深化修订（main delta）

- **D1 白名单裁剪**：`daily_fallback` 的 open 事件不再按黑名单删列，而是白名单只公开开盘价 + 上一交易日/历史 + `bar_*` + 限制/事件字段；ma5/ma10/ma20/volume_ma5/amount_ma5/return_*/drawdown/amplitude/atr 等含当日最终值的派生指标全部不进入 Context。需要均线读 `row["prev_row"]`（示例 `example_meanrev` 已改）。分时 `build_row` 的累计值由已完成 bars 计算，保留并切片。
- **D2 参数变体**：`snapshots.publish_parameter_variant` 基于已冻结快照生成 **新 params_hash/snapshot_id** 的引用；provider 缓存前校验 `params` 与 `params_hash` 一致，伪造引用直接拒绝。基线/变体工厂统一由 `runtime.make_frozen_runtime_factories(provider, ref)` 产出（研究编排与回归测试共用），每个 split/成本压力各建独立实例（`build(fresh=True)`），禁止复用可变策略对象。
- **D3 worker 闭环**：worker 生命周期内保留快照根以支持 lazy `import helpers`；用户 `print` 重定向到 stderr，协议 stdout 不被污染；CLI 用户策略与 Web 一样默认走 worker（内建不走）；父进程不永久改 sys.path；父进程在 run/live/experiment 的 finally 关闭 provider 与子进程。
- **D4 因子不在父进程执行**：`freeze_strategy` 的用户因子版本改为静态 AST 元数据 + 模块/helpers 哈希（与 build 时版本公式一致），不 import 用户因子；Web 账户/实验路径父进程不加载因子模块，因子 build 仍在显式 CLI 路径执行。

## 2026-12-31 证据因子通道（ASTRA-F01）

- `StrategyDescriptor.evidence_factors`（默认空、旧 `strategy.json` 缺省兼容）：与 `required_factors` 独立；`freeze_strategy`/`existing_frozen_ref` 同时冻结 `ref.evidence_factors` 与覆盖 required+evidence 的 `ref.factor_versions`（重名去重且 required 优先；未注册明确失败）；`publish_parameter_variant` 保留字段；`ref_identity` 纳入 evidence 列表，旧 ref 缺字段视为 `[]`。
- `FactorReader` 支持 `values_for(..., names=subset, versions=...)` 只返回请求名称且不修改实例 `self.versions`；严格冻结模式（调用时传 `versions` 或实例带冻结版本）下缺版本名称返回 `missing/version_not_frozen`，绝不回退注册表 latest；`invalidate(trade_date=None)` 清单日/全部缓存。
- `UserStrategyRuntime` 证据通道：prep 因子按 `candidate.entry_priority.prep.source_date`（必须合法 ISO 且严格早于 T，否则整组 missing 不读库）读取，auction 因子按 T 读取，经 `FactorReader` 冻结版本；读取/解析异常降级为该组 missing（`factor_read_error:<Type>`，记录 `last_evidence_degraded`），不阻断买入评估；`evaluate_exit` 只读 `required_factors`，不访问证据通道，证据缺失/故障绝不阻断卖出。`FrozenRuntimeProvider`/worker/shadow worker 注入只读 FactorReader，continuous 每日新 runtime 使用新 reader 避免跨日缓存。

## 2026-12-31 增量返修：证据读取故障与严格 T-1（ASTRA-F01）

- `UserStrategyRuntime` 证据通道区分合法单票/单日缺失与基础设施故障：读取异常、`factor_reader=None`、证据冻结版本缺失/与注册表不一致、非法/错误因子状态（`version_not_frozen`/`factor_read_error`/`available_at 无法解析` 等）→ 抛 `EvidenceFactorError`（`StrategyRuntimeError` 子类，显式失败，不降级 MISSING）；仅正常缺失（无行/不可用）交策略按旧预算跳过双证据上限。`evaluate_exit` 仍不读取证据通道，卖出独立。
- 证据 prep 读取日期必须等于“引擎权威交易日历”中严格早于决策日 T 的最近交易日，并与候选 `entry_priority.prep.source_date` 精确匹配；运行时通过 `set_trading_calendar`/构造参数接收权威日历（`AccountSimulator`、`LiveTrader`、`live_buy_intents`、影子账户帧注入）。日历缺失、首日无前交易日或 source_date 陈旧（T-2/T-N）时不读库（`prep_strict_prev_unavailable`/`prep_source_date_not_strict_prev`），不按自然日/最近快照替代。

## 2027-01-02 worker 流协议与原生 acceleration 集成（workspace）

- **SDK 公共 API 不变**：`strategy_sdk` 版本仍为 `SDK_VERSION=1`、冻结/校验/Intent 语义不变；仅内部标量快速路径与 worker Context 传输优化。用户策略仍在独立 `workspace/worker.py` 子进程执行，父进程（含 Web）不执行用户代码。
- **协议范围与兼容**：worker 同时接受 `protocol=1` 与 `protocol=2`；父端默认保持 v1 握手/完整 Context。v2 流式仅在历史回放路径显式开启（`review_account` 全量 `run_review_account` 与增量 `run_incremental_review_account`），`live_trade`、continuous (`build_runtime_from_frozen_ref`)、`research experiments` 等默认 v1；`make_worker_factory(..., stream_protocol=True)` 为内部装配开关，`DQ_WORKER_PROTOCOL=1` 强制 v1 回退、`=2` 仅在原生可用时强制 v2（内部/测试）。旧 v1 worker 拒绝 v2 init 时父端自动回退 v1 握手；新 worker 也接受旧父端 v1 请求。
- **Context 一致性与快照**：冻结身份、PIT 裁剪、`hist_rows`/`intraday_bars` 时点切片、键序与冻结只读结构语义不变。v2 history 块/分时前缀仅对可验证的平坦标量行或 exact `KBar` 字段快照复用 token；逐事件严格比较类型/符号/键序/内容（含 `1` vs `1.0`、`bool` vs `int`、`0.0` vs `-0.0`），原地修改同一 KBar 或截断/变化内容会刷新；嵌套/自定义/mapping/非有限值在非 strict 下安全退回 v1 完整 Context（strict 下按原生拒绝输入显式失败）。
- **协议错误与重同步**：worker 仅在 Context 重建阶段发 `error_code` 的协议错误（`unknown_history`/`unknown_intraday`/非法 count 或载荷）；父端仅对 `unknown_*` 最多一次清空流缓存重同步。策略求值自身异常不带 `error_code`，即使消息含同名子串也不重试；未知 intraday token 携带 delta 不予接受为完整流，count 严格校验且无部分 append 污染。worker `_freeze_value` 在 strict 原生模式下不吞 `NativeExtensionError`（缺失扩展或拒绝输入明确失败）。
- **可选原生构建与 fallback**：`pyproject.toml` 的 `[tool.setuptools.ext-modules]` 声明可选 `dragon_quant.infra.native.replay._accel` 扩展（源码 `dragon_quant/infra/native/replay/_accel.c`，编译旗标由 build-only `dragon_quant.infra.native._build.NativeBuildExt` 提供；无编译器时 source 安装仍成功，运行纯 Python fallback）。业务层只经公共门面 `from dragon_quant.infra.native import replay` 调用，不直接 import 私有 `_accel`。生成 `.so/.pyd` 位于 `dragon_quant/infra/native/**/` 并被 `.gitignore` 精确忽略。`DQ_DISABLE_NATIVE=1` 强制 fallback，`DQ_NATIVE_REQUIRED=1` 明确失败；非 strict 的 C 拒绝输入走真实 Python 实现。当前仅本机 macOS arm64 / CPython 3.14.8 实测，未声明 Linux/Windows 已编译验证。
