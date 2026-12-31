"""数据资产独立库（assets.db）持久化门面。

与 dragon.db 物理隔离：原始数据资产不可再生（prep 采集、auction 当日竞价），
算法结果可重算，均独立存库，避免与可重算的扫描产物同生命周期。

表职责：
  - ``prep_assets``       盘后复盘原始资产（UNIQUE(trade_date, asset_type)）
  - ``auction_assets``    集合竞价原始资产（UNIQUE(trade_date, code)）：
                          ``items_json`` 盘口明细 + ``quote_json`` 行情快照
  - ``prep_snapshots``    盘后复盘计算结果（UNIQUE(trade_date, source)）
  - ``auction_snapshots`` 竞价强度计算结果（UNIQUE(trade_date, code, source)），
                          由 ``auction`` 采集/``auction --recompute`` 写入。
  - ``dragons``           ``dragon.db.dragons_v2`` 的全量镜像（列 schema 一致），
                          由存储门面锁外 best-effort 双写 + ``assets backfill-dragons``
                          回填；权威仍是 dragon.db，本表供 prep / review-account /
                          buy / sell / auction 的候选池读取。
  - ``factor_values`` / ``factor_registry`` / ``factor_build_runs`` /
    ``factor_sector_snapshots`` / ``factor_model_snapshots``
                          因子层五表（DDL 亦在本库 ``schema.py``），**SQL 仓储归**
                          ``infra/factor/sql.py``，领域门面归 ``infra/factor/storage.py``；
                          本模块只负责连接/建表/事务原语，不含因子语义。
  - ``fin_observed_snapshots`` / ``fin_report_files`` / ``fin_report_records`` /
    ``fin_field_calibrations`` / ``fin_xdxr_records``
                          财务原始链路五表，**SQL 仓储归**
                          ``infra/factor/finance_store.py``；同样只由 infra 层直接访问。

> 依赖方向：``infra.assets`` 是叶子，**不 import** ``infra.factor``；因子/财务
> SQL 反向依赖本模块的 ``_connect`` / ``_ensure_schema`` / ``_lock``。

设计要点（沿用原 prep.db 门面约定）：
  - 独立 ``_connect/_ensure_schema/_lock``（WAL + busy_timeout + 每操作独立连接 +
    操作内建 schema），不做 import 时建库——测试 patch ``infra.assets.db._connect``
    即可完全隔离。
  - 原始资产表 UPSERT 幂等；prep 采集段经 ``save_prep_assets`` 单事务批量写入
    （含 collection_report），ON CONFLICT 同时刷新 created_at（语义=最后采集时间）。
  - JSON 序列化统一 ``allow_nan=False`` + ``sort_keys=True``（重算确定性 + 尽早暴露 NaN）。

schema 升级（``_COLUMN_MIGRATIONS``）：
  - 旧库缺 ``auction_assets.quote_json`` 时，**写路径**首次访问自动
    ``ALTER TABLE ADD COLUMN``（幂等；跨进程 duplicate column 竞态会复查后视为成功）。
  - **读路径不执行列迁移（不 ALTER 既有表）**：探测列是否存在，缺列时以 ``NULL``
    读取（``quote=None``），因此在只读文件系统/并发读时不会因补列失败而报错。
    （``BASE_SCHEMA`` 的 ``CREATE TABLE IF NOT EXISTS`` 与 WAL PRAGMA 仍会执行。）
  - ``_REQUIRED_COLUMNS`` 只含核心列（wrong-DB 识别）；写路径迁移后再用
    ``_WRITE_REQUIRED_COLUMNS``（含 ``quote_json``）断言补列完整性。

``auction_assets.quote_json`` 契约：``Quote``（dragon_quant/models/types.py）的
JSON 序列化（snake_case 全字段），非有限浮点清洗为 ``null``；无行情时为 ``NULL``。
它是「快照 = 原始资产纯函数」的输入之一：``--recompute`` 只读该列，绝不触网。

``auction_snapshots.analysis_json`` 契约（写入者必须遵循，不得另立字段）::

    {
      "version": "1",              # 结果 schema 版本
      "code": "600172",
      "is_weak": false,
      "strength": 72.5,
      "direction": "bull",         # bull / bear / neutral
      "level": "强",                # 强 / 中 / 弱
      "dims": {
        "direction": {"dim": "direction", "score": 70.0, "weight": 0.25, "details": {}},
        "supply":    {"dim": "supply",    "score": 80.0, "weight": 0.30, "details": {}},
        "vol_price": {"dim": "vol_price", "score": 65.0, "weight": 0.25, "details": {}},
        "tail_grab": {"dim": "tail_grab", "score": 60.0, "weight": 0.20, "details": {}}
      },
      "reject_reason": null,
      "unverified": true,
      "rank": 1
    }

即 ``AuctionVerdict``（review_account/auction/types.py）的序列化；``source`` 列记录
算法/口径血缘（默认 ``v2``）。
"""

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import timedelta, timezone
from pathlib import Path
from typing import Literal, Optional, overload

from dragon_quant.infra.assets.schema import (
    BASE_SCHEMA,
    COORDINATION_SCHEMA,
    _COLUMN_MIGRATIONS,
    _REQUIRED_COLUMNS,
    _WRITE_REQUIRED_COLUMNS,
)
from dragon_quant.infra.storage.paths import ASSETS_DB_PATH

_lock = threading.Lock()


class AssetsDbSchemaError(RuntimeError):
    """assets.db 已有同名表但列形状不兼容（通常是误放了旧库文件）。"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


@overload
def _connect(create: Literal[True] = True, path=None) -> sqlite3.Connection: ...
@overload
def _connect(create: Literal[False], path=None) -> Optional[sqlite3.Connection]: ...
@overload
def _connect(create: bool = True, path=None) -> Optional[sqlite3.Connection]: ...
def _connect(create: bool = True, path=None) -> Optional[sqlite3.Connection]:
    """打开 assets.db。

    ``create=False`` 用于只读路径：库文件不存在时返回 None，绝不因查询而建库
    （避免 CLI 查询/测试在数据目录落下空库）。

    ``path`` 为 None 时才读模块级 ``ASSETS_DB_PATH``；显式传入用于
    ``assets pull --target-dir`` 与测试隔离（路径在调用期解析）。
    """
    db_path = ASSETS_DB_PATH if path is None else path
    if not create and not Path(db_path).exists():
        return None
    if create:
        if path is None:
            # 默认库：首次真实写访问才建数据根 + 子目录（B1 惰性初始化）。
            from dragon_quant.infra.storage.paths import ensure_data_dirs

            ensure_data_dirs()
        else:
            # 显式路径（--target-dir / 测试隔离）：只建目标父目录，不碰主数据根。
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    # 跨进程（prep/auction 定时任务重叠）可能出现短暂 BUSY，交由 SQLite 等待吸收。
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _connect_readonly(path=None) -> Optional[sqlite3.Connection]:
    """纯只读连接（``mode=ro``）：不执行 WAL PRAGMA、不建库/建表/建 sidecar。

    供 dry-run / 审计计数 / 盘前只读上下文使用；写路径仍走 :func:`_connect`。
    缺表 / 锁等待由调用方（或 Adapter）捕获 ``sqlite3.Error``，绝不自动建表。

    WAL 回退：SQLite 只有在 ``-shm`` 存在时才能用 ``mode=ro`` 打开 WAL 库；
    干净的库（已 checkpoint、sidecar 被移除或为 0 字节）会报
    ``unable to open database file``。此时若 ``-wal`` 不存在或为 0 字节，
    用 ``immutable=1`` 只读打开（没有未 checkpoint 的事务可丢，且不建 sidecar）；
    若 ``-wal`` 非空则无法安全只读，原样抛错交由 Adapter 降级。
    """

    db_path = ASSETS_DB_PATH if path is None else path
    if not Path(db_path).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        conn = None
    if conn is not None:
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("SELECT 1")      # sqlite3 连接是惰性的：强制真实打开
            return conn
        except sqlite3.OperationalError:
            conn.close()
    wal = Path(f"{db_path}-wal")
    if wal.exists() and wal.stat().st_size:
        raise sqlite3.OperationalError("unable to open database file")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("SELECT 1")
    return conn


def _assert_schema_shape(conn: sqlite3.Connection, full: bool = False):
    required_map = _WRITE_REQUIRED_COLUMNS if full else _REQUIRED_COLUMNS
    for table, required in required_map.items():
        missing = [c for c in required if c not in _columns(conn, table)]
        if missing:
            raise AssetsDbSchemaError(
                f"assets.db schema mismatch: table {table} missing columns {missing}. "
                "若该文件是从旧 dragon.db/prep.db 手工复制而来，请改用正确路径或删除后重建。"
            )


def _apply_column_migrations(conn: sqlite3.Connection):
    """幂等补列；跨进程竞态的 duplicate column 复查后视为成功。"""
    for table, columns in _COLUMN_MIGRATIONS.items():
        for name, decl in columns:
            if name in _columns(conn, table):
                continue
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError:
                if name not in _columns(conn, table):
                    raise


def _ensure_schema(conn: sqlite3.Connection, migrate: bool = True):
    """建表 + 可选迁移 + 形状断言。

    ``migrate=True`` 仅用于写路径：旧库在此补列，随后按写入契约做全量断言。
    ``migrate=False`` 用于读路径：不执行列迁移（不 ALTER 既有表；建表/WAL PRAGMA
    仍执行），缺列由调用方按 NULL 兼容读取。
    """
    conn.executescript(BASE_SCHEMA)
    # 先做核心形状断言：误放的旧 dragon.db/prep.db 在此直接拦截，
    # 绝不先对错误库执行 ALTER。合法旧库通过后再补列并做 full 断言。
    _assert_schema_shape(conn, full=False)
    if migrate:
        # 运行协调表（auction_runs）只在写路径惰性建表，旧库只读命中零 DDL。
        conn.executescript(COORDINATION_SCHEMA)
        _apply_column_migrations(conn)
        _assert_schema_shape(conn, full=True)
    conn.commit()


def _dumps(payload) -> str:
    """统一序列化：NaN 早暴露、键序稳定（--recompute 字节级确定性）。"""
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True)


def _assets_resource_root(db_path=None):
    """实际存储根（路径别名/--target-dir/测试目录归一）：assets.db 所在目录。"""
    if db_path is not None:
        return Path(db_path).expanduser().parent
    from dragon_quant.infra.storage import paths as storage_paths

    return Path(storage_paths.DATA_DIR)


def _run_timestamp() -> str:
    from dragon_quant.infra import clock

    return clock.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def _prep_lock(trade_date: str, db_path=None):
    from dragon_quant.infra.storage.resource_locks import resource_lock

    return resource_lock("prep", trade_date, root=_assets_resource_root(db_path))


def _prep_input_lock(trade_date: str, db_path=None, *, shared: bool = False):
    from dragon_quant.infra.storage.resource_locks import resource_lock

    return resource_lock("prep_input", trade_date, shared=shared,
                         root=_assets_resource_root(db_path))


def _request_prep_dependency_dates(request) -> set[str]:
    """从批次请求 json 提取依赖的 prep 日期（含旧嵌套 prep_lineage 格式）。"""
    if not isinstance(request, dict):
        return set()
    dates: set[str] = set()
    for key in ("prep_snapshot_date", "prep_dependency_date"):
        value = request.get(key)
        if isinstance(value, str) and value:
            dates.add(value)
    lineage = request.get("prep_lineage")
    if isinstance(lineage, dict):
        for key in ("prep_snapshot_date", "prep_dependency_date"):
            value = lineage.get(key)
            if isinstance(value, str) and value:
                dates.add(value)
    return dates


def invalidate_auction_evidence_for_prep_dates_conn(
        conn: sqlite3.Connection, prep_dates, *, source: str = "v2",
        reason: str = "prep_snapshots_deleted", now: Optional[str] = None) -> int:
    """在调用方既有事务内使依赖被删 prep 日期的竞价批次失效（旧库无表兼容）。

    仅按 request_json 中的 prep_snapshot_date/prep_dependency_date 精确命中，不动
    非依赖批次；不提交/回滚事务（由调用方保证与 prep_snapshots 删除同事务）。
    """
    dates = {str(day) for day in (prep_dates or ()) if day}
    if not dates:
        return 0
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'auction_runs'"
    ).fetchone()
    if not exists:
        return 0
    stamp = now or _run_timestamp()
    rows = conn.execute(
        "SELECT id, request_json FROM auction_runs "
        "WHERE source = ? AND invalidated_at IS NULL", (source,),
    ).fetchall()
    matched = []
    for run_id, request_json in rows:
        request = _json_or_default(request_json, {}) or {}
        if _request_prep_dependency_dates(request) & dates:
            matched.append(run_id)
    for run_id in matched:
        conn.execute(
            "UPDATE auction_runs SET invalidated_at = ?, "
            "invalidated_reason = ?, "
            "updated_at = datetime('now','localtime') WHERE id = ?",
            (stamp, reason, run_id),
        )
    return len(matched)


def _auction_lock(trade_date: str, db_path=None):
    from dragon_quant.infra.storage.resource_locks import resource_lock

    return resource_lock("auction_v2", trade_date,
                         root=_assets_resource_root(db_path))


def _derived_guard_shared(db_path=None):
    from dragon_quant.infra.storage.resource_locks import resource_lock

    return resource_lock("derived_guard", "global", shared=True,
                         root=_assets_resource_root(db_path))


def _json_or_default(text, default):
    if text is None:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


# ─── auction 批次证据（本地运行协调；不进入同步）────────────────────────────

_AUCTION_RUN_COLUMNS = (
    "id", "batch_id", "trade_date", "source", "mode", "request_key",
    "request_json", "input_digest", "status", "candidate_codes_json",
    "candidate_count", "saved_json", "saved_count", "empty_json",
    "empty_count", "failed_json", "failed_count", "quote_missing_json",
    "quote_missing_count", "failure_json", "snapshot_saved_count",
    "snapshot_ok", "snapshot_digest", "publish_error", "empty_pool",
    "exit_code", "result_mode", "result_payload_json", "render_names_json",
    "warnings_json", "started_at", "finished_at", "invalidated_at",
    "invalidated_reason", "created_at", "updated_at",
)


def _auction_run_row(row) -> dict:
    data = dict(zip(_AUCTION_RUN_COLUMNS, row))
    for key in ("request_json", "candidate_codes_json", "saved_json",
                "empty_json", "failed_json", "quote_missing_json",
                "failure_json", "result_payload_json", "render_names_json",
                "warnings_json"):
        if key in data:
            raw = data[key]
            parsed = _json_or_default(raw, None)
            data[key[:-5] if key.endswith("_json") else key] = parsed
    data["snapshot_ok"] = bool(data.get("snapshot_ok"))
    data["empty_pool"] = bool(data.get("empty_pool"))
    data["invalidated"] = bool(data.get("invalidated_at"))
    return data


def auction_snapshot_digest_for_payloads(payloads: dict) -> str:
    """规范化竞价快照摘要（用于批次证据与当前快照一致性核验）。"""
    digest = hashlib.sha256()
    for code in sorted((payloads or {})):
        digest.update(str(code).encode("utf-8"))
        digest.update(b"\t")
        digest.update(_dumps(payloads[code]).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _current_snapshot_digest_conn(conn: sqlite3.Connection, trade_date: str,
                                  source: str = "v2") -> Optional[str]:
    try:
        rows = conn.execute(
            "SELECT code, analysis_json FROM auction_snapshots "
            "WHERE trade_date = ? AND source = ? ORDER BY code",
            (trade_date, source),
        ).fetchall()
    except sqlite3.Error:
        return None
    payloads = {}
    for code, analysis_json in rows:
        parsed, error = _load_json(analysis_json, None)
        if error is not None or not isinstance(parsed, dict):
            return None
        payloads[str(code)] = parsed
    return auction_snapshot_digest_for_payloads(payloads)


def current_auction_snapshot_digest(trade_date: str, source: str = "v2", *,
                                    db_path=None) -> Optional[str]:
    """只读计算当前库内竞价快照摘要；库/表不存在或 JSON 损坏返回 None。"""
    conn = _connect_readonly(path=db_path)
    if conn is None:
        return None
    try:
        return _current_snapshot_digest_conn(conn, trade_date, source)
    finally:
        conn.close()


def _update_auction_run_conn(conn: sqlite3.Connection, batch_id: str,
                             fields: dict) -> None:
    assignments = []
    params: list = []
    json_fields = {
        "candidate_codes": "candidate_codes_json",
        "saved": "saved_json",
        "empty": "empty_json",
        "failed": "failed_json",
        "quote_missing": "quote_missing_json",
        "failure_info": "failure_json",
        "result_payload": "result_payload_json",
        "render_names": "render_names_json",
        "warnings": "warnings_json",
        "request": "request_json",
    }
    for key, value in fields.items():
        column = json_fields.get(key, key)
        if column not in _AUCTION_RUN_COLUMNS:
            continue
        if key in json_fields:
            value = _dumps(value)
        assignments.append(f"{column} = ?")
        params.append(value)
    if not assignments:
        return
    assignments.append("updated_at = datetime('now','localtime')")
    conn.execute(
        f"UPDATE auction_runs SET {', '.join(assignments)} WHERE batch_id = ?",
        (*params, batch_id),
    )


def begin_auction_run(*, trade_date: str, source: str = "v2",
                      mode: str = "collect", request_key: str,
                      request: Optional[dict] = None,
                      input_digest: str = "",
                      candidate_codes: Optional[list] = None,
                      started_at: Optional[str] = None,
                      db_path=None) -> dict:
    """开启新批次：旧 running 标 interrupted、旧完成证据失效，再插入 running。"""
    now = started_at or _run_timestamp()
    batch_id = f"{trade_date}:{source}:{uuid.uuid4().hex}"
    codes = [str(code) for code in (candidate_codes or [])]
    with _lock:
        conn = _connect(path=db_path)
        try:
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE auction_runs SET status = 'interrupted', finished_at = ?, "
                "failure_json = ?, updated_at = datetime('now','localtime') "
                "WHERE trade_date = ? AND source = ? AND status = 'running'",
                (now, _dumps({"reason": "process_interrupted"}),
                 trade_date, source),
            )
            conn.execute(
                "UPDATE auction_runs SET invalidated_at = ?, "
                "invalidated_reason = 'superseded_by_new_run', "
                "updated_at = datetime('now','localtime') "
                "WHERE trade_date = ? AND source = ? AND invalidated_at IS NULL",
                (now, trade_date, source),
            )
            conn.execute(
                "INSERT INTO auction_runs(batch_id, trade_date, source, mode, "
                "request_key, request_json, input_digest, status, "
                "candidate_codes_json, candidate_count, started_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)",
                (batch_id, trade_date, source, mode, request_key,
                 _dumps(request or {}), input_digest, _dumps(codes),
                 len(codes), now),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return {
        "batch_id": batch_id, "trade_date": trade_date, "source": source,
        "mode": mode, "request_key": request_key, "status": "running",
        "candidate_codes": codes, "candidate_count": len(codes),
        "started_at": now,
    }


def finish_auction_run(batch_id: str, *, status: str,
                       candidate_codes=None, saved=None, empty=None,
                       failed=None, quote_missing=None, failure_info=None,
                       snapshot_saved_count: Optional[int] = None,
                       snapshot_ok: Optional[bool] = None,
                       snapshot_digest: Optional[str] = None,
                       publish_error: Optional[str] = None,
                       empty_pool: Optional[bool] = None,
                       exit_code: Optional[int] = None,
                       result_mode: Optional[str] = None,
                       result_payload=None, render_names=None, warnings=None,
                       input_digest: Optional[str] = None,
                       finished_at: Optional[str] = None,
                       db_path=None) -> bool:
    """更新批次终态（非快照发布路径使用；发布路径与快照同事务）。"""
    fields: dict = {
        "status": status,
        "finished_at": finished_at or _run_timestamp(),
    }
    if candidate_codes is not None:
        fields["candidate_codes"] = list(candidate_codes)
        fields["candidate_count"] = len(list(candidate_codes))
    if saved is not None:
        fields["saved"] = list(saved)
        fields["saved_count"] = len(list(saved))
    if empty is not None:
        fields["empty"] = list(empty)
        fields["empty_count"] = len(list(empty))
    if failed is not None:
        fields["failed"] = list(failed)
        fields["failed_count"] = len(list(failed))
    if quote_missing is not None:
        fields["quote_missing"] = list(quote_missing)
        fields["quote_missing_count"] = len(list(quote_missing))
    if failure_info is not None:
        fields["failure_info"] = failure_info
    if snapshot_saved_count is not None:
        fields["snapshot_saved_count"] = int(snapshot_saved_count)
    if snapshot_ok is not None:
        fields["snapshot_ok"] = 1 if snapshot_ok else 0
    if snapshot_digest is not None:
        fields["snapshot_digest"] = snapshot_digest
    if publish_error is not None:
        fields["publish_error"] = publish_error
    if empty_pool is not None:
        fields["empty_pool"] = 1 if empty_pool else 0
    if exit_code is not None:
        fields["exit_code"] = int(exit_code)
    if result_mode is not None:
        fields["result_mode"] = result_mode
    if result_payload is not None:
        fields["result_payload"] = result_payload
    if render_names is not None:
        fields["render_names"] = render_names
    if warnings is not None:
        fields["warnings"] = list(warnings)
    if input_digest is not None:
        fields["input_digest"] = input_digest
    with _lock:
        conn = _connect(path=db_path)
        try:
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            _update_auction_run_conn(conn, batch_id, fields)
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def get_auction_run(batch_id: str, *, readonly: bool = True,
                    db_path=None) -> Optional[dict]:
    if readonly:
        conn = _connect_readonly(path=db_path)
        if conn is None:
            return None
        try:
            row = conn.execute(
                f"SELECT {', '.join(_AUCTION_RUN_COLUMNS)} FROM auction_runs "
                "WHERE batch_id = ?", (batch_id,),
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            conn.close()
    else:
        conn = _connect(create=False, path=db_path)
        if conn is None:
            return None
        try:
            _ensure_schema(conn, migrate=False)
            row = conn.execute(
                f"SELECT {', '.join(_AUCTION_RUN_COLUMNS)} FROM auction_runs "
                "WHERE batch_id = ?", (batch_id,),
            ).fetchone()
        finally:
            conn.close()
    return _auction_run_row(row) if row else None


def latest_auction_run(trade_date: str, source: str = "v2", *,
                       readonly: bool = True, db_path=None) -> Optional[dict]:
    """读取某日最新批次（只读默认，零 DDL/零建库；旧库缺表返回 None）。"""
    if readonly:
        conn = _connect_readonly(path=db_path)
        if conn is None:
            return None
        try:
            row = conn.execute(
                f"SELECT {', '.join(_AUCTION_RUN_COLUMNS)} FROM auction_runs "
                "WHERE trade_date = ? AND source = ? ORDER BY id DESC LIMIT 1",
                (trade_date, source),
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            conn.close()
    else:
        conn = _connect(create=False, path=db_path)
        if conn is None:
            return None
        try:
            _ensure_schema(conn, migrate=False)
            row = conn.execute(
                f"SELECT {', '.join(_AUCTION_RUN_COLUMNS)} FROM auction_runs "
                "WHERE trade_date = ? AND source = ? ORDER BY id DESC LIMIT 1",
                (trade_date, source),
            ).fetchone()
        finally:
            conn.close()
    return _auction_run_row(row) if row else None


def list_auction_runs(trade_date: Optional[str] = None, *,
                      source: Optional[str] = None, status: Optional[str] = None,
                      limit: int = 50, readonly: bool = True,
                      db_path=None) -> list[dict]:
    clauses = []
    params: list = []
    if trade_date is not None:
        clauses.append("trade_date = ?")
        params.append(trade_date)
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (f"SELECT {', '.join(_AUCTION_RUN_COLUMNS)} FROM auction_runs{where} "
           "ORDER BY id DESC LIMIT ?")
    params.append(max(1, int(limit)))
    if readonly:
        conn = _connect_readonly(path=db_path)
        if conn is None:
            return []
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.Error:
            return []
        finally:
            conn.close()
    else:
        conn = _connect(create=False, path=db_path)
        if conn is None:
            return []
        try:
            _ensure_schema(conn, migrate=False)
            rows = conn.execute(sql, tuple(params)).fetchall()
        finally:
            conn.close()
    return [_auction_run_row(row) for row in rows]


def mark_auction_evidence_invalidated(trade_date: Optional[str] = None, *,
                                       source: str = "v2",
                                       reason: str = "invalidated",
                                       db_path=None,
                                       include_prep_dependents: bool = False) -> int:
    """使旧竞价证据失效（重算/强刷/失败/云端恢复）；运行协调表不参与同步。"""
    now = _run_timestamp()
    with _lock:
        conn = _connect(path=db_path)
        try:
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            if include_prep_dependents and trade_date:
                rows = conn.execute(
                    "SELECT id, trade_date, request_json FROM auction_runs "
                    "WHERE source = ? AND invalidated_at IS NULL", (source,),
                ).fetchall()
                matched = []
                for run_id, run_date, request_json in rows:
                    request = _json_or_default(request_json, {}) or {}
                    if (run_date == trade_date
                            or (trade_date in _request_prep_dependency_dates(
                                _json_or_default(request_json, {}) or {}))):
                        matched.append(run_id)
                for run_id in matched:
                    conn.execute(
                        "UPDATE auction_runs SET invalidated_at = ?, "
                        "invalidated_reason = ?, "
                        "updated_at = datetime('now','localtime') WHERE id = ?",
                        (now, reason, run_id),
                    )
                count = len(matched)
            else:
                clauses = ["source = ?", "invalidated_at IS NULL"]
                params: list = [source]
                if trade_date is not None:
                    clauses.append("trade_date = ?")
                    params.append(trade_date)
                cur = conn.execute(
                    "UPDATE auction_runs SET invalidated_at = ?, "
                    "invalidated_reason = ?, "
                    "updated_at = datetime('now','localtime') WHERE "
                    + " AND ".join(clauses),
                    (now, reason, *params),
                )
                count = int(cur.rowcount or 0)
            conn.commit()
            return count
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def get_current_auction_batch(trade_date: str, *, source: str = "v2",
                              request_key: Optional[str] = None,
                              mode: Optional[str] = None,
                              batch_id: Optional[str] = None,
                              db_path=None) -> Optional[dict]:
    """核验某日当前可证明成功的批次；无效/失败/旧库无记录返回 None 或
    含 ``complete=False`` 的说明。只读、零建库、零锁文件。"""
    run = latest_auction_run(trade_date, source, readonly=True, db_path=db_path)
    if run is None:
        return None
    run = dict(run)
    reasons = []
    if run.get("invalidated_at"):
        reasons.append("evidence_invalidated")
    if run.get("status") != "success":
        reasons.append(f"batch_status_{run.get('status')}")
    if request_key is not None and run.get("request_key") != request_key:
        reasons.append("request_mismatch")
    if mode is not None and run.get("mode") != mode:
        reasons.append("mode_mismatch")
    if batch_id is not None and run.get("batch_id") != batch_id:
        reasons.append("batch_mismatch")
    digest = current_auction_snapshot_digest(trade_date, source, db_path=db_path)
    if digest is None:
        reasons.append("snapshot_unreadable_or_missing")
    elif run.get("snapshot_digest") and digest != run.get("snapshot_digest"):
        reasons.append("snapshot_digest_mismatch")
    if run.get("status") == "success" and run.get("failed_count", 0):
        reasons.append("batch_has_failures")
    if run.get("empty_count", 0) or run.get("quote_missing_count", 0):
        reasons.append("batch_incomplete_symbols")
    run["complete"] = not reasons
    run["complete_reasons"] = reasons
    run["current_snapshot_digest"] = digest
    return run


# ─── prep 资产 / 快照 ──────────────────────────────────────────────────────


def _upsert_prep_asset(conn: sqlite3.Connection, trade_date: str,
                       asset_type: str, payload) -> None:
    conn.execute(
        "INSERT INTO prep_assets(trade_date, asset_type, payload_json) VALUES (?, ?, ?) "
        "ON CONFLICT(trade_date, asset_type) DO UPDATE SET "
        "payload_json=excluded.payload_json, "
        "created_at=datetime('now','localtime')",
        (trade_date, asset_type, _dumps(payload)),
    )


def save_prep_assets(trade_date: str, payloads: dict[str, dict],
                     report: Optional[dict] = None) -> None:
    """单事务（BEGIN IMMEDIATE）UPSERT 资产 + 逐条合并 collection_report。

    payloads: {asset_type: payload}（可为部分资产）。
    report:   {asset_type: entry}，**仅本次实际执行的 collector 条目**。非空时在同一事务内
              先读存量 collection_report 再按键合并（未出现的键沿用存量）；空/None → 不触碰
              report 行（整日零采集时原样保留，语义 = 该日期资产当前最佳状态）。
              存量 report 非 dict（畸形 JSON/手工改库）→ 视为空 dict 重建，并写
              ``report_reset="malformed"`` 审计键。
    payloads 与 report 皆空 → 直接 no-op（不开启事务）。
    任一序列化/写入失败 → 整体回滚（不留「部分新部分旧」的混合状态）。
    """
    if not payloads and not report:
        return
    with _prep_lock(trade_date):
        with _lock:
            conn = _connect()
            try:
                _ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                for asset_type, payload in payloads.items():
                    _upsert_prep_asset(conn, trade_date, asset_type, payload)
                if report:
                    row = conn.execute(
                        "SELECT payload_json FROM prep_assets "
                        "WHERE trade_date = ? AND asset_type = 'collection_report'",
                        (trade_date,),
                    ).fetchone()
                    merged: dict = {}
                    reset = False
                    if row:
                        try:
                            old = json.loads(row[0])
                        except (json.JSONDecodeError, TypeError, ValueError):
                            old = None
                        if isinstance(old, dict):
                            merged = old
                        else:
                            reset = True
                    merged.update(report)
                    if reset:
                        merged["report_reset"] = "malformed"
                    _upsert_prep_asset(conn, trade_date, "collection_report", merged)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()


def list_auction_asset_codes_readonly(trade_date: str) -> list[str]:
    """只读某日 auction_assets code 列表（mode=ro、零 DDL）。"""

    conn = _connect_readonly()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT code FROM auction_assets WHERE trade_date = ? ORDER BY code",
            (trade_date,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [str(row[0]) for row in rows if row and row[0]]


def readonly_table_dates(table: str, *, include_aux: bool = True) -> list[str]:
    """只读枚举表内 trade_date（mode=ro、零 DDL；表/库不存在返回 []）。

    ``prep_assets`` 默认包含伴随证据；``include_aux=False`` 时排除仅有辅助
    证据的日期（不是 prep 事实资产日）。
    """

    if table not in {"prep_assets", "prep_snapshots", "auction_assets",
                     "auction_snapshots", "dragons"}:
        return []
    conn = _connect_readonly()
    if conn is None:
        return []
    try:
        if table == "prep_assets" and not include_aux:
            placeholders = ",".join("?" for _ in AUX_PREP_ASSET_TYPES)
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM prep_assets "
                f"WHERE asset_type NOT IN ({placeholders}) ORDER BY trade_date",
                tuple(sorted(AUX_PREP_ASSET_TYPES)),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT DISTINCT trade_date FROM {table} ORDER BY trade_date"
            ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [str(row[0]) for row in rows if row and row[0]]


def readonly_dragons_window_trade_dates(max_payloads: int = 120,
                                        *, db_path=None) -> list[str]:
    """只读读取存量 dragons 资产的 ``window_trade_dates`` / ``days[]`` 日期。"""

    conn = _connect_readonly(path=db_path)
    if conn is None:
        return []
    try:
        payloads = conn.execute(
            "SELECT payload_json FROM prep_assets WHERE asset_type = 'dragons' "
            "ORDER BY trade_date DESC LIMIT ?",
            (max(1, int(max_payloads)),),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    dates: set[str] = set()
    for (payload_json,) in payloads:
        payload, error = _load_json(payload_json, None)
        if error is not None or not isinstance(payload, dict):
            continue
        for day in payload.get("window_trade_dates") or []:
            if isinstance(day, str) and day:
                dates.add(day)
        for entry in payload.get("days") or []:
            day = entry.get("trade_date") if isinstance(entry, dict) else None
            if isinstance(day, str) and day:
                dates.add(day)
    return sorted(dates)


def readonly_stock_daily_trading_dates(max_assets: int = 120,
                                       *, db_path=None) -> list[str]:
    """只读扫描最近 ``max_assets`` 份 stock_daily 资产，返回有成交的 bar 日期。"""

    conn = _connect_readonly(path=db_path)
    if conn is None:
        return []
    try:
        payloads = conn.execute(
            "SELECT payload_json FROM prep_assets WHERE asset_type = 'stock_daily' "
            "ORDER BY trade_date DESC LIMIT ?",
            (max(1, int(max_assets)),),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    dates: set[str] = set()
    for (payload_json,) in payloads:
        payload, error = _load_json(payload_json, None)
        if error is not None or not isinstance(payload, dict):
            continue
        rows = payload.get("rows")
        if not isinstance(rows, dict):
            continue
        for bars in rows.values():
            if not isinstance(bars, list):
                continue
            for bar in bars:
                if not isinstance(bar, dict):
                    continue
                day = bar.get("date")
                volume = bar.get("volume")
                if not isinstance(day, str) or not day:
                    continue
                if isinstance(volume, bool) or not isinstance(volume, (int, float)):
                    continue
                if volume > 0:
                    dates.add(day)
    return sorted(dates)


def get_prep_asset_readonly(trade_date: str, asset_type: str) -> Optional[dict]:
    """只读单日单类资产（``mode=ro``、零 DDL；缺表/库不存在返回 None）。"""

    conn = _connect_readonly()
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT payload_json FROM prep_assets WHERE trade_date = ? AND asset_type = ?",
            (trade_date, asset_type),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row:
        return None
    payload, error = _load_json(row[0], None)
    return payload if error is None and isinstance(payload, dict) else None


def get_prep_asset(trade_date: str, asset_type: str) -> Optional[dict]:
    """读取单日单类资产，无记录返回 None。"""
    conn = _connect(create=False)
    if conn is None:
        return None
    try:
        _ensure_schema(conn, migrate=False)
        row = conn.execute(
            "SELECT payload_json FROM prep_assets WHERE trade_date = ? AND asset_type = ?",
            (trade_date, asset_type),
        ).fetchone()
        return json.loads(row[0]) if row else None
    finally:
        conn.close()


def get_prep_assets(trade_date: str, *, include_aux: bool = False) -> dict[str, dict]:
    """读取整日全部资产 {asset_type: payload}（compute 段唯一入口）。

    ``include_aux=False``（默认）排除伴随证据资产（``auction_opening_prints``
    / ``auction_prep_lineage``），它们不是 prep 完整复盘的现实资产事实。
    """
    conn = _connect(create=False)
    if conn is None:
        return {}
    try:
        _ensure_schema(conn, migrate=False)
        rows = conn.execute(
            "SELECT asset_type, payload_json FROM prep_assets WHERE trade_date = ?",
            (trade_date,),
        ).fetchall()
    finally:
        conn.close()
    result = {r[0]: json.loads(r[1]) for r in rows}
    if include_aux:
        return result
    return {key: value for key, value in result.items()
            if key not in AUX_PREP_ASSET_TYPES}


# ─── 真实 09:25 opening print 独立证据（prep_assets 额外 asset_type）────────

OPENING_PRINTS_ASSET_TYPE = "auction_opening_prints"
PREP_LINEAGE_ASSET_TYPE = "auction_prep_lineage"
#: 伴随/历史证据资产：不计入 prep 完整复盘的“真实资产日”与 compute 可用资产。
AUX_PREP_ASSET_TYPES = frozenset({OPENING_PRINTS_ASSET_TYPE,
                                  PREP_LINEAGE_ASSET_TYPE})


def merge_auction_opening_prints(
    trade_date: str, records_by_code: dict,
    *, as_of: Optional[str] = None,
    diagnostics: Optional[dict] = None,
) -> dict:
    """原子 per-code merge 真实 opening print 证据（已有效记录不被失败/冲突覆盖）。

    存储于 ``prep_assets(trade_date, 'auction_opening_prints')``，payload 为
    ``{schema_version, trade_date, as_of, rows_by_code}``；与 ``auction_assets``
    盘口完全分离。任何非法入参在写入前校验；无效记录不覆盖已有有效记录。
    """

    from dragon_quant.infra.assets import opening_prints as op

    day = op._norm_date(trade_date) or str(trade_date)
    incoming = records_by_code if isinstance(records_by_code, dict) else {}
    with _prep_lock(day):
        with _lock:
            conn = _connect()
            try:
                _ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT payload_json FROM prep_assets "
                    "WHERE trade_date = ? AND asset_type = ?",
                    (day, OPENING_PRINTS_ASSET_TYPE),
                ).fetchone()
                existing_payload: dict = {}
                if row:
                    loaded, error = _load_json(row[0], {})
                    if error is None and isinstance(loaded, dict):
                        existing_payload = loaded
                existing_rows = existing_payload.get("rows_by_code")
                existing_rows = existing_rows if isinstance(existing_rows, dict) else {}
                merged_rows = dict(existing_rows)
                conflicts = list(existing_payload.get("conflicts") or [])
                for code, incoming_record in incoming.items():
                    code_text = str(code)
                    conflict = op.records_conflict(
                        existing_rows.get(code_text), incoming_record)
                    if conflict is not None:
                        conflicts.append(conflict)
                    merged = op.merge_records(
                        existing_rows.get(code_text), incoming_record,
                        trade_date=day, code=code_text)
                    if merged is not None:
                        merged_rows[code_text] = merged
                resolved_as_of = as_of or existing_payload.get("as_of")
                if not resolved_as_of:
                    stamps = [
                        str(rec.get("retrieved_at"))
                        for rec in merged_rows.values()
                        if isinstance(rec, dict) and rec.get("retrieved_at")
                    ]
                    resolved_as_of = max(stamps) if stamps else day
                payload = op.build_payload(
                    day, merged_rows, as_of=str(resolved_as_of),
                    diagnostics=diagnostics)
                if conflicts:
                    payload["conflicts"] = conflicts[-50:]
                _upsert_prep_asset(conn, day, OPENING_PRINTS_ASSET_TYPE, payload)
                conn.commit()
                return payload
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()


def get_auction_opening_prints(trade_date: str) -> Optional[dict]:
    """只读单日 opening print 证据 payload（mode=ro 零 DDL）；无记录/损坏返回 None。"""

    conn = _connect_readonly()
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT payload_json FROM prep_assets "
            "WHERE trade_date = ? AND asset_type = ?",
            (trade_date, OPENING_PRINTS_ASSET_TYPE),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row:
        return None
    payload, error = _load_json(row[0], None)
    return payload if error is None and isinstance(payload, dict) else None


def list_auction_opening_prints(
    trade_dates, codes=None,
) -> dict[str, dict[str, dict]]:
    """批量只读：{trade_date: {code: record}}（可选 codes 过滤）；不建库无 DDL。"""

    wanted_dates = sorted({str(day) for day in (trade_dates or []) if day})
    wanted_codes = None
    if codes is not None:
        wanted_codes = {str(code).zfill(6) for code in codes if code}
    result: dict[str, dict[str, dict]] = {day: {} for day in wanted_dates}
    if not wanted_dates:
        return result
    conn = _connect_readonly()
    if conn is None:
        return result
    try:
        placeholders = ",".join("?" for _ in wanted_dates)
        rows = conn.execute(
            "SELECT trade_date, payload_json FROM prep_assets "
            f"WHERE asset_type = ? AND trade_date IN ({placeholders})",
            (OPENING_PRINTS_ASSET_TYPE, *wanted_dates),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    for day, payload_json in rows:
        payload, error = _load_json(payload_json, None)
        if error is not None or not isinstance(payload, dict):
            continue
        rows_by_code = payload.get("rows_by_code")
        if not isinstance(rows_by_code, dict):
            continue
        for code, record in rows_by_code.items():
            if not isinstance(record, dict):
                continue
            code_text = str(code).zfill(6)
            if wanted_codes is not None and code_text not in wanted_codes:
                continue
            result.setdefault(str(day), {})[code_text] = record
    return result


def save_prep_snapshot(trade_date: str, result: dict, source: str = "v2") -> None:
    """UPSERT 复盘快照（trade_date+source 唯一）。result 为完整复盘结果 dict。

    写入与 purge-derived 共享派生守护互斥；同时持有 prep_input(date) 独占，
    与消费该日作为 T-1 的 T 日竞价采集/发布互斥。内容变化时在同一事务内使依赖
    该日 prep 的竞价批次证据失效（首次冻结血缘资产不被改写）。
    """
    from dragon_quant.infra.storage.resource_locks import multiple_resource_locks

    with multiple_resource_locks([
            ("derived_guard", "global", True),
            ("prep_input", trade_date, False),
            ("prep", trade_date, False),
    ], root=_assets_resource_root()):
        with _lock:
            conn = _connect()
            try:
                _ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT result_json FROM prep_snapshots "
                    "WHERE trade_date = ? AND source = ?",
                    (trade_date, source),
                ).fetchone()
                changed = (existing is None
                           or not _same_json(existing[0], result))
                conn.execute(
                    "INSERT INTO prep_snapshots(trade_date, source, result_json) VALUES (?, ?, ?) "
                    "ON CONFLICT(trade_date, source) DO UPDATE SET "
                    "result_json=excluded.result_json, "
                    "created_at=datetime('now','localtime')",
                    (trade_date, source, _dumps(result)),
                )
                if changed:
                    invalidate_auction_evidence_for_prep_dates_conn(
                        conn, [trade_date], source=source,
                        reason="prep_snapshot_changed")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()


@overload
def get_prep_snapshot(trade_date: str, source: str = "v2",
                      with_meta: Literal[False] = False, *,
                      db_path=None) -> Optional[dict]: ...
@overload
def get_prep_snapshot(trade_date: str, source: str = "v2",
                      with_meta: Literal[True] = True, *,
                      db_path=None) -> tuple[Optional[dict], dict]: ...
def get_prep_snapshot(trade_date: str, source: str = "v2",
                      with_meta: bool = False, *, db_path=None):
    """读取某复盘日的快照，无记录返回 None。

    ``with_meta=True`` 时返回 ``(result | None, {"created_at": ...})``；默认
    ``False`` 保持原返回值，既有调用方零影响（因子层血缘读取用，方案 §15.2）。
    """
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return (None, {"created_at": None}) if with_meta else None
    try:
        _ensure_schema(conn, migrate=False)
        row = conn.execute(
            "SELECT result_json, created_at FROM prep_snapshots "
            "WHERE trade_date = ? AND source = ?",
            (trade_date, source),
        ).fetchone()
        if row is None:
            return (None, {"created_at": None}) if with_meta else None
        payload = json.loads(row[0])
        if with_meta:
            return payload, {"created_at": row[1]}
        return payload
    finally:
        conn.close()


def has_prep_snapshot(trade_date: str, source: str = "v2") -> bool:
    conn = _connect(create=False)
    if conn is None:
        return False
    try:
        _ensure_schema(conn, migrate=False)
        row = conn.execute(
            "SELECT 1 FROM prep_snapshots WHERE trade_date = ? AND source = ?",
            (trade_date, source),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def get_previous_prep_snapshot(before_date: str, source: str = "v2", *,
                               readonly: bool = False
                               ) -> tuple[Optional[dict], dict]:
    """读取**严格早于** ``before_date`` 的最近一盘前快照（prev 注入，只读）。

    返回 ``(payload | None, meta)``，``meta = {"trade_date", "created_at", "error"}``：

    - 库不存在 / 无更早快照 → ``(None, {... None})``（首日无 prev 是合法状态）；
    - JSON 损坏 → ``(None, {"trade_date": 该日, "error": "..."})``，调用方据此标
      ``prev_snapshot_corrupt``；
    - ``trade_date < ?`` 严格小于，绝不返回当日快照（避免自己和自己比）。

    ``readonly=True`` 走 :func:`_connect_readonly`（``mode=ro``、零 DDL、零
    WAL/shm sidecar）；缺表 / 锁等待等 ``sqlite3.Error`` 由调用方捕获，绝不建表。
    默认 ``False`` 保持既有行为（写路径连接 + 读路径 schema 兼容）。
    """

    empty_meta = {"trade_date": None, "created_at": None, "error": None}
    if readonly:
        conn = _connect_readonly()
        if conn is None:
            return None, dict(empty_meta)
        try:
            row = conn.execute(
                "SELECT result_json, trade_date, created_at FROM prep_snapshots "
                "WHERE trade_date < ? AND source = ? "
                "ORDER BY trade_date DESC LIMIT 1",
                (before_date, source),
            ).fetchone()
        finally:
            conn.close()
    else:
        conn = _connect(create=False)
        if conn is None:
            return None, dict(empty_meta)
        try:
            _ensure_schema(conn, migrate=False)
            row = conn.execute(
                "SELECT result_json, trade_date, created_at FROM prep_snapshots "
                "WHERE trade_date < ? AND source = ? "
                "ORDER BY trade_date DESC LIMIT 1",
                (before_date, source),
            ).fetchone()
        finally:
            conn.close()
    if row is None:
        return None, dict(empty_meta)
    payload, error = _load_json(row[0], None)
    meta = {"trade_date": row[1], "created_at": row[2],
            "error": None if error is None else error}
    if error is not None or not isinstance(payload, dict):
        return None, meta
    return payload, meta


# ─── auction 原始资产 ──────────────────────────────────────────────────────


def _auction_quote_expr(conn: sqlite3.Connection) -> str:
    """读路径兼容：旧库无 quote_json 时以 NULL 读取，不触发 schema 写。"""
    return "quote_json" if "quote_json" in _columns(conn, "auction_assets") else "NULL"


def _load_json(text, default):
    """逐行解析 JSON；损坏时返回 (default, error)，绝不把整批读路径打断。"""
    if not text:
        return default, None
    try:
        return json.loads(text), None
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        return default, f"{type(exc).__name__}: {exc}"


def save_auction_asset(trade_date: str, code: str, name: str,
                       items: list[dict],
                       quote: Optional[dict] = None) -> None:
    """UPSERT 竞价原始资产（items + 行情快照）。

    items: [{'time','price','matched','unmatched'}, ...]
    quote: Quote 的 JSON 化 dict；无行情时 None。
    行情不可再生：本次 quote=None 时保留该行已有 quote_json（COALESCE），
    避免同日重采的瞬时行情故障抹掉上次成功快照。
    """
    with _auction_lock(trade_date):
        with _lock:
            conn = _connect()
            try:
                _ensure_schema(conn)   # 写路径：旧库在此补 quote_json 列
                conn.execute(
                    "INSERT INTO auction_assets(trade_date, code, name, items_json, quote_json) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(trade_date, code) DO UPDATE SET "
                    "name=excluded.name, items_json=excluded.items_json, "
                    "quote_json=COALESCE(excluded.quote_json, auction_assets.quote_json), "
                    "created_at=datetime('now','localtime')",
                    (trade_date, code, name, _dumps(items),
                     _dumps(quote) if quote is not None else None),
                )
                # 直接改原始资产使已完成的旧批次证据过期（当前 running 保留）。
                conn.execute(
                    "UPDATE auction_runs SET invalidated_at = ?, "
                    "invalidated_reason = 'auction_assets_modified', "
                    "updated_at = datetime('now','localtime') "
                    "WHERE trade_date = ? AND source = 'v2' "
                    "AND status != 'running' AND invalidated_at IS NULL",
                    (_run_timestamp(), trade_date),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()


def get_auction_asset(trade_date: str, code: str) -> Optional[dict]:
    """读取某日某股竞价原始资产，无记录返回 None；无行情时 quote=None。

    ``items_error`` / ``quote_error`` 标记该列 JSON 损坏（逐行隔离，不抛异常）。
    """
    conn = _connect(create=False)
    if conn is None:
        return None
    try:
        _ensure_schema(conn, migrate=False)
        quote_expr = _auction_quote_expr(conn)
        row = conn.execute(
            f"SELECT trade_date, code, name, items_json, {quote_expr} FROM auction_assets "
            "WHERE trade_date = ? AND code = ?",
            (trade_date, code),
        ).fetchone()
        if not row:
            return None
        items, items_error = _load_json(row[3], [])
        quote, quote_error = _load_json(row[4], None)
        return {
            "trade_date": row[0],
            "code": row[1],
            "name": row[2],
            "items": items,
            "quote": quote,
            "items_error": items_error,
            "quote_error": quote_error,
        }
    finally:
        conn.close()


def list_auction_assets(trade_date: str) -> list[dict]:
    """列出某交易日全部竞价原始资产，按 code 排序；无行情时 quote=None。

    单行 JSON 损坏不会中断整批：返回 ``items_error`` / ``quote_error`` 交由调用方隔离。
    """
    conn = _connect(create=False)
    if conn is None:
        return []
    try:
        _ensure_schema(conn, migrate=False)
        quote_expr = _auction_quote_expr(conn)
        rows = conn.execute(
            f"SELECT trade_date, code, name, items_json, {quote_expr} FROM auction_assets "
            "WHERE trade_date = ? ORDER BY code",
            (trade_date,),
        ).fetchall()
        result = []
        for r in rows:
            items, items_error = _load_json(r[3], [])
            quote, quote_error = _load_json(r[4], None)
            result.append({
                "trade_date": r[0],
                "code": r[1],
                "name": r[2],
                "items": items,
                "quote": quote,
                "items_error": items_error,
                "quote_error": quote_error,
            })
        return result
    finally:
        conn.close()


def list_auction_history(before_date: str, codes=None,
                         limit: int = 5) -> dict[str, dict]:
    """只读历史末点匹配量（供竞价量比），绝不建库 / 建表 / 写库。

    返回 ``{code: {"dates": [...], "last_matched_lots": [...]}}``：取
    ``trade_date < before_date`` 的**不同交易日**降序最多 ``limit`` 个；某日某
    code 无资产则不计入该 code 的 ``history_n``。损坏行逐行跳过。
    """
    conn = _connect(create=False)
    if conn is None:
        return {}
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='auction_assets'"
        ).fetchone()
        if not exists:
            return {}
        date_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM auction_assets "
            "WHERE trade_date < ? ORDER BY trade_date DESC LIMIT ?",
            (before_date, int(limit)),
        ).fetchall()
        dates = [row[0] for row in date_rows]
        if not dates:
            return {}
        placeholders = ",".join("?" for _ in dates)
        params = list(dates)
        query = (f"SELECT trade_date, code, items_json FROM auction_assets "
                 f"WHERE trade_date IN ({placeholders})")
        wanted = {str(code) for code in (codes or []) if code}
        if wanted:
            query += " AND code IN (" + ",".join("?" for _ in wanted) + ")"
            params.extend(sorted(wanted))
        rows = conn.execute(query, params).fetchall()
        result: dict[str, dict] = {}
        order = {date: position for position, date in enumerate(dates)}
        collected: dict[str, list] = {}
        for trade_date, code, items_json in rows:
            items, error = _load_json(items_json, [])
            if error or not isinstance(items, list) or not items:
                continue
            last = items[-1]
            if not isinstance(last, dict):
                continue
            try:
                value = float(last.get("matched"))
            except (TypeError, ValueError):
                continue
            if value != value or not (value > 0):
                continue
            collected.setdefault(str(code), []).append((trade_date, value))
        for code, values in collected.items():
            values.sort(key=lambda pair: order.get(pair[0], 0))
            result[code] = {
                "dates": [pair[0] for pair in values],
                "last_matched_lots": [pair[1] for pair in values],
            }
        return result
    finally:
        conn.close()


# ─── auction 强度快照 ──────────────────────────────────────────────────────


def _snapshot_row(trade_date: str, code: str, analysis, error) -> dict:
    """把 analysis_json 摊平到行上，便于 `auction_state` 直接消费契约字段。"""
    row = {"trade_date": trade_date, "code": code}
    if isinstance(analysis, dict):
        row.update(analysis)
    else:
        row["error"] = "analysis_json 不是对象"
    if error:
        row["error"] = error
    return row


def list_auction_snapshots(trade_date: str, source: str = "v2",
                           with_meta: bool = False, *,
                           readonly: bool = False,
                           db_path=None) -> list[dict]:
    """列出某日竞价强度快照，按 code 排序；逐行 JSON 损坏只标 ``error``，不中断整批。

    ``with_meta=True`` 时逐行追加 ``created_at`` 键（因子层血缘读取，方案 §15.2）；
    默认 ``False`` 返回形状保持不变。``readonly=True`` 走 ``_connect_readonly``
    （``mode=ro``、零 DDL、零 sidecar）；缺表等 ``sqlite3.Error`` 由调用方捕获。
    """
    if readonly:
        conn = _connect_readonly(path=db_path) if db_path is not None else _connect_readonly()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT trade_date, code, analysis_json, created_at FROM auction_snapshots "
                "WHERE trade_date = ? AND source = ? ORDER BY code",
                (trade_date, source),
            ).fetchall()
        finally:
            conn.close()
        return _auction_snapshot_rows(rows, with_meta)
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return []
    try:
        _ensure_schema(conn, migrate=False)
        rows = conn.execute(
            "SELECT trade_date, code, analysis_json, created_at FROM auction_snapshots "
            "WHERE trade_date = ? AND source = ? ORDER BY code",
            (trade_date, source),
        ).fetchall()
    finally:
        conn.close()
    return _auction_snapshot_rows(rows, with_meta)


def _auction_snapshot_rows(rows, with_meta: bool) -> list[dict]:
    result = []
    for r in rows:
        analysis, error = _load_json(r[2], {})
        item = _snapshot_row(r[0], r[1], analysis, error)
        if with_meta:
            item["created_at"] = r[3]
        result.append(item)
    return result


def get_auction_snapshot(trade_date: str, code: str,
                         source: str = "v2") -> Optional[dict]:
    """读取单只竞价强度快照；无记录返回 None，损坏行返回带 ``error`` 的行。"""
    conn = _connect(create=False)
    if conn is None:
        return None
    try:
        _ensure_schema(conn, migrate=False)
        row = conn.execute(
            "SELECT trade_date, code, analysis_json FROM auction_snapshots "
            "WHERE trade_date = ? AND code = ? AND source = ?",
            (trade_date, code, source),
        ).fetchone()
        if not row:
            return None
        analysis, error = _load_json(row[2], {})
        return _snapshot_row(row[0], row[1], analysis, error)
    finally:
        conn.close()


def replace_auction_snapshots(trade_date: str, payloads: dict[str, dict],
                              source: str = "v2", *,
                              run_update: Optional[dict] = None,
                              clear: bool = False) -> int:
    """整日原子替换竞价强度快照，返回写入行数。

    payloads 为空 → no-op（不 DELETE 既有快照；若带 run_update 仍可只更新批次
    终态）。payloads 非空 → 单事务删除该日该 source 旧行 + 批量插入 + 可选
    批次终态更新（发布与证据同一短事务），保证「快照 code 集合 = 本次可评分资产
    集合」，同日重跑幂等。
    """
    if not payloads and not run_update and not clear:
        return 0
    with _auction_lock(trade_date):
        with _lock:
            conn = _connect()
            try:
                _ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                if payloads or clear:
                    conn.execute(
                        "DELETE FROM auction_snapshots WHERE trade_date = ? AND source = ?",
                        (trade_date, source),
                    )
                if payloads:
                    for code in sorted(payloads):
                        conn.execute(
                            "INSERT INTO auction_snapshots(trade_date, code, source, analysis_json) "
                            "VALUES (?, ?, ?, ?)",
                            (trade_date, code, source, _dumps(payloads[code])),
                        )
                if run_update:
                    fields = dict(run_update)
                    batch_id = fields.pop("batch_id", None)
                    if batch_id:
                        _update_auction_run_conn(conn, batch_id, fields)
                else:
                    # 无权属批次直接改快照：旧证据一律失效，避免冒充新结果。
                    conn.execute(
                        "UPDATE auction_runs SET invalidated_at = ?, "
                        "invalidated_reason = 'snapshot_replaced_without_batch', "
                        "updated_at = datetime('now','localtime') "
                        "WHERE trade_date = ? AND source = ? "
                        "AND invalidated_at IS NULL",
                        (_run_timestamp(), trade_date, source),
                    )
                conn.commit()
                return len(payloads)
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()


# ─── 云端同步：导出 / 水位 / 恢复（M2） ────────────────────────────────────
#
# 这一组 API 只服务 assets_sync 的 Adapter：
#   - 导出与水位走只读事务（WAL 快照），绝不写库；
#   - 恢复走 BEGIN IMMEDIATE 单事务，逐来源独立（prep / auction 各自提交）；
#   - created_at 只作旁路传输：新插入行写入源端时间，已存在行保留本地时间；
#   - 所有函数支持可选 db_path（None → 调用期 ASSETS_DB_PATH），供
#     `assets pull --target-dir` 与测试隔离。
#
# 水位 token = "<max_created_at>|<row_count>|<total_bytes>"，对调用方是不透明字符串；
# 同时含行数与字节数，降低「同一秒内重采且内容等长」的漏检概率。


def _watermark_token(max_created, count, total_bytes) -> str:
    return f"{max_created or ''}|{int(count or 0)}|{int(total_bytes or 0)}"


def _row_list(conn: sqlite3.Connection, sql: str, params: tuple) -> list[tuple]:
    """在只读事务里取行，保证同一快照。"""
    conn.execute("BEGIN")
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.rollback()


def export_prep_assets(trade_date: str, *, db_path=None) -> list[dict]:
    """导出某日 prep 资产（含 created_at 与逐行解析错误标记）。"""
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return []
    try:
        _ensure_schema(conn, migrate=False)
        rows = _row_list(
            conn,
            "SELECT trade_date, asset_type, payload_json, created_at "
            "FROM prep_assets WHERE trade_date = ? ORDER BY asset_type",
            (trade_date,),
        )
    finally:
        conn.close()
    result = []
    for trade_date_value, asset_type, payload_json, created_at in rows:
        payload, error = _load_json(payload_json, None)
        result.append({
            "trade_date": trade_date_value,
            "asset_type": asset_type,
            "payload": payload,
            "payload_error": error,
            "created_at": created_at,
        })
    return result


def export_auction_assets(trade_date: str, *, db_path=None) -> list[dict]:
    """导出某日竞价原始资产（items + quote + created_at，逐行错误隔离）。"""
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return []
    try:
        _ensure_schema(conn, migrate=False)
        quote_expr = _auction_quote_expr(conn)
        rows = _row_list(
            conn,
            f"SELECT trade_date, code, name, items_json, {quote_expr}, created_at "
            "FROM auction_assets WHERE trade_date = ? ORDER BY code",
            (trade_date,),
        )
    finally:
        conn.close()
    result = []
    for trade_date_value, code, name, items_json, quote_json, created_at in rows:
        items, items_error = _load_json(items_json, [])
        quote, quote_error = _load_json(quote_json, None)
        result.append({
            "trade_date": trade_date_value,
            "code": code,
            "name": name,
            "items": items,
            "items_error": items_error,
            "quote": quote,
            "quote_error": quote_error,
            "created_at": created_at,
        })
    return result


def _list_dates(table: str, *, db_path=None) -> list[str]:
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return []
    try:
        _ensure_schema(conn, migrate=False)
        rows = _row_list(
            conn,
            f"SELECT DISTINCT trade_date FROM {table} ORDER BY trade_date",
            (),
        )
    finally:
        conn.close()
    return [row[0] for row in rows]


def list_prep_asset_dates(*, db_path=None) -> list[str]:
    """存在真实 prep 事实资产的日期（排除只有伴随证据资产的日期）。"""

    conn = _connect(create=False, path=db_path)
    if conn is None:
        return []
    try:
        _ensure_schema(conn, migrate=False)
        placeholders = ",".join("?" for _ in AUX_PREP_ASSET_TYPES)
        rows = _row_list(
            conn,
            "SELECT DISTINCT trade_date FROM prep_assets "
            f"WHERE asset_type NOT IN ({placeholders}) ORDER BY trade_date",
            tuple(sorted(AUX_PREP_ASSET_TYPES)),
        )
    finally:
        conn.close()
    return [row[0] for row in rows]


def latest_prep_fact_date(*, db_path=None) -> Optional[str]:
    """最近真实 prep 复盘日（真实资产或快照；零网络、零辅助资产误选）。"""

    candidates: list[str] = []
    try:
        candidates.extend(list_prep_asset_dates(db_path=db_path))
    except Exception:
        pass
    try:
        candidates.extend(list_prep_snapshot_dates(source="v2", db_path=db_path))
    except Exception:
        pass
    candidates = [day for day in candidates if isinstance(day, str) and day]
    return max(candidates) if candidates else None


def list_auction_asset_dates(*, db_path=None) -> list[str]:
    return _list_dates("auction_assets", db_path=db_path)


def _list_snapshot_dates(table: str, *, source: str, date_from=None,
                         date_to=None, db_path=None) -> list[str]:
    """区间内某来源有快照的日期（升序去重）；只读、不建库、无 DDL。

    读路径 ``_ensure_schema(migrate=False)`` 不补列；库文件不存在时返回 ``[]``。
    """
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return []
    try:
        _ensure_schema(conn, migrate=False)
        clauses = ["source = ?"]
        params: list = [source]
        if date_from is not None:
            clauses.append("trade_date >= ?")
            params.append(date_from)
        if date_to is not None:
            clauses.append("trade_date <= ?")
            params.append(date_to)
        rows = _row_list(
            conn,
            f"SELECT DISTINCT trade_date FROM {table} WHERE {' AND '.join(clauses)} "
            "ORDER BY trade_date",
            tuple(params),
        )
    finally:
        conn.close()
    return [row[0] for row in rows]


def list_prep_snapshot_dates(date_from=None, date_to=None, *, source: str = "v2",
                             db_path=None) -> list[str]:
    """``prep_snapshots`` 区间内快照日期（决策回测只读枚举）。"""
    return _list_snapshot_dates("prep_snapshots", source=source,
                                date_from=date_from, date_to=date_to,
                                db_path=db_path)


def list_auction_snapshot_dates(date_from=None, date_to=None, *,
                                source: str = "v2", db_path=None) -> list[str]:
    """``auction_snapshots`` 区间内快照日期（决策回测只读枚举）。"""
    return _list_snapshot_dates("auction_snapshots", source=source,
                                date_from=date_from, date_to=date_to,
                                db_path=db_path)


# ─── dashboard 日历 / 本地日 K 只读投影 ────────────────────────────────────
#
# 全部为读路径：单连接内完成聚合，只投影日期/类型/code 等轻量字段，**不读大
# payload**（prep 的 rows / auction 的 items_json）；库不存在返回空、不建库。
# 三态与合法豁免规则在 ``web_ui.backend.presenters``，本层只给事实。


def prep_calendar_rows(date_from: str, date_to: str, *, source: str = "v2",
                       db_path=None) -> dict[str, dict]:
    """近一年日历批量投影：``{trade_date: {asset_types, report, report_error, has_snapshot}}``。

    3 条只读查询（资产类型 / collection_report 小对象 / 快照日期），无逐日请求。
    ``collection_report`` 行损坏时只标 ``report_error``，不中断整批。
    """
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return {}
    try:
        _ensure_schema(conn, migrate=False)
        dates: dict[str, dict] = {}

        def entry(day: str) -> dict:
            return dates.setdefault(day, {
                "asset_types": [],
                "report": None,
                "report_error": None,
                "has_snapshot": False,
            })

        for trade_date, asset_type in conn.execute(
            "SELECT trade_date, asset_type FROM prep_assets "
            "WHERE trade_date >= ? AND trade_date <= ? ORDER BY trade_date",
            (date_from, date_to),
        ):
            entry(trade_date)["asset_types"].append(asset_type)

        for trade_date, payload_json in conn.execute(
            "SELECT trade_date, payload_json FROM prep_assets "
            "WHERE asset_type = 'collection_report' "
            "AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date",
            (date_from, date_to),
        ):
            payload, error = _load_json(payload_json, None)
            target = entry(trade_date)
            if error is not None or not isinstance(payload, dict):
                target["report_error"] = error or "collection_report 不是对象"
            else:
                target["report"] = payload

        for (trade_date,) in conn.execute(
            "SELECT DISTINCT trade_date FROM prep_snapshots "
            "WHERE source = ? AND trade_date >= ? AND trade_date <= ? "
            "ORDER BY trade_date",
            (source, date_from, date_to),
        ):
            entry(trade_date)["has_snapshot"] = True

        return dates
    finally:
        conn.close()


def auction_calendar_rows(date_from: str, date_to: str, *, source: str = "v2",
                          db_path=None) -> dict[str, dict]:
    """竞价日历批量投影：``{trade_date: {asset_codes, snapshot_codes}}``。

    只取 ``auction_assets(trade_date, code)`` 与 ``auction_snapshots(trade_date, code)``
    两个轻量投影，**不读 ``items_json``**。
    """
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return {}
    try:
        _ensure_schema(conn, migrate=False)
        dates: dict[str, dict] = {}

        def entry(day: str) -> dict:
            return dates.setdefault(day, {"asset_codes": [], "snapshot_codes": []})

        for trade_date, code in conn.execute(
            "SELECT trade_date, code FROM auction_assets "
            "WHERE trade_date >= ? AND trade_date <= ? ORDER BY trade_date, code",
            (date_from, date_to),
        ):
            entry(trade_date)["asset_codes"].append(code)

        for trade_date, code in conn.execute(
            "SELECT trade_date, code FROM auction_snapshots "
            "WHERE source = ? AND trade_date >= ? AND trade_date <= ? "
            "ORDER BY trade_date, code",
            (source, date_from, date_to),
        ):
            entry(trade_date)["snapshot_codes"].append(code)

        return dates
    finally:
        conn.close()


def first_prep_record_date(source: str = "v2", *, db_path=None) -> str | None:
    """最早一条 prep 记录日（资产或快照；``first_record_day`` 的一次标量读）。"""
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return None
    try:
        _ensure_schema(conn, migrate=False)
        row = conn.execute(
            "SELECT MIN(trade_date) FROM ("
            "SELECT trade_date FROM prep_assets UNION ALL "
            "SELECT trade_date FROM prep_snapshots WHERE source = ?)",
            (source,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def first_prep_snapshot_date(source: str = "v2", *, db_path=None) -> str | None:
    """最早一盘快照日期（日历判 ``first_day_no_plan`` 的一次标量读，无 payload）。"""
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return None
    try:
        _ensure_schema(conn, migrate=False)
        row = conn.execute(
            "SELECT MIN(trade_date) FROM prep_snapshots WHERE source = ?",
            (source,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def list_auction_asset_names(trade_date: str, *, db_path=None) -> dict[str, str]:
    """单日竞价原始资产的 ``{code: name}``；不读 ``items_json``/``quote_json``。"""
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return {}
    try:
        _ensure_schema(conn, migrate=False)
        rows = conn.execute(
            "SELECT code, name FROM auction_assets WHERE trade_date = ? ORDER BY code",
            (trade_date,),
        ).fetchall()
        return {row[0]: (row[1] or "") for row in rows}
    finally:
        conn.close()


# 本地日 K 加载上限（bars）；超限按「最近日期优先、整组保留」截断并告警。
STOCK_DAILY_MAX_BARS = 200_000

#: 计划候选回看窗口：近 N 个「有快照的交易日」（无快照日不占位，非交易所日历）。
PLAN_CANDIDATE_LOOKBACK_DAYS = 10


def list_recent_plan_candidate_codes(
    before_date: str,
    days: int = PLAN_CANDIDATE_LOOKBACK_DAYS,
    *,
    source: str = "v2",
    db_path=None,
) -> dict:
    """严格早于 ``before_date`` 的最近 ``days`` 个快照日的候选 code 并集。

    这是「读取现有快照的投影」，不落任何派生资产：C（prep 扩池）与 B
    （assets backfill-stock-daily）共用同一份读取口径。

    返回::

        {
          "codes": [...],          # 去重；日序由新到旧，日内按 review_candidates 顺序
          "trade_dates": [...],    # 实际读取的快照日（升序）
          "corrupt_dates": [...],  # result_json 损坏/缺 review_candidates 的日期
          "lookback_days": days,
        }

    取 ``review_candidates`` 的**全部**带 code 候选，不按 ``eligibility`` /
    ``position_pct`` 过滤（dashboard 评估样本正是全量候选）。库不存在 → 空结构且
    不建库；单日 JSON 损坏 → 记 ``corrupt_dates`` 并跳过，不中断。
    """

    days = int(days)
    if days < 1:
        raise ValueError("days 必须 >= 1")
    result = {"codes": [], "trade_dates": [], "corrupt_dates": [],
              "lookback_days": days}
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return result
    try:
        _ensure_schema(conn, migrate=False)
        rows = conn.execute(
            "SELECT trade_date, result_json FROM prep_snapshots "
            "WHERE trade_date < ? AND source = ? "
            "ORDER BY trade_date DESC LIMIT ?",
            (before_date, source, days),
        ).fetchall()
    finally:
        conn.close()

    seen: set[str] = set()
    trade_dates: list[str] = []
    for trade_date, payload_json in rows:
        payload, error = _load_json(payload_json, None)
        candidates = (payload.get("review_candidates")
                      if isinstance(payload, dict) else None)
        if error is not None or not isinstance(candidates, list):
            result["corrupt_dates"].append(trade_date)
            continue
        trade_dates.append(trade_date)
        for item in candidates:
            if not isinstance(item, dict):
                continue
            code = item.get("code")
            if isinstance(code, str) and code and code not in seen:
                seen.add(code)
                result["codes"].append(code)
    result["trade_dates"] = sorted(trade_dates)
    return result


def latest_stock_daily_asset_date(*, db_path=None) -> Optional[str]:
    """最新 ``stock_daily`` 资产行日期（单行 SQL，不解析 payload；只读、不建库）。"""

    conn = _connect(create=False, path=db_path)
    if conn is None:
        return None
    try:
        _ensure_schema(conn, migrate=False)
        row = conn.execute(
            "SELECT trade_date FROM prep_assets WHERE asset_type = 'stock_daily' "
            "ORDER BY trade_date DESC LIMIT 1",
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def stock_daily_last_bar_dates(codes=None, *, max_asset_days: int = 60,
                               db_path=None) -> dict[str, str]:
    """``{code: 本地最大 bar 日期}``（只读、不建库）。

    从最新 ``trade_date`` 向旧扫描，每 code 只记首次命中（即最大日期）；``codes``
    给定时收齐后提前结束。最多扫 ``max_asset_days`` 个资产日，避免全历史解析。
    损坏 payload 跳过；从未出现的 code 不出现在结果中（调用方按「缺失」处理）。
    """

    wanted = {str(code) for code in (codes or []) if code}
    limit = int(max_asset_days)
    if limit < 1:
        return {}
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return {}
    try:
        _ensure_schema(conn, migrate=False)
        payloads = conn.execute(
            "SELECT payload_json FROM prep_assets WHERE asset_type = 'stock_daily' "
            "ORDER BY trade_date DESC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    last: dict[str, str] = {}
    for (payload_json,) in payloads:
        if wanted and len(last) >= len(wanted):
            break
        payload, error = _load_json(payload_json, None)
        if error is not None or not isinstance(payload, dict):
            continue
        rows = payload.get("rows")
        if not isinstance(rows, dict):
            continue
        for code, bars in rows.items():
            code = str(code)
            if wanted and code not in wanted:
                continue
            if code in last or not isinstance(bars, list):
                continue
            dates = [str(bar.get("date") or "") for bar in bars
                     if isinstance(bar, dict)]
            dates = [day for day in dates if day]
            if dates:
                last[code] = max(dates)
    return last


def list_stock_daily_bar_dates(date_from: str | None = None,
                               date_to: str | None = None, *,
                               db_path=None) -> list[str]:
    """本地 ``stock_daily`` 资产的 bar 日期并集（升序去重；只读、不建库）。

    这是「本地已确认交易日」序列（``bars_union``），**不是**交易所日历。扫描
    区间内每份 ``stock_daily`` payload 的 ``rows[*][*].date`` 并集；损坏 payload
    跳过不中断。供日历默认日期、单日效果与全历史准确率共用。
    """
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return []
    try:
        _ensure_schema(conn, migrate=False)
        clauses = ["asset_type = 'stock_daily'"]
        params: list = []
        if date_from is not None:
            clauses.append("trade_date >= ?")
            params.append(date_from)
        if date_to is not None:
            clauses.append("trade_date <= ?")
            params.append(date_to)
        payloads = conn.execute(
            "SELECT payload_json FROM prep_assets "
            f"WHERE {' AND '.join(clauses)} ORDER BY trade_date",
            tuple(params),
        ).fetchall()
    finally:
        conn.close()

    dates: set[str] = set()
    for (payload_json,) in payloads:
        payload, error = _load_json(payload_json, None)
        if error is not None or not isinstance(payload, dict):
            continue
        rows = payload.get("rows")
        if not isinstance(rows, dict):
            continue
        for bars in rows.values():
            if not isinstance(bars, list):
                continue
            for bar in bars:
                if not isinstance(bar, dict):
                    continue
                day = str(bar.get("date") or "")
                if not day:
                    continue
                if date_from is not None and day < date_from:
                    continue
                if date_to is not None and day > date_to:
                    continue
                dates.add(day)
    return sorted(dates)


def list_stock_daily_bars(codes, date_from: str, date_to: str,
                          max_bars: int = STOCK_DAILY_MAX_BARS, *,
                          db_path=None) -> dict:
    """合并窗口内多日 ``stock_daily`` 资产为 ``{code: [bar]}``（只读、不触网）。

    - 只保留请求 ``codes``；按 ``(code, date)`` 去重，**后日期资产覆盖同日期 bar**；
    - 只保留 ``date_from <= date <= date_to`` 的 bar；
    - 超过 ``max_bars`` 时按「最近 bar 日期优先、按 code 整组保留」截断并标
      ``truncated``（不静默丢弃，不留半只票的 bar 集合）。

    返回 ``{"rows": {code: [bar]}, "truncated": bool, "bar_dates": [...], "codes": [...]}``。
    """
    wanted = {str(code) for code in (codes or []) if code}
    if not wanted:
        return {"rows": {}, "truncated": False, "bar_dates": [], "codes": []}
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return {"rows": {}, "truncated": False, "bar_dates": [], "codes": []}
    try:
        _ensure_schema(conn, migrate=False)
        payloads = conn.execute(
            "SELECT trade_date, payload_json FROM prep_assets "
            "WHERE asset_type = 'stock_daily' "
            "AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date",
            (date_from, date_to),
        ).fetchall()
    finally:
        conn.close()

    merged: dict[tuple[str, str], dict] = {}
    for _trade_date, payload_json in payloads:
        payload, error = _load_json(payload_json, None)
        if error is not None or not isinstance(payload, dict):
            continue
        rows = payload.get("rows")
        if not isinstance(rows, dict):
            continue
        for code, bars in rows.items():
            if str(code) not in wanted or not isinstance(bars, list):
                continue
            for bar in bars:
                if not isinstance(bar, dict):
                    continue
                day = str(bar.get("date") or "")
                if not day or day < date_from or day > date_to:
                    continue
                # 后日期资产覆盖同日期 bar（ORDER BY trade_date 递增）。
                merged[(str(code), day)] = bar

    grouped: dict[str, list[dict]] = {}
    for (code, _day), bar in merged.items():
        grouped.setdefault(code, []).append(bar)
    for bars in grouped.values():
        bars.sort(key=lambda item: str(item.get("date") or ""))

    total = sum(len(bars) for bars in grouped.values())
    truncated = total > int(max_bars)
    if truncated:
        limit = max(0, int(max_bars))
        ordered = sorted(
            grouped,
            key=lambda code: (str(grouped[code][-1].get("date") or ""), code),
            reverse=True,
        )
        kept: dict[str, list[dict]] = {}
        budget = limit
        for code in ordered:
            bars = grouped[code]
            if len(bars) <= budget:
                kept[code] = bars
                budget -= len(bars)
        grouped = kept

    bar_dates = sorted({str(bar.get("date") or "") for bars in grouped.values()
                        for bar in bars})
    return {
        "rows": grouped,
        "truncated": truncated,
        "bar_dates": bar_dates,
        "codes": sorted(grouped),
    }


def _watermarks(table: str, size_expr: str, *, db_path=None) -> dict[str, str]:
    conn = _connect(create=False, path=db_path)
    if conn is None:
        return {}
    try:
        _ensure_schema(conn, migrate=False)
        rows = _row_list(
            conn,
            f"SELECT trade_date, MAX(created_at), COUNT(*), COALESCE(SUM({size_expr}), 0) "
            f"FROM {table} GROUP BY trade_date",
            (),
        )
    finally:
        conn.close()
    return {row[0]: _watermark_token(row[1], row[2], row[3]) for row in rows}


def prep_watermarks(*, db_path=None) -> dict[str, str]:
    return _watermarks("prep_assets", "LENGTH(payload_json)", db_path=db_path)


def auction_watermarks(*, db_path=None) -> dict[str, str]:
    return _watermarks(
        "auction_assets",
        "LENGTH(items_json) + LENGTH(COALESCE(quote_json, ''))",
        db_path=db_path,
    )


def _same_json(left_text, right_value) -> bool:
    """比较 DB 文本与解析值：按规范化 JSON 语义相等（不做文本逐字节断言）。"""
    if left_text is None:
        return right_value is None
    try:
        return _dumps(json.loads(left_text)) == _dumps(right_value)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False


def restore_prep_assets(trade_date: str, rows: list[dict], *,
                        force: bool = False, db_path=None) -> dict:
    """恢复 prep 资产。

    - 新插入行写入源端 created_at（AC3）；
    - 已存在行：内容相同 skipped、不同未 force conflicts、force 只更新 payload_json，
      **保留本地 created_at**（本地权威）。
    - 与 purge-derived 共享派生守护互斥；与 prep 当日业务锁协调；提交后使
      依赖该日 prep 血缘的竞价批次证据失效。
    """
    result = {"restored": 0, "skipped": 0, "conflicts": [], "failed": []}
    root = _assets_resource_root(db_path)
    from dragon_quant.infra.storage.resource_locks import multiple_resource_locks

    with multiple_resource_locks([
            ("derived_guard", "global", True),
            ("prep_input", trade_date, False),
            ("prep", trade_date, False),
    ], root=root):
        with _lock:
            conn = _connect(path=db_path)
            try:
                _ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                for row in rows:
                    asset_type = row.get("asset_type")
                    payload = row.get("payload")
                    if not asset_type or payload is None:
                        result["failed"].append({
                            "key": f"prep:{asset_type}", "reason": "payload 缺失或损坏"})
                        continue
                    new_text = _dumps(payload)
                    existing = conn.execute(
                        "SELECT payload_json FROM prep_assets "
                        "WHERE trade_date = ? AND asset_type = ?",
                        (trade_date, asset_type),
                    ).fetchone()
                    if existing is None:
                        conn.execute(
                            "INSERT INTO prep_assets(trade_date, asset_type, payload_json, created_at) "
                            "VALUES (?, ?, ?, COALESCE(NULLIF(?, ''), datetime('now','localtime')))",
                            (trade_date, asset_type, new_text,
                             row.get("created_at") or ""),
                        )
                        result["restored"] += 1
                    elif _same_json(existing[0], payload):
                        result["skipped"] += 1
                    elif not force:
                        result["conflicts"].append({
                            "key": f"prep:{asset_type}", "reason": "content differs"})
                    else:
                        conn.execute(
                            "UPDATE prep_assets SET payload_json = ? "
                            "WHERE trade_date = ? AND asset_type = ?",
                            (new_text, trade_date, asset_type),
                        )
                        result["restored"] += 1
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        mark_auction_evidence_invalidated(
            trade_date, reason="prep_assets_restored", db_path=db_path,
            include_prep_dependents=True)
    return result


def restore_auction_assets(trade_date: str, rows: list[dict], *,
                           force: bool = False, db_path=None) -> dict:
    """恢复竞价原始资产（逐 code）。

    quote 合并语义与写入侧一致：``quote_json = COALESCE(远端, 本地)``，
    远端 quote 为 None 时即使 force 也不得抹掉本地不可再生行情。
    恢复后使该日既有竞价批次证据失效。
    """
    result = {"restored": 0, "skipped": 0, "conflicts": [], "failed": []}
    with _auction_lock(trade_date, db_path=db_path):
        with _lock:
            conn = _connect(path=db_path)
            try:
                _ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                for row in rows:
                    code = row.get("code")
                    items = row.get("items")
                    if not code or items is None:
                        result["failed"].append({
                            "key": f"auction:{code}", "reason": "items 缺失或损坏"})
                        continue
                    name = row.get("name") or ""
                    quote = row.get("quote")
                    quote_text = _dumps(quote) if quote is not None else None
                    existing = conn.execute(
                        "SELECT name, items_json, quote_json FROM auction_assets "
                        "WHERE trade_date = ? AND code = ?",
                        (trade_date, code),
                    ).fetchone()
                    if existing is None:
                        conn.execute(
                            "INSERT INTO auction_assets(trade_date, code, name, items_json, quote_json, created_at) "
                            "VALUES (?, ?, ?, ?, ?, COALESCE(NULLIF(?, ''), datetime('now','localtime')))",
                            (trade_date, code, name, _dumps(items), quote_text,
                             row.get("created_at") or ""),
                        )
                        result["restored"] += 1
                        continue
                    same = (
                        (existing[0] or "") == name
                        and _same_json(existing[1], items)
                        and _same_json(existing[2], quote)
                    )
                    if same:
                        result["skipped"] += 1
                    elif not force:
                        result["conflicts"].append({
                            "key": f"auction:{code}", "reason": "content differs"})
                    else:
                        conn.execute(
                            "UPDATE auction_assets SET name = ?, items_json = ?, "
                            "quote_json = COALESCE(?, quote_json) "
                            "WHERE trade_date = ? AND code = ?",
                            (name, _dumps(items), quote_text, trade_date, code),
                        )
                        result["restored"] += 1
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        mark_auction_evidence_invalidated(
            trade_date, reason="auction_assets_restored", db_path=db_path)
    return result
