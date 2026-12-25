"""数据目录进程级互斥（flock / msvcrt）——标准库原语，无业务依赖。

本模块只提供最低层文件锁原语：
- :func:`process_lock`：既有调用方的无等待进程锁（``research.experiments`` /
  ``sim_trade`` 账户运行锁），签名、异常类型与报错文案保持不变；
- 供 :mod:`dragon_quant.infra.storage.resource_locks` 复用的 ``_open_lock_file``
  / ``_try_lock`` / ``_unlock_handle``。

约束：
- 竞争（EACCES/EAGAIN/EWOULDBLOCK/EDEADLK）才映射为 ``busy_error``；权限、磁盘等
  真正的 I/O 错误原样抛出，绝不冒充竞争；
- 只有成功获取的句柄才执行 unlock（失败路径仅关闭句柄）；
- 锁文件由调用方决定是否保留；``process_lock`` 保持原有行为（不删除文件）。
"""

from __future__ import annotations

import contextlib
import errno
import io
from pathlib import Path

try:  # POSIX
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None
try:  # Windows
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None


_BUSY_ERRNOS = frozenset(
    value for value in (
        errno.EACCES,
        errno.EAGAIN,
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EDEADLK", None),
    ) if value is not None
)


class LockBusy(RuntimeError):
    """已有进程持有该数据目录锁。"""

    def as_dict(self) -> dict:
        return {"error_type": "lock_busy", "message": str(self)}


class LockCancelled(RuntimeError):
    """等待锁期间收到协作取消信号。"""


def supports_shared() -> bool:
    """当前平台是否支持共享读锁（POSIX flock LOCK_SH）。"""
    return _fcntl is not None


def open_lock_file(path: Path):
    """打开（必要时惰性创建父目录）锁文件，返回二进制读写句柄。

    ``OSError``（权限/磁盘/路径非法）原样向上抛出。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return open(path, "a+b")


def try_lock(handle, *, shared: bool = False) -> bool:
    """非阻塞尝试加锁：成功 True，竞争 False；真实 I/O 错误原样抛出。"""
    if _fcntl is not None:
        operation = (_fcntl.LOCK_SH if shared else _fcntl.LOCK_EX) | _fcntl.LOCK_NB
        try:
            _fcntl.flock(handle.fileno(), operation)
            return True
        except OSError as exc:
            if exc.errno in _BUSY_ERRNOS:
                return False
            raise
    if _msvcrt is not None:  # pragma: no cover - Windows
        # Windows msvcrt 无共享锁；共享请求降级为独占（保守串行）。
        # 锁定区从文件当前位置起算，必须先归零；空文件先补 1 字节避免锁定失败。
        try:
            handle.seek(0)
            if not handle.read(1):
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno in _BUSY_ERRNOS:
                return False
            raise
    raise RuntimeError("当前平台不支持进程锁")  # pragma: no cover


def unlock_handle(handle, *, shared: bool = False) -> None:
    """释放已成功获取的句柄（失败不抛出，调用方保证 only-acquired）。"""
    try:
        if _fcntl is not None:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
        elif _msvcrt is not None:  # pragma: no cover - Windows
            try:
                handle.seek(0)
                _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
    except OSError:
        pass


def write_owner(handle, payload_bytes: bytes) -> None:
    """在持有独占锁期间写入持有者诊断元数据（不改变文件路径/不删除）。"""
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(payload_bytes)
        handle.flush()
    except OSError:
        # 元数据只用于 busy 诊断；写失败不改变锁本身是否已持有的事实。
        try:
            handle.seek(0, io.SEEK_END)
        except OSError:
            pass


def read_owner(path: Path) -> bytes:
    """尽力读取锁文件中的持有者元数据；任何 I/O 错误返回空字节。"""
    try:
        with open(Path(path), "rb") as handle:
            return handle.read(4096)
    except OSError:
        return b""


@contextlib.contextmanager
def process_lock(path: Path, *, busy_error: type[Exception] = LockBusy,
                 busy_message: str | None = None):
    """数据目录中的进程级互斥（flock / msvcrt）；异常与退出自动释放。

    ``busy_error`` 供既有调用方保留其原有异常类型（如 ``ExperimentBusy``）；
    默认 ``LockBusy``。``busy_message`` 非空时覆盖默认报错文案。

    兼容约束：保持无等待语义；仅竞争映射为 ``busy_error``。真实 I/O 错误
    原样抛出；只有成功获取的句柄才执行 unlock。
    """
    path = Path(path)
    handle = open_lock_file(path)
    acquired = False
    try:
        try:
            acquired = try_lock(handle, shared=False)
        except RuntimeError:  # pragma: no cover - 无可用原语
            raise busy_error(busy_message or "当前平台不支持进程锁") from None
        if not acquired:
            raise busy_error(busy_message or "已有进程在运行，请稍后再试")
        yield
    finally:
        try:
            if acquired:
                unlock_handle(handle, shared=False)
        finally:
            handle.close()
