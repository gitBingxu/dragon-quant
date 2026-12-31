"""双中心 Web UI（选股策略 / 操盘策略）源码、dist 与纯计算契约。

零网络、零数据库；纯计算回归由 Node 24 的 ``--experimental-strip-types`` 执行。
真实交互与视觉证据由 ``dragon_quant/tests/e2e/fixtures/dual_center_ui_check.py``
在隔离临时目录 + Playwright mock 下复验。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "web_ui" / "frontend" / "src"
DIST = REPO / "web_ui" / "dist"
LOGIC_TEST = REPO / "web_ui" / "frontend" / "tests" / "dual_center_logic.test.mjs"
UI_SCRIPT = (
    REPO / "dragon_quant" / "tests" / "e2e" / "fixtures" / "dual_center_ui_check.py"
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _dist_js() -> str:
    assets = sorted((DIST / "assets").glob("*.js"))
    assert assets, "dist 未构建：请运行 npm --prefix web_ui/frontend run build"
    return "\n".join(_read(path) for path in assets)


def test_dual_center_navigation_and_legacy_routes_are_wired():
    shell = _read(SRC / "AppShell.tsx")
    router = _read(SRC / "router.tsx")
    for token in (
        'label: "选股策略"',
        'label: "操盘策略"',
        'to: "/"',
        'to: "/account"',
        "研究工具",
        "操盘工具",
        'to: "/scans"',
        'to: "/research"',
        'to: "/prep"',
        'to: "/auction"',
        'to: "/factors"',
        'to: "/strategies"',
        'to: "/bs"',
        'label: "筛选诊断"',
        'label: "操盘策略配置"',
        'label: "买卖点回放"',
        "aria-haspopup=\"menu\"",
        "aria-expanded={open}",
    ):
        assert token in shell, f"AppShell 缺少 {token!r}"
    for legacy in ("龙头识别", "账户验证", "策略回测", 'label: "策略配置"'):
        assert legacy not in shell, f"AppShell 仍保留旧导航文案 {legacy!r}"
    for route in (
        "DragonsPage", "ScansPage", "ScanDetailPage", "FactorsPage", "PrepPage",
        "AuctionPage", "AccountPage", "BsPage", "StrategiesPage", "ResearchPage",
    ):
        assert route in router, f"router 缺少 {route!r}"


def test_loading_skeletons_and_account_overview_summary_contract():
    skeleton = _read(SRC / "components" / "Skeleton.tsx")
    for token in ('aria-hidden="true"', "SkeletonDataTable", "SkeletonMetricCell"):
        assert token in skeleton, f"Skeleton.tsx 缺少 {token!r}"
    css = _read(SRC / "styles.css")
    for token in ("--color-skeleton:", "prefers-reduced-motion", ".skeleton", ".skeleton-chart"):
        assert token in css, f"styles.css 缺少 {token!r}"
    account = _read(SRC / "pages" / "account" / "AccountPage.tsx")
    for token in (
        "AccountViewSkeleton",
        "aria-busy",
        "回测表现与持仓摘要",
        "快照覆盖",
        "已平仓 / 未平仓",
        "当前持仓",
        "正在更新批次详情",
        "loading={!detailMatchesRun}",
    ):
        assert token in account, f"AccountPage 缺少 {token!r}"
    account_skeletons = _read(SRC / "pages" / "account" / "AccountSkeletons.tsx")
    assert "position-summary" not in account
    for token in ("AccountOverviewSkeleton", "OverviewMetricsPanelSkeleton", "skeleton-chart", "AccountRunMetaSkeleton", "aria-busy"):
        assert token in account_skeletons, f"AccountSkeletons 缺少 {token!r}"
    dragons = _read(SRC / "pages" / "dragons" / "DragonsPage.tsx")
    for token in ("queryLoadingMode", "SkeletonDataTable", "aria-busy", "正在加载最终入榜明细"):
        assert token in dragons, f"DragonsPage 缺少 {token!r}"
    trend = _read(SRC / "pages" / "dragons" / "SelectionTrend.tsx")
    assert "aria-busy={loading}" in trend and "loading?: boolean" in trend
    summary = _read(SRC / "pages" / "dragons" / "SummaryCards.tsx")
    assert "if (loading)" in summary and "summary-stat--primary" in summary


def test_selection_center_diagnostics_and_strict_final_list():
    page = _read(SRC / "pages" / "dragons" / "DragonsPage.tsx")
    panel = _read(SRC / "components" / "ScanQualityPanel.tsx")
    trend = _read(SRC / "pages" / "dragons" / "SelectionTrend.tsx")
    for token in (
        "DEFAULT_RANGE_DAYS = 60",
        "parseHorizon",
        "fetchScanQuality",
        "qualityError",
        "onHorizonChange",
        "resp.analysis?.trends",
        "setTrends(",
        "filterByTrendPeriod",
        "查看同期回测",
        "overlappingRuns",
        "查看该同期回测",
        "不会替换成最新批次",
        "执行扫描",
        "最终入榜龙头 · ",
        "严格口径",
        "宽松口径",
        "DEFAULT_DRAGON_STATUS",
        "filterDragonsByStatus",
        "delete requestFilters.status",
        "当前筛选无匹配记录",
        "查看全部状态",
    ):
        assert token in page, f"DragonsPage 缺少 {token!r}"
    for token in (
        "{option} 日",
        "持有窗口",
        "主窗口",
        "正收益率",
        "相对全候选均值差",
        "fmtPoints",
        "分组仅提供汇总",
        "覆盖缺口",
        "主窗口中位数净收益",
        "不混用",
        "onRetry",
    ):
        assert token in panel, f"ScanQualityPanel 缺少 {token!r}"
    for token in (
        "按周",
        "按月",
        "命中率",
        "均最大潜在涨幅",
        "峰值前不利波动",
        "部分",
        "待重算",
        "清除期间筛选",
        "trend-row",
        "selection-trend-body",
        "列表可滚动查看全部期间",
    ):
        assert token in trend, f"SelectionTrend 缺少 {token!r}"
    filter_bar = _read(SRC / "pages" / "dragons" / "FilterBar.tsx")
    for token in ("dragonStatusOptions", "normalizeDragonStatus", "label=\"状态\""):
        assert token in filter_bar, f"FilterBar 缺少 {token!r}"
    caliber = _read(SRC / "lib" / "caliber.ts")
    for token in ("DEFAULT_DRAGON_STATUS", "displayStatus", "filterDragonsByStatus", "normalizeDragonStatus"):
        assert token in caliber, f"caliber.ts 缺少 {token!r}"
    api = _read(SRC / "api" / "research.ts")
    assert "by_horizon" in api and "read_errors" in api
    assert "horizon_views" in api
    assert "computeHorizonView" not in panel
    assert "computeSelectionTrend" not in page


def test_account_center_four_views_deep_links_and_drilldown():
    page = _read(SRC / "pages" / "account" / "AccountPage.tsx")
    diagnosis = _read(SRC / "pages" / "account" / "AccountDiagnosis.tsx")
    compare = _read(SRC / "pages" / "account" / "RunComparePanel.tsx")
    equity = _read(SRC / "pages" / "account" / "EquityCurve.tsx")
    chart = _read(SRC / "pages" / "account" / "EquityChart.tsx")
    for token in (
        "表现概览",
        "盈亏诊断",
        "交易明细",
        "对比与实验",
        "run_id",
        "view",
        "compare",
        "requestedRunId",
        "staleRunId",
        "不会静默切换",
        "setDetailRefresh",
        "增量回测",
        "确认增量回测",
        "最大回撤",
        "年化夏普",
        "相对上证收益差",
        "fetchAccountAnalysis",
        "sameStartDisplay",
        "analysis?.monthlyReturns",
        "analysis?.drawdownEpisode",
        "activeBenchmark?.comparison",
        "analysis?.contribution?.highlights",
        "groupDrilldowns",
        "benchmarkSource",
        "parseBenchmarkSource",
        "tdxBenchmark",
        "data_version",
        "analysisUnavailable",
        "筛选来源",
        "返回表现概览图表",
        "查看同期扫描表现",
        "RunComparePanel",
    ):
        assert token in page, f"AccountPage 缺少 {token!r}"
    for token in (
        "最大回撤区间",
        "前高",
        "谷底",
        "首次恢复前高",
        "尚未修复",
        "缺区间外前高日期，不猜测",
        "月度收益",
        "边界月份标实际范围",
        "按买点",
        "按卖点",
        "按持仓天数",
        "按个股",
        "小样本",
        "金额覆盖",
        "原始持仓批次",
        "对应原始交割",
        "本段账本贡献口径不同",
    ):
        assert token in diagnosis, f"AccountDiagnosis 缺少 {token!r}"
    for token in (
        "同口径才计算",
        "历史批次对比",
        "可核实同口径",
        "条件未确认或不同，仅并列展示",
        "参数差异键",
        "历史对比不能证明参数变化造成收益变化",
        "fetchAccountAnalysis",
        "compareRunId",
        "includeRaw: false",
        "comparison.current",
        "comparison.other",
    ):
        assert token in compare, f"RunComparePanel 缺少 {token!r}"
    assert "compareAccountRuns" not in compare
    assert "computeSelectionTrend" not in page
    assert "buildSameStartBenchmark" not in equity
    assert "buildPositionGroups" not in diagnosis
    for token in (
        "同起点基准",
        "仅账户权益",
        "指数缺日不向前填充",
        "点击锁定",
        "Escape",
        "当日交易",
    ):
        assert token in equity or token in chart, f"EquityCurve/Chart 缺少 {token!r}"
    for token in ("data-locked", "onPointerDown", "onPointerMove", "pan-y"):
        assert token in chart or token in _read(
            SRC / "pages" / "account" / "EquityPlot.tsx"
        )


def test_experiment_phases_and_user_strategy_copy():
    panel = _read(SRC / "pages" / "account" / "ExperimentPanel.tsx")
    helper = _read(SRC / "lib" / "experimentView.ts")
    for token in (
        "验证期（选型）",
        "测试期（未参与选型）",
        "压力测试（测试期双倍滑点）",
        "未测试",
        "不回填验证期",
        "旧报告无明确分期字段",
        "用户策略不提供无效的内建卖出规则优化",
        "isUserStrategy",
        "确认运行",
        "alertdialog",
        "candidateUniverseSha256",
        "userStrategyNote",
        "no_change",
        "insufficient_evidence",
        "本地日线",
    ):
        assert token in panel or token in helper, f"实验报告缺少 {token!r}"
    assert "diff_vs_baseline_validation" in helper
    assert "diff_vs_baseline_test" in helper


def test_pure_compute_modules_and_node_logic_suite():
    for name in ("accountCompute.ts", "scanCompute.ts", "experimentView.ts"):
        path = SRC / "lib" / name
        assert path.is_file(), f"缺少纯计算模块 {name}"
        text = _read(path)
        assert 'from "react"' not in text and "from 'react'" not in text, (
            f"{name} 不应依赖 React"
        )
    assert LOGIC_TEST.is_file()
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node，跳过纯计算 Node 回归")
    proc = subprocess.run(
        [node, "--experimental-strip-types", "--test", str(LOGIC_TEST)],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr


def test_isolated_playwright_script_contract():
    assert UI_SCRIPT.is_file()
    text = _read(UI_SCRIPT)
    for token in (
        "TestClient",
        "context.route",
        "DQ_DATA_DIR",
        "HOME",
        "service_workers=\"block\"",
        "117/117" if False else "chrome",
        "390",
        "768",
        "1280",
        "1440",
        "selection-empty",
        "account-empty",
        "最大回撤",
        "验证期（选型）",
        "对比批次",
        "alertdialog",
        "确认增量回测",
    ):
        assert token.lower() in text.lower(), f"UI 脚本缺少 {token!r}"
    # 只允许本地原点与内存 mock；真实数据目录/外网不应写入脚本。
    assert "/private/tmp/dq-ui-check-5lgFDA" not in text
    assert "https://" not in text


def test_entry_reason_stats_empty_placeholder_contract():
    # 真实生产函数会预生成全部买点空占位行（trades=0, period_codes=0, 金额 null）；
    # 前端只应排除这类可证实的占位组，不能把它们当缺金额阻断精确排名。
    from dragon_quant.review_account.evaluation import entry_reason_stats
    from dragon_quant.review_account.models import BUY_SIGNAL_CODES

    active_code = sorted(BUY_SIGNAL_CODES)[0]
    stats = entry_reason_stats(
        [],
        100000,
        start_equity=100000,
        ledger={
            "quality": "precise",
            "reconciliation": {
                "diff": 0.0,
                "within_tolerance": True,
                "tolerance": 0.05,
            },
            "unknown_rows": 0,
            "rows": [
                {
                    "entry_reason_code": active_code,
                    "period_pnl": 1200.0,
                    "realized_part": 1200.0,
                    "unrealized_part": 0.0,
                    "status": "closed",
                }
            ],
            "totals": {
                "ledger_period_pnl": 1200.0,
                "realized_part": 1200.0,
                "unrealized_part": 0.0,
            },
        },
    )
    assert stats["contribution_basis"] == "precise"
    assert stats["period_complete"] is True
    rows = {row["reason_code"]: row for row in stats["rows"]}
    assert active_code in rows
    assert rows[active_code]["period_codes"] == 1
    assert rows[active_code]["period_pnl"] == 1200.0
    for code in BUY_SIGNAL_CODES:
        if code == active_code:
            continue
        row = rows[code]
        assert row["trades"] == 0
        assert row["period_codes"] == 0
        assert row["has_open"] is False
        assert row["period_pnl"] is None
        assert row["contribution"] is None


def test_dual_center_fixture_uses_real_backend_contract():
    text = _read(UI_SCRIPT)
    # 选股汇总直接复用后端 summarize_review_rows，批准口径不靠手写 mock 比例。
    assert "summarize_review_rows" in text
    # 账户 run_meta 采用真实 strategy_ref 形状，不再注入不存在的 strategy_version。
    assert '"strategy_ref"' in text
    for key in ('"snapshot_id"', '"params_hash"', '"toolkit_version"'):
        assert key in text
    assert '"strategy_version":' not in text
    # Web 基准来源默认 TDX / 显式 local 深链、慢基准与版本校验回归。
    for token in ("benchmark_source=local", "mismatch_data_version_once",
                  "tdx_history_calls", "include_raw"):
        assert token in text, f"UI 脚本缺少 {token!r}"
    # 缺否决样本与 3 日整体不足但 1 日有效分场景覆盖。
    assert "sparse_quality" in text
    assert "no_rejected_quality" in text
    # 390 首屏：选股改为最终入榜概览优先 + 诊断可达，操盘仍保留纵向绘图区坐标断言。
    for token in ("top_layout", "reachable_chart_390", "acc_visible", "status_select", "selection-long-1440", "列表可滚动查看全部期间", "dq.test.delays", "selection-loading-1440", "account-loading-initial-1440"):
        assert token in text, f"UI 脚本缺少 {token!r}"


def test_dual_center_dist_contract():
    js = _dist_js()
    for token in (
        "选股策略",
        "操盘策略",
        "研究工具",
        "操盘工具",
        "筛选诊断",
        "操盘策略配置",
        "买卖点回放",
        "表现概览",
        "盈亏诊断",
        "交易明细",
        "对比与实验",
        "验证期（选型）",
        "测试期（未参与选型）",
        "压力测试（测试期双倍滑点）",
        "用户策略不提供无效的内建卖出规则优化",
        "按周",
        "按月",
        "最大回撤区间",
        "尚未修复",
    ):
        assert token in js, f"dist JS 缺少双中心契约文案: {token!r}"
    for legacy in ("龙头识别", "账户验证"):
        assert legacy not in js, f"dist 仍回流旧中心文案: {legacy!r}"
