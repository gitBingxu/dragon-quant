"""账户命名行情缓存适配器（Adapter + Cache-Aside）。

只通过 ``AccountSimulator(data=...)`` 注入，不改 BS 规则/参数/候选池/撮合。
实现 ``MarketData`` 的 ``daily/calendar/intraday/try_intraday`` 契约：

* 命名 SQLite 缓存（:mod:`market_cache_store`）固定创建时最新完整交易日为
  ``anchor_date``；日K/5分钟K 截断在该日 15:00，更晚的交易日请求明确报错。
* 日K 以固定 anchor 代入既有请求根数公式计算等价窗口；未命中才经 TDX 完整历史
  响应接口按需补采，校验后入库；切片返回时首根 ``pct/chg=0`` 与旧响应窗口一致。
* 5分钟K 一次有界回溯响应按上海交易日拆分：完整 48 根入库；响应中部分/未返回
  记录为稳定 ``observed_unavailable``（允许既有日K兜底）；空响应/传输/解析失败
  重试后仍失败显式终止，绝不永久负缓存。
* 仅缓存模式（``only=True``）使用只读连接、不触网、不写盘；未知覆盖缺口抛
  :class:`MarketCacheGapError`（带 code/period/date），不被 ``try_intraday`` 或
  事后补算的广泛异常捕获吞掉。
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Optional

from dragon_quant.infra import clock
from dragon_quant.infra.models import KBar
from dragon_quant.review_account.market import (
    SHANGHAI, DataCoverageError, event_date, validate_bars,
)
from dragon_quant.review_account.market_cache_store import (
    CONTRACT_VERSION, DATA_VERSION, SCHEMA_VERSION, AccountMarketStore,
    MarketCacheConflictError, MarketCacheCorruptError, MarketCacheCutoffError,
    MarketCacheError, MarketCacheFetchError, MarketCacheGapError,
    MarketCacheUsageError, _bar_is_valid, validate_cache_name,
)

_INDEX_CODE = "SH000001"
_FETCH_MAX_ATTEMPTS = 2
_ANCHOR_CLOSE_GATE = "15:05"
_DEFAULT_PROVIDER_NAME = "tdx"


def close_gate_stage(moment: datetime) -> str:
    """上海时点阶段：15:05 前 ``preclose``、之后 ``postclose``。

    anchor 收盘门禁与 Web 自动命名共用同一门限，避免两处阈值漂移。
    """
    return "postclose" if moment.strftime("%H:%M") >= _ANCHOR_CLOSE_GATE else "preclose"


def auto_cache_name(moment: Optional[datetime] = None) -> str:
    """Web 自动模式命名缓存名：上海自然日 + 收盘阶段，稳定且只含安全文件名字符。"""
    now = moment or clock.now(SHANGHAI)
    return f"webui-{now.strftime('%Y%m%d')}-{close_gate_stage(now)}"


def _provider_name(provider) -> str:
    if provider is None:
        return _DEFAULT_PROVIDER_NAME
    return str(getattr(provider, "name", None) or type(provider).__name__)


def _norm_day(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 10:
        text = text[:10]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        # 与既有调用一致：非法日期交由原有逻辑报错，不静默替换。
        return text


def _beyond_anchor(day: str, anchor: str) -> bool:
    """day 晚于 anchor 且期间存在工作日（周末请求允许按既有日历排除）。"""
    if day <= anchor:
        return False
    try:
        current = date.fromisoformat(anchor) + timedelta(days=1)
        end = date.fromisoformat(day)
    except ValueError:
        return day > anchor
    while current <= end:
        if current.weekday() < 5:
            return True
        current += timedelta(days=1)
    return False


def _bar_tuple(bar: KBar) -> list:
    return [
        int(bar.timestamp), float(bar.open), float(bar.high), float(bar.low),
        float(bar.close), float(bar.volume), float(bar.chg), float(bar.pct),
        float(bar.turnover), float(bar.amount), str(bar.price_basis),
    ]


class CachedAccountMarket:
    """``MarketData`` 的命名缓存适配器（惰性初始化，不触网直到首次真实访问）。"""

    def __init__(self, *, name: str, provider=None, only: bool = False,
                 cache_root=None, clamp_calendar_end: bool = False) -> None:
        self.name = validate_cache_name(name)
        self.only = bool(only)
        # 仅 Web 自动模式开启：calendar 的请求 end 晚于固定 anchor 时收敛到
        # anchor（与普通 Web 按最后快照落库一致）；daily/intraday 仍严格 cutoff。
        self.clamp_calendar_end = bool(clamp_calendar_end)
        self._provider = provider
        self._store = AccountMarketStore(self.name, cache_root=cache_root,
                                         readonly=self.only)
        self._metadata: Optional[dict] = None
        self._provider_name: Optional[str] = None if provider is None else _provider_name(provider)
        # (identity, anchor) -> 已发布冻结视图分档行列表（按 requested_upper 升序）
        self._memory_daily_views: dict[tuple, list[dict]] = {}
        # (identity, anchor, requested_upper) -> 该冻结视图边界内的行情行
        self._memory_daily_view_bars: dict[tuple, list[KBar]] = {}
        # (identity, day) -> (coverage dict, complete bars or None)
        self._memory_intraday: dict[tuple, tuple[dict, Optional[list[KBar]]]] = {}

        self.daily_hits = 0
        self.daily_misses = 0
        self.intraday_hits = 0
        self.intraday_misses = 0
        self.tdx_daily_calls = 0
        self.tdx_intraday_calls = 0
        self.unknown_gaps = 0
        self.observed_unavailable = 0
        self.observed_reasons: Counter = Counter()
        self.daily_missing = 0
        self._elapsed_daily_ms = 0.0
        self._elapsed_intraday_ms = 0.0
        self._started_monotonic = clock.monotonic()
        self._digest = hashlib.sha256()

    # ─── 基础辅助 ────────────────────────────────────────────────────────

    @staticmethod
    def _now() -> datetime:
        return clock.now(SHANGHAI)

    def _today_str(self) -> str:
        return self._now().strftime("%Y-%m-%d")

    def _now_ms(self) -> int:
        return int(self._now().timestamp() * 1000)

    def _digest_feed(self, record: dict) -> None:
        payload = json.dumps(record, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False)
        self._digest.update(payload.encode("utf-8"))
        self._digest.update(b"\n")

    def _identity(self, code: str) -> tuple[str, str, str, str]:
        provider = self._provider
        resolver = getattr(provider, "instrument_identity", None) if provider is not None else None
        if not callable(resolver):
            from dragon_quant.infra.provider.tdx import instrument_identity
            resolver = instrument_identity
        market, tdx_code, kind = resolver(code)
        provider_name = self._provider_name or _provider_name(provider)
        return (provider_name, str(market), str(kind), str(tdx_code))

    def _invalidate_daily_memory(self, identity) -> None:
        for key in list(self._memory_daily_views):
            if key[0] == identity:
                self._memory_daily_views.pop(key, None)
        for key in list(self._memory_daily_view_bars):
            if key[0] == identity:
                self._memory_daily_view_bars.pop(key, None)

    def _invalidate_intraday_memory(self, identity) -> None:
        for key in list(self._memory_intraday):
            if key[0] == identity:
                self._memory_intraday.pop(key, None)

    def _load_intraday_coverage(self, identity, day: str) -> Optional[dict]:
        key = (identity, day)
        cached = self._memory_intraday.get(key)
        if cached is not None:
            return cached[0]
        cov = self._store.get_intraday_coverage(identity, day)
        if cov is not None:
            self._memory_intraday[key] = (cov, None)
        return cov

    # ─── 元数据 / 固定截止日 ─────────────────────────────────────────────

    def _check_provider_compatible(self, meta: dict) -> None:
        meta_provider = meta.get("provider")
        if self._provider is not None:
            current = _provider_name(self._provider)
            if meta_provider and current != meta_provider:
                raise MarketCacheUsageError(
                    f"命名缓存 {self.name} 由 provider={meta_provider} 创建，"
                    f"当前 provider={current} 不兼容；请新建缓存名称")
        if meta_provider:
            self._provider_name = meta_provider

    def _ensure_metadata(self, initial_start: str, code: str, period: str,
                         day: str) -> dict:
        if self._metadata is not None:
            return self._metadata
        existing = self._store.read_metadata()
        if self.only:
            if existing is None:
                self.unknown_gaps += 1
                raise MarketCacheGapError(
                    f"命名缓存 {self.name} 不存在：code={code} period={period} "
                    f"date={day}（--market-cache-only 只读且不创建缓存，请先用 "
                    f"--market-cache {self.name} 冷启动）",
                    code=code, period=period, date=day)
            self._check_provider_compatible(existing)
            self._metadata = existing
            return existing
        if existing is not None:
            self._check_provider_compatible(existing)
            self._metadata = existing
            return existing

        if self._provider is None:
            raise MarketCacheUsageError(
                f"命名缓存 {self.name} 尚未建立且未提供行情 provider，无法首次采集")
        now = self._now()
        today = now.strftime("%Y-%m-%d")
        start_day = _norm_day(initial_start)
        try:
            days_init = max(260, (date.fromisoformat(today)
                                  - date.fromisoformat(start_day)).days + 90)
        except ValueError:
            days_init = 260
        fetch = None
        validated = False
        last_error = "unknown"
        for _ in range(_FETCH_MAX_ATTEMPTS):
            fetch = self._fetch_daily_once(_INDEX_CODE, days_init, today)
            if fetch.status != "ok" or not fetch.bars:
                last_error = f"{fetch.status}: {fetch.error or '空响应'}"
                continue
            invalid = self._daily_bars_invalid(fetch.bars)
            if invalid:
                last_error = invalid
                continue
            validated = True
            break
        if (not validated or fetch is None or fetch.status != "ok"
                or not fetch.bars):
            raise MarketCacheFetchError(
                f"命名缓存 {self.name} 建立失败：无法获取上证指数日K确定截止日"
                f"（{last_error}）")
        today_hm = now.strftime("%H:%M")
        post_close = close_gate_stage(now) == "postclose"
        eligible = []
        for bar in fetch.bars:
            bar_day = event_date(bar.timestamp)
            if bar_day < today or (bar_day == today and post_close):
                eligible.append(bar_day)
        if not eligible:
            raise MarketCacheFetchError(
                f"命名缓存 {self.name} 建立失败：上证指数日K无完整收盘交易日"
                f"（today={today} {today_hm}）")
        anchor_date = max(eligible)
        index_bars = [bar for bar in fetch.bars
                      if event_date(bar.timestamp) <= anchor_date]
        if not index_bars:
            raise MarketCacheFetchError(
                f"命名缓存 {self.name} 建立失败：截止日 {anchor_date} 前无有效指数日K")
        import uuid
        now_ms = int(now.timestamp() * 1000)
        metadata = {
            "schema_version": str(SCHEMA_VERSION),
            "contract_version": CONTRACT_VERSION,
            "data_version": DATA_VERSION,
            "provider": _provider_name(self._provider),
            "name": self.name,
            "cache_id": uuid.uuid4().hex,
            "anchor_date": anchor_date,
            "created_at_ms": str(now_ms),
            "created_at_iso": now.isoformat(),
        }
        response_count = len(fetch.bars)
        history_exhausted = response_count < int(fetch.requested_count or 0)
        meta = self._store.initialize(
            metadata=metadata,
            index_identity=self._identity(_INDEX_CODE),
            index_bars=index_bars,
            requested_days=days_init,
            requested_count=int(fetch.requested_count or 0),
            response_count=response_count,
            history_exhausted=history_exhausted,
            fetch_date=today,
            now_ms=now_ms)
        self._check_provider_compatible(meta)
        self._metadata = meta
        return meta

    @staticmethod
    def _created_day(meta: dict) -> Optional[str]:
        iso = meta.get("created_at_iso")
        if iso:
            try:
                moment = datetime.fromisoformat(str(iso))
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=SHANGHAI)
                return moment.astimezone(SHANGHAI).strftime("%Y-%m-%d")
            except ValueError:
                pass
        try:
            return datetime.fromtimestamp(
                int(meta.get("created_at_ms")) / 1000.0, SHANGHAI
            ).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def historical_day(self, day: str) -> bool:
        """命名缓存按创建时的上海自然日固定当日/历史分类边界。

        同份缓存跨自然日重放（热/仅缓存）与创建当日保持完全相同的
        ``historical_events`` 分类，避免 anchor 当日缺日K/停牌或分时缺失观测
        的语义在次日漂移；普通 ``MarketData`` 仍使用 wall-clock。
        """
        day_norm = _norm_day(day)
        meta = self._metadata
        if meta is None:
            meta = self._store.read_metadata()
            if meta is not None:
                self._metadata = meta
        if meta is not None:
            created_day = self._created_day(meta)
            if created_day:
                return day_norm < created_day
        return day_norm < self._today_str()

    def verify_daily_missing(self, code: str, day: str,
                             history: Optional[list[KBar]] = None) -> None:
        """缺日K行能否沿用停牌分类：仅限本次实际视图的验证边界内。

        ``history`` 是本次实际交给策略的冻结视图切片（由 ``historical_events``
        传入）；边界判断使用该视图的首/末日期，而不是物理库全量首尾，避免
        向前补采后把旧视图边界外的缺行改判为停牌。
        未观测的新股/停牌/陈旧末端保守报错：仅缓存模式报已知 code/period/date
        的 :class:`MarketCacheGapError`，补采模式报 :class:`MarketCacheFetchError`。
        """
        day_norm = _norm_day(day)
        if self._metadata is None:
            meta = self._store.read_metadata()
            if meta is not None:
                self._metadata = meta
        if self._metadata is None:
            self.daily_missing += 1
            if self.only:
                self.unknown_gaps += 1
                raise MarketCacheGapError(
                    f"命名缓存 {self.name} 仅缓存模式缺少经核验的日K覆盖："
                    f"code={code} period=day date={day_norm}",
                    code=code, period="day", date=day_norm)
            raise MarketCacheFetchError(
                f"命名缓存 {self.name} 日K缺行无法验证覆盖：code={code} "
                f"period=day date={day_norm}（缓存尚未建立）")
        anchor = self._metadata["anchor_date"]
        bars: list[KBar]
        if history is not None:
            bars = list(history)
        else:
            identity = self._identity(code)
            try:
                days_req = max(
                    260, (date.fromisoformat(anchor)
                          - date.fromisoformat(day_norm)).days + 90)
            except ValueError:
                days_req = 260
            view = self._select_daily_view(identity, anchor, days_req)
            bars = (self._load_daily_view_bars(identity, anchor, view)
                    if view is not None else [])
        if bars:
            first_date = event_date(bars[0].timestamp)
            last_date = event_date(bars[-1].timestamp)
            if first_date <= day_norm <= last_date:
                return
            bounds = f"first={first_date} last={last_date} anchor={anchor}"
        else:
            bounds = f"无已验证日K覆盖 anchor={anchor}"
        self.daily_missing += 1
        if self.only:
            self.unknown_gaps += 1
            raise MarketCacheGapError(
                f"命名缓存 {self.name} 仅缓存模式缺少经核验的日K覆盖："
                f"code={code} period=day date={day_norm}（{bounds}）",
                code=code, period="day", date=day_norm)
        raise MarketCacheFetchError(
            f"命名缓存 {self.name} 日K缺行位于未验证覆盖边界之外："
            f"code={code} period=day date={day_norm}（{bounds}）；"
            "保守报错，不判为停牌；请新建缓存名称重新采集")

    # ─── provider 调用（完整响应 + 显式状态） ────────────────────────────

    def _fetch_daily_once(self, code: str, days: int, end_date: str):
        self.tdx_daily_calls += 1
        provider = self._provider
        if provider is None:
            raise MarketCacheUsageError(
                f"命名缓存 {self.name} 缺少 provider，禁止联网补采")
        fn = getattr(provider, "get_kline_history", None)
        defines_new = (
            callable(fn)
            and (hasattr(type(provider), "get_kline_history")
                 or "get_kline_history" in getattr(provider, "__dict__", {})))
        try:
            if defines_new:
                res = fn(code, days=days, fq_type="normal", end_date=end_date)
                status = str(getattr(res, "status", "error") or "error")
                bars = list(getattr(res, "bars", None) or [])
                requested_count = int(getattr(res, "requested_count", 0) or days)
                error = getattr(res, "error", None)
            else:
                # 兼容仅实现旧接口的 fake provider：按当前抓取日与固定截止日间隔
                # 放大请求根数，使截断到 anchor 后仍覆盖请求窗口。
                adjusted = max(int(days), 1)
                if end_date:
                    try:
                        gap = max((self._now().date()
                                   - date.fromisoformat(str(end_date)[:10])).days, 0)
                        adjusted = adjusted + gap * 5 // 7 + 10
                    except ValueError:
                        pass
                bars = list(provider.get_kline(code, days=adjusted,
                                               fq_type="normal") or [])
                status = "ok" if bars else "empty"
                requested_count = adjusted
                error = None
        except Exception as exc:  # 传输/解析异常统一为显式 error 状态
            status, bars, requested_count, error = "error", [], max(int(days), 1), str(exc)
        return SimpleNamespace(status=status, bars=bars,
                               requested_count=requested_count, error=error)

    def _fetch_intraday_once(self, code: str, day: str):
        self.tdx_intraday_calls += 1
        provider = self._provider
        if provider is None:
            raise MarketCacheUsageError(
                f"命名缓存 {self.name} 缺少 provider，禁止联网补采")
        fn = getattr(provider, "get_5min_history", None)
        defines_new = (
            callable(fn)
            and (hasattr(type(provider), "get_5min_history")
                 or "get_5min_history" in getattr(provider, "__dict__", {})))
        try:
            if defines_new:
                res = fn(code, earliest_day=day, fq_type="normal")
                status = str(getattr(res, "status", "error") or "error")
                bars = list(getattr(res, "bars", None) or [])
                requested_count = int(getattr(res, "requested_count", 0) or 48)
                error = getattr(res, "error", None)
                full_history = True
            else:
                from dragon_quant.review_account.market import at
                raw = list(provider.get_5min_kline_for(
                    code, at(day, "09:30"), fq_type="normal") or [])
                bars = [bar for bar in raw if event_date(bar.timestamp) == day]
                status = "ok" if bars else "empty"
                requested_count = 48
                error = None
                full_history = False
        except Exception as exc:
            status, bars, requested_count, error = "error", [], 48, str(exc)
            full_history = False
        return SimpleNamespace(status=status, bars=bars,
                               requested_count=requested_count, error=error,
                               full_history=full_history)

    @staticmethod
    def _daily_bars_invalid(bars: list[KBar]) -> Optional[str]:
        if not bars:
            return "日K响应为空"
        seen = set()
        for bar in bars:
            if not isinstance(bar, KBar):
                return "日K响应包含非 KBar 对象"
            if bar.timestamp in seen:
                return f"日K响应时间戳重复：{bar.timestamp}"
            seen.add(bar.timestamp)
            if not _bar_is_valid(bar):
                return f"日K响应包含无效OHLC/量额 timestamp={bar.timestamp}"
        return None

    # ─── 日 K 缓存路径 ───────────────────────────────────────────────────

    def _daily_views_for(self, identity, anchor: str) -> list[dict]:
        key = (identity, anchor)
        cached = self._memory_daily_views.get(key)
        if cached is None:
            cached = self._store.list_daily_views(identity, anchor)
            self._memory_daily_views[key] = list(cached)
        return cached

    def _select_daily_view(self, identity, anchor: str,
                           days_req: int) -> Optional[dict]:
        """按最小满足上界的冻结视图选择：旧窗口切片不随后续补采改变。"""
        candidates = [view for view in self._daily_views_for(identity, anchor)
                      if int(view["requested_upper"]) >= int(days_req)]
        if not candidates:
            return None
        return min(candidates, key=lambda view: int(view["requested_upper"]))

    def _load_daily_view_bars(self, identity, anchor: str,
                              view: dict) -> list[KBar]:
        upper = int(view["requested_upper"])
        key = (identity, anchor, upper)
        cached = self._memory_daily_view_bars.get(key)
        if cached is not None:
            return cached
        bars, loaded = self._store.load_daily_view_by_upper(
            identity, anchor, upper)
        if loaded is None:
            raise MarketCacheCorruptError(
                f"命名缓存 {self.name} 日K冻结视图缺失（code={identity[3]} "
                f"anchor={anchor} requested_upper={upper}）")
        self._memory_daily_view_bars[key] = bars
        return bars

    def _daily_hit_bars(self, identity, anchor: str,
                        days_req: int) -> Optional[list[KBar]]:
        """日K命中返回冻结视图全量边界内行情（切片由 ``daily`` 规范化）。"""
        view = self._select_daily_view(identity, anchor, days_req)
        if view is None:
            return None
        return self._load_daily_view_bars(identity, anchor, view)

    def _daily_window(self, bars: list[KBar], days_req: int) -> list[KBar]:
        window = bars[-days_req:] if days_req > 0 else []
        out: list[KBar] = []
        prev_close = 0.0
        for index, bar in enumerate(window):
            if index == 0:
                chg, pct = 0.0, 0.0
            else:
                chg = bar.close - prev_close if prev_close else 0.0
                pct = (chg / prev_close * 100.0) if prev_close else 0.0
            out.append(replace(bar, chg=chg, pct=pct))
            prev_close = bar.close
        return out

    def _digest_daily(self, code: str, identity, start_day: str,
                      days_req: int, bars: list[KBar]) -> None:
        self._digest_feed({
            "op": "daily",
            "code": code,
            "identity": list(identity),
            "start": start_day,
            "days": int(days_req),
            "bars": [_bar_tuple(bar) for bar in bars],
        })

    def _fetch_daily_until_covered(self, *, code: str, identity, anchor: str,
                                   days_req: int, start_day: str) -> list[KBar]:
        attempts_left = _FETCH_MAX_ATTEMPTS
        fetch_days = max(int(days_req), 1)
        last_error = "unknown"
        while attempts_left > 0:
            attempts_left -= 1
            res = self._fetch_daily_once(code, fetch_days, anchor)
            if res.status != "ok" or not res.bars:
                last_error = f"{res.status}: {res.error or '空响应'}"
                continue
            truncated = [bar for bar in res.bars
                         if event_date(bar.timestamp) <= anchor]
            if not truncated:
                last_error = "响应全部晚于研究截止日或无有效日K"
                continue
            invalid = self._daily_bars_invalid(truncated)
            if invalid:
                last_error = invalid
                continue
            response_count = len(res.bars)
            history_exhausted = response_count < int(res.requested_count or 0)
            try:
                self._store.save_daily_history(
                    identity=identity, anchor_date=anchor,
                    bars=truncated, requested_days=fetch_days,
                    requested_count=int(res.requested_count or 0),
                    response_count=response_count,
                    history_exhausted=history_exhausted,
                    now_ms=self._now_ms(), fetch_date=self._today_str())
            except MarketCacheFetchError as exc:
                # 陈旧/截短末端等不可用响应：保留既有视图，重试后仍失败则报错。
                last_error = str(exc)
                continue
            self._invalidate_daily_memory(identity)
            bars = self._daily_hit_bars(identity, anchor, days_req)
            if bars is not None:
                return bars
            cov = self._store.get_daily_coverage(identity, anchor) or {}
            last_error = (f"日K覆盖未满足请求窗口（stored={cov.get('stored_count')} "
                          f"requested_days={cov.get('requested_days')} "
                          f"请求 {days_req} 根 anchor={anchor}）")
            deficit = max(days_req - int(cov.get("stored_count") or 0), 0)
            if deficit > 0:
                fetch_days = max(days_req, fetch_days) + deficit + 10
        raise MarketCacheFetchError(
            f"命名缓存 {self.name} 日K获取失败：code={code} period=day "
            f"date={start_day}；{last_error}（已重试 {_FETCH_MAX_ATTEMPTS} 次）")

    def daily(self, code: str, start: str, refresh: bool = False) -> list[KBar]:
        started = clock.monotonic()
        try:
            self._ensure_metadata(start, code, "day", _norm_day(start))
            anchor = self._metadata["anchor_date"]
            start_day = _norm_day(start)
            if _beyond_anchor(start_day, anchor):
                raise MarketCacheCutoffError(
                    f"命名缓存 {self.name} 研究行情截止日固定为 {anchor}，"
                    f"请求日 {start_day} 晚于截止日（code={code} period=day "
                    f"date={start_day}）；请新建缓存名称重新采集")
            try:
                days_req = max(260, (date.fromisoformat(anchor)
                                     - date.fromisoformat(start_day)).days + 90)
            except ValueError:
                days_req = 260
            identity = self._identity(code)
            bars = self._daily_hit_bars(identity, anchor, days_req)
            if bars is not None:
                self.daily_hits += 1
                out = self._daily_window(bars, days_req)
                self._digest_daily(code, identity, start_day, days_req, out)
                return out
            self.daily_misses += 1
            if self.only:
                self.unknown_gaps += 1
                raise MarketCacheGapError(
                    f"命名缓存 {self.name} 仅缓存模式缺少日K覆盖：code={code} "
                    f"period=day date={start_day}（未知缺口，拒绝触网/写缓存）",
                    code=code, period="day", date=start_day)
            bars = self._fetch_daily_until_covered(
                code=code, identity=identity, anchor=anchor,
                days_req=days_req, start_day=start_day)
            out = self._daily_window(bars, days_req)
            self._digest_daily(code, identity, start_day, days_req, out)
            return out
        finally:
            self._elapsed_daily_ms += (clock.monotonic() - started) * 1000.0

    # ─── 交易日历 ────────────────────────────────────────────────────────

    def calendar(self, start: str, end: str,
                 include_today: bool = False) -> list[str]:
        self._ensure_metadata(start, _INDEX_CODE, "day", _norm_day(start))
        anchor = self._metadata["anchor_date"]
        start_day, end_day = _norm_day(start), _norm_day(end)
        if end_day > anchor and _beyond_anchor(end_day, anchor):
            if not self.clamp_calendar_end:
                raise MarketCacheCutoffError(
                    f"命名缓存 {self.name} 研究行情截止日固定为 {anchor}，"
                    f"请求结束日 {end_day} 晚于截止日（code={_INDEX_CODE} "
                    f"period=day date={end_day}）；请新建缓存名称重新采集")
        effective_end = min(end_day, anchor)
        if self.clamp_calendar_end and start_day > effective_end:
            raise DataCoverageError("请求区间没有可验证的交易日历，不生成空回测")
        bars = self.daily(_INDEX_CODE, start_day)
        dates = {event_date(bar.timestamp) for bar in bars}
        if not dates:
            raise DataCoverageError("请求区间没有可验证的交易日历，不生成空回测")
        earliest = min(dates)
        if earliest > start_day:
            # 仅日期转换异常可能抛出 ValueError；业务性的 DataCoverageError
            # 不得被宽泛捕获而静默截短回测。
            if (date.fromisoformat(earliest)
                    - date.fromisoformat(start_day)) > timedelta(days=10):
                raise DataCoverageError("日K历史不足以覆盖请求区间，禁止截短回测")
        result = sorted(d for d in dates if start_day <= d <= effective_end)
        if not result:
            raise DataCoverageError("请求区间没有可验证的交易日历，不生成空回测")
        self._digest_feed({
            "op": "calendar",
            "start": start_day,
            "end": end_day,
            "include_today": bool(include_today),
            "effective_end": effective_end,
            "days": result,
        })
        return result

    # ─── 5 分钟 K ────────────────────────────────────────────────────────

    def _trading_days_for(self, day: str, anchor: str) -> list[str]:
        index_identity = self._identity(_INDEX_CODE)
        cov = self._store.get_daily_coverage(index_identity, anchor)
        days: list[str] = []
        if cov is not None:
            bars = self._store.load_daily_bars(index_identity, anchor)
            days = sorted({event_date(bar.timestamp) for bar in bars
                           if day <= event_date(bar.timestamp) <= anchor})
        if day <= anchor and day not in days:
            days.append(day)
            days.sort()
        return days

    def _serve_intraday(self, code: str, identity, day: str, cov: dict,
                        until: Optional[int]) -> list[KBar]:
        key = (identity, day)
        if cov["status"] == "complete":
            cached = self._memory_intraday.get(key)
            full = cached[1] if cached is not None else None
            if full is None:
                loaded = self._store.load_intraday_bars(identity, day)
                try:
                    full = validate_bars(loaded, day)
                except DataCoverageError as exc:
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} 分时完整记录损坏（code={code} "
                        f"day={day}）：{exc}") from exc
                if len(full) != 48 or int(cov["bars_count"]) != 48:
                    raise MarketCacheCorruptError(
                        f"命名缓存 {self.name} 分时完整记录根数非法（code={code} "
                        f"day={day}）")
                self._memory_intraday[key] = (cov, full)
            copies = [replace(bar) for bar in full]
            if until is not None:
                try:
                    selected = validate_bars(copies, day, until)
                except DataCoverageError as exc:
                    raise DataCoverageError(f"{code}: {exc}") from exc
            else:
                selected = copies
            self._digest_feed({
                "op": "intraday",
                "code": code,
                "identity": list(identity),
                "day": day,
                "until": until,
                "status": "complete",
                "bars": [_bar_tuple(bar) for bar in selected],
            })
            return selected
        if cov["status"] == "observed_unavailable":
            reason = cov.get("reason") or "unknown"
            self.observed_unavailable += 1
            self.observed_reasons[reason] += 1
            self._digest_feed({
                "op": "intraday",
                "code": code,
                "identity": list(identity),
                "day": day,
                "until": until,
                "status": "observed_unavailable",
                "reason": reason,
            })
            raise DataCoverageError(
                f"{code}: {day} 5分钟K观测缺失（{reason}），沿用既有日K兜底")
        raise MarketCacheCorruptError(
            f"命名缓存 {self.name} 分时覆盖状态未知（code={code} day={day} "
            f"status={cov.get('status')!r}）")

    def _fetch_intraday_until_cached(self, *, code: str, identity, anchor: str,
                                     day: str) -> dict:
        attempts_left = _FETCH_MAX_ATTEMPTS
        last_error = "unknown"
        trading_days = self._trading_days_for(day, anchor)
        today = self._today_str()
        while attempts_left > 0:
            attempts_left -= 1
            res = self._fetch_intraday_once(code, day)
            if res.status == "ok" and res.bars:
                # 成功响应即使全部晚于研究截止日（历史深度不足），也按观测缺失
                # 稳定记录目标交易日，后续沿用日K兜底而不是重复下载。
                # 旧接口 fallback 只返回目标日，不能据此断言其它交易日缺失。
                observed_days = trading_days if getattr(res, "full_history", True) else [day]
                try:
                    self._store.save_intraday_fetch(
                        identity=identity, anchor_date=anchor,
                        requested_day=day, raw_bars=res.bars,
                        requested_count=int(res.requested_count or 0),
                        trading_days=observed_days, now_ms=self._now_ms(),
                        fetch_date=today)
                except MarketCacheFetchError as exc:
                    # 数据源 malformed/非法数值：不记为观测缺失，作为可重试失败。
                    last_error = str(exc)
                    continue
                self._invalidate_intraday_memory(identity)
                cov = self._store.get_intraday_coverage(identity, day)
                if cov is not None and cov["status"] in (
                        "complete", "observed_unavailable"):
                    return cov
                last_error = "成功响应未能覆盖目标交易日"
            elif res.status == "ok":
                last_error = "ok: 空响应无法确认覆盖"
            else:
                last_error = f"{res.status}: {res.error or '空响应'}"
        raise MarketCacheFetchError(
            f"命名缓存 {self.name} 5分钟K获取失败：code={code} period=5min "
            f"date={day}；{last_error}（已重试 {_FETCH_MAX_ATTEMPTS} 次）")

    def intraday(self, code: str, day: str,
                 until: Optional[int] = None) -> list[KBar]:
        started = clock.monotonic()
        try:
            day = _norm_day(day)
            self._ensure_metadata(day, code, "5min", day)
            anchor = self._metadata["anchor_date"]
            if day > anchor:
                if _beyond_anchor(day, anchor):
                    raise MarketCacheCutoffError(
                        f"命名缓存 {self.name} 研究行情截止日固定为 {anchor}，"
                        f"请求日 {day} 晚于截止日（code={code} period=5min "
                        f"date={day}）；请新建缓存名称重新采集")
                raise DataCoverageError(
                    f"{code}: {day} 5分钟K不完整或时间戳不匹配")
            identity = self._identity(code)
            cov = self._load_intraday_coverage(identity, day)
            if cov is not None:
                self.intraday_hits += 1
                return self._serve_intraday(code, identity, day, cov, until)
            self.intraday_misses += 1
            if self.only:
                self.unknown_gaps += 1
                raise MarketCacheGapError(
                    f"命名缓存 {self.name} 仅缓存模式缺少5分钟K覆盖："
                    f"code={code} period=5min date={day}（未知缺口，拒绝触网/写缓存）",
                    code=code, period="5min", date=day)
            cov = self._fetch_intraday_until_cached(
                code=code, identity=identity, anchor=anchor, day=day)
            return self._serve_intraday(code, identity, day, cov, until)
        finally:
            self._elapsed_intraday_ms += (clock.monotonic() - started) * 1000.0

    def try_intraday(self, code: str, day: str,
                     until: Optional[int] = None) -> Optional[list[KBar]]:
        """缺失/观测不可用返回 None 供日K兜底；仅缓存未知缺口必须上抛。"""
        try:
            return self.intraday(code, day, until)
        except DataCoverageError:
            return None

    # ─── 统计摘要 ────────────────────────────────────────────────────────

    def summary(self) -> dict:
        if self._metadata is None:
            meta = self._store.read_metadata()
            if meta is not None:
                self._metadata = meta
                self._provider_name = meta.get("provider") or self._provider_name
        meta = self._metadata or {}
        coverage = self._store.coverage_stats()
        elapsed_total = (clock.monotonic() - self._started_monotonic) * 1000.0
        return {
            "name": self.name,
            "cache_id": meta.get("cache_id"),
            "id": meta.get("cache_id"),
            "anchor_date": meta.get("anchor_date"),
            "mode": "only" if self.only else "cache",
            "provider": meta.get("provider") or self._provider_name,
            "schema_version": SCHEMA_VERSION,
            "contract_version": CONTRACT_VERSION,
            "data_version": DATA_VERSION,
            "cache_file": str(self._store.path),
            "daily_hits": self.daily_hits,
            "daily_misses": self.daily_misses,
            "daily_requests": self.daily_hits + self.daily_misses,
            "intraday_hits": self.intraday_hits,
            "intraday_misses": self.intraday_misses,
            "intraday_requests": self.intraday_hits + self.intraday_misses,
            "tdx_daily_calls": self.tdx_daily_calls,
            "tdx_intraday_calls": self.tdx_intraday_calls,
            "tdx_call_counting": (
                "logical provider history request count; "
                "SDK internal pagination is not counted"),
            "coverage": coverage,
            "missing": {
                "unknown_gaps": self.unknown_gaps,
                "observed_unavailable": self.observed_unavailable,
                "observed_by_reason": dict(sorted(self.observed_reasons.items())),
                "daily_missing": self.daily_missing,
            },
            "input_digest": self._digest.hexdigest(),
            "input_digest_algorithm": "sha256(canonical-json-lines)",
            "elapsed_ms": round(elapsed_total, 3),
            "elapsed_daily_ms": round(self._elapsed_daily_ms, 3),
            "elapsed_intraday_ms": round(self._elapsed_intraday_ms, 3),
        }
