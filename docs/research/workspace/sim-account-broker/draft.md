# A 股模拟账户与量化接入调研：哪家券商 / 平台能接 dragon-quant

> 日期：2026-12-23｜类型：Full report｜Stakes：Medium（选型，影响后续实盘链路）
> 证据截止：2026-12-23｜工作区：`docs/research/workspace/sim-account-broker/`
> 说明：桌面调研 + 文档核对；本次**未开通、未连接任何真实/模拟账户实测**。开户门槛、收费、模拟账号政策以券商/平台客服为准。
> **历史记录说明（superseded，2026-12-31）**：文中 Docker sidecar 运行建议为 2026-12-23 调研时的历史方案，Docker 部署路径已退役；当前部署请遵循 [sim-trade sidecar 部署指南](../../../guides/sim-trade-setup.md)（Windows 原生自动安装 / macOS SSH，显式自定义 `sidecar_cmd` 仍受支持）。

## 结论先行

要让 `dragon-quant` 的 `buy` / `sell` 信号真正落到一个可查资金/持仓/成交的**外部模拟账户**，按可落地性排序：

1. **先跑通闭包：掘金量化「仿真交易」+ `gmtrade` SDK（推荐先做）**
   免费版即支持仿真；注册后在"交易"页新建**股票仿真账户**（期初资金、撮合方式），可交易沪深两市股票与基金；**仿真不需要接入掘金终端、不需要券商开户**；官方 Python SDK 提供 token 登录、下单/撤单、查资金/持仓/委托/成交与实时推送。[13][14][15][16][17][18]
   代价：`gmtrade` 在 PyPI 的最新版是 **3.0.6（2023-10）**，只提供 cp36–cp310 的 Windows / manylinux 轮子；需要独立 Python 3.10 环境（或 Docker）做 sidecar。它验证的是"信号→委托→回报→对账"闭环，**不是实盘路径**。

2. **走向实盘：券商 QMT 模拟盘 + miniQMT（`xtquant` / `xttrader`）**
   与实盘同一套 Python API（客户端登录极简模式 → `XtQuantTrader` 报单/撤单/查询资产/持仓/委托/成交 + 主推回调）；先在券商给的**模拟/仿真账号**上跑，再切实盘只换账号环境。[1][2][10]
   代价：需在提供 QMT 的券商开户并申请（门槛因券商/营业部而异：**低档无门槛或 10 万以下、中档 30–50 万、高档 100 万+**）；常规环境是 **Windows**；xtquant 官方支持 64 位 Python 3.6–3.12；**模拟环境不支持市价单**（必须限价）。[1][2][3][5][33]
   免费/低价替代：**迅投投研端**。注册用户曾可获 7×24 模拟撮合账号（社区帖，2024）[6]；投研青春版 ¥2780/年（股票）含 Python 回测/交易[7][8]；但 2026-05 有用户反馈青春版无 `userdata_mini`、券商模拟端短时登录异常[9]，需向迅投/券商确认。

3. **不要当作"可接入项目"的选项**
   - **同花顺 SuperMind 仿真**：TradeAPI 只能在 SuperMind 客户端的研究环境（Jupyter）里运行，需要客户端保持登录；不是任意外部 Python 可直连的 API。[21][23]
   - **券商 PTrade 模拟**：策略运行在券商托管环境，库清单受限；以山西证券文档为例**禁止 API 接入外部程序**。[32]
   - **聚宽**：一创聚宽 2023-12-29 终止；二手引官方称目前无任何形式实盘/交易通道；模拟交易在平台内运行。[24]
   - **米筐**：模拟交易在平台内运行；`rqopen-client` 只读信号/持仓，不能下单；二手教程称基础版无模拟仓。[25][26][39]
   - **App 里的"模拟炒股"**：公开资料未见官方量化下单 API；社区只有对同花顺模拟炒股网页版的非官方逆向实现，易失效、有合规风险。[37]
   - **easytrader 等客户端自动化**：非官方，不建议作为正式接入。

4. **港股/美股系的模拟 API 不是 A 股龙头战法的好载体**
   - **富途 OpenAPI**：模拟支持港股/美股/**A 股通股票**（非 A 股通股票仅模拟）；真实交易 A 股只覆盖 A 股通；且**模拟交易不支持查成交/成交推送**、A 股竞价时段不支持模拟。[29][30]
   - **老虎 OpenAPI**：模拟账户支持美股/港股/A 股；但个人开通 API 需"开户并入金"；A 股为沪港通/深港通范围。[27][28]
   - 我们的股票池是"当日涨停榜全市场"，A 股通覆盖率不够，且对账依赖成交回报 → 不选。

5. **合规前置（实盘阶段）**
   上交所《程序化交易管理实施细则》自 2025-07-07 施行：会员客户首次程序化交易前须向券商报告，**经充分核查确认后方可交易**；账户、资金、策略、软件版本、联络信息等均需报告。[31] 模拟阶段不涉及真实委托，但实盘前必须走完。

**一句话**：可选组合是「**掘金仿真先跑通（免费、外部 API、沪深全市场）→ 券商 QMT 模拟（同实盘 API、限价单、Windows）→ 实盘（换账号 + 程序化报告）**」；其余"平台内模拟盘"和"港美股模拟 API"都不满足接入条件。

---

## 1. 把"接到咱们项目"翻译成硬指标

以下为仓库内事实（`docs/agent/trading.md`、`review_account/live_trade/`）：

- 现有 `buy` / `sell` 是**实盘辅助信号记账**：`LiveTrader` 回放当日事件流、复用 `SignalEngine`，把买卖写入 `buy_sell_signals`；**不调用任何外部券商**。
- 影子状态是 **notional 账户**（`shadow.py`）：现金不是真实约束，buy-all 敞口可超 100%。接真实模拟账户后，资金约束必须来自券商账户（或明确的仓位/资金规则）。
- 费用口径：佣金 0.03%（每笔最低 5 元）、印花税 0.05%、滑点 0.2%；模拟账户手续费需在同一口径下配置/核对。
- 运行环境：开发机是 **macOS (darwin-arm64)**，`.venv` 为 **Python 3.14.8**；`pyproject` 要求 `>=3.10`。
  → 而 `xtquant` 官方支持上限 **Python 3.12**（且 Windows x64）[2][4]；`gmtrade` 轮子最高 **cp310**（Windows / Linux x86_64）[19]。
  → **不能把 broker SDK 装进项目主 venv**，需要独立 sidecar（Python 3.10 容器 / Windows 主机）。
- 策略是 A 股短线（涨停池、5 分钟 K 事件驱动），要求**全市场股票池**、T+1、涨跌停、100 股最小单位。

因此外部模拟账户必须同时满足：① 可查资金/持仓/委托/成交（最好有回报推送）；② 可下单/撤单；③ 覆盖全市场 A 股；④ 能由外部 Python 调用。按这四条，候选只剩两个半：**掘金仿真**、**券商 QMT 模拟**、**迅投投研端**（半，见 §3）。

## 2. 候选对比

| 方案 | 外部程序接入 | A 股范围 | 模拟账户 | 费用 / 门槛 | 平台要求 | 结论 |
|---|---|---|---|---|---|---|
| **掘金量化 仿真**（`gmtrade`） | ✅ 官方 Python SDK：token + `api.myquant.cn:9000`，下单/撤单/查询/推送；**仿真无需终端** [16][17] | 沪深两市股票/基金 [18] | 免费版支持仿真 [15]；自建账户（期初资金、撮合方式）[14] | 免费；仅需注册 [15][18] | SDK wheel 到 cp310，Win/Linux；终端仅 Windows [19][15] | **首选先用** |
| **券商 QMT 模拟**（miniQMT + `xtquant`） | ✅ `XtQuantTrader`：报单/撤单/查资产/持仓/委托/成交 + 回调 [1][2] | 全市场 A 股（券商柜台） | 券商仿真/模拟账号；QMT 模拟版客户端 [10][12][33][34] | 券商门槛：低=无门槛或 10 万以下 / 中=30–50 万 / 高=100 万+ [5] | Windows；Python 3.6–3.12；**模拟不支持市价单** [1][2][3] | **实盘同接口首选** |
| 迅投投研端（青春版/7×24 仿真） | ✅ xtquant 连投研端 `userdata`（社区称可用）[3][10][11] | A 股 + 期货等 [6] | 注册用户曾有 7×24 模拟账号 [6]；青春版含 Python 交易 [7] | 青春版 ¥2780/年（股票）[8]；免费 7×24 账号非官方承诺 [6] | Windows [20]；2026-05 有路径/登录反馈 [9] | 备选（需确认） |
| 同花顺 SuperMind 仿真 | ❌ TradeAPI 仅在 SuperMind 客户端研究环境内 [21][23] | 股票/基金/可转债 | 免费体验版仅模拟账户 [22] | 免费体验版；机构版 60000 元/年 [22] | Windows 客户端 [23] | 平台内，不接项目 |
| 券商 PTrade 模拟 | ❌ 托管运行；个别券商禁止 API 外部接入 [32] | 股票 | 券商视情况提供 | 券商视情况 | 券商部署 | 不选 |
| 聚宽 模拟 | ❌ 无对外下单 API；一创聚宽已终止 [24] | 平台内 | 平台内模拟 | 平台 | 浏览器 | 不选 |
| 米筐 模拟 | ❌ 平台内运行；`rqopen-client` 只读 [25][39] | 平台内 | 平台内（基础版或 0 个）[26] | 平台 | 浏览器 | 不选 |
| 富途 OpenAPI 模拟 | ✅ OpenD + SDK；支持模拟账户 [29] | **A 股通**（非 A 股通仅模拟）[29] | ✅ | 需富途账户 | OpenD 支持 Win/macOS/CentOS/Ubuntu [29][36] | A 股范围不匹配；模拟不能查成交 [30] |
| 老虎 OpenAPI 模拟 | ✅ SDK；模拟账户 [27][28] | A 股（沪港通/深港通）[27] | ✅（称无需入金）[27] | 个人 API 需开户入金 [27][28] | 跨平台 SDK | A 股范围/资格受限 |
| easytrader / 同花顺网页接口 | ⚠️ 非官方逆向 [37] | 取决于模拟炒股 | ✅ | — | Windows | 不选 |

## 3. 掘金量化仿真：0 门槛先跑通闭环

**是什么**：掘金量化的仿真柜台，"规则柜台级精准清算，真实交易所规则撮合引擎，实时盘口数据撮合"，覆盖沪深 A 股等 8 个市场，支持 API 与手工仿真。[13]

**与项目相关的关键点**：

- 免费版无需费用，包含数据、策略编写、回测与仿真。[15]
- 仿真账户在终端的"账户管理 → 添加仿真账户"创建：账户名、**期初资金**、**撮合方式**；建后不可改类型/撮合方式；可设手续费、出入金。[14]
- **`gmtrade` 是纯交易 SDK**（不能回测）；**仿真不需要接入掘金终端，直接可以线上仿真**；实盘才必须接终端。[16]
- 调用形态（文档示例）：`set_token(token)` → `set_endpoint("api.myquant.cn:9000")` → `account(account_id=...)` → `login(a)` → `get_cash()` / `get_positions()` / 下单撤单 / 实时推送。[17]
- 仿真支持**股票账户**（沪深两市股票和基金）与期货账户。[18]
- 局限：`gmtrade` PyPI 最新 3.0.6（2023-10-16），wheel 只到 cp310（Win + manylinux x86_64）[19]；掘金终端仅 Windows，Python 3.6.5+ 3.7–3.13。[15][20]

**适配建议**：在本机（macOS）用 Docker（`linux/amd64` + Python 3.10）或一台 Linux 小主机跑 `gmtrade` sidecar；主进程通过本地 HTTP 调 sidecar。它不依赖券商、免费，适合先把 `buy`/`sell` 信号变成真实委托并跑通对账。

## 4. 券商 QMT 模拟盘：和实盘同接口的"正规军"

**是什么**：迅投 QMT。券商 QMT 侧重于交易，需向券商申请；投研端侧重研究，在投研网站注册购买。[38] 券商的"极简模式"即 **miniQMT**，外部 Python 用 `xtquant` 的 `xtdata`（行情）与 `xttrader`（交易）与其交互。[2]

**API 能力**（官方 `xttrader` 文档）：[1]

- `XtQuantTrader(path, session_id)` → `StockAccount(account_id)` → `register_callback(cb)` → `start()` → `connect()` → `subscribe(acc)`
- 下单：`order_stock(acc, code, side, volume, xtconstant.FIX_PRICE, price, strategy_name, remark)`、`order_stock_async(...)`
- 撤单：`cancel_order_stock(acc, order_id)`
- 查询：`query_stock_asset`、`query_stock_positions`、`query_stock_orders`、`query_stock_order`、`query_stock_trades`
- 回调：`on_stock_order`（委托）、`on_stock_trade`（成交）、`on_order_error`、`on_cancel_error`、`on_disconnected` 等。[1]

**关键限制**：

- **模拟环境不支持市价方式报单**（仅实盘生效）→ 策略信号必须折算为**限价单**（如保护价/涨跌停价/对手价）。[1]
- 需先启动 MiniQMT 客户端（极简模式）；路径 `userdata_mini`（miniQMT）或 `userdata`（投研端）。[3]
- Python 64 位 3.6–3.12（快速开始；常见问题页还写 3.6–3.11）；PyPI `xtquant` 250807.1.2 为 `py3-none-any`，**Windows x64**。[2][3][4]
- 门槛（迅投社区 2025-04 汇总，需逐家核实）：低=无门槛或 10 万以下（含国金等），中=30–50 万，高=100 万+。[5] 国金营业部 2025-07 称可模拟可实盘、需客户经理归属后 app 申请。[33] 国金/国信等有 QMT 测试/模拟客户端下载或测试账号申请（旧帖，时效需确认）。[34][35]
- 有营销问答称仿真模拟账号"不要求实盘量化权限，找客户经理要即可"（非官方，需核实）。[12]
- 2026-05 有社区用户称券商版模拟端短期无法登录（估计在维护）。[9]

**迅投投研端（备选）**：投研青春版（股票）¥2780/年、尊享 ¥9780/年；青春版支持 Python 回测/交易。[7][8] 迅投研注册用户在用户中心能看到 7×24 模拟撮合账号（2024 社区帖称非付费用户下载测试端也可登录）。[6] 社区有"登录迅投软件即有模拟账号、`import xtquant` 可连接交易"的帖文。[11] 但 2026-05 有用户说青春版找不到 `userdata_mini`，说明这条路径有版本/产品差异，**要先确认再采用**。[9]

**合规**：实盘前按上交所细则第八条完成程序化交易报告并获券商确认；高频交易还要额外报告服务器所在地、系统测试报告、故障应急方案等。[31]

## 5. 接入方案草图（下一步技术方案再细化，本次不改代码）

```mermaid
flowchart LR
  A["dragon-quant 主进程<br/>macOS · Python 3.14"] -->|"本地 HTTP / JSON-RPC"| B["broker-sidecar<br/>独立 venv / 容器 / Windows 主机"]
  A --> C[("buy_sell_signals<br/>现有信号账本")]
  A -.-> D[("broker_orders<br/>新增：信号↔委托映射")]
  B -->|"gmtrade ─ api.myquant.cn:9000"| E["掘金仿真账户"]
  B -->|"xtquant ─ userdata_mini"| F["MiniQMT 极简模式"]
  F --> G["券商 QMT 模拟/仿真柜台"]
  C --> D
  E --> D
  G --> D
```

- **Ports & Adapters**：新增 `BrokerPort`（`query_account` / `query_positions` / `place_order` / `cancel_order` / `query_orders` / `reconcile`），每平台一个 Adapter（`JimengBrokerAdapter`、`QmtBrokerAdapter`），测试用 `FakeBrokerAdapter`；策略层与 `SignalEngine` 不改。
- **sidecar 隔离**：主进程不新增 broker 依赖；sidecar 负责 SDK、凭证、回调、重连；主进程侧只认 HTTP/JSON。
- **幂等与状态机**：唯一键 `signal_id + side + trade_date`（或订单幂等键）；状态 `pending → submitted → partial → filled / rejected / cancelled`；`broker_orders` 保存委托号/成交号/成交价/数量/费用。
- **以券商回报为准**：不假设 `fill_price` 一定成交；限价单可能排队/未成（QMT 模拟不支持市价）。成交回报后回写 `buy_sell_signals` 的 `entry_price`/`qty`/`exit_price` 等（或保留策略价 + 券商成交价两栏）。
- **资金与仓位约束**：操作模拟账户时，把当前 notional 影子切换/并列到券商现金与持仓（超限拒单/裁剪）；保留原 notional 影子以便与回测对照。
- **对账任务**：每日收盘后对比"券商持仓/成交"与"信号账本"，输出差异报告（漏单、错单、未成交、部分成交）。
- **费用/滑点**：掘金仿真可设手续费[14]；QMT 模拟按券商/柜台规则。两边都要与项目 0.03%/5 元/0.05%/0.2% 口径核对或声明差异。
- **运行节拍**：沿用 `buy`/`sell` 的 5 分钟 K 事件流；把每一次 `buys`/`sells` 输出交给 adapter；盘前校验（交易日、客户端登录、账户状态）；盘中重试与超时。

## 6. 落地顺序（建议）

1. **掘金仿真先行（1–3 天）**：注册掘金 → 新建股票仿真账户（设期初资金，选精准撮合）→ 拿 token / account_id → 在 Docker（py3.10）或 Linux 小主机跑 sidecar → 用历史日回放做 dry-run → 再盘中实时跑若干天。
2. **并行问券商（1–3 家）**：国金、国信、华西、五矿、国盛等，确认四件事：① QMT 模拟账号如何开通、是否收费/资金门槛；② 是否提供 miniQMT 极简模式并允许 `xtquant/xttrader`；③ 模拟账号是否支持限价单/撤单/成交回报；④ 实盘 QMT 门槛与程序化报告流程。[5][33]
3. **QMT 模拟接入**：准备 Windows 主机（或 Windows 云服务器）；Python 3.12 venv + `xtquant`；同一 `BrokerPort` 换 `QmtBrokerAdapter`；把 §5 的幂等/对账/状态机跑一遍。
4. **观察期**：至少 2–4 周对账（成交率、滑点、漏单）；差异原因包括限价未成、涨跌停、模拟撮合规则。
5. **再谈实盘**：先完成程序化交易报告与券商核查[31]，加单笔金额/单日笔数/总仓位上限，再切真实资金账号。

## 7. 限制与未决问题

- **未实测**：所有账户细节来自文档/社区，未开通或连接账户验证；开户门槛与收费变化快，务必以券商/客服为准。
- **gmtrade 维护风险**：PyPI 最新 3.0.6（2023-10），只到 cp310；掘金仿真文档与新版文档并存（示例较旧）；免费版仿真政策与 API 额度未见书面承诺。[15][19]
- **迅投路径存在矛盾信息**：2024 帖称免费 7×24 仿真；2026-05 帖称青春版无 `userdata_mini`、券商模拟端短时无法登录；免费账号是否长期开放不明确。[6][9]
- **QMT 模拟是否一律支持极简模式/xttrader**：未在官方文档找到"模拟账号 + miniQMT"的明确条款，主要靠券商与社区经验；需开户前问清并实测。[1][12]
- **平台类**：SuperMind、PTrade、聚宽、米筐"平台内模拟"的结论只按公开文档与个别券商（PTrade 山西证券）说明；不代表所有券商部署。[21][22][24][25][32][26]
- **程序化报告**：只核了上交所细则；深交所/北交所另有规则，未展开。[31]
- **未覆盖**：券商自研 App 的模拟炒股（无公开 API）、中泰 XTP 仿真/华鑫奇点等极速柜台（个人门槛与接入成本高，未核）、IBKR（纸面交易 API 与 A 股通，未展开）。
- **模拟 ≠ 实盘**：掘金/QMT 仿真撮合与真实成交（排队、部分成交、冲击成本）有差异；模拟跑得通不代表实盘可复制。

## 非显然洞察

"有模拟盘"和"能接到项目"是两回事：真正的门槛不是开户或资金，而是三条同时成立——**有面向外部程序的交易 API**、**覆盖全市场 A 股**、**能在项目现有环境（macOS + Python 3.14）落地**。按这三条筛，SuperMind / PTrade / 聚宽 / 米筐 / 各类 App 模拟炒股全部出局；富途/老虎因 A 股通范围与开户资格出局；剩下的现实组合只有"**掘金仿真先跑通 + 券商 QMT 模拟作为实盘同接口路径**"。

## 参考文献

[1] 迅投知识库 — XtQuant.Xttrade 交易模块. https://knowledge.thinktrader.net/docs/xtquant/xttrader.html
[2] 迅投知识库 — 快速开始. https://knowledge.thinktrader.net/docs/xtquant/start_now.html
[3] 迅投知识库 — 常见问题. https://knowledge.thinktrader.net/docs/xtquant/question_function.html
[4] PyPI — xtquant 250807.1.2. https://pypi.org/project/xtquant/
[5] 迅投 QMT 社区 — 【2025最新】各家券商支持 QMT 的情况及对应资金门槛（2025-04 更新）. https://www.xuntou.net/forum.php?mod=viewthread&tid=232
[6] 迅投 QMT 社区 — 【免费申请】7 * 24 小时模拟仿真交易，注册即开通！（2024-01）. https://www.xuntou.net/forum.php?mod=viewthread&tid=243
[7] 迅投 QMT 社区 — 投研青春版与传统增强版选购指南. https://www.xuntou.net/forum.php?mod=viewthread&tid=1284
[8] 迅投 QMT 社区 — 投研青春版和尊享投研版的区别？（2024-07）. https://www.xuntou.net/forum.php?mod=viewthread&tid=1162
[9] 迅投 QMT 社区 — 投研青春版 如何进行模拟交易；实盘交易…（2026-05）. https://www.xuntou.net/forum.php?mod=viewthread&tid=6546
[10] 迅投 QMT 社区 — 总结~首次下载软件如何使用 xtquant 模块连接 miniQMT 客户端的几种方式（2025-08）. https://www.xuntou.net/forum.php?mod=viewthread&tid=2433
[11] 迅投 QMT 社区 — 自己写的 Python 程序连接迅投端（2025-03）. https://www.xuntou.net/forum.php?mod=viewthread&tid=2019
[12] 叩富网 — miniqmt 开通测试账号需要哪些条件（2026-07，营销问答）. https://licai.cofool.com/ask/vipqa_7325534_42526624.html
[13] 掘金量化 — 线上仿真. https://www.myquant.cn/simulation
[14] 掘金量化 — 仿真交易（操作指引）. https://www.myquant.cn/docs2/operatingInstruction/trading/%E4%BB%BF%E7%9C%9F%E4%BA%A4%E6%98%93.html
[15] 掘金量化 — 产品问题（FAQ，更新 2026-09-03）. https://www.myquant.cn/docs2/faq/%E4%BA%A7%E5%93%81%E9%97%AE%E9%A2%98.html
[16] 掘金量化 — 终端问题（FAQ，更新 2026-04-24）. https://www.myquant.cn/docs2/faq/
[17] 掘金仿真 — Python 接口. https://sim.myquant.cn/sim/help/Python.html
[18] 掘金仿真 — 5 分钟上手指引. https://sim.myquant.cn/sim/help/
[19] PyPI — gmtrade 3.0.6. https://pypi.org/project/gmtrade/
[20] 掘金量化 — 安装终端（更新 2026-04-24）. https://www.myquant.cn/docs2/quickStart/
[21] 同花顺 SuperMind — 研究环境/实盘运行. https://quant.10jqka.com.cn/view/help/14
[22] 同花顺 SuperMind — 常见问题. https://quant.10jqka.com.cn/view/help/16
[23] 同花顺 SuperMind — 实盘交易、接口 API 的参考教程. https://quant.10jqka.com.cn/view/article/2065
[24] easyquant — 聚宽策略如何接入券商实盘交易？最新实盘接口说明（2026-05，二手引官方）. https://easyquant.ai/e/joinquant/joinquant-live-trading-broker-connection-guide
[25] Ricequant Docs — 实时模拟交易. https://rqopen.ricequant.com/doc/quant/pt
[26] PowerQuant — 米筐 RiceQuant 入门教程（2026-12，二手）. https://www.powerquant.top/blog/ricequant-getting-started/
[27] 老虎 Open API — 用户与账户类型（updated 2026-11-30）. https://docs.itigerup.com/docs/account-type
[28] 老虎 Open API — 准备工作. https://docs.itigerup.com/docs/prepare
[29] 富途 OpenAPI 文档（Python）. https://openapi.futunn.com/mds/Futu-API-Doc-zh-Python.md
[30] 富途 OpenAPI — 交易相关 FAQ. https://openapi.futunn.com/futu-api-doc/hk/qa/trade.html
[31] 上海证券交易所 — 上海证券交易所程序化交易管理实施细则（2025-07-07 施行）. https://www.sse.com.cn/lawandrules/sselawsrules2025/trade/universal/c/c_20250612_10781696.shtml
[32] AI 量化导航 — QMT 和 PTrade 怎么选（2026-11 更新，二手）. https://aiquantnav.com/guides/qmt-vs-ptrade
[33] 国金证券长岭北路营业部（知乎）— QMT/PTrade 量化（策略）交易软件从申请开通到安装登录的全流程指引（2025-07）. https://zhuanlan.zhihu.com/p/1925906187414667342
[34] 30天尝试新事情 — 国金 QMT 测试版|模拟盘 安装程序下载（2023-09）. http://www.30daydo.com/article/44638
[35] maliquant — QMT 客户端自动化交易流程（2025-06）. https://www.maliquant.com/thread-142
[36] 富途 API 文档 — 概览. https://open.futunn.com/zh-cn/api/overview
[37] GitHub — Cfu4536/ths_simulated_API（非官方同花顺模拟炒股接口）. https://github.com/Cfu4536/ths_simulated_API
[38] 迅投知识库 — QMT 新人上手教程. https://dict.thinktrader.net/freshman/rookie.html
[39] GitHub — ricequant/rqopen-client（本地读取米筐模拟/回测信号与持仓）. https://github.com/ricequant/rqopen-client/
