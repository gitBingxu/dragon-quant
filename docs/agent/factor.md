# factor — 因子层、财务链路与决策接入

> 触发：改动因子层（注册/构建/查询）、新增或修改因子、财务原始链路与 PIT、矩阵导出/评估、`rank_key` 排序注入、`factor_*` 表时读本文。
> 本文权威：因子层边界与「缺失=无行」语义、PIT 时点、canonical scan、默认全量构建与 `--all` 兼容、prep/auction 因子族、财务链路与 PIT 三桶、矩阵导出与因子评估口径、决策接入（P2）与排序注入点。
> 上游权威：AGENTS.md（硬约束与项目路由）；设计背景与准入条件见 `archived_md/factor_framework/2026-10-22-factor-framework-design.md`（历史记录）。

## 因子层（P0 / P0.5 / P1 / P1.5 / P2：只读迁移 + 财务链路 + 矩阵导出/评估 + prep/auction 因子化 + 决策接入，默认零影响）

```bash
python -m dragon_quant factor list
python -m dragon_quant factor build --date 20260519
python -m dragon_quant factor build --from 20260501 --to 20260531
python -m dragon_quant factor query --date 20260519 --name five_dim_composite
python -m dragon_quant factor status

# 矩阵导出（P1）：长表 → date × code，CSV/JSON + <out>.meta.json sidecar
python -m dragon_quant factor export --from 20260501 --to 20260531 \
    --name five_dim_composite --name vpa_breakout --out /tmp/matrix.csv
python -m dragon_quant factor export --from 20260501 --to 20260531 \
    --name five_dim_composite --clean --winsorize mad --normalize rank \
    --format json --out /tmp/matrix.json

# 因子评估（P1）：RankIC / ICIR / NW-t / 2-3 分组 / 换手 / 覆盖率 / PIT 口径
python -m dragon_quant factor eval --name five_dim_composite --from 20260501 --to 20260831
python -m dragon_quant factor eval --name fin_roe --from 20260101 --to 20260930 \
    --pit-policy research --groups 3 --json

# 决策结果回测（只读冻结快照，不要求 factor build）
python -m dragon_quant factor decision-review --source prep --from 20260501 --to 20260630
python -m dragon_quant factor decision-review --source auction --from 20260601 --to 20260630 \
    --horizon 1 --json --include-samples

# 财务原始链路（assets.db 的 fin_* 五表）
python -m dragon_quant factor fin sync --snapshot            # 当日观测（same_day_only）
python -m dragon_quant factor fin sync --backfill --from-period 20250331
python -m dragon_quant factor fin calibrate --sample 20      # 恒等式 + 层级不等式锚定字段
python -m dragon_quant factor fin status

- **边界**：五维评分仍是唯一决策基线。因子层只读复制既有产物（`scan_stocks_v2` / `vpa_analysis`），**不重算**、不改写源表；因子层**不加过滤、不加否决**，唯一允许的写入方向是 `rank_key` 的 tier 内排序分量（P2，单开关 `factor_ranking_enabled`，默认关）。
- **缺失 = 无行**：`is_true_dragon IS NULL`、维度分 NULL、vpa 因子名缺失/重复都不写行，绝不写 0 / 50 / 中性分（与五维异常写 `ABS_NEUTRAL=50` 刻意不同）；源整体不可用（无扫描/读取失败）**不删旧行**，源可用但当日无值才删除该因子当日行。
- **PIT 时点**：每行带 `available_at`（Asia/Shanghai，`YYYY-MM-DDTHH:MM:SS`），由 `infra/factor/engine.resolve_available_at` 唯一实现按 `pit_rule` 分派：`recorded` = `max(phase, created_at)` + 跨日拒绝；`derived` = phase；`asof` = phase + 账本可用性硬门禁（P0.5 财务用）。全程 aware datetime 比较，禁止字符串比较。
- **canonical scan**：同日多扫描按 `created_at DESC, top_n DESC, id DESC` 归并为唯一观测；`factor_values.source_scan_id` 留血缘。
- **主板块快照**：从 `scans.raw_output.ranking` 解析 `primary_sector` / `primary_sector_category`，`category` 如实记录（`hy`/`gn`/`dq`），缺失不猜；本期不给 `scan_stocks` 加列。
- **vpa 跨日回填**：`review/main.py` 用运行当天 K 线写历史 `trade_date` 的行，`created_at.date() != trade_date` 一律整行 skip，计 `skipped_backfilled`（源限制不在本期修复）。
- **CLI 契约**：`--json` 输出稳定顶层键（build: `ok/mode/dates/build_ids/reports/warnings`）；默认模式错误写 stderr + 非零退出（参数错误 exit 2，运行时失败 exit 1）。
- **默认构建全量，消费显式**：`factor build` 不带 `--only` 构建当前注册表**全部因子**（内建 + `--workspace` 用户因子）。构建全部只表示物化数据：策略仍只读 `required_factors`，模型仍只读显式快照成员。`default_enabled`（`FactorSpec` / SQLite `factor_registry` / `factor list --json`）保留为 **deprecated / ignored** 兼容元数据，不再控制 build，也不再定义默认模型。
- **`factor build --all`（兼容参数）**：与默认行为等价（同样展开为**显式全量名单**传给 `resolve_specs`），与 `--only` **互斥**（argparse 后校验 → `ValueError` → exit 2）；区间 `--from/--to` 逐日展开。**触网边界**：只有本地已存在财务原始数据（`storage.finance.has_any_fin_data()` 预检 `fin_observed_snapshots` / `fin_report_records`，任一有行）时才加载 TDX 交易日历做 stale 逾期判定；无财务数据时 fin 因子 fail-closed（`missing_source` / `no_report_yet`）、`build_date.ok` 不置 false（exit 0）。该收敛同样影响 `--only fin_*`（无数据时不再出现 `stale_calendar_missing`）。当日构建且存在扫描候选时仍沿用既有「同日财务观测自动补采」语义（经注入 provider），不属日历触网。
- **prep / auction 因子族（P1.5）**：`builtin/prep.py` 5 个（`prep_high_days`（`(\d+)天(\d+)板` 取板数）、`prep_t_pct`、`prep_t_turnover`、`prep_limit_up_suc_rate`（0-1 比率）、`prep_in_pool_today`）+ `builtin/auction.py` **17 个**（8 个升级：`auction_strength` / `auction_is_weak` / `auction_direction` / `auction_rank` + 四维子分 `auction_dim_direction` / `auction_dim_supply` / `auction_dim_vol_price` / `auction_dim_tail_grab`；9 个新增：`auction_dim_liquidity` / `auction_open_gap_pct` / `auction_final_slippage_pct` / `auction_turnover_pct` / `auction_volume_ratio_5d` / `auction_unmatched_matched_ratio` / `auction_weak_to_strong` / `auction_strong_to_weak` / `auction_tail_matched_acceleration`），**全部 `default_enabled=False`**、`pit_rule=derived`、`available_phase` 分别为 `prep`（T@16:40）/ `auction`（T@09:25）。源适配在 `infra/factor/engine.py` 的 `_load_prep_source` / `_load_auction_source`（只读 `assets.db`，`create=False`），`builtin/*` 零 I/O、不 import `review_account/*`（含 `review_account/auction/*`）。因子行 `trade_date` = **观测日 T**（不按候选入选日拆行，避免前视），候选自身日期只进 `source_meta_json` 血缘；`source_meta_json` 另含 `snapshot_version` / `snapshot_created_at`（回填重算时 `snapshot_backfilled=true`）。auction 因子只接受 `version=="2"` 快照，v1 行计 `schema_v1_rows` 跳过；`params` 必含 `config_version=auction_v2_baseline` + `config_hash`（与 `review_account/auction/registry.py` 单一真源一致，联动测试强制）。
- **prep review 因子族（M6）**：`builtin/prep_review.py` 18 个（`prep_review_score` / `prep_review_grade` / `prep_position_pct` / `prep_market_state` / `prep_mainline_rank` / `prep_role` / `prep_dim_d1..d6` / `prep_seal_ratio` / `prep_main_net_ratio` / `prep_turnover_health` / `prep_distance_high60` / `prep_chip_concentration` / `prep_feedback_state`），**全部 `default_enabled=False`**、`pit_rule=derived`；除 `prep_feedback_state`（`available_phase=close`，T+1 盘后反馈）外均为 `prep`。源适配在 `_load_prep_source`：只读透传 `review` / `review_candidates` / `feedback` 三个块，**不改既有键**（旧 `prep_*` 行为不变）。`builtin/prep_review.py` 零 I/O、不 import `review_account/*`。`params` 必含 `review_config_version` + `review_config_hash`（与 `review_account/prep/review/config.py` 单一真源一致，由测试强制；调权重/阈值 → params 变 → 因子版本自动 bump）。**分母 = `len(review_candidates)`**（不是旧 `ctx.codes`），超出旧 `candidates` 的代码可正常落行；`coverage` 同口径。**唯一例外 `prep_feedback_state`**：其观测集合是 T-1 计划（`feedback.items`，即 `prev_plan.positions`），分母与 `expected_empty` 用该计划集合大小，不能用当日详细池（否则计划代码不在池内时 coverage 被系统性稀释；无计划时该因子不产行、分母 0）。**配置版本 fail-closed**：快照 `review.config_hash` 缺失 → `config_hash_missing`、与当前 `params.review_config_hash` 不一致 → `config_hash_mismatch`，均记 `missing_source`、**不写当前 factor_version、保留旧行**（`source_meta_json.source_config_hash` 仍记录真实来源）。缺失语义：`null`/`unknown` 一律无行；唯一例外 `position_pct=0`（明确不参与新建仓）写 0；`review` 缺失（旧快照 / `enabled=false` / `compute_error`）→ `missing_source`，**不删旧行**。区块与数值口径的唯一权威是技术方案 §13（`docs/solutions/2026-10-28-prep-review-technical-design.md`；归档后同文件）。
- **重复计数警告（M6，必须写入模型快照前检查）**：`prep_review_score` ↔ `five_dim_composite` 是语义不同的「综合分」，生产模型只选一个；`prep_review_score` ↔ `prep_dim_d1..d6` 主分是六维线性组合，二选一；`prep_position_pct` 是分数与市场状态的函数，只作执行建议、不进选股模型；`prep_feedback_state` 与 `auction_*` 同源竞价事实，同一信号只取一次（推荐 feedback 只用于执行评估）。
- **复盘评估与影子（M6）**：`infra/factor/review_shadow.py` 提供可成交标签（T+1 开盘→T+N 开盘，09:25 竞价可成交则用竞价价，往返 13bp，一字涨停/停牌/成交额 <2 亿剔除）、六维消融、滚动 OOS 与影子指标，全部**纯函数**（行情/资产由调用方注入，零 I/O、不 import `review_account`）。历史不足一律 `insufficient_data`；影子期未满 20 个交易日**不得**宣称有效，`shadow_report.json` 是脚本级产物、不进快照。
- **prep/auction 缺失语义**：`unrated` 不写行（≠ ignore=0）；`ignore` 写 0；`facts` 缺失时 facts 族不写；`prep_in_pool_today` 仅 `facts.pool_available is True` 时写行；auction 族公共门槛 `_usable_row` = 无 `error` 键 + `unverified is False`（缺键 fail-closed）+ `reject_reason != "竞价明细缺失"` + `version=="2"`。`auction_strength` / `auction_rank` 只在 `data_quality.status=="ok"` 时写行（重算权重分不与完整分混入同一截面）；`auction_is_weak` 只排除 `unavailable`；真实否决（`is_weak=true`）只写 `auction_strength=0` / `auction_is_weak=1`，**方向、五维子分、排名、原始因子与事件因子都不写行**。`rank=None` 只缺 `auction_rank`；子维度稀疏不填 0；`volume_ratio_5d` 严格要求 `volume_ratio_history_n==5`；`weak_to_strong`/`strong_to_weak` 仅在事件为真时写 1（未发生=无行）。`prep_snapshots` 单列 JSON 损坏 → 整族 `missing_source` 不删旧行；`candidates=[]` 仅在 dragons 血缘健康（`window_days>=1`、逐日 `status=ok`、`sentiment.degraded` 不含 dragons 标记）时按真实空 DELETE，否则 `empty_degraded_source` 保留旧行。
- **auction 族 v2 产出**：`auction_snapshots.analysis_json` 升 v2 后，正常路径不再恒 `unverified=True`；`unverified=true` 只表示**本次评价不可用**（数据不足），模型未验证由 `validation_status=baseline_unvalidated` 单独表达。build 报告按 `unverified_rows` / `schema_v1_rows` / `unavailable_rows` / `partial_data_rows` 计数；全为 v1 行或全 unavailable 时视为可解释空，不报 `empty_unexpected`。升级后需 `auction --recompute DATE` → `factor build --date DATE --only auction_*` 补历史。竞价空池与命令未运行在库中不可区分（R33），旧行可能滞留，需人工确认后清理。
- **重复计数警告（P1.5，刻意不加互斥检测）**：`auction_*` ↔ A 维（`auction_ranking_enabled`）/竞价否决同源，开 A 时**不要**把任何 `auction_*` 放进模型快照；`auction_strength` = 五维线性组合，只取聚合分**或**子分（推荐子分），不要并存；`auction_is_weak` / `auction_rank` 是 `strength` 的确定性派生，只作诊断；`auction_is_weak` ↔ `auction_strong_to_weak` 同源（前者是全部 veto 聚合，后者是其中一个具体事件），同一模型只取一个；`auction_direction` ↔ `auction_dim_direction` 同源价格表态，二选一；`auction_open_gap_pct` / `auction_final_slippage_pct` 与 `auction_dim_direction` 部分重叠，只作研究/解释；`auction_turnover_pct` ↔ `auction_dim_liquidity` 是「原始值 vs 分桶分」，二选一。`prep_verdict` / `prep_composite` 已退役（唯一权威是 `prep_review_*` 六维因子）；`prep_review_score` ↔ `five_dim_composite` 是语义不同的综合分，生产模型只选一个；`prep_high_days` ↔ `five_dim_leadership`、`prep_t_pct`/`prep_t_turnover` ↔ 带动性/流动性存在部分重复。**`auction_*` 存在结构性零覆盖**（竞价池取严格 T-1，而候选在自己的因子日 09:25 几乎不在池内），仅用于 `factor eval` / 研究，**不得进入任何生产模型快照**；`prep_*` 决策按 `candidate_trade_date` 读取，值是入选日当天的观测（混合 vintage），不要按决策日截面解释 IC。
- **版本过滤**：`factor query` / `get_series` 在 `--version` 缺省时先按 `factor_registry` 解析默认版本，再由 SQL 按 `(factor_name, factor_version)` 精确过滤；所有输出携带 `resolved_versions`，绝不把同名多版本混成多行/静默取字典序末位。
- **财务链路（P0.5）**：`infra/provider/tdx.py` 新增 `get_finance_info` / `get_financial_files` / `get_financial_records` / `get_financial_file` / `get_xdxr_info`（独立 `TdxClient` 第二连接，transport 失败抛异常，零 `import pandas`）。`infra/factor/finance_store.py` 承载 `fin_observed_snapshots`（日度观测，`updated_date` 回退只刷新 `captured_at`）/ `fin_report_files`（`(period, md5)` 身份）/ `fin_report_records`（**追加式 vintage**，修订新行、缺 code 记 `retracted_at`、空 records 不删行）/ `fin_field_calibrations` / `fin_xdxr_records`。`factor fin sync --snapshot` 仅当日可采；`--backfill` 默认只处理最近 12 个报告期（`--from-period` 显式扩大），按 md5 幂等、md5 变化追加 vintage、新 vintage 可用时刻以首次下载为下界；**值未变的 code 不产新行、也绝不撤销**（撤销仅针对新文件里已不存在的 code）。字段未校准 → 财务因子 fail-closed（`field_map_unverified`）；未校准布局原始 float 以 gzip blob 存 `raw_blob`。
- **财务 PIT（§6.4）**：法定截止日 23:59:59（一季/年报 04-30、半年 08-31、三季 10-31，年报次年）；三桶 `observed`（观测值哈希与首版相等且早于首版写入）/ `statutory_backfilled`（从未观测，研究级近似）/ `revised`（修订，可用时刻 ≥ 首次下载）；`builtin/financial.py` 的 6 因子（bps/roe/net_margin/net_profit_yoy/revenue_yoy/net_assets）按 as-of 逐日展开，严格众数报告期 cohort（非众数不写行 + `cohort_excluded_profile` 含综合分分位/规模代理），分母 ≤0 / 营收=0 / 缺 P-4Q / 负基数均不写行并区分 `invalid_denominator` 与 `missing_field`；`valid_from` 由 build 运行期派生（`fin_earliest_available`）；布局未校准丢弃计入 `layout_unverified`。stale 逾期判定注入真实交易日历（`finance.load_trade_calendar` → `utils.trading.tdx_trade_dates`），缺失时警告 `stale_calendar_missing` 并退化为工作日近似。
- **矩阵导出（P1）**：`factor export` 为派生视图（不写因子表），CSV/JSON + `<out>.meta.json`（`dates`/`codes`/`resolved_versions`/`clean`/`missing_rate_by_factor`/`coverage_by_date`/`build_ids`/`generated_at`/`pipeline_version`）。默认原始值，`--clean` 才清洗；清洗**只在当日截面内**：MAD=`median ± 3×1.4826×MAD`（MAD=0 跳过并记 `winsorize_skipped="mad_zero"`）、quantile 按 `--limits`、rank=`(平均名次/n−0.5)×3.46`（并列取平均）、zscore 标准差 0 跳过。
- **因子评估（P1）**：`factor eval` 主指标 Spearman RankIC（Pearson 附加）、ICIR、`nw_lag=max(horizon−1,0)` 的 Newey-West 修正 t、2/3 分组（`5` 直接 ValueError，某日某组 <3 只跳过）、换手（分组成员变化）、覆盖率、`effective_independent_days≈days/horizon`；样本不足返回 `insufficient_data`。标签从 `available_at` 之后第一个可成交日开盘起算（开盘→开盘），停牌剔除；`data` 以参数注入（不 import review_account）。`1q` 额外输出 `effective_independent_observations`、报告期 block bootstrap t、IC 一阶自相关，日频 naive t 标 `pseudo_independent`；财务额外输出 `by_report_period`/`finance_data_versions`/`pit_basis_mix`/`retracted_count`/`restatement_unverifiable`/`pit_policy_samples`。`--pit-policy strict`（默认）只统计 `observed`/`revised`，`research` 纳入 `statutory_backfilled` 但结论禁止写入模型快照。
- **决策结果回测（decision-review，只读）**：`factor decision-review --source {prep,auction} --from D --to D` 只读 `assets.db` 的 `prep_snapshots`（接受 `version=0.7`/`0.8`）/ `auction_snapshots`（仅 `version=2`）冻结快照，把既有决策按组归因（prep：推荐 = `eligible` ∧ `position_pct>0` / 明确不推荐 = `position_pct==0` / 数据不足；auction：`unavailable` → `vetoed` → `level` 强/中/弱），算「可成交开盘 → 第 N 日开盘」、扣 13bp 净收益（默认 1/3/5 日）的方向命中/覆盖/分位/Wilson 描述性区间。**不要求 `factor build`、无新表/无写路径、不 import `review_account`**；核心 `infra/factor/decision_review.py` 零 I/O（快照经 `decision_review_store.py` 唯一只读适配注入，行情经 `data=` 注入），复用 `review_shadow.build_tradable_labels`（只增 `exclusion_items`，旧 `labels`/`exclusions` 数值语义逐字段不变）。方向按**净收益**判定（`flat` = 净收益恰为 0 保本），`gross_return_pct` 只进逐样本账本审计、不参与分组统计；`min_days`/`min_group_samples` 逐组独立，单组为空不把其他组拖成 `insufficient_data`。`insufficient_data`（含 `no_snapshot_in_range` / `calendar_unavailable`）是有效结论（exit 0），参数错误 exit 2、运行时失败 exit 1。版本、覆盖与剔除语义的 owner 在本节；`prep-auction.md` 只做交叉引用。
- **决策接入（P2）**：`infra/factor/decision.py` 提供 `FactorModel` 协议 + `EqualWeightRankModel` + `annotate_pool`；模型快照存 `factor_model_snapshots`（JSON，禁止 pickle），`factor_model_version=""` 取最新快照，**无快照 → 整日 `degraded(model_snapshot_missing)`，不隐式兜底**。归一分组 = 同一候选入选日 cohort，组内 rank 归一后跨日可比；任一必需因子缺值 → 该候选不得分；可评分 cohort < 3 → 整组缺失并记 `small_cohorts`。`default_snapshot()` 的成员来自**冻结常量 `DEFAULT_MODEL_FACTORS`**（修改前 `default_enabled` 精选集，排除 `five_dim_composite`）；`names` 显式传入时逐位尊重调用方。新注册因子**不会**自动进入默认模型。
- **算法演进约定（新增/修改选股、打分、排序、买卖规则时必读）**：①动手前先 `python -m dragon_quant factor list` 查注册表，已有因子可复用就复用，不在策略代码里重复造信号；②新信号**优先注册为因子**（`builtin/` 一个 FactorSpec + 纯函数 compute），而不是写死在策略里——注册即获得版本管理、`factor eval` IC 评估与「缺失≠中性」语义；③新因子注册后先评估证明增量（`factor eval` / `compare_strategies` A/B），再**显式**写入模型快照；构建全部不会让它自动进入默认模型（`DEFAULT_MODEL_FACTORS` 冻结）；④消费决策只经 `rank_key` 单注入点 + `factor_ranking_enabled` 开关，不在别处读因子表；⑤注意上文的重复计数警告，同一信号只进模型一次。
- **排序注入点**：`review_account/strategy/priority.key_components` 是因子分量的唯一归零/缺失判定处，`rank_key` 只消费。关闭时 `factor_rank=0 / factor_score=0.0 / factor_mode="off"`，排序与旧实现逐位等价；开启时 `(A, P, factor_rank, -factor_score, -composite, -priority, code)`，缺失候选进 `factor_rank=1` 桶排在有分者之后。6 个调用点（engine×2 / strategy×2 / signal_engine / priority 内部）共用同一实现，禁止复制。
- **读取日期与降级**：`market.collect_candidates_ex(factor_loader=None)` 只在开关开启时读取，按**每只候选自己的 `trade_date`** 读因子值（按决策日读会恒缺 T 日盘中值）。快照/读取异常、候选缺日期、覆盖率 `< factor_min_coverage`（默认 0.6）→ 整日 `degraded`，排序完全回退，绝不中断回测/buy；`ctx` 只增 `factor_mode/factor_model/factor_coverage/factor_degraded`，不改 `ranking_mode` 枚举。
- **StrategyConfig**：`factor_ranking_enabled`（默认 False）/ `factor_model_name`（`equal_rank_v1`）/ `factor_model_version`（空 = 最新）/ `factor_min_coverage`（0.6，`from_dict` 校验非法值报错）。
- **组合指标（P2）**：`evaluation.metrics` 只增 `sharpe`（日频权益年化；样本 <2 / std=0 / 非有限 → None，不伪造 0）；`evaluation.industry_exposure` 只统计 `category="hy"`，归属日用 `entry_date` 的 `factor_sector_snapshots`，其余计入 `unattributed_ratio` + `unattributed_reasons`（`non_hy_primary`/`no_snapshot`）。`compare_strategies` 的因子 variant 先检查区间内 build 完成率 ≥ 95%，否则 `insufficient_data`，`trial_count` 照常计入。
- **`factor eval` 退出码**：`insufficient_data` 是有效结论，进程 exit 0（`ok=true`）；只有参数错误 exit 2、运行时失败 exit 1。
- **未实现（P3）**：替换五维评分、行业中性化/风险平价、ML 模型、财务原始资产云端同步。设计背景与准入条件见 `archived_md/factor_framework/2026-10-22-factor-framework-design.md`（历史记录）。

## 派生清理（`assets purge-derived`）与重建

- 目标名注册表：`infra/factor/maintenance.py` 的 `TARGET_FACTOR_NAMES = RETIRED(prep_composite, prep_verdict) ∪ 当前 source=="prep" 的注册因子`；`REBUILD_FACTOR_NAMES` = 目标 − 退役（当前 23 个），测试强制与注册表相等。
- 清理只删可重建派生：`prep_snapshots`、目标因子 `factor_values`/`factor_registry`、引用目标名的 `factor_model_snapshots`；保护 `prep_assets`、auction 资产与因子、非目标因子、`factor_build_runs`、云端。默认 dry-run；`--apply --yes` 单事务复核后删除，计数变化回滚。
- 重建顺序：`prep --recompute` 按 `prep_assets` 日期升序逐日 → `factor build --only <23 名>` 逐日 → `factor decision-review`。模型快照被删后必须用新因子版本重建，否则决策降级 `model_snapshot_missing`。

## `factor_*` 表契约

| 表 | 用途 | 关键点 |
|----|------|--------|
| **`factor_*`（assets.db）** | 因子层（P0） | `factor_values` 长表主键 `(trade_date, code, factor_name, factor_version)`，缺失=无行（绝不写 0/中性分）；`factor_registry` 元数据历史快照（`ON CONFLICT DO NOTHING`，重插旧版本不得刷新 `created_at`）；`factor_build_runs` 逐日审计；`factor_sector_snapshots` 主板块快照（`UNIQUE(trade_date, code, category)`，`category` 可能是 `gn`/`dq`，只有 `hy` 是真实行业）；`factor_model_snapshots` 供 P2 使用。M6 起纳入 `infra/assets/sync`（`factor` domain source，行级合并；派生数据可重算但一并备份） |

## dashboard 竞价成效复用（只读，2026-11-01）

`GET /api/auction/{date}/effect` 复用 `infra.factor.decision_review` 的 Adapter + 纯核心与 1/3/5 日净收益口径，行情经 `LocalStockDailyMarket` 注入本地 `prep_assets.stock_daily`；不改 `factor` CLI、阈值（`min_days=20` / `min_group_samples=30` / `cost_bps=13`）或表结构。缺本地 bar 时按既有剔除原因计入覆盖，不写 0 收益。

## 共享信号适配与准确率口径（2026-11-05，A4/A5/A11）

- 新增零 I/O 叶子 `infra/factor/signal_adapter.py`：prep 固定完整 `review_candidates`
  母集（recommended / not_recommended / data_insufficient，不随建仓日型丢弃组），
  auction 方向拆 `bull/bear/neutral/unknown`（缺关键键 fail-closed），只有 bull/bear
  进入方向命中分母；等级与风险否决独立成轴。Web presenter 与其它研究入口共用此适配。
- `/api/prep/accuracy`、`/api/auction/accuracy` 增加 `groups`（同窗口净收益/中位/
  日期等权/胜负分布）、`spread`（推荐−不推荐，固定 seed bootstrap 区间）、
  `versions_seen`、`axes`、`market_day_effect`；不推荐不是看跌，中性不是看涨。
- `decision_review` 的等级效果口径保持不变（独立研究问题），不强行与方向命中合并。

- 2026-11-05 D5：`decision-review` 消费共享 `signal_adapter`；prep `not_recommended`
  不再有方向预期（`expected_direction=None`），只有推荐组进入方向分母。返回新增
  `direction_groups`（prep 推荐/不推荐/数据不足；auction bull/bear/neutral/unknown）
  与 `axes`（多/空/中性/未知/vetoed/强中弱）；旧 `groups` 保留并显式
  `groups_basis`（prep_recommendation / legacy_level_effect），新研究合同以
  `direction_groups` 为准。

## research 因子读回（2026-11-06）

- `infra/factor/research_reads.py` 是严格只读适配（assets.db `mode=ro`）：`factor_values` / `factor_registry` / `factor_build_runs` / `factor_models`；缺失 = 无行，不补 0，版本按行返回。
- `research query --dataset factor_*` 与 `factor list/status/query` 分工：前者用于研究层统一分页与 envelope（大字段 `report` 需显式选择），后者保留既有入库核对输出。两者都不触发构建或评估。
- `research strategy --kind scan` 暴露当前评分器权重/门槛元信息供解释；不把当前规则回填历史扫描。

## workspace 用户因子（2026-11-11）

- `factor build` / `list` / `query` 新增 `--workspace`：命令层装配 `combined_specs`（内建 + 用户因子）并作为 `specs` 注入；`infra.factor` 不 import workspace，保持分层规则。
- 用户因子注册名 `ws_<短 workspace_id>.<local>`；版本纳入 spec/模块/helpers 哈希；重复、悬空、循环整体拒绝。
- 策略读取经 `workspace.factors.FactorReader` 强制 `available_at <= 决策时点`；缺失与未来不可用不补零。详见 [workspace](workspace.md)。

## 2026-12-19 快照质量修复对因子层影响

- `prep_review` 因子 `REVIEW_CONFIG_VERSION="review_baseline_v2"`、`REVIEW_CONFIG_HASH="5a259e87556e"`（与 review config 单一真源一致）；既有 definition 不重定义，旧 config_hash 快照按现有 fail-closed 机制不可比。
- `stock_daily` 日 K 行新增 `price_basis`（新取回 `"none"`=不复权；旧数据缺失/`"qfq"` 记 `unknown`/旧口径），payload 增加 `price_basis` 摘要（`{"default","non_raw_codes"}`）；旧 QFQ/未知不与新 raw 混为同一序列（`merge_daily_rows` 整段替换、拒绝混合口径序列，且拉取不完整时不得静默丢旧非零 bar）；消费方在绝对开盘/收盘比较时须按 `price_basis` 显式降级：T+1 反馈 gap 优先用 `official_prev_close`（若存在），否则 gap 明确未知（`prev_close_basis_unknown`）并降级 `daily_price_basis_unknown`。`volume_ratio_5d` 因子仍为虚拟末笔匹配量比旧口径；真实 opening print 字段（`opening_*`）独立新增，未被重定义为旧因子名。

## 2026-12-25 并发治理与上游竞价证据

- 公共单日入口 `engine.build_date` 按 `factor:<trade_date>` 独占（区间调用逐日获取/释放；only/全量/workspace/报告都在锁内）；因子 SQL 写入口与 `engine.build_date` 同时持 `derived_guard` 共享，与 `assets purge-derived` 独占互斥。
- 依赖 auction 源的因子构建额外持 `auction_v2:<trade_date>` 共享锁与上游发布协调；若 `auction_runs` 已有批次记录但不完整/失败/部分/失效/摘要不符，则不读取旧 `auction_snapshots` 冒充成功（旧库无批次记录仍保持历史离线兼容）。prep/live 的失败依赖不再产出伪成功因子。

## 2026-12-25 主验收增量返修（F2/F5）

- 因子直接写入口按明确资源互斥：`replace_factor_day`/`replace_sector_day`/`record_build_run` 持 `factor:<trade_date>` 独占 + 派生守护；`save_registry_snapshots`/`save_model_snapshot` 持 `factor:static:static-factor` 独占；`fin` 写入持 `fin:<date>`/`fin:fin-<period>`/`fin:finraw-<period>`/`fin:static-fin`，与 `assets push/pull` 对应共享/独占键一致。
- 不同日期普通构建除静态注册表短事务外仍并行；静态 registry/model 写入冲突/恢复/导出支持显式共享-独占互斥。`engine.build_date` 遇锁 busy 直接上抛（不吞成 warning）。

## 2026-12-25 增量修正 B1（purge 失效事务与竞价协调）

- `assets purge-derived --apply` 持 `derived_guard` 独占；`auction` 采集/重算整轮持同一守护共享、`prep`/factor 写共享，形成共享-独占互斥。删除 `prep_snapshots` 与按请求 prep 日期失效关联 `auction_runs` 在同一 SQLite 事务内完成：任何回滚两者均不变，旧库无 `auction_runs` 兼容，非依赖批次与 `auction_assets`/`auction_snapshots`/历史行不动。只读 `plan_purge`/dry-run 仍无锁零副作用；不按日期逐个占句柄、不在 SQL 事务内等文件锁。

## 2026-12-31 Astra 证据因子与历史增量准备（ASTRA-F01）

- 新增 7 个默认关闭（`default_enabled=False`、`owner="factors"`、`pit_rule=derived`）证据因子：`prep_evidence_eligible/role/grade/position_pct/snapshot_written_at_ms`（source=prep，不经 `review.config_hash` 门禁，保留 v1 历史快照原始证据）与 `auction_evidence_level/written_at_ms`（source=auction，v2/无 error/unverified False/非明细缺失/`data_quality.status=="ok"`/日期==T；strength 非法类型拒绝）。`*_written_at_ms` 为源写入时刻 epoch 毫秒，供策略执行晚写守卫；因子 `available_at` 仍为 derived phase 时点。注册表内置因子 65 个（scan 7 + prep 28 + auction 19 + fin 6 + vpa 5）。`assets purge-derived` TARGET 随 prep source 自动纳入新增 5 个。
- 新增 `infra/factor/evidence.py`：`check_evidence_versions`（冻结 `evidence_factors` 每名必须有冻结版本且当前注册表版本相等，否则 `version_not_frozen`/`version_mismatch`/`unknown_factor`/`unsupported_source` 显式失败，不回落 latest）、`evidence_build_plan`（auction→T、prep→严格 T-1）、`ensure_evidence_factors`（仅按已有源快照日期增量构建缺失冻结版本证据因子，幂等，返回 built/skipped/unbuilt_after 与版本复核）。`factor build --evidence-strategy <id> --from/--to|--date [--workspace]` 为显式增量入口（与 `--only/--all` 互斥）；只读查询入口不触发构建。
- 历史回测写入口（`review-account` 全量与增量续算）在运行前对非空 `evidence_factors` 显式调用同一增量准备并校验版本，失败明确报 `evidence_factor_prepare_failed`（不静默忽略未构建证据）；只读检查/查询与冻结只读路径保持零构建副作用。
- `review-account` 普通 CLI/Web 历史回测与隔离回放使用同一冻结 `factor_versions`；回放前已在隔离 `DQ_DATA_DIR` 复制冻结输入并逐日补建证据因子，未写正式库。

- **2026-12-31 增量返修（F4）**：`ensure_evidence_factors` 不再以 `ok=true` 掩盖 `unbuilt_after`：对构建后无行的源日期调用 `_source_no_valid_reason` 核实——确实无可用源（如 2026-10-27 竞价仅 v1/未验证行；prep 缺快照/无 review 行/重复/写入时刻非法/空 candidates）写入 `no_valid_evidence`（含日期/来源/具体计数原因，不造数、不返回成功 `unbuilt_after`）；若源存在可用数据却实际无因子行（未建/异常）则 `ok=false`、`reason=evidence_unbuilt:<date>`、`unbuilt_after=[...]`。`review-account` 写入口失败抛 `evidence_factor_prepare_failed`，合法 `no_valid_evidence` 通过 `evidence_prepare` 暴露于结果/CLI JSON 并可读告警（不静默）。
