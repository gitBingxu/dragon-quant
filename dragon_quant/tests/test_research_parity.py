"""Cross-consumer parity and failure-path evidence for research use cases."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from dragon_quant.infra.assets import db as assets_db
from dragon_quant.infra.storage.schema import _ensure_schema
from dragon_quant.research import main as research
from dragon_quant.research.envelope import InvalidRequest
from dragon_quant.research.experiments import (
    ExperimentInputError,
    process_lock,
    run_account_experiment,
)
from web_ui.backend import deps
from web_ui.backend.app import create_app
from web_ui.backend.settings import DashboardSettings

REPO = Path(__file__).resolve().parents[2]


def _seed_scan_and_bars(tmp_path: Path):
    dragon = tmp_path / "dragon.db"
    assets = tmp_path / "assets.db"
    conn = sqlite3.connect(str(dragon))
    _ensure_schema(conn)
    conn.execute("INSERT INTO scans_v2(id, scan_date, top_n, source) "
                 "VALUES ('v2_20260911_5','2026-09-11',5,'v2')")
    conn.execute(
        "INSERT INTO scan_stocks_v2(scan_id, code, name, rank, concepts_json, source) "
        "VALUES ('v2_20260911_5','600001','A',1,'[]','v2')")
    conn.commit()
    conn.close()
    conn = sqlite3.connect(str(assets))
    conn.executescript(assets_db.BASE_SCHEMA)
    payload = {"rows": {"600001": [
        {"date": "2026-09-11", "open": 10, "high": 11, "low": 9.9, "close": 11,
         "volume": 1, "amount": 1, "pct": 10, "turnover": 8},
        {"date": "2026-09-14", "open": 10.5, "high": 11.2, "low": 10.4,
         "close": 11.0, "volume": 1, "amount": 1, "pct": 0, "turnover": 8},
        {"date": "2026-09-15", "open": 11, "high": 11.5, "low": 10.9,
         "close": 11.2, "volume": 1, "amount": 1, "pct": 2, "turnover": 8},
    ]}}
    conn.execute("INSERT INTO prep_assets(trade_date, asset_type, payload_json) "
                 "VALUES ('2026-09-11','stock_daily',?)",
                 (json.dumps(payload),))
    conn.commit()
    conn.close()
    return dragon, assets


def test_http_scan_quality_matches_cli_on_same_fixture(tmp_path):
    dragon, assets = _seed_scan_and_bars(tmp_path)
    from dragon_quant.scan.storage import scans

    def _dragon_connect(*args, **kwargs):
        return sqlite3.connect(str(dragon))

    app = create_app(DashboardSettings(dist_dir=Path(tempfile.mkdtemp())))
    app.dependency_overrides[deps.scan_repository] = lambda: scans
    app.dependency_overrides[deps.local_bars_loader] = lambda: (
        lambda codes, date_from, date_to: assets_db.list_stock_daily_bars(
            codes, date_from, date_to))
    app.dependency_overrides[deps.bar_calendar_loader] = lambda: (
        lambda date_from=None, date_to=None: (
            assets_db.list_stock_daily_bar_dates(date_from, date_to)))
    client = TestClient(app, base_url="http://localhost")
    try:
        with patch("dragon_quant.infra.storage.connection._connect",
                   side_effect=_dragon_connect), \
                patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets), \
                patch("dragon_quant.infra.storage.paths.DB_PATH", dragon):
            http = client.get(
                "/api/research/scan-quality"
                "?date_from=2026-09-11&date_to=2026-09-18")
            assert http.status_code == 200, http.text
            cli = research.scan_quality(date_from="20260911",
                                        date_to="20260918")
        assert http.json() == cli["data"]
        assert cli["data"]["coverage"]["days_with_scan"] == 1
        assert cli["data"]["coverage"]["canonical_candidates"] >= 1
    finally:
        app.dependency_overrides.clear()


class _Account:
    def __init__(self):
        self.saved = 0

    def get_review_account_run(self, run_id):
        if run_id != 1:
            return None
        return {
            "id": 1, "source": "v2", "strategy_name": "dragon_pullback_daily",
            "strategy_params": {}, "date_from": "2026-09-01",
            "date_to": "2026-09-05", "initial_cash": 100000.0,
            "start_positions": [], "base_equity": None, "start_equity": 100000.0,
            "start_cash": 100000.0, "start_peak_equity": 100000.0,
            "start_consecutive_losses": 0, "start_realized_pnl": 0.0,
            "start_marks": {}, "base_run_id": None, "start_state_recorded": True,
        }

    def save_review_account_experiment(self, *args, **kwargs):
        self.saved += 1
        return 9


def test_freeze_failure_releases_lock_and_saves_nothing(tmp_path):
    lock = threading.Lock()
    account = _Account()
    with pytest.raises(ExperimentInputError) as excinfo:
        run_account_experiment(
            run_id=1, sell_rules=None, confirm=True, account=account,
            factor_store=object(), load_bars=lambda *a: {},
            load_calendar=lambda *a: [], loader_factory=lambda source: (lambda *a: []),
            snapshot_reader=lambda *a: (None, None, "missing"),
            assets=object(),
            save_experiment=account.save_review_account_experiment,
            heavy_lock=lock,
            lock_path=tmp_path / "locks" / "experiment.lock",
        )
    assert excinfo.value.code == "local_calendar_missing"
    assert lock.acquire(blocking=False), "heavy lock must be released on failure"
    lock.release()
    assert account.saved == 0, "no fake success report may be persisted"


def test_http_experiment_returns_409_while_cli_holds_process_lock(tmp_path):
    from dragon_quant.infra.storage import paths

    account = _Account()
    app = create_app(DashboardSettings(dist_dir=Path(tempfile.mkdtemp())))
    app.dependency_overrides[deps.account_repository] = lambda: account
    app.dependency_overrides[deps.assets_repository] = lambda: object()
    app.dependency_overrides[deps.factor_storage] = lambda: object()
    app.dependency_overrides[deps.local_bars_loader] = lambda: (
        lambda *a: {"rows": {}, "truncated": False})
    app.dependency_overrides[deps.bar_calendar_loader] = lambda: (
        lambda *a: ["2026-09-01"])
    app.dependency_overrides[deps.candidate_loader_factory] = lambda: (
        lambda source: (lambda *a: []))
    app.dependency_overrides[deps.prep_snapshot_reader] = lambda: (
        lambda *a: (None, None, "missing"))
    client = TestClient(app, base_url="http://localhost")
    lock_path = paths.DATA_DIR / "locks" / "account_experiment.lock"
    try:
        with process_lock(lock_path):
            response = client.post("/api/account/experiments",
                                   json={"run_id": 1, "confirm": True})
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "experiment_running"
        from web_ui.backend.locks import ACCOUNT_HEAVY_LOCK

        assert ACCOUNT_HEAVY_LOCK.acquire(blocking=False)
        ACCOUNT_HEAVY_LOCK.release()
        assert account.saved == 0
    finally:
        app.dependency_overrides.clear()


def test_experiments_unknown_confirm_is_parameter_error(tmp_path):
    with pytest.raises(InvalidRequest):
        run_account_experiment(
            run_id=1, sell_rules=None, confirm=False, account=_Account(),
            factor_store=object(), load_bars=lambda *a: {},
            load_calendar=lambda *a: [], loader_factory=lambda source: (lambda *a: []),
            snapshot_reader=lambda *a: (None, None, "missing"),
            assets=object(), save_experiment=lambda *a, **k: 1,
        )


def test_truncated_bars_and_save_failure_release_lock(tmp_path):
    lock = threading.Lock()
    account = _Account()
    original = account.get_review_account_run
    held = {
        "code": "600001", "name": "A", "qty": 100,
        "entry_date": "2026-08-31", "entry_price": 10.0, "cost": 1000.0,
        "entry_reason_code": "buy", "entry_reason_text": "",
        "mark": 10.0, "initial_qty": 100, "initial_cost": 1000.0,
    }
    account.get_review_account_run = lambda run_id: {
        **(original(run_id) or {}), "start_positions": [held],
        "start_marks": {"600001": 10.0}}

    def truncated(*args, **kwargs):
        return {"rows": {}, "truncated": True}

    with pytest.raises(ExperimentInputError):
        run_account_experiment(
            run_id=1, sell_rules=None, confirm=True, account=account,
            factor_store=object(), load_bars=truncated,
            load_calendar=lambda *a: ["2026-09-01", "2026-09-02"],
            loader_factory=lambda source: (lambda *a: []),
            snapshot_reader=lambda *a: (None, None, "missing"),
            assets=object(), save_experiment=account.save_review_account_experiment,
            heavy_lock=lock, lock_path=tmp_path / "locks" / "experiment.lock")
    assert lock.acquire(blocking=False)
    lock.release()
    assert account.saved == 0

    def exploding_save(*args, **kwargs):
        raise OSError("disk full")

    # Freeze succeeds with one bar code, then saving fails; the lock still releases.
    with pytest.raises(OSError):
        run_account_experiment(
            run_id=1, sell_rules=None, confirm=True, account=account,
            factor_store=object(),
            load_bars=lambda codes, start, end: {"rows": {}, "truncated": False},
            load_calendar=lambda *a: ["2026-09-01", "2026-09-02"],
            loader_factory=lambda source: (lambda *a: []),
            snapshot_reader=lambda *a: (None, None, "missing"),
            assets=object(), save_experiment=exploding_save,
            heavy_lock=lock, lock_path=tmp_path / "locks" / "experiment.lock")
    assert lock.acquire(blocking=False)
    lock.release()


# ─── Shared selection / account analysis parity (CLI ↔ HTTP) ───────────────


def _seed_selection_fixture(tmp_path: Path):
    dragon = tmp_path / "dragon.db"
    assets = tmp_path / "assets.db"
    conn = sqlite3.connect(str(dragon))
    _ensure_schema(conn)
    rows = [
        ("2026-12-14", "600001", "甲", 1, 88.0, "completed", "completed",
         5.0, -2.0, None, None, None),
        ("2026-12-15", "600002", "乙", 2, 76.0, "completed", "completed",
         2.0, -5.0, 3.0, -5.0, 3.0),
        ("2026-12-15", "600003", "丙", 3, 65.0, "completed", "partial",
         None, None, 4.0, -6.0, 4.0),
        ("2026-12-16", "600004", "丁", 1, 82.0, "completed", "completed",
         4.0, -3.0, 4.0, -3.0, 4.0),
        ("2026-12-16", "600005", "戊", 2, 55.0, "pending", None,
         None, None, None, None, None),
    ]
    for (trade_date, code, name, rank, score, review_status, strict_status,
         strict_ret, strict_dd, loose_ret, loose_dd, hold) in rows:
        conn.execute(
            "INSERT INTO dragons_v2(trade_date, code, name, scan_id, rank, "
            "composite_score, board_count, concepts_json, report_text, "
            "is_true_dragon, version, review_status, buy_date, buy_price, "
            "max_return_5d, max_drawdown_5d, max_return_hold_days, source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (trade_date, code, name, f"v2_{trade_date.replace('-', '')}_5",
             rank, score, 1, "[]", "", 1, "0.8.5", review_status,
             trade_date, 10.0, loose_ret, loose_dd, hold, "v2"))
        if strict_status is not None:
            conn.execute(
                "INSERT INTO dragon_review_strict(trade_date, code, source, "
                "buy_date, buy_price, max_return_5d, max_drawdown_5d, "
                "max_return_hold_days, review_status, reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (trade_date, code, "v2", trade_date, 10.0, strict_ret,
                 strict_dd, hold, strict_status,
                 "partial_missing_bars" if strict_status == "partial" else None))
    conn.commit()
    conn.close()
    conn = sqlite3.connect(str(assets))
    conn.executescript(assets_db.BASE_SCHEMA)
    payload = {"rows": {"600001": []}}
    calendar_days = []
    import datetime as dt
    day = dt.date(2026, 11, 20)
    while day <= dt.date(2026, 12, 27):
        if day.weekday() < 5:
            calendar_days.append(day.isoformat())
        day += dt.timedelta(days=1)
    for offset in range(0, len(calendar_days), 2):
        chunk = calendar_days[offset: offset + 2]
        payload["rows"]["600001"] = [
            {"date": d, "open": 10, "high": 11, "low": 9, "close": 10}
            for d in chunk]
        conn.execute(
            "INSERT INTO prep_assets(trade_date, asset_type, payload_json) "
            "VALUES (?, 'stock_daily', ?)",
            (chunk[0], json.dumps(payload)))
    conn.commit()
    conn.close()
    return dragon, assets


def test_selection_cli_http_parity_with_shared_analysis(tmp_path):
    dragon, assets = _seed_selection_fixture(tmp_path)
    app = create_app(DashboardSettings(dist_dir=Path(tempfile.mkdtemp())))
    client = TestClient(app, base_url="http://localhost")
    try:
        with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
                patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets), \
                patch("dragon_quant.infra.storage.connection._connect",
                      side_effect=lambda *a, **k: sqlite3.connect(str(dragon))):
            http = client.get(
                "/api/dragons?source=v2&review_caliber=strict"
                "&date_from=2026-12-01&date_to=2026-12-31"
                "&include_analysis=1")
            assert http.status_code == 200, http.text
            body = http.json()
            cli = research.selection(
                date_from="20261201", date_to="20261231", caliber="strict")
            direct_http = client.get(
                "/api/research/selection?date_from=20261201&date_to=20261231"
                "&caliber=strict")
            assert direct_http.status_code == 200, direct_http.text
            assert direct_http.json() == cli
            assert body["analysis"] == cli["data"]
            assert body["analysis"]["analysis_version"] == "selection_analysis_v1"
            assert body["analysis"]["trends"]["week"]
            assert body["analysis"]["trends"]["month"]
            assert body["analysis"]["summary"]["total"] == 5
            assert body["analysis"]["available"] is True
            # status filter narrows detail rows but not the shared trend/analysis
            filtered = client.get(
                "/api/dragons?source=v2&review_caliber=strict"
                "&date_from=2026-12-01&date_to=2026-12-31"
                "&status=completed&include_analysis=1")
            assert filtered.status_code == 200, filtered.text
            filtered_body = filtered.json()
            assert filtered_body["analysis"] == cli["data"]
            assert len(filtered_body["data"]) <= len(body["data"])
            # default frozen response unchanged unless opt-in
            default = client.get(
                "/api/dragons?source=v2&date_from=2026-12-01&date_to=2026-12-31")
            assert "analysis" not in default.json()
            # bad params rejected cleanly
            bad = client.get("/api/research/selection?date_from=2026-12-01")
            assert bad.status_code == 400
    finally:
        app.dependency_overrides.clear()


class _FakeBenchmarkProvider:
    def __init__(self, bars, status: str = "ok"):
        self.bars = bars
        self.status = status
        self.calls = 0
        self.history_calls = []
        self.get_kline_calls = 0

    def get_kline(self, code, days=120, fq_type="normal"):
        self.get_kline_calls += 1
        raise AssertionError("历史基准读取不得退回仅取最近 N 根的 get_kline")

    def get_kline_history(self, code, *, days, fq_type="normal", end_date=None):
        from types import SimpleNamespace

        self.calls += 1
        self.history_calls.append({
            "code": code, "days": days, "fq_type": fq_type,
            "end_date": end_date,
        })

        class Bar:
            def __init__(self, ts, close):
                self.timestamp = ts
                self.close = close

        bars = [Bar(ts, close) for ts, close in self.bars]
        return SimpleNamespace(
            status=self.status,
            bars=bars if self.status == "ok" else [],
            error="mock history error" if self.status == "error" else None,
            requested_count=days,
            end_date=end_date,
        )


def _seed_account_two_runs(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    dragon = tmp_path / "dragon.db"
    assets = tmp_path / "assets.db"
    conn = sqlite3.connect(str(dragon))
    _ensure_schema(conn)
    conn.close()
    conn = sqlite3.connect(str(assets))
    conn.executescript(assets_db.BASE_SCHEMA)
    conn.commit()
    conn.close()
    from dragon_quant.review_account.storage import save_review_account_results

    def seed_run(run_id, strategy_ref, fees, ret):
        final_equity = 100000.0 + 1000.0 - fees
        ret_pct = (final_equity / 100000.0 - 1) * 100
        conn = sqlite3.connect(str(dragon))
        conn.execute(
            "INSERT INTO review_account_runs(id, source, strategy_name, "
            "strategy_params_json, date_from, date_to, initial_cash, "
            "final_equity, total_return, max_drawdown, trade_count, win_rate, "
            "run_meta_json, start_positions_json, "
            "start_equity, start_peak_equity) VALUES "
            "(?, 'v2', 'dragon_pullback_daily', '{}', '2026-09-01', "
            "'2026-09-04', 100000, ?, ?, -5.0, 2, 100.0, ?, '[]', "
            "100000, 100000)",
            (run_id, final_equity, ret_pct,
             json.dumps({"data_quality": "strict_5min",
                         "strategy_ref": strategy_ref}),))
        conn.commit()
        conn.close()
        with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
                patch("dragon_quant.infra.storage.connection._connect",
                      side_effect=lambda *a, **k: sqlite3.connect(str(dragon))), \
                patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets):
            save_review_account_results(
                run_id,
                snapshots=[
                    {"trade_date": "2026-09-01", "cash": 50000,
                     "market_value": 50000, "total_equity": 100000,
                     "daily_return": 0, "cumulative_return": 0, "drawdown": 0,
                     "position_code": "600001", "position_name": "A",
                     "position_qty": 1000, "position_cost": 10,
                     "position_market_price": 10,
                     "position_unrealized_return": 0, "positions": []},
                    {"trade_date": "2026-09-02", "cash": 40000,
                     "market_value": 60000, "total_equity": 100000,
                     "daily_return": 0, "cumulative_return": 0, "drawdown": 0,
                     "position_code": "600001", "position_name": "A",
                     "position_qty": 1000, "position_cost": 10,
                     "position_market_price": 10,
                     "position_unrealized_return": 0, "positions": []},
                    {"trade_date": "2026-09-04", "cash": final_equity,
                     "market_value": 0, "total_equity": final_equity,
                     "daily_return": ret_pct, "cumulative_return": ret_pct,
                     "drawdown": -5.0, "position_code": "", "position_name": "",
                     "position_qty": 0, "position_cost": None,
                     "position_market_price": None,
                     "position_unrealized_return": None, "positions": []},
                ],
                trades=[
                    {"trade_date": "2026-09-01", "code": "600001", "name": "A",
                     "side": "BUY", "price": 10, "qty": 1000, "amount": 10000,
                     "fee": fees / 2, "realized_pnl": 0, "cash_after": 89995,
                     "position_after": 1000, "reason_code": "buy_open_ma5_pullback",
                     "reason_text": "", "signal": {}},
                    {"trade_date": "2026-09-04", "code": "600001", "name": "A",
                     "side": "SELL", "price": 11, "qty": 1000, "amount": 11000,
                     "fee": fees / 2, "realized_pnl": 1000 - fees,
                     "cash_after": final_equity,
                     "position_after": 0, "reason_code": "hard_stop_loss",
                     "reason_text": "", "signal": {}},
                ],
                positions=[
                    {"code": "600001", "name": "A", "entry_date": "2026-09-01",
                     "entry_price": 10, "qty": 1000,
                     "entry_reason_code": "buy_open_ma5_pullback",
                     "entry_signal": {}, "exit_date": "2026-09-04",
                     "exit_price": 11, "exit_reason_code": "hard_stop_loss",
                     "exit_signal": {}, "realized_return": ret_pct, "hold_days": 3,
                     "status": "closed", "post_exit_max_return": None,
                     "post_exit_max_drawdown": None, "post_exit_window_days": None,
                     "initial_cost": 10000, "realized_pnl": 1000 - fees,
                     "period_pnl": 1000 - fees,
                     "period_start_value": 100000, "inherited": False},
                ],
                events=[],
            )

    ref_a = {"schema_version": 1, "strategy_id": "builtin:bs_optimized",
             "snapshot_id": "snap-a", "params_hash": "pa",
             "toolkit_version": "1.0", "sdk_version": 1, "params": {}}
    ref_b = {**ref_a, "snapshot_id": "snap-b", "params_hash": "pb"}
    seed_run(1, ref_a, 20.0, 5.0)
    seed_run(2, ref_b, 30.0, 3.0)
    return dragon, assets


@pytest.mark.parametrize("run_meta, expected_warning", [
    ({"data_quality": "strict_5min", "fallback_days": 0, "total_days": 3}, None),
    ({"data_quality": "ok"}, None),
    ({}, None),
    ({"data_quality": "mixed", "fallback_days": 1, "total_days": 3},
     "1 个交易日使用日 K 兜底撮合（占统计天数 33.3%），回测收益可能受影响"),
    ({"data_quality": "mixed"}, "部分交易日使用日 K 兜底撮合，回测收益可能受影响"),
    ({"data_quality": "mixed", "fallback_days": 1, "total_days": 0},
     "1 个交易日使用日 K 兜底撮合，回测收益可能受影响"),
    ({"data_quality": "daily_fallback", "fallback_days": 3, "total_days": 3},
     "行情采用日 K 兜底撮合（3 个交易日），回测收益为近似结果"),
    ({"data_quality": "unknown"}, "run_meta.data_quality=unknown；收益口径可能降级"),
])
def test_account_run_quality_warning_parity(tmp_path, run_meta, expected_warning):
    dragon, assets = _seed_account_two_runs(tmp_path)
    conn = sqlite3.connect(str(dragon))
    conn.execute("UPDATE review_account_runs SET run_meta_json = ? WHERE id = 1",
                 (json.dumps(run_meta),))
    conn.commit()
    conn.close()

    app = create_app(DashboardSettings(dist_dir=tmp_path))
    with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
            patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets), \
            TestClient(app, base_url="http://localhost") as client:
        summary = research.account(run_id=1, view="summary")
        analysis = research.account(run_id=1, view="analysis")
        response = client.get("/api/research/account-analysis?run_id=1")
        assert response.status_code == 200
        assert response.json() == analysis

    expected_warnings = [expected_warning] if expected_warning else []
    expected_quality = "degraded" if expected_warning else "ok"
    assert summary["warnings"] == expected_warnings
    assert analysis["warnings"] == analysis["data"]["warnings"] == expected_warnings
    assert summary["meta"]["data_quality"] == expected_quality
    assert analysis["meta"]["data_quality"] == expected_quality
    assert analysis["data"]["meta"]["data_quality"] == expected_quality
    assert analysis["data"]["meta"]["run_data_quality"] == run_meta.get("data_quality")


def test_account_analysis_cli_http_parity_and_tdx_explicit(tmp_path):
    dragon, assets = _seed_account_two_runs(tmp_path)
    app = create_app(DashboardSettings(dist_dir=Path(tempfile.mkdtemp())))
    client = TestClient(app, base_url="http://localhost")
    fake_provider = _FakeBenchmarkProvider([
        # Shanghai midnight for 2026-09-01 / 2026-09-04 (UTC+8)
        (1788192000000, 3000.0),
        (1788451200000, 3030.0),
    ])
    app.dependency_overrides[deps.benchmark_provider_factory] = (
        lambda: (lambda: fake_provider))
    try:
        with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
                patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets), \
                patch("dragon_quant.infra.storage.connection._connect",
                      side_effect=lambda *a, **k: sqlite3.connect(str(dragon))):
            http = client.get(
                "/api/research/account-analysis?run_id=1&compare_run_id=2"
                "&benchmark_source=local")
            assert http.status_code == 200, http.text
            body = http.json()
            direct = research.account(
                run_id=1, view="analysis", compare_run_id=2,
                benchmark_source="local")
            assert body == direct
            data = body["data"]
            assert data["analysis_version"] == "account_analysis_v1"
            assert data["available"] is True
            assert data["summary"]["closed_count"] == 1
            assert len(data["monthlyReturns"]) == 1
            assert data["drawdownEpisode"]["amountPct"] == -5.0
            # local default never constructs provider and reports unavailable
            assert fake_provider.calls == 0
            assert data["benchmark"]["source"] == "local"
            assert data["benchmark"]["available"] is False
            assert data["benchmark"]["reason"] == "local_index_source_unavailable"
            assert data["benchmark"]["comparison"]["diffPctPoints"] is None
            assert data["comparison"]["comparable"] is True
            assert data["comparison"]["differences"][0]["difference"] is not None
            assert any("参数键值一致" in line
                       for line in data["comparison"]["warnings"])
            assert any("冻结策略身份/版本不同" in line
                       for line in data["comparison"]["warnings"])
            assert data["groups"]["buy"][0]["key"] == "buy_open_ma5_pullback"
            assert data["groupDrilldowns"]["buy:buy_open_ma5_pullback"][
                "match"]["ambiguous"] is False
            assert data["contribution"]["ranking"]

            # explicit TDX shows actual-close diff, missing middle day not faked
            tdx = client.get(
                "/api/research/account-analysis?run_id=1&benchmark_source=tdx")
            assert tdx.status_code == 200, tdx.text
            tdx_data = tdx.json()["data"]
            assert fake_provider.calls == 1
            assert fake_provider.get_kline_calls == 0
            assert fake_provider.history_calls[-1]["end_date"] == "2026-09-04"
            assert fake_provider.history_calls[-1]["days"] >= 60
            assert tdx_data["benchmark"]["source"] == "tdx"
            assert tdx_data["benchmark"]["available"] is True
            coverage = tdx_data["benchmark"]["coverage"]
            assert coverage["actual_dates"] == 2
            assert coverage["end_date"] == "2026-09-04"
            assert coverage["provider_status"] == "ok"
            assert "2026-09-02" in coverage["missing_dates"]
            assert coverage["forward_filled"] is False
            assert tdx_data["benchmark"]["comparison"]["forwardFillSuspected"] is True
            assert tdx_data["benchmark"]["comparison"]["diffPctPoints"] is not None
            # missing first/last actual close => no diff
            fake_provider.bars = fake_provider.bars[1:]
            missing_first = client.get(
                "/api/research/account-analysis?run_id=1&benchmark_source=tdx")
            mf = missing_first.json()["data"]["benchmark"]
            assert mf["available"] is False
            assert mf["reason"] == "missing_first"
            assert mf["points"] and all(p["trade_date"] != "2026-09-01"
                                         for p in mf["points"])
            assert mf["comparison"]["available"] is False
            assert mf["comparison"]["reason"] == "missing_first"
            assert mf["comparison"]["diffPctPoints"] is None
            fake_provider.bars = [(1788192000000, 3000.0),
                                  (1788451200000, 0.0)]
            invalid_last = client.get(
                "/api/research/account-analysis?run_id=1&benchmark_source=tdx")
            il = invalid_last.json()["data"]["benchmark"]
            assert il["available"] is False
            assert il["reason"] == "missing_last"
            assert il["coverage"]["invalid_close_count"] == 1
            assert il["comparison"]["diffPctPoints"] is None
            fake_provider.status = "error"
            status_error = client.get(
                "/api/research/account-analysis?run_id=1&benchmark_source=tdx")
            se = status_error.json()["data"]["benchmark"]
            assert se["available"] is False
            assert se["reason"] == "provider_error"
            assert "status=error" in (se["detail"] or "")
            fake_provider.status = "empty"
            status_empty = client.get(
                "/api/research/account-analysis?run_id=1&benchmark_source=tdx")
            sem = status_empty.json()["data"]["benchmark"]
            assert sem["reason"] == "missing_benchmark_data"
            assert sem["coverage"]["provider_status"] == "empty"

            # include_raw=false omits large arrays (and index-based drilldowns)
            compact = client.get(
                "/api/research/account-analysis?run_id=1&include_raw=false")
            compact_data = compact.json()["data"]
            assert "snapshots" not in compact_data
            assert "positions" not in compact_data
            assert "groupDrilldowns" not in compact_data
            assert "ledger_rows" not in (compact_data["summary"] or {})
            assert compact.json()["meta"]["include_raw"] is False
            assert compact_data["monthlyReturns"]
            assert compact_data["data_version"].startswith("sha256:")
            plain_local = client.get(
                "/api/research/account-analysis?run_id=1&benchmark_source=local"
            ).json()["data"]
            assert compact_data["data_version"] == plain_local["data_version"]
            # validation / missing run / compare missing / self compare
            assert client.get(
                "/api/research/account-analysis?run_id=abc").status_code == 400
            assert client.get(
                "/api/research/account-analysis?run_id=1&benchmark_source=x"
            ).status_code == 400
            assert client.get(
                "/api/research/account-analysis?run_id=1&compare_run_id=1"
            ).status_code == 400
            with pytest.raises(InvalidRequest):
                research.account(run_id=1, view="analysis", compare_run_id=1)
            missing = client.get(
                "/api/research/account-analysis?run_id=999&compare_run_id=1")
            assert missing.status_code == 200
            missing_body = missing.json()
            assert missing_body["data"]["available"] is False
            assert missing_body["meta"]["empty_reason"] == "run_not_found"
    finally:
        app.dependency_overrides.clear()


def test_account_analysis_missing_db_old_schema_and_truncation(tmp_path):
    # missing DB degrades without creating files
    dragon = tmp_path / "nested" / "dragon.db"
    assets = tmp_path / "nested" / "assets.db"
    with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
            patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets):
        payload = research.account(run_id=1, view="analysis")
        assert payload["ok"] is True
        assert payload["meta"]["empty_reason"] == "database_missing"
        assert payload["data"]["available"] is False
        assert not dragon.exists() and not assets.exists()
    # old schema maps to schema_mismatch
    old = tmp_path / "old.db"
    conn = sqlite3.connect(str(old))
    conn.execute("CREATE TABLE review_account_runs (id INTEGER, source TEXT)")
    conn.commit()
    conn.close()
    with patch("dragon_quant.infra.storage.paths.DB_PATH", old):
        payload = research.account(run_id=1, view="analysis")
        assert payload["meta"]["empty_reason"] in (
            "schema_mismatch", "table_missing")
    # truncation degrades and suppresses precise ranking
    dragon, assets = _seed_account_two_runs(tmp_path / "trunc")
    from dragon_quant.research import account as account_use_case
    with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
            patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets):
        payload = account_use_case.account_analysis(1, max_rows=1)
        assert payload["meta"]["truncated"] is True
        assert payload["meta"]["data_quality"] == "degraded"
        assert payload["data"]["contribution"]["highlights"]["precision"] == "unavailable"
        assert payload["data"]["contribution"]["ranking"] == []
        assert payload["data"]["coverage"]["ledger_truncated"] is True


def test_real_cli_subprocess_json_matches_testclient_for_selection_and_analysis(tmp_path):
    import os
    import subprocess
    import sys

    def run_cli(data_dir: Path, args: list[str]) -> dict:
        env = {
            **os.environ,
            "DQ_DATA_DIR": str(data_dir),
            "HOME": str(data_dir / "home"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        }
        proc = subprocess.run(
            [sys.executable, "-m", "dragon_quant", *args],
            cwd=str(Path(__file__).resolve().parents[2]), env=env,
            text=True, capture_output=True, timeout=60)
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    # selection
    sel_dir = tmp_path / "selection"
    sel_dir.mkdir()
    dragon, assets = _seed_selection_fixture(sel_dir)
    cli_selection = run_cli(sel_dir, [
        "research", "selection", "--from", "2026-12-01", "--to", "2026-12-31",
        "--caliber", "strict", "--json"])
    app = create_app(DashboardSettings(dist_dir=Path(tempfile.mkdtemp())))
    client = TestClient(app, base_url="http://localhost")
    try:
        with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
                patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets), \
                patch("dragon_quant.infra.storage.connection._connect",
                      side_effect=lambda *a, **k: sqlite3.connect(str(dragon))):
            http_selection = client.get(
                "/api/research/selection?date_from=2026-12-01"
                "&date_to=2026-12-31&caliber=strict")
            assert http_selection.status_code == 200
            assert http_selection.json() == cli_selection
    finally:
        app.dependency_overrides.clear()

    # account analysis local (same input via real CLI and TestClient)
    acc_dir = tmp_path / "account"
    acc_dir.mkdir()
    dragon, assets = _seed_account_two_runs(acc_dir)
    cli_account = run_cli(acc_dir, [
        "research", "account", "--run-id", "1", "--view", "analysis",
        "--compare-run-id", "2", "--benchmark-source", "local", "--json"])
    app = create_app(DashboardSettings(dist_dir=Path(tempfile.mkdtemp())))
    client = TestClient(app, base_url="http://localhost")
    try:
        with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
                patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets), \
                patch("dragon_quant.infra.storage.connection._connect",
                      side_effect=lambda *a, **k: sqlite3.connect(str(dragon))):
            http_account = client.get(
                "/api/research/account-analysis?run_id=1&compare_run_id=2"
                "&benchmark_source=local")
            assert http_account.status_code == 200
            assert http_account.json() == cli_account
            assert cli_account["data"]["analysis_version"] == "account_analysis_v1"
            assert cli_account["data"]["benchmark"]["source"] == "local"
            assert cli_account["data"]["benchmark"]["available"] is False
    finally:
        app.dependency_overrides.clear()


def test_tdx_history_uses_end_date_span_status_and_positive_closes():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from dragon_quant.research.account_analysis import (
        compute_benchmark_comparison,
        load_benchmark_points,
    )

    tz = timezone(timedelta(hours=8))

    def stamp(day: str) -> int:
        return int(datetime.strptime(day, "%Y-%m-%d").replace(
            tzinfo=tz).timestamp() * 1000)

    dates = ["2020-01-02", "2020-03-02", "2020-06-30"]
    snapshots = [
        {"trade_date": day, "total_equity": 100.0 + index * 5}
        for index, day in enumerate(dates)
    ]
    snapshots[-1]["total_equity"] = 110.0

    class HistoryProvider:
        def __init__(self, bars, status="ok"):
            self.bars = bars
            self.status = status
            self.calls = []
            self.get_kline_calls = 0

        def get_kline(self, *args, **kwargs):
            self.get_kline_calls += 1
            raise AssertionError("historical benchmark must not use get_kline")

        def get_kline_history(self, code, *, days, fq_type="normal",
                              end_date=None):
            self.calls.append({
                "code": code, "days": days, "fq_type": fq_type,
                "end_date": end_date,
            })
            return SimpleNamespace(
                status=self.status,
                bars=[SimpleNamespace(timestamp=ts, close=close)
                      for ts, close in self.bars],
                error="mock history failure" if self.status == "error" else None,
                requested_count=days, end_date=end_date,
            )

    bars = [(stamp(dates[0]), 3000.0), (stamp(dates[1]), 3030.0),
            (stamp(dates[2]), 3090.0)]
    provider = HistoryProvider(bars)
    meta = load_benchmark_points(
        source="tdx", snapshots=snapshots, start_equity=100.0,
        provider_factory=lambda: provider)
    assert provider.get_kline_calls == 0
    assert provider.calls == [{
        "code": "SH000001", "days": provider.calls[0]["days"],
        "fq_type": "normal", "end_date": "2020-06-30",
    }]
    # 2020-01-02 -> 2020-06-30 real span is 180 calendar days; +30 buffer.
    assert provider.calls[0]["days"] >= 210
    assert meta["available"] is True
    assert meta["reason"] is None
    assert meta["coverage"]["end_date"] == "2020-06-30"
    assert meta["coverage"]["snapshot_span_days"] == 180
    assert [p["trade_date"] for p in meta["points"]] == dates
    assert [p["close"] for p in meta["points"]] == [3000.0, 3030.0, 3090.0]

    missing_last = HistoryProvider(bars[:2])
    meta_missing = load_benchmark_points(
        source="tdx", snapshots=snapshots, start_equity=100.0,
        provider_factory=lambda: missing_last)
    assert meta_missing["available"] is False
    assert meta_missing["reason"] == "missing_last"
    assert [p["trade_date"] for p in meta_missing["points"]] == dates[:2]
    comparison = compute_benchmark_comparison(
        snapshots, meta_missing["points"])
    assert comparison["available"] is False
    assert comparison["reason"] == "missing_last"
    assert comparison["diffPctPoints"] is None

    invalid_close = HistoryProvider([bars[0], bars[1], (stamp(dates[2]), 0.0)])
    meta_invalid = load_benchmark_points(
        source="tdx", snapshots=snapshots, start_equity=100.0,
        provider_factory=lambda: invalid_close)
    assert meta_invalid["available"] is False
    assert meta_invalid["reason"] == "missing_last"
    assert meta_invalid["coverage"]["invalid_close_count"] == 1
    assert all(p["close"] > 0 for p in meta_invalid["points"])

    error_provider = HistoryProvider([], status="error")
    meta_error = load_benchmark_points(
        source="tdx", snapshots=snapshots, start_equity=100.0,
        provider_factory=lambda: error_provider)
    assert meta_error["reason"] == "provider_error"
    assert "status=error" in meta_error["detail"]
    assert meta_error["points"] == []

    empty_provider = HistoryProvider([], status="empty")
    meta_empty = load_benchmark_points(
        source="tdx", snapshots=snapshots, start_equity=100.0,
        provider_factory=lambda: empty_provider)
    assert meta_empty["reason"] == "missing_benchmark_data"
    assert meta_empty["coverage"]["provider_status"] == "empty"

    class LegacyOnlyProvider:
        def get_kline(self, *args, **kwargs):
            raise AssertionError("must not fallback to recent-only get_kline")

    legacy = load_benchmark_points(
        source="tdx", snapshots=snapshots, start_equity=100.0,
        provider_factory=lambda: LegacyOnlyProvider())
    assert legacy["reason"] == "provider_error"
    assert "get_kline_history" in legacy["detail"]


def test_account_units_contract_and_machine_readable_differences(tmp_path):
    dragon, assets = _seed_account_two_runs(tmp_path / "units")
    with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
            patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets):
        payload = research.account(
            run_id=1, view="analysis", compare_run_id=2)
    data = payload["data"]
    units = data["units"]
    assert "0.01 = 1" not in " ".join(units.values())
    assert "percent" in units["summary.total_return"]
    assert "1.0 = 1%" in units["summary.total_return"]
    assert "percent" in units["summary.max_drawdown"]
    assert "annualized_ratio" in units["summary.sharpe"]
    assert "percentage_point" in units[
        "benchmark.comparison.diffPctPoints"]
    assert "1.0 = 1 个百分点" in units[
        "benchmark.comparison.diffPctPoints"]
    for path in (
        "summary.total_return",
        "monthlyReturns[].returnPct",
        "drawdownEpisode.amountPct",
        "positions[].realized_return",
        "trades[].fee",
        "contribution.ranking[].periodPnl",
    ):
        assert path in units
    for dimension in ("buy", "sell", "hold", "stock"):
        assert "percent" in units[f"groups.{dimension}[].avgReturnPct"]
        assert "currency_cny" in units[f"groups.{dimension}[].netPnlAmount"]
        assert "percent" in units[f"groups.{dimension}[].winRatePct"]
    comparison = data["comparison"]
    assert comparison["comparable"] is True
    assert len(comparison["differences"]) == 4
    by_field = {item["field"]: item for item in comparison["differences"]}
    for item in comparison["differences"]:
        assert item["currentValue"] is not None
        assert item["otherValue"] is not None
        assert isinstance(item["differenceValue"], (int, float))
        assert abs(item["differenceValue"] - (
            item["currentValue"] - item["otherValue"])) < 1e-9
        assert item["valueUnit"] and item["differenceUnit"]
        assert isinstance(item["difference"], str)
    assert by_field["累计收益"]["valueUnit"] == "percent"
    assert by_field["累计收益"]["differenceUnit"] == "percentage_point"
    assert "个百分点" in by_field["累计收益"]["difference"]
    assert by_field["费用"]["differenceUnit"] == "currency_cny"
    assert by_field["年化夏普"]["differenceUnit"] == "ratio"
    assert data["data_version"].startswith("sha256:")
    assert data["meta"]["data_version"] == data["data_version"]


def test_compare_gate_truncated_and_corrupt_ledgers_and_quality_meta(tmp_path):
    from dragon_quant.research import account as account_use_case

    dragon, assets = _seed_account_two_runs(tmp_path / "trunc_compare")
    with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon), \
            patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets):
        payload = account_use_case.account_analysis(
            1, compare_run_id=2, max_rows=1)
    data = payload["data"]
    assert data["meta"]["data_quality"] == "degraded"
    assert data["meta"]["ledger_truncated"] is True
    assert data["meta"]["compare_ledger_truncated"] is True
    assert data["meta"]["compare_incomplete"] is True
    comparison = data["comparison"]
    assert comparison["comparable"] is False
    assert any("截断或关键字段损坏" in reason
               for reason in comparison["reasons"])
    assert comparison["current"]["incomplete"] is True
    assert comparison["other"]["incomplete"] is True
    for item in comparison["differences"]:
        assert item["differenceValue"] is None
        assert item["difference"] is None
        assert "currentValue" in item and "otherValue" in item
        assert item["valueUnit"] and item["differenceUnit"]
    assert payload["meta"]["data_quality"] == "degraded"
    assert payload["meta"]["ledger_truncated"] is True

    dragon2, assets2 = _seed_account_two_runs(tmp_path / "corrupt_compare")
    conn = sqlite3.connect(str(dragon2))
    conn.execute(
        "UPDATE review_account_runs SET start_positions_json = '{bad' "
        "WHERE id = 2")
    conn.commit()
    conn.close()
    with patch("dragon_quant.infra.storage.paths.DB_PATH", dragon2), \
            patch("dragon_quant.infra.assets.db.ASSETS_DB_PATH", assets2):
        payload2 = research.account(
            run_id=1, view="analysis", compare_run_id=2)
    data2 = payload2["data"]
    assert data2["comparison"]["comparable"] is False
    assert any("对比批次账本被截断或关键字段损坏" in reason
               for reason in data2["comparison"]["reasons"])
    assert data2["comparison"]["other"]["incomplete"] is True
    assert all(item["differenceValue"] is None
               for item in data2["comparison"]["differences"])
    assert data2["meta"]["compare_corrupt_json_rows"] >= 1
    assert data2["meta"]["data_quality"] == "degraded"
    assert payload2["meta"]["data_quality"] == "degraded"
