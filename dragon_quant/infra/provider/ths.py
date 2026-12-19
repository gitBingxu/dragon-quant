"""
同花顺(THS) Provider — 行业板块排行 / 成分股 / 板块分时与历史K

接口与反爬要点：
  - 行业排行榜：data.10jqka.com.cn/funds/hyzjl/field/zdf/order/desc/page/{p}/
    HTTP GET + GBK 直取（无需 Playwright/Cookie），field=zdf 可正确按涨跌幅排序、翻页；
    单页 DOM 非严格有序，需抓多页后本地排序。网关有 403 频控，带退避重试。
  - 行业成分股：q.10jqka.com.cn/thshy/detail/.../ 详情页 HTML 表格解析（GBK）
  - 板块分时：d.10jqka.com.cn/v6/time/48_{innerCode}/last.js（JSONP，无 Cookie）
  - 板块历史5分K：d.10jqka.com.cn/v6/line/48_{innerCode}/30/last1000.js（JSONP）

代码体系：
  - 6 位 code（URL 用，行业为 881xxx）
  - innerCode（行情接口用）：行业板块 clid 即 code 本身（881xxx），
    概念板块为 885xxx 映射，统一在详情页 <input id="clid"> 解析。
"""

import json
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Literal, Optional, overload

from dragon_quant.infra.models import Quote, KBar, StockInfo, SectorPerformance
from dragon_quant.infra.provider.base import StockProvider

Q_BASE = "http://q.10jqka.com.cn"
D_BASE = "https://d.10jqka.com.cn"
DATA_BASE = "http://data.10jqka.com.cn"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

HTTP_TIMEOUT = 12

# 行业板块涨跌幅排行页：field=zdf（涨跌幅）可正确按 order 排序、可翻页。
# 注意：旧 field=tradezdf 是资金流字段，无视 order/page，永远固定返回 50 行资金流入板块。
# HTTP GET + GBK 直取（urllib，无需 Playwright/Cookie/反爬）；单页 DOM 非严格有序，需抓多页后本地排序。
# hyzjl=行业资金流（约90个行业板块，code 为 881xxx）。
RANKING_URL = DATA_BASE + "/funds/hyzjl/field/zdf/order/desc/page/{page}/"
RANKING_MAX_PAGES = 3  # 行业板块约 90 个，每页 50，翻 3 页足够（末页不足自然停止）

# 维度 → 排行/详情/翻页 URL。概念 gnzjl 与行业 hyzjl 表结构一致；
# 地区排行是 q.10jqka.com.cn/dy/ 的单页表格（字段布局不同，需独立解析器）。
_CONCEPT_RANKING_URL = DATA_BASE + "/funds/gnzjl/field/zdf/order/desc/page/{page}/"
_RANKING_URLS = {
    "hy": RANKING_URL,
    "gn": _CONCEPT_RANKING_URL,
}
REGION_RANKING_URL = f"{Q_BASE}/dy/"
_DETAIL_URLS = {
    "hy": f"{Q_BASE}/thshy/detail/code/{{code}}/",
    "gn": f"{Q_BASE}/gn/detail/code/{{code}}/",
    "dq": f"{Q_BASE}/dy/detail/code/{{code}}/",
}
_PAGE_URLS = {
    "hy": f"{Q_BASE}/thshy/detail/order/desc/page/{{page}}/code/{{code}}/",
    "gn": f"{Q_BASE}/gn/detail/order/desc/page/{{page}}/code/{{code}}/",
    "dq": f"{Q_BASE}/dy/detail/order/desc/page/{{page}}/code/{{code}}/",
}
# 成分股详情页（按涨跌幅降序），page 翻页
COMPONENTS_URL = (
    f"{Q_BASE}/thshy/detail/field/264648/order/desc/page/{{page}}/ajax/1/code/{{code}}/"
)
DETAIL_URL = _DETAIL_URLS["hy"]
# 非 ajax 翻页路径（免登录翻页），行业成分股按涨跌幅降序，每页约 20 只
PAGE_URL = _PAGE_URLS["hy"]
TIME_URL = D_BASE + "/v6/time/48_{inner}/last.js"
# 历史 K 线路径：周期码 30=5分钟（实测），last1000 取最近 1000 根
LINE_URL = D_BASE + "/v6/line/48_{inner}/30/last1000.js"

# 涨停聚焦 dataapi（UTF-8 JSON；仅需 UA + Referer，无 Cookie/ut-token/hexin-v）。
# field 参数为页面同款字段集：缺省时只回 8 个基础字段（无 reason_type 等）。
# limit 上限实测 200（更大值返回 status_code=-1），大涨停日需按 page 翻页。
DATAAPI_REFERER = "https://data.10jqka.com.cn/"
DATAAPI_PAGE_LIMIT = 200
DATAAPI_MAX_PAGES = 10   # 页数上限保护（10×200=2000，远超历史单日涨停峰值）
LIMIT_UP_POOL_URL = (
    DATA_BASE + "/dataapi/limit_up/limit_up_pool?page={page}&limit="
    + str(DATAAPI_PAGE_LIMIT)
    + "&field=199112,10,9001,330323,330324,330325,9002,330329,133971,133970,1968584,3475914,9003,9004"
    "&filter=HS,GEM2STAR&date={date}&order_field=330324&order_type=0"
)
BLOCK_TOP_URL = DATA_BASE + "/dataapi/limit_up/block_top?date={date}&limit=200"

# 6 位 code → innerCode 进程内缓存，避免每次 5 分 K 都多一次详情页请求
_INNER_CACHE: dict[str, str] = {}

# 同花顺取数失败去噪：`_fetch` 失败不再逐条刷屏，改为按类别累加，
# 由 orchestrator 在 Phase D 结束后一次性汇总（避免单次网关抖动刷 10 行）。
_FETCH_FAILURES: "dict[str, int]" = {}
_FETCH_LOCK = threading.Lock()


def _record_failure(e: Optional[Exception]) -> None:
    """把一次取数失败按类别累加（仅计数，不打印）。"""
    if isinstance(e, urllib.error.HTTPError):
        label = f"HTTP {e.code}"
    else:
        label = type(e).__name__
    with _FETCH_LOCK:
        _FETCH_FAILURES[label] = _FETCH_FAILURES.get(label, 0) + 1


def drain_fetch_failures() -> dict:
    """取出并清空累积的取数失败计数，返回 {类别: 次数}。

    供 orchestrator 在扫描末尾一次性汇总（始终清空，避免跨轮扫描残留）。
    """
    with _FETCH_LOCK:
        out = dict(_FETCH_FAILURES)
        _FETCH_FAILURES.clear()
    return out


def _safe_float(v, default=0.0):
    try:
        return float(v)
    except (ValueError, TypeError):
        return default


def _fetch(url: str, referer: str = "", gbk: bool = False) -> Optional[str]:
    """HTTP GET（urllib 标准库，跨平台无需外部 curl）。gbk=True 按 GBK 解码（同花顺网页），否则 UTF-8。"""
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        enc = "gbk" if gbk else "utf-8"
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read()
        return raw.decode(enc, errors="ignore")
    except Exception as e:
        _record_failure(e)
    return None


@overload
def _fetch_with_retry(url: str, referer: str = "", gbk: bool = False,
                      attempts: int = 3, backoff: float = 0.8,
                      raise_on_exhaust: Literal[False] = False) -> Optional[str]: ...
@overload
def _fetch_with_retry(url: str, referer: str = "", gbk: bool = False,
                      attempts: int = 3, backoff: float = 0.8,
                      raise_on_exhaust: Literal[True] = True) -> str: ...
@overload
def _fetch_with_retry(url: str, referer: str = "", gbk: bool = False,
                      attempts: int = 3, backoff: float = 0.8,
                      raise_on_exhaust: bool = False) -> Optional[str]: ...
def _fetch_with_retry(url: str, referer: str = "", gbk: bool = False,
                      attempts: int = 3, backoff: float = 0.8,
                      raise_on_exhaust: bool = False) -> Optional[str]:
    """带退避重试的 HTTP GET（应对 403 频控）。

    raise_on_exhaust=False（存量契约，如行业排行）：重试耗尽返回 None，
    调用方自行降级，绝不上抛异常；raise_on_exhaust=True（prep 采集契约）：
    重试耗尽抛 RuntimeError，由采集器捕获记 status=error。
    """
    last_err: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            headers = {"User-Agent": UA}
            if referer:
                headers["Referer"] = referer
            req = urllib.request.Request(url, headers=headers)
            enc = "gbk" if gbk else "utf-8"
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read()
            return raw.decode(enc, errors="ignore")
        except Exception as e:
            last_err = e
            if attempt < attempts - 1:
                time.sleep(backoff * (attempt + 1))
    _record_failure(last_err)  # 只在退避耗尽时计一次，避免失败计数被放大 N 倍
    if raise_on_exhaust:
        raise RuntimeError(f"THS 请求重试 {attempts} 次仍失败: {url}: {last_err}")
    return None


def _parse_jsonp(raw: str) -> Optional[dict]:
    """解析 JSONP: cb({...})"""
    import json
    m = re.search(r"\((\{.*\})\)", raw, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def _parse_components_html(html: str, sector_code: str) -> list[StockInfo]:
    """解析成分股详情页表格。

    列：td[1]=代码 td[2]=名称 td[3]=现价 td[4]=涨跌幅%
    页面可能含多个 ``<tbody>``（概念详情页第一个 tbody 是「领涨股」名称行，
    成员表在第二个），因此遍历全部 tbody，只接受 td[1] 为 6 位代码的行。
    """
    result: list[StockInfo] = []
    for body in re.findall(r"<tbody[^>]*>(.*?)</tbody>", html, re.DOTALL):
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.DOTALL):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
            if len(tds) < 5:
                continue

            def _txt(s: str) -> str:
                return re.sub(r"<[^>]+>", "", s).strip()

            code = _txt(tds[1])
            name = _txt(tds[2])
            if not re.fullmatch(r"\d{6}", code):
                continue
            result.append(StockInfo(
                code=code,
                name=name,
                sector_code=sector_code,
                pct=_safe_float(_txt(tds[4])),
                price=_safe_float(_txt(tds[3])),
            ))
    return result


def _parse_region_ranking_html(html: str) -> list[SectorPerformance]:
    """解析地区板块排行页（q.10jqka.com.cn/dy/）。

    列：td[0]=序号 td[1]=板块(含 detail/code 链接) td[2]=涨跌幅%
    地区板块共 33 个，单页返回，服务端默认按涨跌幅降序。
    """
    result: list[SectorPerformance] = []
    seen: set[str] = set()
    for body in re.findall(r"<tbody[^>]*>(.*?)</tbody>", html, re.DOTALL):
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.DOTALL):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
            if len(tds) < 3:
                continue
            code_m = re.search(r"detail/code/(\d+)/", tds[1])
            name = re.sub(r"<[^>]+>", "", tds[1]).strip()
            if not code_m or not name or code_m.group(1) in seen:
                continue
            seen.add(code_m.group(1))
            pct_txt = re.sub(r"<[^>]+>", "", tds[2]).strip().rstrip("%")
            result.append(SectorPerformance(
                code=code_m.group(1),
                name=name,
                pct=_safe_float(pct_txt),
                amplitude=0.0,
                category="dq",
                source="ths",
            ))
    return result


def _aggregate_5min(ts_data: str, date_str: str, pre_close: float) -> list[KBar]:
    """把 1 分钟分时聚合为 5 分 K。

    分时行格式：HHMM,指数点位,分钟成交额,均价,分钟成交量
    按交易时间每 5 分钟一桶（09:30-09:34 为第 1 根，时间戳取桶末分钟）。
    open=桶首点位 close=桶尾点位 high/low=桶内极值
    amount/volume=桶内各分钟求和 pct=相对昨收
    """
    points = []
    for line in ts_data.split(";"):
        parts = line.split(",")
        if len(parts) < 5:
            continue
        hhmm = parts[0].strip()
        if len(hhmm) != 4 or not hhmm.isdigit():
            continue
        price = _safe_float(parts[1])
        amount = _safe_float(parts[2])
        volume = _safe_float(parts[4])
        points.append((hhmm, price, amount, volume))

    if not points:
        return []

    bars: list[KBar] = []
    bucket: list[tuple] = []

    def _flush(bk: list[tuple]):
        if not bk:
            return
        prices = [p[1] for p in bk]
        last_hhmm = bk[-1][0]
        ts = int(time.mktime(time.strptime(
            f"{date_str} {last_hhmm[:2]}:{last_hhmm[2:]}", "%Y%m%d %H:%M"))) * 1000
        close = prices[-1]
        pct = ((close - pre_close) / pre_close * 100.0) if pre_close else 0.0
        bars.append(KBar(
            timestamp=ts,
            volume=sum(p[3] for p in bk),
            open=prices[0],
            high=max(prices),
            low=min(prices),
            close=close,
            chg=close - pre_close if pre_close else 0.0,
            pct=pct,
            turnover=0.0,
            amount=sum(p[2] for p in bk),
        ))

    # 以分钟序号分桶：每 5 个分钟点一桶
    for i, pt in enumerate(points):
        bucket.append(pt)
        if len(bucket) == 5:
            _flush(bucket)
            bucket = []
    _flush(bucket)  # 残余不足 5 分钟的尾桶
    return bars


def _parse_1min(ts_data: str, date_str: str, pre_close: float) -> list[KBar]:
    """把同花顺当日 1 分钟分时逐分钟构造 KBar（不聚合）。

    分时行：HHMM,点位,分钟成交额,均价,分钟成交量
    单点位 → open=high=low=close=点位；pct 相对昨收。
    """
    bars: list[KBar] = []
    for line in ts_data.split(";"):
        parts = line.split(",")
        if len(parts) < 5:
            continue
        hhmm = parts[0].strip()
        if len(hhmm) != 4 or not hhmm.isdigit():
            continue
        price = _safe_float(parts[1])
        amount = _safe_float(parts[2])
        volume = _safe_float(parts[4])
        try:
            ts = int(time.mktime(time.strptime(
                f"{date_str} {hhmm[:2]}:{hhmm[2:]}", "%Y%m%d %H:%M"))) * 1000
        except ValueError:
            continue
        pct = ((price - pre_close) / pre_close * 100.0) if pre_close else 0.0
        bars.append(KBar(
            timestamp=ts, volume=volume,
            open=price, high=price, low=price, close=price,
            chg=price - pre_close if pre_close else 0.0,
            pct=pct, turnover=0.0, amount=amount,
        ))
    return bars


def _parse_line_5min(line_data: str) -> list[KBar]:
    """解析同花顺历史 K 线行（/v6/line，周期码30=5分）。

    行格式：YYYYMMDDHHMM,开,高,低,收,量,额,...（11 段，无昨收）
    pct/chg 用前一根 close 推算（首根无前根 → 0）。
    """
    bars: list[KBar] = []
    prev_close = 0.0
    for line in line_data.split(";"):
        parts = line.split(",")
        if len(parts) < 7:
            continue
        tstr = parts[0].strip()
        if len(tstr) != 12 or not tstr.isdigit():
            continue
        try:
            ts = int(time.mktime(time.strptime(tstr, "%Y%m%d%H%M"))) * 1000
        except ValueError:
            continue
        o = _safe_float(parts[1])
        h = _safe_float(parts[2])
        lo = _safe_float(parts[3])
        c = _safe_float(parts[4])
        vol = _safe_float(parts[5])
        amt = _safe_float(parts[6])
        chg = (c - prev_close) if prev_close else 0.0
        pct = (chg / prev_close * 100.0) if prev_close else 0.0
        bars.append(KBar(
            timestamp=ts, volume=vol,
            open=o, high=h, low=lo, close=c,
            chg=chg, pct=pct, turnover=0.0, amount=amt,
        ))
        prev_close = c
    return bars


class THSProvider(StockProvider):

    @property
    def name(self) -> str:
        return "ths"

    # ─── 行业板块排行（HTTP GET field=zdf 排行页，多页+本地排序）───

    def get_sector_ranking(self, asc: bool = False,
                           category: str = "hy") -> list[SectorPerformance]:
        """板块涨跌幅排行（hy/gn 走 /funds/*zjl 多页；dq 走 /dy/ 单页）。

        HTTP GET 抓取 field=zdf 排行页（GBK，无需 Playwright/Cookie），合并去重后
        本地按涨跌幅排序（单页 DOM 非严格有序，必须本地 re-sort）。
        同花顺数据网关有频控（403），单页带退避重试 + 页间小延迟降低触发概率。

        未知维度抛 ValueError（编程错误，不伪装成数据源故障），由 orchestrator
        按维度降级。
        """
        if category != "dq" and category not in _RANKING_URLS:
            raise ValueError(f"未知板块维度: {category!r}")
        t0 = time.time()
        seen: dict[str, SectorPerformance] = {}
        if category == "dq":
            html = _fetch_with_retry(REGION_RANKING_URL, referer=f"{Q_BASE}/",
                                     gbk=True, raise_on_exhaust=False)
            rows = _parse_region_ranking_html(html) if html else []
            elapsed = (time.time() - t0) * 1000
            if self._logger:
                self._logger.api("ths", "sector_ranking", ok=bool(rows),
                                 elapsed_ms=elapsed, note=f"{category} n={len(rows)}",
                                 dimension=category)
            rows.sort(key=lambda s: s.pct, reverse=not asc)
            return rows

        url = _RANKING_URLS[category]
        for p in range(1, RANKING_MAX_PAGES + 1):
            html = _fetch_with_retry(url.format(page=p),
                                     referer=f"{DATA_BASE}/", gbk=True,
                                     raise_on_exhaust=False)  # 旧契约：持续 403 → None → continue
            part = self._parse_ranking_html(html, category) if html else None
            if not part:  # 重试后仍空 → 末页或持续限流
                continue
            for s in part:
                seen[s.code] = s  # 按 code 去重（多页可能重叠）
            time.sleep(0.5)  # 页间延迟，降低频控触发

        rows = list(seen.values())
        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api("ths", "sector_ranking", ok=bool(rows),
                             elapsed_ms=elapsed, note=f"{category} n={len(rows)}",
                             dimension=category)
        rows.sort(key=lambda s: s.pct, reverse=not asc)
        return rows

    @staticmethod
    def _parse_ranking_html(html: str, category: str = "hy",
                            source: str = "ths") -> list[SectorPerformance]:
        """解析板块资金流排行表格（行业 hyzjl 与概念 gnzjl 结构一致）。

        列：td[1]=板块名(含 detail/code 链接) td[3]=涨跌幅%
        """
        result: list[SectorPerformance] = []
        seen: set[str] = set()
        for body in re.findall(r"<tbody[^>]*>(.*?)</tbody>", html, re.DOTALL):
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.DOTALL):
                tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
                if len(tds) < 4:
                    continue
                code_m = re.search(r"detail/code/(\d+)/", tds[1])
                name = re.sub(r"<[^>]+>", "", tds[1]).strip()
                if not code_m or not name or code_m.group(1) in seen:
                    continue
                pct_txt = re.sub(r"<[^>]+>", "", tds[3]).strip().rstrip("%")
                seen.add(code_m.group(1))
                result.append(SectorPerformance(
                    code=code_m.group(1),
                    name=name,
                    pct=_safe_float(pct_txt),
                    amplitude=0.0,
                    turnover_rate=0.0,
                    category=category,
                    source=source,
                ))
        return result

    # ─── prep 盘后复盘采集（涨停聚焦 dataapi：UTF-8 JSON，UA+Referer 即可）───
    # 错误契约：重试耗尽/响应解析失败抛 RuntimeError，由 prep 采集器记 status=error。

    def get_limit_up_pool(self, date: str) -> dict:
        """THS 涨停池（T 日权威涨停/连板/归因数据源），date=YYYYMMDD。

        返回 {'total': int, 'rows': [原始行]}；行含 reason_type/limit_up_type/
        open_num/order_volume/limit_up_suc_rate/high_days/first,last_limit_up_time/
        is_again_limit 等（依赖 URL 中的 field 参数集，缺省只回 8 个基础字段）。

        服务端 limit 上限 200，按 page 翻页取全量（大涨停日 total 可达 800+，
        单页会静默截断）。页数上限 DATAAPI_MAX_PAGES；按 code 去重，防止服务端
        忽略 page 时重复累计并放大聚合计数。
        """
        rows: list = []
        seen: set[str] = set()
        total = 0
        page = 1
        while page <= DATAAPI_MAX_PAGES:
            raw = _fetch_with_retry(LIMIT_UP_POOL_URL.format(page=page, date=date),
                                    referer=DATAAPI_REFERER, raise_on_exhaust=True)
            try:
                payload = json.loads(raw)
                if payload.get("status_code") not in (0, None):
                    raise RuntimeError(
                        f"status_code={payload.get('status_code')} {payload.get('status_msg')}")
                data = payload["data"]
                info = data.get("info") or []
                total = int((data.get("page") or {}).get("total") or 0)
            except (ValueError, KeyError, TypeError) as e:
                raise RuntimeError(f"涨停池响应解析失败 date={date} page={page}: {e}") from e
            for r in info:
                key = str((r or {}).get("code") or "")
                if key and key in seen:      # 服务端忽略 page 时的去重保护
                    continue
                seen.add(key)
                rows.append(r)
            if len(info) < DATAAPI_PAGE_LIMIT:   # 末页
                break
            if total and len(rows) >= total:
                break
            page += 1
        # 触顶页数上限仍未取满 → 显式标记，避免「部分数据被当作全量」
        truncated = bool(total and len(rows) < total)
        return {"total": total or len(rows), "rows": rows, "truncated": truncated}

    def get_block_top(self, date: str) -> dict:
        """THS 题材主线榜（题材涨停家数/最高板/成分名单），date=YYYYMMDD。

        返回 {'rows': [原始行]}；上游真实行含
        ``name / code / change / limit_up_num / high / high_num /
        continuous_plate_num / stock_list``。``code`` 为板块代码、``change`` 为
        板块涨跌幅（百分数），采集器原样保存，dashboard 单日效果依赖二者做
        T+1 板块匹配与涨跌计算；旧资产可能缺这两个字段，消费方必须显式降级。
        """
        raw = _fetch_with_retry(BLOCK_TOP_URL.format(date=date),
                                referer=DATAAPI_REFERER, raise_on_exhaust=True)
        try:
            payload = json.loads(raw)
            if payload.get("status_code") not in (0, None):
                raise RuntimeError(
                    f"status_code={payload.get('status_code')} {payload.get('status_msg')}")
            data = payload["data"]
            rows = data if isinstance(data, list) else (data.get("list") or data.get("info") or [])
        except (ValueError, KeyError, TypeError) as e:
            raise RuntimeError(f"题材主线榜响应解析失败 date={date}: {e}") from e
        return {"rows": rows}

    # ─── 概念成分股（详情页 HTML，按涨跌幅降序）───

    def get_sector_components(self, sector_code: str, page: int = 1,
                              all_pages: bool = False,
                              page_size: int = 50,
                              category: str = "hy") -> list[StockInfo]:
        """板块成分股（按涨跌幅降序），按维度路由详情页/翻页 URL。

        第 1 页用详情页（完整 HTML，无反爬）；后续页用非 ajax 翻页路径。
        行业/地区约 20 只/页，概念约 10 只/页；``all_pages`` 时最多翻 3 页
        （概念 ≈30 只、行业/地区 ≈60 只），与既有采样口径一致，避免回退路径
        请求量失控。
        未知维度抛 ValueError（编程错误）。
        """
        detail_url = _DETAIL_URLS.get(category)
        page_url = _PAGE_URLS.get(category)
        if detail_url is None or page_url is None:
            raise ValueError(f"未知板块维度: {category!r}")

        t0 = time.time()
        result: list[StockInfo] = []

        # 第 1 页：详情页完整 HTML
        html = _fetch(detail_url.format(code=sector_code), gbk=True)
        if html:
            result.extend(_parse_components_html(html, sector_code))

        # 翻页（仅 all_pages 时尝试；最多 3 页）
        if all_pages and result:
            for p in range(2, 4):
                url = page_url.format(page=p, code=sector_code)
                ph = _fetch(url, referer=detail_url.format(code=sector_code), gbk=True)
                if not ph:
                    break
                part = _parse_components_html(ph, sector_code)
                if not part:  # 末页或 302 跳登录
                    break
                result.extend(part)
                if len(part) < 10:
                    break

        # 相邻页可能重叠：按 code 去重并保持首次出现顺序
        dedup: dict[str, StockInfo] = {}
        for st in result:
            dedup.setdefault(st.code, st)
        result = list(dedup.values())

        elapsed = (time.time() - t0) * 1000
        if self._logger:
            self._logger.api("ths", "sector_components", ok=bool(result),
                             elapsed_ms=elapsed,
                             note=f"{category} n={len(result)}", dimension=category)
        return result

    # ─── 板块 5 分钟 K 线（1 分钟分时聚合）───

    def _get_inner_code(self, sector_code: str, category: str = "hy") -> str:
        """6 位 code → innerCode，按维度解析详情页 <input id="clid">，带缓存。

        行业板块 clid 即 code 本身（881xxx）；概念板块为 885xxx 映射；
        地区板块 clid 即 code（882xxx）。缓存键含维度，避免跨维度同 code 串号。
        """
        cache_key = f"{category}:{sector_code}"
        if cache_key in _INNER_CACHE:
            return _INNER_CACHE[cache_key]

        detail_url = _DETAIL_URLS.get(category)
        if detail_url is None:
            raise ValueError(f"未知板块维度: {category!r}")

        # 行业板块（881xxx）的 clid 与板块代码一致，无需依赖详情页解析。
        # 详情页偶发返回异常/空页面时，历史 5 分 K 与当日 1 分 K 会被误判为
        # innerCode 解析失败，进而导致 v2 资金承接降级为“目标板块5分K不足”。
        if category == "hy" and re.fullmatch(r"881\d{3}", sector_code):
            _INNER_CACHE[cache_key] = sector_code
            return sector_code

        html = _fetch(detail_url.format(code=sector_code), gbk=True)
        inner = ""
        if html:
            m = re.search(r'id=["\']clid["\']\s+value=["\'](\d+)["\']', html)
            if m:
                inner = m.group(1)
        if inner:
            _INNER_CACHE[cache_key] = inner
        return inner

    def get_sector_5min_kline(self, sector_code: str, bars: int = 100,
                              category: str = "hy") -> list[KBar]:
        """板块 5 分钟 K 线（同花顺 1 分钟分时聚合而来）。"""
        t0 = time.time()
        inner = self._get_inner_code(sector_code, category)
        if not inner:
            if self._logger:
                self._logger.api("ths", "sector_5min_kline", ok=False,
                                 elapsed_ms=(time.time() - t0) * 1000,
                                 error="innerCode 解析失败", dimension=category)
            return []
        raw = _fetch(TIME_URL.format(inner=inner), referer=f"{Q_BASE}/")
        data = _parse_jsonp(raw) if raw else None
        elapsed = (time.time() - t0) * 1000
        if not data:
            if self._logger:
                self._logger.api("ths", "sector_5min_kline", ok=False,
                                 elapsed_ms=elapsed, error="分时为空", dimension=category)
            return []
        node = data.get(f"48_{inner}", {})
        kbars = _aggregate_5min(
            node.get("data", ""), node.get("date", ""),
            _safe_float(node.get("pre")))
        if self._logger:
            self._logger.api("ths", "sector_5min_kline", ok=bool(kbars),
                             elapsed_ms=elapsed, note=f"{category} n={len(kbars)}",
                             dimension=category)
        return kbars[-bars:] if bars else kbars

    def get_sector_1min_kline(self, sector_code: str, bars: int = 240,
                              category: str = "hy") -> list[KBar]:
        """板块当日 1 分钟分时 K 线（原始 1 分，不聚合）。"""
        t0 = time.time()
        inner = self._get_inner_code(sector_code, category)
        if not inner:
            if self._logger:
                self._logger.api("ths", "sector_1min_kline", ok=False,
                                 elapsed_ms=(time.time() - t0) * 1000,
                                 error="innerCode 解析失败", dimension=category)
            return []
        raw = _fetch(TIME_URL.format(inner=inner), referer=f"{Q_BASE}/")
        data = _parse_jsonp(raw) if raw else None
        elapsed = (time.time() - t0) * 1000
        if not data:
            if self._logger:
                self._logger.api("ths", "sector_1min_kline", ok=False,
                                 elapsed_ms=elapsed, error="分时为空", dimension=category)
            return []
        node = data.get(f"48_{inner}", {})
        kbars = _parse_1min(
            node.get("data", ""), node.get("date", ""),
            _safe_float(node.get("pre")))
        if self._logger:
            self._logger.api("ths", "sector_1min_kline", ok=bool(kbars),
                             elapsed_ms=elapsed, note=f"{category} n={len(kbars)}",
                             dimension=category)
        return kbars[-bars:] if bars else kbars

    def get_sector_5min_kline_history(self, sector_code: str,
                                      days: int = 10,
                                      category: str = "hy") -> list[KBar]:
        """板块近 days 个交易日的 5 分钟历史 K 线（真实 OHLC）。

        同花顺 /v6/line/48_{inner}/30/last1000.js（周期码30=5分），_parse_jsonp
        后节点即顶层 dict，data 行 YYYYMMDDHHMM,开,高,低,收,量,额,... 直接 OHLC。
        """
        t0 = time.time()
        inner = self._get_inner_code(sector_code, category)
        if not inner:
            if self._logger:
                self._logger.api("ths", "sector_5min_history", ok=False,
                                 elapsed_ms=(time.time() - t0) * 1000,
                                 error="innerCode 解析失败", dimension=category)
            return []
        raw = _fetch(LINE_URL.format(inner=inner), referer=f"{Q_BASE}/")
        data = _parse_jsonp(raw) if raw else None
        elapsed = (time.time() - t0) * 1000
        if not data:
            if self._logger:
                self._logger.api("ths", "sector_5min_history", ok=False,
                                 elapsed_ms=elapsed, error="历史K线为空", dimension=category)
            return []
        kbars = _parse_line_5min(data.get("data", ""))
        # 截取最近 days 个交易日（按日期分组取末 days 天）
        if kbars and days:
            from collections import OrderedDict
            by_day: "OrderedDict[str, list[KBar]]" = OrderedDict()
            for kb in kbars:
                d = time.strftime("%Y%m%d", time.localtime(kb.timestamp / 1000))
                by_day.setdefault(d, []).append(kb)
            keep_days = list(by_day.keys())[-days:]
            kbars = [kb for d in keep_days for kb in by_day[d]]
        if self._logger:
            self._logger.api("ths", "sector_5min_history", ok=bool(kbars),
                             elapsed_ms=elapsed, note=f"{category} n={len(kbars)}",
                             dimension=category)
        return kbars

    # ─── 未实现（个股相关由 TDX/腾讯提供）───

    def get_kline(self, code: str, days: int = 20) -> list[KBar]:
        raise NotImplementedError("同花顺 provider 不提供个股 K 线")

    def get_5min_kline(self, code: str, bars: int = 96) -> list[KBar]:
        raise NotImplementedError("同花顺 provider 不提供个股 5 分 K 线")

    def get_quote(self, code: str) -> Optional[Quote]:
        raise NotImplementedError("同花顺 provider 不提供个股行情")
