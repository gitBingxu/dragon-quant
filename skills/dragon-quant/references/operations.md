# operations — 交易日 workflow 与因子入库

**何时读我**：需要安排单能力或每日复合 workflow、启动/停止 Web UI 面板、执行因子入库核对、或决定报告交付形态时。

## 单能力 vs 每日复合

- **单能力**：用户点名一个能力（例如“扫一下今天真龙”），只执行该能力并在报告后结束。**不隐式**追加 `prep`、`factor build` 或其他写操作，也不自动执行“下一步建议”。允许必要的同 T T0 证据读回：`auction` 后按 `references/reports.md` 跑一次 `premarket --date T --json`（只读）做冻结计划 join，不另跑 `prep`、不重采、不构建因子。查已有复盘/竞价/计划只走已有输出或 T0 `research query`（按 `research schema` 显式取大字段 `result`/`analysis`），不重跑写命令；明确要求生成/采集/重算才按 T1 授权执行。
- **每日复合**：**只有用户明确**说“每日全流程 / 每日量化入库 / 今天全套”时才启用；否则一律按单能力处理。
- **开发任务**：用户明确要求写/改 workspace 策略或用户因子时，源码编辑、`workspace.json` 登记、因子 build、回测与（明确要求的）策略切换属于同一任务范围，连续完成，不逐文件、逐步确认；越界或用户撤回才补确认。
- 跨时点无法在同一 session 完成的部分，只输出“下一阶段待执行”，**不自动执行**，不做后台调度；需要无人值守时按 `references/schedule.md` 生成定时配置交用户安装。

## 盘后 session（交易日 ≥15:00）

1. `dragon-quant scan --top 5`（默认前 5）；15:00 前不执行实时扫描，也不用 `--force`。
2. 从 scan 输出确认 `trade_date` 与本次 `scan_id`/`top_n`；用 `dragon-quant scan --date D --top <本次top>` 读回**同一条扫描记录**核验原始候选与 `scan_id`。
3. 需要「新增回测池」时另跑 `dragon-quant dragons --date D --true-only`：它经过 5 日去重，只能报“新增回测池 N 只”，**不能**用其数量解释“当日只有 N 只真龙”，也不是本次扫描原始名单。
4. 用户明确要求复盘时：`dragon-quant prep --json`（当日 ≥16:40；历史 `--date D` 不受当日门禁；`--recompute` 需明确授权），默认按 `references/reports.md` 固定四段日常报告交付；用户要求完整报告时 = 同一四段骨架 + 诊断明细。只查已有复盘用 T0 `research query --dataset prep_snapshots --from D --to D --fields trade_date,result`（按 `research schema`），不重跑 `prep`。
5. 用户明确要求入库时：按下方“因子入库”执行三组 `--only` 构建与读回。

## 次日盘前 session（交易日 ≥09:25）

1. 先定日期与动作：D=复盘日、T=竞价与盘前目标交易日，日期严格匹配、不猜自然日/年份；查已有复盘/竞价/明日计划属 T0（已有输出，或 `research query` 按 D 读 `prep_snapshots --from D --to D --fields trade_date,result`、按 T 读 `auction_snapshots --from T --to T --fields trade_date,analysis`，按 `research schema` 核对同日多行 code 并显式大字段），生成/采集/重算才按 T1；`premarket` 不接受未来日期，`auction` 无 `--date`，不得虚构日期。
2. `dragon-quant premarket --date T --json`（T0 只读）：拿到 T-1 计划 + T 日竞价 + 结构化降级，默认首屏一页结论；完整盘前作战卡按同一八段模板展开。
3. **09:25 前**：只出无竞价版；结尾主动建议「09:25 后先运行 `auction` 采集竞价终态，再重新生成盘前预案」。
4. **09:25 后**：先跑 `premarket`（T0），按 `auction.state` + `data_quality.auction_usable` + 逐票可用性：`ready` 直接生成；`partial` 只引用逐票可用标的、不外推未覆盖标的；缺失/不可用时**主动建议**运行 `dragon-quant auction --json`（T1，会写 assets.db）一次，给出确认话术；只有用户明确授权该动作后才执行；成功后重跑同 T `premarket` 再生成最终预案。用户拒绝不写入，输出无竞价版并说明缺失范围；用户自行采集完成后重读同 T `premarket`，不得一概写「竞价缺失」。
5. 不自动运行 `auction`、不自动加 `--force`、不用 `--force` 绕过 09:25/16:40 当日门禁（门禁只约束当日任务；历史缺竞价不得用当日采集补历史，重算需明确授权）；缺失不强制补采或循环重试，已有范围授权不重复询问。
6. 用户要求竞价报告时按 `references/reports.md` 固定四段交付；独立盘前预案仍用 `references/premarket.md`。**09:30 后运行仍读取/采集 09:25 终态**，正常生成竞价强度报告，标注实际运行时点与缓存状态。`auction --json` 后必须对同 T 执行一次 T0 `premarket --date T --json` 做冻结计划 join 与血缘校验（见 `references/reports.md`）；不另跑 `prep`、不强制重采、不触发因子构建。
7. 只有用户明确提出“竞价因子入库 / 每日量化入库”时，才继续构建 auction 组；单能力 `auction` 到报告结束。

## 十二类 workflow

### 1. 个股行情

1. 识别实时（quote）/ 日 K（kline）/ 分时（minute）/ 批量（batch-quote）。
2. 代码必须是 6 位数字；用户只给名称时先要求代码，不猜测映射；多只票优先批量。
3. 执行对应白名单命令；只陈述事实与数据来源，不给买卖建议。
4. 校验：`quote` 输出“获取行情失败”按失败处理（即使 exit 0）；`kline`/`minute` 空输出表示无数据；`batch-quote` 逐只报告成功/缺失。
5. 降级：`kline`/`minute` 默认 tdx；空输出时改用 `--source tencent` 重试一次；仍失败则说明数据不可得。

### 2. 扫描与真龙

1. 用户说“今天/现在”走实时扫描；说“某天/历史”用 `scan --date D --top N` 读回历史扫描记录。
2. 时点：同一交易日 09:00–15:00 拒绝实时扫描，说明 15:00 后更准确，不提供 `--force`。
3. 执行 `scan --top 5`（默认）；只有用户明确要求更多/并发时才加参数。
4. 核验：`trade_date`、本次 `scan_id`/`top_n` 与原始候选必须与刚跑的那次一致（必要时 `scan --date D --top 5` 读回同一记录比对）；不把读取到的其他 `top_n` 记录当本次结果。
5. 另报 `dragons --date D --true-only` 的**新增回测池数量**；它是 5 日去重池，不是当日原始候选，不得据此说“当日只有 N 只真龙”，也不用它反推权重。
6. 研究/校准需求走 `research scan-quality --from D1 --to D2`（原始候选、通过/否决、错失机会与基准差），不改 dragons 去重与生产候选池。

### 3. 龙头回测与面板

1. 阶段 1：`review`（默认成熟 pending）或 `review --date D --top N`。
2. 校验汇总 `processed/completed/cannot_evaluate/failed/skipped`；`failed > 0` 如实报告，不把 partial 说成完整。
3. 阶段 2：后台启动 `dashboard`（默认打开复盘页）；只开已有面板时跳过阶段 1。
4. UI 规则见下方“UI 生命周期”；禁止把 `dashboard` 说成会回测，禁止在面板已打开时重复跑回测。

### 4. 盘后复盘

1. 确认“今天”还是“历史/某天”：今天当日 ≥16:40 才可；历史用 `--date D`，不受当日门禁。只查已有复盘用 T0 `research query --dataset prep_snapshots`（按 `research schema`，`result` 大字段显式 `--fields`），不重跑 `prep`；`--recompute` 需明确授权。
2. 执行 `prep --json`；校验 `trade_date` 与目标一致、`strategy_context.context_version`、`data_quality` 缺失项。
3. 默认按 `references/reports.md` 固定四段交付（今日市场主线 / 下一交易日建议总仓位 / 下一交易日关注股票 / 次日验证及主要风险）；完整报告 = 同一骨架 + 诊断明细。
4. `strategy_context` 缺失或版本不认识时，保留四段，用旧摘要中的已知事实填写并说明无法给出条件化策略，不拼凑阈值/仓位。

### 5. 集合竞价

1. 当日 ≥09:25 才运行；09:25 前说明数据尚未形成。查历史竞价用 T0 `research query --dataset auction_snapshots --from T --to T --fields trade_date,analysis`（T 为竞价目标交易日；同日多行按 `research schema` 含 code 并核对 trade_date）；`auction` 无 `--date`，不得虚构或用当日采集补历史，`--recompute DATE` 需明确授权。
2. 执行 `auction --json`；校验 `mode/source/pool_source/fallback_reason/from_cache/data_quality/validation_status`。
3. **09:30 后仍可运行**：读取/采集的仍是 09:25 终态，正常生成竞价报告并标注实际运行时点与缓存状态；只有额外加入的 09:30 后行情观察才归“开盘后验证”，不得倒填为竞价事实。
4. 默认按 `references/reports.md` 固定四段交付（今日条件建仓建议 / 昨日关注股预期兑现对照 / 近五个交易日龙头竞价强度榜 / 开盘确认与风险）；完整报告 = 同一骨架 + 诊断明细；`empty`/`failed`/`unavailable`/`unverified` 都不等于看空。
5. `auction --json` 后必须跑同 T 的 T0 `premarket --date T --json`（叶子能力探测）做冻结计划 join：校验 `trade_date`、`prep_snapshot_date` 与 `premarket.prep.trade_date`、`proven_gap`、`plan_usable`；矛盾/缺口/不可用/缺快照时不宣称条件建仓；保留本次真实 `failed`/`empty`/`snapshot_error`，不拿旧缓存冒充。只读失败只降级并保留竞价事实，不另跑 `prep`、不强制重采、不触发因子构建。

### 6. 因子入库

见下方“因子入库（内建三组 + 用户因子）”。

### 7. 账户回测与面板

1. 引导：区间 `--from`/`--to`（必填）→ 初始资金（确认）→ 策略（默认沿用保存选择；无保存选择时用内建，不展开参数）→ 数据体系（默认 v2）。
2. 说明会写账户回测表，且候选池优先读 prep 快照；目标区间未跑 prep 时会走回退池，报告中需说明回退天数与原因。
3. 执行 `review-account --from D1 --to D2 [--capital N] [--strategy user:<slug>] [--workspace PATH] --json` 取得真实 `run_id` 回执（默认人读格式不变）；再按需用 `research account --run-id N --view summary|snapshots|trades|positions|events` 读回。校验 `ranking_mode`、回退天数、停牌跳过、`data_degraded` 与回执中的 `strategy_ref`。
4. 阶段 2：后台 `dashboard`，账户页 URL 为 `/account`；只开已有面板时跳过回测。
5. 答疑只解释摘要与数据质量三态、兜底成交价近似、停牌冻结、候选池回退；不复制策略参数数值，不承诺收益。
6. 账户页分区：**持仓生命周期胜率**（整笔已平仓）与**本段权益贡献**（期初盯市基准）不可混读；旧批次无精确归因时明确「legacy 近似/不可判定」。
7. 对照实验只在用户显式点击或 `research experiments run --run-id N --confirm` 后运行（本地行情、冻结上游母集）；`research experiments list/show` 只读、不重算；不自动推广参数。

### 8. 盘前预案

1. 运行 `premarket --json`（T0）；先核对 `data_quality`、`data_quality.auction_usable`、`prep.strictness`、`proven_gap`、`auction.state`、`cache=unknown` 与逐票可用性。
2. 09:25 前只出无竞价版；`auction.state=missing/not_ready/corrupt` 不等于看空，候选行动上限降为 `observe_only`；`partial` 只引用逐票可用标的、不外推未覆盖标的。
3. 外部证据按 `references/evidence.md` 采集；缺失只降情景覆盖，不填中性、不硬否决。
4. 默认首屏一页结论，完整/展开按同一八段模板；不自动运行 `auction`、不自动交易、不写用户文件。

### 9. 可视化面板

1. 用户明确要看面板（龙头 / 扫描 / 因子 / 复盘 / 竞价 / 账户）时，运行 `dashboard`（T0，长驻）。
2. 默认打开复盘页；账户页用 URL `/account`，其他页面按启动日志中的真实地址进入。
3. 缺 `[web]` 依赖时只转述 stderr 的手动安装指令；禁止 `--yes`、禁止自动 pip 安装。
4. 启动本身不回测、不写业务记录，默认不生成 BS 派生数据；本机默认允许用户在面板内显式选择/执行 workspace 用户策略（`--no-workspace-writes` / `DQ_DASHBOARD_WORKSPACE_WRITES=0` 可关闭，程序化入口默认关闭）；`--bs-autogen` / `DQ_BS_AUTOGEN=1` 会生成 BS 派生数据，按 T1 确认；详见“UI 生命周期”。

### 10. 自定义策略与用户因子

1. 先读 `references/workspace.md`，按渐进流程执行：`workspace init` → 读 wheel 内 SDK 指南 → 写 `factors/*.py` → 登记 `workspace.json` → `factor list --workspace` 取真实注册名 → `factor build --only <ws_…> --workspace …` → `factor query` 核对 → 写 `strategies/<slug>/` 并登记 → `strategy validate` → `review-account --strategy … --workspace …` → `research` 读回/实验。
2. 用户因子构建需要该日本地源数据（scan/prep/auction/vpa/fin）；`missing_source` 不是 0。策略回测需要本地行情/缓存与候选池。
3. 只在用户明确要求时 `strategy use` 持久切换，并用 `strategy current` 核对；研究/实验成功不自动推广。
4. 本机 Web 策略页默认可用；`dashboard --no-workspace-writes` 或 `DQ_DASHBOARD_WORKSPACE_WRITES=0/false/no/off` 显式关闭（优先于启用开关），`--workspace-writes` / `DQ_DASHBOARD_WORKSPACE_WRITES=1` 保持兼容。

### 11. 自动模拟交易管理

1. 只面向已明确的仿真账户；部署/配置掘金仿真环境、Mac 经 SSH 连接或启动失败排错，先按 `references/sim-trade.md` 的有序流程（只读诊断→平台前置→按需配置→显式仿真绑定→只读 check→有单独启动授权才启动）；先 `sim-trade status --json` 或 `config show --json` 核对账户/当前状态，再执行 `start/stop/config set/check`。
2. 用户明确说“开启/关闭/配置”即授权对应 T1（`check/status/logs/config show` 为 T0 可直接执行），不重复确认；`config set --confirm-simulation-account` 仅在用户确认生效账户/策略/终端地址三元组确属仿真后执行；不开放跨日连续运行/自动重启/影子参数，已有连续实例只读 `status` 如实说明；不在回测/分析/复盘里隐式 `start`；不开放实盘、手工下单、清配置或恢复。
3. `check` 是 T0 但可能长时间连接、只读不安装；`status` 只读、无需 token（只解析 account_id，不校验/输出 token 值）；`stop` 仅在精确目标终态且锁/专属租约释放、`verified_stopped=true` 时报已停止，未完成/目标异常如实报 `stopping` pending 并保留已有委托/持仓。

## UI 生命周期

- **后台启动**：`dashboard` 是**长驻**进程，不阻塞的判断以实际后台能力为准；宿主没有后台执行机制时，明确告知“面板会阻塞当前会话”，并给出用户自行在终端运行的命令，不假装已启动。
- **真实 URL**：只从启动日志读取真实地址（`http://localhost:<port>/` 或 `/account`），不猜测端口；`dashboard` 未显式给 `--port` 时默认 8765，被占用会警告一次并自动改用系统分配端口，仍以日志为准。
- **浏览器**：复合意图“回测并打开面板 / 账户回测并打开面板”**默认尝试打开浏览器**；只有用户明确说“只启动服务 / 给我 URL / 不要打开浏览器”，或宿主没有浏览器能力时，才加 `--no-browser`。
- **安装门禁**：缺 `[web]` 可选依赖时，`dashboard` 会交互询问或 exit 1 给出手动指令；Skill **只用** stderr 的手动安装指令，禁止 `--yes` / `DQ_WEB_AUTO_INSTALL=1`，禁止自动 pip 安装。
- **不伪造**：不把“已启动进程”说成“已打开浏览器”；浏览器打开失败时只报告真实 URL。
- **访问范围**：面板**仅本机** `127.0.0.1` 可访问，不要建议任何公网/局域网暴露方式。
- **停止方式**：报告 URL 时同时说明停止方式（Ctrl+C / 会话结束后端口释放）。
- **启动不自动执行**：`dashboard` 只启动面板，启动本身不回测、不写业务记录；**默认不**后台生成 BS 派生数据。只有用户显式要求（`--bs-autogen` 或 `DQ_BS_AUTOGEN=1`）才允许启动时增量生成 `bs_*` 派生表；`--no-bs-autogen`/`DQ_BS_AUTOGEN=0` 始终优先。面板已打开时不要重复跑回测。本机 CLI 默认允许用户在面板内显式保存策略选择与执行用户策略；`--no-workspace-writes` / `DQ_DASHBOARD_WORKSPACE_WRITES=0` 优先关闭。
- **BS 重算**：页面「重新计算买卖点」是显式写操作，会改变 `bs_*` 派生数据；纯查看不触发。

## 因子入库（内建三组 + 用户因子）

日常入库默认构建**当前注册表全部因子**（内建 + 已登记 workspace 用户因子）：`factor build --date D --json`。`--all` 是等价兼容参数，与默认同义、与 `--only` 互斥。构建全部只表示物化数据，**不等于策略/模型使用全部**——消费方仍按 `required_factors` 或模型快照显式选择。若只想补/核对某一组，可用下方三组精确名单 `--only`；用户因子需带 `--workspace`，其精确注册名 `ws_<id>.<local>` 可用 `factor list --workspace` 获取。读回/核对可额外使用白名单内的 `factor list` / `status` / `query`（含区间+code+version）/ `export` / `eval` / `decision-review`。完整用户因子流程见 `references/workspace.md`。

```text
<!-- factor-groups:start -->
scan: five_dim_absorption,five_dim_anti_drop,five_dim_composite,five_dim_drive,five_dim_is_true_dragon,five_dim_leadership,five_dim_liquidity
prep: prep_chip_concentration,prep_dim_d1,prep_dim_d2,prep_dim_d3,prep_dim_d4,prep_dim_d5,prep_dim_d6,prep_distance_high60,prep_evidence_eligible,prep_evidence_grade,prep_evidence_position_pct,prep_evidence_role,prep_evidence_snapshot_written_at_ms,prep_feedback_state,prep_high_days,prep_in_pool_today,prep_limit_up_suc_rate,prep_main_net_ratio,prep_mainline_rank,prep_market_state,prep_position_pct,prep_review_grade,prep_review_score,prep_role,prep_seal_ratio,prep_t_pct,prep_t_turnover,prep_turnover_health
auction: auction_dim_direction,auction_dim_liquidity,auction_dim_supply,auction_dim_tail_grab,auction_dim_vol_price,auction_direction,auction_evidence_level,auction_evidence_written_at_ms,auction_final_slippage_pct,auction_is_weak,auction_open_gap_pct,auction_rank,auction_strength,auction_strong_to_weak,auction_tail_matched_acceleration,auction_turnover_pct,auction_unmatched_matched_ratio,auction_volume_ratio_5d,auction_weak_to_strong
<!-- factor-groups:end -->
```

**构建与核对**：

1. 确认日期 D；T1 确认后执行 `factor build --date D --json`（默认全量）。只需某一组时用 `--only <组名单>`；用户因子加 `--workspace <PATH>`（默认全量已包含，无需再点名）。
2. **不能只看退出码**：exit 0 不等于全部成功。逐条检查 `reports[0].factors[<name>].status`：`ok` 有行；`empty` 源可用但当日无值；`missing_source` 源不可用或配置 fail-closed，**不等于 0**；`error` 必须报告。全量构建下 `missing_source` 常见于当日未生成的 prep/auction 源，属预期而非失败。用户因子还要核对 `version` 与 `factor list --workspace` 一致、`available_at` 符合源时点。
3. 区分 `warnings`：`no_scan_for_date` 对 prep/auction-only 组是预期，对 scan 组是失败信号；fin 的 `empty` 警告说明源可用但当日无值。
4. 代表因子读回：`factor query --date D --name five_dim_composite --json`、`prep_review_score`、`auction_is_weak`（二次抽查可加 `auction_strength`）；用户因子用 `factor query --workspace <PATH> --date D --name ws_<id>.<local> --json`。检查 `rows`/`values` 有行且 `resolved_versions` 含该因子。auction 数据不足时可合法无行，需说明原因。
5. 输出入库核对表：组 / 预期数 / `ok` 数 / `empty` 数 / `missing_source` 数 / 读回行数 / 缺失原因。

**禁止**：把缺失/`missing_source` 当作 0 或中性分；把「已构建」说成「策略/模型已使用」。

## 共享资源锁与 busy 诊断（2026-12-25）

- 同一数据目录的 `auction`/`prep`/`factor build`/`scan`/`review`/`assets` 回填与恢复/`buy`/`sell`/`sim-trade config`/`review-account` 增量续算与删除/`bs-eval` 按资源键串行；独立日期/账户/只读查询可并行。等待超时（auction 60s、prep 180s、factor/scan 120s、信号 10s、配置 5s、续算立即 busy）会返回非零并输出结构化 `lock_busy`（含 resource/identifier/owner，不含凭据）；如实报告忙态，不自动删锁文件、不绕过锁重复执行。
- 竞价失败/部分/空盘口/行情缺失/证据失效时不放行依赖竞价或因子前置的买入；`--live` 只读计划、status/stop、保护性卖出不受前置阻塞；空池是合法结果（无候选不建库/不改旧结果），不当作看空。

## 报告保存

- 报告**默认对话交付**，不写仓库；只有用户明确要求保存时才写用户指定路径，写前确认。
- 用户指定仓库内路径时提示会影响 git 状态；不自动提交。
