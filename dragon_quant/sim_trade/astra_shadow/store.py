"""独立影子 SQLite 账本（worker 单写者、单事务幂等、惰性创建、脱敏隔离）。

路径 ``<DQ_DATA_DIR>/sim_trade/astra_shadow/shadow_<account_key>.sqlite3``；
目录 0700 / 文件 0600；不保存 account_id 明文/凭证/券商原始数据。
查询侧只用 ``infra.storage.readonly.open_readonly``（见 query.py）。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from dragon_quant.sim_trade.astra_shadow.models import (
    MAX_CONTIGUOUS_GAP_MS, json_safe, sanitize_actual_a, sanitize_detail,
    scrub_sensitive,
)

ACCOUNT_KEY_RE = re.compile(r"^[0-9a-f]{24}$")
SHADOW_DIR_NAME = "astra_shadow"


class ShadowStoreError(RuntimeError):
    pass


def shadow_root(data_dir: str | Path | None = None) -> Path:
    if data_dir is None:
        from dragon_quant.infra.storage import paths

        data_dir = paths.DATA_DIR
    return Path(data_dir) / "sim_trade" / SHADOW_DIR_NAME


def shadow_db_path(account_key: str, data_dir: str | Path | None = None) -> Path:
    if not isinstance(account_key, str) or not ACCOUNT_KEY_RE.fullmatch(account_key):
        raise ShadowStoreError("account_key 非法（需 24 位十六进制哈希）")
    return shadow_root(data_dir) / f"shadow_{account_key}.sqlite3"


def health_path(account_key: str, data_dir: str | Path | None = None) -> Path:
    if not isinstance(account_key, str) or not ACCOUNT_KEY_RE.fullmatch(account_key):
        raise ShadowStoreError("account_key 非法")
    return shadow_root(data_dir) / f"health_{account_key}.json"


def _reject_symlink_components(base: Path, target: Path) -> None:
    """拒绝数据根已存在路径上的符号链接（不跟随）。"""
    try:
        rel_parts = target.relative_to(base).parts
    except ValueError:
        rel_parts = ()
    current = base
    if base.is_symlink():
        raise ShadowStoreError("影子数据根不允许符号链接")
    for part in rel_parts:
        current = current / part
        if current.is_symlink():
            raise ShadowStoreError("影子存储路径不允许符号链接")


def _utc_now() -> str:
    from datetime import timezone
    from dragon_quant.infra import clock as runtime_clock
    return runtime_clock.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS shadow_scopes (
  scope_id TEXT PRIMARY KEY,
  account_key TEXT NOT NULL,
  target_identity_digest TEXT NOT NULL,
  program_identity_digest TEXT NOT NULL,
  target_identity_json TEXT NOT NULL,
  effective_cfg_digest TEXT NOT NULL,
  shadow_program_version TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(account_key, target_identity_digest, program_identity_digest)
);
CREATE TABLE IF NOT EXISTS shadow_runs (
  run_id TEXT PRIMARY KEY,
  scope_id TEXT,
  account_key TEXT,
  trade_date TEXT,
  source TEXT,
  started_at TEXT,
  ended_at TEXT,
  status TEXT,
  close_reason TEXT,
  last_as_of_ms INTEGER,
  health_json TEXT
);
CREATE TABLE IF NOT EXISTS shadow_days (
  scope_id TEXT,
  trade_date TEXT,
  first_as_of_ms INTEGER,
  last_as_of_ms INTEGER,
  status TEXT,
  started_mid_day INTEGER,
  closed_at TEXT,
  degraded_json TEXT,
  PRIMARY KEY(scope_id, trade_date)
);
CREATE TABLE IF NOT EXISTS shadow_frames (
  frame_id TEXT PRIMARY KEY,
  scope_id TEXT,
  run_id TEXT,
  trade_date TEXT,
  slot_ms INTEGER,
  frame_kind TEXT,
  as_of_ms INTEGER,
  phase TEXT,
  window TEXT,
  status TEXT,
  pool_state TEXT,
  pool_complete INTEGER,
  valid_sample INTEGER,
  candidate_source_date TEXT,
  candidate_source_created_at TEXT,
  candidate_source_flags TEXT,
  input_digest TEXT,
  degraded_json TEXT,
  actual_a_json TEXT,
  processed_at TEXT,
  duplicate_count INTEGER NOT NULL DEFAULT 0,
  UNIQUE(scope_id, trade_date, slot_ms, frame_kind)
);
CREATE TABLE IF NOT EXISTS shadow_decisions (
  id INTEGER PRIMARY KEY,
  scope_id TEXT,
  account_id TEXT CHECK(account_id IN ('virtual_a','h_plus','s','r')),
  frame_id TEXT,
  trade_date TEXT,
  as_of_ms INTEGER,
  code TEXT,
  name TEXT,
  side TEXT,
  stage TEXT,
  raw_reason_code TEXT,
  raw_signal_json TEXT,
  variant_action TEXT,
  variant_reason_code TEXT,
  condition_evidence_json TEXT,
  selected INTEGER,
  rank_components_json TEXT,
  position_pct REAL,
  qty INTEGER,
  result_status TEXT,
  restricted_reason TEXT,
  valid_sample INTEGER,
  candidate_source_date TEXT,
  candidate_source_created_at TEXT,
  created_at TEXT,
  UNIQUE(scope_id, account_id, frame_id, code, side, stage)
);
CREATE TABLE IF NOT EXISTS shadow_orders (
  order_id INTEGER PRIMARY KEY,
  scope_id TEXT,
  account_id TEXT,
  frame_id TEXT,
  trade_date TEXT,
  decision_ts INTEGER,
  code TEXT,
  side TEXT,
  leg TEXT,
  qty INTEGER,
  planned_qty INTEGER,
  ref_price REAL,
  reason_code TEXT,
  reason_text TEXT,
  variant_action TEXT,
  status TEXT,
  created_at TEXT,
  updated_at TEXT,
  executed_bar_ts INTEGER,
  restricted_reason TEXT,
  metadata_json TEXT,
  UNIQUE(scope_id, account_id, trade_date, decision_ts, code, side, leg)
);
CREATE TABLE IF NOT EXISTS shadow_fills (
  fill_id INTEGER PRIMARY KEY,
  order_id INTEGER,
  scope_id TEXT,
  account_id TEXT,
  trade_date TEXT,
  code TEXT,
  side TEXT,
  leg TEXT,
  qty INTEGER,
  price REAL,
  raw_price REAL,
  amount REAL,
  commission REAL,
  stamp_tax REAL,
  fee_total REAL,
  realized_pnl REAL,
  executed_bar_ts INTEGER,
  bar_start_ts INTEGER,
  observed_at_ms INTEGER,
  delay_ms INTEGER,
  created_at TEXT,
  UNIQUE(order_id, executed_bar_ts, qty)
);
CREATE TABLE IF NOT EXISTS shadow_positions (
  id INTEGER PRIMARY KEY,
  scope_id TEXT,
  account_id TEXT,
  code TEXT,
  name TEXT,
  entry_order_id INTEGER,
  entry_fill_id INTEGER,
  entry_date TEXT,
  entry_ts INTEGER,
  qty_opened INTEGER,
  qty_remaining INTEGER,
  entry_price REAL,
  cost_basis REAL,
  highest_price REAL,
  highest_return REAL,
  took_profit_half INTEGER,
  strategy_ref_digest TEXT,
  state TEXT,
  exit_date TEXT,
  exit_reason_code TEXT,
  realized_pnl REAL,
  closed_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS shadow_equity (
  id INTEGER PRIMARY KEY,
  scope_id TEXT,
  account_id TEXT,
  frame_id TEXT,
  trade_date TEXT,
  as_of_ms INTEGER,
  cash REAL,
  market_value REAL,
  equity REAL,
  peak_equity REAL,
  drawdown_pct REAL,
  cumulative_return_pct REAL,
  UNIQUE(scope_id, account_id, frame_id)
);
CREATE TABLE IF NOT EXISTS shadow_day_accounts (
  scope_id TEXT,
  account_id TEXT,
  trade_date TEXT,
  started_mid_day INTEGER,
  status TEXT,
  valid_sample INTEGER,
  open_equity REAL,
  close_equity REAL,
  peak_equity REAL,
  day_return_pct REAL,
  cumulative_return_pct REAL,
  max_drawdown_pct REAL,
  fees_paid REAL,
  realized_pnl REAL,
  trade_count INTEGER,
  fill_count INTEGER,
  degraded_codes_json TEXT,
  candidate_source_dates_json TEXT,
  candidate_write_times_json TEXT,
  closed_at TEXT,
  day_return_status TEXT,
  day_return_reason TEXT,
  prev_close_date TEXT,
  prev_close_equity REAL,
  close_valid INTEGER,
  day_complete INTEGER,
  intraday_peak_equity REAL,
  intraday_max_drawdown_pct REAL,
  missing_marks INTEGER,
  baseline_usable INTEGER,
  baseline_reason TEXT,
  PRIMARY KEY(scope_id, account_id, trade_date)
);
CREATE TABLE IF NOT EXISTS shadow_actual_a_observations (
  id INTEGER PRIMARY KEY,
  scope_id TEXT,
  frame_id TEXT,
  trade_date TEXT,
  as_of_ms INTEGER,
  broker_confirmed INTEGER,
  identity_ok INTEGER,
  simulation_ok INTEGER,
  refresh_error TEXT,
  nav REAL,
  risk_equity REAL,
  available_cash REAL,
  positions_count INTEGER,
  peak_equity REAL,
  flow_status TEXT,
  flow_block_reason TEXT,
  cum_inout REAL,
  baseline_equity REAL,
  baseline_at TEXT,
  observation_return_pct REAL,
  drawdown_pct REAL,
  series_status TEXT,
  degraded_reason TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS shadow_degradations (
  id INTEGER PRIMARY KEY,
  scope_id TEXT,
  run_id TEXT,
  trade_date TEXT,
  as_of_ms INTEGER,
  account_id TEXT,
  stage TEXT,
  code TEXT,
  reason_code TEXT,
  valid_sample_effect INTEGER,
  detail_json TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS shadow_accounts_state (
  scope_id TEXT,
  account_id TEXT,
  trade_date TEXT,
  state_json TEXT,
  last_applied_as_of_ms INTEGER,
  last_frame_id TEXT,
  updated_at TEXT,
  PRIMARY KEY(scope_id, account_id)
);
"""


_DAY_ACCOUNT_MIGRATIONS = (
    ("day_return_status", "TEXT"),
    ("day_return_reason", "TEXT"),
    ("prev_close_date", "TEXT"),
    ("prev_close_equity", "REAL"),
    ("close_valid", "INTEGER"),
    ("day_complete", "INTEGER"),
    ("intraday_peak_equity", "REAL"),
    ("intraday_max_drawdown_pct", "REAL"),
    ("missing_marks", "INTEGER"),
    ("baseline_usable", "INTEGER"),
    ("baseline_reason", "TEXT"),
)


def _migrate_day_accounts(conn: sqlite3.Connection) -> None:
    """影子自有库幂等补列（round-02 日收益/历史回撤字段）。"""
    try:
        existing = {row[1] for row in conn.execute(
            "PRAGMA table_info(shadow_day_accounts)").fetchall()}
    except sqlite3.Error:
        return
    for name, decl in _DAY_ACCOUNT_MIGRATIONS:
        if name in existing:
            continue
        try:
            conn.execute(
                f"ALTER TABLE shadow_day_accounts ADD COLUMN {name} {decl}")
        except sqlite3.OperationalError:
            pass


class ShadowStore:
    """worker 唯一写者；每次操作持独立连接；open 才创建目录/schema。"""

    def __init__(self, conn: sqlite3.Connection, path: Path):
        self.conn = conn
        self.path = path
        self._in_tx = False

    @classmethod
    def open(cls, *, account_key: str,
             data_dir: str | Path | None = None) -> "ShadowStore":
        root = shadow_root(data_dir)
        path = shadow_db_path(account_key, data_dir)
        base = Path(data_dir) if data_dir is not None else Path(
            __import__("dragon_quant.infra.storage.paths", fromlist=["DATA_DIR"]).DATA_DIR)
        _reject_symlink_components(base, path)
        if base.is_symlink():
            raise ShadowStoreError("数据根不允许符号链接")
        root.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "posix":
                os.chmod(root, 0o700)
        except OSError:
            pass
        if path.is_symlink():
            raise ShadowStoreError("影子库不允许符号链接")
        existed = path.exists()
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            _migrate_day_accounts(conn)
            conn.commit()
            if os.name == "posix":
                os.chmod(path, 0o600)
        except Exception:
            conn.close()
            raise
        if not existed and os.name == "posix":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        return cls(conn, path)

    def close(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass

    @contextmanager
    def transaction(self):
        if self._in_tx:
            yield self
            return
        self._in_tx = True
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            yield self
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            self._in_tx = False

    # ── 帧幂等/冲突/过期 ───────────────────────────────────────────────
    def classify_frame(self, frame: dict) -> tuple[str, dict]:
        frame_id = str(frame.get("frame_id") or "")
        row = self.conn.execute(
            "SELECT * FROM shadow_frames WHERE frame_id = ?", (frame_id,)
        ).fetchone()
        if row is not None:
            existing_digest = str(row["input_digest"] or "")
            incoming_digest = str(frame.get("input_digest") or "")
            if existing_digest and incoming_digest \
                    and existing_digest != incoming_digest:
                return "conflict", dict(row)
            return "duplicate", dict(row)
        scope_id = str(frame.get("scope_id") or "")
        trade_date = str(frame.get("trade_date") or "")
        slot_ms = int(frame.get("slot_ms") or 0)
        frame_kind = str(frame.get("frame_kind") or "decision")
        slot_row = self.conn.execute(
            "SELECT * FROM shadow_frames WHERE scope_id = ? AND trade_date = ? "
            "AND slot_ms = ? AND frame_kind = ?",
            (scope_id, trade_date, slot_ms, frame_kind),
        ).fetchone()
        if slot_row is not None:
            if str(slot_row["frame_id"]) != frame_id:
                return "conflict", dict(slot_row)
            return "duplicate", dict(slot_row)
        # 过期/回退：仅与已成功应用帧比较
        last = self.conn.execute(
            "SELECT MAX(last_applied_as_of_ms) AS m FROM shadow_accounts_state "
            "WHERE scope_id = ?", (scope_id,)).fetchone()
        last_as_of = int(last["m"]) if last and last["m"] is not None else 0
        day_row = self.conn.execute(
            "SELECT MAX(trade_date) AS d FROM shadow_frames WHERE scope_id = ? "
            "AND status = 'applied'", (scope_id,)).fetchone()
        last_day = str(day_row["d"]) if day_row and day_row["d"] else ""
        as_of_ms = int(frame.get("as_of_ms") or 0)
        if (last_as_of and as_of_ms < last_as_of) or (last_day and trade_date < last_day):
            return "stale", {"last_as_of_ms": last_as_of,
                             "last_trade_date": last_day}
        return "new", {}

    def mark_duplicate(self, frame_id: str) -> None:
        self.conn.execute(
            "UPDATE shadow_frames SET duplicate_count = duplicate_count + 1 "
            "WHERE frame_id = ?", (frame_id,))

    def insert_frame(self, frame: dict, *, status: str, valid_sample: bool,
                     pool_state: str, pool_complete: bool,
                     degraded: list | None = None) -> None:
        ctx = frame.get("candidate_context") or {}
        source = frame.get("candidate_source") or {}
        self.conn.execute(
            "INSERT OR IGNORE INTO shadow_frames("
            "frame_id, scope_id, run_id, trade_date, slot_ms, frame_kind, "
            "as_of_ms, phase, window, status, pool_state, pool_complete, "
            "valid_sample, candidate_source_date, candidate_source_created_at, "
            "candidate_source_flags, input_digest, degraded_json, actual_a_json, "
            "processed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                frame.get("frame_id"), frame.get("scope_id"), frame.get("run_id"),
                frame.get("trade_date"), frame.get("slot_ms"), frame.get("frame_kind"),
                frame.get("as_of_ms"), frame.get("phase"), frame.get("window"),
                status, pool_state, 1 if pool_complete else 0,
                1 if valid_sample else 0, source.get("date"), source.get("created_at"),
                json.dumps(scrub_sensitive(source or {}), ensure_ascii=False,
                        sort_keys=True),
                frame.get("input_digest"),
                json.dumps(scrub_sensitive(degraded or []), ensure_ascii=False),
                json.dumps(sanitize_actual_a(frame.get("actual_a") or {}),
                           ensure_ascii=False),
                _utc_now(),
            ),
        )

    # ── scope / run / day / meta ───────────────────────────────────────
    def ensure_scope(self, *, scope_id: str, account_key: str,
                     target_identity_digest: str, program_identity_digest: str,
                     target_identity_json: dict, effective_cfg_digest: str,
                     shadow_program_version: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO shadow_scopes(scope_id, account_key, "
            "target_identity_digest, program_identity_digest, target_identity_json, "
            "effective_cfg_digest, shadow_program_version, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (scope_id, account_key, target_identity_digest,
             program_identity_digest,
             json.dumps(json_safe(target_identity_json), ensure_ascii=False,
                        sort_keys=True),
             effective_cfg_digest, shadow_program_version, _utc_now()),
        )

    def get_meta(self, key: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT value FROM shadow_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO shadow_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))

    def start_run(self, *, run_id: str, scope_id: str, account_key: str,
                  trade_date: str, source: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO shadow_runs(run_id, scope_id, account_key, "
            "trade_date, source, started_at, status) VALUES (?,?,?,?,?,?,?)",
            (run_id, scope_id, account_key, trade_date, source,
             _utc_now(), "running"))

    def finish_run(self, run_id: str, *, status: str, close_reason: str = "",
                   last_as_of_ms: int = 0, health_json: Optional[dict] = None) -> None:
        self.conn.execute(
            "UPDATE shadow_runs SET ended_at = ?, status = ?, close_reason = ?, "
            "last_as_of_ms = ?, health_json = ? WHERE run_id = ?",
            (_utc_now(), status, close_reason, int(last_as_of_ms),
             json.dumps(json_safe(health_json or {}), ensure_ascii=False), run_id))

    def ensure_day(self, scope_id: str, trade_date: str, first_as_of_ms: int) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO shadow_days(scope_id, trade_date, "
            "first_as_of_ms, last_as_of_ms, status, started_mid_day, degraded_json) "
            "VALUES (?,?,?,?,?,?,?)",
            (scope_id, trade_date, int(first_as_of_ms), int(first_as_of_ms),
             "open", 0, "[]"))

    def update_day(self, scope_id: str, trade_date: str, *,
                   last_as_of_ms: Optional[int] = None, status: Optional[str] = None,
                   started_mid_day: Optional[bool] = None,
                   closed_at: Optional[str] = None,
                   degraded: Optional[list] = None) -> None:
        sets = []
        params: list[Any] = []
        if last_as_of_ms is not None:
            sets.append("last_as_of_ms = MAX(COALESCE(last_as_of_ms, 0), ?)")
            params.append(int(last_as_of_ms))
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if started_mid_day is not None:
            sets.append("started_mid_day = ?")
            params.append(1 if started_mid_day else 0)
        if closed_at is not None:
            sets.append("closed_at = ?")
            params.append(closed_at)
        if degraded is not None:
            sets.append("degraded_json = ?")
            params.append(json.dumps(json_safe(degraded), ensure_ascii=False))
        if not sets:
            return
        params.extend([scope_id, trade_date])
        self.conn.execute(
            f"UPDATE shadow_days SET {', '.join(sets)} "
            "WHERE scope_id = ? AND trade_date = ?", params)

    def day_row(self, scope_id: str, trade_date: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM shadow_days WHERE scope_id = ? AND trade_date = ?",
            (scope_id, trade_date)).fetchone()
        return dict(row) if row else None

    # ── 账户状态/决策/委托/成交/持仓/净值/日汇总 ───────────────────────
    def load_account_state(self, scope_id: str, account_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM shadow_accounts_state WHERE scope_id = ? AND account_id = ?",
            (scope_id, account_id)).fetchone()
        return dict(row) if row else None

    def save_account_state(self, *, scope_id: str, account_id: str,
                           trade_date: str, state_json: dict,
                           last_applied_as_of_ms: int, last_frame_id: str) -> None:
        self.conn.execute(
            "INSERT INTO shadow_accounts_state(scope_id, account_id, trade_date, "
            "state_json, last_applied_as_of_ms, last_frame_id, updated_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(scope_id, account_id) DO UPDATE SET "
            "trade_date=excluded.trade_date, state_json=excluded.state_json, "
            "last_applied_as_of_ms=excluded.last_applied_as_of_ms, "
            "last_frame_id=excluded.last_frame_id, updated_at=excluded.updated_at",
            (scope_id, account_id, trade_date,
             json.dumps(json_safe(state_json), ensure_ascii=False),
             int(last_applied_as_of_ms), last_frame_id, _utc_now()))

    def mark_decisions_invalid(self, scope_id: str, frame_id: str,
                               account_id: str) -> None:
        self.conn.execute(
            "UPDATE shadow_decisions SET valid_sample = 0 WHERE scope_id = ? "
            "AND frame_id = ? AND account_id = ?",
            (scope_id, frame_id, account_id))

    def insert_decision(self, *, scope_id: str, account_id: str, frame_id: str,
                        trade_date: str, as_of_ms: int, code: str, name: str,
                        side: str, stage: str, raw_reason_code: str,
                        raw_signal_json: dict, variant_action: str,
                        variant_reason_code: str, condition_evidence_json: dict,
                        selected: bool, rank_components_json: dict | None,
                        position_pct, qty, result_status: str,
                        restricted_reason: str, valid_sample: bool,
                        candidate_source_date, candidate_source_created_at) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO shadow_decisions(scope_id, account_id, frame_id, "
            "trade_date, as_of_ms, code, name, side, stage, raw_reason_code, "
            "raw_signal_json, variant_action, variant_reason_code, "
            "condition_evidence_json, selected, rank_components_json, position_pct, "
            "qty, result_status, restricted_reason, valid_sample, "
            "candidate_source_date, candidate_source_created_at, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (scope_id, account_id, frame_id, trade_date, int(as_of_ms), code,
             name, side, stage, raw_reason_code,
             json.dumps(scrub_sensitive(raw_signal_json), ensure_ascii=False),
             variant_action, variant_reason_code,
             json.dumps(scrub_sensitive(condition_evidence_json), ensure_ascii=False),
             1 if selected else 0,
             json.dumps(scrub_sensitive(rank_components_json or {}),
                        ensure_ascii=False),
             position_pct, qty, result_status, restricted_reason,
             1 if valid_sample else 0, candidate_source_date,
             candidate_source_created_at, _utc_now()))

    def upsert_order(self, *, scope_id: str, account_id: str, frame_id: str,
                     trade_date: str, decision_ts: int, code: str, side: str,
                     leg: str, qty: int, planned_qty: int, ref_price,
                     reason_code: str, reason_text: str, variant_action: str,
                     status: str = "pending", restricted_reason: str = "",
                     metadata: Optional[dict] = None) -> int:
        existing = self.conn.execute(
            "SELECT order_id FROM shadow_orders WHERE scope_id = ? AND account_id = ? "
            "AND trade_date = ? AND decision_ts = ? AND code = ? AND side = ? AND leg = ?",
            (scope_id, account_id, trade_date, int(decision_ts), code, side, leg),
        ).fetchone()
        if existing is not None:
            return int(existing["order_id"])
        cur = self.conn.execute(
            "INSERT INTO shadow_orders(scope_id, account_id, frame_id, trade_date, "
            "decision_ts, code, side, leg, qty, planned_qty, ref_price, "
            "reason_code, reason_text, variant_action, status, created_at, "
            "updated_at, restricted_reason, metadata_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (scope_id, account_id, frame_id, trade_date, int(decision_ts), code,
             side, leg, int(qty), int(planned_qty), ref_price, reason_code,
             reason_text[:512], variant_action, status, _utc_now(), _utc_now(),
             restricted_reason, json.dumps(json_safe(metadata or {}),
                                           ensure_ascii=False)),
        )
        return int(cur.lastrowid)

    def update_order(self, order_id: int, *, status: str,
                     executed_bar_ts: Optional[int] = None,
                     restricted_reason: str = "",
                     metadata: Optional[dict] = None) -> None:
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status, _utc_now()]
        if executed_bar_ts is not None:
            sets.append("executed_bar_ts = ?")
            params.append(int(executed_bar_ts))
        if restricted_reason:
            sets.append("restricted_reason = ?")
            params.append(restricted_reason[:256])
        if metadata is not None:
            sets.append("metadata_json = ?")
            params.append(json.dumps(json_safe(metadata), ensure_ascii=False))
        params.append(int(order_id))
        self.conn.execute(
            f"UPDATE shadow_orders SET {', '.join(sets)} WHERE order_id = ?", params)

    def order_id_for(self, *, scope_id: str, account_id: str, trade_date: str,
                     decision_ts: int, code: str, side: str, leg: str) -> Optional[int]:
        row = self.conn.execute(
            "SELECT order_id FROM shadow_orders WHERE scope_id = ? AND account_id = ? "
            "AND trade_date = ? AND decision_ts = ? AND code = ? AND side = ? AND leg = ?",
            (scope_id, account_id, trade_date, int(decision_ts), code, side, leg),
        ).fetchone()
        return int(row["order_id"]) if row else None

    def insert_fill(self, *, order_id: int, scope_id: str, account_id: str,
                    trade_date: str, code: str, side: str, leg: str, qty: int,
                    price: float, raw_price: float, amount: float,
                    commission: float, stamp_tax: float, fee_total: float,
                    realized_pnl: float, executed_bar_ts: int,
                    bar_start_ts: int, observed_at_ms: int, delay_ms: int) -> Optional[int]:
        exists = self.conn.execute(
            "SELECT fill_id FROM shadow_fills WHERE order_id = ? AND "
            "executed_bar_ts = ? AND qty = ?",
            (int(order_id), int(executed_bar_ts), int(qty))).fetchone()
        if exists is not None:
            return None
        cur = self.conn.execute(
            "INSERT INTO shadow_fills(order_id, scope_id, account_id, trade_date, "
            "code, side, leg, qty, price, raw_price, amount, commission, "
            "stamp_tax, fee_total, realized_pnl, executed_bar_ts, bar_start_ts, "
            "observed_at_ms, delay_ms, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(order_id), scope_id, account_id, trade_date, code, side, leg,
             int(qty), float(price), float(raw_price), float(amount),
             float(commission), float(stamp_tax), float(fee_total),
             float(realized_pnl), int(executed_bar_ts), int(bar_start_ts),
             int(observed_at_ms), int(delay_ms), _utc_now()),
        )
        return int(cur.lastrowid)

    def open_position(self, *, scope_id: str, account_id: str, code: str,
                      name: str, entry_order_id: Optional[int],
                      entry_fill_id: Optional[int], entry_date: str,
                      entry_ts: int, qty_opened: int, entry_price: float,
                      cost_basis: float, highest_price: float,
                      highest_return: float, strategy_ref_digest: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO shadow_positions(scope_id, account_id, code, name, "
            "entry_order_id, entry_fill_id, entry_date, entry_ts, qty_opened, "
            "qty_remaining, entry_price, cost_basis, highest_price, "
            "highest_return, took_profit_half, strategy_ref_digest, state, "
            "realized_pnl, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (scope_id, account_id, code, name, entry_order_id, entry_fill_id,
             entry_date, int(entry_ts), int(qty_opened), int(qty_opened),
             float(entry_price), float(cost_basis), float(highest_price),
             float(highest_return), 0, strategy_ref_digest, "open", 0.0,
             _utc_now()),
        )
        return int(cur.lastrowid)

    def update_open_position(self, *, scope_id: str, account_id: str, code: str,
                             qty_remaining: int, cost_basis: float,
                             highest_price: float, highest_return: float,
                             took_profit_half: bool, realized_pnl: float,
                             exit_date: Optional[str] = None,
                             exit_reason_code: str = "", state: str = "open",
                             closed_at: Optional[str] = None) -> None:
        row = self.conn.execute(
            "SELECT id FROM shadow_positions WHERE scope_id = ? AND account_id = ? "
            "AND code = ? AND state = 'open' ORDER BY id DESC LIMIT 1",
            (scope_id, account_id, code)).fetchone()
        if row is None:
            return
        sets = ["qty_remaining = ?", "cost_basis = ?", "highest_price = ?",
                "highest_return = ?", "took_profit_half = ?", "realized_pnl = ?",
                "state = ?", "updated_at = ?"]
        params: list[Any] = [int(qty_remaining), float(cost_basis),
                             float(highest_price), float(highest_return),
                             1 if took_profit_half else 0, float(realized_pnl),
                             state, _utc_now()]
        if exit_date is not None:
            sets.append("exit_date = ?")
            params.append(exit_date)
        if exit_reason_code:
            sets.append("exit_reason_code = ?")
            params.append(exit_reason_code[:128])
        if closed_at is not None:
            sets.append("closed_at = ?")
            params.append(closed_at)
        params.append(int(row["id"]))
        self.conn.execute(
            f"UPDATE shadow_positions SET {', '.join(sets)} WHERE id = ?", params)

    def get_open_position(self, scope_id: str, account_id: str,
                          code: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM shadow_positions WHERE scope_id = ? AND account_id = ? "
            "AND code = ? AND state = 'open' ORDER BY id DESC LIMIT 1",
            (scope_id, account_id, code)).fetchone()
        return dict(row) if row else None

    def previous_open_days(self, scope_id: str, trade_date: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM shadow_days WHERE scope_id = ? AND trade_date < ? "
            "AND status != 'closed' ORDER BY trade_date ASC",
            (scope_id, trade_date)).fetchall()
        return [dict(r) for r in rows]

    def day_accounts_row(self, scope_id: str, account_id: str,
                         trade_date: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM shadow_day_accounts WHERE scope_id = ? AND "
            "account_id = ? AND trade_date = ?",
            (scope_id, account_id, trade_date)).fetchone()
        return dict(row) if row else None

    def day_accounts_history(self, scope_id: str, account_id: str,
                             *, before_day: Optional[str] = None) -> list[dict]:
        if before_day is None:
            rows = self.conn.execute(
                "SELECT * FROM shadow_day_accounts WHERE scope_id = ? AND "
                "account_id = ? ORDER BY trade_date ASC",
                (scope_id, account_id)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM shadow_day_accounts WHERE scope_id = ? AND "
                "account_id = ? AND trade_date < ? ORDER BY trade_date ASC",
                (scope_id, account_id, before_day)).fetchall()
        return [dict(r) for r in rows]

    def insert_equity(self, *, scope_id: str, account_id: str, frame_id: str,
                      trade_date: str, as_of_ms: int, cash: float,
                      market_value: float, equity: float, peak_equity: float,
                      drawdown_pct: float, cumulative_return_pct: float) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO shadow_equity(scope_id, account_id, frame_id, "
            "trade_date, as_of_ms, cash, market_value, equity, peak_equity, "
            "drawdown_pct, cumulative_return_pct) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (scope_id, account_id, frame_id, trade_date, int(as_of_ms),
             float(cash), float(market_value), float(equity), float(peak_equity),
             float(drawdown_pct), float(cumulative_return_pct)))

    def upsert_day_account(self, *, scope_id: str, account_id: str,
                           trade_date: str, **fields: Any) -> None:
        allowed = (
            "started_mid_day", "status", "valid_sample", "open_equity",
            "close_equity", "peak_equity", "day_return_pct",
            "cumulative_return_pct", "max_drawdown_pct", "fees_paid",
            "realized_pnl", "trade_count", "fill_count",
            "degraded_codes_json", "candidate_source_dates_json",
            "candidate_write_times_json", "closed_at",
            "day_return_status", "day_return_reason", "prev_close_date",
            "prev_close_equity", "close_valid", "day_complete",
            "intraday_peak_equity", "intraday_max_drawdown_pct",
            "missing_marks", "baseline_usable", "baseline_reason",
        )
        row = self.conn.execute(
            "SELECT * FROM shadow_day_accounts WHERE scope_id = ? AND "
            "account_id = ? AND trade_date = ?",
            (scope_id, account_id, trade_date)).fetchone()
        clean = {}
        for key in allowed:
            if key in fields:
                value = fields[key]
                if key in ("degraded_codes_json", "candidate_source_dates_json",
                           "candidate_write_times_json") and not isinstance(value, str):
                    value = json.dumps(json_safe(value), ensure_ascii=False)
                if key in ("started_mid_day", "valid_sample", "close_valid",
                           "day_complete", "missing_marks", "baseline_usable") and value is not None:
                    value = 1 if value else 0
                clean[key] = value
        if row is None:
            clean.setdefault("started_mid_day", 0)
            clean.setdefault("valid_sample", 0)
            clean.setdefault("degraded_codes_json", "[]")
            clean.setdefault("candidate_source_dates_json", "[]")
            clean.setdefault("candidate_write_times_json", "[]")
            keys = ["scope_id", "account_id", "trade_date"] + list(clean)
            vals = [scope_id, account_id, trade_date] + list(clean.values())
            self.conn.execute(
                f"INSERT INTO shadow_day_accounts({', '.join(keys)}) VALUES "
                f"({','.join('?' for _ in keys)})", vals)
        elif clean:
            sets = ", ".join(f"{key} = ?" for key in clean)
            self.conn.execute(
                f"UPDATE shadow_day_accounts SET {sets} WHERE scope_id = ? AND "
                "account_id = ? AND trade_date = ?",
                list(clean.values()) + [scope_id, account_id, trade_date])

    def insert_actual_a_observation(self, *, scope_id: str, frame_id: str,
                                    trade_date: str, as_of_ms: int,
                                    broker_confirmed: bool, identity_ok: bool,
                                    simulation_ok: bool, refresh_error: str,
                                    nav, risk_equity, available_cash,
                                    positions_count, peak_equity, flow_status,
                                    flow_block_reason, cum_inout,
                                    baseline_equity, baseline_at,
                                    observation_return_pct, drawdown_pct,
                                    series_status: str,
                                    degraded_reason: str) -> None:
        self.conn.execute(
            "INSERT INTO shadow_actual_a_observations(scope_id, frame_id, "
            "trade_date, as_of_ms, broker_confirmed, identity_ok, simulation_ok, "
            "refresh_error, nav, risk_equity, available_cash, positions_count, "
            "peak_equity, flow_status, flow_block_reason, cum_inout, "
            "baseline_equity, baseline_at, observation_return_pct, drawdown_pct, "
            "series_status, degraded_reason, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (scope_id, frame_id, trade_date, int(as_of_ms),
             1 if broker_confirmed else 0, 1 if identity_ok else 0,
             1 if simulation_ok else 0, str(refresh_error or "")[:128], nav,
             risk_equity, available_cash, positions_count, peak_equity,
             flow_status, flow_block_reason, cum_inout, baseline_equity,
             baseline_at, observation_return_pct, drawdown_pct, series_status,
             degraded_reason, _utc_now()))

    def insert_degradation(self, *, scope_id: str, run_id: str, trade_date: str,
                           as_of_ms: int, account_id: str, stage: str,
                           code: str, reason_code: str,
                           valid_sample_effect: bool, detail: Optional[dict] = None) -> None:
        self.conn.execute(
            "INSERT INTO shadow_degradations(scope_id, run_id, trade_date, "
            "as_of_ms, account_id, stage, code, reason_code, "
            "valid_sample_effect, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (scope_id, run_id, trade_date, int(as_of_ms), account_id or "",
             stage or "", code or "", reason_code or "",
             1 if valid_sample_effect else 0,
             json.dumps(scrub_sensitive(detail or {}), ensure_ascii=False),
             _utc_now()))
