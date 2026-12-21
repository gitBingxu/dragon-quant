"""单票建议仓位公式与组合边界（纯函数）。

产品方案 §10.2 / §10.3 的唯一实现。输入只有普通 ``dict`` / 标量，输出普通
``dict``；本模块**无 I/O**：不读文件 / 数据库 / 环境变量 / 时钟，不发请求。

设计模式：

* **策略（Strategy）** —— 档位基数、角色上限与各系数全部来自
  :class:`ReviewConfig`；换一组配置即换一套仓位口径，公式不变；
* **模板方法（Template Method）** —— 所有分支都收敛到
  ``_finalize``（系数连乘 → 角色封顶 → 向下取整 → 三态输出）。

三态语义：``None``（数据/置信不足）、``0``（明确不参与）、``>0``（可准备建仓）。
单票仓位彼此独立、**不做归一**；组合只汇总与告警，不给出优先买入顺序。
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from .config import CONFIG, ReviewConfig
from .gates import (
    ELIGIBILITY_ELIGIBLE,
    ELIGIBILITY_NOT_QUALIFIED,
    ELIGIBILITY_UNKNOWN,
    GATE_BLOCKED,
    GATE_UNKNOWN,
    REASON_DATA_INSUFFICIENT,
    REASON_MARKET_BUDGET_UNKNOWN,
    REASON_MARKET_BUDGET_ZERO,
    REASON_NOT_MAINLINE,
    REASON_POSITION_BELOW_MIN_UNIT,
)

_SUM_WARNING = "sum_exceeds_100"


# ---------------------------------------------------------------------------
# 标量工具
# ---------------------------------------------------------------------------


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    return None


def _confidence_coef(confidence: float | None, config: ReviewConfig) -> float | None:
    """置信度 → 系数；低于最低档位返回 ``None``（由 G7 判 null）。"""

    if confidence is None:
        return None
    for threshold, coef in config.confidence_coef_bands:
        if confidence >= float(threshold):
            return float(coef)
    return None


def _market_coef(market: Mapping[str, Any], config: ReviewConfig) -> float:
    state = market.get("state") if isinstance(market, Mapping) else None
    if not isinstance(state, str) or state not in config.market_state_coef:
        state = "unknown"
    return float(config.market_state_coef[state])


def _role_cap(role: Any, config: ReviewConfig) -> float | None:
    """角色上限；``role=null`` 绝不回退到 follower（AC-P18）。"""

    if not isinstance(role, str) or not role:
        return None
    cap = config.role_cap_pct.get(role)
    return None if cap is None else float(cap)


def _floor_to_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    units = math.floor(value / step + 1e-9)
    return round(units * step, 2)


def _finalize(
    *, eligibility: str, position_pct: float | None,
    reason_code: str | None = None, basis: list[dict] | None = None,
    warnings: list[str] | None = None,
) -> dict:
    return {
        "eligibility": eligibility,
        "position_pct": position_pct,
        "position_basis": basis or [],
        "reason_code": reason_code,
        "warnings": list(warnings or []),
    }


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def size_position(
    scored: dict, market: dict, config: ReviewConfig = CONFIG
) -> dict:
    """单票建议仓位（纯函数）。

    ``scored`` 需同时携带评分字段（``role`` / ``review_grade`` / ``confidence``）
    与闸门结果（``gate_status`` / ``reason_code`` / ``risk_coef`` / ``liq_coef`` /
    ``one_word_coef``）。返回 ``eligibility`` / ``position_pct`` /
    ``position_basis`` / ``reason_code`` / ``warnings``。

    公式（产品 §10.2）::

        raw = grade_base × market_coef × confidence_coef × risk_coef
              × liq_coef × one_word_coef
        position = floor_to_step(min(raw, role_cap))
        若 position < position_min_pct → 0（position_below_min_unit）
    """

    source = scored if isinstance(scored, Mapping) else {}
    market_payload = market if isinstance(market, Mapping) else {}
    warnings = list(source.get("warnings") or [])

    gate_status = source.get("gate_status")
    if gate_status == GATE_UNKNOWN:
        return _finalize(
            eligibility=ELIGIBILITY_UNKNOWN, position_pct=None,
            reason_code=source.get("reason_code"), warnings=warnings)
    if gate_status == GATE_BLOCKED:
        return _finalize(
            eligibility=ELIGIBILITY_NOT_QUALIFIED, position_pct=0.0,
            reason_code=source.get("reason_code"), warnings=warnings)

    role_cap = _role_cap(source.get("role"), config)
    if role_cap is None:
        # diagnostic_non_mainline：不获得任何角色上限，也不借用 follower。
        return _finalize(
            eligibility=ELIGIBILITY_NOT_QUALIFIED, position_pct=0.0,
            reason_code=REASON_NOT_MAINLINE, warnings=warnings)

    grade = source.get("review_grade")
    base = config.grade_base_pct.get(grade) if isinstance(grade, str) else None
    if base is None:
        return _finalize(
            eligibility=ELIGIBILITY_UNKNOWN, position_pct=None,
            reason_code=REASON_DATA_INSUFFICIENT, warnings=warnings)

    confidence_coef = _confidence_coef(_num(source.get("confidence")), config)
    if confidence_coef is None:
        # 防御：正常情况下 G7 已把 < 0.60 判为 unknown。
        return _finalize(
            eligibility=ELIGIBILITY_UNKNOWN, position_pct=None,
            reason_code="confidence_insufficient", warnings=warnings)

    market_coef = _market_coef(market_payload, config)
    risk_coef = _num(source.get("risk_coef"))
    liq_coef = _num(source.get("liq_coef"))
    one_word_coef = _num(source.get("one_word_coef"))
    if risk_coef is None:
        risk_coef = float(config.risk_coef["unknown"])
    if liq_coef is None:
        liq_coef = 1.0
    if one_word_coef is None:
        one_word_coef = 1.0

    raw = (float(base) * market_coef * confidence_coef
           * risk_coef * liq_coef * one_word_coef)
    capped = min(raw, role_cap)
    position = _floor_to_step(capped, float(config.position_step_pct))

    basis = [
        {"factor": "grade_base", "value": float(base)},
        {"factor": "market_coef", "value": market_coef},
        {"factor": "confidence_coef", "value": confidence_coef},
        {"factor": "risk_coef", "value": risk_coef},
        {"factor": "liq_coef", "value": liq_coef},
        {"factor": "one_word_coef", "value": one_word_coef},
        {"factor": "raw_pct", "value": round(raw, 2)},
        {"factor": "role_cap", "value": role_cap},
    ]

    if position < float(config.position_min_pct):
        return _finalize(
            eligibility=ELIGIBILITY_NOT_QUALIFIED, position_pct=0.0,
            reason_code=REASON_POSITION_BELOW_MIN_UNIT, basis=basis,
            warnings=warnings)

    return _finalize(
        eligibility=ELIGIBILITY_ELIGIBLE, position_pct=position,
        basis=basis, warnings=warnings)


def _budget_trace(status: str, *, budget_pct: float | None,
                  pre_sum_pct: float, scale_factor: float | None,
                  final_sum_pct: float, reason_code: str | None = None) -> dict:
    return {
        "gate": "GB_market_budget",
        "evaluated": True,
        "passed": status in ("within_limit", "scaled"),
        "reason_code": reason_code,
        "detail": status,
        "budget_pct": budget_pct,
        "pre_budget_sum_pct": pre_sum_pct,
        "scale_factor": scale_factor,
        "final_sum_pct": final_sum_pct,
    }


def allocate_budget(
    candidates: Any, budget_fraction: float | None,
    config: ReviewConfig = CONFIG,
) -> dict:
    """市场总仓位预算统一分配（就地修改 dict 列表，纯函数，无 I/O）。

    ``budget_fraction`` = ``sentiment.position_pct``（0–1 为总建仓预算上限）：

    * ``> 0``：原单票建议合计超过上限才按统一比例缩减；每只仍走 floor step/min，
      余额不强行分配；未超限保持原值（factor=1.0）。
    * ``== 0``：原本可建仓的正仓位归 0/not_qualified（reason=market_budget_zero）；
      原本已 0/unknown 的候选保留原原因。
    * ``None``（未知）：原本正仓位转 unknown/null（reason=market_budget_unknown）；
      原本已 0/unknown 的候选保留原状态。

    返回预算执行报告（原始合计 / 缩放因子 / 最终合计 / 状态）。
    """

    rows = candidates if isinstance(candidates, list) else []
    step = float(config.position_step_pct)
    min_unit = float(config.position_min_pct)
    positive = [
        item for item in rows
        if isinstance(item, dict) and (_num(item.get("position_pct")) or 0.0) > 0
    ]
    for item in rows:
        if isinstance(item, dict):
            item["position_pct_pre_budget"] = item.get("position_pct")
            item["budget_scale_factor"] = 1.0
    pre_sum = round(sum(float(item["position_pct"]) for item in positive), 2)

    budget = _num(budget_fraction)
    if budget is None or budget < 0:
        for item in positive:
            item["eligibility"] = ELIGIBILITY_UNKNOWN
            item["position_pct"] = None
            item["reason_code"] = REASON_MARKET_BUDGET_UNKNOWN
            item["budget_scale_factor"] = None
            item["position_budget_pct"] = None
            item["gate_trace"] = list(item.get("gate_trace") or []) + [
                _budget_trace("unknown", budget_pct=None, pre_sum_pct=pre_sum,
                              scale_factor=None, final_sum_pct=0.0,
                              reason_code=REASON_MARKET_BUDGET_UNKNOWN)]
        return {
            "status": "unknown",
            "limit_pct": None,
            "pre_budget_sum_pct": pre_sum,
            "scale_factor": None,
            "final_sum_pct": 0.0,
            "unallocated_pct": None,
        }

    budget_pct = round(budget * 100.0, 2)
    if budget_pct <= 0:
        for item in positive:
            item["eligibility"] = ELIGIBILITY_NOT_QUALIFIED
            item["position_pct"] = 0.0
            item["reason_code"] = REASON_MARKET_BUDGET_ZERO
            item["budget_scale_factor"] = 0.0
            item["position_budget_pct"] = budget_pct
            item["gate_trace"] = list(item.get("gate_trace") or []) + [
                _budget_trace("zero", budget_pct=budget_pct, pre_sum_pct=pre_sum,
                              scale_factor=0.0, final_sum_pct=0.0,
                              reason_code=REASON_MARKET_BUDGET_ZERO)]
        return {
            "status": "zero",
            "limit_pct": budget_pct,
            "pre_budget_sum_pct": pre_sum,
            "scale_factor": 0.0,
            "final_sum_pct": 0.0,
            "unallocated_pct": budget_pct,
        }

    if pre_sum <= budget_pct or pre_sum <= 0:
        for item in positive:
            item["position_budget_pct"] = budget_pct
            item["gate_trace"] = list(item.get("gate_trace") or []) + [
                _budget_trace("within_limit", budget_pct=budget_pct,
                              pre_sum_pct=pre_sum, scale_factor=1.0,
                              final_sum_pct=pre_sum)]
        return {
            "status": "within_limit" if pre_sum > 0 else "no_positive_positions",
            "limit_pct": budget_pct,
            "pre_budget_sum_pct": pre_sum,
            "scale_factor": 1.0,
            "final_sum_pct": pre_sum,
            "unallocated_pct": round(budget_pct - pre_sum, 2),
        }

    factor = budget_pct / pre_sum
    final_sum = 0.0
    for item in positive:
        original = float(item["position_pct"])
        scaled = _floor_to_step(original * factor, step)
        item["budget_scale_factor"] = round(factor, 6)
        item["position_budget_pct"] = budget_pct
        basis = list(item.get("position_basis") or [])
        basis.extend([
            {"factor": "position_pct_pre_budget", "value": original},
            {"factor": "market_budget_pct", "value": budget_pct},
            {"factor": "budget_pre_budget_sum_pct", "value": pre_sum},
            {"factor": "budget_scale_factor", "value": round(factor, 6)},
        ])
        if scaled < min_unit:
            item["eligibility"] = ELIGIBILITY_NOT_QUALIFIED
            item["position_pct"] = 0.0
            item["reason_code"] = REASON_POSITION_BELOW_MIN_UNIT
        else:
            item["position_pct"] = scaled
            final_sum += scaled
        item["position_basis"] = basis
        item["gate_trace"] = list(item.get("gate_trace") or []) + [
            _budget_trace("scaled", budget_pct=budget_pct,
                          pre_sum_pct=pre_sum, scale_factor=round(factor, 6),
                          final_sum_pct=0.0)]
    final_sum = round(final_sum, 2)
    for item in positive:
        trace = item.get("gate_trace") or []
        if trace and isinstance(trace[-1], dict) and trace[-1].get("gate") == "GB_market_budget":
            trace[-1]["final_sum_pct"] = final_sum
    return {
        "status": "scaled",
        "limit_pct": budget_pct,
        "pre_budget_sum_pct": pre_sum,
        "scale_factor": round(factor, 6),
        "final_sum_pct": final_sum,
        "unallocated_pct": round(budget_pct - final_sum, 2),
    }


def portfolio_summary(
    candidates: Any, config: ReviewConfig = CONFIG
) -> dict:
    """组合边界：只汇总有效单票仓位；``> 100%`` 时给 ``sum_exceeds_100``。

    **不做归一、不排序、不推荐优先买入**：单票仓位彼此独立，加总可能超过 100%。
    ``None``（未知）与 ``0``（明确不参与）都不计入分母。
    """

    rows = candidates if isinstance(candidates, list) else []
    total = 0.0
    for item in rows:
        if not isinstance(item, Mapping):
            continue
        value = _num(item.get("position_pct"))
        if value is not None and value > 0:
            total += value
    total = round(total, 2)
    limit = float(config.portfolio_sum_limit_pct)
    return {
        "sum_pct": total,
        "warning": _SUM_WARNING if total > limit else None,
    }


__all__ = ["allocate_budget", "portfolio_summary", "size_position"]
