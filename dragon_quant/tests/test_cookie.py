"""Cookie 库测试（``dragon_quant.infra.provider.cookie``）。

雪球链路已退役，本模块现在只验证**弃用墓碑契约**：三个历史 helper 保持可导入，
但必须零 I/O（不读/写 Cookie 文件、不启浏览器、不访问网络），且 ``set_xq``
绝不回显调用方传入的凭据。历史 Cookie 文件按原样保留，不迁移、不删除。
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dragon_quant.infra.provider import cookie as cookie_module
from dragon_quant.infra.provider.cookie import (
    COOKIE_DEPRECATION_MESSAGE,
    fetch_xq,
    get_xq,
    set_xq,
)


class TestCookieDeprecationTombstone(unittest.TestCase):

    def test_get_xq_returns_empty_without_reading_any_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "xueqiu"
            legacy.write_text("xq_a_token=secret", encoding="utf-8")
            with mock.patch.object(cookie_module, "COOKIE_DIR", Path(tmp)), \
                    mock.patch.object(Path, "read_text",
                                      side_effect=AssertionError("不得读取 Cookie 文件")), \
                    mock.patch.object(Path, "open",
                                      side_effect=AssertionError("不得打开 Cookie 文件")):
                self.assertEqual(get_xq(), "")
            # 历史文件未被改动
            self.assertEqual(legacy.read_text(encoding="utf-8"),
                             "xq_a_token=secret")

    def test_set_xq_never_writes_and_never_echoes_the_credential(self):
        secret = "xq_a_token=super-secret; u=42"
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cookie_module, "COOKIE_DIR", Path(tmp)), \
                    mock.patch.object(Path, "write_text",
                                      side_effect=AssertionError("不得写 Cookie 文件")), \
                    mock.patch.object(Path, "mkdir",
                                      side_effect=AssertionError("不得创建 Cookie 目录")):
                message = set_xq(secret)
        self.assertEqual(message, COOKIE_DEPRECATION_MESSAGE)
        self.assertNotIn("super-secret", message)
        self.assertNotIn("xq_a_token", message)
        self.assertNotIn(str(tmp), message)

    def test_fetch_xq_opens_no_browser_and_no_network(self):
        with mock.patch("playwright.sync_api.sync_playwright",
                        side_effect=AssertionError("不得启动浏览器")), \
                mock.patch("subprocess.run",
                           side_effect=AssertionError("不得下载浏览器内核")), \
                mock.patch("urllib.request.urlopen",
                           side_effect=AssertionError("不得访问网络")):
            message = fetch_xq()
        self.assertEqual(message, COOKIE_DEPRECATION_MESSAGE)

    def test_message_states_no_cookie_is_required(self):
        self.assertIn("弃用", COOKIE_DEPRECATION_MESSAGE)
        self.assertIn("无需任何 Cookie", COOKIE_DEPRECATION_MESSAGE)


if __name__ == "__main__":
    unittest.main()
