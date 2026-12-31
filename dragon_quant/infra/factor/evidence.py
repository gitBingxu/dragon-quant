"""证据因子版本计划 / 校验（ASTRA-F01 KR1+KR2 共用纯函数）。

单一真源：冻结 ``strategy_ref`` 的 ``evidence_factors`` + ``factor_versions``。
历史增量构建、sim-trade 09:25 定向构建与测试都调用这里的纯函数，避免各自比对
注册表 latest 造成版本漂移或静默放行。

只依赖 ``infra.factor`` 内模块；不读写存储、不触网。
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Optional

EVIDENCE_SOURCES = ("prep", "auction")


def evidence_factor_names(ref: Any) -> list[str]:
    """冻结 ref 中声明的证据因子名（缺失/非法 → 空列表由调用方决定拒绝）。"""
    if not isinstance(ref, dict):
        return []
    raw = ref.get("evidence_factors")
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for name in raw:
        if isinstance(name, str) and name and name not in out:
            out.append(name)
    return out


def check_evidence_versions(ref: dict, specs: Optional[Iterable] = None) -> dict:
    """校验每个证据因子都有冻结版本且当前注册表版本与之一致。

    返回稳定结构（不抛异常）::

        {"ok": bool, "reason": str, "names": [...], "versions": {name: frozen},
         "expected_versions": {name: current|None},
         "mismatches": [{"name", "frozen", "current", "reason"}]}
    """
    result: dict[str, Any] = {
        "ok": False, "reason": "", "names": [], "versions": {},
        "expected_versions": {}, "mismatches": [],
    }
    if not isinstance(ref, dict):
        result["reason"] = "evidence_ref_invalid"
        return result
    raw = ref.get("evidence_factors", [])
    if raw is None:
        raw = []
    if not isinstance(raw, (list, tuple)) or any(
            not isinstance(item, str) or not item for item in raw):
        result["reason"] = "evidence_factors_invalid"
        return result
    names: list[str] = []
    for item in raw:
        if item not in names:
            names.append(item)
    result["names"] = list(names)
    frozen_map = ref.get("factor_versions")
    if not isinstance(frozen_map, dict):
        frozen_map = {}
    index = _spec_index(specs)
    mismatches: list[dict] = []
    for name in names:
        frozen = frozen_map.get(name)
        frozen_text = frozen if isinstance(frozen, str) and frozen else None
        spec = index.get(name)
        current = None
        if spec is not None:
            from .registry import compute_version

            current = compute_version(spec)
        result["expected_versions"][name] = current
        if frozen_text is None:
            mismatches.append({"name": name, "frozen": None, "current": current,
                               "reason": f"version_not_frozen:{name}"})
            continue
        result["versions"][name] = frozen_text
        if spec is None:
            mismatches.append({"name": name, "frozen": frozen_text,
                               "current": None,
                               "reason": f"unknown_factor:{name}"})
            continue
        if getattr(spec, "source", None) not in EVIDENCE_SOURCES:
            mismatches.append({"name": name, "frozen": frozen_text,
                               "current": current,
                               "reason": f"unsupported_source:{name}"})
            continue
        if current != frozen_text:
            mismatches.append({"name": name, "frozen": frozen_text,
                               "current": current,
                               "reason": f"version_mismatch:{name}"})
    result["mismatches"] = mismatches
    if mismatches:
        result["reason"] = mismatches[0]["reason"]
        result["ok"] = False
    else:
        result["ok"] = True
    return result


def evidence_build_plan(ref: dict, trade_date: str, *, strict_prev: Optional[str],
                        specs: Optional[Iterable] = None) -> dict:
    """把证据因子按来源映射到构建日期：auction→T，prep→严格 T-1。

    ``strict_prev`` 必须为合法 ``YYYY-MM-DD`` 且严格早于 ``trade_date``；
    prep 证据因子存在而 ``strict_prev`` 缺失时 fail-closed。
    """
    checked = check_evidence_versions(ref, specs=specs)
    plan: dict[str, Any] = {
        **checked,
        "trade_date": trade_date,
        "strict_prev": strict_prev,
        "names_by_date": {},
    }
    if not checked["ok"]:
        return plan
    index = _spec_index(specs)
    names_by_date: dict[str, list[str]] = {}
    for name in checked["names"]:
        source = getattr(index.get(name), "source", None)
        if source == "auction":
            names_by_date.setdefault(str(trade_date), []).append(name)
        elif source == "prep":
            prev = strict_prev if isinstance(strict_prev, str) else ""
            if (len(prev) != 10 or prev[4] != "-" or prev[7] != "-"
                    or not (prev < str(trade_date))):
                plan["ok"] = False
                plan["reason"] = "strict_prev_invalid"
                plan["names_by_date"] = {}
                return plan
            names_by_date.setdefault(prev, []).append(name)
        else:
            plan["ok"] = False
            plan["reason"] = f"unsupported_source:{name}"
            plan["names_by_date"] = {}
            return plan
    plan["names_by_date"] = {day: sorted(names)
                             for day, names in sorted(names_by_date.items())}
    return plan


# ─── 历史/显式增量证据因子构建（KR1；纯 infra，无 feature import） ────────


def _spec_index(specs: Optional[Iterable] = None) -> dict[str, Any]:
    if specs is not None:
        return {spec.name: spec for spec in specs}
    from .registry import FACTOR_SPECS

    return {spec.name: spec for spec in FACTOR_SPECS}


def _dates_by_source(names: list[str], index: dict, date_from: str,
                     date_to: str, *, db_path=None) -> dict[str, dict[str, list[str]]]:
    from dragon_quant.infra.assets import db as assets_db

    auction_names = [n for n in names
                     if getattr(index.get(n), "source", None) == "auction"]
    prep_names = [n for n in names
                  if getattr(index.get(n), "source", None) == "prep"]
    plan: dict[str, dict[str, list[str]]] = {}
    if auction_names:
        for day in assets_db.list_auction_snapshot_dates(
                date_from=date_from, date_to=date_to, source="v2",
                db_path=db_path):
            plan.setdefault(day, {"auction": [], "prep": []})["auction"] = list(
                auction_names)
    if prep_names:
        all_prep_dates = assets_db.list_prep_snapshot_dates(
            date_to=date_to, source="v2", db_path=db_path)
        prior = [day for day in all_prep_dates if str(day) < str(date_from)]
        selected = list(prior[-1:]) if prior else []
        selected.extend(day for day in all_prep_dates
                        if str(date_from) <= str(day) <= str(date_to))
        for day in selected:
            plan.setdefault(day, {"auction": [], "prep": []})["prep"] = list(
                prep_names)
    return plan


def _current_source_identity(day: str, source: str, db_path=None):
    """当前源快照的 (snapshot_created_at, snapshot_version, payload_trade_date)。"""
    from dragon_quant.infra.assets import db as assets_db

    if source == "prep":
        try:
            snap, meta = assets_db.get_prep_snapshot(
                day, source="v2", with_meta=True, db_path=db_path)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(snap, dict):
            return None
        return {"snapshot_created_at": (meta or {}).get("created_at"),
                "snapshot_version": snap.get("version"),
                "payload_trade_date": snap.get("trade_date")}
    if source == "auction":
        try:
            rows = assets_db.list_auction_snapshots(
                day, source="v2", with_meta=True, db_path=db_path)
        except Exception:  # noqa: BLE001
            return None
        rows = [row for row in (rows or []) if isinstance(row, dict)]
        usable = [row for row in rows
                  if row.get("code") and "error" not in row]
        if not usable:
            return None
        created = [str(row["created_at"]) for row in usable
                   if row.get("created_at")]
        versions = [str(row["version"]) for row in usable
                    if row.get("version")]
        return {"snapshot_created_at": max(created) if created else None,
                "snapshot_version": versions[0] if versions else "1"}
    return None


def _existing_names_for(day: str, names: list[str],
                        versions: dict[str, str], *, source: str = "",
                        db_path=None) -> set[str]:
    """已存在且来源 meta（created_at/version）仍匹配当前快照的证据名称。"""
    from . import storage as fstore

    subset = {name: versions[name] for name in names if name in versions}
    if not subset:
        return set()
    try:
        rows = fstore.get_day_rows(
            day, names=list(subset), versions=subset, db_path=db_path)
    except Exception:  # noqa: BLE001
        return set()
    if not rows:
        return set()
    expected = (_current_source_identity(day, source, db_path=db_path)
                if source else None)
    present: set[str] = set()
    for name in subset:
        name_rows = [row for row in rows if row.get("factor_name") == name]
        if not name_rows:
            continue
        if source:
            if expected is None:
                continue
            ok = True
            for row in name_rows:
                try:
                    meta = json.loads(row.get("source_meta_json") or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    ok = False
                    break
                if not isinstance(meta, dict):
                    ok = False
                    break
                if meta.get("snapshot_created_at") != expected.get(
                        "snapshot_created_at"):
                    ok = False
                    break
                if meta.get("snapshot_version") != expected.get(
                        "snapshot_version"):
                    ok = False
                    break
                if (source == "prep"
                        and meta.get("payload_trade_date") not in (
                            None, expected.get("payload_trade_date"))):
                    ok = False
                    break
            if not ok:
                continue
        present.add(name)
    return present


def _source_no_valid_reason(day: str, source: str, *, db_path=None) -> Optional[str]:
    """核实某日某源是否确实没有任何可用证据；有可用源数据返回 None。

    只用于把“确无有效源（v1/未验证/缺失/不兼容旧结构）”与“实际未建/异常”
    严格区分，绝不造数。
    """
    from collections import Counter

    from dragon_quant.infra.assets import db as assets_db

    if source == "prep":
        try:
            snap, meta = assets_db.get_prep_snapshot(
                day, source="v2", with_meta=True, db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            return f"prep_snapshot_read_error:{type(exc).__name__}"
        if not isinstance(snap, dict):
            return "prep_snapshot_missing"
        if snap.get("trade_date") != day:
            return f"prep_date_mismatch:{snap.get('trade_date')!r}"
        candidates = snap.get("candidates")
        if not isinstance(candidates, list):
            return "prep_candidates_not_array"
        rows = snap.get("review_candidates")
        if not isinstance(rows, list):
            return "prep_review_candidates_not_array"
        parsed = [row for row in rows if isinstance(row, dict)
                  and isinstance(row.get("code"), str) and row.get("code")]
        if not parsed:
            return "prep_no_review_rows"
        counts: Counter = Counter()
        for row in parsed:
            counts[row["code"]] += 1
        if all(count > 1 for count in counts.values()):
            return "prep_duplicate_rows_only"
        if not isinstance(meta, dict) or not meta.get("created_at"):
            return "prep_created_at_invalid"
        try:
            from dragon_quant.infra.factor.builtin import prep_evidence as pe
            if pe._shanghai_epoch_ms(meta.get("created_at")) is None:
                return "prep_created_at_invalid"
        except Exception:  # noqa: BLE001
            return "prep_created_at_invalid"
        # 存在可用 review 行 + 合法写入时刻但源快照 candidates 为空/缺 degraded
        # 信息时，engine 按 fail-closed 跳过；归类为无可用源而非静默成功。
        if not candidates:
            return "prep_empty_candidates_degraded_source"
        # 是否有任何语义证据字段可产出（eligibility 字符串、role/grade 合法、
        # position_pct 有限非 bool >=0）；全无效仅剩下的写入时刻元数据不算有效源。
        role_map = ("leader", "vanguard", "mainstay", "capacity", "follower")
        grade_map = ("S", "A", "B", "C", "D")
        for row in parsed:
            if isinstance(row.get("eligibility"), str):
                return None
            if row.get("role") in role_map:
                return None
            if row.get("review_grade") in grade_map:
                return None
            pct = row.get("position_pct")
            if (not isinstance(pct, bool)
                    and isinstance(pct, (int, float))):
                import math as _math
                if _math.isfinite(float(pct)) and float(pct) >= 0:
                    return None
        return "prep_no_valid_evidence_fields"
    if source == "auction":
        try:
            rows = assets_db.list_auction_snapshots(
                day, source="v2", with_meta=True, db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            return f"auction_snapshot_read_error:{type(exc).__name__}"
        rows = [row for row in (rows or []) if isinstance(row, dict)]
        if not rows:
            return "auction_snapshot_missing"
        counts: Counter = Counter()
        for row in rows:
            if row.get("error"):
                counts["corrupt_rows"] += 1
                continue
            code = str(row.get("code") or "")
            if not code:
                counts["missing_code_rows"] += 1
                continue
            if str(row.get("version")) != "2":
                counts["schema_v1_rows"] += 1
                continue
            if row.get("unverified") is not False:
                counts["unverified_rows"] += 1
                continue
            if row.get("reject_reason") == "竞价明细缺失":
                counts["items_missing_rows"] += 1
                continue
            quality = row.get("data_quality")
            if not isinstance(quality, dict) or quality.get("status") != "ok":
                counts["data_quality_not_ok_rows"] += 1
                continue
            if str(row.get("trade_date")) != str(day):
                counts["trade_date_mismatch_rows"] += 1
                continue
            strength = row.get("strength")
            if strength is not None and (
                    isinstance(strength, bool)
                    or not isinstance(strength, (int, float))):
                counts["invalid_strength_rows"] += 1
                continue
            # 至少一行通过证据门槛：本应产出因子行，零行属于未建/异常。
            return None
        detail = ",".join(f"{key}={value}" for key, value in sorted(counts.items()))
        return f"auction_no_compatible_rows({detail})"
    return f"unsupported_source:{source}"


def ensure_evidence_factors(ref: dict, date_from: str, date_to: str, *,
                            specs: Optional[Iterable] = None,
                            db_path=None) -> dict:
    """按冻结版本增量构建 [date_from, date_to] 内已有源快照的证据因子。"""
    checked = check_evidence_versions(ref, specs=specs)
    result: dict = {
        "ok": False, "reason": "", "noop": not checked["names"],
        "names": list(checked["names"]),
        "dates": [], "built": [], "skipped": [],
        "mismatches": list(checked["mismatches"]),
        "unbuilt_after": [], "no_valid_evidence": [],
    }
    if not checked["names"]:
        result["ok"] = True
        return result
    if not checked["ok"]:
        result["reason"] = checked["reason"]
        return result
    index = _spec_index(specs)
    plan = _dates_by_source(checked["names"], index, date_from, date_to,
                            db_path=db_path)
    result["dates"] = sorted(plan)
    versions = dict(checked["versions"])
    from . import service as fservice

    for day in sorted(plan):
        want: list[str] = []
        for source in ("prep", "auction"):
            names = plan[day].get(source) or []
            existing = _existing_names_for(
                day, names, versions, source=source, db_path=db_path)
            for name in names:
                if name in existing:
                    if f"{name}@{day}" not in result["skipped"]:
                        result["skipped"].append(f"{name}@{day}")
                elif name not in want:
                    want.append(name)
        if not want:
            continue
        try:
            build = fservice.build(
                date=day, only=sorted(want), specs=specs, db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            result["reason"] = f"build_error:{day}:{type(exc).__name__}: {exc}"
            return result
        report = (build.get("reports") or [{}])[0]
        statuses = {name: (entry or {}).get("status")
                    for name, entry in (report.get("factors") or {}).items()}
        if not build.get("ok"):
            result["reason"] = f"build_failed:{day}"
            result["built"].append({"date": day, "names": sorted(want),
                                    "statuses": statuses, "ok": False})
            return result
        result["built"].append({"date": day, "names": sorted(want),
                                "statuses": statuses, "ok": True})
    after = check_evidence_versions(ref, specs=specs)
    result["mismatches"] = list(after["mismatches"])
    if not after["ok"]:
        result["reason"] = after["reason"]
        return result
    for day in sorted(plan):
        names = sorted(set(plan[day].get("prep") or [])
                       | set(plan[day].get("auction") or []))
        if not names:
            continue
        semantic_names = [str(name) for name in names
                          if not str(name).endswith("_written_at_ms")] or list(names)
        present = _existing_names_for(
            day, semantic_names, versions, db_path=db_path)
        if present:
            continue
        source_reasons: dict[str, str] = {}
        unresolved = False
        for source in ("prep", "auction"):
            source_names = plan[day].get(source) or []
            if not source_names:
                continue
            reason = _source_no_valid_reason(
                day, source, db_path=db_path)
            if reason is None:
                source_reasons[source] = "source_available_but_factor_rows_missing"
                unresolved = True
            else:
                source_reasons[source] = reason
        if unresolved:
            result["unbuilt_after"].append(day)
            result.setdefault("unbuilt_reasons", {})[day] = source_reasons
        else:
            result["no_valid_evidence"].append({
                "date": day,
                "names": names,
                "reasons": source_reasons,
            })
    if result["unbuilt_after"]:
        result["ok"] = False
        result["reason"] = "evidence_unbuilt:" + ",".join(
            result["unbuilt_after"])
        return result
    result["ok"] = True
    return result
