"""sim-trade 实时决策/真实账本/恢复/干跑/调度测试（隔离 fake broker + 假时钟）。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra.models import KBar
from dragon_quant.infra.storage._base import _connect, _ensure_schema
from dragon_quant.review_account.live_trade import storage as signal_store
from dragon_quant.review_account.live_trade.live_data import (
    LiveMarketData, aggregate_5min, minute_times,
)
from dragon_quant.review_account.live_trade.live_plan import run_live_plan
from dragon_quant.review_account.market import at
from dragon_quant.sim_trade import ledger, storage as sim_storage
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.infra.storage import connection as _storage_connection
from dragon_quant.infra.assets import db as _assets_db
from dragon_quant.tests.support import TEST_DB_PATH_ATTR

# 捕获 pytest 收集时的原始连接入口；守卫据此识别未验证补丁。
_ORIGINAL_BASE_CONNECT = _connect
_ORIGINAL_DRAGON_CONNECT = _storage_connection._connect
_ORIGINAL_ASSETS_CONNECT = _assets_db._connect

SH = timezone(timedelta(hours=8))
DAY = "2026-09-07"
PREV = "2026-09-04"


def _real_data_root_for_guard() -> Path:
    """独立于 DQ_DATA_DIR 的真实数据根（与 conftest 哨兵同口径）。"""
    import os
    import sys

    home = Path(os.environ.get("HOME") or Path.home()).expanduser().resolve()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        return (base / "dragon-quant").resolve()
    if sys.platform == "darwin":
        return (home / "Library" / "Application Support" / "dragon-quant").resolve()
    xdg = os.environ.get("XDG_DATA_HOME") or home / ".local" / "share"
    return (Path(xdg) / "dragon-quant").resolve()


def _safe_temp_roots() -> set[Path]:
    import os
    import tempfile

    roots = {Path(tempfile.gettempdir()).resolve()}
    for raw in (os.environ.get("TMPDIR"), os.environ.get("TEMP"),
                os.environ.get("TMP"), "/tmp", "/private/tmp"):
        if raw:
            roots.add(Path(raw).resolve())
    return roots


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _assert_isolated_path(value, *, label: str, isolated_root: Path,
                          real_root: Path) -> Path:
    path = Path(value).expanduser().resolve()
    if (path == real_root or _is_within(path, real_root)
            or _is_within(real_root, path)):
        raise RuntimeError(
            f"测试辅助函数拒绝访问真实数据路径（{label}={path}）；"
            "只能在显式隔离的 pytest/temp 数据根运行")
    if not (path == isolated_root or _is_within(path, isolated_root)):
        raise RuntimeError(
            f"测试辅助函数拒绝隔离根之外的路径（{label}={path}；"
            f"isolated_root={isolated_root}）")
    return path


def _explicit_test_patch_target(fn, label: str) -> Path:
    """仅接受显式隔离测试 seam 标记；其他连接补丁 fail-closed。"""
    from unittest.mock import NonCallableMock

    if isinstance(fn, NonCallableMock):
        target = getattr(fn, "side_effect", None)
    else:
        target = fn
    path = getattr(target, TEST_DB_PATH_ATTR, None)
    if not isinstance(path, (str, Path)) or not str(path):
        raise RuntimeError(
            f"测试连接入口 {label} 被未验证的补丁替换；拒绝执行")
    return Path(path)


def _require_isolated_test_storage() -> None:
    """fail-closed 守卫：阻止非 pytest 调用把夹具写入真实 DB。

    pytest conftest 设置 ``DQ_TEST_ISOLATED_DATA_DIR`` 指向一次性临时根；守卫要求
    实际 paths 常量、模块绑定路径与连接目标全部位于该同一隔离根内，且根不在真实
    数据路径下。连接入口只接受捕获的原始函数或显式隔离 ``patch_storage_dbs`` seam；
    任意其他补丁一律 fail-closed，不做通用 callable/闭包目标推断。
    """
    import os
    from dragon_quant.infra.storage import paths as storage_paths

    real_root = _real_data_root_for_guard()
    temp_roots = _safe_temp_roots()
    raw_isolated = os.environ.get("DQ_TEST_ISOLATED_DATA_DIR", "").strip()
    if not raw_isolated:
        raise RuntimeError(
            "测试辅助函数需要显式隔离的 pytest/temp 根"
            "（缺少 DQ_TEST_ISOLATED_DATA_DIR），拒绝执行")
    isolated_root = Path(raw_isolated).expanduser().resolve()
    if (isolated_root == real_root or _is_within(isolated_root, real_root)
            or _is_within(real_root, isolated_root)):
        raise RuntimeError(
            f"测试辅助函数拒绝真实数据路径隔离根：{isolated_root}")
    if not any(isolated_root == root or _is_within(isolated_root, root)
               for root in temp_roots):
        raise RuntimeError(
            f"测试辅助函数拒绝非临时隔离根：{isolated_root}")

    for label, value in (
            ("paths.DATA_DIR", storage_paths.DATA_DIR),
            ("paths.DB_PATH", storage_paths.DB_PATH),
            ("paths.ASSETS_DB_PATH", storage_paths.ASSETS_DB_PATH),
            ("connection.DB_PATH", _storage_connection.DB_PATH),
            ("assets_db.ASSETS_DB_PATH", _assets_db.ASSETS_DB_PATH)):
        _assert_isolated_path(value, label=label,
                              isolated_root=isolated_root, real_root=real_root)

    if globals().get("_connect") is not _ORIGINAL_BASE_CONNECT:
        raise RuntimeError("dragon._connect 被未验证的补丁替换；拒绝执行")
    if _storage_connection._connect is _ORIGINAL_DRAGON_CONNECT:
        dragon_target = Path(_storage_connection.DB_PATH)
    else:
        dragon_target = _explicit_test_patch_target(
            _storage_connection._connect, "dragon._connect")
    if _assets_db._connect is _ORIGINAL_ASSETS_CONNECT:
        assets_target = Path(_assets_db.ASSETS_DB_PATH)
    else:
        assets_target = _explicit_test_patch_target(
            _assets_db._connect, "assets_db._connect")
    for label, target in (("dragon._connect", dragon_target),
                          ("assets_db._connect", assets_target)):
        _assert_isolated_path(target, label=label,
                              isolated_root=isolated_root, real_root=real_root)


def _clear() -> None:
    _require_isolated_test_storage()
    conn = _connect()
    try:
        _ensure_schema(conn)
        for table in ("sim_trade_orders", "sim_trade_fills",
                      "sim_trade_ledger_positions", "sim_trade_account_state",
                      "sim_trade_recovery_audit", "sim_trade_unresolved",
                      "sim_trade_day_prep", "buy_sell_signals"):
            conn.execute(f"DELETE FROM {table}")
        conn.commit()
    finally:
        conn.close()


def _history(day=DAY, price=10.0, rising=True):
    end = datetime.fromisoformat(day).date()
    days = []
    d = end - timedelta(days=60)
    while d < end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    bars = []
    for i, d in enumerate(days[-30:]):
        base = price if not rising else price * (1 - 0.002 * (len(days[-30:]) - i))
        bars.append(KBar(at(d.isoformat(), "15:00"), 1_000_000, base, base + .2,
                         base - .2, base, 0, 0, 12.0, 1_000_000_000))
    return bars


def _seed_prep() -> None:
    _require_isolated_test_storage()
    from dragon_quant.infra.assets import db as assets_db
    payload = {
        "version": "0.8",
        "trade_date": PREV,
        "sentiment": {"position_pct": 0.6, "degraded": []},
        "candidates": [{
            "code": "600001", "name": "样本", "trade_date": PREV,
            "is_true_dragon": True, "composite_score": 80,
            "facts": {}, "concepts": ["AI"],
        }],
        "review_candidates": [{
            "code": "600001", "name": "样本", "trade_date": PREV,
            "eligibility": "eligible", "position_pct": 50.0,
            "review_score": 80.0, "review_grade": "A",
            "role": "leader", "reason_code": "ok",
        }],
        "main_boards": [], "macro": {"available": False},
        "dragon_source": {"window_days": 5, "dates": []},
    }
    assets_db.save_prep_snapshot(PREV, payload, source="v2")


def _minute_series(day=DAY, opening=10.02, *, path=None):
    times = minute_times(day)
    out = []
    for idx, ts in enumerate(times):
        price = opening if path is None else path(idx, ts)
        # path returns close; build bar around it with same open/high/low ±
        o = price
        out.append(KBar(ts, 10_000, o, o + 0.02, o - 0.02, price, 0, 0, 0.1, 1_000_000))
    return out


class FakeLiveData(LiveMarketData):
    def __init__(self, *, day=DAY, opening=10.02, minute_path=None,
                 auction_opens=None, history=None):
        super().__init__()
        self.day = day
        self.opening = opening
        self.minute_path = minute_path
        self.auction_opens = dict(auction_opens or {})
        self._hist = history or _history(day)
        self._minutes = None
        self.minute_loader = self._load_minutes

    def calendar(self, day):
        return [PREV, day]

    def daily(self, code, day):
        return list(self._hist)

    def _load_minutes(self, code, day):
        if self._minutes is None:
            self._minutes = _minute_series(day, self.opening, path=self.minute_path)
        return list(self._minutes)

    def opening_from_auction(self, code, day):
        return self.auction_opens.get(code, self.opening)


class FakeBroker:
    """可控 fake broker：normal/fill/reject/partial/empty/unknown_transport。"""

    def __init__(self, *, mode="fill", cash=100000.0):
        self.mode = mode
        self.connected = False
        self.cash_available = cash
        self.nav = cash
        self.cum_inout = cash
        self.positions: list[dict] = []
        self.orders: list[dict] = []
        self.execs: list[dict] = []
        self.seq = 0
        self.calls: list[dict] = []
        self.cash_account_id = "acct-test"
        self.simulation_mode = "simulate"
        self.day = DAY
        self.fill_price = 10.02

    def get_simulation_evidence(self):
        mode = self.simulation_mode
        if mode == "missing":
            return {}
        if mode == "unverified":
            return {"schema": 1, "account_id": self.cash_account_id,
                    "source": "unverified", "account_type": "unverified",
                    "channel_type": "unknown", "channel_id": "",
                    "reason": "unverified_fixture"}
        if mode == "live":
            return {"schema": 1, "account_id": self.cash_account_id,
                    "source": "gm_account_channel", "account_type": "live",
                    "channel_type": "Type_Live", "channel_id": "chan-live",
                    "reason": ""}
        if mode == "mismatch":
            return {"schema": 1, "account_id": "other-account",
                    "source": "gm_account_channel", "account_type": "simulate",
                    "channel_type": "Type_Simulate", "channel_id": "chan-sim",
                    "reason": ""}
        return {"schema": 1, "account_id": self.cash_account_id,
                "source": "gm_account_channel", "account_type": "simulate",
                "channel_type": "Type_Simulate", "channel_id": "chan-sim",
                "reason": ""}

    def set_positions(self, positions):
        self.positions = positions

    def connect(self):
        self.connected = True

    def close(self):
        self.connected = False

    def get_cash(self):
        return {"account_id": self.cash_account_id, "available": self.cash_available,
                "nav": self.nav, "cum_inout": self.cum_inout}

    def get_positions(self):
        return list(self.positions)

    def get_orders(self):
        return list(self.orders)

    def get_execution_reports(self):
        return list(self.execs)

    def order_volume(self, *, symbol, volume, side, position_effect,
                     order_type="market", price=0.0, cl_ord_id=""):
        self.seq += 1
        self.calls.append({"symbol": symbol, "volume": volume, "side": side,
                           "cl_ord_id": cl_ord_id})
        if self.mode == "empty":
            return []
        if self.mode == "transport":
            raise sim_main.BrokerError("transport", "连接中断")
        status = 1
        reject = ""
        if self.mode == "reject":
            status, reject = 8, "模拟拒单"
        filled = 0
        if self.mode in ("fill", "partial"):
            filled = volume if self.mode == "fill" else max(0, volume // 2)
            status = 3 if self.mode == "fill" else 2
        order = {
            "account_id": self.cash_account_id,
            "cl_ord_id": cl_ord_id or f"cl-{self.seq}",
            "order_id": f"BO-{self.seq}",
            "symbol": symbol, "side": 1 if side == "BUY" else 2,
            "status": status, "volume": volume, "price": price,
            "filled_volume": filled, "filled_vwap": self.fill_price if filled else 0.0,
            "filled_commission": 5.0 if filled else 0.0,
            "ord_rej_reason_detail": reject,
            "created_at": f"{self.day} 09:31:00",
        }
        self.orders.append(order)
        if filled:
            exec_id = f"E-{self.seq}"
            px = self.fill_price
            self.execs.append({
                "account_id": self.cash_account_id,
                "cl_ord_id": order["cl_ord_id"], "order_id": order["order_id"],
                "exec_id": exec_id, "symbol": symbol,
                "side": order["side"], "exec_type": 15, "price": px,
                "volume": filled, "amount": px * filled, "commission": 5.0,
                "created_at": f"{self.day} 09:31:01",
            })
            code = symbol.split(".")[-1]
            fee = 5.0
            amount = px * filled
            if side == "BUY":
                self.cash_available -= amount + fee
                pos = next((p for p in self.positions if p["symbol"] == symbol), None)
                if pos:
                    pos["volume"] += filled
                    pos["available"] += filled
                else:
                    self.positions.append({
                        "symbol": symbol, "volume": filled, "available": filled,
                        "vwap": px, "price": px,
                    })
            else:
                self.cash_available += amount - fee
                pos = next((p for p in self.positions if p["symbol"] == symbol), None)
                if pos:
                    pos["volume"] = max(0, pos["volume"] - filled)
                    pos["available"] = max(0, pos["available"] - filled)
        return [order]


def _cfg_overrides(**kw):
    base = {"account_id": "acct-test", "token": "tok-secret-1234",
            "strategy_id": "strat-1", "endpoint": "127.0.0.1:7001",
            "sidecar_cmd": "false"}
    base.update(kw)
    return base


def _prep_ok(*_a, **_k):
    return {"ok": True, "auction_ok": True, "factor_ok": True,
            "buy_allowed": True, "degraded": [], "auction": {}, "factor": {}}


def _seed_position(code="600001", qty=1000, entry=10.0, entry_date=PREV,
                   account="acct-test", name="样本", strategy_ref=None):
    cash = 100000.0
    return sim_storage.insert_ledger_position(
        account_id=account, code=code, name=name, qty=qty, entry_price=entry,
        cost=entry * qty, entry_date=entry_date, entry_ts=at(entry_date, "09:30"),
        strategy_ref=strategy_ref or {"strategy_id": "builtin:bs_optimized"},
        strategy_id="builtin:bs_optimized")


class _StepClock:
    def __init__(self, moments):
        self.moments = [datetime.fromisoformat(m) for m in moments]
        self.idx = 0

    def now(self, tz=None):
        return self.moments[min(self.idx, len(self.moments) - 1)]

    def advance_to_next(self):
        if self.idx < len(self.moments) - 1:
            self.idx += 1


def _run_cli_like(*, clock, data, broker, prep_fn=None, dry_run=False,
                  once=False, poll_seconds=60, max_iterations=None,
                  strategy_params=None, out_lines=None, seed_prep=True):
    if seed_prep:
        _seed_prep()
    if strategy_params is None:
        strategy_params = {"require_rising_ma5": False}
    clock_state = {"advance": None}

    def sleep_fn(_seconds):
        clock.advance_to_next()

    return sim_main.run_sim_trade(
        once=once, dry_run=dry_run, poll_seconds=poll_seconds,
        strategy_params=strategy_params,
        services=None, selection=None,
        cli_overrides=_cfg_overrides() if not dry_run else None,
        env={}, as_json=True, out=(out_lines or []).append,
        sleep=sleep_fn, clock_obj=clock, max_iterations=max_iterations,
        data=data, prep_fn=prep_fn or _prep_ok,
        broker_factory=(lambda: broker) if not dry_run else None,
    )


# ── 时间推进/买入窗口/卖出每分钟/尾盘/收盘 ─────────────────────────────

def test_full_clock_progression_plan_revalidate_sell_minute_late_and_close():
    _clear()
    # 已有 T-1 持仓（T+1 可卖），与当日买入候选不同 code
    _seed_position(code="600002", name="旧仓", entry=10.0)
    clock = _StepClock([
        f"{DAY}T09:25:30+08:00", f"{DAY}T09:30:30+08:00",
        f"{DAY}T09:31:30+08:00", f"{DAY}T09:36:30+08:00",
        f"{DAY}T14:55:30+08:00", f"{DAY}T14:57:30+08:00",
        f"{DAY}T15:00:30+08:00",
    ])
    # 09:25 计划时无分钟K；09:31 开盘回踩买点成交；09:36 旧仓急跌触发分钟止损；
    # 14:55 尾盘弱收盘规则；14:57 禁止新市价单；15:00 最终刷新。
    def path(idx, ts):
        hm = datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M")
        if hm < "09:36":
            return 10.02
        if hm < "14:50":
            return 9.60  # 触发分钟/日级止损
        return 10.0

    data = FakeLiveData(opening=10.02, minute_path=path,
                        auction_opens={"600001": 10.02})
    broker = FakeBroker(mode="fill", cash=100000.0)
    broker.set_positions([{"symbol": "SHSE.600002", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    lines = []
    payload = _run_cli_like(clock=clock, data=data, broker=broker,
                            prep_fn=_prep_ok, out_lines=lines)
    assert payload["ok"] is True
    assert payload["cycles"] >= 4
    assert payload["final"] is True
    assert payload["prep"]["ok"] is True
    # 09:25 计划产生 planned 开盘买入意图，09:30 后以新鲜数据重新校验并成交
    assert payload["buy_plan"]
    assert payload["buy_plan"][0]["status"] == "planned"
    fills = sim_storage.list_fills(account_id="acct-test")
    assert any(f["volume"] > 0 for f in fills)
    # 真实成交驱动账本（数量等于真实成交数量，不多不少）
    positions = sim_storage.list_ledger_positions("acct-test", status="open")
    assert any(p["code"] == "600001" and p["qty"] > 0 for p in positions)
    orders = sim_storage.list_orders(account_id="acct-test")
    buy_orders = [o for o in orders if o["side"] == "BUY"]
    assert buy_orders and buy_orders[0]["filled_qty"] == next(
        p["qty"] for p in positions if p["code"] == "600001")
    # 09:30 尚无已完成分钟证据，不凭旧数据发单；09:31 新鲜分钟确认后才发
    assert at(DAY, "09:31") <= buy_orders[0]["decision_ts"] < at(DAY, "09:32")
    assert orders and all(o["account_id"] == "acct-test" for o in orders)
    # 09:36 分钟卖出（旧仓在 5 分钟槽位之间，而非旧 5 分钟回放）
    sell_orders = [o for o in orders if o["side"] == "SELL"]
    assert sell_orders and sell_orders[0]["code"] == "600002"
    # 14:57 后不再发市价单
    assert not any("14:57" in (o.get("created_at") or "") for o in orders)


def test_sell_runs_every_minute_even_when_prep_fails_and_no_candidates():
    _clear()
    _seed_position()
    broker = FakeBroker(mode="fill", cash=10000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    clock = _StepClock([f"{DAY}T09:38:30+08:00"])
    data = FakeLiveData(
        opening=10.0,
        minute_path=lambda idx, ts: 9.5
        if datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M") >= "09:31"
        else 10.0)
    def prep_fail(*_a, **_k):
        return {"ok": False, "auction_ok": False, "factor_ok": False,
                "buy_allowed": False, "degraded": ["auction_failed: boom"]}
    lines = []
    payload = _run_cli_like(clock=clock, data=data, broker=broker,
                            prep_fn=prep_fail, once=True, out_lines=lines)
    # 卖出仍执行；但买入前置失败在有效买入窗口内必须如实报告未完成/非零
    assert payload["ok"] is False
    assert any("prep" in r for r in payload["incomplete"])
    orders = sim_storage.list_orders(account_id="acct-test")
    assert any(o["side"] == "SELL" and o["status"] in ("filled", "accepted", "partial")
               for o in orders)
    assert payload["tick"]["buy_status"]["allowed"] is False


def test_minute_stop_between_5m_slots_uses_real_minute_bar_and_peak_ordering():
    _clear()
    pos_id = _seed_position(entry=10.0)
    broker = FakeBroker(mode="fill", cash=10000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    # 09:36 前上涨至 10.9 更新峰值，09:37 单分钟跌到 9.6 触发止损（5 分钟尚未收完）
    def path(idx, ts):
        hm = datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M")
        if hm <= "09:36":
            return 10.9
        if hm == "09:37":
            return 9.6
        return 10.0
    data = FakeLiveData(opening=10.0, minute_path=path)
    clock1 = _StepClock([f"{DAY}T09:36:30+08:00"])
    _run_cli_like(clock=clock1, data=data, broker=broker, prep_fn=_prep_ok,
                  once=True)
    row = sim_storage.get_ledger_position(pos_id)
    assert row["highest_price"] >= 10.9
    clock2 = _StepClock([f"{DAY}T09:37:30+08:00"])
    payload = _run_cli_like(clock=clock2, data=data, broker=broker,
                            prep_fn=_prep_ok, once=True)
    sell = [o for o in sim_storage.list_orders(account_id="acct-test")
            if o["side"] == "SELL"]
    assert sell and sell[0]["reason_code"] in (
        "first_day_stop_loss", "hard_stop_loss")


def test_sell_5min_rule_uses_5min_bars_and_late_rule_1455_window():
    _clear()
    _seed_position(entry=10.75, entry_date="2026-09-03")
    broker = FakeBroker(mode="reject", cash=10000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.75, "price": 10.75}])
    # 高开 7%+ 首根 5 分钟未封板 -> 09:35 high_open_clear（5分钟规则）
    data = FakeLiveData(opening=10.75, minute_path=lambda idx, ts: 10.75)
    clock = _StepClock([f"{DAY}T09:35:30+08:00"])
    _run_cli_like(clock=clock, data=data, broker=broker, prep_fn=_prep_ok,
                  once=True)
    orders = sim_storage.list_orders(account_id="acct-test")
    sell = [o for o in orders if o["side"] == "SELL"]
    assert sell and sell[0]["reason_code"] == "high_open_7pct_no_limit_5m_clear"
    assert sell[0]["status"] == "rejected"


def test_restart_recovery_pending_unknown_and_exact_id_only():
    _clear()
    # 1) 滞留在 submitted_at 之前的 pending -> 启动安全 skipped
    oid1, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:25"), code="600002",
        name="样本2", symbol="SHSE.600002", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="acct-test")
    # 2) 已尝试提交但无回执的 pending -> unknown，阻断新买单
    oid2, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:26"), code="600003",
        name="样本3", symbol="SHSE.600003", side="BUY", leg="buy", qty=200,
        ref_price=10.0, account_id="acct-test")
    sim_storage.update_order(oid2, submitted_at=f"{DAY}T09:26:01+08:00")
    changed = ledger.recover_stale_pending("acct-test")
    assert {c["status"] for c in changed} == {"skipped", "unknown"}
    assert sim_storage.get_order(oid1)["status"] == "skipped"
    assert sim_storage.get_order(oid2)["status"] == "unknown"
    # 未知委托进入对账门禁：block_new_buys
    view = ledger.build_account_view(
        "acct-test", DAY, {"cash": {"available": 100000, "nav": 100000},
                           "positions": [], "orders": [], "exec_reports": []},
        1)
    assert view["block_new_buys"] is True
    assert any(u["reason"] == "unknown_order" for u in view["unresolved"])
    # 精确 ID 恢复：代码/方向/量不符拒绝
    snap_bad = {"cash": {"account_id": "acct-test"},
                "orders": [{"order_id": "B-X", "symbol": "SHSE.600003",
                            "side": 1, "status": 1, "volume": 999,
                            "created_at": "2026-09-07 09:26:00"}]}
    with pytest.raises(ValueError, match="数量不一致"):
        ledger.recover_order(account_id="acct-test", order_id=oid2,
                             broker_order_id="B-X", snapshot=snap_bad)
    assert sim_storage.get_order(oid2)["status"] == "unknown"
    # 精确匹配成功关联并更新状态
    snap_ok = {"cash": {"account_id": "acct-test"},
               "orders": [{"order_id": "B-OK", "symbol": "SHSE.600003",
                           "side": 1, "status": 1, "volume": 200,
                           "cl_ord_id": "cl-ok", "filled_volume": 0,
                           "filled_vwap": 0.0, "filled_commission": 0.0,
                           "ord_rej_reason_detail": "",
                           "created_at": "2026-09-07 09:26:00"}]}
    ledger.recover_order(account_id="acct-test", order_id=oid2,
                         broker_order_id="B-OK", snapshot=snap_ok)
    recovered = sim_storage.get_order(oid2)
    assert recovered["status"] == "accepted" and recovered["broker_order_id"] == "B-OK"
    assert sim_storage.list_recovery_audit("acct-test", order_id=oid2)
    # 人工确认未发单恢复另一滞留单
    oid3, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:27"), code="600004",
        name="样本4", symbol="SHSE.600004", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="acct-test")
    sim_storage.update_order(oid3, submitted_at=f"{DAY}T09:27:01+08:00",
                             status="unknown")
    ledger.recover_order(account_id="acct-test", order_id=oid3,
                         confirm_not_sent=True, note="券商无此单",
                         snapshot={"cash": {"account_id": "acct-test"},
                                   "orders": [], "queried_date": DAY})
    assert sim_storage.get_order(oid3)["status"] == "cancelled"


def test_ledger_partial_fill_reject_skip_restart_and_account_isolation():
    _clear()
    broker = FakeBroker(mode="partial", cash=100000.0)
    data = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
    clock = _StepClock([f"{DAY}T09:31:30+08:00"])
    _run_cli_like(clock=clock, data=data, broker=broker, prep_fn=_prep_ok,
                  once=True)
    orders = sim_storage.list_orders(account_id="acct-test")
    assert orders and orders[0]["status"] == "partial"
    pos = sim_storage.list_ledger_positions("acct-test", status="open")
    assert pos and pos[0]["qty"] == orders[0]["filled_qty"]
    # 跨账户：同 (trade_date,decision_ts,code,side) 不冲突，账本/委托隔离
    oid_b, created_b = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=orders[0]["decision_ts"], code="600001",
        name="样本", symbol="SHSE.600001", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="acct-other")
    assert created_b is True and oid_b != orders[0]["id"]
    assert sim_storage.list_orders(account_id="acct-other")[0]["account_id"] == "acct-other"
    assert len(sim_storage.list_ledger_positions("acct-other")) == 0
    # 拒单不产生虚假持仓
    _clear()
    broker2 = FakeBroker(mode="reject", cash=100000.0)
    clock2 = _StepClock([f"{DAY}T09:31:30+08:00"])
    _run_cli_like(clock=clock2, data=data, broker=broker2, prep_fn=_prep_ok,
                  once=True)
    assert sim_storage.list_ledger_positions("acct-test") == []
    assert sim_storage.list_orders(account_id="acct-test")[0]["status"] == "rejected"


def test_reconciliation_unexplained_blocks_buys_but_known_sell_allowed():
    _clear()
    _seed_position(entry=10.0)
    broker = FakeBroker(mode="fill", cash=100000.0)
    # 券商多出未归属外部持仓 -> 未解释差异阻断新买入
    broker.set_positions([
        {"symbol": "SHSE.600001", "volume": 1000, "available": 1000,
         "vwap": 10.0, "price": 10.0},
        {"symbol": "SHSE.600009", "volume": 500, "available": 500,
         "vwap": 20.0, "price": 20.0},
    ])
    data = FakeLiveData(
        opening=10.0,
        minute_path=lambda idx, ts: 9.5
        if datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M") >= "09:31"
        else 10.0)
    clock = _StepClock([f"{DAY}T09:32:30+08:00"])
    payload = _run_cli_like(clock=clock, data=data, broker=broker,
                            prep_fn=_prep_ok, once=True)
    recon = payload["reconciliation"]
    assert any(d["code"] == "600009" and not d["explained"] for d in recon)
    assert any(u["reason"] == "external_or_unowned_position"
               for u in payload["unresolved"])
    # 已知持仓的保护性卖出仍可执行
    orders = sim_storage.list_orders(account_id="acct-test")
    assert any(o["side"] == "SELL" for o in orders)


def test_dry_run_isolated_no_credentials_no_writes_and_plans():
    _clear()
    before_conn = _connect()
    try:
        _ensure_schema(before_conn)
        def snap():
            return {t: before_conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("buy_sell_signals", "sim_trade_orders",
                              "sim_trade_fills", "sim_trade_ledger_positions")}
        before = snap()
    finally:
        before_conn.close()
    broker_calls = []
    _seed_prep()
    data = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
    clock = _StepClock([f"{DAY}T09:31:30+08:00"])
    lines = []
    payload = sim_main.run_sim_trade(
        once=True, dry_run=True, poll_seconds=60,
        strategy_params={"require_rising_ma5": False}, services=None,
        cli_overrides=None, env={}, as_json=True, out=lines.append,
        clock_obj=clock, data=data, prep_fn=_prep_ok)
    assert payload["dry_run"] is True
    assert payload["orders"] == []
    planned = payload["tick"]["planned_orders"]
    assert any(p["status"] == "would_send" and p["decision"]["code"] == "600001"
               for p in planned)
    after_conn = _connect()
    try:
        after = {t: after_conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("buy_sell_signals", "sim_trade_orders",
                           "sim_trade_fills", "sim_trade_ledger_positions")}
    finally:
        after_conn.close()
    assert before == after


def test_sell_live_and_buy_live_plan_readonly_and_legacy_rejection():
    _clear()
    _seed_prep()
    pos_id = _seed_position(entry=10.0)
    # 无 broker reader：sell --live 只读账本与行情，不写任何状态
    data = FakeLiveData(
        opening=10.0,
        minute_path=lambda idx, ts: 9.5
        if datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M") >= "09:31"
        else 10.0)
    now = datetime.fromisoformat(f"{DAY}T09:32:30+08:00")
    prev = runtime_clock.set_clock(FixedClock(now))
    try:
        sell_plan = run_live_plan(
            "sell", strategy_params={"require_rising_ma5": False},
            data=data, account_id="acct-test", broker_reader=lambda: None)
        buy_plan = run_live_plan(
            "buy", strategy_params={"require_rising_ma5": False},
            data=data, account_id="acct-test", broker_reader=lambda: None)
    finally:
        runtime_clock.set_clock(prev)
    assert sell_plan["mode"] == "live_sell"
    assert sell_plan["intents"] and sell_plan["intents"][0]["side"] == "SELL"
    assert "qty" in sell_plan["intents"][0]
    assert buy_plan["mode"] == "live_buy"
    # 只读：委托/成交/账本/信号均未变化
    assert sim_storage.list_orders(account_id="acct-test") == []
    assert sim_storage.list_fills(account_id="acct-test") == []
    assert sim_storage.get_ledger_position(pos_id)["qty"] == 1000
    assert signal_store.list_all_signals("v2") == []
    # 旧参数冲突由命令层拒绝（live 模式）
    from dragon_quant.commands.buy_sell import _run_live

    class Args:
        live = True
        date = "20260907"
        at = None
        force = False
        source = "v2"
        config = None
        workspace = None
        strategy = None
    with pytest.raises(ValueError, match="不接受历史/强制参数"):
        _run_live(Args(), None, "buy")


def test_minute_data_rejects_other_day_gap_and_incomplete():
    from dragon_quant.review_account.data import DataCoverageError

    data = FakeLiveData(opening=10.0)
    bars = _minute_series(DAY, 10.0)
    # 非当日混入
    bad = [KBar(at(PREV, "15:00"), 1, 10, 10, 10, 10, 0, 0, 0, 0), *bars]
    from dragon_quant.review_account.live_trade.live_data import _normalize_minute_bars
    with pytest.raises(DataCoverageError, match="非当日"):
        _normalize_minute_bars(bad, DAY, at(DAY, "10:00"))
    # 缺根
    gap = bars[:5] + bars[6:]
    with pytest.raises(DataCoverageError, match="不连续"):
        _normalize_minute_bars(gap, DAY, at(DAY, "10:00"))
    # 当日未过首分钟
    with pytest.raises(DataCoverageError, match="尚无"):
        _normalize_minute_bars(bars, DAY, at(DAY, "09:30") + 1)


def test_factor_pit_loader_filters_unavailable_future_values(monkeypatch):
    from dragon_quant.review_account.live_trade import live_engine
    calls = []
    def fake_get(trade_date, names=None, codes=None, versions=None, db_path=None):
        calls.append((trade_date, names, codes, versions))
        return {
            "values": {"600001": {"f_early": 1.0, "f_late": 2.0}},
            "available_at": {"600001": {
                "f_early": f"{DAY}T09:20:00", "f_late": f"{DAY}T10:30:00"}},
        }
    monkeypatch.setattr(live_engine.factor_store, "get_day_values", fake_get)
    loader = live_engine.make_pit_factor_loader(at(DAY, "09:30"))
    out = loader(DAY, ["f_early", "f_late"], ["600001"],
                 {"f_early": "v1", "f_late": "v1"})
    assert out == {"600001": {"f_early": 1.0}}


def test_late_rule_only_1455_and_no_market_order_after_1457_and_final_audit():
    _clear()
    _seed_position(entry=10.0)
    broker = FakeBroker(mode="reject", cash=100000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    def path(idx, ts):
        hm = datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M")
        if hm < "09:35":
            return 10.2
        if hm < "14:50":
            return 10.35
        return 10.0
    data = FakeLiveData(opening=10.2, minute_path=path)
    clock = _StepClock([
        f"{DAY}T14:54:30+08:00", f"{DAY}T14:55:30+08:00",
        f"{DAY}T14:57:30+08:00", f"{DAY}T15:00:30+08:00",
    ])
    lines = []
    payload = _run_cli_like(clock=clock, data=data, broker=broker,
                            prep_fn=_prep_ok, out_lines=lines)
    orders = sim_storage.list_orders(account_id="acct-test")
    sells = [o for o in orders if o["side"] == "SELL"]
    assert len(sells) == 1
    assert sells[0]["reason_code"] in ("close_below_open_stop",
                                       "next_day_close_below_open")
    assert sells[0]["status"] == "rejected"
    assert len(orders) == 1
    assert payload["final"] is True
    assert (payload["order_status_counts"] or {}).get("rejected") == 1
    assert payload["orders"][0]["status"] == "rejected"


def test_prepare_live_inputs_calls_auction_then_factor_and_flags_empty_build(monkeypatch):
    from dragon_quant.review_account.live_trade import live_engine
    calls = []

    class Outcome:
        batch = {"batch_id": "b-test", "request_key": "r-test",
                 "complete": True, "status": "success", "mode": "collect"}

        def __init__(self, payload, exit_code=0):
            self.payload = payload
            self.exit_code = exit_code
            self.mode = "collect"
            self.warnings = []

    def fake_auction(**kw):
        calls.append("auction")
        return Outcome({"ok": True, "pool_empty": False,
                        "candidate_codes": ["600001"],
                        "snapshot_saved_count": 1})

    def fake_build(**kw):
        calls.append(("factor", kw.get("date"), tuple(kw.get("only") or ())))
        return {"ok": True, "dates": [kw.get("date")], "build_ids": [1],
                "reports": [{"warnings": [], "factors": {
                    name: {"status": "ok", "rows": 0}
                    for name in (kw.get("only") or ())}}]}

    monkeypatch.setattr(live_engine, "run_auction", fake_auction)
    monkeypatch.setattr(
        live_engine, "verify_auction_evidence",
        lambda day, batch, **kw: {"ok": True, "complete": True,
                                  "batch_id": (batch or {}).get("batch_id", "b-test"),
                                  "request_key": (batch or {}).get("request_key", "r-test"),
                                  "status": "success"})
    monkeypatch.setattr(live_engine, "factor_store", type("S", (), {
        "get_day_values": staticmethod(lambda *a, **k: {"values": {}})}))
    from dragon_quant.infra.factor import service as fservice
    monkeypatch.setattr(fservice, "build", fake_build)
    res = live_engine.prepare_live_inputs(DAY, services=None)
    assert calls[0] == "auction"
    assert calls[1][0] == "factor"
    assert res["auction_ok"] is True
    assert res["factor_empty"] is True
    assert res["factor_ok"] is False
    assert res["buy_allowed"] is False
    assert any("factor_build_no_data" in d for d in res["degraded"])
    monkeypatch.setattr(live_engine, "factor_store", type("S", (), {
        "get_day_values": staticmethod(lambda *a, **k: {
            "values": {"600001": {"auction_strength": 60.0}}})}))
    calls.clear()
    monkeypatch.setattr(fservice, "build", lambda **kw: {
        "ok": True, "dates": [kw.get("date")], "build_ids": [2],
        "reports": [{"warnings": [], "factors": {
            name: {"status": "ok", "rows": 1}
            for name in (kw.get("only") or ())}}]})
    res2 = live_engine.prepare_live_inputs(DAY, services=None)
    assert res2["factor_ok"] is True and res2["buy_allowed"] is True


def test_partial_half_leg_uses_actual_fill_and_no_duplicate_half():
    _clear()
    _seed_position(qty=1000, entry=10.0)
    broker = FakeBroker(mode="partial", cash=100000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    data = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 9.6)
    clock = _StepClock([f"{DAY}T09:32:30+08:00"])
    _run_cli_like(clock=clock, data=data, broker=broker, prep_fn=_prep_ok,
                  once=True, strategy_params={
                      "require_rising_ma5": False,
                      "sell_rule_toggles": {"first_day_stop": True}})
    pos = sim_storage.list_ledger_positions("acct-test", status="open")[0]
    assert pos["qty"] == 750
    assert pos["took_profit_half"] in (0, 1)
    order = [o for o in sim_storage.list_orders(account_id="acct-test")
             if o["side"] == "SELL"][0]
    assert order["reason_code"] == "first_day_stop_half"
    assert order["filled_qty"] == 250
    assert order["qty"] == 500


def test_unknown_order_blocks_duplicate_across_minutes():
    _clear()
    _seed_position(entry=10.0)
    broker = FakeBroker(mode="transport", cash=100000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    data = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 9.6)
    clock = _StepClock([f"{DAY}T09:32:30+08:00", f"{DAY}T09:33:30+08:00"])
    _run_cli_like(clock=clock, data=data, broker=broker, prep_fn=_prep_ok,
                  max_iterations=2)
    orders = sim_storage.list_orders(account_id="acct-test")
    first = orders[0]
    assert first["status"] == "unknown"
    assert len(broker.calls) == 1
    assert len([o for o in orders if o["status"] == "unknown"]) == 1
    assert any(o["status"] == "skipped" and
               o["local_skip_reason"] == "in_flight_order" for o in orders)


def test_legacy_schema_migration_preserves_rows_and_scopes_accounts():
    import sqlite3
    from dragon_quant.infra.storage import schema as schema_mod
    db = ":memory:"
    conn = sqlite3.connect(db)
    conn.executescript("""
CREATE TABLE sim_trade_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date TEXT NOT NULL,
    decision_ts INTEGER NOT NULL, code TEXT NOT NULL, name TEXT,
    symbol TEXT NOT NULL, side TEXT NOT NULL, leg TEXT NOT NULL,
    qty INTEGER NOT NULL, ref_price REAL, order_type TEXT NOT NULL DEFAULT 'market',
    reason_code TEXT, reason_text TEXT, strategy_id TEXT, status TEXT NOT NULL,
    local_skip_reason TEXT, cl_ord_id TEXT, broker_order_id TEXT,
    filled_qty INTEGER NOT NULL DEFAULT 0, filled_vwap REAL, commission REAL,
    reject_reason TEXT, raw_json TEXT, created_at TEXT, updated_at TEXT,
    UNIQUE(trade_date, decision_ts, code, side));
CREATE TABLE sim_trade_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL,
    trade_date TEXT NOT NULL, exec_id TEXT NOT NULL UNIQUE, exec_type INTEGER,
    price REAL NOT NULL, volume INTEGER NOT NULL, amount REAL, commission REAL,
    executed_at TEXT, raw_json TEXT, created_at TEXT);
INSERT INTO sim_trade_orders(trade_date, decision_ts, code, name, symbol, side,
    leg, qty, status) VALUES ('2026-09-07', 123, '600001', '旧', 'SHSE.600001',
    'BUY', 'buy', 100, 'filled');
INSERT INTO sim_trade_fills(order_id, trade_date, exec_id, exec_type, price,
    volume) VALUES (1, '2026-09-07', 'OLD-E1', 15, 10.0, 100);
""")
    conn.commit()
    schema_mod._ensure_schema(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sim_trade_orders)")}
    assert "account_id" in cols and "submitted_at" in cols
    row = conn.execute("SELECT account_id, code, status FROM sim_trade_orders").fetchone()
    assert row == ("", "600001", "filled")
    fill_cols = {r[1] for r in conn.execute("PRAGMA table_info(sim_trade_fills)")}
    assert "account_id" in fill_cols and "applied" in fill_cols
    conn.execute("INSERT INTO sim_trade_orders(account_id, trade_date, decision_ts, "
                 "code, symbol, side, leg, qty, status) VALUES ('acct-a', "
                 "'2026-09-07', 123, '600001', 'SHSE.600001', 'BUY', 'buy', 100, 'filled')")
    conn.execute("INSERT INTO sim_trade_orders(account_id, trade_date, decision_ts, "
                 "code, symbol, side, leg, qty, status) VALUES ('acct-b', "
                 "'2026-09-07', 123, '600001', 'SHSE.600001', 'BUY', 'buy', 100, 'filled')")
    conn.commit()
    conn.close()


def _divergence_history(day=DAY):
    """前两日连续缩量一字板（各 +10%），用于分歧买龙确认窗口。"""
    end = datetime.fromisoformat(day).date()
    days = []
    d = end - timedelta(days=60)
    while d < end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    bars = []
    price = 10.0
    for d in days[:-2]:
        bars.append(KBar(at(d.isoformat(), "15:00"), 1_000_000, price,
                         price + .1, price - .1, price, 0, 0, 12.0,
                         1_000_000_000))
    # 最后两日：缩量一字涨停（10.0 -> 11.0 -> 12.1）
    for d, vol in ((days[-2], 200.0), (days[-1], 100.0)):
        prev = price
        price = round(prev * 1.1, 2)
        bars.append(KBar(at(d.isoformat(), "15:00"), vol, price, price,
                         price, price, price - prev, 10.0, 8.0,
                         500_000_000))
    return bars


def test_turn_strong_buy_confirmed_on_first_5min_bar():
    _clear()
    _seed_prep()
    data = FakeLiveData(opening=10.42, minute_path=lambda i, ts: 10.45)
    broker = FakeBroker(mode="fill", cash=200000.0)
    clock = _StepClock([f"{DAY}T09:35:30+08:00"])
    _run_cli_like(clock=clock, data=data, broker=broker, prep_fn=_prep_ok,
                  once=True, strategy_params={
                      "require_rising_ma5": False,
                      "auction_ranking_enabled": True})
    orders = sim_storage.list_orders(account_id="acct-test")
    buy = [o for o in orders if o["side"] == "BUY"]
    assert buy and buy[0]["reason_code"] == "buy_open_turn_strong"
    assert buy[0]["status"] in ("accepted", "filled", "partial")


def test_divergence_buy_confirmed_at_10_00_6_bars_and_expires_after_window():
    _clear()
    _seed_prep()
    hist = _divergence_history()
    data = FakeLiveData(opening=12.2, minute_path=lambda i, ts: 12.3,
                        history=hist)
    broker = FakeBroker(mode="fill", cash=200000.0)
    clock = _StepClock([f"{DAY}T10:00:30+08:00"])
    _run_cli_like(clock=clock, data=data, broker=broker, prep_fn=_prep_ok,
                  once=True, strategy_params={
                      "require_rising_ma5": False,
                      "divergence_confirm_bars": 6})
    orders = sim_storage.list_orders(account_id="acct-test")
    buy = [o for o in orders if o["side"] == "BUY"]
    assert buy and buy[0]["reason_code"] == "buy_divergence_first_break"
    # 新账户/清表后在 10:06（len=7）不再确认同一分歧买点
    _clear()
    _seed_prep()
    broker2 = FakeBroker(mode="fill", cash=200000.0)
    clock2 = _StepClock([f"{DAY}T10:06:30+08:00"])
    _run_cli_like(clock=clock2, data=data, broker=broker2, prep_fn=_prep_ok,
                  once=True, strategy_params={
                      "require_rising_ma5": False,
                      "divergence_confirm_bars": 6})
    orders2 = sim_storage.list_orders(account_id="acct-test")
    assert not [o for o in orders2 if o["side"] == "BUY"]


# ── 纠偏回归：F1–F15 ─────────────────────────────────────────────────────

def _confirmed_cash(account="acct-test", available=100000.0, nav=None,
                    cum_inout=100000.0, order_frozen=None):
    raw = {"account_id": account, "available": available,
           "nav": available if nav is None else nav, "cum_inout": cum_inout}
    if order_frozen is not None:
        raw["order_frozen"] = order_frozen
    return raw


def _simple_view(*, available=100000.0, equity=100000.0, positions=None,
                 orders=None, status="ok", reconciliation_ok=True):
    from dragon_quant.review_account.models import AccountState
    state = AccountState(cash=available, positions=list(positions or []),
                         peak_equity=equity)
    return {
        "account_id": "acct-test", "trade_date": DAY,
        "cash": {"available": available, "nav": equity,
                 "account_id": "acct-test"},
        "available_cash": available, "raw_available_cash": available,
        "equity": equity, "risk_equity": equity, "peak_equity": equity,
        "broker_confirmed": True, "block_all": False,
        "block_new_buys": not reconciliation_ok, "block_reason": None,
        "positions": list(positions or []), "sellable": {},
        "orders": list(orders or []), "exit_blocked_codes": [],
        "ledger_positions_rows": [], "account_state": state,
        "reconciliation": {"ok": reconciliation_ok, "diffs": [],
                           "unresolved": [], "diagnostics": [],
                           "block_new_buys": not reconciliation_ok},
        "diagnostics": [], "unresolved": [], "state": {},
    }


def test_f1_buy_window_afternoon_and_builtin_no_afternoon_signal():
    from dragon_quant.review_account.live_trade import live_engine as le

    assert le.buy_eval_window(DAY, at(DAY, "13:00:30"), "13:00:30")["window_ok"]
    win = le.buy_eval_window(DAY, at(DAY, "13:06:30"), "13:06:30")
    assert win["window_ok"] and win["phase"] == "bar"
    assert win["bar_ts"] == at(DAY, "13:05")
    assert not le.buy_eval_window(DAY, at(DAY, "14:57:30"), "14:57:30")["window_ok"]
    assert not le.buy_eval_window(DAY, at(DAY, "12:00:00"), "12:00:00")["window_ok"]

    class AfternoonRuntime:
        strategy_id = "user:afternoon"
        strategy_ref = {"strategy_id": "user:afternoon"}
        last_note = None
        last_note_code = None
        def evaluate_entry(self, **kwargs):
            return {"code": "afternoon_buy", "reason_text": "下午条件",
                    "priority": 50,
                    "signal": {"strategy_id": "user:afternoon",
                               "strategy_ref": self.strategy_ref,
                               "position_pct": 20}}
        def evaluate_exit(self, **kwargs):
            return None

    data = FakeLiveData(
        opening=10.0,
        minute_path=lambda i, ts: 10.0
        if datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M") < "13:06"
        else 10.2)
    context = {"candidates": [{
        "code": "600001", "name": "样本", "rank": 1, "trade_date": PREV,
        "is_true_dragon": True, "composite_score": 80,
        "review_eligible": True, "entry_priority": {}, "review_verified": True,
    }], "sentiment_pct": None, "degraded": []}
    view = _simple_view()
    custom = le.live_buy_intents(
        DAY, at(DAY, "13:06:30"), le.StrategyConfig(source="v2", strategy_params=None)
        if False else _live_cfg(), data, context, view, AfternoonRuntime(),
        phase="bar", plan_only=False, bar_ts=at(DAY, "13:05"))
    assert custom["intents"]
    assert custom["intents"][0]["reason_code"] == "afternoon_buy"
    assert custom["intents"][0]["ref_price"] == 10.2
    assert custom["intents"][0]["status"] == "confirmed"
    # 原内建策略在下午不产生新买点（不误放行）
    cfg = _live_cfg()
    rt = le.build_legacy_builtin_runtime(cfg)
    builtin = le.live_buy_intents(
        DAY, at(DAY, "13:06:30"), cfg, data, context, view, rt,
        phase="bar", plan_only=False, bar_ts=at(DAY, "13:05"))
    assert builtin["intents"] == []


def _live_cfg(**params):
    from dragon_quant.review_account.live_trade.live_engine import build_live_config
    return build_live_config("v2", {"require_rising_ma5": False, **params}, None)


def test_f2_account_identity_mismatch_fail_closed_both_sides_and_state():
    _clear()
    pos_id = _seed_position(entry=10.0)
    broker = FakeBroker(mode="fill", cash=100000.0)
    broker.cash_account_id = "OTHER-ACCOUNT"
    broker._last_cash = broker.get_cash
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    before_peak = ledger.storage.get_account_state("acct-test").get("peak_equity")
    snap = ledger.refresh_broker_state("acct-test", DAY, broker,
                                       int(datetime.fromisoformat(
                                           f"{DAY}T09:32:00+08:00").timestamp() * 1000))
    assert snap["identity_ok"] is False
    assert any("account_identity_mismatch" in d for d in snap["diagnostics"])
    view = ledger.build_account_view("acct-test", DAY, snap, 1)
    assert view["block_all"] is True and view["sellable"] == {}
    assert view["available_cash"] is None
    assert ledger.storage.get_account_state("acct-test").get("peak_equity") == before_peak
    # 券商回报/成交/账本均未更新
    assert sim_storage.list_fills(account_id="acct-test") == []
    assert ledger.storage.get_ledger_position(pos_id)["qty"] == 1000
    # 主流程 BUY/SELL 都不发单、不落新委托
    data = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 9.5)
    clock = _StepClock([f"{DAY}T09:32:30+08:00"])
    with pytest.raises(sim_main.AccountSnapshotError):
        _run_cli_like(clock=clock, data=data, broker=broker,
                      prep_fn=_prep_ok, once=True)
    assert broker.calls == []
    assert sim_storage.list_orders(account_id="acct-test") == []
    # 恢复：快照账户不符/缺身份拒绝；按未发单确认仅在 pending/unknown 且有 note
    snap_other = {"cash": {"account_id": "OTHER-ACCOUNT"}, "orders": []}
    oid, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:26"), code="600002",
        name="样本2", symbol="SHSE.600002", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="acct-test")
    with pytest.raises(ValueError, match="账户身份未验证"):
        ledger.recover_order(account_id="acct-test", order_id=oid,
                             broker_order_id="B1", snapshot=snap_other)


def test_f3_confirm_not_sent_only_pending_unknown_and_audited():
    _clear()
    oid, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:26"), code="600001",
        name="样本", symbol="SHSE.600001", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="acct-test")
    # 尚无 submitted_at：不允许
    with pytest.raises(ValueError, match="submitted_at"):
        ledger.recover_order(account_id="acct-test", order_id=oid,
                             confirm_not_sent=True, note="确认")
    sim_storage.update_order(oid, submitted_at=f"{DAY}T09:26:01+08:00")
    # 缺 note：不允许
    with pytest.raises(ValueError, match="note"):
        ledger.recover_order(account_id="acct-test", order_id=oid,
                             confirm_not_sent=True, note=" ")
    # accepted/partial 永不作用
    for status in ("accepted", "partial"):
        sim_storage.update_order(oid, status=status)
        with pytest.raises(ValueError, match="pending/unknown"):
            ledger.recover_order(account_id="acct-test", order_id=oid,
                                 confirm_not_sent=True, note="确认")
    # 未知且有 note + 已验证同日券商快照才可取消并审计
    sim_storage.update_order(oid, status="unknown")
    snap_empty = {"cash": {"account_id": "acct-test"}, "orders": [],
                  "queried_date": DAY}
    res = ledger.recover_order(account_id="acct-test", order_id=oid,
                               confirm_not_sent=True, note="券商确认未发单",
                               snapshot=snap_empty)
    assert res["order"]["status"] == "cancelled"
    assert sim_storage.list_recovery_audit("acct-test", order_id=oid)[-1]["action"] == \
        "recover_confirm_not_sent"
    # 已有 broker/cl ID 或成交记录：拒绝
    oid2, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:27"), code="600002",
        name="样本2", symbol="SHSE.600002", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="acct-test")
    sim_storage.update_order(oid2, submitted_at=f"{DAY}T09:27:01+08:00",
                             broker_order_id="B-X")
    with pytest.raises(ValueError, match="可信券商/客户端 ID"):
        ledger.recover_order(account_id="acct-test", order_id=oid2,
                             confirm_not_sent=True, note="确认")
    # 旧库未归属委托仅可精确外部绑定
    legacy_id, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:28"), code="600003",
        name="旧", symbol="SHSE.600003", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="")
    sim_storage.update_order(legacy_id, submitted_at=f"{DAY}T09:28:01+08:00")
    with pytest.raises(ValueError, match="外部核验"):
        ledger.recover_order(account_id="acct-test", order_id=legacy_id,
                             confirm_not_sent=True, note="确认")


def _make_local_order(*, cl_id="CL-1", qty=1000, code="600001", side="BUY",
                      trade_date=DAY, decision_ts=None, account="acct-test"):
    oid, _ = sim_storage.create_order_if_absent(
        trade_date=trade_date,
        decision_ts=decision_ts or at(trade_date, "09:31"), code=code,
        name="样本", symbol=gm_symbol_for(code), side=side, leg="buy",
        qty=qty, ref_price=10.0, account_id=account,
        client_order_id=cl_id)
    return oid


def gm_symbol_for(code):
    from dragon_quant.sim_trade.broker import gm_symbol
    return gm_symbol(code)


def test_f2_f9_f10_strict_broker_records_quarantine_and_exact_clear():
    _clear()
    oid = _make_local_order(cl_id="CL-1", qty=1000)
    data = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 10.0)
    broker = FakeBroker(mode="fill", cash=100000.0)
    # 1) 矛盾委托（数量/方向不符）不关联，持久未解决
    bad_order = {"account_id": "acct-test", "cl_ord_id": "CL-1",
                 "order_id": "B-BAD", "symbol": "SHSE.600001", "side": 1,
                 "status": 1, "volume": 999, "price": 0.0,
                 "created_at": f"{DAY} 09:31:00"}
    broker.orders = [bad_order]
    now_ms = at(DAY, "09:31:30")
    snap = ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert sim_storage.get_order(oid)["status"] == "pending"
    assert any(u["kind"] == "order_quantity_mismatch"
               for u in sim_storage.list_unresolved("acct-test"))
    # 移除回报后仍未解决（持久化告警）
    broker.orders = []
    snap2 = ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert any(u["kind"] == "order_quantity_mismatch"
               for u in sim_storage.list_unresolved("acct-test"))
    view = ledger.build_account_view("acct-test", DAY, snap2, now_ms)
    assert view["block_new_buys"] is True
    # 2) 同精确 ID 的有效委托只清除自身问题并关联
    good_order = {**bad_order, "order_id": "B-BAD", "volume": 1000,
                  "status": 1, "created_at": f"{DAY} 09:31:00"}
    broker.orders = [good_order]
    snap3 = ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert sim_storage.get_order(oid)["status"] == "accepted"
    assert not any(u["kind"] == "order_quantity_mismatch"
                   for u in sim_storage.list_unresolved("acct-test"))
    # 3) 畸形成交（金额=0 / 负费用）隔离且不产生账本，持久保留
    bad_exec = {"account_id": "acct-test", "cl_ord_id": "CL-1",
                "order_id": "B-BAD", "exec_id": "E-BAD",
                "symbol": "SHSE.600001", "side": 1, "exec_type": 15,
                "price": 10.0, "volume": 1000, "amount": 0.0,
                "commission": -1.0, "created_at": f"{DAY} 09:31:01"}
    broker.execs = [bad_exec]
    ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert sim_storage.list_fills(account_id="acct-test") == []
    assert sim_storage.list_ledger_positions("acct-test") == []
    assert any(u["kind"] == "invalid_exec_amount"
               for u in sim_storage.list_unresolved("acct-test"))
    broker.execs = []
    ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert any(u["kind"] == "invalid_exec_amount"
               for u in sim_storage.list_unresolved("acct-test"))
    # 4) 有效精确 exec_id 成交可入账，重复回报幂等不翻倍
    good_exec = {**bad_exec, "amount": 10000.0, "commission": 5.0,
                 "created_at": f"{DAY} 09:31:01"}
    broker.execs = [good_exec]
    broker.orders = [{**good_order, "status": 3, "filled_volume": 1000,
                      "filled_vwap": 10.0, "filled_commission": 5.0}]
    broker.positions = [{"symbol": "SHSE.600001", "volume": 1000,
                         "available": 1000, "vwap": 10.0, "price": 10.0}]
    ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    pos = sim_storage.list_ledger_positions("acct-test")
    assert len(pos) == 1 and pos[0]["qty"] == 1000
    assert not any(u["kind"] == "invalid_exec_amount"
                   for u in sim_storage.list_unresolved("acct-test"))
    # 5) 终态已成交但本地无已应用成交 → terminal_fill_mismatch
    oid3 = _make_local_order(cl_id="CL-3", qty=200, code="600002")
    sim_storage.update_order(oid3, status="filled", filled_qty=200)
    rec = ledger.reconcile(
        "acct-test",
        {"cash": _confirmed_cash(),
         "positions": [{"code": "600001", "volume": 1000,
                        "available": 1000}],
         "identity_ok": True},
        orders=[sim_storage.get_order(oid3)], ledger_positions=[],
        legacy_orders=[], unresolved_rows=[], applied_fill_qty={},
        positions_known=False)
    assert any(u["reason"] == "terminal_fill_mismatch" for u in rec["unresolved"])


def test_f10_quarantined_fill_row_persistent_and_no_state_mutation():
    _clear()
    oid = _make_local_order(cl_id="CL-Q", qty=100)
    # 直接插入畸形成交（金额 0）验证 apply 层绝不静默 applied=1
    sim_storage.insert_fill(oid, DAY, {
        "is_trade": True, "exec_id": "E-Q", "exec_type": 15, "price": 10.0,
        "volume": 100, "amount": 0.0, "commission": 5.0,
        "executed_at": f"{DAY} 09:31:01", "raw": {"exec_id": "E-Q"},
    }, account_id="acct-test", applied=False)
    res = ledger._apply_unapplied_fills("acct-test", DAY, at(DAY, "09:32"))
    assert "invalid_fill_amount" in " ".join(res["diagnostics"])
    fill = sim_storage.get_fill_by_exec("acct-test", "E-Q")
    assert fill["apply_status"] == "quarantined"
    assert sim_storage.list_ledger_positions("acct-test") == []
    assert any(u["kind"] == "invalid_fill_amount"
               for u in sim_storage.list_unresolved("acct-test"))
    # 后续再刷新不会擦除
    ledger.refresh_broker_state("acct-test", DAY, FakeBroker(), at(DAY, "09:33:30"))
    assert any(u["kind"] == "invalid_fill_amount"
               for u in sim_storage.list_unresolved("acct-test"))


def test_reconcile_requires_confirmed_fill_evidence_not_unfilled_qty():
    _clear()
    oid = _make_local_order(cl_id="CL-R", qty=1000)
    local = sim_storage.get_order(oid)
    # accepted 但 filled_qty=0，未成交数量不解释持仓差异
    sim_storage.update_order(oid, status="accepted", filled_qty=0)
    snap = {"cash": _confirmed_cash(), "identity_ok": True,
            "positions": [{"code": "600001", "symbol": "SHSE.600001",
                           "volume": 500, "available": 500}]}
    rec = ledger.reconcile("acct-test", snap,
                           orders=[sim_storage.get_order(oid)],
                           ledger_positions=[], legacy_orders=[],
                           unresolved_rows=[], applied_fill_qty={})
    assert rec["block_new_buys"] is True
    assert rec["diffs"][0]["explained"] is False
    # broker 已确认成交差额（filled_qty=500）可解释在途短暂差异
    sim_storage.update_order(oid, status="partial", filled_qty=500)
    rec2 = ledger.reconcile("acct-test", snap,
                            orders=[sim_storage.get_order(oid)],
                            ledger_positions=[], legacy_orders=[],
                            unresolved_rows=[], applied_fill_qty={})
    assert rec2["diffs"][0]["explained"] is True
    assert rec2["block_new_buys"] is False
    assert "confirmed" in rec2["diffs"][0]["reason"]


def test_f14_typeerror_after_send_no_retry_main_and_sidecar():
    _clear()
    from dragon_quant.sim_trade.jimeng_sidecar import Sidecar

    class TypeErrorBroker(FakeBroker):
        def order_volume(self, **kwargs):
            self.seq += 1
            self.calls.append(kwargs)
            raise TypeError("cl_ord_id unexpected after send")

    broker = TypeErrorBroker(mode="fill", cash=100000.0)
    data = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
    clock = _StepClock([f"{DAY}T09:31:30+08:00", f"{DAY}T09:32:30+08:00"])
    payload = _run_cli_like(clock=clock, data=data, broker=broker,
                            prep_fn=_prep_ok, max_iterations=2)
    orders = sim_storage.list_orders(account_id="acct-test")
    assert len(broker.calls) == 1
    buy = [o for o in orders if o["side"] == "BUY"]
    assert buy and buy[0]["status"] == "unknown"
    assert payload["ok"] is False

    # sidecar: 签名支持 cl_ord_id，但提交后抛 TypeError → 只调用一次、返回失败
    class Trade:
        def __init__(self):
            self.calls = []
        def order_volume(self, *, symbol, volume, side, order_type,
                         position_effect, price, account, cl_ord_id=None):
            self.calls.append(cl_ord_id)
            raise TypeError("post-send cl_ord_id failure")
    class Api:
        OrderSide_Buy = 1
        OrderSide_Sell = 2
        PositionEffect_Open = 1
        PositionEffect_Close = 2
        OrderType_Market = 2
        OrderType_Limit = 1
    trade = Trade()
    sent = []
    sidecar = Sidecar(type("Out", (), {"write": lambda self, x: sent.append(x),
                                       "flush": lambda self: None})())
    sidecar._gm = {"api": Api, "trade": trade}
    sidecar._connected = True
    sidecar._account_id = "acct-test"
    sidecar._handle_order(1, {"symbol": "SHSE.600001", "volume": 100,
                              "side": "BUY", "position_effect": "open",
                              "order_type": "market", "price": 0.0,
                              "cl_ord_id": "CL-X"})
    assert trade.calls == ["CL-X"]
    assert '"ok": false' in sent[0]

    # sidecar: 签名不支持 cl_ord_id 时提交前省略，不触发 TypeError/重试
    class TradeNoCl:
        def __init__(self):
            self.calls = []
        def order_volume(self, symbol, volume, side, order_type,
                         position_effect, price, account):
            self.calls.append((symbol, volume, side))
            return [{"order_id": "O1"}]
    trade2 = TradeNoCl()
    sent2 = []
    sidecar2 = Sidecar(type("Out2", (), {"write": lambda self, x: sent2.append(x),
                                         "flush": lambda self: None})())
    sidecar2._gm = {"api": Api, "trade": trade2}
    sidecar2._connected = True
    sidecar2._account_id = "acct-test"
    sidecar2._handle_order(2, {"symbol": "SHSE.600001", "volume": 100,
                               "side": "BUY", "position_effect": "open",
                               "order_type": "market", "price": 0.0,
                               "cl_ord_id": "CL-Y"})
    assert len(trade2.calls) == 1
    assert '"ok": true' in sent2[0]


def test_f4_prep_background_sell_and_persisted_restart(monkeypatch):
    import threading as _th
    _clear()
    _seed_position(entry=10.0)
    broker = FakeBroker(mode="fill", cash=10000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    data = FakeLiveData(opening=10.0,
                        minute_path=lambda i, ts: 9.5)
    started = _th.Event()
    release = _th.Event()
    def blocking_prep(*_a, **_k):
        started.set()
        release.wait(timeout=5)
        return _prep_ok()
    clock = _StepClock([f"{DAY}T09:32:30+08:00"])
    try:
        payload = _run_cli_like(clock=clock, data=data, broker=broker,
                                prep_fn=blocking_prep, once=True)
        assert started.wait(timeout=1)
        sells = [o for o in sim_storage.list_orders(account_id="acct-test")
                 if o["side"] == "SELL"]
        assert sells
        assert payload["tick"]["prep"]["buy_allowed"] is False
    finally:
        release.set()
    # 持久化前置成功：重启不再全量构建（prep_fn 再被调用即失败）
    _clear()
    _seed_prep()
    calls = []
    def prep_ok_count(*a, **k):
        calls.append(1)
        return _prep_ok()
    clock1 = _StepClock([f"{DAY}T09:25:30+08:00"])
    _run_cli_like(clock=clock1, data=FakeLiveData(
        opening=10.02, auction_opens={"600001": 10.02}),
        broker=FakeBroker(mode="fill", cash=100000.0),
        prep_fn=prep_ok_count, once=True)
    assert len(calls) == 1
    def prep_should_not_run(*a, **k):
        raise AssertionError("persisted prep should skip build")
    clock2 = _StepClock([f"{DAY}T09:31:30+08:00"])
    payload2 = _run_cli_like(clock=clock2, data=FakeLiveData(
        opening=10.02, auction_opens={"600001": 10.02}),
        broker=FakeBroker(mode="fill", cash=100000.0),
        prep_fn=prep_should_not_run, once=True)
    assert payload2["prep"].get("persisted") is True
    buys = [o for o in sim_storage.list_orders(account_id="acct-test")
            if o["side"] == "BUY"]
    assert buys


def test_f4_scheduler_one_decision_per_fresh_minute_slot():
    _clear()
    _seed_prep()
    data = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
    broker = FakeBroker(mode="fill", cash=100000.0)
    clock = _StepClock([
        f"{DAY}T09:31:10+08:00", f"{DAY}T09:31:40+08:00",
        f"{DAY}T09:32:10+08:00", f"{DAY}T09:32:50+08:00",
    ])
    payload = _run_cli_like(clock=clock, data=data, broker=broker,
                            prep_fn=_prep_ok, max_iterations=10)
    # 09:31 与 09:32 两个槽位各一次；同分钟重复时刻不重复决策
    assert payload["cycles"] == 2
    buys = [o for o in sim_storage.list_orders(account_id="acct-test")
            if o["side"] == "BUY"]
    assert len(buys) == 1


def test_f6_f7_peak_today_same_bar_and_latest_reference_price():
    _clear()
    pos_id = _seed_position(entry_date=DAY, entry=10.0,
                            strategy_ref={"strategy_id": "builtin:bs_optimized"})
    sim_storage.update_ledger_position(pos_id, entry_ts=at(DAY, "09:30"))
    def path(idx, ts):
        hm = datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M")
        return 10.8 if hm <= "09:32" else 10.0
    data = FakeLiveData(opening=10.0, minute_path=path)
    broker = FakeBroker(mode="fill", cash=100000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 0, "vwap": 10.0, "price": 10.8}])
    clock = _StepClock([f"{DAY}T09:32:30+08:00"])
    _run_cli_like(clock=clock, data=data, broker=broker, prep_fn=_prep_ok,
                  once=True)
    row = sim_storage.get_ledger_position(pos_id)
    assert row["highest_price"] >= 10.8  # T+1 不可卖仍跟踪峰值
    assert row["last_eval_bar_ts"] == at(DAY, "09:32")
    assert not [o for o in sim_storage.list_orders(account_id="acct-test")
                if o["side"] == "SELL"]
    # 同一已完成分钟重复 --once 不再次评估/推进峰值
    data2 = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 12.0)
    clock2 = _StepClock([f"{DAY}T09:32:35+08:00"])
    _run_cli_like(clock=clock2, data=data2, broker=broker, prep_fn=_prep_ok,
                  once=True)
    row2 = sim_storage.get_ledger_position(pos_id)
    assert row2["highest_price"] == row["highest_price"]
    assert row2["last_eval_bar_ts"] == at(DAY, "09:32")
    # F7: 09:30 后开盘规则用开盘价判定，但参考价/observed_at 用最新已确认分钟
    _clear()
    _seed_prep()
    def ref_path(idx, ts):
        hm = datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M")
        return 10.9 if hm >= "09:34" else 10.02
    data3 = FakeLiveData(opening=10.02, minute_path=ref_path,
                         auction_opens={"600001": 10.02})
    broker3 = FakeBroker(mode="fill", cash=100000.0)
    clock3 = _StepClock([f"{DAY}T09:34:30+08:00"])
    _run_cli_like(clock=clock3, data=data3, broker=broker3, prep_fn=_prep_ok,
                  once=True)
    buys = [o for o in sim_storage.list_orders(account_id="acct-test")
            if o["side"] == "BUY"]
    assert buys
    assert buys[0]["ref_price"] == 10.9
    assert buys[0]["raw_json"]["decision"]["observed_at"] == at(DAY, "09:34")


def test_f8_frozen_identity_and_half_leg_controls():
    from dragon_quant.review_account.live_trade.live_engine import (
        _runtime_for_position,
    )
    from dragon_quant.review_account.models import Position
    active_ref = {"schema_version": 1, "strategy_id": "user:alpha",
                  "workspace_id": "ws1", "snapshot_id": "snap1",
                  "params_hash": "p", "params": {},
                  "workspace": "/tmp/ws", "toolkit_version": "t1"}
    class Active:
        strategy_ref = active_ref
        strategy_id = "user:alpha"
    resolved = []
    class Sentinel:
        pass
    def resolver(owner, ref):
        resolved.append((owner, ref))
        return Sentinel()
    pos = Position("600001", "样本", 100, PREV, 10.0, 1000, "", "",
                   strategy_ref={**active_ref, "snapshot_id": "snap2"})
    out = _runtime_for_position(pos, Active(), resolver)
    assert isinstance(out, Sentinel) and resolved
    # 无归属旧仓不冒用活动用户策略
    legacy = Position("600001", "样本", 100, PREV, 10.0, 1000, "", "",
                      strategy_ref={})
    out2 = _runtime_for_position(legacy, Active(), resolver)
    assert out2 is not Active()
    # 冻结 lot_size 控制半仓腿数量（half leg qty）
    from dragon_quant.review_account.strategy.execution import sell_quantity
    from dragon_quant.review_account.models import StrategyConfig
    frozen_cfg = StrategyConfig(lot_size=200, sell_rule_toggles={"half": True})
    pos3 = Position("600001", "样本", 1000, PREV, 10.0, 1000, "", "")
    assert sell_quantity(pos3, "first_day_stop_half", frozen_cfg) == 400


def test_f11_precheck_max_positions_cash_cap_and_unreflected_reserve():
    _clear()
    from dragon_quant.sim_trade.main import _precheck
    from dragon_quant.review_account.strategy.runtime import (
        build_legacy_builtin_runtime,
    )
    now = datetime.fromisoformat(f"{DAY}T09:31:30+08:00")
    obs = int(now.timestamp() * 1000)
    cfg = _live_cfg(max_positions=1)
    view = _simple_view(available=3000.0, equity=100000.0)
    intent = {"code": "600001", "side": "BUY", "qty": 1000,
              "ref_price": 10.0, "observed_at": obs}
    skip, qty = _precheck(intent, view=view, fresh_now=now, cfg=cfg,
                          account_id="acct-test", day=DAY)
    assert skip is None and qty == 200  # 按可用资金收缩而非超发
    # max_positions 计入已有持仓/在途买入
    view2 = _simple_view(available=100000.0)
    view2["positions"] = [{"code": "600001"}]
    view2["sellable"] = {"600001": 100}
    skip2, _ = _precheck(intent, view=view2, fresh_now=now, cfg=cfg,
                         account_id="acct-test", day=DAY)
    assert skip2 == "already_holding"
    view3 = _simple_view(available=100000.0)
    view3["orders"] = [{"code": "600009", "side": "BUY", "status": "accepted",
                        "qty": 100, "filled_qty": 0}]
    skip3, _ = _precheck({**intent, "code": "600002"}, view=view3,
                         fresh_now=now, cfg=cfg, account_id="acct-test", day=DAY)
    assert skip3 == "max_positions"
    # 资金预留只计券商未冻结部分（避免已反映冻结重复预留）
    _clear()
    oid, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:30"), code="600001",
        name="样本", symbol="SHSE.600001", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="acct-test", client_order_id="CL-RES")
    snap = {"identity_ok": True, "simulation_ok": True,
            "cash": _confirmed_cash(available=5000.0, nav=100000.0,
                                    order_frozen=1000.0),
            "positions": [], "orders": [], "exec_reports": []}
    v = ledger.build_account_view("acct-test", DAY, snap, obs)
    assert v["reserved_cash"] == 10.0  # 1010 - 1000 frozen
    assert v["available_cash"] == 4990.0
    assert v["reserve_basis"] == "broker_order_frozen_adjusted"


def test_f12_cum_inout_deposit_no_false_drawdown_and_unknown_blocks():
    _clear()
    obs = int(datetime.fromisoformat(f"{DAY}T09:31:30+08:00").timestamp() * 1000)
    def view_with(cash, explicit=None):
        snap = {"identity_ok": True, "simulation_ok": True, "cash": cash,
                "positions": [], "orders": [], "exec_reports": []}
        return ledger.build_account_view("acct-test", DAY, snap, obs,
                                         explicit_initial_cash=explicit)
    v1 = view_with(_confirmed_cash(available=100000.0, nav=100000.0,
                                   cum_inout=100000.0))
    assert v1["peak_equity"] == 100000.0
    # 入金 5 万：净值/CUM 同增，不应抬高风控峰值/造成虚假回撤
    v2 = view_with(_confirmed_cash(available=150000.0, nav=150000.0,
                                   cum_inout=150000.0))
    assert v2["peak_equity"] == 100000.0
    assert v2["risk_equity"] == 100000.0
    assert v2["flow_status"] == "known"
    # 出金 + 亏损：流调整后仍保持基准，不误判
    v3 = view_with(_confirmed_cash(available=80000.0, nav=80000.0,
                                   cum_inout=80000.0))
    assert v3["risk_equity"] == 100000.0
    # 已知基线后 net flow 缺失：变化无法核验 → 阻断新买（不当作 0）
    v4 = view_with({"account_id": "acct-test", "available": 80000.0,
                    "nav": 80000.0})
    assert v4["block_new_buys"] is True
    assert v4["flow_status"] == "changed_unverifiable"
    # 显式 initial_cash 优先（计划/参数）且入金不抬高风控峰值
    _clear()
    ve1 = view_with(_confirmed_cash(available=120000.0, nav=120000.0,
                                    cum_inout=100000.0), explicit=100000.0)
    ve2 = view_with(_confirmed_cash(available=140000.0, nav=140000.0,
                                    cum_inout=120000.0), explicit=100000.0)
    assert ve1["risk_equity"] == 120000.0
    assert ve2["risk_equity"] == ve1["risk_equity"]
    assert ve2["peak_equity"] == ve1["peak_equity"]


def test_f13_live_plan_env_identity_readonly_no_fake_and_blocks():
    import dragon_quant.review_account.live_trade.live_plan as lp
    from dragon_quant.infra.storage import paths as store_paths
    _clear()
    _seed_prep()
    _seed_position(entry=10.0)
    data = FakeLiveData(opening=10.0,
                        minute_path=lambda i, ts: 9.5)
    # 有效环境变量账户 ID
    assert lp._account_id_from_config(
        {"DQ_JIMENG_ACCOUNT_ID": "acct-env"}) == "acct-env"
    # 真正只读：禁用普通可写连接，计划仍可产出（不迁移/不写任何表）
    monkeypatch = pytest.MonkeyPatch()
    try:
        def _forbidden(*a, **k):
            raise AssertionError("live plan must not open writable storage")
        monkeypatch.setattr(sim_storage, "_connect", _forbidden)
        now = datetime.fromisoformat(f"{DAY}T09:32:30+08:00")
        prev = runtime_clock.set_clock(FixedClock(now))
        try:
            sell_plan = lp.run_live_plan(
                "sell", strategy_params={"require_rising_ma5": False},
                data=data, account_id="acct-test",
                broker_reader=lambda: None)
            buy_plan = lp.run_live_plan(
                "buy", strategy_params={"require_rising_ma5": False},
                data=data, account_id="acct-test",
                broker_reader=lambda: None)
        finally:
            runtime_clock.set_clock(prev)
    finally:
        monkeypatch.undo()
    assert sell_plan["intents"]
    assert sell_plan["intents"][0]["status"] == "indicative"
    assert sell_plan["intents"][0]["confirmed"] is False
    assert buy_plan["broker_confirmed"] is False or buy_plan.get("intents") == []
    # 账户身份不符：阻断（不产生可卖/买入意图）
    bad_snap = {"cash": {"account_id": "OTHER", "available": 100000,
                         "nav": 100000, "cum_inout": 100000},
                "positions": [], "orders": [], "identity_ok": True}
    now = datetime.fromisoformat(f"{DAY}T09:32:30+08:00")
    prev = runtime_clock.set_clock(FixedClock(now))
    try:
        blocked = lp.run_live_plan(
            "sell", strategy_params={"require_rising_ma5": False},
            data=data, account_id="acct-test",
            broker_reader=lambda: bad_snap)
    finally:
        runtime_clock.set_clock(prev)
    assert blocked["intents"] == []
    assert any("account_identity_mismatch" in d for d in blocked["degraded"])
    # 首候选不可用不抑制其它候选（由全局 slot 决定 phase）
    class Rt:
        strategy_id = "user:x"
        strategy_ref = {"strategy_id": "user:x"}
        def evaluate_entry(self, **kwargs):
            return {"code": "sig", "reason_text": "ok", "priority": 1,
                    "signal": {"strategy_id": "user:x",
                               "strategy_ref": self.strategy_ref,
                               "position_pct": 20}}
    ctx = {"candidates": [
        {"code": "000000", "name": "不可用", "rank": 1, "trade_date": PREV,
         "is_true_dragon": True, "composite_score": 80},
        {"code": "600001", "name": "样本", "rank": 2, "trade_date": PREV,
         "is_true_dragon": True, "composite_score": 80},
    ], "sentiment_pct": None, "degraded": []}
    from dragon_quant.review_account.live_trade import live_engine as le
    from dragon_quant.review_account.data import DataCoverageError as DCE
    bad_data = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 10.0)
    orig_loader = bad_data.minute_loader
    def loader(code, day):
        if code == "000000":
            raise DCE("无行情")
        return orig_loader(code, day)
    bad_data.minute_loader = loader
    res = le.live_buy_intents(
        DAY, at(DAY, "13:06:30"), _live_cfg(), bad_data,
        ctx, _simple_view(), Rt(), phase="bar", bar_ts=at(DAY, "13:05"))
    assert [i["code"] for i in res["intents"]] == ["600001"]


def test_f13_live_plan_old_schema_degraded_and_user_snapshot_readonly(tmp_path,
                                                                     monkeypatch):
    import sqlite3
    import dragon_quant.review_account.live_trade.live_plan as lp
    from dragon_quant.infra.storage import paths as store_paths
    old_db = tmp_path / "old.db"
    conn = sqlite3.connect(old_db)
    conn.executescript("""
CREATE TABLE sim_trade_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date TEXT, decision_ts INTEGER,
    code TEXT, name TEXT, symbol TEXT, side TEXT, leg TEXT, qty INTEGER,
    ref_price REAL, status TEXT, filled_qty INTEGER);
CREATE TABLE sim_trade_ledger_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, code TEXT, qty INTEGER);
""")
    conn.execute("INSERT INTO sim_trade_orders(trade_date, decision_ts, code, "
                 "symbol, side, leg, qty, status) VALUES (?,?,?,?,?,?,?,?)",
                 (DAY, 1, "600001", "SHSE.600001", "BUY", "buy", 100, "filled"))
    conn.commit(); conn.close()
    before = old_db.read_bytes()
    monkeypatch.setattr(store_paths, "DB_PATH", old_db)
    now = datetime.fromisoformat(f"{DAY}T09:32:30+08:00")
    prev = runtime_clock.set_clock(FixedClock(now))
    try:
        plan = lp.run_live_plan(
            "buy", strategy_params={"require_rising_ma5": False},
            data=FakeLiveData(opening=10.0, minute_path=lambda i, ts: 10.0),
            account_id="acct-test", broker_reader=lambda: None)
    finally:
        runtime_clock.set_clock(prev)
    assert any("ledger_schema_incomplete" in d for d in plan["degraded"])
    assert old_db.read_bytes() == before  # 未迁移/未写入
    # 只读用户策略：缺失冻结快照时明确失败且不写 workspace；
    # 已有快照时只读校验读取，不再发布新快照
    from dragon_quant.workspace import main as ws_main, config as ws_config
    from dragon_quant.review_account import service as ra_service
    root = tmp_path / "ws"
    ws_main.init_workspace(str(root))
    selection = ws_main.resolve_selection(str(root), "user:example_momentum")
    cfg = _live_cfg()
    snaps_dir = root / "snapshots"
    before_entries = sorted(p.name for p in snaps_dir.iterdir()) \
        if snaps_dir.exists() else []
    with pytest.raises(Exception):
        ra_service._build_strategy_runtime(selection, cfg, read_only=True)
    after_entries = sorted(p.name for p in snaps_dir.iterdir()) \
        if snaps_dir.exists() else []
    assert before_entries == after_entries == []
    # 发布一次后只读构建不再新增快照
    from dragon_quant.workspace.main import freeze_strategy
    ref = freeze_strategy(selection)
    snap_entries = sorted(p.name for p in snaps_dir.iterdir())
    runtime, resolver, _ = ra_service._build_strategy_runtime(
        selection, cfg, read_only=True)
    assert sorted(p.name for p in snaps_dir.iterdir()) == snap_entries
    resolver.close()


def test_f5_final_refresh_partial_to_filled_and_unresolved_deadline(monkeypatch):
    from dragon_quant.infra.clock import FixedClock
    _clear()
    # 15:00 首次最终刷新：accepted 未终态 → closed_unresolved 继续有界刷新
    oid = _make_local_order(cl_id="CL-CLOSE", qty=100,
                            decision_ts=at(DAY, "14:56"))
    sim_storage.update_order(oid, status="accepted", filled_qty=0,
                             broker_order_id="BO-CLOSE",
                             submitted_at=f"{DAY}T14:56:00+08:00")
    broker = FakeBroker(mode="fill", cash=100000.0)
    broker.orders = [{"account_id": "acct-test", "cl_ord_id": "CL-CLOSE",
                      "order_id": "BO-CLOSE", "symbol": "SHSE.600001",
                      "side": 1, "status": 1, "volume": 100, "price": 0.0,
                      "filled_volume": 0, "filled_vwap": 0.0,
                      "filled_commission": 0.0,
                      "created_at": f"{DAY} 14:56:00"}]
    moments = [datetime.fromisoformat(f"{DAY}T15:00:30+08:00"),
               datetime.fromisoformat(f"{DAY}T15:01:30+08:00"),
               datetime.fromisoformat(f"{DAY}T15:06:30+08:00")]
    state = {"idx": 0}
    class C:
        def now(self, tz=None):
            return moments[min(state["idx"], len(moments) - 1)]
    def sleep_fn(_s):
        if state["idx"] == 0:
            # 第二次最终刷新前成交回报到达
            broker.orders[0].update({"status": 3, "filled_volume": 100,
                                     "filled_vwap": 10.0,
                                     "filled_commission": 5.0})
            broker.execs.append({
                "account_id": "acct-test", "cl_ord_id": "CL-CLOSE",
                "order_id": "BO-CLOSE", "exec_id": "E-CLOSE",
                "symbol": "SHSE.600001", "side": 1, "exec_type": 15,
                "price": 10.0, "volume": 100, "amount": 1000.0,
                "commission": 5.0, "created_at": f"{DAY} 15:00:45",
            })
            broker.positions = [{"symbol": "SHSE.600001", "volume": 100,
                                 "available": 0, "vwap": 10.0, "price": 10.0}]
        state["idx"] += 1
    lines=[]
    payload = sim_main.run_sim_trade(
        once=False, dry_run=False, poll_seconds=60,
        strategy_params={"require_rising_ma5": False}, services=None,
        selection=None, cli_overrides=_cfg_overrides(), env={},
        as_json=True, out=lines.append, sleep=sleep_fn, clock_obj=C(),
        max_iterations=10, data=FakeLiveData(opening=10.0,
                                             minute_path=lambda i, ts: 10.0),
        prep_fn=_prep_ok, broker_factory=lambda: broker)
    assert payload["final"] is True
    assert payload["orders"][0]["status"] == "filled"
    assert payload["ok"] is True  # 第二次最终刷新已结算且对账通过
    assert ledger.storage.list_ledger_positions("acct-test")[0]["qty"] == 100
    # 截止 15:06 仍未终态：退出非零（ok False）且状态保持保护可恢复
    _clear()
    oid2 = _make_local_order(cl_id="CL-STUCK", qty=100,
                             decision_ts=at(DAY, "14:56"))
    sim_storage.update_order(oid2, status="accepted", filled_qty=0,
                             broker_order_id="BO-STUCK",
                             submitted_at=f"{DAY}T14:56:00+08:00")
    broker2 = FakeBroker(mode="fill", cash=100000.0)
    broker2.orders = [{"account_id": "acct-test", "cl_ord_id": "CL-STUCK",
                       "order_id": "BO-STUCK", "symbol": "SHSE.600001",
                       "side": 1, "status": 1, "volume": 100, "price": 0.0,
                       "filled_volume": 0, "filled_vwap": 0.0,
                       "filled_commission": 0.0,
                       "created_at": f"{DAY} 14:56:00"}]
    moments2 = [datetime.fromisoformat(f"{DAY}T15:00:30+08:00"),
                datetime.fromisoformat(f"{DAY}T15:03:30+08:00"),
                datetime.fromisoformat(f"{DAY}T15:06:30+08:00")]
    st2 = {"idx": 0}
    class C2:
        def now(self, tz=None):
            return moments2[min(st2["idx"], len(moments2) - 1)]
    def sleep2(_s):
        st2["idx"] += 1
    payload2 = sim_main.run_sim_trade(
        once=False, dry_run=False, poll_seconds=60,
        strategy_params={"require_rising_ma5": False}, services=None,
        selection=None, cli_overrides=_cfg_overrides(), env={},
        as_json=True, out=[].append, sleep=sleep2, clock_obj=C2(),
        max_iterations=10, data=FakeLiveData(opening=10.0,
                                             minute_path=lambda i, ts: 10.0),
        prep_fn=_prep_ok, broker_factory=lambda: broker2)
    assert payload2["ok"] is False
    assert payload2["final"] is True
    assert any(u.get("reason") == "closed_unresolved"
               for u in payload2["unresolved"])
    assert sim_storage.get_order(oid2)["status"] == "accepted"  # 未解冻
    assert any(u["kind"] == "closed_unresolved"
               for u in sim_storage.list_unresolved("acct-test"))
    # CLI 在验收/摘要 ok False 时非零退出
    from dragon_quant.commands import sim_trade as cmd
    import argparse
    monkeypatch.setattr(sim_main, "run_sim_trade",
                        lambda **kw: {"ok": False})
    monkeypatch.setattr("dragon_quant.commands._shared.load_strategy_params",
                        lambda *a, **k: None)
    args = argparse.Namespace(sim_trade_action="run", once=True, dry_run=False,
                              poll_seconds=60, workspace=None, strategy=None,
                              config=None, account_id=None, token=None,
                              strategy_id=None, endpoint=None,
                              sidecar_cmd=None, json=True)
    with pytest.raises(SystemExit) as exc:
        cmd.handle(args, None)
    assert exc.value.code == 1


def test_f15_tdx_rolling_minute_fixture_and_auction_verified_open():
    from dragon_quant.infra.provider.tdx import _to_stock_kbars
    from dragon_quant.review_account.data import DataCoverageError
    from dragon_quant.infra.models import KBar
    from dragon_quant.review_account.live_trade.live_data import (
        LiveMarketData, _normalize_minute_bars,
    )
    # realistic TDX records：前一交易日尾部 + 当日 bar-start 时间戳
    records = []
    for i in range(3):
        records.append({
            "datetime": f"{PREV} 14:5{i}:00", "open": 10.0, "high": 10.1,
            "low": 9.9, "close": 10.0, "vol": 1000.0, "amount": 10000.0,
            "float_shares": 10000.0,
        })
    for minute in (30, 31, 32, 33):
        records.append({
            "datetime": f"{DAY} 09:{minute}:00", "open": 10.2,
            "high": 10.3, "low": 10.1, "close": 10.2 + minute / 1000,
            "vol": 2000.0, "amount": 20400.0, "float_shares": 10000.0,
        })
    fixture = _to_stock_kbars(records)
    class FakeTdxProvider:
        def get_minute_kline(self, code):
            return list(fixture)
    data = LiveMarketData(provider=FakeTdxProvider())
    visible = data.minutes("600001", DAY, at(DAY, "09:33:30"))
    # 前一交易日被 provider 适配过滤；未完成的 09:33–09:34 bar 不计入
    assert [b.timestamp for b in visible] == [
        at(DAY, "09:31"), at(DAY, "09:32"), at(DAY, "09:33")]
    assert visible[-1].close == 10.232
    # 含未来日期 bar 拒绝；原始混合输入仍由严格校验拒绝
    future = [*fixture, KBar(at("2026-09-08", "09:31"), 1, 10, 10, 10, 10,
                              0, 0, 0, 0)]
    with pytest.raises(DataCoverageError, match="未来日期"):
        LiveMarketData(provider=type("P", (), {
            "get_minute_kline": lambda self, code: list(future)})()).minutes(
            "600001", DAY, at(DAY, "09:33:30"))
    with pytest.raises(DataCoverageError, match="非当日"):
        _normalize_minute_bars(fixture, DAY, at(DAY, "09:33:30"))
    # 实际存储快照形状：仅 verified official_open / confirmed opening print 可用
    from dragon_quant.infra.assets import db as assets_db
    calls = []
    rows = [
        {"code": "600001", "error": None, "unverified": False,
         "data_quality": {"status": "ok"},
         "reference_prices": {"last_indicative": 10.9},
         "raw_factors": {"opening_print_status": "missing",
                         "opening_print_confirmable": False},
         "evidence": {}},
        {"code": "600001", "error": None, "unverified": False,
         "data_quality": {"status": "ok"},
         "reference_prices": {"official_open": 10.5,
                              "last_indicative": 10.9},
         "raw_factors": {"opening_print_status": "missing",
                         "opening_print_confirmable": False},
         "evidence": {}},
    ]
    captured = {}
    def fake_list(day, source="v2", with_meta=False, *, readonly=False):
        captured["readonly"] = readonly
        if "rows" not in captured:
            captured["rows"] = rows[:1]
        return captured["rows"]
    orig = assets_db.list_auction_snapshots
    assets_db.list_auction_snapshots = fake_list
    try:
        # 仅 last_indicative → 不采用
        assert data.opening_from_auction("600001", DAY) is None
        assert captured["readonly"] is True
        # 已验证 official_open → 采用
        captured["rows"] = rows[1:]
        assert data.opening_from_auction("600001", DAY) == 10.5
        # 确认 09:25 opening print（confirmable ok）优先
        captured["rows"] = [{
            "code": "600001", "error": None, "unverified": False,
            "data_quality": {"status": "ok"},
            "reference_prices": {"official_open": 10.5},
            "raw_factors": {"opening_print_status": "ok",
                            "opening_print_confirmable": True,
                            "opening_price": 10.8},
            "evidence": {}}]
        assert data.opening_from_auction("600001", DAY) == 10.8
        # 损坏/未验证快照即使带 official 也不采用
        captured["rows"] = [{**rows[1], "unverified": True}]
        assert data.opening_from_auction("600001", DAY) is None
    finally:
        assets_db.list_auction_snapshots = orig


def test_f15_factor_stale_rows_not_success_evidence(monkeypatch):
    from dragon_quant.review_account.live_trade import live_engine
    class Outcome:
        batch = {"batch_id": "b-f15", "request_key": "r-f15",
                 "complete": True, "status": "success", "mode": "collect"}
        payload = {"ok": True, "pool_empty": False,
                   "candidate_codes": ["600001"], "snapshot_saved_count": 1}
        exit_code = 0
        mode = "collect"
        warnings = []
    monkeypatch.setattr(live_engine, "run_auction", lambda **k: Outcome())
    monkeypatch.setattr(
        live_engine, "verify_auction_evidence",
        lambda day, batch, **kw: {"ok": True, "complete": True,
                                  "batch_id": (batch or {}).get("batch_id", "b-f15"),
                                  "request_key": (batch or {}).get("request_key", "r-f15"),
                                  "status": "success"})
    from dragon_quant.infra.factor import service as fservice
    def fake_build(**kw):
        return {"ok": True, "dates": [kw.get("date")], "build_ids": [1],
                "reports": [{"warnings": [], "factors": {
                    name: {"status": "empty", "rows": 0}
                    for name in (kw.get("only") or ())}}]}
    monkeypatch.setattr(fservice, "build", fake_build)
    # 库中已有旧/残留值，但本次 build rows=0：不得视为成功证据
    monkeypatch.setattr(live_engine.factor_store, "get_day_values",
                        lambda *a, **k: {"values": {"600001": {"auction_x": 1.0}}})
    res = live_engine.prepare_live_inputs(DAY, services=None)
    assert res["factor_ok"] is False
    assert res["buy_allowed"] is False
    assert any("factor_build_no_data" in d for d in res["degraded"])


# ── 最终残差修复回归（公开恢复/券商证据/分钟时点/前置与摘要） ──────────────

def _local_recover_order(cl_id="CL-PUB", qty=200, code="600003",
                         decision_hm="09:26", submitted="09:26:01"):
    oid = _make_local_order(cl_id=cl_id, qty=qty, code=code,
                            decision_ts=at(DAY, decision_hm))
    sim_storage.update_order(
        oid, status="unknown", submitted_at=f"{DAY}T{submitted}+08:00")
    return oid


def _raw_order(order_id="B-OK", cl_id="CL-PUB", code="600003",
               side=1, status=1, volume=200, filled=0, vwap=0.0,
               created=f"{DAY} 09:26:00", account="acct-test"):
    return {
        "account_id": account, "cl_ord_id": cl_id, "order_id": order_id,
        "symbol": gm_symbol_for(code), "side": side, "status": status,
        "volume": volume, "price": 0.0, "filled_volume": filled,
        "filled_vwap": vwap,
        "filled_commission": 5.0 if filled else 0.0,
        "ord_rej_reason_detail": "拒单" if status == 8 else "",
        "created_at": created,
    }


class _RawRecoverBroker:
    def __init__(self, orders, cash_account="acct-test", execs=None):
        self.orders = list(orders or [])
        self.execs = list(execs or [])
        self.cash_account = cash_account
    def get_simulation_evidence(self):
        return {"schema": 1, "account_id": self.cash_account,
                "source": "gm_account_channel", "account_type": "simulate",
                "channel_type": "Type_Simulate", "channel_id": "chan-sim",
                "reason": ""}
    def connect(self): pass
    def close(self): pass
    def get_cash(self):
        return {"account_id": self.cash_account, "available": 100000.0,
                "nav": 100000.0, "cum_inout": 100000.0}
    def get_positions(self): return []
    def get_orders(self): return list(self.orders)
    def get_execution_reports(self): return list(self.execs)


def test_residual_public_recover_raw_contract_confirm_and_rejected_partial(monkeypatch):
    from dragon_quant.infra.clock import FixedClock
    _clear()
    # 1) 公开入口 run_recover：原始券商委托经单一契约校验后关联 accepted
    oid = _local_recover_order(cl_id="CL-PUB", qty=200, code="600003")
    broker = _RawRecoverBroker([_raw_order()])
    clock = FixedClock(datetime.fromisoformat(f"{DAY}T09:26:30+08:00"))
    payload = sim_main.run_recover(
        order_id=oid, broker_order_id="B-OK", cli_overrides=_cfg_overrides(),
        env={}, out=[].append, clock_obj=clock,
        broker_factory=lambda: broker)
    assert payload["order"]["status"] == "accepted"
    assert payload["order"]["broker_order_id"] == "B-OK"
    # 2) rejected 保留终态/拒因
    oid_r = _local_recover_order(cl_id="CL-REJ", qty=200, code="600003",
                                 decision_hm="09:27", submitted="09:27:01")
    broker_r = _RawRecoverBroker([
        _raw_order(order_id="B-REJ", cl_id="CL-REJ", status=8,
                   created=f"{DAY} 09:27:00")])
    res_r = sim_main.run_recover(
        order_id=oid_r, broker_order_id="B-REJ", cli_overrides=_cfg_overrides(),
        env={}, out=[].append, clock_obj=clock, broker_factory=lambda: broker_r)
    assert res_r["order"]["status"] == "rejected"
    assert res_r["order"]["broker_order_id"] == "B-REJ"
    # 3) partial 保留券商实际已成交数量/均价
    oid_p = _local_recover_order(cl_id="CL-PART", qty=1000, code="600003",
                                 decision_hm="09:28", submitted="09:28:01")
    broker_p = _RawRecoverBroker([
        _raw_order(order_id="B-PART", cl_id="CL-PART", status=2,
                   volume=1000, filled=400, vwap=10.2,
                   created=f"{DAY} 09:28:00")])
    res_p = sim_main.run_recover(
        order_id=oid_p, broker_order_id="B-PART",
        cli_overrides=_cfg_overrides(), env={}, out=[].append,
        clock_obj=clock, broker_factory=lambda: broker_p)
    assert res_p["order"]["status"] == "partial"
    assert res_p["order"]["filled_qty"] == 400
    assert res_p["order"]["filled_vwap"] == pytest.approx(10.2)
    # 4) 同日更早矛盾证据（早于提交时间超容忍）拒绝且不改状态
    oid_old = _local_recover_order(cl_id="CL-OLD", qty=200, code="600003",
                                   decision_hm="09:29", submitted="09:29:01")
    broker_old = _RawRecoverBroker([
        _raw_order(order_id="B-OLD", cl_id="CL-OLD",
                   created=f"{DAY} 08:50:00")])
    before = sim_storage.get_order(oid_old)
    with pytest.raises(ValueError, match="早于本地提交时间"):
        sim_main.run_recover(
            order_id=oid_old, broker_order_id="B-OLD",
            cli_overrides=_cfg_overrides(), env={}, out=[].append,
            clock_obj=clock, broker_factory=lambda: broker_old)
    assert sim_storage.get_order(oid_old)["status"] == before["status"]
    # 5) confirm-not-sent 公开入口：精确客户端 ID / 同代码方向数量时段均阻断
    oid_c = _local_recover_order(cl_id="CL-CONFIRM", qty=200, code="600003",
                                 decision_hm="09:30", submitted="09:30:01")
    amb = _RawRecoverBroker([
        _raw_order(order_id="B-AMB", cl_id="OTHER-CL",
                   created=f"{DAY} 09:30:00")])
    with pytest.raises(ValueError, match="潜在关联委托"):
        sim_main.run_recover(
            order_id=oid_c, confirm_not_sent=True, note="券商确认未发单",
            cli_overrides=_cfg_overrides(), env={}, out=[].append,
            clock_obj=clock, broker_factory=lambda: amb)
    exact = _RawRecoverBroker([
        _raw_order(order_id="B-EXACT", cl_id="CL-CONFIRM",
                   created=f"{DAY} 09:29:00")])
    with pytest.raises(ValueError, match="匹配委托"):
        sim_main.run_recover(
            order_id=oid_c, confirm_not_sent=True, note="券商确认未发单",
            cli_overrides=_cfg_overrides(), env={}, out=[].append,
            clock_obj=clock, broker_factory=lambda: exact)
    assert sim_storage.get_order(oid_c)["status"] == "unknown"
    empty = _RawRecoverBroker([])
    ok = sim_main.run_recover(
        order_id=oid_c, confirm_not_sent=True, note="券商确认未发单",
        cli_overrides=_cfg_overrides(), env={}, out=[].append,
        clock_obj=clock, broker_factory=lambda: empty)
    assert ok["order"]["status"] == "cancelled"
    # 6) CLI handler 公开路径（假 SDK broker 注入）也按原始契约恢复
    from dragon_quant.commands import sim_trade as sim_cmd
    import argparse
    oid_cli = _local_recover_order(cl_id="CL-CLI", qty=200, code="600003",
                                   decision_hm="09:31", submitted="09:31:01")
    broker_cli = _RawRecoverBroker([
        _raw_order(order_id="B-CLI", cl_id="CL-CLI",
                   created=f"{DAY} 09:31:00")])
    monkeypatch_broker = getattr(sim_main, "JimengSidecarBroker", None)
    sim_main.JimengSidecarBroker = lambda cfg, sidecar_cmd=None: broker_cli
    try:
        args = argparse.Namespace(
            order_id=oid_cli, broker_order_id="B-CLI", cl_ord_id=None,
            confirm_not_sent=False, note="", account_id="acct-test",
            token=None, strategy_id="strat-1",
            endpoint="127.0.0.1:7001", sidecar_cmd=None, json=True)
        monkeypatch.setenv("DQ_JIMENG_TOKEN", "tok-secret-1234")
        sim_cmd._handle_recover(args, as_json=True)
    finally:
        if monkeypatch_broker is not None:
            sim_main.JimengSidecarBroker = monkeypatch_broker
    # run_recover 未传 clock_obj，默认当前真实日与委托日不同 → 关联分支不依赖
    # queried_date（仅 exact-ID 校验交易日），已按 DAY 的 fixture 时间校验通过
    assert sim_storage.get_order(oid_cli)["status"] == "accepted"


def test_residual_broker_raw_evidence_fail_closed_and_exec_conflicts():
    _clear()
    now_ms = at(DAY, "09:32:30")
    # 1) 缺失 available/available_now 不再猜测为 volume-order_frozen
    broker = FakeBroker(mode="fill", cash=100000.0)
    broker.positions = [{"symbol": "SHSE.600001", "volume": 1000,
                         "order_frozen": 0, "vwap": 10.0, "price": 10.0}]
    snap = ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert snap["positions"] == []
    assert any("invalid_position_available" in d for d in snap["diagnostics"])
    assert any(u["kind"] == "invalid_position_available"
               for u in sim_storage.list_unresolved("acct-test"))
    # 显式 available_now 可作为精确可卖证据
    broker.positions = [{"symbol": "SHSE.600001", "volume": 1000,
                         "available_now": 800, "vwap": 10.0, "price": 10.0}]
    snap_ok = ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert snap_ok["positions"][0]["available"] == 800
    # 2) 跨账户持仓/非法符号隔离
    broker.positions = [
        {"account_id": "OTHER", "symbol": "SHSE.600001", "volume": 1000,
         "available": 1000},
        {"symbol": "600001", "volume": 1000, "available": 1000},
    ]
    snap_bad = ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert snap_bad["positions"] == []
    assert any(u["kind"] == "foreign_position_account"
               for u in sim_storage.list_unresolved("acct-test"))
    assert any(u["kind"] == "invalid_position_symbol"
               for u in sim_storage.list_unresolved("acct-test"))
    # 3) filled 状态但成交量矛盾拒绝更新本地委托
    oid = _make_local_order(cl_id="CL-FILL", qty=1000)
    broker.positions = [{"symbol": "SHSE.600001", "volume": 1000,
                         "available": 1000, "vwap": 10.0, "price": 10.0}]
    broker.orders = [{"account_id": "acct-test", "cl_ord_id": "CL-FILL",
                      "order_id": "B-FILL", "symbol": "SHSE.600001",
                      "side": 1, "status": 3, "volume": 1000,
                      "filled_volume": 500, "filled_vwap": 10.0,
                      "filled_commission": 5.0,
                      "created_at": f"{DAY} 09:31:00"}]
    snap_fill = ledger.refresh_broker_state("acct-test", DAY, broker, now_ms)
    assert sim_storage.get_order(oid)["status"] == "pending"
    assert any("invalid_order_filled_qty" in d for d in snap_fill["diagnostics"])
    # 4) 同精确 exec_id 内容变化：持久冲突，不再次入账/不清除告警
    broker2 = FakeBroker(mode="fill", cash=100000.0)
    broker2.orders = [{"account_id": "acct-test", "cl_ord_id": "CL-FILL",
                       "order_id": "B-ORD", "symbol": "SHSE.600001",
                       "side": 1, "status": 1, "volume": 1000,
                       "filled_volume": 0, "filled_vwap": 0.0,
                       "filled_commission": 0.0,
                       "created_at": f"{DAY} 09:31:00"}]
    broker2.execs = [{"account_id": "acct-test", "cl_ord_id": "CL-FILL",
                      "order_id": "B-ORD", "exec_id": "E-DUP",
                      "symbol": "SHSE.600001", "side": 1, "exec_type": 15,
                      "price": 10.0, "volume": 100, "amount": 1000.0,
                      "commission": 5.0, "created_at": f"{DAY} 09:31:01"}]
    ledger.refresh_broker_state("acct-test", DAY, broker2, now_ms)
    pos_rows = sim_storage.list_ledger_positions("acct-test")
    assert sum(p["qty"] for p in pos_rows) == 100
    broker2.execs[0] = {**broker2.execs[0], "volume": 200,
                        "amount": 2000.0, "commission": 6.0}
    ledger.refresh_broker_state("acct-test", DAY, broker2, now_ms)
    assert sum(p["qty"] for p in sim_storage.list_ledger_positions("acct-test")) == 100
    assert any(u["kind"] == "exec_id_conflict"
               for u in sim_storage.list_unresolved("acct-test"))
    broker2.execs = []
    ledger.refresh_broker_state("acct-test", DAY, broker2, now_ms)
    assert any(u["kind"] == "exec_id_conflict"
               for u in sim_storage.list_unresolved("acct-test"))
    # 5) 同 exec_id 被指到另一本地订单：exec_order_conflict，不应用
    oid_b = _make_local_order(cl_id="CL-OTHER", qty=500, code="600002",
                              decision_ts=at(DAY, "09:31") + 1000)
    broker2.orders.append({"account_id": "acct-test",
                           "cl_ord_id": "CL-OTHER", "order_id": "B-OTHER",
                           "symbol": "SHSE.600002", "side": 1, "status": 1,
                           "volume": 500, "filled_volume": 0,
                           "filled_vwap": 0.0, "filled_commission": 0.0,
                           "created_at": f"{DAY} 09:31:02"})
    broker2.execs = [{"account_id": "acct-test", "cl_ord_id": "CL-OTHER",
                      "order_id": "B-OTHER", "exec_id": "E-DUP",
                      "symbol": "SHSE.600002", "side": 1, "exec_type": 15,
                      "price": 10.0, "volume": 100, "amount": 1000.0,
                      "commission": 5.0, "created_at": f"{DAY} 09:31:03"}]
    ledger.refresh_broker_state("acct-test", DAY, broker2, now_ms)
    assert sim_storage.get_order(oid_b)["filled_qty"] == 0
    assert any(u["kind"] == "exec_order_conflict"
               for u in sim_storage.list_unresolved("acct-test"))


def test_residual_identity_fail_skips_recovery_close_and_receipt_recheck():
    _clear()
    # 身份不符：启动恢复不得把 pending 改 skipped
    oid_pending, _ = sim_storage.create_order_if_absent(
        trade_date=DAY, decision_ts=at(DAY, "09:25"), code="600002",
        name="样本2", symbol="SHSE.600002", side="BUY", leg="buy", qty=100,
        ref_price=10.0, account_id="acct-test")
    broker_bad = FakeBroker(mode="fill", cash=100000.0)
    broker_bad.cash_account_id = "OTHER-ACCOUNT"
    clock = _StepClock([f"{DAY}T09:32:30+08:00"])
    with pytest.raises(sim_main.AccountSnapshotError):
        _run_cli_like(clock=clock, data=FakeLiveData(opening=10.0),
                      broker=broker_bad, prep_fn=_prep_ok, once=True)
    assert sim_storage.get_order(oid_pending)["status"] == "pending"
    assert broker_bad.calls == []
    # 启动校验失败在写库前终止：不写未解决/账本记录
    assert not any(u["kind"] == "account_identity_mismatch"
                   for u in sim_storage.list_unresolved("acct-test"))
    # 收盘身份不符：不得写 closed_unresolved/改状态
    _clear()
    oid_acc = _make_local_order(cl_id="CL-ACC", qty=100,
                                decision_ts=at(DAY, "14:56"))
    sim_storage.update_order(oid_acc, status="accepted", filled_qty=0,
                             broker_order_id="B-ACC",
                             submitted_at=f"{DAY}T14:56:00+08:00")
    clock2 = _StepClock([f"{DAY}T15:00:30+08:00"])
    with pytest.raises(sim_main.AccountSnapshotError):
        _run_cli_like(clock=clock2, data=FakeLiveData(opening=10.0),
                      broker=broker_bad, prep_fn=_prep_ok, once=True)
    assert sim_storage.get_order(oid_acc)["status"] == "accepted"
    assert not any(u["kind"] == "closed_unresolved"
                   for u in sim_storage.list_unresolved("acct-test"))
    # 券商回执字段不符：不按回执更新为 accepted，转 unknown + 持久未解决
    _clear()
    _seed_prep()
    class BadReceiptBroker(FakeBroker):
        def get_orders(self): return []
        def get_execution_reports(self): return []
        def order_volume(self, **kwargs):
            orders = super().order_volume(**kwargs)
            return [{**orders[0], "volume": int(orders[0]["volume"]) + 100,
                     "filled_volume": 0, "status": 1}]
    broker_bad_receipt = BadReceiptBroker(mode="normal", cash=100000.0)
    clock3 = _StepClock([f"{DAY}T09:31:30+08:00"])
    payload3 = _run_cli_like(clock=clock3,
                             data=FakeLiveData(opening=10.02,
                                               auction_opens={"600001": 10.02}),
                             broker=broker_bad_receipt, prep_fn=_prep_ok,
                             once=True)
    orders = sim_storage.list_orders(account_id="acct-test")
    assert orders and orders[0]["status"] == "unknown"
    assert any(u["kind"] == "invalid_order_receipt"
               for u in sim_storage.list_unresolved("acct-test"))
    assert payload3["ok"] is False


def test_residual_sell_anchor_chronology_late_delay_replay_and_final_peaks():
    _clear()
    # 1) 09:35 5m 确认窗口：价格规则只用当前 1m 行，不用 5m 旧低点造成前视
    pos_id = _seed_position(entry=10.0)
    unique_clock = None
    def path_anchor(idx, ts):
        hm = datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M")
        if hm == "09:31":
            return 9.4      # 早盘低点（在峰值之前）
        if "09:32" <= hm <= "09:34":
            return 10.8     # 峰值 10.82，激活 breakeven/trailing
        return 10.6         # 当前 09:35 低点 10.58，未触及 breakeven
    broker = FakeBroker(mode="reject", cash=100000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.6}])
    clock = _StepClock([f"{DAY}T09:35:30+08:00"])
    _run_cli_like(clock=clock, data=FakeLiveData(opening=10.0,
                                                 minute_path=path_anchor),
                  broker=broker, prep_fn=_prep_ok, once=True)
    assert not [o for o in sim_storage.list_orders(account_id="acct-test")
                if o["side"] == "SELL"]
    row = sim_storage.get_ledger_position(pos_id)
    assert row["highest_price"] >= 10.82
    assert row["last_eval_bar_ts"] == at(DAY, "09:35")
    # 2) 14:55 数据延迟：14:56 用已确认 14:55 尾盘特征评估，参考价/观察时间取当前 14:56
    _clear()
    _seed_position(entry=10.0)
    class DelayedData(FakeLiveData):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.cutoff = None
        def minutes(self, code, day, now_ms):
            bars = super().minutes(code, day, now_ms)
            if self.cutoff is not None:
                return [b for b in bars if b.timestamp <= self.cutoff]
            return bars
    data = DelayedData(opening=10.0, minute_path=lambda i, ts: 10.0)
    broker2 = FakeBroker(mode="reject", cash=100000.0)
    broker2.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                            "available": 1000, "vwap": 10.0, "price": 10.0}])
    data.cutoff = at(DAY, "14:54")
    _run_cli_like(clock=_StepClock([f"{DAY}T14:55:30+08:00"]), data=data,
                  broker=broker2, prep_fn=_prep_ok, once=True)
    assert not [o for o in sim_storage.list_orders(account_id="acct-test")
                if o["side"] == "SELL"]
    data.cutoff = None
    payload = _run_cli_like(clock=_StepClock([f"{DAY}T14:56:30+08:00"]),
                            data=data, broker=broker2, prep_fn=_prep_ok,
                            once=True)
    sells = [o for o in sim_storage.list_orders(account_id="acct-test")
             if o["side"] == "SELL"]
    assert len(sells) == 1
    assert sells[0]["reason_code"] == "volume_spike_take_profit"
    assert sells[0]["decision_ts"] == at(DAY, "14:56") + 30_000
    assert sells[0]["ref_price"] == 10.0
    assert sells[0]["raw_json"]["decision"]["observed_at"] == at(DAY, "14:56")
    assert payload["tick"]["sells"][0]["bar_ts"] == at(DAY, "14:55")
    # 同一 14:55 特征已被消费：14:56 稍后/14:57 前不再重放
    _run_cli_like(clock=_StepClock([f"{DAY}T14:56:50+08:00"]), data=data,
                  broker=broker2, prep_fn=_prep_ok, once=True)
    assert len([o for o in sim_storage.list_orders(account_id="acct-test")
                if o["side"] == "SELL"]) == 1
    # 3) 已在 14:55 评估（即使拒单）→ 14:56 不重复重放 5m 尾盘触发
    _clear()
    _seed_position(entry=10.0)
    broker3 = FakeBroker(mode="reject", cash=100000.0)
    broker3.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                            "available": 1000, "vwap": 10.0, "price": 10.0}])
    data3 = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 10.0)
    _run_cli_like(clock=_StepClock([f"{DAY}T14:55:30+08:00"]), data=data3,
                  broker=broker3, prep_fn=_prep_ok, once=True)
    _run_cli_like(clock=_StepClock([f"{DAY}T14:56:30+08:00"]), data=data3,
                  broker=broker3, prep_fn=_prep_ok, once=True)
    assert len([o for o in sim_storage.list_orders(account_id="acct-test")
                if o["side"] == "SELL"]) == 1
    # 4) 收盘前 14:57–15:00 捕获所有持仓（含 T+1 当日仓）已确认高点，不发卖单
    _clear()
    pos_today = _seed_position(entry=10.0, entry_date=DAY)
    sim_storage.update_ledger_position(pos_today, entry_ts=at(DAY, "09:30"))
    def path_final(idx, ts):
        hm = datetime.fromtimestamp(ts / 1000, SH).strftime("%H:%M")
        if hm == "14:57":
            return 11.2
        if hm == "14:58":
            return 11.4
        if hm == "14:59":
            return 11.5
        if hm == "15:00":
            return 11.8
        return 10.0
    broker4 = FakeBroker(mode="reject", cash=100000.0)
    broker4.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                            "available": 0, "vwap": 10.0, "price": 11.8}])
    clock4 = _StepClock([
        f"{DAY}T14:57:30+08:00", f"{DAY}T14:58:30+08:00",
        f"{DAY}T14:59:30+08:00", f"{DAY}T15:00:30+08:00",
        f"{DAY}T15:01:30+08:00",
    ])
    payload4 = _run_cli_like(
        clock=clock4, data=FakeLiveData(opening=10.0, minute_path=path_final),
        broker=broker4, prep_fn=_prep_ok, max_iterations=5)
    row_today = sim_storage.get_ledger_position(pos_today)
    assert row_today["highest_price"] >= 11.82
    assert row_today["last_eval_bar_ts"] == at(DAY, "15:00")
    assert not [o for o in sim_storage.list_orders(account_id="acct-test")
                if o["side"] == "SELL"]
    assert payload4["final"] is True


def test_residual_crash_before_order_creation_does_not_consume_peak(tmp_path):
    _clear()
    pos_id = _seed_position(entry=10.0)
    broker = FakeBroker(mode="reject", cash=100000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    data = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 10.0)
    orig_send = sim_main._send_batch
    def _crash(*_a, **_k):
        raise RuntimeError("crash before order persisted")
    sim_main._send_batch = _crash
    try:
        with pytest.raises(RuntimeError, match="crash before order"):
            _run_cli_like(clock=_StepClock([f"{DAY}T14:55:30+08:00"]),
                          data=data, broker=broker, prep_fn=_prep_ok,
                          once=True)
    finally:
        sim_main._send_batch = orig_send
    row = sim_storage.get_ledger_position(pos_id)
    # 决策未落单：不提前消费分钟/峰值，重启同一新鲜分钟可重新产生决策
    assert row["last_eval_bar_ts"] == 0
    assert row["late_eval_ts"] == 0
    assert not [o for o in sim_storage.list_orders(account_id="acct-test")
                if o["side"] == "SELL"]
    _run_cli_like(clock=_StepClock([f"{DAY}T14:55:30+08:00"]), data=data,
                  broker=broker, prep_fn=_prep_ok, once=True)
    sells = [o for o in sim_storage.list_orders(account_id="acct-test")
             if o["side"] == "SELL"]
    assert len(sells) == 1
    row2 = sim_storage.get_ledger_position(pos_id)
    assert row2["last_eval_bar_ts"] == at(DAY, "14:55")
    assert row2["late_eval_ts"] == at(DAY, "14:55")


def test_residual_prep_cancel_summary_flow_and_candidate_failures(monkeypatch):
    import threading as _th
    from dragon_quant.review_account.live_trade import live_engine
    # 1) 子步骤间协作取消：auction 后取消则不再启动 factor build
    called = []
    class Outcome:
        payload = {"ok": True, "pool_empty": False,
                   "candidate_codes": ["600001"], "snapshot_saved_count": 1}
        exit_code = 0
        mode = "collect"
        warnings = []
    cancel = _th.Event()
    def fake_auction(**kw):
        cancel.set()
        return Outcome()
    monkeypatch.setattr(live_engine, "run_auction", fake_auction)
    from dragon_quant.infra.factor import service as fservice
    monkeypatch.setattr(fservice, "build",
                        lambda **kw: called.append(1) or {"ok": True})
    res = live_engine.prepare_live_inputs(DAY, services=None, cancel=cancel)
    assert called == []
    assert res["cancelled"] is True and res["buy_allowed"] is False
    assert any("prep_cancelled" in d for d in res["degraded"])
    # 2) 阻塞前置在 once 关闭时有界返回、不落盘成功，且摘要非零
    _clear()
    _seed_position(entry=10.0)
    started = _th.Event()
    release = _th.Event()
    def blocking_prep(*_a, **_k):
        started.set()
        release.wait(timeout=5)
        return _prep_ok()
    broker = FakeBroker(mode="fill", cash=10000.0)
    broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                           "available": 1000, "vwap": 10.0, "price": 10.0}])
    try:
        payload = _run_cli_like(
            clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
            data=FakeLiveData(opening=10.0, minute_path=lambda i, ts: 9.5),
            broker=broker, prep_fn=blocking_prep, once=True)
        assert started.wait(timeout=1)
        assert payload["ok"] is False
        assert any("prep" in r for r in payload["incomplete"])
        assert any(o["side"] == "SELL" for o in
                   sim_storage.list_orders(account_id="acct-test"))
    finally:
        release.set()
    # 释放后 worker 检测到 cancel 不再写 day_prep 成功/会话
    import time as _time
    _time.sleep(0.05)
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT ok, buy_allowed FROM sim_trade_day_prep").fetchall()
    finally:
        conn.close()
    assert rows == []
    # 3) 流资金未知阻断：摘要 incomplete 明示 flow_block，ok=False
    _clear()
    _seed_prep()
    sim_storage.save_account_state(
        "acct-test", trade_date=DAY, peak_equity=100000.0,
        cum_inout=100000.0, flow_asof=f"{DAY}T09:25:00")
    class NoFlowBroker(FakeBroker):
        def get_cash(self):
            return {"account_id": "acct-test", "available": 100000.0,
                    "nav": 100000.0}
    payload_flow = _run_cli_like(
        clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
        data=FakeLiveData(opening=10.0), broker=NoFlowBroker(mode="fill"),
        prep_fn=_prep_ok, once=True)
    assert payload_flow["ok"] is False
    assert any(r.startswith("flow_block") for r in payload_flow["incomplete"])
    # 4) 候选/上下文失败不被隐藏：incomplete + 非零；合法空池/无信号仍成功
    _clear()
    _seed_prep()
    def boom(*_a, **_k):
        raise RuntimeError("candidate source down")
    monkeypatch.setattr(sim_main, "load_live_context", boom)
    payload_ctx = _run_cli_like(
        clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
        data=FakeLiveData(opening=10.0),
        broker=FakeBroker(mode="fill", cash=100000.0),
        prep_fn=_prep_ok, once=True)
    assert payload_ctx["ok"] is False
    assert "candidate_or_context_unavailable" in payload_ctx["incomplete"]
    monkeypatch.undo()
    # 合法空池（prep ok + auction_empty/factor_empty）不算失败
    _clear()
    _seed_position(entry=10.0)
    broker_empty = FakeBroker(mode="fill", cash=10000.0)
    broker_empty.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                                 "available": 1000, "vwap": 10.0,
                                 "price": 10.0}])
    def empty_prep(*_a, **_k):
        return {"ok": True, "auction_ok": True, "auction_empty": True,
                "factor_ok": False, "factor_empty": True, "buy_allowed": True,
                "degraded": ["auction_empty: 当日无候选"]}
    payload_empty = _run_cli_like(
        clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
        data=FakeLiveData(opening=10.0, minute_path=lambda i, ts: 10.0),
        broker=broker_empty, prep_fn=empty_prep, once=True)
    assert payload_empty["ok"] is True


def test_seed_helpers_refuse_outside_isolated_pytest_root(monkeypatch):
    """直接调用测试辅助函数时必须 fail-closed，不能把夹具写入真实库。"""
    import os
    import dragon_quant.tests.test_sim_trade_live as tsl
    from dragon_quant.infra.storage import paths as storage_paths
    from dragon_quant.infra.storage import connection as storage_connection
    from dragon_quant.infra.assets import db as assets_db

    real_root = tsl._real_data_root_for_guard()
    safe_isolated = Path(os.environ["DQ_TEST_ISOLATED_DATA_DIR"]).resolve()

    # 1) 缺少隔离环境标记：即便连接函数可访问，也必须在 _connect 前拒绝
    calls: list[str] = []
    with monkeypatch.context() as m:
        m.delenv("DQ_TEST_ISOLATED_DATA_DIR", raising=False)
        m.setattr(tsl, "_connect", lambda *a, **k: calls.append("connect"))
        with pytest.raises(RuntimeError, match="DQ_TEST_ISOLATED_DATA_DIR"):
            tsl._clear()
    assert calls == []

    # 2) 隔离标记安全（pytest 临时根），但实际路径常量指向真实数据根：
    #    仍必须拒绝，证明不只依赖环境变量；且 _seed_prep 在 save 前终止。
    saved: list = []
    with monkeypatch.context() as m:
        m.setattr(storage_paths, "DATA_DIR", real_root)
        m.setattr(storage_paths, "DB_PATH", real_root / "dragon.db")
        m.setattr(storage_paths, "ASSETS_DB_PATH", real_root / "assets.db")
        m.setattr(storage_connection, "DB_PATH", real_root / "dragon.db")
        m.setattr(assets_db, "ASSETS_DB_PATH", real_root / "assets.db")
        m.setattr(assets_db, "save_prep_snapshot",
                  lambda *a, **k: saved.append((a, k)))
        with pytest.raises(RuntimeError, match="真实数据路径|隔离"):
            tsl._clear()
        with pytest.raises(RuntimeError, match="真实数据路径|隔离"):
            tsl._seed_prep()
    assert saved == []

    # 3) 连接入口被未验证补丁替换（非 patch_storage_dbs 显式 seam）：fail-closed
    with monkeypatch.context() as m:
        def _arbitrary_connect(*_a, **_k):
            calls.append("connect")
            raise AssertionError("guard must stop before connection")
        m.setattr(storage_connection, "_connect", _arbitrary_connect)
        with pytest.raises(RuntimeError, match="未验证的补丁|拒绝"):
            tsl._clear()
    with monkeypatch.context() as m:
        def _arbitrary_assets_connect(*_a, **_k):
            calls.append("assets_connect")
            raise AssertionError("guard must stop before connection")
        m.setattr(assets_db, "_connect", _arbitrary_assets_connect)
        m.setattr(assets_db, "save_prep_snapshot",
                  lambda *a, **k: saved.append((a, k)))
        with pytest.raises(RuntimeError, match="未验证的补丁|拒绝"):
            tsl._seed_prep()
    assert calls == []
    assert saved == []


def test_seed_helpers_run_under_pytest_isolated_root():
    """普通 pytest 隔离根下夹具仍可正常使用（不削弱现有 suite）。"""
    import os
    from dragon_quant.infra.storage import paths as storage_paths

    isolated = Path(os.environ["DQ_TEST_ISOLATED_DATA_DIR"]).resolve()
    assert Path(storage_paths.DATA_DIR).resolve().is_relative_to(isolated)
    _clear()
    _seed_prep()
    from dragon_quant.infra.assets import db as assets_db
    try:
        assert assets_db.get_prep_snapshot(PREV, source="v2") is not None
    finally:
        # 共享 pytest assets 库：本用例自行清理夹具，避免污染后续候选池用例
        conn = assets_db._connect()
        try:
            conn.execute(
                "DELETE FROM prep_snapshots WHERE trade_date=? AND source='v2'",
                (PREV,))
            conn.commit()
        finally:
            conn.close()
