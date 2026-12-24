"""数据目录进程级互斥（flock / msvcrt）——标准库原语，无业务依赖。

由 ``research.experiments`` 与 ``sim_trade`` 共用；``process_lock`` 在数据目录
中按路径排他，异常与退出自动释放。``LockBusy`` 是冲突异常的基类，调用方可用
其判断「已有进程在跑」。
"""

from __future__ import annotations

import contextlib
from pathlib import Path

try:  # POSIX
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None
try:  # Windows
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None


class LockBusy(RuntimeError):
    """已有进程持有该数据目录锁。"""


@contextlib.contextmanager
def process_lock(path: Path, *, busy_error: type[Exception] = LockBusy,
                 busy_message: str | None = None):
    """数据目录中的进程级互斥（flock / msvcrt）；异常与退出自动释放。

    ``busy_error`` 供既有调用方保留其原有异常类型（如 ``ExperimentBusy``）；
    默认 ``LockBusy``。``busy_message`` 非空时覆盖默认报错文案。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if _fcntl is not None:
            try:
                _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except OSError as exc:
                raise busy_error(busy_message or "已有进程在运行，请稍后再试") from exc
        elif _msvcrt is not None:  # pragma: no cover - Windows
            try:
                _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise busy_error(busy_message or "已有进程在运行，请稍后再试") from exc
        else:  # pragma: no cover - 无可用原语
            raise busy_error(busy_message or "当前平台不支持进程锁")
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
