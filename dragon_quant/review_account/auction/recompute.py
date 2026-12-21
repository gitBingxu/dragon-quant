"""集合竞价离线重算 — 只用已存原始资产重算快照（零 provider、零网络）。"""

from __future__ import annotations

from datetime import timedelta, timezone

from dragon_quant.infra import clock
from dragon_quant.review_account.auction.context import build_strategy_context
from dragon_quant.review_account.auction.dates import _parse_auction_date, _today
from dragon_quant.review_account.auction.scoring import evaluate_batch
from dragon_quant.review_account.auction.types import AuctionOutcome


def run_auction_recompute(raw_date: str, *, services=None,
                          today: str | None = None) -> AuctionOutcome:
    """用已存原始资产重算某日竞价快照（不触网、不构造 provider）。

    ``services`` 仅为签名对称保留，本函数从不读取它；``today`` 供命令层沿用
    既有 ``_resolve_trade_date`` patch 点，缺省时使用 Asia/Shanghai 当前日期。
    """
    from dragon_quant.infra.assets import db as assets_db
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
        return AuctionOutcome.error(
            {"ok": False, "mode": "recompute", "trade_date": trade_date,
             "asset_count": len(assets), "skipped_empty": skipped_empty,
             "failed": failed,
             "error": "无可计算资产（items 全为空或行情 payload 全部损坏）"})

    names = {asset["code"]: (asset.get("name") or "") for asset in assets}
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
        saved = assets_db.replace_auction_snapshots(trade_date, payloads, source="v2")
    except Exception as exc:
        return AuctionOutcome.error(
            {"ok": False, "mode": "recompute", "trade_date": trade_date,
             "error": f"快照写入失败: {type(exc).__name__}: {exc}"})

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
        "snapshot_saved_count": saved,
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
    return AuctionOutcome(payload=payload, exit_code=0, render_names=names,
                          mode="recompute")
