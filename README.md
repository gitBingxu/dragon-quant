<p align="center">
  <img src="https://raw.githubusercontent.com/gitBingxu/dragon-quant/main/assets/icon.png" width="120" alt="dragon-quant icon">
</p>

<h1 align="center">dragon-quant 缅A龙头识别工具</h1>

<p align="center">
  <a href="https://pypi.org/project/dragon-quant/"><img src="https://img.shields.io/pypi/v/dragon-quant" alt="PyPI version"></a>
  <a href="https://pypi.org/project/dragon-quant/"><img src="https://img.shields.io/badge/python-%3E%3D3.10-blue" alt="Python >= 3.10"></a>
  <a href="https://github.com/gitBingxu/dragon-quant/blob/main/LICENSE"><img src="https://img.shields.io/pypi/l/dragon-quant" alt="License"></a>
  <a href="https://pypi.org/project/dragon-quant/"><img src="https://img.shields.io/pypi/dm/dragon-quant" alt="Downloads"></a>
  <a href="https://github.com/gitBingxu/dragon-quant"><img src="https://img.shields.io/github/stars/gitBingxu/dragon-quant" alt="GitHub stars"></a>
  <img src="https://img.shields.io/badge/stable-scan%20%7C%20review-brightgreen" alt="Stability: scan and review">
</p>

从当日涨停榜出发，用五维量化评分识别 A 股**真龙**，把盘后复盘、次日竞价与盘前预案、模拟交易和回测验证串成完整交易日工作流，并原生支持 AI Agent。

![Dashboard 漫游](assets/dashboard-tour.gif)

*Dashboard 实际界面演示（示例数据）*

## 一、快速开始

要求 **Python ≥ 3.10**，推荐用 `pipx` 安装（Dashboard 需要 `[web]` 可选依赖）：

```bash
pipx install 'dragon-quant[web]'    # 一次装好命令行与面板依赖
# 或：pip install 'dragon-quant[web]'
```

```bash
dragon-quant scan --top 5     # 收盘后识别当日真龙
dragon-quant dashboard        # 本地可视化面板 http://localhost:8765
dragon-quant prep             # 盘后复盘：主线、情绪温度、候选池
dragon-quant auction          # 次日 09:25 后的集合竞价强度
```

多数分析依赖本地已有历史数据：新环境可先跑出 `scan` / `prep` 记录，再用 `dashboard` 或回测查看。所有命令细节以 `dragon-quant -h` 为准。

## 二、在 Agent 上使用（强烈推荐）

装上「交易日助手」Agent Skill 后，可以直接用自然语言让 Claude Code、Codex 等 Agent 按交易日流程执行扫描、复盘、竞价、回测和策略研究：

```bash
npx dragon-quant-skills install
npx dragon-quant-skills doctor      # 可选：检查安装状态
```

在对话里一句话一个场景：

- 「今天有什么真龙？」→ 五维扫榜，汇报榜单、评分与否决原因
- 「帮我复盘今天并准备明日预案」→ `prep` / `auction` / `premarket` 串起次日计划
- 「回测这批龙头或跑 5 月账户回测」→ `review` / `review-account`
- 「写个自己的因子或策略并回测」→ `workspace` + 策略校验 + 账户回测
- 「配置/开启/停止仿真自动交易」→ `sim-trade`（仅限掘金仿真账户）

安全边界：遵守关键时点（如 `scan` 需收盘后运行），写操作必须先经你确认，不提供投资建议。详见 [Skill 说明](skills/dragon-quant/SKILL.md)、[workspace 指南](skills/dragon-quant/references/workspace.md) 与 [安全边界](skills/dragon-quant/references/safety.md)。

## 三、Web 面板

`dragon-quant dashboard` 启动本地面板：

- **选股策略**：查看最终入榜龙头的严格/宽松统计、1/3/5 日筛选诊断、周/月趋势与明细。
- **操盘策略**：查看批次策略的累计收益、上证基准、回撤与月度收益，下钻盈亏诊断和交易明细。
- **单票走势**：在交易明细里点击「展示买卖点」，日K叠加生命周期买卖点，下方联动该交易日的分时走势，并可切换日期查看成交明细。
- **其他研究工具**：策略配置、买卖点假想回放、复盘/竞价日历、扫描记录、因子检索等。

## 四、方案设计

### 4.1 五维「识别真龙」（scan）

**龙头不是预判出来的，而是根据盘面证据识别出来的。** 收盘后扫描涨停候选股，按五个维度评分：

| 维度 | 权重 | 回答的问题 |
|------|------|-----------|
| 带动性 | 30% | 板块上涨是否由它带动 |
| 领涨性 | 25% | 它是不是板块内最强 |
| 抗跌性 | 15% | 板块回调时它是否跌得少 |
| 流动性 | 20% | 大资金能否进出 |
| 资金承接 | 10% | 谁承接了对手盘出逃的资金 |

聚合采用**门槛 + 加权两段式**：四大核心维度任一低于门槛即一票否决；资金承接不否决、仅加权贡献，避免单一高分掩盖明显短板。细则见 [评分器规范](archived_md/score/评分器Refactor.md)，流程见 [scan 模块文档](docs/agent/scan.md)。

![scan 扫描输出示例](assets/scan.png)

### 4.2 盘后复盘与竞价强度（prep / auction / premarket）

`prep` 在收盘后复盘市场：识别主线板块、量化情绪温度、生成候选池与次日计划快照；`auction` 在次日 09:25 后采集近期真龙的集合竞价盘口，给出强度分级与方向判断；`premarket` 把两者拼成只读盘前上下文，完成从「前一日计划」到「次日竞价确认」的衔接。详见 [prep-auction](docs/agent/prep-auction.md) 与 [premarket](docs/agent/premarket.md)。

### 4.3 交易策略与 BS 假想回放（buy / sell / bs-eval）

策略层定义了四类买点与十条卖出规则。`buy` / `sell` 在盘中给出并记录交易信号；`bs-eval` 把同一套规则放到历史真龙上回放，用历史数据验证买卖信号的效果。规则以 [STRATEGY.md](dragon_quant/review_account/strategy/STRATEGY.md) 为准，回放口径见 [bs_eval 模块文档](docs/agent/bs_eval.md)。

### 4.4 自动模拟交易（sim-trade）

把回测过的策略带进真实行情环境：系统在交易时段自动盯盘、按规则执行，并把成交记录到模拟账户，可随时监控订单与运行状态。目前接入**掘金仿真账户**，使用软件资金模拟，不涉及真实资金。部署与排错见 [sim-trade sidecar 部署指南](docs/guides/sim-trade-setup.md)，完整命令与边界见 [trading 模块文档 · 自动模拟交易](docs/agent/trading.md#自动模拟交易sim-trade--掘金仿真-gm-sdk)。

### 4.5 自定义策略与 Workspace

用户可以用 Python 编写自己的策略与因子，在同一框架内完成回测与自动模拟交易，并保留策略版本以便复现。策略可在 `strategy.json` 声明可选 `account_defaults`（首期仅 `max_daily_buys` 正整数，显式配置优先且仅影响新任务），契约见 [workspace 模块文档](docs/agent/workspace.md) 与 [Strategy SDK 指南](dragon_quant/strategy_sdk/resources/README.md)。完整流程与最小示例见 [Workspace 指南](skills/dragon-quant/references/workspace.md)。

### 4.6 龙头与账户回测（review / review-account）

- **`review`：龙头选股回测。** 比较历史真龙入榜后的后续表现：宽松口径按入榜后首个非一字日的最低价，严格口径按次日开盘价，便于对照理想买点与固定入场基准。规则与指标见 [review 模块文档](docs/agent/review.md)。
- **`review-account`：账户级回测。** 把历史候选股按策略放入模拟账户，考察资金曲线、回撤、胜率与逐笔交易。账户与费用口径见 [trading 模块文档 · 账户级模拟交易](docs/agent/trading.md#账户级模拟交易)。

  **可选原生加速（默认自动启用，缺失自动 fallback）**：从源码安装时 `pyproject.toml` 声明可选的 `dragon_quant.infra.native.replay._accel` C 扩展（源码 `dragon_quant/infra/native/replay/_accel.c`，编译旗标由 build-only 的 `infra/native/_build.NativeBuildExt` 提供；仅标准 CPython C API，Python ≥3.10，无新增运行时依赖）。无编译器或构建失败时安装仍成功并自动使用纯 Python 实现；`DQ_DISABLE_NATIVE=1` 强制纯 Python，`DQ_NATIVE_REQUIRED=1` 要求原生不可用或输入被原生拒绝时显式失败。原生可用时 `review-account` 全量/增量回测自动启用加速（历史回放目标：半年完整缓存回测 <60 秒）；其他实时/连续路径保持既有 v1 worker 语义。平台说明：构建脚本已配置 macOS/Linux 与 Windows 编译旗标，但当前仅在本机 macOS arm64 / CPython 3.14 实测过原生构建，不宣称其他平台已验证；含原生扩展的 wheel 带平台/ABI 标签。发布流水线会对 staging 的 native artifact 做门禁：平台/ABI tagged wheel 须含当前主机真实编译扩展与 facade，sdist 须含 C 源/构建钩子/pyproject，并在隔离解压 wheel 中严格导入验证；缺失或不匹配会阻止发布（普通源码安装仍保留 optional fallback；历史无 native staging 保持兼容；本机 wheel 仅适用当前平台/ABI）。

### 4.7 数据与存储

行情来自免费公开源，无需 Cookie；数据默认以本地 SQLite 持久化，并支持云端双向同步与恢复。架构见 [architecture](docs/agent/architecture.md)，同步与运维见 [assets](docs/agent/assets.md)。

## 五、每日自动化

盘后 `scan` → `prep`，次日盘前 `auction` → `premarket` 是跨时点的依赖链，适合用 cron/launchd 定时运行（时间窗与模板见 [schedule.md](skills/dragon-quant/references/schedule.md)）。用 Claude Code / Codex 的用户在会话里说「每天自动跑」，Agent 会按 Skill 生成配置；资金操作（`buy`/`sell`）不做无人值守。

## 六、发布流程（维护者）

维护者使用统一入口 `scripts/publish.sh` 发布 PyPI / npm / Skill（支持 `--dry-run` 与 `--resume`）；完整发布流程、凭据与恢复契约见 [development](docs/agent/development.md) 与 [统一发布方案](archived_md/release/2026-11-14-unified-release.md)。

## 目录结构（维护者）

```text
dragon_quant/
├── commands/        # CLI 命令入口
├── scan/            # 龙头扫描、五维评分与结果持久化
├── review/          # 龙头回测
├── review_account/  # 盘后复盘、集合竞价、模拟账户与交易策略
├── bs_eval/         # BS 策略假想回放（bs-eval / bs_* 表 / /api/bs）
├── vpa/             # 量价分析
├── infra/           # 行情数据源、SQLite、缓存、因子、资产同步与原生能力（native/<capability>/）
└── tests/           # 单元、集成与离线 E2E 测试
web_ui/              # 可视化面板（FastAPI + React，dist 入库）
assets/              # 图标与 README 截图 / GIF
docs/                # 模块与开发文档
archived_md/         # 已落地的调研与技术方案
```

## 免责声明

本工具仅供学习交流，不提供任何个股买卖建议。评分、回测与模拟交易的所有输出均为技术研究结果，不构成投资建议；据此操作产生的盈亏由使用者自行承担。

## 欢迎共建

欢迎通过 Issues 分享使用反馈、讨论策略与提出改进，也欢迎提交 PR 参与共建。

## License

[MIT](LICENSE)

---
