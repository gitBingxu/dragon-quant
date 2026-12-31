"""prep 原始证据投影（ASTRA-F01 KR1，5 个证据因子）。

与 ``prep_review.py``（受 ``review.config_hash`` 门禁的六维评分因子）职责不同：
同一 ``prep_snapshots`` 数据源，但这里只投影**原始字段证据**，不做评分模型计算，
**不受 review 配置门禁约束**——历史 v1 快照（11/12 review config hash
``d464dae73323``）也能产出 follower/B/2.5，复现 2026-11-13 的 11/29 双证据降仓。

数据源：``assets.db / prep_snapshots.result_json``（engine 的
``_load_prep_source`` 适配为纯 dict）。本模块**零 I/O**，不 import
``review_account`` / ``workspace``。

铁律：
  - 全部 ``default_enabled=False``、``pit_rule=derived``、``owner="factors"``；
  - 缺失一律用「无行」表达，绝不写 0 / 中性分（``position_pct=0`` 例外：真实值写 0）；
  - ``payload_trade_date != trade_date`` → 整族 ``SourceUnavailable``（prep_date_mismatch）；
  - 同 code 多条 review_candidates → 该 code 不写行（prep_row_duplicate）；
  - 写入时刻（``snapshot_created_at``）投影为独立因子，供策略执行晚写守卫；
  - ``review_candidates`` 不是数组 → ``SourceUnavailable``（prep_review_candidates_invalid）。
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from dragon_quant.infra.factor.types import (
    FactorContext,
    FactorFrame,
    FactorSpec,
    SourceUnavailable,
    SpecDefaults,
)

SOURCE = "prep"
IMPL_PREFIX = "builtin.prep_evidence"
SHANGHAI = ZoneInfo("Asia/Shanghai")

ROLE_MAPPING = {
    "leader": 5.0, "vanguard": 4.0, "mainstay": 3.0,
    "capacity": 2.0, "follower": 1.0,
}
GRADE_MAPPING = {"S": 4.0, "A": 3.0, "B": 2.0, "C": 1.0, "D": 0.0}


def _shanghai_epoch_ms(value: Any) -> Optional[int]:
    """created_at（SQLite 本地时间字符串）按上海时区解析为 epoch 毫秒。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    else:
        parsed = parsed.astimezone(SHANGHAI)
    return int(round(parsed.timestamp() * 1000))


def _review_rows(ctx: FactorContext) -> tuple[list[dict], dict[str, dict], dict[str, int]]:
    """校验日期/数组并返回 (原始行列表, 唯一 code→行, 重复计数)。"""
    source = ctx.source_rows
    payload_date = source.get("payload_trade_date")
    if payload_date != ctx.trade_date:
        raise SourceUnavailable(
            f"prep_date_mismatch: payload_trade_date={payload_date!r} "
            f"factor_date={ctx.trade_date!r}")
    rows = source.get("review_candidates")
    if not isinstance(rows, list):
        raise SourceUnavailable("prep_review_candidates_invalid: review_candidates 不是数组")
    counts: dict[str, int] = {}
    first: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = row.get("code")
        if not isinstance(code, str) or not code:
            continue
        counts[code] = counts.get(code, 0) + 1
        first.setdefault(code, row)
    duplicates = {code: count for code, count in counts.items() if count > 1}
    unique = {code: row for code, row in first.items() if code not in duplicates}
    return rows, unique, duplicates


def _meta(ctx: FactorContext, counters: dict, denominator: int) -> dict:
    source = ctx.source_rows
    return {
        "snapshot_version": source.get("snapshot_version"),
        "snapshot_created_at": source.get("snapshot_created_at"),
        "payload_trade_date": source.get("payload_trade_date"),
        "denominator": denominator,
        "counters": dict(counters),
    }


def _frame(ctx: FactorContext, values: dict[str, float], counters: dict,
           denominator: int) -> FactorFrame:
    meta = _meta(ctx, counters, denominator)
    if denominator > 0 and not values:
        meta["expected_empty"] = True
    return FactorFrame(values=values, available_at=None, source=SOURCE, meta=meta)


def _base_counters(denominator: int, duplicates: dict[str, int]) -> dict:
    return {"missing": 0, "duplicate": len(duplicates),
            "denominator": denominator}


def _enum_factor(ctx: FactorContext, key: str, mapping: dict[str, float]) -> FactorFrame:
    rows, unique, duplicates = _review_rows(ctx)
    denominator = len(rows)
    counters = _base_counters(denominator, duplicates)
    values: dict[str, float] = {}
    for code, row in unique.items():
        raw = row.get(key)
        if isinstance(raw, str) and raw in mapping:
            values[code] = float(mapping[raw])
        else:
            counters["missing"] += 1
    return _frame(ctx, values, counters, denominator)


def compute_eligible(ctx: FactorContext) -> FactorFrame:
    rows, unique, duplicates = _review_rows(ctx)
    denominator = len(rows)
    counters = _base_counters(denominator, duplicates)
    eligible_value = ctx.params.get("eligible_value", "eligible")
    values: dict[str, float] = {}
    for code, row in unique.items():
        raw = row.get("eligibility")
        if isinstance(raw, str):
            values[code] = 1.0 if raw == eligible_value else 0.0
        else:
            counters["missing"] += 1
    return _frame(ctx, values, counters, denominator)


def compute_role(ctx: FactorContext) -> FactorFrame:
    mapping = ctx.params.get("mapping") or ROLE_MAPPING
    return _enum_factor(ctx, "role", mapping)


def compute_grade(ctx: FactorContext) -> FactorFrame:
    mapping = ctx.params.get("mapping") or GRADE_MAPPING
    return _enum_factor(ctx, "review_grade", mapping)


def compute_position_pct(ctx: FactorContext) -> FactorFrame:
    rows, unique, duplicates = _review_rows(ctx)
    denominator = len(rows)
    counters = _base_counters(denominator, duplicates)
    values: dict[str, float] = {}
    for code, row in unique.items():
        raw = row.get("position_pct")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            counters["missing"] += 1
            continue
        number = float(raw)
        if not math.isfinite(number) or number < 0:
            counters["missing"] += 1
            continue
        values[code] = number
    return _frame(ctx, values, counters, denominator)


def compute_snapshot_written_at_ms(ctx: FactorContext) -> FactorFrame:
    rows, unique, duplicates = _review_rows(ctx)
    denominator = len(rows)
    counters = _base_counters(denominator, duplicates)
    stamp = _shanghai_epoch_ms(ctx.source_rows.get("snapshot_created_at"))
    values: dict[str, float] = {}
    if stamp is None:
        counters["missing"] = max(denominator - counters["duplicate"], 0)
        counters["created_at_invalid"] = 1
    else:
        for code in unique:
            values[code] = float(stamp)
    return _frame(ctx, values, counters, denominator)


_SPEC_FIELDS = SpecDefaults(
    frequency="1d",
    source=SOURCE,
    available_phase="prep",
    pit_rule="derived",
    default_enabled=False,
    owner="factors",
)

SPECS: tuple[FactorSpec, ...] = (
    FactorSpec(
        name="prep_evidence_eligible", label="复盘证据-可买资格",
        compute=compute_eligible,
        impl_key=f"{IMPL_PREFIX}.eligible.v1",
        direction="higher_better", unit="flag",
        params={"eligible_value": "eligible"},
        description="eligibility=='eligible'→1，其他字符串→0；缺失/非字符串/重复/日期不符→无行",
        **_SPEC_FIELDS,
    ),
    FactorSpec(
        name="prep_evidence_role", label="复盘证据-主线角色",
        compute=compute_role,
        impl_key=f"{IMPL_PREFIX}.role.v1",
        direction="higher_better", unit="score",
        params={"mapping": ROLE_MAPPING},
        description="leader5/vanguard4/mainstay3/capacity2/follower1；null/未知→无行",
        **_SPEC_FIELDS,
    ),
    FactorSpec(
        name="prep_evidence_grade", label="复盘证据-评级",
        compute=compute_grade,
        impl_key=f"{IMPL_PREFIX}.grade.v1",
        direction="higher_better", unit="score",
        params={"mapping": GRADE_MAPPING},
        description="S4/A3/B2/C1/D0；未知→无行",
        **_SPEC_FIELDS,
    ),
    FactorSpec(
        name="prep_evidence_position_pct", label="复盘证据-建议仓位",
        compute=compute_position_pct,
        impl_key=f"{IMPL_PREFIX}.position_pct.v1",
        direction="higher_better", unit="pct",
        params={},
        description="有限非 bool 且 >=0 的原值；0 写行保留语义；负/缺失→无行",
        **_SPEC_FIELDS,
    ),
    FactorSpec(
        name="prep_evidence_snapshot_written_at_ms", label="复盘证据-快照写入时刻",
        compute=compute_snapshot_written_at_ms,
        impl_key=f"{IMPL_PREFIX}.snapshot_written_at_ms.v1",
        direction="neutral", unit="ms",
        params={},
        description="快照 created_at 按上海时区解析的 epoch 毫秒；无法解析→无行",
        **_SPEC_FIELDS,
    ),
)
