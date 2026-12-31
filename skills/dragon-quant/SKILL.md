---
name: dragon-quant
description: Use when the user asks about A-share 个股行情, 真龙/龙头扫榜 scan/dragons, 盘后复盘 prep, 集合竞价 auction, 盘前预案 premarket, 龙头回测 review, 账户回测 review-account, 因子入库与读回 factor build/query, 自定义策略/用户因子 workspace/strategy, 扫描诊断/识别质量归因 research scan-quality, 账户策略优化/消融实验 research experiments, 自动模拟交易管理/仿真账户配置与启停状态核对/只读事件日志 sim-trade/logs、掘金仿真环境部署安装与启动排错, or 历史证据读回 research account/signals/snapshots with the dragon-quant CLI. Do not use for generic stock picking or investment advice.
license: MIT
compatibility: Requires dragon-quant CLI >=0.8.0 (Python >=3.10). Node >=22.20 is only needed for installation.
metadata:
  skill-version: "1.1.0"
  min-cli-version: "0.8.3"
---

# dragon-quant 交易日助手

本 skill 是 `dragon-quant` CLI 的薄路由层（Facade）：只对交易日助手场景开放一组稳定能力，把中文/英文意图映射到精确命令，做前置自检，解释输出，分流异常，并在写操作前设门禁。它不承载业务规则，也不复制任何评分权重、策略参数或表结构。

## 权威顺序

**消费项目（npm 安装，通常没有本仓库文档）**：

1. 运行时 `-h` / 叶子能力探测 / 命令 JSON 输出内的字段说明，是能力的唯一契约。
2. 本 skill 的 `references/*`：路由、输出解释、异常分流与写操作门禁。
3. 不假设消费项目存在 `AGENTS.md` / `docs/agent/*` / `STRATEGY.md`，也不把仓库开发流程
   （阶段审批、提交规范）套到普通交易日助手请求上。

**仓库维护模式（当前目录即 dragon-quant 仓库）可额外读取**：

1. `AGENTS.md`（硬约束/项目路由）+ 父级 `AGENTS.md` §4（工作流）+ `docs/agent/*.md`。
2. `dragon_quant/review_account/strategy/STRATEGY.md`：策略与规则数值的权威。

冲突时以更高权威为准；本 skill 不复制权重/参数/表结构，不提供投资建议，不承诺收益，
不用于非 dragon-quant 仓库的通用选股。

## 执行前检查

按顺序短路，失败即停并说明修复方式；不要跳过检查直接拼命令。

1. **CLI 是否存在、版本是否够**：`dragon-quant -v`。项目内优先 `.venv/bin/python -m dragon_quant -v`。低于 `min-cli-version` 时停止，给出升级/安装指引；不要自动安装 Python 包。
2. **叶子能力探测（最低版本之外）**：对本次要用的**叶子**命令取 help（如 `data quote -h`、`factor build -h`）；关键 flag/字段缺失时降级为只读解释，不猜测旧版行为，也不取父级 `-h` 把未开放子命令带进上下文。只使用白名单列出的参数。
3. **能力是否在白名单**：只有 `references/commands.md` 的十二类能力可以执行。不在白名单时按「未开放能力」分流，不解释内部命令、不列替代命令名。
4. **时点门禁**：统一按 Asia/Shanghai 与交易日判断。`scan` 当日 15:00 前不执行；`prep` 当日 16:40 前不执行；`auction` 当日 09:25 前不执行。时段不满足时说明等待条件，不用 `--force` 绕过。
5. **数据源**：`data kline/minute` 默认 tdx（无 Cookie）。为空时改用 `--source tencent` 重试一次；仍失败则如实说明数据不可得。
6. **授权范围（持续有效）**：授权按日期/动作/参数给出的明确范围（如「今天允许跑 prep 和因子 build」）
   在本会话内持续有效，不因「上一轮不算」反复确认；只有用户撤销、日期/动作/参数越界或出现新的
   高风险副作用时才补一次确认。T0 只读可直接执行；T1 写操作仍受动作上限约束。
7. **执行后校验（按输出类型分流）**：`json` 才 `JSON.parse` 并检查 `schema_version` / `trade_date`
   / `scan_id` / `run_id`；`json-lines` 逐行解析、空行只表示该行无数据；`human` 不强行 JSON 化，按
   数值与字段核对；`url` 只核对启动日志里的真实地址与进程存活。空行/失败字符串不等于成功。

## 能力白名单（十二类）

只有下面十二类能力可以执行，详细命令与参数见 `references/commands.md`：

1. **个股行情**：实时行情、日 K、分时、批量行情。
2. **扫描与真龙**：当日扫描（默认 `--top 5`）→ 用**本次扫描记录**核验（`scan --date D --top 5`
   读回同一 `scan_id` 与原始候选）；`dragons --date D --true-only` 只用来另报「新增回测池数量」——
   它是 5 日去重后的回测池，不是当次扫描的原始名单。
3. **盘后复盘**：`prep`；默认按 `references/reports.md` 固定四段日常报告（今日市场主线 / 下一交易日建议总仓位 / 下一交易日关注股票 / 次日验证及主要风险），完整报告 = 同一骨架 + 诊断明细。市场总仓位预算（`sentiment.position_pct`）统一约束单票建议合计（0/null/正预算三态），角色 map 与 review 角色同源，严格 T-1（不用隔日快照冒充昨日计划）。
4. **集合竞价**：`auction`；默认按 `references/reports.md` 固定四段（今日条件建仓建议 / 昨日关注股预期兑现对照 / 近五个交易日龙头竞价强度榜 / 开盘确认与风险）；默认 `auction --json` 后对同 T 执行 T0 `premarket --date T --json` 做冻结计划 join，不另跑 `prep`。真实 09:25 opening print 字段（`opening_*`）与旧虚拟匹配量比 `volume_ratio_5d` 分开引用；缺失写未知不补 0。
5. **盘前预案**：`premarket`（T0 只读）+ 外部证据 + 盘前作战卡八段模板；09:25 后缺失竞价时**主动建议**运行 `auction`（T1，需用户授权该动作），完成后重跑 `premarket`。
6. **龙头回测**：先回测，再用 `dashboard` 打开面板。
7. **账户回测**：先引导区间/资金，再回测，再用 `dashboard` 打开账户页（URL `/account`）。
8. **因子入库**：内建三组固定名单 + 显式 workspace 用户因子的 `factor build --only`，以及代表因子 `factor query` 读回。
9. **可视化面板**：`dashboard`（T0 长驻，**启动本身不回测、不写业务记录，默认不生成 BS 派生数据**；本机 CLI 默认允许用户显式保存策略选择与执行 workspace 用户策略，`--no-workspace-writes`/`DQ_DASHBOARD_WORKSPACE_WRITES=0` 可关闭；显式 `--bs-autogen`/`DQ_BS_AUTOGEN=1` 才开启 BS 生成，此时按 T1 确认）；缺 `[web]` 时只给手动安装指令，禁止 `--yes` 自动安装。
10. **研究读回与对照实验**：`research datasets/schema/query/scan-quality/selection/account/signals/snapshots/strategy` 与 `research experiments list/show` 为 T0 只读；`research account --view analysis` 聚合核心指标/回撤/基准/贡献/分组下钻/历史比较，`research selection` 输出最终榜单周/月趋势与汇总。默认全部离线不构造 provider、不写库；**唯一联网例外**是显式 `research account --view analysis --benchmark-source tdx`（读取不复权指数真实收盘，缺日不向前填充、缺首尾不输出差值；CLI/API 默认 `benchmark_source=local` 离线，Web Dashboard 无 URL 参数默认 TDX，显式 `?benchmark_source=local` 深链离线）。`research experiments run` 是 T1，必须真实 `--run-id N --confirm`。用于扫描诊断、识别质量归因、历史证据读回与策略消融；不自动推广结论。详细命令/真实 run_id/严格宽松/字段单位/缺样本与实验读回见 `references/research.md`，数据集导航见 `references/datasets.md`。
11. **自定义策略与用户因子**：`workspace init/check`、`strategy list/current/validate/use`、workspace 用户因子的 `factor build/list/query/eval/export`，以及 `review-account` 的 `--workspace/--strategy`。完整渐进流程、FactorSpec/Strategy 契约与最小示例见 `references/workspace.md`；workspace 源码编辑属于用户已授权的开发任务，不逐文件重复确认。
12. **自动模拟交易管理**：仅仿真账户的 `sim-trade start/status/stop/check/logs/config show/config set --token-stdin`（完整路由、部署安装指引、意图选择、凭证安全与状态机话术见 `references/sim-trade.md`）。部署/配置掘金仿真环境、Mac 经 SSH 连接 Windows 主机、启动失败排错同样先按 `references/sim-trade.md` 的有序流程（只读诊断→平台前置→按需配置→显式仿真绑定→只读 check→有单独启动授权才启动），独立 npm 安装也可照做。用户明确指定仿真账户后说“开启/关闭/配置”即构成对应 T1 授权，不反复确认；`config set --confirm-simulation-account` 只在用户明确确认生效账户/策略/终端地址确属仿真后执行；只读 `status/check/logs/config show` 为 T0 可直接执行；`start` 仅在退出 0 且 `ok=true`、`state=running`、`process_ready=true` 才报已启动（进程就绪不等于可交易）；不开放实盘、手工下单、清配置或恢复路由，不开放跨日连续运行/自动重启/影子参数，也不因研究/复盘/回测隐式启动；已有连续实例只读 `status` 如实说明，不误报次日不会运行；`logs` 仅只读查询，health 为诊断提示不改变业务权限语义。

单能力请求只执行用户点名的那一个能力，不隐式附带其他写操作；只有用户明确说“每日全流程 / 每日量化入库 / 今天全套”时才按每日复合 workflow 执行。详见 `references/operations.md`。

## 两个目标 workflow（识别质量 / 账户策略质量）

用户问「识别质量是否改善」「账户策略是否改善」时，先给结论口径，再给证据；不要用单点胜率
拼成因果结论。

- **识别质量是否改善**：需要同一期间、同一 `source`、同一评分/阈值版本的 `review` 机会样本
  （成熟且有效的严格口径）与原始扫描候选对照（`research scan-quality`）；说明分子/分母、
  成熟度、排除原因与基准差。事后机会只能称「机会质量/错失机会描述」。
- **账户策略质量是否改善**：需要同一区间、资金、成本、上游候选母集与策略版本的
  `review-account --json` 批次（取得真实 `run_id`，不用“最新批次”猜）；用
  `research account --run-id N --view analysis [--compare-run-id M]` 读共享指标/回撤/基准/贡献/分组证据，
  再用 `research experiments list/show --run-id N` 读已存实验报告（查看不重算）；
  只有 `research experiments run --run-id N --confirm` 才显式生成消融，比较权益/回撤/交易数/盈利率与基线差。
  样本不足、版本不一致、区间/快照覆盖/期初状态/费用假设/行情质量不可核实或 `status=insufficient_evidence`
  时明确「不可比/证据不足」，历史比较只描述差异，`no_change` 不能当改进；缺失用 null/empty_reason，不填 0。
- 两者都不能由单次结果推广默认策略；不自动改权重、阈值或参数。

## 自定义策略与用户因子（workspace）

用户要写自己的策略/因子、注册进 workspace、回测或切换时，按 `references/workspace.md` 的渐进流程执行：`workspace init` → 读 wheel 内 SDK 指南 → 写 `factors/*.py`（字面量 `SPECS`+纯 compute）→ 登记 `workspace.json` → `factor list` 取真实 `ws_<id>.<name>` → `--only` 构建并核对 `status/version/available_at` → 写 `strategies/<slug>/` 并登记 → `strategy validate` → 同输入 `review-account` → `research` 读回/实验。

- 用户授权一个开发任务后，workspace 源码/`workspace.json` 编辑、用户因子 build、回测与（用户明确要求的）`strategy use` 在同一任务范围内连续完成，不逐文件、逐步重复确认；越界或用户撤回才补确认。
- 用户因子构建需要本地已生成对应源数据（scan/prep/auction/vpa/fin），`missing_source` 不等于 0；不承诺任意数据源。策略回测需要本地行情/缓存与候选池。
- 研究或实验成功**不会**自动切换活动策略；只有用户明确要求时才 `strategy use`，并用 `strategy current` 核对。
- `--strategy` 只覆盖单次命令，不改保存默认；旧持仓按开仓时冻结的版本退出，不跟随新策略。
- 实盘交易信号不在本 Skill 白名单，研究/回测任务不隐含实盘授权，不为此扩大白名单；自动模拟交易仅开放 `references/sim-trade.md` 列出的仿真账户生命周期与配置叶子，不开放实盘或手工下单。

## 胜率/成效解释契约（回答任何胜率前必须带）

指标类型（机会质量 / 方向命中 / 整笔交易盈利率 / 本段权益贡献）、样本范围与单位、
分子/分母、成熟度、时间窗口、费用与成交假设、数据质量、评分/策略/快照版本、比较条件。
缺失写「未知/不可用」，不填 0；不同版本默认不可比；BS 买点机会胜率不等于账户盈利率。
prep 不推荐不是看跌；auction 中性不是看涨；数据缺失不是空仓。

## 交易日时点

- `scan`：助手产品规则为**同一交易日 15:00 后**才执行实时扫描（比 CLI 的 09:00–15:00 更严格；
  历史 `scan --date` 查询不受限）；说明 15:00 后更准确；不提供 `--force`。
- `prep`：无 `--date` 默认今日且必须 ≥16:40（周末/非交易日拒绝并提示显式 `--date`，不重写旧快照；缺当日 scan/合法空扫描以今日事实采集并显式降级；`--recompute` 无日期仅锚定最近真实 prep 资产/快照日）；历史复盘用 `--date`，不受当日门禁。
- `auction`：当日 ≥09:25 才有集合竞价终态。09:30 后仍读取/采集 09:25 终态并正常生成竞价报告，标注实际运行时点与缓存状态；只有额外行情观察才归“开盘后验证”，不得倒填为竞价事实。无 `--date`；历史竞价只读已存快照，不得用当日采集补历史；`--recompute DATE` 需明确授权。
- 时点判断与 CLI 一致；CLI 报错时以报错为准，不伪造交易日。

## 盘后至盘前：先分流“查已有”与“生成/采集/重算”

- **D = 复盘日，T = 竞价与盘前目标交易日**：日期严格匹配，不用“今天/昨天”猜自然日，不猜年份；`premarket` 不接受未来日期，`auction` 没有 `--date`（不得虚构 `auction --date`）。跨周末例：2025-11-22 周六查“2025-11-21 复盘 + 2025-11-24 盘前”，D=2025-11-21、T=2025-11-24，周末自然日不当作交易日。
- **只查已有/只解读（T0，不写库、不重跑）**：复用本次会话已有输出，或按日期严格匹配读回已存快照（参考 `references/datasets.md`，字段以 `research schema` 为准，大字段 `result`/`analysis` 必须显式列入 `--fields`，不能因默认省略就断言无数据）：已存复盘（D）用 `research query --dataset prep_snapshots --from 20251121 --to 20251121 --fields trade_date,result --json`（一般式 `--from D --to D`）；已存竞价（T）用 `research query --dataset auction_snapshots --from 20251124 --to 20251124 --fields trade_date,analysis --json`（一般式 `--from T --to T`；同一天多行时按 schema 含 `code` 标识并核对 `trade_date` 为 T）。目标日 T 已到时也可用 `premarket --date T --json` 读回计划上下文。只读解释不重写旧快照。
- **生成/采集/重算（T1，需明确授权）**：`prep`（当日 ≥16:40，历史 `--date D` 不受当日门禁；`--recompute` 只重算已存资产）；`auction`（当日 ≥09:25；09:30 后仍取 09:25 终态；无 `--date`）；`premarket` 始终 T0。16:40 / 09:25 门禁只适用于当日任务。
- **历史缺口**：历史 T 缺竞价不得用当日 `auction` 采集补历史；只能读已存快照，或用户明确授权后 `--recompute` 重算。
- **当前交易日要求竞价**：已有授权则直接 `auction --json` 采集 → 同 T `premarket --date T --json` 关联一次即可，不重复采集、不循环重试；09:30 后仍用 09:25 终态。
- **只要求 premarket**：先 T0；09:25 前出无竞价版并建议 09:25 后采集竞价；09:25 后按 `auction.state` + `data_quality.auction_usable` + 逐票可用性分流：`ready` 出有竞价版，`partial` 只引用逐票可用标的、不外推未覆盖标的，缺失/不可用则主动建议 `auction`（一次）；用户拒绝不写入，用户自行采集完成后重读同 T `premarket`，不得一概写「竞价缺失」。
- 缺失不强制补采、不循环重试；用户已给出日期/动作/参数范围授权的不重复询问。

| 自然提问 | 动作与结果 |
|---|---|
| “查 2025-11-21 竞价” | T0 `research query --dataset auction_snapshots --from 20251121 --to 20251121 --fields trade_date,analysis --json` 读已存快照；不运行 `auction` 采集 |
| “解读 2025-11-21 复盘对 2025-11-24 的计划” | 已有 2025-11-21 `prep` 输出则复用；否则 T0 `research query --dataset prep_snapshots --from 20251121 --to 20251121 --fields trade_date,result --json`，或到 2025-11-24 后用 `premarket --date 20251124 --json`；不重跑 `prep` |
| “重算 2025-11-20 复盘” | 明确授权后 T1 `prep --date 20251120 --recompute --json` |
| “今天（2025-11-24）跑竞价并给盘前预案” | 当日 ≥09:25 授权 `auction --json`，再一次同 T `premarket --date 20251124 --json` 关联 |

## 报告交付

- 报告**默认在对话中交付 Markdown**；只有用户明确要求保存时才写用户指定路径，写前确认。
- **唯一默认骨架**：prep / auction 日常报告都固定四段（`references/reports.md`），骨架固定、字段按条件映射；用户说「完整报告 / 展开」时 = 同一四段骨架 + 诊断明细。
- 固定三栏语义：**事实**（CLI 字段/数值/来源）、**解读**（允许的推断，必须标注）、**待验证条件**（下一时点如何证伪/观察）。
- 缺失字段写“缺失/不可用/不在本次数据范围”，不补 0、不写“弱/看空/中性”。
- prep 与 auction 的报告骨架与条件化字段映射见 `references/reports.md`；字段语义见 `references/outputs.md`。

## 明日操盘策略（单一四段骨架；优先 T0 读回）

用户问「明天买什么 / 明日操盘策略 / 复盘策略」时：已有对应复盘日的 `prep --json` 就复用完整快照（含 `strategy_context`，`context_version=sc_v1`）；没有时优先按复盘日 D 用 T0 `research query` 读回已存快照，目标日 T 已到且需上一复盘日上下文时也可使用只读 `dragon-quant premarket --date T --json`（不写库、不触网）取 `prep.result`。premarket 不接受未来日期，不能为了明日预案猜测日期。具体读回命令与日期校验见 `references/outputs.md`。**不得**为了拿上下文而运行会写库的 `prep`，也不得把尚未发生的 T+1 `feedback` / `plan_review` 当已发生证据。

默认骨架只有 `references/reports.md` 的 prep 固定四段（今日市场主线 / 下一交易日建议总仓位 / 下一交易日关注股票 / 次日验证及主要风险）；完整报告 = 同一骨架 + 诊断明细。字段语义与四态动作映射见 `references/outputs.md`：`feedback_plans[].expected` 与 `allowed_actions` 是**唯一动作依据**，`unknown` 只能 `observe_only`；单票建议已按市场总仓位预算统一缩减（`position_budget` / 候选 `position_pct_pre_budget` / `budget_scale_factor`），`portfolio` 仍不可当可同时满额执行，原文引用 `disclaimer`；真实竞价额比未知时 `feedback` 为 `unknown`（`opening_ratio_unknown`），不得默认 weakened。只引用已有数值与枚举，不新增阈值、不补行情、不按分数排优先顺序；用户只要 `auction` 时按 `references/reports.md` 四段，不走盘前八段与外部证据；盘前完整流程见下节。

## 盘前预案（作战卡八段模板 + 外部证据）

1. 运行 `dragon-quant premarket [--date T] --json`（T0）。它只读 T-1 `prep` 快照与 T 日 `auction` 快照，缺数据、损坏、未到 09:25、缓存状态未知都只做结构化降级并 exit 0。
2. 先看 `data_quality` / `degraded` / `prep.strictness` / `proven_gap` / `prep.pit_status` / `auction.state`：`plan_usable=false`、`proven_gap=true`（候选 `action_ceiling` 已限 `observe_only`/`blocked_by=prep_not_strict_t_minus_1`）、`prep.strictness="unknown"`（不得声称严格 T-1）或 `prep.late_written=true`（快照晚于 T 09:25 或血缘缺哈希/时间/空 positions/冲突）时只观察/仅回顾，不新建。
3. **09:25 前（仅 T 为当日适用）**：只运行 `premarket`（T0），输出无竞价版；结尾必须主动建议「09:25 后先运行 `auction` 采集竞价终态，再重新生成盘前预案」。09:25 前不运行 `auction`，**不得**声称已有竞价事实；历史 T 缺失竞价只读已存快照，不建议采集。
4. **09:25 后（仅 T 为当日适用）**：先运行 `premarket`（T0），按 `auction.state` + `data_quality.auction_usable` + 逐票可用性分流：
   - `ready` → 生成有竞价版；`partial` → 只引用逐票可用标的，不外推未覆盖标的；
   - 缺失 / 不可用 → **主动建议**运行 `auction`（T1，会写 `assets.db`）一次，给出确认话术；只有用户明确授权该动作后才执行；成功后重跑 `premarket`（同 T）确认竞价状态可用，再生成最终预案；已有范围授权不重复询问；
   - 用户拒绝 → 不写入，输出无竞价版并说明缺失范围；用户自行采集完成后重读同 T `premarket` 再生成，不一概写「竞价缺失」。
5. **禁止**：自动运行 `auction`、自动加 `--force`、用 `--force` 绕过 09:25 门禁、缺失时强制补采或循环重试。`premarket` 仍是 T0，不写库；`auction` 是唯一写入步骤。
6. 外部证据按 `references/evidence.md` 采集：官方/原文优先，媒体只作线索，社交只作待核实；每条保存来源级别与四个时点。
7. 默认首屏只给「一页结论」（动作上限 / 风险预算 / 必验问题 / 不做什么），用户要求完整/展开时按 `references/premarket.md` 的同一八段作战卡模板继续（不另造口径，含逐时点检查表）；事实 / 工作假设 / 行动分栏；行动只取 `allowed_actions` 与资格、仓位、veto、`data_quality`、账户闸门的交集，不发明买卖点。

## 异常分流（先分类，再回复）

1. **能力不支持执行**（命令/字段不存在、白名单外）：用固定话术，不解释内部命令、不列替代命令名。
2. **可只读解释**（已有 CLI/面板输出可读，只是未开放写操作）：基于已有输出解释，明确
   「只读解释，不执行写入」，不阻断对话。
3. **数据暂缺**（未到采集时点、区域未覆盖、本地行情缺失）：说明缺什么、何时可补齐，不填 0、
   不把缺失说成空仓/看空。
4. **真实故障**（CLI 报错、输出损坏、接口 5xx）：保留原始错误摘要，给出最小复现信息，可按
   issue 模板反馈；不把所有体验问题都回固定 issue 话术。

第 1 类统一回复（逐字）：

> 当前功能还不稳定，暂未对 Agent 开放。你可以到 https://github.com/gitBingxu/dragon-quant/issues 反馈需求或问题。

需要反馈时，按 `references/playbooks.md` 的 issue 最小信息模板收集信息；不承诺排期，不模拟维护者口吻。

## Reference 索引

| 文件 | 何时读 |
|---|---|
| `references/commands.md` | 需要确定白名单命令、关键参数、写类或输出模式时 |
| `references/outputs.md` | 需要解读字段语义、降级字段或 `strategy_context` 四态/动作/仓位语义时 |
| `references/reports.md` | 生成 prep / auction 默认四段报告、条件化字段映射与完整诊断时 |
| `references/premarket.md` | 生成盘前预案（作战卡八段、一页结论、逐时点检查表）时 |
| `references/evidence.md` | 盘前采集外部政策/公告/外围行情与信源分级时 |
| `references/playbooks.md` | 遇到行情失败、门禁、空数据、因子缺失、UI 启动失败时 |
| `references/research.md` | 扫描诊断、识别质量归因、账户策略消融与研究读回流程时 |
| `references/workspace.md` | 自定义策略/用户因子、workspace 初始化、因子构建、策略校验/切换与 Web 策略页时 |
| `references/datasets.md` | 需要选择 research 数据集、过滤器或解释 envelope 时 |
| `references/operations.md` | 单能力/每日复合 workflow、UI 生命周期、因子三组名单时 |
| `references/sim-trade.md` | 部署/配置/启停/状态/只读核对自动模拟交易、Mac SSH 连接或启动排错，或旧 CLI 叶子/参数缺失降级时 |
| `references/schedule.md` | 用户表达每日自动/定时/无人值守意图，或要把跨时点链交给 cron 时 |
| `references/safety.md` | 执行任何 T1 命令前 |

只加载需要的那一份；不要一次把全部 reference 读进来。

## 禁止事项

- 不要伪装执行：没有运行命令就不要输出“已扫描/已复盘/已打开面板/已入库”。
- 不要执行白名单以外的能力，也不要在正文、表格或否定示例里列出它们的命令名。
- 不要在单能力请求里隐式追加写操作；不要默认执行每日复合 workflow。
- 不要用 `--force` 绕过盘中/盘后/竞价时点。
- 不要把实验/回测成功自动推广为活动策略，或在用户未明确要求时执行持久切换。
- 不要在显式关闭 `--workspace-writes`（`--no-workspace-writes` 或 `DQ_DASHBOARD_WORKSPACE_WRITES=0`）时声称 Web 可变更/执行用户策略；本机 CLI 默认开启，程序化入口仍默认关闭；不要从请求接受宿主任意路径或 Python 源码。
- 不要手工用 SQL 删改业务表。
- 不要回显 Cookie、token 或同步凭据。
- 不要把 `sim-trade` 说成实盘或手工下单入口；自动模拟交易只执行仿真账户的明确启停/配置/只读核对，不开放跨日连续运行/自动重启/影子参数，不在回测/分析/复盘里隐式 `start`。
- 不要把 `check` 当安装步骤，也不要把 `start --yes` 当作只准备环境的安装命令（需同时具备启动与安装修复授权）；不擅自操作 SSH/密钥/防火墙或执行任意 shell。
- 不要把 `unverified`、`daily_fallback`、`degraded`、`missing_source` 的结果说成确定结论或 0。
- 不要复制或推断评分权重、策略参数、表结构；需要时引用 `AGENTS.md`、对应 `docs/agent/*.md` 或 `STRATEGY.md`；运行时字段以 `research schema` / JSON 输出为契约。
- 不要把 `research experiments run` 说成只读，或在没有真实 `run_id` 时猜「最新批次就是本次」。
- 不要自动安装/升级 Python 包，也不要执行 `npm publish`、`git commit`、`git push` 或 PR；这些由用户控制。
