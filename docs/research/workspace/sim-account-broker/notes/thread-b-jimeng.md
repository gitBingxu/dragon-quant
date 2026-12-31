---
task_id: b
role: Broker API Researcher (掘金量化仿真)
objective: 确认掘金仿真是否为免费、可外部 Python 接入、支持 A 股、SDK 现状
status: complete
confidence: medium-high
sources_found: 9
acceptance_met: yes
---

> **历史记录说明（superseded，2026-12-31）**：文中 Docker sidecar 建议为调研时的历史记录；Docker 部署路径已退役，当前部署请遵循 [sim-trade sidecar 部署指南](../../../../guides/sim-trade-setup.md)。

## Sources
[13] 线上仿真 - 掘金量化 | https://www.myquant.cn/simulation | 官网产品页
[14] 仿真交易 - 掘金量化 | https://www.myquant.cn/docs2/operatingInstruction/trading/仿真交易.html | 官方文档（2024 更新）
[15] 产品问题 - 掘金量化 | https://www.myquant.cn/docs2/faq/产品问题.html | 官方 FAQ（页面标注更新 2026-09-03）
[16] 终端问题 - 掘金量化 | https://www.myquant.cn/docs2/faq/ | 官方 FAQ（页面标注更新 2026-04-24）
[17] Python接口 - 掘金仿真 | https://sim.myquant.cn/sim/help/Python.html | 官方文档
[18] 5分钟上手指引 - 掘金仿真 | https://sim.myquant.cn/sim/help/ | 官方文档
[19] PyPI gmtrade 3.0.6 | https://pypi.org/project/gmtrade/ | PyPI（2023-10-16）
[20] 安装终端 - 掘金量化 | https://www.myquant.cn/docs2/quickStart/ | 官方文档（页面标注更新 2026-04-24）
[21] 实盘交易 - 掘金量化 | https://www.myquant.cn/docs2/quickStart/实盘交易.html | 官方文档（2024 更新）

## Findings (facts only)
- 掘金仿真：规则柜台级精准清算，真实交易所规则撮合引擎，实时盘口数据撮合；市场覆盖沪深 A 股等 8 个市场；支持 API 仿真与手工仿真。[13]
- 免费版无需费用，可获取数据、策略编写、回测与仿真（含绩效报告）。[15]
- 掘金终端仅支持 Windows（64 位）；不支持港股/美股。[15]
- 仿真账户在"账户管理 → 添加仿真账户"创建：输入账户名称、期初资金、选择撮合方式；建后不可改类型/撮合方式；可设手续费、出入金。[14]
- 仿真交易：策略可绑定仿真账户在终端内运行（"量化交易"板块），也可 API 接入；绩效分析仅支持精准撮合账户（7×24 账户不支持绩效）。[14]
- **gmtrade SDK 是交易接口，只能仿真/实盘，不能回测；仿真不需要接入掘金终端，直接可以线上仿真；实盘必须接入掘金终端。**[16]
- gmtrade API 示例：`set_token(token)`；`set_endpoint("api.myquant.cn:9000")`；`account(account_id=...)`；`login(a)`；`get_cash()`、`get_positions()`；另有下单/撤单与实时推送。[17]
- 掘金仿真支持两类账户：股票账户（交易沪深两市股票和基金）与期货账户；网页/终端可新建，API 提供下单、撤单、查资金/持仓/委托/成交与实时消息推送。[18]
- 掘金终端 Python SDK 支持 3.6.5 以上、3.7–3.13。[20]
- gmtrade PyPI 最新 3.0.6（2023-10-16）；wheels：cp36–cp310，Windows（win32/win_amd64）与 manylinux1_x86_64；要求 Python >=3.6,<4。[19]
- 实盘申请：掘金与东方财富、东兴、万和、英大、华源、信达、申港、华鑫、东北、广发、五矿、华林、华龙、华创、天风、招商、国盛等券商合作；实盘需在终端"服务升级"提交申请、由券商提供版本支持。[21]

## Analysis
- 对 dragon-quant 而言，掘金仿真是最低门槛的"外部模拟账户"：免费、无需券商开户、沪深股票、API 可下单/查询/推送，且仿真不依赖 Windows 终端 → 可放在 Linux x86_64 Docker（Python 3.10）里当 sidecar，从 macOS 主进程经本地 HTTP 调用。
- 主要风险：gmtrade SDK 停在 2023-10，只有 cp310 及以下 wheel（项目主 venv 是 3.14，必须隔离）；免费版仿真政策可能变化；仿真撮合 ≠ 实盘。
- 若后续要走实盘，掘金实盘依赖合作券商 + 掘金终端，和 QMT 路线不通用；因此更适合"先行验证闭环"而非最终实盘路径。

## Support snippets / paraphrases for top claims
- Claim: 免费版支持仿真
  Source: [15]
  Support: "免费版无需费用，可满足用户基本的量化投研需求，比如获取数据、策略编写、回测与仿真"
- Claim: 仿真不需要终端；实盘才需要
  Source: [16]
  Support: "gmtrade SDK 是交易接口…只能进行仿真和实盘交易…仿真不需要接入掘金终端，直接可以线上仿真，实盘必现接入掘金终端"
- Claim: 股票仿真覆盖沪深两市股票/基金
  Source: [18]
- Claim: gmtrade 3.0.6 仅到 cp310
  Source: [19]
  Support: release files 列出 cp36/cp37/cp38/cp39/cp310 的 win 与 manylinux wheel，日期 Oct 16, 2023

## Conflicts / unresolved issues
- 掘金原始"仿真"站（sim.myquant.cn）文档较旧（示例来自 2023 年），与当前 myquant 文档（2026 更新）并存；需实测当前账户/Token 流程是否一致。
- 免费版"回测与仿真"是否包含 API 仿真额度/限制未在文档中写明。

## Gaps
- 未注册账号实测 gmtrade 在 Python 3.10 Linux 上连接 `api.myquant.cn:9000` 的现状。
- 未确认仿真账户的股票交易费用默认值、T+1、涨跌停拒单等细节；需实测。
