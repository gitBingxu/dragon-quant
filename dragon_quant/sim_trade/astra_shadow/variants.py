"""影子变体规则：virtual_a / h_plus / s / r（不复制引擎，纯判断 + 包装冻结 A）。

- H+ / S 只对 A 原始 MA5 回踩且价格风险严格命中的信号做过滤（不叠加）；
- R 不改单候选 pass/fail，只在同刻合格集合内按原排序键做首名替换；
- 缺失/非法值 = unknown（绝不当 False），保留 A 原信号并标记降级。
"""

from __future__ import annotations

import copy
import math
from typing import Any, Optional

from dragon_quant.sim_trade.astra_shadow.models import finite_number, to_cents

MA5_REASON = "buy_open_ma5_pullback"
POLICY_CODES = ("virtual_a", "h_plus", "s", "r")
RULE_VERSIONS = {
    "virtual_a": "a-v1",
    "h_plus": "hplus-v1",
    "s": "s-v1",
    "r": "r-v1",
}


def signal_reason_code(signal: Optional[dict]) -> str:
    if not isinstance(signal, dict):
        return ""
    code = signal.get("code")
    if isinstance(code, str) and code:
        return code
    payload = signal.get("signal")
    if isinstance(payload, dict) and isinstance(payload.get("reason_code"), str):
        return payload["reason_code"]
    return ""


def signal_evidence(signal: Optional[dict]) -> dict:
    if not isinstance(signal, dict):
        return {}
    payload = signal.get("signal")
    if isinstance(payload, dict) and isinstance(payload.get("evidence"), dict):
        return payload["evidence"]
    if isinstance(signal.get("evidence"), dict):
        return signal["evidence"]
    return {}


def price_risk_state(signal: Optional[dict]) -> str:
    """返回 risk 三值字符串：'false'（非 MA5 或严格 False）、'true'、'unknown'。"""
    reason = signal_reason_code(signal)
    if reason != MA5_REASON:
        return "false"
    evidence = signal_evidence(signal)
    value = evidence.get("price_risk_triggered")
    if isinstance(value, bool):
        return "true" if value else "false"
    return "unknown"


def _prior_day_rows(row: dict, day: str) -> list[dict]:
    hist = row.get("hist_rows") if isinstance(row, dict) else None
    if not isinstance(hist, list):
        return []
    out = []
    for item in hist:
        if not isinstance(item, dict):
            return []
        date = str(item.get("date") or "")
        if not date or date >= day:
            continue
        out.append(item)
    out.sort(key=lambda r: str(r.get("date") or ""))
    return out


def _price_pair(row: dict, day: str) -> tuple[Optional[int], Optional[int]]:
    opening = finite_number(row.get("open")) if isinstance(row, dict) else None
    prev_row = row.get("prev_row") if isinstance(row, dict) else None
    prev_close = finite_number(row.get("prev_close")) if isinstance(row, dict) else None
    if prev_close is None and isinstance(prev_row, dict):
        prev_close = finite_number(prev_row.get("close"))
    if opening is None or opening <= 0 or prev_close is None or prev_close <= 0:
        return None, None
    open_cents = to_cents(opening)
    prev_cents = to_cents(prev_close)
    if open_cents is None or prev_cents is None:
        return None, None
    return open_cents, prev_cents


def _expected_prior_days(day: str, count: int,
                         calendar_days: Optional[list]) -> tuple[Optional[list[str]], str]:
    if not isinstance(calendar_days, list) or not calendar_days:
        return None, "calendar_unavailable"
    days = sorted({str(d) for d in calendar_days if isinstance(d, str) and d})
    if day not in days:
        return None, "calendar_missing_day"
    prior = [d for d in days if d < day]
    if len(prior) < count:
        return None, "calendar_history_insufficient"
    return prior[-count:], ""


def _strict_prior_rows(row: dict, day: str, count: int,
                       calendar_days: Optional[list]
                       ) -> tuple[Optional[list[dict]], str]:
    expected, why = _expected_prior_days(day, count, calendar_days)
    if expected is None:
        return None, why
    prior = _prior_day_rows(row, day)
    by_date: dict[str, dict] = {}
    for item in prior:
        d = str(item.get("date") or "")
        if not d:
            return None, "history_date_missing"
        if d in by_date:
            return None, "history_duplicate_date"
        by_date[d] = item
    if any(d not in by_date for d in expected):
        return None, "history_window_incomplete"
    # 不得以其它旧日期补足窗口（严格恰好最近 N 个交易日）
    return [by_date[d] for d in expected], ""


def decide_h_plus(signal: Optional[dict], row: dict, day: str,
                  calendar_days: Optional[list] = None) -> dict:
    """H+ 决策：返回 {action: keep|skip|degrade_keep, reason, evidence, valid}。"""
    risk = price_risk_state(signal)
    if risk == "false":
        return {"action": "keep", "reason": "not_ma5_or_risk_not_triggered",
                "valid": True, "evidence": {"price_risk_state": risk}}
    if risk == "unknown":
        return {"action": "degrade_keep", "reason": "risk_field_unknown",
                "valid": False, "evidence": {"price_risk_state": risk}}
    open_cents, prev_cents = _price_pair(row, day)
    if open_cents is None:
        return {"action": "degrade_keep", "reason": "price_unknown",
                "valid": False, "evidence": {"price_risk_state": "true"}}
    if open_cents > prev_cents:
        return {"action": "keep", "reason": "high_open",
                "valid": True, "evidence": {
                    "price_risk_state": "true", "open_cents": open_cents,
                    "prev_close_cents": prev_cents, "high_open": True}}
    last3, why = _strict_prior_rows(row, day, 3, calendar_days)
    if last3 is None:
        return {"action": "degrade_keep", "reason": why or "history_window_incomplete",
                "valid": False, "evidence": {
                    "price_risk_state": "true", "open_cents": open_cents,
                    "prev_close_cents": prev_cents}}
    total_amount = 0.0
    total_volume = 0.0
    for item in last3:
        amount = finite_number(item.get("amount"))
        volume = finite_number(item.get("volume"))
        if amount is None or volume is None or amount <= 0 or volume <= 0:
            return {"action": "degrade_keep", "reason": "history_invalid",
                    "valid": False, "evidence": {
                        "price_risk_state": "true",
                        "open_cents": open_cents,
                        "prev_close_cents": prev_cents}}
        total_amount += amount
        total_volume += volume
    if total_volume <= 0 or not math.isfinite(total_amount):
        return {"action": "degrade_keep", "reason": "history_invalid",
                "valid": False, "evidence": {"price_risk_state": "true"}}
    avg = total_amount / total_volume
    avg_cents = to_cents(avg)
    if avg_cents is None or avg_cents <= 0:
        return {"action": "degrade_keep", "reason": "history_invalid",
                "valid": False, "evidence": {"price_risk_state": "true"}}
    evidence = {
        "price_risk_state": "true", "open_cents": open_cents,
        "prev_close_cents": prev_cents, "high_open": False,
        "avg_amount_volume_cents": avg_cents,
        "prior_days": [str(r.get("date") or "") for r in last3],
        "total_amount": total_amount, "total_volume": total_volume,
    }
    if open_cents > avg_cents:
        return {"action": "skip", "reason": "h_plus_skip",
                "valid": True, "evidence": evidence}
    return {"action": "keep", "reason": "h_plus_not_triggered",
            "valid": True, "evidence": evidence}


def decide_s(signal: Optional[dict], row: dict, day: str,
             calendar_days: Optional[list] = None) -> dict:
    risk = price_risk_state(signal)
    if risk == "false":
        return {"action": "keep", "reason": "not_ma5_or_risk_not_triggered",
                "valid": True, "evidence": {"price_risk_state": risk}}
    if risk == "unknown":
        return {"action": "degrade_keep", "reason": "risk_field_unknown",
                "valid": False, "evidence": {"price_risk_state": risk}}
    open_cents, prev_cents = _price_pair(row, day)
    if open_cents is None:
        return {"action": "degrade_keep", "reason": "price_unknown",
                "valid": False, "evidence": {"price_risk_state": "true"}}
    if open_cents > prev_cents:
        return {"action": "keep", "reason": "high_open",
                "valid": True, "evidence": {
                    "price_risk_state": "true", "open_cents": open_cents,
                    "prev_close_cents": prev_cents, "high_open": True}}
    last2, why = _strict_prior_rows(row, day, 2, calendar_days)
    if last2 is None:
        return {"action": "degrade_keep", "reason": why or "history_window_incomplete",
                "valid": False, "evidence": {
                    "price_risk_state": "true",
                    "open_cents": open_cents,
                    "prev_close_cents": prev_cents}}
    d1, d2 = last2[1], last2[0]
    v1 = finite_number(d1.get("volume"))
    v2 = finite_number(d2.get("volume"))
    if v1 is None or v2 is None or v1 <= 0 or v2 <= 0:
        return {"action": "degrade_keep", "reason": "volume_invalid",
                "valid": False, "evidence": {"price_risk_state": "true"}}
    evidence = {
        "price_risk_state": "true", "open_cents": open_cents,
        "prev_close_cents": prev_cents, "high_open": False,
        "prev_volume": v1, "prev2_volume": v2,
        "prior_days": [str(r.get("date") or "") for r in last2],
    }
    if v1 < v2:
        return {"action": "skip", "reason": "s_skip",
                "valid": True, "evidence": evidence}
    return {"action": "keep", "reason": "s_not_triggered",
            "valid": True, "evidence": evidence}


def r_select(signals: list, cfg, *, auction_ranking_enabled: bool = None,
             factor_ranking_enabled: bool = None) -> dict:
    """R 同刻择优：输入已按 rank_key 排序的 (full_signal, candidate) 列表。"""
    from dragon_quant.review_account.strategy.priority import key_components

    if auction_ranking_enabled is None:
        auction_ranking_enabled = bool(getattr(cfg, "auction_ranking_enabled", False))
    if factor_ranking_enabled is None:
        factor_ranking_enabled = bool(getattr(cfg, "factor_ranking_enabled", False))

    def _parts(signal, cand):
        parts = key_components(signal, cand, auction_ranking_enabled,
                               factor_ranking_enabled)
        return (parts["auction_order"], parts["prep_order"],
                parts["factor_rank"], -parts["factor_score"])

    if not signals:
        return {"action": "keep", "selected_index": 0, "reason": "no_signals",
                "valid": True, "evidence": {}}
    first_sig, first_cand = signals[0]
    if signal_reason_code(first_sig) != MA5_REASON:
        return {"action": "keep", "selected_index": 0,
                "reason": "first_not_ma5", "valid": True,
                "evidence": {"risk_state": "false"}}
    risk = price_risk_state(first_sig)
    if risk == "false":
        return {"action": "keep", "selected_index": 0,
                "reason": "first_risk_not_triggered", "valid": True,
                "evidence": {"risk_state": "false"}}
    if risk == "unknown":
        return {"action": "degrade_keep", "selected_index": 0,
                "reason": "r_risk_unknown", "valid": False,
                "evidence": {"risk_state": "unknown"}}
    first_comp = finite_number((first_cand or {}).get("composite_score"))
    if first_comp is None:
        return {"action": "degrade_keep", "selected_index": 0,
                "reason": "r_first_composite_invalid", "valid": False,
                "evidence": {"risk_state": "true"}}
    def _component_issues(cand) -> list[str]:
        issues: list[str] = []
        entry = (cand or {}).get("entry_priority")
        entry = entry if isinstance(entry, dict) else {}
        if auction_ranking_enabled:
            block = entry.get("auction")
            state = block.get("state") if isinstance(block, dict) else None
            if not isinstance(state, bool):
                issues.append("auction_component_unknown")
        block = entry.get("prep")
        state = block.get("state") if isinstance(block, dict) else None
        if not isinstance(state, bool):
            issues.append("prep_component_unknown")
        if factor_ranking_enabled:
            factor = entry.get("factor")
            if not isinstance(factor, dict) or factor.get("mode") != "on":
                issues.append("factor_component_unknown")
            else:
                score = factor.get("score")
                if score is None or isinstance(score, bool):
                    issues.append("factor_component_unknown")
                else:
                    try:
                        number = float(score)
                    except (TypeError, ValueError):
                        number = None
                    if number is None or not math.isfinite(number):
                        issues.append("factor_component_unknown")
        return issues

    first_issues = _component_issues(first_cand)
    if first_issues:
        return {"action": "degrade_keep", "selected_index": 0,
                "reason": "r_component_unknown", "valid": False,
                "evidence": {"first_code": (first_cand or {}).get("code"),
                             "issues": first_issues}}
    first_parts = _parts(first_sig, first_cand)
    first_code = (first_cand or {}).get("code")
    threshold = first_comp - 3.0
    considered = []
    unknown_components = False
    for index in range(1, len(signals)):
        sig, cand = signals[index]
        code = (cand or {}).get("code")
        parts = _parts(sig, cand)
        comp = finite_number((cand or {}).get("composite_score"))
        cand_risk = price_risk_state(sig)
        issues = _component_issues(cand)
        eligible = True
        reason = ""
        if issues:
            eligible = False
            reason = "rank_component_unknown"
            unknown_components = True
        elif parts != first_parts:
            eligible = False
            reason = "rank_components_mismatch"
        elif comp is None:
            eligible = False
            reason = "composite_invalid"
            unknown_components = True
        elif comp < threshold:
            eligible = False
            reason = "composite_below_tolerance"
        elif cand_risk != "false":
            eligible = False
            reason = "risk_not_strict_false"
        considered.append({
            "code": code, "composite_score": comp, "risk_state": cand_risk,
            "eligible": eligible, "reason": reason,
            "component_issues": issues,
            "rank_components": {
                "auction_order": parts[0], "prep_order": parts[1],
                "factor_rank": parts[2], "factor_score": -parts[3],
            },
        })
        if eligible:
            evidence = {
                "first_code": first_code, "first_composite": first_comp,
                "first_risk_state": "true", "threshold": threshold,
                "replacement_code": code, "replacement_composite": comp,
                "replacement_risk_state": cand_risk,
                "rank_components": considered[-1]["rank_components"],
                "considered": considered,
            }
            return {"action": "replace", "selected_index": index,
                    "reason": "r_replace", "valid": True, "evidence": evidence}
    if unknown_components:
        return {"action": "degrade_keep", "selected_index": 0,
                "reason": "r_component_unknown", "valid": False,
                "evidence": {"first_code": first_code,
                             "first_composite": first_comp,
                             "threshold": threshold, "considered": considered}}
    return {"action": "keep", "selected_index": 0,
            "reason": "r_no_eligible_replacement", "valid": True,
            "evidence": {"first_code": first_code,
                         "first_composite": first_comp,
                         "threshold": threshold, "considered": considered}}


class ShadowVariantPolicy:
    def __init__(self, code: str):
        if code not in POLICY_CODES:
            raise ValueError(f"未知影子变体：{code}")
        self.code = code
        self.rule_version = RULE_VERSIONS[code]

    def decide_entry(self, signal: Optional[dict], row: dict, day: str,
                     calendar_days: Optional[list] = None) -> dict:
        if self.code == "virtual_a":
            return {"action": "keep", "reason": "virtual_a",
                    "valid": True, "evidence": {}}
        if self.code == "h_plus":
            return decide_h_plus(signal, row, day, calendar_days)
        if self.code == "s":
            return decide_s(signal, row, day, calendar_days)
        return {"action": "keep", "reason": "r_deferred_to_selector",
                "valid": True, "evidence": {}}


POLICIES = {code: ShadowVariantPolicy(code) for code in POLICY_CODES}


class ShadowVariantRuntime:
    """包装冻结 A 运行时：共享原始信号 + 变体过滤 + R 选择器。

    - ``evaluate_entry`` 使用共享 raw cache（同帧同代码原始 A 信号只算一次）；
    - H+/S 只过滤/标注；R 通过 ``make_selector`` 交给 TradingEngine(buy_selector=...)；
    - 退出始终委托冻结 A，不复制退出规则。
    """

    def __init__(self, base_runtime, policy: ShadowVariantPolicy, *,
                 shared_raw: Optional[dict] = None, day: str = ""):
        self.base = base_runtime
        self.policy = policy
        self.shared_raw = shared_raw if shared_raw is not None else {}
        self.day = day
        self.traces: dict[str, dict] = {}
        self.fallback_a = False
        self.calendar_days: list = []
        self.last_selection_trace: Optional[dict] = None
        self.last_note: Optional[str] = None
        self.last_note_code: Optional[str] = None

    def __getattr__(self, name):
        return getattr(self.base, name)

    @property
    def strategy_id(self):
        return getattr(self.base, "strategy_id", "")

    @property
    def strategy_ref(self):
        return getattr(self.base, "strategy_ref", {})

    @property
    def source(self):
        return getattr(self.base, "source", "user")

    @property
    def controls(self):
        return getattr(self.base, "controls", None)

    def reset_frame(self, *, day: str = "") -> None:
        self.traces = {}
        self.last_selection_trace = None
        self.last_note = None
        self.last_note_code = None
        if day:
            self.day = day

    def _raw_key(self, candidate, row, timestamp, phase) -> tuple:
        return (str((candidate or {}).get("code") or ""), int(timestamp or 0),
                str(phase or ""))

    def evaluate_entry(self, *, candidate, row, cfg, prev_row, hist_rows,
                       intraday_bars, sentiment_pct, trade_date, timestamp,
                       phase, account) -> Optional[dict]:
        self.last_note = None
        self.last_note_code = None
        code = str((candidate or {}).get("code") or "")
        key = self._raw_key(candidate, row, timestamp, phase)
        if key not in self.shared_raw:
            try:
                raw = self.base.evaluate_entry(
                    candidate=candidate, row=row, cfg=cfg, prev_row=prev_row,
                    hist_rows=hist_rows, intraday_bars=intraday_bars,
                    sentiment_pct=sentiment_pct, trade_date=trade_date,
                    timestamp=timestamp, phase=phase, account=account)
            except Exception as exc:  # noqa: BLE001
                self.traces[code] = {
                    "policy": self.policy.code, "raw_signal": None,
                    "raw_reason_code": "", "variant_action": "error",
                    "variant_reason_code": "strategy_runtime_error",
                    "condition_evidence": {}, "valid": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
                raise
            self.shared_raw[key] = {
                "signal": copy.deepcopy(raw),
                "note": getattr(self.base, "last_note", None),
                "note_code": getattr(self.base, "last_note_code", None),
            }
        raw_entry = self.shared_raw[key]
        raw = copy.deepcopy(raw_entry["signal"])
        if isinstance(raw, dict) and isinstance(prev_row, dict) and "prev_row" not in raw:
            pass
        day = str(trade_date or self.day or row.get("date") or "")
        if self.fallback_a:
            decision = {"action": "keep", "reason": "fallback_a",
                        "valid": True, "evidence": {"fallback_a": True}}
        else:
            decision = self.policy.decide_entry(
                raw, row or {}, day, self.calendar_days)
        trace = {
            "policy": self.policy.code,
            "fallback_a": bool(self.fallback_a),
            "raw_signal": copy.deepcopy(raw),
            "raw_reason_code": signal_reason_code(raw) if raw else (
                raw_entry["note_code"] or "no_signal"),
            "variant_action": decision["action"],
            "variant_reason_code": decision["reason"],
            "condition_evidence": decision.get("evidence") or {},
            "valid": bool(decision.get("valid", True)),
            "risk_state": price_risk_state(raw) if raw else "false",
        }
        self.traces[code] = trace
        if raw is None:
            self.last_note = raw_entry["note"]
            self.last_note_code = raw_entry["note_code"]
            return None
        if decision["action"] == "skip":
            self.last_note = f"{self.policy.code} 跳过：{decision['reason']}"
            self.last_note_code = f"{self.policy.code}_skipped"
            return None
        return raw

    def make_selector(self):
        if self.policy.code != "r":
            return None

        def _selector(signals, cfg):
            if self.fallback_a:
                decision = {"action": "keep", "selected_index": 0,
                            "reason": "fallback_a", "valid": True,
                            "evidence": {"fallback_a": True}}
            else:
                decision = r_select(signals, cfg)
            self.last_selection_trace = decision
            return int(decision.get("selected_index") or 0)

        return _selector

    def evaluate_exit(self, *, position, row, hold_days, cfg, intraday_bars,
                      trade_date, timestamp, phase, account):
        self.last_note = None
        self.last_note_code = None
        return self.base.evaluate_exit(
            position=position, row=row, hold_days=hold_days, cfg=cfg,
            intraday_bars=intraday_bars, trade_date=trade_date,
            timestamp=timestamp, phase=phase, account=account)

    def explain_buy_candidate(self, *args, **kwargs):
        fn = getattr(self.base, "explain_buy_candidate", None)
        return fn(*args, **kwargs) if callable(fn) else {}

    def explain_buy_checks(self, *args, **kwargs):
        fn = getattr(self.base, "explain_buy_checks", None)
        return fn(*args, **kwargs) if callable(fn) else []
