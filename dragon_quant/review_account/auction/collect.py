"""集合竞价采集编排 — 候选池/日历/行情/盘口/资产与快照 payload。

只服务在线采集路径；离线重算见 :mod:`dragon_quant.review_account.auction.recompute`。
provider 装配：显式 ``services`` 优先，缺失时走 runtime factory（不 import app），
绝不静默把 prep 池降级为 legacy。
"""

from __future__ import annotations

import contextlib
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from dragon_quant.review_account.auction.context import (
    build_strategy_context, build_strategy_context_from_snapshots,
)
from dragon_quant.review_account.auction.dates import _today
from dragon_quant.review_account.auction.scoring import (
    evaluate_batch, snapshot_summary,
)
from dragon_quant.review_account.auction.types import AuctionOutcome


def _resolve_collect_services(services):
    """采集路径的 provider 装配：显式 services 优先，缺失时走 runtime factory。

    显式 ``services`` 但 ``providers=None``（只读装配）无法提供行情链路，因此同样
    构造默认 bundle。返回对象只保证 ``.providers``（data.* 的唯一消费面）。
    """
    bundle = getattr(services, "providers", None) if services is not None else None
    if bundle is not None:
        return services
    from dragon_quant.infra.provider.bundle import build_provider_bundle

    return SimpleNamespace(providers=build_provider_bundle())


def _trade_calendar(services) -> list[str]:
    """T-1 交易日历：使用注入的 TDX provider（service 不构造 provider）。"""
    from dragon_quant.infra.market_calendar import tdx_trade_dates

    bundle = getattr(services, "providers", None)
    tdx = getattr(bundle, "tdx", None)
    if tdx is None:
        raise RuntimeError("缺少 TDX provider（services.providers.tdx）")
    return tdx_trade_dates(tdx)


def _norm_auction_code(code) -> str:
    """行情/候选代码归一：去 SH/SZ 前后缀，取末 6 位数字。"""
    text = str(code or "").strip().upper()
    if "." in text:
        parts = text.split(".")
        text = next((p for p in parts if p.isdigit()), parts[-1])
    digits = "".join(ch for ch in text if ch.isdigit())
    return digits[-6:].zfill(6) if digits else text


def _index_quotes(quotes) -> dict:
    """Quote 列表 → {归一化 code: Quote}；重复 code 保留首个。"""
    result = {}
    for quote in quotes or []:
        code = _norm_auction_code(getattr(quote, "code", ""))
        if code and code not in result:
            result[code] = quote
    return result


def _fetch_auction_quotes(codes: list[str], services=None) -> tuple[dict, dict]:
    """批量取行情（TDX 主、tencent 兜底），返回 ({code: Quote}, 报告)。

    两条链路都是**整批**请求，绝不逐股请求。TDX 内部吞异常返回 []，
    因此降级判定必须基于 `matched < requested` 的结果，而非是否抛异常。
    """
    from dragon_quant.infra.provider.data import batch_get_quotes

    requested = len(codes)
    report = {
        "source": "none",
        "fallback_used": False,
        "requested": requested,
        "matched": 0,
        "missing": sorted(codes),
        "degraded": False,
        "reason": None,
        "error": None,
    }
    if not codes:
        return {}, report

    def _request(source: str):
        try:
            return _index_quotes(
                batch_get_quotes(codes, source=source, services=services))
        except Exception as exc:              # 兜底：正常链路返回 []，不抛异常
            report["error"] = f"{type(exc).__name__}: {exc}"
            return {}

    wanted = set(codes)
    quote_map = _request("tdx")
    matched = len(set(quote_map) & wanted)
    if matched:
        report["source"] = "tdx"
    else:
        report["fallback_used"] = True
        quote_map = _request("tencent")
        matched = len(set(quote_map) & wanted)
        if matched:
            report["source"] = "tencent"

    report["matched"] = matched
    report["missing"] = sorted(wanted - set(quote_map))
    if matched == 0:
        report["degraded"] = True
        report["reason"] = "error" if report["error"] else "empty"
        report["source"] = "none"
    elif matched < requested:
        report["degraded"] = True
        report["reason"] = "partial"
    return quote_map, report


def _render_names(by_code, persisted, saved) -> dict:
    names: dict = {}
    for item in ([*(persisted or []), *saved]):
        code = item.get("code")
        name = item.get("name") or ""
        if code and name and not names.get(code):
            names[code] = name
    for code, name in (by_code or {}).items():
        if code and name and not names.get(code):
            names[code] = name
    return names


def _load_history(assets_db, trade_date: str, score_inputs, warnings) -> dict:
    """只读历史末点匹配量（量比）；失败按缺失处理，不中断采集。"""
    try:
        return assets_db.list_auction_history(
            trade_date, codes=[asset["code"] for asset in score_inputs],
            limit=5) or {}
    except Exception as exc:
        warnings.append("⚠️ 竞价历史读取失败，量比按缺失处理"
                        f"（{type(exc).__name__}: {exc}）")
        return {}


_CST = timezone(timedelta(hours=8))


def _context_hash(context) -> str | None:
    """strategy_context canonical JSON → sha256 前 12 位（与 premarket 同法）。"""

    if not isinstance(context, dict):
        return None
    import hashlib
    import json

    try:
        encoded = json.dumps(context, sort_keys=True, ensure_ascii=False,
                             default=str).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded).hexdigest()[:12]


def _lineage_trustworthy(existing, trade_date: str) -> bool:
    """已存血缘是否完整可信（哈希/时间/身份齐备）：可信首次血缘不可覆盖。"""

    if not isinstance(existing, dict):
        return False
    if existing.get("source") != "auction_collect":
        return False
    if existing.get("trade_date") != trade_date:
        return False
    if not isinstance(existing.get("prep_context_hash"), str) \
            or not existing.get("prep_context_hash"):
        return False
    if not isinstance(existing.get("captured_at"), str) \
            or not existing.get("captured_at"):
        return False
    if not isinstance(existing.get("prep_trade_date"), str) \
            or not existing.get("prep_trade_date"):
        return False
    if not isinstance(existing.get("prep_created_at"), str) \
            or not existing.get("prep_created_at"):
        return False
    return True


def _freeze_prep_lineage(trade_date: str, snapshot_date: str | None,
                         warnings: list) -> None:
    """采集时冻结严格 T-1 prep 血缘（伴随资产 ``auction_prep_lineage``）。

    读取实际被候选池使用的快照（``snapshot_date``）；冻结真实日期/非空哈希/
    实际写入时间与真实 captured_at；``plan_frozen`` 仅在存在真实 positions 时为
    True。缺哈希/时间不认证。重复采集/--force 不覆盖可信首次血缘。
    """

    if not snapshot_date:
        return
    try:
        from dragon_quant.infra.assets import db as assets_db

        try:
            existing_lineage = assets_db.get_prep_asset_readonly(
                trade_date, assets_db.PREP_LINEAGE_ASSET_TYPE)
        except Exception:
            existing_lineage = None
        if _lineage_trustworthy(existing_lineage, trade_date):
            return
        payload = None
        meta: dict = {}
        try:
            payload, meta = assets_db.get_prep_snapshot(
                snapshot_date, source="v2", with_meta=True)
        except TypeError:
            # 兼容仅支持旧签名的注入/测试替身：无元数据也能冻结计划血缘。
            payload = assets_db.get_prep_snapshot(snapshot_date, source="v2")
            meta = {}
        if not isinstance(payload, dict):
            return
        if payload.get("trade_date") not in (None, snapshot_date):
            return
        context = payload.get("strategy_context")
        context_hash = _context_hash(context)
        positions = context.get("positions") if isinstance(context, dict) else None
        has_positions = isinstance(positions, list) and len(positions) > 0
        from dragon_quant.infra import clock

        lineage = {
            "schema_version": 1,
            "trade_date": trade_date,
            "prep_trade_date": snapshot_date,
            "prep_created_at": (meta or {}).get("created_at"),
            "prep_context_hash": context_hash,
            "prep_frozen_at": (context or {}).get("frozen_at")
            if isinstance(context, dict) else None,
            "prep_available": True,
            "prep_positions_count": len(positions) if isinstance(positions, list) else 0,
            "plan_frozen": bool(context_hash and has_positions),
            "captured_at": clock.now(_CST).isoformat(timespec="seconds"),
            "source": "auction_collect",
        }
        assets_db.save_prep_assets(
            trade_date, {assets_db.PREP_LINEAGE_ASSET_TYPE: lineage})
    except Exception:
        # 血缘是伴随证据，失败不阻断 auction 采集（缓存/回放时缺失显式可见）。
        return


def _collect_opening_prints(trade_date, codes, calendar_dates, quote_map,
                            services, warnings):
    """当前日真实 opening print 采集 + 有界历史补取 + 额比计算（失败降级）。"""

    report = {"prior_trade_dates": [], "fetch": None,
              "history_backfill": None, "coverage": {}, "degraded": []}
    try:
        from dragon_quant.review_account import opening_evidence as oe

        prior = oe.strict_prior_trade_dates(trade_date, calendar_dates, 5)
        report["prior_trade_dates"] = prior
        if not prior:
            report["degraded"].append("calendar_unavailable_for_opening_history")
        bundle = getattr(services, "providers", None)
        tdx = getattr(bundle, "tdx", None)
        from dragon_quant.infra import clock

        stamp = clock.now(_CST).isoformat(timespec="seconds")
        if tdx is not None and callable(getattr(tdx, "get_opening_print", None)):
            records, fetch_report = oe.fetch_opening_prints(
                tdx, trade_date, codes, retrieved_at=stamp)
            report["fetch"] = fetch_report
            if records:
                oe.store_opening_prints(
                    trade_date, records, as_of=stamp,
                    diagnostics=fetch_report)
            if prior:
                report["history_backfill"] = oe.backfill_history(
                    tdx, trade_date, codes, prior, retrieved_at=stamp)
        else:
            degraded = ("opening_print_provider_unsupported" if tdx is not None
                        else "opening_print_provider_missing")
            report["fetch"] = {"supported": False, "degraded": [degraded]}
        official = {code: getattr(quote, "open_px", None)
                    for code, quote in (quote_map or {}).items()}
        ratios = oe.ratios_for_codes(
            trade_date, codes, prior, official_open_by_code=official,
            calendar=calendar_dates, calendar_authoritative=True)
        report["coverage"] = oe.coverage_summary(ratios)
        return ratios, report
    except Exception as exc:
        warnings.append(f"⚠️ 真实开盘成交证据降级（{type(exc).__name__}: {exc}）")
        report["degraded"].append(f"{type(exc).__name__}: {exc}")
        return {}, report


def _score_inputs(assets_db, trade_date, score_inputs, by_code,
                  persisted, saved, warnings, *, opening_by_code=None):
    names = _render_names(by_code, persisted, saved)
    history = _load_history(assets_db, trade_date, score_inputs, warnings)
    return evaluate_batch(score_inputs, history=history, names=names,
                          opening_by_code=opening_by_code)


# 已存快照中至少含一个键才算「可解析」；排除 ``{}`` / 仅 code 的空壳。
_SNAPSHOT_USABLE_KEYS = ("version", "is_weak", "strength", "direction",
                         "level", "dims", "reject_reason", "unverified",
                         "rank", "data_quality")


def _load_snapshot_rows(trade_date: str) -> list[dict]:
    """只读当日竞价快照（既有接口，source=v2，不建库/不写行）。"""
    from dragon_quant.infra.assets import db as assets_db

    return assets_db.list_auction_snapshots(trade_date, source="v2")


def _split_snapshot_rows(rows) -> tuple[dict[str, dict], list[dict]]:
    """拆分为可用行与损坏/空壳行；逐行隔离，不中断整批。"""
    usable: dict[str, dict] = {}
    failures: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            failures.append({"code": None, "stage": "snapshot",
                             "error": "snapshot_incomplete: 行不是对象"})
            continue
        code = str(row.get("code") or "")
        if not code:
            failures.append({"code": None, "stage": "snapshot",
                             "error": "snapshot_incomplete: 缺少 code"})
            continue
        if row.get("error"):
            failures.append({"code": code, "stage": "snapshot",
                             "error": str(row["error"])})
            continue
        if not any(key in row for key in _SNAPSHOT_USABLE_KEYS):
            failures.append({"code": code, "stage": "snapshot",
                             "error": "snapshot_incomplete: analysis_json 无可用字段"})
            continue
        usable[code] = row
    return usable, failures


def _snapshot_outcome(trade_date: str, usable: dict[str, dict],
                      failures: list[dict]) -> AuctionOutcome | None:
    """已存快照只读输出：不采集、不评分、不写库。

    单行投影失败按损坏隔离；若全部投影失败则返回 ``None``，交回完整采集。
    """
    failed = list(failures or [])
    payloads: dict[str, dict] = {}
    snapshots: list[dict] = []
    for code in sorted(usable):
        try:
            summary = snapshot_summary(usable[code])
        except Exception as exc:      # 语义损坏（类型/结构异常）逐行隔离
            failed.append({"code": code, "stage": "snapshot",
                           "error": "snapshot_projection_failed: "
                                    f"{type(exc).__name__}: {exc}"})
            continue
        payloads[code] = usable[code]
        snapshots.append(summary)
    if not payloads:
        return None

    opening_report: dict = {"mode": "snapshot", "prior_trade_dates": [],
                            "coverage": {}, "degraded": []}
    try:
        from dragon_quant.review_account import opening_evidence as oe

        local_days = oe.local_trade_dates()
        prior = oe.strict_prior_trade_dates(trade_date, local_days, 5)
        ratios = oe.ratios_for_codes(
            trade_date, sorted(payloads), prior, calendar=local_days,
            calendar_authoritative=False)
        opening_report.update({
            "prior_trade_dates": prior,
            "coverage": oe.coverage_summary(ratios),
        })
    except Exception as exc:
        opening_report["degraded"].append(f"{type(exc).__name__}: {exc}")

    payload = {
        "ok": not failed,
        "mode": "snapshot",
        "trade_date": trade_date,
        "source": "v2",
        "from_cache": True,
        "pool_source": "snapshot",
        "fallback_reason": None,
        "prep_snapshot_date": None,
        "prep_unavailable_reason": None,
        "recommended_count": 0,
        "days_ignored": False,
        "lookback_dates": [],
        "candidate_codes": len(payloads),
        "saved_count": 0,
        "saved": [],
        "empty": [],
        "failed": failed,
        "quote": {"source": "none", "fallback_used": False, "requested": 0,
                  "matched": 0, "missing": [], "degraded": False,
                  "reason": None, "error": None},
        "quote_missing": [],
        "asset_read_error": None,
        "scored_count": len(payloads),
        "snapshot_saved_count": 0,
        "snapshot_ok": True,
        "snapshot_skipped": "cache_hit",
        "snapshot_error": None,
        "snapshots": snapshots,
        "opening_prints": opening_report,
        "strategy_context": build_strategy_context_from_snapshots(
            trade_date, payloads, failed=failed),
    }
    return AuctionOutcome(payload=payload, exit_code=0, render_names={},
                          mode="snapshot")


def _accepts_replace_kwargs(fn, names) -> bool:
    """探测 replace_auction_snapshots 替身是否支持扩展关键字（测试 patch 兼容）。"""
    target = getattr(fn, "side_effect", None)
    inspect_target = target if callable(target) else fn
    try:
        sig = inspect.signature(inspect_target)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return all(name in params for name in names)


def _call_replace_with_run_update(trade_date, payloads, source, run_update,
                                  clear=False):
    """发布快照 + 批次终态；生产实现同事务，旧/测试替身按旧签名兼容回退。"""
    from dragon_quant.infra.assets import db as assets_db

    fn = assets_db.replace_auction_snapshots
    if _accepts_replace_kwargs(fn, ("run_update", "clear")):
        if clear:
            return assets_db.replace_auction_snapshots(
                trade_date, payloads, source=source, run_update=run_update,
                clear=True)
        return assets_db.replace_auction_snapshots(
            trade_date, payloads, source=source, run_update=run_update)
    saved = assets_db.replace_auction_snapshots(
        trade_date, payloads, source=source)
    if run_update:
        fields = dict(run_update)
        batch_id = fields.pop("batch_id", None)
        if batch_id:
            assets_db.finish_auction_run(batch_id, **fields)
    return saved


def _outcome_from_batch_run(run):
    payload = run.get("result_payload")
    if not isinstance(payload, dict):
        return None
    outcome = AuctionOutcome(
        payload=payload,
        exit_code=int(run.get("exit_code") or 0),
        render_names=dict(run.get("render_names") or {}),
        mode=run.get("result_mode") or "collect",
        warnings=list(run.get("warnings") or []),
    )
    outcome.batch = dict(run)
    return outcome


def _cancelled_error(trade_date: str):
    from dragon_quant.infra.storage.resource_locks import ResourceLockCancelled

    return ResourceLockCancelled("auction_v2", trade_date)


def run_auction(*, pool: str = "prep", days=None, services=None,
                today: str | None = None, force: bool = False,
                require_verified: bool = False, cancel=None) -> AuctionOutcome:
    """采集最近 N 日龙头的当日集合竞价盘口 + 行情，落原始资产并计算快照。

    ``pool`` 为 ``prep``（默认，严格 T-1 快照优先）或 ``legacy``；
    ``days`` 仅在 legacy/回退路径生效。``today`` 供命令层沿用既有日期 patch 点。
    默认先只读当日已存快照（命中即零采集/零评分/零写入）；``force=True`` 绕过缓存。

    并发治理：完整采集/发布按 ``(实际存储根, auction_v2, trade_date)`` 串行；
    相同有效请求在锁内复用已核验批次（SingleFlight），不同请求/不同候选/不同
    血缘/损坏/失效证据不复用。``require_verified=True`` 供交易前置使用：在途发布
    或无可核验成功批次时不直接复用旧快照。
    """
    from dragon_quant.infra.assets import db as assets_db, dragons_mirror
    from dragon_quant.infra.provider.data import get_auction
    from dragon_quant.infra.storage.resource_locks import (
        is_cancelled, multiple_resource_locks, resource_lock,
    )
    from dragon_quant.review_account.auction import batch as batch_mod
    from dragon_quant.review_account.auction.serialize import (
        quote_to_payload, quote_from_payload,
    )

    source = "v2"
    trade_date = today or _today()      # get_auction 仅返回当日竞价数据
    warnings: list[str] = []

    # 快照优先（普通 CLI）：保持旧库历史只读命中契约；但当日已有非成功/失效
    # 批次（partial/failed/invalidated/running）时不返回 ok=true 的快照命中。
    # require_verified（交易前置）不走无锁快路径：必须在锁内按有效请求核对。
    if not force and not require_verified:
        cache_allowed = True
        try:
            latest_probe = assets_db.latest_auction_run(
                trade_date, source, readonly=True)
            if latest_probe is not None and (
                    latest_probe.get("status") != "success"
                    or latest_probe.get("invalidated_at")):
                cache_allowed = False
        except Exception:
            pass
        if cache_allowed:
            try:
                rows = _load_snapshot_rows(trade_date)
            except Exception as exc:
                rows = None
                warnings.append("⚠️ 竞价快照读取失败，回退完整采集"
                                f"（{type(exc).__name__}: {exc}）")
            if rows is not None:
                usable, cache_failures = _split_snapshot_rows(rows)
                if usable:
                    outcome = _snapshot_outcome(
                        trade_date, usable, cache_failures)
                    if outcome is not None:
                        return outcome

    latest_before = None
    try:
        latest_before = assets_db.latest_auction_run(
            trade_date, source, readonly=True)
    except Exception:
        latest_before = None
    before_id = int((latest_before or {}).get("id") or 0)
    before_status = (latest_before or {}).get("status")

    root = assets_db._assets_resource_root()
    # derived_guard 共享持有整轮采集/发布：与 purge-derived 独占互斥（避免读完旧
    # T-1 快照后清理已删快照又发布基于旧输入的新成功结果），同时不限制不同日期
    # 竞价并行（共享读锁）；锁序 derived(10) → auction_v2(30) 不产生倒序。
    with multiple_resource_locks([
            ("derived_guard", "global", True),
            ("auction_v2", trade_date, False),
    ], root=root, cancel=cancel):
        resolved_services = _resolve_collect_services(services)
        pool_mode = pool or "prep"
        days_arg = days
        lookback = days_arg or 5

        ctx = {
            "pool_source": "legacy",
            "fallback_reason": None,
            "prep_snapshot_date": None,
            "prep_unavailable_reason": None,
            "recommended_count": 0,
            "ignore_reasons": [],
            "degraded": [],
        }
        by_code: dict = {}
        recent_dates: list = []
        days_ignored = False
        calendar_dates: list[str] = []
        prep_dep: str | None = None
        prep_digest: str | None = None

        if pool_mode == "prep":
            calendar = None
            try:
                calendar = _trade_calendar(resolved_services)
            except Exception as exc:
                ctx["fallback_reason"] = "calendar"
                ctx["degraded"].append(
                    f"T-1 交易日历不可用：{type(exc).__name__}: {exc}")
                warnings.append(
                    f"⚠️ T-1 交易日历不可用（{type(exc).__name__}: {exc}），回退 legacy 池")
            if calendar:
                calendar_dates = list(calendar)
                from dragon_quant.review_account.market import (
                    candidate_dates, candidate_loader, collect_candidates_ex,
                )
                from dragon_quant.review_account.models import StrategyConfig
                cfg = StrategyConfig(source=source, candidate_lookback_days=lookback)
                try:
                    dep_dates = candidate_dates(calendar, trade_date, 1)
                except Exception:
                    dep_dates = []
                prep_dep = dep_dates[-1] if dep_dates else None
                prep_guard = (
                    resource_lock("prep_input", prep_dep, shared=True, root=root)
                    if prep_dep else contextlib.nullcontext())
                with prep_guard:
                    try:
                        candidates, ctx = collect_candidates_ex(
                            calendar, trade_date, cfg, candidate_loader(source),
                            include_all_review_candidates=True)
                    except Exception as exc:
                        candidates = []
                        ctx = {**ctx, "fallback_reason": "candidate_pool_error",
                               "degraded": [
                                   f"候选池构造失败：{type(exc).__name__}: {exc}"]}
                        warnings.append(f"⚠️ 候选池构造失败（{exc}），回退 legacy 池")
                    if ctx.get("pool_source") == "prep":
                        _freeze_prep_lineage(
                            trade_date, ctx.get("prep_snapshot_date"), warnings)
                    if prep_dep:
                        try:
                            snap = assets_db.get_prep_snapshot(
                                prep_dep, source=source)
                        except Exception:
                            snap = None
                        prep_digest = batch_mod.prep_snapshot_digest(snap)
                by_code = {c["code"]: (c.get("name") or "")
                           for c in (candidates or []) if c.get("code")}
                if ctx.get("pool_source") == "legacy":
                    recent_dates = candidate_dates(calendar, trade_date, lookback)
                elif days_arg is not None:
                    days_ignored = True
                    warnings.append("⚠️ --days 仅在 legacy 路径生效，本次已忽略")
        ctx["prep_dependency_date"] = prep_dep
        ctx["prep_snapshot_digest"] = prep_digest

        if not by_code and not ctx.get("review_decision"):
            # 显式 legacy，或旧 prep 路径回退后仍无候选：走旧口径（最近 N 日龙头并集）。
            # 0.8 有效决策（review_decision=True）的空池绝不回落。
            try:
                dates = [d for d in dragons_mirror.list_dragon_trade_dates(source=source)
                         if d < trade_date]
                if dates:
                    recent_dates = dates[-lookback:]
                    stale = dragons_mirror.stale_dates(recent_dates)
                    if stale:
                        if "dragons_mirror_missing_day" not in ctx["degraded"]:
                            ctx["degraded"].append("dragons_mirror_missing_day")
                        ctx["fallback_reason"] = "mirror_stale_day"
                    for d in recent_dates:
                        for dr in dragons_mirror.get_dragons(d, source=source):
                            code = dr.get("code")
                            if not code:
                                continue
                            name = dr.get("name") or ""
                            if code not in by_code or name:
                                by_code[code] = name
                    if ctx.get("fallback_reason") is None and pool_mode == "prep":
                        ctx["fallback_reason"] = "pool_unavailable"
                elif pool_mode == "legacy":
                    return AuctionOutcome.error({"error": "最近 N 日无龙头，无需采集"})
            except Exception as exc:
                ctx["degraded"].append(
                    f"dragons_mirror_unavailable: {type(exc).__name__}: {exc}")
                if ctx.get("fallback_reason") is None:
                    ctx["fallback_reason"] = "mirror_read_error"
                if pool_mode == "legacy":
                    return AuctionOutcome.error(
                        {"error": f"龙头镜像读取失败：{type(exc).__name__}: {exc}"})

        request_key, request_doc = batch_mod.effective_request_key(
            trade_date=trade_date, source=source, pool_mode=pool_mode,
            days_arg=days_arg, by_code=by_code, ctx=ctx, mode="collect")
        request_doc = {
            **request_doc,
            "prep_snapshot_date": ctx.get("prep_snapshot_date"),
            "prep_dependency_date": prep_dep,
            "prep_snapshot_digest": prep_digest,
        }

        def _current_prep_digest():
            if not prep_dep:
                return None
            try:
                snap = assets_db.get_prep_snapshot(prep_dep, source=source)
            except Exception:
                snap = None
            return batch_mod.prep_snapshot_digest(snap)

        def _prep_guard():
            if not prep_dep:
                return contextlib.nullcontext()
            return resource_lock("prep_input", prep_dep, shared=True, root=root)


        # 锁内复查：相同有效请求已有可核验完整批次 -> 复用结果（不重复采集）。
        latest_now = None
        try:
            latest_now = assets_db.latest_auction_run(
                trade_date, source, readonly=True)
        except Exception:
            latest_now = None
        allow_reuse = not force
        if force and latest_now is not None:
            now_id = int(latest_now.get("id") or 0)
            if now_id > before_id or (now_id == before_id
                                      and before_status == "running"):
                allow_reuse = True
        if allow_reuse:
            try:
                current = assets_db.get_current_auction_batch(
                    trade_date, source=source, request_key=request_key,
                    mode="collect")
            except Exception:
                current = None
            if current and current.get("complete"):
                reused = _outcome_from_batch_run(current)
                if reused is not None:
                    return reused

        latest_now_id = int((latest_now or {}).get("id") or 0)
        concurrent_wait = bool(
            before_status == "running" or latest_now_id > before_id)
        prior_failed: list = []
        if (concurrent_wait and isinstance(latest_now, dict)
                and latest_now.get("request_key") == request_key
                and latest_now.get("status") in ("failed", "partial")):
            prior_failed = list(latest_now.get("failed") or [])
            failure_info = latest_now.get("failure") or latest_now.get(
                "failure_info")
            if isinstance(failure_info, dict) and isinstance(
                    failure_info.get("failed"), list):
                prior_failed = prior_failed or list(failure_info["failed"])

        if not by_code:
            ignore_reasons = ctx.get("ignore_reasons") or []
            empty_pool = {
                "source": ctx.get("pool_source"),
                "fallback_reason": ctx.get("fallback_reason"),
                "snapshot_date": ctx.get("prep_snapshot_date"),
                "candidate_codes": 0,
            }
            payload = {
                "ok": True, "mode": "collect", "trade_date": trade_date,
                "source": source,
                "pool_source": ctx.get("pool_source"),
                "fallback_reason": ctx.get("fallback_reason"),
                "prep_snapshot_date": ctx.get("prep_snapshot_date"),
                "prep_unavailable_reason": ctx.get("prep_unavailable_reason"),
                "pool_empty": True, "candidate_codes": 0,
                "recommended_count": ctx.get("recommended_count", 0),
                "ignore_reason_count": len(ignore_reasons),
                "ignore_reason_samples": ignore_reasons[:3],
                "prep_degraded": bool(ctx.get("prep_degraded")),
                "days_ignored": days_ignored,
                "message": "prep 与 legacy 均无可用候选，本次不采集竞价数据",
                "strategy_context": build_strategy_context(
                    trade_date, mode="collect", evaluations=[], names={},
                    failed=[], empty=[], candidate_codes=[], pool=empty_pool,
                    empty_reason="pool_empty"),
            }
            if ctx.get("prep_degraded"):
                warnings.append("⚠️ 本次未采集竞价原始资产（不可再生），可能因 prep 数据降级，"
                                "请先补跑 prep")
            # 空池是合法无操作：不因空池查询在旧库/空数据目录里创建 assets.db。
            if not Path(assets_db.ASSETS_DB_PATH).exists():
                return AuctionOutcome(payload=payload, exit_code=0,
                                      render_names={}, mode="empty",
                                      warnings=warnings)
            run = assets_db.begin_auction_run(
                trade_date=trade_date, source=source, mode="collect",
                request_key=request_key, request=request_doc,
                candidate_codes=[], input_digest=batch_mod.input_digest([]))
            run_update = {
                "batch_id": run["batch_id"],
                "status": "success",
                "candidate_codes": [], "saved": [], "empty": [], "failed": [],
                "quote_missing": [],
                "failure_info": {"reason": "pool_empty"},
                "snapshot_saved_count": 0,
                "snapshot_ok": True,
                "snapshot_digest": assets_db.auction_snapshot_digest_for_payloads({}),
                "publish_error": None,
                "empty_pool": True,
                "exit_code": 0,
                "result_mode": "empty",
                "result_payload": payload,
                "render_names": {},
                "warnings": warnings,
                "finished_at": assets_db._run_timestamp(),
            }
            try:
                with _prep_guard():
                    if prep_dep and _current_prep_digest() != prep_digest:
                        raise RuntimeError("prep_input_changed_during_collection")
                    _call_replace_with_run_update(
                        trade_date, {}, source, run_update, clear=True)
            except Exception as exc:
                payload_error = f"{type(exc).__name__}: {exc}"
                fields = dict(run_update)
                batch_id = fields.pop("batch_id")
                fields.update({"status": "failed", "snapshot_ok": False,
                               "publish_error": payload_error,
                               "snapshot_digest": None, "exit_code": 1})
                assets_db.finish_auction_run(batch_id, **fields)
                return AuctionOutcome.error({
                    "ok": False, "mode": "collect", "trade_date": trade_date,
                    "error": f"空池快照清理失败: {payload_error}"})
            outcome = AuctionOutcome(payload=payload, exit_code=0,
                                     render_names={}, mode="empty",
                                     warnings=warnings)
            outcome.batch = {
                "batch_id": run["batch_id"], "status": "success",
                "complete": True, "empty_pool": True,
                "failed_count": 0, "empty_count": 0,
                "quote_missing_count": 0,
                "request_key": request_key, "mode": "collect",
                "snapshot_digest": run_update["snapshot_digest"],
            }
            return outcome

        codes = sorted(by_code)
        run = assets_db.begin_auction_run(
            trade_date=trade_date, source=source, mode="collect",
            request_key=request_key, request=request_doc,
            candidate_codes=codes, input_digest="")

        def _abort_run(reason: str, *, cancelled: bool = False):
            try:
                assets_db.finish_auction_run(
                    run["batch_id"], status="failed",
                    failure_info={"reason": reason},
                    exit_code=1, result_mode="collect",
                    finished_at=assets_db._run_timestamp())
            except Exception:
                pass
            if cancelled:
                raise _cancelled_error(trade_date)

        try:
            # 行情整批获取（TDX 主、tencent 兜底），绝不逐股请求
            quote_map, quote_report = _fetch_auction_quotes(codes, resolved_services)

            saved, empty, failed, run_assets = [], [], [], []
            for code in codes:
                if is_cancelled(cancel):
                    _abort_run("cancelled", cancelled=True)
                try:
                    items = get_auction(code, services=resolved_services)
                except Exception as exc:
                    failed.append({"code": code, "stage": "auction",
                                   "error": f"{type(exc).__name__}: {exc}"})
                    continue
                if not items:
                    empty.append(code)
                    continue

                raw_quote = quote_map.get(code)
                try:
                    quote_payload = quote_to_payload(raw_quote)
                except Exception as exc:
                    failed.append({"code": code, "stage": "quote",
                                   "error": f"{type(exc).__name__}: {exc}"})
                    quote_payload = None

                try:
                    assets_db.save_auction_asset(
                        trade_date, code, by_code[code], items,
                        quote=quote_payload)
                except Exception as exc:   # 单股失败不中断整批（原始资产逐日积累）
                    failed.append({"code": code, "stage": "asset",
                                   "error": f"{type(exc).__name__}: {exc}"})
                    continue

                # M2：评分输入与落库同源（payload 往返），保证采集与重算一致
                try:
                    score_quote = quote_from_payload(quote_payload)
                except Exception as exc:
                    failed.append({"code": code, "stage": "quote",
                                   "error": f"{type(exc).__name__}: {exc}"})
                    score_quote = None

                saved.append({"code": code, "name": by_code[code], "n": len(items)})
                run_assets.append({"code": code, "items": items,
                                   "quote": score_quote})

            if is_cancelled(cancel):
                _abort_run("cancelled", cancelled=True)

            # 评分输入 = 该日全部已存资产（含同日早前批次）
            asset_read_error = None
            try:
                persisted = assets_db.list_auction_assets(trade_date)
            except Exception as exc:
                persisted = None
                asset_read_error = f"{type(exc).__name__}: {exc}"
                failed.append({"code": None, "stage": "asset_read",
                               "error": asset_read_error})

            score_inputs, quote_missing = [], []
            if persisted is None:
                score_inputs = run_assets
            else:
                for asset in persisted:
                    code = asset["code"]
                    if asset.get("items_error"):
                        failed.append({"code": code, "stage": "asset",
                                       "error": asset["items_error"]})
                        continue
                    if asset.get("quote_error"):
                        failed.append({"code": code, "stage": "quote",
                                       "error": asset["quote_error"]})
                        continue
                    if not asset.get("items"):
                        continue
                    try:
                        score_quote = quote_from_payload(asset.get("quote"))
                    except Exception as exc:
                        failed.append({"code": code, "stage": "quote",
                                       "error": f"{type(exc).__name__}: {exc}"})
                        continue
                    if asset.get("quote") is None:
                        quote_missing.append(code)
                    score_inputs.append({"code": code, "items": asset["items"],
                                         "quote": score_quote})

            digest_assets = []
            for asset in score_inputs:
                raw_quote = asset.get("quote")
                try:
                    quote_payload = (quote_to_payload(raw_quote)
                                     if raw_quote is not None else None)
                except Exception:
                    quote_payload = raw_quote
                digest_assets.append({
                    "code": asset.get("code"),
                    "items": asset.get("items"),
                    "quote": quote_payload,
                })
            input_hash = batch_mod.input_digest(digest_assets)

            opening_by_code, opening_report = _collect_opening_prints(
                trade_date, codes, calendar_dates, quote_map, resolved_services,
                warnings)
            if is_cancelled(cancel):
                _abort_run("cancelled", cancelled=True)
            payloads, score_failures, summaries, evaluations = _score_inputs(
                assets_db, trade_date, score_inputs, by_code, persisted, saved,
                warnings, opening_by_code=opening_by_code)
            failed.extend(score_failures)

            # 并发失败传递给等待方：本轮也失败时合并先前失败标的与原因（去重）。
            tentative_bad = bool(failed or empty or quote_missing
                                 or asset_read_error or not payloads)
            if tentative_bad and prior_failed:
                import json as _json
                seen = {_json.dumps(item, ensure_ascii=False, sort_keys=True,
                                    default=str) for item in failed}
                for item in prior_failed:
                    key = _json.dumps(item, ensure_ascii=False, sort_keys=True,
                                      default=str)
                    if key not in seen:
                        seen.add(key)
                        failed.append(item)

            names = _render_names(by_code, persisted, saved)
            strategy_context = build_strategy_context(
                trade_date, mode="collect", evaluations=evaluations, names=names,
                failed=failed, empty=empty, candidate_codes=codes,
                pool={"source": ctx.get("pool_source"),
                      "fallback_reason": ctx.get("fallback_reason"),
                      "snapshot_date": ctx.get("prep_snapshot_date"),
                      "candidate_codes": len(codes)})

            expected_saved = len(payloads) if payloads else 0
            # 保持既有 payload 契约：行情降级/空盘口不算 payload 失败（证据层单独
            # 标 partial/failed，阻止交易前置把缺失当成功复用）。
            expected_snapshot_ok = (len(payloads) > 0
                                    or (not saved and not failed))
            ok = not failed and expected_snapshot_ok
            if saved and not expected_snapshot_ok:
                warnings.append(
                    "⚠️ 竞价原始资产已写入，但快照未产出；请检查 failed/snapshot_error")
            snapshot_digest = (
                assets_db.auction_snapshot_digest_for_payloads(payloads)
                if payloads else None)
            payload = {
                "ok": ok,
                "mode": "collect",
                "trade_date": trade_date,
                "source": source,
                "pool_source": ctx.get("pool_source"),
                "fallback_reason": ctx.get("fallback_reason"),
                "prep_snapshot_date": ctx.get("prep_snapshot_date"),
                "prep_unavailable_reason": ctx.get("prep_unavailable_reason"),
                "recommended_count": ctx.get("recommended_count", 0),
                "days_ignored": days_ignored,
                "lookback_dates": recent_dates,
                "candidate_codes": len(codes),
                "saved_count": len(saved),
                "saved": saved,
                "empty": empty,
                "failed": failed,
                "quote": quote_report,
                "quote_missing": quote_missing,
                "asset_read_error": asset_read_error,
                "scored_count": len(payloads),
                "snapshot_saved_count": expected_saved,
                "snapshot_ok": expected_snapshot_ok,
                "snapshot_skipped": None if payloads else "no_payloads",
                "snapshot_error": None,
                "snapshots": [summaries[c] for c in sorted(summaries)],
                "opening_prints": opening_report,
                "strategy_context": strategy_context,
            }
            exit_code = 1 if (len(saved) == 0 and (failed or asset_read_error)) else 0
            incomplete = bool(failed or empty or quote_missing or asset_read_error
                              or not payloads)
            if payloads:
                status = "failed" if not expected_snapshot_ok else (
                    "partial" if incomplete else "success")
            else:
                status = "failed" if incomplete else "success"

            failure_info = {
                "failed": failed,
                "empty": empty,
                "quote_missing": quote_missing,
                "asset_read_error": asset_read_error,
                "snapshot_error": None,
                "snapshot_skipped": payload["snapshot_skipped"],
            }
            run_update = {
                "batch_id": run["batch_id"],
                "status": status,
                "candidate_codes": codes,
                "saved": saved,
                "empty": empty,
                "failed": failed,
                "quote_missing": quote_missing,
                "failure_info": failure_info,
                "snapshot_saved_count": expected_saved,
                "snapshot_ok": expected_snapshot_ok,
                "snapshot_digest": snapshot_digest,
                "publish_error": None,
                "empty_pool": False,
                "exit_code": exit_code,
                "result_mode": "collect",
                "result_payload": payload,
                "render_names": names,
                "warnings": warnings,
                "input_digest": input_hash,
                "finished_at": assets_db._run_timestamp(),
            }
            if payloads:
                try:
                    with _prep_guard():
                        if prep_dep and _current_prep_digest() != prep_digest:
                            raise RuntimeError("prep_input_changed_during_collection")
                        _call_replace_with_run_update(
                            trade_date, payloads, source, run_update)
                except Exception as exc:
                    snapshot_error = f"{type(exc).__name__}: {exc}"
                    status = "failed"
                    warnings.append(
                        "⚠️ 竞价原始资产已写入，但快照未产出；请检查 failed/snapshot_error")
                    payload["snapshot_saved_count"] = 0
                    payload["snapshot_ok"] = False
                    payload["snapshot_error"] = snapshot_error
                    payload["ok"] = False
                    exit_code = 1 if (len(saved) == 0 and (failed or snapshot_error)) else 0
                    failure_info = {
                        **failure_info, "snapshot_error": snapshot_error,
                    }
                    failed_fields = dict(run_update)
                    batch_id = failed_fields.pop("batch_id")
                    failed_fields.update({
                        "status": "failed",
                        "snapshot_saved_count": 0,
                        "snapshot_ok": False,
                        "snapshot_digest": None,
                        "publish_error": snapshot_error,
                        "failure_info": failure_info,
                        "exit_code": exit_code,
                        "result_payload": payload,
                        "warnings": warnings,
                        "finished_at": assets_db._run_timestamp(),
                    })
                    assets_db.finish_auction_run(batch_id, **failed_fields)
            else:
                fields = dict(run_update)
                batch_id = fields.pop("batch_id")
                assets_db.finish_auction_run(batch_id, **fields)

            outcome = AuctionOutcome(
                payload=payload, exit_code=exit_code, render_names=names,
                mode="collect", warnings=warnings)
            outcome.batch = {
                "batch_id": run["batch_id"], "status": status,
                "complete": status == "success" and expected_snapshot_ok,
                "failed_count": len(failed), "empty_count": len(empty),
                "quote_missing_count": len(quote_missing),
                "request_key": request_key, "mode": "collect",
                "snapshot_digest": snapshot_digest,
            }
            return outcome
        except Exception as exc:
            if exc.__class__.__name__ == "ResourceLockCancelled":
                _abort_run("cancelled", cancelled=True)
            _abort_run(f"{type(exc).__name__}: {exc}")
            raise
