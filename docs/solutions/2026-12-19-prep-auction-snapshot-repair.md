# Prep / Auction 快照质量修复
日期 2026-12-19；仓库 feat/skills-refactor @248f5e3；审计原始证据 /private/tmp/dq-snapshot-audit.CllowW/{audit_summary,details_summary,replay_summary}.json。用户确认全量修复（含真实历史数据库：先备份、隔离重算及验收，后写回可修复数据）。

## 任务与证据

11-19..12-18 共 22 交易日。Prep 21 快照/1211候选/251推荐；Auction 1222快照/1222原始资产，可纯函数逐条重放一致。问题：
- 仅30/1222有旧五日末笔匹配量比，1192 history_insufficient，700 history_n=0；昨日推荐251条中7条有完整旧量比、5条无veto且可用，按既有报告初判0候选。原历史候选池滚动，历史末笔是虚拟匹配、不是最终成交量。Prep反馈以昨日竞价估算额优先、缺昨日则过去有效均值；旧盘口估算还混用末笔indicative价格与撮合价。
- 6日 sentiment.position_pct=0仍65正单票推荐；另5日单票机械和超过非零总参考仓位。例12-16 0对32%，11-23 50对70%。
- 11日14条 role_map 与同 code review_candidates role 不一致（4条 leader 冲突）。compute_mainlines 使用未归一原始样本、orchestrator 又用资金/行情归一赋角。
- 11-19 缺 scan、prep 及全部 prep_assets；本地日K和auction证明该日交易。11-20 prev_plan资产正确指11-19无计划，但 effective_prev_plan 错接受11-18，54条反馈unknown；premarket proven_gap=null 因仅查dragons镜像，1只仍wait。11-18和11-24当前快照写入时间晚于次日竞价，不能证明原始计划在对照时点有效。
- 正式T+1反馈有效上一计划推荐241个，其中149无竞价额比，43缺比仍weakened，36除比未知外满足已有正反馈条件；独立失效/价格不达标仍可据实判。
- 7条auction官方开盘和本地K的绝对价格不同；同样差异发生于前收。根因候选：prep batch_get_daily_klines 实用 Adjust.QFQ，而owner文档要求不复权。三只历史逐笔开盘价与对应auction官方开盘一致（含偏差样本2只）。全面校验需不复权复取。
- 8次dragons_partial：11-19源缺失，11-25扫描12候选全部未过阈值，零真龙为合法空。保留真实缺口，区分合法空日/无scan/镜像缺行。近五日真龙有T-1快照时366/366都有竞价记录。

## 阶段1 取证与自审结论
候选路径：A 仅沿用已有五日匹配量：真实但97.5%缺失，不满足。B 用过去若干可用末笔甚至分时09:30首分钟补作历史：日期/数据语义混杂，09:30含连续竞价，拒绝当真实开盘。C TDX MacClient.get_transactions(market,code,count,start,date=YYYYMMDD)读取真实09:25开盘成交并保存专属证据，选择C。
官方文档由Context7读取 /handsomejustin/easy_tdx，其中版本3.0.1未索引；本机3.0.1签名与实测证实接口。官方出处 https://github.com/handsomejustin/easy_tdx/blob/main/docs/api_reference.md 和 README。四样本（2026-12-18 000573/600410，12-03 603270，11-19 002042）均唯一09:25:00或09:25:02成交记录，price/vol(trade_count,bs_flag)；000573实际4.94×44196手，对原盘口末点4.70×30121手；002042实际3.80×52059手，对旧43399手；603270成交价量与盘口相符。100条起始返回当日靠后数据，完整分页 count=10000真实可找开盘，但返回页非全局时间顺序，须检查时间且有完成性证据；不得把09:30当09:25。待证：不同交易所/停牌/无开盘撮合、大容量/分页覆盖、09:25后真实交易接口发布延迟（当前周六不能实时验证）、历史约5072个去重code-day（660代码/27交易日），性能和成功率待验证；允许在合法失败处明确缺失，不凭样本保证全量。历史日查价需以同日期明确请求、实际开盘成交时间/数据、无未来值等证据校验。研究自审 APPROVE，MAJOR已知限制：未验证实时09:25发布和全量历史覆盖，需执行端验证并在结果标明；非证伪当前方向。没有声称能恢复历史竞价委托路径，只能恢复真实 opening print。

## 方案框架
1. 独立 opening-trade 物化资产与盘口分离。复用 TDX provider 注册复用已存在 MacClient 连接、限速。新增明确日期的取开盘撮合 API，确定性解析09:25时刻成交（≤09:25:xx可靠窄窗口，禁止≥09:30、不把复数冲突合成错误），严格 price>0, vol>0、可信日期；同日 quote official open 可交叉核对。保存撮合价格、实际手数、金额元（price×lots×100）、交易时点/采集时点、来源、校验状态/缺失原因。使用既有 prep_assets 独立 asset_type（建议 auction_opening_prints），按date/code 原子持久化merge，兼容现有 sync，prep健康机器不把独立历史证据当必采项，dashboard不将额外type误计为当日完整复盘。也可选独立表但需完整sync/schema/test，优先复用。禁止伪造 auction_assets 或假盘口记录。存量已知真实成交不被失败覆盖，重复取证幂等。未来 Prep 16:40 对明日完整候选池提前收集T及T-4历史实际开盘成交；Auction T日采集当前真实成交并仅补缺失历史，缓存命中不破坏T0只读既有契约；如开盘数据未到标待确认，不能用虚拟量冒充实际。history窗口取严格交易日，前一日额比优先，缺前一日用T-5..T-1已核实金额均值，明确基准类型/n；五日真实成交量比仅五日齐全生成；partial与旧volume_ratio_5d分离。共享纯函数供prep反馈和auction证据；新增字段保留旧raw字段与评分数值契约（旧末笔不是实际成交），不能误用旧因子名字。可按实际真实价格/成交量字段增加当前真实成交比对和缺失原因，不改强度公式。既有 auction --recompute 只消费存量证据，不触网。
2. 市场总预算与 sizing 对齐：sentiment.position_pct 仍按现有启发式作为授权总上限，不改评分/情绪阈值；由编排层把同一市场值传入 review 预算，并在同一批所有初始单票 sizing 后统一分配。0→所有原本可准备仓位归0、不新建（原本因数据未知/风险不可夸大，三态原因明确；优先保留既有硬风险/未知原因，市场预算闸门留痕）；null→可建结论未知，仅观察；>0：原候选单票建议比例等比例缩减到市场上限，如无需调整保持原值，沿用当前仓位步长向下舍入与最小仓位，余额不强行分配；合计≤市场总预算。上游评分/role/raw sizing 未改，保存预算前原单票建议及预算系数/最终值/原因，eligibility与position_pct/compat/strategy_context/feedback_plans/portfolio和交易候选消费一致。明确总仓位是最大建仓预算，不能把人工可执行仓位与未确认账户混淆。采用策略模式与现有sizing流程，避免硬写阈值。
3. 角色：共享同一 normalized roles assignment，mainline rank、role_map与review individual一次赋角；保留compute_mainlines独立入口的行为，主编排传入同口径归一或在编排中生成 map 后只使用一次角色判断；对主线角色在详细池之外的真实角色标注观察，不把它强行变成入池推荐。不得让角色map和review role发生矛盾。更新review配置版本/hash，使历史比较可辨别。
4. 严格T-1及PIT：prep依据存量dragon窗口真实交易日/当前已知calendar明确T-1，prev latest strictly before只有日期吻合才作为前日计划/环比；日期不符或无法核实标原因并禁止跨日计划反馈；继续允许历史无日历快照合法降级。premarket T0用多本地交易日证据（read-only scan dates、auction日期/历史日K、dragons镜像、已有窗口）检测漏扫日，不能从没有龙头推断休市。优先使用auction采集时校历发现的严格T-1 prep血缘（collect时冻结prep快照日期、创建时间、策略上下文hash；缓存与重算保留现有证据，不伪造旧血缘）。现有/回看如果prev.created_at晚于T 09:25且没有当时已冻结相同计划证据，标计划不可作为当时行动依据，仅回顾；未来修复历史会明确reconstructed/真实写入时间及原始记录时间、不能回填伪造。首次快照缺失/11-19 gap：下游明确无昨日计划，再次出现真实日期也不会用更早计划兜底；如能从已有权威档案恢复才恢复完整11-19，否则明确不可恢复源，不编造行情/资金/公告。
5. Feedback复用交易终点股真实成交价/成交额比，缺比时独立真实失效仍可invalidated，明确gap低且未失效可以weakened，若gap达标、成交额比未知且未独立失效，unknown并填稳定原因；无比不能默认为不及预期。保持四态动作映射，不改既有阈值和其他失效判据。早期/旧快照不混用估算额与实际额；隔离重算可使用已备真实opening trade及对应prepdata资产。
6. 日K：修复 batch_get_daily_klines 为 owner文档既定的不复权，增加明确 price_basis，保持传入参数兼容/同一日期过滤，历史取数足够覆盖请求窗。stock_daily collector/backfill保存标记，merge不把旧QFQ或未知价格与raw混成同一序列；旧资产真实口径未知时在绝对开盘/收盘比较显式降级。对本期七条和其它历史数据尝试核实真实成交价/未复权日K，区分除权前收与真实同日开盘，事实冲突不静默改。复盘技术/策略的版本变化可追溯。
7. Skill改为用真实竞价额比与冻结预期一天口径确认，五日龙头榜展示真实五日量比（N不足写未知/部分口径），报告总仓位约束/角色/严T-1/PIT，兼容旧快照但清晰展示不可验证。不使用候选池无关额外写动作；报告仍固定四段。同步 README/owner docs/prep-auction/premarket/trading及因子适用说明；若不需要新 CLI 路由不改parser，支持官方批量修复入口/一次性受控脚本由main确认是否纳入交付。
8. 历史：先复制真实DB的实际快照/资产（SQLite一致性备份，保留orig，不覆盖/删除）。在隔离DQ_DATA_DIR副本按T顺序恢复opening prints及未复权日K、重建可复现的当前时期快照和T+1反馈。缺11-19源不得写假成功，后续严格缺失。历史记录标reconstructed并保留原始写入证据，任何真实DB更新要有用户明确授权、隔离验收、期间并发写冲突检测和留存可回退备份；仅写目标日期/本期必要的参照历史开盘额数据，避免影响其他表/日期。云同步/发布/commit另行授权。

## KR / 验收
KR1: 真实成交字段独立、历史量比/额比同源且可核验；正常和缺失/零/多条/时间错/价格冲突/重试测试；从实际5072对目标中只统计已成功取证，统计1222目标快照新真实量比/251推荐真实额比覆盖及失败原因，不假设达到100%。未来真实09:25数据发布时间未知需验证。
KR2: 21日历史重算市场预算上限满足；六日空仓无正单票推荐、正预算超额比例缩减、null三态；portfolio与review/strategy_context/兼容/消费一致。保持score/rank原排序，验证金额/比例/舍入与门槛。新review config_hash/version可辨识。
KR3: 主线角色map与同code review角色一致、含多主线和详细池排除；历史14条冲突清零，角色的合法未入池留痕。
KR4: 11/20不再有11/18作为昨日的反馈和条件建仓；本地无dragons但有交易日仍能证实gap；正常跨周末/日历缺失/旧快照兼容；两条晚写入时点如无当时冻结证据标晚/不可行动，历史重算保留记录时点，future no fake.
KR5: 43缺比weakened按独立价量条件重判；无比且不能证实负反馈则unknown/稳定原因，独立失效可保留；整盘数据与预期量比定义统一。
KR6: 数据源未复权实测至少七条开盘差异及除权前收；所有原本有日K的审计行按可核实口径报告一致或缺失/冲突；不能从比例相似直接断言调整来源。新日K数据和旧数据不混；后续日历和报告解释一致。
KR7: repo现有涉及prep/auction/premarket/TDX/stock_daily/skill/consumers单元及受影响E2E，必要golden仅对应批准行为，真实DB隔离；执行全离线单元+E2E（条件允许），npm相关测试隔离。以实际历史对照分别输出修复前后数值，不声称LLM/真实09:25运行已验证。源码与原始快照备份、变更范围、未恢复条目完整交付。

## 实施期补充取证与 main 决策
- 历史开盘真实成交取证：5072个代码日中5066有效、6无09:25记录；5066个均与已另取的未复权日K开盘价一致。1222个目标auction都有真实当日开盘成交，1212可算完整五日真实成交量比、1222可算竞价额比；原251个推荐次日股票日全部有真实额比。1201个目标日的最终成交手数与旧末笔虚拟匹配量不同，不能互相代替。
- 日K取证：848代码、89378个原存日期中89373个返回真实不复权bar，缺5个原零成交量bar（000635两日、603030三日），可能停牌，明确缺失不能伪造。1222个auction官方开盘价与新不复权日K全部一致。
- 原始资料保存：真实数据库的一致性备用副本保留在 `/Users/bing/Library/Application Support/dragon-quant/repair-backups/2026-12-19-prep-auction-original`，包含数据文件、SHA-256与原始证据；隔离修复工作 dir `/private/tmp/dq-snapshot-repair-20261219/repaired`。云端R2对2026-11-18、11-19、11-24的date manifest查询均无日期，无法从该权威档案恢复。
- 进一步核对 base CLI `commands/prep.py::handle`：无 --date 默认从最近有真龙镜像行的日期选最后一个。11-19无scan/真龙，11-18快照却在11-19 16:45更新，符合该默认锚定错误；无法断言实际执行日志。修复范围补充：普通今日prep默认由已校验的真实交易日历确定实际目标交易日，不从真龙有行日推断。交易日即使扫描缺失或合法无真龙也采可用的当天盘后事实，明确降级，不把上一交易日当今日重算。非交易日/仅历史查询保持明确日期和时点，禁止无意覆盖旧冻结快照；显式历史 --date/--recompute 仍支持原授权流程。增加正常今日/无真龙/无扫描/非交易日/门禁测试。

## 2026-12-20 终审缺口返修（F1-F5 / W1-W6 / N1）

- 日常 `prep` 无日期默认今日盘后（非交易日/未过 16:40 拒绝提示 `--date`、不重写旧快照；`--recompute` 无日期仅锚定最近真实 prep 资产/快照日）；aux-only 日期被排除在 recompute 与 `list_prep_asset_dates` 外。
- premarket：`proven_gap=true` → `plan_usable=false` + `observe_only`/`blocked_by=prep_not_strict_t_minus_1`；`strictness=unknown`（缺日期证据）；PIT 以 T09:25 为截止，晚写/缺哈希/空 positions/冲突血缘 fail closed；lineage 冻结真实身份且首次可信血缘不被重复采集覆盖；暴露 `prep.reconstructed`。
- 历史重算结果写入 `reconstructed`（保留 original_created_at/frozen_at 跨重复重算，记录实际 at/retrospective），反馈使用重建计划时附 `plan_provenance/plan_retrospective`。
- opening print：`retrieved_at` 真实时间校验、同价同量最早 time 确定性、冲突诊断保留有效值、TDX 满页补页与 `transactions_truncated` unknown；额比/量比连续性校验（本地无法证明 → basis=unknown/partial，权威日历跨假日可用）；`_with_real_opening_ratios` 只补缺失键并保留官方开盘冲突/阻断确认。
- stock_daily：runtime merge 不静默丢旧非零 bar；`repair_stock_daily_raw.py --import-evidence` 支持 JSONL 离线导入、逐日缺失/覆盖报告与 unknown 保守保旧；`repair_opening_prints.py` 支持 JSONL + `--calendar-dates` + 严格期望核对。
- 新增 `scripts/apply_snapshot_repair.py`：三路径显式、默认 dry-run、唯一批准范围、baseline/final delta 生成、drift/越界 abort 全量不写、单事务读回+quick_check、幂等重试（真实生产写回由 main 执行）。
- 回归测试：`dragon_quant/tests/test_snapshot_repair_rework.py`；另更新 `test_prep_snapshot_repair.py`、`test_cli.py`、`test_premarket_context.py` 与对应 E2E/golden。

## 2026-12-20 main 最终验收与生产写回

- 独立审查复现的五个阻断缺口已返修。终审发现交易日连续性检查错误覆盖了整个本地历史（含窗口外节假日），在最终隔离重放前缩小至所需五日窗口并增加回归测试。竞价快照也逐股持久化 `reconstructed`、保留首次 `original_created_at`，复算不改变原评分、排序与风险判断。
- 从原始一致性备份新建 `final-v2` 隔离库，离线导入 5,066/5,072 组真实开盘成交证据及 21 日 stock_daily。日K 共 7,984 个序列，280,480 → 280,475 个 bar，仅移除 5 个已证实未返回的零成交旧 bar，全部保留行均为不复权口径。22 个交易日重算 1,222 条竞价快照，全部有真实额比和与官方开盘相符的真实开盘价，1,212 条有完整五日量比，原竞价强度/排序/方向/veto 变更 0。21 日 prep 共 1,211 候选条目，正仓位 251 → 184，六个零仓日全部无正仓位，所有日期满足仓位预算，主线角色冲突 14 → 0。严格前日正仓位反馈 174 条全部使用真实额比（120 confirmed、46 invalidated、8 weakened），全部历史反馈明确为回顾重算。11-20 的 54 个历史候选全部 observe_only，11-19 仅存在辅助开盘证据时拒绝重算 prep。周末默认 prep 拒绝改写历史。
- 代码验证：main 受影响单元 114 passed + 3 subtests，受影响 E2E 57 passed。全量单元/集成测试初跑 3,524 passed、4 skipped、1,608 subtests，26 个 localhost 端口绑定失败的用例放行本地端口后全部通过；全量 E2E 初跑 338 passed，另外 26 个 localhost 端口失败用例放行后全部通过（364 个用例覆盖）；Node 171 passed（独立 npm cache）。`git diff --check` 通过。原阶段 3 返修报告因 JSON 字符串后附 `.trim()` 被 Bridge 判 FAILED，未将其当作验收通过证据，以上为 main 针对真实修复结果的独立验证。
- 执行器曾因测试未绑定隔离路径误写真实库一条 stock_daily 资产，立即从原始备份恢复。main 在后续测试及正式写回之前独立核对 live `assets.db` 与永久备份 SHA-256 完全相同，两个数据库全部业务表逻辑一致。随后以明确隔离路径重新执行导入、重算及验证。
- 经隔离写回演练（1,312 条、重复 apply 为 noop）及真实 dry-run 检查（无 drift、无越界），2026-12-20 11:06 CST 通过 `scripts/apply_snapshot_repair.py` 单事务写回真实 `assets.db`：已有 auction_snapshots 1,222 条、prep_snapshots 21 条、stock_daily 21 条、dragons 21 条更新，新增 27 条日期分区 opening_prints。事务内及写回后 `quick_check` 为 ok，与最终隔离库逐表 20 张逻辑数据一致，既有 ID 均保留，重复 dry-run pending_ops=0。真实 `dragon.db` 业务表与原始备份一致。永久备份目录的 `writeback-report.json` 记录正式写回范围，原始两个数据库备份与 manifest SHA-256 复核通过。
- 未恢复 2026-11-19 的 prep / scan（本地原始记录与 R2 未找到完整可重放数据），保留明确缺失，不制造历史计划。10 条竞价五日量比缺完整证据，保留部分/未知。2026-11-18 与 11-24 原始晚写入计划无法认证为当时可操作；历史复算已保留原始时点。交易日实时 09:25 附近 TDX 发布延迟有待实际观测。
