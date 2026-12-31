"""
通达信 TDX Provider — 首选数据链路（tmdx / easy_tdx，TCP 协议，无 Cookie 无反爬）

设计要点（见 providers/TDX_PROVIDER_技术方案.md）：
  - 惰性依赖：easy_tdx（tmdx 包）是默认依赖，随 `pip install dragon-quant`
    自动安装，导入放在首次调用
    （避免 import 开销，并在缺失时优雅降级返回空/None，由 orchestrator 回退到
    老链路兜底）。缺失时的控制台提示见 `warn_if_unavailable()`。
  - 连接模型：单个共享 ``MacClient``（MAC 拓展行情，含板块/复权K线/换手市值PE），
    内部 ``threading.Lock`` 串行化所有调用。注意 ``MacClient._reconnect()`` 会整体
    替换 ``self._conn``，因此「同一时刻仅一个线程调用」是正确性要求——本 provider
    用锁保证，不依赖外部 RateLimiter 是否串行。
  - 数据转换：DataFrame(dict records) → KBar/Quote/StockInfo/SectorPerformance，
    集中在模块级纯函数，便于不装 easy_tdx 也能单测。
  - 指数代码映射：``SH000001``(上证指数) → TDX ``999999``；``000001`` 仍是平安银行。
  - 板块口径：用通达信自有的行业板块(BoardType.HY, 881xxx)，与同花顺非同一分类
    （口径差异由主/备链路 fallback 承担，本方案不做统一）。

字段单位（实现期需用已知样本核对的点，见 §7.8）：
  - K 线 KBar volume=股、amount=元（以 `_turnover_pct` 实测 2026-12-19 交叉核对为准，
    日线/5分钟/1分钟共用 `_convert_kbars`）；盘口/逐笔等其它接口字段沿用各自协议单位，
    不据此全局重分类
  - total_shares/float_shares：万股（据 bitmap 注释）；市值据此 ×1e4×price 推算
  - 涨跌幅 pct 无直接字段，由 close/pre_close 现算
"""

import importlib.util
import math
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from dragon_quant.infra import clock
from dragon_quant.infra.models import KBar, Quote, SectorPerformance, StockInfo
from dragon_quant.infra.provider.base import StockProvider

# A 股日 K 日期归属（固定 +08:00，中国无夏令时；不用本地时区，避免 CI 漂移）。
_CST = timezone(timedelta(hours=8))

# ─── 惰性依赖 ──────────────────────────────────────────────────────────────

@dataclass
class HistoricalFetchResult:
    """真实历史行情完整响应 + 显式状态（供账户命名缓存消费）。

    ``status``: ``ok``（成功且非空）/ ``empty``（成功但空响应）/ ``error``
    （传输、解析或依赖不可用）。旧公开方法（``get_kline`` /
    ``get_5min_kline_for``）仍保留原来的 ``[]`` 兼容语义，本结构只给新接口。
    ``requested_count`` 是逻辑上的单次请求根数；SDK 内部按页拉取的页数不在
    此处统计。
    """

    status: str
    bars: list[KBar] = field(default_factory=list)
    error: Optional[str] = None
    requested_count: int = 0
    earliest_requested_day: Optional[str] = None
    end_date: Optional[str] = None
    fetch_date: Optional[str] = None


class _TdxUnavailable(RuntimeError):
    """easy_tdx 或 MacClient 不可用（旧公开方法静默返回 []，不记失败日志）。"""


_easytdx: Any = None  # easy_tdx 模块；False=已尝试但不可用


def _import_easytdx() -> Any:
    """惰性导入 easy_tdx（tmdx 默认依赖）。缺失时返回 None 触发兜底回退。"""
    global _easytdx
    if _easytdx is None:
        try:
            import easy_tdx
            _easytdx = easy_tdx
        except ImportError:
            _easytdx = False
    return _easytdx or None


def is_available() -> bool:
    """easy_tdx 是否可用（缺失时主链路静默降级、不记回退事件）。"""
    return _import_easytdx() is not None


def _easy_tdx_installed() -> bool:
    """easy_tdx 是否已安装（find_spec 仅探测模块存在性，零 import 开销、无副作用）。

    注意：探测的是「模块可被找到」而非「可成功导入」——tmdx 已装但其依赖（如
    pandas）损坏时这里仍返回 True，主链路真实可用性由 `is_available()` 的完整
    import 兜底判断。此取舍用零开销换取「每次命令都探测」的可行性。
    """
    try:
        return importlib.util.find_spec("easy_tdx") is not None
    except (ImportError, AttributeError, ValueError):
        return False


def warn_if_unavailable() -> None:
    """easy_tdx（tmdx）缺失时向 stderr 打印提示，供 cli.main() 对所有命令调用。

    每次 CLI 命令都会调用，故用 find_spec 探测而非 is_available() 的完整 import，
    避免命令入口背上 easy_tdx（及 pandas）的 import 开销。
    """
    if _easy_tdx_installed():
        return
    advice = "请执行 `pip install tmdx`（或 `pip install dragon-quant`）补装。"
    print(
        "⚠️ 未安装 tmdx（通达信 TDX 首选数据链路），tdx 主链路不可用时将回退到同花顺/腾讯老链路。\n"
        f"【建议】{advice}\n"
        "【注意】review-account / buy / sell 等命令的 K 线/分时依赖 tmdx，建议提前安装。",
        file=sys.stderr,
    )


# 仓库指数别名 → TDX 代码（上证指数 SH000001 → 999999；000001 是平安银行不映射）
_INDEX_ALIAS = {"SH000001": "999999"}

# 指数代码前缀（无公司行为，复权一律 NONE）：上证系列 / 行业+概念板块指数 / 深证系列
_INDEX_PREFIXES = ("999", "880", "881", "399")

# 显式市场前缀 → easy_tdx.Market（SH=1 / SZ=0 / BJ=2）。显式前缀优先于数字启发式：
# 迁移前雪球 ``_symbol()`` 原样保留 ``SH``/``SZ`` 前缀，迁移后必须继续尊重调用方声明，
# 否则 ``SH000300``（沪深300）会被数字启发式误判成深市个股 000300。
_EXPLICIT_MARKET = {"SH": 1, "SZ": 0, "BJ": 2}

# ─── 复权口径（对外 fq_type 与 TDX Adjust 的映射）────────────────────────────
# 对外沿用既有 ``fq_type`` 词汇（normal/before/after = 不复权/前复权/后复权），
# 内部映射到 easy_tdx.Adjust 属性名。省略 fq_type 时保持历史 TDX 前复权行为，
# 避免 scan / data kline 等存量调用口径漂移。
_FQ_DEFAULT = "QFQ"
_FQ_BY_TYPE = {"normal": "NONE", "before": "QFQ", "after": "HFQ"}

# 5 分钟 bar 的毫秒跨度（bar 时间对齐与窗口计算共用）
_BAR_5MIN_MS = 300_000

# 5 分钟历史单次最多请求根数：约 250 个交易日，防止无界分页/无界回溯。
# 2026-12-27 实测 TDX 返回 12000 根完整历史；仍按目标日期计算实际请求量。
_MAX_5MIN_BARS = 12000
_MIN_1_BAR_COUNT = 240
_MIN_1_PAGE_SIZE = 700
_MIN_1_MAX_REQUESTS = 6
_MIN_1_MAX_OFFSET = 200_000

# 板块维度 → easy_tdx.BoardType 属性名（运行时从 et.BoardType 取，避免导入期依赖）
_BOARD_TYPE_BY_CATEGORY = {"hy": "HY", "gn": "GN", "dq": "DQ"}

# ─── 代码/市场解析 ──────────────────────────────────────────────────────────


def _market_of(code: str) -> int:
    """6 位代码 → 市场 int（对齐 easy_tdx.Market：SH=1 / SZ=0 / BJ=2）。"""
    c = code.upper()
    if c.startswith(("SH", "SZ", "BJ")):
        c = c[2:]
    if len(c) != 6:
        return 1  # 默认 SH
    if c.startswith(("881", "880", "999")):
        return 1  # SH：行业/概念板块指数、上证指数系列
    if c.startswith("399"):
        return 0  # SZ：深证指数系列
    if c.startswith(("920", "8")):
        return 2  # BJ
    if c.startswith("6"):
        return 1  # SH
    if c.startswith(("0", "3")):
        return 0  # SZ
    if c.startswith("900"):
        return 1  # SH B 股
    if c.startswith("200"):
        return 0  # SZ B 股
    return 1


def _resolve(code: str) -> tuple[int, str]:
    """(market_int, tdx_6位code)。处理指数别名与**显式市场前缀**。

    优先级：别名（``SH000001`` → 沪市 ``999999``）> 显式 ``SH``/``SZ``/``BJ`` 前缀
    > 数字启发式。保留显式前缀语义是因为迁移前雪球链路原样传递前缀（``SH000300``
    是沪市指数），丢前缀会让指数落到错误市场并静默返回空数据。
    无前缀的裸代码仍完全沿用既有数字启发式（``000001`` 仍是深市平安银行）。
    """
    c = str(code or "").upper()
    if c in _INDEX_ALIAS:
        return _market_of(_INDEX_ALIAS[c]), _INDEX_ALIAS[c]
    prefix = c[:2]
    if prefix in _EXPLICIT_MARKET and len(c) > 2:
        return _EXPLICIT_MARKET[prefix], c[2:]
    return _market_of(c), c


def instrument_identity(code: str) -> tuple[str, str, str]:
    """把调用方代码解析为稳定身份 ``(market, tdx_code, instrument_kind)``。

    与真实取数共用 :func:`_resolve` / :func:`_is_index`：``SH000001`` →
    ``("SH", "999999", "index")``，裸 ``000001`` → ``("SZ", "000001",
    "stock")``，两者在缓存里不会互相命中。
    """
    market, tdx_code = _resolve(code)
    kind = "index" if _is_index(code) else "stock"
    name = {1: "SH", 0: "SZ", 2: "BJ"}.get(market, str(market))
    return name, tdx_code, kind


def _is_index(code: str) -> bool:
    """是否指数代码（指数没有公司行为，复权必须恒为 NONE）。

    - ``SH000001`` 经别名表识别；
    - 显式 ``SH`` + ``000xxx`` 就是沪市指数系列（沪深300 / 上证50 / 中证500 等）；
    - 裸 ``000001`` / ``SZ000001`` 仍是深市个股（平安银行），不得当指数；
    - 其余沿用既有前缀启发式（``999`` / ``880`` / ``881`` / ``399``）。
    """
    c = str(code or "").upper()
    if c in _INDEX_ALIAS:
        return True
    if c.startswith("SH"):
        digits = c[2:]
        return digits.startswith(_INDEX_PREFIXES) or digits.startswith("000")
    if c.startswith(("SZ", "BJ")):
        c = c[2:]
    return c.startswith(_INDEX_PREFIXES)


def _adjust_name(fq_type: Optional[str]) -> str:
    """对外 ``fq_type`` → ``easy_tdx.Adjust`` 属性名。

    省略（``None``）保持历史前复权；未知取值显式 ``ValueError``，不能落进
    provider 的「异常吞掉返回空」兜底，否则错误复权/拼写错误会被静默当成默认值。
    """
    if fq_type is None:
        return _FQ_DEFAULT
    key = str(fq_type).strip().lower()
    if key not in _FQ_BY_TYPE:
        raise ValueError(
            f"不支持复权类型 fq_type={fq_type!r}（可选 normal/before/after）")
    return _FQ_BY_TYPE[key]

# ─── 安全数值 / 时间戳 ─────────────────────────────────────────────────────


_MISSING = object()   # "属性不存在" 哨兵（区别于属性值恰为 None）


def _f(v, default: float = 0.0) -> float:
    """float 转换，NaN/None/异常 → default。"""
    try:
        x = float(v)
        if math.isnan(x):
            return default
        return x
    except (TypeError, ValueError):
        return default


def _ts_ms(dt) -> int:
    """datetime / pd.Timestamp / iso 字符串 → epoch 毫秒（naive 视为 Asia/Shanghai）。

    TDX 返回的是交易所本地（Asia/Shanghai）朴素时间。这里显式按 ``_CST`` 解释，
    而不是 ``time.mktime`` 的宿主机本地时区，保证 CI/容器（UTC）与本地口径一致。
    """
    if dt is None:
        return 0
    try:
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt)
        if getattr(dt, "tzinfo", None) is None:
            dt = dt.replace(tzinfo=_CST)
        else:
            dt = dt.astimezone(_CST)
        return int(dt.timestamp()) * 1000
    except Exception:
        return 0


def _dedupe_ascending(bars: list[KBar]) -> list[KBar]:
    """按 timestamp 去重并升序（分页边界可能重复同一根 bar，保留最后一根）。"""
    by_ts: dict[int, KBar] = {}
    for bar in bars:
        by_ts[bar.timestamp] = bar
    return [by_ts[ts] for ts in sorted(by_ts)]

# ─── 数据转换（纯函数，可单测）──────────────────────────────────────────────


def _to_kbars(records: list[dict]) -> list[KBar]:
    """MAC kline DataFrame(records) → list[KBar]（**通用**转换，不填换手率）。

    records 键：datetime/open/high/low/close/vol/amount（``float_shares`` 在此忽略）。
    pct/chg 用前一根 close 推算（复权下等比缩放，涨幅百分比不变量，见 §7.9）。
    ``turnover`` 保持既有“未知 = 0.0”约定：个股换手率由 :func:`_to_stock_kbars`
    按每行自己的 ``float_shares`` 补上；指数/板块无公司股本，恒为 0。
    """
    bars: list[KBar] = []
    prev = 0.0
    for r in records:
        c = _f(r.get("close"))
        o = _f(r.get("open"))
        h = _f(r.get("high"))
        lo = _f(r.get("low"))
        v = _f(r.get("vol"))
        amt = _f(r.get("amount"))
        chg = (c - prev) if prev else 0.0
        pct = (chg / prev * 100.0) if prev else 0.0
        bars.append(KBar(
            timestamp=_ts_ms(r.get("datetime")),
            volume=v, open=o, high=h, low=lo, close=c,
            chg=chg, pct=pct, turnover=0.0, amount=amt,
        ))
        prev = c
    return bars


def _bar_date(bar: KBar) -> str:
    """KBar 时间戳（毫秒）→ ``YYYY-MM-DD``（Asia/Shanghai）。"""

    if not bar.timestamp:
        return ""
    try:
        return datetime.fromtimestamp(bar.timestamp / 1000.0, _CST).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def _minute1_grid(day: str, *, endpoint: bool) -> list[int]:
    """完整 1 分钟交易日时间网格（240 根，Asia/Shanghai 毫秒时间戳）。"""
    parsed = datetime.fromisoformat(str(day)[:10])
    result: list[int] = []
    if endpoint:
        ranges = ((9, 31, 120), (13, 1, 120))
    else:
        ranges = ((9, 30, 120), (13, 0, 120))
    for hour, minute, count in ranges:
        base = datetime(
            parsed.year, parsed.month, parsed.day, hour, minute, tzinfo=_CST
        )
        base_ts = int(base.timestamp()) * 1000
        result.extend(base_ts + index * 60_000 for index in range(count))
    return result


def _minute1_bar_valid(bar: KBar) -> bool:
    if not isinstance(bar, KBar):
        return False
    if not isinstance(bar.timestamp, int) or isinstance(bar.timestamp, bool) or bar.timestamp <= 0:
        return False
    values = (
        bar.open, bar.high, bar.low, bar.close,
        bar.volume, bar.amount, bar.chg, bar.pct, bar.turnover,
    )
    try:
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   and math.isfinite(float(v)) for v in values):
            return False
        return (
            float(bar.low) > 0
            and float(bar.low) <= min(float(bar.open), float(bar.close))
            <= max(float(bar.open), float(bar.close)) <= float(bar.high)
            and float(bar.volume) >= 0
            and float(bar.amount) >= 0
        )
    except (TypeError, ValueError):
        return False


def normalize_1min_day_bars(
    day: str, bars: list[KBar]
) -> tuple[list[KBar], str, Optional[str], Optional[str]]:
    """检测精确 start-grid / endpoint-grid 并规范为 endpoint 网格。

    仅当 240 根完整且时间戳集合精确等于 start-grid 或 endpoint-grid 时接受；
    start-grid 全部 +1 分钟归一到 endpoint（09:31…11:30 / 13:01…15:00），
    绝不把任意/部分/混合时间戳盲目 +1。返回 ``(bars, status, detail, grid)``。
    """
    if not isinstance(bars, list) or not bars:
        return [], "empty", "no_minute_bars", None
    try:
        endpoint_grid = _minute1_grid(day, endpoint=True)
        start_grid = _minute1_grid(day, endpoint=False)
    except ValueError:
        return [], "malformed", "trade_date_invalid", None
    if any(not _minute1_bar_valid(bar) for bar in bars):
        return [], "malformed", "invalid_ohlc_or_volume", None
    if any(_bar_date(bar) != str(day)[:10] for bar in bars):
        return [], "malformed", "mixed_or_wrong_date", None
    timestamps = [int(bar.timestamp) for bar in bars]
    if len(set(timestamps)) != len(timestamps):
        return [], "malformed", "duplicate_timestamp", None
    ordered = sorted(bars, key=lambda bar: int(bar.timestamp))
    ts_set = set(timestamps)
    ts_sorted = sorted(timestamps)
    if len(ordered) == _MIN_1_BAR_COUNT and ts_sorted == endpoint_grid:
        return [replace(bar, price_basis="none") for bar in ordered], "ok", None, "endpoint"
    if len(ordered) == _MIN_1_BAR_COUNT and ts_sorted == start_grid:
        shifted = [
            replace(bar, timestamp=int(bar.timestamp) + 60_000, price_basis="none")
            for bar in ordered
        ]
        if sorted(int(bar.timestamp) for bar in shifted) == endpoint_grid:
            return shifted, "ok", None, "start_shifted"
        return [], "malformed", "grid_shift_mismatch", None
    allowed = set(endpoint_grid) | set(start_grid)
    if not ts_set.issubset(allowed):
        return [], "malformed", "out_of_session_or_mixed_grid", None
    if len(ordered) >= _MIN_1_BAR_COUNT:
        return [], "malformed", "wrong_or_mixed_grid", None
    return [], "incomplete", f"bar_count={len(ordered)}", None


def _weekday_count_after(start_day: str, end_day: str) -> int:
    """(start_day, end_day] 的工作日数量（含周末剔除，不含节假日）。"""
    try:
        start = datetime.fromisoformat(str(start_day)[:10]).date()
        end = datetime.fromisoformat(str(end_day)[:10]).date()
    except ValueError:
        return 0
    if end <= start:
        return 0
    count = 0
    cursor = start + timedelta(days=1)
    while cursor <= end:
        if cursor.weekday() < 5:
            count += 1
        cursor += timedelta(days=1)
    return count


def _estimate_1min_offset_bars(
    day: str, raw_daily_dates: Optional[list[str]], now: datetime
) -> int:
    """估算目标日之后（更新）的 1 分钟 bar 数；优先使用实际原始日K日期序列。"""
    today = now.astimezone(_CST).date().isoformat()
    target = str(day)[:10]
    known = sorted({
        str(item)[:10]
        for item in (raw_daily_dates or [])
        if isinstance(item, str) and len(str(item)) >= 10 and str(item)[:10] <= today
    })
    if known:
        if target in known:
            later_known = [item for item in known if item > target]
            latest_known = known[-1]
            approx_after_anchor = _weekday_count_after(latest_known, today)
            return (len(later_known) + approx_after_anchor) * _MIN_1_BAR_COUNT
        latest_known = known[-1]
        if target < latest_known:
            return _weekday_count_after(target, latest_known) * _MIN_1_BAR_COUNT + _weekday_count_after(latest_known, today) * _MIN_1_BAR_COUNT
        # target 晚于已有原始序列锚点：仅按工作日近似（保守）
        return _weekday_count_after(target, today) * _MIN_1_BAR_COUNT
    return _weekday_count_after(target, today) * _MIN_1_BAR_COUNT


def _kline_request_count(days: int, end_date: str | None) -> int:
    """请求根数：覆盖到历史 ``end_date``（不复权日 K 为最新向后 N 根）。

    ``end_date`` 距今日的自然日差按 5/7 折算交易日，再加缓冲，保证历史日期窗
    完整；``end_date`` 缺省/非法时保持原 ``days``。
    """
    base = max(int(days), 1)
    if not end_date:
        return base
    try:
        target = datetime.strptime(str(end_date)[:10], "%Y-%m-%d")
    except ValueError:
        return base
    from dragon_quant.infra import clock

    today = clock.now(_CST)
    gap_days = max((today.date() - target.date()).days, 0)
    return base + gap_days * 5 // 7 + 10


def _turnover_pct(volume: float, float_shares: float) -> float:
    """单根个股 K 线换手率百分数；未知/非法 → ``0.0``（既有 KBar 未知约定）。

    实测 tmdx 3.0.1 MAC 口径（2026-12-19 与 ``quote.turnover`` 交叉核对）：

    * ``vol`` 单位 = **股**（``amount / vol ≈ price``）；
    * ``float_shares`` 单位 = **万股**（quote ``float_market_cap / price``
      = ``|float_shares| × 1e4``）；
    * 因此 ``turnover% = vol / (|float_shares| × 1e4) × 100
      = vol / |float_shares| / 100``。样本：002728 日线 39485268 / 50130.890625
      → 7.87643%（quote 7.87642%）；5 分钟 2006700 → 0.40029%。

    采样数据中 ``float_shares`` 偶发负值（600519 日线 -125008.15625），其幅值与
    相邻同标的记录一致、且与 quote 换手率对得上 → 按 MAC 字段的**符号标记**处理：
    只取幅值作为每行股本。不做最新股本替代、不做前向/后向填充。
    分母缺失/零/非有限或成交量非法时返回 0.0（不伪造正值）；比值做有限性护栏。
    """
    if not (math.isfinite(volume) and volume > 0):
        return 0.0
    denom = abs(float_shares) if math.isfinite(float_shares) else 0.0
    if denom <= 0:
        return 0.0
    ratio = volume / denom / 100.0
    return ratio if math.isfinite(ratio) else 0.0


def _to_stock_kbars(records: list[dict]) -> list[KBar]:
    """个股 K 线 records → KBar（通用转换 + **每行**换手率）。

    日 K / 5 分 / 5 分历史 / 1 分 / 批量日 K 共用本实现（单一公式）：每根 bar 用
    **该行自己的** ``float_shares`` 计算，避免最新股本泄露或跨行填充。

    指数与板块没有公司股本（实测 MAC 对 999999 / 881167 返回无意义的极小
    ``float_shares``），必须走通用 :func:`_to_kbars` 保持换手率 0，不得套用个股公式。
    """
    bars = _to_kbars(records)
    for bar, record in zip(bars, records):
        bar.turnover = _turnover_pct(bar.volume, _f(record.get("float_shares")))
    return bars


def _convert_kbars(code: str, records: list[dict]) -> list[KBar]:
    """按标的类型选转换：个股算换手率；指数/板块恒 0。"""
    return _to_kbars(records) if _is_index(code) else _to_stock_kbars(records)


def _to_quote(r: dict) -> Optional[Quote]:
    """MAC 行情 DataFrame 行 → Quote。close<=0 视为无效返回 None。

    r 键（COMMON + QUOTE 字段集，小写 snake_case）：close/pre_close/open/high/low/
    vol/vol_ratio/amount/turnover/total_shares/float_shares/pe_dynamic/pe_ttm/
    buy_price_limit/sell_price_limit/bid_price/bid_volume/ask_volume 等。
    """
    close = _f(r.get("close"))
    if close <= 0:
        return None
    pre = _f(r.get("pre_close"))
    high = _f(r.get("high"))
    low = _f(r.get("low"))
    vol = _f(r.get("vol"))
    amt = _f(r.get("amount"))
    # 市值：total_shares/float_shares 据 bitmap 注释为「万股」，×1e4×price → 元。
    # 单位需用已知市值样本核对（§7.8），暂按万股口径推算。
    total_shares = _f(r.get("total_shares"))
    float_shares = _f(r.get("float_shares"))
    return Quote(
        code=str(r.get("code", "")),
        name=str(r.get("name", "")),
        price=close, prev_close=pre,
        open_px=_f(r.get("open")), high=high, low=low,
        pct=((close / pre - 1) * 100.0) if pre else 0.0,
        chg=(close - pre) if pre else 0.0,
        turnover_rate=_f(r.get("turnover")),
        amplitude=((high - low) / pre * 100.0) if pre else 0.0,
        volume=vol, amount=amt,
        market_cap=total_shares * 1e4 * close,
        float_market_cap=float_shares * 1e4 * close,
        volume_ratio=_f(r.get("vol_ratio")),
        pe=_f(r.get("pe_dynamic")) or _f(r.get("pe_ttm")),
        limit_up=_f(r.get("buy_price_limit")),
        limit_down=_f(r.get("sell_price_limit")),
        avg_price=(amt / (vol * 100.0)) if vol > 0 else 0.0,
        bid1_price=_f(r.get("bid_price")),
        bid1_volume=_f(r.get("bid_volume")),
        ask1_volume=_f(r.get("ask_volume")),
        timestamp=0,
        # 存在性检查：字段缺失保持 None（未知），不被 _f 误置为 0.0（无流入）
        main_net_amount=_f(r["main_net_amount"]) if "main_net_amount" in r else None,
    )


def _to_sector(r: dict, category: str = "", source: str = "tdx") -> SectorPerformance:
    """board_list 行 → SectorPerformance（涨跌幅由 price/pre_close 现算）。"""
    price = _f(r.get("price"))
    pre = _f(r.get("pre_close"))
    pct = ((price / pre - 1) * 100.0) if pre else 0.0
    return SectorPerformance(
        code=str(r.get("code", "")),
        name=str(r.get("name", "")),
        pct=pct, amplitude=0.0, turnover_rate=0.0,
        category=category, source=source,
    )


def _to_stockinfo(r: dict, sector_code: str) -> StockInfo:
    """board_members 行 → StockInfo（close=现价，pct 由 close/pre_close 现算）。"""
    close = _f(r.get("close"))
    pre = _f(r.get("pre_close"))
    pct = ((close / pre - 1) * 100.0) if pre else 0.0
    return StockInfo(
        code=str(r.get("code", "")),
        name=str(r.get("name", "")),
        sector_code=sector_code,
        pct=pct, price=close,
    )


def _to_auction_items(records: list[dict]) -> list[dict]:
    """MAC get_auction DataFrame(records) → list[{'time','price','matched','unmatched'}]。

    records 键：time(datetime.time) / price / matched / unmatched。time 统一序列化为
    "HH:MM:SS" 字符串，便于 JSON 落库。
    """
    items: list[dict] = []
    for r in records:
        t = r.get("time")
        fmt = getattr(t, "strftime", None)
        ts = fmt("%H:%M:%S") if callable(fmt) else str(t or "")
        items.append({
            "time": ts,
            "price": _f(r.get("price")),
            "matched": int(_f(r.get("matched"))),
            "unmatched": int(_f(r.get("unmatched"))),
        })
    return items


def _normalize_value(v):
    """DataFrame 标量 → native Python 类型；NaN/inf → None（numpy 标量经 item() 还原）。"""
    if v is None:
        return None
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, (int, str, bool)):
        return v
    item = getattr(v, "item", None)
    if callable(item):  # numpy 标量
        try:
            return _normalize_value(item())
        except Exception:
            return None
    return v


# ─── 宏观日 K 转换（纯函数，可单测）──────────────────────────────────────────


def _ex_enums():
    """惰性导入扩展行情枚举（测试可 patch 此函数，避免依赖真实 easy_tdx）。"""
    from easy_tdx.mac.enums import ExMarket, Period
    return ExMarket, Period


def _macro_record_from_kline(spec, df, trade_date: str,
                             market_name: str, code: str):
    """扩展市场日 K DataFrame → 归一宏观记录。

    口径由 ``spec.same_day_close`` 决定：True 排除 ``day > trade_date``（同日收盘，
    夜盘归下一交易日 bar）；False 排除 ``day >= trade_date``（上一已完成 bar）。
    """
    from dragon_quant.infra.provider.macro import build_macro_record

    same_day = spec.same_day_close
    records = df.to_dict("records") if df is not None and not df.empty else []
    rows: list[tuple[str, float]] = []
    for r in records:
        dt = r.get("datetime")
        if hasattr(dt, "strftime"):
            day = dt.strftime("%Y-%m-%d")
        else:
            day = str(dt or "")[:10]
        if len(day) != 10:
            continue
        if (day > trade_date) if same_day else (day >= trade_date):
            continue
        close = _f(r.get("close"))
        if close <= 0:
            continue
        rows.append((day, close))
    if not rows:
        return None
    rows.sort(key=lambda item: item[0])
    session_date, price = rows[-1]
    prev_close = rows[-2][1] if len(rows) >= 2 else None

    label = price_unit = None
    if market_name == "SH_GOLD":       # 沪金口径（元/克），与 COMEX 美元金区分
        label, price_unit = "沪金", "cny_per_g"
    return build_macro_record(
        spec, price=price, prev_close=prev_close, source="tdx_ex",
        code=code, market=market_name, session_date=session_date,
        chg_bp_approx=True if spec.kind == "yield" else None,
        precision_note=("TDX 两位小数日频快照，bp 为近似值"
                        if spec.kind == "yield" else None),
        label=label, price_unit=price_unit,
    )


# 市场宽度行保留字段（datetime 类字段不入资产，避免序列化歧义）
_BREADTH_KEYS = ("code", "name", "close", "pre_close", "open", "high", "low",
                 "vol", "amount", "buy_price_limit", "sell_price_limit")

# FG 板块成员字段映射（值=源字段名；market_cap 取 total_market_cap_ab）。
# 保持与存量 get_fg_board_members 完全一致的 13 个键，向后兼容。
_FG_MEMBER_FIELDS = {
    "code": "code", "name": "name", "close": "close", "pre_close": "pre_close",
    "open": "open", "high": "high", "low": "low", "turnover": "turnover",
    "amount": "amount", "market_cap": "total_market_cap_ab",
    "main_net_amount": "main_net_amount",
    "buy_price_limit": "buy_price_limit", "sell_price_limit": "sell_price_limit",
}


def _fg_member_row(r: dict) -> dict:
    return {k: _normalize_value(r.get(src)) for k, src in _FG_MEMBER_FIELDS.items()}


def _finance_record(row: dict) -> dict:
    """财务 DataFrame 行 → 纯 dict（丢弃 ``_`` 内部字段、枚举转 int、NaN→None）。"""
    out: dict = {}
    for key, value in row.items():
        if str(key).startswith("_"):
            continue
        normalized = _normalize_value(value)
        value_attr = getattr(normalized, "value", _MISSING)   # Market 等 Enum
        if value_attr is not _MISSING:
            normalized = value_attr
        out[key] = normalized
    return out

# ─── Provider ──────────────────────────────────────────────────────────────


class TdxProvider(StockProvider):

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._client: Any = None  # MacClient；False=永久不可用
        self._macro_client: Any = None  # MacExClient（扩展行情）；False=永久不可用
        self._macro_error: Optional[str] = None  # 首次失败根因（供 RuntimeError 诊断）
        self._fin_client: Any = None  # TdxClient（标准行情，财务命令专属）；False=不可用
        self._preset: Any = None  # easy_tdx PresetField

    @property
    def name(self) -> str:
        return "tdx"

    # ─── 连接 ───

    def _get_client(self):
        """惰性创建共享 MacClient（线程安全）。easy_tdx 缺失/连接失败 → None。"""
        if self._client is None:
            et = _import_easytdx()
            if et is None:
                self._client = False
                return None
            try:
                from easy_tdx.codec.bitmap import PresetField
                self._preset = PresetField
                client = et.MacClient.from_best_host()
                client.connect()
                self._client = client
            except Exception:
                self._client = False
                return None
        return self._client or None

    def _get_macro_client(self):
        """惰性创建 MacExClient（扩展行情，端口 7727）。不可用 → None。

        失败时抛出的异常由 ``get_macro_quotes`` 统一转 RuntimeError（provider 契约：
        transport/解析/写盘失败必须抛出，由 providers.macro 门面逐源回退）。
        """
        if self._macro_client is None:
            et = _import_easytdx()
            if et is None:
                self._macro_error = "easy_tdx 不可用"
                self._macro_client = False
                return None
            try:
                from easy_tdx.ex.mac_client import MacExClient
                client = MacExClient.from_best_host(timeout=8, ping_timeout=2)
                client.connect()
                self._macro_client = client
            except Exception as exc:
                self._macro_error = f"{type(exc).__name__}: {exc}"
                self._macro_client = False
                return None
        return self._macro_client or None

    def _quote_fields(self):
        """完整 Quote 字段集：COMMON（换手/量比/市值/PE/涨跌停）+ QUOTE（买一卖一）。"""
        return self._preset.COMMON + self._preset.QUOTE

    # ─── 财务（P0.5，独立第二连接）──────────────────────────────────────────

    def _get_fin_client(self):
        """惰性创建标准行情 ``TdxClient``（财务命令所在客户端）。

        与 ``MacClient`` 分开：财务命令不在 MAC 扩展客户端上，且独立连接避免把
        财务的单票串行调用塞进行情链路的锁。失败返回 None（调用方法抛异常）。
        """
        if self._fin_client is None:
            et = _import_easytdx()
            if et is None:
                self._fin_client = False
                return None
            try:
                client = et.TdxClient.from_best_host(timeout=8, ping_timeout=2)
                client.ensure_connected()
                self._fin_client = client
            except Exception:
                self._fin_client = False
                return None
        return self._fin_client or None

    def _require_fin_client(self):
        client = self._get_fin_client()
        if client is None:
            raise RuntimeError("tdx 财务客户端不可用（easy_tdx 缺失或连接失败）")
        return client

    def get_finance_info(self, code: str) -> dict:
        """最新单期命名财务快照（``FinanceInfo``）→ 纯 dict（含 ``updated_date``）。

        transport/解析失败抛异常（新增采集方法契约，不返回空 dict）。
        """
        et = _import_easytdx()
        if et is None:
            raise RuntimeError("easy_tdx 不可用")
        client = self._require_fin_client()
        market, c = _resolve(code)
        t0 = time.time()
        try:
            df = client.get_finance_info(market=et.Market(market), code=c)
            records = df.to_dict("records") if df is not None and not df.empty else []
            if not records:
                raise RuntimeError(f"get_finance_info({code}) 返回空结果")
            row = _finance_record(records[0])
            row.setdefault("code", c)
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "finance_info", ok=True, elapsed_ms=elapsed,
                                 note=f"{code} updated={row.get('updated_date')}")
            return row
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "finance_info", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            raise

    def get_financial_files(self, host: Optional[str] = None) -> list[dict]:
        """``gpcw.txt`` 专业财报文件清单 → ``[{filename, md5, size}]``。

        tmdx 的 DataFrame 列名是 ``hash`` / ``filesize``；此处显式改名，
        否则 ``fin_report_files.md5`` 会写空。
        """
        client = self._require_fin_client()
        t0 = time.time()
        try:
            df = client.get_financial_file_list(host=host)
            records = df.to_dict("records") if df is not None and not df.empty else []
            out = []
            for row in records:
                filename = row.get("filename")
                md5 = row.get("hash") or row.get("md5")
                if not filename or not md5:
                    continue
                size = row.get("filesize", row.get("size"))
                if hasattr(size, "item"):
                    size = size.item()
                out.append({
                    "filename": str(filename),
                    "md5": str(md5).lower(),
                    "size": int(size) if size is not None else None,
                })
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "financial_files", ok=True,
                                 elapsed_ms=elapsed, note=f"n={len(out)}")
            return out
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "financial_files", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            raise

    def get_financial_records(self, filename: str, host: Optional[str] = None) -> list[dict]:
        """单期财报 → ``[{code, market, report_date, fields}]``。

        注意：该调用内部会**再下载一次 zip**，调用方不得先调 ``get_financial_file``。
        """
        client = self._require_fin_client()
        t0 = time.time()
        try:
            df = client.get_financial_records(filename, host=host)
            records = df.to_dict("records") if df is not None and not df.empty else []
            out = [_finance_record(row) for row in records]
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "financial_records", ok=True,
                                 elapsed_ms=elapsed,
                                 note=f"{filename} n={len(out)}")
            return out
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "financial_records", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            raise

    def get_financial_file(self, filename: str, host: Optional[str] = None) -> bytes:
        """下载财报 zip 原始字节（审计/校准备用；常规解析走 ``get_financial_records``）。"""
        client = self._require_fin_client()
        return client.get_financial_file(filename, host=host)

    def get_xdxr_info(self, code: str) -> list[dict]:
        """除权除息记录（本期仅落库备用，不参与因子）。"""
        et = _import_easytdx()
        if et is None:
            raise RuntimeError("easy_tdx 不可用")
        client = self._require_fin_client()
        market, c = _resolve(code)
        df = client.get_xdxr_info(market=et.Market(market), code=c)
        records = df.to_dict("records") if df is not None and not df.empty else []
        return [_finance_record(row) for row in records]

    # ─── 板块 ───

    def get_sector_ranking(self, asc: bool = False,
                           category: str = "hy") -> list[SectorPerformance]:
        """板块涨跌幅排行（通达信 board_list）。

        category: hy 行业 / gn 概念 / dq 地区。未知维度抛 ValueError（编程错误，
        不伪装成 api 失败），由 orchestrator 按维度降级（不中断扫描）。
        """
        board_name = _BOARD_TYPE_BY_CATEGORY.get(category)
        if board_name is None:
            raise ValueError(f"未知板块维度: {category!r}")
        t0 = time.time()
        try:
            et = _import_easytdx()
            if et is None:
                return []
            client = self._get_client()
            if client is None:
                return []
            with self._lock:
                df = client.get_board_list(
                    board_type=getattr(et.BoardType, board_name),
                    count=10000,
                    sort_column=et.BoardSortColumn.CHANGE_PCT,
                )
            rows = ([_to_sector(r, category, "tdx") for r in df.to_dict("records")]
                    if not df.empty else [])
            rows.sort(key=lambda s: s.pct, reverse=not asc)
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_ranking", ok=bool(rows),
                                 elapsed_ms=elapsed, note=f"{category} n={len(rows)}",
                                 dimension=category)
            return rows
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_ranking", ok=False,
                                 elapsed_ms=elapsed, error=str(e),
                                 dimension=category)
            return []

    def get_sector_components(self, sector_code: str, page: int = 1,
                              all_pages: bool = False,
                              page_size: int = 50,
                              category: str = "hy") -> list[StockInfo]:
        """板块成分股（通达信 board_members，按涨跌幅降序）。

        TDX 以 code 路由，category 仅用于日志与接口一致性；code 冲突由
        orchestrator 在 Phase A 提前剔除。
        """
        t0 = time.time()
        try:
            et = _import_easytdx()
            if et is None:
                return []
            client = self._get_client()
            if client is None:
                return []
            with self._lock:
                df = client.get_board_members(
                    board_symbol=sector_code,
                    sort_type=et.SortType.CHANGE_PCT,
                    sort_order=et.SortOrder.DESC,
                )
            rows = [_to_stockinfo(r, sector_code) for r in df.to_dict("records")] \
                if not df.empty else []
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_components", ok=bool(rows),
                                 elapsed_ms=elapsed,
                                 note=f"{category} n={len(rows)}", dimension=category)
            return rows
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_components", ok=False,
                                 elapsed_ms=elapsed, error=str(e), dimension=category)
            return []

    def get_fg_boards(self, names: list[str]) -> dict[str, dict]:
        """FG(风格)板块批量成员：一次板块列表解析 + 逐板块成员。

        返回 {name: {'rows': [...], 'status': 'ok'|'missing'}}。
        错误契约（prep 采集）：transport/连接失败抛异常；板块名不存在记 missing。
        """
        t0 = time.time()
        et = _import_easytdx()
        if et is None:
            raise RuntimeError("easy_tdx 不可用")
        client = self._get_client()
        if client is None:
            raise RuntimeError("tdx 连接不可用")
        with self._lock:
            boards = client.get_board_list(
                board_type=et.BoardType.FG, count=10000,
                sort_column=et.BoardSortColumn.CHANGE_PCT,
            )
            code_by_name = {}
            for r in boards.to_dict("records"):
                code_by_name[str(r.get("name", "")).strip()] = str(r.get("code", "")).strip()
            out: dict[str, dict] = {}
            for name in names:
                target = name.strip()
                code = code_by_name.get(target)
                if not code:
                    out[name] = {"rows": [], "status": "missing"}
                    continue
                df = client.get_board_members(
                    board_symbol=code,
                    sort_type=et.SortType.CHANGE_PCT,
                    sort_order=et.SortOrder.DESC,
                )
                rows = [_fg_member_row(r)
                        for r in (df.to_dict("records") if not df.empty else [])]
                out[name] = {"rows": rows, "status": "ok"}
        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api("tdx", "fg_boards", ok=True, elapsed_ms=elapsed,
                             note=f"names={len(names)}")
        return out

    def get_fg_board_members(self, board_name: str) -> list[dict]:
        """取通达信 FG(风格)统计板块成分（如「昨日涨停」「昨日跌停」「最近多板」）。

        返回原始成员 dict（含完整行情字段），供盘后复盘的情绪温度/主线识别使用。
        board_name 需与通达信板块名精确匹配；未找到或失败返回空列表（存量契约）。
        """
        t0 = time.time()
        try:
            return self.get_fg_boards([board_name]).get(board_name, {}).get("rows", [])
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "fg_board_members", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return []

    def _index_kline(self, sector_code: str, period, count: int) -> list[KBar]:
        """板块指数 K 线（无复权；分钟线 vol 为 NaN→0，不影响价格曲线类评分）。"""
        et = _import_easytdx()
        if et is None:
            return []
        client = self._get_client()
        if client is None:
            return []
        market, code = _resolve(sector_code)
        with self._lock:
            df = client.get_stock_kline(
                market=market, code=code, period=period,
                count=count, adjust=et.Adjust.NONE,
            )
        if df.empty:
            return []
        return _to_kbars(df.to_dict("records"))

    def get_sector_5min_kline(self, sector_code: str, bars: int = 100,
                              category: str = "hy") -> list[KBar]:
        t0 = time.time()
        try:
            kbars = self._index_kline(sector_code, _import_easytdx().Period.MIN_5, bars)
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_5min_kline", ok=bool(kbars),
                                 elapsed_ms=elapsed, note=f"{category} n={len(kbars)}", dimension=category)
            return kbars[-bars:] if bars else kbars
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_5min_kline", ok=False,
                                 elapsed_ms=elapsed, error=str(e), dimension=category)
            return []

    def get_sector_1min_kline(self, sector_code: str, bars: int = 240,
                              category: str = "hy") -> list[KBar]:
        t0 = time.time()
        try:
            kbars = self._index_kline(sector_code, _import_easytdx().Period.MIN_1, bars)
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_1min_kline", ok=bool(kbars),
                                 elapsed_ms=elapsed, note=f"{category} n={len(kbars)}", dimension=category)
            return kbars[-bars:] if bars else kbars
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_1min_kline", ok=False,
                                 elapsed_ms=elapsed, error=str(e), dimension=category)
            return []

    def get_sector_5min_kline_history(self, sector_code: str,
                                      days: int = 10,
                                      category: str = "hy") -> list[KBar]:
        """板块近 days 个交易日的 5 分钟历史 K 线。"""
        t0 = time.time()
        try:
            kbars = self._index_kline(sector_code, _import_easytdx().Period.MIN_5,
                                      days * 48)
            if kbars and days:
                by_day: dict[str, list[KBar]] = {}
                for kb in kbars:
                    d = time.strftime("%Y%m%d", time.localtime(kb.timestamp / 1000))
                    by_day.setdefault(d, []).append(kb)
                keep = list(by_day.keys())[-days:]
                kbars = [kb for d in keep for kb in by_day[d]]
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_5min_history", ok=bool(kbars),
                                 elapsed_ms=elapsed, note=f"{category} n={len(kbars)}", dimension=category)
            return kbars
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "sector_5min_history", ok=False,
                                 elapsed_ms=elapsed, error=str(e), dimension=category)
            return []

    # ─── 个股 ───

    def _fetch_raw_records(self, code: str, *, period_name: str, count: int,
                           adjust_name: str) -> list[dict]:
        """真实历史请求的共享取数路径（旧/新接口共用同一转换入口）。"""
        et = _import_easytdx()
        if et is None:
            raise _TdxUnavailable("easy_tdx 不可用")
        client = self._get_client()
        if client is None:
            raise _TdxUnavailable("TDX client 不可用")
        market, c = _resolve(code)
        with self._lock:
            df = client.get_stock_kline(
                market=market, code=c,
                period=getattr(et.Period, period_name),
                count=int(count),
                adjust=getattr(et.Adjust, adjust_name),
            )
        if df is None or df.empty:
            return []
        return df.to_dict("records")

    def get_kline_history(self, code: str, *, days: int,
                          fq_type: Optional[str] = None,
                          end_date: Optional[str] = None
                          ) -> HistoricalFetchResult:
        """完整历史响应接口（不截断 ``[-days:]``）+ 显式状态。

        ``end_date`` 存在时按 :func:`_kline_request_count` 换算到历史日期的请求
        根数（账户固定截止日场景），响应仍返回完整序列，由调用方校验/截断。
        未知 ``fq_type`` 仍在异常兜底之外直接 ``ValueError``。
        """
        adjust_name = _adjust_name(fq_type)
        if _is_index(code):
            adjust_name = "NONE"
        requested_count = _kline_request_count(days, end_date)
        t0 = time.time()
        try:
            records = self._fetch_raw_records(
                code, period_name="DAILY", count=requested_count,
                adjust_name=adjust_name)
            bars = (_dedupe_ascending(_convert_kbars(code, records))
                    if records else [])
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "kline_history", ok=bool(bars),
                                 elapsed_ms=elapsed, note=f"n={len(bars)}")
            return HistoricalFetchResult(
                status="ok" if bars else "empty", bars=bars,
                requested_count=requested_count, end_date=end_date,
                fetch_date=clock.now(_CST).strftime("%Y-%m-%d"))
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "kline_history", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return HistoricalFetchResult(
                status="error", error=str(e), requested_count=requested_count,
                end_date=end_date,
                fetch_date=clock.now(_CST).strftime("%Y-%m-%d"))

    def get_kline(self, code: str, days: int = 20,
                  fq_type: Optional[str] = None) -> list[KBar]:
        """个股日 K。

        ``fq_type`` 沿用对外词汇：``normal``=不复权 / ``before``=前复权 /
        ``after``=后复权；省略时保持历史 TDX **前复权（QFQ）**行为（scan / data
        kline 存量口径不漂移）。指数（含 ``SH000001``）没有公司行为，复权恒为
        ``NONE``；基准/指数迁移后仍是不复权。未知 ``fq_type`` 直接 ``ValueError``
        （在异常吞掉兜底之外校验，不静默当默认值）。
        """
        adjust_name = _adjust_name(fq_type)
        if _is_index(code):
            adjust_name = "NONE"
        t0 = time.time()
        try:
            records = self._fetch_raw_records(
                code, period_name="DAILY", count=max(days, 1),
                adjust_name=adjust_name)
            kbars = (_dedupe_ascending(_convert_kbars(code, records))
                     if records else [])
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "kline", ok=bool(kbars),
                                 elapsed_ms=elapsed, note=f"n={len(kbars)}")
            return kbars[-days:] if days else kbars
        except _TdxUnavailable:
            return []
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "kline", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return []

    def get_5min_kline(self, code: str, bars: int = 96) -> list[KBar]:
        t0 = time.time()
        try:
            records = self._fetch_raw_records(
                code, period_name="MIN_5", count=bars, adjust_name="QFQ")
            kbars = _convert_kbars(code, records) if records else []
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "5min_kline", ok=bool(kbars),
                                 elapsed_ms=elapsed, note=f"n={len(kbars)}")
            return kbars[-bars:] if bars else kbars
        except _TdxUnavailable:
            return []
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "5min_kline", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return []

    def get_5min_kline_for(self, code: str, target_ts: int,
                           bars_before: int = 48, bars_after: int = 96,
                           fq_type: str = "after") -> list[KBar]:
        """指定时点附近的 5 分钟 K 线（**真实历史回溯**）。

        与 ``get_5min_kline`` 不同，本方法必须真去历史深处定位 ``target_ts`` 所在
        交易日：只拿最近两日 bar 再按日期过滤属于“用近两日冒充历史”，因此
        当服务端历史深度不足、目标日没有任何 bar 时 **诚实返回 ``[]``**（账户侧
        会降级为日 K 兜底），绝不用最近 bar 重贴时间戳。

        时间语义（**已用真实 TDX 数据校验**，tmdx 3.0.1 / MacClient）：
        ``get_stock_kline(period=MIN_5)`` 默认（``bar_time="start"``）返回的每日
        时刻就是 ``09:35…11:30, 13:05…15:00``——与本仓
        :func:`dragon_quant.review_account.market.bar_times` 的“已完成 bar 结束”
        契约逐根对齐；再改传 ``bar_time="end"`` 会变成 ``09:40…15:05`` 并让
        ``validate_bars`` 时间戳不匹配。因此这里 **不再额外偏移**，保持与
        ``get_5min_kline`` 相同的时刻空间（scan 存量消费者也不会漂移）。

        返回按 timestamp 升序去重的 bar，范围限定在
        ``[target_ts - bars_before, target_ts + bars_after]`` 内，并保证目标日
        全天 bar 不会因为窗口参数较小而被截掉。

        ``fq_type`` 同 :meth:`get_kline`（normal/before/after），未知取值抛
        ``ValueError``；transport/解析失败或历史不足返回 ``[]``（懒调用方契约）。
        """
        adjust_name = _adjust_name(fq_type)
        if _is_index(code):
            adjust_name = "NONE"
        bars_before = max(int(bars_before), 0)
        bars_after = max(int(bars_after), 0)
        t0 = time.time()
        try:
            target_day = datetime.fromtimestamp(target_ts / 1000.0, _CST)
            gap_days = max((clock.now(_CST).date() - target_day.date()).days, 0)
            # 自然日 → 5 分钟根数：48 根/交易日 × 5/7；再加窗口与预热量。
            # 有界（_MAX_5MIN_BARS），SDK 内部按 700/页自动分页。
            needed = int(gap_days * 48 * 5 / 7) + bars_before + bars_after + 48
            count = min(max(needed, bars_before + bars_after + 48),
                        _MAX_5MIN_BARS)
            records = self._fetch_raw_records(
                code, period_name="MIN_5", count=count,
                adjust_name=adjust_name)
            bars = (_dedupe_ascending(_convert_kbars(code, records))
                    if records else [])
            target_date = target_day.strftime("%Y-%m-%d")
            if not any(_bar_date(bar) == target_date for bar in bars):
                # 历史深度不足 / 目标日无 bar：诚实报缺失，不拿近期 bar 冒名。
                if self._logger:
                    self._logger.api(
                        "tdx", "5min_kline_for", ok=False,
                        elapsed_ms=(time.time() - t0) * 1000,
                        note=f"{code} target={target_date} 超出历史深度 n={len(bars)}")
                return []
            lo = target_ts - bars_before * _BAR_5MIN_MS
            hi = target_ts + bars_after * _BAR_5MIN_MS
            window = [bar for bar in bars
                      if lo <= bar.timestamp <= hi or _bar_date(bar) == target_date]
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "5min_kline_for", ok=bool(window),
                                 elapsed_ms=elapsed, note=f"{code} n={len(window)}")
            return window
        except _TdxUnavailable:
            return []
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "5min_kline_for", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return []

    def get_5min_history(self, code: str, earliest_day: str, *,
                         fq_type: Optional[str] = "normal",
                         window_bars: int = 96) -> HistoricalFetchResult:
        """指定最早交易日所需的完整 5 分钟历史响应 + 显式状态。

        沿用 :meth:`get_5min_kline_for` 的有界回溯公式（``_MAX_5MIN_BARS``
        上限），但返回未按目标日过滤的完整响应，由账户缓存按上海交易日拆分
        校验后入库。空响应与传输/解析失败分别用 ``empty`` / ``error`` 区分。
        """
        adjust_name = _adjust_name(fq_type)
        if _is_index(code):
            adjust_name = "NONE"
        earliest = str(earliest_day)[:10]
        requested_count = 0
        fetch_now = clock.now(_CST)
        fetch_date = fetch_now.strftime("%Y-%m-%d")
        t0 = time.time()
        try:
            target_day = datetime.fromisoformat(earliest)
            gap_days = max((fetch_now.date() - target_day.date()).days, 0)
            extra = max(int(window_bars), 0)
            needed = int(gap_days * 48 * 5 / 7) + 48 + extra + 48
            requested_count = min(max(needed, 48 + extra + 48),
                                  _MAX_5MIN_BARS)
            records = self._fetch_raw_records(
                code, period_name="MIN_5", count=requested_count,
                adjust_name=adjust_name)
            bars = (_dedupe_ascending(_convert_kbars(code, records))
                    if records else [])
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "5min_history", ok=bool(bars),
                                 elapsed_ms=elapsed, note=f"n={len(bars)}")
            return HistoricalFetchResult(
                status="ok" if bars else "empty", bars=bars,
                requested_count=requested_count,
                earliest_requested_day=earliest, fetch_date=fetch_date)
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "5min_history", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return HistoricalFetchResult(
                status="error", error=str(e),
                requested_count=requested_count,
                earliest_requested_day=earliest, fetch_date=fetch_date)

    def get_1min_kline_for_date(
        self,
        code: str,
        trade_date: str,
        *,
        raw_daily_dates: Optional[list[str]] = None,
        max_requests: int = _MIN_1_MAX_REQUESTS,
        max_offset: int = _MIN_1_MAX_OFFSET,
    ) -> dict:
        """有界定位指定交易日的完整 240 根真实 1 分钟 OHLC（不复权）。

        使用 SDK ``MacClient.get_stock_kline(period=MIN_1, start=offset,
        count<=700, adjust=NONE)``；基于实际原始日K日期序列（或工作日近似）
        估计偏移，窗口不足时按返回日期范围有界校正（最多 ``max_requests`` 次、
        偏移不超过 ``max_offset``，每次 SDK 单页 <=700）。仅接受精确完整
        start-grid（09:30…11:29 / 13:00…14:59）或 endpoint-grid（09:31…11:30 /
        13:01…15:00）240 根唯一有序有效 OHLC，start-grid 整体 +1 分钟归一为
        endpoint；部分/混合/越界/错误日期显式拒绝，不伪造。返回 dict 带显式 status。
        """
        day = str(trade_date or "")[:10]
        fetch_now = clock.now(_CST)
        fetch_date = fetch_now.strftime("%Y-%m-%d")
        try:
            date.fromisoformat(day)
        except ValueError:
            return {
                "status": "invalid_date", "bars": [], "error": "trade_date_invalid",
                "requested_day": day, "fetch_date": fetch_date,
                "requests": 0, "pages": 0, "bar_count": 0,
                "estimated_offset": None, "offset_used": None,
                "grid_detected": None, "normalized_grid": None,
                "returned_dates": [],
            }
        if day > fetch_date:
            return {
                "status": "future_trade_date", "bars": [], "error": "future_trade_date",
                "requested_day": day, "fetch_date": fetch_date,
                "requests": 0, "pages": 0, "bar_count": 0,
                "estimated_offset": None, "offset_used": None,
                "grid_detected": None, "normalized_grid": None,
                "returned_dates": [],
            }
        max_req = max(1, min(int(max_requests), _MIN_1_MAX_REQUESTS))
        max_off = max(0, min(int(max_offset), _MIN_1_MAX_OFFSET))
        estimated = _estimate_1min_offset_bars(day, raw_daily_dates, fetch_now)
        start = max(0, min(max_off, estimated - _MIN_1_BAR_COUNT))
        t0 = time.time()
        requests = 0
        pages = 0
        returned_dates: list[str] = []
        last_error: Optional[str] = None
        last_status = "not_found"
        try:
            et = _import_easytdx()
            if et is None:
                return {
                    "status": "unavailable", "bars": [], "error": "easy_tdx_unavailable",
                    "requested_day": day, "fetch_date": fetch_date,
                    "requests": 0, "pages": 0, "bar_count": 0,
                    "estimated_offset": estimated, "offset_used": start,
                    "grid_detected": None, "normalized_grid": None,
                    "returned_dates": [],
                }
            client = self._get_client()
            if client is None:
                return {
                    "status": "unavailable", "bars": [], "error": "tdx_client_unavailable",
                    "requested_day": day, "fetch_date": fetch_date,
                    "requests": 0, "pages": 0, "bar_count": 0,
                    "estimated_offset": estimated, "offset_used": start,
                    "grid_detected": None, "normalized_grid": None,
                    "returned_dates": [],
                }
            market, c = _resolve(code)
            while requests < max_req:
                if start > max_off:
                    last_status = "offset_limit"
                    last_error = f"offset>{max_off}"
                    break
                try:
                    with self._lock:
                        df = client.get_stock_kline(
                            market=market,
                            code=c,
                            period=et.Period.MIN_1,
                            start=int(start),
                            count=_MIN_1_PAGE_SIZE,
                            adjust=et.Adjust.NONE,
                        )
                except Exception as exc:
                    last_status = "error"
                    last_error = f"{type(exc).__name__}: {exc}"
                    break
                requests += 1
                pages += 1
                if df is None or getattr(df, "empty", True):
                    last_status = "empty"
                    last_error = "empty_response"
                    break
                try:
                    records = df.to_dict("records")
                except Exception as exc:
                    last_status = "error"
                    last_error = f"{type(exc).__name__}: {exc}"
                    break
                kbars = _convert_kbars(code, records) if records else []
                window = _dedupe_ascending(
                    [bar for bar in kbars if int(bar.timestamp or 0) > 0]
                )
                if not window:
                    last_status = "malformed"
                    last_error = "invalid_timestamps"
                    break
                dates = sorted({
                    _bar_date(bar) for bar in window if _bar_date(bar)
                })
                returned_dates = dates
                target_bars = [bar for bar in window if _bar_date(bar) == day]
                if target_bars:
                    normalized, status, detail, grid = normalize_1min_day_bars(
                        day, target_bars
                    )
                    if status == "ok":
                        elapsed = (time.time() - t0) * 1000
                        grid_detected = (
                            "start" if grid == "start_shifted" else "endpoint"
                        )
                        result = {
                            "status": "ok",
                            "bars": normalized,
                            "error": None,
                            "requested_day": day,
                            "fetch_date": fetch_date,
                            "requests": requests,
                            "pages": pages,
                            "bar_count": len(normalized),
                            "estimated_offset": estimated,
                            "offset_used": int(start),
                            "grid_detected": grid_detected,
                            "normalized_grid": "endpoint",
                            "returned_dates": dates,
                        }
                        if self._logger:
                            self._logger.api(
                                "tdx", "1min_kline_for_date", ok=True,
                                elapsed_ms=elapsed,
                                note=(
                                    f"{code} {day} n={len(normalized)} "
                                    f"start={start} req={requests} grid={grid_detected}"
                                ),
                            )
                        return result
                    if status == "malformed":
                        last_status = "malformed"
                        last_error = detail or "malformed_minute_bars"
                        break
                    if status == "incomplete":
                        missing = _MIN_1_BAR_COUNT - len(target_bars)
                        older_count = sum(
                            1 for d in dates if d < day
                        )
                        newer_count = sum(
                            1 for d in dates if d > day
                        )
                        shift = 0
                        if older_count == 0 and newer_count > 0:
                            shift = max(60, missing)
                        elif newer_count == 0 and older_count > 0:
                            shift = -max(60, missing)
                        else:
                            minutes = sorted(
                                datetime.fromtimestamp(
                                    int(bar.timestamp) / 1000.0, _CST
                                ).hour * 60
                                + datetime.fromtimestamp(
                                    int(bar.timestamp) / 1000.0, _CST
                                ).minute
                                for bar in target_bars
                            )
                            if minutes and minutes[0] > 9 * 60 + 31:
                                shift = max(60, missing)
                            elif minutes and minutes[-1] < 14 * 60 + 59:
                                shift = -max(60, missing)
                        if shift:
                            new_start = max(0, min(max_off, start + shift))
                            if new_start != start and requests < max_req:
                                start = new_start
                                last_status = "incomplete"
                                last_error = detail or "minute_bars_incomplete"
                                continue
                        last_status = "incomplete"
                        last_error = detail or f"bar_count={len(target_bars)}"
                        break
                    last_status = status
                    last_error = detail
                    break
                if not dates:
                    last_status = "malformed"
                    last_error = "no_dates"
                    break
                min_date, max_date = dates[0], dates[-1]
                if day < min_date:
                    gap = max(1, _weekday_count_after(day, min_date))
                    shift = max(_MIN_1_BAR_COUNT, gap * _MIN_1_BAR_COUNT)
                    new_start = min(max_off, start + shift)
                    if new_start == start or requests >= max_req:
                        last_status = "offset_limit" if new_start == start else "not_found"
                        last_error = "target_older_than_window"
                        break
                    start = new_start
                    last_status = "not_found"
                    last_error = "target_older_than_window"
                    continue
                if day > max_date:
                    gap = max(1, _weekday_count_after(max_date, day))
                    shift = max(_MIN_1_BAR_COUNT, gap * _MIN_1_BAR_COUNT)
                    new_start = max(0, start - shift)
                    if new_start == start or requests >= max_req:
                        last_status = "not_found"
                        last_error = "target_newer_than_window"
                        break
                    start = new_start
                    last_status = "not_found"
                    last_error = "target_newer_than_window"
                    continue
                # 窗口跨越目标日但该日无 bar（停牌/无数据），不猜测
                last_status = "missing_date"
                last_error = "target_date_absent"
                break
        except _TdxUnavailable as exc:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api(
                    "tdx", "1min_kline_for_date", ok=False,
                    elapsed_ms=elapsed, error=str(exc),
                )
            return {
                "status": "unavailable", "bars": [], "error": str(exc),
                "requested_day": day, "fetch_date": fetch_date,
                "requests": requests, "pages": pages, "bar_count": 0,
                "estimated_offset": estimated, "offset_used": int(start),
                "grid_detected": None, "normalized_grid": None,
                "returned_dates": returned_dates,
            }
        except Exception as exc:
            last_status = "error"
            last_error = f"{type(exc).__name__}: {exc}"
        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api(
                "tdx", "1min_kline_for_date", ok=False,
                elapsed_ms=elapsed,
                error=last_error,
                note=f"{code} {day} req={requests} start={start}",
            )
        return {
            "status": last_status,
            "bars": [],
            "error": last_error,
            "requested_day": day,
            "fetch_date": fetch_date,
            "requests": requests,
            "pages": pages,
            "bar_count": 0,
            "estimated_offset": estimated,
            "offset_used": int(start),
            "grid_detected": None,
            "normalized_grid": None,
            "returned_dates": returned_dates,
        }

    def get_minute_kline(self, code: str) -> list[KBar]:
        """当日 1 分钟 K（MIN_1，真实 OHLC；非分时接口）。"""
        t0 = time.time()
        try:
            et = _import_easytdx()
            if et is None:
                return []
            client = self._get_client()
            if client is None:
                return []
            market, c = _resolve(code)
            with self._lock:
                df = client.get_stock_kline(
                    market=market, code=c, period=et.Period.MIN_1,
                    count=240, adjust=et.Adjust.NONE,
                )
            kbars = (_convert_kbars(code, df.to_dict("records"))
                     if not df.empty else [])
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "minute_kline", ok=bool(kbars),
                                 elapsed_ms=elapsed, note=f"n={len(kbars)}")
            return kbars
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "minute_kline", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return []

    # ─── 行情 ───

    def get_quote(self, code: str) -> Optional[Quote]:
        quotes = self.batch_get_quotes([code])
        return quotes[0] if quotes else None

    def batch_get_quotes(self, codes: list[str]) -> list[Quote]:
        """批量行情（MAC 自定义字段集，含五档封单）。单次最多 80 只，自动分片。"""
        t0 = time.time()
        try:
            et = _import_easytdx()
            if et is None:
                return []
            client = self._get_client()
            if client is None:
                return []
            fields = self._quote_fields()
            result: list[Quote] = []
            for i in range(0, len(codes), 80):
                chunk = codes[i:i + 80]
                stocks = [_resolve(c) for c in chunk]
                with self._lock:
                    df = client.get_stock_quotes(stocks, fields)
                if df is not None and not df.empty:
                    for r in df.to_dict("records"):
                        q = _to_quote(r)
                        if q is not None:
                            result.append(q)
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "batch_quotes", ok=bool(result),
                                 elapsed_ms=elapsed, note=f"n={len(result)}")
            return result
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "batch_quotes", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return []

    # ─── prep 盘后复盘采集（错误契约：transport 失败抛异常，由采集器捕获记 error）───

    def get_market_breadth_rows(self, count: int = 6000) -> list[dict]:
        """全 A 实时行情行（市场宽度五合一原始素材）。

        get_stock_quotes_list 内部自动分页（多次串行请求，复用 _lock）；
        **必须显式传 count≈6000**（默认只回 80 条）。返回行已归一化
        （numpy 标量 → native，NaN → None），仅保留 _BREADTH_KEYS 字段。
        """
        t0 = time.time()
        et = _import_easytdx()
        if et is None:
            raise RuntimeError("easy_tdx 不可用")
        client = self._get_client()
        if client is None:
            raise RuntimeError("tdx 连接不可用")
        with self._lock:
            df = client.get_stock_quotes_list(
                category=et.Category.A, start=0, count=count,
                fields=self._preset.COMMON,
            )
        rows = [{k: _normalize_value(r.get(k)) for k in _BREADTH_KEYS}
                for r in (df.to_dict("records") if df is not None and not df.empty else [])]
        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api("tdx", "market_breadth_rows", ok=bool(rows),
                             elapsed_ms=elapsed, note=f"n={len(rows)}")
        # 空结果不上抛：由 prep 采集器按 sample_n 判定 empty_suspicious（契约：
        # provider 只在 transport 失败时抛异常，不替上层判定数据充分性）
        return rows

    def get_announcements(self, code: str, count: int = 30, page: int = 1) -> list[dict]:
        """cninfo 个股公告单页（title/type/date/url），最新在前。

        独立于 MacClient 的 HTTP 客户端（巨潮，无反爬）。失败抛异常（采集契约）。
        date 统一序列化为 "YYYY-MM-DD" 字符串，便于 JSON 落库与窗口过滤。
        """
        _import_easytdx()  # 确保 easy_tdx 可用（CninfoClient 随包分发）
        from easy_tdx.cninfo import CninfoClient
        c = code.upper()
        if c.startswith(("SH", "SZ", "BJ")):
            c = c[2:]
        t0 = time.time()
        try:
            df = CninfoClient().get_announcements(c, count=count, page=page)
        except Exception as e:
            raise RuntimeError(f"cninfo 公告拉取失败 {c} page={page}: {e}") from e
        out: list[dict] = []
        for r in (df.to_dict("records") if df is not None and not df.empty else []):
            d = r.get("date")
            fmt = getattr(d, "strftime", None)
            out.append({
                "title": str(r.get("title", "")),
                "type": str(r.get("type", "") or ""),
                "date": fmt("%Y-%m-%d") if callable(fmt) else str(d or ""),
                "url": str(r.get("url", "") or r.get("pdf_url", "") or ""),
            })
        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api("tdx", "announcements", ok=True,
                             elapsed_ms=elapsed, note=f"{c} p{page} n={len(out)}")
        return out

    # ─── 复盘分新增（日 K；错误契约：transport 失败抛异常，单 code 失败跳过）───

    def batch_get_daily_klines(self, codes: list[str], days: int = 120,
                               end_date: str | None = None) -> dict[str, list[KBar]]:
        """批量日 K（**不复权 NONE**，owner 文档口径），逐 code 串行 0.05s。

        ``end_date`` 非空时丢弃晚于该日的 bar（PIT 防护），并按日期差把请求根数
        扩到足以覆盖历史窗口（否则最新 N 根永远到不了历史 end_date）。
        每根 bar 标注 ``price_basis="none"``，与旧 QFQ/未知数据显式区隔。
        连接层不可用直接抛 RuntimeError；成功但某 code 无数据则不写入结果
        （由上层记 ``missing``）。
        """
        t0 = time.time()
        et = _import_easytdx()
        if et is None:
            raise RuntimeError("easy_tdx 不可用")
        client = self._get_client()
        if client is None:
            raise RuntimeError("tdx 连接不可用")
        wanted = [str(code) for code in (codes or []) if code]
        out: dict[str, list[KBar]] = {}
        failures = 0
        request_count = _kline_request_count(days, end_date)
        for code in wanted:
            try:
                market, c = _resolve(code)
                with self._lock:
                    df = client.get_stock_kline(
                        market=market, code=c, period=et.Period.DAILY,
                        count=request_count, adjust=et.Adjust.NONE,
                    )
                records = (df.to_dict("records")
                           if df is not None and not df.empty else [])
                bars = _convert_kbars(code, records) if records else []
                for bar in bars:
                    bar.price_basis = "none"
                if end_date:
                    bars = [bar for bar in bars if _bar_date(bar) <= end_date]
                if bars:
                    out[code] = bars[-int(days):] if days else bars
            except Exception:
                failures += 1
            time.sleep(0.05)   # TDX 日 K 限速（方案 §10.3）
        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api("tdx", "batch_daily_klines", ok=bool(out),
                             elapsed_ms=elapsed,
                             note=f"{len(out)}/{len(wanted)} failed={failures}")
        return out

    def get_index_daily(self, code: str, days: int = 120) -> list[KBar]:
        """指数日 K（不复权，points）；transport 失败抛异常，成功无数据返回 []。"""

        t0 = time.time()
        et = _import_easytdx()
        if et is None:
            raise RuntimeError("easy_tdx 不可用")
        client = self._get_client()
        if client is None:
            raise RuntimeError("tdx 连接不可用")
        market, c = _resolve(code)
        try:
            with self._lock:
                df = client.get_stock_kline(
                    market=market, code=c, period=et.Period.DAILY,
                    count=max(int(days), 1), adjust=et.Adjust.NONE,
                )
        except Exception as e:
            raise RuntimeError(f"指数日 K 拉取失败 {code}: {e}") from e
        bars = _to_kbars(df.to_dict("records")) if df is not None and not df.empty else []
        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api("tdx", "index_daily", ok=bool(bars),
                             elapsed_ms=elapsed, note=f"{code} n={len(bars)}")
        return bars[-int(days):] if days else bars

    # ─── 宏观扰动（扩展行情日 K；错误契约：失败抛异常）────────────────────────

    def get_macro_quotes(self, specs: list, trade_date: str) -> dict[str, dict]:
        """扩展行情日 K → 宏观记录（日经/A50 期指、美债、COMEX 金/沪金）。

        口径由 spec 声明：``same_day_close=True`` 取 ``<= trade_date`` 的最后一根
        （同日收盘，夜盘归下一交易日 bar）；否则取 ``< trade_date`` 的最后一根。
        与运行时刻解耦，`--recompute` 可重放；`GC00W` 无数据时自动尝试
        `SH_GOLD/Au99.99`。transport/解析失败抛 RuntimeError（由门面回退）。
        """
        t0 = time.time()
        client = self._get_macro_client()
        if client is None:
            detail = f": {self._macro_error}" if self._macro_error else ""
            raise RuntimeError(f"tdx 扩展行情不可用{detail}")
        ExMarket, Period = _ex_enums()
        wanted: list[tuple] = []
        for spec in specs or []:
            for market_name, code in getattr(spec, "tdx", ()) or ():
                try:
                    market = int(getattr(ExMarket, market_name))
                except (AttributeError, TypeError, ValueError):
                    continue
                wanted.append((spec, market_name, market, code))
        if not wanted:
            return {}

        out: dict[str, dict] = {}
        errors: list[str] = []
        with self._lock:
            for spec, market_name, market, code in wanted:
                if spec.key in out:          # 前序候选已命中（COMEX 优先于沪金）
                    continue
                try:
                    df = client.goods_kline(market, code, Period.DAILY, 0, 10)
                except Exception as exc:
                    errors.append(f"{market_name}/{code}: {type(exc).__name__}: {exc}")
                    continue
                rec = _macro_record_from_kline(
                    spec, df, trade_date, market_name, code)
                if rec:
                    out[spec.key] = rec
        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api("tdx", "macro_quotes", ok=bool(out), elapsed_ms=elapsed,
                             note=f"n={len(out)} errs={len(errors)}")
        if not out and errors:
            raise RuntimeError("tdx 宏观日 K 全部失败：" + "；".join(errors))
        return out

    # ─── 集合竞价 ───

    def get_auction(self, code: str) -> list[dict]:
        """个股当日集合竞价盘口（仅当日 9:25 后可用，盘后仍可拉取，无历史回看）。

        返回 [{'time','price','matched','unmatched'}, ...]；非交易时段/失败返回 []。
        """
        t0 = time.time()
        try:
            et = _import_easytdx()
            if et is None:
                return []
            client = self._get_client()
            if client is None:
                return []
            market, c = _resolve(code)
            with self._lock:
                df = client.get_auction(market=market, code=c)
            items = _to_auction_items(df.to_dict("records")) if not df.empty else []
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "auction", ok=bool(items),
                                 elapsed_ms=elapsed, note=f"{code} n={len(items)}")
            return items
        except Exception as e:
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("tdx", "auction", ok=False,
                                 elapsed_ms=elapsed, error=str(e))
            return []

    def get_opening_print(self, code: str, trade_date: str, *,
                          count: int = 10000,
                          retrieved_at: str | None = None,
                          max_pages: int = 3) -> dict:
        """真实 09:25 opening print（指定日期逐笔成交 → 唯一开盘撮合记录）。

        ``MacClient.get_transactions(market, code, count, start=0, date=YYYYMMDD)``
        返回当日逐笔且**页间非全局时间序**；解析器只接受 09:25 分钟行。首屏
        满页且未找到 09:25 行时按 ``start=count, 2*count...`` 有界补页（最多
        ``max_pages`` 页）；仍满页截断且未找到时为明确 ``unknown``，不声称
        已确认缺失。无记录/冲突/请求错误都返回显式 ``status``（不伪造开盘价，
        不将 09:30 当开盘）。注意 TDX 逐笔在 09:25 后可能存在发布延迟；缺失
        保持未知，调用方可稍后重试。
        """

        from dragon_quant.infra.assets import opening_prints as op

        from dragon_quant.infra import clock

        stamp = retrieved_at or clock.now(_CST).isoformat(timespec="seconds")
        day = op._norm_date(trade_date)
        if day is None:
            return op.parse_transaction_rows(
                [], trade_date=str(trade_date), code=str(code),
                retrieved_at=stamp, source=op.SOURCE_TDX_TRANSACTIONS)
        if day > clock.now(_CST).strftime("%Y-%m-%d"):
            return op._failed_record(
                trade_date=day, code=str(code), status="invalid_date",
                reason="future_trade_date", retrieved_at=stamp,
                source=op.SOURCE_TDX_TRANSACTIONS)
        try:
            et = _import_easytdx()
            if et is None:
                raise RuntimeError("easy_tdx 不可用")
            client = self._get_client()
            if client is None:
                raise RuntimeError("tdx 连接不可用")
            market, c = _resolve(str(code))
            page_size = max(int(count), 1)
            pages = max(int(max_pages), 1)
            records: list[dict] = []
            truncated = False
            any_full_page = False

            def _has_valid_opening(row) -> bool:
                if not isinstance(row, dict):
                    return False
                if not op.is_opening_minute(row.get("time")):
                    return False
                price = row.get("price")
                lots = row.get("vol") if "vol" in row else row.get("lots")
                if isinstance(price, bool) or not isinstance(price, (int, float)):
                    return False
                if isinstance(lots, bool) or not isinstance(lots, (int, float)):
                    return False
                return price > 0 and lots > 0

            for page in range(pages):
                with self._lock:
                    df = client.get_transactions(
                        market=market, code=c, count=page_size,
                        start=page * page_size,
                        date=int(day.replace("-", "")),
                    )
                page_records = (
                    df.to_dict("records")
                    if df is not None and not getattr(df, "empty", True) else [])
                records.extend(page_records)
                full_page = len(page_records) >= page_size
                any_full_page = any_full_page or full_page
                if not full_page:
                    break
                if any(_has_valid_opening(row) for row in page_records):
                    break
                truncated = page == pages - 1
            result = op.parse_transaction_rows(
                records, trade_date=day, code=str(code), retrieved_at=stamp,
                source=op.SOURCE_TDX_TRANSACTIONS,
                fetched_count=len(records), requested_count=page_size)
            if truncated and result.get("status") == "missing":
                result = op._failed_record(
                    trade_date=day, code=str(code), status="unknown",
                    reason="transactions_truncated", retrieved_at=stamp,
                    source=op.SOURCE_TDX_TRANSACTIONS,
                    fetched_count=len(records), requested_count=page_size)
            result["request_may_be_truncated"] = bool(truncated or any_full_page)
            ok = result.get("status") == "ok"
            if self._logger:
                self._logger.api("tdx", "opening_print", ok=ok,
                                 elapsed_ms=0.0,
                                 note=f"{code} {day} n={len(records)} "
                                      f"status={result.get('status')}")
            return result
        except Exception as exc:
            result = op._failed_record(
                trade_date=day, code=str(code), status="error",
                reason=f"{type(exc).__name__}: {exc}", retrieved_at=stamp,
                source=op.SOURCE_TDX_TRANSACTIONS,
                fetched_count=None, requested_count=int(count))
            if self._logger:
                self._logger.api("tdx", "opening_print", ok=False,
                                 elapsed_ms=0.0,
                                 error=str(exc))
            return result

    def get_auction_snapshot(self, code: str) -> dict | None:
        """当日 09:25 竞价终态：取 ``get_auction`` 的最后一根。

        TDX 竞价接口只返回当日数据（无历史回看），调用方只在
        ``trade_date == today`` 的 T+1 反馈补采里使用。失败/无数据返回 None。
        ``amount`` 为竞价成交额（元）= 匹配价 × 累计匹配量。
        """
        items = self.get_auction(code)
        if not items:
            return None
        last = max(items, key=lambda item: str(item.get("time") or ""))
        price = _f(last.get("price"))
        matched = int(_f(last.get("matched")))
        if price <= 0:
            return None
        return {
            "price": price,
            "amount": price * matched,
            "matched": matched,
            "unmatched": int(_f(last.get("unmatched"))),
        }

    def get_5min_kline_for_date(self, code: str, date: str) -> list[KBar]:
        """指定交易日的 5 分钟 K 线（按 bar 日期过滤；不可用返回 ``[]``）。

        取最近 96 根（两日）再过滤到目标日，覆盖盘后当日 48 根且容忍跨日缓存。
        方法沿用 ``get_5min_kline`` 的旧契约：transport/解析失败返回空，不抛异常
        （缺失由 ``t1_intraday`` 采集器降级为 ``close_only``）。
        """
        try:
            bars = self.get_5min_kline(code, bars=96)
        except Exception:
            return []
        return [bar for bar in bars if _bar_date(bar) == date]
