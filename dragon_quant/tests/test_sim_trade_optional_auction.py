"""sim-trade 策略声明 ``auction_optional`` 的可选竞价采集与门禁分离测试。

全部用例使用临时根（paths.DATA_DIR / assets.db 隔离），不访问真实数据库/网络。
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.assets import db as assets_db
from dragon_quant.infra.storage import connection as storage_connection
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.review_account.live_trade import live_engine as le
from dragon_quant.review_account.models import StrategyConfig
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.sim_trade import monitor
from dragon_quant.sim_trade import observability
from dragon_quant.sim_trade import storage as sim_storage
from dragon_quant.tests.test_auction_service import ITEMS, _quote, _services
from dragon_quant.tests.test_sim_trade_live import (
    FakeBroker, FakeLiveData, _StepClock, _cfg_overrides, _seed_prep,
)

SH = timezone(timedelta(hours=8))
DAY = "2026-09-07"
PREV = "2026-09-04"


@contextmanager
def _temp_storage(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    previous_isolated = os.environ.get("DQ_TEST_ISOLATED_DATA_DIR")
    os.environ["DQ_TEST_ISOLATED_DATA_DIR"] = str(data_dir)
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(storage_paths, "DATA_DIR", data_dir))
            stack.enter_context(patch.object(storage_paths, "DB_PATH",
                                             data_dir / "dragon.db"))
            stack.enter_context(patch.object(storage_connection, "DB_PATH",
                                             data_dir / "dragon.db"))
            stack.enter_context(patch.object(storage_paths, "ASSETS_DB_PATH",
                                             data_dir / "assets.db"))
            stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                             data_dir / "assets.db"))
            from dragon_quant.tests.support import patch_storage_dbs

            stack.enter_context(patch_storage_dbs(
                data_dir / "dragon.db", data_dir / "assets.db"))
            yield stack, data_dir
    finally:
        if previous_isolated is None:
            os.environ.pop("DQ_TEST_ISOLATED_DATA_DIR", None)
        else:
            os.environ["DQ_TEST_ISOLATED_DATA_DIR"] = previous_isolated


def _make_optional_workspace(tmp_path):
    from dragon_quant.workspace import main as ws_main

    root = tmp_path / "ws"
    ws_main.init_workspace(str(root))
    desc_path = root / "strategies" / "example_momentum" / "strategy.json"
    payload = json.loads(desc_path.read_text(encoding="utf-8"))
    payload["data_requirements"] = ["1d", "5m", "auction_optional"]
    desc_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    selection = ws_main.resolve_selection(str(root), "user:example_momentum")
    return selection


@contextmanager
def _fake_auction_collect(*, fail_fetch: bool = False):
    from dragon_quant.infra.provider import data
    from dragon_quant.review_account.auction import collect as c

    def fetch(codes, services):
        if fail_fetch:
            raise RuntimeError("fake auction offline")
        return {code: _quote(code) for code in codes}, {}

    with ExitStack() as stack:
        stack.enter_context(patch.object(c, "_today", return_value=DAY))
        stack.enter_context(patch.object(c, "_trade_calendar",
                                         return_value=[PREV, DAY]))
        stack.enter_context(patch(
            "dragon_quant.review_account.market.collect_candidates_ex",
            return_value=(
                [{"code": "600001", "name": "600001"}],
                {"pool_source": "prep", "prep_snapshot_date": PREV,
                 "review_decision": True})))
        stack.enter_context(patch.object(c, "_fetch_auction_quotes",
                                         side_effect=fetch))
        stack.enter_context(patch.object(
            data, "get_auction", side_effect=lambda code, **kw: ITEMS))
        yield stack


def _class_outcome(payload, *, batch=None, exit_code=0):
    class _Outcome:
        pass
    outcome = _Outcome()
    outcome.payload = payload
    outcome.exit_code = exit_code
    outcome.mode = "collect"
    outcome.warnings = []
    if batch is not None:
        outcome.batch = batch
    return outcome


def test_frozen_descriptor_optional_collects_via_sim_trade_prep(tmp_path):
    """真正从冻结 descriptor 经 sim-trade 后台前置到 fake auction 采集并核验。"""
    from dragon_quant.workspace import main as ws_main

    selection = _make_optional_workspace(tmp_path)
    frozen_ref = ws_main.freeze_strategy(selection)
    assert frozen_ref.get("snapshot_id")

    with _temp_storage(tmp_path) as (_stack, _data_dir):
        _seed_prep()
        clock = _StepClock([
            f"{DAY}T09:25:30+08:00", f"{DAY}T09:26:30+08:00",
        ])
        prep_done = threading.Event()

        def prep_wrapper(*args, **kwargs):
            try:
                return le.prepare_live_inputs(*args, **kwargs)
            finally:
                prep_done.set()

        def sleep_fn(_seconds):
            assert prep_done.wait(timeout=5.0), "optional prep worker did not finish"
            clock.advance_to_next()

        broker = FakeBroker(mode="fill", cash=100000.0)
        data = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
        with _fake_auction_collect():
            payload = sim_main.run_sim_trade(
                once=False, dry_run=False, poll_seconds=5,
                strategy_params={}, services=_services(), selection=selection,
                cli_overrides=_cfg_overrides(), env={}, as_json=True,
                out=[].append, sleep=sleep_fn, clock_obj=clock,
                max_iterations=2, data=data, prep_fn=prep_wrapper,
                broker_factory=lambda: broker)

        runs = assets_db.list_auction_runs(DAY, source="v2", readonly=True)
        assert runs and runs[0]["status"] == "success"
        snapshots = assets_db.list_auction_snapshots(DAY, source="v2")
        assert any(row.get("code") == "600001" for row in snapshots)
        prep = payload.get("prep") or {}
        assert prep.get("auction_mode") == "optional"
        assert prep.get("auction_optional") is True
        assert prep.get("auction_required") is False
        assert prep.get("auction_collection_status") == "verified"
        assert prep.get("auction_ok") is True
        assert prep.get("buy_allowed") is True
        assert prep.get("auction_ranking_enabled") is False
        assert prep.get("auction_veto_enabled") is False
        assert prep.get("factor_ranking_enabled") is False
        assert prep.get("batch_id")
        # 持久化记录含可选声明核验结果，重启可按同一身份安全复用
        from dragon_quant.infra.storage import connection as db_conn

        conn = db_conn._connect()
        try:
            rows = conn.execute(
                "SELECT identity, ok, buy_allowed, result_json FROM "
                "sim_trade_day_prep WHERE account_id='acct-test' AND trade_date=?",
                (DAY,)).fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0][1] == 1 and rows[0][2] == 1
        saved = json.loads(rows[0][3])
        assert saved.get("auction_optional") is True
        assert saved.get("auction_collection_status") == "verified"


def test_old_skipped_day_prep_and_failed_record_not_reused(tmp_path):
    from dragon_quant.workspace import main as ws_main

    selection = _make_optional_workspace(tmp_path)
    ws_main.freeze_strategy(selection)
    with _temp_storage(tmp_path):
        session = SimpleNamespace(
            account_id="acct-test", strategy_params={}, selection=selection,
            prep_identity="", strategy_data_requirements=["auction_optional"],
            cfg=StrategyConfig(source="v2"), dry_run=False, trade_day=DAY,
            prep=None, last_prep=None, prep_persisted=False, prep_job=None,
            prep_attempts=0, degraded=[], lifecycle=None,
            observer=observability.NullObserver())
        identity = sim_main._prep_identity(session)
        # 同 identity 下的旧 skipped 成功记录（缺可选采集核验）不可复用
        sim_storage.save_day_prep("acct-test", DAY, identity, {
            "ok": True, "buy_allowed": True, "auction_required": False,
            "factor_required": False, "auction_skipped": True,
            "factor_skipped": True, "auction_ok": True, "factor_ok": True,
            "auction_collection_status": "disabled",
        })
        sim_main._load_persisted_prep(session, DAY)
        assert session.prep is None
        assert any("prep_persisted_evidence_invalidated" in d
                   for d in session.degraded)

        # 旧算法 identity（无 data_requirements / prep_contract）不命中
        import hashlib
        old_payload = {
            "account_id": "acct-test", "strategy_params": {},
            "selection": None,
        }
        old_identity = hashlib.sha256(
            json.dumps(old_payload, ensure_ascii=False, sort_keys=True,
                       default=str).encode()).hexdigest()[:20]
        assert old_identity != identity
        sim_storage.save_day_prep("acct-test", DAY, old_identity, {
            "ok": True, "buy_allowed": True, "auction_required": False,
            "factor_required": False, "auction_skipped": True,
            "auction_ok": True, "factor_ok": True,
        })
        session2 = SimpleNamespace(
            **{**session.__dict__, "prep_identity": "",
               "prep_persisted": False, "degraded": []})
        sim_main._load_persisted_prep(session2, DAY)
        assert session2.prep is None


def test_optional_failure_degrades_does_not_block_and_retry_is_bounded(
        tmp_path, monkeypatch):
    from dragon_quant.workspace import main as ws_main

    selection = _make_optional_workspace(tmp_path)
    ws_main.freeze_strategy(selection)
    cfg = StrategyConfig(source="v2")
    with _temp_storage(tmp_path):
        # 1) 直接验证失败/部分/忙/缺失降级均不阻断买入、不伪报成功
        class Outcome:
            payload = {"ok": False, "pool_empty": False,
                       "candidate_codes": ["600001"],
                       "failed": [{"code": "600001", "stage": "auction",
                                   "error": "boom"}]}
            exit_code = 0
            mode = "collect"
            warnings = []
            batch = {"batch_id": "b-partial", "request_key": "r-partial",
                     "status": "partial", "complete": False, "mode": "collect"}

        monkeypatch.setattr(le, "run_auction", lambda **kw: Outcome())
        monkeypatch.setattr(
            le, "verify_auction_evidence",
            lambda *a, **k: {"ok": False, "complete": False,
                             "reason": "auction_batch_status_partial"})
        res = le.prepare_live_inputs(
            DAY, cfg=cfg, data_requirements=["1d", "5m", "auction_optional"])
        assert res["auction_mode"] == "optional"
        assert res["auction_required"] is False
        assert res["auction_ok"] is False
        assert res["auction_collection_status"] == "partial"
        assert res["ok"] is False and res["buy_allowed"] is True
        assert res["auction_failed_codes"] == ["600001"]
        assert any("auction_optional_degraded" in d for d in res["degraded"])
        assert not any("阻止" in d for d in res["degraded"])

        monkeypatch.setattr(
            le, "verify_auction_evidence",
            lambda *a, **k: {"ok": False, "reason": "auction_lock_busy"})
        busy = le.prepare_live_inputs(
            DAY, cfg=cfg, data_requirements=["auction_optional"])
        assert busy["auction_collection_status"] == "busy"
        assert busy["buy_allowed"] is True and busy["ok"] is False

        monkeypatch.setattr(
            le, "run_auction",
            lambda **kw: (_ for _ in ()).throw(RuntimeError("collect down")))
        failed = le.prepare_live_inputs(
            DAY, cfg=cfg, data_requirements=["auction_optional"])
        assert failed["auction_collection_status"] == "failed"
        assert failed["buy_allowed"] is True and failed["ok"] is False
        assert any("auction_optional_failed" in d for d in failed["degraded"])

        # 2) sim-trade 后台前置失败：同一会话有限重试（最多 3 次），不持久冒充成功
        calls = []
        saved = []

        def failing_prep(_day, **kwargs):
            calls.append(kwargs)
            return {
                "ok": False, "buy_allowed": True, "auction_ok": False,
                "factor_ok": True, "auction_required": False,
                "factor_required": False, "auction_mode": "optional",
                "auction_optional": True,
                "auction_collection_status": "failed",
                "auction_collection_reason": "fake_failed",
                "degraded": ["auction_optional_failed: fake"],
            }

        monkeypatch.setattr(sim_storage, "save_day_prep",
                            lambda *a, **k: saved.append(a))
        session = SimpleNamespace(
            account_id="acct-test", strategy_params={}, selection=selection,
            prep_identity="", strategy_data_requirements=["auction_optional"],
            cfg=cfg, dry_run=False, trade_day=DAY, prep=None, last_prep=None,
            prep_persisted=True, prep_job=None, prep_attempts=0,
            degraded=[], lifecycle=None, services=None,
            prep_fn=failing_prep, observer=observability.NullObserver())
        now = datetime.fromisoformat(f"{DAY}T09:26:30+08:00")
        for _ in range(5):
            sim_main._maybe_prep(session, now)
            sim_main._poll_prep_job(session, wait_timeout=2.0)
            sim_main._close_prep_job(session)
        assert len(calls) == 3
        status = sim_main._prep_status(session)
        assert status["buy_allowed"] is True and status["ok"] is False
        assert status["auction_collection_status"] == "failed"
        assert saved and all(
            isinstance(args[3], dict) and args[3].get("ok") is False
            for args in saved)
        assert session.prep is None


def test_optional_auction_invalidated_reuses_and_revalidates(tmp_path):
    from dragon_quant.workspace import main as ws_main

    selection = _make_optional_workspace(tmp_path)
    ws_main.freeze_strategy(selection)
    cfg = StrategyConfig(source="v2")
    with _temp_storage(tmp_path):
        _seed_prep()
        with _fake_auction_collect():
            first = le.prepare_live_inputs(
                DAY, services=_services(), cfg=cfg,
                data_requirements=["1d", "5m", "auction_optional"])
            assert first["ok"] is True and first["buy_allowed"] is True
            assert first["auction_collection_status"] == "verified"
            batch_id = first["batch_id"]
            # 当前批次复用：不重复采集
            second = le.prepare_live_inputs(
                DAY, services=_services(), cfg=cfg,
                data_requirements=["1d", "5m", "auction_optional"])
            assert second["batch_id"] == batch_id
            assert len(assets_db.list_auction_runs(DAY, readonly=True)) == 1

            session = SimpleNamespace(
                cfg=cfg, strategy_data_requirements=["auction_optional"])
            assert sim_main._validate_prep_evidence(
                DAY, first, session=session) == (True, "")

            # 新成功批次替代旧批次 -> 旧证据失效，不冒充仍有效
            from dragon_quant.review_account.auction import collect as c
            new_outcome = c.run_auction(
                services=_services(), today=DAY, force=True)
            assert new_outcome.batch["batch_id"] != batch_id
            valid, reason = sim_main._validate_prep_evidence(
                DAY, first, session=session)
            assert valid is False and "auction_" in reason
            # 后台结果收取时发现批次失效：可选模式只降级，不阻断买入
            done = threading.Event()
            done.set()
            invalid_session = SimpleNamespace(
                account_id="acct-test", strategy_params={},
                selection=selection, prep_identity="",
                strategy_data_requirements=["auction_optional"], cfg=cfg,
                dry_run=False, trade_day=DAY, prep=None, last_prep=None,
                prep_persisted=True, prep_attempts=1, degraded=[],
                lifecycle=None, observer=observability.NullObserver(),
                prep_job={"done": done,
                          "thread": SimpleNamespace(join=lambda timeout=0: None),
                          "stop": threading.Event(),
                          "result": dict(first)})
            assert sim_main._poll_prep_job(invalid_session, wait_timeout=0) is True
            assert invalid_session.prep is None
            assert invalid_session.last_prep["ok"] is False
            assert invalid_session.last_prep["buy_allowed"] is True
            assert invalid_session.last_prep["auction_collection_status"] == "invalidated"
            fresh = le.prepare_live_inputs(
                DAY, services=_services(), cfg=cfg,
                data_requirements=["1d", "5m", "auction_optional"])
            assert fresh["batch_id"] == new_outcome.batch["batch_id"]
            assert fresh["auction_collection_status"] == "verified"

            # 会话内旧 prep 被替代：可选模式只降级、仍允许原允许的新买
            session.prep = first
            session.trade_day = DAY
            session.dry_run = False
            session.lifecycle = None
            session.prep_job = None
            session.prep_attempts = 3
            session.prep_persisted = True
            session.last_prep = None
            session.degraded = []
            session.prep_fn = lambda *_a, **_k: {
                "ok": False, "buy_allowed": True, "auction_optional": True,
                "auction_mode": "optional",
                "auction_collection_status": "failed",
            }
            session.account_id = "acct-test"
            session.strategy_params = {}
            session.selection = selection
            session.prep_identity = ""
            session.observer = observability.NullObserver()
            session.services = None
            status = sim_main._maybe_prep(
                session, datetime.fromisoformat(f"{DAY}T09:26:30+08:00"))
            assert session.prep is None
            assert status.get("buy_allowed") is True
            assert status.get("auction_collection_status") == "invalidated"


def test_mandatory_and_factor_gates_not_relaxed(tmp_path, monkeypatch):
    with _temp_storage(tmp_path):
        # 同时开启排序+否决：只跑一轮，失败仍严格阻断，不改变因子开关
        calls = []

        class BadOutcome:
            payload = {"ok": False, "pool_empty": False,
                       "candidate_codes": ["600001"],
                       "failed": [{"code": "600001"}]}
            exit_code = 1
            mode = "collect"
            warnings = []
            batch = {"batch_id": "b-m", "request_key": "r-m",
                     "status": "partial", "complete": False,
                     "mode": "collect"}

        def fake_auction(**kw):
            calls.append(kw)
            return BadOutcome()

        monkeypatch.setattr(le, "run_auction", fake_auction)
        monkeypatch.setattr(
            le, "verify_auction_evidence",
            lambda *a, **k: {"ok": False, "reason": "auction_batch_status_partial"})
        cfg_both = StrategyConfig(
            source="v2", auction_ranking_enabled=True,
            auction_veto_enabled=True, factor_ranking_enabled=False)
        res = le.prepare_live_inputs(
            DAY, cfg=cfg_both,
            data_requirements=["auction_optional"])
        assert len(calls) == 1
        assert res["auction_mode"] == "mandatory"
        assert res["auction_required"] is True
        assert res["auction_ranking_enabled"] is True
        assert res["auction_veto_enabled"] is True
        assert res["factor_ranking_enabled"] is False
        assert res["ok"] is False and res["buy_allowed"] is False
        assert res["auction_collection_status"] == "partial"

        # 可选采集失败 + 因子必需：因子门禁独立生效（不得被可选失败绕过）
        factor_calls = []

        def fake_build(**kw):
            factor_calls.append(kw)
            return {"ok": True, "dates": [kw["date"]], "build_ids": [1],
                    "reports": [{"warnings": [], "factors": {
                        name: {"status": "ok", "rows": 1}
                        for name in (kw.get("only") or ())}}]}

        from dragon_quant.infra.factor import service as fservice
        monkeypatch.setattr(fservice, "build", fake_build)
        monkeypatch.setattr(
            "dragon_quant.review_account.auction.collect._trade_calendar",
            lambda services=None: [])
        monkeypatch.setattr(
            le, "run_auction",
            lambda **kw: (_ for _ in ()).throw(RuntimeError("down")))
        cfg_factor = StrategyConfig(
            source="v2", factor_ranking_enabled=True)
        res_factor = le.prepare_live_inputs(
            DAY, services=None, cfg=cfg_factor,
            data_requirements=["auction_optional"])
        assert factor_calls
        assert res_factor["factor_ok"] is True
        assert res_factor["auction_ok"] is False
        assert res_factor["buy_allowed"] is True
        assert res_factor["ok"] is False
        # 因子失败时仍按原门禁阻断
        monkeypatch.setattr(
            fservice, "build",
            lambda **kw: {"ok": True, "dates": [kw["date"]],
                          "reports": [{"warnings": [], "factors": {
                              name: {"status": "empty", "rows": 0}
                              for name in (kw.get("only") or ())}}]})
        res_blocked = le.prepare_live_inputs(
            DAY, services=None, cfg=cfg_factor,
            data_requirements=["auction_optional"])
        assert res_blocked["factor_ok"] is False
        assert res_blocked["buy_allowed"] is False


def test_default_off_dry_run_and_optional_status_events(tmp_path, monkeypatch):
    # 默认关闭：不声明/不开启时保持原行为，不采集
    called = []
    monkeypatch.setattr(
        le, "run_auction",
        lambda **kw: called.append(kw) or (_ for _ in ()).throw(
            AssertionError("off must not collect")))
    off = le.prepare_live_inputs(
        DAY, cfg=StrategyConfig(source="v2"))
    assert called == []
    assert off["auction_skipped"] is True
    assert off["auction_collection_status"] == "disabled"
    assert off["buy_allowed"] is True and off["ok"] is True

    # dry-run 不启动采集（即便存在可选声明）
    with _temp_storage(tmp_path):
        payload = sim_main.run_sim_trade(
            once=True, dry_run=True, poll_seconds=60, strategy_params={},
            services=None, selection=None, cli_overrides=None, env={},
            as_json=True, out=[].append,
            clock_obj=_StepClock([f"{DAY}T09:32:30+08:00"]), data=FakeLiveData())
        assert payload["dry_run"] is True
        assert (payload.get("prep") or {}).get("auction_collection_status") == "dry_run"

    # status.business.prep 与监控/事件白名单展示各自状态
    prep = {
        "ok": True, "buy_allowed": True, "attempts": 1, "reason": "ok",
        "auction_mode": "optional", "auction_optional": True,
        "auction_required": False, "factor_required": False,
        "auction_skipped": False, "factor_skipped": True,
        "auction_collection_status": "verified",
        "auction_collection_reason": "",
        "auction_ranking_enabled": False, "auction_veto_enabled": False,
        "factor_ranking_enabled": False, "degraded": [],
    }
    session = SimpleNamespace(
        dry_run=False, calendar_status={"trading": True}, trade_day=DAY,
        account_id="acct-v", prep=prep, last_prep=prep, prep_job=None,
        prep_attempts=1, prep_identity="", strategy_data_requirements=[
            "auction_optional"],
        cfg=StrategyConfig(source="v2"), degraded=[])
    business = sim_main._business_snapshot(
        session, view={"broker_confirmed": True}, prep_status=prep,
        calendar={"trading": True}, time_str="09:26:00")
    p = business["prep"]
    assert p["auction_mode"] == "optional"
    assert p["auction_collection_status"] == "verified"
    assert p["auction_ranking_enabled"] is False
    assert p["auction_veto_enabled"] is False
    assert p["factor_ranking_enabled"] is False
    text = monitor._prep_flags(p)
    assert "竞价采集=策略按需·已核验" in text
    assert "竞价排序=关闭" in text and "竞价否决=关闭" in text
    assert "因子排序=关闭" in text
    assert "盘前检查=就绪" not in text
    assert "前置=通过" in text
    assert "允许买入" not in text
    assert sim_main._format_prep_status(p) == text
    # 失败/缺失/准备中/旧记录不编造
    assert "失败" in monitor._prep_flags({
        **p, "ok": False, "buy_allowed": True,
        "auction_collection_status": "failed"})
    assert "准备中" in monitor._prep_flags({
        **p, "ok": False, "buy_allowed": True,
        "auction_collection_status": "pending"})
    legacy = monitor._prep_flags({
        "ok": True, "buy_allowed": True, "auction_required": False,
        "factor_required": False, "auction_skipped": False,
        "factor_skipped": False})
    assert "竞价采集=未知" in legacy and "因子排序=未知" in legacy

    # event 白名单保留新字段且脱敏敏感值
    counters = {"truncated_fields": 0, "dropped_fields": 0}
    safe = observability._sanitize_data({
        **prep,
        "auction_collection_reason": "auction_batch_status_partial for acct-v",
        "reason_text": "token=SECRET-123",
        "unknown_field": "drop-me",
    }, secret_values=["SECRET-123"], account_id="acct-v",
        key_value="k" * 24, counters=counters)
    assert safe["auction_mode"] == "optional"
    assert safe["auction_collection_status"] == "verified"
    assert safe["auction_ranking_enabled"] is False
    assert safe["auction_veto_enabled"] is False
    assert safe["factor_ranking_enabled"] is False
    assert "acct-v" not in safe["auction_collection_reason"]
    assert "unknown_field" not in safe
    assert "SECRET-123" not in safe["reason_text"]


def _prep_session(*, cfg=None, requirements=None, **overrides):
    base = dict(
        account_id="acct-test", strategy_params={}, selection=None,
        prep_identity="", strategy_data_requirements=(
            list(requirements) if requirements is not None
            else ["auction_optional"]),
        cfg=cfg or StrategyConfig(source="v2"), dry_run=False, trade_day=DAY,
        prep=None, last_prep=None, prep_persisted=True, prep_job=None,
        prep_attempts=0, degraded=[], lifecycle=None, services=None,
        observer=observability.NullObserver())
    base.update(overrides)
    return SimpleNamespace(**base)


def _optional_prep(**overrides):
    prep = {
        "ok": True, "buy_allowed": True, "auction_ok": True,
        "auction_mode": "optional", "auction_optional": True,
        "auction_required": False, "auction_collection_status": "verified",
        "auction_collection_reason": "", "batch_id": "b",
        "request_key": "r", "factor_required": True, "factor_ok": True,
        "factor": {"ok": True, "produced_by": {"auction_strength": 1}},
        "factor_empty": False, "auction_empty": False,
        "auction_failed_codes": [], "degraded": [],
    }
    prep.update(overrides)
    return prep


def test_optional_factor_gate_validation_requires_complete_verified_factor(
        tmp_path, monkeypatch):
    cfg = StrategyConfig(source="v2", factor_ranking_enabled=True)
    session = _prep_session(cfg=cfg)
    monkeypatch.setattr(
        le, "verify_auction_evidence",
        lambda *a, **k: {"ok": True, "complete": True,
                         "batch_id": "b", "request_key": "r"})
    calls = []
    monkeypatch.setattr(
        le, "verify_factor_evidence",
        lambda day, factor: calls.append((day, factor)) or {"ok": True})
    base = _optional_prep()
    assert sim_main._validate_prep_evidence(DAY, base, session=session) == (True, "")
    assert calls
    # factor_ok=False：即使 buy_allowed=True 且竞价批次通过也不得放行
    assert sim_main._validate_prep_evidence(
        DAY, _optional_prep(factor_ok=False), session=session
    ) == (False, "factor_not_ok")
    missing = _optional_prep()
    missing.pop("factor_required")
    assert sim_main._validate_prep_evidence(
        DAY, missing, session=session) == (False, "factor_required_missing")
    assert sim_main._validate_prep_evidence(
        DAY, _optional_prep(factor_required=False), session=session
    ) == (False, "factor_required_missing")
    # 校验不依赖保存的 buy_allowed；但 verify_factor_evidence 失败/缺失不得放行
    monkeypatch.setattr(
        le, "verify_factor_evidence",
        lambda day, factor: {"ok": False, "reason": "factor_values_missing"})
    assert sim_main._validate_prep_evidence(
        DAY, _optional_prep(), session=session
    ) == (False, "factor_values_missing")
    monkeypatch.setattr(le, "verify_factor_evidence", lambda d, f: {"ok": True})
    assert sim_main._validate_prep_evidence(
        DAY, _optional_prep(buy_allowed=False), session=session
    ) == (True, "")
    # 原 mandatory 合法空池例外保留
    empty = _optional_prep(
        auction_mode="mandatory", auction_optional=False,
        auction_required=True, auction_empty=True, factor_empty=True,
        factor_ok=False, auction_collection_status="verified_empty")
    mandatory_session = _prep_session(
        cfg=cfg, requirements=[])
    assert sim_main._validate_prep_evidence(
        DAY, empty, session=mandatory_session) == (True, "")
    # 旧未声明策略兼容（不要求因子字段）
    legacy = {"ok": True, "buy_allowed": True, "auction_required": True,
              "auction_ok": True, "batch_id": "b", "request_key": "r",
              "factor_required": False, "factor_ok": False}
    assert sim_main._validate_prep_evidence(DAY, legacy) == (True, "")


def test_optional_factor_gate_cache_job_retry_and_invalidation(
        tmp_path, monkeypatch):
    cfg = StrategyConfig(source="v2", factor_ranking_enabled=True)
    with _temp_storage(tmp_path):
        monkeypatch.setattr(
            le, "verify_auction_evidence",
            lambda *a, **k: {"ok": True, "complete": True,
                             "batch_id": "b", "request_key": "r"})
        monkeypatch.setattr(
            le, "verify_factor_evidence", lambda day, factor: {"ok": True})
        # 1) 缓存：因子不完整/未核验拒绝加载；完整且核验通过才加载
        saved_bad = {**_optional_prep(factor_ok=False),
                     "_persisted_ok": True,
                     "_persisted_buy_allowed": True, "_persisted": True}
        monkeypatch.setattr(
            sim_storage, "get_day_prep", lambda *a, **k: dict(saved_bad))
        session = _prep_session(cfg=cfg, prep_persisted=False)
        sim_main._load_persisted_prep(session, DAY)
        assert session.prep is None
        assert any("prep_persisted_evidence_invalidated" in d
                   for d in session.degraded)
        saved_missing = {**_optional_prep(), "_persisted_ok": True,
                         "_persisted_buy_allowed": True, "_persisted": True}
        saved_missing.pop("factor_required")
        monkeypatch.setattr(
            sim_storage, "get_day_prep", lambda *a, **k: dict(saved_missing))
        session = _prep_session(cfg=cfg, prep_persisted=False)
        sim_main._load_persisted_prep(session, DAY)
        assert session.prep is None
        monkeypatch.setattr(
            sim_storage, "get_day_prep",
            lambda *a, **k: {"ok": True, "buy_allowed": True,
                             "_persisted_ok": True,
                             "_persisted_buy_allowed": True,
                             "_persisted": True, **_optional_prep()})
        session = _prep_session(cfg=cfg, prep_persisted=False)
        sim_main._load_persisted_prep(session, DAY)
        assert session.prep is not None

        # 2) job 返回：factor_required 丢失/False 或 factor_ok False 不放行
        done = threading.Event()
        done.set()
        def _job(result):
            return {"done": done, "stop": threading.Event(),
                    "thread": SimpleNamespace(join=lambda timeout=0: None),
                    "result": dict(result)}
        for bad in (
                _optional_prep(factor_ok=False),
                {k: v for k, v in _optional_prep().items()
                 if k != "factor_required"},
                _optional_prep(factor_required=False)):
            sess = _prep_session(cfg=cfg, prep_job=_job(bad))
            assert sim_main._poll_prep_job(sess) is True
            assert sess.prep is None
            assert sess.last_prep["buy_allowed"] is False
            assert sess.last_prep["factor_ok"] is False
            assert sess.last_prep["gate_state"] == "blocked"
        good_sess = _prep_session(cfg=cfg, prep_job=_job(_optional_prep()))
        assert sim_main._poll_prep_job(good_sess) is True
        assert good_sess.prep is not None and good_sess.prep["gate_state"] == "passed"

        # 3) 上次可选失败结果缺因子字段：下一次 _maybe_prep 重试/收敛前先独立校验
        retry = _prep_session(
            cfg=cfg, prep_attempts=3,
            last_prep={"ok": False, "buy_allowed": True,
                       "auction_mode": "optional", "auction_optional": True,
                       "auction_collection_status": "failed",
                       "factor_ok": True, "factor_required": False})
        status = sim_main._maybe_prep(
            retry, datetime.fromisoformat(f"{DAY}T09:26:30+08:00"))
        assert retry.last_prep["buy_allowed"] is False
        assert retry.last_prep["factor_ok"] is False
        assert status["buy_allowed"] is False
        assert status["gate_state"] == "blocked"

        # 4) 缓存中的 session.prep 因子失效：降级为必需项未通过，不沿用 buy_allowed
        monkeypatch.setattr(
            le, "verify_factor_evidence",
            lambda day, factor: {"ok": False, "reason": "factor_values_missing"})
        invalid = _prep_session(
            cfg=cfg, prep=dict(_optional_prep()), prep_attempts=3)
        status = sim_main._maybe_prep(
            invalid, datetime.fromisoformat(f"{DAY}T09:26:30+08:00"))
        assert invalid.prep is None
        assert any("session_prep_evidence_invalidated" in d
                   for d in invalid.degraded)
        assert status["buy_allowed"] is False
        assert status["gate_state"] == "blocked"


def test_prep_status_states_formatter_and_observer_consistency(
        tmp_path, monkeypatch):
    # 纯可选 pending：不阻断，但明确显示准备中，不说“允许买入”
    sess = _prep_session()
    status = sim_main._prep_status(sess)
    assert status["ok"] is False and status["buy_allowed"] is True
    assert status["reason"] == "prep_pending"
    assert status["gate_state"] == "preparing"
    text = monitor.format_prep_status(status)
    assert "前置=准备中" in text
    assert "允许买入" not in text
    assert "prep_pending/prep_pending" not in text
    assert sim_main._format_prep_status(status) == text

    # 必需因子 pending：不采用旧失败状态且阻断
    cfg_factor = StrategyConfig(source="v2", factor_ranking_enabled=True)
    factor_pending = _prep_session(cfg=cfg_factor)
    status_f = sim_main._prep_status(factor_pending)
    assert status_f["buy_allowed"] is False
    assert status_f["gate_state"] == "preparing"
    assert "准备中（必需项未就绪）" in monitor.format_prep_status(status_f)

    # 重试 running 不保留旧 failed 作为当前状态
    class _Done:
        def is_set(self):
            return False
    retry = _prep_session(
        last_prep={"ok": False, "buy_allowed": True,
                   "auction_mode": "optional", "auction_optional": True,
                   "auction_collection_status": "failed",
                   "reason": "prep_failed"},
        prep_job={"done": _Done(), "thread": None, "stop": None})
    status_r = sim_main._prep_status(retry)
    assert status_r["ok"] is False
    assert status_r["reason"] == "prep_pending"
    assert status_r["auction_collection_status"] == "pending"
    assert status_r["gate_state"] == "preparing"
    assert status_r["buy_allowed"] is True
    assert "前置=准备中" in monitor.format_prep_status(status_r)

    # 可选失败降级：仍不阻断原允许的新买
    failed = _prep_session(last_prep={
        "ok": False, "buy_allowed": True,
        "auction_mode": "optional", "auction_optional": True,
        "auction_collection_status": "failed", "reason": "prep_failed"})
    status_fail = sim_main._prep_status(failed)
    assert status_fail["buy_allowed"] is True
    assert status_fail["gate_state"] == "optional_degraded"
    assert "前置=可选降级" in monitor.format_prep_status(status_fail)

    # 取消后不得报告前置放行
    cancelled = _prep_session(last_prep={
        "ok": False, "buy_allowed": False, "cancelled": True})
    status_c = sim_main._prep_status(cancelled)
    assert status_c["buy_allowed"] is False
    assert status_c["reason"] == "prep_cancelled"
    assert status_c["auction_collection_status"] == "cancelled"
    assert status_c["gate_state"] == "cancelled"
    text_c = monitor.format_prep_status(status_c)
    assert "前置=已取消" in text_c and "允许买入" not in text_c

    # 必需项失败阻断
    blocked = _prep_session(
        cfg=StrategyConfig(source="v2", auction_ranking_enabled=True),
        last_prep={"ok": False, "buy_allowed": False,
                   "auction_mode": "mandatory",
                   "auction_collection_status": "failed",
                   "reason": "prep_failed"})
    status_b = sim_main._prep_status(blocked)
    assert status_b["buy_allowed"] is False
    assert status_b["gate_state"] == "blocked"
    assert "前置=必需项未通过" in monitor.format_prep_status(status_b)

    # prep.waiting / prep.start 与纯可选 pending 状态一致
    events = []

    class _Recorder:
        enabled = True

        def emit(self, event, **kwargs):
            events.append((event, kwargs.get("data") or {}))

    waiting_sess = _prep_session(observer=_Recorder())
    sim_main._maybe_prep(
        waiting_sess, datetime.fromisoformat(f"{DAY}T09:10:00+08:00"))
    waiting_data = [d for e, d in events if e == "prep.waiting"][-1]
    assert waiting_data["buy_allowed"] is True
    assert waiting_data["gate_state"] == "preparing"
    assert waiting_data["ok"] is False

    started = threading.Event()
    release = threading.Event()

    def blocking_prep(_day, **_kwargs):
        started.set()
        release.wait(timeout=3)
        return {"ok": True, "buy_allowed": True}

    start_sess = _prep_session(
        observer=_Recorder(), prep_fn=blocking_prep, prep_persisted=True)
    try:
        sim_main._maybe_prep(
            start_sess, datetime.fromisoformat(f"{DAY}T09:26:30+08:00"))
        assert started.wait(timeout=2)
        start_data = [d for e, d in events if e == "prep.start"][-1]
        assert start_data["buy_allowed"] is True
        assert start_data["gate_state"] == "preparing"
    finally:
        release.set()
        sim_main._close_prep_job(start_sess)
