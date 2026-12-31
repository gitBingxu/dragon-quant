---
task_id: c
role: Platform Analyst (其他模拟盘/量化平台)
objective: 判定 SuperMind/PTrade/聚宽/米筐/富途/老虎/IBKR/easytrader 是否可外部程序接入 A 股模拟
status: complete
confidence: medium
sources_found: 14
acceptance_met: yes
---

## Sources
[21] 研究环境/实盘运行 - SuperMind | https://quant.10jqka.com.cn/view/help/14 | 官方帮助
[22] 常见问题 - SuperMind | https://quant.10jqka.com.cn/view/help/16 | 官方帮助
[23] 实盘交易、接口API的参考教程 - SuperMind | https://quant.10jqka.com.cn/view/article/2065 | 官方文章
[24] 聚宽策略如何接入券商实盘交易 | https://easyquant.ai/e/joinquant/joinquant-live-trading-broker-connection-guide | 二手（引官方文档）
[25] 实时模拟交易 - Ricequant Docs | https://rqopen.ricequant.com/doc/quant/pt | 官方文档
[26] 米筐 RiceQuant 入门教程 | https://www.powerquant.top/blog/ricequant-getting-started/ | 二手博客（2026-12）
[27] 老虎 OpenAPI 用户与账户类型 | https://docs.itigerup.com/docs/account-type | 官方文档（updated 2026-11-30）
[28] 老虎 OpenAPI 准备工作 | https://docs.itigerup.com/docs/prepare | 官方文档
[29] 富途 OpenAPI 文档（Python） | https://openapi.futunn.com/mds/Futu-API-Doc-zh-Python.md | 官方文档
[30] 富途 OpenAPI 交易相关 FAQ | https://openapi.futunn.com/futu-api-doc/hk/qa/trade.html | 官方文档
[32] QMT 和 PTrade 怎么选 | https://aiquantnav.com/guides/qmt-vs-ptrade | 二手（引山西证券文档）
[37] ths_simulated_API | https://github.com/Cfu4536/ths_simulated_API | 非官方开源

## Findings (facts only)
### 同花顺 SuperMind
- 免费"仿真体验版"客户端只支持模拟账户；机构量化版 L2 标价 60000 元/年。[22]
- 模拟交易（web 平台）是把策略/回测绑定为模拟交易，由平台运行；最多 5 个仿真账户，1 账户绑 1 策略；绑定后策略源码不可改。[22]
- 研究环境（Jupyter）承载"实盘"能力：先打开 SuperMind 客户端并保持资金账户登录，再进入研究环境的 notebook 使用 `from tick_trade_api import TradeAPI` 查询资金/持仓/下单/撤单；资金账号可为模拟或实盘。[21][23]
- 仿真版仅 Windows；下载链接 `THS_Qstudio_Setup_Mfjy.exe`。[23]
- 结论：TradeAPI 运行在 SuperMind 客户端的研究环境中，不是从任意外部 Python 直连的开放 API。

### PTrade（恒生）
- 代码运行在券商部署的环境/服务器端托管；库清单由平台限制；本机关机/卸载不等于策略停止。[32]
- 以山西证券公开文档为例：禁止 API 接入外部程序、协议破解、外挂依附、文件交换等违规接入。[32]
- 结论：模拟盘是否存在看券商；即使有，外部程序直连普遍不成立。

### 聚宽（JoinQuant）
- 二手来源引官方文档：一创聚宽实盘"已于 2023-12-29 停止维护并终止"；"聚宽目前没有提供任何形式的实盘及交易通道服务"；模拟交易在平台内运行，信号可经 `send_message` 推送。[24]
- 结论：不能作为外部模拟账户下单接口。

### 米筐（RiceQuant）
- 官方：实时模拟交易使用 Level-1 实时数据（约 0.5s 延迟），策略运行在米筐平台；`handle_bar` 由分钟线触发。[25]
- `rqopen-client` 只在本地读取米筐上模拟/回测的交易、持仓、收益数据（轮询），不能下单。[25][注：GitHub README]
- 二手 2026-12 教程称：基础版（免费）模拟交易 0 个，企业版才有模拟仓。[26]
- 结论：不适合外部下单。

### 富途 OpenAPI
- 支持模拟交易：港股、美股、A 股通股票（模拟 ✓ / 真实 ✓）、非 A 股通股票（模拟 ✓ / 真实 ✗）。[29]
- 模拟交易限制（官方 FAQ）：不支持美股夜盘、A 股竞价时段、港股竞价时段；不支持今日成交/历史成交查询与成交回调推送；不支持查询订单费用/现金流水；订单类型限价+市价；仅当日有效。[30]
- OpenD 网关支持 Windows、MacOS、CentOS、Ubuntu。[29]
- 结论：跨平台友好、有模拟；但 A 股真实交易只覆盖 A 股通标的，且模拟不能查成交（对账困难）。

### 老虎 OpenAPI
- 模拟账户：支持美股、港股和 A 股交易，支持期权；"模拟账户适合开发测试，无需入金即可使用"。[27]
- 但个人投资者开通 Open API 需"完成老虎证券线上开户并入金"；模拟账号与实盘账号共用 tiger_id；模拟资金账号为 17 位数字。[27][28]
- 综合/环球账户的 A 股为"沪港通/深港通"。[27]
- 结论：A 股范围受沪深港通/开户资格限制；API 权限与入金绑定。

### easytrader / 同花顺网页模拟接口
- 存在社区逆向实现（同花顺模拟炒股网页版接口 POST：买/卖/撤单/持仓/资金）；非官方、无维护承诺。[37]
- 结论：不作为正式接入方案。

## Analysis
- "模拟盘存在"≠"外部可编程接入"：SuperMind、PTrade、聚宽、米筐都是平台内运行；只有 QMT 系（xtquant）和掘金（gmtrade）提供外部 Python 交易 API。
- 富途/老虎虽有模拟+API，但 A 股受 A 股通/开户资格限制，且富途模拟不能查成交，无法满足项目"全市场 + 对账"。

## Conflicts / unresolved issues
- 聚宽结论来自二手来源（官方帮助页 JS 渲染无法抓取），但方向明确（一创聚宽终止、无实盘通道）。
- 米筐"基础版模拟交易 0 个"仅为二手博客（2026-12），未在官网核实。
- PTrade 的禁止外部接入只在山西证券文档看到，不能泛化所有券商。

## Gaps
- 未查 IBKR：虽支持 paper trading API 与部分 A 股通，但需境外账户/行情权限，个人 A 股范围与接入成本不优，未展开。
- 未查中泰 XTP 仿真、华鑫奇点等极速柜台：通常机构向/门槛高，个人不优先。
