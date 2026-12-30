# Astra 盈利研究交接与下一轮计划

更新于 2026-12-29（含 round 2 当前状态指针） · 项目 `dragon-quant` · 分支 `feat/simu-account` · 研究代码基线 `efba370`

## 当前状态（2026-12-29 更新，先读）

> 本文件保留初始交接原文；P0–P2 已按接续任务全部实际执行，详细报告与证据见同目录 [2026-12-29-astra-account-path-followup.md](2026-12-29-astra-account-path-followup.md) 及 `/private/tmp/astra-account-path-20261229/`。**未修改正式策略、默认选择、策略快照，未启动交易/定时任务。** 正式策略仍是 `user:astra_with_data` 的 **A**。
>
> - **P0–P2 结论**：P0 路径复现/归因、P1 小额持仓/卖出后再入场、P2 同刻多标的资金分配均已实际完成；**P1 所有变体和 P2 所有组合扣费收益均低于 A**，保留 A。`daily2` 复现 151.11% 但不优于 A；`pair7030/50` 等更差；共 **44 个 cache-only 运行**（第一轮 34 行审计 + P2 10 个 JSON），全部 `mode=only`、0 TDX、0 unknown gap、0 daily fallback。
> - **冻结 A/H+/S 观察**：截至 followup 观察台账（2026-12-29）新增样本 = **0**；H+/S 继续冻结未部署；`webui-20261229-preclose` 的 12/24、25、28 均 `no_eligible`、0 笔。该前瞻观察仍是唯一真正未完成工作，需等新的完整交易日数据后按 §5 继续记录；不得把 A 回放或正式 #22 当作新 OOS。
> - **正式修复与 #22 Web 实际运行**：已授权完成正式测试夹具清理（`assets.db` id65、`dragon.db` 3 行 `acct-ready-send-reval`；备份在 `repair-backups/2026-12-29-210859-astra-fixture-cache-repair`），2026-09-07 候选恢复为 12 只真实股票且无 600001；1,040 个普通日K intraday partial 文件已归档隔离（未删除）；其余五个命名缓存与旧快照保留。正式 `webui-20261229-postclose`（cache_id `8ed13097a6cd4058addced9d2c524559`，anchor `2026-12-29`）仅正常 cache-aside 增长，旧 704,785 行未改，1,271,735 行重校验 0 问题。实际 **#22**（`Astra_with_data`, 2026-06-22~12-29, 100000, checked cache）`final_equity=256960.462872`、`total_return=156.960462872%`、`max_drawdown=-17.3164%`、`trade_count=104`，`input_digest=b910569ff8a3b33bb4433b199ae53fe2a381af4114f1cd09d81c5b6e7e30f727`；命中 `daily_hits=1073/daily_misses=289/tdx_daily_calls=289`、`intraday_hits=1028/intraday_misses=289/tdx_intraday_calls=289`。与隔离回放同结果（隔离 digest `27bd00b67b921202a3aa72c49ceca7879f105c6c8fb717edb59f2b7ac9e2eaf6`；新填充 1,005 行为 TDX 主机敏感差异，结果指标一致）。**不是独立 OOS。**
> - **冻结研究边界**：6/22–12/23 冻结研究仍用 `run19-depth12000-20261227-131230`（cache_id `c5a93f298d394eadbc07f8979327a312`，anchor `2026-12-25`，digest `ed97555e106c1dd205c39391744a175b58aa012eee8a2d9e70625aa230092076`）；实际 #22 是 6/22–12/29 扩展区间同结果。三台 TDX MAC 主机审计存在 2,512 个 host-sensitive 唯一历史键分歧；不把结构校验/单主机或缓存命中宣称为独立来源验证。
> - **证据索引（不在此重复运维细节）**：运行目录 `/Users/bing/.local/state/codex-executor-bridge/runs/cb-20261229T114824Z-ae17d525/` 下 `apply/APPLY_REPORT.md`、`apply/round2_delta.md`、`apply/round2_validation.txt`、`apply/round2_self_review.json`、`apply/repair_manifest.json`、`apply/post_repair_candidates.json`、`apply/kr4_prod_summary.json`、`apply/prod_cache_validation.json`、`apply/production_change_audit.json`；先前审计 `artifacts/summary.json`、`AUDIT_REPORT.md`、`kr2_multihost_verification.json`。round2 仅改代码兼容（`MarketData.calendar` 保留 `self.daily` 扩展缝）并简化测试夹具守卫；未重启现有 Dashboard（磁盘代码需新进程生效）。
>
> **下一窗口可直接使用的任务（不要重跑 P0–P2 已否决变体）**：先读本交接与 followup；保留正式 A，H+/S 冻结。等待/使用新的完整交易日缓存后，按 §5「并行观察」在隔离只读副本记录冻结 A/H+/S 的前瞻样本（当前新增样本=0；不得使用不完整日或把 #22 当新 OOS）；只有用户明确要求时才预注册和验证新假设。不要修改正式策略/选择/快照、不要自动补行情、不要启动交易；任何生产写入需单独授权。复跑前按 §4 的 cache-only 隔离指引先把 DB/缓存/workspace 复制到临时 `DQ_DATA_DIR`，不得把 `DQ_DATA_DIR` 指向正式根。

## 新窗口先读这里

（以下为初始交接原文，保留供规则与口径参考；其中“复现 A / 从 §5 P0 继续”已在 followup 完成，当前状态与下一步以顶部“当前状态”和 §4.1 为准。）

**目标是提高 `user:astra_with_data` 的扣费收益，同时控制回撤。保留已经实施的 A，优先研究账户交易机制。** H+ 是收益最高、值得跟踪的候选，S 是更简单的对照。二者只在隔离研究进程中运行过。用户明确要求优先复用已有基建，并且用缓存回测，避免 TDX 限流。

下一步先复现 A，再检查小额持仓和当日卖出后禁止买入这两条规则怎样改变下一笔交易。已有结果说明，跳过亏损股可能让账户接着买入一笔更大的亏损股。每次报告都要拆出原持仓、替代成交和后续股数变化。

**可以直接发给新窗口的任务**

> 请读完这份交接，再以正式 `user:astra_with_data` 方案 A 为基准，从第 5 节 P0 继续。先做隔离、仅缓存的账户实验，核对 6 月 25 日、7 月 24 日、8 月 18 日和 12 月 9 日的交易路径。优先检验小额持仓与卖出后开仓限制，再研究多标的资金分配。H+ 与 S 保持冻结，留作同期对照。不要自动补行情、覆盖正式策略、切换默认策略或启动交易。

## 1. 版本、状态和可复现基准

原始记录是 **#21「测试新的（5分钟行情补齐复跑）」**，策略 ID 为 `user:astra_with_data`。同一个 ID 先后有多个版本。以下均为 2026-06-22 至 2026-12-23，10 万元，127 个交易日，累计收益未年化，最大回撤按每日收盘净值计算。

| 对象 | 快照或状态 | 收益 | 最大回撤 | 平仓 | 胜率 |
|---|---|---:|---:|---:|---:|
| #21 原记录 | `2475e32c1c76cb01` | 86.11% | -22.80% | 51 | 43.14% |
| A 实施前的版本 | `da663da9a378c833` | 124.66% | -17.32% | 51 | 45.10% |
| **A，当前正式策略** | 同源码校验副本 `afe3cc8e1ae03a83` | **156.96%** | **-17.32%** | 51 | 45.10% |
| H+ | 仅实验 | 211.59% | -17.32% | 51 | 50.98% |
| S | 仅实验 | 189.15% | -17.32% | 53 | 49.06% |

- **实际 #22 Web 运行与冻结研究的区别**：上表与 §2 是冻结的 2026-06-22~2026-12-23 研究（`run19-depth12000-20261227-131230`，cache_id `c5a93f298d394eadbc07f8979327a312`，anchor 2026-12-25，digest `ed97555e106c1dd205c39391744a175b58aa012eee8a2d9e70625aa230092076`）；实际正式 Web #22 是 2026-06-22~2026-12-29、10 万元、`user:astra_with_data`、启用 `webui-20261229-postclose`（cache_id `8ed13097a6cd4058addced9d2c524559`，anchor 2026-12-29，digest `b910569ff8a3b33bb4433b199ae53fe2a381af4114f1cd09d81c5b6e7e30f727`）的 131 快照运行，期末 256960.462872、收益 156.960462872%、最大回撤 -17.3164%、trade_count 104，与冻结 A 结果一致；隔离回放 digest `27bd00b67b921202a3aa72c49ceca7879f105c6c8fb717edb59f2b7ac9e2eaf6`，因 1,005 条新填充 TDX 主机敏感 bar 不同而 digest 不同，指标相同。两者都不是独立 OOS；正式修复/缓存审计详见 `apply/APPLY_REPORT.md`、`apply/kr4_prod_summary.json`、`apply/prod_cache_validation.json`。
- A 相对实施前增加 **32.30 个百分点**。#21 到实施前的差异已经包含卖出阈值等改动，不能全部归给 A。早期报告中“当前策略”指当时版本。
- 正式策略目录在仓库外，位于 `/Users/bing/dragon/strategies/astra_with_data/`。已修改 `strategy.py`、`strategy.json` 和 `test_astra_with_data.py`。校验通过，已有用例更新了预期，未运行单元测试套件。未启动模拟或真实交易。工作区保存的默认选择仍是 `builtin:bs_optimized`，调用时必须显式选策略。旧记录增量续算沿用旧快照，新策略比较要新建全量回测。
- 正式文件 SHA-256 在交接时与 A 的校验副本一致。若后续有变化，先确认是否需要增加新基准。不要手动修改 `snapshots/`。
  - `strategy.py` → `5bf358f38bcfea533af70270747f4ccc9afdac352caee4f2254be176e8512bed`
  - `strategy.json` → `04c2ab2a58ecd193b22642adc7bd312b92a28feb2e6e0fb08b6f019028092891`

### A、H+、S 的精确定义

1. **A 已实施**。仅对 `buy_open_ma5_pullback` 复用 `price_risk_triggered`。开盘价相对前一交易日 MA5 偏离严格大于 1%，且前日涨跌幅严格大于 −5%，两项保留原有的 1e-12 个百分点误差边界与缺失值处理。原排名预算为 100%，有效排名大于 3 时为 50%。风险命中后取 `min(原排名预算 × 0.5, 25%)`，再与有效的复盘和竞价双证据上限取较小值。百分比作用于可用现金。25% 不能再打对折，已有更低限制要保留。其他买点和卖出规则沿用正式版本。
2. **H+ 仅实验**。在 A 的风险命中、当天未高开（开盘价按分比较不高于昨收）时，若开盘价严格高于此前 3 个完整交易日的 `成交额之和 / 成交量之和`，跳过该股票本次 MA5 买点。成交量单位为股，使用同口径不复权行情，排除当日数据。研究样本中开盘相对均价的方向用日线和 5 分钟线计算一致。H 是去掉“未高开”的前一版，收益 195.34%。未高开条件是在看过 H 结果后加入的。
3. **S 仅实验**。同样要求 A 的价格风险且当天未高开，若昨日成交量严格低于前天，则跳过该 MA5 买点。它和 F 的区别是 F 命中价格风险并缩量就限至 15%，没有未高开的要求。
4. H+、S 均允许原引擎在同一时点改选其他候选。只跳过这次信号，不封锁该股票后续所有入场机会。未验证缺数据时的新策略行为，建议缺失时保留 A 并记录原因。

## 2. 证据强度及主要风险

### 为什么还要保留 A

A 实施前后，104 条成交的日期、标的、方向、价格与原因一致。12 笔实际价格风险交易中，8 笔由原 50% 收紧到 25%，其中 7 亏 1 盈。8 笔直接少亏约 9,690 元，其他持仓因可用现金和整手变化多赚约 22,612 元。最大回撤出现在首笔实际调仓之前。A 校验副本完整复跑的期末权益为 **256,960.46 元**，与研究版 A 的 104 条成交、51 笔平仓、127 天权益比较字段均一致。

| 同条件空仓起跑或压力情景 | A | H+ | S |
|---|---:|---:|---:|
| 本金 5 万 | 160.43% | 216.01% | 191.90% |
| 本金 20 万 | 131.06% | 180.17% | 159.29% |
| 单边滑点加倍到 0.4% | 100.77% | 145.95% | 125.38% |
| 29 个复盘晚写日不开新仓 | 121.29% | 149.69% | 147.22% |
| 8 月 3 日起 | 148.43% | 166.77% | 146.53% |
| 9 月 1 日起 | 62.53% | 74.74% | 61.77% |
| 10 月 14 日起 | 12.46% | 21.01% | 12.97% |
| 7 月和 12 月均不开新仓，旧仓照常卖 | 142.24% | 142.24% | 139.23% |

### H+ 的收益主要从哪里来

共 220 个原买点，其中 MA5 回踩 173 个、弱转强 46 个、分歧买点 1 个。逐个用独立 10 万元账户回放，217 笔平仓，3 笔未成交。48 个 MA5 价格风险信号中有 35 个未高开。H+ 会拦下其中 17 个，分布在 16 天、14 只股票，16 亏 1 盈，平均净收益 −3.26%。**A 实际只买入其中 4 笔**，其余属于机会研究，不能累加为账户收益。

| 日期 | 股票 | A 净亏损 | 仅恢复该日原判断后的 H+ 收益 | 16 种组合的平均贡献 |
|---|---|---:|---:|---:|
| 07-24 | 郑州煤电 | 2,448 元 | 175.93% | +34.46 个百分点 |
| 12-09 | 国光电器 | 1,778 元 | 198.19% | +14.79 个百分点 |
| 12-10 | 中国长城 | 1,349 元 | 211.01% | +0.84 个百分点 |
| 12-15 | 兰石重装 | 5,240 元 | 208.39% | +4.54 个百分点 |

- H+ 增量约 54,633 元。原持仓缺席合计少亏 10,843 元，包含 4 笔直接过滤和路径变化导致的诚邦股份缺席。新增持仓多赚 19,895 元，主要是 7 月 27 日大有能源与 12 月 9 日华微电子。共同持仓多赚 23,895 元。
- 穷举 4 天启用与恢复的 16 种组合，按全部启用顺序平均分配边际贡献。7 月 24 日和 12 月 9 日占约 90.1%。只恢复这两天，H+ 收益降至 163.59%。12 月三笔都落在复盘晚写日。禁开晚写日后，再恢复 7 月 24 日，A 与 H+ 同为 121.29%。
- 从 A 成交的 9 笔“价格风险且未高开”中固定跳过 4 笔，126 种组合仅 45 种跑赢 A，中位数 142.64%。H+ 对应固定名单为 210.34%，排第 3。动态 H+ 还改变 12 月 22 日的候选选择，因此为 211.59%。这是事后归因，不能当成显著性检验。
- H+ 改用 1、2、3、4、5 日成交均价，收益分别为 **173.05%、175.93%、211.59%、115.20%、115.20%**。5 个窗口投票或取均值恰好复现 3 日成交路径。4 日、5 日与完全去掉均价条件的成交路径相同。相同成交不提供额外独立证据。
- S 对 A 未买到的 26 个同类买点区分更明显，拦下的 12 笔均值 −4.51%，其余 14 笔 +0.15%。但将 7 月 24 日和 12 月 9 日恢复原判断，S 收益为 155.42%，低于 A。S 在 8 月或 9 月重新起跑也略输 A。

## 3. 已排查方向，避免重复搜索同一段历史

| 实验 | 全段收益 / 最大回撤 | 结论 |
|---|---|---|
| B / C，弱转强首根五分钟 K 弱时限仓 50% | 175.30% / −11.43%，180.46% / −11.43% | 分别看未守住前高、收于振幅下三分之一。恢复 7 月 15 日长电科技仓位后收益只剩 157.08%、161.72% |
| D，首个可卖日保留开盘硬止损，止盈和保本等到 09:35 再判断 | 178.23% / −16.69% | 同时把 A、D 相关早盘单再延迟 5 分钟，D 落后 3.15 个百分点。恢复五个关键日期后仅 155.98% |
| E，开盘已决定卖出，延迟 5 分钟执行 | 181.99% / −17.54% | 解释成交时点效应，未证明重新判断更优。D 加 09:45 弱势退出虽达 199.20%，但未成交信号组变差 |
| F，价格风险且日缩量时上限 15% | 168.76% / −17.32% | 对所有价格风险单限 15%，预估不足一手则沿用 A，得到 168.72%。整手边界几乎解释了量能条件的增量 |
| G，过去 3 日其他 MA5 买点至少 3 笔且至少三分之一开盘至收盘跌 3% 时跳过 | 169.54% / −18.13% | 只恢复 9 月 14 日金正大后降到 157.38%。2 日、4 日窗口为 107.45%、118.83% |
| 所有买点均过滤开盘高于前三日成交均价 | 184.50% / −7.70% | 拦下全部 46 个弱转强信号，末段完全无交易。仅关弱转强为 154.48% / −7.70% |
| 尾盘缩量折价或无波动后未高开就跳过 | 199.68% / −20.35% | 尾盘窗口从 30 分钟换为 15、45、60 分钟，收益降到 123.18%、95.73%、142.15% |
| 开盘跌破昨低跳过 MA5 | 178.18% / −9.68% | 5 万、20 万本金只有 83.06%、59.84% |
| 集合竞价、情绪与板块 | 样本不足 | 220 个信号中 176 个缺竞价、33 个晚写、11 个及时有效。全市场宽度仅 43 日可用。同名板块接力无法代替板块指数 |

A 的 51 笔平仓中，44 笔只持有 1 个交易日。9 笔最终净亏损至少 5% 的交易共亏约 32,730 元，买入至当天收盘损失约 18,337 元，隔夜再损失 13,307 元，合计约占 **96.68%**。这是事后按最终结果分组。买入当天收盘浮亏至少 3% 的 10 笔全部亏损，T+1 下当天不能卖，次日开盘补卖与 A 一致。把门槛放宽到浮亏 2% 则收益降至 131.32%，因 9 月 4 日贤丰控股卖单提前成交，错过博纳影业。不能拿当日收盘或次日数据决定早盘是否买入。

## 4. 复跑环境和数据边界

项目根目录为 `/Users/bing/Repo/dragon-quant`。先读 [交易模块](../agent/trading.md)、[策略规则](../../dragon_quant/review_account/strategy/STRATEGY.md)，再核对用户策略实际源码。涉及选择与冻结时查 [工作区契约](../agent/workspace.md)。内建策略文档不能替代用户策略源码。

**务必只读行情缓存。** CLI 同时传 `--market-cache NAME --market-cache-only`。研究脚本使用 `CachedAccountMarket(name=..., provider=None, only=True)`。单独指定缓存名或勾选 Web 缓存仍可能在缺口时请求 TDX。遇到缺口，记录代码、周期、日期并停止该情景，不自动补采。只读行情不代表整个回测无写入，CLI 会保存账户记录，策略执行可能冻结快照。

| 项目 | 位置或参数 |
|---|---|
| 研究根目录 R | `/private/tmp/astra-21-1228.hPqw4mb1` |
| 实施根目录 I | `/private/tmp/astra-planA.fP6obTFf` |
| 同期隔离输入 | `R/frozen/` 含 dragon.db、assets.db，cache 是到 `R/data/cache` 的符号链接 |
| 命名缓存 | `run19-depth12000-20261227-131230`，ID `c5a93f298d394eadbc07f8979327a312`，截止 2026-12-25；虽以 run19 命名，这里使用的是 #21 补齐后的五分钟口径 |
| 校验副本 | `I/validation/workspace`。工作区 ID 与路径绑定，直接复制目录后可能校验失败。不要手改正式配置或旧快照 |
| 更新缓存 | `webui-20261229-preclose`，截止 2026-12-28。新增 12 月 24、25、28 日的前日复盘均返回 `no_eligible`，四组回放均 0 笔，不能提供新验证 |
| 正式数据默认路径 | `/Users/bing/Library/Application Support/dragon-quant/`，当 `DQ_DATA_DIR` 未设置时适用。不要在正式库批量写实验记录 |

以下命令从仓库根目录运行，用于**复现正式 A**。先确认临时目录和上述校验副本仍在。复制数据库及指定行情到新目录，避免向冻结输入写入。下例适用于本轮静态副本，若有未合并的 WAL，应用 SQLite 在线备份得到一致副本。临时文件丢失时先定位原库和相同缓存，重新核对版本及历史输入，不能保证直接使用最新库会得到同样结果。

```bash
(
  set -eu
  src=/private/tmp/astra-21-1228.hPqw4mb1/frozen
  ws=/private/tmp/astra-planA.fP6obTFf/validation/workspace
  cache_name=run19-depth12000-20261227-131230
  test -f "$ws/workspace.json"
  test -f "$src/cache/account-market/$cache_name.sqlite3"
  test ! -s "$src/dragon.db-wal"
  test ! -s "$src/assets.db-wal"
  test ! -s "$src/cache/account-market/$cache_name.sqlite3-wal"
  replay_dir=$(mktemp -d /private/tmp/astra-replay.XXXXXXXX)
  mkdir -p "$replay_dir/cache/account-market"
  cp "$src/dragon.db" "$src/assets.db" "$replay_dir/"
  cp "$src/cache/account-market/$cache_name.sqlite3" "$replay_dir/cache/account-market/"
  export DQ_DATA_DIR="$replay_dir"
  .venv/bin/python -B -m dragon_quant review-account \
    --workspace "$ws" --strategy user:astra_with_data --source v2 \
    --from 20260622 --to 20261223 --capital 100000 \
    --market-cache "$cache_name" --market-cache-only --json
)
```

- 默认单边滑点 0.2%，佣金 0.03% 且最低 5 元，卖出印花税 0.05%，100 股整手，最多同时 5 个持仓，每日最多 1 次买入。沿用 T+1、涨跌停、下一可执行事件成交。双倍滑点只改成交滑点到 0.4%。持仓跨区间末按市值计。
- A 完整复核有 110 天出现行情行、严格五分钟，出现已知缓存未返回 3 次，未知缺口 0，日线兜底 0，TDX 日线和分时调用均 0。H+ 核对 104 条成交、51 笔平仓、127 天快照，S 核对 108 条成交、53 笔平仓、127 天快照。核对字段包括日期、代码、成交价、股数、费用、原因、盈亏和每日权益，未比较嵌套信号与持仓 JSON。
- 研究使用不复权行情，除权除息可能干扰价格类信号。隔离副本剔除了 #21 生成后补写的 9 月 4 日测试样本。禁开 29 个复盘晚写日只是压力情景，按原逻辑重建全部历史候选会缺 180 个股票与日期组合。不要把禁开结果当作完整的历史可见性还原。
- 分段为 06-22 至 10-13、10-14 至 11-17、11-18 至 12-23，各自空仓起跑。中后段 A 仅 9、8 笔平仓。换本金、重叠时间窗、未买到的信号均来自同一历史。快筛复用已识别的信号，省去部分上下文深度冻结；候选结论另走 `AccountSimulator.run` 全候选池复核。临时研究代码多在进程内运行，H+、S 没有注册成新策略或 CLI 开关。

## 4.1 P0–P2 实际实验结果、数据修复与前瞻观察（2026-12-29 更新）

完整报告见同目录 [2026-12-29-astra-account-path-followup.md](2026-12-29-astra-account-path-followup.md)；证据根 `/private/tmp/astra-account-path-20261229/`（`report.md`、`p0_trace/`、`p1_small/`、`p1_reentry/`、`p2/`、`stress/`、`logs/runs_audit.csv`）。本次交接更新未重跑策略/实验、未修改策略/选择/快照、未进行新生产写入；以下为已发生结果摘要。

### P0（已完成）
- A 基线：6/22–12/23、10 万、127 交易日，期末 256,960.46、收益 156.96%、最大回撤 -17.32%、104 成交/51 平仓、费用 5,594.06；全量 77 笔 pending BUY = 51 成交 + 15 笔 `sold_today` 取消 + 11 笔 0 股预算不足，0 笔超时/价格不可成交/其它取消。
- 四个窗口：06-25 津药药业 600488 买入 100 股@4.8497（484.97），06-26 卖出亏 29.13 并使 `sold_today=True`，取消 002728 特一药业 11,200 股买单（下一实际买入 06-29 603399 永杉锂业），跳过该小单路径合计 -24,069.72（含 002728 实际净亏 -6,293.70）；07-24 郑州煤电 600121 买 6,300 股，07-27 卖出亏 -2,447.71 取消 600403 大有能源 14,000 股（下一笔 07-29 002498 汉缆股份）；08-18 艾华集团 603989 买 1,000 股，08-19 卖出亏 -2,375.22 取消 002172 澳洋健康 23,600 股（下一笔 08-20 600330 天通股份）；12-09 国光电器 002045 以 rank 优先于 600360 华微电子，买入 6,700 股，12-10 卖出亏 -1,777.61；09-04 001330 博纳影业 09:30:00.001 先买入 21,000 股（`buys_today=1`），09:35 才成交 002141 贤丰控股卖 5,800 股（亏 -433.82），卖出后 `sold_today=True`，09-07 下一笔买入 603533 掌阅科技 400 股。
- 措辞/数字纠正（以 followup §5 为准）：`reentry_only_0626` 实际 final_equity=247,798.79、delta=-9,161.68，等于整个 `reentry_small_1`；`reentry_only_1222`=256,273.78/-686.68；`reentry_small1_restore_0626`=256,273.78/-686.68；因此 **-8,475.0 = -9,161.68 - (-686.68)** 是条件边际差，不是独立单日反事实，两个单日效应不可直接相加；skip 反事实（06-25 -24,069.72、12-21 -1,552.52、08-13 +843.61、08-17 +54.07）与 CSV 一致。

### P1 小额持仓与卖出后再入场（已完成；结果均低于 A）
| 变体 | 期末权益 | 收益% | 最大回撤% | 成交/平仓 | 费用 | 相对 A |
|---|---:|---:|---:|---:|---:|---:|
| A（基准） | 256,960.46 | 156.96 | -17.32 | 104/51 | 5,594.06 | — |
| skip_small_1/2/fee | 232,189.81 | 132.19 | -24.06 | 98/48 | 5,080.67 | -24,770.66 |
| reentry_small_1/2 | 247,798.79 | 147.80 | -21.73 | 108/53 | 5,462.66 | -9,161.68 |
| reentry_any | 205,971.09 | 105.97 | -21.73 | 113/55 | 5,001.90 | -50,989.37 |
| skip_small1 × reentry_small1 | 232,189.81 | 132.19 | -24.06 | 98/48 | 5,080.67 | -24,770.66 |
| skip_small1 × reentry_any | 176,943.61 | 76.94 | -30.32 | 115/56 | 4,336.61 | -80,016.85 |

- 小单触发（成交额/成交前权益）：06-25 津药药业 100 股 484.97（0.497%）、08-13 贝瑞基因 200 股 1,885.76（1.522%）、08-17 贝瑞基因 200 股 1,817.62（1.331%）、12-21 诚邦股份 100 股 1,400.80（0.565%）；1% 规则命中 06-25/12-21，2% 与费用规则命中全部四笔；A 的 51 笔买入中 35 笔空仓起买、16 笔已有持仓。
- 同历史压力（非 OOS）：5 万 A 160.43%、reentry_small_1 149.43%、skip_small_1 130.89%；20 万 A 131.06%、reentry_small_1 130.38%、skip_small_1 129.70%；09-01 起 A 62.53%、reentry_small_1 62.18%、skip_small_1 61.58%。

### P2 同刻多标的资金分配（已完成；所有组合低于 A）
| 组合 | 逻辑 | 期末权益 | 收益% | 最大回撤% | 成交/平仓 | 费用 | 费用后差异 vs A |
|---|---|---:|---:|---:|---:|---:|---:|
| A | 原单买规则 | 256,960.46 | 156.96 | -17.32 | 104/51 | 5,594.06 | — |
| daily2 | 每日 2 买（标准共享引擎） | 251,110.73 | 151.11 | -17.32 | 54/56/54 | 5,930.50 | -5,849.73 |
| split70 | 仅缩第一名预算 70%，仍单买 | 151,245.19 | 51.25 | -17.65 | 54/57/54 | 3,280.22 | -105,715.27 |
| split50 | 仅缩第一名预算 50%，仍单买 | 134,439.35 | 34.44 | -18.26 | 54/57/54 | 2,740.93 | -122,521.11 |
| pair7030（主） | 同刻两名单 70/30 | 127,521.83 | 27.52 | -17.18 | 76/78/76 | 3,386.23 | -129,438.64 |
| pair5050（灵敏度） | 同刻两名单 50/50 | 128,147.41 | 28.15 | -20.19 | 77/79/77 | 3,469.30 | -128,813.05 |

- 控制/边界：`daily2` 精确复现原交接 151.11%；`control_pair_disabled`（pair 配置但禁用触发）与 A 逐笔/逐日/事件全等；A 的 77 个决策帧中 47 个出现 ≥2 合法信号；P2 固定规则仅在两信号时按 70/30 或 50/50 分配并冻结各自上限，13/13 fixture 通过、`p2_violations=0`、`orders_residual_unexplained=0`。pair7030 归因：原共同持仓数量变化 -61,586.63、原盈利缺席 -66,782.93、新增替代 -3,996.51、直接少亏 +2,927.44；pair5050 差异 -128,813.05。P2 压力 pair7030：5 万 68,279.02/36.56%、20 万 215,593.02/7.80%、09-01 起 142,889.21/42.89%，均低于同本金/起点 A，且均为同一历史（非独立 OOS）。
- **44 个 cache-only 运行**：第一轮 P0/P1 审计 `/private/tmp/astra-account-path-20261229/logs/runs_audit.csv` **34 行数据 + 1 行表头**，加 P2 `p2/results/` **10 个 JSON** = **44**；全部 `mode=only`、`tdx_daily_calls=0`、`tdx_intraday_calls=0`、`network_tripwire_hits=0`、`unknown_gaps=0`、`daily_fallback=0`；P2 10 个运行全部 `cache_id=c5a93f298d394eadbc07f8979327a312`、0 预算违规；已知缓存未返回 3 次（600825 新华传媒 10-13/14/15）。

### 冻结 A/H+/S 观察（前瞻工作仍未完成）
- followup §4 只读检查（2026-12-29 快照）：当时最新完整数据仅到 2026-12-28；12/29 仅有盘前竞价/谱系资产、无完整日线/5m 与收盘复盘，`webui-20261229-preclose` forward 12/24、25、28 四组均 `no_eligible`、0 成交、期末 100000，因此**新增观察样本=0**；H+/S 保持冻结、未部署，不重复历史大批回放，不把 #22 的 A 运行或任何缺失状态当成观察结论。
- 修复后的正式 `webui-20261229-postclose`（anchor 2026-12-29）已包含完整 12/29 数据；下一窗口仍须在隔离副本按 §5 前瞻观察定义记录新样本，**目前没有新增前瞻样本，也没有独立 OOS**。

### 正式修复、缓存审计与 round2 代码校验（只引用证据）
- 已授权正式 DB 修复完成：`assets.db` id65 测试夹具、`dragon.db` 3 行 `acct-ready-send-reval` 已在备份/锁/CAS 下删除；备份目录 `repair-backups/2026-12-29-210859-astra-fixture-cache-repair`，备份完整性与精确行读回校验通过；9/7 候选恢复 12 只真实股票、无 600001（`apply/post_repair_candidates.json`）。
- 缓存与旧数据：1,040 个普通日K intraday partial 文件（78,721,981 B）已原子归档隔离，原路径不存在、归档 SHA256 验证通过；5 个其它命名缓存与旧 `run19`/`webui-20261229-preclose` 未改；正式 `webui-20261229-postclose` 通过 #22 正常 cache-aside 从 704,785 增至 1,271,735 bars（411 daily coverage），旧 704,785 行未变，1,271,735 行全部运行时校验 0 问题、冲突 0、integrity ok（`apply/prod_cache_validation.json`、`apply/kr4_prod_summary.json`）。
- 三台 TDX MAC 主机审计对 2,512 个唯一历史键存在分歧；旧命名缓存中保留历史 turnover revision（bs-opt 159、webui23 695、webui24 156 行）不覆盖。详见 `apply/APPLY_REPORT.md`、`apply/repair_manifest.json`、先前 `artifacts/summary.json`、`artifacts/kr2_multihost_verification.json`。
- round2 仓库代码只调整 `MarketData.calendar` 保留 `self.daily` 兼容缝与测试夹具 fail-closed 守卫/文档；测试 77+192+69+3 通过，未重启现有 Dashboard（磁盘代码需新进程才生效）；证据 `apply/round2_delta.md`、`apply/round2_validation.txt`、`apply/round2_self_review.json`。本次交接更新没有新增策略修改/运行/生产写入。

### 新窗口 cache-only 隔离复跑指引（不修改策略）
1. 复制（SQLite 在线备份/一致性副本）正式 `dragon.db`、`assets.db`、`cache/account-market/<缓存名>.sqlite3` 到临时目录，设置 `DQ_DATA_DIR=<临时根>`；不要指向正式根，不修改正式 DB/缓存/workspace。
2. 复制正式 workspace 到临时目录并修正 `workspace.json` 的 `workspace_id` 以匹配新路径（不要手改正式配置或旧快照）。
3. 冻结研究（6/22–12/23、127 日）继续使用 `run19-depth12000-20261227-131230`（ID `c5a93f298d394eadbc07f8979327a312`、anchor 2026-12-25、digest `ed97555e106c1dd205c39391744a175b58aa012eee8a2d9e70625aa230092076`）；实际 #22 扩展区间（6/22–12/29、131 快照）使用 `webui-20261229-postclose`（ID `8ed13097a6cd4058addced9d2c524559`、anchor 2026-12-29、digest `b910569ff8a3b33bb4433b199ae53fe2a381af4114f1cd09d81c5b6e7e30f727`）。CLI 必须用 `--market-cache <name> --market-cache-only`；脚本用 `CachedAccountMarket(name=..., provider=None, only=True)`；缺口遇错即停并记录 code/period/date，不自动补采/TDX。
4. 示例（正式修复后缓存，隔离根内运行，不写 production）：
```bash
replay_dir=$(mktemp -d /private/tmp/astra-replay.XXXXXXXX)
# 用 sqlite3 .backup/一致性复制 dragon.db、assets.db、webui-20261229-postclose.sqlite3 和 workspace 到 $replay_dir
export DQ_DATA_DIR="$replay_dir"
.venv/bin/python -B -m dragon_quant review-account \
  --workspace "$replay_dir/workspace" \
  --strategy user:astra_with_data --source v2 \
  --from 20260622 --to 20261229 --capital 100000 \
  --market-cache webui-20261229-postclose --market-cache-only --json
```
5. 输出应核对：无 TDX/unknown gap；`market_cache.cache_id`/`anchor_date`/`input_digest` 与所选缓存一致；#22 同输入应得到期末 256960.462872、收益 156.960462872%、回撤 -17.3164%、104 成交（hit 计数见顶部/§4.1）；若仅运行冻结研究则用原 §4 命令和 run19 缓存，不能混用缓存或区间。

## 5. 下一轮实验清单

以下为初始待研究计划（2026-12-29 已按 followup 实际执行 P0–P2；已完成项保留原文并勾选，真正前瞻观察保留未勾选）。详细结果/证据见 §4.1 与 followup，不重跑旧 P0–P2 变体。

### P0 · 先重建账户路径（已完成；结果见 §4.1、followup §0/§5 与 `/private/tmp/astra-account-path-20261229/report.md`、`p0_trace/p0_report.md`）

- [x] 复现 A 并对齐第 4 节的验收数字（256,960.46 / 156.96% / -17.32% / 104 成交 / 51 平仓；104 条成交日期、标的、方向、价格与原因一致）。对 06-25 津药药业、07-24 郑州煤电、08-18 艾华集团、12-09 国光电器四个入场日，导出当天及后续两个交易日的事件；09-04 贤丰控股/博纳影业已核对（先买后卖）。
- [x] 每个事件记录决策时刻、当前持仓与可用现金、预算、可买整手、候选排序、未成交原因、挂单和成交时刻、`sold_today`、`buys_today` 及下一笔替代成交；原买点少亏、共同持仓数量变化、替代交易收益已在 followup §0 分列。
- [x] 重点看 [TradingEngine.step](../../dragon_quant/review_account/engine.py)、[buy_quantity](../../dragon_quant/review_account/strategy/execution.py)、[AccountSimulator.run](../../dragon_quant/review_account/simulator.py)、[历史事件生成](../../dragon_quant/review_account/data.py) 和 [策略运行时](../../dragon_quant/review_account/strategy/runtime.py)；确认卖单先撮合时 `sold_today` 同时阻止挂买单成交和新买单生成，后续变体已按两处处理。

### P1 · 小额持仓与卖出后再入场（已完成；结果见 §4.1 与 followup §0/§5）

- [x] **小额仓位**。已按 1%/2%/5% 与固定费用/2,500 元对照验证；A 的 1%/2%/5% 结果分别 155.41%、156.16%、129.09%，固定低于 2,500 元 132.19%。区分成交额/手续费/空仓与已有持仓后 skip 变体均低于 A（§4.1），不重复原样扫描。
- [x] **卖出后再开仓**。已对照原规则、小额完全退出后再入、任意完全退出后再入；`reentry_small_1/2` 147.80%、`reentry_any` 105.97% 均低于 A；保留每日限买 1 次、T+1/涨跌停/不借未成交卖款；反事实已按 followup §5 纠正（`reentry_only_0626` 等于整个 `reentry_small_1`，-8,475.0 为条件边际差，两个单日效应不可直接相加）。
- [x] 已完成小额与再入场交叉对照（skip_small1×reentry_small1=132.19%，skip_small1×reentry_any=76.94%，均低于 A），无需再按原样组合 H+/S；见 §4.1 与 followup §0/§5。

### P2 · 多标的资金分配（已完成；结果见 §4.1 与 followup §1–§3）

- [x] 已验证 `daily2` 151.11%、满仓预算 99% 131.44% 背景；已实现并比较仅同刻 ≥2 合法候选时的 `split70/50` 与 `pair7030/5050`（固定预算冻结、可用现金与个股原上限、整手/费用/闸门约束）；所有组合均低于 A（§4.1）。
- [x] 已报告收益、最大回撤、最低单笔盈亏、资金使用率、费用、订单数、被挤出交易、归因与整手/小额单；13/13 fixture、0 预算违规、`orders_residual_unexplained=0`；44 个 cache-only 运行与压力/起点均同历史非独立 OOS（followup §2–§3、`p2/`）。

### 并行观察 · 冻结 A、H+、S（未完成的前瞻工作）

- [ ] **仍待执行**：自下一批有可用完整缓存的交易日起，按当时可知信息记录三组信号（前收、开盘、前三日量额、前两日成交量、候选来源日/写入时刻、三组决定、股数、次日退出、替代成交、账户净值），重点积累 H+ 与 S 决定不同的日期。followup §4 的 2026-12-29 检查新增样本=0；当前 `webui-20261229-postclose` 含完整 12/29 数据但尚未执行冻结观察样本，不可把 #22 A 回放当新样本；未安排定时任务/未启动交易。
- [ ] **仍待执行（前瞻）**：固定比较口径并等新增样本；复核本金 5/10/20 万、双倍滑点、复盘晚写日、换起点、按月禁开、恢复贡献最大的 1–2 天；若优势依赖单一交易、样本太少或未知缓存缺口，记录不确定性并保留 A，实施候选前另由用户决定。已有 P1/P2 同历史结果不替代本前瞻观察。

## 6. 本机证据索引

R、I 见第 4 节。下列均为本机临时文件，系统清理后可能消失。本文已保留主要规则、结果和接续方案。不要把研究数据、行情库或策略快照提交进仓库。

| 目录 | 材料 |
|---|---|
| [2026-12-29-astra-account-path-followup.md](2026-12-29-astra-account-path-followup.md) | P0/P1/P2 实际实验详细报告、corrected numbers、控制/归因、44 运行和观察台账（同目录相对链接） |
| `/private/tmp/astra-account-path-20261229/` | P0/P1/P2 详细报告与脚本证据：`report.md`、`p0_trace/`、`p1_small/`、`p1_reentry/`、`p2/`、`stress/`、`logs/runs_audit.csv`（第一轮 34 行+表头；P2 10 JSON；合计 44 cache-only 运行） |
| `/Users/bing/.local/state/codex-executor-bridge/runs/cb-20261229T114824Z-ae17d525/apply/` | 正式修复/缓存审计/round2 证据：`APPLY_REPORT.md`、`round2_delta.md`、`round2_validation.txt`、`round2_self_review.json`、`repair_manifest.json`、`post_repair_candidates.json`、`kr4_prod_summary.json`、`prod_cache_validation.json`、`production_change_audit.json` |
| `/Users/bing/.local/state/codex-executor-bridge/runs/cb-20261229T114824Z-ae17d525/artifacts/` | 前序只读审计：`summary.json`、`AUDIT_REPORT.md`、`kr2_named_validation.json`、`kr2_generic_validation.json`、`kr2_cross_cache_comparison.json`、`kr2_multihost_verification.json` 等 |
| `R/report.md`、`R/analysis.json` | #21 首轮分析，早期报告中的版本描述以当时为准 |
| `R/sizing_hold/` | A/B 仓位与持有期，`experiments.csv`、`sizing_attribution.csv` |
| `R/A_followup/` | 220 个单独信号与漏买原因，`signals.csv`、`all_A.json` |
| `R/A_exit/` | D/E 卖出时点，`overnight` 分析另见下方 breadth 目录 |
| `R/prebuy.N0vHium5/` | 缩量、排名、整手门槛和 F，`volume_groups.csv` |
| `R/breadth.HFGFrUX3/` | 市场、板块、G 和 `overnight.csv` |
| `R/entry.ujEFSHyZ/` | H、H+，`decisions.csv`、`four_dates.csv`、`check_deny.json`。H+ 编号 `all_omit_deny` |
| `R/window.Y4TtTHKr/` | 最新 454 组历史情景，`report.md`、`results.csv`、`risk35.csv`、`placebo.csv`、`attribution.csv`、`months.csv`、`forward.json`、`check_shrink.json`。H+ 为 `all_v3`，S 为 `all_shrink` |
| `I/verification.json`、`I/before/` | A 实施后的核对结果及实施前备份 |

末轮归档包在 `R/window.Y4TtTHKr.zip`，不含行情数据库。各轮情景数包含重叠的基准、压力和归因对照，不应加总为独立验证次数。
