"""``research account`` / ``research signals`` 用例（只读、不触发回测）。"""

from __future__ import annotations

from typing import Optional

from .envelope import (
    InvalidRequest,
    envelope,
    normalize_int,
)
from .query import read_with_status, run_query

_PAGE = 1000
_MAX_LEDGER_ROWS = 200_000


def _page_all(loader, *, max_rows: int = _MAX_LEDGER_ROWS, **filters
             ) -> tuple[list[dict], bool]:
    """Internal paging for metrics: owner reads cap single-call limits.

    Returns ``(rows, truncated)``; reaching ``max_rows`` on a full page means the
    ledger is incomplete and account metrics must not be claimed complete.
    """
    rows: list[dict] = []
    offset = 0
    truncated = False
    while len(rows) < max_rows:
        budget = min(_PAGE, max_rows - len(rows))
        page = loader(limit=budget, offset=offset, **filters)
        if not page:
            break
        rows.extend(page[:budget])
        offset += len(page)
        if len(page) < budget:
            break
        if len(rows) >= max_rows:
            truncated = True
    return rows, truncated


def _load_run(run_id: int):
    """Return ``(run | None, reason, warnings)`` with unified read-only mapping."""
    from dragon_quant.review_account import research_reads

    rows, reason, warnings = read_with_status(
        research_reads.account_runs, run_id=run_id, limit=1, offset=0)
    return (rows[0] if rows else None), reason, warnings


def _run_not_found(run_id: int, reason: str | None = None) -> dict:
    from dragon_quant.infra.storage import paths

    reason = reason or (
        "run_not_found" if paths.DB_PATH.is_file() else "database_missing")
    warning = ("run_id 不在 review_account_runs；不构造空账户冒充结果"
               if reason == "run_not_found" else
               "本地账户表不可用或结构过旧；不构造空账户冒充结果")
    return envelope(
        command="research account",
        request={"run_id": run_id, "view": "summary"},
        data={"run_id": run_id, "available": False},
        ok=True,
        meta={
            "data_quality": "degraded",
            "empty_reason": reason,
            "returned": 0,
            "truncated": False,
            "next_cursor": None,
        },
        warnings=[warning],
    )


def account_summary(run_id: int) -> dict:
    from dragon_quant.review_account import evaluation, research_reads

    run, reason, read_warnings = _load_run(run_id)
    if run is None:
        return _run_not_found(run_id, reason)
    snapshots, s_trunc = _page_all(research_reads.account_snapshots, run_id=run_id)
    trades, t_trunc = _page_all(research_reads.account_trades, run_id=run_id)
    positions, p_trunc = _page_all(research_reads.account_positions, run_id=run_id)
    events, e_trunc = _page_all(research_reads.account_events, run_id=run_id)
    ledger_truncated = s_trunc or t_trunc or p_trunc or e_trunc
    metrics_run = dict(run)
    metrics_run["id"] = run.get("run_id")
    summary = evaluation.metrics_from_rows(metrics_run, snapshots, trades, positions)
    warnings = list(read_warnings)
    if run.get("_corrupt"):
        warnings.append(
            "corrupt_json_fields=" + ",".join(run["_corrupt"])
            + "：相关字段按默认值展示，账户摘要不宣称完整")
    quality = (run.get("run_meta") or {}).get("data_quality")
    if quality and quality != "ok":
        warnings.append(f"run_meta.data_quality={quality}；收益口径可能降级")
    if not run.get("start_state_recorded") and run.get("base_run_id"):
        warnings.append("增量批次缺少可验证期初状态记录；不可复现性由原始批次承担")
    if ledger_truncated:
        warnings.append(
            f"账本达到上限 {_MAX_LEDGER_ROWS} 行；账户指标仅为部分账本，不能宣称完整")
    run_out = dict(run)
    corrupt_fields = run_out.pop("_corrupt", None)
    if corrupt_fields:
        run_out["corrupt_json_fields"] = corrupt_fields
    return envelope(
        command="research account",
        request={"run_id": run_id, "view": "summary"},
        data={
            "run": run_out,
            "summary": summary,
            "counts": {
                "snapshots": len(snapshots),
                "trades": len(trades),
                "positions": len(positions),
                "events": len(events),
            },
            "ledger_truncated": ledger_truncated,
            "caliber": {
                "return": "run.total_return（既有 evaluation 口径）",
                "win_rate": "已平仓持仓 realized_return>0 占比；分母不为 0 才给值",
                "contribution": summary.get("contribution_basis"),
                "fees_stamp_tax_included": True,
                "not_broker_statement": True,
            },
        },
        ok=True,
        warnings=warnings,
        meta={
            "data_quality": ("degraded" if (read_warnings or run.get("_corrupt")
                                            or ledger_truncated)
                             else ("ok" if snapshots or trades or positions
                                   else "empty")),
            "ledger_truncated": ledger_truncated,
            "empty_reason": None if (snapshots or trades or positions)
            else "run_has_no_rows",
            "returned": 1,
            "truncated": False,
            "next_cursor": None,
            "caveats": ["账户结果是回测撮合，不是券商成交或对账单"],
        },
    )


_VIEW_DATASETS = {
    "snapshots": "account_snapshots",
    "trades": "account_trades",
    "positions": "account_positions",
    "events": "account_events",
}


def account_view(run_id: int, view: str, *, limit: int | None = None,
                 cursor: str | None = None,
                 compare_run_id: int | None = None,
                 benchmark_source: str = "local",
                 provider_factory=None, reader=None) -> dict:
    if view == "summary":
        return account_summary(run_id)
    if view == "analysis":
        return account_analysis(
            run_id, compare_run_id=compare_run_id,
            benchmark_source=benchmark_source,
            provider_factory=provider_factory, reader=reader)
    dataset = _VIEW_DATASETS.get(view)
    if dataset is None:
        raise InvalidRequest(
            f"--view 只接受 summary/analysis/{'/'.join(_VIEW_DATASETS)}（收到 {view!r}）")
    run, reason, warnings = _load_run(run_id)
    if run is None:
        return _run_not_found(run_id, reason)
    payload = run_query(name=dataset, filters={"run_id": run_id},
                        limit=limit, cursor=cursor)
    payload["command"] = "research account"
    payload["request"]["run_id"] = run_id
    payload["request"]["view"] = view
    if warnings:
        payload["warnings"] = list(payload.get("warnings") or []) + warnings
        payload["meta"]["data_quality"] = "degraded"
    return payload


def signals(*, date_from: Optional[str] = None, date_to: Optional[str] = None,
            code: Optional[str] = None, status: str = "all",
            limit: int | None = None, cursor: str | None = None) -> dict:
    payload = run_query(name="signals", filters={
        "date_from": date_from, "date_to": date_to,
        "code": code, "status": status,
    }, limit=limit, cursor=cursor)
    payload["command"] = "research signals"
    payload["meta"]["signal_scope"] = {
        "not_broker_fills": True,
        "half_leg_available": True,
        "diagnostics": "unavailable_unless_stored",
        "source": "buy_sell_signals",
    }
    payload["warnings"] = list(payload.get("warnings") or []) + [
        "信号是历史记录，不运行 buy/sell 生成新记录",
        "数据库未存过的诊断字段不可查询（unavailable）",
    ]
    return payload


def validate_run_id(raw) -> int:
    value = normalize_int(raw, "--run-id")
    if value is None:
        raise InvalidRequest("缺少 --run-id")
    return value


_BENCHMARK_SOURCES = ("local", "tdx")
_MAX_ANALYSIS_ROWS = 200_000


def _positive_int(raw, field: str) -> int:
    value = normalize_int(raw, field)
    if value is None or value <= 0:
        raise InvalidRequest(f"{field} 必须是正整数：{raw!r}")
    return value


def account_analysis(
    run_id: int,
    *,
    compare_run_id: Optional[int] = None,
    benchmark_source: str = "local",
    provider_factory=None,
    reader=None,
    max_rows: int = _MAX_ANALYSIS_ROWS,
) -> dict:
    """Shared read-only account analysis use case (CLI and Web)."""
    from .account_analysis import (
        ACCOUNT_ANALYSIS_VERSION,
        build_account_analysis_bundle,
        build_missing_run_analysis,
    )
    from .envelope import envelope

    value = _positive_int(run_id, "--run-id")
    compare_value = None
    if compare_run_id is not None:
        compare_value = _positive_int(compare_run_id, "--compare-run-id")
        if compare_value == value:
            raise InvalidRequest("--compare-run-id 不能与 --run-id 相同（自身不可作历史批次对比）")
    source = str(benchmark_source or "local").strip().lower()
    if source not in _BENCHMARK_SOURCES:
        raise InvalidRequest(
            f"--benchmark-source 只接受 local|tdx（收到 {benchmark_source!r}）")

    if reader is None:
        from dragon_quant.review_account import research_reads as reader
    if hasattr(reader, "account_bundle"):
        bundle = reader.account_bundle(
            [value] + ([compare_value] if compare_value is not None else []),
            max_rows=max_rows)
        bundle_ok = bool(bundle.get("ok"))
        bundle_reason = bundle.get("reason")
        bundle_detail = bundle.get("detail")
        bundle_runs = bundle.get("runs") or {}
        bundle_truncated = bool(bundle.get("truncated"))
    else:  # pragma: no cover - DI seam for custom reader modules
        raise InvalidRequest("reader 缺少 account_bundle 只读事务入口")

    request = {
        "run_id": value,
        "view": "analysis",
        "compare_run_id": compare_value,
        "benchmark_source": source,
    }
    if not bundle_ok:
        reason = bundle_reason or "read_failed"
        data = build_missing_run_analysis(value, reason, benchmark_source=source)
        warnings = [str(bundle_detail)] if bundle_detail else []
        if reason == "schema_mismatch":
            warnings.append("本地账户表结构缺少分析所需列（旧 schema）；不构造空结果冒充完整")
        return envelope(
            command="research account",
            request=request,
            data=data,
            ok=True,
            warnings=warnings,
            meta={
                "data_quality": "degraded",
                "empty_reason": reason,
                "returned": 0,
                "truncated": False,
                "next_cursor": None,
                "analysis_version": ACCOUNT_ANALYSIS_VERSION,
                "benchmark_source": source,
                "ledger_truncated": False,
            },
        )

    current = bundle_runs.get(value) or {
        "run": None, "snapshots": [], "trades": [], "positions": [],
        "events": [], "truncated": False, "corrupt_count": 0}
    if not current.get("run"):
        data = build_missing_run_analysis(
            value, "run_not_found", benchmark_source=source)
        return envelope(
            command="research account",
            request=request,
            data=data,
            ok=True,
            warnings=["run_id 不在 review_account_runs；不构造空账户冒充结果"],
            meta={
                "data_quality": "degraded",
                "empty_reason": "run_not_found",
                "returned": 0,
                "truncated": False,
                "next_cursor": None,
                "analysis_version": ACCOUNT_ANALYSIS_VERSION,
                "benchmark_source": source,
                "ledger_truncated": False,
            },
        )

    compare_bundle = None
    compare_truncated = False
    if compare_value is not None:
        other = bundle_runs.get(compare_value) or {
            "run": None, "snapshots": [], "trades": [],
            "positions": [], "events": [], "truncated": False,
            "corrupt_count": 0}
        compare_truncated = bool(other.get("truncated"))
        compare_bundle = {
            "run_id": compare_value,
            "run": other.get("run"),
            "snapshots": other.get("snapshots") or [],
            "trades": other.get("trades") or [],
            "positions": other.get("positions") or [],
            "events": other.get("events") or [],
            "truncated": compare_truncated,
            "reason": None if other.get("run") else "run_not_found",
        }

    from dragon_quant.review_account import evaluation

    current_truncated = bool(current.get("truncated", bundle_truncated))
    warnings: list[str] = []
    if current_truncated:
        warnings.append(
            f"账户分析读取达到上限 {max_rows} 行：当前批次账本/证据被截断，"
            "数据质量降级且不输出精确归因排名")
    if compare_truncated:
        warnings.append(
            "对比批次账本/证据被截断：不输出同口径批次差值")
    run_raw = current.get("run") or {}
    if run_raw.get("_corrupt"):
        warnings.append(
            "corrupt_json_fields=" + ",".join(
                str(item) for item in (run_raw.get("_corrupt") or []))
            + "：相关字段按默认值展示，分析不宣称完整")
    quality = (run_raw.get("run_meta") or {}).get("data_quality")
    if quality and quality != "ok":
        warnings.append(f"run_meta.data_quality={quality}；收益口径可能降级")
    data = build_account_analysis_bundle(
        run=run_raw,
        snapshots=current.get("snapshots") or [],
        trades=current.get("trades") or [],
        positions=current.get("positions") or [],
        events=current.get("events") or [],
        evaluation=evaluation,
        benchmark_source=source,
        benchmark_provider_factory=provider_factory,
        compare_bundle=compare_bundle,
        max_rows_exceeded=current_truncated,
        warnings=warnings,
    )
    return envelope(
        command="research account",
        request=request,
        data=data,
        ok=True,
        warnings=list(data.get("warnings") or []),
        meta={
            "data_quality": (data.get("meta") or {}).get("data_quality", "ok"),
            "empty_reason": data.get("empty_reason"),
            "returned": 1,
            "truncated": bundle_truncated,
            "next_cursor": None,
            "analysis_version": ACCOUNT_ANALYSIS_VERSION,
            "benchmark_source": source,
            "ledger_truncated": current_truncated,
            "data_version": data.get("data_version"),
            "caveats": [
                "账户分析只读已保存回测结果，不触发回测/重算/写库",
                "默认 benchmark_source=local 不触网；显式 tdx 才读取真实不复权指数收盘",
            ],
        },
    )
