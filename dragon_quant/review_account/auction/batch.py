"""竞价批次身份/摘要 helpers（SingleFlight 与证据核验共用纯函数）。"""

from __future__ import annotations

import hashlib
import json
from typing import Iterable, Optional


def prep_snapshot_digest(snapshot) -> Optional[str]:
    """稳定相关输入摘要：T-1 prep 快照内容（同日期内容变化即可感知）。"""
    if not isinstance(snapshot, dict):
        return None
    try:
        raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                         default=str).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(raw).hexdigest()


def _canonical(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def effective_request_key(
    *,
    trade_date: str,
    source: str,
    pool_mode: str,
    days_arg,
    by_code: dict,
    ctx: dict,
    mode: str = "collect",
) -> tuple[str, dict]:
    """有效请求身份（候选/池/回看语义/prep 血缘）；不同请求不可复用证据。"""
    pool_source = (ctx or {}).get("pool_source")
    # --days 仅在 legacy 生效；prep 成功路径的 days_ignored 不应让相同请求失配。
    effective_days = None if (pool_source == "prep" and pool_mode == "prep") else days_arg
    candidates = [[str(code), str((by_code or {}).get(code) or "")]
                  for code in sorted((by_code or {}))]
    prep_lineage = {
        "prep_snapshot_date": (ctx or {}).get("prep_snapshot_date"),
        "prep_dependency_date": (ctx or {}).get("prep_dependency_date"),
        "prep_snapshot_digest": (ctx or {}).get("prep_snapshot_digest"),
        "prep_unavailable_reason": (ctx or {}).get("prep_unavailable_reason"),
        "review_decision": bool((ctx or {}).get("review_decision")),
        "prep_degraded": bool((ctx or {}).get("prep_degraded")),
        "degraded": sorted(str(item) for item in ((ctx or {}).get("degraded") or [])),
        "ignore_reasons": sorted(str(item) for item in
                                 ((ctx or {}).get("ignore_reasons") or [])),
        "fallback_reason": (ctx or {}).get("fallback_reason"),
    }
    request = {
        "trade_date": trade_date,
        "source": source,
        "mode": mode,
        "pool": pool_mode,
        "pool_source": pool_source,
        "days": effective_days,
        "candidates": candidates,
        "prep_lineage": prep_lineage,
    }
    raw = _canonical(request).encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), request


def input_digest(assets: Optional[Iterable[dict]]) -> str:
    """可验证输入依据摘要（评分输入/原始资产的规范化 JSON 哈希）。"""
    normalized = []
    for asset in assets or []:
        if not isinstance(asset, dict):
            continue
        item = {
            "code": str(asset.get("code") or ""),
            "items": asset.get("items"),
            "quote": asset.get("quote"),
            "items_error": asset.get("items_error"),
            "quote_error": asset.get("quote_error"),
        }
        normalized.append(item)
    normalized.sort(key=lambda row: row["code"])
    return hashlib.sha256(_canonical(normalized).encode("utf-8")).hexdigest()


def digest_text(text: Optional[str]) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()
