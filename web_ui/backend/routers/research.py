"""研究入口：scan 候选质量（只读）与账户对照实验（用户显式触发）。

边界：
  - scan-quality 只读 ``scans`` / ``scan_stocks`` 与本地 ``stock_daily``，
    不改 dragons 去重与生产候选池；
  - experiments 只在用户点击并 ``confirm=true`` 后运行，冻结指定 run 的
    期间/资金/策略/上游母集；行情只用本地快照，失败返回证据不足；
  - GET 只看已保存报告，任何查看都不隐式重算。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import params
from ..compat import WORKSPACE_WRITES_DISABLED_MESSAGE
from ..deps import (
    account_repository,
    assets_repository,
    bar_calendar_loader,
    benchmark_provider_factory,
    candidate_loader_factory,
    clock_module,
    dashboard_settings,
    factor_storage,
    local_bars_loader,
    prep_snapshot_reader,
    research_account_reader,
    scan_repository,
)
from ..errors import ApiError
from ..http_guards import origin_allowed
from ..locks import ACCOUNT_HEAVY_LOCK
from ..presenters import scan_quality as quality_view

router = APIRouter(tags=["research"])

class ExperimentRequest(BaseModel):
    run_id: int
    sell_rules: list[str] = []
    confirm: bool = False


def _iso(raw: str | None, field: str) -> str | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return params.normalize_date(raw)
    except ValueError as exc:
        raise ApiError(400, "invalid_request", f"{field}: {exc}") from exc


def _default_range(clock) -> tuple[str, str]:
    today = clock.now().strftime("%Y-%m-%d")
    start = (datetime.strptime(today, "%Y-%m-%d")
             - timedelta(days=60)).strftime("%Y-%m-%d")
    return start, today


@router.get("/api/research/scan-quality", response_model=None)
def scan_quality(date_from: str | None = None, date_to: str | None = None,
                 scans=Depends(scan_repository),
                 load_bars=Depends(local_bars_loader),
                 load_calendar=Depends(bar_calendar_loader),
                 clock=Depends(clock_module)):
    default_from, default_to = _default_range(clock)
    date_from = _iso(date_from, "date_from") or default_from
    date_to = _iso(date_to, "date_to") or default_to
    if date_from > date_to:
        raise ApiError(400, "invalid_request", "date_from 不能晚于 date_to")

    return quality_view.run_scan_quality(
        date_from=date_from,
        date_to=date_to,
        list_dates=lambda start, end: scans.list_scan_dates(start, end),
        contributions=lambda day: scans.list_scan_stock_contributions_by_date(day),
        load_bars=load_bars,
        load_calendar=load_calendar,
    )


@router.get("/api/research/selection", response_model=None)
def selection(date_from: str | None = None, date_to: str | None = None,
              caliber: str = "strict", code: str | None = None,
              name: str | None = None, score_min: str | None = None,
              score_max: str | None = None, return_min: str | None = None,
              return_max: str | None = None, drawdown_min: str | None = None,
              drawdown_max: str | None = None, version_min: str | None = None,
              version_max: str | None = None):
    from dragon_quant.research import main as research
    from dragon_quant.research.envelope import InvalidRequest

    if not date_from or not date_to:
        raise ApiError(400, "invalid_request", "selection 需要 date_from 与 date_to")
    if str(caliber).strip().lower() not in ("strict", "loose"):
        raise ApiError(400, "invalid_request", "caliber 只接受 strict|loose")
    try:
        return research.selection(
            date_from=date_from, date_to=date_to, caliber=caliber,
            code=code, name=name, score_min=score_min, score_max=score_max,
            return_min=return_min, return_max=return_max,
            drawdown_min=drawdown_min, drawdown_max=drawdown_max,
            version_min=version_min, version_max=version_max)
    except InvalidRequest as exc:
        raise ApiError(400, exc.code, exc.message) from exc


def _positive_query_int(raw: str | None, field: str) -> int:
    if raw is None or str(raw).strip() == "":
        raise ApiError(400, "invalid_request", f"缺少 {field}")
    if not str(raw).strip().isdigit() or int(str(raw).strip()) <= 0:
        raise ApiError(400, "invalid_request", f"{field} 必须是正整数")
    return int(str(raw).strip())


@router.get("/api/research/account-analysis", response_model=None)
def account_analysis(run_id: str | None = None, compare_run_id: str | None = None,
                     benchmark_source: str = "local",
                     include_raw: bool = True,
                     reader=Depends(research_account_reader),
                     provider_factory=Depends(benchmark_provider_factory)):
    from dragon_quant.research import main as research
    from dragon_quant.research.envelope import InvalidRequest

    value = _positive_query_int(run_id, "run_id")
    compare_value = None
    if compare_run_id is not None and str(compare_run_id).strip() != "":
        compare_value = _positive_query_int(compare_run_id, "compare_run_id")
    source = str(benchmark_source or "local").strip().lower()
    if source not in ("local", "tdx"):
        raise ApiError(400, "invalid_request",
                       "benchmark_source 只接受 local|tdx")
    try:
        payload = research.account(
            run_id=value, view="analysis",
            compare_run_id=compare_value, benchmark_source=source,
            provider_factory=provider_factory if source == "tdx" else None,
            reader=reader)
    except InvalidRequest as exc:
        raise ApiError(400, exc.code, exc.message) from exc
    if not include_raw and isinstance(payload.get("data"), dict):
        stripped = dict(payload)
        data = dict(payload["data"])
        # include_raw=False 只保留可独立消费的分析结果：原始证据数组、
        # 引用这些数组下标的 groupDrilldowns 与 summary.ledger_rows 一并省略。
        for key in ("snapshots", "trades", "positions", "events",
                    "positionStats", "groupDrilldowns"):
            data.pop(key, None)
        summary = data.get("summary")
        if isinstance(summary, dict) and "ledger_rows" in summary:
            compact_summary = dict(summary)
            compact_summary.pop("ledger_rows", None)
            data["summary"] = compact_summary
        stripped["data"] = data
        stripped_meta = dict(payload.get("meta") or {})
        stripped_meta["include_raw"] = False
        stripped["meta"] = stripped_meta
        payload = stripped
    return payload


@router.post("/api/account/experiments", response_model=None)
def create_account_experiments(payload: dict | None = Body(default=None),
                               request: Request = None,
                               settings=Depends(dashboard_settings),
                               account=Depends(account_repository),
                               assets=Depends(assets_repository),
                               factor_store=Depends(factor_storage),
                               load_bars=Depends(local_bars_loader),
                               load_calendar=Depends(bar_calendar_loader),
                               loader_factory=Depends(candidate_loader_factory),
                               snapshot_reader=Depends(prep_snapshot_reader)):
    from dragon_quant.infra.storage import paths
    from dragon_quant.research.envelope import InvalidRequest
    from dragon_quant.research.experiments import (
        ExperimentBusy,
        ExperimentInputError,
        run_account_experiment,
    )

    body = ExperimentRequest(**(payload or {}))
    origin = request.headers.get("origin") if request is not None else None
    if origin and not origin_allowed(origin):
        return JSONResponse(status_code=400,
                            content={"error": "跨站来源不允许运行对照实验"})
    run = account.get_review_account_run(body.run_id)
    ref = (run or {}).get("run_meta", {}).get("strategy_ref") if run else None
    if isinstance(ref, dict) and str(ref.get("strategy_id", "")).startswith("user:"):
        if not getattr(settings, "workspace_writes_enabled", False):
            return JSONResponse(
                status_code=403,
                content={"error": WORKSPACE_WRITES_DISABLED_MESSAGE})
    try:
        report = run_account_experiment(
            run_id=body.run_id,
            sell_rules=body.sell_rules,
            confirm=body.confirm,
            account=account,
            factor_store=factor_store,
            load_bars=load_bars,
            load_calendar=load_calendar,
            loader_factory=loader_factory,
            snapshot_reader=snapshot_reader,
            assets=assets,
            save_experiment=lambda *args, **kwargs: account.save_review_account_experiment(
                *args, **kwargs),
            heavy_lock=ACCOUNT_HEAVY_LOCK,
            lock_path=paths.DATA_DIR / "locks" / "account_experiment.lock",
            use_worker=getattr(settings, "workspace_writes_enabled", False),
        )
    except InvalidRequest as exc:
        raise ApiError(400, exc.code, exc.message) from exc
    except ExperimentBusy:
        return JSONResponse(status_code=409, content={
            "error": "experiment_running",
            "detail": "已有对照实验在运行，请稍后再试",
        })
    except ExperimentInputError as exc:
        if exc.code == "run_not_found":
            return JSONResponse(status_code=404, content={"error": "run not found"})
        # 本地行情截断/冻结失败：明确证据不足，不返回部分统计。
        raise ApiError(exc.status, exc.code, str(exc)) from exc
    return JSONResponse(status_code=201, content={"data": report})


@router.get("/api/account/experiments", response_model=None)
def list_account_experiments(run_id: str | None = None,
                             account=Depends(account_repository)):
    if not run_id:
        raise ApiError(400, "invalid_request", "missing run_id")
    try:
        value = int(run_id)
    except ValueError as exc:
        raise ApiError(400, "invalid_request", "invalid run_id") from exc
    return {"data": account.query_review_account_experiments(value)}


__all__: list[Any] = ["router"]
