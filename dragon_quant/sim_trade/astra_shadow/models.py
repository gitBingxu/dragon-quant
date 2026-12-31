"""影子观察的数据模型、预算常量、规范化与内存裁剪（纯函数，零 I/O）。"""

from __future__ import annotations

import copy
import json
import math
from decimal import Decimal, ROUND_HALF_UP

ASTRA_SHADOW_SCHEMA_VERSION = 1
FRAME_MAX_BYTES = 512 * 1024
QUEUE_MAX_FRAMES = 2
QUEUE_MAX_BYTES = 1024 * 1024
MAX_CANDIDATES = 50
MAX_HIST_BARS_PER_CODE = 30
MAX_MINUTE_BARS_PER_CODE = 240
MAX_HELD_CODES = 20
MAX_EXTRA_CODES_PER_FRAME = 12
MARKET_READ_DEADLINE_MS = 750
MAX_CONTIGUOUS_GAP_MS = 90_000
INITIAL_CASH = 100000.0
SHADOW_ACCOUNTS = ("virtual_a", "h_plus", "s", "r")

MINUTE_MS = 60_000


def finite_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def to_cents(value) -> int | None:
    number = finite_number(value)
    if number is None:
        return None
    try:
        return int((Decimal(str(number)) * 100).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:  # noqa: BLE001
        return None


def json_safe(value, *, _depth: int = 0):
    """递归转成 JSON 可序列化（NaN/Inf → None）；限制深度/超长字符串。"""
    if _depth > 12:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value[:2048]
    if isinstance(value, dict):
        out = {}
        for key, item in list(value.items())[:128]:
            if not isinstance(key, (str, int)):
                key = str(key)
            out[str(key)[:128]] = json_safe(item, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [json_safe(item, _depth=_depth + 1) for item in list(value)[:1024]]
    if hasattr(value, "__dataclass_fields__"):
        try:
            from dataclasses import asdict
            return json_safe(asdict(value), _depth=_depth + 1)
        except Exception:  # noqa: BLE001
            return None
    return str(value)[:256]


def json_bytes(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False).encode("utf-8"))


def slot_ms_for(as_of_ms: int) -> int:
    return (int(as_of_ms) // MINUTE_MS) * MINUTE_MS


def frame_id_for(scope_id: str, trade_date: str, slot_ms: int,
                 frame_kind: str, program_digest: str) -> str:
    payload = "|".join([str(scope_id), str(trade_date), str(int(slot_ms)),
                        str(frame_kind), str(program_digest)])
    import hashlib
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def input_digest(frame: dict) -> str:
    import hashlib
    core = {
        "scope_id": frame.get("scope_id"),
        "trade_date": frame.get("trade_date"),
        "slot_ms": frame.get("slot_ms"),
        "frame_kind": frame.get("frame_kind"),
        "as_of_ms": frame.get("as_of_ms"),
        "candidate_context": frame.get("candidate_context"),
        "fragments": frame.get("fragments"),
        "actual_a": frame.get("actual_a"),
    }
    return hashlib.sha256(json.dumps(
        core, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False, default=str).encode("utf-8")).hexdigest()[:32]


import re as _re

_ABS_PATH_RE = _re.compile(
    r"(?:/(?:Users|private|var|tmp|home|opt|workspace|Volumes)/[^\s'\"\)\]\},;]+"
    r"|[A-Za-z]:\\[^\s'\"\)\]\},;]+)")

_SENSITIVE_KEYS = frozenset({
    "workspace", "workspace_root", "workspace_path", "cash", "cash_raw",
    "account_id", "token", "cookie", "secret", "password", "raw",
})


def scrub_text_paths(value):
    if isinstance(value, str):
        try:
            return _ABS_PATH_RE.sub("<path>", value)
        except Exception:  # noqa: BLE001
            return value
    return value


def scrub_sensitive(value, *, _depth: int = 0):
    """递归脱敏：剔除敏感键/绝对路径（用于降级 detail/错误/元数据）。"""
    if _depth > 12:
        return None
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            key_s = str(key)
            if key_s in _SENSITIVE_KEYS or "token" in key_s.lower() \
                    or "secret" in key_s.lower() or "cookie" in key_s.lower():
                continue
            out[key_s] = scrub_sensitive(item, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [scrub_sensitive(item, _depth=_depth + 1)
                for item in list(value)[:256]]
    if isinstance(value, str):
        return json_safe(scrub_text_paths(value))
    return json_safe(value)


def _sanitize_strategy_ref(ref) -> dict:
    if not isinstance(ref, dict):
        return {}
    keep = ("strategy_id", "snapshot_id", "workspace_id", "params_hash",
            "sdk_version", "toolkit_version", "schema_version")
    return {k: json_safe(ref.get(k)) for k in keep if ref.get(k) is not None}


def sanitize_signal(signal):
    """影子信号落库/查询脱敏：去 workspace 绝对路径/文件清单/敏感键。"""
    if not isinstance(signal, dict):
        return json_safe(signal)
    out = {}
    for key, item in signal.items():
        if key in _SENSITIVE_KEYS:
            continue
        if key == "strategy_ref":
            out[key] = _sanitize_strategy_ref(item)
        else:
            out[key] = scrub_sensitive(item)
    return out


def sanitize_view_nav(view_nav):
    """实际 A view 脱敏白名单：仅标量指标，严禁原始 cash 容器/账户明文。"""
    if not isinstance(view_nav, dict):
        return {"confirmed": False, "reason": "view_missing"}
    allowed = (
        "confirmed", "reason", "broker_confirmed", "identity_ok",
        "simulation_ok", "refresh_error", "equity", "risk_equity",
        "available_cash", "peak_equity", "flow_status", "flow_block_reason",
        "cum_inout", "positions_count", "at",
    )
    out = {}
    for key in allowed:
        if key not in view_nav:
            continue
        value = view_nav[key]
        if isinstance(value, (dict, list, tuple, set)):
            continue
        out[key] = json_safe(scrub_text_paths(value)) if isinstance(value, str) else json_safe(value)
    return out


def sanitize_actual_a(actual):
    if not isinstance(actual, dict):
        return {}
    out = {
        "decision_signature": scrub_sensitive(actual.get("decision_signature")),
        "selected": scrub_sensitive(actual.get("selected")),
        "gate": scrub_sensitive(actual.get("gate")),
        "skipped_reason": scrub_sensitive(actual.get("skipped_reason")),
        "phase": actual.get("phase"),
        "window": actual.get("window"),
        "as_of_ms": actual.get("as_of_ms"),
        "view_nav": sanitize_view_nav(actual.get("view_nav")),
        "buy_details": scrub_sensitive((actual.get("buy_details") or [])[:30]),
        "intents": scrub_sensitive((actual.get("intents") or [])[:30]),
        "sell_intents": scrub_sensitive((actual.get("sell_intents") or [])[:30]),
        "orders": scrub_sensitive((actual.get("orders") or [])[:30]),
    }
    return json_safe(out)


def sanitize_detail(detail):
    return scrub_sensitive(detail or {})


# ── KBar / 片段序列化 ───────────────────────────────────────────────────


def serialize_kbar(bar) -> dict | None:
    if bar is None:
        return None
    if isinstance(bar, dict):
        ts = bar.get("ts", bar.get("timestamp"))
        get = bar.get
    else:
        ts = getattr(bar, "timestamp", None)
        get = lambda key, default=None: getattr(bar, key, default)  # noqa: E731
    if isinstance(ts, bool) or not isinstance(ts, int):
        return None
    return {
        "ts": int(ts),
        "open": finite_number(get("open")),
        "high": finite_number(get("high")),
        "low": finite_number(get("low")),
        "close": finite_number(get("close")),
        "volume": finite_number(get("volume")),
        "amount": finite_number(get("amount")),
        "turnover": finite_number(get("turnover")),
        "chg": finite_number(get("chg")),
        "pct": finite_number(get("pct")),
        "price_basis": get("price_basis") if isinstance(get("price_basis"), str) else None,
    }


def deserialize_kbar(data: dict):
    from dragon_quant.infra.models import KBar

    if not isinstance(data, dict):
        raise ValueError("invalid bar")
    ts = data.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, int):
        raise ValueError("invalid bar ts")
    values = {}
    for key in ("open", "high", "low", "close", "volume", "amount",
                "turnover", "chg", "pct"):
        number = finite_number(data.get(key))
        if number is None:
            raise ValueError(f"invalid bar {key}")
        values[key] = number
    return KBar(ts, values["volume"], values["open"], values["high"],
                values["low"], values["close"], values["chg"], values["pct"],
                values["turnover"], values["amount"],
                data.get("price_basis") or "raw")


def serialize_bars(bars) -> list[dict]:
    out = []
    for bar in bars or []:
        item = serialize_kbar(bar)
        if item is not None:
            out.append(item)
    return out


def bars_by_ts(bars: list[dict]) -> list[dict]:
    seen = {}
    for bar in bars or []:
        if isinstance(bar, dict) and isinstance(bar.get("ts"), int):
            seen[int(bar["ts"])] = bar
    return [seen[ts] for ts in sorted(seen)]


def cap_fragment(fragment: dict) -> dict:
    """限制单代码片段长度（保留最近的历史/分钟前缀）。"""
    if not isinstance(fragment, dict):
        return fragment
    out = dict(fragment)
    history = bars_by_ts(out.get("history_bars") or [])
    minutes = bars_by_ts(out.get("minute_bars") or [])
    if len(history) > MAX_HIST_BARS_PER_CODE:
        out["history_truncated"] = True
        history = history[-MAX_HIST_BARS_PER_CODE:]
    if len(minutes) > MAX_MINUTE_BARS_PER_CODE:
        out["minutes_truncated"] = True
        minutes = minutes[-MAX_MINUTE_BARS_PER_CODE:]
    out["history_bars"] = history
    out["minute_bars"] = minutes
    return out


def compact_candidate(candidate: dict) -> dict:
    if not isinstance(candidate, dict):
        return {}
    keep = (
        "code", "name", "rank", "composite_score", "trade_date", "verdict",
        "verdict_label", "ignore_reason", "is_true_dragon", "review_pool",
        "review_eligible", "review_grade", "role", "position_pct",
        "eligibility", "entry_priority", "score", "total_score",
    )
    out = {key: copy.deepcopy(candidate.get(key)) for key in keep
           if key in candidate}
    return json_safe(out)


def compact_candidates(candidates: list, *, limit: int = MAX_CANDIDATES):
    items = [compact_candidate(c) for c in (candidates or [])
             if isinstance(c, dict)]
    truncated = len(items) > limit
    if truncated:
        items = items[:limit]
    return items, truncated


def compact_actual_a(actual_a: dict, *, ultra: bool = False) -> dict:
    if not isinstance(actual_a, dict):
        return {}
    actual_a = sanitize_actual_a(actual_a)
    out = {
        "decision_signature": json_safe(actual_a.get("decision_signature")),
        "selected": json_safe(actual_a.get("selected")),
        "gate": json_safe(actual_a.get("gate")),
        "skipped_reason": actual_a.get("skipped_reason"),
        "buy_details": json_safe((actual_a.get("buy_details") or [])[:30]),
        "intents": json_safe((actual_a.get("intents") or [])[:30]),
        "sell_intents": json_safe((actual_a.get("sell_intents") or [])[:30]),
        "orders": json_safe((actual_a.get("orders") or [])[:30]),
        "view_nav": json_safe(actual_a.get("view_nav")),
        "phase": actual_a.get("phase"),
        "window": actual_a.get("window"),
        "as_of_ms": actual_a.get("as_of_ms"),
    }
    if ultra:
        out["buy_details"] = []
        out["intents"] = (out.get("intents") or [])[:3]
        out["sell_intents"] = (out.get("sell_intents") or [])[:3]
        out["orders"] = (out.get("orders") or [])[:3]
    return out


def fit_frame(frame: dict) -> tuple[dict, bool]:
    """按统一预算裁剪单帧（纯内存，绝不阻塞）；返回 (frame, truncated)。"""
    frame = dict(frame)
    held_codes = set(frame.pop("_held_codes", None) or [])
    truncated = False
    if json_bytes(frame) <= FRAME_MAX_BYTES:
        return frame, truncated
    # ① 压缩 actual_a
    frame["actual_a"] = compact_actual_a(frame.get("actual_a") or {}, ultra=True)
    if json_bytes(frame) <= FRAME_MAX_BYTES:
        return frame, True
    # ② 候选截断到 MAX_CANDIDATES
    ctx = frame.get("candidate_context")
    if isinstance(ctx, dict):
        cands, over = compact_candidates(ctx.get("candidates") or [],
                                         limit=MAX_CANDIDATES)
        if over:
            ctx["candidates"] = cands
            ctx["candidate_cap_exceeded"] = True
            ctx["pool_complete"] = False
            ctx["incomplete_pool_no_new_open"] = True
    if json_bytes(frame) <= FRAME_MAX_BYTES:
        return frame, True
    # ③ 逐代码裁剪（保留持仓最后）
    fragments = frame.get("fragments")
    if isinstance(fragments, dict):
        fragments = {code: cap_fragment(frag) for code, frag in fragments.items()}
        frame["fragments"] = fragments
        held = held_codes
        cand_codes = {c.get("code") for c in (
            (ctx or {}).get("candidates") or []) if isinstance(c, dict)}
        order = []
        order.extend(sorted(code for code in fragments
                            if code not in held and code not in cand_codes))
        order.extend(sorted(code for code in fragments
                            if code not in held and code in cand_codes))
        trimmed = []
        for code in order:
            if json_bytes(frame) <= FRAME_MAX_BYTES:
                break
            fragments.pop(code, None)
            trimmed.append(code)
        if trimmed:
            truncated = True
            frame.setdefault("capture", {})["trimmed"] = sorted(
                set((frame.get("capture") or {}).get("trimmed") or []) | set(trimmed))
    if json_bytes(frame) <= FRAME_MAX_BYTES:
        return frame, True
    # ④ 连持仓最小片段都放不下：只发 header + frame_truncated
    frame["fragments"] = {}
    frame["frame_truncated"] = True
    if isinstance(ctx, dict):
        ctx["pool_complete"] = False
        ctx["incomplete_pool_no_new_open"] = True
    if isinstance(frame.get("candidate_context"), dict):
        frame["candidate_context"]["candidates"] = []
        frame["candidate_context"]["candidate_cap_exceeded"] = True
    frame["actual_a"] = compact_actual_a(frame.get("actual_a") or {}, ultra=True)
    return frame, True


# ── RowFragment / 行构造辅助（worker 使用）────────────────────────────────


def fragment_complete(fragment: dict, *, as_of_ms: int, day: str) -> tuple[bool, list[str]]:
    """判定片段是否足以构造行；返回 (complete, missing_reasons)。"""
    missing: list[str] = []
    if not isinstance(fragment, dict):
        return False, ["missing_fragment"]
    if fragment.get("unavailable_reason"):
        missing.append(str(fragment["unavailable_reason"]))
    if str(fragment.get("day") or "") != str(day):
        missing.append("day_mismatch")
    history = bars_by_ts(fragment.get("history_bars") or [])
    prior = _prior_history(history, day)
    if len(prior) < 20:
        missing.append("history_incomplete")
    minutes = bars_by_ts(fragment.get("minute_bars") or [])
    if not minutes:
        missing.append("minute_missing")
    else:
        if any(int(b["ts"]) > int(as_of_ms) for b in minutes):
            missing.append("future_minute")
        prefix_ok, staleness = _minute_prefix_state(minutes, day, as_of_ms)
        if not prefix_ok:
            missing.append(staleness or "minute_prefix_incomplete")
    opening = finite_number(fragment.get("opening"))
    if opening is None or opening <= 0:
        missing.append("opening_invalid")
    if not fragment.get("opening_source"):
        missing.append("opening_source_missing")
    bar_ts = fragment.get("bar_ts")
    if bar_ts is not None:
        if isinstance(bar_ts, bool) or not isinstance(bar_ts, int):
            missing.append("bar_ts_invalid")
        elif bar_ts > int(as_of_ms):
            missing.append("bar_not_confirmed")
    if fragment.get("minute_prefix_complete") is False:
        missing.append("minute_prefix_incomplete")
    return (not missing), missing


def _prior_history(history: list[dict], day: str) -> list[dict]:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    sh = ZoneInfo("Asia/Shanghai")
    out = []
    for bar in history:
        try:
            d = datetime.fromtimestamp(int(bar["ts"]) / 1000, sh).strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001
            continue
        if d < day:
            out.append(bar)
    return out


def _minute_prefix_state(minutes: list[dict], day: str,
                         as_of_ms: int) -> tuple[bool, str]:
    """校验分钟前缀连续且最新已确认 bar 与 as_of 对应（防陈旧前缀当完整行）。"""
    from dragon_quant.review_account.live_trade.live_data import minute_times

    expected = [t for t in minute_times(day) if t <= int(as_of_ms)]
    stamps = [int(b["ts"]) for b in minutes]
    if not stamps:
        return False, "minute_missing"
    if stamps != expected[:len(stamps)]:
        return False, "minute_prefix_incomplete"
    if not expected:
        return False, "minute_not_confirmed_yet"
    if stamps[-1] != expected[-1]:
        return False, "minute_stale"
    return True, ""


def _minute_prefix_ok(minutes: list[dict], day: str, as_of_ms: int) -> bool:
    return _minute_prefix_state(minutes, day, as_of_ms)[0]


def row_hist_rows(history_bars: list[dict], day: str) -> list[dict]:
    """按既有口径生成 build_row 需要的 hist_rows（需 >=20 预热）。"""
    from dragon_quant.review_account.market import _warmup_rows
    prior = [deserialize_kbar(b) for b in _prior_history(history_bars, day)]
    return _warmup_rows(prior, day)
