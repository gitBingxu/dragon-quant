"""sim-trade 可观测性：结构化事件 JSONL、有界异步写入、只读查询与 health。

方向：``main/worker/commands -> lifecycle -> observability``；本模块只依赖标准库
与 runtime clock / 数据目录路径，不 import ``lifecycle/main``，不写
``dragon.db``/``assets.db``，不触网、不构造 provider/broker。

约束摘要：
* 事件字段严格白名单 + 按值脱敏（账户明文只输出 hash key；token/配置/raw/栈不落盘）；
* 单写者线程 + 有界队列，``emit`` 永不阻塞/抛出，写失败与丢弃只计数；
* 单文件 4 MiB 轮转（保留当前 + .1），30 天仅清理本账户已结束且租约空闲的旧日志；
* 查询只读、有界、拒绝符号链接/路径穿越/跨账户；``status`` 的 health 只读计算。
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import queue
import re
import stat
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.storage import paths as storage_paths

SHANGHAI = timedelta(hours=8)
SCHEMA = 1
EVENT_FILE_SUFFIX = ".events.jsonl"
ROTATED_SUFFIX = ".events.jsonl.1"
MAX_LINE_BYTES = 4096
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_STRING = 240
MAX_MESSAGE = 500
MAX_LIST = 20
MAX_DEPTH = 2
QUEUE_SIZE = 256
TICK_BUDGET = 60
SCAN_LIMIT_BYTES = 16 * 1024 * 1024
RETENTION_DAYS = 30
CLEANUP_MAX_FILES = 50
CLEANUP_MAX_SECONDS = 0.2

LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}
_KINDS = {"control", "intent", "fact", "applied"}
_EVENT_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_DATE_RE = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,40}$")
_FILE_RE = re.compile(
    r"^(?P<key>[0-9a-f]{24})-(?P<date>\d{8})-"
    r"(?P<run>[A-Za-z0-9_.-]{1,64})\.events\.jsonl(?P<rot>\.1)?$")
_TOOLONG_MARK = object()


class ObservabilityError(ValueError):
    """观察者层安全错误（只读查询参数/路径校验；不进入交易路径）。"""


class ObservabilityPathError(ObservabilityError):
    """拒绝符号链接/路径穿越/非普通文件。"""


class EventRefused(ValueError):
    """事件内容被拒绝（内部/测试可见，不抛进交易路径）。"""


class FollowObserverClosed(Exception):
    """观察者输出/轮询回调已关闭：终止只读跟随，不吞掉。"""


def _tz() -> Any:
    from datetime import timezone
    return timezone(SHANGHAI)


def _now(clock_obj=None) -> datetime:
    source = clock_obj or runtime_clock
    return source.now(_tz())


def _iso(value: datetime) -> str:
    return value.astimezone(_tz()).strftime("%Y-%m-%dT%H:%M:%S")


def _iso_ms(value: datetime) -> str:
    return value.astimezone(_tz()).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]


def _parse_iso(text: Any) -> Optional[datetime]:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_tz())
    return parsed


def _parse_iso_ms(text: Any) -> Optional[int]:
    parsed = _parse_iso(text)
    if parsed is None:
        return None
    return int(parsed.timestamp() * 1000)


def account_key(account_id: str) -> str:
    return hashlib.sha256(str(account_id or "").encode("utf-8")).hexdigest()[:24]


def normalize_date(value: Any) -> str:
    """把 YYYY-MM-DD / YYYYMMDD 严格归一化为 YYYYMMDD。"""
    text = str(value or "").strip()
    match = _DATE_RE.fullmatch(text)
    if not match:
        raise ObservabilityError("日期格式必须为 YYYY-MM-DD 或 YYYYMMDD")
    year, month, day = (int(part) for part in match.groups())
    try:
        parsed = datetime(year, month, day)
    except ValueError as exc:
        raise ObservabilityError("日期非法") from exc
    if parsed.year != year or parsed.month != month or parsed.day != day:
        raise ObservabilityError("日期非法")
    return f"{year:04d}{month:02d}{day:02d}"


def display_date(compact: str) -> str:
    return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"


def validate_run_id(value: Any) -> str:
    run_id = str(value or "").strip()
    if not _RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        raise ObservabilityError("run_id 非法（仅允许 [A-Za-z0-9_.-]{1,64}）")
    return run_id


def lifecycle_dir_path() -> Path:
    return Path(storage_paths.DATA_DIR) / "sim_trade" / "lifecycle"


def log_dir_path() -> Path:
    return lifecycle_dir_path() / "logs"


def event_log_path(account_id: str, trade_date: str, run_id: str) -> Path:
    """事件日志路径：logs/<account_key>-<YYYYMMDD>-<run_id>.events.jsonl。"""
    account = str(account_id or "").strip()
    if not account:
        raise ObservabilityError("缺少 account_id")
    compact = normalize_date(trade_date)
    safe_run = validate_run_id(run_id)
    return log_dir_path() / f"{account_key(account)}-{compact}-{safe_run}{EVENT_FILE_SUFFIX}"


# ── 脱敏与白名单 ─────────────────────────────────────────────────────────

def _redact_patterns(text: str) -> str:
    text = re.sub(r'(?i)("(?:token|secret|password|authorization|cookie)"\s*:\s*")[^"]*(")',
                  r'\1***REDACTED***\2', text)
    text = re.sub(r'(?i)((?:token|secret|password|authorization|cookie)\s*=\s*)[^\s&",}]+',
                  r'\1***REDACTED***', text)
    text = re.sub(r'(?i)(bearer\s+)[A-Za-z0-9._~+/-]{4,}',
                  r'\1***REDACTED***', text)
    text = re.sub(r'(?i)(DQ_(?:JIMENG|DATA)_[A-Z0-9_]+)\s*[=:]\s*[^\s,;]+',
                  r'***ENV***', text)
    return text


def _redact(text: Any, *, secret_values: Iterable[str] = (),
            account_id: str = "", account_key_value: str = "",
            limit: int = MAX_STRING) -> tuple[str, bool]:
    value = str(text if text is not None else "")
    truncated = False
    account = str(account_id or "")
    if account:
        if len(account) >= 2:
            value = value.replace(account, account_key_value or "***REDACTED***")
        else:
            value = re.sub(
                r'(?<![A-Za-z0-9])' + re.escape(account) +
                r'(?![A-Za-z0-9])',
                account_key_value or "***REDACTED***", value)
    for secret in secret_values or ():
        raw = str(secret or "")
        if not raw:
            continue
        if len(raw) >= 2:
            value = value.replace(raw, "***REDACTED***")
        else:
            value = re.sub(r'(?<![A-Za-z0-9])' + re.escape(raw) +
                           r'(?![A-Za-z0-9])', "***REDACTED***", value)
    value = _redact_patterns(value)
    value = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    if len(value) > limit:
        value = value[:max(0, limit - 1)] + "…"
        truncated = True
    return value, truncated


_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:+@=-]{1,80}$")
_FREE_TEXT_KEYS = {"reason_text", "message", "auction_collection_reason"}
_ID_STR_KEYS = {
    "code", "side", "leg", "status", "prev_status", "reason_code",
    "block_reason", "local_skip_reason", "issue", "reason", "phase",
    "stage", "window", "strategy_id", "error_code", "last_error_code",
    "status_source", "owner_kind", "outcome", "action", "status_before",
    "status_after", "source", "data_quality", "state", "fill_date",
    "applied_date", "started_at", "last_error_at",
    "current_day", "next_wake_at", "last_day_status", "trade_date",
    "calendar_status", "next_trade_date", "wake_at", "continuous_phase",
    "run_id",
    "pool_source", "data_state", "prep_snapshot_date",
    "prep_unavailable_reason", "prep_version", "market_state",
    "budget_status", "budget_source", "fallback_reason",
    "auction_mode", "auction_collection_status", "gate_state",
}


def _sanitize_identifier(value: Any, *, secret_values: Iterable[str] = (),
                        account_id: str = "", account_key_value: str = "",
                        limit: int = 80) -> tuple[str, bool]:
    text, cut = _redact(value, secret_values=secret_values,
                        account_id=account_id, account_key_value=account_key_value,
                        limit=limit)
    if not text:
        return "", cut
    if (not _TOKEN_RE.fullmatch(text)
            or re.search(r'(?<!\d)(?:\d{1,3}\.){3}\d{1,3}', text)
            or "://" in text or "/" in text or "\\" in text):
        return "other", True
    return text, cut


def _sanitize_code_prefix(value: Any, *, secret_values: Iterable[str] = (),
                          account_id: str = "",
                          account_key_value: str = "",
                          limit: int = 80) -> tuple[str, bool]:
    text, cut = _redact(value, secret_values=secret_values,
                        account_id=account_id,
                        account_key_value=account_key_value, limit=320)
    if not text:
        return "", cut
    if (re.search(r'(?<!\d)(?:\d{1,3}\.){3}\d{1,3}', text)
            or "://" in text or "/" in text or "\\" in text
            or re.search(r'\b[A-Za-z0-9][A-Za-z0-9.-]*:\d{2,5}\b', text)):
        return "other", True
    match = re.match(r"^([A-Za-z0-9_.:@=-]{1,80})(?:$|[\s:；;，,])", text)
    if match:
        return match.group(1), cut
    return "other", True


def _sanitize_free_text(value: Any, *, secret_values: Iterable[str] = (),
                        account_id: str = "", account_key_value: str = "",
                        limit: int = 120) -> tuple[str, bool]:
    text, cut = _redact(value, secret_values=secret_values,
                        account_id=account_id, account_key_value=account_key_value,
                        limit=1000)
    original_len = len(text)
    text = re.sub(r'(?i)\b(?:https?|tcp|ws|wss)://[^\s\'"<>]+',
                  '***URL***', text)
    text = re.sub(r'\b(?:\d{1,3}\.){3}\d{1,3}:\d{2,5}\b',
                  '***ENDPOINT***', text)
    text = re.sub(r'\b[A-Za-z0-9][A-Za-z0-9.-]*:\d{2,5}\b',
                  '***ENDPOINT***', text)
    text = re.sub(r'\b[A-Za-z]:\\[^\s]+', '***PATH***', text)
    text = re.sub(r'/(?:[^\s/]+/)+[^\s]*', '***PATH***', text)
    text = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) > limit:
        text = text[:max(0, limit - 1)] + '…'
        cut = True
    if cut or original_len > limit:
        cut = True
    return text, cut


# ── 公共文件/路径安全工具 ────────────────────────────────────────────────

def _check_dir_chain(path: Path) -> bool:
    """检查 DATA_DIR 下的 sim_trade 目录链无符号链接；返回目录是否存在。"""
    data_dir = Path(storage_paths.DATA_DIR)
    try:
        relative = path.relative_to(data_dir)
    except ValueError as exc:
        raise ObservabilityPathError("路径不在数据目录内") from exc
    current = data_dir
    exists = True
    for part in relative.parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            exists = False
            break
        except OSError as exc:
            raise ObservabilityPathError(f"日志路径不可访问：{type(exc).__name__}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ObservabilityPathError("日志路径包含符号链接")
        if not stat.S_ISDIR(info.st_mode):
            raise ObservabilityPathError("日志路径父级不是目录")
    return exists


def _ensure_log_dir() -> Path:
    path = log_dir_path()
    _check_dir_chain(path)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ObservabilityPathError(f"无法创建日志目录：{type(exc).__name__}") from exc
    _check_dir_chain(path)
    if os.name == "posix":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def _lstat_regular(path: Path, *, allow_missing: bool = True) -> Optional[os.stat_result]:
    """lstat 检查非符号链接普通文件；不存在返回 None。"""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise ObservabilityPathError("文件不存在")
    except OSError as exc:
        raise ObservabilityPathError(f"文件不可访问：{type(exc).__name__}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ObservabilityPathError("拒绝符号链接日志文件")
    if not stat.S_ISREG(info.st_mode):
        raise ObservabilityPathError("拒绝非普通日志文件")
    return info


def _open_regular_readonly(path: Path) -> Optional[int]:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise ObservabilityPathError("拒绝符号链接日志文件") from exc
        raise ObservabilityError(f"无法打开日志文件：{type(exc).__name__}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ObservabilityPathError("拒绝非普通日志文件")
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def cleanup_own_event_logs(account_id: str, *, now: Any,
                           retention_days: int = RETENTION_DAYS,
                           max_files: int = CLEANUP_MAX_FILES,
                           max_seconds: float = CLEANUP_MAX_SECONDS,
                           lease_probe: Optional[Callable[[str], Optional[bool]]] = None,
                           current_run_id: str = "") -> dict:
    """清理本账户过期事件日志：仅已结束、租约确认空闲、mtime 早于保留期。

    ``lease_probe(run_id)`` 返回 True/False/None；只有明确 False 才允许删除；
    未提供 probe 视为无法确认租约 -> 保守不删除。返回统计（不抛异常）。
    """
    result = {"deleted": 0, "failed": 0, "checked": 0}
    key = account_key(account_id)
    root = log_dir_path()
    try:
        if not _check_dir_chain(root):
            return result
        entries = list(os.scandir(root))
    except (OSError, ObservabilityPathError):
        result["failed"] += 1
        return result
    current_dt = (now if hasattr(now, "tzinfo") and hasattr(now, "timestamp")
                  else _now())
    if current_dt.tzinfo is None:
        current_dt = current_dt.replace(tzinfo=_tz())
    threshold = current_dt.timestamp() - float(retention_days) * 86400
    started = time.monotonic()
    for entry in entries:
        if result["checked"] >= int(max_files):
            break
        if time.monotonic() - started > float(max_seconds):
            break
        name = entry.name
        if not name.startswith(f"{key}-"):
            continue
        match = _FILE_RE.fullmatch(name)
        if not match or match.group("key") != key:
            continue
        result["checked"] += 1
        run_id = match.group("run")
        if run_id == current_run_id or ".." in run_id:
            continue
        try:
            info = os.lstat(entry.path)
        except OSError:
            result["failed"] += 1
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        if info.st_mtime >= threshold:
            continue
        if lease_probe is not None:
            try:
                busy = lease_probe(run_id)
            except Exception:  # noqa: BLE001
                result["failed"] += 1
                continue
            if busy is not False:
                continue
        else:
            continue
        try:
            os.unlink(entry.path)
            result["deleted"] += 1
        except OSError:
            result["failed"] += 1
    return result


# ── 事件白名单与观察者 ───────────────────────────────────────────────────

_DATA_KEYS = {
    "code", "side", "leg", "qty", "price", "ref_price", "filled_qty", "vwap",
    "commission", "local_order_id", "fill_id", "status", "prev_status",
    "reason_code", "reason_text", "block_reason", "local_skip_reason",
    "event_count", "counts", "order_status_counts", "by_code", "duration_ms",
    "delay_ms", "wait_ms", "schedule_delay_ms", "attempts", "attempt", "codes",
    "issue", "reason", "ok", "allow", "phase", "stage", "window", "strategy_id",
    "error_code", "message", "status_source", "persisted", "owner_kind",
    "outcome", "cleanup_ok", "control_lost", "slot_ts", "started_at",
    "stop_interrupted", "buy_allowed", "auction_required", "factor_required",
    "auction_skipped", "factor_skipped", "skipped", "degraded", "buy", "sell",
    "evaluated", "unavailable", "stale", "failures", "selected", "data_quality",
    "diffs", "diagnostics", "action", "status_before", "status_after", "source",
    "consecutive", "total", "cycles", "reconciliation_ok", "incomplete_count",
    "errors_count", "stopped", "log_stats", "filled", "unresolved_count",
    "block_all", "block_new_buys", "corrupted_lines", "truncated", "rotated",
    "queue_dropped", "write_failed", "dropped", "fill_count", "applied_count",
    "quarantined_count", "retryable", "permanent", "last_recovered_at",
    "recovery_count", "elapsed_ms", "clock_skew_ms", "skew_ms", "state",
    "permissions_stale", "healthy", "stream_resets", "since_ms",
    "legacy_record", "fill_date", "applied_date", "last_error_code",
    "last_error_at", "dropped_cycle_budget", "serialize_failed",
    "rotation_failed", "dropped_close", "dropped_fields", "retention_failed",
    "pool_source", "data_state", "prep_snapshot_date",
    "prep_unavailable_reason", "prep_version", "market_state",
    "budget_status", "budget_source", "fallback_reason",
    "review_candidates_count", "review_eligible_count",
    "effective_count", "excluded_count", "pool_empty", "filter_enabled",
    "market_score", "market_budget_pct", "reason_counts",
    "auction_mode", "auction_optional", "auction_collection_status",
    "auction_collection_reason", "gate_state", "auction_ranking_enabled",
    "auction_veto_enabled", "factor_ranking_enabled",
    "continuous", "days_completed", "current_day", "next_wake_at",
    "last_day_status", "trade_date", "next_trade_date",
}
_STR_KEYS = set(_FREE_TEXT_KEYS) | set(_ID_STR_KEYS)
_INT_KEYS = {
    "qty", "price", "ref_price", "filled_qty", "vwap", "commission",
    "local_order_id", "fill_id", "event_count", "duration_ms", "delay_ms",
    "wait_ms", "schedule_delay_ms", "attempts", "attempt", "slot_ts",
    "consecutive", "total", "cycles", "incomplete_count", "errors_count",
    "unresolved_count", "fill_count", "applied_count", "quarantined_count",
    "elapsed_ms", "clock_skew_ms", "skew_ms", "stream_resets", "since_ms",
    "dropped_cycle_budget", "serialize_failed", "rotation_failed",
    "dropped_close", "dropped_fields", "retention_failed",
    "review_candidates_count", "review_eligible_count", "effective_count",
    "excluded_count", "days_completed",
}
_NUMBER_KEYS = {"market_score", "market_budget_pct"}
_BOOL_KEYS = {
    "ok", "allow", "persisted", "cleanup_ok", "control_lost",
    "stop_interrupted", "buy_allowed", "auction_required", "factor_required",
    "auction_skipped", "factor_skipped", "skipped", "evaluated", "unavailable",
    "stale", "selected", "reconciliation_ok", "stopped", "block_all",
    "block_new_buys", "truncated", "retryable", "permanent", "permissions_stale",
    "healthy", "legacy_record", "filled", "pool_empty", "filter_enabled",
    "auction_optional", "auction_ranking_enabled", "auction_veto_enabled",
    "factor_ranking_enabled", "continuous",
}
_LIST_STR_KEYS = {"codes", "degraded", "diagnostics"}
_NESTED_DICT_KEYS = {
    "counts", "order_status_counts", "by_code", "log_stats", "reason_counts",
}
_SIDE_DICT_KEYS = {"buy", "sell"}
_DIFF_KEYS = {
    "code", "ledger_qty", "broker_volume", "broker_available", "reason",
    "explained",
}
_REASON_COUNT_KEYS = {
    "data_insufficient", "hard_risk", "suspended", "illiquid",
    "not_mainline", "score_below_floor", "grade_no_position",
    "confidence_insufficient", "position_below_min_unit", "compute_error",
    "market_budget_zero", "market_budget_unknown", "other",
}
_FAIL_KEYS = {"code", "side", "outcome", "reason"}
_SIDE_INNER = {
    "evaluated", "attempted", "ok", "unavailable", "stale", "failed", "empty",
    "skipped_reason",
}
_LINE_PATTERN = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")


def _sanitize_data_value(key: str, value: Any, *, secret_values, account_id,
                         key_value: str, depth: int,
                         counters: dict) -> Any:
    if key in _STR_KEYS:
        if key in _FREE_TEXT_KEYS:
            text, cut = _sanitize_free_text(
                value, secret_values=secret_values, account_id=account_id,
                account_key_value=key_value,
                limit=120 if key == "reason_text" else 240)
        else:
            text, cut = _sanitize_identifier(
                value, secret_values=secret_values, account_id=account_id,
                account_key_value=key_value, limit=80)
        if cut:
            counters["truncated_fields"] += 1
        return text
    if key in _BOOL_KEYS:
        return bool(value)
    if key in _NUMBER_KEYS:
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(number):
            counters["dropped_fields"] += 1
            return None
        return number
    if key in _INT_KEYS:
        try:
            if key in ("price", "ref_price", "filled_vwap", "vwap",
                       "commission"):
                number = float(value)
                if not math.isfinite(number):
                    counters["dropped_fields"] += 1
                    return 0.0
                return number
            if isinstance(value, float) and not math.isfinite(value):
                counters["dropped_fields"] += 1
                return 0
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return 0
    if key == "reason_counts":
        if not isinstance(value, Mapping):
            return {}
        out = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= MAX_LIST:
                counters["truncated_fields"] += 1
                break
            safe_key = str(k)
            if safe_key not in _REASON_COUNT_KEYS:
                counters["dropped_fields"] += 1
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            if isinstance(v, float) and not math.isfinite(v):
                continue
            number = int(v)
            if number < 0:
                continue
            out[safe_key] = number
        return out
    if key in _NESTED_DICT_KEYS:
        if not isinstance(value, Mapping):
            return {}
        out = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= MAX_LIST:
                counters["truncated_fields"] += 1
                break
            safe_key = str(k)
            if not _SAFE_KEY_RE.fullmatch(safe_key):
                safe_key = "other"
            if isinstance(v, bool):
                out[safe_key] = v
            elif isinstance(v, (int, float)):
                if isinstance(v, float) and not math.isfinite(v):
                    out[safe_key] = 0
                else:
                    out[safe_key] = v
            elif isinstance(v, str):
                text, cut = _sanitize_free_text(
                    v, secret_values=secret_values, account_id=account_id,
                    account_key_value=key_value, limit=80)
                if cut:
                    counters["truncated_fields"] += 1
                out[safe_key] = text
            else:
                out[safe_key] = 0
        return out
    if key in _SIDE_DICT_KEYS:
        if not isinstance(value, Mapping):
            return {}
        out = {}
        for k, v in value.items():
            if k not in _SIDE_INNER:
                continue
            if k in ("evaluated", "empty"):
                out[k] = bool(v)
            elif k == "skipped_reason":
                if v is not None:
                    text, cut = _sanitize_identifier(
                        v, secret_values=secret_values,
                        account_id=account_id, account_key_value=key_value,
                        limit=80)
                    if cut:
                        counters["truncated_fields"] += 1
                    out[k] = text
                else:
                    out[k] = None
            else:
                try:
                    out[k] = max(0, int(v))
                except (TypeError, ValueError):
                    out[k] = 0
        return out
    if key == "failures":
        if not isinstance(value, (list, tuple)):
            return []
        out = []
        for item in value[:MAX_LIST]:
            if not isinstance(item, Mapping):
                continue
            row = {}
            for k in _FAIL_KEYS:
                if k not in item:
                    continue
                if k in ("code", "side", "outcome", "reason"):
                    text, cut = _sanitize_identifier(
                        item[k], secret_values=secret_values,
                        account_id=account_id, account_key_value=key_value,
                        limit=80)
                else:
                    text, cut = _redact(item[k], secret_values=secret_values,
                                        account_id=account_id,
                                        account_key_value=key_value, limit=120)
                if cut:
                    counters["truncated_fields"] += 1
                row[k] = text
            out.append(row)
        if len(value) > MAX_LIST:
            counters["truncated_fields"] += 1
            counters["truncated_lists"] += 1
        return out
    if key == "diffs":
        if not isinstance(value, (list, tuple)):
            return []
        out = []
        for item in value[:MAX_LIST]:
            if not isinstance(item, Mapping):
                continue
            row = {}
            for k in _DIFF_KEYS:
                if k not in item:
                    continue
                v = item[k]
                if k in ("ledger_qty", "broker_volume", "broker_available"):
                    try:
                        row[k] = int(v)
                    except (TypeError, ValueError):
                        row[k] = 0
                elif k == "explained":
                    row[k] = bool(v)
                else:
                    text, cut = _sanitize_identifier(
                        v, secret_values=secret_values,
                        account_id=account_id, account_key_value=key_value,
                        limit=80)
                    if cut:
                        counters["truncated_fields"] += 1
                    row[k] = text
            out.append(row)
        return out
    if key in _LIST_STR_KEYS:
        if not isinstance(value, (list, tuple)):
            return []
        out = []
        for item in value[:MAX_LIST]:
            if key == "codes":
                text, cut = _sanitize_identifier(
                    item, secret_values=secret_values, account_id=account_id,
                    account_key_value=key_value, limit=80)
            else:
                text, cut = _sanitize_code_prefix(
                    item, secret_values=secret_values, account_id=account_id,
                    account_key_value=key_value, limit=80)
            if cut:
                counters["truncated_fields"] += 1
            out.append(text)
        if len(value) > MAX_LIST:
            counters["truncated_fields"] += 1
            counters["truncated_lists"] += 1
        return out
    if key == "log_stats":
        if not isinstance(value, Mapping):
            return {}
        out = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= MAX_LIST:
                counters["truncated_fields"] += 1
                break
            if not _SAFE_KEY_RE.fullmatch(str(k)):
                continue
            if isinstance(v, (bool, int, float)):
                out[str(k)] = v
            elif isinstance(v, str):
                text, cut = _sanitize_free_text(
                    v, secret_values=secret_values, account_id=account_id,
                    account_key_value=key_value, limit=80)
                if cut:
                    counters["truncated_fields"] += 1
                out[str(k)] = text
        return out
    return None


def _sanitize_data(data: Any, *, secret_values, account_id, key_value: str,
                   counters: dict) -> Optional[dict]:
    if data is None:
        return None
    if not isinstance(data, Mapping):
        counters["dropped_fields"] += 1
        return {}
    out: dict = {}
    for key, value in data.items():
        if key not in _DATA_KEYS:
            counters["dropped_fields"] += 1
            continue
        sanitized = _sanitize_data_value(
            key, value, secret_values=secret_values, account_id=account_id,
            key_value=key_value, depth=1, counters=counters)
        if sanitized is not None:
            out[key] = sanitized
    return out


_DEDUP_EVENTS = {
    "strategy.no_signal", "strategy.blocked", "prep.waiting", "prep.failed",
    "market.degraded", "market.unavailable", "error.runtime",
    "reconcile.result", "log.anomaly", "clock.anomaly", "health.recovered",
}
_EXEMPT_BUDGET = {
    "cycle.start", "cycle.end", "run.summary", "run.exit", "run.completed",
    "run.stopped", "cycle.overflow", "log.anomaly",
}


class NullObserver:
    """Null Object：dry-run/只读路径零写入、零线程、零副作用。"""

    enabled = False
    event_log_path = None

    def reset_dedup(self) -> None:
        return None

    def emit(self, event: str, *, kind: str = "fact", level: str = "info",
             tick_seq: int | None = None, order_id: int | None = None,
             phase: str = "", data: dict | None = None) -> None:
        return None

    def bind_tick(self, tick_seq: int, slot_ts_ms: int | None = None) -> None:
        return None

    def stats(self) -> dict:
        return {
            "enabled": False, "event_log_path": None, "queued": 0, "written": 0,
            "dropped_queue_full": 0, "queue_dropped": 0,
            "dropped_cycle_budget": 0, "suppressed_duplicates": 0,
            "truncated_fields": 0, "dropped_fields": 0, "serialize_failed": 0,
            "write_failed": 0, "rotate_count": 0, "rotation_failed": 0,
            "bytes_written": 0, "retention_deleted": 0, "retention_failed": 0,
            "last_error_code": "", "last_error_at": None, "dropped_close": 0,
            "lines_write_failed": 0,
        }

    def flush(self, timeout: float = 0.2) -> None:
        return None

    def close(self, timeout: float = 0.5) -> None:
        return None


class RunObserver:
    """运行期事件记录门面 + 有界异步单写者。"""

    enabled = True

    def __init__(self, *, account_id: str, run_id: str, trade_date: str,
                 source: str, secret_values: Iterable[str] = (),
                 clock_obj=None, writer=None, queue_size: int = QUEUE_SIZE,
                 lease_probe: Optional[Callable[[str], Optional[bool]]] = None,
                 current_run_id: str | None = None):
        self.account_id = str(account_id or "")
        self.run_id = validate_run_id(run_id)
        self.trade_date_compact = normalize_date(trade_date)
        self.trade_date = display_date(self.trade_date_compact)
        self.source = str(source or "worker")[:24]
        self.account_key = account_key(self.account_id)
        self._secret_values = tuple(
            str(s) for s in (secret_values or ()) if s and str(s).strip())
        self._clock = clock_obj
        self._path = event_log_path(self.account_id, self.trade_date_compact,
                                    self.run_id)
        self._lease_probe = lease_probe
        self._current_run_id = current_run_id or self.run_id
        self._queue_size = max(1, int(queue_size))
        self._queue: queue.Queue = queue.Queue(maxsize=self._queue_size)
        self._writer_override = writer
        self._seq = 0
        self._tick_seq: Optional[int] = None
        self._tick_event_count = 0
        self._tick_overflow_sent = False
        self._dedup_seen: set[tuple] = set()
        self._dedup_order: list[tuple] = []
        self._closed = False
        self._closed_event = threading.Event()
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._pending = 0
        self._write_broken = False
        self._cleanup_done = False
        self._counters = {
            "written": 0, "dropped_queue_full": 0,
            "dropped_cycle_budget": 0, "suppressed_duplicates": 0,
            "truncated_fields": 0, "dropped_fields": 0, "serialize_failed": 0,
            "write_failed": 0, "rotate_count": 0, "rotation_failed": 0,
            "bytes_written": 0, "retention_deleted": 0, "retention_failed": 0,
            "dropped_close": 0, "lines_write_failed": 0,
            "last_error_code": "", "last_error_at": None,
        }
        self._thread = threading.Thread(
            target=self._writer_loop, name=f"sim-trade-obs-{self.run_id[:12]}",
            daemon=True)
        self._thread.start()

    # ── 公共 API ─────────────────────────────────────────────

    def bind_tick(self, tick_seq: int, slot_ts_ms: int | None = None) -> None:
        try:
            with self._lock:
                self._tick_seq = int(tick_seq) if tick_seq is not None else None
                self._tick_event_count = 0
                self._tick_overflow_sent = False
        except Exception:  # noqa: BLE001
            pass

    def reset_dedup(self) -> None:
        """成功周期/恢复后重置去重集合，保证同类故障再次出现完整记录。"""
        try:
            with self._lock:
                self._dedup_seen.clear()
                self._dedup_order.clear()
        except Exception:  # noqa: BLE001
            pass

    def emit(self, event: str, *, kind: str = "fact", level: str = "info",
             tick_seq: int | None = None, order_id: int | None = None,
             phase: str = "", data: dict | None = None) -> None:
        try:
            self._emit_inner(event, kind=kind, level=level, tick_seq=tick_seq,
                             order_id=order_id, phase=phase, data=data)
        except Exception:  # noqa: BLE001
            try:
                with self._lock:
                    self._counters["serialize_failed"] += 1
            except Exception:  # noqa: BLE001
                pass

    def _emit_inner(self, event, *, kind, level, tick_seq, order_id, phase,
                    data) -> None:
        if self._closed:
            with self._lock:
                self._counters["dropped_close"] += 1
            return
        event_name = str(event or "")
        if not _EVENT_RE.fullmatch(event_name):
            with self._lock:
                self._counters["serialize_failed"] += 1
            return
        lvl = str(level or "info").lower()
        if lvl not in LEVELS:
            lvl = "info"
        event_kind = str(kind or "fact")
        if event_kind not in _KINDS:
            event_kind = "fact"
        try:
            seq = self._seq + 1
            self._seq = seq
        except Exception:  # noqa: BLE001
            return
        tick = tick_seq
        if tick is None:
            tick = self._tick_seq
        now = _now(self._clock)
        counters = {"truncated_fields": 0, "dropped_fields": 0,
                    "truncated_lists": 0}
        safe_data = _sanitize_data(
            data, secret_values=self._secret_values,
            account_id=self.account_id, key_value=self.account_key,
            counters=counters)
        safe_phase, _ = _redact(phase or "", secret_values=self._secret_values,
                                account_id=self.account_id,
                                account_key_value=self.account_key, limit=40)
        envelope: dict = {
            "schema": SCHEMA,
            "ts_ms": int(now.timestamp() * 1000),
            "run_id": self.run_id,
            "account_key": self.account_key,
            "trade_date": self.trade_date,
            "seq": seq,
            "source": self.source,
            "event": event_name,
            "level": lvl,
            "kind": event_kind,
        }
        if tick is not None:
            envelope["tick_seq"] = int(tick)
        if safe_phase:
            envelope["phase"] = safe_phase
        if order_id is not None:
            try:
                envelope["local_order_id"] = int(order_id)
            except (TypeError, ValueError):
                pass
        if safe_data is not None:
            envelope["data"] = safe_data
        if counters["truncated_fields"]:
            envelope["truncated_fields"] = int(counters["truncated_fields"])
        with self._lock:
            self._counters["truncated_fields"] += counters["truncated_fields"]
            self._counters["dropped_fields"] += counters["dropped_fields"]
        # 事件去重（连续重复合并、恢复重置；不按递增参数去重）
        dedup_key = None
        if event_name in _DEDUP_EVENTS:
            reason_part = ""
            if isinstance(safe_data, dict):
                reason_part = str(
                    safe_data.get("reason_code")
                    or safe_data.get("block_reason")
                    or safe_data.get("local_skip_reason")
                    or safe_data.get("reason")
                    or safe_data.get("status")
                    or "")
            dedup_key = (
                event_name, lvl,
                safe_data.get("code", "") if isinstance(safe_data, dict) else "",
                reason_part, safe_phase,
                safe_data.get("status", "") if isinstance(safe_data, dict) else "",
                safe_data.get("ok") if isinstance(safe_data, dict) else None,
                envelope.get("local_order_id", ""),
            )
            with self._lock:
                if dedup_key in self._dedup_seen:
                    self._counters["suppressed_duplicates"] += 1
                    return
        # 每 tick 预算（保留 error 级与首尾）；丢弃不记入去重，后续状态变化可重发
        over_budget = False
        if tick is not None and event_name not in _EXEMPT_BUDGET:
            with self._lock:
                over = self._tick_event_count >= TICK_BUDGET
                if event_name == "cycle.overflow" or lvl == "error":
                    over = False
                if not over:
                    self._tick_event_count += 1
                else:
                    self._counters["dropped_cycle_budget"] += 1
                    if self._tick_overflow_sent:
                        return
                    self._tick_overflow_sent = True
                    over_budget = True
            if over_budget:
                envelope = {
                    "schema": SCHEMA,
                    "ts_ms": int(now.timestamp() * 1000),
                    "run_id": self.run_id,
                    "account_key": self.account_key,
                    "trade_date": self.trade_date,
                    "seq": seq,
                    "source": self.source,
                    "event": "cycle.overflow",
                    "level": "warn",
                    "kind": "control",
                    "tick_seq": int(tick),
                    "data": {"event_count": TICK_BUDGET},
                }
                dedup_key = None
        try:
            line = json.dumps(envelope, ensure_ascii=False,
                              separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            with self._lock:
                self._counters["serialize_failed"] += 1
            return
        raw = (line + "\n").encode("utf-8")
        if len(raw) > MAX_LINE_BYTES:
            # 严格保证单行 <=4 KiB：先丢 data 尾部字段，再兜底
            data_obj = envelope.get("data")
            truncated = int(envelope.get("truncated_fields") or 0)
            if isinstance(data_obj, dict):
                for drop_key in list(data_obj.keys())[::-1]:
                    data_obj.pop(drop_key, None)
                    truncated += 1
                    envelope["truncated_fields"] = truncated
                    line = json.dumps(envelope, ensure_ascii=False,
                                      separators=(",", ":"), default=str)
                    raw = (line + "\n").encode("utf-8")
                    if len(raw) <= MAX_LINE_BYTES:
                        break
            if len(raw) > MAX_LINE_BYTES:
                envelope.pop("data", None)
                line = json.dumps(envelope, ensure_ascii=False,
                                  separators=(",", ":"), default=str)
                raw = (line + "\n").encode("utf-8")
            with self._lock:
                self._counters["truncated_fields"] += max(1, truncated - int(
                    envelope.get("truncated_fields") or 0))
        with self._lock:
            if self._closed:
                self._counters["dropped_close"] += 1
                return
            try:
                self._queue.put_nowait(raw)
            except queue.Full:
                self._counters["dropped_queue_full"] += 1
                self._idle.notify_all()
                return
            self._pending += 1
            if dedup_key is not None:
                self._dedup_seen.add(dedup_key)
                self._dedup_order.append(dedup_key)
                while len(self._dedup_order) > 4096:
                    old = self._dedup_order.pop(0)
                    self._dedup_seen.discard(old)

    def stats(self) -> dict:
        with self._lock:
            data = dict(self._counters)
            queued = self._queue.qsize()
            pending = self._pending
        data.update({
            "enabled": True,
            "event_log_path": str(self._path),
            "queued": int(queued),
            "pending": int(pending),
            "queue_dropped": int(data.get("dropped_queue_full") or 0),
        })
        return data

    def flush(self, timeout: float = 0.2) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            while self._pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._idle.wait(timeout=min(0.05, remaining))

    def close(self, timeout: float = 0.5) -> None:
        try:
            with self._lock:
                if self._closed:
                    already = True
                else:
                    self._closed = True
                    already = False
            if already:
                self.flush(min(0.1, max(0.0, float(timeout))))
                return
            deadline = time.monotonic() + max(0.0, float(timeout))
            self._thread.join(timeout=max(0.0, float(timeout)))
            if self._thread.is_alive():
                with self._lock:
                    self._counters["dropped_close"] += self._queue.qsize()
            else:
                self.flush(min(0.1, max(0.0, deadline - time.monotonic())))
        except Exception:  # noqa: BLE001
            pass

    # ── 单写者线程 ───────────────────────────────────────────

    def _writer_loop(self) -> None:
        while True:
            if not self._cleanup_done:
                self._cleanup_done = True
                self._run_cleanup()
            try:
                item = self._queue.get(timeout=0.05)
            except queue.Empty:
                if self._closed:
                    return
                continue
            batch = [item]
            while len(batch) < 64:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            try:
                if self._writer_override is not None:
                    self._call_override(batch)
                else:
                    self._write_batch(batch)
            finally:
                with self._lock:
                    self._pending = max(0, self._pending - len(batch))
                    self._idle.notify_all()
        # unreachable

    def _call_override(self, batch: list[bytes]) -> None:
        try:
            writer = self._writer_override
            if callable(writer):
                writer(batch)
            elif hasattr(writer, "write_batch"):
                writer.write_batch(batch)
            with self._lock:
                self._counters["written"] += len(batch)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._counters["write_failed"] += 1
                self._counters["last_error_code"] = type(exc).__name__[:40]
                self._counters["last_error_at"] = _iso(_now(self._clock))
                self._counters["lines_write_failed"] += len(batch)

    def _run_cleanup(self) -> None:
        try:
            result = cleanup_own_event_logs(
                self.account_id, now=_now(self._clock),
                lease_probe=self._lease_probe,
                current_run_id=self._current_run_id)
            with self._lock:
                self._counters["retention_deleted"] += int(
                    result.get("deleted") or 0)
                self._counters["retention_failed"] += int(
                    result.get("failed") or 0)
        except Exception:  # noqa: BLE001
            with self._lock:
                self._counters["retention_failed"] += 1

    def _record_write_error(self, code: str, count: int = 1) -> None:
        with self._lock:
            self._counters["write_failed"] += count
            self._counters["last_error_code"] = code[:40]
            self._counters["last_error_at"] = _iso(_now(self._clock))

    def _write_batch(self, batch: list[bytes]) -> None:
        if self._write_broken:
            with self._lock:
                self._counters["write_failed"] += 1
                self._counters["lines_write_failed"] += len(batch)
            return
        if self._writer_override is not None:
            self._call_override(batch)
            return
        data = b"".join(batch)
        if not data:
            return
        try:
            directory = _ensure_log_dir()
        except ObservabilityPathError as exc:
            self._write_broken = True
            self._record_write_error("log_dir_error")
            del exc
            with self._lock:
                self._counters["lines_write_failed"] += len(batch)
            return
        path = self._path
        try:
            info = _lstat_regular(path)
        except ObservabilityPathError:
            self._write_broken = True
            self._record_write_error("unsafe_log_path")
            with self._lock:
                self._counters["lines_write_failed"] += len(batch)
            return
        size = int(info.st_size) if info is not None else 0
        if size > 0 and size + len(data) > MAX_FILE_BYTES:
            rotated = path.with_name(path.name + ".1")
            try:
                _lstat_regular(rotated)
                os.replace(path, rotated)
                with self._lock:
                    self._counters["rotate_count"] += 1
                if os.name == "posix":
                    try:
                        os.chmod(rotated, 0o600)
                    except OSError:
                        pass
            except (OSError, ObservabilityPathError) as exc:
                self._write_broken = True
                with self._lock:
                    self._counters["rotation_failed"] += 1
                self._record_write_error(f"rotation_failed:{type(exc).__name__}")
                with self._lock:
                    self._counters["lines_write_failed"] += len(batch)
                return
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = None
        try:
            fd = os.open(str(path), flags, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ObservabilityPathError("非普通文件")
            if os.name == "posix":
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            view = memoryview(data)
            sent = 0
            while sent < len(data):
                written = os.write(fd, view[sent:])
                if written <= 0:
                    raise OSError("short write")
                sent += written
            with self._lock:
                self._counters["written"] += len(batch)
                self._counters["bytes_written"] += len(data)
        except (OSError, ObservabilityPathError) as exc:
            self._record_write_error(f"write_failed:{type(exc).__name__}")
            with self._lock:
                self._counters["lines_write_failed"] += len(batch)
            if isinstance(exc, ObservabilityPathError):
                self._write_broken = True
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        del directory


def open_observer(*, account_id: str, run_id: str, trade_date: str,
                  source: str, secret_values: Iterable[str] = (),
                  clock_obj=None, lease_probe=None,
                  current_run_id: str | None = None,
                  writer=None) -> "RunObserver | NullObserver":
    try:
        return RunObserver(account_id=account_id, run_id=run_id,
                           trade_date=trade_date, source=source,
                           secret_values=secret_values, clock_obj=clock_obj,
                           lease_probe=lease_probe,
                           current_run_id=current_run_id, writer=writer)
    except Exception:  # noqa: BLE001
        return NullObserver()


def observer_from_lifecycle(session, *, source: str):
    if session is None or getattr(session, "dry_run", False):
        return NullObserver()
    lc = getattr(session, "lifecycle", None)
    if lc is None:
        return NullObserver()
    account_id = getattr(session, "account_id", "") or getattr(lc, "account_id", "")
    run_id = getattr(lc, "run_id", "")
    trade_date = getattr(session, "trade_day", "") or ""
    if not trade_date:
        now = _now(getattr(session, "clock_obj", None))
        trade_date = now.strftime("%Y-%m-%d")
    token = str(getattr(getattr(session, "account_cfg", None), "token", "") or "")
    return open_observer(
        account_id=account_id, run_id=run_id, trade_date=trade_date,
        source=source, secret_values=[token] if token else (),
        clock_obj=getattr(session, "clock_obj", None),
        lease_probe=lambda rid: _lease_busy_probe(account_id, rid))


def _lease_busy_probe(account_id: str, run_id: str) -> Optional[bool]:
    # 调用方也可注入；默认惰性使用 lifecycle 的只读租约探针（不写文件）
    try:
        from dragon_quant.sim_trade import lifecycle as _lifecycle  # noqa: PLC0415
        return _lifecycle.lease_busy(account_id, run_id)
    except Exception:  # noqa: BLE001
        return None


# ── 只读 JSONL 扫描/查询 ─────────────────────────────────────────────────

def _candidate_entries(account_id: str, *, run_id: Optional[str],
                       compact_date: Optional[str]) -> tuple[Optional[str],
                                                             str, list[Path]]:
    """返回 (run_id, compact_date, files ordered .1 then current)。"""
    root = log_dir_path()
    if not _check_dir_chain(root):
        return None, compact_date or "", []
    key = account_key(account_id)
    prefix = f"{key}-"
    selected: dict[tuple[str, str], dict] = {}
    try:
        entries = list(os.scandir(root))
    except OSError as exc:
        raise ObservabilityError(f"无法读取日志目录：{type(exc).__name__}") from exc
    for entry in entries:
        name = entry.name
        if not name.startswith(prefix):
            continue
        match = _FILE_RE.fullmatch(name)
        if not match or match.group("key") != key:
            continue
        entry_date = match.group("date")
        entry_run = match.group("run")
        if compact_date and entry_date != compact_date:
            continue
        if run_id and entry_run != run_id:
            continue
        try:
            info = os.lstat(entry.path)
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            # 若用户明确请求该文件，则拒绝符号链接；发现模式跳过
            if run_id and entry_run == run_id:
                raise ObservabilityPathError("拒绝符号链接日志文件")
            continue
        slot = selected.setdefault((entry_date, entry_run), {
            "mtime": 0, "files": {}})
        slot["mtime"] = max(int(slot["mtime"]), int(info.st_mtime_ns))
        slot["files"]["rot" if match.group("rot") else "cur"] = Path(entry.path)
    if not selected:
        return run_id, compact_date or "", []
    if run_id:
        runs = [(date, rid) for (date, rid) in selected if rid == run_id]
        if not runs:
            return run_id, compact_date or "", []
        if compact_date:
            chosen = (compact_date, run_id)
        else:
            chosen = max(runs, key=lambda item: (
                selected[item]["mtime"], item[0], item[1]))
    elif compact_date:
        runs = [(date, rid) for (date, rid) in selected if date == compact_date]
        chosen = max(runs, key=lambda item: (
            selected[item]["mtime"], item[1]))
    else:
        chosen = max(selected, key=lambda item: (
            selected[item]["mtime"], item[0], item[1]))
    chosen_date, chosen_run = chosen
    files = selected[chosen]["files"]
    ordered = [files["rot"]] if "rot" in files else []
    if "cur" in files:
        ordered.append(files["cur"])
    return chosen_run, chosen_date, ordered


def _iter_lines_bounded(fd: int, *, remaining: int,
                        counter: dict) -> Iterator[bytes]:
    """按块读取完整行；超长行跳过后计 corrupted；不返回未闭合尾行。"""
    buffer = b""
    overflowing = False
    while remaining > 0:
        chunk = os.read(fd, min(65536, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        counter["scanned_bytes"] += len(chunk)
        buffer += chunk
        while True:
            newline = buffer.find(b"\n")
            if newline < 0:
                if overflowing:
                    buffer = b""
                elif len(buffer) > MAX_LINE_BYTES:
                    overflowing = True
                    buffer = b""
                break
            line = buffer[:newline]
            buffer = buffer[newline + 1:]
            if overflowing:
                overflowing = False
                counter["corrupted_lines"] += 1
                counter["truncated"] = True
                continue
            if len(line) > MAX_LINE_BYTES:
                counter["corrupted_lines"] += 1
                counter["truncated"] = True
                continue
            yield line
    if remaining <= 0:
        counter["scan_limit_hit"] = True
        counter["truncated"] = True
    # 未闭合尾行（buffer 或 overflowing）直接忽略，不误计损坏


_ACCOUNT_KEY_RE = re.compile(r"^[0-9a-f]{24}$")
_DATE_DASH_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SOURCE_RE = re.compile(r"^[a-z][a-z0-9_]{0,23}$")


def _reject_json_constant(value: str):
    raise ValueError("nonfinite json constant")


def _contains_nonfinite(value: Any, depth: int = 0) -> bool:
    if depth > 8:
        return True
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_contains_nonfinite(v, depth + 1) for v in value.values())
    if isinstance(value, list):
        return any(_contains_nonfinite(v, depth + 1) for v in value)
    return False


def _parse_event_line(line: bytes) -> Optional[dict]:
    """严格解析/校验事件信封；类型异常、非有限值、身份非法均安全返回 None。"""
    try:
        text = line.decode("utf-8")
        event = json.loads(text, parse_constant=_reject_json_constant)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(event, dict):
        return None
    try:
        if type(event.get("schema")) is not int or event.get("schema") != SCHEMA:
            return None
        ts_ms = event.get("ts_ms")
        if type(ts_ms) is not int or ts_ms < 0:
            return None
        run_id = event.get("run_id")
        if (not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id)
                or ".." in run_id):
            return None
        key = event.get("account_key")
        if not isinstance(key, str) or not _ACCOUNT_KEY_RE.fullmatch(key):
            return None
        trade_date = event.get("trade_date")
        if not isinstance(trade_date, str) or not _DATE_DASH_RE.fullmatch(trade_date):
            return None
        compact = normalize_date(trade_date)
        if display_date(compact) != trade_date:
            return None
        event_name = event.get("event")
        if not isinstance(event_name, str) or not _EVENT_RE.fullmatch(event_name):
            return None
        level = event.get("level")
        if not isinstance(level, str) or level not in LEVELS:
            return None
        kind = event.get("kind")
        if not isinstance(kind, str) or kind not in _KINDS:
            return None
        seq = event.get("seq")
        if type(seq) is not int or seq < 1:
            return None
        source = event.get("source")
        if not isinstance(source, str) or not _SOURCE_RE.fullmatch(source):
            return None
        if "tick_seq" in event and event.get("tick_seq") is not None:
            tick = event.get("tick_seq")
            if type(tick) is not int or tick < 0:
                return None
        if "phase" in event and event.get("phase") is not None:
            if not isinstance(event.get("phase"), str):
                return None
        if "local_order_id" in event and event.get("local_order_id") is not None:
            oid = event.get("local_order_id")
            if type(oid) is not int or oid <= 0:
                return None
        if "truncated_fields" in event and event.get("truncated_fields") is not None:
            tf = event.get("truncated_fields")
            if type(tf) is not int or tf < 0:
                return None
        if "data" in event and event.get("data") is not None:
            data = event.get("data")
            if not isinstance(data, dict) or _contains_nonfinite(data):
                return None
        if _contains_nonfinite(event):
            return None
    except Exception:  # noqa: BLE001
        return None
    return event


def _sanitize_read_event(event: dict, *, target_key: str, target_run_id: str,
                         target_trade_date: str, account_id: str,
                         secret_values: Iterable[str] = ()) -> Optional[dict]:
    """读回事件：严格核对归属并投影白名单字段/脱敏，拒绝未授权字段透传。"""
    try:
        if not isinstance(event, dict):
            return None
        if event.get("account_key") != target_key:
            return None
        if event.get("run_id") != target_run_id:
            return None
        if event.get("trade_date") != target_trade_date:
            return None
        counters = {"truncated_fields": 0, "dropped_fields": 0,
                    "truncated_lists": 0}
        out: dict = {
            "schema": SCHEMA,
            "ts_ms": int(event["ts_ms"]),
            "run_id": target_run_id,
            "account_key": target_key,
            "trade_date": target_trade_date,
            "seq": int(event["seq"]),
            "source": str(_sanitize_identifier(
                event.get("source"), secret_values=secret_values,
                account_id=account_id, account_key_value=target_key,
                limit=24)[0] or "unknown"),
            "event": str(event["event"]),
            "level": str(event["level"]),
            "kind": str(event["kind"]),
        }
        if event.get("tick_seq") is not None:
            out["tick_seq"] = int(event["tick_seq"])
        phase = event.get("phase")
        if phase:
            safe_phase, _ = _sanitize_identifier(
                phase, secret_values=secret_values, account_id=account_id,
                account_key_value=target_key, limit=40)
            if safe_phase:
                out["phase"] = safe_phase
        if event.get("local_order_id") is not None:
            out["local_order_id"] = int(event["local_order_id"])
        raw_data = event.get("data")
        if isinstance(raw_data, dict):
            safe_data = _sanitize_data(
                raw_data, secret_values=secret_values, account_id=account_id,
                key_value=target_key, counters=counters)
            if safe_data is not None:
                out["data"] = safe_data
        if event.get("truncated_fields") is not None:
            out["truncated_fields"] = int(event["truncated_fields"])
        return out
    except Exception:  # noqa: BLE001
        return None


def _event_matches(event: dict, *, min_level: str, event_filter,
                   order_id: Optional[int]) -> bool:
    level = event.get("level")
    if not isinstance(level, str) or LEVELS.get(level, 0) < LEVELS.get(min_level, 20):
        return False
    if event_filter and event.get("event") not in set(event_filter):
        return False
    if order_id is not None:
        if event.get("local_order_id") == order_id:
            return True
        data = event.get("data")
        if isinstance(data, dict) and data.get("local_order_id") == order_id:
            return True
        return False
    return True


def _read_event_ok(line: bytes, *, target_key: str, target_run_id: str,
                   target_trade_date: str, account_id: str) -> Optional[dict]:
    try:
        parsed = _parse_event_line(line)
        if parsed is None:
            return None
        return _sanitize_read_event(
            parsed, target_key=target_key, target_run_id=target_run_id,
            target_trade_date=target_trade_date, account_id=account_id)
    except Exception:  # noqa: BLE001
        return None


def _scan_files(files: list[Path], *, min_level: str, event_filter,
                order_id: Optional[int], target_key: str,
                target_run_id: str, target_trade_date: str,
                account_id: str) -> tuple[list[dict], dict]:
    counter = {
        "corrupted_lines": 0, "truncated": False, "scan_limit_hit": False,
        "scanned_bytes": 0, "rotated_files": 0,
    }
    events: list[dict] = []
    budget = SCAN_LIMIT_BYTES
    for path in files:
        if path.name.endswith(".events.jsonl.1"):
            counter["rotated_files"] += 1
        if budget <= 0:
            counter["scan_limit_hit"] = True
            counter["truncated"] = True
            break
        fd = _open_regular_readonly(path)
        if fd is None:
            continue
        try:
            sub_counter = dict(counter)
            for line in _iter_lines_bounded(fd, remaining=budget,
                                            counter=sub_counter):
                if not line:
                    continue
                event = _read_event_ok(
                    line, target_key=target_key, target_run_id=target_run_id,
                    target_trade_date=target_trade_date, account_id=account_id)
                if event is None:
                    sub_counter["corrupted_lines"] += 1
                    continue
                if _event_matches(event, min_level=min_level,
                                  event_filter=event_filter, order_id=order_id):
                    events.append(event)
            used = sub_counter["scanned_bytes"] - counter["scanned_bytes"]
            budget -= max(0, used)
            counter.update(sub_counter)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    return events, counter


def query_events(*, account_id: str, run_id: Optional[str] = None,
                 date: Optional[str] = None, min_level: str = "info",
                 event: tuple[str, ...] | list[str] | None = None,
                 order_id: Optional[int] = None, tail: int = 100,
                 follow: bool = False, clock_obj=None,
                 out: Optional[Callable[[str], None]] = None) -> dict:
    """只读查询事件；follow 时委托 follow_events（out 必须提供）。"""
    account = str(account_id or "").strip()
    if not account:
        raise ObservabilityError("缺少 account_id")
    compact = normalize_date(date) if date else None
    safe_run = validate_run_id(run_id) if run_id else None
    level = str(min_level or "info").lower()
    if level not in LEVELS:
        raise ObservabilityError("level 必须为 debug/info/warn/error")
    try:
        tail_n = int(tail)
    except (TypeError, ValueError) as exc:
        raise ObservabilityError("tail 必须为正整数") from exc
    if tail_n < 1 or tail_n > 1000:
        raise ObservabilityError("tail 范围 1-1000")
    if order_id is not None:
        try:
            order_id = int(order_id)
        except (TypeError, ValueError) as exc:
            raise ObservabilityError("order-id 必须为正整数") from exc
        if order_id <= 0:
            raise ObservabilityError("order-id 必须为正整数")
    event_list: list[str] = []
    for name in (event or ()):
        text = str(name or "")
        if not _LINE_PATTERN.fullmatch(text):
            raise ObservabilityError("event 名称非法")
        event_list.append(text)
    if follow:
        if out is None:
            raise ObservabilityError("follow 需要回调输出")
        return follow_events(
            account_id=account, run_id=safe_run, date=compact,
            min_level=level, event=event_list, order_id=order_id,
            tail=tail_n, clock_obj=clock_obj, out=out)
    chosen_run, chosen_date, files = _candidate_entries(
        account, run_id=safe_run, compact_date=compact)
    if not files:
        return {
            "ok": True, "account_id": account, "account_key": account_key(account),
            "run_id": chosen_run or safe_run,
            "trade_date": display_date(chosen_date) if chosen_date else None,
            "events": [],
            "meta": {
                "data_available": False, "matched": 0, "returned": 0,
                "has_more": False, "corrupted_lines": 0, "rotated_files": 0,
                "truncated": False, "scan_limit_hit": False,
            },
        }
    target_key = account_key(account)
    target_date = display_date(chosen_date)
    events, counter = _scan_files(
        files, min_level=level, event_filter=event_list, order_id=order_id,
        target_key=target_key, target_run_id=chosen_run,
        target_trade_date=target_date, account_id=account)
    matched = len(events)
    returned = events[-tail_n:]
    return {
        "ok": True, "account_id": account, "account_key": target_key,
        "run_id": chosen_run,
        "trade_date": target_date,
        "events": returned,
        "meta": {
            "data_available": True,
            "matched": matched,
            "returned": len(returned),
            "has_more": matched > len(returned),
            "corrupted_lines": int(counter.get("corrupted_lines") or 0),
            "rotated_files": int(counter.get("rotated_files") or 0),
            "truncated": bool(counter.get("truncated")),
            "scan_limit_hit": bool(counter.get("scan_limit_hit")),
        },
    }


# ── follow（只读增量/轮转/截断/终态退出） ─────────────────────────────────

def _read_run_info(run_info) -> Optional[dict]:
    if not callable(run_info):
        return None
    try:
        info = run_info()
    except Exception:  # noqa: BLE001
        return None
    return info if isinstance(info, dict) else None


def _run_info_compact_date(info: Optional[dict]) -> Optional[str]:
    if not isinstance(info, dict):
        return None
    raw = info.get("trade_date")
    if not raw:
        return None
    try:
        return normalize_date(str(raw))
    except ObservabilityError:
        return None


def _extract_follow_events(data: bytes, partial: bytes, *,
                           target_key: str, target_run_id: str,
                           target_trade_date: str, account_id: str,
                           min_level: str, event_filter,
                           order_id: Optional[int]) -> tuple[bytes, list[dict], dict]:
    """从增量字节流提取匹配事件，保留未闭合半行；matched 与查询同语义。"""
    result = {"matched": 0, "corrupted": 0, "truncated": False}
    events: list[dict] = []
    buffer = partial + data
    while True:
        newline = buffer.find(b"\n")
        if newline < 0:
            if len(buffer) > MAX_LINE_BYTES:
                result["corrupted"] += 1
                result["truncated"] = True
                buffer = b""
            break
        line = buffer[:newline]
        buffer = buffer[newline + 1:]
        if len(line) > MAX_LINE_BYTES:
            result["corrupted"] += 1
            result["truncated"] = True
            continue
        if not line:
            continue
        event = _read_event_ok(
            line, target_key=target_key, target_run_id=target_run_id,
            target_trade_date=target_trade_date, account_id=account_id)
        if event is None:
            result["corrupted"] += 1
            continue
        if _event_matches(event, min_level=min_level,
                          event_filter=event_filter, order_id=order_id):
            result["matched"] += 1
            events.append(event)
    return buffer, events, result


def _read_fd_to_eof(fd: int, offset: int, partial: bytes, *,
                    target_key: str, target_run_id: str,
                    target_trade_date: str, account_id: str,
                    min_level: str, event_filter, order_id: Optional[int],
                    max_bytes: int = SCAN_LIMIT_BYTES) -> tuple[int, bytes, list[dict], dict]:
    total = 0
    matched_events: list[dict] = []
    agg = {"matched": 0, "corrupted": 0, "truncated": False}
    while total < max_bytes:
        try:
            os.lseek(fd, offset + total, os.SEEK_SET)
            chunk = os.read(fd, min(65536, max_bytes - total))
        except OSError:
            break
        if not chunk:
            break
        total += len(chunk)
        partial, events, res = _extract_follow_events(
            chunk, partial, target_key=target_key,
            target_run_id=target_run_id, target_trade_date=target_trade_date,
            account_id=account_id, min_level=min_level,
            event_filter=event_filter, order_id=order_id)
        matched_events.extend(events)
        agg["matched"] += res["matched"]
        agg["corrupted"] += res["corrupted"]
        agg["truncated"] = agg["truncated"] or res["truncated"]
    return offset + total, partial, matched_events, agg


def follow_events(*, account_id: str, run_id: Optional[str],
                  date: Optional[str], min_level: str, event,
                  order_id: Optional[int], tail: int = 100,
                  clock_obj=None, out: Callable[[dict], None],
                  poll_interval: float = 0.1,
                  idle_grace: float = 1.0,
                  terminal_check: Optional[Callable[[Optional[str]], bool]] = None,
                  run_info: Optional[Callable[[], Optional[dict]]] = None,
                  max_seconds: Optional[float] = None,
                  sleep_fn: Optional[Callable[[float], None]] = None,
                  monotonic_fn: Callable[[], float] = time.monotonic,
                  on_poll: Optional[Callable[[], None]] = None) -> dict:
    """流式只读跟随；out 接收 {"type": "event"/"stream_reset"/"summary"} 字典。"""
    account = str(account_id or "").strip()
    if not account:
        raise ObservabilityError("缺少 account_id")
    compact_date = normalize_date(date) if date else None
    safe_run = validate_run_id(run_id) if run_id else None
    key = account_key(account)
    info = _read_run_info(run_info)
    info_run_raw = info.get("run_id") if isinstance(info, dict) else None
    try:
        info_run = validate_run_id(info_run_raw) if info_run_raw else None
    except ObservabilityError:
        info_run = None
    info_date = _run_info_compact_date(info)
    info_state = str((info or {}).get("state") or "")
    info_active = bool(info_run and info_state in (
        "starting", "running", "stopping"))
    date_matches_info = (compact_date is None
                         or (info_date is not None and compact_date == info_date))

    bound_run: Optional[str] = safe_run
    bound_date: Optional[str] = compact_date
    active_wait = False
    if safe_run:
        if bound_date is None and info_run == safe_run and info_date:
            bound_date = info_date
        active_wait = bool(
            info_run == safe_run and info_active and date_matches_info
            and (bound_date is None or bound_date == info_date))
    else:
        if info_run and info_date and date_matches_info:
            # 绑定当前生命周期记录，优先于目录中可能存在的旧运行文件
            bound_run = info_run
            bound_date = info_date
            active_wait = bool(info_active)
        else:
            bound_run, bound_date, _ = _candidate_entries(
                account, run_id=None, compact_date=compact_date)
            # 若唯一可用文件属于其他日期且用户未限定日期，保留发现结果
    if bound_run and bound_date is None and bound_run == info_run and info_date:
        bound_date = info_date
    chosen_run = bound_run
    chosen_date = bound_date
    files: list[Path] = []
    if chosen_run and chosen_date:
        chosen_run, chosen_date, files = _candidate_entries(
            account, run_id=chosen_run, compact_date=chosen_date)
    elif chosen_run:
        chosen_run, chosen_date, files = _candidate_entries(
            account, run_id=chosen_run, compact_date=None)
        if chosen_date:
            bound_date = chosen_date
        if chosen_run == info_run and info_date and chosen_date is None:
            chosen_date = info_date
            bound_date = info_date
    if chosen_run is None or chosen_date is None:
        summary = _follow_summary(account, chosen_run, chosen_date, 0, 0, 0, 0,
                                  False, False, 0, False)
        out({"type": "summary", **summary})
        return summary
    target_key = key
    target_date = display_date(chosen_date)
    active_run = chosen_run

    def _terminal() -> Optional[bool]:
        if callable(run_info):
            current = _read_run_info(run_info)
            if current is None:
                return True
            cur_run = str(current.get("run_id") or "")
            if not cur_run or cur_run != active_run:
                return True
            cur_date = _run_info_compact_date(current)
            if cur_date and cur_date != chosen_date:
                return True
            state = str(current.get("state") or "")
            return state not in {"starting", "running", "stopping"}
        if terminal_check is not None:
            try:
                return bool(terminal_check(active_run))
            except Exception:  # noqa: BLE001
                return False
        return None

    started_mono = monotonic_fn()
    last_change = started_mono
    timed_out = False

    def _notify_poll() -> None:
        if on_poll is None:
            return
        try:
            on_poll()
        except FollowObserverClosed:
            # 观察者主动关闭（管道断开/终端关闭）：终止跟随，不能吞掉。
            raise
        except Exception:  # noqa: BLE001 - 回调异常不影响只读跟随
            pass

    # 目标为当前活跃 starting/running 且尚无文件：绑定该 run 等待文件出现
    if not files and active_wait:
        while True:
            if max_seconds is not None and monotonic_fn() - started_mono > max_seconds:
                timed_out = True
                break
            try:
                _, _, probe_files = _candidate_entries(
                    account, run_id=active_run, compact_date=chosen_date)
            except ObservabilityPathError:
                raise
            if probe_files:
                files = probe_files
                last_change = monotonic_fn()
                break
            term = _terminal()
            if term is True and monotonic_fn() - last_change >= idle_grace:
                break
            if term is None and monotonic_fn() - last_change >= idle_grace:
                break
            _notify_poll()
            if sleep_fn is not None:
                sleep_fn(poll_interval)
            else:
                time.sleep(poll_interval)
    data_available = bool(files)

    # 初始读取：轮转文件完整扫描 + 当前文件保留 cursor 与 partial
    matched = 0
    returned = 0
    corrupted = 0
    rotated = 0
    truncated = False
    scan_limit_hit = False
    stream_resets = 0
    initial_events: list[dict] = []
    current_path = event_log_path(account, chosen_date, active_run)
    rotated_files = [p for p in files if p.name.endswith(".events.jsonl.1")]
    if rotated_files:
        events, counter = _scan_files(
            rotated_files, min_level=min_level, event_filter=event,
            order_id=order_id, target_key=target_key,
            target_run_id=active_run, target_trade_date=target_date,
            account_id=account)
        corrupted += int(counter.get("corrupted_lines") or 0)
        rotated += int(counter.get("rotated_files") or 0)
        truncated = truncated or bool(counter.get("truncated"))
        scan_limit_hit = scan_limit_hit or bool(counter.get("scan_limit_hit"))
        initial_events.extend(events)

    fd = None
    tracked_inode = None
    offset = 0
    partial = b""
    try:
        info_cur = _lstat_regular(current_path)
    except ObservabilityPathError:
        raise
    if info_cur is not None:
        fd = _open_regular_readonly(current_path)
        if fd is not None:
            finfo = os.fstat(fd)
            tracked_inode = (finfo.st_dev, finfo.st_ino)
            data_available = True
            offset, partial, cur_events, agg = _read_fd_to_eof(
                fd, 0, b"", target_key=target_key, target_run_id=active_run,
                target_trade_date=target_date, account_id=account,
                min_level=min_level, event_filter=event, order_id=order_id)
            initial_events.extend(cur_events)
            corrupted += agg["corrupted"]
            truncated = truncated or agg["truncated"]
    total_initial = len(initial_events)
    initial_emit = initial_events[-int(tail):] if initial_events else []
    try:
        for item in initial_emit:
            out({"type": "event", **item})
    except BaseException:
        # 初始 emit 尚未进入下方 try/finally：回调抛异常时先关闭已打开的 fd。
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    matched += total_initial
    returned += len(initial_emit)

    if not data_available and fd is None and not rotated_files:
        summary = _follow_summary(
            account, active_run, chosen_date, matched, returned, corrupted,
            rotated, truncated, scan_limit_hit, stream_resets, False)
        if timed_out:
            summary["meta"]["timed_out"] = True
        out({"type": "summary", **summary})
        return summary

    try:
        last_change = monotonic_fn() if (total_initial or files) else last_change
        while True:
            if max_seconds is not None and monotonic_fn() - started_mono > max_seconds:
                timed_out = True
                break
            try:
                cur_info = _lstat_regular(current_path)
            except ObservabilityPathError:
                raise
            if cur_info is not None:
                cur_inode = (cur_info.st_dev, cur_info.st_ino)
                if fd is None:
                    fd = _open_regular_readonly(current_path)
                    if fd is not None:
                        tracked_inode = cur_inode
                        offset = 0
                        partial = b""
                        last_change = monotonic_fn()
                elif tracked_inode != cur_inode:
                    # 旧 fd 指向被轮转的旧 inode：读完尾部再切新文件
                    if fd is not None:
                        try:
                            new_offset, partial, drained, agg = _read_fd_to_eof(
                                fd, offset, partial,
                                target_key=target_key,
                                target_run_id=active_run,
                                target_trade_date=target_date,
                                account_id=account, min_level=min_level,
                                event_filter=event, order_id=order_id)
                            offset = new_offset
                            corrupted += agg["corrupted"]
                            truncated = truncated or agg["truncated"]
                            for item in drained:
                                out({"type": "event", **item})
                            matched += len(drained)
                            returned += len(drained)
                            if drained:
                                last_change = monotonic_fn()
                        finally:
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                    fd = _open_regular_readonly(current_path)
                    offset = 0
                    partial = b""
                    tracked_inode = cur_inode
                    stream_resets += 1
                    out({"type": "stream_reset", "reason": "rotation",
                         "run_id": active_run})
                    last_change = monotonic_fn()
            if fd is not None:
                try:
                    st = os.fstat(fd)
                except OSError:
                    st = None
                if st is not None:
                    if st.st_size < offset:
                        # 同 inode 截断：复位 offset/partial，保留 cursor
                        offset = 0
                        partial = b""
                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                        except OSError:
                            pass
                        stream_resets += 1
                        out({"type": "stream_reset", "reason": "truncated",
                             "run_id": active_run})
                        last_change = monotonic_fn()
                    if st.st_size > offset:
                        try:
                            os.lseek(fd, offset, os.SEEK_SET)
                            chunk = os.read(
                                fd, min(1 << 20, st.st_size - offset))
                        except OSError:
                            chunk = b""
                        if chunk:
                            offset += len(chunk)
                            partial, events, res = _extract_follow_events(
                                chunk, partial, target_key=target_key,
                                target_run_id=active_run,
                                target_trade_date=target_date,
                                account_id=account, min_level=min_level,
                                event_filter=event, order_id=order_id)
                            corrupted += res["corrupted"]
                            truncated = truncated or res["truncated"]
                            for item in events:
                                out({"type": "event", **item})
                            matched += len(events)
                            returned += len(events)
                            last_change = monotonic_fn()
                else:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = None
            now_mono = monotonic_fn()
            term = _terminal()
            if term is True:
                if now_mono - last_change >= idle_grace:
                    break
            elif term is None and now_mono - last_change >= idle_grace:
                break
            _notify_poll()
            if sleep_fn is not None:
                sleep_fn(poll_interval)
            else:
                time.sleep(poll_interval)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    data_available = bool(data_available or matched > 0 or files)
    summary = _follow_summary(
        account, active_run, chosen_date, matched, returned, corrupted,
        rotated, truncated, scan_limit_hit, stream_resets, data_available)
    if timed_out:
        summary["meta"]["timed_out"] = True
    out({"type": "summary", **summary})
    return summary


def _follow_summary(account_id: str, run_id: Optional[str],
                    compact_date: Optional[str], matched: int, returned: int,
                    corrupted: int, rotated: int, truncated: bool,
                    scan_limit_hit: bool, stream_resets: int,
                    data_available: bool) -> dict:
    return {
        "ok": True, "account_id": account_id,
        "account_key": account_key(account_id),
        "run_id": run_id,
        "trade_date": display_date(compact_date) if compact_date else None,
        "meta": {
            "data_available": bool(data_available),
            "matched": matched, "returned": returned, "has_more": False,
            "corrupted_lines": corrupted, "rotated_files": rotated,
            "truncated": bool(truncated),
            "scan_limit_hit": bool(scan_limit_hit),
            "stream_resets": stream_resets,
        },
    }


# ── status health（只读纯函数） ───────────────────────────────────────────

_CONSERVATIVE_HEALTH = {
    "stalled", "clock_anomaly", "process_dead", "unknown", "legacy_unknown",
}
_MARKET_WAIT_REASONS = {"pre_open", "lunch", "non_trading", "closed"}


def _parse_number(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _sanitize_health_token(value: Any, *, account_id: str = "",
                           account_key_value: str = "",
                           limit: int = 80) -> str:
    text, _ = _sanitize_identifier(
        value, account_id=account_id, account_key_value=account_key_value,
        limit=limit)
    return text or "other"


def _sanitize_health_text(value: Any, *, account_id: str = "",
                          account_key_value: str = "",
                          limit: int = 120) -> str:
    text, _ = _sanitize_free_text(
        value, account_id=account_id, account_key_value=account_key_value,
        limit=limit)
    return text


def _inspect_event_log(path: Optional[Path], *, active: bool,
                       account_id: str, run_id: str,
                       trade_date: str) -> dict:
    out = {
        "available": False, "event_log_path": str(path) if path else None,
        "size_bytes": 0, "rotated": 0, "corrupted_lines": 0,
        "truncated": False, "status": "missing", "unsafe": False,
        "last_write_error_at": None,
    }
    if path is None:
        out["status"] = "legacy"
        return out
    try:
        parent_ok = _check_dir_chain(path.parent)
    except ObservabilityPathError:
        out["status"] = "anomaly"
        out["unsafe"] = True
        return out
    if not parent_ok:
        return out
    try:
        info = _lstat_regular(path)
    except ObservabilityPathError:
        out["status"] = "anomaly"
        out["unsafe"] = True
        return out
    rotated_path = path.with_name(path.name + ".1")
    try:
        rot_info = _lstat_regular(rotated_path)
        if rot_info is not None:
            out["rotated"] = 1
    except ObservabilityPathError:
        out["status"] = "anomaly"
        out["unsafe"] = True
        return out
    if info is None:
        return out
    out["available"] = True
    out["size_bytes"] = int(info.st_size)
    out["status"] = "ok"
    try:
        target_date = display_date(normalize_date(str(trade_date)))
    except ObservabilityError:
        out["status"] = "anomaly"
        return out
    try:
        target_key = account_key(account_id)
    except Exception:  # noqa: BLE001
        out["status"] = "anomaly"
        return out
    try:
        fd = _open_regular_readonly(path)
    except ObservabilityError:
        out["status"] = "anomaly"
        out["unsafe"] = True
        return out
    if fd is not None:
        try:
            size = int(os.fstat(fd).st_size)
            start = max(0, size - 8192)
            os.lseek(fd, start, os.SEEK_SET)
            data = os.read(fd, max(0, min(8192, size - start)))
            if start > 0 and data:
                # 从文件中后段起读：跳过窗口首段残行，不把半行误判损坏
                nl = data.find(b"\n")
                if nl < 0:
                    out["corrupted_lines"] += 1
                    out["truncated"] = True
                    data = b""
                else:
                    data = data[nl + 1:]
            trailing_partial = bool(data and not data.endswith(b"\n"))
            if trailing_partial:
                cut = data.rfind(b"\n")
                if cut < 0:
                    data = b""
                else:
                    data = data[:cut + 1]
                if not active:
                    out["truncated"] = True
            if data:
                lines = data.split(b"\n")[:-1][-50:]
                for line in lines:
                    if not line:
                        continue
                    if len(line) > MAX_LINE_BYTES:
                        out["corrupted_lines"] += 1
                        out["truncated"] = True
                        continue
                    parsed = _parse_event_line(line)
                    if parsed is None:
                        out["corrupted_lines"] += 1
                        continue
                    safe = _sanitize_read_event(
                        parsed, target_key=target_key,
                        target_run_id=run_id, target_trade_date=target_date,
                        account_id=account_id)
                    if safe is None:
                        out["corrupted_lines"] += 1
        except (OSError, ObservabilityError, TypeError, ValueError):
            out["status"] = "anomaly"
            out["read_error"] = True
            return out
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    if out["corrupted_lines"] or out["truncated"]:
        out["status"] = "anomaly"
    return out


def _health_error_summary(record: dict, *, account_id: str,
                          account_key_value: str = "") -> dict:
    progress = record.get("progress") if isinstance(
        record.get("progress"), dict) else {}
    last = progress.get("last_error") if isinstance(
        progress.get("last_error"), dict) else None
    normalized = None
    if last:
        code = _sanitize_health_token(last.get("code"), account_id=account_id,
                                      account_key_value=account_key_value,
                                      limit=60)
        phase = _sanitize_health_token(last.get("phase"), account_id=account_id,
                                       account_key_value=account_key_value,
                                       limit=40)
        message = _sanitize_health_text(
            last.get("message"), account_id=account_id,
            account_key_value=account_key_value, limit=120)
        normalized = {
            "code": code or "other",
            "at": _sanitize_health_token(last.get("at"), account_id=account_id,
                                         account_key_value=account_key_value,
                                         limit=40),
            "phase": phase or "unknown",
            "message": message,
        }
    by_code_raw = progress.get("by_error_code") if isinstance(
        progress.get("by_error_code"), dict) else {}
    by_code = {}
    for idx, (k, v) in enumerate(by_code_raw.items()):
        if idx >= 10:
            break
        code_key = _sanitize_health_token(k, account_id=account_id,
                                          account_key_value=account_key_value,
                                          limit=40) or "other"
        by_code[code_key] = _parse_number(v)
    return {
        "last": normalized,
        "total": _parse_number(progress.get("error_total")),
        "by_code": by_code,
        "consecutive_failures": _parse_number(
            progress.get("consecutive_failures")),
        "last_recovered_at": _sanitize_health_token(
            progress.get("last_recovered_at"), account_id=account_id,
            account_key_value=account_key_value, limit=40) or None,
        "recovery_count": _parse_number(progress.get("recovery_count")),
    }


def _strict_nonneg_int(value: Any) -> Optional[int]:
    if type(value) is int and value >= 0:
        return value
    return None


def _strict_nonneg_number(value: Any) -> Optional[float | int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0:
        return None
    return value


def _health_activity(progress: dict, business: dict) -> dict:
    orders = _strict_nonneg_int(progress.get("orders_submitted"))
    fills = _strict_nonneg_int(progress.get("fills_applied"))
    filled_qty = _strict_nonneg_number(progress.get("filled_qty"))
    inflight_raw = business.get("inflight") if isinstance(business, dict) else None
    inflight = len(inflight_raw) if isinstance(inflight_raw, list) else None
    return {
        "orders_submitted": orders,
        "fills_applied": fills,
        "filled_qty": filled_qty,
        "inflight": inflight,
        "orders_submitted_known": orders is not None,
        "fills_applied_known": fills is not None,
        "filled_qty_known": filled_qty is not None,
        "inflight_known": inflight is not None,
    }


def _health_summary(*, record_present: bool, running_state: str,
                    active: bool, effective: dict, business: dict) -> dict:
    effective = effective if isinstance(effective, dict) else {}
    business = business if isinstance(business, dict) else {}
    if not record_present:
        account = {"known": False, "status": "unknown",
                   "process_ready": None, "business_status": "unknown"}
    else:
        bstatus = _sanitize_health_token(business.get("status") or "unknown",
                                         limit=40) or "unknown"
        warnings = business.get("warnings") if isinstance(
            business.get("warnings"), dict) else {}
        missing = [str(x) for x in (warnings.get("missing_prerequisites") or [])
                   if x]
        blocked = (bstatus == "account_blocked" or any(
            x.startswith(("account_", "simulation_")) or "identity" in x
            for x in missing))
        ready_val = effective.get("ready")
        if running_state in {"stale", "unmanaged", "unverified", "unconfigured"}:
            astatus = running_state
        elif blocked:
            astatus = "blocked"
        elif running_state in {"stopped", "completed", "failed"}:
            astatus = running_state
        elif running_state == "starting":
            astatus = "starting"
        elif ready_val is True:
            astatus = "ready"
        elif running_state in {"running", "stopping"}:
            astatus = running_state
        else:
            astatus = "unknown"
        account = {"known": True, "status": astatus,
                   "process_ready": bool(ready_val)
                   if isinstance(ready_val, bool) else None,
                   "business_status": bstatus}
    market = business.get("market") if isinstance(
        business.get("market"), dict) else {}
    market_status = str(market.get("status") or "") if market else ""
    market_summary = {
        "known": bool(market_status),
        "status": _sanitize_health_token(market_status, limit=40)
        if market_status else "unknown",
    }
    rec = business.get("reconciliation") if isinstance(
        business.get("reconciliation"), dict) else {}
    rec_keys = {"ok", "unresolved_count", "block_new_buys", "block_all"}
    rec_known = bool(rec) and any(k in rec for k in rec_keys)
    if not rec_known:
        reco = {"known": False, "status": "unknown", "ok": None,
                "unresolved_count": None, "block_all": None,
                "block_new_buys": None}
    else:
        unresolved = _strict_nonneg_int(rec.get("unresolved_count"))
        block_any = bool(rec.get("block_new_buys") or rec.get("block_all"))
        ok_val = rec.get("ok")
        if block_any:
            rstatus = "blocked"
        elif unresolved is not None and unresolved > 0:
            rstatus = "unresolved"
        elif ok_val is False:
            rstatus = "unresolved"
        elif ok_val is True:
            rstatus = "ok"
        else:
            rstatus = "unknown"
        reco = {
            "known": True, "status": rstatus,
            "ok": bool(ok_val) if isinstance(ok_val, bool) else None,
            "unresolved_count": unresolved,
            "block_all": bool(rec.get("block_all"))
            if "block_all" in rec else None,
            "block_new_buys": bool(rec.get("block_new_buys"))
            if "block_new_buys" in rec else None,
        }
    return {"account": account, "market": market_summary,
            "reconciliation": reco}


def _blocking_reasons(business: dict, health_status: str,
                      stop_requested: bool, *, account_id: str = "",
                      account_key_value: str = "") -> list[str]:
    reasons: list[str] = []
    if stop_requested:
        reasons.append("stop_requested")
    business = business if isinstance(business, dict) else {}
    warnings = business.get("warnings") if isinstance(
        business.get("warnings"), dict) else {}
    for item in (warnings.get("missing_prerequisites") or []):
        text = _sanitize_health_token(item, account_id=account_id,
                                      account_key_value=account_key_value,
                                      limit=80)
        if text and text != "other" and text not in reasons:
            reasons.append(text)
    prep = business.get("prep") if isinstance(business.get("prep"), dict) else {}
    if prep and prep.get("buy_allowed") is False and prep.get("reason"):
        text = _sanitize_health_token(prep.get("reason"), account_id=account_id,
                                      account_key_value=account_key_value,
                                      limit=80)
        if text not in reasons:
            reasons.append(text)
    rec = business.get("reconciliation") if isinstance(
        business.get("reconciliation"), dict) else {}
    if rec.get("block_new_buys") or rec.get("block_all"):
        reason = rec.get("block_reason") or "reconciliation_block"
        text = _sanitize_health_token(reason, account_id=account_id,
                                      account_key_value=account_key_value,
                                      limit=80)
        if text not in reasons:
            reasons.append(text)
    market = business.get("market") if isinstance(
        business.get("market"), dict) else {}
    if market.get("refresh_error"):
        reasons.append("market_connection_unavailable")
    if health_status in _CONSERVATIVE_HEALTH:
        reasons.append(f"health:{health_status}")
    out: list[str] = []
    for item in reasons:
        if item and item not in out:
            out.append(item[:120])
        if len(out) >= 20:
            break
    return out


def build_health(record: Optional[dict], *, account_id: str,
                 effective: dict, clock_obj=None,
                 legacy_log_path: str | None = None) -> dict:
    """只读计算 status health（不写任何内容；不改变既有业务权限字段）。"""
    effective = effective if isinstance(effective, dict) else {}
    business = effective.get("business")
    if not isinstance(business, dict):
        business = record.get("business") if isinstance(
            record, (dict,)) and isinstance(record.get("business"), dict) else {}
    now = _now(clock_obj)
    now_ms = int(now.timestamp() * 1000)
    now_iso = _iso(now)
    key_value = account_key(account_id) if account_id else ""
    base_health = {
        "schema": SCHEMA, "available": False, "status": "legacy_unknown",
        "progress": {
            "cycle": None, "stage": "", "last_loop_at": None,
            "last_success_at": None, "waiting_until": None,
            "schedule_delay_ms": None, "last_cycle_duration_ms": None,
        },
        "duration_ms": None,
        "activity": {
            "orders_submitted": None, "fills_applied": None,
            "filled_qty": None, "inflight": None,
            "orders_submitted_known": False, "fills_applied_known": False,
            "filled_qty_known": False, "inflight_known": False,
        },
        "summary": {
            "health": "legacy_unknown",
            "account": {"known": False, "status": "unknown",
                        "process_ready": None, "business_status": "unknown"},
            "market": {"known": False, "status": "unknown"},
            "reconciliation": {"known": False, "status": "unknown",
                               "ok": None, "unresolved_count": None,
                               "block_all": None, "block_new_buys": None},
        },
        "error": {
            "last": None, "total": 0, "by_code": {}, "consecutive_failures": 0,
            "last_recovered_at": None, "recovery_count": 0,
        },
        "blocking_reasons": [],
        "clock": {"status": "unknown", "skew_ms": 0, "checked_at": now_iso},
        "log": {
            "available": False, "event_log_path": None, "size_bytes": 0,
            "rotated": 0, "corrupted_lines": 0, "truncated": False,
            "estimated_dropped": 0, "estimated_write_failed": 0,
            "queue_dropped": 0, "last_write_error_at": None,
            "status": "legacy", "dropped_fields": 0, "serialize_failed": 0,
            "rotation_failed": 0, "initialization_failed": False,
        },
        "reasons": ["legacy_record_no_progress"],
        "permissions_stale": True,
    }
    safe_legacy = None
    if legacy_log_path and record is not None:
        try:
            run_id_hint = str(record.get("run_id") or "")
            expected_log = log_dir_path() / (
                f"{account_key(account_id)}-{run_id_hint}.log")
            if (run_id_hint and str(legacy_log_path) == str(expected_log)
                    and "\n" not in str(legacy_log_path)
                    and "\r" not in str(legacy_log_path)):
                safe_legacy = str(legacy_log_path)
        except Exception:  # noqa: BLE001
            safe_legacy = None
    if safe_legacy:
        base_health["log"]["legacy_log_path"] = safe_legacy
    if record is None or not isinstance(record, dict):
        record_corrupt = bool(effective.get("corrupt"))
        state = str(effective.get("effective_state") or "")
        base_health["summary"] = {
            **_health_summary(record_present=False, running_state=state,
                              active=False, effective=effective,
                              business=business),
            "health": "process_dead" if (record_corrupt or state == "stale")
            else "unknown",
        }
        if record_corrupt or state == "stale":
            base_health["status"] = "process_dead"
            base_health["reasons"] = ["record_corrupt_or_missing"]
            base_health["permissions_stale"] = True
            base_health["blocking_reasons"] = _blocking_reasons(
                business, "process_dead", bool(effective.get("stop_requested")),
                account_id=account_id, account_key_value=key_value)
        else:
            base_health["status"] = "unknown"
            base_health["reasons"] = ["no_record"]
            base_health["permissions_stale"] = True
        return base_health
    progress = record.get("progress")
    if not isinstance(progress, dict):
        state = str(effective.get("effective_state") or "")
        activity = _health_activity({}, business)
        base_health["activity"] = activity
        for key in ("orders_submitted", "fills_applied", "filled_qty",
                    "inflight"):
            base_health[key] = activity[key]
        base_health["summary"] = {
            **_health_summary(record_present=True, running_state=state,
                              active=bool(effective.get("active")),
                              effective=effective, business=business),
            "health": "process_dead" if state == "stale"
            else "legacy_unknown",
        }
        if state == "stale":
            base_health["status"] = "process_dead"
            base_health["reasons"] = ["process_dead_legacy"]
        return base_health
    # 校验 progress 自洽
    try:
        if progress.get("schema") != SCHEMA:
            raise ValueError("schema")
        stage = _sanitize_health_token(
            progress.get("stage"), account_id=account_id,
            account_key_value=key_value, limit=40)
        if not stage or stage == "other":
            raise ValueError("stage")
        tick_seq = _parse_required_int(progress.get("tick_seq"))
        consecutive = _parse_required_int(progress.get("consecutive_failures"))
        error_total = _parse_required_int(progress.get("error_total"))
        if not isinstance(progress.get("clock_ok"), bool):
            raise ValueError("clock_ok")
        stage_dt = _parse_iso(progress.get("stage_started_at"))
        last_loop_dt = _parse_iso(progress.get("last_loop_at"))
        waiting = progress.get("waiting")
        if waiting is not None and not isinstance(waiting, dict):
            raise ValueError("waiting")
        waiting_reason = str((waiting or {}).get("reason") or "")
        if waiting_reason and not _TOKEN_RE.fullmatch(waiting_reason):
            waiting_reason = "other"
    except (ValueError, TypeError):
        base_health.update({
            "available": True, "status": "unknown",
            "reasons": ["invalid_progress"], "permissions_stale": True,
        })
        base_health["error"] = _health_error_summary(
            record, account_id=account_id, account_key_value=key_value)
        base_health["activity"] = _health_activity({}, business)
        base_health["summary"] = {
            **_health_summary(
                record_present=True,
                running_state=str(effective.get("effective_state") or ""),
                active=bool(effective.get("active")), effective=effective,
                business=business),
            "health": "unknown",
        }
        base_health["blocking_reasons"] = _blocking_reasons(
            business, "unknown", bool(effective.get("stop_requested")),
            account_id=account_id, account_key_value=key_value)
        return base_health
    poll_seconds = 60
    frozen = record.get("frozen") if isinstance(record.get("frozen"), dict) else {}
    try:
        poll_seconds = max(5, int(frozen.get("poll_seconds") or 60))
    except (TypeError, ValueError):
        poll_seconds = 60
    grace = max(15, min(poll_seconds, 180))
    first_cycle_grace = max(60, min(2 * poll_seconds, 180))
    # 活跃期 180s 无进展判 stalled；poll_seconds>60 的等待同样封顶在 180s
    stall_threshold = 180
    error_summary = _health_error_summary(
        record, account_id=account_id, account_key_value=key_value)
    clock_ok = bool(progress.get("clock_ok"))
    skew_ms = _parse_number(progress.get("clock_skew_ms"))
    reasons: list[str] = []
    running_state = str(effective.get("effective_state")
                        or record.get("state") or "")
    active = bool(effective.get("active"))
    terminal = running_state in {"stopped", "completed", "failed"}
    # 先做记录/时间自洽检查
    ts_candidates = [
        _parse_iso(progress.get("stage_started_at")),
        _parse_iso(progress.get("last_loop_at")),
        _parse_iso(progress.get("cycle_started_at")),
        _parse_iso(progress.get("last_success_at")),
        _parse_iso(progress.get("last_error_at")),
    ]
    future_bad = any(dt is not None and int(dt.timestamp() * 1000) > now_ms + 60_000
                     for dt in ts_candidates)
    clock_anomaly = (not clock_ok) or future_bad
    clock_block = {
        "status": "anomaly" if clock_anomaly else "ok",
        "skew_ms": skew_ms,
        "checked_at": now_iso,
    }
    # 业务日志检查
    stats = record.get("observability") if isinstance(
        record.get("observability"), dict) else {}
    run_id = str(record.get("run_id") or "")
    trade_date_raw = record.get("trade_date") or progress.get("trade_date")
    event_path = None
    target_date_display = ""
    try:
        if trade_date_raw:
            compact_td = normalize_date(str(trade_date_raw))
            target_date_display = display_date(compact_td)
        if run_id and target_date_display:
            event_path = event_log_path(account_id, target_date_display, run_id)
    except ObservabilityError:
        event_path = None
    active_process = active and not terminal
    log_info = _inspect_event_log(
        event_path, active=active_process, account_id=account_id,
        run_id=run_id, trade_date=target_date_display or '1970-01-01')
    write_failed = _parse_number(stats.get("write_failed"))
    rotation_failed = _parse_number(stats.get("rotation_failed"))
    serialize_failed = _parse_number(stats.get("serialize_failed"))
    dropped_fields = _parse_number(stats.get("dropped_fields"))
    dropped_queue = _parse_number(stats.get("dropped_queue_full"))
    dropped_budget = _parse_number(stats.get("dropped_cycle_budget"))
    dropped_close = _parse_number(stats.get("dropped_close"))
    retention_failed = _parse_number(stats.get("retention_failed"))
    dropped = (dropped_queue + dropped_budget + dropped_fields
               + dropped_close)
    init_failed = (stats.get("enabled") is False)
    log_info.update({
        "estimated_dropped": dropped,
        "estimated_write_failed": write_failed,
        "queue_dropped": dropped_queue,
        "last_write_error_at": _sanitize_health_token(
            stats.get("last_error_at"), account_id=account_id,
            account_key_value=key_value, limit=40) or None,
        "dropped_fields": dropped_fields,
        "serialize_failed": serialize_failed,
        "rotation_failed": rotation_failed,
        "initialization_failed": init_failed,
    })
    log_problem_codes: list[str] = []
    if init_failed:
        log_problem_codes.append("log_init_failed")
    if write_failed > 0:
        log_problem_codes.append("log_write_failed")
    if rotation_failed > 0:
        log_problem_codes.append("log_rotation_failed")
    if serialize_failed > 0:
        log_problem_codes.append("log_serialize_failed")
    if dropped > 0:
        log_problem_codes.append("log_dropped")
    if retention_failed > 0:
        log_problem_codes.append("log_retention_failed")
    read_error = bool(log_info.pop("read_error", False))
    unsafe = bool(log_info.pop("unsafe", False))
    if unsafe:
        log_problem_codes.append("log_unsafe_path")
    if read_error:
        log_problem_codes.append("log_read_error")
    if log_info.get("corrupted_lines"):
        log_problem_codes.append("log_corrupted")
    if log_info.get("truncated"):
        log_problem_codes.append("log_truncated")
    if log_problem_codes:
        log_info["status"] = "anomaly"
        reasons.append("log_anomaly")
        reasons.extend(log_problem_codes)
    elif log_info.get("status") == "anomaly":
        # 保留读取/路径异常，绝不被后续重写为 ok
        log_info["status"] = "anomaly"
        reasons.append("log_anomaly")
    elif log_info.get("status") == "legacy":
        pass
    elif log_info.get("status") == "missing":
        if stats.get("enabled") is True and active_process:
            log_info["status"] = "missing"
    else:
        log_info["status"] = "ok"
    # 状态判定（优先级：僵死/时钟/终态/首轮/等待/卡死 -> 再按失败与对账覆盖）
    if clock_anomaly:
        reasons.append("clock_anomaly")
    health_status = ""
    start_ref: Optional[int] = None
    if running_state == "stale" or (not active and running_state in {
            "stale", "unconfigured", "unmanaged", "unverified"}):
        health_status = "process_dead"
    elif clock_anomaly:
        health_status = "clock_anomaly"
    elif terminal:
        health_status = "ended"
    else:
        stage_dt_ms = int(stage_dt.timestamp() * 1000) if stage_dt else None
        last_loop_ms = int(last_loop_dt.timestamp() * 1000) if last_loop_dt else None
        start_ref = last_loop_ms or stage_dt_ms
        waiting_until_dt = _parse_iso((waiting or {}).get("until_at"))
        waiting_until_ms = (int(waiting_until_dt.timestamp() * 1000)
                            if waiting_until_dt else None)
        progress_ts = [dt for dt in (
            _parse_iso(progress.get("last_loop_at")),
            _parse_iso(progress.get("stage_started_at")),
            _parse_iso(progress.get("cycle_started_at")),
        ) if dt is not None]
        last_progress_ms = (max(int(dt.timestamp() * 1000)
                                for dt in progress_ts)
                            if progress_ts else None)
        no_progress_long = (last_progress_ms is not None and
                            now_ms - last_progress_ms > stall_threshold * 1000)
        wait_overdue_limit = stall_threshold * 1000
        if active and tick_seq == 0:
            started_ms = (int(_parse_iso(progress.get("loop_started_at")).timestamp() * 1000)
                          if _parse_iso(progress.get("loop_started_at")) else None)
            if started_ms is None:
                started_ms = _parse_iso_ms(record.get("started_at"))
            if started_ms is None:
                started_ms = now_ms
            if now_ms - started_ms <= first_cycle_grace * 1000:
                health_status = "first_cycle"
            else:
                health_status = "stalled"
                reasons.append("first_cycle_timeout")
        elif waiting and waiting_reason in _MARKET_WAIT_REASONS:
            health_status = "waiting_market"
            reasons.append(f"waiting:{waiting_reason}")
            if (waiting_until_ms is not None
                    and now_ms > waiting_until_ms + max(grace * 1000,
                                                       wait_overdue_limit)
                    and no_progress_long
                    and waiting_reason != "non_trading"):
                health_status = "stalled"
                reasons.append("waiting_market_overdue")
        elif waiting and waiting_reason:
            if waiting_until_ms is not None and not no_progress_long and (
                    now_ms <= waiting_until_ms + wait_overdue_limit):
                health_status = "waiting"
                reasons.append(f"waiting:{waiting_reason}")
            elif waiting_until_ms is None and not no_progress_long:
                health_status = "waiting"
                reasons.append(f"waiting:{waiting_reason}")
            else:
                health_status = "stalled"
                reasons.append("wait_overdue")
        else:
            ref_ms = start_ref if start_ref is not None else last_loop_ms
            if ref_ms is not None and now_ms - ref_ms > stall_threshold * 1000:
                health_status = "stalled"
                reasons.append(f"stage_stalled:{stage}")
            else:
                health_status = "healthy"
    # 失败/对账健康覆盖（等待不掩盖盘中故障；正常无信号无误报）
    business_rec = business.get("reconciliation") if isinstance(
        business.get("reconciliation"), dict) else {}
    unresolved_count = _parse_number(business_rec.get("unresolved_count"))
    reconciliation_bad = bool(
        business_rec.get("ok") is False
        or business_rec.get("block_new_buys")
        or unresolved_count > 0)
    if health_status not in {
            "process_dead", "clock_anomaly", "stalled", "unknown",
            "legacy_unknown", "ended"}:
        if (consecutive >= 3 or reconciliation_bad):
            health_status = "unhealthy"
            if consecutive >= 3:
                reasons.append("consecutive_failures>=3")
            if reconciliation_bad:
                reasons.append("reconciliation_unresolved")
        elif consecutive >= 1:
            health_status = "degraded"
            reasons.append("cycle_failed")
    if error_summary.get("last"):
        last = error_summary["last"]
        reasons.append(
            f"last_error:{last.get('code') or 'other'}@"
            f"{last.get('phase') or 'unknown'}")
    if health_status == "stalled":
        if stage:
            reasons.append(f"stage={stage}")
        reasons.append(f"elapsed_ms={max(0, now_ms - (start_ref or now_ms))}")
        if progress.get("last_success_at"):
            reasons.append("last_success_present")
    clean_reasons: list[str] = []
    for item in reasons:
        text = _sanitize_health_token(item, account_id=account_id,
                                      account_key_value=key_value,
                                      limit=120)
        if text and text not in clean_reasons:
            clean_reasons.append(text)
        if len(clean_reasons) >= 25:
            break
    blocking = _blocking_reasons(
        business, health_status, bool(effective.get("stop_requested")),
        account_id=account_id, account_key_value=key_value)
    last_success = progress.get("last_success_at")
    if last_success:
        last_success_safe = _sanitize_health_token(
            last_success, account_id=account_id,
            account_key_value=key_value, limit=40)
    else:
        last_success_safe = None
    last_loop_safe = _sanitize_health_token(
        progress.get("last_loop_at"), account_id=account_id,
        account_key_value=key_value, limit=40) \
        if progress.get("last_loop_at") else None
    waiting_until_safe = _sanitize_health_token(
        (waiting or {}).get("until_at"), account_id=account_id,
        account_key_value=key_value, limit=40) \
        if (waiting or {}).get("until_at") else None
    last_cycle_duration = _strict_nonneg_int(
        progress.get("last_cycle_duration_ms"))
    started_dt = _parse_iso(progress.get("started_at")
                            or record.get("started_at"))
    end_dt = now
    if terminal:
        stop_dt = _parse_iso(record.get("stopped_at"))
        if stop_dt is not None:
            end_dt = stop_dt
    duration_ms = None
    if started_dt is not None:
        try:
            duration_ms = max(0, int((end_dt - started_dt).total_seconds() * 1000))
        except (OverflowError, ValueError):
            duration_ms = None
    activity = _health_activity(progress, business)
    summary = _health_summary(
        record_present=True, running_state=running_state, active=active,
        effective=effective, business=business)
    summary["health"] = health_status
    result = {
        "schema": SCHEMA,
        "available": True,
        "status": health_status,
        "progress": {
            "cycle": tick_seq,
            "stage": stage,
            "last_loop_at": last_loop_safe,
            "last_success_at": last_success_safe,
            "waiting_until": waiting_until_safe,
            "waiting_reason": waiting_reason or None,
            "schedule_delay_ms": progress.get("last_schedule_delay_ms"),
            "last_cycle_duration_ms": last_cycle_duration,
        },
        "duration_ms": duration_ms,
        "activity": activity,
        "orders_submitted": activity["orders_submitted"],
        "fills_applied": activity["fills_applied"],
        "filled_qty": activity["filled_qty"],
        "inflight": activity["inflight"],
        "last_cycle_duration_ms": last_cycle_duration,
        "summary": summary,
        "error": error_summary,
        "blocking_reasons": blocking,
        "clock": clock_block,
        "log": log_info,
        "reasons": clean_reasons,
        "permissions_stale": (health_status in _CONSERVATIVE_HEALTH
                              or bool(clock_anomaly)),
    }
    if safe_legacy:
        result["log"]["legacy_log_path"] = safe_legacy
    return result


def _parse_required_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("int")
    return value
