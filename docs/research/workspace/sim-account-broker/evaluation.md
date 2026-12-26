# Evaluation — sim-account-broker

> 输出：Full report（选型调研）｜Stakes：Medium｜自评 + 质量门禁检查

## 评分

| 维度 | 分数 | 说明 |
|---|---:|---|
| Evidence & grounding | 7.5 | 核心 API/能力均有官方文档；券商门槛、迅投投研模拟账号等依赖社区帖与营销页，已标注并列为未决问题 |
| Synthesis quality | 8.5 | 把"模拟盘存在"与"外部可编程接入 + 全市场 A 股 + 项目环境"三条件拆开，结论可执行 |
| Coverage & limitations | 8.5 | 覆盖 QMT/掘金/SuperMind/PTrade/聚宽/米筐/富途/老虎/easytrader；局限与未核项单列 |
| Coherence & usability | 8.5 | 结论先行 + 对比表 + 两方案展开 + 接入 Mermaid + 落地顺序 |
| Calibration & insight | 8.0 | 明确未实测；给出非显然洞察（瓶颈不在模拟盘本身） |

## 质量门禁

- 路由正确性：用户请求为"调研"，适用 deep-research；输出为中文 Full report + 工作区归档。✅
- 过程完整性：plan → 4 条线程 notes → registry → draft → evaluation → run-summary。✅
- 引用完整性：正文引用编号 1–38 均在参考文献中可解析（36 已在正文使用；无悬空引用）。✅
- 诚实性：未把社区/营销内容写成官方规则；聚宽/米筐二手来源已标注；未实测已声明。✅
- 安全边界：未进行任何开户、登录、下单、凭证获取；仅文档与网页读取。✅

## 已知缺陷 / 可改进

1. 未能核实"券商 QMT 模拟账号 + miniQMT 极简模式 + xtquant"的官方条款（只找到社区/营销口径）；建议下一步用 1 家券商实测。
2. 未实测 `gmtrade` 在 Python 3.10/Linux 下的最新可用性（PyPI 3.0.6 为 2023 年）。
3. 深交所/北交所程序化交易报告规则未展开。
4. 未覆盖中泰 XTP 仿真、IBKR paper 等边缘方案。
