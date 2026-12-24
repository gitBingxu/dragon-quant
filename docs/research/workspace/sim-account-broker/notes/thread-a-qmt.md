---
task_id: a
role: Broker API Researcher (QMT / 迅投)
objective: 确认 QMT 模拟盘 + xtquant 是否可从外部 Python 接入，门槛与限制
status: complete
confidence: medium
sources_found: 12
acceptance_met: yes
---

## Sources
[1] XtQuant.Xttrade 交易模块 | https://knowledge.thinktrader.net/docs/xtquant/xttrader.html | 官方文档 | 2025/2026
[2] 快速开始 | https://knowledge.thinktrader.net/docs/xtquant/start_now.html | 官方文档
[3] 常见问题 | https://knowledge.thinktrader.net/docs/xtquant/question_function.html | 官方文档
[4] PyPI xtquant 250807.1.2 | https://pypi.org/project/xtquant/ | PyPI
[5] 【2025最新】各家券商支持QMT的情况及对应资金门槛 | https://www.xuntou.net/forum.php?mod=viewthread&tid=232 | 社区帖（2025-04 更新）
[6] 【免费申请】7*24 小时模拟仿真交易，注册即开通 | https://www.xuntou.net/forum.php?mod=viewthread&tid=243 | 社区帖（2024-01）
[7] 投研青春版与传统增强版选购指南 | https://www.xuntou.net/forum.php?mod=viewthread&tid=1284 | 社区帖
[8] 投研青春版和尊享投研版的区别 | https://www.xuntou.net/forum.php?mod=viewthread&tid=1162 | 社区帖
[9] 投研青春版 如何进行模拟交易 | https://www.xuntou.net/forum.php?mod=viewthread&tid=6546 | 社区帖（2026-05）
[10] 如何使用xtquant模块连接miniQMT客户端的几种方式 | https://www.xuntou.net/forum.php?mod=viewthread&tid=2433 | 社区帖（2025-08）
[11] 自己写的Python程序连接迅投端 | https://www.xuntou.net/forum.php?mod=viewthread&tid=2019 | 社区帖（2025-03）
[12] miniqmt开通测试账号需要哪些条件 | https://licai.cofool.com/ask/vipqa_7325534_42526624.html | 营销问答（2026-07）

## Findings (facts only)
- xttrader 与 MiniQMT 客户端交互，支持报单、撤单、查询资产/委托/成交/持仓，以及资金/委托/成交/持仓主推回调。[1][2]
- `XtQuantTrader(path, session_id)` → `StockAccount(account_id)` → `register_callback` → `start()` → `connect()` → `subscribe()` → `order_stock(... FIX_PRICE ...)`；支持 `order_stock_async`、`cancel_order_stock`、`query_stock_asset/orders/order/positions/trades`。[1]
- **模拟环境不支持市价方式报单**（`price_type` 说明：市价类型只在实盘环境生效）。[1]
- xtquant 需要 64 位 Python 3.6–3.12（快速开始）；常见问题页仍写 3.6–3.11；需先启动 MiniQMT 客户端。[2][3]
- 连接失败常见原因：客户端未勾选极简模式；路径应为 miniQMT 的 `userdata_mini`，投研端为 `userdata`；装在 C 盘需管理员权限。[3]
- PyPI 最新 xtquant 为 250807.1.2，wheel 为 `py3-none-any`，平台要求 Windows x64。[4]
- 券商 QMT 与投研端区别：券商 QMT 侧重量化交易，需向券商申请；投研端侧重策略研究，在投研网站注册购买。[38]
- 迅投社区汇总：券商 QMT 门槛分档（低：无门槛或 10 万以下；中：30–50 万；高：100 万+），逐家需问券商；帖子 2025-04 更新。[5]
- 迅投研注册用户可在用户中心看到模拟撮合账号（7×24 全市场模拟仿真）；社区帖称非付费用户下载测试端也曾可登录（属社区观察，非官方承诺）。[6]
- 投研青春版（股票）支持 Python 回测/交易，价格 ¥2780/年；尊享 ¥9780/年。[7][8]
- 2026-05 有用户反馈：投研青春版安装目录没有 `userdata_mini`，无法按 miniQMT 路径用 xttrader；另有人称券商版模拟端短期无法登录，估计系统维护。[9]
- 社区帖：注册迅投账号→登录迅投软件即有模拟账号→`import xtquant` 可连接并交易，"模拟盘和实盘基本一样"；投研端连接路径为 `userdata`。[10][11]
- 营销问答：券商仿真模拟账号一般找客户经理要，不要求实盘量化权限；登录 QMT 选"模拟/仿真柜台"跑 xttrader。[12]（低权威，需向券商核实）
- 国金证券营业部文章：QMT/PTrade 可模拟可实盘，需客户经理归属后 app 申请；免费/条件以券商为准。[33]
- 国金 QMT 测试版（模拟盘）客户端有公开下载链接（2023/2025 帖子），测试时间 10:00–17:00（旧帖，时效未知）。[34][35]
- 上交所程序化交易细则 2025-07-07 施行：会员客户首次进行程序化交易前，须向券商报告，经充分核查确认后方可交易；报告含账户、资金、策略、软件版本、联络信息等。[31]

## Analysis
- QMT 路线是唯一"模拟→实盘同 API"的正规路径：用 xtquant 写的调用代码切实盘只需换券商账号与客户端环境（模拟/实盘切换在 QMT 客户端侧）。
- 关键前置是"券商是否给模拟账号 + 是否允许极简模式（miniQMT）+ xtquant 可连接"；不同券商差异大，必须实测。
- 免费/低门槛组合存在但不确定：迅投投研端（¥2780/年 青春版）+ 自带模拟账号，或迅投研注册用户的 7×24 仿真；2026-05 反馈显示路径/登录状态有波动，不能作为唯一方案。
- Python 3.14 与 Windows 限制决定了项目必须用独立 sidecar（或 Windows 主机）承载 xtquant。

## Support snippets / paraphrases for top claims
- Claim: xtquant 支持模拟环境，但不能下市价单
  Source: [1]
  Support: "市价类型只在实盘环境中生效，模拟环境不支持市价方式报单"
- Claim: MiniQMT 连接需要极简模式与正确路径
  Source: [3]
  Support: "客户端是否以极简模式登录…miniQMT：userdata_mini；投研端：userdata"
- Claim: 券商 QMT 门槛差异大（低=无门槛或 10 万以下）
  Source: [5]
  Support: "低：无门槛或 10 万以下的资金门槛；中：30 万-50 万；高：100 万以上"
- Claim: 投研青春版支持 Python 回测/交易、¥2780/年（股票）
  Source: [7][8]
- Claim: 程序化交易先报告再交易
  Source: [31]
  Support: 细则第八条："会员客户首次进行程序化交易前，应当向接受其交易委托的会员报告，在会员对其提交的信息进行充分核查并确认无误后，方可进行程序化交易"

## Conflicts / unresolved issues
- 支持 Python 版本：快速开始页写 3.6–3.12，常见问题页写 3.6–3.11（文档不同步）。
- 投研青春版能否用 xtquant：帮助文档说投研端路径 `userdata` 可连；2026-05 用户帖说没有 `userdata_mini`（投研端本来就未必有；需确认青春版是否提供 xtquant 所需目录与权限）。
- 迅投免费 7×24 仿真账号是否对非付费用户长期开放：官方说法是 VIP 行情及以上，社区称测试端非付费也可登录（可能收紧）。

## Leads discovered
- 券商名单：国金、国信（iquant）、华西、五矿、国盛、中泰、招商、东北等（以迅投社区清单与券商实际为准）。
- 迅投投研端产品分档（青春版/传统增强版/标准版/尊享）。

## Gaps
- 未能从官方渠道核实"某家券商 X 万元可开 QMT 模拟/实盘"；不同营业部政策不同，需电话/客户经理确认。
- 未确认 QMT 模拟版是否一律提供 miniQMT 极简模式；未实测 xttrader 在模拟账号上的行为（成交回报、撤单、限价单排队）。
