"""Cookie 管理 — 雪球 Cookie 链路已退役（仅保留本地弃用墓碑）。

雪球数据源已从运行时移除：K 线/分时统一走 TDX（``tmdx`` / ``easy_tdx``，无需
Cookie），板块走同花顺，批量行情/收盘盘口走腾讯。因此本模块：

- **不打开浏览器、不发起任何网络请求**（playwright 不再被 Cookie 链路使用）；
- **不读取/写入/删除任何 Cookie 文件**（历史 Cookie 文件保留原状，不迁移）；
- **不回显调用方传入的 Cookie 内容**（避免凭据泄露到日志/终端）。

三个 CLI 解析节点（``data cookie-status|cookie-fetch|cookie-set``）作为 parser
覆盖率的**弃用墓碑**保留（78 节点 / 21 顶层命令契约不变），其处理器只打印本地
弃用提示并返回成功，零 I/O。
"""

from __future__ import annotations

# 仅为向后兼容保留：指向历史 Cookie 目录（常量，无 I/O，不做任何创建/清理）。
from dragon_quant.infra.storage.paths import COOKIE_DIR  # noqa: F401

__all__ = ["COOKIE_DIR", "COOKIE_DEPRECATION_MESSAGE", "get_xq", "set_xq", "fetch_xq"]

COOKIE_DEPRECATION_MESSAGE = (
    "⚠️ 雪球 Cookie 已弃用：本系统不再使用雪球数据源，也无需任何 Cookie。\n"
    "   K 线/分时 → TDX（tmdx，无需 Cookie）；板块 → 同花顺；行情 → 腾讯。\n"
    "   该命令仅作为兼容墓碑保留，不会读写 Cookie 文件，也不会访问网络。"
)


def get_xq() -> str:
    """雪球 Cookie（已弃用）：恒返回空串，不读任何文件。"""
    return ""


def set_xq(cookie: str | None = None) -> str:
    """设置雪球 Cookie（已弃用）：不写文件，也不回显传入的凭据。

    返回弃用提示文案，由命令层打印。
    """
    return COOKIE_DEPRECATION_MESSAGE


def fetch_xq() -> str:
    """自动获取雪球 Cookie（已弃用）：不启动浏览器、不访问网络，返回弃用提示。"""
    return COOKIE_DEPRECATION_MESSAGE
