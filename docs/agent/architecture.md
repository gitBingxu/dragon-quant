# architecture — 仓库结构、公共入口与持久化清单

> 触发：定位模块/文件、确认公共入口与命令导航链、判断刻意保留的兼容例外、改动并发模型（RateLimiter）、新增或调整 SQLite 表时读本文。
> 本文权威：目录树、命令导航链、模块公共入口、兼容例外清单、并发模型、SQLite 表清单（表名 / 一句话用途 / 详细契约 owner）。
> 上游权威：AGENTS.md（硬约束与项目路由）；表级详细契约在各自的 owner 模块文档，本文只做 inventory。

## 目录树

```
dragon_quant/
├── __init__.py / __main__.py / _version.py / cli.py / app.py   # 入口 + Composition Root（app 不 import cli/commands）
├── commands/                    # 每个顶层命令一个薄 handler（COMMANDS + dispatch）
├── bs_eval/                     # BS 策略假想回放（只读评测层；不改 buy/sell/review）
│   ├── __init__.py              # 惰性门面：仅 __getattr__ 导出 run_bs_eval
│   ├── constants.py / strategy_doc.py / candidates.py / sources.py
│   └── evaluator.py / aggregate.py / storage.py / main.py
├── scan/                        # 扫描 feature（可调用包）
│   ├── __init__.py              # 可调用包：scan(...) → scan.orchestrator.main.scan
│   ├── sectors.py               # 板块身份 (source, category, code) + cache 键构造
│   ├── scores/                  # 五维「识别真龙」评分器
│   │   ├── __init__.py / main.py / aggregator.py / base.py / registry.py
│   │   └── drive.py / leadership.py / anti_drop.py / liquidity.py / absorption.py
│   ├── orchestrator/            # Phase A→F 编排
│   │   ├── __init__.py
│   │   └── main.py
│   ├── storage/                 # 扫描持久化仓储 + Phase F 收口
│   │   ├── __init__.py / main.py / scans.py / dragons.py / review_strict.py / logs.py
│   │   └── blacklist.py / results.py
│   ├── cache/                   # ScanCache（通用 DataCache 在 infra.storage）
│   │   ├── __init__.py
│   │   └── main.py
│   └── logger/                  # 结构化日志 + 报告 + 查询
│       ├── __init__.py / main.py / events.py / report.py
│       └── query.py
├── review/                      # 龙头回测
│   ├── __init__.py
│   └── main.py                  # run_review / review_dragon
├── review_account/              # 账户级回测 + 策略 + 盘后复盘 + 竞价 + 实盘辅助
│   ├── __init__.py / main.py / service.py / simulator.py / engine.py / data.py
│   ├── market.py / indicators.py / evaluation.py / models.py / advice.py / verdicts.py
│   ├── candidate_view.py       # 0.8 review→candidates 兼容投影（Adapter）
│   ├── storage.py               # review_account_* 五表仓储
│   ├── prep/                    # 盘后复盘
│   │   ├── __init__.py / main.py / service.py / collectors.py / compute.py
│   │   ├── rebuild.py
│   │   └── review/              # 复盘分纯函数（配置/评分/市场/主线/角色/池/闸门/仓位/反馈/编排）
│   │       ├── __init__.py / config.py / scoring.py / market.py / mainline.py
│   │       ├── roles.py / pool.py / gates.py / sizing.py / context.py
│   │       └── feedback.py / board_rank.py / orchestrator.py
│   ├── auction/                 # 集合竞价（v2 纯函数流水线）
│   │   ├── __init__.py / main.py / collect.py / recompute.py / scoring.py / dates.py
│   │   ├── normalize.py / features.py / events.py / dimensions.py / context.py
│   │   └── registry.py / strength.py / serialize.py / report.py / types.py
│   ├── premarket/               # 只读盘前上下文（T0：Facade + Adapter + 纯投影）
│   │   ├── __init__.py / main.py / snapshot.py / context.py
│   │   └── anchors.py / actions.py / report.py
│   ├── strategy/                # 策略纯拆分（main.py 只门面重导出）
│   │   ├── __init__.py / main.py / common.py / buy.py / checks.py / sell.py
│   │   ├── execution.py / priority.py / risk.py
│   │   └── STRATEGY.md
│   └── live_trade/              # 实盘辅助 buy/sell（纯信号记账）
│       ├── __init__.py / main.py / service.py / trader.py / signal_engine.py / shadow.py
│       └── storage.py
├── sim_trade/                   # 自动模拟交易（sim-trade：生命周期 + 掘金仿真 gm sidecar）
│   ├── __init__.py / main.py / loop.py / config.py / broker.py / jimeng.py
│   ├── lifecycle.py / worker.py # 账户级运行记录/握手/协作停止/只读 check 支持
│   ├── jimeng_sidecar.py        # 独立脚本（stdlib + gm SDK；不 import dragon_quant）
│   ├── gm_strategy_stub.py / storage.py
│   └── astra_shadow/            # Astra 影子观察旁路（显式 --astra-shadow；独立 worker/只读查询）
│       ├── __init__.py / identity.py / models.py / capture.py / observer.py
│       └── worker.py / market.py / variants.py / accounts.py / store.py / query.py
├── vpa/                         # 量价分析
│   ├── __init__.py / main.py / engine.py / types.py / report.py / storage.py
│   └── factors/                 # vol_amount / trend_verify / breakout / divergence
│       ├── __init__.py / base.py / vol_amount.py / trend_verify.py
│       └── breakout.py / divergence.py
├── infra/                       # 叶子层：唯一连接/schema/路径/缓存/provider/资产/因子
│   ├── __init__.py / clock.py / models.py / market_calendar.py / module_proxy.py
│   ├── board_height.py          # high_num 共享纯解析器（打包值解码，零依赖叶子）
│   ├── provider/                # 数据源适配
│   │   ├── __init__.py / main.py / base.py / bundle.py / data.py / rate_limit.py
│   │   ├── tdx.py / ths.py / tencent.py / macro.py
│   │   └── cookie.py            # 雪球 Cookie 弃用墓碑（零 I/O，仅兼容 parser 节点）
│   ├── storage/                 # dragon.db 唯一连接 + 通用设施
│   │   ├── __init__.py / main.py / paths.py / identifiers.py / connection.py / schema.py
│   │   └── _base.py / dragons_rows.py / cache.py / manager.py
│   ├── factor/                  # 因子层（13 批准出口 + builtin）
│   │   ├── __init__.py / main.py / types.py / registry.py / engine.py / storage.py
│   │   ├── decision.py / evaluation.py / matrix.py / stats.py / service.py
│   │   ├── review_shadow.py / finance.py / sql.py / finance_store.py
│   │   ├── maintenance.py      # assets purge-derived 的派生清理（注册表+单事务）
│   │   ├── decision_review.py / decision_review_store.py
│   │   └── builtin/             # five_dim / vpa / financial / prep / auction / prep_review
│   │       ├── __init__.py / five_dim.py / vpa.py / financial.py
│   │       └── prep.py / auction.py / prep_review.py
│   ├── native/                  # 原生加速能力聚合（叶子；包根零 eager import）
│   │   ├── __init__.py          # 仅包说明，不 eager import 子能力
│   │   ├── _build.py            # build-only NativeBuildExt（pyproject cmdclass；无运行时依赖）
│   │   └── replay/              # review-account 历史回放原生加速能力
│   │       ├── __init__.py      # replay public facade（C / Python fallback 同契约）
│   │       └── _accel.c         # 私有 C 实现（编译为 replay._accel）
│   └── assets/                  # assets.db 独立库 + 云端同步
│       ├── __init__.py / main.py / db.py / schema.py / dragons_mirror.py
│       ├── ASSETS_ARCHITECTURE.md
│       └── sync/
│           ├── __init__.py / cli_service.py / service.py / sources.py / tables.py
│           ├── manifest.py / state.py / codec.py / models.py / credentials.py
│           ├── doctor.py / errors.py
│           └── backends/
│               ├── __init__.py / base.py / local.py / s3.py / signer.py
├── tests/                        # 测试树（source-only，不入 wheel/sdist；命名空间 dragon_quant.tests）

# 同级仓库包（不是 dragon_quant 的子包）
web_ui/                          # 可视化面板：backend/（FastAPI app/serve/routers/deps/static/presenters 纯投影/bs_runner 子进程委派）+ frontend/src/{pages,api,lib,components,router,theme} + dist（入库）
```

## 命令导航与入口事实

> **命令导航（M11B 起）**：`cli.py` 只做 argparse 解析，随后调用 `commands.dispatch(name, args)`；
> 每个顶层命令的实现在 `commands/<name>.py` 的 `handle(args, services)`（buy/sell 共用
> `commands/buy_sell.py` 的 `handle_buy`/`handle_sell`）。测试与脚本应直接走
> `commands.dispatch` 或命令模块的公共 helper，不存在第二个转发层。真实导航链是
> `cli → commands → feature 门面 → feature 用例 → 实现`；顶层命令共 22 个（含 `dashboard` 长驻面板——查询为主、BS 派生数据经子进程生成、`premarket` 只读盘前上下文与 `bs-eval` 只读回放、`sim-trade {start,status,stop,check,run,config,recover,logs}` 自动模拟交易——账户级生命周期记录/独立 worker 子进程 + gm sidecar 连掘金终端，`config`/`status`/`stop` 动作不构造 provider）；`app.py`（Composition Root）只是
> commands 按需调用的装配支路，不在链上多一跳。

> **入口事实（实测）**：`python -m dragon_quant`（不带子命令）与 `-h` 一样**打印帮助并 exit 0**，
> 不会执行扫描；实时扫描必须显式 `scan`。`scan --date YYYYMMDD` 只读取历史扫描记录，不触网。
> 旧的「无参数即 scan」说法与当前 parser 不符，不得据此调用。

## 模块公共入口

> **模块公共入口**：`scan`（可调用包）；`review.main.run_review/review_dragon`；
> `review_account.main`（`run_review_account` / `run_incremental_review_account` + `StrategyConfig` / `MarketData`）；
> `review_account.prep.main`（`run_prep` + `format_advice_lines` / `format_candidate_lines`）；
> `review_account.live_trade.main.run_buy/run_sell/run_cycle`；
> `sim_trade.main.run_sim_trade`（sim-trade 用例；`sim_trade.lifecycle` 生命周期记录/协作停止，`sim_trade.worker` 受管子进程；独立 `sim_trade.jimeng_sidecar` 只依赖 stdlib + gm SDK）；
> `review_account.auction.main.run_auction/run_auction_recompute`；
> `review_account.premarket.main.run_premarket`（只读盘前上下文，T0）；
> `bs_eval.main.run_bs_eval`（BS 假想回放，写 `bs_*` 两表）；
> `infra.factor.main` 13 个批准出口（`build/list_factors/query/status/export_matrix/evaluate_factor/
> fin_sync/fin_calibrate/fin_status/parse_only/FactorModel/annotate_pool/CleanConfig`）；
> `infra.native.replay`（可选原生回放加速公共门面：`available/strict_mode/module_path/load_error/
> require_available/enrich_daily_klines/copy_rows/rows_equal/copy_rows_flat/rows_equal_flat/
> bar_snapshots/bar_prefix_match/try_freeze_plain/freeze_plain_or/stats/NativeExtensionError`；
> 业务层仅 `from dragon_quant.infra.native import replay`，不得直接 import 私有 `replay._accel`）。
> `infra.assets.main.run`（同步/doctor/backfill-dragons/purge-derived）与 `infra.assets.main.backfill_stock_daily`（本地日 K 回填）；`infra.factor.maintenance.plan_purge/apply_purge`（`assets purge-derived`，命令层取锁）；`vpa.main`（`analyze` + `render` / `upsert_vpa`）；
> `infra.storage.main`（`init_db`/`DataCache`/`StorageManager`）与 `scan.storage.main`
> （扫描/龙头/日志/黑名单持久化）为文档化公共契约，`infra/storage`、`scan/storage` 的
> `__init__.py` 不做急切重导出；`web_ui.start_dashboard`（新入口）/ `web_ui.start_server`（deprecated 薄壳）。

## 原生能力布局

- **运行时导航链**：`cli/commands` → `review_account` / `workspace.worker` → `infra.native.replay` 公共门面（`infra/native/replay/__init__.py`）→ 私有 C 实现 `replay._accel`（PEP 660/发行构建产物）。业务层只经 `from dragon_quant.infra.native import replay` 调用，不感知 C / Python fallback 后端。
- **构建导航链**：`pyproject.toml` `[[tool.setuptools.ext-modules]]`（name `dragon_quant.infra.native.replay._accel`，sources `dragon_quant/infra/native/replay/_accel.c`，optional） + `[tool.setuptools.cmdclass] build_ext = "dragon_quant.infra.native._build.NativeBuildExt"` → build-only `infra/native/_build.py` 编译旗标配置 → C 扩展二进制。根目录不再有额外构建脚本，发行后端仍为 `setuptools.build_meta`。
- **依赖方向与访问边界**：`infra/native` 是叶子层，不反向 import 业务层（`review_account` / `workspace` / `sim_trade` 等）；C 扩展仅依赖 `infra.models.KBar`（exact 类型 gate）；`infra/native/replay` 公共门面只处理原生/fallback 分派和兼容契约。业务层只允许 import `infra.native.replay` 公共门面，无权直接 import `infra/native/_build.py` 或私有 `replay._accel`（仅内部专项测试可 import `replay._accel`）；`infra/native/_build.py` 是 build-only，只给 setuptools 使用，运行时/app/feature 不得 import。
- **未来 C/Rust 规则**：其他原生能力放入 `infra/native/<capability>/`，每个能力自己提供 public facade 并隔离语言/runtime backend；只有出现真实 Rust 需求时才在对应能力目录新增 crate/构建配置，按真实工具消费者选择打包集成；不预建空 Rust/C 目录、通用 utils、抽象层或第二 backend。

## 刻意保留的兼容例外

> **刻意保留的兼容例外**（不随 CLI 兼容层清理移除）：
> - `infra/factor/main.py` 的 25 个 lazy 旧名：一轮迁移兼容，经 lazy 映射按需解析，**不 eager 绑定**；
> - `infra/storage/_base.py` 转发包装：保留 `connection._connect` 运行期 patch 语义（测试与既有脚本依赖）；
> - `infra/module_proxy.py`：`review` / `prep` 包门面的历史属性代理（批准设计 §4 的包 `__init__` 策略）；仅 stdlib 通用模块属性转发、无业务 import，与已删除的迁移期 `infra/compat.py`（含 `alias_module` 与旧路径别名）职责不同；
> - `review_account/prep` 的 `legacy()` 与活动导出：子模块在调用期经它反查 patch 目标；
> - `review_account/live_trade/trader.datetime` 模块级导入：测试按模块属性 patch 交易时钟；
> - `COMMANDS["scan"]` 的 provider 例外（`providers=None`）：保持 `api_stats` 与 M1 golden 口径。

## 并发模型

`RateLimiter` 核心规则：
```
同一 provider（按 provider 名分组）→ 串行排队 + 随机延迟（防封 IP）
不同 provider 之间 → 自由并发
```
用法：`limiter.submit("ths", "ths", fn)` 之后 `limiter.wait_all()`。

## SQLite 表清单

表级契约按 owner 拆分：本文只列「表 / 一句话用途 / 详细契约」，列定义只在 owner 文档维护，禁止在此重复。

| 表 | 一句话用途 | 详细契约（owner） |
|----|-----------|------------------|
| `scans_v2` | 每轮扫描元信息（含 `raw_output` 完整结果 JSON） | [scan](scan.md) |
| `scan_stocks_v2` | 每轮全部评分结果（含否决诊断） | [scan](scan.md) |
| `dragons_v2` | 入选龙头最终物化（权威源） | [scan](scan.md) |
| `scan_logs_v2` | 结构化日志（`logs` 默认查询 v2） | [scan](scan.md) |
| `*_v1` | 历史旧表，仅 `--source v1` 只读查询 | [scan](scan.md) |
| `vpa_analysis` | 量价分析结果（独立表） | [scan](scan.md) |
| `sector_blacklist` | 板块黑名单 | [scan](scan.md) |
| `dragon_review_strict` | 严格口径 review 结果（侧表） | [review](review.md) |
| `review_account_runs` / `_snapshots` / `_trades` / `_positions` / `_events` | 账户回测批次、每日快照、交割单、已平仓持仓、决策时间线 | [trading](trading.md) |
| `buy_sell_signals` | 实盘辅助买卖信号（含半仓腿） | [trading](trading.md) |
| `sim_trade_orders` | sim-trade 决策→委托映射（账户作用域唯一键 + 本地/券商状态 + 提交审计） | [trading](trading.md) |
| `sim_trade_fills` | sim-trade 券商成交回报（`account_id + exec_id` 幂等去重 + 账本应用标记） | [trading](trading.md) |
| `sim_trade_ledger_positions` | 真实成交驱动的账户持仓账本（成本/峰值/半仓腿/冻结策略归属） | [trading](trading.md) |
| `sim_trade_account_state` | 每账户日状态与风险峰值/连亏 | [trading](trading.md) |
| `sim_trade_recovery_audit` | 委托恢复审计记录 | [trading](trading.md) |
| `sim_trade_continuous_days` | `--continuous` 跨交易日账本（completed/incomplete/failed/missed 去重与对账摘要） | [trading](trading.md) |
| `bs_runs` | BS 回放批次元数据（策略/评测器版本、计数器、note） | [bs_eval](bs_eval.md) |
| `bs_signals` | BS 假想买卖点一行一只龙头（双口径入场、买卖后 5 日窗口、半仓腿） | [bs_eval](bs_eval.md) |
| `prep_assets` / `prep_snapshots` | 复盘原始资产与计算结果 | [prep-auction](prep-auction.md) |
| `auction_assets` / `auction_snapshots` | 竞价原始资产与强度快照 | [prep-auction](prep-auction.md) |
| `dragons`（assets.db） | `dragons_v2` 全量镜像 | [assets](assets.md) |
| `factor_values` / `factor_registry` / `factor_build_runs` / `factor_sector_snapshots` / `factor_model_snapshots` | 因子长表、注册表、逐日审计、主板块快照、模型快照 | [factor](factor.md) |
| `fin_*` 五表（assets.db） | 财务观测、报告文件、vintage 记录、字段校准、除权记录 | [factor](factor.md) |

### `assets.db` 独立库

- **`assets.db`（独立库）**：数据资产仓（prep + auction + factor + fin + dragons 镜像），与 `dragon.db` 物理隔离，防止不可再生资产被 `storage clear --all` 连带清理；`storage status` 展示 dragon.db / assets.db / 旧 prep.db 体积。

> **存储层重构（2026-10-20）**：旧 `prep.db`（`prep_assets`/`prep_snapshots`）与 dragon.db 的遗留 `auction_snapshots` 表保留但**不再读写、不自动迁移、不 DROP**。需要保留历史时按 README「持久化」段的手工迁移片段操作。

## 2026-12-25 共享资源并发治理

- 共享数据锁统一门面在 `infra/storage/resource_locks.py`（`resource_lock` / `multiple_resource_locks`）；底层原语在 `infra/storage/lock.py`（无等待 `process_lock` 兼容 research/sim-trade 账户运行锁）。按实际存储根 + 资源键 + 日期/对象 ID 加锁，锁文件在 `<实际根>/locks/<resource>__<id>.lock` 且稳定不删除；固定锁序与有界等待/协作取消/结构化 busy 诊断见 [方案](../solutions/2026-12-25-cli-resource-locks.md)。
- `assets.db` 新增本地运行协调表 `auction_runs`（仅写路径惰性建表、不进云端同步；`schema.TABLE_NAMES` 仍为 15 张可同步资产表，`COORDINATION_TABLES=("auction_runs",)`）。表清单增加 `auction_runs`：竞价批次证据（request/input digest、状态 running/success/partial/failed/interrupted、候选/保存/空/失败/行情缺失、发布摘要、失效标记）。
- 独立日期/只读查询仍并行；`assets purge-derived` 通过 `derived_guard` 独占与 prep/factor 共享写互斥；`DataCache._persist` 同目录临时文件 + `os.replace`。
