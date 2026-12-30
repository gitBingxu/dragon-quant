"""只读影子查询（``sim-trade logs --shadow``）：独立库、脱敏、绝不创建/写文件。

* 缺库/缺表 → ``data_available=false``（不创建目录/DB/sidecar）；
* 只读打开走 ``infra.storage.readonly.open_readonly``；
* 虚拟四账户与实际 A 券商通道严格分区，字段白名单/限长/脱敏；
* 输出禁 NaN/Inf，人类输出中文分节。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Optional

from dragon_quant.sim_trade.astra_shadow import SHADOW_ACCOUNTS
from dragon_quant.sim_trade.astra_shadow.models import (
    json_safe, sanitize_actual_a, sanitize_detail, sanitize_signal,
    scrub_sensitive,
)

SHADOW_QUERY_SCHEMA_VERSION = 1
ACCOUNT_LABELS = {
    "virtual_a": "虚拟 A（独立 10 万模拟，非券商实际）",
    "h_plus": "H+ 影子",
    "s": "S 影子",
    "r": "R 同刻择优影子",
}
ACTUAL_A_NOTE = "券商通道实际 A（只读已确认 view 脱敏标量，非虚拟账户）"


class ShadowQueryError(ValueError):
    pass


def _empty_result(*, account_key: Optional[str], scope_id: Optional[str],
                  trade_date: Optional[str],
                  reason: str = "no_shadow_database") -> dict:
    return {
        "ok": True,
        "mode": "shadow",
        "schema_version": SHADOW_QUERY_SCHEMA_VERSION,
        "account_key": account_key,
        "scope_id": scope_id,
        "target_identity_digest": "",
        "program_identity_digest": "",
        "trade_date": trade_date,
        "data_available": False,
        "a_only_running": None,
        "observer_state": None,
        "observer_shutdown_state": None,
        "close_ack": None,
        "final_incomplete": None,
        "last_error_code": "",
        "degraded_reasons": [],
        "scopes": [],
        "meta": {
            "truncated": False, "has_more": False,
            "row_caps": {}, "db_read_only": True,
            "reason": reason,
        },
        "summary": [],
        "signals": [],
        "orders": [],
        "fills": [],
        "exits": [],
        "degradations": [],
        "actual_a": [],
        "actual_a_metrics": [],
        "messages": ["未启用或未产生影子记录"],
    }


def _limit_tail(rows, tail: int) -> tuple[list, bool]:
    if len(rows) > tail:
        return rows[-tail:], True
    return list(rows), False


def _parse_row(row) -> dict:
    return {key: row[key] for key in row.keys()}


def _load_json(text: Any) -> Any:
    if not isinstance(text, str) or not text:
        return None
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        return None


def _safe_health(account_key: str, data_dir=None) -> dict:
    try:
        from dragon_quant.sim_trade.astra_shadow.store import health_path

        path = health_path(account_key, data_dir)
    except Exception:  # noqa: BLE001
        return {}
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except Exception:  # noqa: BLE001
        return {}
    return {}


def _resolve_db_path(account_key: str, data_dir=None) -> tuple[Optional[Path], str]:
    """路径校验：拒绝符号链接/穿越；不创建任何目录/文件。"""
    try:
        from dragon_quant.sim_trade.astra_shadow.store import (
            shadow_db_path, shadow_root,
        )

        base = Path(data_dir) if data_dir is not None else Path(
            __import__("dragon_quant.infra.storage.paths", fromlist=["DATA_DIR"]).DATA_DIR)
        root = shadow_root(data_dir)
        path = shadow_db_path(account_key, data_dir)
    except Exception as exc:  # noqa: BLE001
        return None, f"path_invalid:{type(exc).__name__}"
    current = base
    if base.is_symlink():
        return None, "path_symlink_rejected"
    try:
        for part in root.relative_to(base).parts:
            current = current / part
            if current.is_symlink():
                return None, "path_symlink_rejected"
    except ValueError:
        return None, "path_escape_rejected"
    if path.is_symlink():
        return None, "path_symlink_rejected"
    return path, ""


def query_shadow(account_id: str, *, trade_date: Optional[str] = None,
                 shadow_account: str = "all", scope_id: Optional[str] = None,
                 tail: int = 100, data_dir=None) -> dict:
    """只读查询影子观察记录；缺库返回空 schema 且绝不创建路径。"""
    shadow_account = str(shadow_account or "all")
    if shadow_account not in ("all",) + SHADOW_ACCOUNTS:
        raise ShadowQueryError(
            "shadow_account 必须为 all/virtual_a/h_plus/s/r 之一")
    try:
        tail = int(tail)
    except (TypeError, ValueError) as exc:
        raise ShadowQueryError("--tail 必须为整数") from exc
    if tail < 1 or tail > 1000:
        raise ShadowQueryError("--tail 范围 1-1000")
    if scope_id is not None and (not isinstance(scope_id, str)
                                 or not scope_id.strip() or len(scope_id) > 128):
        raise ShadowQueryError("shadow_scope 非法")
    date_text = None
    if trade_date:
        try:
            from dragon_quant.sim_trade.observability import (
                ObservabilityError, display_date, normalize_date,
            )
            date_text = display_date(normalize_date(trade_date))
        except Exception as exc:  # noqa: BLE001
            raise ShadowQueryError(f"日期格式非法：{exc}") from exc
    if not account_id:
        return _empty_result(account_key=None, scope_id=scope_id,
                             trade_date=date_text, reason="account_missing")
    try:
        from dragon_quant.sim_trade.observability import account_key as _acct_key
        account_key = _acct_key(account_id)
    except Exception as exc:  # noqa: BLE001
        raise ShadowQueryError(f"账户标识非法：{exc}") from exc
    path, path_error = _resolve_db_path(account_key, data_dir)
    if path_error or path is None:
        empty = _empty_result(account_key=account_key, scope_id=scope_id,
                              trade_date=date_text, reason=path_error)
        empty["ok"] = False
        empty["error_code"] = path_error
        return empty
    if not path.exists():
        return _empty_result(account_key=account_key, scope_id=scope_id,
                             trade_date=date_text)
    from dragon_quant.infra.storage.readonly import (
        ReadonlyUnavailable, has_table, open_readonly, table_names,
    )
    try:
        conn = open_readonly(path)
    except ReadonlyUnavailable as exc:
        empty = _empty_result(account_key=account_key, scope_id=scope_id,
                              trade_date=date_text,
                              reason=f"readonly_unavailable:{exc.reason}")
        empty["ok"] = False
        empty["error_code"] = "readonly_unavailable"
        return empty
    except Exception as exc:  # noqa: BLE001
        empty = _empty_result(account_key=account_key, scope_id=scope_id,
                              trade_date=date_text,
                              reason=f"readonly_unavailable:{type(exc).__name__}")
        empty["ok"] = False
        empty["error_code"] = "readonly_unavailable"
        return empty
    if conn is None:
        return _empty_result(account_key=account_key, scope_id=scope_id,
                             trade_date=date_text)
    try:
        import sqlite3
        conn.row_factory = sqlite3.Row
        tables = table_names(conn)
        required = ("shadow_scopes", "shadow_frames", "shadow_decisions",
                    "shadow_orders", "shadow_fills", "shadow_positions",
                    "shadow_equity", "shadow_day_accounts",
                    "shadow_actual_a_observations", "shadow_degradations")
        if not all(has_table(conn, name) for name in required):
            empty = _empty_result(account_key=account_key, scope_id=scope_id,
                                  trade_date=date_text,
                                  reason="shadow_schema_incomplete")
            empty["ok"] = False
            empty["error_code"] = "shadow_schema_incomplete"
            return empty
        return _read_shadow(
            conn, account_key=account_key, trade_date=date_text,
            shadow_account=shadow_account, scope_id=scope_id, tail=tail,
            data_dir=data_dir)
    finally:
        conn.close()


def _read_shadow(conn, *, account_key: str, trade_date: Optional[str],
                 shadow_account: str, scope_id: Optional[str], tail: int,
                 data_dir=None) -> dict:
    health = _safe_health(account_key, data_dir)
    scopes = [_parse_row(r) for r in conn.execute(
        "SELECT scope_id, account_key, target_identity_digest, "
        "program_identity_digest, effective_cfg_digest, shadow_program_version, "
        "created_at FROM shadow_scopes ORDER BY rowid DESC").fetchall()]
    if not scopes:
        empty = _empty_result(account_key=account_key, scope_id=scope_id,
                              trade_date=trade_date, reason="no_scope")
        empty["data_available"] = True
        _apply_health(empty, health)
        return empty
    chosen_scope = None
    if scope_id:
        chosen_scope = next((s for s in scopes if s.get("scope_id") == scope_id), None)
        if chosen_scope is None:
            empty = _empty_result(account_key=account_key, scope_id=scope_id,
                                  trade_date=trade_date, reason="scope_not_found")
            empty["data_available"] = True
            _apply_health(empty, health)
            return empty
    else:
        chosen_scope = scopes[0]
    scope = str(chosen_scope.get("scope_id") or "")
    if trade_date is None:
        row = conn.execute(
            "SELECT MAX(trade_date) AS d FROM shadow_frames WHERE scope_id = ?",
            (scope,)).fetchone()
        day_val = row["d"] if row else None
        if not day_val:
            row = conn.execute(
                "SELECT MAX(trade_date) AS d FROM shadow_equity WHERE scope_id = ?",
                (scope,)).fetchone()
            day_val = row["d"] if row else None
        trade_date = str(day_val) if day_val else None
    accounts = list(SHADOW_ACCOUNTS) if shadow_account == "all" else [shadow_account]
    placeholders = ",".join("?" for _ in accounts)
    has_more = False
    result = {
        "ok": True,
        "mode": "shadow",
        "schema_version": SHADOW_QUERY_SCHEMA_VERSION,
        "account_key": account_key,
        "scope_id": scope,
        "target_identity_digest": chosen_scope.get("target_identity_digest") or "",
        "program_identity_digest": chosen_scope.get("program_identity_digest") or "",
        "effective_cfg_digest": chosen_scope.get("effective_cfg_digest") or "",
        "shadow_program_version": chosen_scope.get("shadow_program_version") or "",
        "trade_date": trade_date,
        "data_available": True,
        "a_only_running": health.get("a_only_running"),
        "observer_state": health.get("state") or health.get("status"),
        "last_error_code": health.get("last_error_code") or "",
        "degraded_reasons": list(health.get("degraded_reasons") or []),
        "scopes": [
            {"scope_id": s.get("scope_id"),
             "target_identity_digest": s.get("target_identity_digest"),
             "program_identity_digest": s.get("program_identity_digest"),
             "effective_cfg_digest": s.get("effective_cfg_digest"),
             "shadow_program_version": s.get("shadow_program_version"),
             "created_at": s.get("created_at")}
            for s in scopes[:20]
        ],
        "meta": {
            "truncated": False, "has_more": False,
            "row_caps": {"tail": tail}, "db_read_only": True,
            "health_sidecar": bool(health),
            "reason": "",
        },
        "summary": [],
        "signals": [],
        "orders": [],
        "fills": [],
        "exits": [],
        "degradations": [],
        "actual_a": [],
        "actual_a_metrics": [],
        "messages": [],
    }
    _apply_health(result, health)
    if not trade_date:
        result["messages"].append("未启用或未产生（暂无交易日记录）")
        return result
    # 虚拟账户汇总
    day_rows = conn.execute(
        f"SELECT * FROM shadow_day_accounts WHERE scope_id = ? AND trade_date = ? "
        f"AND account_id IN ({placeholders}) ORDER BY account_id",
        [scope, trade_date] + accounts).fetchall()
    deg_rows = conn.execute(
        "SELECT * FROM shadow_degradations WHERE scope_id = ? AND trade_date = ? "
        f"AND (account_id = '' OR account_id IN ({placeholders})) ORDER BY id",
        [scope, trade_date] + accounts).fetchall()
    deg_codes_by_account: dict[str, list[str]] = {}
    for row in deg_rows:
        item = _parse_row(row)
        acc = str(item.get("account_id") or "")
        code = str(item.get("reason_code") or "")
        if acc and code and code not in deg_codes_by_account.setdefault(acc, []):
            deg_codes_by_account[acc].append(code)
    for row in day_rows:
        item = _parse_row(row)
        acc = str(item.get("account_id"))
        eq = conn.execute(
            "SELECT * FROM shadow_equity WHERE scope_id = ? AND account_id = ? "
            "AND trade_date = ? ORDER BY as_of_ms DESC, id DESC LIMIT 1",
            (scope, acc, trade_date)).fetchone()
        eq_row = _parse_row(eq) if eq else {}
        degraded = _load_json(item.get("degraded_codes_json")) or []
        degraded = list(degraded) + [
            c for c in deg_codes_by_account.get(acc, []) if c not in degraded]
        result["summary"].append(json_safe({
            "account_id": acc,
            "label": ACCOUNT_LABELS.get(acc, acc),
            "trade_date": trade_date,
            "initial_cash": 100000.0,
            "status": item.get("status"),
            "started_mid_day": bool(item.get("started_mid_day")),
            "valid_sample": bool(item.get("valid_sample")),
            "cash": eq_row.get("cash"),
            "market_value": eq_row.get("market_value"),
            "equity": item.get("close_equity") if item.get("close_equity") is not None
            else eq_row.get("equity"),
            "open_equity": item.get("open_equity"),
            "prev_close_date": item.get("prev_close_date"),
            "prev_close_equity": item.get("prev_close_equity"),
            "baseline_usable": bool(item.get("baseline_usable")),
            "baseline_reason": item.get("baseline_reason") or "",
            "day_return_pct": item.get("day_return_pct"),
            "day_return_status": item.get("day_return_status") or "incomplete",
            "day_return_reason": item.get("day_return_reason") or "",
            "close_valid": bool(item.get("close_valid")),
            "day_complete": bool(item.get("day_complete")),
            "intraday_peak_equity": item.get("intraday_peak_equity"),
            "intraday_max_drawdown_pct": item.get("intraday_max_drawdown_pct"),
            "missing_marks": bool(item.get("missing_marks")),
            "cumulative_return_pct": item.get("cumulative_return_pct"),
            "peak_equity": item.get("peak_equity"),
            "max_drawdown_pct": item.get("max_drawdown_pct"),
            "fees_paid": item.get("fees_paid"),
            "realized_pnl": item.get("realized_pnl"),
            "trade_count": item.get("trade_count"),
            "fill_count": item.get("fill_count"),
            "degraded_codes": degraded[:50],
            "candidate_source_dates": _load_json(
                item.get("candidate_source_dates_json")) or [],
            "candidate_write_times": _load_json(
                item.get("candidate_write_times_json")) or [],
            "last_write": item.get("closed_at") or eq_row.get("as_of_ms"),
        }))
    # 逐信号
    rows = conn.execute(
        f"SELECT * FROM shadow_decisions WHERE scope_id = ? AND trade_date = ? "
        f"AND account_id IN ({placeholders}) ORDER BY id DESC LIMIT ?",
        [scope, trade_date] + accounts + [tail + 1]).fetchall()
    rows = list(reversed(rows))
    kept, more = _limit_tail(rows, tail)
    has_more = has_more or more
    for row in kept:
        item = _parse_row(row)
        raw_loaded = _load_json(item.get("raw_signal_json"))
        if isinstance(raw_loaded, dict) and "raw_signal" in raw_loaded:
            raw_loaded = {
                **raw_loaded,
                "raw_signal": sanitize_signal(raw_loaded.get("raw_signal")),
            }
        result["signals"].append(json_safe({
            "account_id": item.get("account_id"),
            "frame_id": item.get("frame_id"),
            "trade_date": item.get("trade_date"),
            "as_of_ms": item.get("as_of_ms"),
            "code": item.get("code"),
            "name": item.get("name"),
            "side": item.get("side"),
            "stage": item.get("stage"),
            "raw_reason_code": item.get("raw_reason_code"),
            "raw_signal": scrub_sensitive(raw_loaded),
            "variant_action": item.get("variant_action"),
            "variant_reason_code": item.get("variant_reason_code"),
            "condition_evidence": scrub_sensitive(
                _load_json(item.get("condition_evidence_json"))),
            "selected": bool(item.get("selected")),
            "rank_components": scrub_sensitive(
                _load_json(item.get("rank_components_json"))),
            "position_pct": item.get("position_pct"),
            "qty": item.get("qty"),
            "result_status": item.get("result_status"),
            "restricted_reason": item.get("restricted_reason"),
            "valid_sample": bool(item.get("valid_sample")),
            "candidate_source_date": item.get("candidate_source_date"),
            "candidate_source_created_at": item.get("candidate_source_created_at"),
            "created_at": item.get("created_at"),
        }))
    # 挂单（含未成交/过期/取消/缺口清理状态）
    rows = conn.execute(
        f"SELECT * FROM shadow_orders WHERE scope_id = ? AND trade_date = ? "
        f"AND account_id IN ({placeholders}) ORDER BY order_id DESC LIMIT ?",
        [scope, trade_date] + accounts + [tail + 1]).fetchall()
    rows = list(reversed(rows))
    kept, more = _limit_tail(rows, tail)
    has_more = has_more or more
    for row in kept:
        item = _parse_row(row)
        result["orders"].append(json_safe({
            "account_id": item.get("account_id"),
            "order_id": item.get("order_id"),
            "frame_id": item.get("frame_id"),
            "trade_date": item.get("trade_date"),
            "decision_ts": item.get("decision_ts"),
            "code": item.get("code"),
            "side": item.get("side"),
            "leg": item.get("leg"),
            "qty": item.get("qty"),
            "planned_qty": item.get("planned_qty"),
            "ref_price": item.get("ref_price"),
            "reason_code": item.get("reason_code"),
            "reason_text": scrub_sensitive(item.get("reason_text")),
            "variant_action": item.get("variant_action"),
            "status": item.get("status"),
            "restricted_reason": scrub_sensitive(item.get("restricted_reason")),
            "executed_bar_ts": item.get("executed_bar_ts"),
            "metadata": scrub_sensitive(_load_json(item.get("metadata_json"))),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }))
    # 成交
    rows = conn.execute(
        f"SELECT * FROM shadow_fills WHERE scope_id = ? AND trade_date = ? "
        f"AND account_id IN ({placeholders}) ORDER BY order_id DESC, fill_id DESC LIMIT ?",
        [scope, trade_date] + accounts + [tail + 1]).fetchall()
    rows = list(reversed(rows))
    kept, more = _limit_tail(rows, tail)
    has_more = has_more or more
    for row in kept:
        item = _parse_row(row)
        result["fills"].append(json_safe({
            "account_id": item.get("account_id"),
            "order_id": item.get("order_id"),
            "code": item.get("code"),
            "side": item.get("side"),
            "leg": item.get("leg"),
            "qty": item.get("qty"),
            "price": item.get("price"),
            "raw_price": item.get("raw_price"),
            "amount": item.get("amount"),
            "commission": item.get("commission"),
            "stamp_tax": item.get("stamp_tax"),
            "fee_total": item.get("fee_total"),
            "realized_pnl": item.get("realized_pnl"),
            "executed_bar_ts": item.get("executed_bar_ts"),
            "bar_start_ts": item.get("bar_start_ts"),
            "observed_at_ms": item.get("observed_at_ms"),
            "delay_ms": item.get("delay_ms"),
            "created_at": item.get("created_at"),
        }))
    # 退出
    rows = conn.execute(
        f"SELECT * FROM shadow_positions WHERE scope_id = ? AND account_id IN "
        f"({placeholders}) AND exit_date = ? ORDER BY id DESC LIMIT ?",
        [scope] + accounts + [trade_date, tail + 1]).fetchall()
    rows = list(reversed(rows))
    kept, more = _limit_tail(rows, tail)
    has_more = has_more or more
    for row in kept:
        item = _parse_row(row)
        result["exits"].append(json_safe({
            "account_id": item.get("account_id"),
            "code": item.get("code"),
            "name": item.get("name"),
            "entry_date": item.get("entry_date"),
            "entry_price": item.get("entry_price"),
            "qty_opened": item.get("qty_opened"),
            "qty_remaining": item.get("qty_remaining"),
            "highest_price": item.get("highest_price"),
            "highest_return": item.get("highest_return"),
            "took_profit_half": bool(item.get("took_profit_half")),
            "state": item.get("state"),
            "exit_date": item.get("exit_date"),
            "exit_reason_code": item.get("exit_reason_code"),
            "realized_pnl": item.get("realized_pnl"),
            "closed_at": item.get("closed_at"),
            "updated_at": item.get("updated_at"),
        }))
    # 降级
    kept, more = _limit_tail(deg_rows, tail)
    has_more = has_more or more
    for row in kept:
        item = _parse_row(row)
        result["degradations"].append(json_safe({
            "account_id": item.get("account_id") or None,
            "as_of_ms": item.get("as_of_ms"),
            "stage": item.get("stage"),
            "code": item.get("code"),
            "reason_code": item.get("reason_code"),
            "valid_sample_effect": bool(item.get("valid_sample_effect")),
            "detail": scrub_sensitive(_load_json(item.get("detail_json"))),
            "created_at": item.get("created_at"),
        }))
    # 实际 A（独立区块）
    rows = conn.execute(
        "SELECT * FROM shadow_frames WHERE scope_id = ? AND trade_date = ? "
        "AND status = 'applied' ORDER BY as_of_ms DESC, rowid DESC LIMIT ?",
        (scope, trade_date, tail + 1)).fetchall()
    rows = list(reversed(rows))
    kept, more = _limit_tail(rows, tail)
    has_more = has_more or more
    for row in kept:
        item = _parse_row(row)
        actual = _load_json(item.get("actual_a_json")) or {}
        if not isinstance(actual, dict):
            actual = {}
        actual = sanitize_actual_a(actual)
        result["actual_a"].append(json_safe({
            "channel": "broker_actual_a",
            "label": ACTUAL_A_NOTE,
            "frame_id": item.get("frame_id"),
            "trade_date": item.get("trade_date"),
            "as_of_ms": item.get("as_of_ms"),
            "phase": item.get("phase"),
            "window": item.get("window"),
            "decision_signature": actual.get("decision_signature"),
            "selected": actual.get("selected"),
            "gate": actual.get("gate"),
            "skipped_reason": actual.get("skipped_reason"),
            "intents": actual.get("intents") or [],
            "sell_intents": actual.get("sell_intents") or [],
            "orders": actual.get("orders") or [],
            "view_nav": actual.get("view_nav"),
        }))
    rows = conn.execute(
        "SELECT * FROM shadow_actual_a_observations WHERE scope_id = ? AND "
        "trade_date = ? ORDER BY id DESC LIMIT ?",
        (scope, trade_date, tail + 1)).fetchall()
    rows = list(reversed(rows))
    kept, more = _limit_tail(rows, tail)
    has_more = has_more or more
    for row in kept:
        item = _parse_row(row)
        result["actual_a_metrics"].append(json_safe({
            "channel": "broker_actual_a",
            "frame_id": item.get("frame_id"),
            "trade_date": item.get("trade_date"),
            "as_of_ms": item.get("as_of_ms"),
            "broker_confirmed": bool(item.get("broker_confirmed")),
            "identity_ok": bool(item.get("identity_ok")),
            "simulation_ok": bool(item.get("simulation_ok")),
            "refresh_error": item.get("refresh_error") or "",
            "nav": item.get("nav"),
            "risk_equity": item.get("risk_equity"),
            "available_cash": item.get("available_cash"),
            "positions_count": item.get("positions_count"),
            "peak_equity": item.get("peak_equity"),
            "flow_status": item.get("flow_status"),
            "flow_block_reason": item.get("flow_block_reason"),
            "cum_inout": item.get("cum_inout"),
            "baseline_equity": item.get("baseline_equity"),
            "baseline_at": item.get("baseline_at"),
            "observation_return_pct": item.get("observation_return_pct"),
            "drawdown_pct": item.get("drawdown_pct"),
            "series_status": item.get("series_status"),
            "degraded_reason": item.get("degraded_reason") or "",
            "created_at": item.get("created_at"),
        }))
    result["meta"]["has_more"] = bool(has_more)
    result["meta"]["truncated"] = bool(has_more)
    if (not result["summary"] and not result["signals"]
            and not result["fills"] and not result["orders"]):
        result["messages"].append("未启用或未产生（该交易日无影子记录）")
    pool_states = [str(r[0] or "") for r in conn.execute(
        "SELECT DISTINCT pool_state FROM shadow_frames WHERE scope_id = ? "
        "AND trade_date = ? AND status = 'applied'",
        (scope, trade_date)).fetchall()]
    pool_unavailable = any(
        "pool_unavailable" in str(d.get("reason_code") or "")
        or "incomplete_pool" in str(d.get("reason_code") or "")
        for d in result["degradations"])
    if not pool_unavailable:
        pool_unavailable = any(s in ("unavailable", "incomplete")
                               for s in pool_states)
    pool_empty_available = (not pool_unavailable) and any(
        s == "available_empty" for s in pool_states) and all(
        s in ("available_empty", "available") for s in pool_states)
    result["pool_state_note"] = (
        "数据不可用（原因见降级/受限）" if pool_unavailable else (
            "空池（数据可用）" if pool_empty_available else ""))
    return result


def _apply_health(result: dict, health: dict) -> None:
    if not health:
        return
    result["observer_state"] = health.get("state") or health.get("status")
    result["observer_shutdown_state"] = health.get("shutdown_state")
    result["a_only_running"] = health.get("a_only_running")
    result["close_ack"] = health.get("close_ack")
    result["final_incomplete"] = health.get("final_incomplete")
    result["last_error_code"] = health.get("last_error_code") or ""
    result["degraded_reasons"] = list(health.get("degraded_reasons") or [])
    result["meta"]["health_sidecar"] = True


def format_shadow_human(payload: dict) -> str:
    """人类可读中文分节输出（与 JSON 同数据，脱敏分区）。"""
    lines: list[str] = []
    lines.append("=== Astra 影子观察（只读；虚拟账户非券商实际）===")
    if not payload.get("data_available"):
        lines.append("状态：未启用或未产生影子记录"
                     + (f"（{payload.get('meta', {}).get('reason') or '无库'}）"
                        if payload.get("meta", {}).get("reason") else ""))
        if payload.get("error_code"):
            lines.append(f"错误：{payload['error_code']}")
        return "\n".join(lines)
    lines.append(f"范围：scope={payload.get('scope_id') or '—'} "
                 f"交易日={payload.get('trade_date') or '—'}")
    state = payload.get("observer_state")
    a_only = payload.get("a_only_running")
    shutdown_state = payload.get("observer_shutdown_state")
    close_ack = payload.get("close_ack")
    final_incomplete = payload.get("final_incomplete")
    if shutdown_state == "clean" or (
            state == "closed" and close_ack and not final_incomplete
            and shutdown_state != "interrupted"):
        lines.append(
            "影子状态：已正常关闭（closed；收盘收尾完成，本进程不再运行影子）")
    elif shutdown_state == "interrupted" or state == "closed":
        reasons = "、".join(payload.get("degraded_reasons") or []) or (
            payload.get("last_error_code") or "尾帧/确认不完整")
        lines.append(
            f"影子状态：影子已中断关闭（非正常运行，未确认完整收尾：{reasons}）")
    elif a_only is True or state in ("starting", "degraded", "unavailable"):
        reasons = "、".join(payload.get("degraded_reasons") or []) or (
            payload.get("last_error_code") or "未就绪")
        lines.append(f"影子状态：{state or '未知'}；仅 A 运行，影子未就绪/已降级（{reasons}）")
    elif state == "ready":
        lines.append("影子状态：运行中（ready）")
    else:
        lines.append("影子状态：未知/未运行")
    lines.append("")
    lines.append("【虚拟账户汇总（独立 10 万起，非券商实际）】")
    if not payload.get("summary"):
        lines.append("  未启用或未产生")
    for s in payload.get("summary") or []:
        lines.append(
            f"  {s.get('label') or s.get('account_id')}：状态={s.get('status')} "
            f"权益={_fmt(s.get('equity'))} 现金={_fmt(s.get('cash'))} "
            f"日收益={_fmt_pct(s.get('day_return_pct'))} "
            f"累计={_fmt_pct(s.get('cumulative_return_pct'))} "
            f"历史收盘峰值={_fmt(s.get('peak_equity'))} "
            f"最大收盘回撤={_fmt_pct(s.get('max_drawdown_pct'))} "
            f"费用={_fmt(s.get('fees_paid'))} 成交={s.get('fill_count')} "
            f"有效样本={'是' if s.get('valid_sample') else '否'} "
            f"日完整={'是' if s.get('day_complete') else '否'} "
            f"收盘有效={'是' if s.get('close_valid') else '否'}")
        if s.get("day_return_pct") is None:
            reason = s.get("day_return_reason") or s.get("baseline_reason") or "日未收盘/基准不完整"
            lines.append(f"    日收益不可用（不完整）：{reason}")
        elif s.get("day_return_status") == "complete":
            prev = s.get("prev_close_date") or "初始资金"
            lines.append(
                f"    日收益基准：{prev} 收盘 {_fmt(s.get('open_equity'))}")
        if s.get("degraded_codes"):
            lines.append("    降级：" + "、".join(map(str, s.get("degraded_codes")[:10])))
        if s.get("candidate_source_dates") or s.get("candidate_write_times"):
            lines.append(
                f"    候选来源日={s.get('candidate_source_dates')} "
                f"写入时刻={s.get('candidate_write_times')}")
    lines.append("")
    lines.append("【逐信号与差异】")
    signals = payload.get("signals") or []
    if not signals:
        lines.append("  未启用或未产生")
    for s in signals[:50]:
        lines.append(
            f"  [{s.get('account_id')}] {s.get('code')} {s.get('side')} "
            f"原始={s.get('raw_reason_code')} 变体={s.get('variant_action')}"
            f"({s.get('variant_reason_code')}) 结果={s.get('result_status')} "
            f"选中={'是' if s.get('selected') else '否'} 有效={'是' if s.get('valid_sample') else '否'}"
            + (f" 受限={s.get('restricted_reason')}" if s.get('restricted_reason') else ""))
    lines.append("")
    lines.append("【挂单/成交】")
    orders = payload.get("orders") or []
    fills = payload.get("fills") or []
    if not orders and not fills:
        lines.append("  未启用或未产生")
    for o in orders[:50]:
        lines.append(
            f"  [{o.get('account_id')}] 挂单#{o.get('order_id')} {o.get('code')} "
            f"{o.get('side')}/{o.get('leg')} 状态={o.get('status')} "
            f"数量={o.get('qty')} 参考价={_fmt(o.get('ref_price'))} "
            f"原因={o.get('reason_code')}"
            + (f" 未成交原因={o.get('restricted_reason')}"
               if o.get('restricted_reason') else ""))
    for f in fills[:50]:
        lines.append(
            f"  [{f.get('account_id')}] {f.get('code')} {f.get('side')}/{f.get('leg')} "
            f"数量={f.get('qty')} 价={_fmt(f.get('price'))} 费用={_fmt(f.get('fee_total'))} "
            f"佣金={_fmt(f.get('commission'))} 印花税={_fmt(f.get('stamp_tax'))} "
            f"成交bar={f.get('executed_bar_ts')}")
    lines.append("")
    lines.append("【退出】")
    exits = payload.get("exits") or []
    if not exits:
        lines.append("  未启用或未产生")
    for e in exits[:50]:
        lines.append(
            f"  [{e.get('account_id')}] {e.get('code')} {e.get('state')} "
            f"原因={e.get('exit_reason_code')} 已实现={_fmt(e.get('realized_pnl'))} "
            f"剩余={e.get('qty_remaining')}")
    lines.append("")
    lines.append("【降级/受限原因】")
    degs = payload.get("degradations") or []
    if not degs:
        lines.append("  无")
    if payload.get("pool_state_note"):
        lines.append(f"  候选池：{payload.get('pool_state_note')}")
    for d in degs[:80]:
        lines.append(
            f"  {d.get('as_of_ms')} {d.get('stage')} "
            f"{d.get('account_id') or '框架'} {d.get('code') or ''} "
            f"-> {d.get('reason_code')}"
            + ("（影响有效样本）" if d.get("valid_sample_effect") else ""))
    lines.append("")
    lines.append("【实际 A 券商通道观察（已确认 view 脱敏，非虚拟）】")
    actual = payload.get("actual_a") or []
    metrics = payload.get("actual_a_metrics") or []
    if not actual and not metrics:
        lines.append("  未启用或未产生（券商通道实际 A 只读观察）")
    for a in actual[:30]:
        sel = a.get("selected") or {}
        lines.append(
            f"  {a.get('as_of_ms')} phase={a.get('phase')} "
            f"动作={sel.get('side')} {sel.get('code')} 原因={sel.get('reason_code')} "
            f"闸门={a.get('gate')}")
    for m in metrics[-10:]:
        lines.append(
            f"  观察期实际A：nav={_fmt(m.get('nav'))} risk_equity={_fmt(m.get('risk_equity'))} "
            f"观察期收益={_fmt_pct(m.get('observation_return_pct'))} "
            f"回撤={_fmt_pct(m.get('drawdown_pct'))} 基准={_fmt(m.get('baseline_equity'))}"
            f"@{m.get('baseline_at') or '—'} flow={m.get('flow_status')} "
            f"series={m.get('series_status')}"
            + (f" 基准=无（仅取确认可比 risk_equity）"
               if m.get("baseline_equity") is None else "")
            + (f" 降级={m.get('degraded_reason')}" if m.get('degraded_reason') else ""))
    lines.append("说明：实际 A 指标仅称观察期变化，可能已有历史持仓/现金流限制；"
                 "缺失或 flow 阻断时指标为 null，绝不把成交额/换手当净值。")
    return "\n".join(lines)


def _fmt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        if math.isfinite(float(value)):
            return f"{value:.2f}"
        return "—"
    return str(value)


def _fmt_pct(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    return f"{number:+.2f}%"
