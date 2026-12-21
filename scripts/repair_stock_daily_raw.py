#!/usr/bin/env python3
"""历史 ``stock_daily`` 不复权（raw）重建工具（默认 dry-run，禁止真实数据路径）。

两种离线/隔离模式：

* ``--import-evidence FILE``：导入已采 JSON/JSONL 证据（每行 code/status/
  source=tdx_unadjusted_daily/price_basis=raw_unadjusted/retrieved_at/rows/
  missing_dates），不联网。对每个目标日期的 ``stock_daily`` 资产：
  - 覆盖 ``existing_rows`` ∪ ``requested_codes`` 全集，保留旧窗口日期与既有
    元数据（不引入未来日）；
  - 同日期用 raw 行替换并标 ``price_basis="none"``；
  - 仅当源明确缺该日且旧行 ``volume == amount == 0`` 时去掉已证实的无成交 bar；
  - 非零缺失/证据缺失/无效：整段保留旧序列并标 ``unknown``，报告错误与未覆盖范围，
    绝不把 raw 与旧 QFQ 混在同一价格基准里。
* 默认（无 ``--import-evidence``）``--apply``：按原逻辑用 TDX
  ``batch_get_daily_klines`` 批量取 raw 日 K；默认 dry-run；默认拒绝默认真实
  业务数据目录（需显式 ``--allow-real-path``）。

命令示例::

    DQ_DATA_DIR=/tmp/dq-repair-copy python scripts/repair_stock_daily_raw.py \\
        --start 2026-11-19 --end 2026-12-18 \\
        --import-evidence /private/tmp/dq-snapshot-repair-20261219/daily_raw.jsonl \\
        --apply --report-file /tmp/stock_daily_raw_repair.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

RAW_SOURCE = "tdx_unadjusted_daily"
RAW_PRICE_BASIS = "raw_unadjusted"


def _default_real_data_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", "")) / "dragon-quant"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "dragon-quant"
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "dragon-quant"


def _parse_date(value: str) -> str:
    text = str(value).strip().replace("/", "-")
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    datetime.strptime(text, "%Y-%m-%d")
    return text


def _load_evidence(path: str) -> list[dict]:
    """读取 JSON 数组/文档或 JSONL（逐行对象）。"""

    text = Path(path).read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []
    try:
        raw = json.loads(stripped)
    except json.JSONDecodeError:
        raw = []
        for line in stripped.splitlines():
            line = line.strip()
            if not line:
                continue
            raw.append(json.loads(line))
    if isinstance(raw, dict):
        if isinstance(raw.get("records"), list):
            return [item for item in raw["records"] if isinstance(item, dict)]
        return [raw]
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _normalized_raw_row(row) -> tuple[dict | None, str | None]:
    """校验并规范化一条 evidence raw 行（价格基准固定 raw / none）。"""

    if not isinstance(row, dict):
        return None, "row_not_object"
    day = row.get("date")
    try:
        day = _parse_date(day) if isinstance(day, str) else None
    except ValueError:
        day = None
    if not day:
        return None, "date_invalid"
    normalized: dict = {"date": day}
    for key in ("open", "high", "low", "close"):
        value = _number(row.get(key))
        if value is None or value <= 0:
            return None, f"{key}_invalid"
        normalized[key] = value
    for key in ("volume", "amount", "turnover"):
        value = _number(row.get(key))
        if value is None or value < 0:
            return None, f"{key}_invalid"
        normalized[key] = value
    normalized["price_basis"] = "none"
    return normalized, None


def _zero_turnover(row: dict) -> bool:
    volume = _number(row.get("volume"))
    amount = _number(row.get("amount"))
    return (volume is not None and volume == 0
            and amount is not None and amount == 0)


def _keep_old_unknown(series: list) -> list[dict]:
    """保留旧序列但显式标 unknown（整段单一价格基准，不冒充 raw）。"""

    kept: list[dict] = []
    for row in series or []:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        item["price_basis"] = "unknown"
        kept.append(item)
    return kept


def _rebuild_from_evidence(
    day: str, existing_rows: dict, requested: list[str],
    evidence_by_code: dict[str, dict],
) -> tuple[dict, dict]:
    all_codes = sorted({str(code) for code in existing_rows}
                       | {str(code) for code in requested})
    new_rows: dict[str, list] = {}
    replaced: list[str] = []
    kept_old: list[str] = []
    removed_zero: list[list[str]] = []
    errors: list[dict] = []
    for code in all_codes:
        old_series = existing_rows.get(code)
        old_series = old_series if isinstance(old_series, list) else []
        evidence = evidence_by_code.get(code)
        if not isinstance(evidence, dict):
            if old_series:
                new_rows[code] = _keep_old_unknown(old_series)
                kept_old.append(code)
            errors.append({"code": code, "reason": "evidence_missing"})
            continue
        if (evidence.get("source") != RAW_SOURCE
                or evidence.get("price_basis") != RAW_PRICE_BASIS):
            if old_series:
                new_rows[code] = _keep_old_unknown(old_series)
                kept_old.append(code)
            errors.append({"code": code, "reason": "evidence_basis_unverified"})
            continue
        status = evidence.get("status")
        if status not in ("ok", "partial"):
            if old_series:
                new_rows[code] = _keep_old_unknown(old_series)
                kept_old.append(code)
            errors.append({"code": code, "reason": f"evidence_status_{status}"})
            continue
        raw_by_date: dict[str, dict] = {}
        invalid_reason = None
        for raw_row in evidence.get("rows") or []:
            normalized, error = _normalized_raw_row(raw_row)
            if error:
                invalid_reason = f"row_{error}"
                break
            if normalized["date"] > day:
                continue  # 不引入未来日
            raw_by_date[normalized["date"]] = normalized
        if invalid_reason:
            if old_series:
                new_rows[code] = _keep_old_unknown(old_series)
                kept_old.append(code)
            errors.append({"code": code, "reason": invalid_reason})
            continue
        missing_dates = {
            str(item) for item in (evidence.get("missing_dates") or [])
            if isinstance(item, str)
        }
        if old_series:
            rebuilt: list[dict] = []
            unsupported = None
            for bar in old_series:
                if not isinstance(bar, dict) or not isinstance(bar.get("date"), str):
                    unsupported = "old_row_invalid"
                    break
                bar_date = bar["date"]
                if bar_date > day:
                    # 旧序列若含未来日，按约定不引入未来日（裁掉）。
                    continue
                if bar_date in raw_by_date:
                    rebuilt.append(dict(raw_by_date[bar_date]))
                elif bar_date in missing_dates and _zero_turnover(bar):
                    removed_zero.append([code, bar_date])
                else:
                    unsupported = (
                        "missing_nonzero_old_bar" if bar_date in missing_dates
                        else "source_date_uncovered")
                    break
            if unsupported or not rebuilt:
                new_rows[code] = _keep_old_unknown(old_series)
                kept_old.append(code)
                errors.append({"code": code, "reason": unsupported or "empty_rebuild"})
            else:
                new_rows[code] = rebuilt
                replaced.append(code)
        else:
            # 仅有 requested_codes 无旧行：按证据 <= 目标日 raw 行建立。
            raw_series = [raw_by_date[d] for d in sorted(raw_by_date)]
            if raw_series:
                new_rows[code] = raw_series
                replaced.append(code)
            else:
                errors.append({"code": code, "reason": "no_raw_rows_before_target"})
    detail = {
        "codes_total": len(all_codes),
        "codes_replaced": len(replaced),
        "codes_kept_old_unknown": len(kept_old),
        "kept_old_unknown_codes": kept_old,
        "removed_zero_bars": removed_zero,
        "errors": errors,
        "uncovered_requested": sorted(
            code for code in requested if code not in new_rows),
    }
    return new_rows, detail


def _entry_from_apply(
    day: str, payload: dict, existing_rows: dict, requested: list[str],
    new_rows: dict, detail: dict, *, mode: str, apply: bool,
    evidence_retrieved_at: str | None = None, error: str | None = None,
) -> dict:
    from dragon_quant.infra.assets.stock_daily import price_basis_summary

    before_counts = {code: len(existing_rows.get(code) or [])
                     for code in existing_rows}
    changed_codes = [
        code for code in sorted(set(existing_rows) | set(new_rows))
        if new_rows.get(code) != existing_rows.get(code)]
    rows_changed = sum(
        1 for code in changed_codes
        if len(new_rows.get(code) or []) != before_counts.get(code, 0)
        or new_rows.get(code) != existing_rows.get(code))
    summary = price_basis_summary(new_rows)
    entry = {
        "date": day,
        "status": "applied" if apply else "dry_run",
        "mode": mode,
        "requested_codes": len(requested),
        "requested_basis_before": price_basis_summary(existing_rows),
        "codes_changed": len(changed_codes),
        "rows_changed": rows_changed,
        "price_basis_after": summary,
        "error": error,
        **detail,
    }
    if evidence_retrieved_at:
        entry["evidence_retrieved_at"] = evidence_retrieved_at
    return entry


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--dates", default=None)
    parser.add_argument("--start", default=None)
    parser.add_argument("--end", default=None)
    parser.add_argument("--codes", default=None)
    parser.add_argument("--import-evidence", default=None,
                        help="已采 raw 日K 证据 JSON/JSONL（离线导入，不联网）")
    parser.add_argument("--apply", action="store_true", default=False)
    parser.add_argument("--allow-real-path", action="store_true", default=False)
    parser.add_argument("--report-file", default=None)
    args = parser.parse_args(argv)

    data_dir = args.data_dir or os.environ.get("DQ_DATA_DIR")
    if not data_dir:
        print("ERROR: 必须显式 --data-dir 或 DQ_DATA_DIR", file=sys.stderr)
        return 2
    resolved = Path(data_dir).expanduser().resolve()
    if resolved == _default_real_data_dir().resolve() and not args.allow_real_path:
        print("ERROR: 拒绝默认真实业务数据目录（请用隔离副本或显式 --allow-real-path）",
              file=sys.stderr)
        return 2
    os.environ["DQ_DATA_DIR"] = str(resolved)

    from dragon_quant.infra.assets import db as assets_db

    # 即使 db 模块在本进程更早被导入且绑定了旧路径，也强制指向显式隔离目录，
    # 避免任何情况下误读/误写默认真实业务库。
    assets_db.ASSETS_DB_PATH = str(resolved / "assets.db")
    from dragon_quant.infra.assets.stock_daily import (
        PLAN_CANDIDATE_MAX_BARS, POOL_MAX_BARS, STOCK_DAILY_DAYS,
        merge_daily_rows, price_basis_summary,
    )

    if args.dates:
        target_dates = sorted({_parse_date(x) for x in args.dates.split(",")
                               if x.strip()})
    elif args.start and args.end:
        start, end = _parse_date(args.start), _parse_date(args.end)
        if end < start:
            print("ERROR: --end 早于 --start", file=sys.stderr)
            return 2
        try:
            available = assets_db.list_prep_asset_dates()
        except Exception:
            available = []
        target_dates = sorted({d for d in available if start <= d <= end}
                              | {start, end})
    else:
        print("ERROR: 必须显式指定 --dates 或 --start/--end", file=sys.stderr)
        return 2

    evidence_by_code: dict[str, dict] = {}
    evidence_retrieved_at: dict[str, str] = {}
    import_mode = bool(args.import_evidence)
    if import_mode:
        try:
            records = _load_evidence(args.import_evidence)
        except Exception as exc:
            print(f"ERROR: 读取证据失败: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        for rec in records:
            code = rec.get("code")
            if not isinstance(code, str) or not code.strip():
                continue
            key = code.strip().zfill(6)
            evidence_by_code[key] = rec
            if isinstance(rec.get("retrieved_at"), str):
                evidence_retrieved_at[key] = rec["retrieved_at"]

    codes_filter = None
    if args.codes:
        codes_filter = {c.strip().zfill(6) for c in args.codes.split(",") if c.strip()}

    report: dict = {
        "dry_run": not args.apply,
        "data_dir": str(resolved),
        "mode": "import_evidence" if import_mode else "tdx_fetch",
        "target_dates": target_dates,
        "dates": [],
        "totals": {"dates_processed": 0, "codes_requested": 0,
                   "codes_changed": 0, "codes_kept_old_unknown": 0,
                   "removed_zero_bars": 0, "series": 0,
                   "bars_before": 0, "bars_after": 0},
        "errors": [],
    }
    tdx = None
    if args.apply and not import_mode:
        from dragon_quant.infra.provider.tdx import TdxProvider

        tdx = TdxProvider()

    for day in target_dates:
        payload = assets_db.get_prep_asset(day, "stock_daily")
        if not isinstance(payload, dict):
            report["dates"].append({"date": day, "status": "missing_asset"})
            continue
        existing_rows = payload.get("rows") if isinstance(
            payload.get("rows"), dict) else {}
        requested = [str(c).zfill(6) for c in (payload.get("requested_codes") or [])
                     if c]
        if not requested:
            requested = sorted(existing_rows)
        if codes_filter is not None:
            requested = [c for c in requested if c in codes_filter]

        if import_mode:
            if codes_filter is not None:
                scoped_rows = {k: v for k, v in existing_rows.items()
                               if k in codes_filter}
            else:
                scoped_rows = existing_rows
            new_rows, detail = _rebuild_from_evidence(
                day, scoped_rows, requested, evidence_by_code)
            if codes_filter is not None:
                new_rows_full = dict(existing_rows)
                new_rows_full.update(new_rows)
                new_rows = new_rows_full
            entry = _entry_from_apply(
                day, payload, existing_rows, requested, new_rows, detail,
                mode="import_evidence", apply=args.apply)
            if args.apply and (new_rows != existing_rows
                               or "raw_repair" not in payload):
                new_payload = dict(payload)
                new_payload["rows"] = new_rows
                new_payload["price_basis"] = price_basis_summary(new_rows)
                new_payload["raw_repair"] = {
                    "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "target_date": day,
                    "source": RAW_SOURCE,
                    "price_basis": RAW_PRICE_BASIS,
                    "requested": requested,
                    "codes_replaced": detail["codes_replaced"],
                    "kept_old_unknown_codes": detail["kept_old_unknown_codes"],
                    "removed_zero_bars": detail["removed_zero_bars"],
                    "uncovered_requested": detail["uncovered_requested"],
                    "errors": detail["errors"],
                }
                if new_payload != payload:
                    assets_db.save_prep_assets(day, {"stock_daily": new_payload})
        else:
            entry = {
                "date": day,
                "status": "dry_run" if not args.apply else "applied",
                "mode": "tdx_fetch",
                "requested_codes": len(requested),
                "requested_basis_before": price_basis_summary(existing_rows),
            }
            if not args.apply:
                entry["would_fetch_codes"] = len(requested)
                report["dates"].append(entry)
                continue
            fetched = {}
            error = None
            if requested:
                try:
                    fetched = tdx.batch_get_daily_klines(
                        requested, days=STOCK_DAILY_DAYS, end_date=day) or {}
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    fetched = {}
            pool_scope = set(str(c) for c in (payload.get("requested_codes") or []))
            limits = {
                code: (POOL_MAX_BARS if code in pool_scope
                       else PLAN_CANDIDATE_MAX_BARS)
                for code in requested
            }
            for code in requested:
                old_len = len(existing_rows.get(code) or [])
                if old_len > limits.get(code, 0):
                    limits[code] = min(old_len, max(POOL_MAX_BARS, 120))
            merged = merge_daily_rows(existing_rows, fetched, day, limits=limits)
            refetched = [code for code in requested if code in fetched
                         and merged.get(code) != existing_rows.get(code)]
            kept_old = [code for code in requested if code not in fetched]
            new_payload = dict(payload)
            new_payload["rows"] = merged
            new_payload["price_basis"] = price_basis_summary(merged)
            new_payload["raw_repair"] = {
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "target_date": day,
                "source": "tdx_fetch",
                "price_basis": "none",
                "requested": requested,
                "refetched": refetched,
                "kept_old_missing": kept_old,
                "error": error,
            }
            if merged != existing_rows:
                assets_db.save_prep_assets(day, {"stock_daily": new_payload})
            entry.update({
                "codes_refetched": len(refetched),
                "codes_kept_old": len(kept_old),
                "price_basis_after": new_payload["price_basis"],
                "error": error,
            })
            report["dates"].append(entry)
            report["totals"]["dates_processed"] += 1
            continue

        report["dates"].append(entry)
        report["totals"]["dates_processed"] += 1
        report["totals"]["codes_requested"] += len(requested)
        report["totals"]["codes_changed"] += entry["codes_changed"]
        report["totals"]["codes_kept_old_unknown"] += entry[
            "codes_kept_old_unknown"]
        report["totals"]["removed_zero_bars"] += len(entry["removed_zero_bars"])
        series = sum(len(v or []) for v in existing_rows.values())
        report["totals"]["series"] += len(existing_rows)
        report["totals"]["bars_before"] += series
        after_series = sum(len(v or []) for v in new_rows.values())
        report["totals"]["bars_after"] += after_series
        for item in entry["errors"]:
            report["errors"].append({"date": day, **item})

    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.report_file:
        Path(args.report_file).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
