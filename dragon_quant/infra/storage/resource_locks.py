"""共享资源锁门面（Facade）：统一资源键、固定锁序、有界等待与诊断。

设计模式：
- **门面（Facade）**：所有业务模块只经 ``resource_lock`` / ``locked_resource``
  获取共享数据锁，不直接操作 flock/msvcrt，也不各自拼锁路径；
- **上下文管理器（Context Manager）**：进入即按实际存储根 + 资源 + 标识加锁，
  退出只释放本次成功获取的句柄；业务体异常原样向上抛出；
- **SingleFlight 协作**：调用方在锁内复查已完成批次（auction）或读状态后写
  （信号账本/续算），等待者复用成功结果而不重复采集。

资源键边界（见 docs/solutions/2026-12-25-cli-resource-locks.md）：
- ``auction_v2``：<date> 集合竞价原始资产 + 快照 + 批次证据；
- ``prep``：<date> 盘后复盘资产/快照/日K回填；
- ``factor``：<date|static|fin:partition> 因子构建/恢复；
- ``dragons``：<source>:<date> 主库龙头 + assets.db 镜像；
- ``signal_ledger``：旧 buy/sell/cycle 信号账本（全局）；
- ``config``：sim-trade 配置文件读-改-写；
- ``review_account_run``：<run_id> 增量续算与删除（立即 busy）；
- ``bs_eval``：bs_* 两表写入（CLI/Web 共用）；
- ``scan``：<date>:<source> 扫描实时写；
- ``derived_guard``：purge-derived 排他 / 派生写共享（读-写锁语义）。

固定锁序（数值越小越先获取）：derived_guard < config < auction_v2 <
prep_input < prep < dragons < signal_ledger < factor < scan < bs_eval <
review_account_run。
同一线程重复获取同一资源键为可重入；跨线程/跨进程仍互斥。违反锁序抛
``LockOrderError``，避免重复获取/交叉获取死锁。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import socket
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

from dragon_quant.infra.clock import now as clock_now
from dragon_quant.infra.storage import lock as _lock
from dragon_quant.infra.storage.lock import LockBusy, LockCancelled

# 等待预算（秒）；调用方可显式传入 timeout/immediate 覆盖。
WAIT_BUDGETS = {
    "auction_v2": 60.0,
    "prep": 180.0,
    "factor": 120.0,
    "scan": 120.0,
    "dragons": 120.0,
    "signal_ledger": 10.0,
    "config": 5.0,
    "review_account_run": 0.0,
    "bs_eval": 120.0,
    "derived_guard": 180.0,
    "prep_input": 180.0,
}

# 固定锁序。
LOCK_ORDER = {
    "derived_guard": 10,
    "config": 20,
    "auction_v2": 30,
    "prep_input": 35,
    "prep": 40,
    "dragons": 50,
    "signal_ledger": 60,
    "factor": 70,
    "scan": 80,
    "bs_eval": 90,
    "review_account_run": 100,
}

_CANCEL: ContextVar = ContextVar("dq_resource_lock_cancel", default=None)
_HELD = threading.local()

_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class ResourceLockBusy(LockBusy):
    """共享资源锁等待超时/立即忙；带可脱敏结构化诊断。"""

    def __init__(self, message: str, *, resource: str, identifier: str,
                 root: str, timeout_s: float, waited_s: float,
                 lock_path: str, owner: dict | None = None):
        super().__init__(message)
        self.resource = resource
        self.identifier = identifier
        self.root = root
        self.timeout_s = timeout_s
        self.waited_s = waited_s
        self.lock_path = lock_path
        self.owner = owner or {}

    def as_dict(self) -> dict:
        return {
            "error_type": "lock_busy",
            "resource": self.resource,
            "identifier": self.identifier,
            "root": self.root,
            "timeout_s": self.timeout_s,
            "waited_s": round(self.waited_s, 3),
            "owner": dict(self.owner),
            "message": str(self),
        }


class LockOrderError(RuntimeError):
    """同一线程按非固定顺序嵌套获取不同资源锁。"""


class ResourceLockCancelled(LockCancelled):
    """等待共享资源锁时被协作取消。"""

    def __init__(self, resource: str, identifier: str):
        super().__init__(f"等待资源锁已取消：{resource}:{identifier}")
        self.resource = resource
        self.identifier = identifier


def resolve_root(root=None) -> Path:
    """规范化实际存储根目录（符号链接/相对路径/.. 别名归一）。"""
    if root is None:
        from dragon_quant.infra.storage import paths as storage_paths

        root = storage_paths.DATA_DIR
    return Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(root)))))


def _safe_component(text: str) -> str:
    value = _SAFE_RE.sub("_", str(text or "default")).strip("_") or "default"
    if len(value) > 120:
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
        value = f"{value[:80]}_{digest}"
    return value


def lock_path_for(resource: str, identifier: str = "", *, root=None) -> Path:
    """稳定锁文件路径：``<实际根>/locks/<resource>__<identifier>.lock``。"""
    base = resolve_root(root)
    rid = str(identifier or "global")
    return base / "locks" / f"{_safe_component(resource)}__{_safe_component(rid)}.lock"


def _cancellation_checker(cancel=None):
    if cancel is not None:
        return cancel
    return _CANCEL.get()


def is_cancelled(cancel=None) -> bool:
    source = _cancellation_checker(cancel)
    if source is None:
        return False
    checker = getattr(source, "is_set", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            return False
    if callable(source):
        try:
            return bool(source())
        except Exception:
            return False
    return bool(source)


@contextlib.contextmanager
def cancellation_scope(cancel):
    """把协作取消信号（Event/可调用）绑定到当前上下文，供深层锁等待复用。"""
    token = _CANCEL.set(cancel)
    try:
        yield
    finally:
        _CANCEL.reset(token)


def _held_map() -> dict:
    held = getattr(_HELD, "keys", None)
    if held is None:
        held = {}
        _HELD.keys = held
    return held


def _sanitize_owner(raw: dict) -> dict:
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key in ("pid", "hostname", "started_at", "resource", "identifier"):
        value = raw.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        text = str(value)
        if len(text) > 160:
            text = text[:160]
        result[key] = text
    return result


def _read_owner(lock_path: Path) -> dict:
    blob = _lock.read_owner(lock_path)
    if not blob:
        return {}
    try:
        data = json.loads(blob.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        return {}
    return _sanitize_owner(data)


def _busy_message(resource: str, identifier: str, timeout_s: float,
                  waited_s: float, owner: dict) -> str:
    parts = [f"资源锁忙：{resource}:{identifier}",
             f"等待 {waited_s:.1f}s/{timeout_s:g}s"]
    if owner:
        who = []
        if owner.get("pid"):
            who.append(f"pid={owner['pid']}")
        if owner.get("hostname"):
            who.append(f"host={owner['hostname']}")
        if owner.get("started_at"):
            who.append(f"started={owner['started_at']}")
        if who:
            parts.append("持有者 " + " ".join(who))
    return "（" + "，".join(parts) + "）"


def _check_order(resource: str, identifier: str, root: str) -> None:
    held = _held_map()
    priority = LOCK_ORDER.get(resource, 50)
    current_key = (root, resource, identifier)
    for key, entry in held.items():
        if key == current_key:
            continue
        other_priority = LOCK_ORDER.get(key[1], 50)
        if other_priority > priority:
            raise LockOrderError(
                f"违反固定锁序：已持有 {key[1]}:{key[2]}（{other_priority}），"
                f"不得再获取更低序 {resource}:{identifier}（{priority}）")


@contextlib.contextmanager
def resource_lock(resource: str, identifier: str = "", *, root=None,
                  timeout: float | None = None, shared: bool = False,
                  cancel=None, immediate: bool = False,
                  busy_error: type[Exception] = ResourceLockBusy,
                  lock_dir: str = "locks"):
    """按实际存储根 + 规范化资源键 + 日期/对象 ID 获取有界等待锁。

    - ``timeout=None`` 使用 ``WAIT_BUDGETS[resource]``；``immediate=True`` 或
      ``timeout<=0`` 只尝试一次（用于续算立即 busy）；
    - ``shared=True`` 请求共享读锁（POSIX flock；Windows 降级独占）；
    - ``cancel`` 可为 Event/可调用；也可由 ``cancellation_scope`` 绑定；
    - 竞争超时抛 ``busy_error``（默认 ``ResourceLockBusy``，结构化可诊断）；
      真实 I/O 错误原样抛出；业务体异常原样传播且锁必然释放。
    """
    root_path = resolve_root(root)
    identifier = str(identifier or "global")
    safe_id = _safe_component(identifier)
    resource_name = str(resource or "resource")
    lock_path = root_path / lock_dir / f"{_safe_component(resource_name)}__{safe_id}.lock"
    root_text = str(root_path)

    # 同线程同键重入：共享/独占模式必须一致，计数管理，避免重复获取死锁。
    held = _held_map()
    key = (root_text, resource_name, identifier)
    existing = held.get(key)
    if existing is not None:
        if bool(existing.get("shared")) != bool(shared):
            raise LockOrderError(
                f"同一线程重复获取资源锁模式冲突：{resource_name}:{identifier}")
        existing["count"] += 1
        try:
            yield existing.get("handle")
        finally:
            existing["count"] -= 1
            if existing["count"] <= 0:
                held.pop(key, None)
        return

    _check_order(resource_name, identifier, root_text)

    budget = WAIT_BUDGETS.get(resource_name, 120.0) if timeout is None else timeout
    try:
        budget_s = float(budget)
    except (TypeError, ValueError):
        budget_s = 0.0
    if immediate:
        budget_s = 0.0
    if shared and not _lock.supports_shared():
        shared_effective = False
    else:
        shared_effective = bool(shared)

    start = time.monotonic()
    deadline = start + max(0.0, budget_s)
    handle = None
    acquired = False
    last_error: OSError | None = None
    while True:
        if is_cancelled(cancel):
            raise ResourceLockCancelled(resource_name, identifier)
        try:
            handle = _lock.open_lock_file(lock_path)
        except OSError:
            raise
        try:
            acquired = _lock.try_lock(handle, shared=shared_effective)
        except RuntimeError:
            handle.close()
            raise
        except OSError as exc:  # 清单中只有竞争 errno 已在底层转 False
            handle.close()
            raise exc
        if acquired:
            break
        handle.close()
        handle = None
        waited = time.monotonic() - start
        if budget_s <= 0.0 or time.monotonic() >= deadline:
            owner = _read_owner(lock_path)
            message = _busy_message(resource_name, identifier, budget_s,
                                    max(waited, 0.0), owner)
            if busy_error is ResourceLockBusy:
                raise ResourceLockBusy(
                    message, resource=resource_name, identifier=identifier,
                    root=root_text, timeout_s=budget_s, waited_s=waited,
                    lock_path=str(lock_path), owner=owner)
            try:
                raise busy_error(message)
            except TypeError:
                raise busy_error() from None
        # 协作式睡眠：短间隔检查取消，指数退避到 50ms。
        sleep_for = min(0.05, max(0.005, 0.005 * (1 + waited * 4)))
        remaining = max(0.0, deadline - time.monotonic())
        time.sleep(min(sleep_for, remaining) if remaining > 0 else 0.0)

    waited_total = time.monotonic() - start
    try:
        if not shared_effective:
            owner_info = {
                "pid": os.getpid(),
                "hostname": socket.gethostname(),
                "started_at": clock_now(timezone.utc).isoformat(timespec="seconds"),
                "resource": resource_name,
                "identifier": identifier,
            }
            _lock.write_owner(
                handle,
                json.dumps(owner_info, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            )
        held[key] = {"count": 1, "shared": shared_effective, "handle": handle,
                     "waited_s": waited_total}
        yield handle
    finally:
        held.pop(key, None)
        try:
            _lock.unlock_handle(handle, shared=shared_effective)
        finally:
            handle.close()


@contextlib.contextmanager
def multiple_resource_locks(specs, *, root=None, timeout=None, cancel=None,
                            immediate: bool = False):
    """按固定锁序依次获取多个资源锁；``specs`` 为 (resource, identifier, shared)。

    排序后逐个进入（``ExitStack``），任一失败逆序释放已获取锁；业务体异常原样
    传播。调用方应优先使用本函数而非手工嵌套，确保全进程锁序一致。
    """
    normalized = []
    for item in specs:
        if isinstance(item, dict):
            resource = str(item.get("resource") or "")
            identifier = str(item.get("identifier") or "global")
            shared = bool(item.get("shared", False))
            item_timeout = item.get("timeout")
        else:
            parts = list(item)
            resource = str(parts[0]) if parts else ""
            identifier = str(parts[1]) if len(parts) > 1 and parts[1] is not None else "global"
            shared = bool(parts[2]) if len(parts) > 2 else False
            item_timeout = parts[3] if len(parts) > 3 else None
        normalized.append((LOCK_ORDER.get(resource, 50), resource, identifier,
                           shared, item_timeout))
    normalized.sort(key=lambda row: (row[0], row[1], row[2]))
    with contextlib.ExitStack() as stack:
        for _priority, resource, identifier, shared, item_timeout in normalized:
            stack.enter_context(resource_lock(
                resource, identifier, root=root,
                timeout=timeout if item_timeout is None else item_timeout,
                shared=shared, cancel=cancel, immediate=immediate))
        yield


def lock_busy_payload(exc: BaseException) -> dict:
    """CLI/Web 统一 busy 错误载荷（结构化、无凭据）。"""
    if isinstance(exc, LockBusy):
        if hasattr(exc, "as_dict") and callable(exc.as_dict):
            data = exc.as_dict()
        else:
            data = {"error_type": "lock_busy", "message": str(exc)}
        data.setdefault("error_type", "lock_busy")
        data.setdefault("message", str(exc))
        return data
    return {"error_type": type(exc).__name__, "message": str(exc)}


__all__ = [
    "LOCK_ORDER",
    "WAIT_BUDGETS",
    "LockBusy",
    "LockCancelled",
    "LockOrderError",
    "ResourceLockBusy",
    "ResourceLockCancelled",
    "cancellation_scope",
    "is_cancelled",
    "lock_busy_payload",
    "lock_path_for",
    "multiple_resource_locks",
    "resolve_root",
    "resource_lock",
]
