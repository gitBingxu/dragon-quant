"""命名账户行情缓存（``review-account --market-cache``）的 SQLite 存储契约。

独立文件：``$DQ_DATA_DIR/cache/account-market/<NAME>.sqlite3``（经
``infra.storage.paths.CACHE_DIR`` 动态解析，测试可 patch；导入/构造不创建目录）。
并发：WAL + ``busy_timeout`` + 短事务；读写分连接，网络请求在事务之外。
仅缓存模式用只读 URI 连接，不创建文件/目录，未知缺口不写盘。

行情口径：账户不复权日 K / 5 分钟 K，现行 ``turnover-v2`` 换手率契约，上海时区；
``bars`` 主键包含 provider / market / instrument_kind / code / period / adjust /
data_version / timestamp，区分 ``SH000001``（指数 999999）与裸 ``000001``。
已验证内容不可无声覆盖：发现同一时间戳核心字段冲突时保留旧值、写入 ``conflicts``
表并要求新建缓存名称刷新。
"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from dragon_quant.infra.models import KBar
from dragon_quant.review_account.market import (
    DataCoverageError, SHANGHAI, at, bar_is_valid, bar_times, event_date,
    validate_bars,
)

SCHEMA_VERSION = 3
CONTRACT_VERSION = "account-market-v1"
DATA_VERSION = "turnover-v2"
CACHE_SUBDIR = "account-market"
BUSY_TIMEOUT_MS = 5000
BUSY_TIMEOUT_S = 5.0

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_REQUIRED_METADATA = (
    "schema_version", "contract_version", "data_version", "provider",
    "name", "cache_id", "anchor_date", "created_at_ms",
)


class MarketCacheError(Exception):
    """命名缓存运行期错误的基类（必须显式终止，不得被日K兜底/事后补算吞掉）。"""


class MarketCacheUsageError(MarketCacheError):
    """用法/配置错误（非法缓存名、缺少参数、缓存不存在等）。"""


class MarketCacheCutoffError(MarketCacheError):
    """请求超出命名缓存的固定研究截止日（anchor）。"""


class MarketCacheGapError(MarketCacheError):
    """仅缓存模式遇到未知覆盖缺口；带 code/period/date 便于定位。"""

    def __init__(self, message: str, *, code: Optional[str] = None,
                 period: Optional[str] = None, date: Optional[str] = None):
        super().__init__(message)
        self.code = code
        self.period = period
        self.date = date

    def as_dict(self) -> dict:
        return {"code": self.code, "period": self.period, "date": self.date}


class MarketCacheFetchError(MarketCacheError):
    """数据源请求失败（传输/解析/空响应）且重试后仍失败。"""


class MarketCacheConflictError(MarketCacheError):
    """同一命名缓存的已验证行情出现数值冲突（保留旧值，需新建缓存）。"""


class MarketCacheCorruptError(MarketCacheError):
    """缓存文件损坏、schema/契约版本不兼容或缺失元数据。"""


def validate_cache_name(name: str) -> str:
    """校验缓存名称只含安全文件名字符（拒绝路径分隔符/空值/超长）。"""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise MarketCacheUsageError(
            "缓存名称只允许字母/数字/点/下划线/连字符，且以字母或数字开头"
            f"（最长 64 字符）：{name!r}")
    return name


def default_cache_root() -> Path:
    """动态读取 ``storage.paths.CACHE_DIR``（不在导入期捕获常量）。"""
    from dragon_quant.infra.storage import paths as _paths
    return Path(_paths.CACHE_DIR)


_bar_is_valid = bar_is_valid


def _num_conflict(old, new) -> bool:
    return float(old) != float(new)


def _core_conflicts(old: KBar, new: KBar) -> list[tuple[str, object, object]]:
    out: list[tuple[str, object, object]] = []
    for field_name in ("open", "high", "low", "close", "volume", "amount", "turnover"):
        old_v, new_v = getattr(old, field_name), getattr(new, field_name)
        if _num_conflict(old_v, new_v):
            out.append((field_name, old_v, new_v))
    # 响应首根缺少前收 → pct/chg=0；边界语义不是数据冲突。
    old_boundary = old.chg == 0 and old.pct == 0
    new_boundary = new.chg == 0 and new.pct == 0
    if not (old_boundary or new_boundary):
        for field_name in ("chg", "pct"):
            old_v, new_v = getattr(old, field_name), getattr(new, field_name)
            if _num_conflict(old_v, new_v):
                out.append((field_name, old_v, new_v))
    if old.price_basis != new.price_basis:
        out.append(("price_basis", old.price_basis, new.price_basis))
    return out


def _row_to_kbar(row) -> KBar:
    return KBar(
        timestamp=int(row["timestamp_ms"]),
        volume=float(row["volume"]),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        chg=float(row["chg"]),
        pct=float(row["pct"]),
        turnover=float(row["turnover"]),
        amount=float(row["amount"]),
        price_basis=str(row["price_basis"]),
    )


def _identity_values(identity: tuple[str, str, str, str]) -> tuple[str, str, str, str]:
    provider, market, kind, code = identity
    return str(provider), str(market), str(kind), str(code)


def _insert_conflict(conn: sqlite3.Connection, identity: tuple, *, period: str,
                     timestamp_ms: int, trade_date: str, field_name: str,
                     existing_value, incoming_value, now_ms: int,
                     anchor_date: str) -> None:
    provider, market, kind, code = _identity_values(identity)
    conn.execute(
        "INSERT INTO conflicts(provider, market, instrument_kind,"
        " code, period, adjust, data_version, timestamp_ms, trade_date,"
        " field, existing_value, incoming_value, detected_at_ms, anchor_date)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (provider, market, kind, code, period, "normal", DATA_VERSION,
         int(timestamp_ms), str(trade_date), field_name,
         None if existing_value is None else repr(existing_value),
         None if incoming_value is None else repr(incoming_value),
         int(now_ms), anchor_date))


class AccountMarketStore:
    """命名账户行情缓存的 SQLite 读写包装（无内存业务状态）。"""

    _SCHEMA_STATEMENTS = (
        "CREATE TABLE IF NOT EXISTS metadata ("
        " key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS bars ("
        " provider TEXT NOT NULL, market TEXT NOT NULL,"
        " instrument_kind TEXT NOT NULL, code TEXT NOT NULL, period TEXT NOT NULL,"
        " adjust TEXT NOT NULL, data_version TEXT NOT NULL,"
        " timestamp_ms INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL,"
        " low REAL NOT NULL, close REAL NOT NULL, volume REAL NOT NULL,"
        " amount REAL NOT NULL, chg REAL NOT NULL, pct REAL NOT NULL,"
        " turnover REAL NOT NULL, price_basis TEXT NOT NULL,"
        " PRIMARY KEY (provider, market, instrument_kind, code, period, adjust,"
        " data_version, timestamp_ms))",
        "CREATE TABLE IF NOT EXISTS daily_coverage ("
        " provider TEXT NOT NULL, market TEXT NOT NULL,"
        " instrument_kind TEXT NOT NULL, code TEXT NOT NULL, period TEXT NOT NULL,"
        " adjust TEXT NOT NULL, data_version TEXT NOT NULL, anchor_date TEXT NOT NULL,"
        " fetched_at_ms INTEGER NOT NULL, fetch_date TEXT NOT NULL,"
        " requested_days INTEGER NOT NULL, requested_count INTEGER NOT NULL,"
        " response_count INTEGER NOT NULL, stored_count INTEGER NOT NULL,"
        " first_date TEXT NOT NULL, last_date TEXT NOT NULL,"
        " history_exhausted INTEGER NOT NULL,"
        " PRIMARY KEY (provider, market, instrument_kind, code, period, adjust,"
        " data_version, anchor_date))",
        "CREATE TABLE IF NOT EXISTS intraday_coverage ("
        " provider TEXT NOT NULL, market TEXT NOT NULL,"
        " instrument_kind TEXT NOT NULL, code TEXT NOT NULL, period TEXT NOT NULL,"
        " adjust TEXT NOT NULL, data_version TEXT NOT NULL, trade_date TEXT NOT NULL,"
        " status TEXT NOT NULL, bars_count INTEGER NOT NULL, reason TEXT,"
        " source_earliest TEXT, source_latest TEXT, source_request_count INTEGER,"
        " observed_at_ms INTEGER NOT NULL,"
        " PRIMARY KEY (provider, market, instrument_kind, code, period, adjust,"
        " data_version, trade_date))",
        "CREATE TABLE IF NOT EXISTS daily_views ("
        " provider TEXT NOT NULL, market TEXT NOT NULL,"
        " instrument_kind TEXT NOT NULL, code TEXT NOT NULL, period TEXT NOT NULL,"
        " adjust TEXT NOT NULL, data_version TEXT NOT NULL, anchor_date TEXT NOT NULL,"
        " requested_upper INTEGER NOT NULL, bars_count INTEGER NOT NULL,"
        " first_timestamp_ms INTEGER NOT NULL, last_timestamp_ms INTEGER NOT NULL,"
        " first_date TEXT NOT NULL, last_date TEXT NOT NULL,"
        " fetched_at_ms INTEGER NOT NULL, fetch_date TEXT NOT NULL,"
        " PRIMARY KEY (provider, market, instrument_kind, code, period, adjust,"
        " data_version, anchor_date, requested_upper))",
        "CREATE TABLE IF NOT EXISTS conflicts ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " provider TEXT NOT NULL, market TEXT NOT NULL,"
        " instrument_kind TEXT NOT NULL, code TEXT NOT NULL, period TEXT NOT NULL,"
        " adjust TEXT NOT NULL, data_version TEXT NOT NULL,"
        " timestamp_ms INTEGER NOT NULL, trade_date TEXT NOT NULL,"
        " field TEXT NOT NULL, existing_value TEXT, incoming_value TEXT,"
        " detected_at_ms INTEGER NOT NULL, anchor_date TEXT)",
        "CREATE INDEX IF NOT EXISTS idx_bars_lookup ON bars("
        " provider, market, instrument_kind, code, period, adjust,"
        " data_version, timestamp_ms)",
    )

    def __init__(self, name: str, cache_root: Optional[Path] = None, *,
                 readonly: bool = False):
        self.name = validate_cache_name(name)
        self.readonly = bool(readonly)
        root = Path(cache_root) if cache_root is not None else default_cache_root()
        self.root = root
        self.path = root / CACHE_SUBDIR / f"{self.name}.sqlite3"

    # ─── 连接管理 ────────────────────────────────────────────────────────

    def _open_read(self) -> Optional[sqlite3.Connection]:
        if not self.path.exists():
            return None
        try:
            if self.readonly:
                from dragon_quant.infra.storage.readonly import (
                    ReadonlyUnavailable, open_readonly,
                )
                try:
                    conn = open_readonly(self.path, timeout_ms=BUSY_TIMEOUT_MS)
                except ReadonlyUnavailable as exc:
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} 无法只读打开（{exc.reason}）：{exc.detail}") from exc
                if conn is None:
                    return None
                conn.row_factory = sqlite3.Row
            else:
                conn = sqlite3.connect(str(self.path), timeout=BUSY_TIMEOUT_S)
                conn.row_factory = sqlite3.Row
                conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            return conn
        except MarketCacheError:
            raise
        except sqlite3.DatabaseError as exc:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} 无法读取（可能已损坏）：{exc}") from exc

    @contextmanager
    def _read_conn(self):
        conn = self._open_read()
        if conn is None:
            yield None
            return
        try:
            # 显式只读事务：同一方法内多条 SELECT 看到一致快照（读写竞态下
            # 不会把旧覆盖记录和新行情行误判为损坏/不一致）。
            conn.execute("BEGIN")
            yield conn
        except MarketCacheError:
            raise
        except sqlite3.DatabaseError as exc:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} 读取失败/已损坏：{exc}") from exc
        finally:
            conn.close()

    @contextmanager
    def _write_conn(self):
        if self.readonly:
            raise MarketCacheUsageError(
                f"命名缓存 {self.name} 为只读模式（--market-cache-only 不写缓存）")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=BUSY_TIMEOUT_S,
                                   isolation_level=None)
        except (sqlite3.Error, OSError) as exc:
            raise MarketCacheError(
                f"命名缓存 {self.name} 无法打开写入：{exc}") from exc
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            wal_error: Optional[Exception] = None
            for _ in range(100):
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    wal_error = None
                    break
                except sqlite3.DatabaseError as exc:
                    text = str(exc).lower()
                    if "locked" in text or "busy" in text:
                        wal_error = exc
                        time.sleep(0.05)
                        continue
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} 已损坏（无法切换 WAL）：{exc}") from exc
            if wal_error is not None:
                raise MarketCacheCorruptError(
                    f"命名缓存 {self.name} 已损坏（无法切换 WAL）：{wal_error}") from wal_error
            yield conn
        except MarketCacheError:
            raise
        except sqlite3.Error as exc:
            text = str(exc).lower()
            if "not a database" in text or "malformed" in text or "corrupt" in text:
                raise MarketCacheCorruptError(
                    f"命名缓存 {self.name} 已损坏：{exc}") from exc
            raise MarketCacheError(
                f"命名缓存 {self.name} 写入失败：{exc}") from exc
        finally:
            try:
                # 每次写操作结束后合并 WAL，保证仅缓存只读连接可直接读取主库。
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            conn.close()

    # ─── 元数据 ──────────────────────────────────────────────────────────

    def _validate_metadata(self, raw: dict) -> dict:
        data = {str(k): str(v) for k, v in raw.items()}
        missing = [key for key in _REQUIRED_METADATA if key not in data]
        if missing:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} 元数据缺失字段 {missing}，请新建缓存名称")
        if data["schema_version"] != str(SCHEMA_VERSION):
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} schema_version={data['schema_version']} "
                f"与当前 {SCHEMA_VERSION} 不兼容，请新建缓存名称")
        if data["contract_version"] != CONTRACT_VERSION:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} contract_version={data['contract_version']} "
                f"与当前 {CONTRACT_VERSION} 不兼容，请新建缓存名称")
        if data["data_version"] != DATA_VERSION:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} data_version={data['data_version']} "
                f"与当前 {DATA_VERSION} 不兼容，请新建缓存名称")
        if data["name"] != self.name:
            raise MarketCacheCorruptError(
                f"命名缓存文件 {self.path.name} 内记录的名称 {data['name']!r} "
                "与文件名不一致，请检查缓存文件")
        try:
            from datetime import date as _date
            _date.fromisoformat(data["anchor_date"])
        except ValueError as exc:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} anchor_date 非法：{data['anchor_date']!r}") from exc
        return data

    def read_metadata(self) -> Optional[dict]:
        if not self.path.exists():
            return None
        try:
            conn = self._open_read()
        except MarketCacheCorruptError:
            raise
        if conn is None:
            return None
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if tables:
                if "metadata" not in tables:
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} 缺少 metadata 表（已损坏），请新建缓存名称")
                raw = {row["key"]: row["value"]
                       for row in conn.execute("SELECT key, value FROM metadata")}
                if not raw:
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} metadata 为空（已损坏），请新建缓存名称")
                return self._validate_metadata(raw)
        except MarketCacheError:
            raise
        except sqlite3.DatabaseError as exc:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} 读取失败/已损坏：{exc}") from exc
        finally:
            conn.close()
        # 无任何表：可能是并发建库尚未提交（读快照看不到未提交 DDL），也可能是
        # 空文件/损坏文件。只缓存模式一律视为不可用（不创建/修复）。
        if self.readonly:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} 无任何表（已损坏或未初始化），"
                "请先用 --market-cache 建立缓存")
        if self.path.stat().st_size == 0:
            return None
        with self._write_conn() as wconn:
            wconn.execute("BEGIN IMMEDIATE")
            try:
                tables2 = {row[0] for row in wconn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if tables2:
                    if "metadata" not in tables2:
                        raise MarketCacheCorruptError(
                            f"命名缓存 {self.name} 缺少 metadata 表（已损坏），请新建缓存名称")
                    raw = {row["key"]: row["value"] for row in wconn.execute(
                        "SELECT key, value FROM metadata")}
                    if not raw:
                        raise MarketCacheCorruptError(
                            f"命名缓存 {self.name} metadata 为空（已损坏），请新建缓存名称")
                    existing = self._validate_metadata(raw)
                    wconn.execute("COMMIT")
                    return existing
                wconn.execute("ROLLBACK")
            except Exception:
                try:
                    wconn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        raise MarketCacheCorruptError(
            f"命名缓存 {self.name} 无任何表（已损坏），请新建缓存名称")

    def initialize(self, *, metadata: dict,
                   index_identity: tuple[str, str, str, str],
                   index_bars: list[KBar], requested_days: int,
                   requested_count: int, response_count: int,
                   history_exhausted: bool, fetch_date: str,
                   now_ms: int) -> dict:
        """原子创建 schema+metadata+指数日K+首条覆盖；并发时胜者元数据胜出。"""
        anchor_date = str(metadata["anchor_date"])
        with self._write_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if tables:
                    if "metadata" not in tables:
                        raise MarketCacheCorruptError(
                            f"命名缓存 {self.name} 缺少 metadata 表（已损坏）")
                    raw = {row["key"]: row["value"]
                           for row in conn.execute("SELECT key, value FROM metadata")}
                    if not raw:
                        raise MarketCacheCorruptError(
                            f"命名缓存 {self.name} metadata 为空（已损坏）")
                    existing = self._validate_metadata(raw)
                    conn.execute("COMMIT")
                    return existing
                for statement in self._SCHEMA_STATEMENTS:
                    conn.execute(statement)
                for key, value in metadata.items():
                    conn.execute(
                        "INSERT INTO metadata(key, value) VALUES(?, ?)",
                        (str(key), str(value)))
                self._insert_bars(conn, index_identity, "day", index_bars)
                self._upsert_daily_coverage(
                    conn, index_identity, anchor_date,
                    fetched_at_ms=now_ms, fetch_date=fetch_date,
                    requested_days=requested_days,
                    requested_count=requested_count,
                    response_count=response_count,
                    stored_count=len(index_bars),
                    history_exhausted=history_exhausted,
                    bars=index_bars)
                self._insert_daily_view(
                    conn, index_identity, anchor_date, sorted(
                        index_bars, key=lambda b: b.timestamp),
                    requested_upper=max(int(requested_days), len(index_bars)),
                    now_ms=now_ms, fetch_date=fetch_date)
                conn.execute("COMMIT")
                return self._validate_metadata(
                    {str(k): str(v) for k, v in metadata.items()})
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    # ─── 通用读写辅助 ────────────────────────────────────────────────────

    @staticmethod
    def _insert_bars(conn: sqlite3.Connection, identity: tuple, period: str,
                     bars: list[KBar]) -> None:
        provider, market, kind, code = _identity_values(identity)
        for bar in bars:
            conn.execute(
                "INSERT INTO bars(provider, market, instrument_kind, code, period,"
                " adjust, data_version, timestamp_ms, open, high, low, close,"
                " volume, amount, chg, pct, turnover, price_basis)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (provider, market, kind, code, period, "normal", DATA_VERSION,
                 int(bar.timestamp), float(bar.open), float(bar.high),
                 float(bar.low), float(bar.close), float(bar.volume),
                 float(bar.amount), float(bar.chg), float(bar.pct),
                 float(bar.turnover), str(bar.price_basis)))

    @staticmethod
    def _upsert_daily_coverage(conn: sqlite3.Connection, identity: tuple,
                               anchor_date: str, *, fetched_at_ms: int,
                               fetch_date: str, requested_days: int,
                               requested_count: int, response_count: int,
                               stored_count: int, history_exhausted: bool,
                               bars: list[KBar]) -> None:
        provider, market, kind, code = _identity_values(identity)
        dates = sorted(event_date(bar.timestamp) for bar in bars)
        first_date = dates[0] if dates else ""
        last_date = dates[-1] if dates else ""
        conn.execute(
            "INSERT INTO daily_coverage(provider, market, instrument_kind, code,"
            " period, adjust, data_version, anchor_date, fetched_at_ms,"
            " fetch_date, requested_days, requested_count, response_count,"
            " stored_count, first_date, last_date, history_exhausted)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(provider, market, instrument_kind, code, period, adjust,"
            " data_version, anchor_date) DO UPDATE SET"
            " fetched_at_ms=excluded.fetched_at_ms,"
            " fetch_date=excluded.fetch_date,"
            " requested_days=excluded.requested_days,"
            " requested_count=excluded.requested_count,"
            " response_count=excluded.response_count,"
            " stored_count=excluded.stored_count,"
            " first_date=excluded.first_date,"
            " last_date=excluded.last_date,"
            " history_exhausted=excluded.history_exhausted",
            (provider, market, kind, code, "day", "normal", DATA_VERSION,
             anchor_date, int(fetched_at_ms), str(fetch_date),
             int(requested_days), int(requested_count), int(response_count),
             int(stored_count), first_date, last_date,
             1 if history_exhausted else 0))

    @staticmethod
    def _insert_daily_view(conn: sqlite3.Connection, identity: tuple,
                           anchor_date: str, bars: list[KBar], *,
                           requested_upper: int, now_ms: int,
                           fetch_date: str) -> None:
        if not bars:
            raise MarketCacheError("日K冻结视图不能为空")
        provider, market, kind, code = _identity_values(identity)
        first = bars[0]
        last = bars[-1]
        conn.execute(
            "INSERT INTO daily_views(provider, market, instrument_kind, code,"
            " period, adjust, data_version, anchor_date, requested_upper,"
            " bars_count, first_timestamp_ms, last_timestamp_ms, first_date,"
            " last_date, fetched_at_ms, fetch_date)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (provider, market, kind, code, "day", "normal", DATA_VERSION,
             anchor_date, int(requested_upper), len(bars),
             int(first.timestamp), int(last.timestamp),
             event_date(first.timestamp), event_date(last.timestamp),
             int(now_ms), str(fetch_date)))

    @staticmethod
    def _parse_bars(rows, context: str) -> list[KBar]:
        bars: list[KBar] = []
        for row in rows:
            try:
                bar = _row_to_kbar(row)
            except (TypeError, ValueError) as exc:
                raise MarketCacheCorruptError(
                    f"命名缓存行损坏（{context}）：{exc}") from exc
            if not _bar_is_valid(bar):
                raise MarketCacheCorruptError(
                    f"命名缓存行数值无效（{context}, timestamp={bar.timestamp}）")
            bars.append(bar)
        bars.sort(key=lambda b: b.timestamp)
        if len({b.timestamp for b in bars}) != len(bars):
            raise MarketCacheCorruptError(f"命名缓存存在重复时间戳（{context}）")
        return bars

    # ─── 日 K ────────────────────────────────────────────────────────────

    def get_daily_coverage(self, identity: tuple[str, str, str, str],
                           anchor_date: str) -> Optional[dict]:
        provider, market, kind, code = _identity_values(identity)
        with self._read_conn() as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT * FROM daily_coverage WHERE provider=? AND market=?"
                " AND instrument_kind=? AND code=? AND period='day' AND adjust='normal'"
                " AND data_version=? AND anchor_date=?",
                (provider, market, kind, code, DATA_VERSION, anchor_date)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["history_exhausted"] = bool(result["history_exhausted"])
            return result

    def load_daily_snapshot(self, identity: tuple[str, str, str, str],
                            anchor_date: str) -> tuple[list[KBar], Optional[dict]]:
        """同一只读快照返回（已验证日K bars, 覆盖记录），用于命中判断避免竞态。"""
        provider, market, kind, code = _identity_values(identity)
        with self._read_conn() as conn:
            if conn is None:
                return [], None
            coverage_row = conn.execute(
                "SELECT * FROM daily_coverage WHERE provider=? AND market=?"
                " AND instrument_kind=? AND code=? AND period='day' AND adjust='normal'"
                " AND data_version=? AND anchor_date=?",
                (provider, market, kind, code, DATA_VERSION, anchor_date)).fetchone()
            coverage = dict(coverage_row) if coverage_row is not None else None
            if coverage is not None:
                coverage["history_exhausted"] = bool(
                    coverage["history_exhausted"])
            rows = conn.execute(
                "SELECT * FROM bars WHERE provider=? AND market=? AND instrument_kind=?"
                " AND code=? AND period='day' AND adjust='normal' AND data_version=?"
                " ORDER BY timestamp_ms",
                (provider, market, kind, code, DATA_VERSION)).fetchall()
            if not rows:
                if coverage is not None and int(coverage["stored_count"]) > 0:
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} 日K覆盖记录存在但行情行为空（code={code}）")
                return [], coverage
            bars = self._parse_bars(
                rows, f"day {market}{code} anchor={anchor_date}")
            if coverage is None:
                raise MarketCacheCorruptError(
                    f"命名缓存 {self.name} 日K缺少覆盖记录（code={code}）")
            beyond = [b for b in bars if event_date(b.timestamp) > anchor_date]
            if beyond:
                raise MarketCacheCorruptError(
                    f"命名缓存 {self.name} 日K存在晚于截止日的行情（code={code}）")
            if len(bars) != int(coverage["stored_count"]):
                raise MarketCacheCorruptError(
                    f"命名缓存 {self.name} 日K行数({len(bars)})与覆盖记录"
                    f"({coverage['stored_count']})不一致（code={code}）")
            dates = [event_date(b.timestamp) for b in bars]
            if dates[0] != coverage["first_date"] or dates[-1] != coverage["last_date"]:
                raise MarketCacheCorruptError(
                    f"命名缓存 {self.name} 日K边界与覆盖记录不一致（code={code}）")
            return bars, coverage

    def load_daily_bars(self, identity: tuple[str, str, str, str],
                        anchor_date: str) -> list[KBar]:
        bars, _ = self.load_daily_snapshot(identity, anchor_date)
        return bars

    def list_daily_views(self, identity: tuple[str, str, str, str],
                         anchor_date: str) -> list[dict]:
        """已发布的冻结日K视图分档（按请求根数上界升序）。"""
        provider, market, kind, code = _identity_values(identity)
        with self._read_conn() as conn:
            if conn is None:
                return []
            rows = conn.execute(
                "SELECT * FROM daily_views WHERE provider=? AND market=?"
                " AND instrument_kind=? AND code=? AND period='day'"
                " AND adjust='normal' AND data_version=? AND anchor_date=?"
                " ORDER BY requested_upper",
                (provider, market, kind, code, DATA_VERSION,
                 anchor_date)).fetchall()
            return [dict(row) for row in rows]

    def load_daily_view_by_upper(self, identity: tuple[str, str, str, str],
                                 anchor_date: str,
                                 requested_upper: int
                                 ) -> tuple[list[KBar], Optional[dict]]:
        """同一只读事务返回指定冻结视图边界内的已验证行情行与视图行。"""
        provider, market, kind, code = _identity_values(identity)
        with self._read_conn() as conn:
            if conn is None:
                return [], None
            row = conn.execute(
                "SELECT * FROM daily_views WHERE provider=? AND market=?"
                " AND instrument_kind=? AND code=? AND period='day'"
                " AND adjust='normal' AND data_version=? AND anchor_date=?"
                " AND requested_upper=?",
                (provider, market, kind, code, DATA_VERSION, anchor_date,
                 int(requested_upper))).fetchone()
            if row is None:
                return [], None
            view = dict(row)
            bar_rows = conn.execute(
                "SELECT * FROM bars WHERE provider=? AND market=?"
                " AND instrument_kind=? AND code=? AND period='day'"
                " AND adjust='normal' AND data_version=?"
                " AND timestamp_ms>=? AND timestamp_ms<=?"
                " ORDER BY timestamp_ms",
                (provider, market, kind, code, DATA_VERSION,
                 int(view["first_timestamp_ms"]),
                 int(view["last_timestamp_ms"]))).fetchall()
            bars = self._parse_bars(
                bar_rows, f"day view {market}{code} anchor={anchor_date}"
                            f" upper={requested_upper}")
            if (not bars or len(bars) != int(view["bars_count"])
                    or int(bars[0].timestamp) != int(view["first_timestamp_ms"])
                    or int(bars[-1].timestamp) != int(view["last_timestamp_ms"])
                    or event_date(bars[0].timestamp) != str(view["first_date"])
                    or event_date(bars[-1].timestamp) != str(view["last_date"])
                    or event_date(bars[-1].timestamp) > anchor_date):
                raise MarketCacheCorruptError(
                    f"命名缓存 {self.name} 日K冻结视图与行情行不一致"
                    f"（code={code} anchor={anchor_date} "
                    f"requested_upper={requested_upper}）")
            return bars, view

    def save_daily_history(self, *, identity: tuple[str, str, str, str],
                           anchor_date: str, bars: list[KBar],
                           requested_days: int, requested_count: int,
                           response_count: int, history_exhausted: bool,
                           now_ms: int, fetch_date: str) -> dict:
        """原子合并日K响应；只允许带重叠证据的扩展，旧窗口视图保持不变。

        覆盖契约：
        * 响应末端必须等于固定 anchor（陈旧/截短尾部拒绝，不视为覆盖完整）；
        * 已存在历史时，重叠区间内日期成员必须与已保存窗口一致（不新增旧窗口
          内部缺行、不消失旧行），核心数值冲突或成员变化保留旧视图并记录冲突；
        * 与已有历史完全不相交的响应不能拼接为一份完整历史，同样拒绝；
        * 新的行只允许出现在已观测窗口的首/尾之外（正常向前/向后扩展）；
        * ``requested_days`` 记录已观测的调用方请求窗口（取最大值）；
          ``history_exhausted`` 仅记录本次响应是否短于逻辑请求根数，不代表供应商
          历史耗尽，也不跨响应永久 OR。
        """
        truncated = [bar for bar in bars
                     if event_date(bar.timestamp) <= anchor_date]
        if not truncated:
            raise MarketCacheFetchError(
                f"日K响应在固定截止日 {anchor_date} 前无有效行情")
        invalid = [bar.timestamp for bar in truncated
                   if not isinstance(bar, KBar) or not _bar_is_valid(bar)]
        if invalid:
            raise MarketCacheFetchError(
                f"日K响应包含无效数值 timestamp={invalid[:3]}")
        ordered_response = sorted(truncated, key=lambda b: b.timestamp)
        seen_ts = set()
        for bar in ordered_response:
            if bar.timestamp in seen_ts:
                raise MarketCacheFetchError(
                    f"日K响应时间戳重复：{bar.timestamp}")
            seen_ts.add(bar.timestamp)
        response_dates = {event_date(bar.timestamp) for bar in ordered_response}
        response_first = min(response_dates)
        response_last = max(response_dates)
        provider, market, kind, code = _identity_values(identity)
        conflict_error: Optional[MarketCacheConflictError] = None
        result_cov: Optional[dict] = None
        with self._write_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_rows = conn.execute(
                    "SELECT * FROM bars WHERE provider=? AND market=?"
                    " AND instrument_kind=? AND code=? AND period='day'"
                    " AND adjust='normal' AND data_version=?",
                    (provider, market, kind, code, DATA_VERSION)).fetchall()
                existing = {bar.timestamp: bar for bar in self._parse_bars(
                    existing_rows, f"day {market}{code}")}
                old_cov_row = conn.execute(
                    "SELECT * FROM daily_coverage WHERE provider=? AND market=?"
                    " AND instrument_kind=? AND code=? AND period='day'"
                    " AND adjust='normal' AND data_version=? AND anchor_date=?",
                    (provider, market, kind, code, DATA_VERSION,
                     anchor_date)).fetchone()
                old_cov = dict(old_cov_row) if old_cov_row is not None else None
                view_rows = conn.execute(
                    "SELECT requested_upper FROM daily_views WHERE provider=?"
                    " AND market=? AND instrument_kind=? AND code=?"
                    " AND period='day' AND adjust='normal' AND data_version=?"
                    " AND anchor_date=?",
                    (provider, market, kind, code, DATA_VERSION,
                     anchor_date)).fetchall()
                existing_max_upper = max(
                    (int(row["requested_upper"]) for row in view_rows),
                    default=None)
                if existing and old_cov is None:
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} 日K存在历史行但缺少覆盖记录"
                        f"（code={code}）")
                if old_cov is not None and int(old_cov["stored_count"]) > 0 and not existing:
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} 日K覆盖记录存在但行情行为空"
                        f"（code={code}）")
                conflict_rows: list[tuple] = []
                for bar in ordered_response:
                    old = existing.get(bar.timestamp)
                    if old is None:
                        continue
                    for field_name, old_v, new_v in _core_conflicts(old, bar):
                        conflict_rows.append((
                            bar.timestamp, event_date(bar.timestamp),
                            field_name, old_v, new_v))
                if existing:
                    existing_by_date = {event_date(bar.timestamp): bar
                                        for bar in existing.values()}
                    existing_dates = set(existing_by_date)
                    efirst, elast = min(existing_dates), max(existing_dates)
                    overlap_low = max(efirst, response_first)
                    overlap_high = min(elast, response_last)
                    if overlap_low > overlap_high:
                        conflict_rows.append((
                            ordered_response[0].timestamp, response_first,
                            "coverage_range", f"{efirst}..{elast}",
                            f"{response_first}..{response_last}"))
                    else:
                        e_span = {d for d in existing_dates
                                  if overlap_low <= d <= overlap_high}
                        r_span = {d for d in response_dates
                                  if overlap_low <= d <= overlap_high}
                        for missing_day in sorted(r_span - e_span):
                            bar = next(b for b in ordered_response
                                       if event_date(b.timestamp) == missing_day)
                            conflict_rows.append((
                                bar.timestamp, missing_day,
                                "membership_added", None, "present"))
                        for gone_day in sorted(e_span - r_span):
                            bar = existing_by_date[gone_day]
                            conflict_rows.append((
                                bar.timestamp, gone_day,
                                "membership_removed", "present", None))
                if conflict_rows:
                    for ts, trade_date, field_name, old_v, new_v in conflict_rows:
                        _insert_conflict(
                            conn, identity, period="day", timestamp_ms=ts,
                            trade_date=trade_date, field_name=field_name,
                            existing_value=old_v, incoming_value=new_v,
                            now_ms=now_ms, anchor_date=anchor_date)
                    conn.execute("COMMIT")
                    ts, trade_date, field_name, old_v, new_v = conflict_rows[0]
                    conflict_error = MarketCacheConflictError(
                        f"命名缓存 {self.name} 日K内容/覆盖成员冲突（code={code},"
                        f" period=day, date={trade_date}, field={field_name}:"
                        f" existing={old_v!r} incoming={new_v!r}）；已保留旧视图，"
                        "请新建缓存名称重新采集")
                elif response_last != anchor_date:
                    # 陈旧/截短末端：不视为任何所需区间完整，不写入/不改旧视图。
                    raise MarketCacheFetchError(
                        f"日K响应末端 {response_last} 未覆盖固定截止日 "
                        f"{anchor_date}（陈旧或截短响应不能视为完整覆盖）")
                else:
                    new_bars = [bar for bar in ordered_response
                                if bar.timestamp not in existing]
                    if new_bars:
                        self._insert_bars(conn, identity, "day", new_bars)
                    all_bars = sorted(list(existing.values()) + new_bars,
                                      key=lambda b: b.timestamp)
                    merged_requested_days = max(
                        int(old_cov["requested_days"]) if old_cov else 0,
                        int(requested_days))
                    # 仅记录本次响应是否短于逻辑请求根数（信息字段），
                    # 不作为供应商历史耗尽的结论，也不跨响应永久 OR。
                    response_short = bool(history_exhausted)
                    self._upsert_daily_coverage(
                        conn, identity, anchor_date,
                        fetched_at_ms=now_ms, fetch_date=fetch_date,
                        requested_days=merged_requested_days,
                        requested_count=requested_count,
                        response_count=response_count,
                        stored_count=len(all_bars),
                        history_exhausted=response_short,
                        bars=all_bars)
                    # 冻结本次（若请求窗口已被并发发布的更大视图覆盖则保持
                    # 已发布胜者，不新增冲突分档）：视图边界为此刻全量已验证
                    # 行情，后续补采只追加更早行，旧视图切片保持不变。
                    view_covered = (existing_max_upper is not None
                                    and existing_max_upper >= int(requested_days))
                    inserted_upper = None
                    if not view_covered:
                        inserted_upper = max(int(requested_days), len(all_bars))
                        self._insert_daily_view(
                            conn, identity, anchor_date, all_bars,
                            requested_upper=inserted_upper,
                            now_ms=now_ms, fetch_date=fetch_date)
                    conn.execute("COMMIT")
                    result_cov = {
                        "requested_days": merged_requested_days,
                        "requested_count": int(requested_count),
                        "response_count": int(response_count),
                        "stored_count": len(all_bars),
                        "history_exhausted": response_short,
                        "first_date": event_date(all_bars[0].timestamp),
                        "last_date": event_date(all_bars[-1].timestamp),
                        "requested_upper": inserted_upper,
                    }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        if conflict_error is not None:
            raise conflict_error
        if result_cov is None:
            raise MarketCacheError(f"命名缓存 {self.name} 日K写入未提交")
        return result_cov

    # ─── 5 分钟 K ────────────────────────────────────────────────────────

    def get_intraday_coverage(self, identity: tuple[str, str, str, str],
                              trade_date: str) -> Optional[dict]:
        provider, market, kind, code = _identity_values(identity)
        with self._read_conn() as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT * FROM intraday_coverage WHERE provider=? AND market=?"
                " AND instrument_kind=? AND code=? AND period='5min'"
                " AND adjust='normal' AND data_version=? AND trade_date=?",
                (provider, market, kind, code, DATA_VERSION, trade_date)).fetchone()
            return dict(row) if row is not None else None

    def load_intraday_bars(self, identity: tuple[str, str, str, str],
                           trade_date: str) -> list[KBar]:
        provider, market, kind, code = _identity_values(identity)
        with self._read_conn() as conn:
            if conn is None:
                return []
            day_start = at(trade_date, "00:00")
            day_end = day_start + 86_400_000
            rows = conn.execute(
                "SELECT * FROM bars WHERE provider=? AND market=? AND instrument_kind=?"
                " AND code=? AND period='5min' AND adjust='normal' AND data_version=?"
                " AND timestamp_ms>=? AND timestamp_ms<?"
                " ORDER BY timestamp_ms",
                (provider, market, kind, code, DATA_VERSION,
                 day_start, day_end)).fetchall()
            # SQL 时间戳范围已限定到本日；防御性再按上海自然日过滤。
            bars = [bar for bar in self._parse_bars(
                rows, f"5min {market}{code} {trade_date}")
                if event_date(bar.timestamp) == trade_date]
            return bars

    def save_intraday_fetch(self, *, identity: tuple[str, str, str, str],
                            anchor_date: str, requested_day: str,
                            raw_bars: list[KBar], requested_count: int,
                            trading_days: list[str], now_ms: int,
                            fetch_date: str) -> None:
        """按上海交易日拆分完整响应：完整日入库，部分/未返回写入观测缺失。

        * 仅通过逐根数值/时间槽校验、但不足 48 根的真实部分响应才记为 partial；
          非法数值/时间戳响应整体拒绝为 fetch 错误（可重试，不形成永久状态）。
        * 已有 complete 日不可降级；已有 observed_unavailable 观测保持稳定，后续
          complete 若与之冲突则保留旧状态、写 conflicts 并明确报错（新建名称刷新）。
        """
        filtered: list[KBar] = []
        for bar in raw_bars:
            if not isinstance(bar, KBar) or not _bar_is_valid(bar):
                raise MarketCacheFetchError(
                    "5分钟K响应包含无效OHLC/量额/换手率或非法时间戳")
            if event_date(bar.timestamp) > anchor_date:
                continue
            filtered.append(bar)
        grouped: dict[str, list[KBar]] = {}
        for bar in filtered:
            grouped.setdefault(event_date(bar.timestamp), []).append(bar)
        complete: dict[str, list[KBar]] = {}
        partial: dict[str, int] = {}
        for day, day_bars in grouped.items():
            ordered = sorted(day_bars, key=lambda b: b.timestamp)
            expected = bar_times(day)
            expected_set = set(expected)
            ts_list = [bar.timestamp for bar in ordered]
            if (len(set(ts_list)) != len(ts_list)
                    or any(ts not in expected_set for ts in ts_list)):
                raise MarketCacheFetchError(
                    f"5分钟K响应包含非法或重复时间戳（day={day}）")
            if ts_list == expected:
                try:
                    complete[day] = validate_bars(ordered, day)
                except DataCoverageError as exc:
                    raise MarketCacheFetchError(
                        f"5分钟K完整日校验失败（day={day}）：{exc}") from exc
            else:
                partial[day] = len(ordered)
        target_days = {day for day in trading_days
                       if requested_day <= day <= anchor_date}
        target_days.add(requested_day)
        # 仅对本次请求范围内的交易日记录部分响应；响应窗口边界截断的更早日期
        # 不永久记为缺失，避免将来回测更早区间时被误判不可用。
        partial = {day: count for day, count in partial.items()
                   if day in target_days}
        missing = sorted(day for day in target_days
                         if day <= anchor_date
                         and day not in complete and day not in partial)
        provider, market, kind, code = _identity_values(identity)
        conflict_error: Optional[MarketCacheConflictError] = None
        with self._write_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_cov_rows = conn.execute(
                    "SELECT * FROM intraday_coverage WHERE provider=? AND market=?"
                    " AND instrument_kind=? AND code=? AND period='5min'"
                    " AND adjust='normal' AND data_version=?",
                    (provider, market, kind, code, DATA_VERSION)).fetchall()
                existing_cov = {row["trade_date"]: dict(row)
                                for row in existing_cov_rows}
                conflicts = []
                for day, day_bars in sorted(complete.items()):
                    cov = existing_cov.get(day)
                    if cov and cov["status"] == "observed_unavailable":
                        # 已观测缺失冻结：后续 complete 与旧观测冲突，不得无声升级。
                        conflicts.append((
                            day, day_bars[0].timestamp, "coverage_status",
                            f"{cov.get('status')}:{cov.get('reason')}",
                            f"complete:{len(day_bars)}"))
                        continue
                    existing_day_rows = conn.execute(
                        "SELECT * FROM bars WHERE provider=? AND market=?"
                        " AND instrument_kind=? AND code=? AND period='5min'"
                        " AND adjust='normal' AND data_version=?"
                        " AND timestamp_ms>=? AND timestamp_ms<=?",
                        (provider, market, kind, code, DATA_VERSION,
                         day_bars[0].timestamp, day_bars[-1].timestamp)).fetchall()
                    existing_bars = {bar.timestamp: bar for bar in self._parse_bars(
                        existing_day_rows, f"5min {market}{code} {day}")}
                    if cov and cov["status"] == "complete":
                        if len(existing_bars) != len(day_bars):
                            raise MarketCacheCorruptError(
                                f"命名缓存 {self.name} 分时覆盖完整但行情根数不符"
                                f"（code={code} day={day}）")
                        for bar in day_bars:
                            old = existing_bars.get(bar.timestamp)
                            if old is None:
                                raise MarketCacheCorruptError(
                                    f"命名缓存 {self.name} 分时覆盖完整但缺行"
                                    f"（code={code} day={day}）")
                            for field_name, old_v, new_v in _core_conflicts(old, bar):
                                conflicts.append((day, bar.timestamp, field_name,
                                                  old_v, new_v))
                    elif existing_bars:
                        for bar in day_bars:
                            old = existing_bars.get(bar.timestamp)
                            if old is None:
                                continue
                            for field_name, old_v, new_v in _core_conflicts(old, bar):
                                conflicts.append((day, bar.timestamp, field_name,
                                                  old_v, new_v))
                if conflicts:
                    for day, ts, field_name, old_v, new_v in conflicts:
                        _insert_conflict(
                            conn, identity, period="5min", timestamp_ms=ts,
                            trade_date=day, field_name=field_name,
                            existing_value=old_v, incoming_value=new_v,
                            now_ms=now_ms, anchor_date=anchor_date)
                    conn.execute("COMMIT")
                    day, ts, field_name, old_v, new_v = conflicts[0]
                    conflict_error = MarketCacheConflictError(
                        f"命名缓存 {self.name} 5分钟K内容/观测状态冲突（code={code},"
                        f" period=5min, date={day}, timestamp={ts},"
                        f" field={field_name}: existing={old_v!r}"
                        f" incoming={new_v!r}）；已保留旧状态/旧值，"
                        "请新建缓存名称重新采集")
                else:
                    for day, day_bars in sorted(complete.items()):
                        cov = existing_cov.get(day)
                        if cov and cov["status"] == "complete":
                            continue  # 已验证完整内容保持稳定
                        existing_ts = {bar.timestamp for bar in self._parse_bars(
                            conn.execute(
                                "SELECT * FROM bars WHERE provider=? AND market=?"
                                " AND instrument_kind=? AND code=? AND period='5min'"
                                " AND adjust='normal' AND data_version=?"
                                " AND timestamp_ms>=? AND timestamp_ms<=?",
                                (provider, market, kind, code, DATA_VERSION,
                                 day_bars[0].timestamp, day_bars[-1].timestamp)
                            ).fetchall(), f"5min {market}{code} {day}")}
                        new_bars = [bar for bar in day_bars
                                    if bar.timestamp not in existing_ts]
                        if new_bars:
                            self._insert_bars(conn, identity, "5min", new_bars)
                        self._upsert_intraday_coverage(
                            conn, identity, day, status="complete",
                            bars_count=len(day_bars), reason=None,
                            source_earliest=requested_day,
                            source_latest=anchor_date,
                            source_request_count=requested_count,
                            observed_at_ms=now_ms)
                    for day, count in sorted(partial.items()):
                        cov = existing_cov.get(day)
                        if cov and cov["status"] == "complete":
                            continue  # 完整内容不降级
                        if cov:
                            continue  # 既有观测缺失保持稳定
                        self._upsert_intraday_coverage(
                            conn, identity, day, status="observed_unavailable",
                            bars_count=count, reason="partial",
                            source_earliest=requested_day,
                            source_latest=anchor_date,
                            source_request_count=requested_count,
                            observed_at_ms=now_ms)
                    for day in missing:
                        if day in existing_cov:
                            continue
                        self._upsert_intraday_coverage(
                            conn, identity, day, status="observed_unavailable",
                            bars_count=0, reason="not_returned",
                            source_earliest=requested_day,
                            source_latest=anchor_date,
                            source_request_count=requested_count,
                            observed_at_ms=now_ms)
                    conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        if conflict_error is not None:
            raise conflict_error

    @staticmethod
    def _upsert_intraday_coverage(conn: sqlite3.Connection, identity: tuple,
                                  trade_date: str, *, status: str, bars_count: int,
                                  reason: Optional[str], source_earliest: str,
                                  source_latest: str, source_request_count: int,
                                  observed_at_ms: int) -> None:
        provider, market, kind, code = _identity_values(identity)
        conn.execute(
            "INSERT INTO intraday_coverage(provider, market, instrument_kind,"
            " code, period, adjust, data_version, trade_date, status, bars_count,"
            " reason, source_earliest, source_latest, source_request_count,"
            " observed_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(provider, market, instrument_kind, code, period, adjust,"
            " data_version, trade_date) DO UPDATE SET"
            " status=excluded.status, bars_count=excluded.bars_count,"
            " reason=excluded.reason, source_earliest=excluded.source_earliest,"
            " source_latest=excluded.source_latest,"
            " source_request_count=excluded.source_request_count,"
            " observed_at_ms=excluded.observed_at_ms",
            (provider, market, kind, code, "5min", "normal", DATA_VERSION,
             trade_date, status, int(bars_count), reason, source_earliest,
             source_latest, int(source_request_count), int(observed_at_ms)))

    # ─── 统计 ────────────────────────────────────────────────────────────

    def coverage_stats(self) -> dict:
        with self._read_conn() as conn:
            if conn is None:
                return {
                    "daily_coverage_rows": 0,
                    "daily_views": 0,
                    "intraday_complete_days": 0,
                    "intraday_observed_unavailable_days": 0,
                    "intraday_partial_days": 0,
                    "intraday_not_returned_days": 0,
                    "conflicts": 0,
                }
            def count(sql: str) -> int:
                row = conn.execute(sql).fetchone()
                return int(row[0]) if row else 0
            complete = count(
                "SELECT COUNT(*) FROM intraday_coverage WHERE status='complete'")
            partial = count(
                "SELECT COUNT(*) FROM intraday_coverage WHERE"
                " status='observed_unavailable' AND reason='partial'")
            not_returned = count(
                "SELECT COUNT(*) FROM intraday_coverage WHERE"
                " status='observed_unavailable' AND reason='not_returned'")
            return {
                "daily_coverage_rows": count(
                    "SELECT COUNT(*) FROM daily_coverage"),
                "daily_views": count("SELECT COUNT(*) FROM daily_views"),
                "intraday_complete_days": complete,
                "intraday_observed_unavailable_days": partial + not_returned,
                "intraday_partial_days": partial,
                "intraday_not_returned_days": not_returned,
                "conflicts": count("SELECT COUNT(*) FROM conflicts"),
            }
