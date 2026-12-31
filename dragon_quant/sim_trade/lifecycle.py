"""账户作用域模拟交易生命周期控制（启动/状态/协作停止）。

设计要点（无新依赖、无新表）：

* 每次运行生成随机 ``run_id``，状态文件与停止请求原子写入并按账户隔离；
  文件名用 ``sha256(account_id)``，避免不同账户碰撞。
* 实际交易仍由既有 ``sim-trade run`` 与账户交易锁执行；本模块只做
  「预留 -> 子进程握手 -> 就绪 -> 协作停止 -> 终态确认」状态机。
* 子进程身份由 run_id + 一次性 nonce 哈希 + 真实进程存活 + 账户锁共同
  证明；停止只写带 run_id 的协作标记，从不按 PID 发信号。
* 状态/停止文件权限 POSIX 0600，目录 0700；凭证永不写入状态、日志或 argv。
* 只读 ``status`` 不创建目录、不读凭证、不构造 provider/broker。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.sim_trade import observability
from dragon_quant.sim_trade.strategy_identity import (
    strategy_identity, strategy_source_identity, verify_user_source_snapshot,
)
from dragon_quant.sim_trade.trust import (
    normalize_authorization_identity, simulation_authorization_identity,
)

SHANGHAI = timezone(timedelta(hours=8))
SCHEMA = 1
FINAL_STATES = frozenset({"stopped", "completed", "failed"})
ACTIVE_STATES = frozenset({"starting", "running", "stopping"})
STARTUP_TIMEOUT = 75.0
STOP_TIMEOUT = 10.0

try:  # POSIX
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None
try:  # Windows
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None


class LifecycleError(ValueError):
    """生命周期控制错误（安全文案，不含凭证）。"""


class LifecycleBusy(LifecycleError):
    """生命周期控制锁被占用。"""


class LifecycleStartupError(LifecycleError):
    """受管工作进程握手/启动前置失败。"""


# ── 路径与账户键 ────────────────────────────────────────────────────────

def _safe_account(account_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(account_id or "unknown"))[:80]


def account_key(account_id: str) -> str:
    """无碰撞账户键（生命周期文件使用）。"""
    return hashlib.sha256(str(account_id or "").encode("utf-8")).hexdigest()[:24]


def lifecycle_dir() -> Path:
    return Path(storage_paths.DATA_DIR) / "sim_trade" / "lifecycle"


def log_dir() -> Path:
    return lifecycle_dir() / "logs"


def record_path(account_id: str) -> Path:
    return lifecycle_dir() / f"{account_key(account_id)}.json"


def stop_path(account_id: str) -> Path:
    return lifecycle_dir() / f"{account_key(account_id)}.stop.json"


def lock_path(account_id: str) -> Path:
    return lifecycle_dir() / f"{account_key(account_id)}.lock"


def log_path(account_id: str, run_id: str) -> Path:
    safe_run = re.sub(r"[^A-Za-z0-9_.-]", "_", str(run_id or "run"))[:64]
    return log_dir() / f"{account_key(account_id)}-{safe_run}.log"


def event_log_path(account_id: str, trade_date: str, run_id: str) -> Path:
    """结构化事件 JSONL 路径（与旧 .log 旁路并存，同目录按 key/日期/run 隔离）。"""
    return observability.event_log_path(account_id, trade_date, run_id)


def _initial_progress(account_id: str, run_id: str, trade_date: str,
                      started_iso: str, stage: str = "starting") -> dict:
    return {
        "schema": 1, "run_id": run_id, "trade_date": trade_date,
        "started_at": started_iso, "loop_started_at": None,
        "tick_seq": 0, "cycle_started_at": None,
        "cycle_started_mono_ms": None, "stage": stage,
        "stage_started_at": started_iso, "last_loop_at": None,
        "waiting": None, "last_cycle_duration_ms": None,
        "last_schedule_delay_ms": None, "last_success_at": None,
        "last_error_at": None, "consecutive_failures": 0,
        "error_total": 0, "recovery_count": 0,
        "last_recovered_at": None, "last_error": None,
        "by_error_code": {}, "clock_ok": True, "clock_skew_ms": 0,
        "orders_submitted": 0, "fills_applied": 0, "filled_qty": 0,
    }


def _record_failure_progress(record: dict, *, error_code: str,
                             message: str = "", phase: str = "startup") -> None:
    """把启动/终态失败计入 progress.error（安全码+短消息，无异常穿透）。"""
    try:
        progress = record.get("progress")
        if not isinstance(progress, dict):
            progress = _initial_progress(
                str(record.get("account_id") or ""),
                str(record.get("run_id") or ""),
                str(record.get("trade_date") or ""),
                str(record.get("started_at") or _now_iso()))
            record["progress"] = progress
        code = re.sub(r"[^A-Za-z0-9_.:+-]", "_", str(error_code or "failed"))[:60] or "failed"
        safe_message = code
        at = _now_iso()
        progress["error_total"] = int(progress.get("error_total") or 0) + 1
        progress["consecutive_failures"] = int(
            progress.get("consecutive_failures") or 0) + 1
        progress["last_error_at"] = at
        progress["last_error"] = {
            "code": code, "phase": phase, "at": at,
            "message": safe_message,
        }
        by_code = progress.get("by_error_code")
        if not isinstance(by_code, dict):
            by_code = {}
        by_code[code] = int(by_code.get(code) or 0) + 1
        if len(by_code) > 10:
            by_code = dict(list(by_code.items())[:10])
        progress["by_error_code"] = by_code
    except Exception:  # noqa: BLE001
        pass


def _emit_start_failed_event(account_id: str, run_id: str, trade_date: str,
                             *, error_code: str, message: str,
                             token: str = "") -> None:
    """仅在子进程确认未启动/已退出时写 run.start_failed 最小事件（不抛）。"""
    try:
        obs = observability.open_observer(
            account_id=account_id, run_id=run_id, trade_date=trade_date,
            source="start", secret_values=[token] if token else (),
            lease_probe=lambda rid: lease_busy(account_id, rid),
            current_run_id=run_id)
        obs.emit("run.start_failed", kind="control", level="error",
                 data={"stage": "start", "error_code": error_code,
                       "message": str(error_code or "start_failed"),
                       "owner_kind": "managed",
                       "persisted": True, "status_source": "local_db"})
        obs.flush(0.2)
        obs.close(0.3)
    except Exception:  # noqa: BLE001
        pass


def lease_path(account_id: str, run_id: str) -> Path:
    """每次运行独立的 live lease 锁文件（worker/前台持有至清理完成）。"""
    safe_run = re.sub(r"[^A-Za-z0-9_.-]", "_", str(run_id or "run"))[:64]
    return lifecycle_dir() / f"{account_key(account_id)}.lease-{safe_run}.lock"


def run_lock_path(account_id: str) -> Path:
    """与 ``sim_trade.main._lock_for`` 完全一致的既有账户交易锁路径。"""
    return (Path(storage_paths.DATA_DIR) / "locks"
            / f"sim_trade_{_safe_account(account_id)}.lock")


# ── 通用工具 ────────────────────────────────────────────────────────────

def _now_iso() -> str:
    now = runtime_clock.now(SHANGHAI)
    return now.astimezone(SHANGHAI).strftime("%Y-%m-%dT%H:%M:%S")


def _hash_nonce(nonce: str) -> str:
    return hashlib.sha256(str(nonce).encode("utf-8")).hexdigest()


def _parse_iso(text: Any) -> Optional[datetime]:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=SHANGHAI)
    return value


def _deadline_at(start: datetime, timeout_seconds: float) -> str:
    return (start + timedelta(seconds=float(timeout_seconds))).isoformat(
        timespec="microseconds")


def _deadline_expired(record: dict) -> bool:
    deadline = _parse_iso(record.get("startup_deadline_at"))
    if deadline is None:
        return True
    return runtime_clock.now(SHANGHAI) >= deadline


class RunLease:
    """运行专属 live lease 锁；进程活且持有它即为真实所有权证据。"""

    def __init__(self, account_id: str, run_id: str):
        self.account_id = str(account_id)
        self.run_id = str(run_id)
        self.path = lease_path(account_id, run_id)
        self._handle = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self) -> "RunLease":
        if self._handle is not None:
            return self
        _ensure_private_dir(self.path.parent)
        handle = open(self.path, "a+b")
        try:
            if os.name == "posix":
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            if _fcntl is not None:
                try:
                    _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                except (OSError, BlockingIOError) as exc:
                    raise LifecycleBusy("运行租约已被其他进程持有") from exc
            elif _msvcrt is not None:  # pragma: no cover - Windows
                try:
                    _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise LifecycleBusy("运行租约已被其他进程持有") from exc
            else:  # pragma: no cover
                raise LifecycleBusy("当前平台不支持运行租约锁")
            self._handle = handle
            return self
        except BaseException:
            try:
                handle.close()
            except OSError:
                pass
            raise

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if _fcntl is not None:
                try:
                    _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
                except OSError:
                    pass
            elif _msvcrt is not None:  # pragma: no cover - Windows
                try:
                    _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            try:
                handle.close()
            except OSError:
                pass


def lease_busy(account_id: str, run_id: str) -> Optional[bool]:
    if not run_id:
        return True
    return _probe_lock_busy(lease_path(account_id, run_id))


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def _atomic_write_json(path: Path, payload: dict) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=".lifecycle.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
            handle.write("\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        if os.name == "posix":
            os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> tuple[Optional[dict], Optional[str]]:
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"状态文件损坏：{type(exc).__name__}"
    if not isinstance(data, dict):
        return None, "状态文件损坏：顶层不是 JSON 对象"
    return data, None


@contextlib.contextmanager
def _control_lock(account_id: str, *, timeout: float | None = None):
    path = lock_path(account_id)
    _ensure_private_dir(path.parent)
    handle = open(path, "a+b")
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    deadline = None if timeout is None else time.monotonic() + float(timeout)
    try:
        while True:
            try:
                if _fcntl is not None:
                    _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                elif _msvcrt is not None:  # pragma: no cover - Windows
                    _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover
                    raise LifecycleError("当前平台不支持进程锁")
                break
            except (OSError, BlockingIOError):
                if deadline is not None and time.monotonic() >= deadline:
                    raise LifecycleBusy("生命周期控制锁被占用，请稍后重试")
                time.sleep(0.02)
        try:
            yield
        finally:
            try:
                if _fcntl is not None:
                    _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
                elif _msvcrt is not None:  # pragma: no cover - Windows
                    try:
                        _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            finally:
                handle.close()
    except BaseException:
        try:
            handle.close()
        except OSError:
            pass
        raise


def _pid_alive(pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    if os.name == "posix":
        try:
            os.kill(value, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    # Windows: 只查询句柄/退出码，绝不发送信号。
    try:  # pragma: no cover - Windows
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, value)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(
                    handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:  # pragma: no cover
        return False


def _probe_lock_busy(path: Path) -> Optional[bool]:
    """只读探测 lock 文件是否被其他进程持有；不存在返回 False，不创建文件。"""
    path = Path(path)
    if not path.exists():
        return False
    handle = None
    try:
        if _fcntl is not None:
            try:
                handle = open(path, "rb")
            except OSError:
                handle = open(path, "r+b")
            try:
                _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except (OSError, BlockingIOError):
                return True
            else:
                try:
                    _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
                except OSError:
                    pass
                return False
        elif _msvcrt is not None:  # pragma: no cover - Windows
            handle = open(path, "r+b")
            try:
                _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            else:
                try:
                    _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
                return False
        else:  # pragma: no cover
            return None
    except OSError:
        return None
    finally:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


def redact_text(text: Any, secrets_values: list[str] | tuple[str, ...] = ()) -> str:
    """按值脱敏（凭证不写出）；额外兜底常见 token JSON/查询串形态。"""
    value = str(text if text is not None else "")
    for secret in secrets_values:
        if secret:
            value = value.replace(str(secret), "***REDACTED***")
    value = re.sub(r'(?i)("token"\s*:\s*")([^"]+)(")',
                   r'\1***REDACTED***\3', value)
    value = re.sub(r'(?i)(token=)([^\s&",}]+)', r'\1***REDACTED***', value)
    return value


def _sanitize_error(value: Any) -> str:
    if not value:
        return ""
    text = redact_text(value)
    return text[:500]


# ── 记录读取与状态判定 ──────────────────────────────────────────────────

def _load_stop_marker(account_id: str) -> tuple[Optional[dict], Optional[str]]:
    return _read_json(stop_path(account_id))


def stop_marker_matches(account_id: str, run_id: str) -> bool:
    marker, error = _load_stop_marker(account_id)
    if error or not marker:
        return False
    return str(marker.get("run_id") or "") == str(run_id or "")


def _valid_record(record: dict, account_id: str) -> tuple[bool, str]:
    if record.get("schema") != SCHEMA:
        return False, "状态文件损坏：schema 不匹配"
    if str(record.get("account_id") or "") != str(account_id):
        return False, "状态文件损坏：账户不匹配"
    if not str(record.get("run_id") or ""):
        return False, "状态文件损坏：缺少 run_id"
    if str(record.get("state") or "") not in FINAL_STATES | ACTIVE_STATES:
        return False, "状态文件损坏：状态未知"
    return True, ""


def _valid_stop_marker(marker: dict, account_id: str) -> bool:
    if marker.get("schema") != SCHEMA:
        return False
    if str(marker.get("account_id") or "") != str(account_id):
        return False
    return bool(str(marker.get("run_id") or ""))


def _evaluate(account_id: str, record: dict) -> dict:
    """评估记录的实际状态（只读）：返回 effective_state/active/ready/..."""
    state = str(record.get("state") or "")
    run_id = str(record.get("run_id") or "")
    pid = record.get("pid")
    owner_pid = record.get("owner_pid")
    pid_alive = _pid_alive(pid) if pid is not None else False
    owner_alive = _pid_alive(owner_pid) if owner_pid is not None else False
    lock_busy = _probe_lock_busy(run_lock_path(account_id))
    lease = _probe_lock_busy(lease_path(account_id, run_id)) if run_id else True
    deadline_expired = _deadline_expired(record) if state == "starting" else False
    marker, marker_error = _load_stop_marker(account_id)
    marker_valid = bool(marker and not marker_error
                        and _valid_stop_marker(marker, account_id))
    marker_match = bool(marker_valid
                        and str(marker.get("run_id") or "") == run_id)
    stop_requested = bool(record.get("stop_requested") or marker_match)

    effective = state
    active = False
    ready = False
    stale_reason = ""

    if state in FINAL_STATES:
        effective = state
        ready = False
    elif state == "running":
        if pid_alive and lock_busy is True and lease is True:
            active = True
            if stop_requested:
                effective = "stopping"
                ready = False
            else:
                effective = "running"
                ready = bool(record.get("ready")) and not stop_requested
        else:
            effective = "stale"
            ready = False
            if not pid_alive:
                stale_reason = "运行进程已退出"
            elif lease is not True:
                stale_reason = "运行租约未持有（陈旧/被替换记录）"
            else:
                stale_reason = "账户交易锁未持有（陈旧/被替换记录）"
    elif state == "starting":
        if deadline_expired:
            effective = "stale"
            ready = False
            stale_reason = "启动预留已过期（无法证明启动实例仍活着）"
            if stop_requested and (lease is True or pid_alive):
                effective = "stopping"
                active = True
                stale_reason = "启动预留已过期且仍持有所有权证据，等待清理"
        elif stop_requested:
            if lease is True or pid_alive or (pid is None and owner_alive):
                effective = "stopping"
                active = True
            else:
                effective = "stale"
                stale_reason = "启动中收到停止请求但进程已退出"
        else:
            if lease is True:
                effective = "starting"
                active = True
            elif pid_alive or (pid is None and owner_alive):
                effective = "starting"
                active = True
            else:
                effective = "stale"
                stale_reason = ("启动进程已退出" if pid is not None
                                else "启动预留已失效（启动器未运行且未产生子进程）")
    elif state == "stopping":
        if lease is True or pid_alive or lock_busy is True:
            effective = "stopping"
            active = True
        else:
            effective = "stale"
            stale_reason = "停止中的进程已退出但状态未收尾"

    return {
        "effective_state": effective,
        "active": active,
        "ready": bool(ready),
        "stop_requested": stop_requested,
        "record_state": state,
        "pid_alive": pid_alive,
        "owner_alive": owner_alive,
        "lock_busy": lock_busy,
        "lease_busy": lease,
        "deadline_expired": deadline_expired,
        "stale_reason": stale_reason,
        "marker_match": marker_match,
        "marker_valid": marker_valid,
        "marker_error": marker_error,
    }


def _safe_log_tail(account_id: str, record: dict, *, limit_lines: int = 8,
                   limit_bytes: int = 4096) -> list[str]:
    run_id = str(record.get("run_id") or "")
    expected = log_path(account_id, run_id)
    recorded = record.get("log_path")
    if not run_id or (recorded and Path(str(recorded)) != expected):
        return []
    if not expected.exists():
        return []
    try:
        size = expected.stat().st_size
        with open(expected, "rb") as handle:
            if size > limit_bytes:
                handle.seek(size - limit_bytes)
            data = handle.read(limit_bytes)
    except OSError:
        return []
    text = data.decode("utf-8", errors="replace")
    lines = []
    for raw_line in text.splitlines()[-limit_lines:]:
        line = "".join(ch for ch in raw_line if ch >= " " or ch == "\t")
        line = redact_text(line.strip())[:240]
        if line:
            lines.append(line)
    return lines


def _public_business(value: Any, *, default_status: str = "unknown") -> dict:
    raw = value if isinstance(value, dict) else {}
    warnings = raw.get("warnings") if isinstance(raw.get("warnings"), dict) else {}
    def _list(key):
        items = warnings.get(key)
        return list(items) if isinstance(items, list) else []
    return {
        "status": str(raw.get("status") or default_status),
        "tradable": bool(raw.get("tradable")),
        "buy_allowed": bool(raw.get("buy_allowed")),
        "sell_allowed": bool(raw.get("sell_allowed")),
        "market_calendar": raw.get("market_calendar") if isinstance(
            raw.get("market_calendar"), dict) else {},
        "market": raw.get("market") if isinstance(
            raw.get("market"), dict) else {},
        "prep": raw.get("prep") if isinstance(raw.get("prep"), dict) else {},
        "reconciliation": (raw.get("reconciliation")
                           if isinstance(raw.get("reconciliation"), dict) else {}),
        "warnings": {
            "overnight_positions": _list("overnight_positions"),
            "inflight_orders": _list("inflight_orders"),
            "missing_prerequisites": _list("missing_prerequisites"),
            "anomalies": _list("anomalies"),
        },
        "positions": list(raw.get("positions")) if isinstance(
            raw.get("positions"), list) else [],
        "inflight": list(raw.get("inflight")) if isinstance(
            raw.get("inflight"), list) else [],
    }


def _record_identity(record: Optional[dict]) -> dict:
    rec = record if isinstance(record, dict) else {}
    frozen = rec.get("frozen") if isinstance(rec.get("frozen"), dict) else {}
    frozen_cfg = frozen.get("config") if isinstance(
        frozen.get("config"), dict) else {}
    local_id = str(rec.get("local_strategy_id") or "")
    params_hash = str(rec.get("strategy_params_hash") or "")
    if not local_id or not params_hash:
        ident = strategy_identity(frozen.get("selection"),
                                  frozen.get("strategy_params"))
        local_id = local_id or str(ident.get("local_strategy_id") or "")
        params_hash = params_hash or str(ident.get("strategy_params_hash") or "")
    return {
        "local_strategy_id": local_id,
        "strategy_params_hash": params_hash,
        "jimeng_strategy_id": str(rec.get("jimeng_strategy_id")
                                  or frozen_cfg.get("strategy_id") or ""),
    }


def _shadow_public(account_id: str, record: Optional[dict]) -> Optional[dict]:
    """只读汇总影子观察状态（仅 enabled 时出现；不创建任何路径）。"""
    frozen = (record.get("frozen") if isinstance(record, dict) else None)
    frozen = frozen if isinstance(frozen, dict) else {}
    if not bool(frozen.get("astra_shadow")):
        return None
    health: dict = {}
    try:
        from dragon_quant.sim_trade.astra_shadow.store import health_path
        path = health_path(account_key(account_id))
        if path.is_file() and not path.is_symlink():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                health = payload
    except Exception:  # noqa: BLE001
        health = {}
    state = str(health.get("state") or health.get("status") or "")
    if not state:
        rec_state = str((record or {}).get("state") or "")
        state = "starting" if rec_state in ("starting", "running") else "unavailable"
    closed = bool(health.get("closed", state == "closed"))
    close_ack = health.get("close_ack")
    final_incomplete = health.get("final_incomplete")
    shutdown_state = health.get("shutdown_state")
    if not shutdown_state:
        if closed:
            shutdown_state = (
                "clean" if state == "closed" and close_ack
                and not final_incomplete else "interrupted")
        elif state == "ready":
            shutdown_state = "running"
        elif state in ("starting", "degraded", "unavailable"):
            shutdown_state = "a_only"
        else:
            shutdown_state = "unknown"
    a_only = health.get("a_only_running")
    if not isinstance(a_only, bool):
        a_only = state in ("starting", "degraded", "unavailable")
    return {
        "enabled": True,
        "state": state,
        "closed": closed,
        "shutdown_state": str(shutdown_state),
        "a_only_running": bool(a_only),
        "close_ack": bool(close_ack) if close_ack is not None else False,
        "final_incomplete": (bool(final_incomplete)
                             if final_incomplete is not None else False),
        "degraded_reasons": list(health.get("degraded_reasons") or []),
        "last_error_code": str(health.get("last_error_code") or ""),
    }


def _public_payload(account_id: str, record: Optional[dict],
                    *, configured: bool = True, corrupt: Optional[str] = None,
                    action: str = "status") -> dict:
    ident = _record_identity(record)
    base = {
        "ok": True,
        "action": action,
        "configured": bool(configured),
        "account_id": account_id,
        "state": "unconfigured",
        "exists": False,
        "run_id": None,
        "trade_date": None,
        "pid": None,
        "ready": False,
        "process_ready": False,
        "business_status": "unconfigured",
        "tradable": False,
        "buy_allowed": False,
        "sell_allowed": False,
        "local_strategy_id": ident["local_strategy_id"],
        "strategy_params_hash": ident["strategy_params_hash"],
        "jimeng_strategy_id": ident["jimeng_strategy_id"],
        "runtime_snapshot_id": "",
        "source_snapshot_id": "",
        "source_verifiable": False,
        "business": _public_business(None, default_status="unconfigured"),
        "market": {},
        "warnings": {},
        "stop_requested": False,
        "pending_stop": False,
        "log_path": None,
        "last_update": None,
        "error": None,
        "log_tail": [],
        "stale": False,
        "corrupt": False,
        "account_lock_busy": False,
        "lease_busy": False,
        "startup_expired": False,
        "managed": True,
        "continuous": False,
        "continuous_state": {},
    }
    base["market"] = dict(base["business"].get("market") or {})
    base["warnings"] = dict(base["business"].get("warnings") or {})
    base["health"] = observability.build_health(
        None, account_id=account_id or "",
        effective={"effective_state": "unconfigured"})
    if not account_id:
        base["message"] = "未配置模拟账户"
        base["business_status"] = "unconfigured"
        base["business"]["status"] = "unconfigured"
        base["health"] = observability.build_health(
            None, account_id="", effective={"effective_state": "unconfigured"})
        return base
    if record is None and not corrupt:
        lock_busy = _probe_lock_busy(run_lock_path(account_id))
        base["state"] = "stopped"
        base["business_status"] = "stopped"
        base["business"]["status"] = "stopped"
        base["account_lock_busy"] = lock_busy
        if lock_busy is True:
            base["state"] = "unmanaged"
            base["business_status"] = "unmanaged"
            base["business"]["status"] = "unmanaged"
            base["managed"] = False
            base["message"] = "账户交易锁被未登记进程占用（非本生命周期启动）"
        elif lock_busy is None:
            base["ok"] = False
            base["state"] = "unverified"
            base["business_status"] = "unverified"
            base["business"]["status"] = "unverified"
            base["managed"] = False
            base["error"] = "无运行记录，且无法确认账户交易锁状态"
        else:
            base["message"] = "无运行记录"
        base["health"] = observability.build_health(
            None, account_id=account_id,
            effective={"effective_state": base["state"],
                        "stop_requested": False})
        return base
    if corrupt:
        base["state"] = "stale"
        base["business_status"] = "stale"
        base["business"]["status"] = "stale"
        base["exists"] = True
        base["corrupt"] = True
        base["stale"] = True
        base["error"] = _sanitize_error(corrupt)
        lock_busy = _probe_lock_busy(run_lock_path(account_id))
        base["account_lock_busy"] = bool(lock_busy)
        if lock_busy is True:
            base["state"] = "unmanaged"
            base["managed"] = False
        base["message"] = "状态文件损坏，只读展示；未清理或发信号"
        base["health"] = observability.build_health(
            None, account_id=account_id,
            effective={"effective_state": base["state"], "corrupt": True})
        return base
    assert record is not None
    info = _evaluate(account_id, record)
    base.update({
        "exists": True,
        "run_id": record.get("run_id"),
        "trade_date": record.get("trade_date"),
        "pid": record.get("pid"),
        "runtime_snapshot_id": str((record.get("runtime_strategy_ref")
                                    if isinstance(record.get("runtime_strategy_ref"),
                                                  dict) else {}).get("snapshot_id") or ""),
        "source_snapshot_id": str((record.get("source_identity")
                                   if isinstance(record.get("source_identity"),
                                                 dict) else {}).get("source_snapshot_id") or ""),
        "source_verifiable": bool((record.get("source_identity")
                                   if isinstance(record.get("source_identity"),
                                                 dict) else {}).get("verifiable")),
        "ready": bool(info["ready"]),
        "process_ready": bool(info["ready"]),
        "stop_requested": bool(info["stop_requested"]),
        "log_path": record.get("log_path"),
        "last_update": record.get("updated_at") or record.get("started_at"),
        "last_event": record.get("stage") or "",
        "owner": record.get("owner_kind") or "managed",
        "continuous": bool((record.get("frozen") or {}).get("continuous")
                           if isinstance(record.get("frozen"), dict) else False),
        "continuous_state": (
            (record.get("progress") or {}).get("continuous")
            if isinstance(record.get("progress"), dict) and
            isinstance((record.get("progress") or {}).get("continuous"), dict)
            else {}),
        "account_lock_busy": bool(info["lock_busy"]),
        "lease_busy": bool(info["lease_busy"]),
        "startup_expired": bool(info.get("deadline_expired")),
        "cycles": record.get("cycles"),
    })
    state = info["effective_state"]
    default_business_status = (
        state if state in FINAL_STATES else
        "initializing" if state == "running" else
        state if state in ("starting", "stopping", "stale") else "unknown")
    business = _public_business(
        record.get("business"), default_status=default_business_status)
    if state != "running" or not info["ready"]:
        business = {**business, "tradable": False,
                    "buy_allowed": False, "sell_allowed": False}
    base["business"] = business
    base["business_status"] = business["status"]
    base["tradable"] = bool(business["tradable"])
    base["buy_allowed"] = bool(business["buy_allowed"])
    base["sell_allowed"] = bool(business["sell_allowed"])
    base["market"] = dict(business.get("market") or {})
    base["warnings"] = dict(business.get("warnings") or {})
    base["pending_stop"] = bool(
        info["stop_requested"] and state not in FINAL_STATES)
    base["state"] = state
    base["stale"] = state == "stale"
    if state == "stale":
        base["error"] = _sanitize_error(
            record.get("error") or info["stale_reason"] or "运行记录陈旧")
        base["message"] = "运行记录陈旧：无真实存活/锁持有证据"
    elif state in FINAL_STATES:
        base["error"] = _sanitize_error(record.get("error")) or None
        base["message"] = {
            "stopped": "已停止",
            "completed": "已正常完成",
            "failed": "启动/运行失败",
        }.get(state, state)
    elif state == "stopping":
        base["error"] = _sanitize_error(record.get("error")) or None
        base["message"] = "正在协作停止，尚未确认退出"
    elif state == "starting":
        base["error"] = _sanitize_error(record.get("error")) or None
        base["message"] = "正在初始化（尚未确认就绪）"
    elif state == "running":
        base["error"] = _sanitize_error(record.get("error")) or None
        base["message"] = "运行中" if info["ready"] else "运行进程存活但尚未验证就绪"
    if state in ("starting", "running", "stopping", "stale", "stopped",
                 "completed", "failed"):
        base["log_tail"] = _safe_log_tail(account_id, record)
    health_effective = {
        **info,
        "effective_state": state,
        "active": bool(info.get("active")),
        "stop_requested": bool(info.get("stop_requested")),
        "business": business,
    }
    base["health"] = observability.build_health(
        record, account_id=account_id, effective=health_effective,
        legacy_log_path=str(record.get("log_path") or "") or None)
    shadow_public = _shadow_public(account_id, record)
    if shadow_public is not None:
        base["astra_shadow"] = shadow_public
    return base


def status_account(account_id: str | None, *,
                   configured: bool = True) -> dict:
    """纯只读状态查询；不 mkdir、不读凭证、不构造 provider/broker。"""
    if not account_id:
        return _public_payload("", None, configured=False)
    record, corrupt = _read_json(record_path(account_id))
    if record is not None:
        valid, reason = _valid_record(record, account_id)
        if not valid:
            corrupt = reason
            record = None
    return _public_payload(account_id, record, configured=configured,
                           corrupt=corrupt)


# ── 委托写状态（始终持有控制锁）────────────────────────────────────────

def request_stop(account_id: str, run_id: str) -> bool:
    """为指定运行写入停止标记（仅该 run_id 可接受；不删除其他运行标记）。"""
    with _control_lock(account_id, timeout=2.0):
        record, corrupt = _read_json(record_path(account_id))
        if corrupt or not record or str(record.get("run_id") or "") != str(run_id):
            return False
        valid, _ = _valid_record(record, account_id)
        if not valid:
            return False
        existing, marker_error = _load_stop_marker(account_id)
        if marker_error:
            return False
        if existing is not None:
            if not _valid_stop_marker(existing, account_id):
                return False
            if str(existing.get("run_id") or "") != str(run_id):
                return False
        marker = {
            "schema": SCHEMA,
            "account_id": account_id,
            "run_id": run_id,
            "requested_at": _now_iso(),
        }
        _atomic_write_json(stop_path(account_id), marker)
        if record.get("state") in ("starting", "running", "stopping") and not record.get(
                "stop_requested"):
            if record.get("state") in ("starting", "running"):
                record["state"] = "stopping"
            record["stop_requested"] = True
            record["stop_requested_at"] = marker["requested_at"]
            record["ready"] = False
            record["updated_at"] = marker["requested_at"]
            _atomic_write_json(record_path(account_id), record)
        return True


class ActiveRun:
    """单个运行实例的生命周期会话（子进程/前台 run 共用）。"""

    def __init__(self, account_id: str, run_id: str, nonce: str = "",
                 *, owner_kind: str = "managed", log_path_value: str = ""):
        self.account_id = str(account_id)
        self.run_id = str(run_id)
        self._nonce = str(nonce or "")
        self.owner_kind = owner_kind
        self.log_path = log_path_value
        self._lease: Optional[RunLease] = None
        self.control_lost_reason = ""

    # ── 租约 ──────────────────────────────────────────────────
    def acquire_lease(self) -> None:
        if self._lease is None:
            self._lease = RunLease(self.account_id, self.run_id)
        self._lease.acquire()

    def release_lease(self) -> None:
        if self._lease is not None:
            self._lease.release()

    @property
    def lease_held(self) -> bool:
        return bool(self._lease is not None and self._lease.held)

    # ── 身份/停止控制 ─────────────────────────────────────────
    def _matches(self, record: Optional[dict], corrupt: Optional[str]) -> bool:
        if corrupt or not isinstance(record, dict):
            return False
        valid, _reason = _valid_record(record, self.account_id)
        if not valid:
            return False
        if str(record.get("run_id") or "") != self.run_id:
            return False
        if self._nonce:
            expected = str(record.get("nonce_hash") or "")
            if not expected or not hmac.compare_digest(
                    expected, _hash_nonce(self._nonce)):
                return False
        if str(record.get("owner_kind") or "managed") != self.owner_kind:
            return False
        return True

    def _fail_closed(self, reason: str) -> bool:
        if not self.control_lost_reason:
            self.control_lost_reason = reason
        return True

    def _stop_control_state(self, record: dict) -> tuple[str, str]:
        marker, marker_error = _load_stop_marker(self.account_id)
        if marker_error:
            return "lost", f"停止标记损坏：{marker_error}"
        if marker is None:
            if record.get("stop_requested"):
                return "lost", "停止标记缺失但记录要求停止"
            return "none", ""
        if not _valid_stop_marker(marker, self.account_id):
            return "lost", "停止标记格式无效"
        marker_run = str(marker.get("run_id") or "")
        if marker_run != self.run_id:
            return "lost", "停止标记属于其他运行"
        return "stop", ""

    def _lease_control_ok(self) -> tuple[bool, str]:
        if self._lease is None:
            return True, ""
        if not self.lease_held:
            return False, "运行专属租约未持有"
        if _probe_lock_busy(self._lease.path) is not True:
            return False, "运行专属租约丢失"
        return True, ""

    def stop_requested(self) -> bool:
        """失败关闭：无法证明自身记录/停止控制/租约有效即视为需停止。"""
        try:
            lease_ok, lease_reason = self._lease_control_ok()
            if not lease_ok:
                return self._fail_closed(lease_reason)
            record, corrupt = _read_json(record_path(self.account_id))
            if corrupt:
                return self._fail_closed(f"生命周期记录损坏：{corrupt}")
            if not record:
                return self._fail_closed("生命周期记录丢失")
            if not self._matches(record, None):
                return self._fail_closed("生命周期记录身份不匹配或状态非法")
            state = str(record.get("state") or "")
            if state in FINAL_STATES:
                return self._fail_closed("生命周期记录已终态")
            if state == "starting" and _deadline_expired(record):
                return self._fail_closed("启动预留已过期")
            marker_state, reason = self._stop_control_state(record)
            if marker_state == "lost":
                return self._fail_closed(reason)
            if marker_state == "stop":
                return True
            return False
        except Exception as exc:  # noqa: BLE001
            return self._fail_closed(
                f"生命周期控制读取失败：{type(exc).__name__}")

    def verify_control(self) -> bool:
        """验证当前记录仍属于本运行且未被替代/取消/过期。"""
        try:
            lease_ok, lease_reason = self._lease_control_ok()
            if not lease_ok:
                self._fail_closed(lease_reason)
                return False
            record, corrupt = _read_json(record_path(self.account_id))
            if corrupt or not record or not self._matches(record, corrupt):
                self._fail_closed("运行记录身份不匹配或已失效")
                return False
            state = str(record.get("state") or "")
            if state in FINAL_STATES:
                self._fail_closed("运行记录已终态")
                return False
            if state == "starting" and _deadline_expired(record):
                self._fail_closed("启动预留已过期")
                return False
            marker_state, reason = self._stop_control_state(record)
            if marker_state == "lost":
                self._fail_closed(reason)
                return False
            if marker_state == "stop":
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            self._fail_closed(f"生命周期控制读取失败：{type(exc).__name__}")
            return False

    def mark_running(self, *, trade_date: str, ready: bool = True,
                     strategy_id: str = "",
                     runtime_strategy_ref: Optional[dict] = None) -> bool:
        try:
            with _control_lock(self.account_id, timeout=2.0):
                record, corrupt = _read_json(record_path(self.account_id))
                if not self._matches(record, corrupt):
                    self._fail_closed("运行记录身份不匹配或已失效")
                    return False
                assert record is not None
                state = str(record.get("state") or "")
                if state != "starting":
                    if state != "stopping":
                        self._fail_closed("运行记录状态不允许转入运行")
                    return False
                if _deadline_expired(record):
                    self._fail_closed("启动预留已过期")
                    return False
                if not self.lease_held:
                    self._fail_closed("缺少运行专属租约")
                    return False
                marker_state, reason = self._stop_control_state(record)
                if marker_state == "lost":
                    self._fail_closed(reason)
                    return False
                if marker_state == "stop":
                    return False
                source_info = record.get("source_identity") if isinstance(
                    record.get("source_identity"), dict) else {}
                runtime_ref = (dict(runtime_strategy_ref)
                               if isinstance(runtime_strategy_ref, dict) else {})
                runtime_snapshot = str(runtime_ref.get("snapshot_id") or "")
                if (source_info.get("source_kind") == "user"
                        and source_info.get("verifiable") is True):
                    expected_snapshot = str(
                        source_info.get("source_snapshot_id") or "")
                    if not runtime_snapshot or runtime_snapshot != expected_snapshot:
                        self._fail_closed(
                            "策略源码快照在启动过程中发生变化，拒绝启动")
                        return False
                record.update({
                    "state": "running",
                    "ready": bool(ready),
                    "trade_date": trade_date,
                    "pid": os.getpid(),
                    "stage": "running" if ready else "ready_unverified",
                    "updated_at": _now_iso(),
                })
                if runtime_ref:
                    record["runtime_strategy_ref"] = runtime_ref
                    record["strategy_snapshot_id"] = runtime_snapshot
                if strategy_id:
                    record["strategy_id"] = strategy_id
                _atomic_write_json(record_path(self.account_id), record)
                return True
        except LifecycleError as exc:
            return self._fail_closed(str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._fail_closed(
                f"生命周期写入失败：{type(exc).__name__}")

    def update(self, **fields: Any) -> bool:
        try:
            with _control_lock(self.account_id, timeout=1.0):
                record, corrupt = _read_json(record_path(self.account_id))
                if not self._matches(record, corrupt):
                    self._fail_closed("运行记录身份不匹配或已失效")
                    return False
                assert record is not None
                if record.get("state") in FINAL_STATES:
                    return False
                marker_state, reason = self._stop_control_state(record)
                if marker_state == "lost":
                    self._fail_closed(reason)
                    return False
                if marker_state == "stop":
                    return False
                allowed = {"stage", "cycles", "trade_date", "ready",
                           "business", "business_status", "tradable",
                           "buy_allowed", "sell_allowed", "local_strategy_id",
                           "strategy_params_hash", "jimeng_strategy_id",
                           "runtime_strategy_ref", "strategy_snapshot_id",
                           "progress", "observability", "continuous"}
                changed = False
                for key, value in fields.items():
                    if key in allowed:
                        record[key] = value
                        changed = True
                if changed:
                    record["updated_at"] = _now_iso()
                    _atomic_write_json(record_path(self.account_id), record)
                return True
        except LifecycleError as exc:
            return self._fail_closed(str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._fail_closed(
                f"生命周期写入失败：{type(exc).__name__}")

    def publish_progress(self, progress: dict,
                         observability_stats: Optional[dict] = None) -> bool:
        """有界只读式发布进展：失败不改控制状态（额外观测不得触发控制失效）。

        不在状态写入中调用业务时钟/等待；调用方负责传入当前 progress 快照。
        控制锁短暂超时即放弃，不阻塞交易临界路径。
        """
        try:
            with _control_lock(self.account_id, timeout=0.05):
                record, corrupt = _read_json(record_path(self.account_id))
                if corrupt or not self._matches(record, None):
                    return False
                assert record is not None
                if str(record.get("state") or "") in FINAL_STATES:
                    return False
                record["progress"] = progress
                if isinstance(observability_stats, dict):
                    record["observability"] = observability_stats
                record["updated_at"] = _now_iso()
                _atomic_write_json(record_path(self.account_id), record)
                return True
        except Exception:  # noqa: BLE001
            return False

    def note_failure(self, error_code: str, message: str = "",
                     phase: str = "startup") -> None:
        """启动/退出失败计入 progress.error；尽力而为且不改控制/终态语义。"""
        try:
            with _control_lock(self.account_id, timeout=0.5):
                record, corrupt = _read_json(record_path(self.account_id))
                if corrupt or not self._matches(record, None):
                    return
                assert record is not None
                _record_failure_progress(record, error_code=error_code,
                                         message=message, phase=phase)
                record["updated_at"] = _now_iso()
                _atomic_write_json(record_path(self.account_id), record)
        except Exception:  # noqa: BLE001
            pass

    def finish(self, state: str = "completed", error: str = "") -> bool:
        if state not in FINAL_STATES:
            state = "failed"
        safe_error = _sanitize_error(error)
        try:
            with _control_lock(self.account_id, timeout=2.0):
                record, corrupt = _read_json(record_path(self.account_id))
                if not self._matches(record, corrupt):
                    self._fail_closed("运行记录身份不匹配，拒绝覆盖其他记录")
                    return False
                assert record is not None
                existing_state = str(record.get("state") or "")
                marker_state, reason = self._stop_control_state(record)
                if marker_state == "lost":
                    self._fail_closed(reason)
                    if state != "failed":
                        state = "failed"
                        safe_error = safe_error or reason
                elif (state == "completed"
                      and (marker_state == "stop"
                           or record.get("stop_requested"))):
                    state = "stopped"
                if self.control_lost_reason and state == "completed":
                    state = "failed"
                    safe_error = safe_error or self.control_lost_reason
                if existing_state in FINAL_STATES:
                    if existing_state != state:
                        return False
                    if safe_error and not record.get("error"):
                        record["error"] = safe_error
                        record["updated_at"] = _now_iso()
                        _atomic_write_json(record_path(self.account_id), record)
                    return True
                record.update({
                    "state": state,
                    "ready": False,
                    "stage": state,
                    "stop_requested": bool(
                        record.get("stop_requested")
                        or marker_state == "stop"),
                    "updated_at": _now_iso(),
                    "error": safe_error or record.get("error") or "",
                })
                business = record.get("business")
                if isinstance(business, dict):
                    final_business = dict(business)
                    final_business["status"] = state
                    final_business["tradable"] = False
                    final_business["buy_allowed"] = False
                    final_business["sell_allowed"] = False
                    record["business"] = final_business
                record["business_status"] = state
                record["tradable"] = False
                record["buy_allowed"] = False
                record["sell_allowed"] = False
                record["stopped_at"] = _now_iso()
                _atomic_write_json(record_path(self.account_id), record)
                return True
        except LifecycleError as exc:
            self._fail_closed(str(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            self._fail_closed(f"生命周期写入失败：{type(exc).__name__}")
            return False


# ── 子进程握手 ──────────────────────────────────────────────────────────

def _validate_worker_record(record: Optional[dict], corrupt: Optional[str],
                            account_id: str, run_id: str,
                            nonce: str) -> dict:
    if corrupt or not record:
        raise LifecycleStartupError(corrupt or "运行记录不存在")
    valid, reason = _valid_record(record, account_id)
    if not valid:
        raise LifecycleStartupError(reason)
    if str(record.get("run_id") or "") != str(run_id):
        raise LifecycleStartupError("运行标识不匹配")
    expected = str(record.get("nonce_hash") or "")
    given = _hash_nonce(nonce)
    if not expected or not hmac.compare_digest(expected, given):
        raise LifecycleStartupError("运行握手校验失败")
    if record.get("owner_kind") != "managed":
        raise LifecycleStartupError("非受管子进程运行记录")
    state = str(record.get("state") or "")
    if state in FINAL_STATES or state == "running":
        raise LifecycleStartupError("运行记录已就绪或已终态，拒绝重复接管")
    if state not in ("starting", "stopping"):
        raise LifecycleStartupError("运行记录状态不允许子进程接管")
    if state == "starting" and _deadline_expired(record):
        raise LifecycleStartupError("启动预留已过期，拒绝接管")
    marker, marker_error = _load_stop_marker(account_id)
    if marker_error:
        raise LifecycleStartupError(f"停止标记损坏：{marker_error}")
    if marker is not None:
        if not _valid_stop_marker(marker, account_id):
            raise LifecycleStartupError("停止标记格式无效")
        if str(marker.get("run_id") or "") != str(run_id):
            raise LifecycleStartupError("停止标记属于其他运行")
    elif record.get("stop_requested"):
        raise LifecycleStartupError("停止标记缺失但记录要求停止")
    return record


def peek_worker_start(account_id: str, run_id: str, nonce: str) -> dict:
    """只读握手预检（不写状态/不创建租约）；非法/过期拒绝。"""
    if not account_id or not run_id or not nonce:
        raise LifecycleStartupError("缺少受管运行握手信息")
    record, corrupt = _read_json(record_path(account_id))
    return _validate_worker_record(record, corrupt, account_id, run_id, nonce)


def accept_worker_start(account_id: str, run_id: str, nonce: str) -> dict:
    """由受管 worker 调用：再次验证当前记录/nonce/deadline 后登记自身 PID。"""
    if not account_id or not run_id or not nonce:
        raise LifecycleStartupError("缺少受管运行握手信息")
    with _control_lock(account_id, timeout=2.0):
        record, corrupt = _read_json(record_path(account_id))
        record = _validate_worker_record(record, corrupt, account_id, run_id, nonce)
        record.update({
            "pid": os.getpid(),
            "stage": "worker_accepted",
            "updated_at": _now_iso(),
        })
        _atomic_write_json(record_path(account_id), record)
        return record


# ── 启动器 Adapter 与 start ──────────────────────────────────────────────

def default_launcher(*, account_id: str, run_id: str, nonce: str,
                     log_path: str) -> Any:
    """默认启动器：同一 Python 解释器启动独立 worker（不留 argv token）。"""
    _ensure_private_dir(Path(log_path).parent)
    fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
    except OSError:
        pass
    env = dict(os.environ)
    env.update({
        "DQ_SIM_TRADE_RUN_ID": run_id,
        "DQ_SIM_TRADE_NONCE": nonce,
        "DQ_SIM_TRADE_ACCOUNT_ID": account_id,
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
    })
    kwargs: dict[str, Any] = dict(
        stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT,
        close_fds=True, env=env, cwd=os.getcwd(),
    )
    if os.name == "posix":
        kwargs["start_new_session"] = True
    elif os.name == "nt":  # pragma: no cover - Windows
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "dragon_quant.sim_trade.worker"], **kwargs)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return proc


def _start_payload_from_record(record: Optional[dict], *,
                               account_id: str | None = None) -> dict:
    account = account_id or (record or {}).get("account_id") or None
    base = _public_payload(account or "", record, configured=bool(account),
                           action="start")
    base["ok"] = bool(base.get("state") == "running"
                      and base.get("ready") and not base.get("stop_requested"))
    return base


def _contains_text(value: Any, needle: str) -> bool:
    if not needle:
        return False
    if isinstance(value, str):
        return needle in value
    if isinstance(value, Mapping):
        return any(_contains_text(k, needle) or _contains_text(v, needle)
                   for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_text(item, needle) for item in value)
    return False


def _start_blocked_payload(account_id: str, *, state: str, error: str,
                           existing_run: bool = False,
                           lock_unverified: bool = False) -> dict:
    payload = _public_payload(account_id, None, configured=True, action="start")
    payload.update({
        "ok": False, "state": state, "ready": False,
        "existing_run": existing_run, "error": error,
    })
    if lock_unverified:
        payload["lock_unverified"] = True
    return payload


def start_run(cfg, *, poll_seconds: int = 60, workspace: str | None = None,
              strategy: str | None = None,
              strategy_params: Mapping[str, Any] | None = None,
              selection: Mapping[str, Any] | None = None,
              launcher: Optional[Callable[..., Any]] = None,
              startup_timeout: float = STARTUP_TIMEOUT,
              sleep: Optional[Callable[[float], None]] = None,
              clock_obj=None,
              astra_shadow: bool = False,
              continuous: bool = False) -> dict:
    """创建受管运行记录并启动独立子进程；仅就绪握手后返回 running。"""
    account_id = str(getattr(cfg, "account_id", "") or "").strip()
    if not account_id:
        raise LifecycleError("缺少模拟账户 account_id，无法启动")
    try:
        poll = int(poll_seconds)
    except (TypeError, ValueError) as exc:
        raise LifecycleError("poll-seconds 必须为整数") from exc
    if poll < 5:
        raise LifecycleError("--poll-seconds 不能小于 5")
    from dragon_quant.infra import clock as runtime_clock
    clock_source = clock_obj or runtime_clock
    now = clock_source.now(SHANGHAI)
    time_str = now.strftime("%H:%M:%S")
    continuous_requested = bool(continuous)
    if not continuous_requested and time_str >= "15:00:00":
        raise LifecycleError("当前已收盘（15:00 后不允许启动新模拟交易），请在下一交易日再试")
    shadow_requested = bool(astra_shadow)
    if shadow_requested:
        try:
            from dragon_quant.sim_trade.astra_shadow.identity import (
                validate_shadow_request,
            )
            shadow_info = validate_shadow_request(
                selection, strategy_ref=None, cfg=None,
                strategy_params=strategy_params)
        except Exception as exc:  # noqa: BLE001
            shadow_info = {"ok": False,
                           "code": "astra_shadow_target_mismatch",
                           "reason": f"{type(exc).__name__}: {exc}",
                           "target_identity_digest": ""}
        if not shadow_info.get("ok"):
            code = str(shadow_info.get("code") or "astra_shadow_target_mismatch")
            reason = str(shadow_info.get("reason") or "影子观察目标不是固定 A")
            payload = _start_blocked_payload(
                account_id, state="failed", error=f"{code}: {reason}")
            payload["error_code"] = code
            payload["error_kind"] = "config_error"
            payload["astra_shadow"] = {
                "enabled": True, "requested": True, "eligible": False,
                "state": "rejected", "closed": False,
                "shutdown_state": "a_only", "a_only_running": True,
                "degraded_reasons": [code], "last_error_code": code,
                "code": code, "reason": reason,
                "target_identity_digest": str(
                    shadow_info.get("target_identity_digest") or ""),
            }
            return payload
    current_authorization = simulation_authorization_identity(cfg)
    frozen = {
        "poll_seconds": poll,
        "workspace": workspace,
        "strategy": strategy,
        "strategy_params": dict(strategy_params) if strategy_params else None,
        "selection": dict(selection) if selection is not None else None,
        "config": {
            "account_id": account_id,
            "strategy_id": str(getattr(cfg, "strategy_id", "") or ""),
            "endpoint": str(getattr(cfg, "endpoint", "") or ""),
            "sidecar_cmd": str(getattr(cfg, "sidecar_cmd", "") or ""),
        },
        "simulation_authorization": current_authorization,
        "trade_date": now.strftime("%Y-%m-%d"),
        "astra_shadow": shadow_requested,
        "continuous": continuous_requested,
    }
    token = str(getattr(cfg, "token", "") or "")
    if token and _contains_text(frozen, token):
        raise LifecycleError(
            "配置参数/策略选择/sidecar 命令包含凭证内容，拒绝写入运行状态或启动")
    requested_identity = strategy_identity(selection, strategy_params)
    requested_source = requested_identity.get("source_identity")
    if not isinstance(requested_source, dict):
        requested_source = strategy_source_identity(selection)
    run_id = secrets.token_hex(16)
    nonce = secrets.token_hex(24)
    lpath = log_path(account_id, run_id)
    launch = launcher or default_launcher
    proc = None
    spawned_pid = None
    security_timeout = max(0.05, float(startup_timeout))
    start_deadline_at = _deadline_at(
        clock_source.now(SHANGHAI), security_timeout)
    with _control_lock(account_id, timeout=5.0):
        lock_busy = _probe_lock_busy(run_lock_path(account_id))
        record, corrupt = _read_json(record_path(account_id))
        if record is not None:
            valid, reason = _valid_record(record, account_id)
            if not valid:
                record = None
                corrupt = reason
        if record is not None:
            info = _evaluate(account_id, record)
            if info["active"]:
                payload = _start_payload_from_record(record)
                payload["existing_run"] = True
                payload["already_running"] = True
                effective = info["effective_state"]
                existing_identity = _record_identity(record)
                same_strategy = (
                    existing_identity["local_strategy_id"]
                    == requested_identity["local_strategy_id"]
                    and existing_identity["strategy_params_hash"]
                    == requested_identity["strategy_params_hash"])
                existing_frozen = (record.get("frozen")
                                   if isinstance(record.get("frozen"), dict) else {})
                existing_cfg = (existing_frozen.get("config")
                                if isinstance(existing_frozen.get("config"), dict)
                                else {})
                current_cfg = {
                    "account_id": account_id,
                    "strategy_id": str(getattr(cfg, "strategy_id", "") or ""),
                    "endpoint": str(getattr(cfg, "endpoint", "") or ""),
                    "sidecar_cmd": str(getattr(cfg, "sidecar_cmd", "") or ""),
                }
                config_keys = ("account_id", "strategy_id", "endpoint",
                               "sidecar_cmd")
                config_same = all(
                    str(existing_cfg.get(key) or "") == str(current_cfg[key])
                    for key in config_keys)
                existing_auth = normalize_authorization_identity(
                    existing_frozen.get("simulation_authorization"))
                auth_same = existing_auth == current_authorization
                existing_shadow = bool(existing_frozen.get("astra_shadow"))
                shadow_same = existing_shadow == shadow_requested
                existing_continuous = bool(existing_frozen.get("continuous"))
                continuous_same = existing_continuous == continuous_requested
                source_ok = True
                source_mismatch = False
                source_unverified = False
                source_reason = ""
                runtime_ref = (record.get("runtime_strategy_ref")
                               if isinstance(record.get("runtime_strategy_ref"),
                                             dict) else {})
                runtime_snapshot_id = str(runtime_ref.get("snapshot_id") or "")
                runtime_files = runtime_ref.get("files")
                runtime_files_hash = ""
                if isinstance(runtime_files, dict) and runtime_files:
                    try:
                        runtime_files_hash = hashlib.sha256(json.dumps(
                            runtime_files, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), allow_nan=False
                        ).encode("utf-8")).hexdigest()[:16]
                    except (TypeError, ValueError):
                        runtime_files_hash = ""
                if requested_source.get("source_kind") == "user":
                    current_files_hash = str(
                        requested_source.get("source_files_hash") or "")
                    if not requested_source.get("verifiable"):
                        source_ok = False
                        source_unverified = True
                        source_reason = str(requested_source.get("reason")
                                            or "source_identity_unavailable")
                    elif not runtime_snapshot_id:
                        source_ok = False
                        source_unverified = True
                        source_reason = "runtime_snapshot_missing"
                    elif (runtime_snapshot_id
                          != str(requested_source.get("source_snapshot_id") or "")):
                        if (runtime_files_hash and current_files_hash
                                and runtime_files_hash == current_files_hash):
                            # 源码文件一致，仅有效参数/快照摘要不同：由参数身份报
                            # strategy_mismatch，不误报源码变化
                            source_reason = "params_or_snapshot_variant"
                        else:
                            source_ok = False
                            source_mismatch = True
                            source_reason = "source_snapshot_changed"
                    else:
                        verified, verify_reason = verify_user_source_snapshot(
                            selection, runtime_snapshot_id)
                        if not verified:
                            source_ok = False
                            source_unverified = True
                            source_reason = verify_reason or "snapshot_unverifiable"
                if (not same_strategy or not config_same or not source_ok
                        or not auth_same or not shadow_same
                        or not continuous_same):
                    payload["ok"] = False
                    payload["ready"] = False
                    payload["shadow_mismatch"] = not shadow_same
                    payload["continuous_mismatch"] = not continuous_same
                    payload["existing_continuous"] = existing_continuous
                    payload["requested_continuous"] = continuous_requested
                    payload["existing_astra_shadow"] = existing_shadow
                    payload["requested_astra_shadow"] = shadow_requested
                    payload["existing_run"] = str(record.get("run_id") or "")
                    if not continuous_same:
                        payload["error_code"] = "continuous_mismatch"
                        payload["message"] = (
                            "同账户已有运行实例的连续运行开关不一致（"
                            f"existing={existing_continuous}, "
                            f"requested={continuous_requested}），拒绝替换/新开进程")
                        payload["error"] = payload["message"]
                        return payload
                    if not shadow_same:
                        payload["error_code"] = "shadow_mismatch"
                        payload["astra_shadow"] = {
                            "enabled": shadow_requested,
                            "existing": existing_shadow,
                            "requested": shadow_requested,
                            "state": "mismatch",
                            "closed": False, "shutdown_state": "a_only",
                            "a_only_running": True,
                            "degraded_reasons": ["shadow_mismatch"],
                            "last_error_code": "shadow_mismatch",
                        }
                    payload["strategy_mismatch"] = not same_strategy
                    payload["config_mismatch"] = not (config_same and auth_same)
                    payload["authorization_mismatch"] = not auth_same
                    payload["source_mismatch"] = source_mismatch
                    payload["source_unverified"] = source_unverified
                    payload["existing_strategy_id"] = existing_identity[
                        "local_strategy_id"]
                    payload["existing_params_hash"] = existing_identity[
                        "strategy_params_hash"]
                    payload["requested_strategy_id"] = requested_identity[
                        "local_strategy_id"]
                    payload["requested_params_hash"] = requested_identity[
                        "strategy_params_hash"]
                    payload["existing_jimeng_strategy_id"] = str(
                        existing_cfg.get("strategy_id") or "")
                    payload["requested_jimeng_strategy_id"] = current_cfg[
                        "strategy_id"]
                    payload["existing_runtime_snapshot_id"] = runtime_snapshot_id
                    payload["current_source_snapshot_id"] = str(
                        requested_source.get("source_snapshot_id") or "")
                    payload["source_reason"] = source_reason
                    if not shadow_same:
                        payload["message"] = (
                            "同账户已有运行实例的影子观察开关不一致（"
                            f"existing={existing_shadow}, requested={shadow_requested}），"
                            "拒绝替换/新开进程")
                    elif not same_strategy:
                        payload["message"] = (
                            "同账户已有不同策略/参数的运行实例，未新开进程；旧实例未生效新策略")
                    elif not config_same or not auth_same:
                        payload["message"] = (
                            "同账户已有运行实例但掘金策略 ID/终端/配置或仿真账户"
                            "确认状态不一致，未新开进程；旧实例未生效新配置/授权")
                    elif source_mismatch:
                        payload["message"] = (
                            "已有运行实例仍运行旧版 user 策略源码快照，当前 workspace "
                            "源码/冻结版本已变化；未自动替换，旧实例未生效新代码")
                    else:
                        payload["message"] = (
                            "已有运行实例仍在运行，但无法核验其冻结源码快照与当前源码一致"
                            "（旧实例继续使用启动时版本，未自动替换）")
                    payload["error"] = payload["message"]
                    return payload
                if (effective == "running" and info["ready"]
                        and record.get("ready") and not info["stop_requested"]):
                    payload["ok"] = True
                    payload["message"] = "同账户已有就绪运行实例，未新开进程"
                elif effective == "starting":
                    payload["ok"] = False
                    payload["message"] = "同账户启动中，尚未确认就绪，未新开进程"
                    payload["error"] = "已有启动实例尚未就绪；请用 status 查看"
                else:
                    payload["ok"] = False
                    payload["error"] = (
                        "账户正在停止中，未启动新运行；请等待停止完成"
                        if effective == "stopping"
                        else "已有运行实例未就绪/正在退出，未新开进程")
                return payload
        if lock_busy is not False:
            if lock_busy is True:
                return _start_blocked_payload(
                    account_id, state="unmanaged",
                    error="账户交易锁被其他进程占用，拒绝创建/覆盖运行记录或启动",
                    existing_run=True)
            return _start_blocked_payload(
                account_id, state="unverified",
                error="无法确认账户交易锁状态，拒绝创建/覆盖运行记录或启动",
                existing_run=bool(record), lock_unverified=True)
        if record is not None and not corrupt:
            old_run_id = str(record.get("run_id") or "")
            old_lease = (_probe_lock_busy(lease_path(account_id, old_run_id))
                         if old_run_id else True)
            if old_lease is not False:
                return _start_blocked_payload(
                    account_id, state="unverified" if old_lease is None else "unmanaged",
                    error="旧运行租约仍被持有或无法确认，拒绝覆盖运行记录或启动",
                    existing_run=True,
                    lock_unverified=old_lease is None)
        # 锁确定空闲：备份损坏/非法记录（若存在），清理旧停止标记，再预留新运行
        if corrupt:
            try:
                backup = record_path(account_id).with_suffix(
                    f".corrupt-{secrets.token_hex(4)}.json")
                os.replace(record_path(account_id), backup)
            except OSError:
                return _start_blocked_payload(
                    account_id, state="failed",
                    error="无法备份损坏的生命周期记录，拒绝覆盖")
        if record is not None and not corrupt:
            # 非活跃旧记录：保留备份后由新记录替代，先移除仅属旧状态的停止标记
            pass
        try:
            marker, marker_error = _load_stop_marker(account_id)
            if marker_error:
                return _start_blocked_payload(
                    account_id, state="failed",
                    error="旧停止标记损坏，拒绝启动（未覆盖任何记录）")
            if marker is not None:
                if not _valid_stop_marker(marker, account_id):
                    return _start_blocked_payload(
                        account_id, state="failed",
                        error="旧停止标记格式无效，拒绝启动")
                old_run = (str(record.get("run_id") or "")
                           if isinstance(record, dict) and not corrupt else None)
                if old_run is None or str(marker.get("run_id") or "") != old_run:
                    return _start_blocked_payload(
                        account_id, state="unverified" if old_run is None else "busy",
                        error="停止标记属于其他运行或无法确认归属，拒绝删除或启动",
                        existing_run=old_run is not None)
                stop_path(account_id).unlink()
        except OSError:
            return _start_blocked_payload(
                account_id, state="failed",
                error="无法清理旧停止标记，拒绝启动")
        _ensure_private_dir(lpath.parent)
        fd = os.open(str(lpath), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        record = {
            "schema": SCHEMA,
            "account_id": account_id,
            "run_id": run_id,
            "nonce_hash": _hash_nonce(nonce),
            "state": "starting",
            "ready": False,
            "pid": None,
            "owner_pid": os.getpid(),
            "owner_kind": "managed",
            "started_at": _now_iso(),
            "updated_at": _now_iso(),
            "startup_deadline_at": start_deadline_at,
            "stop_requested": False,
            "stopped_at": None,
            "trade_date": frozen["trade_date"],
            "log_path": str(lpath),
            "error": "",
            "stage": "reserved",
            "cycles": 0,
            "local_strategy_id": requested_identity["local_strategy_id"],
            "strategy_params_hash": requested_identity["strategy_params_hash"],
            "source_identity": requested_source,
            "jimeng_strategy_id": str(getattr(cfg, "strategy_id", "") or ""),
            "simulation_authorization": current_authorization,
            "frozen": frozen,
        }
        record["progress"] = _initial_progress(
            account_id, run_id, frozen["trade_date"], record["started_at"])
        _atomic_write_json(record_path(account_id), record)
        # 控制锁跨越短 Popen + PID 持久化（无外部网络），避免子进程被抢占/覆盖
        try:
            proc = launch(account_id=account_id, run_id=run_id, nonce=nonce,
                          log_path=str(lpath))
            spawned_pid = getattr(proc, "pid", None)
            if spawned_pid:
                record["pid"] = int(spawned_pid)
                record["updated_at"] = _now_iso()
                _atomic_write_json(record_path(account_id), record)
        except Exception as exc:  # noqa: BLE001
            message = _sanitize_error(
                f"启动子进程失败：{type(exc).__name__}: {exc}")
            record.update({
                "state": "failed", "ready": False, "stage": "failed",
                "error": message, "updated_at": _now_iso(),
                "stopped_at": _now_iso(),
            })
            _record_failure_progress(record, error_code="spawn_failed",
                                     message="spawn_failed")
            _atomic_write_json(record_path(account_id), record)
            _emit_start_failed_event(
                account_id, run_id, frozen["trade_date"],
                error_code="spawn_failed", message=message, token=token)
            return {
                "ok": False, "action": "start", "state": "failed",
                "account_id": account_id, "run_id": run_id, "ready": False,
                "log_path": str(lpath), "existing_run": False,
                "error": message,
            }
    wait_fn = getattr(proc, "wait", None)
    if callable(wait_fn):
        import threading

        def _reap_launched_child() -> None:
            try:
                wait_fn()
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_reap_launched_child, daemon=True,
                         name="sim-trade-reaper").start()

    wait_sleep = sleep or time.sleep
    deadline = time.monotonic() + security_timeout
    while True:
        current, corrupt = _read_json(record_path(account_id))
        if corrupt or not current or str(current.get("run_id") or "") != run_id:
            return {
                "ok": False, "action": "start", "state": "failed",
                "account_id": account_id, "run_id": run_id,
                "ready": False, "log_path": str(lpath),
                "error": _sanitize_error(corrupt or "运行记录丢失"),
                "existing_run": False,
            }
        state = str(current.get("state") or "")
        if state == "running" and current.get("ready"):
            info = _evaluate(account_id, current)
            if info["effective_state"] == "running" and info["ready"]:
                payload = _start_payload_from_record(current)
                payload["existing_run"] = False
                payload["log_path"] = current.get("log_path")
                payload["pid"] = current.get("pid")
                payload["run_id"] = run_id
                return payload
        if state in FINAL_STATES:
            payload = _start_payload_from_record(current)
            payload["ok"] = False
            payload["existing_run"] = False
            payload["error"] = _sanitize_error(
                current.get("error") or f"子进程在就绪前结束（{state}）")
            payload["log_path"] = current.get("log_path") or str(lpath)
            payload["pid"] = current.get("pid")
            return payload
        poll_fn = getattr(proc, "poll", None)
        if callable(poll_fn):
            try:
                code = poll_fn()
            except Exception:  # noqa: BLE001
                code = None
            if code is not None and state == "starting":
                time.sleep(0.05)
                retry, _ = _read_json(record_path(account_id))
                if retry and str(retry.get("run_id") or "") == run_id and str(
                        retry.get("state") or "") in FINAL_STATES:
                    continue
                with _control_lock(account_id, timeout=2.0):
                    latest, _ = _read_json(record_path(account_id))
                    if (latest and str(latest.get("run_id") or "") == run_id
                            and latest.get("state") == "starting"):
                        latest.update({
                            "state": "failed", "ready": False,
                            "error": f"子进程在就绪前退出（exit={code}）",
                            "stage": "failed", "updated_at": _now_iso(),
                            "stopped_at": _now_iso(),
                        })
                        _record_failure_progress(
                            latest, error_code="exited_before_ready",
                            message="exited_before_ready")
                        _atomic_write_json(record_path(account_id), latest)
                        current = latest
                        _emit_start_failed_event(
                            account_id, run_id, frozen["trade_date"],
                            error_code="exited_before_ready",
                            message=f"子进程在就绪前退出（exit={code}）",
                            token=token)
                payload = _start_payload_from_record(current)
                payload["ok"] = False
                payload["existing_run"] = False
                payload["error"] = _sanitize_error(
                    current.get("error") or "子进程在就绪前退出")
                return payload
        if time.monotonic() >= deadline:
            # 超时：对同一 run_id 写取消停止标记/stopping，阻止旧子进程稍后就绪交易
            with _control_lock(account_id, timeout=2.0):
                latest, latest_corrupt = _read_json(record_path(account_id))
                if not latest_corrupt and latest and str(
                        latest.get("run_id") or "") == run_id:
                    state_latest = str(latest.get("state") or "")
                    if state_latest in ("starting", "stopping"):
                        marker, marker_error = _load_stop_marker(account_id)
                        marker_ok = True
                        if marker_error:
                            marker_ok = False
                        elif marker is not None:
                            marker_ok = bool(
                                _valid_stop_marker(marker, account_id)
                                and str(marker.get("run_id") or "") == run_id)
                        if marker_ok:
                            _atomic_write_json(stop_path(account_id), {
                                "schema": SCHEMA,
                                "account_id": account_id,
                                "run_id": run_id,
                                "requested_at": _now_iso(),
                            })
                            latest.update({
                                "state": "stopping", "ready": False,
                                "stop_requested": True, "stage": "start_timeout",
                                "error": "启动等待超时，已请求取消尚未就绪的子进程",
                                "updated_at": _now_iso(),
                            })
                            _record_failure_progress(
                                latest, error_code="start_timeout",
                                message="start_timeout", phase="startup")
                            _atomic_write_json(record_path(account_id), latest)
                            current = latest
            payload = _start_payload_from_record(current)
            payload["ok"] = False
            payload["existing_run"] = False
            payload["timed_out"] = True
            payload["log_path"] = current.get("log_path") or str(lpath)
            payload["pid"] = current.get("pid") or spawned_pid
            payload["run_id"] = run_id
            payload["error"] = ("启动等待超时：尚未确认子进程就绪；"
                                "已请求取消，不会按 spawn 宣称 running；"
                                "请用 status 或 stop 确认清理")
            return payload
        wait_sleep(0.05)


# ── stop（协作停止 + 有界等待 + 终态验证）──────────────────────────────

def _verify_stopped(account_id: str, record: Optional[dict],
                    run_id: Optional[str] = None) -> bool:
    """目标记录终态 + 账户锁空闲 + 目标运行专属租约空闲，才可确认停止。"""
    if not isinstance(record, dict):
        return False
    valid, _ = _valid_record(record, account_id)
    if not valid:
        return False
    target_run = str(run_id if run_id is not None else record.get("run_id") or "")
    if str(record.get("run_id") or "") != target_run:
        return False
    if str(record.get("state") or "") not in FINAL_STATES:
        return False
    if _probe_lock_busy(run_lock_path(account_id)) is not False:
        return False
    if _probe_lock_busy(lease_path(account_id, target_run)) is not False:
        return False
    return True


def _stop_pending_payload(account_id: str, record: Optional[dict], *,
                          configured: bool, error: str,
                          corrupt: Optional[str] = None) -> dict:
    payload = _public_payload(account_id, record, configured=configured,
                              corrupt=corrupt, action="stop")
    if payload.get("state") in FINAL_STATES:
        payload["state"] = "stopping"
    payload.update({
        "ok": False, "verified_stopped": False, "pending": True,
        "orders_preserved": True, "error": _sanitize_error(error),
    })
    return payload


def _same_target_identity(record: Optional[dict], target: Optional[dict]) -> bool:
    if not isinstance(record, dict) or not isinstance(target, dict):
        return False
    for key in ("account_id", "run_id", "nonce_hash", "owner_kind",
                "owner_pid", "started_at", "trade_date"):
        if str(record.get(key) or "") != str(target.get(key) or ""):
            return False
    if target.get("pid") is not None:
        if str(record.get("pid")) != str(target.get("pid")):
            return False
    return True


def _try_reclaim_stale_target(account_id: str, target_run_id: str, *,
                              configured: bool, target_snapshot: dict | None = None,
                              timeout: float = 2.0) -> tuple[dict, dict | None]:
    """仅在严格证据齐备时清理同 target 的陈旧记录；否则返回 pending payload。"""
    record, corrupt = _read_json(record_path(account_id))
    if corrupt or not isinstance(record, dict):
        return (_stop_pending_payload(
            account_id, None, configured=configured,
            corrupt=corrupt or "运行记录不存在",
            error="运行记录丢失/损坏，无法验证目标实例停止"), None)
    valid, reason = _valid_record(record, account_id)
    if not valid or str(record.get("run_id") or "") != target_run_id:
        return (_stop_pending_payload(
            account_id, record, configured=configured,
            error="目标运行记录已被替换或身份非法，无法验证停止"), None)
    if target_snapshot is not None and not _same_target_identity(
            record, target_snapshot):
        return (_stop_pending_payload(
            account_id, record, configured=configured,
            error="目标运行记录身份发生变化（被替换/篡改），无法验证停止"),
                None)
    lock_busy = _probe_lock_busy(run_lock_path(account_id))
    if lock_busy is not False:
        return (_stop_pending_payload(
            account_id, record, configured=configured,
            error=("账户交易锁仍被占用，无法验证停止"
                   if lock_busy is True else
                   "无法确认账户交易锁状态，不返回已停止")), None)
    lease = _probe_lock_busy(lease_path(account_id, target_run_id))
    if lease is not False:
        return (_stop_pending_payload(
            account_id, record, configured=configured,
            error=("目标运行租约仍被持有，无法验证停止"
                   if lease is True else
                   "无法确认目标运行租约状态，不返回已停止")), None)
    pid = record.get("pid")
    if pid is None:
        return (_stop_pending_payload(
            account_id, record, configured=configured,
            error="目标记录无 PID/所有权证据，无法验证停止（不按 PID 发信号）"),
                None)
    if _pid_alive(pid):
        return (_stop_pending_payload(
            account_id, record, configured=configured,
            error="目标 PID 仍存活且无运行租约/账户锁证据（不按 PID 发信号）"),
                None)
    if record.get("owner_pid") is not None and _pid_alive(
            record.get("owner_pid")) and str(record.get("state") or "") == "starting":
        return (_stop_pending_payload(
            account_id, record, configured=configured,
            error="启动所有者仍存活，无法验证启动实例停止"), None)
    try:
        with _control_lock(account_id, timeout=timeout):
            latest, latest_corrupt = _read_json(record_path(account_id))
            if latest_corrupt or not isinstance(latest, dict):
                return (_stop_pending_payload(
                    account_id, None, configured=configured,
                    corrupt=latest_corrupt or "运行记录不存在",
                    error="清理前运行记录丢失/损坏，无法验证停止"), None)
            valid, _ = _valid_record(latest, account_id)
            if not valid or str(latest.get("run_id") or "") != target_run_id:
                return (_stop_pending_payload(
                    account_id, latest, configured=configured,
                    error="清理前目标记录被替换，无法验证停止"), None)
            if target_snapshot is not None and not _same_target_identity(
                    latest, target_snapshot):
                return (_stop_pending_payload(
                    account_id, latest, configured=configured,
                    error="清理前目标记录身份发生变化，无法验证停止"),
                        None)
            if str(latest.get("state") or "") in FINAL_STATES:
                verified = _verify_stopped(account_id, latest, target_run_id)
                payload = _public_payload(account_id, latest,
                                          configured=configured, action="stop")
                payload.update({
                    "ok": bool(verified), "verified_stopped": bool(verified),
                    "already_stopped": True, "pending": not verified,
                    "orders_preserved": True,
                    "message": "实例已不在运行" if verified else
                               "记录为终态但资源尚未确认释放",
                })
                if not verified:
                    payload["error"] = "账户锁/运行租约尚未释放，请稍后重试"
                return payload, None
            marker, marker_error = _load_stop_marker(account_id)
            if marker_error:
                return (_stop_pending_payload(
                    account_id, latest, configured=configured,
                    error="停止标记损坏，拒绝清理目标记录"), None)
            if marker is not None:
                if not _valid_stop_marker(marker, account_id):
                    return (_stop_pending_payload(
                        account_id, latest, configured=configured,
                        error="停止标记格式无效，拒绝清理"), None)
                if str(marker.get("run_id") or "") != target_run_id:
                    return (_stop_pending_payload(
                        account_id, latest, configured=configured,
                        error="停止标记属于其他运行，拒绝删除或清理"), None)
            elif latest.get("stop_requested"):
                return (_stop_pending_payload(
                    account_id, latest, configured=configured,
                    error="停止标记缺失但记录要求停止，控制状态不一致"), None)
            if _probe_lock_busy(run_lock_path(account_id)) is not False:
                return (_stop_pending_payload(
                    account_id, latest, configured=configured,
                    error="最终检查账户交易锁非空闲，不清理"), None)
            if _probe_lock_busy(lease_path(account_id, target_run_id)) is not False:
                return (_stop_pending_payload(
                    account_id, latest, configured=configured,
                    error="最终检查运行租约非空闲，不清理"), None)
            latest.update({
                "state": "stopped", "ready": False,
                "stop_requested": True, "stage": "stale_cleaned",
                "error": "陈旧运行记录已清理（进程已退出/锁与租约空闲）",
                "updated_at": _now_iso(), "stopped_at": _now_iso(),
            })
            _atomic_write_json(record_path(account_id), latest)
            if marker is not None and str(marker.get("run_id") or "") == target_run_id:
                try:
                    stop_path(account_id).unlink()
                except OSError:
                    pass
            clean = latest
    except Exception as exc:  # noqa: BLE001
        return (_stop_pending_payload(
            account_id, record, configured=configured,
            error=f"无法获取生命周期控制锁，停止未验证：{exc}"), None)
    verified = _verify_stopped(account_id, clean, target_run_id)
    payload = _public_payload(account_id, clean,
                              configured=configured, action="stop")
    if not verified:
        return (_stop_pending_payload(
            account_id, clean, configured=configured,
            error="陈旧记录已标记但锁/租约最终复核未通过，不返回已停止"), None)
    payload.update({
        "ok": True, "verified_stopped": True, "stale_cleaned": True,
        "pending": False, "orders_preserved": True,
        "message": "陈旧运行记录已清理；未发送信号",
    })
    return payload, clean


def stop_account(account_id: str | None, *, timeout: float = STOP_TIMEOUT,
                 poll: float = 0.05, configured: bool = True) -> dict:
    """协作停止当前账户明确实例；只在验证退出/锁释放后 ok=True。"""
    if not account_id:
        payload = _public_payload("", None, configured=False, action="stop")
        payload.update({"ok": True, "verified_stopped": True,
                        "already_stopped": True, "orders_preserved": True})
        return payload
    record, corrupt = _read_json(record_path(account_id))
    if corrupt:
        payload = _public_payload(account_id, None, configured=configured,
                                  corrupt=corrupt, action="stop")
        payload.update({
            "ok": False, "verified_stopped": False, "pending": True,
            "orders_preserved": True,
            "error": "状态文件损坏，无法验证运行身份；未发送任何信号",
        })
        return payload
    if record is not None:
        valid, reason = _valid_record(record, account_id)
        if not valid:
            payload = _public_payload(account_id, None, configured=configured,
                                      corrupt=reason, action="stop")
            payload.update({
                "ok": False, "verified_stopped": False, "pending": True,
                "orders_preserved": True,
                "error": "运行记录身份非法，无法验证停止；未发送任何信号",
            })
            return payload
    if record is None:
        payload = _public_payload(account_id, None, configured=configured,
                                  action="stop")
        if payload["account_lock_busy"] is not False:
            payload.update({
                "ok": False, "verified_stopped": False, "pending": True,
                "orders_preserved": True,
                "error": ("账户交易锁被未登记进程占用，无法验证归属；未发送任何信号"
                          if payload["account_lock_busy"] is True
                          else "无法确认账户交易锁状态，不能验证已停止"),
            })
            return payload
        payload.update({
            "ok": True, "verified_stopped": True, "already_stopped": True,
            "orders_preserved": True, "message": "无运行记录，无可停止实例",
        })
        return payload

    info = _evaluate(account_id, record)
    target_run_id = str(record.get("run_id") or "")
    if not info["active"]:
        state = info["effective_state"]
        if state in FINAL_STATES:
            verified = _verify_stopped(account_id, record, target_run_id)
            payload = _public_payload(account_id, record,
                                      configured=configured, action="stop")
            if not verified:
                return _stop_pending_payload(
                    account_id, record, configured=configured,
                    error="记录为终态但账户锁/运行租约尚未确认释放")
            payload.update({
                "ok": True, "verified_stopped": True,
                "already_stopped": True, "pending": False,
                "orders_preserved": True,
                "message": "实例已不在运行",
            })
            return payload
        # stale：严格验证后才清理；未知锁/租约、无 PID、存活 PID 均不成功
        if info["lock_busy"] is not False:
            return _stop_pending_payload(
                account_id, record, configured=configured,
                error=("记录陈旧但账户锁仍被占用（未登记运行）；无法验证归属，未发送信号"
                       if info["lock_busy"] is True else
                       "无法确认账户交易锁状态（未知），不返回已停止"))
        if info["lease_busy"] is not False:
            return _stop_pending_payload(
                account_id, record, configured=configured,
                error=("陈旧记录仍持有运行租约，等待进程清理；未发送信号"
                       if info["lease_busy"] is True else
                       "无法确认运行租约状态，不返回已停止"))
        if info["pid_alive"]:
            return _stop_pending_payload(
                account_id, record, configured=configured,
                error="记录陈旧但 PID 仍存活且无租约/账户锁证据（不按 PID 发信号）")
        result, _clean = _try_reclaim_stale_target(
            account_id, target_run_id, configured=configured,
            target_snapshot=record)
        return result

    # 活跃实例：写入仅该 run_id 接受的停止请求并等待真实退出
    target_snapshot = dict(record)
    try:
        requested = request_stop(account_id, target_run_id)
    except Exception as exc:  # noqa: BLE001
        return _stop_pending_payload(
            account_id, record, configured=configured,
            error=_sanitize_error(str(exc)))
    if not requested:
        latest, corrupt = _read_json(record_path(account_id))
        return _stop_pending_payload(
            account_id, latest if not corrupt else None,
            configured=configured, corrupt=corrupt,
            error="运行标识已变化或停止控制异常，停止请求未生效；请重新查询 status")

    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        latest, corrupt = _read_json(record_path(account_id))
        if corrupt:
            return _stop_pending_payload(
                account_id, None, configured=configured,
                corrupt=corrupt,
                error="停止等待期间状态文件损坏，无法确认终态")
        if latest is None or str(latest.get("run_id") or "") != target_run_id:
            return _stop_pending_payload(
                account_id, latest,
                configured=configured,
                error="目标运行记录丢失或被替换，无法验证原实例停止")
        valid, reason = _valid_record(latest, account_id)
        if not valid:
            return _stop_pending_payload(
                account_id, latest, configured=configured,
                error=f"目标运行记录身份非法：{reason}")
        if not _same_target_identity(latest, target_snapshot):
            return _stop_pending_payload(
                account_id, latest, configured=configured,
                error="目标运行记录身份发生变化（被替换/篡改），无法验证停止")
        state = str(latest.get("state") or "")
        if state in FINAL_STATES and _verify_stopped(
                account_id, latest, target_run_id):
            payload = _public_payload(account_id, latest,
                                      configured=configured, action="stop")
            payload.update({
                "ok": True, "verified_stopped": True, "pending": False,
                "orders_preserved": True,
                "message": "已确认目标运行实例停止且账户锁/租约释放",
            })
            return payload
        info = _evaluate(account_id, latest)
        if state not in FINAL_STATES and info["effective_state"] == "stale":
            result, _clean = _try_reclaim_stale_target(
                account_id, target_run_id, configured=configured,
                target_snapshot=target_snapshot)
            return result
        if time.monotonic() >= deadline:
            return _stop_pending_payload(
                account_id, latest,
                configured=configured,
                error=("已写入协作停止请求，但尚未验证目标退出/账户锁/租约释放；"
                       "请稍后重试 status 或 stop，不宣称已停止"))
        time.sleep(max(0.01, float(poll)))


# ── 前台 run 登记辅助 ───────────────────────────────────────────────────

def begin_foreground(account_id: str, *, poll_seconds: int,
                     trade_date: str,
                     selection: Mapping[str, Any] | None = None,
                     strategy_params: Mapping[str, Any] | None = None,
                     secret_token: str = "",
                     account_config: Any = None,
                     astra_shadow: bool = False,
                     continuous: bool = False) -> ActiveRun:
    """为常驻前台 run 创建生命周期记录（在已持有账户交易锁后调用）。

    绝不覆盖活跃 managed 预留/停止控制损坏记录；新运行持有专属租约。
    """
    run_id = secrets.token_hex(16)
    nonce = secrets.token_hex(24)
    lpath = ""
    selection_snapshot = dict(selection) if selection is not None else None
    if secret_token and _contains_text(
            {"selection": selection_snapshot,
             "strategy_params": dict(strategy_params) if strategy_params else None},
            secret_token):
        raise LifecycleError("策略选择包含凭证内容，拒绝写入运行状态或启动前台运行")
    ident = strategy_identity(selection, dict(strategy_params)
                               if strategy_params else None)
    source_identity = ident.get("source_identity")
    if not isinstance(source_identity, dict):
        source_identity = strategy_source_identity(selection)
    lease = RunLease(account_id, run_id)
    try:
        with _control_lock(account_id, timeout=5.0):
            record, corrupt = _read_json(record_path(account_id))
            if corrupt:
                raise LifecycleBusy(
                    "现有生命周期记录损坏，无法确认无活跃预留，拒绝前台覆盖")
            if record is not None:
                valid, reason = _valid_record(record, account_id)
                if not valid:
                    raise LifecycleBusy(f"现有生命周期记录身份非法（{reason}），拒绝前台覆盖")
                info = _evaluate(account_id, record)
                if info["active"]:
                    raise LifecycleBusy(
                        "同账户存在活跃启动/运行预留，拒绝前台覆盖（请等待或使用 stop）")
                old_run_id = str(record.get("run_id") or "")
                old_lease = (_probe_lock_busy(lease_path(account_id, old_run_id))
                             if old_run_id else True)
                if old_lease is not False:
                    raise LifecycleBusy(
                        "旧运行租约仍被持有或无法确认，拒绝前台覆盖")
            marker, marker_error = _load_stop_marker(account_id)
            if marker_error:
                raise LifecycleBusy("停止标记损坏，拒绝前台覆盖生命周期记录")
            if marker is not None:
                if not _valid_stop_marker(marker, account_id):
                    raise LifecycleBusy("停止标记格式无效，拒绝前台覆盖生命周期记录")
                old_run = (str(record.get("run_id") or "")
                           if isinstance(record, dict) else None)
                if old_run is None or str(marker.get("run_id") or "") != old_run:
                    raise LifecycleBusy(
                        "存在其他运行或未知归属的停止标记，拒绝前台覆盖生命周期记录")
                try:
                    stop_path(account_id).unlink()
                except OSError as exc:
                    raise LifecycleBusy("无法清理旧停止标记，拒绝前台启动") from exc
            lease.acquire()
            from dragon_quant.infra import clock as runtime_clock
            now = runtime_clock.now(SHANGHAI)
            record = {
                "schema": SCHEMA,
                "account_id": account_id,
                "run_id": run_id,
                "nonce_hash": _hash_nonce(nonce),
                "state": "starting",
                "ready": False,
                "pid": os.getpid(),
                "owner_pid": os.getpid(),
                "owner_kind": "foreground",
                "started_at": _now_iso(),
                "updated_at": _now_iso(),
                "startup_deadline_at": _deadline_at(now, STARTUP_TIMEOUT),
                "stop_requested": False,
                "stopped_at": None,
                "trade_date": trade_date,
                "log_path": lpath,
                "error": "",
                "stage": "foreground_starting",
                "cycles": 0,
                "local_strategy_id": ident["local_strategy_id"],
                "strategy_params_hash": ident["strategy_params_hash"],
                "source_identity": source_identity,
                "jimeng_strategy_id": "",
                "simulation_authorization": (
                    simulation_authorization_identity(account_config)),
                "frozen": {
                    "poll_seconds": int(poll_seconds),
                    "selection": selection_snapshot,
                    "strategy_params": (dict(strategy_params)
                                        if strategy_params else None),
                    "config": {
                        "account_id": account_id,
                        "strategy_id": str(getattr(account_config, "strategy_id", "") or ""),
                        "endpoint": str(getattr(account_config, "endpoint", "") or ""),
                        "sidecar_cmd": str(getattr(account_config, "sidecar_cmd", "") or ""),
                    },
                    "simulation_authorization": (
                        simulation_authorization_identity(account_config)),
                    "trade_date": trade_date,
                    "astra_shadow": bool(astra_shadow),
                    "continuous": bool(continuous),
                },
            }
            record["progress"] = _initial_progress(
                account_id, run_id, trade_date, record["started_at"],
                stage="foreground_starting")
            _atomic_write_json(record_path(account_id), record)
        session = ActiveRun(account_id, run_id, nonce,
                            owner_kind="foreground", log_path_value=lpath)
        session._lease = lease
        return session
    except BaseException:
        lease.release()
        raise
