#!/usr/bin/env python3
"""双中心（选股策略 / 操盘策略）隔离 Playwright 回归与截图脚本。

全部 API 由本脚本在内存中 mock（动态日期夹具），静态资源来自本地 web_ui/dist；
不访问网络、不打开真实数据库/数据目录（HOME/DQ_DATA_DIR/DQ_WORKSPACE 都指向
--out 指定的临时目录）。可复验命令：

    .venv/bin/python dragon_quant/tests/e2e/fixtures/dual_center_ui_check.py --out /tmp/dq-dual-ui

脚本会在 --out 输出截图，并在失败时以非零退出码退出。
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import math
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="/tmp/dq-dual-ui-check")
    parser.add_argument("--chrome", default="")
    parser.add_argument("--keep-open", action="store_true")
    return parser.parse_args()


ARGS = parse_args()
OUT = Path(ARGS.out).resolve()
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(Path.cwd()))
os.environ.update(
    HOME=str(OUT / "home"),
    DQ_WORKSPACE=str(OUT / "workspace"),
    DQ_DATA_DIR=str(OUT / "data"),
    DQ_BS_AUTOGEN="0",
    DQ_DASHBOARD_WORKSPACE_WRITES="0",
)
(OUT / "home").mkdir(exist_ok=True)
(OUT / "workspace").mkdir(exist_ok=True)
(OUT / "data").mkdir(exist_ok=True)

from fastapi.testclient import TestClient  # noqa: E402
from web_ui.backend.app import DashboardSettings, create_app  # noqa: E402
from dragon_quant.review_account.evaluation import (  # noqa: E402
    BUY_SIGNAL_CODES,
    entry_reason_stats,
    metrics_from_rows,
    period_ledger,
)
from dragon_quant.scan.storage.dragons import summarize_review_rows  # noqa: E402
from dragon_quant.review_account import evaluation as evaluation_module  # noqa: E402
from dragon_quant.research.account_analysis import (  # noqa: E402
    build_account_analysis_bundle,
    build_missing_run_analysis,
)
from dragon_quant.research.scan_analysis import (  # noqa: E402
    attach_horizon_views,
    build_selection_analysis,
)

ORIGIN = "http://127.0.0.1:8792"
CLIENT = TestClient(
    create_app(DashboardSettings(workspace_path=str(OUT / "workspace"))),
    base_url=ORIGIN,
)

TODAY = dt.date.today()
TRADE_DAYS = [
    (TODAY - dt.timedelta(days=offset)).isoformat()
    for offset in range(150, -1, -1)
    if (TODAY - dt.timedelta(days=offset)).weekday() < 5
]
RECENT_DAYS = TRADE_DAYS[-80:]

FAILURES: list[str] = []
CHECKS = 0
ALLOW_CONSOLE_ERRORS = 0


def on_console_message(msg):
    global ALLOW_CONSOLE_ERRORS
    if msg.type != "error":
        return
    if "Failed to load resource" in msg.text and ALLOW_CONSOLE_ERRORS > 0:
        ALLOW_CONSOLE_ERRORS -= 1
        return
    page_errors.append(msg.text)
    print("CONSOLE_ERROR", msg.text, flush=True)


def check(condition: bool, message: str):
    global CHECKS
    CHECKS += 1
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {message}", flush=True)
    if not condition:
        FAILURES.append(message)


# ─── Mock 数据 ──────────────────────────────────────────────────────────────


def make_group(horizon_values, **extra):
    by_horizon = {
        str(days): {
            "valid": valid,
            "mean_net_return_pct": mean_value,
            "win_rate": win_rate,
        }
        for days, valid, mean_value, win_rate in horizon_values
    }
    samples = extra.pop("samples", 40)
    valid_primary = by_horizon["3"]["valid"]
    return {
        "samples": samples,
        "valid": valid_primary,
        "stocks": extra.pop("stocks", 16),
        "days": extra.pop("days", 10),
        "mean_net_return_pct": by_horizon["3"]["mean_net_return_pct"],
        "median_net_return_pct": extra.pop("median", 0.8),
        "date_equal_mean_return_pct": extra.pop("date_equal", 1.1),
        "win_rate": by_horizon["3"]["win_rate"],
        "mean_max_opportunity_pct": 3.2,
        "missed_opportunity_rate": 0.25,
        "by_horizon": by_horizon,
        **extra,
    }


QUALITY = {
    "status": "ok",
    "reason": None,
    "evaluation_version": "scan_quality_v1",
    "universe": "raw_scan_candidates",
    "sample_unit": "stock_day",
    "date_from": "",
    "date_to": "",
    "as_of": RECENT_DAYS[-1],
    "window": {
        "entry_rule": "T+1 open (one-word board excluded)",
        "exit_rule": "nth trading day close",
        "hold_days": [1, 3, 5],
        "cost_bps": 13.0,
    },
    "dedupe_rule": "per_day_code: min rank -> max score -> latest created_at",
    "coverage": {
        "days_with_scan": 10,
        "raw_contributions": 54,
        "canonical_candidates": 44,
        "duplicate_contributions": 10,
        "mature_samples": 36,
        "by_horizon": {
            "1": {"valid": 32, "immature": 2, "missing_exit_bar": 1},
            "3": {"valid": 27, "immature": 5, "missing_exit_bar": 2},
            "5": {"valid": 22, "immature": 9, "missing_exit_bar": 3},
        },
        "excluded": {
            "immature": 9,
            "entry_bar_invalid": 2,
            "one_word_board_unfillable": 4,
        },
    },
    "baseline": make_group(
        [(1, 32, 1.0, 0.50), (3, 27, 1.8, 0.56), (5, 22, 2.5, 0.61)],
        samples=44,
        stocks=18,
        days=10,
        median=0.9,
        date_equal=1.2,
    ),
    "groups": {
        "by_gate": {
            "passed": make_group(
                [(1, 14, 2.4, 0.64), (3, 12, 3.6, 0.67), (5, 10, 4.8, 0.70)],
                samples=22,
                stocks=10,
                days=9,
            ),
            "rejected": make_group(
                [(1, 10, -1.2, 0.40), (3, 8, -0.8, 0.45), (5, 6, -0.3, 0.50)],
                samples=18,
                stocks=8,
                days=8,
            ),
        },
        "by_score_band": {
            ">=80": make_group(
                [(1, 10, 3.1, 0.70), (3, 9, 4.4, 0.72), (5, 8, 5.5, 0.75)],
                samples=14,
                stocks=7,
                days=7,
            ),
            "70-80": make_group(
                [(1, 9, 1.5, 0.56), (3, 8, 2.2, 0.60), (5, 7, 3.0, 0.64)],
                samples=13,
                stocks=7,
                days=6,
            ),
            "60-70": make_group(
                [(1, 7, 0.2, 0.43), (3, 6, 0.8, 0.50), (5, 4, 1.1, 0.50)],
                samples=10,
                stocks=5,
                days=5,
            ),
            "<60": make_group(
                [(1, 4, -2.0, 0.25), (3, 3, -1.5, 0.33), (5, 2, -1.0, 0.50)],
                samples=7,
                stocks=4,
                days=4,
            ),
        },
        "by_rank_band": {
            "1-5": make_group(
                [(1, 9, 2.8, 0.67), (3, 8, 4.0, 0.70), (5, 7, 5.0, 0.72)],
                samples=12,
                stocks=6,
                days=6,
            ),
            "6-10": make_group(
                [(1, 8, 1.2, 0.50), (3, 7, 1.8, 0.55), (5, 6, 2.2, 0.60)],
                samples=11,
                stocks=6,
                days=6,
            ),
            "11-20": make_group(
                [(1, 6, 0.4, 0.40), (3, 5, 0.9, 0.48), (5, 4, 1.2, 0.50)],
                samples=10,
                stocks=5,
                days=5,
            ),
            "21+": make_group(
                [(1, 4, -1.0, 0.25), (3, 3, -0.5, 0.33), (5, 2, 0.0, 0.50)],
                samples=8,
                stocks=4,
                days=4,
            ),
        },
        "by_first_repeat": {
            "first": make_group(
                [(1, 12, 2.0, 0.60), (3, 10, 3.0, 0.64), (5, 8, 4.0, 0.68)],
                samples=18,
                stocks=10,
                days=8,
            ),
            "repeat": make_group(
                [(1, 11, 0.4, 0.45), (3, 9, 1.0, 0.50), (5, 7, 1.6, 0.55)],
                samples=16,
                stocks=8,
                days=7,
            ),
        },
        "by_scan_top_n": {
            "top": make_group(
                [(1, 18, 2.1, 0.61), (3, 15, 3.2, 0.66), (5, 12, 4.3, 0.70)],
                samples=24,
                stocks=11,
                days=9,
            ),
            "non_top": make_group(
                [(1, 14, 0.2, 0.42), (3, 12, 0.8, 0.47), (5, 10, 1.4, 0.52)],
                samples=20,
                stocks=9,
                days=8,
            ),
        },
    },
    "diffs_vs_baseline": {"passed": 1.8, "rejected": -2.6},
    "spread": {
        "pair": ["passed", "rejected"],
        "basis": "mean_net_return_pct",
        "value": 4.4,
        "bootstrap": {"status": "ok", "low": 1.2, "high": 7.1},
    },
    # 默认样例有否决组，不能同时带「缺否决样本」覆盖缺口说明（避免主图矛盾）。
    "coverage_gap": None,
    "warnings": ["duplicate_scan_contributions: 已按 canonical 规则去重"],
    "read_errors": [],
    "caveats": ["事后机会描述 ≠ 策略有效性；不改 dragons 去重与生产候选池"],
}


def sparse_quality():
    """整体 3 日/5 日不足但 1 日窗口有有效样本的契约样例。"""
    quality = empty_quality()
    quality.update(
        {
            "status": "insufficient_data",
            "reason": "no_mature_samples",
            "coverage": {
                "days_with_scan": 4,
                "raw_contributions": 12,
                "canonical_candidates": 10,
                "duplicate_contributions": 2,
                "mature_samples": 6,
                "by_horizon": {
                    "1": {"valid": 8, "immature": 1, "missing_exit_bar": 1},
                    "3": {"valid": 0, "immature": 8, "missing_exit_bar": 2},
                    "5": {"valid": 0, "immature": 10, "missing_exit_bar": 0},
                },
                "excluded": {
                    "immature": 6,
                    "entry_bar_invalid": 1,
                    "one_word_board_unfillable": 1,
                },
            },
            "baseline": make_group(
                [(1, 8, 1.2, 0.5), (3, 0, None, None), (5, 0, None, None)],
                samples=10,
                stocks=5,
                days=4,
                median=None,
                date_equal=None,
            ),
            "groups": {
                "by_gate": {
                    "passed": make_group(
                        [(1, 5, 2.1, 0.6), (3, 0, None, None), (5, 0, None, None)],
                        samples=6,
                        stocks=3,
                        days=4,
                        median=None,
                        date_equal=None,
                    ),
                    "rejected": make_group(
                        [(1, 3, -0.4, 0.33), (3, 0, None, None), (5, 0, None, None)],
                        samples=4,
                        stocks=2,
                        days=3,
                        median=None,
                        date_equal=None,
                    ),
                },
                "by_score_band": {},
                "by_rank_band": {},
                "by_first_repeat": {},
                "by_scan_top_n": {},
            },
            "diffs_vs_baseline": {"passed": 0.9, "rejected": -1.6},
            "spread": None,
            "coverage_gap": None,
        }
    )
    return quality


def no_rejected_quality():
    quality = {**QUALITY, "groups": {**QUALITY["groups"], "by_gate": {"passed": QUALITY["groups"]["by_gate"]["passed"]}}}
    quality["coverage_gap"] = "no_rejected_candidates: 所选区间没有否决候选，不推断漏选率。"
    return quality


def empty_quality():
    return {
        **QUALITY,
        "status": "insufficient_data",
        "reason": "no_scan_in_range",
        "coverage": {
            "days_with_scan": 0,
            "raw_contributions": 0,
            "canonical_candidates": 0,
            "duplicate_contributions": 0,
            "mature_samples": 0,
            "by_horizon": {},
            "excluded": {},
        },
        "baseline": make_group([(1, 0, None, None), (3, 0, None, None), (5, 0, None, None)], samples=0, stocks=0, days=0, median=None, date_equal=None),
        "groups": {key: {} for key in QUALITY["groups"]},
        "diffs_vs_baseline": {"passed": None, "rejected": None},
        "spread": None,
        "coverage_gap": None,
        "warnings": [],
        "read_errors": [],
        "caveats": [],
    }


# 选股最终入榜样例（动态落在默认近 60 天与相邻月份内）。
SELECTION_ROWS = []
selection_dates = [
    day
    for day in RECENT_DAYS[-70:]
    if dt.date.fromisoformat(day).weekday() in (0, 2, 4)
][-39:]
for index, trade_date in enumerate(selection_dates):
    code = f"600{100 + index % 5:03d}"
    strict_completed = index % 4 != 3
    pending_recompute = index % 8 == 3
    partial = index % 4 == 3 and not pending_recompute
    strict_status = (
        "completed"
        if strict_completed
        else "partial"
        if partial
        else None
    )
    strict_reason = (
        "partial_missing_bars" if pending_recompute is False and partial and index % 7 == 0
        else "partial_window"
        if partial
        else None
    )
    loose_return = round(2.5 + math.sin(index) * 4, 2)
    strict_return = round(3.2 + math.cos(index / 2) * 4, 2) if strict_completed else None
    strict_drawdown = round(-1.2 - (index % 3), 2) if strict_completed else None
    if strict_completed and index % 6 == 0:
        strict_drawdown = -5.0
    elif strict_completed and index % 6 == 1:
        strict_drawdown = -6.0
    score = round(88 - (index % 6) * 4 + math.sin(index) * 1.5, 1)
    SELECTION_ROWS.append(
        {
            "source": "v2",
            "trade_date": trade_date,
            "code": code,
            "name": f"样例龙{chr(65 + index % 5)}",
            "scan_id": f"v2_{trade_date.replace('-', '')}_top5",
            "rank": (index % 5) + 1,
            "composite_score": score,
            "board_count": (index % 4) + 1,
            "open_px": 10.2,
            "close_px": 11.0,
            "high_px": 11.5,
            "low_px": 9.9,
            "pct": 10.0,
            "turnover_rate": 12.5,
            "amount": 5.2e8,
            "market_cap": 8.9e9,
            "concepts": ["示例概念", "算力"],
            "report_text": "仅用于隔离界面测试的报告样例",
            "is_true_dragon": index % 4 != 2,
            "buy_date": trade_date,
            "buy_price": 10.1,
            "max_return_5d": loose_return,
            "max_drawdown_5d": round(-1.5 - (index % 3), 2),
            "max_return_hold_days": 3 if index % 2 == 0 else 4,
            "review_status": "completed" if (index % 5 != 4) else "pending",
            "version": "0.8.4",
            "strict_buy_date": trade_date,
            "strict_buy_price": 10.0,
            "strict_max_return_5d": strict_return,
            "strict_max_drawdown_5d": strict_drawdown,
            "strict_max_return_hold_days": 3 if strict_completed else None,
            "strict_review_status": strict_status,
            "strict_review_reason": strict_reason,
            "strict_reviewed": strict_status is not None,
            "strict_tradable_open": {
                "status": "completed" if strict_completed else "cannot_evaluate",
                "reason": None if strict_completed else "immature",
                "entry_date": trade_date,
                "entry_price": 10.0,
                "horizons": {
                    "1": {"status": "completed" if strict_completed else "immature", "net_return_pct": strict_return},
                    "3": {"status": "completed" if strict_completed else "immature", "net_return_pct": strict_return},
                    "5": {"status": "completed" if strict_completed else "immature", "net_return_pct": strict_return},
                },
            },
            "derived_status": (
                "pending_recompute" if pending_recompute else strict_status or "pending"
            ),
        }
    )


def selection_summary(rows):
    """直接复用后端 summarize_review_rows，保持真实字段与 0-100 口径。"""
    return summarize_review_rows(rows, source="v2", include_derived_counts=True)

def with_caliber_status(rows, caliber):
    """与后端一致：宽松 derived_status 取 review_status，严格取严格侧派生状态。"""
    if caliber != "loose":
        return rows
    return [{**row, "derived_status": row["review_status"]} for row in rows]


def make_account_sample(rid: int):
    snapshots, benchmark, trades, positions, events = [], [], [], [], []
    cash = peak = prev = 100000.0
    start = RECENT_DAYS[-80]
    end = RECENT_DAYS[-1]
    gains = [3, 5, -2, 6, 4, -1, 3, -5, -6, -4, 2, 5, 4, -2, 3, 4] if rid == 2 else [1, -2, 1, -3, 4, -1, 3, -3, -6, 5, -2, -5, -4, 2, 3, 1]
    for index, day in enumerate(RECENT_DAYS):
        j, t = divmod(index, 5)
        code = str(600100 + j)
        name = f"示例{chr(65 + j)}"
        reason = BUY_SIGNAL_CODES[j % len(BUY_SIGNAL_CODES)]
        gain = gains[j % len(gains)]
        price = 40 + gain * t / 4 + math.sin(t * math.pi / 2)
        qty = 2000 if t < 4 else 0
        if t in (0, 4):
            cash += (-1 if not t else 1) * price * 2000 - 30
            trades.append(
                {
                    "code": code,
                    "name": name,
                    "trade_date": day,
                    "side": "SELL" if t else "BUY",
                    "price": round(price, 2),
                    "qty": 2000,
                    "amount": round(price * 2000, 2),
                    "fee": 30,
                    "realized_pnl": round(gain * 2000 - 30, 2) if t else -30,
                    "cash_after": round(cash, 2),
                    "position_after": qty,
                    "reason_code": reason if not t else "hard_stop_loss",
                    "reason_text": f"示例买点 {reason}" if not t else "示例离场",
                    "signal": {},
                }
            )
        if t == 4:
            entry_day = RECENT_DAYS[index - 4]
            realized_pnl = round(gain * 2000 - 60, 2)
            positions.append(
                {
                    "code": code,
                    "name": name,
                    "entry_date": entry_day,
                    "exit_date": day,
                    "entry_price": 40,
                    "exit_price": round(price, 2),
                    "qty": 2000,
                    "entry_reason_code": reason,
                    "exit_reason_code": "hard_stop_loss" if gain < 0 else "trailing_take_profit",
                    "entry_signal": {},
                    "exit_signal": {},
                    "hold_days": 4,
                    "realized_return": round((gain * 2000 - 60) / 80030 * 100, 2),
                    "realized_pnl": realized_pnl,
                    "period_pnl": realized_pnl,
                    "status": "closed",
                    "post_exit_max_return": None,
                    "post_exit_max_drawdown": None,
                    "post_exit_window_days": None,
                }
            )
        equity = cash + price * qty
        peak = max(peak, equity)
        snapshots.append(
            {
                "trade_date": day,
                "cash": round(cash, 2),
                "market_value": round(price * qty, 2),
                "total_equity": round(equity, 2),
                "daily_return": round((equity / prev - 1) * 100, 4),
                "cumulative_return": round((equity / 100000 - 1) * 100, 4),
                "drawdown": round((equity / peak - 1) * 100, 4),
                "position_code": code if qty else "",
                "position_name": name if qty else "",
                "position_qty": qty,
                "position_cost": 40 if qty else None,
                "position_market_price": round(price, 2) if qty else None,
                "position_unrealized_return": round((price / 40 - 1) * 100, 2) if qty else None,
            }
        )
        prev = equity
        pct = 0.09 * index + math.sin(index / 4) * 2
        if rid == 1:
            pct = 0.06 * index + math.cos(index / 5) * 1.2
        benchmark.append(
            {
                "trade_date": day,
                "close": round(3000 * (1 + pct / 100), 2),
                "total_equity": round(100000 * (1 + pct / 100), 2),
                "cumulative_return": round(pct, 4),
            }
        )
        events.append(
            {
                "code": code,
                "name": name,
                "event_date": day,
                "event_type": "BUY" if not t else "SELL" if t == 4 else "HOLD",
                "title": "示例决策",
                "detail": "仅用于界面隔离检查的决策说明",
                "reason_code": reason if not t else "hard_stop_loss",
                "cash": round(cash, 2),
                "total_equity": round(equity, 2),
                "signal": {},
            }
        )
    strategy_name = "user:sample_alpha" if rid == 2 else "builtin:bs_optimized"
    # 样例首日从期初权益附近开始，让最大回撤前高在本段内可定位（纯计算边界另有单测）。
    snapshots[0]["total_equity"] = 100000.0
    snapshots[0]["drawdown"] = 0.0
    run = {
        "id": rid,
        "source": "v2",
        "display_name": "示例回测 · " + ("方案甲" if rid == 2 else "方案乙"),
        "strategy_name": strategy_name,
        "strategy_params": {"param_a": 1 if rid == 2 else 2, "max_position_pct": 25},
        "date_from": start,
        "date_to": end,
        "initial_cash": 100000,
        "base_equity": None,
        "final_equity": snapshots[-1]["total_equity"],
        "total_return": snapshots[-1]["cumulative_return"],
        "max_drawdown": min(row["drawdown"] for row in snapshots),
        "trade_count": len(trades),
        "win_rate": None,
        "created_at": f"{TODAY.isoformat()}T10:00:00",
        "base_run_id": None,
        "start_equity": 100000,
        "start_positions": [],
        "start_state_recorded": True,
        "start_peak_equity": 100000,
        "start_cash": 100000,
        "start_realized_pnl": 0,
        "run_meta": {
            "data_quality": "strict_5min",
            "ranking_mode": "mixed",
            "fallback_days": 0,
            # 真实 run_meta 形状：冻结身份在 strategy_ref，不存在顶层 strategy_version。
            "strategy_ref": {
                "schema_version": 1,
                "strategy_id": strategy_name,
                "snapshot_id": f"snap-{rid}-20261226a",
                "params_hash": f"params-{rid}-abcdef12",
                "toolkit_version": "1.2.3",
                "sdk_version": 1,
                "reproducibility": "frozen",
                "params": {
                    "param_a": 1 if rid == 2 else 2,
                    "max_position_pct": 25,
                },
            },
        },
    }
    summary = metrics_from_rows(run, snapshots, trades, positions)
    run["win_rate"] = summary["win_rate"]
    stats = entry_reason_stats(
        positions, 100000, start_equity=100000, ledger=period_ledger(run, snapshots, trades)
    )
    return {
        "run": run,
        "snapshots": {"data": snapshots},
        "trades": {"data": trades},
        "positions": {"data": positions, "stats": stats},
        "benchmark": {"data": benchmark, "code": "SH000001", "name": "上证指数"},
        "summary": {"data": summary, "run": run},
        "events": {"data": events},
    }


ACCOUNT = {rid: make_account_sample(rid) for rid in (2, 1)}

# 额外契约样例：run 4 首日权益与期初现金不同（验证同起点基准归一）；
# run 5 全期持平（验证 0 回撤无虚构事件与 summary sharpe=null 不可算）。
ACCOUNT[4] = copy.deepcopy(ACCOUNT[2])
ACCOUNT[4]["run"].update(
    {
        "id": 4,
        "display_name": "超长策略名称 · 移动端不裁切验证示例批次",
    }
)
ACCOUNT[4]["run"]["run_meta"]["strategy_ref"].update(
    {"snapshot_id": "snap-4-20261226a", "params_hash": "params-4-abcdef12"}
)
ACCOUNT[4]["snapshots"]["data"][0]["cash"] = round(
    ACCOUNT[4]["snapshots"]["data"][0]["cash"] + 500, 2
)
ACCOUNT[4]["snapshots"]["data"][0]["total_equity"] = 100500.0
ACCOUNT[4]["snapshots"]["data"][0]["daily_return"] = 0.5
ACCOUNT[4]["snapshots"]["data"][0]["cumulative_return"] = 0.5
ACCOUNT[4]["snapshots"]["data"][0]["drawdown"] = 0.0
ACCOUNT[4]["run"]["final_equity"] = ACCOUNT[4]["snapshots"]["data"][-1]["total_equity"]
_s4 = metrics_from_rows(
    ACCOUNT[4]["run"],
    ACCOUNT[4]["snapshots"]["data"],
    ACCOUNT[4]["trades"]["data"],
    ACCOUNT[4]["positions"]["data"],
)
ACCOUNT[4]["run"].update(
    {
        "total_return": _s4["total_return"],
        "max_drawdown": _s4["max_drawdown"],
        "win_rate": _s4["win_rate"],
    }
)
# 明确 summary sharpe=null：即使快照波动可本地重算，也必须显示不可算。
_s4["sharpe"] = None
ACCOUNT[4]["summary"] = {"data": _s4, "run": ACCOUNT[4]["run"]}
_snaps4 = ACCOUNT[4]["snapshots"]["data"]
_trades4 = ACCOUNT[4]["trades"]["data"]
ACCOUNT[4]["positions"]["stats"] = entry_reason_stats(
    ACCOUNT[4]["positions"]["data"],
    100000,
    start_equity=100000,
    ledger=period_ledger(ACCOUNT[4]["run"], _snaps4, _trades4),
)

ACCOUNT[5] = copy.deepcopy(ACCOUNT[2])
ACCOUNT[5]["run"].update(
    {
        "id": 5,
        "display_name": "示例回测 · 持平无回撤",
        "trade_count": 0,
        "total_return": 0.0,
        "max_drawdown": 0.0,
        "final_equity": 100000.0,
        "win_rate": None,
    }
)
ACCOUNT[5]["run"]["run_meta"]["strategy_ref"].update(
    {"snapshot_id": "snap-5-20261226a", "params_hash": "params-5-abcdef12"}
)
for _row in ACCOUNT[5]["snapshots"]["data"]:
    _row.update(
        {
            "cash": 100000.0,
            "market_value": 0.0,
            "total_equity": 100000.0,
            "daily_return": 0.0,
            "cumulative_return": 0.0,
            "drawdown": 0.0,
            "position_code": "",
            "position_name": "",
            "position_qty": 0,
            "position_cost": None,
            "position_market_price": None,
            "position_unrealized_return": None,
        }
    )
ACCOUNT[5]["trades"] = {"data": []}
ACCOUNT[5]["positions"] = {"data": [], "stats": entry_reason_stats([], 100000, start_equity=100000, ledger=period_ledger(ACCOUNT[5]["run"], ACCOUNT[5]["snapshots"]["data"], []))}
ACCOUNT[5]["events"] = {"data": []}
_s5 = metrics_from_rows(ACCOUNT[5]["run"], ACCOUNT[5]["snapshots"]["data"], [], [])
_s5["sharpe"] = None
ACCOUNT[5]["summary"] = {"data": _s5, "run": ACCOUNT[5]["run"]}
ACCOUNT[5]["run"]["total_return"] = _s5["total_return"]
ACCOUNT[5]["run"]["max_drawdown"] = _s5["max_drawdown"]
ACCOUNT[5]["run"]["win_rate"] = _s5["win_rate"]


def many_runs_list():
    rows = []
    for rid in range(25, 0, -1):
        if rid in ACCOUNT:
            rows.append(ACCOUNT[rid]["run"])
        else:
            run = copy.deepcopy(ACCOUNT[2]["run"])
            run.update(
                {
                    "id": rid,
                    "display_name": f"示例回测 · 批次 #{rid}",
                    "strategy_name": "user:sample_alpha" if rid % 2 == 0 else "builtin:bs_optimized",
                }
            )
            rows.append(run)
    return rows

EXPERIMENT_REPORT = {
    "status": "evaluated",
    "experiment_version": "account_experiment_v3",
    "period": {"date_from": RECENT_DAYS[-80], "date_to": RECENT_DAYS[-1]},
    "frozen": {"market_basis": "local_daily_bars_no_intraday", "strategy_ref": {"strategy_id": "user:sample_alpha"}},
    "upstream": {"candidate_universe_sha256": "f" * 64},
    "user_strategy_note": "该基准 run 使用用户 workspace 策略；内建卖出规则消融不改变用户策略逻辑，仅做时间切分与成本压力评估。",
    "split_seed_policy": "independent_restart_from_period_start",
    "selected": "drop_divergence_buy",
    "caveats": [
        "对照实验只做描述性比较，不自动推广参数、不写回生产策略",
        "行情的本地快照为日 K 兜底（无分时），与实时盘中撮合口径不同",
    ],
    "variants": {
        "baseline": {
            "label": "基线（冻结参数）",
            "status": "evaluated",
            "validation": {"total_return": 3.0, "max_drawdown": -5.0, "closed_count": 12, "sharpe": 0.4},
            "test": {"total_return": 1.2, "max_drawdown": -4.5, "closed_count": 10, "sharpe": 0.2},
            "stress_test": {"total_return": -1.2, "max_drawdown": -7.0, "closed_count": 10},
        },
        "drop_divergence_buy": {
            "label": "关闭分歧买点",
            "status": "evaluated",
            "validation": {"total_return": 9.0, "max_drawdown": -6.0, "closed_count": 15, "sharpe": 0.8},
            "diff_vs_baseline_validation": 6.0,
            "test": {"total_return": 2.5, "max_drawdown": -5.5, "closed_count": 11, "sharpe": 0.5},
            "diff_vs_baseline_test": 1.3,
            "stress_test": {"total_return": -2.2, "max_drawdown": -8.0, "closed_count": 11},
        },
        "missing_test": {
            "label": "缺测变体",
            "status": "evaluated",
            "validation": {"total_return": 7.0, "max_drawdown": -4.0, "closed_count": 13},
            "diff_vs_baseline_validation": 4.0,
            "test": {"status": "no_holdout", "reason": "无独立测试期"},
            "stress_test": {"status": "insufficient_data", "reason": "成本数据不足"},
            "diff_vs_baseline_test": None,
        },
        "same": {
            "label": "相同参数",
            "status": "no_change",
            "reason": "与冻结 baseline 参数相同，无可消融差异",
        },
        "weak": {
            "label": "证据不足变体",
            "status": "insufficient_evidence",
            "reason": "validation closed < 10",
        },
        "factor_gate": {
            "label": "因子门禁失败变体",
            "status": "insufficient_data",
            "reason": "factor_model_missing: 无冻结模型快照",
        },
    },
}

STATE = {
    "empty_selection": False,
    "empty_runs": False,
    "requests": [],
    "increment_posts": [],
    "experiment_posts": [],
    "snapshot_gets": {1: 0, 2: 0, 4: 0, 5: 0},
    "many_runs": False,
    "extra_runs": False,
    "sparse_quality": False,
    "no_rejected": False,
    "fail_benchmark_once": 0,
    "fail_positions_once": 0,
    "fail_events_once": 0,
    "fail_dragons_count": 0,
    "fail_runs_count": 0,
    "ledger_demo": False,
    "run_list_queries": [],
    "tdx_history_calls": 0,
    "mismatch_data_version_once": False,
    "analysis_unavailable": False,
}


def selection_rows_for_query(query):
    if STATE["empty_selection"]:
        return []
    date_from = (query.get("date_from") or [""])[0]
    date_to = (query.get("date_to") or [""])[0]
    rows = SELECTION_ROWS
    if date_from:
        rows = [row for row in rows if row["trade_date"] >= date_from]
    if date_to:
        rows = [row for row in rows if row["trade_date"] <= date_to]
    caliber = (query.get("review_caliber") or ["strict"])[0]
    return with_caliber_status(rows, caliber)


def handle_route(route):
    request = route.request
    url = urlsplit(request.url)
    path = url.path
    if request.method != "GET" and not request.url.startswith(ORIGIN):
        # POST/DELETE 只允许同源 mock 端点，绝不外联。
        print("BLOCKED EXTERNAL", request.method, request.url)
        route.abort()
        return
    if path.startswith("/api/"):
        return handle_api(route, request, url, path)
    if request.method == "GET" and path.startswith("/assets/"):
        resp = CLIENT.get(path)
        route.fulfill(status=resp.status_code, body=resp.content, content_type=resp.headers.get("content-type", "application/octet-stream"))
        return
    if request.method == "GET":
        resp = CLIENT.get(path + (("?" + url.query) if url.query else ""), headers={"accept": request.headers.get("accept", "*/*")})
        route.fulfill(status=resp.status_code, body=resp.content, content_type=resp.headers.get("content-type", "text/html"))
        return
    print("BLOCKED", request.method, request.url)
    route.abort()


def handle_api(route, request, url, path):
    query = parse_qs(url.query)
    method = request.method
    if method == "POST" and path == "/api/account/runs/incremental":
        STATE["increment_posts"].append(json.loads(request.post_data or "{}"))
        route.fulfill(status=201, json={"data": ACCOUNT[2]["run"], "run_id": 2})
        return
    if method == "POST" and path == "/api/account/experiments":
        payload = json.loads(request.post_data or "{}")
        STATE["experiment_posts"].append(payload)
        route.fulfill(status=201, json={"data": EXPERIMENT_REPORT})
        return
    if method != "GET":
        print("BLOCKED API", method, path)
        route.abort()
        return
    if path == "/api/meta":
        route.fulfill(json={"version": "0.8.4-test"})
        return
    if path == "/api/research/scan-quality":
        STATE["requests"].append({"path": path, "query": query})
        if STATE["empty_selection"]:
            route.fulfill(json=empty_quality())
            return
        if STATE["sparse_quality"]:
            payload = sparse_quality()
        elif STATE["no_rejected"]:
            payload = no_rejected_quality()
        else:
            payload = {**QUALITY}
        payload = attach_horizon_views(copy.deepcopy(payload))
        payload["date_from"] = (query.get("date_from") or [""])[0]
        payload["date_to"] = (query.get("date_to") or [""])[0]
        route.fulfill(json=payload)
        return
    if path == "/api/dragons/trade-dates":
        if STATE["empty_selection"]:
            route.fulfill(json={"data": [], "count": 0})
            return
        by_date = {}
        for row in SELECTION_ROWS:
            by_date.setdefault(row["trade_date"], []).append(row)
        entries = []
        for day in sorted(by_date, reverse=True)[:5]:
            items = [
                {
                    "code": row["code"],
                    "name": row["name"],
                    "rank": row["rank"],
                    "composite_score": row["composite_score"],
                    "is_true_dragon": row["is_true_dragon"],
                }
                for row in by_date[day]
            ]
            entries.append({"trade_date": day, "count": len(items), "preview": items[:3], "items": items})
        route.fulfill(json={"data": entries, "count": len(entries)})
        return
    if path == "/api/dragons":
        STATE["requests"].append({"path": path, "query": query})
        if STATE["fail_dragons_count"] > 0:
            STATE["fail_dragons_count"] -= 1
            route.fulfill(status=500, json={"error": "mock dragons failure"})
            return
        rows = selection_rows_for_query(query)
        summary = selection_summary(rows)
        if not rows:
            summary.update(
                {
                    "total": 0,
                    "completed": 0,
                    "pending": 0,
                    "avg_return": None,
                    "win_rate": None,
                    "avg_return_strict": None,
                    "win_rate_loose": None,
                    "win_rate_strict": None,
                    "win_rate_loose_n": 0,
                    "win_rate_strict_n": 0,
                    "derived_completed": 0,
                    "derived_pending": 0,
                    "best_stock_code": None,
                    "best_stock_name": None,
                    "best_return": None,
                    "best_stock_code_strict": None,
                    "best_stock_name_strict": None,
                    "best_return_strict": None,
                }
            )
        caliber = (query.get("review_caliber") or ["strict"])[0]
        response = {"data": rows, "count": len(rows), "summary": summary,
                    "coverage": selection_summary(with_caliber_status(SELECTION_ROWS, caliber))}
        include_analysis = (query.get("include_analysis") or ["0"])[0].lower() in (
            "1", "true", "yes", "on")
        if include_analysis:
            friendly = {}
            for key, api_key in (
                ("code", "code"), ("name", "name"),
                ("date_from", "date_from"), ("date_to", "date_to"),
            ):
                value = (query.get(key) or [""])[0]
                if value:
                    friendly[api_key] = value
            for key in ("score_min", "score_max", "return_min", "return_max",
                        "drawdown_min", "drawdown_max"):
                value = (query.get(key) or [""])[0]
                if value:
                    try:
                        friendly[key] = float(value)
                    except ValueError:
                        pass
            for key in ("version_min", "version_max"):
                value = (query.get(key) or [""])[0]
                if value:
                    friendly[key] = value
            response["analysis"] = build_selection_analysis(
                rows, caliber, summary=summary,
                date_from=(query.get("date_from") or [None])[0],
                date_to=(query.get("date_to") or [None])[0],
                filters=friendly,
            )
        route.fulfill(json=response)
        return
    if path.startswith("/api/dragons/"):
        parts = path.split("/")
        if parts[-1] == "performance":
            date, code = parts[-3], parts[-2]
            route.fulfill(
                json={
                    "trade_date": date,
                    "code": code,
                    "caliber": "loose",
                    "status": "ok",
                    "as_of": RECENT_DAYS[-1],
                    "buy_date": date,
                    "buy_price": 10.0,
                    "max_return_since_entry": 8.5,
                    "max_drawdown_since_entry": -2.1,
                    "peak_date": date,
                    "latest_bar_date": RECENT_DAYS[-1],
                    "bars_in_window": 6,
                    "bars_after_entry": 5,
                    "error": None,
                }
            )
            return
        if len(parts) >= 5:
            date, code = parts[-2], parts[-1]
            row = next((item for item in SELECTION_ROWS if item["trade_date"] == date and item["code"] == code), SELECTION_ROWS[0])
            route.fulfill(
                json={
                    **row,
                    "caliber": (query.get("caliber") or ["strict"])[0],
                    "quote": {
                        "open": row["open_px"],
                        "close": row["close_px"],
                        "high": row["high_px"],
                        "low": row["low_px"],
                        "pct": row["pct"],
                        "turnover_rate": row["turnover_rate"],
                        "amount": row["amount"],
                        "market_cap": row["market_cap"],
                    },
                    "review_loose": {
                        "buy_date": row["buy_date"],
                        "buy_price": row["buy_price"],
                        "max_return_5d": row["max_return_5d"],
                        "max_drawdown_5d": row["max_drawdown_5d"],
                        "max_return_hold_days": row["max_return_hold_days"],
                        "review_status": row["review_status"],
                    },
                    "review_strict": {
                        "buy_date": row["strict_buy_date"],
                        "buy_price": row["strict_buy_price"],
                        "max_return_5d": row["strict_max_return_5d"],
                        "max_drawdown_5d": row["strict_max_drawdown_5d"],
                        "max_return_hold_days": row["strict_max_return_hold_days"],
                        "review_status": row["strict_review_status"],
                    },
                    "dims": {"drive": 80, "leadership": 75, "anti_drop": 70, "liquidity": 65, "absorption": 60},
                    "dims_source": "scan_stocks",
                    "reject_reason": None,
                }
            )
            return
    if path == "/api/review/jobs/status":
        route.fulfill(json={"state": "idle", "last_run": None})
        return
    if path == "/api/research/account-analysis":
        STATE["requests"].append({"path": path, "query": query})
        rid = int((query.get("run_id") or ["2"])[0])
        compare_raw = (query.get("compare_run_id") or [""])[0]
        compare_id = int(compare_raw) if compare_raw else None
        source = (query.get("benchmark_source") or ["local"])[0]
        include_raw = (query.get("include_raw") or ["true"])[0].lower() not in (
            "0", "false", "no", "off")
        if rid not in ACCOUNT:
            route.fulfill(json={
                "schema_version": "research_v1", "ok": True,
                "command": "research account",
                "request": {"run_id": rid, "view": "analysis",
                            "compare_run_id": compare_id,
                            "benchmark_source": source},
                "data": {
                    "analysis_version": "account_analysis_v1",
                    "run_id": rid, "available": False,
                    "empty_reason": "run_not_found", "run": None,
                    "summary": None, "monthlyReturns": [],
                    "drawdownEpisode": {}, "benchmark": {},
                    "contribution": {"highlights": {}, "ranking": []},
                    "groups": {"buy": [], "sell": [], "hold": [], "stock": []},
                    "groupDrilldowns": {},
                    "diagnosis": {"topNegativeBuyGroup": None},
                    "comparison": None, "comparisonMeta": None,
                    "coverage": {}, "units": {}, "warnings": [],
                    "meta": {"data_quality": "degraded"},
                },
                "meta": {"data_quality": "degraded",
                         "empty_reason": "run_not_found"},
                "warnings": [], "error": None,
            })
            return
        if include_raw:
            STATE["snapshot_gets"][rid] = STATE["snapshot_gets"].get(rid, 0) + 1
        if STATE["analysis_unavailable"] and rid == 2:
            missing_data = build_missing_run_analysis(
                rid, "schema_mismatch", benchmark_source=source)
            route.fulfill(json={
                "schema_version": "research_v1", "ok": True,
                "command": "research account",
                "request": {"run_id": rid, "view": "analysis",
                            "compare_run_id": compare_id,
                            "benchmark_source": source},
                "data": missing_data,
                "meta": {"data_quality": "degraded",
                         "empty_reason": "schema_mismatch",
                         "benchmark_source": source},
                "warnings": ["模拟分析不可用"],
                "error": None,
            })
            return
        sample = ACCOUNT[rid]
        compare_bundle = None
        if compare_id is not None:
            other = ACCOUNT.get(compare_id)
            compare_bundle = {
                "run_id": compare_id,
                "run": copy.deepcopy(other["run"]) if other else None,
                "snapshots": copy.deepcopy(other["snapshots"]["data"]) if other else [],
                "trades": copy.deepcopy(other["trades"]["data"]) if other else [],
                "positions": copy.deepcopy(other["positions"]["data"]) if other else [],
                "reason": None if other else "run_not_found",
            }

        class _FixtureProvider:
            def __init__(self, points):
                self.points = points

            def get_kline(self, code, days=120, fq_type="normal"):
                raise AssertionError("历史基准读取应使用 get_kline_history")

            def get_kline_history(self, code, *, days, fq_type="normal",
                                  end_date=None):
                import types

                STATE["tdx_history_calls"] += 1
                tz = dt.timezone(dt.timedelta(hours=8))
                out = []
                for point in self.points:
                    if end_date and point["trade_date"] > end_date:
                        continue
                    stamp = dt.datetime.strptime(
                        point["trade_date"], "%Y-%m-%d").replace(
                            tzinfo=tz).timestamp() * 1000
                    out.append(types.SimpleNamespace(
                        timestamp=int(stamp), close=point["close"]))
                return types.SimpleNamespace(
                    status="ok" if out else "empty", bars=out,
                    error=None, requested_count=days, end_date=end_date)

        def provider_factory():
            if source == "tdx" and STATE["fail_benchmark_once"] > 0:
                STATE["fail_benchmark_once"] -= 1
                raise RuntimeError("mock benchmark failure")
            return _FixtureProvider(sample["benchmark"]["data"])

        data = build_account_analysis_bundle(
            run=copy.deepcopy(sample["run"]),
            snapshots=copy.deepcopy(sample["snapshots"]["data"]),
            trades=copy.deepcopy(sample["trades"]["data"]),
            positions=copy.deepcopy(sample["positions"]["data"]),
            events=copy.deepcopy(sample["events"]["data"]),
            evaluation=evaluation_module,
            benchmark_source=source,
            benchmark_provider_factory=(
                provider_factory if source == "tdx" else None),
            compare_bundle=compare_bundle,
        )
        # Preserve fixture-local summary overrides (e.g. sharpe=null on run 4/5)
        # and the ledger drilldown demo rows injected on run 2.
        summary = copy.deepcopy(sample["summary"]["data"])
        if STATE["ledger_demo"] and rid == 2:
            ledger = summary.get("ledger_rows") or []
            ledger.extend([
                {"code": "600199", "entry_reason_code": "buy_open_ma5_pullback",
                 "entry_date": "2026-01-02", "start_qty": 1000,
                 "start_value": 10000.0, "buy_qty": 0, "buy_cost": 0.0,
                 "sell_qty": 400, "sell_net": 4400.0, "end_qty": 600,
                 "end_value": 7200.0, "period_pnl": 1600.0,
                 "realized_part": 400.0, "unrealized_part": 1200.0,
                 "inherited": True, "status": "open"},
                {"code": "600188", "entry_reason_code": "buy_open_ma5_pullback",
                 "entry_date": "2026-01-05", "start_qty": 0,
                 "start_value": 0.0, "buy_qty": 500, "buy_cost": 5050.0,
                 "sell_qty": 0, "sell_net": 0.0, "end_qty": 500,
                 "end_value": 5400.0, "period_pnl": 350.0,
                 "realized_part": 0.0, "unrealized_part": 350.0,
                 "inherited": False, "status": "open"},
            ])
            summary["ledger_rows"] = ledger
        data["summary"] = summary
        data["positionStats"] = copy.deepcopy(sample["positions"]["stats"])
        if not include_raw:
            for key in ("snapshots", "trades", "positions", "events",
                        "positionStats", "groupDrilldowns"):
                data.pop(key, None)
            summary = data.get("summary")
            if isinstance(summary, dict):
                data["summary"] = {
                    key: value for key, value in summary.items()
                    if key != "ledger_rows"
                }
            if source == "tdx" and STATE["mismatch_data_version_once"]:
                STATE["mismatch_data_version_once"] = False
                data["data_version"] = "sha256:stale-version-for-race-check"
        route.fulfill(json={
            "schema_version": "research_v1", "ok": True,
            "command": "research account",
            "request": {"run_id": rid, "view": "analysis",
                        "compare_run_id": compare_id,
                        "benchmark_source": source},
            "data": data,
            "meta": {
                "data_quality": data["meta"]["data_quality"],
                "empty_reason": data.get("empty_reason"),
                "returned": 1, "truncated": False, "next_cursor": None,
                "analysis_version": "account_analysis_v1",
                "benchmark_source": source,
                "include_raw": include_raw,
            },
            "warnings": data.get("warnings") or [],
            "error": None,
        })
        return
    if path == "/api/account/runs":
        if STATE["fail_runs_count"] > 0:
            STATE["fail_runs_count"] -= 1
            route.fulfill(status=500, json={"error": "mock runs failure"})
            return
        if STATE["empty_runs"]:
            route.fulfill(json={"data": [], "count": 0})
            return
        try:
            limit = int((query.get("limit") or ["20"])[0])
        except ValueError:
            limit = 20
        STATE["run_list_queries"].append({"limit": limit, "raw": url.query})
        if STATE["many_runs"]:
            runs = many_runs_list()
        elif STATE["extra_runs"]:
            runs = [ACCOUNT[5]["run"], ACCOUNT[4]["run"], ACCOUNT[2]["run"], ACCOUNT[1]["run"]]
        else:
            runs = [ACCOUNT[2]["run"], ACCOUNT[1]["run"]]
        runs = runs[:limit]
        route.fulfill(json={"data": runs, "count": len(runs)})
        return
    if path == "/api/account/snapshots":
        rid = int((query.get("run_id") or ["2"])[0])
        if rid not in ACCOUNT:
            route.fulfill(status=404, json={"error": "run not found"})
            return
        STATE["snapshot_gets"][rid] = STATE["snapshot_gets"].get(rid, 0) + 1
        route.fulfill(json=ACCOUNT[rid]["snapshots"])
        return
    if path == "/api/account/trades":
        rid = int((query.get("run_id") or ["2"])[0])
        if rid not in ACCOUNT:
            route.fulfill(status=404, json={"error": "run not found"})
            return
        route.fulfill(json=ACCOUNT[rid]["trades"])
        return
    if path == "/api/account/positions":
        rid = int((query.get("run_id") or ["2"])[0])
        if rid not in ACCOUNT:
            route.fulfill(status=404, json={"error": "run not found"})
            return
        if STATE["fail_positions_once"] > 0:
            STATE["fail_positions_once"] -= 1
            route.fulfill(status=500, json={"error": "mock positions failure"})
            return
        route.fulfill(json=ACCOUNT[rid]["positions"])
        return
    if path == "/api/account/summary":
        rid = int((query.get("run_id") or ["2"])[0])
        if rid not in ACCOUNT:
            route.fulfill(status=404, json={"error": "run not found"})
            return
        if STATE["ledger_demo"] and rid == 2:
            payload = copy.deepcopy(ACCOUNT[2]["summary"])
            ledger = payload["data"].get("ledger_rows") or []
            ledger.extend(
                [
                    {
                        "code": "600199",
                        "entry_reason_code": "buy_open_ma5_pullback",
                        "entry_date": "2026-01-02",
                        "start_qty": 1000,
                        "start_value": 10000.0,
                        "buy_qty": 0,
                        "buy_cost": 0.0,
                        "sell_qty": 400,
                        "sell_net": 4400.0,
                        "end_qty": 600,
                        "end_value": 7200.0,
                        "period_pnl": 1600.0,
                        "realized_part": 400.0,
                        "unrealized_part": 1200.0,
                        "inherited": True,
                        "status": "open",
                    },
                    {
                        "code": "600188",
                        "entry_reason_code": "buy_open_ma5_pullback",
                        "entry_date": "2026-01-05",
                        "start_qty": 0,
                        "start_value": 0.0,
                        "buy_qty": 500,
                        "buy_cost": 5050.0,
                        "sell_qty": 0,
                        "sell_net": 0.0,
                        "end_qty": 500,
                        "end_value": 5400.0,
                        "period_pnl": 350.0,
                        "realized_part": 0.0,
                        "unrealized_part": 350.0,
                        "inherited": False,
                        "status": "open",
                    },
                ]
            )
            payload["data"]["ledger_rows"] = ledger
            route.fulfill(json=payload)
            return
        route.fulfill(json=ACCOUNT[rid]["summary"])
        return
    if path == "/api/account/benchmark":
        rid = int((query.get("run_id") or ["2"])[0])
        if rid not in ACCOUNT:
            route.fulfill(status=404, json={"error": "run not found"})
            return
        if STATE["fail_benchmark_once"] > 0:
            STATE["fail_benchmark_once"] -= 1
            route.fulfill(status=500, json={"error": "mock benchmark failure"})
            return
        route.fulfill(json=ACCOUNT[rid]["benchmark"])
        return
    if path == "/api/account/events":
        rid = int((query.get("run_id") or ["2"])[0])
        if rid not in ACCOUNT:
            route.fulfill(status=404, json={"error": "run not found"})
            return
        if STATE["fail_events_once"] > 0:
            STATE["fail_events_once"] -= 1
            route.fulfill(status=500, json={"error": "mock events failure"})
            return
        route.fulfill(json=ACCOUNT[rid]["events"])
        return
    if path == "/api/account/experiments":
        if STATE["empty_runs"]:
            route.fulfill(json={"data": []})
            return
        rid = int((query.get("run_id") or ["2"])[0])
        data = (
            [
                {
                    "id": 3,
                    "base_run_id": 2,
                    "created_at": f"{TODAY.isoformat()}T12:00:00",
                    "experiment_version": "account_experiment_v3",
                    "status": "evaluated",
                    "request": {},
                    "report": EXPERIMENT_REPORT,
                }
            ]
            if rid == 2
            else []
        )
        route.fulfill(json={"data": data})
        return
    if path == "/api/strategies":
        items = [
            {
                "id": "user:sample_alpha",
                "source": "user",
                "label": "示例用户策略",
                "sdk_version": 1,
                "description": "仅用于隔离界面测试",
                "entrypoint": "strategy.py",
                "parameters": {},
                "effective_parameters": {},
                "required_factors": [],
                "data_requirements": [],
                "valid": True,
                "current": True,
                "errors": [],
                "path": None,
                "source_fingerprint": "sample",
            },
            {
                "id": "builtin:bs_optimized",
                "source": "builtin",
                "label": "BS 优化",
                "sdk_version": 1,
                "description": "仅用于隔离界面测试",
                "entrypoint": None,
                "parameters": {},
                "effective_parameters": {},
                "required_factors": [],
                "data_requirements": [],
                "valid": True,
                "current": False,
                "errors": [],
                "path": None,
                "source_fingerprint": "sample",
            },
        ]
        route.fulfill(json={"workspace": None, "revision": 1, "current": "user:sample_alpha", "strategies": items})
        return
    if path == "/api/bs/overview":
        route.fulfill(json={"strategy": {"sell_rules": []}, "quality": "strict_5min", "summary": {}})
        return
    if path == "/api/bs/jobs/status":
        route.fulfill(json={"state": "idle", "last_run": None, "autogen_enabled": False})
        return
    if path == "/api/bs/buys":
        route.fulfill(json={"data": [], "summary": {}})
        return
    if path == "/api/bs/sells":
        route.fulfill(json={"data": [], "summary": {}})
        return
    print("UNHANDLED API", path)
    route.fulfill(status=404, json={"error": "unhandled mock"})


# ─── 浏览器断言 ─────────────────────────────────────────────────────────────


def page_metrics(page):
    return page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          clientWidth: document.documentElement.clientWidth,
          innerWidth: window.innerWidth,
          innerHeight: window.innerHeight,
          bodyScrollWidth: document.body.scrollWidth,
        })"""
    )


def assert_no_hscroll(page, label):
    metrics = page_metrics(page)
    check(
        metrics["scrollWidth"] <= metrics["innerWidth"] + 1 and metrics["bodyScrollWidth"] <= metrics["innerWidth"] + 1,
        f"{label} 无页面级横滚（doc={metrics['scrollWidth']} body={metrics['bodyScrollWidth']} vw={metrics['innerWidth']}）",
    )


def shot(page, name):
    page.evaluate("document.fonts.ready")
    page.screenshot(path=str(OUT / f"{name}.png"), animations="disabled")


def wait_idle(page, selector=None):
    page.wait_for_load_state("networkidle")
    if selector:
        page.locator(selector).first.wait_for(state="visible", timeout=8000)


def check_equity_hover_layout(page, label, first_trade_count=1):
    svg = page.locator('[aria-label^="账户权益与回撤曲线"] svg')
    detail = page.get_by_role("region", name="当日权益与交易")
    svg.scroll_into_view_if_needed()
    page.mouse.move(0, 0)

    def layout():
        return page.evaluate("""() => {
          const selectors = ['[aria-label="当日权益与交易"]',
            'section[aria-label="更多指标"]', 'section[aria-label="月度收益"]'];
          return selectors.flatMap(selector => {
            const rect = document.querySelector(selector).getBoundingClientRect();
            return [rect.top + window.scrollY, rect.height];
          });
        }""")

    def hover(index, trade_count):
        coords = svg.evaluate("""(svg, index) => {
          const points = [...svg.querySelector('[data-series="equity"]').getAttribute('d')
            .matchAll(/[ML]\\s+([-\\d.]+)\\s+([-\\d.]+)/g)];
          const point = svg.createSVGPoint();
          point.x = Number(points[index][1]);
          point.y = Number(points[index][2]);
          const screen = point.matrixTransform(svg.getScreenCTM());
          return [screen.x, screen.y];
        }""", index)
        page.mouse.move(*coords)
        page.wait_for_function("count => document.querySelector('[aria-label=\"当日权益与交易\"]').innerText.includes(`当日交易（${count} 笔）`)", arg=trade_count)
        return layout()

    page.wait_for_function("document.querySelector('[aria-label=\"当日权益与交易\"]').innerText.includes('鼠标悬停')")
    idle = layout()
    traded = hover(0, first_trade_count)
    if first_trade_count > 1:
        check(detail.evaluate("el => el.scrollHeight > el.clientHeight"), f"{label} 多笔交易在固定区内滚动")
        check(detail.evaluate("el => { el.scrollTop = el.scrollHeight; return el.scrollTop > 0; }"), f"{label} 可滚动查看末笔交易")
    empty = hover(1, 0)
    check(detail.evaluate("el => el.scrollTop === 0"), f"{label} 切换日期复位明细滚动")
    page.mouse.move(0, 0)
    page.wait_for_function("document.querySelector('[aria-label=\"当日权益与交易\"]').innerText.includes('鼠标悬停')")
    left = layout()
    check(all(abs(a - b) <= 1 for state in (traded, empty, left) for a, b in zip(idle, state)),
          f"{label} 悬停有/无交易及离开时明细和下方区域位置尺寸一致")


def set_delays(page, rules):
    page.evaluate(
        "rules => localStorage.setItem('dq.test.delays', JSON.stringify(rules))",
        rules,
    )


def clear_delays(page):
    page.evaluate("localStorage.removeItem('dq.test.delays')")


def selection_geometry(page):
    return page.evaluate(
        """() => {
          const rect = (el) => (el ? el.getBoundingClientRect().toJSON() : null);
          const summary = document.querySelector('section[aria-label="最终入榜龙头概览"]');
          const scan = document.querySelector('[data-testid="scan-quality-panel"]');
          const trend = document.querySelector('[data-testid="selection-trend"]');
          const filter = [...document.querySelectorAll('.selection-page-stack .panel')]
            .find(el => el.querySelector('select') && el.innerText.includes('筛选'));
          return {
            summary: rect(summary),
            scan: rect(scan),
            trend: rect(trend),
            filter: rect(filter),
            h1: rect(document.querySelector('h1')),
          };
        }"""
    )


def rect_delta(a, b, key):
    if not a or not b or a.get(key) is None or b.get(key) is None:
        return 9999.0
    return abs(float(a[key]) - float(b[key]))


def account_geometry(page):
    return page.evaluate(
        """() => {
          const rect = (el) => (el ? el.getBoundingClientRect().toJSON() : null);
          const chart = document.querySelector('.skeleton-chart')
            || document.querySelector('[aria-label^="账户权益与回撤曲线"] svg')
            || document.querySelector('[aria-label^="账户权益与回撤曲线"]');
          const chartRoot = document.querySelector('[aria-label^="账户权益与回撤曲线"]');
          const chartPanel = document.querySelector('.skeleton-chart')?.closest('section.panel')
            || chartRoot?.closest('section.panel');
          const tabs = document.querySelector('.account-tabs-skeleton') || document.querySelector('[role="tablist"]');
          return {
            h1: rect(document.querySelector('h1')),
            meta: rect(document.querySelector('.run-meta-bar')),
            tabs: rect(tabs),
            metrics: rect(document.querySelector('.metric-strip.account-metrics')),
            chart: rect(chart),
            chartPanel: rect(chartPanel),
            chartFooter: rect(chartPanel?.nextElementSibling),
          };
        }"""
    )


def locate_chrome():
    if ARGS.chrome:
        return ARGS.chrome
    mac = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if mac.exists():
        return str(mac)
    return None


def account_url(path: str) -> str:
    return ORIGIN + path


CHROME = locate_chrome()
print("Chrome:", CHROME or "playwright-default", flush=True)
print("Evidence dir:", OUT, flush=True)

with sync_playwright() as pw:
    launch_kwargs = {
        "headless": True,
        "args": [
            "--disable-background-networking",
            "--disable-component-update",
            "--no-first-run",
            "--disable-sync",
        ],
    }
    if CHROME:
        launch_kwargs["executable_path"] = CHROME
    browser = pw.chromium.launch(**launch_kwargs)
    context = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="light", locale="zh-CN", service_workers="block")
    context.add_init_script(
        """(() => {
          const nativeFetch = window.fetch.bind(window);
          window.fetch = async (input, init) => {
            try {
              const raw = window.localStorage.getItem("dq.test.delays");
              if (raw) {
                const rules = JSON.parse(raw);
                const url = typeof input === "string" ? input : (input && input.url) || String(input);
                const target = new URL(url, window.location.origin);
                const path = target.pathname;
                const fullPath = path + target.search;
                let delay = 0;
                const wildcardMatch = (pattern, text) => {
                  if (!pattern.includes("*")) return text === pattern;
                  const segments = pattern.split("*").filter(Boolean);
                  let from = 0;
                  for (let i = 0; i < segments.length; i++) {
                    const idx = text.indexOf(segments[i], from);
                    if (idx < 0) return false;
                    if (i === 0 && !pattern.startsWith("*") && idx !== 0) return false;
                    from = idx + segments[i].length;
                  }
                  if (!pattern.endsWith("*")) {
                    return text.endsWith(segments[segments.length - 1]);
                  }
                  return true;
                };
                for (const [pattern, ms] of Object.entries(rules || {})) {
                  const matched = wildcardMatch(pattern, fullPath)
                    || wildcardMatch(pattern, path);
                  if (matched) {
                    delay = Math.max(delay, Number(ms) || 0);
                  }
                }
                if (delay > 0) await new Promise((resolve) => setTimeout(resolve, delay));
              }
            } catch (_err) {}
            return nativeFetch(input, init);
          };
        })();"""
    )
    context.route("**/*", handle_route)
    page = context.new_page()
    page.set_default_timeout(6000)
    page_errors = []
    page.on("pageerror", lambda exc: (page_errors.append(str(exc)), print("PAGEERROR", exc, flush=True)))
    page.on("console", on_console_message)

    # 1) 选股策略：有数、首屏、1/3/5、分组、趋势、同期、跨中心
    page.goto(ORIGIN + "/", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check("选股策略" in page.locator("header.sticky").inner_text(), "顶栏含选股策略")
    check("操盘策略" in page.locator("header.sticky").inner_text(), "顶栏含操盘策略")
    check("研究工具" in page.locator("header.sticky").inner_text(), "顶栏含研究工具入口")
    check("通过组" in page.get_by_test_id("scan-quality-panel").inner_text(), "选股首屏扫描质量指标已渲染")
    check(page.locator('[data-testid="scan-quality-panel"] .group-chart').count() >= 1, "选股首屏分组条形图已渲染")
    check("覆盖缺口" not in page.get_by_test_id("scan-quality-panel").inner_text(), "有否决样本时主图不出现矛盾覆盖缺口")
    check("近 60 天" in page.locator("body").inner_text(), "默认近 60 天区间说明可见")
    check("最终入榜龙头 · 严格口径" in page.locator("body").inner_text(), "最终入榜默认严格口径")
    trend_initial = page.locator('section[aria-label="入榜表现趋势"]').inner_text()
    for token in ("命中率", "均最大潜在涨幅", "峰值前不利波动", "部分", "待重算"):
        check(token in trend_initial, f"入榜趋势显示 {token}")
    check("未成熟" not in trend_initial, "部分/待重算不再笼统混为未成熟")
    # 1/3/5 切换指标与有效样本分母变化
    # 首次进入若出现既有「增量回测说明」引导层，先按其设计关闭，避免遮挡后续交互。
    if page.get_by_role("button", name="我知道了").count():
        page.get_by_role("button", name="我知道了").click()
        page.wait_for_timeout(100)
    text_3 = page.get_by_test_id("scan-quality-panel").inner_text()
    page.get_by_role("button", name="1 日", exact=True).click()
    page.wait_for_timeout(150)
    text_1 = page.get_by_test_id("scan-quality-panel").inner_text()
    check(text_1 != text_3, "切换 1 日窗口指标与分母更新")
    page.get_by_role("button", name="5 日", exact=True).click()
    page.wait_for_timeout(150)
    text_5 = page.get_by_test_id("scan-quality-panel").inner_text()
    check(text_5 != text_1, "切换 5 日窗口指标与分母更新")
    check("主窗口中位数" not in text_5 and "当前 5 日窗口" in text_5, "非主窗口不混用主窗口额外指标")
    # 非主窗口点击分组后明细里也不得出现主窗口机会指标（F9）
    page.locator('[data-testid="scan-quality-panel"] .group-chart button.bar-row').first.click()
    page.wait_for_timeout(120)
    text_5_detail = page.get_by_test_id("scan-quality-panel").inner_text()
    check("主窗口机会指标" not in text_5_detail, "5 日窗口分组明细不混入主窗口机会指标")
    check("5 日窗口" in text_5_detail, "5 日窗口分组明细标明当前窗口")
    page.get_by_role("button", name="3 日", exact=True).click()
    page.wait_for_timeout(150)
    page.locator('[data-testid="scan-quality-panel"] .group-chart button.bar-row').first.click()
    wait_idle(page)
    panel_text = page.get_by_test_id("scan-quality-panel").inner_text()
    check("分组仅提供汇总" in panel_text, "分组点击显示汇总口径说明")
    check("主窗口中位数" in panel_text, "主窗口 3 日仍展示主窗口中位数与额外指标")
    check("覆盖缺口" not in panel_text, "默认有效否决样本不显示覆盖缺口")
    # 严格/宽松切换真实请求
    before_requests = len(STATE["requests"])
    # 标题随宽松/严格口径切换
    check("最终入榜龙头 · 严格口径" in page.locator("body").inner_text(), "严格口径标题正确")
    page.locator("section.panel").filter(has_text="最终入榜龙头").get_by_role("button", name="宽松口径").click()
    page.wait_for_load_state("networkidle")
    new_requests = STATE["requests"][before_requests:]
    check(
        any(req["path"] == "/api/dragons" and req["query"].get("review_caliber") == ["loose"] for req in new_requests),
        "切换宽松口径触发 review_caliber=loose 请求",
    )
    check("caliber=loose" in page.url, "口径写入 URL")
    page.get_by_text("最终入榜龙头 · 宽松口径").wait_for(timeout=4000)
    check("最终入榜龙头 · 宽松口径" in page.locator("body").inner_text(), "宽松口径标题同步切换")
    page.locator("section.panel").filter(has_text="最终入榜龙头").get_by_role("button", name="严格口径").click()
    page.wait_for_load_state("networkidle")
    check("caliber=strict" in page.url, "切回严格口径写入 URL")
    # 趋势到明细
    trend = page.locator('section[aria-label="入榜表现趋势"]')
    trend.locator("button.trend-row").first.click()
    page.wait_for_timeout(200)
    body_text = page.locator("body").inner_text()
    check("当前明细筛选" in body_text, "点击周/月趋势产生期间筛选")
    check("清除期间筛选" in body_text, "期间筛选提供清除入口")
    page.get_by_role("button", name="清除期间筛选").first.click()
    page.wait_for_timeout(100)
    # 同期回测
    page.get_by_role("button", name="查看同期回测").click()
    page.get_by_text("查看该同期回测").first.wait_for(timeout=6000)
    sync_panel = page.locator("#selection-sync-panel")
    check("实际覆盖" in sync_panel.inner_text(), "同期回测列出实际覆盖期")
    check("不能证明" in sync_panel.inner_text(), "同期回测说明日期重叠不能证明来源")
    sync_panel.get_by_text("查看该同期回测").first.click()
    page.wait_for_url("**/account?**run_id=2**")
    wait_idle(page, 'section[aria-label="历史批次对比"], section[aria-label="最大回撤区间"]')
    check("run_id=2" in page.url and "from=selection" in page.url, "同期跳转保留 run_id 与来源")
    # 返回选股恢复
    page.get_by_role("link", name="返回选股策略").click()
    page.wait_for_url(ORIGIN + "/**")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check("date_from=" in page.url and "from=account" in page.url, "返回选股保留同期日期与来源")
    check("来自操盘回测" in page.locator("body").inner_text(), "返回选股显示同期来源说明")

    # 状态默认 completed、客户端派生状态过滤、草稿不提前生效与重置
    page.set_viewport_size({"width": 1440, "height": 900})
    page.evaluate("sessionStorage.setItem('dq.ui.selection.v1', JSON.stringify({filters:{review_caliber:'strict'}}))")
    before_status_requests = len(STATE["requests"])
    page.goto(ORIGIN + "/", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    status_select = page.locator('label.field').filter(has_text="状态").locator("select")
    check(status_select.is_visible(), "状态筛选默认位于筛选卡片首行可见")
    check(status_select.input_value() == "completed", "旧存储缺状态走 completed 默认")
    status_reqs = [r for r in STATE["requests"][before_status_requests:] if r["path"] == "/api/dragons"]
    check(len(status_reqs) >= 1 and all("status" not in r["query"] for r in status_reqs), "状态不传给 /api/dragons")
    query0 = status_reqs[-1]["query"]
    rows0 = selection_rows_for_query(query0)
    expected_completed = [r for r in rows0 if r["derived_status"] == "completed"]
    pagination = page.locator('nav[aria-label="表格分页"]')
    check(f"共 {len(expected_completed)} 条" in pagination.inner_text(), f"已完成明细确实过滤（expected={len(expected_completed)}）")
    table0_texts = page.locator("table.dt tbody tr").all_inner_texts()
    check(len(table0_texts) > 0 and all("已完成" in t for t in table0_texts), "首次 completed 明细全部为已完成")
    summary_initial = page.locator(".summary-stats").inner_text()
    trend_initial_status = page.locator('section[aria-label="入榜表现趋势"]').inner_text()
    check("总记录" in summary_initial and str(len(rows0)) in summary_initial, "顶部总记录为完整区间行数")
    # 草稿状态只在查询后生效
    status_select.select_option("")
    page.wait_for_timeout(120)
    check(f"共 {len(expected_completed)} 条" in pagination.inner_text(), "仅修改状态草稿不提前改变明细")
    check(all("已完成" in t for t in page.locator("table.dt tbody tr").all_inner_texts()), "状态草稿未生效前明细不变")
    before_query_requests = len(STATE["requests"])
    page.get_by_role("button", name="查询", exact=True).click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    after_status_reqs = [r for r in STATE["requests"][before_query_requests:] if r["path"] == "/api/dragons"]
    check(bool(after_status_reqs) and all("status" not in r["query"] for r in after_status_reqs), "状态查询仍不把 status 传给接口")
    check(f"共 {len(rows0)} 条" in pagination.inner_text(), "查询全部状态后明细恢复完整区间")
    all_status_texts = page.locator("table.dt tbody tr").all_inner_texts()
    check(any("已完成" not in t for t in all_status_texts), "全部状态包含非已完成行")
    check(page.locator(".summary-stats").inner_text() == summary_initial, "顶部概览不随状态筛选变化")
    check(page.locator('section[aria-label="入榜表现趋势"]').inner_text() == trend_initial_status, "趋势分母不随状态筛选变化")
    shot(page, "selection-status-all-1440")
    # 状态过滤为空但区间有数据：正确空态，不误报区间无记录
    status_select.select_option("pending")
    page.get_by_role("button", name="查询", exact=True).click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    pending_expected = [r for r in rows0 if r["derived_status"] == "pending"]
    if not pending_expected:
        empty_text = page.locator("body").inner_text()
        check("当前筛选无匹配记录" in empty_text, "状态过滤为空时解释筛选无匹配")
        check("当前区间暂无最终入榜龙头" not in empty_text, "有数据区间不误报区间无记录")
        check("查看全部状态" in empty_text and "重置筛选" in empty_text, "状态空态提供全部状态/重置入口")
        shot(page, "selection-status-empty-1440")
        page.get_by_role("button", name="查看全部状态").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(200)
        wait_idle(page, '[data-testid="scan-quality-panel"]')
        check(status_select.input_value() == "", "查看全部状态应用为空状态")
        check(f"共 {len(rows0)} 条" in pagination.inner_text(), "查看全部状态恢复完整明细")
    else:
        check(f"共 {len(pending_expected)} 条" in pagination.inner_text(), "待回测状态精确过滤")
        check(all("待回测" in t for t in page.locator("table.dt tbody tr").all_inner_texts()), "待回测行状态一致")
    # 显式状态跨刷新保留（sessionStorage）
    status_select.select_option("")
    page.get_by_role("button", name="查询", exact=True).click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    page.reload(wait_until="networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check(status_select.input_value() == "", "刷新后保留显式选择的状态")
    check(f"共 {len(rows0)} 条" in pagination.inner_text(), "刷新后应用状态仍生效")
    # 跨中心返回仍由 sessionStorage 保留显式状态
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    page.locator("header nav a.nav-primary").filter(has_text="选股策略").click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check(status_select.input_value() == "", "跨中心返回后保留显式选择的状态")
    check(f"共 {len(rows0)} 条" in pagination.inner_text(), "跨中心返回后应用状态仍生效")
    # 重置恢复 completed 默认与严格口径
    page.get_by_role("button", name="重置", exact=True).click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check(status_select.input_value() == "completed", "重置恢复 completed 默认")
    reset_reqs = [r for r in STATE["requests"] if r["path"] == "/api/dragons"]
    reset_rows = selection_rows_for_query(reset_reqs[-1]["query"])
    reset_completed = [r for r in reset_rows if r["derived_status"] == "completed"]
    check(f"共 {len(reset_completed)} 条" in pagination.inner_text(), "重置后明细恢复已完成过滤")
    # 严格/宽松各自派生状态（宽松取 review_status，严格取严格侧 derived_status）
    summary_panel = page.locator("section.panel").filter(has_text="最终入榜龙头").first
    summary_panel.get_by_role("button", name="宽松口径", exact=True).click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    loose_reqs = [r for r in STATE["requests"] if r["path"] == "/api/dragons" and r["query"].get("review_caliber") == ["loose"]]
    check(bool(loose_reqs), "切换宽松口径发出真实请求")
    loose_rows = selection_rows_for_query(loose_reqs[-1]["query"])
    loose_completed = [r for r in loose_rows if r["derived_status"] == "completed"]
    check(status_select.input_value() == "completed", "切换宽松口径保留已应用的 completed")
    check(f"共 {len(loose_completed)} 条" in pagination.inner_text(), "宽松口径按 review_status 派生 completed 过滤")
    check(all("已完成" in t for t in page.locator("table.dt tbody tr").all_inner_texts()), "宽松 completed 行展示一致")
    loose_pending = [r for r in loose_rows if r["derived_status"] == "pending"]
    check(len(loose_pending) > 0, "fixture 宽松口径存在 pending 样本")
    status_select.select_option("pending")
    page.get_by_role("button", name="查询", exact=True).click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check(f"共 {len(loose_pending)} 条" in pagination.inner_text(), "宽松口径 pending 精确过滤")
    check(all("待回测" in t for t in page.locator("table.dt tbody tr").all_inner_texts()), "宽松待回测行状态一致")
    page.get_by_role("button", name="重置", exact=True).click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check(status_select.input_value() == "completed", "宽松待回测重置恢复 completed")
    check(
        page.locator("label.field").filter(has_text="口径").locator("select").input_value() == "strict",
        "重置恢复严格口径",
    )

    # 90 天 12+ 周长区间：桌面双列等高、趋势内部滚动，后续筛选紧邻；移动单列不强嵌套滚动
    page.evaluate("sessionStorage.removeItem('dq.ui.selection.v1')")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(ORIGIN + "/", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    page.get_by_label("快速区间").select_option("90")
    page.wait_for_function(
        "document.querySelectorAll('section[aria-label=\"入榜表现趋势\"] button.trend-row').length >= 12",
        timeout=6000,
    )
    page.wait_for_load_state("networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    long_count = page.locator('section[aria-label="入榜表现趋势"] button.trend-row').count()
    check(long_count >= 12, f"90 天 mock 生成 12+ 周趋势（{long_count} 周）")
    long_layout = page.evaluate(
        """() => {
          const left = document.querySelector('[data-testid="scan-quality-panel"]');
          const right = document.querySelector('[data-testid="selection-trend"]');
          const body = document.querySelector('[data-testid="selection-trend-body"]');
          const filterPanel = [...document.querySelectorAll('.selection-page-stack .panel')]
            .find(el => el.innerText.includes('筛选') && el.querySelector('select'));
          const lr = left?.getBoundingClientRect();
          const rr = right?.getBoundingClientRect();
          const fr = filterPanel?.getBoundingClientRect();
          return {
            left: lr ? {top: lr.top, bottom: lr.bottom, height: lr.height} : null,
            right: rr ? {top: rr.top, bottom: rr.bottom, height: rr.height} : null,
            filterTop: fr ? fr.top : null,
            scrollHeight: body?.scrollHeight ?? 0,
            clientHeight: body?.clientHeight ?? 0,
            tabIndex: body?.tabIndex ?? null,
            ariaLabel: body?.getAttribute('aria-label') ?? '',
          };
        }"""
    )
    check(
        long_layout["left"] and long_layout["right"]
        and abs(long_layout["left"]["top"] - long_layout["right"]["top"]) <= 2
        and abs(long_layout["left"]["bottom"] - long_layout["right"]["bottom"]) <= 2,
        f"1440 长区间诊断/趋势双列上下对齐（left={long_layout['left']}, right={long_layout['right']}）",
    )
    check(
        long_layout["scrollHeight"] > long_layout["clientHeight"],
        f"右侧趋势内部滚动（scrollHeight={long_layout['scrollHeight']} clientHeight={long_layout['clientHeight']}）",
    )
    check(
        long_layout["tabIndex"] == 0 and "滚动" in long_layout["ariaLabel"],
        f"趋势滚动区有可访问名称与焦点（{long_layout['ariaLabel']}）",
    )
    check(
        page.get_by_text("列表可滚动查看全部期间").is_visible(),
        "右侧趋势提供可见滚动提示",
    )
    check(
        long_layout["filterTop"] is not None
        and long_layout["left"] and long_layout["right"]
        and long_layout["filterTop"] - max(long_layout["left"]["bottom"], long_layout["right"]["bottom"]) <= 14,
        f"后续筛选紧邻双列底边（filterTop={long_layout['filterTop']}, leftBottom={long_layout['left']['bottom'] if long_layout['left'] else None}）",
    )
    # 左侧动态展开分组：右侧趋势卡片同步等高
    left_height_before = long_layout["left"]["height"]
    page.get_by_role("button", name="综合分区间", exact=True).click()
    page.wait_for_timeout(150)
    expanded_layout = page.evaluate(
        """() => {
          const left = document.querySelector('[data-testid="scan-quality-panel"]')?.getBoundingClientRect();
          const right = document.querySelector('[data-testid="selection-trend"]')?.getBoundingClientRect();
          return {
            leftHeight: left?.height ?? 0,
            rightHeight: right?.height ?? 0,
            diff: left && right ? Math.abs(left.bottom - right.bottom) : null,
          };
        }"""
    )
    check(
        expanded_layout["leftHeight"] > left_height_before
        and expanded_layout["diff"] is not None and expanded_layout["diff"] <= 2,
        f"左侧展开分组时右侧趋势同步等高（before={left_height_before}, expanded={expanded_layout}）",
    )
    page.get_by_role("button", name="综合分区间", exact=True).click()
    page.wait_for_timeout(120)
    trend_body = page.locator('[data-testid="selection-trend-body"]')
    trend_body.focus()
    page.keyboard.press("End")
    page.wait_for_timeout(150)
    check(trend_body.evaluate("el => el.scrollTop") > 0, "趋势内部滚动区可用键盘滚动")
    last_row = page.locator('section[aria-label="入榜表现趋势"] button.trend-row').last
    last_row.scroll_into_view_if_needed()
    last_row.click()
    page.wait_for_timeout(250)
    check("当前明细筛选" in page.locator("body").inner_text(), "滚到末周点击产生期间筛选")
    check(last_row.get_attribute("data-active") == "true", "末周点击后保持激活状态")
    page.get_by_role("button", name="清除期间筛选").first.click()
    page.wait_for_timeout(120)
    page.evaluate("window.scrollTo(0, 0)")
    shot(page, "selection-long-1440")
    page.get_by_role("button", name="深色", exact=True).click()
    shot(page, "selection-long-1440-dark")
    page.get_by_role("button", name="浅色", exact=True).click()
    for width, height in ((768, 1024), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(100)
        assert_no_hscroll(page, f"selection-long-{width}")
        single_layout = page.evaluate(
            """() => {
              const summary = document.querySelector('section[aria-label="最终入榜龙头概览"]');
              const scan = document.querySelector('[data-testid="scan-quality-panel"]');
              const body = document.querySelector('[data-testid="selection-trend-body"]');
              const sr = summary?.getBoundingClientRect();
              const cr = scan?.getBoundingClientRect();
              return {
                summaryTop: sr?.top ?? null,
                summaryBottom: sr?.bottom ?? null,
                scanTop: cr?.top ?? null,
                overflowY: body ? getComputedStyle(body).overflowY : '',
                docHeight: document.documentElement.scrollHeight,
              };
            }"""
        )
        check(
            single_layout["summaryTop"] is not None and single_layout["summaryBottom"] is not None
            and single_layout["summaryTop"] >= 0 and single_layout["summaryBottom"] <= height
            and single_layout["scanTop"] is not None and single_layout["scanTop"] > single_layout["summaryBottom"],
            f"{width} 单列最终入榜概览在首屏且诊断位于其下（{single_layout}）",
        )
        check(
            single_layout["overflowY"] not in ("auto", "scroll"),
            f"{width} 单列不强嵌套滚动（overflowY={single_layout['overflowY']}）",
        )
        check(single_layout["docHeight"] > height, f"{width} 正常页面纵向滚动")
        shot(page, f"selection-long-{width}")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.set_viewport_size({"width": 1440, "height": 900})
    page.evaluate("sessionStorage.removeItem('dq.ui.selection.v1')")

    # 选股骨架：首次/区间切换/更新/失败/真实空、1440/390 几何与主题/减动效
    set_delays(
        page,
        {
            "/api/dragons": 1200,
            "/api/research/scan-quality": 1200,
            "/api/dragons/trade-dates": 1200,
        },
    )
    page.goto(ORIGIN + "/", wait_until="domcontentloaded")
    page.locator('.summary-stats[aria-busy="true"]').wait_for(state="visible", timeout=4000)
    check(page.locator('.summary-stats[aria-busy="true"] > .summary-stat').count() == 7, "选股加载时 summary 7 cell 骨架")
    check(
        page.locator('[data-testid="scan-quality-panel"] .metric-strip .metric-cell').count() == 4
        and page.locator('[data-testid="scan-quality-panel"] .bar-row').count() >= 3,
        "选股加载时诊断 4 cell + 条形图骨架",
    )
    check(page.locator('.skeleton-trend-row').count() >= 4, "选股加载时趋势若干行骨架")
    check(page.locator('.skeleton-table tbody tr').count() >= 5, "选股加载时明细表骨架")
    check(page.locator('.selection-page-stack').inner_text().count("近几日榜单") >= 1, "选股加载时保留近几日榜单区域")
    loading_body = page.locator("body").inner_text()
    check("当前区间暂无最终入榜龙头" not in loading_body, "选股加载中不闪区间空态")
    check("查询" in loading_body and "重置" in loading_body and "应用区间" in loading_body, "选股加载中保留操作")
    check(
        page.evaluate("() => [...document.querySelectorAll('.skeleton')].every(el => !el.matches('button,a,input,select,textarea') && !el.querySelector('button,a,input,select,textarea'))"),
        "骨架占位不可点击且不进入焦点",
    )
    page.emulate_media(reduced_motion="reduce")
    check(
        page.evaluate("getComputedStyle(document.querySelector('.skeleton')).animationName") == "none",
        "prefers-reduced-motion 下骨架动画关闭",
    )
    page.emulate_media(reduced_motion="no-preference")
    selection_loading_geo = selection_geometry(page)
    shot(page, "selection-loading-1440")
    page.get_by_role("button", name="深色", exact=True).click()
    shot(page, "selection-loading-1440-dark")
    page.get_by_role("button", name="浅色", exact=True).click()
    page.locator('.summary-stats[aria-busy="true"]').wait_for(state="detached", timeout=6000)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    selection_loaded_geo = selection_geometry(page)
    check(
        all(
            rect_delta(selection_loading_geo["summary"], selection_loaded_geo["summary"], key) <= 32
            and rect_delta(selection_loading_geo["scan"], selection_loaded_geo["scan"], key) <= 32
            and rect_delta(selection_loading_geo["trend"], selection_loaded_geo["trend"], key) <= 32
            for key in ("top",)
        )
        and rect_delta(selection_loading_geo["filter"], selection_loaded_geo["filter"], "top") <= 32,
        f"1440 选股骨架关键区块位置接近最终（loading={selection_loading_geo}, loaded={selection_loaded_geo}）",
    )
    shot(page, "selection-loaded-after-skeleton-1440")
    clear_delays(page)

    # 区间切换时全量骨架，旧结果不标成新日期
    set_delays(page, {"/api/dragons": 900, "/api/research/scan-quality": 900})
    page.get_by_label("快速区间").select_option("90")
    page.locator('.summary-stats[aria-busy="true"]').wait_for(state="visible", timeout=4000)
    switching_body = page.locator("body").inner_text()
    check("总记录" not in page.locator('.summary-stats').inner_text(), "区间切换加载时隐藏旧统计值")
    check("当前区间暂无最终入榜龙头" not in switching_body, "区间切换加载中不闪空态")
    check(page.locator('.skeleton-table').count() == 1, "区间切换加载时使用明细表骨架")
    shot(page, "selection-switch-loading-1440")
    page.locator('.summary-stats[aria-busy="true"]').wait_for(state="detached", timeout=6000)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check(page.locator('.skeleton-table').count() == 0, "区间切换完成后骨架消失")
    check(page.locator('section[aria-label="入榜表现趋势"] button.trend-row').count() >= 12, "区间切换后加载长区间数据")
    clear_delays(page)

    # 同条件状态筛选：保留已知数据并显式更新态，不跳整页骨架
    set_delays(page, {"/api/dragons": 800})
    page.locator('label.field').filter(has_text="状态").locator("select").select_option("")
    page.get_by_role("button", name="查询", exact=True).click()
    page.wait_for_timeout(120)
    check(page.locator('.summary-stats[aria-busy="true"]').count() == 0, "同条件状态筛选不跳全页骨架")
    check(page.locator('.skeleton-table').count() == 0, "同条件状态筛选保留已有明细")
    check("总记录" in page.locator('.summary-stats').inner_text(), "同条件状态筛选保留旧统计数据")
    check(page.locator('.selection-page-stack[aria-busy="true"]').count() == 1, "同条件更新标记 aria-busy")
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    clear_delays(page)
    check("总记录" in page.locator('.summary-stats').inner_text(), "同条件状态筛选完成后数据仍在")
    page.get_by_role("button", name="重置", exact=True).click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(200)
    wait_idle(page, '[data-testid="scan-quality-panel"]')

    # 失败真实提示与重试；真实空区间不先闪空态
    ALLOW_CONSOLE_ERRORS += 3
    STATE["fail_dragons_count"] = 5
    set_delays(page, {"/api/dragons": 500, "/api/research/scan-quality": 500})
    page.get_by_label("快速区间").select_option("30")
    page.locator('.summary-stats[aria-busy="true"]').wait_for(state="visible", timeout=4000)
    check("加载失败" not in page.locator("body").inner_text(), "失败响应前保持骨架不提前报错")
    page.locator(".alert-danger").filter(has_text="加载失败").wait_for(state="visible", timeout=5000)
    check("加载失败：" in page.locator(".alert-danger").filter(has_text="加载失败").inner_text(), "选股加载失败真实提示")
    check(
        "保留上一次成功查询的结果" in page.locator(".alert-danger").filter(has_text="加载失败").inner_text(),
        "选股新条件请求失败明确标记旧统计和明细",
    )
    check(page.locator('.skeleton-table').count() == 0, "加载失败后骨架退出")
    STATE["fail_dragons_count"] = 0
    clear_delays(page)
    page.locator(".alert-danger").filter(has_text="加载失败").get_by_role("button", name="重试").click()
    page.locator(".alert-danger").filter(has_text="加载失败").wait_for(state="detached", timeout=5000)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(250)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check(page.locator(".alert-danger").filter(has_text="加载失败").count() == 0, "选股重试后错误消失")

    STATE["empty_selection"] = True
    set_delays(page, {"/api/dragons": 500})
    page.goto(ORIGIN + "/", wait_until="domcontentloaded")
    page.locator('.summary-stats[aria-busy="true"]').wait_for(state="visible", timeout=4000)
    check("当前区间暂无最终入榜龙头" not in page.locator("body").inner_text(), "真实空区间在响应前不提前显示空态")
    page.get_by_text("当前区间暂无最终入榜龙头").wait_for(timeout=5000)
    check(page.locator('.skeleton-table').count() == 0, "真实空区间加载后退出骨架并显示空态")
    STATE["empty_selection"] = False
    clear_delays(page)

    # 390 选股加载骨架几何、明暗、无横滚
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("sessionStorage.removeItem('dq.ui.selection.v1')")
    set_delays(page, {"/api/dragons": 1100, "/api/research/scan-quality": 1100, "/api/dragons/trade-dates": 1100})
    page.goto(ORIGIN + "/", wait_until="domcontentloaded")
    page.locator('.summary-stats[aria-busy="true"]').wait_for(state="visible", timeout=4000)
    assert_no_hscroll(page, "selection-loading-390")
    selection_390_loading_geo = selection_geometry(page)
    shot(page, "selection-loading-390")
    page.get_by_role("button", name="深色", exact=True).click()
    shot(page, "selection-loading-390-dark")
    page.get_by_role("button", name="浅色", exact=True).click()
    page.locator('.summary-stats[aria-busy="true"]').wait_for(state="detached", timeout=6000)
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    selection_390_loaded_geo = selection_geometry(page)
    check(
        rect_delta(selection_390_loading_geo["summary"], selection_390_loaded_geo["summary"], "top") <= 32
        and rect_delta(selection_390_loading_geo["scan"], selection_390_loaded_geo["scan"], "top") <= 32
        and rect_delta(selection_390_loading_geo["trend"], selection_390_loaded_geo["trend"], "top") <= 32,
        f"390 选股骨架关键区块位置接近最终（loading={selection_390_loading_geo}, loaded={selection_390_loaded_geo}）",
    )
    assert_no_hscroll(page, "selection-loaded-390")
    clear_delays(page)
    page.set_viewport_size({"width": 1440, "height": 900})

    # 首屏位置（数据态）
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(ORIGIN + "/", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    shot(page, "selection-1440")
    assert_no_hscroll(page, "selection-1440")
    rects = page.evaluate(
        """() => {
          const summary = document.querySelector('section[aria-label="最终入榜龙头概览"]');
          const panel = document.querySelector('[data-testid="scan-quality-panel"]');
          const chart = panel?.querySelector('.group-chart');
          const firstDataCard = document.querySelector('.selection-page-stack > .panel');
          return {
            summary: summary?.getBoundingClientRect().toJSON(),
            firstDataIsSummary: firstDataCard === summary,
            panel: panel?.getBoundingClientRect().toJSON(),
            chart: chart?.getBoundingClientRect().toJSON(),
          };
        }"""
    )
    check(
        rects["summary"] and rects["summary"]["top"] >= 0 and rects["summary"]["bottom"] <= 900
        and rects["firstDataIsSummary"],
        f"1440 首张数据卡片为最终入榜概览且首屏可见（bottom={rects['summary']['bottom'] if rects['summary'] else None}）",
    )
    check(
        rects["panel"] and rects["summary"] and rects["panel"]["top"] > rects["summary"]["bottom"],
        "1440 筛选诊断位于最终入榜概览之后",
    )
    page.locator('[data-testid="scan-quality-panel"]').scroll_into_view_if_needed()
    reachable_chart = page.locator('[data-testid="scan-quality-panel"] .group-chart').first.bounding_box()
    check(
        reachable_chart is not None and reachable_chart["y"] >= 0 and reachable_chart["y"] < 900,
        f"1440 筛选诊断可滚动到达（chart.y={reachable_chart['y'] if reachable_chart else None}）",
    )
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(ORIGIN + "/", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    shot(page, "selection-1280")
    assert_no_hscroll(page, "selection-1280")
    rects1280 = page.evaluate(
        """() => {
          const summary = document.querySelector('section[aria-label="最终入榜龙头概览"]');
          const panel = document.querySelector('[data-testid="scan-quality-panel"]');
          return {
            summary: summary?.getBoundingClientRect().toJSON(),
            panel: panel?.getBoundingClientRect().toJSON(),
          };
        }"""
    )
    check(
        rects1280["summary"] and rects1280["summary"]["bottom"] <= 800
        and rects1280["panel"] and rects1280["panel"]["top"] > rects1280["summary"]["bottom"],
        "1280 首屏展示最终入榜概览且诊断在其下方",
    )
    page.locator('[data-testid="scan-quality-panel"]').scroll_into_view_if_needed()
    reachable_chart_1280 = page.locator('[data-testid="scan-quality-panel"] .group-chart').first.bounding_box()
    check(
        reachable_chart_1280 is not None and reachable_chart_1280["y"] >= 0 and reachable_chart_1280["y"] < 800,
        f"1280 筛选诊断可滚动到达（chart.y={reachable_chart_1280['y'] if reachable_chart_1280 else None}）",
    )
    page.set_viewport_size({"width": 768, "height": 1024})
    page.goto(ORIGIN + "/", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    shot(page, "selection-768")
    assert_no_hscroll(page, "selection-768")

    # 2) 操盘策略：有数、四视图、深链、恢复/前进后退、下钻、对比、实验
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(account_url("/account"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("run_id=2" in page.url, "默认最新批次并写入 URL")
    account_body = page.locator("body").inner_text()
    for label in ("累计收益", "最大回撤", "年化夏普", "相对上证收益差"):
        check(label in account_body, f"核心指标含 {label}")
    check("权益与回撤" in account_body, "主曲线与回撤图同屏存在")
    check("首次修复前高" in account_body or "最大回撤区间" in account_body, "回撤区间信息可见")
    check("首末同日收盘" in account_body, "基准收益差口径说明可见")
    shot(page, "account-1440")
    assert_no_hscroll(page, "account-1440")
    first_screen = page.evaluate(
        """() => {
          const h1 = document.querySelector('h1')?.getBoundingClientRect().toJSON();
          const metrics = document.querySelector('.metric-strip.account-metrics')?.getBoundingClientRect().toJSON();
          const svg = document.querySelector('[aria-label^="账户权益"] svg, [aria-label^="账户权益"]')?.getBoundingClientRect().toJSON();
          const dd = document.querySelector('section[aria-label="最大回撤区间"]')?.getBoundingClientRect().toJSON();
          return { h1, metrics, svg, dd, vh: window.innerHeight };
        }"""
    )
    check(
        first_screen["metrics"] and first_screen["metrics"]["bottom"] <= 900
        and first_screen["svg"] and first_screen["svg"]["top"] < 900
        and first_screen["svg"]["bottom"] <= 900
        and first_screen["dd"] and first_screen["dd"]["top"] < 900,
        f"1440 操盘身份/四指标/主图/回撤同屏（metrics.bottom={first_screen['metrics']['bottom'] if first_screen['metrics'] else None}, svg={first_screen['svg']['top'] if first_screen['svg'] else None}..{first_screen['svg']['bottom'] if first_screen['svg'] else None}, dd.top={first_screen['dd']['top'] if first_screen['dd'] else None}）",
    )
    # 主线按累计收益红绿分色、基准灰虚线、回撤独立面积图
    chart_style = page.evaluate(
        """() => {
          const svg = document.querySelector('[aria-label^="账户权益与回撤曲线"] svg');
          const equity = svg?.querySelector('[data-series="equity"]');
          const bench = svg?.querySelector('[data-series="benchmark"]');
          const ddArea = svg?.querySelector('[data-series="drawdown-area"]');
          return {
            equityStroke: equity?.getAttribute('stroke') || '',
            equityColors: [...svg.querySelectorAll('#equity-return-color stop')].map(stop => stop.getAttribute('stop-color')),
            equityAreaFill: svg?.querySelector('[data-series="equity-area"]')?.getAttribute('fill'),
            benchStroke: bench?.getAttribute('stroke') || '',
            benchDash: bench?.getAttribute('stroke-dasharray') || '',
            hasDdArea: Boolean(ddArea),
            legend: document.body.innerText,
          };
        }"""
    )
    check(chart_style["equityStroke"] == "url(#equity-return-color)"
          and {"var(--color-up)", "var(--color-down)"} <= set(chart_style["equityColors"])
          and chart_style["equityAreaFill"] == chart_style["equityStroke"], "账户主线及面积按累计收益红绿分色")
    check(chart_style["benchDash"] not in ("", "none") and "灰" in chart_style["legend"], "基准为灰色虚线")
    check(chart_style["hasDdArea"], "回撤为独立面积图")
    check(all(label in chart_style["legend"] for label in ("账户盈利", "账户亏损", "灰虚线")), "图例与主线/基准样式一致")
    overview_layout = page.evaluate(
        """() => {
          const metricsPanel = document.querySelector('section[aria-label="更多指标"]');
          const position = metricsPanel?.querySelector('[aria-label="回测表现与持仓摘要"]');
          const chartRoot = document.querySelector('[aria-label^="账户权益与回撤曲线"]');
          const equityPanel = chartRoot?.closest('section.panel');
          const aside = document.querySelector('section[aria-label="最大回撤区间"]')?.closest('aside');
          const overviewRow = equityPanel?.parentElement?.parentElement;
          const monthly = document.querySelector('section[aria-label="月度收益"]');
          const pr = metricsPanel?.getBoundingClientRect().toJSON();
          const rr = overviewRow?.getBoundingClientRect().toJSON();
          const mr = monthly?.getBoundingClientRect().toJSON();
          return {
            position: pr,
            chartColumnChildren: equityPanel?.parentElement?.children.length,
            overviewRow: rr,
            monthly: mr,
            asideChildren: aside ? aside.children.length : null,
            asideLabels: aside ? aside.innerText : '',
            text: position ? position.innerText : '',
            labels: [...(position?.children || [])].map(cell => cell.firstElementChild?.innerText),
            values: [...(position?.children || [])].map(cell => cell.lastElementChild?.innerText),
            overflow: position ? position.scrollWidth - position.clientWidth : null,
          };
        }"""
    )
    check(
        overview_layout["position"] and overview_layout["monthly"]
        and abs(overview_layout["position"]["top"] - overview_layout["monthly"]["top"]) <= 2
        and overview_layout["position"]["left"] > overview_layout["monthly"]["right"]
        and overview_layout["chartColumnChildren"] == 2,
        f"摘要并入月度收益右侧卡片，权益图下方仅有口径说明（metrics={overview_layout['position']}, monthly={overview_layout['monthly']}）",
    )
    check(
        overview_layout["labels"] == ["胜率（已平仓生命周期）", "净盈亏比（金额）", "费用合计", "期末权益", "快照覆盖", "已平仓 / 未平仓", "当前持仓"]
        and overview_layout["values"][4:] == ["80 天", "16 / 0", "空仓"],
        "合并卡片七项指标信息齐全，样本/持仓数据与回测一致",
    )
    check(
        overview_layout["asideChildren"] == 2
        and "最大回撤区间" in overview_layout["asideLabels"]
        and "贡献集中度与样本" in overview_layout["asideLabels"]
        and "快照覆盖" not in overview_layout["asideLabels"],
        f"操盘右侧仅保留回撤与贡献两卡（children={overview_layout['asideChildren']}）",
    )
    check(
        overview_layout["monthly"] and overview_layout["overviewRow"]
        and overview_layout["monthly"]["top"] - overview_layout["overviewRow"]["bottom"] <= 16
        and overview_layout["monthly"]["top"] > overview_layout["overviewRow"]["bottom"],
        f"月度区域紧邻概览行（rowBottom={overview_layout['overviewRow']['bottom'] if overview_layout['overviewRow'] else None}, monthlyTop={overview_layout['monthly']['top'] if overview_layout['monthly'] else None}）",
    )
    check(overview_layout["overflow"] is not None and overview_layout["overflow"] <= 1, "样本/持仓摘要无横向裁切")
    check_equity_hover_layout(page, "1440")
    page.locator('section[aria-label="更多指标"]').scroll_into_view_if_needed()
    page.wait_for_timeout(100)
    shot(page, "account-overview-summary-1440")
    page.get_by_role("button", name="深色", exact=True).click()
    shot(page, "account-overview-summary-1440-dark")
    page.locator('section[aria-label="月度收益"]').scroll_into_view_if_needed()
    page.wait_for_timeout(100)
    shot(page, "account-overview-monthly-1440-dark")
    page.get_by_role("button", name="浅色", exact=True).click()
    page.evaluate("window.scrollTo(0, 0)")
    # AccountStats 折叠区文案不再出现旧标签/空值乱码
    page.get_by_text("展开更多指标与口径").click()
    page.wait_for_timeout(120)
    more_text = page.locator('section[aria-label="更多指标"]').inner_text()
    check("本段已知批次平均盈亏" in more_text, "expectancy 文案改为本段已知批次平均盈亏")
    check("期望整笔收益" not in more_text, "不再使用旧期望整笔收益文案")
    check("含未平仓/部分卖出" in more_text, "说明 expectancy 包含未平仓/部分卖出")
    check("null" not in more_text.lower(), "更多指标不显示 null")

    # 切换视图 -> 刷新 / 前进后退仍保持
    page.get_by_role("tab", name="盈亏诊断").click()
    page.wait_for_url("**view=diagnosis**")
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    shot(page, "account-diagnosis-1440")
    check("分组盈亏诊断" in page.locator("body").inner_text(), "盈亏诊断视图可见")
    check("月度收益" in page.locator("body").inner_text(), "月度收益面板可见")
    diag_body = page.locator("body").inner_text()
    check("精确金额（期初盯市）" in diag_body or "精确口径" in diag_body, "本段归因口径 precise 正确识别为精确")
    check("口径=未提供" not in diag_body, "precise 不被误标未提供")
    # 盈亏组下钻：点击分组行展开原始持仓（1 次操作）
    group_rows = page.locator('section[aria-label="分组盈亏诊断"] tbody tr')
    check(group_rows.count() >= 1, "分组诊断表有分组")
    group_rows.first.locator("button").first.click()
    page.wait_for_timeout(150)
    diag_text = page.locator('section[aria-label="分组盈亏诊断"]').inner_text()
    check("原始持仓批次" in diag_text or "原始记录" in diag_text, "点击亏损/分组行展开原始记录")
    check("样本" in diag_text and "金额覆盖" in diag_text, "分组显示样本与金额覆盖")
    # 查看原始记录最多两次操作（上方亏损组快捷入口 -> 展开）
    if page.get_by_role("button", name="查看该组原始记录").count():
        page.get_by_role("button", name="查看该组原始记录").first.click()
        page.wait_for_timeout(150)
        check("原始持仓批次" in page.locator('section[aria-label="分组盈亏诊断"]').inner_text(), "亏损组快捷入口展开原始记录")
    # 刷新保持诊断
    page.reload(wait_until="networkidle")
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    check("view=diagnosis" in page.url and "run_id=2" in page.url, "刷新后仍为诊断视图与目标批次")
    # 后退回概览
    page.get_by_role("tab", name="表现概览").click()
    page.wait_for_url("**view=overview**")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    page.get_by_role("tab", name="盈亏诊断").click()
    page.wait_for_url("**view=diagnosis**")
    page.go_back()
    page.wait_for_url("**view=overview**")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("view=overview" in page.url and "run_id=2" in page.url, "后退回到概览且批次不变")
    page.go_forward()
    page.wait_for_url("**view=diagnosis**")
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    check("view=diagnosis" in page.url and "run_id=2" in page.url, "前进回到诊断且批次不变")

    # 最大回撤一键定位原始明细
    page.get_by_role("tab", name="表现概览").click()
    page.wait_for_url("**view=overview**")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    page.get_by_role("button", name="最大回撤，点击直接定位最深区间原始明细").click()
    page.wait_for_url("**view=details**")
    page.wait_for_timeout(150)
    details_text = page.locator("body").inner_text()
    check("筛选来源：最大回撤区间" in details_text or "最大回撤" in details_text, "最大回撤定位到明细筛选来源")
    check("date_from=" in page.url and "date_to=" in page.url, "最大回撤深链带日期筛选参数")
    check("局部筛选" in details_text and "全期指标" in details_text, "局部明细保留全期指标标签说明")
    page.get_by_role("button", name="清除筛选").click()
    page.wait_for_timeout(100)
    check("date_from=" not in page.url, "清除筛选移除 URL 日期条件")
    page.get_by_role("button", name="返回表现概览图表").click()
    page.wait_for_url("**view=overview**")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')

    # 图表键盘与点击锁定
    chart = page.locator('[aria-label^="账户权益与回撤曲线"]').first
    chart.focus()
    chart.press("Home")
    home_text = chart.locator("span.sr-only").inner_text()
    chart.press("End")
    end_text = chart.locator("span.sr-only").inner_text()
    check(home_text != end_text and "总权益" in end_text, "图表键盘 Home/End 读数可用")
    box = chart.bounding_box()
    check(box is not None and box["width"] > 400, "桌面图表宽度正常")
    page.mouse.click(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.25)
    page.wait_for_timeout(100)
    locked = chart.locator("svg[data-locked='true'], [data-locked='true']").count()
    check(locked >= 1, "点击图表锁定读数")
    chart.press("Escape")
    page.wait_for_timeout(50)
    check(chart.locator("[data-locked='true']").count() == 0, "Escape 解除锁定")

    # 批次切换 -> 刷新 / 后退仍保持目标批次
    run_picker = page.locator('button[aria-haspopup="listbox"]').first
    run_picker.click()
    page.get_by_role("option").last.click()
    page.wait_for_url("**run_id=1**")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("run_id=1" in page.url, "切换批次写入 URL run_id=1")
    page.reload(wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("run_id=1" in page.url and "run_id=2" not in page.url, "刷新后仍是 run_id=1")
    page.go_back()
    page.wait_for_url("**run_id=2**")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("run_id=2" in page.url, "后退回到原批次 run_id=2")

    # 失效 ID 不静默切换
    ALLOW_CONSOLE_ERRORS += 1
    page.goto(account_url("/account?run_id=999"), wait_until="networkidle")
    page.get_by_text("不存在或已删除").first.wait_for(timeout=5000)
    stale_text = page.locator("body").inner_text()
    check("链接中的回测批次 #999" in stale_text, "失效批次明确提示")
    check("示例回测 · 方案甲" not in stale_text, "失效批次不静默展示其他批次详情")
    shot(page, "account-stale-link")

    # 同 ID 增量：确认前后、强制重取
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    before_snapshots = STATE["snapshot_gets"][2]
    before_increments = len(STATE["increment_posts"])
    before_inc_tdx_history = STATE["tdx_history_calls"]
    page.get_by_role("button", name="批次操作").click()
    menu = page.get_by_role("menu", name="批次操作")
    check(menu.is_visible(), "批次操作菜单展开")
    # 提示框在视口内且换行
    inc_btn = menu.get_by_role("menuitem", name="增量回测")
    inc_btn.hover()
    page.wait_for_timeout(100)
    tip_rects = page.locator('[role="tooltip"]').evaluate_all(
        "els => els.filter(e => e.getBoundingClientRect().width > 0).map(e => ({left:e.getBoundingClientRect().left,right:e.getBoundingClientRect().right,width:e.getBoundingClientRect().width,sw:e.scrollWidth,cw:e.clientWidth}))"
    )
    check(len(tip_rects) >= 1, "增量回测提示框可见")
    if tip_rects:
        tip = tip_rects[0]
        check(tip["left"] >= 0 and tip["right"] <= 1440 and tip["sw"] <= tip["cw"] + 1, f"提示框未裁切且在视口内 {tip}")
    inc_btn.click()
    page.get_by_text("确认增量回测").first.wait_for(timeout=4000)
    check(len(STATE["increment_posts"]) == before_increments, "增量回测需明确确认后才 POST")
    page.get_by_role("button", name="确认增量回测", exact=True).click()
    page.wait_for_timeout(600)
    check(len(STATE["increment_posts"]) == before_increments + 1, "确认后发起增量 POST")
    check(STATE["snapshot_gets"][2] > before_snapshots, "同 ID 增量成功后强制重取详情")
    check("run_id=2" in page.url, "同 ID 增量后仍保持当前批次")
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"benchmark\"]') !== null",
        timeout=6000,
    )
    check(
        STATE["tdx_history_calls"] > before_inc_tdx_history,
        "同 ID 增量后按新主分析重取 TDX 补充，不沿用旧批次基准",
    )

    # 对比与实验
    page.get_by_role("tab", name="对比与实验").click()
    page.wait_for_url("**view=experiments**")
    page.locator('section[aria-label="历史批次对比"]').wait_for(timeout=6000)
    before_exp_posts = len(STATE["experiment_posts"])
    page.get_by_label("对比批次").select_option("1")
    page.wait_for_url("**compare=1**")
    page.get_by_text("可核实同口径：仅差值列参考").wait_for(timeout=6000)
    compare_text = page.locator('section[aria-label="历史批次对比"]').inner_text()
    check("可核实同口径" in compare_text and "个百分点" in compare_text, "同口径历史批次显示差值")
    check("历史批次对比只描述差异" in compare_text, "历史对比注明不能证明因果")
    check("参数差异键" in compare_text, "历史对比展示参数差异")
    # 删除/失效对比批次提示
    page.goto(account_url("/account?run_id=2&view=experiments&compare=999"), wait_until="networkidle")
    page.get_by_text("对比批次 #999 不存在").wait_for(timeout=5000)
    check("对比批次 #999 不存在" in page.locator("body").inner_text(), "失效对比 ID 明确提示")
    # 返回有效对比与实验
    page.goto(account_url("/account?run_id=2&view=experiments&compare=1"), wait_until="networkidle")
    page.locator('section[aria-label="历史批次对比"]').wait_for(timeout=6000)
    page.get_by_text("验证期（选型）").wait_for(timeout=5000)
    exp_text = page.locator("body").inner_text()
    check("验证期（选型）" in exp_text and "测试期（未参与选型）" in exp_text and "压力测试（测试期双倍滑点）" in exp_text, "实验报告分验证/测试/压力三栏")
    check("用户策略" in exp_text and "不提供无效的内建卖出规则优化" in exp_text, "用户策略不展示误导卖出规则优化")
    check(page.locator('section.panel').filter(has_text="账户对照实验").locator('input[type="checkbox"]').count() == 0, "用户策略实验无卖出规则复选框")
    check("f" * 64 in exp_text, "实验报告展示候选母集指纹")
    check("本地日线实验" in exp_text or "本地日线" in exp_text, "实验报告说明本地日线限制")
    # 验证期差值只在验证期，测试未测不回填
    test_phase = page.locator('[data-phase="test"]')
    missing_row = test_phase.locator("tr", has_text="缺测变体")
    check(missing_row.count() == 1, "测试栏存在缺测变体行")
    if missing_row.count():
        missing_text = missing_row.inner_text()
        check("未测试" in missing_text or "不可用" in missing_text, "缺测试记录明确标未测试/不可用")
        check("4.00 个百分点" not in missing_text and "6.00" not in missing_text, "验证期差值绝不回填到测试栏")
    validation_phase = page.locator('[data-phase="validation"]')
    val_row = validation_phase.locator("tr", has_text="缺测变体")
    check("+4.00 个百分点" in val_row.inner_text(), "验证期差值只显示在验证栏")
    factor_test = test_phase.locator("tr", has_text="因子门禁失败变体")
    check(factor_test.count() == 1, "测试栏包含缺阶段变体")
    if factor_test.count():
        factor_text = factor_test.inner_text()
        check("factor_model_missing" in factor_text, "缺测变体保留原始失败原因")
        check("数据不足" in factor_text, "缺测变体显示真实状态标签")
    validation_factor = validation_phase.locator("tr", has_text="因子门禁失败变体")
    if validation_factor.count():
        check("factor_model_missing" in validation_factor.inner_text(), "验证栏同样保留原始原因")
    check("snap-2-20261226a" in compare_text and "未提供（缺 run_meta.strategy_ref）" not in compare_text, "对比展示真实 strategy_ref 冻结身份")
    check("冻结策略身份/版本不同" in compare_text, "版本差异写入同口径提示")
    check("日期覆盖 / 快照" in compare_text and "起始状态（继承仓）" in compare_text, "对比核对实际快照日期与期初状态")
    check(len(STATE["experiment_posts"]) == before_exp_posts, "仅查看实验报告不触发 POST")
    page.get_by_role("button", name="运行对照实验").click()
    page.get_by_role("alertdialog").wait_for(timeout=3000)
    check(page.get_by_role("alertdialog").is_visible(), "运行实验需确认弹窗")
    check(len(STATE["experiment_posts"]) == before_exp_posts, "确认前不运行实验")
    page.get_by_role("button", name="取消").click()

    # 2b) 局部失败重试、跨中心状态保留、超 20 批次与额外批次边界
    ALLOW_CONSOLE_ERRORS += 3
    STATE["fail_benchmark_once"] = 1
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    page.get_by_test_id("aux-error").wait_for(timeout=6000)
    aux_text = page.get_by_test_id("aux-error").inner_text()
    check("辅助数据暂不可用" in aux_text and "重试" in aux_text, "辅助数据失败提供重试")
    check("累计收益" in page.locator("body").inner_text() and "权益与回撤" in page.locator("body").inner_text(), "辅助失败保留核心内容")
    page.get_by_test_id("aux-error").get_by_role("button", name="重试").click()
    page.get_by_test_id("aux-error").wait_for(state="detached", timeout=6000)
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"benchmark\"]') !== null",
        timeout=6000,
    )
    check(page.locator('[data-series="benchmark"]').count() >= 1, "辅助重试后基准线恢复")

    STATE["fail_events_once"] = 1
    page.goto(account_url("/account?run_id=2&view=diagnosis"), wait_until="networkidle")
    page.get_by_test_id("aux-error").wait_for(timeout=6000)
    partial_text = page.get_by_test_id("aux-error").inner_text()
    check("辅助数据暂不可用" in partial_text and "重试" in partial_text, "辅助时间线失败提供重试")
    check(page.locator('section[aria-label="分组盈亏诊断"]').count() >= 1, "辅助时间线失败保留核心内容")
    page.get_by_test_id("aux-error").get_by_role("button", name="重试").click()
    page.get_by_test_id("aux-error").wait_for(state="detached", timeout=6000)
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    check(page.locator('section[aria-label="分组盈亏诊断"] tbody tr').count() >= 1, "部分失败重试后持仓统计恢复")

    # 期间贡献下钻：summary.ledger_rows 原始账本包含继承仓与未平仓
    STATE["ledger_demo"] = True
    page.goto(account_url("/account?run_id=2&view=diagnosis"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    page.get_by_test_id("show-all-ledger").click()
    ledger_text = page.get_by_test_id("ledger-drilldown").inner_text()
    check("600199" in ledger_text and "继承仓（跨段）" in ledger_text and "未平仓" in ledger_text, "原始本段账本能核对继承仓与未平仓")
    check("600188" in ledger_text and "本段新仓" in ledger_text, "原始本段账本同时展示本段新仓")
    check("期初数量 / 价值" in ledger_text or "期初数量" in ledger_text, "账本下钻含期初/期末与跨段字段")
    STATE["ledger_demo"] = False

    # 双向同期：操盘视图/筛选/对比原样返回
    page.goto(account_url("/account?run_id=2&view=diagnosis&compare=1&code=600100"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    page.get_by_role("link", name="查看同期扫描表现").click()
    page.wait_for_url(ORIGIN + "/?**from=account**")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check(
        "from=account" in page.url
        and "back_view=diagnosis" in page.url
        and "back_compare=1" in page.url
        and "back_code=600100" in page.url,
        "同期跳转携带操盘视图/对比/筛选",
    )
    page.get_by_role("link", name="返回操盘批次").click()
    page.wait_for_url("**/account?**view=diagnosis**")
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    check(
        "run_id=2" in page.url
        and "view=diagnosis" in page.url
        and "compare=1" in page.url
        and "code=600100" in page.url,
        "返回操盘原样恢复视图/对比/筛选",
    )
    check(page.get_by_role("tab", name="盈亏诊断").get_attribute("aria-selected") == "true", "返回后仍选中盈亏诊断视图")

    # 选股口径/窗口/趋势粒度原样返回
    page.goto(ORIGIN + "/", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    page.get_by_role("button", name="1 日", exact=True).click()
    page.wait_for_timeout(120)
    page.locator('section[aria-label="入榜表现趋势"]').get_by_role("button", name="按月").click()
    page.wait_for_load_state("networkidle")
    page.get_by_role("button", name="查看同期回测").click()
    page.locator("#selection-sync-panel").get_by_text("查看该同期回测").first.click()
    page.wait_for_url("**/account?**run_id=2**")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("sel_horizon=1" in page.url and "sel_trend=month" in page.url, "同期跳转携带选股窗口与趋势粒度")
    page.get_by_role("link", name="返回选股策略").click()
    page.wait_for_url(ORIGIN + "/**")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    check("horizon=1" in page.url and "trend=month" in page.url and "from=account" in page.url, "返回选股恢复窗口与趋势粒度")
    check(page.get_by_role("button", name="1 日", exact=True).get_attribute("aria-pressed") == "true", "返回后 1 日窗口仍激活")
    check(page.locator('section[aria-label="入榜表现趋势"]').get_by_role("button", name="按月").get_attribute("aria-pressed") == "true", "返回后按月趋势仍激活")

    # 超过 20 个历史批次时旧批次深链仍可用（前端按需取全，不改后端）
    STATE["many_runs"] = True
    STATE["run_list_queries"].clear()
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    many_body = page.locator("body").inner_text()
    check("不存在或已删除" not in many_body and "示例回测 · 方案甲" in many_body, "超过 20 批次旧批次深链仍可用")
    check(any(item["limit"] >= 25 for item in STATE["run_list_queries"]), "按需取全请求足够 limit")
    STATE["many_runs"] = False

    # 首日非零收益：归一基准起点与账户一致；summary sharpe=null 不回退重算
    STATE["extra_runs"] = True
    page.goto(account_url("/account?run_id=4&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    first_xy = page.evaluate(
        """() => {
          const svg = document.querySelector('[aria-label^="账户权益与回撤曲线"] svg');
          const parse = (series) => {
            const d = svg?.querySelector(`[data-series="${series}"]`)?.getAttribute('d') || '';
            const m = d.match(/M\s+([-\d.]+)\s+([-\d.]+)/);
            return m ? { x: Number(m[1]), y: Number(m[2]) } : null;
          };
          return { equity: parse('equity'), benchmark: parse('benchmark') };
        }"""
    )
    check(
        first_xy["equity"] and first_xy["benchmark"] and abs(first_xy["equity"]["y"] - first_xy["benchmark"]["y"]) < 0.8,
        f"同起点基准按首日收盘归一（y={first_xy}）",
    )
    page.get_by_role("button", name="数据表").click()
    page.locator("table.dt").first.wait_for(timeout=4000)
    table_headers = page.locator("table.dt").first.locator("thead").inner_text()
    check("同起点基准" in table_headers and "相对基准（百分点）" in table_headers, "数据表区分同起点基准与相对差")
    first_row = page.locator("table.dt").first.locator("tbody tr").first.inner_text()
    check("0.00%" in first_row and "+0.00" in first_row, "数据表首行同起点收益与差值均为 0")
    sharpe_metric = page.locator('.metric-strip.account-metrics .metric-cell').nth(2).inner_text()
    check("不可算" in sharpe_metric, "summary sharpe=null 显示不可算，不回退本地重算")
    # 长策略名在 390 不横向溢出、不裁切
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(account_url("/account?run_id=4&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    assert_no_hscroll(page, "account-long-name-390")
    long_h1 = page.locator("h1").bounding_box()
    check(
        long_h1 is not None and long_h1["x"] >= 0 and long_h1["x"] + long_h1["width"] <= 390,
        f"390 长策略名标题不裁切（{long_h1}）",
    )
    page.set_viewport_size({"width": 1440, "height": 900})

    # 持平批次：0 回撤不虚构事件，夏普不可算
    page.goto(account_url("/account?run_id=5&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    flat_dd = page.locator('section[aria-label="最大回撤区间"]').inner_text()
    check("本段无回撤" in flat_dd, "0 回撤明确标注本段无回撤")
    check("已修复前高" not in flat_dd and "缺区间外前高日期" not in flat_dd, "0 回撤不虚构修复/未知前高事件")
    flat_metric = page.locator('.metric-strip.account-metrics .metric-cell').nth(1).inner_text()
    check("本段无回撤" in flat_metric, "最大回撤指标 0 回撤不显示前高→谷底")
    check("不可算" in page.locator('.metric-strip.account-metrics .metric-cell').nth(2).inner_text(), "持平序列夏普不可算")
    check(set(page.locator('#equity-return-color stop').evaluate_all("els => els.map(el => el.getAttribute('stop-color'))")) == {"var(--color-ink-3)"}, "零收益曲线为灰色")
    STATE["extra_runs"] = False

    # Web 默认 TDX；显式 benchmark_source=local 深链离线；切换保存/跨 run/前进后退一致
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check(
        page.locator('[data-series="benchmark"]').count() >= 1,
        "Web 无 URL 参数默认 TDX 并绘制真实指数基准线",
    )
    check(
        page.get_by_role("button", name="显式 TDX 基准").get_attribute("aria-pressed") == "true",
        "基准来源默认显式 TDX",
    )
    check("benchmark_source" not in page.url, "默认 TDX 不写无谓 URL 参数")

    before_local_tdx = STATE["tdx_history_calls"]
    page.goto(
        account_url("/account?run_id=2&view=overview&benchmark_source=local"),
        wait_until="networkidle",
    )
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    local_text = page.locator("body").inner_text()
    check(
        page.locator('[data-series="benchmark"]').count() == 0
        and "本地无经批准的上证指数可信资产" in local_text,
        "显式 local 深链离线展示：不绘制上证线并说明不可用原因",
    )
    check(
        page.get_by_role("button", name="本地只读基准").get_attribute("aria-pressed") == "true",
        "显式 local 深链选中本地只读",
    )
    check(
        STATE["tdx_history_calls"] == before_local_tdx,
        "显式 local 深链不发起 TDX 历史请求",
    )

    page.get_by_role("button", name="显式 TDX 基准").click()
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"benchmark\"]') !== null",
        timeout=6000,
    )
    check("benchmark_source" not in page.url, "切换 TDX 回默认 URL（移除 local 参数）")
    check(
        STATE["tdx_history_calls"] > before_local_tdx,
        "切到 TDX 后按真实指数收盘绘制基准线",
    )
    page.get_by_role("button", name="本地只读基准").click()
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"benchmark\"]') === null",
        timeout=6000,
    )
    check("benchmark_source=local" in page.url, "切回本地只读写入显式 local 参数")
    before_run_switch_tdx = STATE["tdx_history_calls"]
    page.locator('button[aria-haspopup="listbox"]').click()
    page.get_by_role("option").filter(has_text="方案乙").click()
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check(
        "run_id=1" in page.url and "benchmark_source=local" in page.url
        and page.locator('[data-series="benchmark"]').count() == 0
        and STATE["tdx_history_calls"] == before_run_switch_tdx,
        "切换跨 run 保留显式 local 且不误触网",
    )
    page.go_back()
    page.wait_for_function(
        "() => location.search.includes('run_id=2') && location.search.includes('benchmark_source=local')",
        timeout=5000,
    )
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check(
        page.locator('[data-series="benchmark"]').count() == 0
        and page.get_by_role("button", name="本地只读基准").get_attribute("aria-pressed") == "true",
        "浏览器后退到 local 历史态保持一致",
    )
    page.go_back()
    page.wait_for_function(
        "() => location.search.includes('run_id=2') && !location.search.includes('benchmark_source')",
        timeout=5000,
    )
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"benchmark\"]') !== null",
        timeout=6000,
    )
    check(
        page.get_by_role("button", name="显式 TDX 基准").get_attribute("aria-pressed") == "true",
        "浏览器后退到默认 TDX 态并恢复基准线",
    )
    page.go_forward()
    page.wait_for_function(
        "() => location.search.includes('benchmark_source=local')",
        timeout=5000,
    )
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check(
        page.locator('[data-series="benchmark"]').count() == 0
        and page.get_by_role("button", name="本地只读基准").get_attribute("aria-pressed") == "true",
        "浏览器前进回 local 态一致",
    )

    # 慢 TDX + 慢事件：核心 local 主事务先展示，不被辅助请求卡住
    before_slow_tdx = STATE["tdx_history_calls"]
    set_delays(
        page,
        {"*benchmark_source=tdx*": 1400, "/api/account/events": 1400},
    )
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="domcontentloaded")
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"equity\"]') !== null && document.body.innerText.includes('累计收益')",
        timeout=4000,
    )
    slow_core_text = page.locator("body").inner_text()
    check(
        "累计收益" in slow_core_text and "权益与回撤" in slow_core_text
        and page.locator('[data-series="equity"]').count() >= 1,
        f"慢 TDX/事件下核心权益与指标先渲染（metrics={'累计收益' in slow_core_text}, title={'权益与回撤' in slow_core_text}, equity={page.locator('[data-series=\"equity\"]').count()}, head={slow_core_text[:160]!r}）",
    )
    check(
        ("正在读取基准" in slow_core_text or "正在读取上证基准" in slow_core_text)
        and page.locator('[data-series="benchmark"]').count() == 0,
        f"慢 TDX 补充期间仅基准显示加载态，不阻塞核心（pending={'正在读取基准' in slow_core_text or '正在读取上证基准' in slow_core_text}, bench={page.locator('[data-series=\"benchmark\"]').count()}, head={slow_core_text[:160]!r}）",
    )
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"benchmark\"]') !== null",
        timeout=7000,
    )
    check(
        STATE["tdx_history_calls"] == before_slow_tdx + 1,
        "慢 TDX 每批仅发起一次补充请求",
    )
    clear_delays(page)
    page.wait_for_load_state("networkidle")

    # 快速来回切源：旧 TDX 慢响应不得覆盖最终 local
    set_delays(page, {"*benchmark_source=tdx*": 1300})
    page.goto(
        account_url("/account?run_id=2&view=overview&benchmark_source=local"),
        wait_until="domcontentloaded",
    )
    page.locator('.metric-strip.account-metrics').wait_for(timeout=4000)
    page.get_by_role("button", name="显式 TDX 基准").click()
    page.wait_for_timeout(120)
    page.get_by_role("button", name="本地只读基准").click()
    page.wait_for_timeout(1700)
    race_text = page.locator("body").inner_text()
    check(
        "benchmark_source=local" in page.url
        and page.get_by_role("button", name="本地只读基准").get_attribute("aria-pressed") == "true"
        and page.locator('[data-series="benchmark"]').count() == 0
        and "本地无经批准的上证指数可信资产" in race_text,
        "快速切源后旧 TDX 响应不覆盖 local 与显示来源",
    )
    clear_delays(page)
    page.wait_for_load_state("networkidle")

    # 版本校验：compact TDX 与主分析 data_version 不一致时不合并旧基准
    STATE["mismatch_data_version_once"] = True
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    page.get_by_test_id("aux-error").wait_for(timeout=6000)
    mismatch_text = page.get_by_test_id("aux-error").inner_text()
    check(
        "基准数据版本已变化" in mismatch_text
        and page.locator('[data-series="benchmark"]').count() == 0,
        "compact 基准 data_version 不一致时不合并旧快照",
    )
    page.get_by_test_id("aux-error").get_by_role("button", name="重试").click()
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"benchmark\"]') !== null",
        timeout=6000,
    )
    page.get_by_test_id("aux-error").wait_for(state="detached", timeout=6000)
    check(
        page.get_by_role("button", name="显式 TDX 基准").get_attribute("aria-pressed") == "true",
        "版本校验重试后恢复一致 TDX 基准",
    )

    # analysis available=false：不能冒充 0/普通空账户，显示明确原因
    STATE["analysis_unavailable"] = True
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    page.get_by_test_id("analysis-unavailable").wait_for(timeout=6000)
    unavailable_text = page.locator("body").inner_text()
    check(
        "批次分析不可用" in unavailable_text
        and "schema_mismatch" in unavailable_text
        and "累计收益" not in unavailable_text,
        "analysis available=false 显示明确原因而非 0/普通空账户",
    )
    STATE["analysis_unavailable"] = False
    page.get_by_test_id("analysis-unavailable").get_by_role(
        "button", name="重试分析").click()
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("累计收益" in page.locator("body").inner_text(), "分析不可用重试后恢复真实详情")

    # 无否决样本样例与有否决样例分开：只有无否决时展示覆盖缺口
    STATE["no_rejected"] = True
    page.goto(ORIGIN + "/", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    no_rej_text = page.get_by_test_id("scan-quality-panel").inner_text()
    check("覆盖缺口" in no_rej_text and "没有否决候选" in no_rej_text, "缺否决样本样例明确展示覆盖缺口")
    check(page.locator('[data-testid="scan-quality-panel"] .group-chart').first.locator(".bar-row").count() == 2, "无否决样例主图仅展示通过组与全候选")
    STATE["no_rejected"] = False

    # 整体 3 日 insufficient_data 时 1 日有效数据仍可切换可见
    STATE["sparse_quality"] = True
    page.goto(ORIGIN + "/?horizon=3", wait_until="networkidle")
    wait_idle(page, '[data-testid="scan-quality-panel"]')
    sparse_3 = page.get_by_test_id("scan-quality-panel").inner_text()
    check("当前 3 日窗口暂无有效样本" in sparse_3, "整体数据不足时 3 日窗口明示无有效样本")
    check(page.get_by_role("button", name="1 日", exact=True).count() == 1 and page.get_by_role("button", name="5 日", exact=True).count() == 1, "数据不足时仍保留 1/3/5 窗口切换")
    page.get_by_role("button", name="1 日", exact=True).click()
    page.wait_for_timeout(150)
    sparse_1 = page.get_by_test_id("scan-quality-panel").inner_text()
    check("2.10%" in sparse_1 and page.locator('[data-testid="scan-quality-panel"] .group-chart').count() >= 1, "3 日整体不足时 1 日有效数据仍可见")
    STATE["sparse_quality"] = False

    # 操盘加载骨架：首次 runs/detail pending、新批次不闪旧详情、同 run 保留、失败/重试
    page.set_viewport_size({"width": 1440, "height": 900})
    page.evaluate("localStorage.removeItem('dq.theme')")
    set_delays(page, {"/api/account/runs": 1200})
    page.goto(account_url("/account"), wait_until="domcontentloaded")
    page.locator('.skeleton-chart').wait_for(state="visible", timeout=4000)
    initial_loading_body = page.locator("body").inner_text()
    check(
        "还没有操盘回测记录" not in initial_loading_body
        and "回测列表加载失败" not in initial_loading_body,
        "操盘首批次加载不闪空态/错误",
    )
    check("累计收益" not in initial_loading_body, "操盘首批次骨架不显示伪 0/旧指标")
    skeleton_chart_height = page.locator('.skeleton-chart').evaluate(
        "el => el.getBoundingClientRect().height"
    )
    check(
        abs(skeleton_chart_height - 300) <= 8,
        f"操盘骨架主图预留接近 300px（{skeleton_chart_height}）",
    )
    check(page.get_by_role("button", name="新建回测").first.is_visible(), "操盘骨架保留头部操作")
    check(page.get_by_role("status").count() >= 1, "操盘骨架提供可访问加载说明")
    check(
        page.evaluate("() => [...document.querySelectorAll('.skeleton')].every(el => !el.matches('button,a,input,select,textarea') && !el.querySelector('button,a,input,select,textarea'))"),
        "操盘骨架不可点击且不进入焦点",
    )
    shot(page, "account-loading-initial-1440")
    account_loading_geo = account_geometry(page)
    page.locator('.skeleton-chart').wait_for(state="detached", timeout=6000)
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("run_id=2" in page.url, "操盘骨架后默认批次写入 URL")
    account_loaded_geo = account_geometry(page)
    check(
        all(
            rect_delta(account_loading_geo[key], account_loaded_geo[key], "top") <= 32
            for key in ("h1", "meta", "tabs", "metrics", "chart", "chartFooter")
        )
        and rect_delta(account_loading_geo["chartFooter"], account_loaded_geo["chartFooter"], "bottom") <= 32
        and rect_delta(account_loading_geo["chart"], account_loaded_geo["chart"], "height") <= 32,
        f"1440 操盘骨架关键区块位置接近最终（loading={account_loading_geo}, loaded={account_loaded_geo}）",
    )
    shot(page, "account-loaded-after-skeleton-1440")
    clear_delays(page)

    # 390 首次加载（深色）骨架几何与无横滚
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("localStorage.setItem('dq.theme', 'dark')")
    set_delays(page, {"/api/account/runs": 1100})
    page.goto(account_url("/account"), wait_until="domcontentloaded")
    page.locator('.skeleton-chart').wait_for(state="visible", timeout=4000)
    assert_no_hscroll(page, "account-loading-initial-390")
    check(
        page.evaluate("document.documentElement.dataset.theme") == "dark",
        "390 操盘加载骨架深色主题生效",
    )
    shot(page, "account-loading-initial-390-dark")
    account_390_loading_geo = account_geometry(page)
    page.locator('.skeleton-chart').wait_for(state="detached", timeout=6000)
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    account_390_loaded_geo = account_geometry(page)
    check(
        all(
            rect_delta(account_390_loading_geo[key], account_390_loaded_geo[key], "top") <= 32
            for key in ("h1", "meta", "tabs", "metrics", "chart", "chartFooter")
        )
        and rect_delta(account_390_loading_geo["chartFooter"], account_390_loaded_geo["chartFooter"], "bottom") <= 32
        and rect_delta(account_390_loading_geo["chart"], account_390_loaded_geo["chart"], "height") <= 32,
        f"390 操盘骨架关键区块位置接近最终（loading={account_390_loading_geo}, loaded={account_390_loaded_geo}）",
    )
    assert_no_hscroll(page, "account-loaded-390")
    shot(page, "account-loaded-after-skeleton-390")
    page.evaluate("localStorage.removeItem('dq.theme')")
    page.get_by_role("button", name="浅色", exact=True).click()
    page.set_viewport_size({"width": 1440, "height": 900})
    clear_delays(page)

    # 新批次切换：延迟 detail 请求，不能闪旧详情或伪空态
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    set_delays(
        page,
        {
            "/api/research/account-analysis": 900,
            "/api/account/events": 900,
        },
    )
    page.locator('button[aria-haspopup="listbox"]').click()
    page.get_by_role("option").filter(has_text="方案乙").click()
    page.locator('.skeleton-chart').wait_for(state="visible", timeout=4000)
    switch_body = page.locator("body").inner_text()
    check("方案乙" in switch_body, "新批次切换保留已知标题/批次选择")
    check(
        "累计收益" not in switch_body and "最大回撤（点击定位）" not in switch_body,
        "新批次 pending 不显示旧批次指标",
    )
    check("暂无快照，无法计算回撤区间" not in switch_body, "新批次 pending 不闪伪空态")
    check(
        page.locator('.skeleton-chart').evaluate("el => Math.abs(el.getBoundingClientRect().height - 300) <= 8"),
        "新批次骨架主图维持约 300px",
    )
    check(page.locator('[aria-busy="true"]').count() >= 1, "新批次骨架标记 aria-busy")
    check(page.locator('.run-meta-bar .skeleton-inline').count() >= 2, "元数据未知快照/已平仓用骨架不伪 0")
    check(
        page.locator(".run-meta-bar").count() == 1
        and page.locator(".account-tabs-skeleton").count() == 0,
        "切换批次保留真实元数据和页签，不重复渲染骨架占位",
    )
    switch_loading_geo = account_geometry(page)
    shot(page, "account-switch-loading-1440")
    page.locator('.skeleton-chart').wait_for(state="detached", timeout=6000)
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check(
        page.locator('[data-series="equity"]').count() >= 1
        and "基准数据不足，不展示差额" not in page.locator("body").inner_text(),
        "新批次核心权益先加载且未误报基准缺失",
    )
    page.wait_for_function(
        "() => document.querySelector('[data-series=\"benchmark\"]') !== null",
        timeout=6000,
    )
    check(
        page.locator('[data-series="benchmark"]').count() >= 1
        and "基准数据不足，不展示差额" not in page.locator("body").inner_text(),
        "核心权益与显式 TDX 基准完成同批加载，不误报缺失",
    )
    check(
        "累计收益" in page.locator("body").inner_text() and "run_id=1" in page.url,
        "新批次加载完成显示对应详情",
    )
    switch_loaded_geo = account_geometry(page)
    check(
        all(
            rect_delta(switch_loading_geo[key], switch_loaded_geo[key], "top") <= 32
            for key in ("meta", "tabs", "metrics", "chart", "chartFooter")
        )
        and rect_delta(switch_loading_geo["chartFooter"], switch_loaded_geo["chartFooter"], "bottom") <= 32,
        f"切换批次骨架与加载后区块位置接近（loading={switch_loading_geo}, loaded={switch_loaded_geo}）",
    )
    clear_delays(page)

    # 已知视图新批次 pending：诊断等有结构占位，不闪旧数据
    page.goto(account_url("/account?run_id=2&view=diagnosis"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    set_delays(
        page,
        {
            "/api/research/account-analysis": 700,
            "/api/account/events": 700,
        },
    )
    page.locator('button[aria-haspopup="listbox"]').click()
    page.get_by_role("option").filter(has_text="方案乙").click()
    page.locator('.skeleton-table').wait_for(state="visible", timeout=4000)
    diag_loading_body = page.locator("body").inner_text()
    check("分组盈亏诊断" not in diag_loading_body, "诊断新批次骨架不显示旧批次诊断")
    check(
        page.locator('.skeleton-table tbody tr').count() >= 1
        and page.locator('[aria-busy="true"]').count() >= 1,
        "诊断新批次展示结构骨架",
    )
    shot(page, "account-switch-diagnosis-loading-1440")
    page.locator('.skeleton-table').wait_for(state="detached", timeout=6000)
    wait_idle(page, 'section[aria-label="分组盈亏诊断"]')
    check(
        "分组盈亏诊断" in page.locator("body").inner_text() and "run_id=1" in page.url,
        "诊断新批次加载完成显示对应诊断",
    )
    clear_delays(page)

    # 同 run 刷新：保留原有已成功内容，不用全页骨架
    page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    set_delays(
        page,
        {
            "/api/research/account-analysis": 700,
            "/api/account/events": 700,
        },
    )
    page.get_by_role("button", name="批次操作").click()
    page.get_by_role("menuitem", name="增量回测").click()
    page.get_by_role("button", name="确认增量回测", exact=True).click()
    page.wait_for_function("() => document.querySelector('[aria-busy=\"true\"]') !== null", timeout=5000)
    check(page.locator('.skeleton-chart').count() == 0, "同 run 刷新不使用全页骨架")
    check("累计收益" in page.locator("body").inner_text(), "同 run 刷新保留已成功内容")
    shot(page, "account-refresh-retain-1440")
    page.wait_for_function("() => document.querySelectorAll('[aria-busy=\"true\"]').length === 0", timeout=6000)
    clear_delays(page)
    check("累计收益" in page.locator("body").inner_text(), "同 run 刷新完成后内容保持")

    # 首批次 runs 失败与重试
    ALLOW_CONSOLE_ERRORS += 1
    STATE["fail_runs_count"] = 1
    page.goto(account_url("/account"), wait_until="networkidle")
    page.get_by_text("回测列表加载失败").first.wait_for(timeout=5000)
    check("回测列表加载失败" in page.locator("body").inner_text(), "操盘首批次失败真实提示")
    check(page.get_by_role("button", name="重试读取").is_visible(), "操盘首批次失败提供重试")
    page.get_by_role("button", name="重试读取").click()
    page.wait_for_load_state("networkidle")
    wait_idle(page, 'section[aria-label="最大回撤区间"]')
    check("累计收益" in page.locator("body").inner_text(), "操盘批次重试后恢复加载")

    # 3) 空态与响应式、主题、弹窗、移动端
    STATE["empty_selection"] = True
    page.goto(ORIGIN + "/", wait_until="networkidle")
    page.get_by_text("当前区间暂无最终入榜龙头").wait_for(timeout=5000)
    empty_sel_text = page.locator("body").inner_text()
    check("当前区间暂无最终入榜龙头" in empty_sel_text and "执行扫描" in empty_sel_text, "选股空态给出明确行动")
    check("证据不足" in empty_sel_text or "没有扫描记录" in empty_sel_text, "扫描质量空/不足态独立展示")
    check("加载失败" not in empty_sel_text, "空区间不误报加载失败")
    shot(page, "selection-empty")
    STATE["empty_selection"] = False

    STATE["empty_runs"] = True
    page.goto(account_url("/account"), wait_until="networkidle")
    page.evaluate("sessionStorage.clear()")
    page.goto(account_url("/account"), wait_until="networkidle")
    page.get_by_text("还没有操盘回测记录").wait_for(timeout=5000)
    empty_acc_text = page.locator("body").inner_text()
    check("新建回测" in empty_acc_text and "操盘策略配置" in empty_acc_text and "查看选股表现" in empty_acc_text, "操盘空态提供三项行动入口")
    shot(page, "account-empty")
    STATE["empty_runs"] = False

    # 390 / 768 / 1280 / 1440 响应式与明暗主题
    viewports = [(390, 844), (768, 1024), (1280, 800), (1440, 900)]
    for width, height in viewports:
        page.set_viewport_size({"width": width, "height": height})
        page.evaluate("window.scrollTo(0,0)")
        page.goto(ORIGIN + "/", wait_until="networkidle")
        wait_idle(page, '[data-testid="scan-quality-panel"]')
        assert_no_hscroll(page, f"selection-{width}")
        if width == 390:
            primary_text = page.locator("header.sticky").inner_text()
            check("选股策略" in primary_text and "操盘策略" in primary_text, "390 顶栏两个中心同时可见")
            primary_boxes = page.locator("header nav a.nav-primary").evaluate_all(
                "els => els.map(e => e.getBoundingClientRect().toJSON())"
            )
            check(all(box["left"] >= 0 and box["right"] <= 390 for box in primary_boxes), "390 双中心入口在视口内")
            header_h = page.locator("header.sticky").evaluate("e => e.getBoundingClientRect().height")
            check(header_h <= 70, f"390 顶栏紧凑单行（h={header_h}）")
            top_layout = page.evaluate(
                """() => {
                  const summary = document.querySelector('section[aria-label="最终入榜龙头概览"]');
                  const stats = summary?.querySelector('.summary-stats');
                  const scan = document.querySelector('[data-testid="scan-quality-panel"]');
                  const firstCard = document.querySelector('.selection-page-stack > .panel');
                  return {
                    summary: summary?.getBoundingClientRect().toJSON(),
                    stats: stats?.getBoundingClientRect().toJSON(),
                    scan: scan?.getBoundingClientRect().toJSON(),
                    firstIsSummary: firstCard === summary,
                  };
                }"""
            )
            check(
                top_layout["summary"] and top_layout["stats"]
                and top_layout["summary"]["top"] >= 0 and top_layout["summary"]["bottom"] <= 844
                and top_layout["stats"]["height"] > 120 and top_layout["firstIsSummary"],
                f"390 首张数据卡片为最终入榜概览且首屏可见（bottom={top_layout['summary']['bottom'] if top_layout['summary'] else None}）",
            )
            check(
                top_layout["scan"] and top_layout["summary"]
                and top_layout["scan"]["top"] > top_layout["summary"]["bottom"],
                "390 筛选诊断位于最终入榜概览下方",
            )
            shot(page, "selection-390")
            chart_width = page.locator('[data-testid="scan-quality-panel"]').evaluate("e => e.getBoundingClientRect().width")
            check(chart_width >= 300, "390 选股主图/面板宽度可用")
            page.locator('[data-testid="scan-quality-panel"] .group-chart').first.scroll_into_view_if_needed()
            reachable_chart_390 = page.locator('[data-testid="scan-quality-panel"] .group-chart').first.bounding_box()
            check(
                reachable_chart_390 is not None and reachable_chart_390["y"] >= 0 and reachable_chart_390["y"] < 844,
                f"390 筛选诊断图可滚动到达（chart.y={reachable_chart_390['y'] if reachable_chart_390 else None}）",
            )
            page.evaluate("window.scrollTo(0, 0)")
            # 移动端工具菜单可达
            page.locator("header.sticky").get_by_role("button", name="研究工具").click()
            check(page.get_by_role("menu", name="研究工具").is_visible(), "390 研究工具菜单展开")
            page.keyboard.press("Escape")
        elif width == 768:
            shot(page, "selection-768")
        elif width == 1280:
            shot(page, "selection-1280")
        else:
            shot(page, "selection-1440")
        if width in (390, 1440):
            page.get_by_role("button", name="深色", exact=True).click()
            shot(page, f"selection-{width}-dark")
            check(page.evaluate("document.documentElement.dataset.theme") == "dark", f"{width} 深色主题生效")
            page.get_by_role("button", name="浅色", exact=True).click()
            check(page.evaluate("document.documentElement.dataset.theme") == "light", f"{width} 浅色主题恢复")

            pending_hint = page.get_by_role("button", name="待回测口径", exact=True)
            pending_hint.focus()
            tooltip = page.locator(
                ".summary-stats [role='tooltip']"
            )
            tooltip.scroll_into_view_if_needed()
            check(
                tooltip.evaluate("""el => {
                  const rect = el.getBoundingClientRect();
                  const x = (rect.left + rect.right) / 2;
                  return [rect.top + 2, rect.bottom - 2].every(y =>
                    el.contains(document.elementFromPoint(x, y)));
                }"""),
                f"{width} 待回测口径提示框上下边缘均未被统计栏裁切",
            )
            page.keyboard.press("Escape")

        page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
        wait_idle(page, 'section[aria-label="最大回撤区间"]')
        assert_no_hscroll(page, f"account-{width}")
        if width == 390:
            header_h = page.locator("header.sticky").evaluate("e => e.getBoundingClientRect().height")
            check(header_h <= 70, f"390 操盘顶栏紧凑（h={header_h}）")
            metric_boxes = page.locator(".metric-strip.account-metrics .metric-cell").evaluate_all(
                "els => els.map(e => e.getBoundingClientRect().toJSON())"
            )
            check(len(metric_boxes) == 4 and all(box["width"] > 100 for box in metric_boxes), "390 操盘四项核心指标可见")
            chart_box = page.locator('[aria-label^="账户权益与回撤曲线"]').first.bounding_box()
            check(chart_box is not None and chart_box["width"] >= 300 and chart_box["width"] <= 390, f"390 操盘主图宽度适配 {chart_box['width'] if chart_box else None}")
            acc_metrics = page.locator(".metric-strip.account-metrics").bounding_box()
            acc_svg = page.locator('[aria-label^="账户权益与回撤曲线"] svg').bounding_box()
            acc_visible = (
                min(acc_svg["y"] + acc_svg["height"], 844) - max(acc_svg["y"], 0)
                if acc_svg
                else 0
            )
            check(
                acc_metrics is not None and acc_metrics["y"] + acc_metrics["height"] <= 844
                and acc_svg is not None and acc_svg["y"] < 844 and acc_visible >= 160,
                f"390 操盘四指标与实际绘图区首屏可见（metrics.bottom={acc_metrics['y'] + acc_metrics['height'] if acc_metrics else None}, svg={acc_svg['y'] if acc_svg else None}..{acc_svg['y'] + acc_svg['height'] if acc_svg else None}, visible={acc_visible}）",
            )
            shot(page, "account-390")
            check_equity_hover_layout(page, "390")
            position_cells = page.locator('[aria-label="回测表现与持仓摘要"] > div').evaluate_all(
                "els => els.map(e => e.getBoundingClientRect().toJSON())"
            )
            check(
                len(position_cells) == 7
                and len({round(box["top"]) for box in position_cells}) == 4
                and all(box["width"] > 120 for box in position_cells)
                and position_cells[-1]["width"] > position_cells[0]["width"] * 1.8,
                f"390 合并摘要六项两列、当前持仓独占一行（{len(position_cells)}）",
            )
            page.locator('section[aria-label="更多指标"]').scroll_into_view_if_needed()
            page.wait_for_timeout(100)
            shot(page, "account-overview-summary-390")
            assert_no_hscroll(page, "account-overview-summary-390")
            page.evaluate("window.scrollTo(0, 0)")
            # 窄屏弹窗不裁切
            page.get_by_role("button", name="新建回测").first.click()
            modal = page.locator('[role="dialog"]')
            modal.wait_for(timeout=4000)
            modal_rect = modal.evaluate("e => ({rect:e.getBoundingClientRect().toJSON(), sw:e.scrollWidth, cw:e.clientWidth, vw:window.innerWidth, vh:window.innerHeight})")
            rect = modal_rect["rect"]
            check(rect["left"] >= 0 and rect["right"] <= 390 and rect["top"] >= 0 and rect["bottom"] <= 844 + 1, f"390 弹窗在视口内 {rect}")
            check(modal_rect["sw"] <= modal_rect["cw"] + 1, "390 弹窗内容不横向裁切")
            shot(page, "account-modal-390")
            page.keyboard.press("Escape")
            # 窄屏提示框不裁切
            page.get_by_role("button", name="批次操作").click()
            page.get_by_role("menuitem", name="增量回测").hover()
            page.wait_for_timeout(100)
            tip_rects = page.locator('[role="tooltip"]').evaluate_all(
                "els => els.filter(e => e.getBoundingClientRect().width > 0).map(e => ({left:e.getBoundingClientRect().left,right:e.getBoundingClientRect().right,sw:e.scrollWidth,cw:e.clientWidth}))"
            )
            check(all(t["left"] >= 0 and t["right"] <= 390 and t["sw"] <= t["cw"] + 1 for t in tip_rects), f"390 提示框不裁切 {tip_rects}")
            page.keyboard.press("Escape")
            page.get_by_role("button", name="深色", exact=True).click()
            shot(page, "account-390-dark")
            page.get_by_role("button", name="浅色", exact=True).click()
        elif width == 768:
            shot(page, "account-768")
            # 触摸/窄屏诊断表局部滚动
            assert_no_hscroll(page, "account-768")
        elif width == 1280:
            shot(page, "account-1280")
            h1 = page.locator("h1").bounding_box()
            chart_box = page.locator('[aria-label^="账户权益与回撤曲线"]').first.bounding_box()
            dd_box = page.locator('section[aria-label="最大回撤区间"]').bounding_box()
            check(h1 is not None and chart_box is not None and dd_box is not None and chart_box["y"] < 800 and chart_box["y"] + chart_box["height"] <= 800 and dd_box["y"] < 800, f"1280 操盘首屏同时可见身份/主图/回撤（chart={chart_box['y'] if chart_box else None}..{(chart_box['y']+chart_box['height']) if chart_box else None}, dd.y={dd_box['y'] if dd_box else None}）")
            page.get_by_role("button", name="深色", exact=True).click()
            shot(page, "account-1280-dark")
            page.get_by_role("button", name="浅色", exact=True).click()
        else:
            shot(page, "account-1440")
            page.get_by_role("button", name="深色", exact=True).click()
            shot(page, "account-1440-dark")
            page.get_by_role("button", name="浅色", exact=True).click()

    # 策略配置页历史结果与浏览不改变选择
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(ORIGIN + "/strategies?strategy=user:sample_alpha", wait_until="networkidle")
    page.get_by_text("该策略的历史回测结果").wait_for(timeout=5000)
    strat_text = page.locator("body").inner_text()
    check("操盘策略配置" in strat_text, "策略配置页新标题可见")
    check("示例回测 · 方案甲" in strat_text and "查看该历史结果" in strat_text, "策略配置页按所选策略展示历史结果")
    check("浏览不改变已保存选择" in strat_text, "策略配置页说明浏览不改变已保存选择")
    shot(page, "strategies-1280")

    # 买卖点回放页重命名
    page.goto(ORIGIN + "/bs", wait_until="networkidle")
    page.wait_for_timeout(300)
    bs_text = page.locator("body").inner_text()
    check("买卖点回放" in bs_text and "假想信号研究" in bs_text, "买卖点回放页命名与假想信号研究说明")
    check("策略回测" not in page.locator("header.sticky").inner_text(), "导航不再使用策略回测旧称")
    shot(page, "bs-1280")

    # 单独验证大量交易时明细仍为固定高度，恢复原隔离夹具。
    original_trades = ACCOUNT[2]["trades"]["data"]
    ACCOUNT[2]["trades"]["data"] = original_trades + [
        dict(original_trades[0], code=str(601000 + i), name=f"多笔交易{i}") for i in range(20)
    ]
    try:
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(account_url("/account?run_id=2&view=overview"), wait_until="networkidle")
        wait_idle(page, 'section[aria-label="最大回撤区间"]')
        check_equity_hover_layout(page, "390 多笔交易", first_trade_count=21)
        assert_no_hscroll(page, "390 多笔交易")
    finally:
        ACCOUNT[2]["trades"]["data"] = original_trades

    browser.close()

check(not page_errors, f"无页面脚本/控制台错误：{page_errors[:3]}")

print("\nSummary:", f"{CHECKS - len(FAILURES)}/{CHECKS} checks passed", flush=True)
if FAILURES:
    print("Failures:", flush=True)
    for item in FAILURES:
        print(" -", item, flush=True)
    sys.exit(1)
print("Screenshots saved to", OUT, flush=True)
