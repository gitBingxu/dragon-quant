"""
tests for provider pure functions:
  tdx:        _resolve / _is_index / _adjust_name
  tencent:    _gtimg_codes, _parse_gtimg_quote
"""
import unittest
from dragon_quant.infra.provider.tdx import _adjust_name, _is_index, _resolve
from dragon_quant.infra.provider.tencent import _gtimg_codes, _parse_gtimg_quote


class TestTdxSymbolResolution(unittest.TestCase):
    """指数别名与个股代码必须可区分（``SH000001`` 是指数，``000001`` 是平安银行）。"""

    def test_explicit_index_alias(self):
        self.assertEqual(_resolve("SH000001"), (1, "999999"))

    def test_bare_code_stays_a_stock(self):
        self.assertEqual(_resolve("000001"), (0, "000001"))

    def test_is_index_detects_index_families(self):
        self.assertTrue(_is_index("SH000001"))
        self.assertTrue(_is_index("999999"))
        self.assertTrue(_is_index("399001"))
        self.assertTrue(_is_index("881167"))
        self.assertFalse(_is_index("000001"))    # 平安银行（个股）
        self.assertFalse(_is_index("600519"))


class TestTdxExplicitMarketPrefix(unittest.TestCase):
    """显式市场前缀必须优先于数字启发式（迁移前雪球 ``_symbol`` 保留前缀）。"""

    def test_explicit_shanghai_index_codes(self):
        # 上证的 000xxx 是**指数**（沪深300/上证50/中证500 等），不是深市个股。
        self.assertEqual(_resolve("SH000300"), (1, "000300"))
        self.assertEqual(_resolve("SH000016"), (1, "000016"))
        self.assertEqual(_resolve("SH000905"), (1, "000905"))

    def test_index_alias_is_preserved(self):
        self.assertEqual(_resolve("SH000001"), (1, "999999"))

    def test_explicit_prefixed_stocks_and_sz_index(self):
        self.assertEqual(_resolve("SH600519"), (1, "600519"))
        self.assertEqual(_resolve("SZ000001"), (0, "000001"))
        self.assertEqual(_resolve("SZ399001"), (0, "399001"))
        self.assertEqual(_resolve("BJ830799"), (2, "830799"))

    def test_bare_codes_keep_digit_heuristics(self):
        self.assertEqual(_resolve("000001"), (0, "000001"))   # 平安银行
        self.assertEqual(_resolve("600519"), (1, "600519"))
        self.assertEqual(_resolve("300750"), (0, "300750"))
        self.assertEqual(_resolve("830799"), (2, "830799"))
        # 裸 000300 仍是数字启发式的深市代码（只认显式前缀改写市场）
        self.assertEqual(_resolve("000300"), (0, "000300"))

    def test_is_index_recognizes_explicit_shanghai_000_indexes(self):
        for code in ("SH000001", "SH000300", "SH000016", "SH000905",
                     "SZ399001", "399001", "881167"):
            with self.subTest(code=code):
                self.assertTrue(_is_index(code))

    def test_is_index_rejects_stocks_and_bare_ambiguous_codes(self):
        for code in ("000001", "SZ000001", "600519", "300750", "688981",
                     "BJ830799", "830799"):
            with self.subTest(code=code):
                self.assertFalse(_is_index(code))


class TestTdxAdjustMapping(unittest.TestCase):
    """对外 fq_type（normal/before/after）→ easy_tdx.Adjust 属性名。"""

    def test_explicit_modes(self):
        self.assertEqual(_adjust_name("normal"), "NONE")
        self.assertEqual(_adjust_name("before"), "QFQ")
        self.assertEqual(_adjust_name("after"), "HFQ")

    def test_omitted_keeps_historical_qfq(self):
        self.assertEqual(_adjust_name(None), "QFQ")

    def test_unknown_mode_is_rejected(self):
        for bad in ("", "qfq", "NONE", "adjusted", "normal "[:-1] + "x"):
            with self.assertRaises(ValueError):
                _adjust_name(bad)


class TestGtimgCodes(unittest.TestCase):

    def test_shanghai(self):
        self.assertEqual(_gtimg_codes(["600519"]), "sh600519")

    def test_shenzhen(self):
        self.assertEqual(_gtimg_codes(["000001"]), "sz000001")

    def test_mixed(self):
        result = _gtimg_codes(["600519", "000001", "002031"])
        self.assertEqual(result, "sh600519,sz000001,sz002031")

    def test_star_board(self):
        result = _gtimg_codes(["688981"])
        self.assertEqual(result, "sh688981")


class TestParseGtimgQuote(unittest.TestCase):

    def test_valid_line(self):
        fields = ["0"] * 52
        fields[1] = "茅台"
        fields[2] = "600519"
        fields[3] = "1800.0"
        fields[4] = "1790.0"
        fields[5] = "1795.0"
        fields[31] = "10.5"
        fields[32] = "0.56"
        fields[33] = "1810.0"
        fields[34] = "1785.0"
        fields[36] = "1000000"
        fields[37] = "1800000000"
        fields[38] = "0.5"
        fields[39] = "35.5"
        fields[43] = "1.4"
        fields[44] = "20.0"
        fields[45] = "22.0"
        fields[47] = "1970.0"
        fields[48] = "1610.0"
        fields[49] = "0.8"
        fields[51] = "1798.0"
        line = "~".join(fields)
        q = _parse_gtimg_quote(line)
        self.assertIsNotNone(q)
        self.assertEqual(q.code, "600519")
        self.assertEqual(q.price, 1800.0)

    def test_short_line(self):
        q = _parse_gtimg_quote("~0~")
        self.assertIsNone(q)

    def test_bad_float(self):
        fields = ["0"] * 52
        fields[3] = "bad"
        line = "~".join(fields)
        q = _parse_gtimg_quote(line)
        self.assertIsNone(q)


if __name__ == "__main__":
    unittest.main()
