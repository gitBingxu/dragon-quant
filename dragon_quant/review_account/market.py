from __future__ import annotations

from datetime import datetime, timedelta
import math
from typing import Optional
from zoneinfo import ZoneInfo

from dragon_quant.infra.models import KBar
from dragon_quant import native_bridge
from dragon_quant.review_account.indicators import (
    enrich_daily_klines,
    is_tradable_daily_bar as is_tradable_daily_bar,
)
from dragon_quant.review_account.candidate_view import (
    is_review_eligible, project_candidates,
)
from dragon_quant.review_account.strategy.priority import (
    PREP_RECOMMENDED, auction_state, prep_state, ranking_mode,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")

_REVIEW_SNAPSHOT_VERSION = 0.8


def _snapshot_version(value) -> Optional[float]:
    """快照版本 → 数值；缺失/非法 → None（按 <=0.7 历史分支处理）。"""

    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _review_decision_branch(snap: dict, day: str, ctx: dict,
                            snapshot_date: Optional[str],
                            *,
                            include_all_review_candidates: bool = False,
                            ) -> tuple[list[dict], dict[str, dict], bool]:
    """0.8 分支：默认 ``eligible ∧ position>0``；auction 可传 ``True`` 取主集合全部。

    ``include_all_review_candidates=True`` 时池 = ``review_candidates`` 中所有
    ``code`` 为非空字符串的条目（含 ``position_pct=0/null``、
    ``eligibility=not_qualified/unknown``），**不含** ``project_candidates`` 为
    ``review_max_codes`` 截断补齐的 raw-only 行。``recommended_count`` 两种模式下
    都表示 prep 实际推荐只数（``eligible ∧ position>0``），与池大小解耦。

    返回 ``(pool, verdict_map, has_review_decision)``。**有效决策的空池不回落
    legacy**：``has_review_decision=True`` 时调用方必须尊重空池（第二套算法
    重新给推荐会破坏唯一权威）。只有快照缺 ``review_candidates``（损坏/disabled）
    才标 ``review_missing``，同样不回落。
    """

    raw = snap.get("candidates")
    raw = [c for c in raw if isinstance(c, dict) and c.get("code")] \
        if isinstance(raw, list) else []
    review_candidates = snap.get("review_candidates")
    if not isinstance(review_candidates, list):
        ctx["pool_source"] = "prep"
        ctx["fallback_reason"] = "review_missing"
        return [], {}, True

    views = project_candidates(review_candidates, raw, day)
    views = [view for view in views if isinstance(view, dict) and view.get("code")]
    verdict_map = {view["code"]: view for view in views}
    recommended = [view for view in views if is_review_eligible(view)]
    ctx["pool_source"] = "prep"
    ctx["recommended_count"] = len(recommended)
    if include_all_review_candidates:
        # 主集合判定与 project_candidates 同源：非空字符串 code；raw-only 补齐行
        # 不在 review_candidates 中，因此被排除。
        codes = {item.get("code") for item in review_candidates
                 if isinstance(item, dict)
                 and isinstance(item.get("code"), str) and item["code"]}
        pool = [view for view in views if view.get("code") in codes]
        ctx["filtered_ignore"] = 0        # 完整池没有剔除
        ctx["ignore_reasons"] = []
    else:
        pool = recommended
        ctx["filtered_ignore"] = sum(
            1 for item in review_candidates
            if isinstance(item, dict) and item.get("position_pct") == 0)
        ctx["ignore_reasons"] = [
            view.get("ignore_reason") for view in views
            if not is_review_eligible(view) and view.get("ignore_reason")
        ]
    if pool:
        ctx["fallback_reason"] = None
    elif include_all_review_candidates:
        ctx["fallback_reason"] = "no_eligible"   # 无有效 code 条目可采
    elif any(isinstance(item, dict) and item.get("eligibility") == "eligible"
             for item in review_candidates):
        ctx["fallback_reason"] = "all_ignored"
    else:
        ctx["fallback_reason"] = "no_eligible"
    return pool, verdict_map, True


class DataCoverageError(ValueError):
    pass


def bar_is_valid(bar: KBar) -> bool:
    """单根 KBar 的基础数值/OHLC 校验（交易与缓存共用同一口径）。"""
    if not isinstance(bar, KBar):
        return False
    if not isinstance(bar.timestamp, int) or isinstance(bar.timestamp, bool) or bar.timestamp <= 0:
        return False
    values = (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount,
              bar.chg, bar.pct, bar.turnover)
    try:
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   and math.isfinite(float(v)) for v in values):
            return False
        return (float(bar.low) > 0
                and float(bar.low) <= min(float(bar.open), float(bar.close))
                <= max(float(bar.open), float(bar.close)) <= float(bar.high)
                and float(bar.volume) >= 0 and float(bar.amount) >= 0)
    except (TypeError, ValueError):
        return False


def at(day: str, clock: str) -> int:
    return int(datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=SHANGHAI).timestamp() * 1000)


def event_date(timestamp: int) -> str:
    # Identical Asia/Shanghai calendar date, avoiding per-call strftime cost.
    return datetime.fromtimestamp(timestamp / 1000, SHANGHAI).date().isoformat()


def daily_bar(history: list[KBar], day: str) -> Optional[KBar]:
    """day 当日日K行（无行 → None）。"""
    return next((b for b in history if event_date(b.timestamp) == day), None)


def last_close(history: list[KBar], day: str) -> Optional[float]:
    """day 之前最后一根日K的收盘价（停牌持仓估值用；无历史 → None）。"""
    prior = [b for b in history if event_date(b.timestamp) < day]
    return prior[-1].close if prior else None
def bar_times(day: str) -> list[int]:
    return [at(day, start) + i * 300_000 for start, count in (("09:35", 24), ("13:05", 24))
            for i in range(count)]


def candidate_dates(calendar: list[str], day: str, count: int) -> list[str]:
    return sorted(d for d in calendar if d < day)[-count:]


_FALLBACK_REASONS = {
    "missing": "no_snapshot",
    "read_error": "snapshot_read_error",
    "calendar": "calendar",
}


def prep_snapshot_for(day: str, source: str,
                      calendar: list[str] | None) -> tuple[Optional[dict], Optional[str], Optional[str]]:
    """读取 day 的严格前一交易日 T-1 的 prep 快照。

    返回 ``(snapshot, snapshot_date, unavailable_reason)``：
    - ``snapshot_date`` 是 **返回值**（T-1），入参 ``day`` 是消费交易日 T；
    - 日历缺失/不足 → ``(None, None, "calendar")``；
    - 无行 → ``(None, None, "missing")``；读取异常 → ``(None, None, "read_error")``。

    ``collect_candidates_ex``、``load_market_sentiment``、``auction`` 池共用本函数，
    禁止调用方先算 dates[-1] 再传入（会读成 T-2）。
    """
    dates = candidate_dates(calendar or [], day, 1)
    if not dates:
        return None, None, "calendar"
    snapshot_date = dates[-1]
    try:
        from dragon_quant.infra.assets import db as assets_db
        snap = assets_db.get_prep_snapshot(snapshot_date, source=source)
    except Exception:
        return None, None, "read_error"
    if not isinstance(snap, dict):
        return None, None, "missing"
    return snap, snapshot_date, None


def _prep_block(candidate: Optional[dict], source_date: Optional[str],
                state: Optional[bool]) -> dict:
    candidate = candidate if isinstance(candidate, dict) else {}
    return {
        "state": state,
        "source_date": source_date,
        "verdict": candidate.get("verdict"),
        "verdict_label": candidate.get("verdict_label"),
        "ignore_reason": candidate.get("ignore_reason"),
    }


def _auction_block(record: Optional[dict], source_date: str) -> dict:
    record = record if isinstance(record, dict) else {}
    return {
        "state": auction_state(record) if record else None,
        "loaded": bool(record),
        "source_date": source_date,
        "strength": record.get("strength"),
        "level": record.get("level"),
        "is_weak": record.get("is_weak"),
        "unverified": record.get("unverified"),
        "reject_reason": record.get("reject_reason"),
        "error": record.get("error"),
    }


def _annotate(candidate: dict, prep_block: dict, auction_block: dict) -> None:
    candidate["entry_priority"] = {
        "t": {"state": candidate.get("is_true_dragon")},
        "prep": prep_block,
        "auction": auction_block,
    }


def _default_auction_loader(day: str, source: str = "v2") -> list[dict]:
    from dragon_quant.infra.assets import db as assets_db
    return assets_db.list_auction_snapshots(day, source=source)


def collect_candidates_ex(calendar: list[str], day: str, cfg, loader,
                          auction_loader=None, factor_loader=None, *,
                          include_all_review_candidates: bool = False,
                          snapshot_loader=None, factor_model=None
                          ) -> tuple[list[dict], dict]:
    """候选池 + P/A 三值注解 + 上下文（排序模式/回退原因/降级）。

    池语义（与 auction 采集池共用）：
    - 优先 T-1 prep 快照（strict T-1）；
    - 快照缺失/读取异常/无候选/无资格（min_score/真龙）→ legacy 5 日真龙；
    - 快照有候选但推荐集（strong/light）为空 → **D7 回退 legacy**，回退池不再应用
      ignore 出池；P 仍按快照 verdict 标注（ignore→False、无该 code→None）；
    - 旧快照完全不含 verdict → 使用快照候选、P 全 Unknown（C7）。

    ``include_all_review_candidates`` 只影响 0.8 分支：``True``（仅 ``auction``
    传）时池 = ``review_candidates`` 主集合全部有效 code，含 ``position_pct=0/null``
    与 ``eligibility=not_qualified/unknown``；``recommended_count`` 仍是 prep 实际
    推荐只数。0.7 及更早、legacy 回退、pool 注解、排序、因子注解均不受影响。

    因子注解（P2）：``factor_ranking_enabled`` 关闭 → 零读取（``factor_mode="off"``）；
    开启 → ``infra.factor.decision.annotate_pool`` 按**每只候选自己的 trade_date** 读因子值，
    写 ``entry_priority.factor``，并把 ``factor_mode`` / ``factor_model`` /
    ``factor_coverage`` / ``factor_degraded`` 只增地放回 ``ctx``。读取失败或覆盖率
    不足只降级整日排序，绝不中断 buy/review-account。
    """
    source = getattr(cfg, "source", "v2")
    min_score = getattr(cfg, "min_score", 50.0)
    ranking_on = bool(getattr(cfg, "auction_ranking_enabled", False))
    veto_on = bool(getattr(cfg, "auction_veto_enabled", False))
    factor_on = bool(getattr(cfg, "factor_ranking_enabled", False))
    ctx = {
        "ranking_mode": "legacy",
        "pool_source": "legacy",
        "fallback_reason": None,
        "pool_empty": False,
        "prep_snapshot_date": None,
        "prep_unavailable_reason": None,
        "auction_ranking_enabled": ranking_on,
        "auction_veto_enabled": veto_on,
        "auction_rows": 0,
        "auction_verified_rows": 0,
        "would_veto_count": 0,
        "filtered_ignore": 0,
        "recommended_count": 0,
        "ignore_reasons": [],
        "prep_degraded": False,
        # 0.8 有效决策标记：下游（auction）据此禁止空池回落 legacy。
        "review_decision": False,
        "degraded": [],
        # 因子决策接入（只增键；关闭时保持 off/None/[]）
        "factor_mode": "off",
        "factor_model": None,
        "factor_coverage": None,
        "factor_degraded": [],
    }

    snap = snapshot_date = reason = None
    if source == "v2":
        # 实验编排可注入冻结快照（同内容/同版本），生产默认仍读活动仓储。
        loader_fn = snapshot_loader or (
            lambda target_day: prep_snapshot_for(target_day, source, calendar))
        snap, snapshot_date, reason = loader_fn(day)
    ctx["prep_snapshot_date"] = snapshot_date
    ctx["prep_unavailable_reason"] = reason

    verdict_map: dict[str, dict] = {}
    pool: Optional[list[dict]] = None
    review_decision = False
    if isinstance(snap, dict):
        # 只要快照存在就记录降级状态（含 empty_snapshot 窄路径）。
        # macro_same_day_missing 只影响复盘展示（外围期指休市/源延迟），重跑 prep 也修不好，
        # 不触发 buy/auction 的「请先补跑 prep」提示。
        sentiment = snap.get("sentiment")
        if isinstance(sentiment, dict):
            raw_degraded = sentiment.get("degraded")
            raw_degraded = raw_degraded if isinstance(raw_degraded, list) else []
            degraded = [d for d in raw_degraded if d != "macro_same_day_missing"]
            ctx["prep_degraded"] = bool(
                degraded or sentiment.get("factor_errors"))
    version = _snapshot_version(snap.get("version")) if isinstance(snap, dict) else None
    if version is not None and version >= _REVIEW_SNAPSHOT_VERSION:
        # 0.8：新六维 review 是唯一权威；默认集合 = eligible ∧ position>0，
        # auction 由 include_all_review_candidates 取主集合全部。
        # 研究消融 `prep_verdict_filter_enabled=False` 必须**实际**退回完整主集合，
        # 否则 0.8 路径下「去掉 prep 过滤」只是空标签（main R2）。
        include_all = (include_all_review_candidates
                       or not bool(getattr(cfg, "prep_verdict_filter_enabled",
                                           True)))
        pool, verdict_map, review_decision = _review_decision_branch(
            snap, day, ctx, snapshot_date,
            include_all_review_candidates=include_all)
        ctx["review_decision"] = review_decision
    elif isinstance(snap, dict) and isinstance(snap.get("candidates"), list) and snap["candidates"]:
        raw = [c for c in snap["candidates"] if isinstance(c, dict) and c.get("code")]
        verdict_map = {c["code"]: c for c in raw}
        # 诊断字段先于 eligible 判定计算：no_eligible 的空池输出也要有原因样本。
        ctx["ignore_reasons"] = [
            c.get("ignore_reason") for c in raw if c.get("verdict") == "ignore"
        ]
        eligible = [c for c in raw
                    if c.get("is_true_dragon") is not False
                    and (c.get("composite_score") or 0) >= min_score]
        if not eligible:
            ctx["fallback_reason"] = "no_eligible"
        else:
            has_verdict = any("verdict" in c for c in eligible)
            recommended = [c for c in eligible if c.get("verdict") in PREP_RECOMMENDED]
            ctx["recommended_count"] = len(recommended)
            if not has_verdict:
                pool = eligible                       # 旧快照：P=Unknown，不过滤
            elif not getattr(cfg, "prep_verdict_filter_enabled", True):
                pool = eligible                       # 消融：复现旧候选池
            elif not recommended:
                ctx["fallback_reason"] = "all_ignored"  # D7：回退 legacy
            else:
                pool = [c for c in eligible if c.get("verdict") != "ignore"]
                ctx["filtered_ignore"] = len(eligible) - len(pool)
    elif isinstance(snap, dict):
        ctx["fallback_reason"] = "empty_snapshot"
    elif source == "v2":
        ctx["fallback_reason"] = _FALLBACK_REASONS.get(reason or "missing", "no_snapshot")

    if pool is None and not review_decision:
        pool = _legacy_candidates(calendar, day, cfg, loader)
        ctx["pool_source"] = "legacy"
        for cand in pool:
            code = cand.get("code")
            snap_cand = verdict_map.get(code) if isinstance(code, str) else None
            state = prep_state(snap_cand) if snap_cand is not None else None
            _annotate(cand, _prep_block(snap_cand, snapshot_date, state),
                      _auction_block(None, day))
    elif pool is None:
        # 0.8 有效决策的空池：保留空池，不回落 legacy（唯一权威）。
        pool = []
        ctx["pool_source"] = "prep"
    else:
        ctx["pool_source"] = "prep"
        for cand in pool:
            _annotate(cand, _prep_block(cand, snapshot_date, prep_state(cand)),
                      _auction_block(None, day))

    # A 注解：任一开关开启才读取；两者皆关 → 零读取（AC8'）
    if source == "v2" and (ranking_on or veto_on):
        rows: list[dict] = []
        try:
            rows = (auction_loader or _default_auction_loader)(day, source="v2")
        except Exception as exc:
            ctx["degraded"].append(
                f"竞价快照读取失败（A 全中性）：{type(exc).__name__}: {exc}")
        row_map = {r.get("code"): r for r in (rows or [])
                   if isinstance(r, dict) and r.get("code")}
        ctx["auction_rows"] = len(row_map)
        ctx["auction_verified_rows"] = sum(
            1 for r in row_map.values() if auction_state(r) is not None)
        for cand in pool:
            block = _auction_block(row_map.get(cand.get("code")), day)
            cand.setdefault("entry_priority", {})["auction"] = block
            if block["state"] is False:
                ctx["would_veto_count"] += 1

    # 因子注解（P2）：关闭 → 零读取；开启 → 按每只候选自己的 trade_date 读因子值。
    # 任何失败只把整日排序降级，绝不中断回测/buy。
    if factor_on:
        from dragon_quant.infra.factor import decision as factor_decision
        if source != "v2":
            reason = "factor_source_not_v2: 只有 v2 池支持因子接入"
            factor_decision.annotate_degraded(
                pool, model_name=getattr(cfg, "factor_model_name",
                                         factor_decision.DEFAULT_MODEL_NAME),
                model_version=getattr(cfg, "factor_model_version", ""),
                reason=reason)
            ctx["factor_mode"] = "degraded"
            ctx["factor_degraded"] = [reason]
        else:
            result = factor_decision.annotate_pool(
                pool, decision_date=day,
                model_name=getattr(cfg, "factor_model_name",
                                   factor_decision.DEFAULT_MODEL_NAME),
                model_version=getattr(cfg, "factor_model_version", ""),
                min_coverage=getattr(cfg, "factor_min_coverage", 0.6),
                factor_loader=factor_loader, model=factor_model)
            ctx["factor_mode"] = result["factor_mode"]
            ctx["factor_model"] = result["factor_model"]
            ctx["factor_coverage"] = result["factor_coverage"]
            ctx["factor_degraded"] = list(result["factor_degraded"])

    pool = sorted(pool, key=candidate_key)
    ctx["pool_empty"] = not pool
    ctx["ranking_mode"] = ranking_mode(
        prep_snapshot_date=snapshot_date,
        auction_rows=ctx["auction_rows"],
        auction_verified_rows=ctx["auction_verified_rows"],
    )
    try:
        diag = _candidate_pool_diagnostic(
            snap=snap, snapshot_date=snapshot_date,
            version=(snap.get("version") if isinstance(snap, dict) else None),
            pool=pool, ctx=ctx, cfg=cfg, source=source, reason=reason)
        if isinstance(diag, dict):
            ctx["candidate_diagnostic"] = diag
    except Exception:  # noqa: BLE001 - 诊断旁路失败绝不影响候选/交易
        try:
            ctx["candidate_diagnostic"] = {
                "pool_source": str(ctx.get("pool_source") or "unknown"),
                "pool_empty": not pool,
                "effective_count": len(pool),
                "data_state": "unavailable",
                "prep_unavailable_reason": "diagnostic_error",
            }
        except Exception:  # noqa: BLE001
            pass
    return pool, ctx


_FALLBACK_REASON_KEYS = (
    "data_insufficient", "hard_risk", "suspended", "illiquid",
    "not_mainline", "score_below_floor", "grade_no_position",
    "confidence_insufficient", "position_below_min_unit", "compute_error",
    "market_budget_zero", "market_budget_unknown",
)


def _diag_reason_keys() -> tuple[str, ...]:
    try:
        from dragon_quant.review_account.prep.review.gates import REASON_CODES
    except Exception:  # noqa: BLE001 - 诊断纯旁路，不因导入失败影响候选池
        return _FALLBACK_REASON_KEYS
    keys = tuple(str(item) for item in REASON_CODES if isinstance(item, str))
    return keys or _FALLBACK_REASON_KEYS


def _finite_number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _candidate_pool_diagnostic(*, snap, snapshot_date, version, pool, ctx,
                               cfg, source: str, reason) -> dict:
    """实际候选上下文的结构化诊断（只读、有限值、无额外 I/O）。

    仅投影已知安全标量与固定 reason 计数；缺失保持缺键（不伪造 0 / 市场
    状态）。不能仅因空池推断 market_state。
    """
    diag: dict = {
        "pool_source": str(ctx.get("pool_source") or "unknown")[:32],
        "pool_empty": not pool,
        "effective_count": len(pool) if isinstance(pool, list) else 0,
        "filter_enabled": bool(getattr(cfg, "prep_verdict_filter_enabled", True)),
    }
    fallback_reason = ctx.get("fallback_reason")
    if isinstance(fallback_reason, str) and fallback_reason:
        diag["fallback_reason"] = fallback_reason[:64]
    if isinstance(snapshot_date, str) and snapshot_date:
        diag["prep_snapshot_date"] = snapshot_date[:32]
    if isinstance(version, str) and version:
        diag["prep_version"] = version[:32]
    elif _finite_number(version) is not None:
        diag["prep_version"] = str(version)[:32]
    if not isinstance(snap, dict):
        diag["data_state"] = "unavailable"
        reason_text = str(reason or ("source_not_v2" if source != "v2" else "missing"))
        if reason_text:
            diag["prep_unavailable_reason"] = reason_text[:64]
        return diag
    version_num = _snapshot_version(snap.get("version"))
    review_payload = snap.get("review") if isinstance(snap.get("review"), dict) else None
    review_candidates = snap.get("review_candidates")
    if version_num is not None and version_num >= _REVIEW_SNAPSHOT_VERSION:
        if (isinstance(review_payload, dict)
                and review_payload.get("enabled") is False):
            diag["data_state"] = "review_disabled"
            review_reason = review_payload.get("reason")
            if isinstance(review_reason, str) and review_reason:
                diag["prep_unavailable_reason"] = review_reason[:64]
        elif (isinstance(review_payload, dict)
              and review_payload.get("compute_error") is not None):
            diag["data_state"] = "review_error"
            diag["prep_unavailable_reason"] = "review_compute_error"
        elif not isinstance(review_candidates, list):
            diag["data_state"] = "review_missing"
        else:
            diag["data_state"] = "available"
            known_keys = _diag_reason_keys()
            known_set = set(known_keys)
            total = len(review_candidates)
            eligible_count = 0
            reason_counts: dict[str, int] = {}
            for item in review_candidates:
                if not isinstance(item, dict):
                    continue
                position = _finite_number(item.get("position_pct")) or 0.0
                eligible = (item.get("eligibility") == "eligible"
                            and position > 0)
                if eligible:
                    eligible_count += 1
                    continue
                reason_code = item.get("reason_code")
                if isinstance(reason_code, str) and reason_code:
                    key = reason_code if reason_code in known_set else "other"
                    reason_counts[key] = int(reason_counts.get(key) or 0) + 1
            diag["review_candidates_count"] = total
            diag["review_eligible_count"] = eligible_count
            if total > eligible_count:
                diag["excluded_count"] = total - eligible_count
            if reason_counts:
                ordered: dict[str, int] = {}
                for key in known_keys:
                    if key in reason_counts:
                        ordered[key] = reason_counts[key]
                if "other" in reason_counts:
                    ordered["other"] = reason_counts["other"]
                diag["reason_counts"] = ordered
            budget_report = (
                review_payload.get("position_budget")
                if isinstance(review_payload, dict) else None)
            if isinstance(review_payload, dict):
                market = review_payload.get("market")
                if isinstance(market, dict):
                    state = market.get("state")
                    if isinstance(state, str) and state:
                        diag["market_state"] = state[:40]
                    score = _finite_number(market.get("score"))
                    if score is not None:
                        diag["market_score"] = round(score, 2)
                if isinstance(budget_report, dict):
                    status = budget_report.get("status")
                    if isinstance(status, str) and status:
                        diag["budget_status"] = status[:40]
            # 实际执行预算是 review.position_budget.limit_pct；sentiment.position_pct
            # 只是比例输入。报告明确 unknown 时不得用其他猜测覆盖；报告缺失时
            # 才回退情绪仓位估算，并用 budget_source 明确区分来源。
            budget_pct = None
            budget_source = None
            if isinstance(budget_report, dict):
                report_status = budget_report.get("status")
                if report_status != "unknown":
                    limit = _finite_number(budget_report.get("limit_pct"))
                    if limit is not None:
                        budget_pct = round(limit, 2)
                        budget_source = "review_position_budget"
            else:
                sentiment = snap.get("sentiment")
                if isinstance(sentiment, dict):
                    raw_budget = _finite_number(sentiment.get("position_pct"))
                    if raw_budget is not None:
                        budget_pct = round(raw_budget * 100.0, 2)
                        budget_source = "sentiment_estimate"
            if budget_pct is not None:
                diag["market_budget_pct"] = budget_pct
                if budget_source:
                    diag["budget_source"] = budget_source
    elif isinstance(snap.get("candidates"), list) and snap["candidates"]:
        diag["data_state"] = "legacy_snapshot"
    else:
        diag["data_state"] = "empty_snapshot"
    return diag


def collect_candidates(calendar: list[str], day: str, cfg, loader) -> list[dict]:
    """候选池（兼容包装）：优先 T-1 盘后复盘快照；必要时回退 5 日真龙并集。"""
    return collect_candidates_ex(calendar, day, cfg, loader)[0]


def candidate_loader(source: str = "v2"):
    """候选池 loader 分派：v2 → assets.db 镜像；v1 → dragon.db.dragons_v1。

    ``--source v1`` 是 AC5 的显式例外（v1 已废弃，仅历史查询；镜像只承载 v2）。
    返回签名与 ``db.get_dragons_by_date(date, top_n=None, source=...)`` 兼容。
    """
    if (source or "v2").lower().strip() == "v1":
        from dragon_quant.scan.storage import dragons as dragon_store
        return dragon_store.get_dragons_by_date
    from dragon_quant.infra.assets import dragons_mirror
    return dragons_mirror.get_dragons_by_date


def _legacy_candidates(calendar: list[str], day: str, cfg, loader) -> list[dict]:
    """旧逻辑：前 candidate_lookback_days 个交易日的全部真龙并集去重。

    默认 5 日（与 prep 窗口一致）。注意：默认值 3→5 改变了回测基线，
    历史 run 与本基线**不可直接比较**；复现旧基线请显式
    ``candidate_lookback_days=3``。
    """
    lookback = getattr(cfg, "candidate_lookback_days", 5)
    min_score = getattr(cfg, "min_score", 50.0)
    source = getattr(cfg, "source", "v2")
    merged = {}
    for date in candidate_dates(calendar, day, lookback):
        for cand in loader(date, top_n=None, source=source):
            code = cand.get("code")
            if not code:
                continue
            if cand.get("is_true_dragon") is False or (cand.get("composite_score") or 0) < min_score:
                continue
            if code not in merged or candidate_key(cand) < candidate_key(merged[code]):
                merged[code] = cand
    return sorted(merged.values(), key=candidate_key)


def candidate_key(candidate: dict) -> tuple:
    """去重/展示序：综合分越高越优先，同分按 rank、代码稳定排序。"""
    return (-(candidate.get("composite_score") or 0), candidate.get("rank") or 999999,
            candidate.get("code", ""))


def load_market_sentiment(calendar: list[str], day: str, cfg) -> Optional[float]:
    """读 T-1 盘后复盘快照的情绪建议仓位（position_pct 标量）。

    快照是「T-1 盘后选、T 日买」，故消费 T-1 快照的 sentiment.position_pct。
    缺失/空/回退旧逻辑时返回 None（调用方降级为 sizing 1.0、禁买不生效）。
    """
    if cfg.source != "v2":
        return None
    snap, _, _ = prep_snapshot_for(day, cfg.source, calendar)
    sentiment = (snap or {}).get("sentiment") or {}
    pct = sentiment.get("position_pct")
    if pct is None:
        return None
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, pct))  # clamp 到 [0,1]


def validate_bars(bars: list[KBar], day: str, until: int | None = None) -> list[KBar]:
    expected = [ts for ts in bar_times(day) if until is None or ts <= until]
    selected = sorted((b for b in bars if event_date(b.timestamp) == day
                       and (until is None or b.timestamp <= until)), key=lambda b: b.timestamp)
    if [b.timestamp for b in selected] != expected:
        actual = {b.timestamp for b in selected}
        missing = [datetime.fromtimestamp(t / 1000, SHANGHAI).strftime("%H:%M") for t in expected if t not in actual]
        raise DataCoverageError(
            f"{day} 5分钟K不完整或时间戳不匹配: 需要{len(expected)}根，"
            f"得到{len(selected)}根；缺失{','.join(missing)}")
    for b in selected:
        if not bar_is_valid(b):
            raise DataCoverageError(f"{day} 5分钟K包含无效OHLC/量额/换手率或时间戳")
    return selected


def _warmup_rows(history: list[KBar], day: str) -> list[dict]:
    """截至 day 之前的日K指标行；预热不足或含无效OHLC则报错。"""
    prior = [b for b in history if event_date(b.timestamp) < day]
    if any(not (all(math.isfinite(v) for v in (b.open, b.high, b.low, b.close, b.volume, b.amount))
                    and 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
                    and b.volume >= 0 and b.amount >= 0) for b in prior[-20:]):
        raise DataCoverageError(f"{day} 预热日K包含无效OHLC或量额")
    rows = enrich_daily_klines(prior)
    if len(rows) < 20:
        raise DataCoverageError(f"{day} 缺少20个交易日预热日K")
    return rows


class PreparedHistory:
    """Per actual frozen history view/day warmup rows and ATR (no global cache)."""

    __slots__ = ("day", "rows", "tail_bars", "atr")

    def __init__(self, day: str, rows: list[dict], tail_bars: list[KBar]):
        self.day = day
        self.rows = rows
        self.tail_bars = tail_bars
        tr = [max(r["high"] - r["low"],
                  abs(r["high"] - (r.get("prev_close") or r["close"])),
                  abs(r["low"] - (r.get("prev_close") or r["close"])))
              for r in rows[-14:]]
        self.atr = sum(tr) / len(tr)


def prepare_history(history: list[KBar], day: str) -> PreparedHistory:
    """Compute warmup indicator rows + ATR once for this history/day view."""
    prior = [b for b in history if event_date(b.timestamp) < day]
    if any(not (all(math.isfinite(v) for v in (b.open, b.high, b.low, b.close, b.volume, b.amount))
                    and 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
                    and b.volume >= 0 and b.amount >= 0) for b in prior[-20:]):
        raise DataCoverageError(f"{day} 预热日K包含无效OHLC或量额")
    rows = enrich_daily_klines(prior)
    if len(rows) < 20:
        raise DataCoverageError(f"{day} 缺少20个交易日预热日K")
    ordered_prior = sorted(prior, key=lambda b: event_date(b.timestamp))
    # Tail is the last 20 warmup bars in the same stable date order used by
    # enrich_daily_klines, so unsorted history inputs keep identical windows.
    return PreparedHistory(day, rows, ordered_prior[-20:])


def _copy_rows(rows: list[dict]) -> list[dict]:
    return native_bridge.copy_rows(rows, lambda value: [dict(r) for r in value])


def _validate_opening(day: str, opening: float) -> None:
    if not math.isfinite(opening) or opening <= 0:
        raise DataCoverageError(f"{day} 无有效开盘价")


def _build_row_prepared(prepared: PreparedHistory, day: str, opening: float,
                        bars: list[KBar], timestamp: int, *,
                        execution_price: float | None = None,
                        limit_up: float | None = None,
                        limit_down: float | None = None) -> dict:
    _validate_opening(day, opening)
    rows = _copy_rows(prepared.rows)
    prev = rows[-1]
    known = [b for b in bars if b.timestamp <= timestamp]
    current = known[-1] if known else None
    close = current.close if current else opening
    daily = KBar(at(day, "15:00"), sum(b.volume for b in known), opening,
                 max([opening] + [b.high for b in known]), min([opening] + [b.low for b in known]),
                 close, close - prev["close"], (close / prev["close"] - 1) * 100, 0,
                 sum(b.amount for b in known))
    # Only the latest row is needed; the last 20 warmup rows cover every
    # lookback (ma20/return_5d/5-day windows) with the historical algorithm.
    row = enrich_daily_klines(prepared.tail_bars + [daily])[-1]
    row.update({
        "prev_row": prev, "hist_rows": rows, "intraday_bars": known,
        "limit_up": limit_up or round(prev["close"] * 1.1, 2),
        "limit_down": limit_down or round(prev["close"] * .9, 2),
        "execution_price": execution_price, "execution_timestamp": timestamp,
        "bar_high": current.high if current else opening,
        "bar_low": current.low if current else opening,
        "bar_close": close, "bar_timestamp": current.timestamp if current else at(day, "09:30"),
        "previous_ma5": rows[-2].get("ma5"), "observed_at": timestamp,
    })
    row["atr"] = prepared.atr
    return row


def build_row(history: list[KBar], day: str, opening: float, bars: list[KBar],
              timestamp: int, *, execution_price: float | None = None,
              limit_up: float | None = None, limit_down: float | None = None) -> dict:
    _validate_opening(day, opening)
    prepared = prepare_history(history, day)
    return _build_row_prepared(prepared, day, opening, bars, timestamp,
                               execution_price=execution_price,
                               limit_up=limit_up, limit_down=limit_down)


def calendar_start(day: str, lookback: int = 3) -> str:
    return (datetime.fromisoformat(day) - timedelta(days=max(40, lookback * 4))).strftime("%Y-%m-%d")


def _validate_today_daily(history: list[KBar], day: str):
    today = daily_bar(history, day)
    if today is None:
        raise DataCoverageError(f"{day} 缺少当日日K，无法兜底回测")
    if not (all(math.isfinite(v) for v in (today.open, today.high, today.low, today.close,
                                           today.volume, today.amount))
            and 0 < today.low <= min(today.open, today.close)
            and max(today.open, today.close) <= today.high):
        raise DataCoverageError(f"{day} 当日日K包含无效OHLC")
    return today


class PreparedDaily:
    __slots__ = ("prepared", "today", "base_row", "history")

    def __init__(self, prepared, today, base_row, history):
        self.prepared = prepared
        self.today = today
        self.base_row = base_row
        self.history = history


def prepare_daily_row(history: list[KBar], day: str) -> PreparedDaily:
    today = _validate_today_daily(history, day)
    prepared = prepare_history(history, day)
    # Duplicate same-day bars are not produced by validated caches; keep the
    # historical full-history path for that unusual input shape.
    day_count = sum(1 for b in history if event_date(b.timestamp) == day)
    if day_count == 1:
        base_row = enrich_daily_klines(prepared.tail_bars + [today])[-1]
    else:
        base_row = None
    return PreparedDaily(prepared, today, base_row, history)


def _build_daily_row_prepared(prepared_daily: PreparedDaily, day: str, phase: str,
                              timestamp: int, *,
                              execution_price: float | None = None) -> dict:
    prepared = prepared_daily.prepared
    today = prepared_daily.today
    rows = _copy_rows(prepared.rows)
    prev = rows[-1]
    if prepared_daily.base_row is not None:
        row = dict(prepared_daily.base_row)
    else:
        row = enrich_daily_klines(
            [b for b in prepared_daily.history
             if event_date(b.timestamp) <= day])[-1]
    only_open = phase == "open"
    row.update({
        "phase": phase, "prev_row": prev, "hist_rows": rows, "intraday_bars": [],
        "limit_up": round(prev["close"] * 1.1, 2), "limit_down": round(prev["close"] * .9, 2),
        "execution_price": execution_price, "execution_timestamp": timestamp,
        "bar_high": today.open if only_open else today.high,
        "bar_low": today.open if only_open else today.low,
        "bar_close": today.open if only_open else today.close,
        "bar_timestamp": timestamp, "previous_ma5": rows[-2].get("ma5"),
        "observed_at": timestamp, "data_quality": "daily_fallback",
    })
    row["atr"] = prepared.atr
    return row


def build_daily_row(history: list[KBar], day: str, phase: str, timestamp: int,
                    *, execution_price: float | None = None) -> dict:
    """无完整5分钟K时，用当日日K兜底构造 row（成交价保守近似）。

    仅两个可观测态：`open` 只暴露当日开盘价（bar_* 均为开盘价），`late`/`close`
    暴露当日全 OHLC。决策事件传 execution_price=None（不成交），紧随的 fill 事件
    传成交价与更晚的 timestamp，与盘中 signal→fill 分离一致。intraday_bars 恒为空，
    依赖分时的规则（分歧买龙、高开未封板窗口、同根K保本排序）在 evaluate_* 内自然
    跳过；买卖决策仍复用同一 evaluate_buy/evaluate_sell。
    """
    prepared_daily = prepare_daily_row(history, day)
    return _build_daily_row_prepared(prepared_daily, day, phase, timestamp,
                                     execution_price=execution_price)
