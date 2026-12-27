"""兼容端点业务组装（旧 stdlib ``ReviewHandler`` 的逻辑原样搬运）。

键集与今天逐键一致；错误语义也原样保留：
- 冻结 GET 端点的 ``ValueError`` 仍是 500 ``{"error": <message>}``；
- 兼容 POST/DELETE 的 ``ValueError`` 映射为 400 单键。

本模块只接收仓储 / 服务对象作为参数，不自己 import 仓储实现（除 benchmark
的 provider 由调用方注入），方便 TestClient 用 ``dependency_overrides`` 替换。
"""

from __future__ import annotations

import json
from typing import Optional


# 用户策略执行门禁的统一错误文案：保留“未启用”兼容文本，同时说明默认开启与 opt-out。
WORKSPACE_WRITES_DISABLED_MESSAGE = (
    "本机未启用 Web 用户策略执行（dashboard 默认开启；请检查 "
    "--no-workspace-writes 或 DQ_DASHBOARD_WORKSPACE_WRITES=0）"
)


# ─── 参数解析（逐字复用旧实现） ────────────────────────────────────────────


def _first(params, key: str) -> Optional[str]:
    if params is None:
        return None
    values = params.get(key)
    if isinstance(values, (list, tuple)):
        return values[0] if values else None
    return values


def parse_source(params, default: str = "v2") -> str:
    src = (_first(params, "source") or default or "v2").lower().strip()
    return src if src in {"v1", "v2"} else "v2"


def normalize_source_value(raw: str) -> str:
    src = (raw or "v2").lower().strip()
    return src if src in {"v1", "v2"} else "v2"


def normalize_api_date(raw: str) -> str:
    value = (raw or "").strip()
    if len(value) == 8 and value.isdigit():
        value = f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    if not value:
        return ""
    import datetime as dt

    try:
        parsed = dt.datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("date must be YYYY-MM-DD or YYYYMMDD") from exc
    return parsed.strftime("%Y-%m-%d")


def parse_run_id(params) -> int:
    raw = _first(params, "run_id")
    if not raw:
        raise ValueError("missing run_id")
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError("invalid run_id") from exc


def parse_filters(params) -> dict:
    f: dict = {}

    code = _first(params, "code")
    if code:
        f["code_like"] = code.strip()

    name = _first(params, "name")
    if name:
        f["name_like"] = name.strip()

    df = _first(params, "date_from")
    if df:
        f["date_from"] = df.strip()

    dt = _first(params, "date_to")
    if dt:
        f["date_to"] = dt.strip()

    for key in ("score_min", "score_max", "return_min", "return_max",
                "drawdown_min", "drawdown_max"):
        raw = _first(params, key)
        if raw:
            try:
                f[key] = float(raw)
            except ValueError:
                pass

    status = _first(params, "status")
    if status:
        f["status"] = [s.strip() for s in status.split(",") if s.strip()]

    vmin = _first(params, "version_min")
    if vmin:
        f["version_min"] = vmin.strip()

    vmax = _first(params, "version_max")
    if vmax:
        f["version_max"] = vmax.strip()

    return f


# ─── dragons ───────────────────────────────────────────────────────────────


def _normalize_legacy_partial_reason(rows: list[dict],
                                     maturity_cutoff: str | None) -> None:
    """旧数据的 ``partial_window`` 在成熟行上必然是「窗口内缺 K 线」。

    老版本把停牌缺 bar 也写成 ``partial_window``；入选日已过成熟度上界时不可能
    是「时间未成熟」，展示层按 ``partial_missing_bars`` 归类，避免状态列和卡片
    继续显示「窗口未成熟」。只改响应行，不回写库（下次重算会落新 reason）。
    """
    from dragon_quant.research.scan_analysis import normalize_legacy_partial_reason

    normalize_legacy_partial_reason(rows, maturity_cutoff)


def dragons_payload(dragons, params, default_source: str = "v2", *,
                    maturity_cutoff: str | None = None,
                    include_analysis: bool = False) -> dict:
    filters = parse_filters(params)
    sort_by = _first(params, "sort_by") or "composite_score"
    sort_dir = _first(params, "sort_dir") or "desc"
    source = parse_source(params, default_source)
    caliber = dragons.resolve_caliber(_first(params, "review_caliber"), source)
    rows = dragons.query_dragons(
        filters, sort_by=sort_by, sort_dir=sort_dir, source=source, caliber=caliber,
    )
    _normalize_legacy_partial_reason(rows, maturity_cutoff)
    # summary 必须基于筛选后的完整 rows（分页在客户端进行）。
    summary = dragons.summarize_review_rows(
        rows, source=source, include_derived_counts=True, caliber=caliber,
        maturity_cutoff=maturity_cutoff,
    )
    # 全量覆盖是独立数据源，不随筛选变化（main R6）；前端必须分区展示。
    coverage_rows = dragons.query_dragons(
        {}, source=source, caliber=caliber)
    _normalize_legacy_partial_reason(coverage_rows, maturity_cutoff)
    coverage = dragons.summarize_review_rows(
        coverage_rows, source=source, include_derived_counts=True,
        caliber=caliber, maturity_cutoff=maturity_cutoff,
    )
    payload = {"data": rows, "count": len(rows), "summary": summary,
               "coverage": coverage}
    if include_analysis:
        from dragon_quant.research.scan_analysis import (
            build_selection_analysis,
        )

        analysis_rows = rows
        analysis_summary = summary
        if filters.get("status"):
            # 状态筛选只影响详情；趋势分母使用同一已应用筛选但未按状态截断的行。
            without_status = {key: value for key, value in filters.items()
                              if key != "status"}
            analysis_rows = dragons.query_dragons(
                without_status, sort_by=sort_by, sort_dir=sort_dir,
                source=source, caliber=caliber)
            _normalize_legacy_partial_reason(analysis_rows, maturity_cutoff)
            analysis_summary = dragons.summarize_review_rows(
                analysis_rows, source=source, include_derived_counts=True,
                caliber=caliber, maturity_cutoff=maturity_cutoff)

        def _friendly(key: str):
            value = filters.get(key)
            return value if value not in (None, "") else None

        friendly = {
            "code": _friendly("code_like"),
            "name": _friendly("name_like"),
            "date_from": _friendly("date_from"),
            "date_to": _friendly("date_to"),
            "score_min": _friendly("score_min"),
            "score_max": _friendly("score_max"),
            "return_min": _friendly("return_min"),
            "return_max": _friendly("return_max"),
            "drawdown_min": _friendly("drawdown_min"),
            "drawdown_max": _friendly("drawdown_max"),
            "version_min": _friendly("version_min"),
            "version_max": _friendly("version_max"),
        }
        friendly = {key: value for key, value in friendly.items()
                    if value is not None}
        payload["analysis"] = build_selection_analysis(
            analysis_rows, caliber, summary=analysis_summary,
            date_from=filters.get("date_from"),
            date_to=filters.get("date_to"), filters=friendly,
            source=source)
    return payload


def legacy_summary(dragons, params, default_source: str = "v2") -> dict:
    source = parse_source(params, default_source)
    return dragons.get_review_summary(source=source)


# ─── account ───────────────────────────────────────────────────────────────


def account_runs(account, params, default_source: str = "v2") -> dict:
    source = parse_source(params, default_source)
    try:
        limit = int(_first(params, "limit") or "20")
    except ValueError:
        limit = 20
    rows = account.query_review_account_runs(limit=limit, source=source)
    return {"data": rows, "count": len(rows)}


def create_account_run(payload: dict, *, default_source: str,
                       run_account, account, selection=None) -> dict:
    payload = payload if isinstance(payload, dict) else {}

    date_from = normalize_api_date(str(payload.get("date_from") or "").strip())
    date_to = normalize_api_date(str(payload.get("date_to") or "").strip())
    if not date_from or not date_to:
        raise ValueError("date_from and date_to are required")
    if date_from > date_to:
        raise ValueError("date_from must be earlier than date_to")

    source = normalize_source_value(
        str(payload.get("source") or default_source or "v2")
    )
    from dragon_quant.workspace.config import (
        BUILTIN_STRATEGY_ID, LEGACY_BUILTIN_STRATEGY_IDS,
        LEGACY_STRATEGY_NAME, retired_strategy_message,
    )

    strategy_name = str(payload.get("strategy_name") or "").strip()
    if not strategy_name or strategy_name == LEGACY_STRATEGY_NAME:
        # 旧 payload 的空名/旧裸名只做兼容映射到唯一内建策略（绝不执行旧策略）。
        strategy_name = BUILTIN_STRATEGY_ID
    elif strategy_name in LEGACY_BUILTIN_STRATEGY_IDS:
        # 显式退役 canonical 旧 ID 必须明确拒绝。
        raise ValueError(retired_strategy_message(strategy_name))

    display_name = str(payload.get("name") or payload.get("display_name") or "").strip()
    if not display_name:
        display_name = f"{date_from} ~ {date_to}"

    raw_cash = payload.get("initial_cash", 100000.0)
    if raw_cash in (None, ""):
        raw_cash = 100000.0
    try:
        initial_cash = float(raw_cash)
    except (TypeError, ValueError) as exc:
        raise ValueError("initial_cash must be a number") from exc
    if initial_cash <= 0:
        raise ValueError("initial_cash must be greater than 0")

    params = payload.get("strategy_params")
    if isinstance(params, dict) and params.get("research_prep_bypass"):
        # 研究消融开关不得经普通账户生成入口开启。
        raise ValueError(
            "research_prep_bypass 仅限内部对照实验，不能作为账户参数")

    # KR2：仅 JSON true 启用自动命名行情缓存；false/省略保持普通 MarketData 路径，
    # 且不向注入的调用方新增 kwargs（兼容旧调用签名）。null/字符串/数字等显式拒绝。
    use_market_cache = False
    if "use_market_cache" in payload:
        raw_use_cache = payload.get("use_market_cache")
        if not isinstance(raw_use_cache, bool):
            raise ValueError("use_market_cache 必须是布尔值 true/false")
        use_market_cache = raw_use_cache

    run_kwargs = {
        "date_from": date_from,
        "date_to": date_to,
        "initial_cash": initial_cash,
        "source": source,
        "strategy_name": strategy_name,
        "verbose": False,
        "display_name": display_name,
        "strategy_params": params,
    }
    if selection is not None:
        run_kwargs["selection"] = selection
    if use_market_cache:
        run_kwargs["use_market_cache"] = True
    result = run_account(**run_kwargs)
    run = account.get_review_account_run(int(result["run_id"]))
    return {"data": run, "run_id": result["run_id"]}


def _strategy_id_of_run(run: dict) -> str:
    meta = run.get("run_meta") if isinstance(run, dict) else None
    ref = meta.get("strategy_ref") if isinstance(meta, dict) else None
    strategy_id = ref.get("strategy_id") if isinstance(ref, dict) else None
    return strategy_id if isinstance(strategy_id, str) else ""


def create_incremental_account_run(payload: dict, *, account,
                                   run_incremental,
                                   workspace_writes_enabled: bool = False) -> dict:
    """增量续算：只解析 run_id、查基准、注入服务、回读新 run。

    与 ``create_account_run`` 一样不写库、不 import 仓储实现；服务层的域错误
    由 ``ValueError`` 透传给路由层映射 400，基准不存在返回 404 单键。
    基准 ``run_meta.strategy_ref`` 指向用户策略且本机未启用执行时，在调用服务前
    阻断；缺失/非法 ref 的旧 run 仍交由服务层按原合同拒绝或处理。
    """
    payload = payload if isinstance(payload, dict) else {}
    run_id = parse_run_id(payload)
    try:
        base = account.get_review_account_run(run_id)
    except ValueError:
        # 行存在但 JSON 坏行：交给服务层给出中文域错误（仍是 400）。
        base = {}
    if base is None:
        return {"error": "run not found"}
    if (not workspace_writes_enabled
            and _strategy_id_of_run(base).startswith("user:")):
        raise ValueError(WORKSPACE_WRITES_DISABLED_MESSAGE)
    result = run_incremental(run_id, verbose=False)
    run = account.get_review_account_run(int(result["run_id"]))
    return {"data": run, "run_id": result["run_id"]}


def delete_account_run(account, params) -> dict:
    run_id = parse_run_id(params)
    deleted = account.delete_review_account_run(run_id)
    if not deleted:
        return {"error": "run not found"}
    return {"deleted": True, "run_id": run_id}


def account_snapshots(account, params) -> dict:
    run_id = parse_run_id(params)
    return {"data": account.query_review_account_snapshots(run_id)}


def account_trades(account, params) -> dict:
    run_id = parse_run_id(params)
    return {"data": account.query_review_account_trades(run_id)}


def account_events(account, params) -> dict:
    run_id = parse_run_id(params)
    return {"data": account.query_review_account_events(run_id)}


def account_positions(account, evaluation, params) -> dict:
    run_id = parse_run_id(params)
    rows = account.query_review_account_positions(run_id)
    run = account.get_review_account_run(run_id) or {}
    # 本段贡献分母 = 本段起点权益（增量=base/start_equity；全量=initial_cash）。
    start_equity = (run.get("start_equity") or run.get("base_equity")
                    or run.get("initial_cash") or 0.0)
    snapshots = account.query_review_account_snapshots(run_id)
    trades = account.query_review_account_trades(run_id)
    ledger = evaluation.period_ledger(run, snapshots, trades)
    stats = evaluation.entry_reason_stats(
        rows, run.get("initial_cash") or 0.0, start_equity=start_equity,
        ledger=ledger)
    return {"data": rows, "stats": stats}


def account_summary(account, evaluation, params) -> dict:
    """账户收益/风险摘要（A8）：生命周期胜率 + 本段贡献 + 质量标签分区。"""
    run_id = parse_run_id(params)
    run = account.get_review_account_run(run_id)
    if not run:
        return {"error": "run not found"}
    snapshots = account.query_review_account_snapshots(run_id)
    trades = account.query_review_account_trades(run_id)
    positions = account.query_review_account_positions(run_id)
    return {
        "data": evaluation.metrics_from_rows(run, snapshots, trades, positions),
        "run": run,
    }


def account_benchmark(account, provider, params) -> dict:
    run_id = parse_run_id(params)
    code = (_first(params, "code") or "SH000001").upper()
    run = account.get_review_account_run(run_id)
    if not run:
        return {"error": "run not found"}
    snapshots = account.query_review_account_snapshots(run_id)
    rows = build_benchmark_series(
        provider,
        code=code,
        dates=[s["trade_date"] for s in snapshots],
        # 增量 run 的账户曲线从 base_equity（基准最后权益）起算；全量 run
        # 该列为 NULL，回落 initial_cash 后与旧行为逐位一致。
        start_equity=run.get("base_equity") or run["initial_cash"] or 0,
    )
    return {"data": rows, "code": code, "name": "上证指数"}


def build_benchmark_series(provider, code: str, dates: list[str],
                           start_equity: float) -> list[dict]:
    """按账户快照日期生成指数等效权益曲线（原样搬运）。

    ``start_equity`` 是账户曲线的起点权益：全量 run 为 ``initial_cash``，
    增量 run 为基准最后收盘权益 ``base_equity``。
    """
    if not dates or start_equity <= 0:
        return []

    from datetime import datetime
    from zoneinfo import ZoneInfo

    days = max(60, len(dates) + 30)
    klines = provider.get_kline(code, days=days, fq_type="normal")
    # TDX 日 K 的时间戳是当日 00:00 Asia/Shanghai，基准序列的 ``trade_date`` 是
    # A 股日历日。必须显式用 Asia/Shanghai 反解日期：宿主机为 UTC 时用本地时区反解
    # 会把周一 00:00 算成周日，整条基准曲线归零（不成报错，只是静默变空）。
    shanghai = ZoneInfo("Asia/Shanghai")
    close_by_date = {
        datetime.fromtimestamp(k.timestamp / 1000, shanghai).strftime("%Y-%m-%d"): k.close
        for k in klines
    }
    first_close = None
    rows = []
    last_close = None
    for d in dates:
        close = close_by_date.get(d) or last_close
        if close is None:
            continue
        if first_close is None:
            first_close = close
        last_close = close
        cumulative_return = (close / first_close - 1) * 100 if first_close else 0.0
        rows.append({
            "trade_date": d,
            "close": close,
            "total_equity": start_equity * close / first_close if first_close else start_equity,
            "cumulative_return": cumulative_return,
        })
    return rows


def dump_json(payload) -> str:
    """兼容测试 / 调试的稳定 JSON 文本。"""
    return json.dumps(payload, ensure_ascii=False)
