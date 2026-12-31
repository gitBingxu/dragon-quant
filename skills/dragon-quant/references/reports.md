# reports — prep / auction 日常报告模板

**何时读我**：需要为盘后复盘（prep）或集合竞价（auction）生成结构化报告时。

**盘前预案**：盘前作战卡八段模板（一页结论 / 剧本 / 角色 / 作战卡 / 时间表 / 持仓 / 不做什么 / 归因）与三锚/四态、候选作战卡见 `references/premarket.md`；本文不复制正文。用户只要 `auction` 时按本文四段交付，不用八段模板或外部证据替代。

**通用规则**：报告**默认对话交付** Markdown；只有用户明确要求保存时才写入**指定路径**，写前**确认**。表格和短句区分**事实**（CLI 字段/数值/来源）、**解读**（允许的推断，必须标注）、**待验证**条件（下一时点如何证伪/观察）。正文使用中文业务名称，翻译英文枚举和原因码，代码字段、版本、哈希及详细诊断留给按需附录。没有字段支撑的内容写“不在本次数据范围”，不补造、不补 0。无数据的维度不单独出空表（只在覆盖行/尾注说明）。开头只用一行交代日期、必要的数据时点、缓存状态与重大降级；不重复同一事实。

**唯一默认骨架（Template Method）**：prep 与 auction 都固定四段——骨架固定、字段按条件映射，不维护第二套段数模板。用户要「完整报告 / 展开」时 = 同一四段骨架 + 末尾「诊断明细」附录，不重排、不加段。文中「次日 / 下一交易日」指下一交易日，不推算具体日历日期。

## prep 日常报告（默认四段）

```markdown
# 复盘报告｜{trade_date}

基于 {复盘日} 盘后数据，用于下一交易日。{必要的重大数据缺口或组合风险}

## 1. 今日市场主线
| 排名 | 主线题材 | 状态 / 强度 | 核心股票 | 主要依据 |
|---|---|---|---|---|
| {名次} | {板块名称} | {中文状态 / 主线分} | {龙头及其他核心角色的名称、代码} | {简明证据} |

## 2. 下一交易日建议总仓位
- **市场参考仓位：{仓位百分比或未知}**
- 依据：{情绪、最关键的市场证据及必要的降级说明}

## 3. 下一交易日关注股票
| 股票 | 所属主线 / 角色 | 单票建议仓位 | 关注理由 | 次日竞价及封板预期 |
|---|---|---|---|---|
| {名称与代码} | {题材与中文角色} | {单票仓位百分比} | {角色依据、关键事实或复盘评级} | {预期高低开区间 / 最低竞价额比 / 封板时间} |
- 其余标的：{不建议新建或数据不足的数量及主要原因}

## 4. 次日验证及主要风险
- 次日验证：{最关键的触发和失效条件}
- 主要风险：{影响判断的实际缺口和风险}
- {声明}
```

**字段来源与条件映射（prep）**

| 段落 | 字段来源 | 条件 / 缺失回退 | 措辞约束 |
|---|---|---|---|
| 1 | `review.mainlines[]`（`is_mainline`/`watchlist`/`rank`/`state`/`mainline_score`/`role_map`/`evidence`/`unknown_reason`） | 只列 `is_mainline=true`，保持 rank 原顺序；`mainline_unavailable` 或全空 → 「主线不可用（原因）」；`watchlist=true` 不是真主线；`role_map` 空 → 「该主线未识别出角色」 | 角色代码按快照关联名称，缺失只列代码；不凭涨幅自行指定主线；`unknown_reason` 翻译为中文原因 |
| 2 | `sentiment.position_pct`（市场**总仓位预算上限**，0–1 小数 → ×100 百分数）、`position_advice`、`temperature_score`、计数、`degraded`、`position_budget` | `null` → 预算未知（正仓位候选转 `unknown`/`null`，不补 0）；`0` → 预算为零（原正推荐均 `0`/`not_qualified` + `reason_code=market_budget_zero`，保留硬风险/未知等原原因）；`>0` → 单票建议经 `position_budget` 统一比例缩减（合计 ≤ 预算，余额可不分配） | 标「市场总仓位预算上限」，不是单票仓位；`portfolio.sum_pct` 为预算分配后的合计，不得当可同时满额执行；旧快照无 `position_budget` 时才用 `sum_exceeds_100` 兼容告警 |
| 3 | `strategy_context.positions[]`（`eligibility`/`position_pct`/`position_pct_pre_budget`/`budget_scale_factor`/`position_budget_pct`/`mainline`/`role`/`review_grade`/`review_score`/`confidence`/`reason_code`）+ `feedback_plans[].expected`（按 `code` join） | 推荐集 = `eligibility=eligible` 且 `position_pct>0`（已应用市场总仓位预算），保持原顺序；`position_pct` 已是百分数，不再 ×100；`expected` 缺失（`unknown_reason="expectations_unavailable"`）→ 保留该股标「只观察（observe_only）」；`strategy_context` 缺失/版本不认识 → 「无法给出」；`review` 可用但无推荐 → 「0 只 / 无可准备建仓」 | `position_pct=0` 是「不建议新建仓」**不是清仓**；`null` 是「无法给出」；`position_budget_zero` / `market_budget_unknown` 分别翻译为预算为零/预算未知；全量 `positions[]`（含 0/null）默认只按 `reason_code` 汇总计数与主要原因，按需展开。角色以 `mainlines[].role_map` 与同 code `role` 一致为准，`role_observations[]`（`in_detail_pool=false`）只作主线角色观察、不强行当推荐 |
| 4 | `data_quality`、`dragon_source.window_days`、`portfolio.warning`、`disclaimer` | 缺失写「缺失/不可用」，不填 0 | 组合不可相加、不做归一；不按分数排「优先买哪只」 |

**默认汇总（§3）**：`0` / `null` / 不合格（`not_qualified`）或资格未知不入推荐表，按单票仓位三态及资格给出互斥摘要，避免重复计数；需要时再附全量。主线龙头与推荐列表保持区分，不因 `role=leader` 就列入。关注理由优先用同 code 的 `review_candidates[].role_basis`、已知客观事实与复盘评级，避免只报分数或无信息的空原因。预期区间用百分比、量比用倍数，`seal_by=null` 表示无封板时间要求；正负值保留。若 `portfolio.warning="sum_exceeds_100"`，在结论处提醒「合计超过 100%，不能同时按此建仓」。无推荐或关键数据缺失时直接用一句结论代替空表，仍保留四段标题。

**严格 T-1 与 PIT**：昨日计划只能来自真实紧邻前一交易日；上一快照日期不符时 `review.prev.mainlines="rejected"`（`degraded` 含 `prev_not_strict_t_minus_1`），不得跨日借用 11-18 冒充 11-20 的昨日计划。`dragons.days[].status` 区分合法 `empty`（scan 成功但零真龙）与 `missing`（无 scan 记录，`missing_reason="no_scan_record"`）。

**完整报告（按需）**：同一四段骨架 + 末尾诊断明细附录：全量 `positions[]`（含 `reason_code`/`gate_trace`/`warnings`/预算字段）、`feedback`/`plan_review`（仅存在 T-1 计划时）、`macro`/`main_boards`、`review.portfolio`、`dragon_source`、`review.mainlines[].role_observations`。旧快照缺结构化策略上下文时仍保留四段，用可核实的旧市场摘要填写对应部分，关注名单和条件不可用就明确写出，默认不倾倒旧逐只清单。旧快照无 `position_budget`/真实 opening print 时明确标不可验证，不混用旧估算额。

## auction 日常报告（默认四段）

```markdown
# 竞价报告｜{trade_date}

09:25 终态｜实际运行时点 {时点}｜{缓存状态}｜昨日计划 {复盘日或不可用}。{主要数据缺口}

## 1. 今日条件建仓建议
**{最值得关注的股票或暂无候选或无法判断}**。{昨日单票参考仓位、符合预期的关键依据及开盘待确认条件}

## 2. 昨日关注股预期兑现对照
| 股票 | 昨日预期 | 实际高低开 / 五日量比 | 是否符合预期（初判） | 今日建议 |
|---|---|---|---|---|
| {名称与代码} | {预期区间 / 最低竞价额比 / 封板时间} | {实际开盘幅度 / 五日匹配量比} | {竞价阶段结论} | {允许动作} |

## 3. 近五个交易日龙头竞价强度榜
| 名次 | 股票 | 等级 / 强度 | 实际高低开 / 五日量比 | 方向 | 昨日关注 |
|---|---|---|---|---|---|
| {名次} | {名称与代码} | {等级 / 分数} | {开盘幅度 / 量比} | {中文方向} | {是/否/未知} |

覆盖 {有竞价记录数}/{已核实龙头数}，可排名 {数量}；{关键否决、降级与缺失}

## 4. 开盘确认与风险
- 开盘确认：{最关键的下一检查点和失效条件}
- 风险：{影响建仓结论的主要风险及数据限制}
- {声明}
```

**口径与条件映射（auction）**

- **时点口径**：09:15–09:20 可撤单；09:20–09:25 不可撤单；09:25 形成开盘价；09:25 前的**匹配量**不是实际成交量。09:30 后运行仍读取/采集 09:25 终态并正常出报告；只有额外行情观察才归「开盘后验证」，不得倒填为 09:25 结论。
- **§1 条件建仓**（模型条件预案，不是买入指令）：交集 = T-1 prep **真实推荐集**（`eligibility=eligible` 且 `position_pct>0`）∩ §2 竞价**初步符合预期** ∩ `premarket action_ceiling.status="wait"` ∩ 可用、无 veto、无已知硬风险、同口径完整数据（`data_quality.status="ok"`，行可用即非 `unavailable`/`empty`/`failed`/`unknown`）；用 `premarket.candidates[]`（`prep.expectations` / `auction`）与 `action_ceiling` 做冻结计划 join。
  - 用现有竞价 `rank`/`strength` 在合格候选中指明领先的一只；同强度/名次并列可说明并列，**不发明打分或顺序买入规则**。一个都不满足 → 「今日暂无条件建仓候选」；关键数据缺失 → 「无法判断」。只给「等待验证」、`requires`（开盘确认 / 外部硬风险 / 账户闸门）与 `after_verification` 四态映射；高于上限、低于预期、缺数据、未获准建仓（`no_new_position`/`observe_only`）都不提升为条件建仓候选；账户闸门 `gates.account.status="unknown"` 时写「账户闸门未确认，不声称可执行仓位」。竞价强度榜只展示强弱，与条件建仓用途不同。
- **§2 预期兑现对照**：集合 = T-1 prep 同一推荐集，**完整逐只**；昨日有而今日缺的代码保留并写「今日无竞价行/未覆盖」与原因。预期取冻结 `gap_low`/`gap_high`/`ratio_low`/`seal_by`；实际开盘缺口用 `official_open_gap_pct`（百分点）并优先使用真实 09:25 opening print 字段：`raw_factors.opening_print_status`、`opening_price`、`opening_lots`、`opening_amount`、`opening_amount_ratio`（昨日有效额优先，缺昨日取近 T-5..T-1 有效额均值，附 `basis`/`n`）、`opening_volume_ratio_5d`（必须 5 个严格前交易日全有效，否则 `null` 另给 `opening_volume_ratio_partial`/`opening_volume_history_n`，不得用部分历史量比替代完整五日量比）。旧 `volume_ratio_5d` 仍是虚拟末笔匹配量比（旧口径保留，**不是**真实开盘成交量比，不得当真实额比 proxy）；旧「五日匹配量比」与真实开盘额比两者口径不同（前者是竞价盘口估算参考，后者是真实成交额比）。；`opening_print_status` 非 `ok`（`missing`/`conflict`/`official_open_mismatch`/`error`）或 `opening_print_confirmable=false` 时写未知并阻断确认，不得拿 09:30 或估算均价冒充开盘成交。正式 T+1 反馈优先用真实 `opening_amount_ratio`：量比未知但独立失效仍可 `invalidated`；gap 明确低且未失效可 `weakened`；gap 达标、无独立负条件但量比未知 → `unknown` + 稳定原因 `opening_ratio_unknown`（不得默认 weakened）。按序判定：
  1. 真实 veto（`is_weak=true` 或明确 `status="vetoed"`）→ 「风险否决」，引用 `reject_reason`；即使缺其他字段也单列。仅有缺盘口等 `reject_reason` 不代表否决；
  2. 必要信息缺失/不可用、冻结上限缺失（如 `gap_high` 为 null）或实际缺口单位不能核实 → 不完整判定，统一写「无法判断」并保留已知证据；仅部分可验证要注明。受支持的当前契约中冻结开盘上下限与实际缺口同为百分点，直接比较，不依据数字大小猜测或换算；
  3. 缺口 < `gap_low` 或五日匹配量比 < `ratio_low` → 「低于预期（初判）」；注明是价格未达标还是量能参考未达标；
  4. 缺口 > `gap_high` 且五日匹配量比参考达到 → 「高于预期区间 / 追价警戒」；
  5. `gap_low` ≤ 缺口 ≤ `gap_high`（含端点）且五日匹配量比 ≥ `ratio_low` → 「竞价符合预期（初判），开盘后待确认」。
  质量降级、未知不当作弱或中性；封板截止/收盘不能在 09:25 宣布达成，整日四态（`confirmed` 等）只在实际判定时点写。
- **§3 五日强度榜**：窗口 = T 日严格早于 T 的最近五个交易日【T-5..T-1】，以 T-1 prep 的 `dragon_source.dates` / `window_days` 确认，注明实际起止日期；若已证实 prep 非紧邻上一交易日，不用其旧窗口冒充。若用有效 legacy collect 的 `lookback_dates`，注明窗口并区分「有记录日」与「严格交易日」。入选身份 = 冻结 0.8 真龙并集：`review_candidates[].legacy.in_candidates=true`（真龙 raw）+ `prep.result.candidates[]` 中同 code 不在 `review_candidates` 的 raw-only 行（`review_pool=true` 的截断/排除兜底），按 code 去重并核验窗口血缘；**不得**拿整个 `review_candidates`、`role=leader` 或 `candidates[].is_true_dragon`（兼容投影为 null）当五日龙头。
  - 旧/缺失快照无法确认身份且窗口日期确切时，可只读探测白名单 `research query --dataset dragons --from D1 --to D2 --fields trade_date,code,name --json`（处理分页/空/错误/日期过滤）；只核实真实入选，不完整时标已知范围与缺日；绝不从日历日/候选池猜测；优先冻结路径，不强制额外 query。
  - 排序只用 T 日既有 `rank`/`strength`（同版本 `config_version`、完整质量、非 veto、非 unverified）；显示原有全池名次或明确标注「子集显示序」、名称代码、等级/强度、实际高开幅、真实五日成交量比 `opening_volume_ratio_5d`（N不足写未知或部分口径 `opening_volume_ratio_partial` + `opening_volume_history_n`，不拿旧 `volume_ratio_5d` 冒充）、方向、是否昨日关注。被否决/降级/无数据（含入选但 `pool_source=prep` 未采集的龙头）单列/汇总代码、原因与「覆盖 M/N」（M 为有竞价记录的已核实龙头数，N 为已核实龙头并集数，并给可排名数）；窗口缺日或 `dates[].status` 为 error 时，即使已知 N 只全部有数据也注明五日入选范围不完整；不可排名不能写成强弱末位，缺分不填零。
  - 默认给前五名与其余数，完整按需展开；可能有入选龙头不在实际采集池，**不追加** `--force`/`--pool` 等写路径；不能用回看后续行情倒填 09:25。缓存快照可能无原始池血缘：按已知日期与入选身份独立关联，不依赖池来源；无可靠窗口时保留榜标题并明确「不可用」。
- **§4 风险与覆盖**：`unavailable` / `empty` / `failed` / `unverified` / `degraded` 都不等于看空；`partial` 按 `data_quality.auction_usable` 与逐票可用性引用、不外推未覆盖标的；`from_cache=true` 必须写「来自缓存，未重新采集」且不冒充本次结果；大盘/板块无数据只在覆盖提示一行，不占正文。无计划或无可排名龙头保留各段标题与简短结论，省略空表。正文用中文显示 `validation_status=baseline_unvalidated` 为模型基线待验证。可观测 `opening_prints` 覆盖（`opening_print_status` 分布、`opening_amount_ratio_ok`、`opening_volume_ratio_5d_ok`，独立数据质量轴，不因非推荐额比缺失影响强度榜）。

**auction 与 premarket 的 join、血缘校验（默认执行顺序）**

1. 默认执行 `auction --json`（T1，遵循 T1 授权）后，**必须**对同 T 执行一次 `premarket --date T --json`（T0；先做叶子能力探测）；用 `premarket.prep.result`、`candidates[].prep.expectations`、`candidates[].auction`、`action_ceiling` 做冻结计划 join；一次关联即可，不重复采集/不循环重试（09:30 后仍用 09:25 终态）；只查已有竞价/复盘用 T0 `research query`（D 复盘日读 `prep_snapshots --from D --to D --fields trade_date,result`、T 竞价/盘前目标交易日读 `auction_snapshots --from T --to T --fields trade_date,analysis`，按 `research schema` 核对同日多行 code 并显式大字段），不重跑 `auction`。
2. 保留 auction 本次真实 `failed`/`empty`/`snapshot_error`/`from_cache`，**不能用旧缓存冒充本次结果**；本次竞价事实以本次 auction 输出为准。按 code 核对 premarket 竞价行与本次结果，失败、空盘口或缺行优先保留本次状态；快照保存失败、两侧该股证据不一致时不可用旧行的 `action_ceiling` 提升为条件建仓。
3. 校验两边 `trade_date` 与上一计划血缘：`collect.prep_snapshot_date` 与 `premarket.prep.trade_date` 矛盾、`proven_gap=true`、`plan_usable=false`、日期错或快照缺失 → 不能宣称「昨日计划已验证 / 条件建仓」。`prep.strictness="unknown"`（缺足够日期证据）不得声称严格 T-1；`proven_gap=true` 时每只候选最多 `observe_only` 且 `blocked_by` 含 `prep_not_strict_t_minus_1`。`prep.late_written=true` / `pit_status="late_written_not_actionable"`（快照写入晚于 T 09:25，或血缘缺非空 hash/有效 captured_at/非空 positions/身份冲突）时只允许回顾，不能作为当时行动依据；`data_quality.degraded` 含 `prep_written_after_auction` / `prep_frozen_lineage_conflict` 同步说明；历史重建快照 `reconstructed.retrospective=true` 不得冒充当时冻结证据。
4. `proven_gap=null` 表示仅凭离线信息不能声称已证实相邻交易日；如 collect 通过严格 T-1 prep 路径取得的 `prep_snapshot_date` 一致，则引用这项日期证据，否则注明相邻日未独立核实，相关结论标为暂定。
5. 只读失败降级时保留有用竞价事实，**不另跑 `prep`、不强制重采、不触发因子构建**；缺失时用户拒绝不写入，用户自行采集完成后重读同 T `premarket`，不得一概写「竞价缺失」。

**完整报告（按需）**：同一四段骨架 + 诊断明细附录：`snapshots[]` 全量（`rank`/`strength`/`level`/`direction`/`data_quality_status`/`reject_reason`/`risk_event_codes`）、`strategy_context.positions[]` 全量、`risk_events[]`、`quote`/`quote_missing`、`saved`/`empty`/`failed`/`snapshot_error`。

## 通用措辞约束

- 事实与推断分开；推断必须写「解读：」。
- 缺失写「缺失/不可用/不在本次数据范围」，不写 0、不写「弱/看空」。
- 不把 `unknown` 写成「中性」；不把 `position_pct=0` 写成「清仓」。
- 不把 `sentiment.position_pct`（市场总仓位预算）当单票仓位；单票建议已按该预算统一缩减（合计不超过预算），但组合仍不可视为能同时满额执行、不给优先顺序。
- 不按分数排「优先买哪只」，不给「先买 A 再买 B」。
- 不复制权重或自行设定策略阈值；引用当前冻结预期的实际数值。报告末尾引用 CLI 声明，说明模型基线待验证、不构成投资建议、不承诺收益。
