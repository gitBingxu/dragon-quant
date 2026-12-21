#!/usr/bin/env python3
"""历史真实 09:25 opening print 证据修复工具（默认 dry-run，禁止真实数据路径）。

只写隔离的 ``DQ_DATA_DIR`` 下 ``assets.db`` 的独立资产
``prep_assets(trade_date, 'auction_opening_prints')``；不触碰 ``auction_assets``、
不伪造虚拟盘口、不改快照/其他资产/其他日期范围。默认 dry-run，只有显式
``--apply`` 才写库；默认拒绝真实业务数据目录（需显式 ``--allow-real-path``）。

证据导入支持：
* 标准 JSON 文档（数组 / ``{records:[...]}`` / ``{rows_by_code:{...}}`` / 按日期映射）；
* 直接传 JSONL（逐行对象，例如已采 ``opening_raw.jsonl``）。

导入校验：``date`` / ``code`` / ``status`` / 09:25 成交时间 / 价格手数金额 /
真实 ``retrieved_at``（拒绝缺失或日期午夜占位）；缺失/冲突记录只进诊断，不写
伪记录；不覆盖已有效存量（冲突保留已确认值并报告）。pair 范围 = 目标日已存
auction 快照/资产 code ×（目标日 + 严格前 T-5..T-1 交易日）；日历取本地多证据
并集 ∪ 显式 ``--calendar-dates`` ∪ 目标日（不自动把任意未验证文件日期当可信
日历）。可用 ``--expected-pairs/--expected-valid/--expected-missing`` 做严格核对。

典型命令（main 在隔离副本执行）::

    DQ_DATA_DIR=/tmp/dq-repair-copy python scripts/repair_opening_prints.py \
        --dates 2026-11-19,2026-11-20 \
        --import-evidence /private/tmp/dq-snapshot-repair-20261219/opening_raw.jsonl \
        --expected-pairs 5072 --expected-valid 5066 --expected-missing 6 --apply

pair 来源：目标日已存 auction 快照/资产 code ×（目标日 + 严格前 T-5..T-1
交易日）。已有效的存量记录永远保留（失败/冲突不覆盖）；失败记录可下次重试。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path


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


def _date_list(args) -> list[str]:
    if args.dates:
        days = sorted({_parse_date(item) for item in args.dates.split(",") if item.strip()})
        if not days:
            raise ValueError("--dates 为空")
        return days
    if args.start and args.end:
        start, end = _parse_date(args.start), _parse_date(args.end)
        if end < start:
            raise ValueError("--end 早于 --start")
        return [f"{start}..{end}"]
    raise ValueError("必须显式指定 --dates 或 --start/--end（禁止隐式全量）")


def _expand_range(days: list[str], calendar: list[str]) -> list[str]:
    """支持 ``start..end`` 简写：展开为区间内本地证据交易日 + 起止日。"""

    expanded: set[str] = set()
    for item in days:
        if ".." not in item:
            expanded.add(item)
            continue
        start, end = item.split("..", 1)
        expanded.add(start)
        expanded.add(end)
        expanded.update(day for day in calendar if start <= day <= end)
    return sorted(expanded)


def _load_evidence_file(path: str):
    """读取 JSON 文档或 JSONL（逐行对象）；解析失败抛 ValueError。"""

    text = Path(path).read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        records = []
        for index, line in enumerate(stripped.splitlines(), start=1):
            chunk = line.strip()
            if not chunk:
                continue
            try:
                records.append(json.loads(chunk))
            except json.JSONDecodeError as exc:
                raise ValueError(f"JSONL 第 {index} 行解析失败: {exc}") from exc
        return records


def _normalize_imported(raw, default_source: str = "imported_evidence"):
    """把多种导入结构归一为 ``[{trade_date, code, ...record}]``。

    不补造 ``retrieved_at``（缺失/伪造时间由校验显式拒绝）。
    """

    records: list[dict] = []

    def _add(rec, day=None, code=None):
        if not isinstance(rec, dict):
            return
        item = dict(rec)
        if day is not None and not item.get("trade_date"):
            item["trade_date"] = day
        if code is not None and not item.get("code"):
            item["code"] = code
        if "lots" not in item and "vol" in item:
            item["lots"] = item.get("vol")
        item.setdefault("source", default_source)
        records.append(item)

    if isinstance(raw, list):
        for rec in raw:
            _add(rec)
        return records
    if not isinstance(raw, dict):
        return records
    if isinstance(raw.get("records"), list) or isinstance(raw.get("rows"), list):
        for rec in raw.get("records") or raw.get("rows") or []:
            _add(rec)
        return records
    if isinstance(raw.get("rows_by_code"), dict):
        day = raw.get("trade_date")
        for code, rec in raw["rows_by_code"].items():
            if isinstance(rec, dict):
                _add(rec, day=day, code=code)
        return records
    # {trade_date: {code: record}} 或 {trade_date: [record, ...]}
    for day, value in raw.items():
        parsed_day = None
        try:
            parsed_day = _parse_date(str(day))
        except ValueError:
            parsed_day = None
        if parsed_day is None:
            continue
        if isinstance(value, dict):
            rows = value.get("rows_by_code") if isinstance(
                value.get("rows_by_code"), dict) else value
            for code, rec in rows.items():
                if isinstance(rec, dict):
                    _add(rec, day=parsed_day, code=code)
        elif isinstance(value, list):
            for rec in value:
                _add(rec, day=parsed_day)
    return records


def _explicit_calendar(args) -> list[str]:
    if not getattr(args, "calendar_dates", None):
        return []
    return sorted({_parse_date(item) for item in args.calendar_dates.split(",")
                   if item.strip()})


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None,
                        help="隔离数据目录（写入 DQ_DATA_DIR）；缺省读 DQ_DATA_DIR")
    parser.add_argument("--dates", default=None, help="显式目标日期列表，逗号分隔")
    parser.add_argument("--start", default=None)
    parser.add_argument("--end", default=None)
    parser.add_argument("--codes", default=None, help="可选 code 过滤，逗号分隔")
    parser.add_argument("--calendar-dates", default=None,
                        help="显式已证交易日历（逗号分隔）；与本地证据/目标日并集")
    parser.add_argument("--import-evidence", default=None,
                        help="结构化 opening-print 证据 JSON/JSONL 文件")
    parser.add_argument("--expected-pairs", type=int, default=None,
                        help="严格核对 pair_total（不等则非零退出且不写库）")
    parser.add_argument("--expected-valid", type=int, default=None,
                        help="严格核对有效证据条数")
    parser.add_argument("--expected-missing", type=int, default=None,
                        help="严格核对缺失诊断条数")
    parser.add_argument("--fetch", action="store_true",
                        help="缺失 pair 用 TDX MacClient.get_transactions 取（需 --apply）")
    parser.add_argument("--apply", action="store_true", default=False,
                        help="实际写入（缺省 dry-run，不写库）")
    parser.add_argument("--allow-real-path", action="store_true", default=False,
                        help="显式允许默认真实数据目录（默认拒绝）")
    parser.add_argument("--max-pairs", type=int, default=0,
                        help="--fetch 最多请求 pair 数（0=不限）")
    parser.add_argument("--report-file", default=None)
    parser.add_argument("--state-file", default=None,
                        help="断点/失败状态 JSON（按日期 checkpoint）")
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
    from dragon_quant.infra.assets import opening_prints as op
    from dragon_quant.review_account import opening_evidence as oe

    # 显式绑定隔离库路径（即使用户/测试进程已提前 import db 且全局常量仍是默认路径）。
    assets_db.ASSETS_DB_PATH = str(resolved / "assets.db")

    try:
        requested_days = _date_list(args)
        explicit_calendar = _explicit_calendar(args)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    calendar_days = set(oe.local_trade_dates())
    calendar_days.update(explicit_calendar)
    calendar_days.update(d for d in requested_days if ".." not in d)
    target_dates = _expand_range(requested_days, sorted(calendar_days))
    if not target_dates:
        print("ERROR: 目标日期为空", file=sys.stderr)
        return 2

    codes_filter = None
    if args.codes:
        codes_filter = {c.strip().zfill(6) for c in args.codes.split(",") if c.strip()}

    # 构造去重 (date, code) pair：目标日已存 auction 行 + 严格前 T-5..T-1。
    pairs: dict[str, set[str]] = {}
    prior_incomplete: dict[str, int] = {}
    for day in target_dates:
        try:
            rows = assets_db.list_auction_snapshots(day, source="v2", readonly=True)
        except Exception:
            rows = []
        codes = {str(row.get("code") or "").zfill(6)
                 for row in rows if isinstance(row, dict) and row.get("code")}
        if not codes:
            try:
                codes = {str(code).zfill(6)
                         for code in assets_db.list_auction_asset_codes_readonly(day)
                         if code}
            except Exception:
                codes = set()
        if codes_filter is not None:
            codes &= codes_filter
        prior5 = oe.strict_prior_trade_dates(day, sorted(calendar_days), 5)
        if len(prior5) < 5:
            prior_incomplete[day] = len(prior5)
        for code in codes:
            pairs.setdefault(day, set()).add(code)
            for pday in prior5:
                pairs.setdefault(pday, set()).add(code)
    pair_total = sum(len(v) for v in pairs.values())

    stored = assets_db.list_auction_opening_prints(sorted(pairs), codes=None)
    valid_pairs = {
        (day, code)
        for day, rows in stored.items()
        for code, rec in rows.items()
        if isinstance(rec, dict) and rec.get("status") == "ok"
    }
    missing_pairs = sorted(
        (day, code) for day, codes in pairs.items() for code in codes
        if (day, code) not in valid_pairs)

    report: dict = {
        "dry_run": not args.apply,
        "data_dir": str(resolved),
        "target_dates": target_dates,
        "calendar_dates_count": len(calendar_days),
        "calendar_prior_incomplete_dates": prior_incomplete,
        "pair_total": pair_total,
        "already_valid": len(valid_pairs),
        "missing_pairs_before": len(missing_pairs),
        "imported": {"valid": 0, "invalid": [], "missing": [], "conflicts": [],
                     "errors": [], "dates": [], "status_counts": {}},
        "fetch": {"requested": 0, "ok": 0, "failed": 0, "skipped": 0},
        "written_dates": [],
        "failures": [],
    }

    # 1) 导入结构化证据（先校验；缺失/冲突/无效进诊断，不写伪记录）。
    imported_by_date: dict[str, dict[str, dict]] = {}
    scope_outside: list[dict] = []
    existing_conflicts: list[dict] = []
    if args.import_evidence:
        try:
            raw = _load_evidence_file(args.import_evidence)
        except Exception as exc:
            print(f"ERROR: 读取证据失败: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        allowed_days = {day for day in pairs}
        for item in _normalize_imported(raw):
            day = op._norm_date(item.get("trade_date"))
            code_text = str(item.get("code") or "").strip()
            code = code_text.zfill(6) if code_text else None
            if not day or not code:
                report["imported"]["invalid"].append(
                    {"code": code, "trade_date": day,
                     "reason": "missing_date_or_code"})
                continue
            if day not in allowed_days or code not in pairs.get(day, set()):
                scope_outside.append(
                    {"code": code, "trade_date": day,
                     "reason": "outside_target_pairs_scope"})
                continue
            status = str(item.get("status") or "ok")
            report["imported"]["status_counts"][status] = (
                report["imported"]["status_counts"].get(status, 0) + 1)
            if not op.is_valid_retrieved_at(item.get("retrieved_at")):
                report["imported"]["invalid"].append(
                    {"code": code, "trade_date": day,
                     "reason": "retrieved_at_invalid"})
                continue
            if status == "missing":
                report["imported"]["missing"].append(
                    {"code": code, "trade_date": day,
                     "reason": item.get("error") or item.get("reason")
                     or "opening_trade_missing"})
                continue
            if status == "conflict":
                report["imported"]["conflicts"].append(
                    {"code": code, "trade_date": day,
                     "reason": item.get("reason") or "multiple_opening_prints"})
                continue
            if status != "ok":
                report["imported"]["errors"].append(
                    {"code": code, "trade_date": day, "status": status,
                     "reason": item.get("reason") or item.get("error")})
                continue
            normalized, error = op.validate_record(item, trade_date=day, code=code)
            if normalized is None:
                report["imported"]["invalid"].append(
                    {"code": code, "trade_date": day, "reason": error})
                continue
            existing_record = (stored.get(day) or {}).get(code)
            conflict = op.records_conflict(existing_record, normalized)
            if conflict is not None:
                existing_conflicts.append(conflict)
                continue
            imported_by_date.setdefault(day, {})[code] = normalized
            report["imported"]["valid"] += 1
        report["imported"]["dates"] = sorted(imported_by_date)
    report["scope"] = {
        "pair_total": pair_total,
        "evidence_items": (report["imported"]["valid"]
                           + len(report["imported"]["invalid"])
                           + len(report["imported"]["missing"])
                           + len(report["imported"]["conflicts"])
                           + len(report["imported"]["errors"])
                           + len(scope_outside)
                           + len(existing_conflicts)),
        "outside_pairs_scope": scope_outside[:50],
        "outside_pairs_scope_count": len(scope_outside),
        "conflicts_with_existing": existing_conflicts[:50],
        "conflicts_with_existing_count": len(existing_conflicts),
    }
    if existing_conflicts:
        report["imported"]["conflicts"].extend(existing_conflicts[:50])

    expectation_mismatch: dict = {}
    if args.expected_pairs is not None and pair_total != args.expected_pairs:
        expectation_mismatch["pair_total"] = {
            "expected": args.expected_pairs, "actual": pair_total}
    if args.expected_valid is not None \
            and report["imported"]["valid"] != args.expected_valid:
        expectation_mismatch["valid"] = {
            "expected": args.expected_valid,
            "actual": report["imported"]["valid"]}
    if args.expected_missing is not None \
            and len(report["imported"]["missing"]) != args.expected_missing:
        expectation_mismatch["missing"] = {
            "expected": args.expected_missing,
            "actual": len(report["imported"]["missing"])}
    if expectation_mismatch:
        report["expectation_mismatch"] = expectation_mismatch

    if not args.apply or expectation_mismatch:
        report["would_import_records"] = sum(
            len(v) for v in imported_by_date.values())
        report["would_fetch_pairs"] = (
            len(missing_pairs) if args.fetch else 0)
        text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
        if args.report_file:
            Path(args.report_file).write_text(text, encoding="utf-8")
        print(text)
        return 3 if expectation_mismatch else 0

    # 2) 写入导入记录（按日期原子 merge，checkpoint）。
    if imported_by_date:
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        for day in sorted(imported_by_date):
            payload = oe.store_opening_prints(
                day, imported_by_date[day], as_of=stamp,
                diagnostics={"source": "import_evidence"})
            stored[day] = payload.get("rows_by_code") or {}
            report["written_dates"].append({"date": day, "scope": "import",
                                            "codes": len(imported_by_date[day])})
            _checkpoint(args.state_file, report)
        valid_pairs = {
            (day, code)
            for day, rows in stored.items()
            for code, rec in rows.items()
            if isinstance(rec, dict) and rec.get("status") == "ok"
        }
        missing_pairs = sorted(
            (day, code) for day, codes in pairs.items() for code in codes
            if (day, code) not in valid_pairs)

    # 3) 可选 TDX 分批取证（有界、按日期 checkpoint、失败可重试）。
    if args.fetch and missing_pairs:
        from dragon_quant.infra.provider.tdx import TdxProvider

        tdx = TdxProvider()
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        by_date: dict[str, list[str]] = {}
        for day, code in missing_pairs:
            by_date.setdefault(day, []).append(code)
        total_missing = sum(len(v) for v in by_date.values())
        selected: list[tuple[str, str]] = []
        for day in sorted(by_date):
            for code in by_date[day]:
                if args.max_pairs and len(selected) >= args.max_pairs:
                    break
                selected.append((day, code))
        report["fetch"]["skipped"] = max(total_missing - len(selected), 0)
        selected_by_date: dict[str, list[str]] = {}
        for day, code in selected:
            selected_by_date.setdefault(day, []).append(code)
        for day in sorted(selected_by_date):
            day_records: dict[str, dict] = {}
            for code in selected_by_date[day]:
                report["fetch"]["requested"] += 1
                try:
                    record = tdx.get_opening_print(code, day, retrieved_at=stamp)
                except Exception as exc:
                    record = {
                        "schema_version": 1, "trade_date": day, "code": code,
                        "time": None, "price": None, "lots": None, "amount": None,
                        "source": op.SOURCE_TDX_TRANSACTIONS,
                        "retrieved_at": stamp, "status": "error",
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                day_records[code] = record
                if record.get("status") == "ok":
                    report["fetch"]["ok"] += 1
                else:
                    report["fetch"]["failed"] += 1
                    report["failures"].append({
                        "trade_date": day, "code": code,
                        "status": record.get("status"),
                        "reason": record.get("reason")})
            if day_records:
                oe.store_opening_prints(day, day_records, as_of=stamp,
                                        diagnostics={"source": "tdx_fetch"})
                report["written_dates"].append({
                    "date": day, "scope": "fetch",
                    "ok": sum(1 for r in day_records.values()
                              if r.get("status") == "ok"),
                    "failed": sum(1 for r in day_records.values()
                                  if r.get("status") != "ok")})
                _checkpoint(args.state_file, report)

    # 4) 修复后覆盖统计（只统计目标 pair 范围）。
    final = assets_db.list_auction_opening_prints(sorted(pairs), codes=None)
    status_counts: dict[str, int] = {}
    ok_pairs = 0
    for day, codes in pairs.items():
        for code in codes:
            rec = (final.get(day) or {}).get(code)
            status = str(rec.get("status")) if isinstance(rec, dict) else "absent"
            status_counts[status] = status_counts.get(status, 0) + 1
            if status == "ok":
                ok_pairs += 1
    report["after"] = {
        "ok_pairs": ok_pairs,
        "total_pairs": pair_total,
        "status_counts": dict(sorted(status_counts.items())),
    }
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.report_file:
        Path(args.report_file).write_text(text, encoding="utf-8")
    print(text)
    return 0


def _checkpoint(path, report: dict) -> None:
    if not path:
        return
    try:
        Path(path).write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")
    except OSError:
        return


if __name__ == "__main__":
    raise SystemExit(main())
