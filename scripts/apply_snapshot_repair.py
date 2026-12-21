#!/usr/bin/env python3
"""受控写回：把修复后的历史快照/资产差异从 final 安全应用到目标 assets.db。

三路径必须显式传入且互不相同：``--baseline``（修复前备份）、``--final``
（隔离修复库）、``--target``（待写回库）。默认 dry-run（只读、不隐式建库），
只有显式 ``--apply`` 才在单个 SQLite 事务（``BEGIN IMMEDIATE``）中原子写回。

严格范围（唯一允许的变化；其余任何表/行/删除/越界均 abort 全量不写）：

* ``prep_assets``：``stock_daily`` / ``dragons`` 在 [2026-11-19, 2026-12-18]
  的既有行更新；``auction_opening_prints`` 在 [2026-11-12, 2026-12-18] 的
  新增（或更新）行；
* ``prep_snapshots``：``source='v2'`` 在 [2026-11-19, 2026-12-18] 的既有行更新；
* ``auction_snapshots``：``source='v2'`` 在 [2026-11-19, 2026-12-18] 的既有行更新。

expected delta 完全由 baseline vs final 对比生成；对每个目标键：
- 更新行：目标非 id 列必须等于 baseline（待应用）或 final（已应用/幂等）；
- 新增行：目标不存在（待应用）或等于 final（已应用/幂等）；
- 既不等于 baseline 也不等于 final → drift，abort 全量不写。
既有行更新保留目标 ``id``；新行用自然键/自动 id；提交前逐键读回核对并
``PRAGMA quick_check``。只输出范围/数量与键摘要，不输出 payload 内容。
默认拒绝默认真实业务数据路径（需 ``--allow-real-path``）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

PREP_START, PREP_END = "2026-11-19", "2026-12-18"
OPENING_START, OPENING_END = "2026-11-12", "2026-12-18"
EXISTING_PREP_ASSET_TYPES = ("stock_daily", "dragons")
NEW_PREP_ASSET_TYPES = ("auction_opening_prints",)
REQUIRED_TABLES = ("prep_assets", "prep_snapshots", "auction_snapshots",
                   "auction_assets")


def _default_real_data_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", "")) / "dragon-quant"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "dragon-quant"
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "dragon-quant"


def _open_ro(path: Path) -> sqlite3.Connection:
    """只读打开（避免为 WAL 库隐式创建 -shm sidecar）。

    无未 checkpoint WAL 时用 ``immutable=1``（零 sidecar、只读计划不写目录）；
    存在非空 WAL 时必须走普通 ``mode=ro``（若只读目录不可建 shm 则报错，提示先
    checkpoint / 在可写副本上运行）。
    """

    wal = Path(str(path) + "-wal")
    has_wal = wal.exists() and wal.stat().st_size > 0
    uri = path.resolve().as_uri() + ("?mode=ro" if has_wal else "?mode=ro&immutable=1")
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _open_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    return [row[0] for row in rows]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [row[1] for row in rows]


def _schema(conn: sqlite3.Connection) -> dict[str, list[str]]:
    return {table: _columns(conn, table) for table in _tables(conn)}


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _allowed_where(table: str) -> tuple[str, tuple]:
    """返回「不在允许范围内的行」的 WHERE 条件（用于 baseline/final 全表对比）。"""

    if table == "prep_assets":
        return (
            "NOT ((asset_type IN ('stock_daily','dragons') "
            "AND trade_date BETWEEN ? AND ?) "
            "OR (asset_type = 'auction_opening_prints' "
            "AND trade_date BETWEEN ? AND ?))",
            (PREP_START, PREP_END, OPENING_START, OPENING_END),
        )
    if table == "prep_snapshots":
        return ("NOT (source = 'v2' AND trade_date BETWEEN ? AND ?)",
                (PREP_START, PREP_END))
    if table == "auction_snapshots":
        return ("NOT (source = 'v2' AND trade_date BETWEEN ? AND ?)",
                (PREP_START, PREP_END))
    return ("1 = 1", ())


def _table_digest(conn: sqlite3.Connection, table: str,
                  where: str, params: tuple) -> str:
    """按 rowid 顺序对行内容做流式 sha256（不依赖大内存）。"""

    columns = _columns(conn, table)
    if not columns:
        return "missing"
    try:
        cursor = conn.execute(
            f"SELECT * FROM {_quote_ident(table)} WHERE {where} ORDER BY rowid",
            params)
    except sqlite3.OperationalError:
        column_list = ",".join(_quote_ident(col) for col in columns)
        cursor = conn.execute(
            f"SELECT {column_list} FROM {_quote_ident(table)} WHERE {where} "
            f"ORDER BY {column_list}", params)
    digest = hashlib.sha256()
    row_count = 0
    while True:
        rows = cursor.fetchmany(2000)
        if not rows:
            break
        row_count += len(rows)
        for row in rows:
            digest.update(repr(tuple(row)).encode("utf-8"))
            digest.update(b"\n")
    return f"{row_count}:{digest.hexdigest()}"


def _scope_keys(conn: sqlite3.Connection) -> dict[str, dict[tuple, dict]]:
    """读取允许范围内 baseline/final 行（自然键 → 非 id 列值）。"""

    result: dict[str, dict[tuple, dict]] = {}
    rows = conn.execute(
        "SELECT id, trade_date, asset_type, payload_json, created_at "
        "FROM prep_assets WHERE "
        "(asset_type IN ('stock_daily','dragons') AND trade_date BETWEEN ? AND ?) "
        "OR (asset_type = 'auction_opening_prints' AND trade_date BETWEEN ? AND ?)",
        (PREP_START, PREP_END, OPENING_START, OPENING_END)).fetchall()
    mapping: dict[tuple, dict] = {}
    for row in rows:
        values = dict(row)
        key = (values.get("trade_date"), values.get("asset_type"))
        values.pop("id", None)
        mapping[key] = values
    result["prep_assets"] = mapping

    rows = conn.execute(
        "SELECT id, trade_date, source, result_json, created_at "
        "FROM prep_snapshots WHERE source='v2' AND trade_date BETWEEN ? AND ?",
        (PREP_START, PREP_END)).fetchall()
    mapping = {}
    for row in rows:
        values = dict(row)
        key = (values.get("trade_date"), values.get("source"))
        values.pop("id", None)
        mapping[key] = values
    result["prep_snapshots"] = mapping

    rows = conn.execute(
        "SELECT id, trade_date, code, source, analysis_json, created_at "
        "FROM auction_snapshots WHERE source='v2' AND trade_date BETWEEN ? AND ?",
        (PREP_START, PREP_END)).fetchall()
    mapping = {}
    for row in rows:
        values = dict(row)
        key = (values.get("trade_date"), values.get("code"), values.get("source"))
        values.pop("id", None)
        mapping[key] = values
    result["auction_snapshots"] = mapping
    return result


def _natural_key_columns(table: str) -> tuple[str, ...]:
    return {
        "prep_assets": ("trade_date", "asset_type"),
        "prep_snapshots": ("trade_date", "source"),
        "auction_snapshots": ("trade_date", "code", "source"),
    }[table]


def _new_rows_allowed(table: str, key: tuple) -> bool:
    if table == "prep_assets":
        trade_date, asset_type = key
        return (asset_type in NEW_PREP_ASSET_TYPES
                and OPENING_START <= trade_date <= OPENING_END)
    return False


def _key_label(table: str, key: tuple) -> str:
    cols = _natural_key_columns(table)
    return f"{table}({','.join(f'{c}={v}' for c, v in zip(cols, key))})"


def _build_delta(baseline: dict[str, dict[tuple, dict]],
                 final: dict[str, dict[tuple, dict]]) -> tuple[list[dict], list[str]]:
    delta: list[dict] = []
    out_of_scope: list[str] = []
    for table in ("prep_assets", "prep_snapshots", "auction_snapshots"):
        base_rows = baseline[table]
        final_rows = final[table]
        for key in sorted(set(base_rows) | set(final_rows), key=str):
            in_base = key in base_rows
            in_final = key in final_rows
            label = _key_label(table, key)
            if in_base and not in_final:
                out_of_scope.append(f"deletion_not_allowed:{label}")
                continue
            if not in_base and in_final:
                if not _new_rows_allowed(table, key):
                    out_of_scope.append(f"new_row_not_allowed:{label}")
                    continue
                delta.append({"table": table, "key": list(key), "op": "insert",
                              "final": final_rows[key]})
                continue
            if base_rows[key] == final_rows[key]:
                continue
            if table == "prep_assets":
                _, asset_type = key
                if asset_type not in (EXISTING_PREP_ASSET_TYPES
                                      + NEW_PREP_ASSET_TYPES):
                    out_of_scope.append(f"asset_type_not_allowed:{label}")
                    continue
            delta.append({"table": table, "key": list(key), "op": "update",
                          "baseline": base_rows[key], "final": final_rows[key]})
    return delta, out_of_scope


def _check_out_of_scope_rows(base: sqlite3.Connection,
                             final: sqlite3.Connection,
                             base_tables: list[str],
                             final_tables: list[str]) -> list[str]:
    problems: list[str] = []
    if base_tables != final_tables:
        problems.append(f"table_set_diff: baseline={base_tables} final={final_tables}")
        return problems
    for table in base_tables:
        where, params = _allowed_where(table)
        left = _table_digest(base, table, where, params)
        right = _table_digest(final, table, where, params)
        if left != right:
            problems.append(f"row_diff_outside_scope:{table}")
    return problems


def _fetch_target_row(conn: sqlite3.Connection, table: str,
                      columns: list[str], key: tuple) -> dict | None:
    key_cols = _natural_key_columns(table)
    where = " AND ".join(f"{_quote_ident(col)} = ?" for col in key_cols)
    col_list = ",".join(_quote_ident(col) for col in columns)
    row = conn.execute(
        f"SELECT {col_list} FROM {_quote_ident(table)} WHERE {where}",
        key).fetchone()
    if row is None:
        return None
    return {col: row[i] for i, col in enumerate(columns)}


def _row_matches(row: dict | None, expected: dict, columns: list[str]) -> bool:
    if row is None:
        return False
    for col in columns:
        if col == "id":
            continue
        if row.get(col) != expected.get(col):
            return False
    return True


def _check_target(base_conn: sqlite3.Connection, final_conn: sqlite3.Connection,
                  target_conn: sqlite3.Connection,
                  delta: list[dict]) -> tuple[list[dict], list[dict]]:
    """返回 (pending_ops, drift)；drift 非空必须 abort。"""

    pending: list[dict] = []
    drift: list[dict] = []
    final_tables = {t: _columns(final_conn, t) for t in _tables(final_conn)}
    for item in delta:
        table = item["table"]
        key = tuple(item["key"])
        columns = final_tables[table]
        target_row = _fetch_target_row(target_conn, table, columns, key)
        label = _key_label(table, key)
        if item["op"] == "update":
            if target_row is None:
                drift.append({"key": label, "reason": "target_row_missing"})
                continue
            if _row_matches(target_row, item["final"], columns):
                continue  # 已应用（幂等）
            if _row_matches(target_row, item["baseline"], columns):
                pending.append(item)
                continue
            drift.append({"key": label, "reason": "target_neither_baseline_nor_final"})
        else:  # insert
            if target_row is None:
                pending.append(item)
                continue
            if _row_matches(target_row, item["final"], columns):
                continue  # 已应用（幂等）
            drift.append({"key": label, "reason": "target_key_exists_with_other_value"})
    return pending, drift


def _apply_delta(conn: sqlite3.Connection, pending: list[dict],
                 final_columns: dict[str, list[str]]) -> int:
    applied = 0
    for item in pending:
        table = item["table"]
        key = tuple(item["key"])
        columns = final_columns[table]
        key_cols = _natural_key_columns(table)
        final_values = item["final"]
        if item["op"] == "update":
            set_cols = [col for col in columns
                        if col != "id" and col not in key_cols]
            assignments = ", ".join(
                f"{_quote_ident(col)} = ?" for col in set_cols)
            where = " AND ".join(
                f"{_quote_ident(col)} = ?" for col in key_cols)
            params = [final_values.get(col) for col in set_cols] + list(key)
            conn.execute(
                f"UPDATE {_quote_ident(table)} SET {assignments} WHERE {where}",
                params)
        else:
            insert_cols = [col for col in columns if col != "id"]
            col_list = ",".join(_quote_ident(col) for col in insert_cols)
            placeholders = ",".join("?" for _ in insert_cols)
            params = [final_values.get(col) for col in insert_cols]
            conn.execute(
                f"INSERT INTO {_quote_ident(table)} ({col_list}) "
                f"VALUES ({placeholders})", params)
        applied += 1
    return applied


def _verify_readback(conn: sqlite3.Connection, pending: list[dict],
                     final_columns: dict[str, list[str]]) -> list[str]:
    errors: list[str] = []
    for item in pending:
        table = item["table"]
        key = tuple(item["key"])
        columns = final_columns[table]
        row = _fetch_target_row(conn, table, columns, key)
        if not _row_matches(row, item["final"], columns):
            errors.append(f"readback_mismatch:{_key_label(table, key)}")
    return errors


def _validate_path(value: str, label: str, allow_real: bool) -> tuple[Path | None, str | None]:
    if not value:
        return None, f"{label} 路径不能为空"
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    if not path.exists() or not path.is_file():
        return None, f"{label} 不是已存在的文件: {path}"
    real_default = (_default_real_data_dir() / "assets.db").resolve()
    if (path.resolve() == real_default
            or real_default.parent in path.resolve().parents) and not allow_real:
        return None, (f"{label} 指向默认真实业务数据目录（默认拒绝，"
                      "请用隔离副本或显式 --allow-real-path）")
    try:
        conn = _open_ro(path)
        try:
            tables = set(_tables(conn))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, f"{label} 不是可读 SQLite 库: {exc}"
    missing = [table for table in REQUIRED_TABLES if table not in tables]
    if missing:
        return None, f"{label} 类型不正确（缺表 {missing}）: {path}"
    return path.resolve(), None


def run(argv=None) -> tuple[int, dict]:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, help="修复前基线 assets.db")
    parser.add_argument("--final", required=True, help="隔离修复库 assets.db")
    parser.add_argument("--target", required=True, help="待写回目标 assets.db")
    parser.add_argument("--apply", action="store_true", default=False)
    parser.add_argument("--allow-real-path", action="store_true", default=False)
    parser.add_argument("--report-file", default=None)
    args = parser.parse_args(argv)

    report: dict[str, Any] = {
        "dry_run": not args.apply,
        "status": "error",
        "errors": [],
        "scope": {},
        "pending_ops": 0,
        "already_applied": False,
        "out_of_scope_changes": [],
        "target_drift": [],
        "_report_file": args.report_file,
    }
    paths: dict[str, Path] = {}
    for label in ("baseline", "final", "target"):
        resolved, error = _validate_path(
            getattr(args, label), label, args.allow_real_path)
        if error:
            report["errors"].append(error)
            return 2, report
        paths[label] = resolved
    for left in ("baseline", "final", "target"):
        for right in ("baseline", "final", "target"):
            if left >= right:
                continue
            if paths[left] == paths[right]:
                report["errors"].append(
                    f"路径必须互不相同: {left}={paths[left]}")
                return 2, report
    inodes = {}
    for label, path in paths.items():
        stat = path.stat()
        inodes[label] = (stat.st_dev, stat.st_ino)
    if len(set(inodes.values())) != 3:
        report["errors"].append("路径不能指向同一文件（硬链接/别名）")
        return 2, report
    report["paths"] = {label: str(path) for label, path in paths.items()}

    base_conn = _open_ro(paths["baseline"])
    final_conn = _open_ro(paths["final"])
    target_ro = _open_ro(paths["target"]) if not args.apply else None
    target_conn = target_ro if target_ro is not None else _open_rw(paths["target"])
    try:
        base_schema = _schema(base_conn)
        final_schema = _schema(final_conn)
        target_schema = _schema(target_conn)
        if base_schema != final_schema:
            report["out_of_scope_changes"].append("schema_diff_baseline_final")
        for table in (*REQUIRED_TABLES,):
            if base_schema.get(table) != target_schema.get(table):
                report["out_of_scope_changes"].append(
                    f"target_schema_diff:{table}")
        report["out_of_scope_changes"].extend(
            _check_out_of_scope_rows(
                base_conn, final_conn, list(base_schema), list(final_schema)))

        delta, delta_problems = _build_delta(
            _scope_keys(base_conn), _scope_keys(final_conn))
        report["out_of_scope_changes"].extend(delta_problems)
        counts: dict[str, dict[str, int]] = {}
        for item in delta:
            table = item["table"]
            category = table
            if table == "prep_assets":
                category = f"prep_assets:{item['key'][1]}"
            bucket = counts.setdefault(category, {"update": 0, "insert": 0})
            bucket[item["op"]] += 1
        report["scope"] = {
            "counts": dict(sorted(counts.items())),
            "updates": sum(1 for item in delta if item["op"] == "update"),
            "inserts": sum(1 for item in delta if item["op"] == "insert"),
            "total": len(delta),
        }
        if report["out_of_scope_changes"]:
            report["errors"].append("out_of_scope_changes_present")
            return 1, report

        pending, drift = _check_target(
            base_conn, final_conn, target_conn, delta)
        report["target_drift"] = drift
        report["pending_ops"] = len(pending)
        report["already_applied"] = not pending and not drift
        if drift:
            report["errors"].append("target_drift_abort")
            return 1, report
        if not args.apply:
            report["status"] = "noop" if not pending else "planned"
            return 0, report
        if not pending:
            report["status"] = "noop"
            return 0, report

        final_columns = {t: _columns(final_conn, t) for t in final_schema}
        target_conn.row_factory = sqlite3.Row
        target_conn.execute("BEGIN IMMEDIATE")
        try:
            # 事务内重新核对目标（防并发写漂移）。
            pending_locked, drift_locked = _check_target(
                base_conn, final_conn, target_conn, delta)
            if drift_locked:
                report["target_drift"] = drift_locked
                report["errors"].append("target_drift_abort_in_tx")
                target_conn.execute("ROLLBACK")
                return 1, report
            applied = _apply_delta(target_conn, pending_locked, final_columns)
            readback = _verify_readback(
                target_conn, pending_locked, final_columns)
            if readback:
                report["errors"].extend(readback)
                target_conn.execute("ROLLBACK")
                return 1, report
            check = target_conn.execute("PRAGMA quick_check").fetchone()
            if not check or check[0] != "ok":
                report["errors"].append(f"quick_check_failed:{check[0] if check else None}")
                target_conn.execute("ROLLBACK")
                return 1, report
            target_conn.execute("COMMIT")
            report["applied_ops"] = applied
            report["status"] = "applied"
            return 0, report
        except Exception as exc:
            try:
                target_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            report["errors"].append(f"apply_failed:{type(exc).__name__}: {exc}")
            return 1, report
    finally:
        for conn in (base_conn, final_conn, target_conn):
            try:
                conn.close()
            except Exception:
                pass


def main(argv=None) -> int:
    code, report = run(argv)
    report_file = report.pop("_report_file", None)
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if report_file:
        try:
            Path(report_file).write_text(text, encoding="utf-8")
        except OSError:
            pass
    print(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
