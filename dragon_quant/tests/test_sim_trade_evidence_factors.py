"""ASTRA-F01 KR2：09:25 策略声明证据因子定向增量构建与买入门禁。"""

from __future__ import annotations

import json
import os
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dragon_quant.infra.assets import db as assets_db
from dragon_quant.infra.factor import evidence as evidence_mod
from dragon_quant.infra.factor import registry as freg
from dragon_quant.infra.factor import service as factor_service
from dragon_quant.infra.factor import storage as factor_store
from dragon_quant.infra.storage import connection as storage_connection
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.review_account.live_trade import live_engine as le
from dragon_quant.review_account.models import StrategyConfig
from dragon_quant.tests.test_auction_service import _services
from dragon_quant.tests import support_auction as sa
from dragon_quant.tests.test_sim_trade_live import _seed_prep

DAY = "2026-09-07"
PREV = "2026-09-04"

EVIDENCE_NAMES = (
    "prep_evidence_eligible", "prep_evidence_role", "prep_evidence_grade",
    "prep_evidence_position_pct", "prep_evidence_snapshot_written_at_ms",
    "auction_evidence_level", "auction_evidence_written_at_ms",
    "auction_strength", "auction_is_weak",
)


def _versions(names=EVIDENCE_NAMES):
    return {name: freg.compute_version(freg.get_spec(name)) for name in names}


@contextmanager
def _temp_storage(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    previous_isolated = os.environ.get("DQ_TEST_ISOLATED_DATA_DIR")
    os.environ["DQ_TEST_ISOLATED_DATA_DIR"] = str(data_dir)
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(storage_paths, "DATA_DIR", data_dir))
            stack.enter_context(patch.object(
                storage_paths, "DB_PATH", data_dir / "dragon.db"))
            stack.enter_context(patch.object(
                storage_connection, "DB_PATH", data_dir / "dragon.db"))
            stack.enter_context(patch.object(
                storage_paths, "ASSETS_DB_PATH", data_dir / "assets.db"))
            stack.enter_context(patch.object(
                assets_db, "ASSETS_DB_PATH", data_dir / "assets.db"))
            from dragon_quant.tests.support import patch_storage_dbs

            stack.enter_context(patch_storage_dbs(
                data_dir / "dragon.db", data_dir / "assets.db"))
            yield stack, data_dir
    finally:
        if previous_isolated is None:
            os.environ.pop("DQ_TEST_ISOLATED_DATA_DIR", None)
        else:
            os.environ["DQ_TEST_ISOLATED_DATA_DIR"] = previous_isolated


@contextmanager
def _fake_auction_collect(*, fail_fetch: bool = False,
                          unusable: bool = False):
    from dragon_quant.infra.provider import data
    from dragon_quant.review_account.auction import collect as c
    from dragon_quant.tests.test_auction_service import ITEMS, _quote

    def fetch(codes, services):
        if fail_fetch:
            raise RuntimeError("fake auction offline")
        if unusable:
            return {code: _quote(code) for code in codes}, {}
        return {code: sa.quote(code) for code in codes}, {}

    with ExitStack() as stack:
        stack.enter_context(patch.object(c, "_today", return_value=DAY))
        stack.enter_context(patch.object(
            c, "_trade_calendar", return_value=[PREV, DAY]))
        stack.enter_context(patch(
            "dragon_quant.review_account.market.collect_candidates_ex",
            return_value=(
                [{"code": "600001", "name": "600001"}],
                {"pool_source": "prep", "prep_snapshot_date": PREV,
                 "review_decision": True})))
        stack.enter_context(patch.object(
            c, "_fetch_auction_quotes", side_effect=fetch))
        stack.enter_context(patch.object(
            data, "get_auction",
            side_effect=lambda code, **kw: (
                ITEMS if unusable else sa.real_sample_shape())))
        yield stack


def _call_prepare(*, versions=None, evidence_names=EVIDENCE_NAMES, **kwargs):
    return le.prepare_live_inputs(
        DAY, services=_services(), cfg=StrategyConfig(source="v2"),
        data_requirements=["1d", "5m", "auction_optional"],
        evidence_factors=list(evidence_names),
        factor_versions=(versions if versions is not None
                         else _versions(evidence_names)),
        **kwargs)


def test_prepare_evidence_builds_only_declared_and_allows_buy(tmp_path):
    with _temp_storage(tmp_path):
        _seed_prep()
        with _fake_auction_collect():
            result = _call_prepare()
        assert result["ok"] is True
        assert result["buy_allowed"] is True
        assert result["factor_ok"] is True
        assert result["auction_ok"] is True
        ev = result["evidence"]
        assert ev["required"] is True and ev["ok"] is True
        assert ev["strict_prev"] == PREV
        assert ev["batch_id"] and ev["request_key"]
        assert set(ev["names_by_date"][PREV]) == {
            "prep_evidence_eligible", "prep_evidence_role",
            "prep_evidence_grade", "prep_evidence_position_pct",
            "prep_evidence_snapshot_written_at_ms"}
        assert set(ev["names_by_date"][DAY]) == {
            "auction_evidence_level", "auction_evidence_written_at_ms",
            "auction_strength", "auction_is_weak"}
        # 仅冻结版本证据因子被写入；其他 auction/workspace 因子未构建
        rows_day = factor_store.get_day_rows(
            DAY, names=None, versions={
                "auction_dim_direction": freg.compute_version(
                    freg.get_spec("auction_dim_direction")),
                "auction_direction": freg.compute_version(
                    freg.get_spec("auction_direction")),
            })
        assert rows_day == []
        rows_prep = factor_store.get_day_rows(
            PREV, names=["prep_evidence_role"],
            versions={"prep_evidence_role": _versions()[
                "prep_evidence_role"]})
        assert rows_prep
        assert all(row["factor_version"] == _versions()[
            "prep_evidence_role"] for row in rows_prep)
        # 当日不含 prep 证据行、T-1 不含 auction 证据行（分日期严格）
        rows_prep_on_day = factor_store.get_day_rows(
            DAY, names=["prep_evidence_role"],
            versions={"prep_evidence_role": _versions()[
                "prep_evidence_role"]})
        assert rows_prep_on_day == []
        rows_auc_on_prev = factor_store.get_day_rows(
            PREV, names=["auction_evidence_level"],
            versions={"auction_evidence_level": _versions()[
                "auction_evidence_level"]})
        assert rows_auc_on_prev == []


def test_prepare_evidence_auction_failure_blocks_buy_without_building(tmp_path):
    with _temp_storage(tmp_path):
        _seed_prep()
        with _fake_auction_collect(fail_fetch=True):
            result = _call_prepare()
        assert result["auction_ok"] is False
        assert result["buy_allowed"] is False
        assert result["evidence"]["ok"] is False
        assert str(result["evidence"]["reason"]).startswith("auction_")
        assert result["evidence"]["retryable"] is True
        rows = factor_store.get_day_rows(
            DAY, names=["auction_evidence_level"],
            versions={"auction_evidence_level": _versions()[
                "auction_evidence_level"]})
        assert rows == []


def test_prepare_evidence_version_drift_blocks_without_build(tmp_path):
    with _temp_storage(tmp_path):
        _seed_prep()
        versions = _versions()
        versions["prep_evidence_role"] = "vdeadbeef0000"
        with _fake_auction_collect():
            result = _call_prepare(versions=versions)
        assert result["buy_allowed"] is False
        ev = result["evidence"]
        assert ev["ok"] is False
        assert "version_mismatch:prep_evidence_role" in ev["reason"]
        assert ev["retryable"] is False
        assert factor_store.get_day_rows(
            PREV, names=["prep_evidence_role"],
            versions={"prep_evidence_role": "vdeadbeef0000"}) == []


def test_prepare_evidence_calendar_unavailable_blocks_and_retries(tmp_path):
    with _temp_storage(tmp_path):
        _seed_prep()
        with _fake_auction_collect():
            with patch.object(le, "_strict_prev_trade_day", return_value=None):
                result = _call_prepare()
        assert result["buy_allowed"] is False
        ev = result["evidence"]
        assert ev["ok"] is False
        assert ev["reason"] == "strict_prev_calendar_unavailable"
        assert ev["retryable"] is True


def test_prepare_evidence_build_error_is_retryable(tmp_path):
    with _temp_storage(tmp_path):
        _seed_prep()
        real_build = factor_service.build

        def failing_build(*args, **kwargs):
            raise RuntimeError("lock busy simulation")

        with _fake_auction_collect():
            with patch.object(factor_service, "build", side_effect=failing_build):
                result = _call_prepare()
        assert result["buy_allowed"] is False
        ev = result["evidence"]
        assert ev["ok"] is False
        assert "evidence_build_error" in ev["reason"]
        assert ev["retryable"] is True


def test_verify_evidence_factors_detects_missing_rows_and_ok_false(tmp_path):
    with _temp_storage(tmp_path):
        _seed_prep()
        with _fake_auction_collect():
            result = _call_prepare()
        ev = result["evidence"]
        assert le.verify_evidence_factors(DAY, ev, wait=False)["ok"] is True
        # 删除一行 → 行数不足
        from dragon_quant.infra.assets import db as adb

        conn = adb._connect(create=False)
        try:
            conn.execute(
                "DELETE FROM factor_values WHERE trade_date=? AND factor_name=?",
                (PREV, "prep_evidence_role"))
            conn.commit()
        finally:
            conn.close()
        missing = le.verify_evidence_factors(DAY, ev, wait=False)
        assert missing["ok"] is False
        assert ("factor_values_missing" in missing["reason"]
                or "evidence_source_missing" in missing["reason"])
        # 标记失败的结果直接拒绝
        bad = {**ev, "ok": False, "reason": "evidence_build_failed"}
        checked = le.verify_evidence_factors(DAY, bad, wait=False)
        assert checked["ok"] is False
        assert checked["reason"] == "evidence_build_failed"


def test_sim_session_prep_identity_and_evidence_args(tmp_path):
    from dragon_quant.sim_trade import main as sim_main
    from dragon_quant.sim_trade import observability

    session = SimpleNamespace(
        account_id="acct-test", strategy_params={}, selection=None,
        prep_identity="", strategy_data_requirements=["1d", "5m"],
        cfg=StrategyConfig(source="v2"), dry_run=False, trade_day=DAY,
        runtime_strategy_ref={
            "evidence_factors": ["auction_evidence_level"],
            "factor_versions": {"auction_evidence_level": "vabc123456789"},
        },
        prep=None, last_prep=None, prep_persisted=False, prep_job=None,
        prep_attempts=0, degraded=[], lifecycle=None,
        observer=observability.NullObserver())
    identity = sim_main._prep_identity(session)
    assert len(identity) == 20
    assert sim_main._session_evidence_factors(session) == [
        "auction_evidence_level"]
    assert sim_main._session_evidence_versions(session) == {
        "auction_evidence_level": "vabc123456789"}
    assert sim_main._prep_factor_required(session) is True
    # 不同证据版本 → identity 不同（缓存失效）
    session2 = SimpleNamespace(**{
        **session.__dict__, "prep_identity": "",
        "runtime_strategy_ref": {
            "evidence_factors": ["auction_evidence_level"],
            "factor_versions": {"auction_evidence_level": "vzzz999999999"},
        }})
    assert sim_main._prep_identity(session2) != identity


def test_session_factor_cache_invalidated_after_evidence_result(tmp_path):
    from dragon_quant.sim_trade import main as sim_main
    from dragon_quant.sim_trade import observability

    class Reader:
        def __init__(self):
            self.invalidated = []

        def invalidate(self, day=None):
            self.invalidated.append(day)

    reader = Reader()
    session = SimpleNamespace(
        account_id="acct-test", strategy_params={}, selection=None,
        prep_identity="", strategy_data_requirements=[], cfg=None,
        dry_run=False, trade_day=DAY, prep=None, last_prep=None,
        prep_persisted=False, prep_attempts=0, degraded=[],
        prep_job=None, lifecycle=None, observer=observability.NullObserver(),
        runtime=SimpleNamespace(factor_reader=reader),
        runtime_strategy_ref={
            "evidence_factors": ["auction_evidence_level"],
            "factor_versions": {"auction_evidence_level": "vabc123456789"},
        })
    sim_main._invalidate_session_factor_cache(session, [DAY, PREV, DAY])
    assert reader.invalidated == [DAY, PREV]


def test_prepare_realtime_auction_batch_empty_blocks_nonempty_pool(tmp_path):
    """F3：竞价批次已核验但整批证据为空（池非空）→ 禁新买，不放行单票缺失。"""
    with _temp_storage(tmp_path):
        _seed_prep()
        with _fake_auction_collect(unusable=True):
            result = _call_prepare()
        assert result["auction_ok"] is True
        assert result["auction_empty"] is False
        assert result["buy_allowed"] is False
        assert result["factor_ok"] is False
        ev = result["evidence"]
        assert ev["ok"] is False
        assert ev["reason"] == "auction_evidence_batch_empty"
        assert ev["retryable"] is True
        assert factor_store.get_day_rows(
            DAY, names=["auction_evidence_level"],
            versions={"auction_evidence_level": _versions()[
                "auction_evidence_level"]}) == []


def test_prepare_realtime_missing_prep_batch_blocks_nonempty_pool(tmp_path):
    """F3：候选非空但缺整批 T-1 prep 证据 → 禁新买（含 prep，非单票缺失）。"""
    with _temp_storage(tmp_path):
        # 不写 prep 快照（无 T-1 源）
        with _fake_auction_collect():
            result = _call_prepare()
        assert result["auction_ok"] is True
        assert result["buy_allowed"] is False
        ev = result["evidence"]
        assert ev["ok"] is False
        assert ev["reason"] == "prep_evidence_batch_empty"
        assert ev["retryable"] is True


def test_prepare_legal_per_stock_missing_allowed_when_batch_valid(tmp_path):
    """整批有效但该 code 无 prep 行 → 合法单票缺失，放行由策略按旧预算退化。"""
    import json as _json
    from dragon_quant.infra.assets import db as _adb

    with _temp_storage(tmp_path):
        payload = {
            "version": "0.8", "trade_date": PREV,
            "sentiment": {"position_pct": 0.6, "degraded": []},
            "candidates": [{"code": "600002", "name": "其他"}],
            "review_candidates": [{
                "code": "600002", "name": "其他", "trade_date": PREV,
                "eligibility": "eligible", "position_pct": 5.0,
                "review_score": 70.0, "review_grade": "B",
                "role": "follower", "reason_code": "ok"}],
            "main_boards": [], "macro": {"available": False},
            "dragon_source": {"window_days": 5, "dates": []},
        }
        _adb.save_prep_snapshot(PREV, payload, source="v2")
        with _fake_auction_collect():
            result = _call_prepare()
        assert result["buy_allowed"] is True
        ev = result["evidence"]
        assert ev["ok"] is True
        assert ev["produced_by"].get("prep_evidence_eligible", 0) >= 1
        # 600001（候选）无 prep 行，但 prep 批不为空；600002 有行
        rows = factor_store.get_day_rows(
            PREV, names=["prep_evidence_eligible"],
            versions={"prep_evidence_eligible": _versions()[
                "prep_evidence_eligible"]})
        codes = {row["code"] for row in rows}
        assert "600002" in codes and "600001" not in codes


class _EvidenceFailOnceRuntime:
    strategy_id = "user:test"
    strategy_ref = {"strategy_id": "user:test"}

    def __init__(self, *, fail_first: bool = True):
        self.calls = 0
        self.fail_first = fail_first
        self.calendar = None

    def set_trading_calendar(self, calendar):
        self.calendar = list(calendar)

    def evaluate_entry(self, *, candidate, **_kwargs):
        from dragon_quant.review_account.strategy.runtime import (
            EvidenceFactorError,
        )
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise EvidenceFactorError(self.strategy_id, "模拟证据读取故障")
        return {
            "action": "BUY", "code": "buy_open_ma5_pullback",
            "reason_text": "x", "priority": 300,
            "signal": {
                "strategy_id": self.strategy_id,
                "strategy_ref": {},
                "position_pct": 50.0,
                "evidence": {},
            },
        }


def test_live_buy_batch_aborts_on_evidence_error_and_recovers_next_round():
    from dragon_quant.review_account.live_trade.live_engine import (
        live_buy_intents,
    )
    from dragon_quant.tests.test_sim_trade_live import FakeLiveData

    data = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
    cfg = StrategyConfig(source="v2", initial_cash=100000.0)
    context = {
        "candidates": [
            {"code": "600001", "name": "甲", "rank": 1},
            {"code": "600002", "name": "乙", "rank": 2},
        ],
        "calendar": [PREV, DAY],
        "sentiment_pct": None,
        "degraded": [],
    }
    runtime = _EvidenceFailOnceRuntime(fail_first=True)
    from dragon_quant.review_account.market import at

    now_ms = at(DAY, "09:26")
    first = live_buy_intents(
        DAY, now_ms, cfg, data, context, None, runtime,
        phase="open", plan_only=True, auction_prices={"600001": 10.02})
    assert first["intents"] == []
    assert first["evidence_blocked"] is True
    assert first["skipped_reason"] == "evidence_factor_error"
    assert first["details"] and first["details"][0]["evidence_error"] is True
    assert "证据读取故障" in first["details"][0]["reason_text"]
    assert any("evidence_factor_error" in d for d in first["degraded"])
    # 同一 runtime 下一轮读取恢复：可正常产出买入意图（可恢复）
    second = live_buy_intents(
        DAY, now_ms, cfg, data, context, None, runtime,
        phase="open", plan_only=True, auction_prices={"600001": 10.02})
    assert second.get("evidence_blocked") is not True
    assert second["intents"], second
