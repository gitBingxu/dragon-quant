# outputs — 字段语义

**何时读我**：需要向用户解释人读输出、`--json` 顶层字段、错误 JSON 或降级字段时。

**盘前字段语义**（`premarket_sc_v1`）由 `references/premarket.md` 拥有；本文只保留 prep / auction / factor 字段，不复制盘前正文。

## 通用表达顺序

1. **结论**：有没有数据 / 是否降级 / 是否可继续。
2. **关键字段**：交易日、池来源、排序模式、数据质量、否决或回退原因。
3. **风险**：降级、未验证、停牌、兜底。
4. **待验证**：下一时点如何确认或证伪。

不倾倒完整 JSON，不把错误当空数据，不把“未验证”说成“已验证”，不把缺失当 0。

## prep

**看到什么**：默认输出四行市场摘要（是否建议买入、建议仓位、建议等级、理由）+ 空行 + 逐只标的清单 + 空行 + **复盘摘要**（市场状态与系数、当日主线、详细池档位分布、逐只 `review_score` / `eligibility` / 单票建议仓位与原因、数据降级）。

**怎么解释**：

- 日常报告按 `references/reports.md` 的**固定四段**骨架（今日市场主线 / 下一交易日建议总仓位 / 下一交易日关注股票 / 次日验证及主要风险）；完整报告 = 同一骨架 + 诊断明细。
- 仓位与等级来自盘后复盘快照，**仅供人工参考，不参与下单**；真正下单动作不属本 Skill 开放范围。
- 清单里 `strong` 是强烈建议、`light` 是轻仓博弈、`ignore` 是忽略（后面通常跟一句原因）、`unrated` 是未评级；`verdict` 只用于展示，不自动过滤回测候选池。
- **语义防混**：`sentiment.position_pct` 是「市场总仓位预算上限」（0–1 小数）；`review_candidates[].position_pct` 是「单票建议仓位」（占总资产百分比，已应用预算分配）。二者同名不同义，解释时必须写全称。
- 单票建议仓位三态：`null` 表示数据或置信不足、`0` 表示明确不参与、`>0` 表示可准备建仓；`reason_code` 解释 `0` / `null` 的原因，`gate_trace` 是闸门顺序留痕。**0 只表示不建议新建仓，不表示应清仓**。
- **市场总仓位预算**：`review.position_budget` / `strategy_context.position_budget` 记录 `status`（`zero`/`unknown`/`scaled`/`within_limit`/`no_positive_positions`）、`limit_pct`、`pre_budget_sum_pct`、`scale_factor`、`final_sum_pct`、`unallocated_pct`；候选记录 `position_pct_pre_budget`、`budget_scale_factor`、`position_budget_pct` 与 `GB_market_budget` gate trace。预算 `0` → 原正推荐转 `0`/`not_qualified`（`market_budget_zero`），预算 `null` → 原正推荐转 `unknown`/`null`（`market_budget_unknown`），原有硬风险/未知原因保留；正预算超限时统一比例缩减并沿用 floor step/min，余量不强行分配。`portfolio.sum_pct` 为最终合计（≤预算）；旧快照无预算字段时才看 `sum_exceeds_100` 兼容告警，且仍不给「优先买哪只」的结论。
- 「无参与复盘标的」不等于市场没有涨停，也可能是数据降级导致候选为空；要看理由中的降级信息。

**`--json` 顶层**：`trade_date`、`version`、`sentiment`、`main_boards`、`macro`、`candidates`、`dragon_source`、`review`、`review_candidates`、`strategy_context`；存在 T-1 计划时另有 `feedback`、`plan_review`。

- `sentiment`：情绪与市场总仓位预算建议（`position_pct`）、涨停/跌停/炸板等计数、`degraded`、`factor_errors`。
- `main_boards`：当日主线板块。
- `macro`：外围与美债/黄金；看 `available`、`session`、逐品种 `caliber` 与 `degraded`。
- `candidates[]`：`code`、`name`、`composite_score`、`rank`、`verdict`、`verdict_label`、`dimensions`、`ignore_reason`、`facts`。
- `review`：配置版本/哈希（语义变更后为 `review_baseline_v2`，旧版结果默认不可比）、市场状态与分项、主线（含 `role_map` 与 `role_observations[]`）、锚、组合、`position_budget` 与 `degraded`。`review.prev` 附带上一快照审计：非严格 T-1 时 `mainlines="rejected"` 且 `degraded` 含 `prev_not_strict_t_minus_1`。
- `review_candidates[]`：角色、六维 `dimensions` / `contributions` / `missing_dims`、`review_score` / `review_grade` / `confidence`、`eligibility`、三态 `position_pct`（含预算字段）、`reason_code`、`gate_trace`、`legacy` 只读证据。
- `strategy_context`：`context_version="sc_v1"` 的 Agent 只读视图；`positions[]` 收录**全部**详细池标的（含 `position=0/null`、预算字段与原因），`market` / `mainlines`（含 `role_observations[]`）/ `portfolio` / `position_budget` / `data_quality` / `enums` / `disclaimer` 均来自 `review` 投影，不产生新数值。
- `feedback`：T+1 盘后反馈，仅在存在 T-1 计划时出现。`items[].state` 四态 `confirmed` / `weakened` / `invalidated` / `unknown`；真实额比取 `opening_amount_ratio`（旧快照无该键才兼容 `amount/prev_amounts`；`opening_amount_ratio_basis="unknown"` 表示历史窗口连续性不足，不给精确 `prev_day`/五日量比）：量比未知但独立失效仍可 `invalidated`；gap 明确低且未失效可 `weakened`；gap 达标且无独立负条件但量比未知 → `unknown` + `unknown_reason="opening_ratio_unknown"`（不默认 weakened）；日K价基未知缺乏官方前收时 gap 未知 `prev_close_basis_unknown` 并降级 `daily_price_basis_unknown`。`evidence.opening_print_status` 记录官方开盘冲突（`official_open_mismatch` 阻断确认）；上一日计划若为历史重算，输出 `plan_retrospective=true` 与 `plan_provenance` 区分于当时实际计划。`auction_backfill_failed` 表示竞价补采失败，不等于看空；`checkpoint` 为 `auction+close` 或 `close_only`。反馈是评估证据，不是交易指令。
- `plan_review`：计划 vs 实际执行的复盘。`planned_action` / `planned_position` / `feedback_state` / `actual_entry_price` / `actual_position` / `outcome_pct`；`actual_*` 为 `null` 表示未成交或执行数据缺失（`execution_known=false`），**不得编造成交价/仓位**。`attribution` 只做归因计数，不据此改写策略。
- `dragon_source`：五日窗口血缘；`window_days=0` 表示不可用、`1` 表示旧单日口径、`5` 表示当前窗口；`dragons.days[].status` 区分合法 `empty`（scan 成功但零真龙）与 `missing`（无 scan 记录，`missing_reason="no_scan_record"`），窗口日期保留。

### 明日操盘策略（`strategy_context`）

**何时用**：用户问「明天买什么 / 明日操盘策略 / 复盘策略 / 这些票明天怎么做」。

**来源路由**（避免重复运行与误用未发生数据）：

- 已有本次 `prep --json`：复用其 `strategy_context`（`context_version="sc_v1"`）与顶层 `review` / `sentiment` / `review_candidates` / `candidates` / `dragon_source`。只查已有复盘/竞价/计划属 T0 只读（不重跑写命令、不改写旧快照）；明确要求生成/采集/重算才按 T1 授权。
- 没有对应复盘日 D 的 `prep` 结果：先探测既有 T0 `research schema` / `research query` 能力，用 `dragon-quant research query --dataset prep_snapshots --from D --to D --fields trade_date,result --json` 读回已存完整快照，核对行与 `result.trade_date` 均为 D；空集、错误、已存版本不支持均如实降级。D 由用户指定或实际复盘日期确定（不猜自然日/年份；可跨周末：如 2025-11-22 查询时 2025-11-21 复盘对应 D=20251121、2025-11-24 盘前目标 T=20251124）。只读查已存竞价用 `research query --dataset auction_snapshots --from T --to T --fields trade_date,analysis --json`（T 为竞价与盘前目标交易日；同一天多行按 `research schema` 含 `code` 标识并核对 `trade_date` 为 T；字段按 `research schema`，大字段 `result`/`analysis` 必须显式 `--fields`，默认省略不等于无数据）；`auction` 无 `--date`，历史 T 缺竞价不得用当日采集补历史，`--recompute` 需明确授权。若只问最新已存复盘，可在请求日期上限内通过同一查询的日期降序与 `--limit 1` 获取并明确标实际复盘日；确认是否符合用户请求，不冒充今日。目标日 T 已到时也可用 T0 `premarket --date T --json` 读取 `prep.result`，并核验上一复盘日。premarket 不接受未来日期。**不要**为了拿上下文重跑会写库的 `prep`。
- 只读 `premarket` 时以 `prep.trade_date` / `prep.result.trade_date` 为复盘日、以 `trade_date` 为目标交易日；区分 `prep` 已发生的 T 日字段与 T+1 尚未发生的 `feedback` / `plan_review`，后者不得当已发生证据。
- 默认输出骨架只有 `references/reports.md` 的 prep 固定四段；完整报告 = 同一骨架 + 诊断明细，不另设第二套段数模板。用户只要 `auction` 时按 `references/reports.md` 的 auction 四段，不走盘前八段或外部证据。

**字段语义**（按 `references/reports.md` 四段映射引用）：

- **情绪与市场总仓位预算上限**：`sentiment.position_pct` 是「市场总仓位预算上限」（0–1 小数，显示乘 100）；`null` 写预算未知（正仓位候选转 `unknown`/`market_budget_unknown`），`0` 写预算为零/不建议新建仓（原正推荐转 `0`/`market_budget_zero`）；`>0` 时单票建议经 `position_budget` 统一缩减（合计 ≤ 预算，附 `position_pct_pre_budget`/`budget_scale_factor`）；引用 `sentiment.position_advice`、`temperature_score`、`limit_up_cnt`、`limit_down_cnt`、`broken_rate`、`degraded`。它**不是**单票仓位；不再对预算后的合计做额外加总归一。
- **主线与角色**：`review.mainlines[]` 只取 `is_mainline=true` 并保持 `rank` 原顺序；`state` / `mainline_score` / `evidence` / `role_map` 作简明依据；`watchlist=true` 不是真主线；`mainline_unavailable` 与 `unknown_reason` 翻译为中文原因；`role_map` 为空写「该主线未识别出角色」。`role_map` 里的龙头是**观察身份**，与推荐列表分开。
- **单票建议仓位三态**：`strategy_context.positions[].position_pct` 是「单票建议仓位」（占总资产百分比，已是百分数）；`>0` 且 `eligibility=eligible` 才是真实推荐；`0` 写「不建议新建仓」（**不是清仓**）；`null` 写「无法给出（数据或置信不足）」；`not_qualified` / `unknown` 不入推荐表。默认只逐只列真实推荐，`0` / `null` / 不合格按 `reason_code` 汇总计数与主要原因（`data_insufficient` 数据不足 / `hard_risk` 硬风险 / `suspended` 停牌 / `illiquid` 流动性不足 / `not_mainline` 非主线 / `score_below_floor` 分数不足 / `grade_no_position` 档位无仓位 / `confidence_insufficient` 置信不足 / `position_below_min_unit` 低于最小单位 / `market_budget_zero` 市场总仓位预算为零 / `market_budget_unknown` 市场总仓位预算未知 / `compute_error` 计算错误），需要时按需展开全量 `positions[]`（含 `gate_trace` / `warnings`）；`position_basis[]` 可选引用，不自行重算。
- **冻结预期与四态动作**：`feedback_plans[]` 是**唯一动作依据**；冻结预期位于 `feedback_plans[].expected`（T+1 投影）或 `review_candidates[].expectations`（T 日冻结原值），字段 `gap_low` / `gap_high` / `ratio_low` / `seal_by`；缺失即 `expected=null` + `unknown_reason="expectations_unavailable"` → 只观察（`observe_only`）、不新建仓，仍保留该推荐股并标「只观察」。动作只能取该条 `allowed_actions`，不得自增「加仓 / 追高 / 抄底」等。09:25 仅对照开盘缺口与五日匹配量比参考值，正式盘后四态使用竞价额比，依照 reports.md 的口径区别给出初判。
  - **正反馈 `confirmed`**：开盘缺口与竞价量比达到 `expected` 的 `gap_low` / `ratio_low`，且在 `seal_by` 前封板或收盘强势 → `execute_plan` / `execute_partial`。
  - **转弱 `weakened`**：缺口或量比未达标但尚未触发取消条件 → `downgrade_half` / `wait_pullback`（降档半仓，或只等回踩）。
  - **负反馈 `invalidated`**：深度低开、收盘跌破前收、炸板次数达到条件、或主线跌出前列 → `cancel_entry` / `exit_via_sell_rules`（取消建仓；已有持仓交给策略规则）。
  - **未知 `unknown`**：竞价或 T+1 行情缺失、`expected` 缺失 → 只有 `observe_only`，**不新建仓**；必须说明是「数据不足」，不是看空。
  - 未到判定时点（竞价前 / 收盘前）写「尚未判定（wait），不新建仓」，不得预判为 `confirmed`；判定只能引用命令输出里的实际数值，缺数据就落到 `unknown`，不得用估算或记忆中的行情。
- **组合与声明**：`portfolio.sum_pct` 是预算分配后的单票建议合计（正预算下 ≤ 市场总仓位上限）；仍**不可相加**当成可同时满额执行，不给优先级（不按 `review_score` 排「优先买哪只」，不给「先买 A 再买 B」）；不做额外风险平价或相关性处理。旧快照无 `position_budget` 且 `portfolio.warning="sum_exceeds_100"` 时兼容提示「合计超过 100%，不能同时按此建仓」。原文引用 `disclaimer`；明确「阈值为待验证基线、不构成投资建议、不承诺收益」。

**禁止**：把 `sentiment.position_pct`（市场总仓位预算）当单票仓位；把 `0` 说成清仓；把 `unknown` 说成中性；推荐优先买入顺序；把未到判定时点的四态写成已确认；抄评分权重/阈值；把旧 `volume_ratio_5d`（虚拟末笔匹配量比）冒充真实开盘成交量比。

**回退**：`strategy_context` 缺失或 `context_version` 不认识时，保留四段骨架，只用旧摘要中有依据的数据填充并说明「没有结构化策略上下文，无法给出条件化明日策略」；不得拼凑阈值、仓位或动作。修复路径见 `references/playbooks.md`。

## auction

**看到什么**：人读摘要按排名逐只列出等级、强度、方向、关键证据与数据状态，并附否决/未验证标记；汇总行给强/中/弱、否决、不可用、失败计数，末尾一行 `validation_status=baseline_unvalidated`。

**`--json` 顶层**：旧键（`ok`/`mode`/`trade_date`/`source`/`pool_source`/`fallback_reason`/`candidate_codes`/`saved`/`empty`/`failed`/`quote`/`quote_missing`/`scored_count`/`snapshots`/`snapshot_saved_count` 等）全部保留，末尾新增 `opening_prints`（真实 09:25 opening print 覆盖/补取报告，独立数据质量轴）与 `strategy_context`（`auction_sc_v1`）。`raw_factors` 新增真实开盘字段：`opening_print_status`（`ok`/`missing`/`conflict`/`official_open_mismatch`/`error`）、`opening_print_confirmable`、`opening_price`、`opening_lots`、`opening_amount`、`opening_amount_ratio`、`opening_amount_ratio_basis`（`prev_day`/`recent_mean`）、`opening_amount_history_n`、`opening_volume_ratio_5d`（必须 5 个严格前交易日全有效）、`opening_volume_ratio_partial`、`opening_volume_history_n`；旧 `volume_ratio_5d`/强度公式保持旧含义。真实开盘数据缺失/失败不降低强度榜 `data_quality`，单独可观测。

**快照命中（`mode="snapshot"`）**：当日已有可用快照时直接只读返回，标题为「快照｜来自缓存」。`--json` 在 `source` 后多一个 `from_cache=true`，`pool_source="snapshot"`，`saved_count=0`、`scored_count=candidate_codes=可用快照数`、`snapshot_saved_count=0`、`snapshot_ok=true`、`snapshot_skipped="cache_hit"`；`failed` 只含损坏快照行（`stage="snapshot"`），部分损坏时 `ok=false` 但 exit 0。**重点：不重算强度、不伪造 prep 血缘；普通 auction 永远优先最新快照，想更新必须 `--force`；想按当前算法重算已存资产用 `--recompute DATE`。**

- `pool_source=prep`：0.8 候选来自严格 T-1 `prep_snapshots` 的 `review_candidates` **全详细池**（含 `position_pct=0/null`）；`pool_source=legacy` 表示回退到最近若干交易日的龙头并集（`lookback_dates` 给出窗口）。
- `fallback_reason`：`no_snapshot` / `snapshot_read_error` / `calendar` / `empty_snapshot` / `no_eligible` / `all_ignored` 等。回退时这批候选不是今天的盘前重点，解读要降权。
- `data_quality.status`：`ok`（五维完整）/ `degraded`（可评价但缺非必要输入，`rank=null`，`rank_reason=partial_data`）/ `unavailable`（必要输入缺失，`strength/level=null`，**不是看空**）。稳定原因码见 `data_quality.reason_codes`。
- `risk_events[]`：盘口估计事件（含 `veto`），不是订单级成交。只有 `limit_down_queue_sell` / `high_position_green_increasing` / `strong_to_weak` 三个核心窗口或静态价格事实事件会 veto；`cancel_spoof_pre20` 等 09:20 前证据永不 veto。
- `is_weak=true`：真实风险 veto，不是“低分档位”；`reject_reason` 给原因。`is_weak=false` 且 `unavailable` 时是数据不足，不等于确认看空。
- legacy `unverified=true`：**本次评价不可用**（数据不足/无法计算），分数只能当诊断值；模型未验证由 `validation_status=baseline_unvalidated` 单独表达，不等于本次数据不可用。
- `empty` 是“没有盘口”，`failed` 是“采集失败”，都不是“弱”。`ok=true` 也不等于有数据。

**盘中预案（`strategy_context.positions[]`）**：

- 只读 `positions[]` 与其中 `actions[]`；上下文缺失时只输出旧摘要，并说明「没有结构化策略上下文，无法给出条件化盘中预案」。
- `status` 区分：`scored`（可评价）/ `vetoed`（真实风险）/ `unavailable`、`empty`、`failed`、`unknown`（数据不足，不是看空）；`data_quality.status="degraded"` 表示可评价但不完整（`rank=null`），不能与 `unavailable` 混为一谈。
- `actions[]` 只有 `observe` / `await_confirmation` / `flag_risk` / `request_data` 四类；每条必须带 `requires`，09:30 后的检查点必须 `requires="post_open"` 且文本是条件句（「若…则观察…」），不得写成已发生事实。
- 预案最多 4 条，必须是 `actions[]` 的原文或等价改写。禁止承诺收益或给出交易指令，禁止省略 `validation_status=baseline_unvalidated`。
- 默认四段报告（含「昨日关注股预期兑现对照」）按 `references/reports.md`：冻结预期取 `feedback_plans[].expected` 或 `review_candidates[].expectations`（`gap_low`/`gap_high`/`ratio_low`/`seal_by`），实际值取官方开盘缺口 `official_open_gap_pct` 与真实开盘字段（`opening_price` / `opening_amount_ratio` / `opening_volume_ratio_5d`）；旧 `volume_ratio_5d` 只保留为虚拟匹配量比旧口径参考，不得当真实成交量比；auction 输出本身不嵌入也不重算 prep 预期，缺失写「无 T-1 预期」/「只观察」，不得补造阈值或换算口径。

## 指标解释契约（任何胜率/成效回答必带）

先声明**指标类型**，再给数字，禁止跨节点混称「胜率」：

| 指标 | 实际含义 | 分母/窗口 | 不能说明 |
|---|---|---|---|
| review 机会质量 | 入选后假设入场的事后最大潜在涨幅+峰值前不利波动 | 成熟且有效的严格样本 | 账户真实盈利 |
| prep 方向命中 | 推荐组相对可成交开盘→第 N 交易日开盘净收益的方向 | N=1/3/5，默认扣 13bp；仅 eligible 且 position>0 有向上预期 | 不推荐无方向预期，不进入方向分母 |
| auction 方向命中 | bull/bear 相对可成交开盘→第 N 交易日开盘净收益的方向 | N=1/3/5，默认扣 13bp；仅 bull/bear 进入方向分母，neutral 单列 | 中性不是看涨；level/veto 独立轴 |
| BS 买点机会胜率 | 引擎成交后价格窗口机会 | 窗口成熟样本；半仓腿独立 | 组合约束后的账户结果 |
| BS 卖出后两轴 | 卖后 5 根有效日K 的错失上涨/避开下跌 | 可同时成立，分母为该块样本 | 卖出规则贡献证明 |
| review-account 整笔盈利率 | 整笔生命周期已平仓 realized_return>0 | 已平仓持仓数；半仓并入整笔 | 本段权益贡献 |
| 本段权益贡献 | 期初盯市价值起算的本段盈亏 | 本段起点权益；链式按 base_run 追溯 | 生命周期胜率 |
| scan 候选质量 | 原始扫描候选的固定持有期净收益 | 原始候选（每日 canonical 去重） | dragons 去重池表现 |

回答必须同时给出：样本范围/单位、分子分母、成熟度、窗口与费用/成交假设、数据质量、
评分/策略/快照版本、与谁比较。缺失写「未知/不可用」；不同版本默认不可比；区间是描述性，
不宣称独立样本显著性。

## review-account

**看到什么**：终端人读摘要；完整结构化结果在 Web UI/API，CLI 不输出 JSON。

**怎么解释**：

- `data_quality` 三态：`strict_5min`（严格盘中撮合）、`mixed`（混合）、`daily_fallback`（日K兜底）。
- 同时看 `fallback_days`、`suspended_days`、`unavailable_days`、`data_degraded`。
- `ranking_mode`：`auction` / `auction_unverified` / `prep_only` / `legacy`，表示择优依据；回退池不是当日盘前推荐。
- 兜底成交价是保守近似，不等于真实可成交价；停牌标的冻结，不评估买卖。
- 清仓后窗口指标是事后评估，不参与交易决策，可能越出回测区间。

## dragons / scan --date

**看到什么**：`dragons` 输出 `trade_date`、`count`、`dragons[]`；`scan --date` 输出历史完整结果或错误 JSON。

**怎么解释**：

- 要核验本次扫描，用 `scan --date D --top N` 读回同一 `scan_id` 与原始候选；`dragons --true-only` 只是 5 日去重回测池，只能另报新增数量。
- `scan --date` 只接受 `YYYYMMDD`；格式错误只写 stderr 但仍以 0 退出，不能只看退出码。
- 错误 JSON 中 `available_top_n` 表示该日实际可用的 top 口径，按提示调整 `--top` 重试；“无记录”和“top 不匹配”要分开说。

## factor build / query

**看到什么**：`build` 的人读摘要或 `--json` 顶层 `ok/mode/dates/build_ids/reports/warnings`；`query` 的表格或 JSON（带 `resolved_versions`）。

- `build` 的逐因子状态：`reports[0].factors[<name>].status` 可为 `ok` / `empty` / `missing_source` / `error`；**exit 0 不等于全部成功**，必须逐条核对。
- `missing_source` 是源不可用或配置 fail-closed，**不等于 0**；`empty` 是源可用但当日无值。
- `warnings`：`no_scan_for_date` 对 prep/auction-only 组是预期，对 scan 组是失败信号。
- `query` 输出会带 `resolved_versions`；同名多版本不会混成多行；`values.rows == 0` 表示无行，不等于 0 分或中性。
- 代表因子：`five_dim_composite`（scan）、`prep_review_score`（prep）、`auction_is_weak`（auction，数据不足时可合法无行）；`auction_strength` 仅在数据质量 `ok` 时作为二次抽查。
- `prep_review_score` 属复盘分因子族；`prep_feedback_state` 的可用阶段是 T+1 盘后（`close`），当日无 T-1 计划时合法无行，不要当失败。

## research envelope

**看到什么**：`research ... --json` 的单个对象 `schema_version=research_v1`、`ok`、`command`、`request`、`data`、`meta`、`warnings`、`error`。

- `meta` 固定含 `source=v2`、`data_quality`、`returned`、`truncated`、`next_cursor`、`versions_available`、`caveats`；跨库读取 `non_atomic_read=true`，不是冻结快照。
- `empty_reason`：`database_missing` / `table_missing` / `no_rows_in_scope` / `run_not_found` / `no_experiments_for_run` 是不同结论；`ok=true` 的空集不是故障。
- 分页：`next_cursor` 绑定 dataset/过滤器/字段；换过滤器后旧 cursor 被拒绝；`truncated=true` 不得说成全量。
- `scan-quality` 的 `coverage` 给原始贡献 / canonical 候选 / 成熟样本 / 排除；`--include-samples` 时 `data.samples` 为样本账本页，`meta.samples_total/samples_truncated/samples_next_cursor` 说明分页；`status=insufficient_data` 时读 `reason`、`read_errors`、`coverage_gap`，不补 0。
- `account` 的 `summary` 复用既有 evaluation：`win_rate` 分母是已平仓持仓；`contribution_basis` 区分本段权益贡献；`caliber.not_broker_statement=true`。
- `signals` 的 `meta.signal_scope`：`not_broker_fills=true`，`diagnostics=unavailable_unless_stored`；半仓腿字段可能存在也可能为空。
- `snapshots` 默认不返回大 payload；`research query --fields result|analysis` 才返回完整对象。
- `strategy` 的 `basis=current_runtime` 与 `historical_run` 必须分清；historical 只用该批次冻结参数。
- `experiments`：`list/show` 只读已存报告；`run` 返回 `experiment_id/status/variants/promoted`，`no_change` / `insufficient_evidence` 不是改进。
