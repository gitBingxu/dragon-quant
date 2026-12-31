"""Astra 影子观察旁路 supervisor（异步握手、有界队列、watchdog、白名单 env）。

关键约束：
* ``start_async`` / ``on_tick`` 永不阻塞 A 的启动/首 tick/交易；不做外部 IO；
* 所有 IPC/健康 sidecar 写入都只在 supervisor 线程；
* 影子设施故障只降级影子并明确 ``a_only_running=true``，绝不假装 ready；
* 子进程仅获最小 env 白名单（不继承任何凭证/账户明文），argv/init 无秘密；
* 关闭有界等待 worker ack/退出；超时显式记录未 ack 帧/`final_incomplete`，不静默丢尾帧。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

from dragon_quant.sim_trade.astra_shadow.models import (
    FRAME_MAX_BYTES, QUEUE_MAX_BYTES, QUEUE_MAX_FRAMES, fit_frame, json_bytes,
    json_safe,
)

DEFAULT_READY_TIMEOUT_MS = 1500
DEFAULT_HEARTBEAT_MS = 2000
DEFAULT_MAX_RESTARTS = 3
DEFAULT_CLOSE_TIMEOUT = 0.2
DEFAULT_HEALTH_SIDECAR = True

_ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TZ")
_ALLOWED_TEST_ENV_KEYS = frozenset({
    "DQ_TEST_ISOLATED_DATA_DIR", "DQ_TEST_ALLOW_REAL_DATA", "HOME", "TMPDIR",
    "PYTHONDONTWRITEBYTECODE",
})
_NONRETRYABLE_INIT_PREFIXES = (
    "capability_missing", "invalid_", "astra_shadow_target_",
    "astra_shadow_params_", "astra_shadow_source_", "astra_shadow_snapshot_",
    "astra_shadow_program_", "secret_in_shadow_init",
)


def build_worker_env(*, data_dir: str | os.PathLike | None = None,
                     repo_root: str | os.PathLike | None = None,
                     source_env: Optional[dict] = None,
                     extra_allowed: Optional[dict] = None,
                     pythonpath_entries: Optional[list] = None) -> dict:
    """构造最小白名单 env；绝不复制 ``DQ_JIMENG_*``/token/secret/代理凭证。"""
    source = dict(os.environ if source_env is None else source_env)
    env: dict[str, str] = {}
    for key in _ENV_PASSTHROUGH:
        value = source.get(key)
        if value:
            env[key] = str(value)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    root = Path(repo_root) if repo_root is not None else Path(
        __file__).resolve().parents[3]
    entries = [str(root.resolve())]
    for entry in pythonpath_entries or []:
        if not isinstance(entry, (str, Path)) or not str(entry).strip():
            continue
        try:
            resolved = str(Path(entry).expanduser().resolve())
        except OSError:
            resolved = str(entry)
        if resolved and resolved not in entries:
            entries.append(resolved)
    env["PYTHONPATH"] = os.pathsep.join(entries)
    if data_dir is None:
        data_dir = source.get("DQ_DATA_DIR")
    if data_dir is None:
        try:
            from dragon_quant.infra.storage import paths
            data_dir = paths.DATA_DIR
        except Exception:  # noqa: BLE001
            data_dir = None
    if data_dir is not None:
        env["DQ_DATA_DIR"] = str(data_dir)
    if extra_allowed:
        for key, value in extra_allowed.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            upper = key.upper()
            if any(token in upper for token in ("TOKEN", "SECRET", "COOKIE", "JIMENG")):
                continue
            if key in _ALLOWED_TEST_ENV_KEYS or key.startswith("DQ_TEST_"):
                env[key] = value
    return env


def _utc_now() -> str:
    from datetime import timezone
    from dragon_quant.infra import clock as runtime_clock
    return runtime_clock.now(timezone.utc).isoformat(timespec="seconds")


class _WorkerFailure(RuntimeError):
    """内部 supervisor 失败信号（保留稳定错误码根因）。"""


class NullAstraShadowObserver:
    """默认关闭/降级占位：零 I/O、零副作用。"""

    enabled = False

    def start_async(self, init_payload: Optional[dict] = None) -> None:
        return None

    def on_tick(self, frame: dict) -> None:
        return None

    def close(self, reason: str = "", timeout: float = DEFAULT_CLOSE_TIMEOUT) -> None:
        return None

    def flush(self, timeout: float = 0.2) -> None:
        return None

    def health(self) -> dict:
        return {
            "enabled": False, "state": "disabled", "status": "disabled",
            "a_only_running": False, "degraded_reasons": [],
            "last_error_code": "", "dropped_frames": 0, "queue_depth": 0,
            "frames_sent": 0, "restarts": 0, "final_incomplete": False,
        }


class AstraShadowObserver:
    """独立观察进程 supervisor（线程 + 有界内存队列 + 白名单子进程）。"""

    enabled = True

    def __init__(self, *, account_key: str, run_id: str, scope_id: str,
                 init_payload: Optional[dict] = None,
                 data_dir: str | os.PathLike | None = None,
                 repo_root: str | os.PathLike | None = None,
                 source_env: Optional[dict] = None,
                 secret_values: Optional[list[str]] = None,
                 ready_timeout_ms: int = DEFAULT_READY_TIMEOUT_MS,
                 heartbeat_ms: int = DEFAULT_HEARTBEAT_MS,
                 max_restarts: int = DEFAULT_MAX_RESTARTS,
                 launcher: Optional[Callable[[dict, dict], Any]] = None,
                 health_sidecar: bool = DEFAULT_HEALTH_SIDECAR,
                 extra_env_allowed: Optional[dict] = None,
                 pythonpath_entries: Optional[list] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.account_key = account_key
        self.run_id = run_id
        self.scope_id = scope_id
        self.init_payload = dict(init_payload or {})
        self.data_dir = data_dir
        self.repo_root = repo_root
        self.source_env = source_env
        self.secret_values = [s for s in (secret_values or []) if s]
        self.ready_timeout_ms = int(ready_timeout_ms)
        self.heartbeat_ms = int(heartbeat_ms)
        self.max_restarts = int(max_restarts)
        self.launcher = launcher
        self.health_sidecar = bool(health_sidecar)
        self.extra_env_allowed = extra_env_allowed
        self.pythonpath_entries = list(pythonpath_entries or [])
        self._clock = clock
        self._lock = threading.RLock()
        self._queue: deque[tuple[int, dict]] = deque()
        self._queue_bytes = 0
        self._close_event = threading.Event()
        self._close_reason = ""
        self._close_deadline = 0.0
        self._status = "starting"
        self._degraded_reasons: list[str] = []
        self._last_error_code = ""
        self._dropped_frames = 0
        self._last_dropped_as_of = 0
        self._pending_dropped = 0
        self._pending_gap_ms = 0
        self._frames_sent = 0
        self._restarts = 0
        self._watchdog_timeouts = 0
        self._worker_pid: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._proc = None
        self._stdin = None
        self._closing = False
        self._closed = False
        self._health_written = False
        self._last_tick_as_of = 0
        self._final_unsent = False
        self._close_incomplete = False
        self._close_ack_received = False
        self._pending_acks: dict[str, bool] = {}
        self._unacked_frames: list[dict] = []
        self._awaiting_pong: Optional[float] = None
        self._last_activity = 0.0
        self._init_error_code = ""
        self._fatal_error = ""
        self._was_ready = False

    # ── 生命周期 ────────────────────────────────────────────────────────
    def start_async(self, init_payload: Optional[dict] = None) -> None:
        if init_payload is not None:
            self.init_payload = dict(init_payload)
        if self.secret_values:
            try:
                blob = json.dumps(self.init_payload, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                blob = str(self.init_payload)
            for secret in self.secret_values:
                if secret and secret in blob:
                    with self._lock:
                        self._status = "unavailable"
                        self._last_error_code = "secret_in_shadow_init"
                        self._degraded_reasons.append("secret_in_shadow_init")
                    return
        self._thread = threading.Thread(
            target=self._supervisor_loop, name="astra-shadow-supervisor",
            daemon=True)
        self._thread.start()

    def _now(self) -> float:
        return self._clock()

    def _health_path(self) -> Optional[Path]:
        if not self.account_key:
            return None
        try:
            from dragon_quant.sim_trade.astra_shadow.store import health_path
            return health_path(self.account_key, self.data_dir)
        except Exception:  # noqa: BLE001
            return None

    def _write_health(self) -> None:
        if not self.health_sidecar:
            return
        path = self._health_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                try:
                    os.chmod(path.parent, 0o700)
                except OSError:
                    pass
            payload = self.health()
            fd, tmp = tempfile.mkstemp(prefix=".health.", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(json_safe(payload), handle, ensure_ascii=False,
                              sort_keys=True)
                if os.name == "posix":
                    os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self._health_written = True
        except Exception:  # noqa: BLE001 - 健康文件失败不阻塞/不影响 A
            pass

    def _set_status(self, status: str, error_code: str = "",
                    degraded_reason: str = "") -> None:
        with self._lock:
            self._status = status
            if error_code:
                self._last_error_code = error_code
            if degraded_reason and degraded_reason not in self._degraded_reasons:
                self._degraded_reasons.append(degraded_reason)
        self._write_health()

    # ── 队列 ────────────────────────────────────────────────────────────
    def on_tick(self, frame: dict) -> None:
        """父 tick 纯内存入队（绝不 IO/阻塞/等数据库）；优先保留 final 帧。"""
        try:
            if self._closing or self._closed:
                return
            frame = dict(frame)
            try:
                size = json_bytes(frame)
            except Exception:  # noqa: BLE001
                return
            if size > FRAME_MAX_BYTES:
                frame, _trunc = fit_frame(frame)
                try:
                    size = json_bytes(frame)
                except Exception:  # noqa: BLE001
                    return
            if size > QUEUE_MAX_BYTES:
                return
            as_of_ms = int(frame.get("as_of_ms") or 0)
            is_final = bool(frame.get("final"))
            with self._lock:
                if self._pending_dropped or self._pending_gap_ms:
                    frame["dropped_frames"] = max(
                        int(frame.get("dropped_frames") or 0), self._pending_dropped)
                    frame["gap_before_ms"] = max(
                        int(frame.get("gap_before_ms") or 0), self._pending_gap_ms)
                    self._pending_dropped = 0
                    self._pending_gap_ms = 0
                while (len(self._queue) >= QUEUE_MAX_FRAMES
                       or self._queue_bytes + size > QUEUE_MAX_BYTES):
                    victim = self._pick_victim_locked(is_final)
                    if victim is None:
                        self._dropped_frames += 1
                        self._pending_dropped += 1
                        self._last_dropped_as_of = max(
                            self._last_dropped_as_of, as_of_ms)
                        if is_final:
                            self._final_unsent = True
                            self._close_incomplete = True
                        return
                    self._drop_index_locked(victim, as_of_ms)
                self._queue.append((size, frame))
                self._queue_bytes += size
                self._last_tick_as_of = max(self._last_tick_as_of, as_of_ms)
        except Exception as exc:  # noqa: BLE001 - 观察旁路绝不抛出影响 A
            try:
                with self._lock:
                    self._last_error_code = f"on_tick_error:{type(exc).__name__}"
            except Exception:  # noqa: BLE001
                pass

    def _pick_victim_locked(self, incoming_final: bool) -> Optional[int]:
        non_final = [i for i, (_s, f) in enumerate(self._queue)
                     if not bool(f.get("final"))]
        if non_final:
            return non_final[0]
        if not incoming_final:
            return None  # 队列全是 final：丢弃非 final 新帧
        return 0 if self._queue else None

    def _drop_index_locked(self, index: int, as_of_ms: int) -> None:
        if index < 0 or index >= len(self._queue):
            return
        size, frame = self._queue[index]
        del self._queue[index]
        self._queue_bytes -= size
        self._dropped_frames += 1
        self._pending_dropped += 1
        last_as_of = int(frame.get("as_of_ms") or 0)
        self._last_dropped_as_of = max(self._last_dropped_as_of, last_as_of)
        gap_ms = max(0, as_of_ms - last_as_of) if as_of_ms and last_as_of else 0
        self._pending_gap_ms = max(self._pending_gap_ms, gap_ms)

    def _pop_frame(self, timeout: float = 0.02) -> Optional[dict]:
        deadline = self._now() + max(0.0, timeout)
        while True:
            with self._lock:
                if self._queue:
                    size, frame = self._queue.popleft()
                    self._queue_bytes -= size
                    return frame
            if self._now() >= deadline or self._close_event.is_set():
                return None
            time.sleep(0.002)

    # ── supervisor 线程 ─────────────────────────────────────────────────
    def _spawn_worker(self, env: dict) -> tuple[Any, Any]:
        if self.launcher is not None:
            return self.launcher(self.init_payload, env)
        root = Path(self.repo_root).resolve() if self.repo_root is not None else Path(
            __file__).resolve().parents[3]
        cmd = [sys.executable, "-m", "dragon_quant.sim_trade.astra_shadow.worker"]
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1,
            cwd=str(root), env=env)
        return proc, proc

    def _reset_worker_fields(self) -> None:
        with self._lock:
            self._init_error_code = ""
            self._fatal_error = ""
            self._awaiting_pong = None
            self._last_activity = self._now()
            self._pending_acks = {}
            self._close_ack_received = False

    @staticmethod
    def _nonretryable_init(code: str) -> bool:
        return any(str(code or "").startswith(prefix)
                   for prefix in _NONRETRYABLE_INIT_PREFIXES)

    def _supervisor_loop(self) -> None:
        env = build_worker_env(
            data_dir=self.data_dir, repo_root=self.repo_root,
            source_env=self.source_env, extra_allowed=self.extra_env_allowed,
            pythonpath_entries=self.pythonpath_entries)
        attempts = 0
        init_line = json.dumps({"type": "init", **json_safe(self.init_payload)},
                               ensure_ascii=False)
        while not self._close_event.is_set():
            proc = None
            try:
                self._reset_worker_fields()
                proc, _ = self._spawn_worker(env)
                if proc is None:
                    raise _WorkerFailure("worker_spawn_failed")
                self._proc = proc
                self._worker_pid = getattr(proc, "pid", None)
            except Exception as exc:  # noqa: BLE001
                code = f"worker_spawn_failed:{type(exc).__name__}"
                self._handle_worker_failure(code)
                attempts += 1
                if attempts > self.max_restarts:
                    self._set_status("unavailable", code)
                    self._write_health()
                    return
                self._set_status("degraded", code, code)
                if self._close_event.wait(min(0.05 * (2 ** attempts), 0.4)):
                    break
                continue
            try:
                stdin = getattr(proc, "stdin", None)
                stdout = getattr(proc, "stdout", None)
                self._stdin = stdin
                if stdin is None or not hasattr(stdin, "write"):
                    raise _WorkerFailure("worker_stdio_unavailable")
                if stdout is not None:
                    threading.Thread(
                        target=self._reader_loop, args=(proc,),
                        name="astra-shadow-reader", daemon=True).start()
                self._write_line(stdin, init_line)
                ready, init_code = self._wait_worker_ready(proc)
                if not ready:
                    code = init_code or "worker_init_timeout"
                    if init_code and self._nonretryable_init(init_code):
                        self._set_status("unavailable", init_code, init_code)
                        self._terminate_proc(proc)
                        self._proc = None
                        self._write_health()
                        return
                    raise _WorkerFailure(code)
                attempts = 0
                with self._lock:
                    self._was_ready = True
                    if self._status != "degraded":
                        self._status = "ready"
                self._write_health()
                while not self._close_event.is_set():
                    frame = self._pop_frame(timeout=0.02)
                    if frame is not None:
                        line = json.dumps({"type": "frame", **frame},
                                          ensure_ascii=False)
                        self._write_line(stdin, line)
                        fid = str(frame.get("frame_id") or "")
                        with self._lock:
                            self._frames_sent += 1
                            self._pending_acks[fid] = bool(frame.get("final"))
                    self._watchdog_check(stdin, proc)
                    if getattr(proc, "poll", lambda: None)() is not None:
                        raise _WorkerFailure("worker_exited")
                self._drain_and_close_worker(stdin, proc)
                break
            except Exception as exc:  # noqa: BLE001
                raw = str(exc) or type(exc).__name__
                code = raw if isinstance(exc, _WorkerFailure) else \
                    f"worker_error:{type(exc).__name__}"
                self._handle_worker_failure(code)
                self._terminate_proc(proc)
                self._proc = None
                self._stdin = None
                if self._close_event.is_set():
                    break
                attempts += 1
                if attempts > self.max_restarts:
                    self._set_status("unavailable", code)
                    self._write_health()
                    return
                with self._lock:
                    self._restarts += 1
                self._set_status("degraded", code, code)
                # 不重放旧帧：清空队列并记丢弃/未 ack 计数
                with self._lock:
                    while self._queue:
                        size, frame = self._queue.popleft()
                        self._queue_bytes -= size
                        self._dropped_frames += 1
                        self._pending_dropped += 1
                        if frame.get("final"):
                            self._final_unsent = True
                            self._close_incomplete = True
                    for fid, is_final in list(self._pending_acks.items()):
                        if len(self._unacked_frames) < 32:
                            self._unacked_frames.append(
                                {"frame_id": fid, "final": bool(is_final),
                                 "reason": "worker_restart_dropped"})
                        if is_final:
                            self._final_unsent = True
                    self._pending_acks.clear()
                if self._close_event.wait(min(0.05 * (2 ** attempts), 0.4)):
                    break
        self._closed = True
        self._write_health()

    def _wait_worker_ready(self, proc) -> tuple[bool, str]:
        deadline = self._now() + self.ready_timeout_ms / 1000.0
        while self._now() < deadline:
            with self._lock:
                if self._status in ("ready", "ready_with_errors"):
                    return True, ""
                init_error = self._init_error_code
            if init_error:
                return False, init_error
            if getattr(proc, "poll", lambda: None)() is not None:
                return False, "worker_exited_before_ready"
            if self._close_event.is_set():
                return False, "closed_before_ready"
            time.sleep(0.003)
        with self._lock:
            self._last_error_code = "worker_init_timeout"
            if "worker_init_timeout" not in self._degraded_reasons:
                self._degraded_reasons.append("worker_init_timeout")
        return False, "worker_init_timeout"

    def _watchdog_check(self, stdin, proc) -> None:
        hb = max(0.02, self.heartbeat_ms / 1000.0)
        now = self._now()
        with self._lock:
            fatal = self._fatal_error
            awaiting = self._awaiting_pong
            last = self._last_activity
        if fatal:
            raise _WorkerFailure(fatal)
        if awaiting is not None:
            if now - awaiting > hb:
                with self._lock:
                    self._watchdog_timeouts += 1
                raise _WorkerFailure("worker_heartbeat_timeout")
            return
        if now - last > hb:
            try:
                self._write_line(stdin, json.dumps({"type": "ping"}))
            except Exception as exc:  # noqa: BLE001
                raise _WorkerFailure("worker_exited") from exc
            with self._lock:
                self._awaiting_pong = now

    def _handle_worker_failure(self, code: str) -> None:
        with self._lock:
            self._last_error_code = code or "worker_failure"
        self._write_health()

    @staticmethod
    def _write_line(stdin, line: str) -> None:
        stdin.write(line + "\n")
        stdin.flush()

    def _reader_loop(self, proc) -> None:
        stdout = getattr(proc, "stdout", None)
        if stdout is None:
            return
        try:
            for raw in stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                self._handle_worker_message(msg)
        except Exception:  # noqa: BLE001
            return
        finally:
            with self._lock:
                if self._status in ("starting",):
                    self._last_error_code = "worker_eof"

    def _handle_worker_message(self, msg: dict) -> None:
        kind = str(msg.get("type") or "")
        changed = False
        with self._lock:
            self._last_activity = self._now()
            if kind == "pong":
                self._awaiting_pong = None
            elif kind == "ack" and msg.get("kind") == "init":
                if msg.get("ok"):
                    if self._status == "starting":
                        self._status = "ready"
                else:
                    code = str(msg.get("error_code") or "worker_init_error")
                    self._init_error_code = code
                    self._status = "degraded"
                    self._last_error_code = code
                    if code not in self._degraded_reasons:
                        self._degraded_reasons.append(code)
                changed = True
            elif kind == "ack" and msg.get("kind") == "frame":
                fid = str(msg.get("frame_id") or "")
                self._pending_acks.pop(fid, None)
                if msg.get("ok") is False:
                    code = str(msg.get("error_code") or "worker_frame_error")
                    self._status = "degraded"
                    self._last_error_code = code
                    self._fatal_error = code
                    if code not in self._degraded_reasons:
                        self._degraded_reasons.append(code)
                elif self._status == "starting":
                    self._status = "ready"
                changed = True
            elif kind == "ack" and msg.get("kind") == "close":
                self._close_ack_received = True
                if msg.get("ok") is False:
                    code = str(msg.get("error_code") or "worker_close_error")
                    self._close_incomplete = True
                    if code not in self._degraded_reasons:
                        self._degraded_reasons.append(code)
                changed = True
            elif kind == "health":
                degraded = msg.get("degraded_reasons") or []
                if degraded:
                    self._status = "degraded"
                    for item in degraded:
                        if item not in self._degraded_reasons:
                            self._degraded_reasons.append(str(item))
                    self._last_error_code = str(
                        msg.get("last_error_code") or self._last_error_code)
                changed = True
        if changed:
            self._write_health()

    def _record_unacked_locked(self, reason: str) -> None:
        for fid, is_final in list(self._pending_acks.items()):
            if len(self._unacked_frames) < 32:
                self._unacked_frames.append({
                    "frame_id": fid, "final": bool(is_final),
                    "reason": reason})
            if is_final:
                self._final_unsent = True
                self._close_incomplete = True
        self._pending_acks.clear()

    def _drain_and_close_worker(self, stdin, proc) -> None:
        deadline = self._now() + 0.12
        if self._close_deadline:
            deadline = min(deadline, self._close_deadline)
        while self._now() < deadline:
            with self._lock:
                if not self._queue:
                    break
                _size, frame = self._queue.popleft()
                self._queue_bytes -= _size
            try:
                self._write_line(stdin, json.dumps(
                    {"type": "frame", **frame}, ensure_ascii=False))
                with self._lock:
                    self._frames_sent += 1
                    fid = str(frame.get("frame_id") or "")
                    self._pending_acks[fid] = bool(frame.get("final"))
            except Exception:  # noqa: BLE001
                with self._lock:
                    self._dropped_frames += 1
                    self._final_unsent = True
                    self._close_incomplete = True
                break
        with self._lock:
            unsent = len(self._queue)
            while self._queue:
                size, frame = self._queue.popleft()
                self._queue_bytes -= size
                self._dropped_frames += 1
                self._pending_dropped += 1
                if frame.get("final"):
                    self._final_unsent = True
                    self._close_incomplete = True
            if unsent:
                self._final_unsent = True
                self._close_incomplete = True
        try:
            self._write_line(stdin, json.dumps(
                {"type": "close", "reason": self._close_reason or "closed"},
                ensure_ascii=False))
        except Exception:  # noqa: BLE001
            self._close_incomplete = True
            self._record_unacked_locked("close_write_failed")
            return
        wait_deadline = self._close_deadline or (self._now() + 0.1)
        while self._now() < wait_deadline:
            with self._lock:
                acked = self._close_ack_received
                pending = dict(self._pending_acks)
            if acked and not pending:
                break
            if getattr(proc, "poll", lambda: None)() is not None:
                break
            time.sleep(0.002)
        with self._lock:
            if not self._close_ack_received:
                self._close_incomplete = True
            if self._pending_acks:
                self._record_unacked_locked("close_unacked")

    def _terminate_proc(self, proc) -> None:
        if proc is None:
            return
        try:
            if getattr(proc, "poll", lambda: 0)() is None:
                try:
                    getattr(proc, "terminate", lambda: None)()
                except Exception:  # noqa: BLE001
                    pass
                deadline = self._now() + 0.05
                while self._now() < deadline:
                    if getattr(proc, "poll", lambda: 0)() is not None:
                        break
                    time.sleep(0.002)
                if getattr(proc, "poll", lambda: 0)() is None:
                    try:
                        getattr(proc, "kill", lambda: None)()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            for stream_name in ("stdin", "stdout", "stderr"):
                stream = getattr(proc, stream_name, None)
                closer = getattr(stream, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:  # noqa: BLE001
                        pass

    def flush(self, timeout: float = 0.2) -> None:
        """有界等待队列清空（父进程仅用于可选收尾，不参与 A 启动/首 tick）。"""
        deadline = self._now() + max(0.0, timeout)
        while self._now() < deadline:
            with self._lock:
                if not self._queue:
                    return
            time.sleep(0.002)

    def close(self, reason: str = "", timeout: float = DEFAULT_CLOSE_TIMEOUT) -> None:
        """非阻塞信号 + 有界等待 worker ack/退出；超时显式标记不完整。"""
        if self._closed:
            self._write_health()
            return
        limit = max(0.0, float(timeout))
        start = time.monotonic()
        self._closing = True
        if reason:
            self._close_reason = str(reason)[:128]
        self._close_deadline = self._now() + limit
        self._close_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=limit)
        with self._lock:
            thread_alive = bool(thread is not None and thread.is_alive())
            need_ack = bool(self._was_ready or self._frames_sent or self._pending_acks)
            if thread_alive or (need_ack and not self._close_ack_received):
                self._close_incomplete = True
            if self._pending_acks:
                self._record_unacked_locked("close_timeout")
            if self._queue:
                self._dropped_frames += len(self._queue)
                if any(bool(f.get("final")) for _, f in self._queue):
                    self._final_unsent = True
                self._close_incomplete = True
                self._queue.clear()
                self._queue_bytes = 0
        proc = self._proc
        if proc is not None:
            still_alive = getattr(proc, "poll", lambda: 0)() is None
            if still_alive:
                try:
                    getattr(proc, "terminate", lambda: None)()
                except Exception:  # noqa: BLE001
                    pass
                remain = max(0.0, limit - (time.monotonic() - start) - 0.01)
                if remain > 0:
                    try:
                        getattr(proc, "wait", lambda timeout=0: None)(timeout=remain)
                    except Exception:  # noqa: BLE001
                        pass
                if getattr(proc, "poll", lambda: 0)() is None:
                    try:
                        getattr(proc, "kill", lambda: None)()
                    except Exception:  # noqa: BLE001
                        pass
                    with self._lock:
                        self._close_incomplete = True
            try:
                if thread is not None:
                    thread.join(timeout=0.03)
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            self._closing = False
            self._closed = True
            self._status = "degraded" if self._close_incomplete else "closed"
            if self._close_incomplete and not self._last_error_code:
                self._last_error_code = "close_incomplete"
        self._write_health()

    # ── 健康/状态 ───────────────────────────────────────────────────────
    def health(self) -> dict:
        with self._lock:
            state = self._status
            closed = bool(getattr(self, "_closed", False))
            close_ack = bool(self._close_ack_received)
            final_incomplete = bool(
                self._close_incomplete or self._final_unsent)
            if closed:
                if state == "closed" and close_ack and not final_incomplete:
                    shutdown_state = "clean"
                else:
                    shutdown_state = "interrupted"
                a_only = False
            elif state == "ready":
                shutdown_state = "running"
                a_only = False
            elif self.enabled:
                shutdown_state = "a_only"
                a_only = True
            else:
                shutdown_state = "unknown"
                a_only = False
            unacked = list(self._unacked_frames)
            for fid, is_final in self._pending_acks.items():
                if len(unacked) < 32:
                    unacked.append({"frame_id": fid, "final": bool(is_final),
                                    "reason": "unacked"})
            return {
                "enabled": True,
                "state": state,
                "status": state,
                "a_only_running": a_only,
                "closed": closed,
                "shutdown_state": shutdown_state,
                "degraded_reasons": list(self._degraded_reasons),
                "last_error_code": self._last_error_code,
                "dropped_frames": self._dropped_frames,
                "frame_gap": bool(self._dropped_frames),
                "last_dropped_as_of": self._last_dropped_as_of,
                "queue_depth": len(self._queue),
                "queue_bytes": self._queue_bytes,
                "frames_sent": self._frames_sent,
                "restarts": self._restarts,
                "watchdog_timeouts": self._watchdog_timeouts,
                "heartbeat_ms": self.heartbeat_ms,
                "pending_acks": len(self._pending_acks),
                "unacked_frames": unacked,
                "close_ack": close_ack,
                "final_unsent": bool(self._final_unsent),
                "final_incomplete": final_incomplete,
                "scope_id": self.scope_id,
                "run_id": self.run_id,
                "account_key": self.account_key,
                "updated_at": _utc_now(),
            }
