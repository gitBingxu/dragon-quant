# 策略级账户默认参数 `account_defaults`（2027-01-01）

范围：用户策略 `strategy.json` 可选顶层 `account_defaults` 与共享账户配置解析；契约文档同步于 [workspace](../agent/workspace.md)、[trading](../agent/trading.md) 与 SDK [README](../../dragon_quant/strategy_sdk/resources/README.md)。本文是已审批方案，代码与测试由实现包落地。

## 目标与 KR

- **KR1 声明与严格校验**：`strategy.json` 顶层可选 `account_defaults` 对象，首期只允许 `max_daily_buys` 为严格正整数（拒绝 bool/float/null/字符串/0/负数/未知键）；缺失或 `{}` 兼容默认 `1`。校验由 `load_user_descriptor` 只读 JSON 完成（不导入用户 Python），错误进入 descriptor `errors`，使 `workspace check` / `strategy list` / `resolve_selection` 显式失败。
- **KR2 单一解析与优先级**：新增纯函数 `workspace/account_defaults.py::resolve_account_params`；用户策略 `account_defaults < 显式 --config / API strategy_params`，显式非法值仍由 `StrategyConfig.from_dict` 报错；普通 `parameters`、workspace `selected_parameters`、Web `strategy_parameters` 与账户配置隔离；内建策略保持原 `selection.parameters < 显式` 分支不变。
- **KR3 入口一致与作用范围**：`review-account`（CLI/Web 新任务）、`buy` / `sell` 共享配置（含 `--live`）与 `sim-trade` 新实例统一调用共享 resolver；只影响新任务，历史 run / 增量续算 / 运行中会话不热切换（`sim-trade` 需停止旧实例后重新 `start`/`run`）；不改内建策略、Web 前端、快照 schema、数据库 schema 或同日风控算法。
- **KR4 兼容与文档**：无 `account_defaults` 的旧策略/旧快照/旧 selection 形状与旧 identity 哈希保持兼容；`strategy.json` 哈希变化自动产生新 `snapshot_id`；同步根 README 入口与 workspace/trading/SDK 文档。

## 选择与动机

- **策略级绑定账户默认，而非普通策略参数自动映射**：`account_defaults` 虽与 `parameters` 同处 `strategy.json`，语义属于账户风控配置；把 `parameters` 自动映射进 `StrategyConfig` 会把策略实例参数与账户规则耦合、放大误配置面。显式单列字段便于严格校验、显式优先与审计。
- **共享纯函数 resolver 作为唯一真值**：避免 `review_account/service`、`live_trade`、`sim_trade` 各自复制合并逻辑；不引入新依赖、新表、UI 或策略 ID 硬编码。
- **只在新任务解析并随 selection/identity 冻结**：历史与增量按基准 `strategy_params_json` / `strategy_ref` 复现，运行中不热切换，避免规则突变与结果不可复现。

```mermaid
flowchart TD
    SJ["strategy.json<br/>可选 account_defaults"] --> CAT["load_user_descriptor<br/>只读 JSON 严格校验"]
    CAT --> DESC["StrategyDescriptor.account_defaults<br/>缺省 {}"]
    DESC --> SEL["StrategySelection<br/>parameters 不含账户默认"]
    SJ --> SNAP["快照文件哈希<br/>新 snapshot_id / 旧快照兼容"]
    EXPL["显式账户参数<br/>CLI --config / API strategy_params"] --> RES["resolve_account_params"]
    SEL --> RES
    RES -->|"builtin: selection.parameters < 显式"| CFG["StrategyConfig 生效配置<br/>落库 strategy_params_json"]
    RES -->|"user: account_defaults < 显式<br/>不合并普通参数"| CFG
    CFG --> ENG["review-account / buy·sell 共享配置<br/>live plan / sim-trade 新实例"]
```

## 范围与不变量

- 生效值进入已有 `review_account_runs.strategy_params_json` 与 `StrategyConfig`；`account_defaults` 不进入 `strategy_ref.params` / `params_hash` / `manifest.params`，也不传给 `create_strategy(params)`。
- 保留 `max_positions`、现金/手数、`sold_today`、在途/待成交买单、同 code 去重等既有约束；`max_daily_buys` 是次数上限，不保证成交笔数或收益。
- 回测按已成交买入递增 `buys_today`；`sim-trade` 按占用额度的买入委托（含在途与部分成交）按委托 ID 去重，零成交撤单/过期释放、重启不重置；`buy` / `sell` 逐候选信号回放本身不执行次数限制。
- `account_defaults` 变化改变 `strategy.json` 文件哈希，产生新 `snapshot_id` 与身份；旧快照、旧 run 与旧 `sim-trade` 记录保持可读兼容。

## 风险与回退

| 风险 | 缓解 / 回退 |
|---|---|
| 原先被静默忽略的未知键/拼写错误现在显式失败 | 有意收紧；错误列出未知键与首期支持字段；上线前对目标 workspace 跑 `workspace check`；删除/修正字段即可恢复 |
| 显式配置与策略默认双值误解 | 文档与测试锁定「显式 > account_defaults > 默认 1」，run 落库完整生效配置；显式非法值不降级 |
| 普通策略 `parameters` 同名 `max_daily_buys` 被误当账户配置 | resolver 对用户策略只读 descriptor `account_defaults`；测试断言 selection 参数不进入账户配置 |
| 修改默认后误以为运行中生效 / 同日重启重置 | 明确不热切换，须停止旧实例重新 `start`/`run`；`sim-trade` 同日按既有账本委托重算 |
| 旧快照/旧身份哈希漂移 | 缺省 `{}` 且仅非空时序列化；旧选择输出与原算法一致，补旧形状回归测试 |
| 回退 | 无表结构/迁移/新依赖；移除字段解析、resolver 调用与 identity 改动即可恢复旧行为；用户移除 `strategy.json` 字段即回默认 `1` |

## 待验证项（实现包必补）

- schema/校验：缺省、`{}`、正整数、bool/float/null/字符串/0/负数/未知键/非对象均符合契约，`workspace check` / `strategy list` / `resolve_selection` 显式失败且不导入用户代码。
- 优先级与隔离：用户默认 `2`、显式 `1` 覆盖、显式非法仍报错、`parameters` / `selected_parameters` / `strategy_parameters` 不映射、内建行为不变、无 workspace 默认 `1`。
- 入口与持久化：`run_review_account`（CLI/Web 新任务）、`build_live_config`、`_make_config`、`run_live_plan`、`run_sim_trade` 结果一致；run 落库完整配置；普通 Web 表单不发送 `strategy_params` 或默认 `1`。
- 冻结/历史/热切换：默认变化产生新快照；旧快照缺字段兼容；旧 run `max=1` 增量保持 `1`；`sim-trade` identity 对象/dict 归一与旧哈希兼容；默认变化触发重复 `start` 拒绝与 worker `selection_changed`；`check` 只读、恢复不重载配置、重启不重置同日额度。

> 本文档节点只同步文档与契约，未运行项目测试；实现包需补齐上述真实测试证据后再验收。
