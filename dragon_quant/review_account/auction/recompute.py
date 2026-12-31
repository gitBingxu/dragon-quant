"""集合竞价离线重算 — 只用已存原始资产重算快照（零 provider、零网络）。"""

from __future__ import annotations

import inspect
from datetime import timedelta, timezone

from dragon_quant.infra import clock
from dragon_quant.review_account.auction.context import build_strategy_context
from dragon_quant.review_account.auction.dates import _parse_auction_date, _today
from dragon_quant.review_account.auction.scoring import evaluate_batch
from dragon_quant.review_account.auction.types import AuctionOutcome


def _accepts_replace_kwargs(fn) -> bool:
    target = getattr(fn, "side_effect", None)
    inspect_target = target if callable(target) else fn
    try:
        params = inspect.signature(inspect_target).parameters
    except (TypeError, ValueError):
        return False
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return "run_update" in params


def _publish_recompute_snapshots(trade_date, payloads, run_update):
    """发布快照 + 批次终态；测试替身按旧签名兼容回退（不 import collect）。"""
    from dragon_quant.infra.assets import db as assets_db

    if _accepts_replace_kwargs(assets_db.replace_auction_snapshots):
        return assets_db.replace_auction_snapshots(
            trade_date, payloads, source="v2", run_update=run_update)
    saved = assets_db.replace_auction_snapshots(
        trade_date, payloads, source="v2")
    fields = dict(run_update)
    batch_id = fields.pop("batch_id", None)
    if batch_id:
        assets_db.finish_auction_run(batch_id, **fields)
    return saved


def run_auction_recompute(raw_date: str, *, services=None,
                          today: str | None = None) -> AuctionOutcome:
    """用已存原始资产重算某日竞价快照（不触网、不构造 provider）。

    ``services`` 仅为签名对称保留，本函数从不读取它；``today`` 供命令层沿用
    既有 ``_resolve_trade_date`` patch 点，缺省时使用 Asia/Shanghai 当前日期。

    与采集共用同日 ``auction_v2`` 锁（串行、不联网）；开批即令旧证据失效，
    快照整日替换与终态同一短事务；任何失败/行情缺失/空资产都记录在批次证据中。
    """
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.storage.resource_locks import (
        multiple_resource_locks, resource_lock,
    )
    from dragon_quant.review_account.auction import batch as batch_mod
    from dragon_quant.review_account.auction.serialize import quote_from_payload

    try:
        trade_date = _parse_auction_date(raw_date)
    except ValueError as exc:
        return AuctionOutcome.error({"ok": False, "mode": "recompute",
                                     "trade_date": raw_date, "error": str(exc)})

    current = today or _today()
    if trade_date > current:
        return AuctionOutcome.error(
            {"ok": False, "mode": "recompute", "trade_date": trade_date,
             "error": f"未来日期不可重算: {trade_date} > {current}"})

    # 轻量只读预检：无资产时保持既有错误通道且不创建锁文件/批次。
    try:
        pre_assets = assets_db.list_auction_assets(trade_date)
    except Exception as exc:
        return AuctionOutcome.error(
            {"ok": False, "mode": "recompute", "trade_date": trade_date,
             "error": f"读取竞价原始资产失败: {type(exc).__name__}: {exc}"})
    if not pre_assets:
        return AuctionOutcome.error(
            {"ok": False, "mode": "recompute", "trade_date": trade_date,
             "error": f"{trade_date} 无竞价原始资产，无法重算"})

    root = assets_db._assets_resource_root()
    # 与 collected 竞价共用 derived_guard 共享（purge-derived 独占等待），
    # 防止清理已删 T-1 快照期间发布过期成功；标重算仍不能冒充采集 mode。
    with multiple_resource_locks([
            ("derived_guard", "global", True),
            ("auction_v2", trade_date, False),
    ], root=root):
        # 锁内复查：等待期间资产可能已被并发采集/恢复更新。
        try:
            assets = assets_db.list_auction_assets(trade_date)
        except Exception as exc:
            return AuctionOutcome.error(
                {"ok": False, "mode": "recompute", "trade_date": trade_date,
                 "error": f"读取竞价原始资产失败: {type(exc).__name__}: {exc}"})
        if not assets:
            return AuctionOutcome.error(
                {"ok": False, "mode": "recompute", "trade_date": trade_date,
                 "error": f"{trade_date} 无竞价原始资产，无法重算"})

        names = {asset["code"]: (asset.get("name") or "") for asset in assets}
        request_key, request_doc = batch_mod.effective_request_key(
            trade_date=trade_date, source="v2", pool_mode="recompute",
            days_arg=None, by_code=names,
            ctx={"pool_source": "recompute", "prep_snapshot_date": None},
            mode="recompute")
        request_doc = {
            **request_doc,
            "candidate_codes": sorted(names),
        }
        input_hash = batch_mod.input_digest(assets)
        run = assets_db.begin_auction_run(
            trade_date=trade_date, source="v2", mode="recompute",
            request_key=request_key, request=request_doc,
            input_digest=input_hash, candidate_codes=sorted(names))

        def _finish_failed(reason: str):
            try:
                assets_db.finish_auction_run(
                    run["batch_id"], status="failed",
                    failure_info={"reason": reason},
                    exit_code=1, result_mode="recompute",
                    input_digest=input_hash,
                    finished_at=assets_db._run_timestamp())
            except Exception:
                pass

        usable, skipped_empty, failed, quote_missing = [], [], [], []
        for asset in assets:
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
                skipped_empty.append(code)
                continue
            raw_quote = asset.get("quote")
            try:
                quote = quote_from_payload(raw_quote)
            except Exception as exc:          # 有 quote_json 但损坏 → 单独计失败
                failed.append({"code": code, "stage": "quote",
                               "error": f"{type(exc).__name__}: {exc}"})
                continue
            if raw_quote is None:
                quote_missing.append(code)
            usable.append({"code": code, "items": asset["items"], "quote": quote})

        if not usable:
            _finish_failed("no_usable_assets")
            return AuctionOutcome.error(
                {"ok": False, "mode": "recompute", "trade_date": trade_date,
                 "asset_count": len(assets), "skipped_empty": skipped_empty,
                 "failed": failed,
                 "error": "无可计算资产（items 全为空或行情 payload 全部损坏）"})

        history = {}
        try:
            history = assets_db.list_auction_history(
                trade_date, codes=[asset["code"] for asset in usable], limit=5) or {}
        except Exception:
            history = {}

        # 真实 opening print 只读存量证据（零网络；缓存命中/重算不触网）。
        opening_by_code: dict = {}
        opening_report: dict = {}
        try:
            from dragon_quant.review_account import opening_evidence as oe

            codes = [asset["code"] for asset in usable]
            local_days = oe.local_trade_dates()
            prior = oe.strict_prior_trade_dates(trade_date, local_days, 5)
            official = {
                asset["code"]: getattr(asset.get("quote"), "open_px", None)
                for asset in usable
            }
            opening_by_code = oe.ratios_for_codes(
                trade_date, codes, prior, official_open_by_code=official,
                calendar=local_days, calendar_authoritative=False)
            opening_report = {
                "prior_trade_dates": prior,
                "coverage": oe.coverage_summary(opening_by_code),
            }
        except Exception:
            opening_by_code = {}
            opening_report = {"degraded": ["opening_print_recompute_failed"]}
        # 历史重算回顾 provenance：报告与快照共享实际重算时间。
        opening_report["reconstructed"] = {
            "at": clock.now(timezone(timedelta(hours=8))).isoformat(
                timespec="seconds"),
            "reason": "auction_recompute",
            "retrospective": True,
            "source": "local_assets",
            "conditions": "zero_network_historical_replay",
        }

        payloads, score_failures, summaries, evaluations = evaluate_batch(
            usable, history=history, names=names,
            opening_by_code=opening_by_code)
        failed.extend(score_failures)
        if not payloads:
            _finish_failed("scoring_failed")
            return AuctionOutcome.error(
                {"ok": False, "mode": "recompute", "trade_date": trade_date,
                 "asset_count": len(assets), "usable_count": len(usable),
                 "skipped_empty": skipped_empty, "quote_missing": quote_missing,
                 "failed": failed, "error": "全部评分/序列化失败，快照未写入"})

        try:
            previous = {
                row["code"]: row for row in assets_db.list_auction_snapshots(
                    trade_date, source="v2", with_meta=True, readonly=True)
            }
            for code, analysis in payloads.items():
                old = previous.get(code, {})
                old_reconstruction = old.get("reconstructed")
                original_created_at = (
                    old_reconstruction.get("original_created_at")
                    if isinstance(old_reconstruction, dict) else old.get("created_at"))
                analysis["reconstructed"] = {
                    **opening_report["reconstructed"],
                    "original_created_at": original_created_at,
                }
        except Exception as exc:
            _finish_failed(f"read_previous_failed: {type(exc).__name__}: {exc}")
            return AuctionOutcome.error(
                {"ok": False, "mode": "recompute", "trade_date": trade_date,
                 "error": f"快照写入失败: {type(exc).__name__}: {exc}"})

        skipped_or_missing = bool(failed or quote_missing or skipped_empty)
        status = "partial" if skipped_or_missing else "success"
        snapshot_digest = assets_db.auction_snapshot_digest_for_payloads(payloads)
        payload = {
            "ok": not failed,
            "mode": "recompute",
            "trade_date": trade_date,
            "source": "v2",
            "asset_count": len(assets),
            "usable_count": len(usable),
            "skipped_empty": skipped_empty,
            "quote_missing": quote_missing,
            "scored_count": len(payloads),
            "snapshot_saved_count": len(payloads),
            "snapshot_ok": True,
            "snapshot_skipped": None,
            "snapshot_error": None,
            "failed": failed,
            "snapshots": [summaries[c] for c in sorted(summaries)],
            "opening_prints": opening_report,
            "strategy_context": build_strategy_context(
                trade_date, mode="recompute", evaluations=evaluations, names=names,
                failed=failed, empty=skipped_empty),
        }
        failure_info = {
            "failed": failed,
            "empty": list(skipped_empty),
            "quote_missing": quote_missing,
            "snapshot_error": None,
        }
        run_update = {
            "batch_id": run["batch_id"],
            "status": status,
            "candidate_codes": sorted(names),
            "saved": [{"code": code, "name": names.get(code, "")}
                      for code in sorted(payloads)],
            "empty": list(skipped_empty),
            "failed": failed,
            "quote_missing": quote_missing,
            "failure_info": failure_info,
            "snapshot_saved_count": len(payloads),
            "snapshot_ok": True,
            "snapshot_digest": snapshot_digest,
            "publish_error": None,
            "empty_pool": False,
            "exit_code": 0,
            "result_mode": "recompute",
            "result_payload": payload,
            "render_names": names,
            "warnings": [],
            "input_digest": input_hash,
            "finished_at": assets_db._run_timestamp(),
        }
        try:
            _publish_recompute_snapshots(
                trade_date, payloads, run_update)
        except Exception as exc:
            error_text = f"快照写入失败: {type(exc).__name__}: {exc}"
            fields = dict(run_update)
            batch_id = fields.pop("batch_id")
            fields.update({
                "status": "failed",
                "snapshot_saved_count": 0,
                "snapshot_ok": False,
                "snapshot_digest": None,
                "publish_error": error_text,
                "failure_info": {**failure_info, "snapshot_error": error_text},
                "exit_code": 1,
                "result_payload": payload,
                "finished_at": assets_db._run_timestamp(),
            })
            assets_db.finish_auction_run(batch_id, **fields)
            return AuctionOutcome.error(
                {"ok": False, "mode": "recompute", "trade_date": trade_date,
                 "error": error_text})

        outcome = AuctionOutcome(payload=payload, exit_code=0,
                                 render_names=names, mode="recompute")
        outcome.batch = {
            "batch_id": run["batch_id"], "status": status,
            "complete": status == "success",
            "failed_count": len(failed),
            "empty_count": len(skipped_empty),
            "quote_missing_count": len(quote_missing),
        }
        return outcome
