"""因子层 CLI 编排（build / list / query / status）。

只做参数归一、逐日调用 engine、组装稳定 JSON 契约；
错误以 ``ValueError``（参数）或异常（运行时）上抛，由 CLI 层决定输出通道与退出码。
"""

from __future__ import annotations

from typing import Iterable, Optional

from . import engine, storage as fstore
from .registry import (
    FACTOR_SPECS,
    compute_version_info,
    resolve_specs,
    spec_names,
)
from dragon_quant.infra import clock

# 因子层只读扫描产物：函数内 lazy import canonical 仓储（``scan.storage``）。
# ``infra`` 不允许模块级 import feature 层。
def _scan_store():
    from dragon_quant.scan.storage import main as scan_store

    return scan_store


def normalize_date(raw: str) -> str:
    """YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD → YYYY-MM-DD；非法格式抛 ValueError。"""
    text = str(raw or "").strip()
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    elif len(text) == 10 and text[4] == "/" and text[7] == "/":
        text = f"{text[:4]}-{text[5:7]}-{text[8:10]}"
    from datetime import datetime

    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(
            f"无效日期: {raw!r}（支持 YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD）") from exc


def parse_only(raw: Optional[Iterable[str] | str]) -> Optional[list[str]]:
    """``--only`` / ``--name`` 解析：逗号分隔字符串 / 可迭代 → 去空去重名字列表。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = []
        for item in raw:
            items.extend(str(item).split(","))
    names = [item.strip() for item in items if item and item.strip()]
    return names or None


def _resolve_dates(date: Optional[str], date_from: Optional[str],
                   date_to: Optional[str]) -> tuple[list[str], str]:
    if date:
        return [normalize_date(date)], "date"
    if not date_from or not date_to:
        raise ValueError("build 需要 --date，或同时指定 --from 与 --to")
    start = normalize_date(date_from)
    end = normalize_date(date_to)
    if start > end:
        raise ValueError(f"--from({start}) 不能晚于 --to({end})")
    dates = _scan_store().list_scan_dates(date_from=start, date_to=end)
    return dates, "range"


def build(date: Optional[str] = None, date_from: Optional[str] = None,
          date_to: Optional[str] = None, only=None, *, all_factors: bool = False,
          db_path=None, services=None, specs=None) -> dict:
    """单日 / 区间 build。

    区间按「区间内有扫描记录的交易日」逐日展开（无扫描的日期无法产出因子，
    不伪造空跑记录）；每日独立事务、独立审计报告，单日失败不影响其他日。

    默认（不传 ``only``）构建当前注册表**全部因子**；``all_factors=True``
    （``--all``）是等价的兼容参数，同样展开为显式全量名单，与 ``--only`` 互斥。
    构建全部只表示物化数据，不代表策略/模型消费全部（消费方显式选择）。

    财务因子需要真实交易日历做 stale 逾期判定。**触网边界**：只有本地已存在
    财务原始数据（``storage.finance.has_any_fin_data()``）时才经
    ``finance.load_trade_calendar`` 取 TDX 指数日K；无数据时 fin 因子必然
    fail-closed（``missing_source``），加载日历纯属多余网络请求。
    已有财务数据时仍读日历，失败只记 ``stale_calendar_missing`` 警告，不阻断 build。
    ``services`` 为可选 M2 装配注入口：交易日历与财务当日快照补采都使用注入的
    bundle（不另起默认 ``TdxProvider``）；不传时保持既有构造路径。
    """
    names = parse_only(only)
    source_specs = list(specs) if specs is not None else None
    if all_factors and names is not None:
        raise ValueError("--all 与 --only 互斥，请只指定其中一个")
    if names is None:
        # 默认与 --all 同一语义：显式解析完整注册表（内建 + workspace 用户因子）。
        names = [spec.name for spec in (source_specs or FACTOR_SPECS)]
    dates, mode = _resolve_dates(date, date_from, date_to)
    calendar: tuple[str, ...] = ()
    warnings: list[str] = []
    specs = resolve_specs(names, enabled_only=False, specs=source_specs)
    if any(spec.source == "fin" for spec in specs):
        from . import finance_store as fin_store

        if fin_store.has_any_fin_data(db_path=db_path):
            from datetime import datetime

            from . import finance
            # 日历必须覆盖到最早构建日（+ 缓冲），否则 stale 逾期日数被截断。
            today = clock.now(engine.SHANGHAI).date()
            earliest = dates[0] if dates else today.isoformat()
            span = (today - datetime.strptime(earliest, "%Y-%m-%d").date()).days
            loaded, error = finance.load_trade_calendar(
                days=max(180, span + 60), services=services)
            calendar = tuple(loaded)
            if error:
                warnings.append(error)
    reports = [
        engine.build_date(trade_date, names=names, db_path=db_path,
                          calendar=calendar, services=services, specs=specs)
        for trade_date in dates
    ]
    if mode == "range" and not dates:
        warnings.append("no_scans_in_range: 区间内没有扫描记录")
    ok = all(report.get("ok") for report in reports) if reports else mode == "range"
    return {
        "ok": ok,
        "mode": mode,
        "dates": dates,
        "build_ids": [report.get("build_id") for report in reports],
        "reports": reports,
        "warnings": warnings,
    }


def ensure_evidence_factors(strategy_ref, date_from: str, date_to: str, *,
                            specs=None, db_path=None) -> dict:
    """按冻结 ref 增量构建证据因子（供 CLI/回测写入口复用；只读入口勿调）。"""
    from .evidence import ensure_evidence_factors as _ensure

    start = normalize_date(date_from)
    end = normalize_date(date_to)
    if start > end:
        raise ValueError(f"--from({start}) 不能晚于 --to({end})")
    return _ensure(strategy_ref, start, end, specs=specs, db_path=db_path)


def list_factors(specs=None) -> list[dict]:
    """当前代码注册表（代码是唯一真值；不读 DB）。``specs`` 覆盖内建注册表。"""
    result = []
    source = list(specs) if specs is not None else list(FACTOR_SPECS)
    for spec in sorted(source, key=lambda s: s.name):
        version, version_source = compute_version_info(spec)
        result.append({
            "name": spec.name,
            "label": spec.label,
            "version": version,
            "version_source": version_source,
            "source": spec.source,
            "frequency": spec.frequency,
            "direction": spec.direction,
            "unit": spec.unit,
            "available_phase": spec.available_phase,
            "pit_rule": spec.pit_rule,
            "lookback": spec.lookback,
            "default_enabled": spec.default_enabled,
            "depends_on": list(spec.depends_on),
            "valid_from": spec.valid_from,
            "deprecated_at": spec.deprecated_at,
            "description": spec.description,
        })
    return result


def query(*, date: Optional[str] = None, date_from: Optional[str] = None,
          date_to: Optional[str] = None, name: Optional[str] = None,
          code: Optional[str] = None, version: Optional[str] = None,
          known_names: Optional[Iterable[str]] = None,
          db_path=None, specs=None) -> dict:
    """点查（``--date``）或单因子区间时序（``--from/--to + --name``）。

    ``known_names`` 是窄接口扩展：只读层可传入**静态元数据**得到的合法名称
    （如未导入执行代码的 workspace 用户因子），仅用于名称校验；因子版本仍由
    存储层按注册表解析，不存在跳过校验的逃生开关。
    """
    if name:
        # 提前校验因子名，避免返回空集被误读为「该因子无值」
        valid_names = {s.name for s in (specs if specs is not None else FACTOR_SPECS)}
        if known_names is not None:
            valid_names |= {str(item) for item in known_names if item}
        if name not in valid_names:
            raise ValueError(f"未知因子: {name!r}（合法值 {sorted(valid_names)}）")

    if date:
        trade_date = normalize_date(date)
        codes = [code] if code else None
        names = [name] if name else None
        payload = fstore.get_day_values(
            trade_date, names=names, codes=codes, version=version, db_path=db_path)
        return {
            "ok": True,
            "mode": "day",
            "trade_date": trade_date,
            **payload,
        }

    if not date_from or not date_to:
        raise ValueError("query 需要 --date，或同时指定 --from 与 --to")
    if not name:
        raise ValueError("区间 query 必须指定 --name（单因子时序）")
    start = normalize_date(date_from)
    end = normalize_date(date_to)
    if start > end:
        raise ValueError(f"--from({start}) 不能晚于 --to({end})")
    codes = [code] if code else None
    payload = fstore.get_series(
        name, codes, start, end, version=version, db_path=db_path)
    return {"ok": True, "mode": "series", **payload}


def status(*, db_path=None) -> dict:
    """存储状态 + 代码注册表现状 + 已注册版本映射。"""
    store = fstore.status(db_path=db_path)
    registered = fstore.resolve_versions(spec_names(), db_path=db_path)
    factors = []
    for spec in sorted(FACTOR_SPECS, key=lambda s: s.name):
        version, version_source = compute_version_info(spec)
        factors.append({
            "name": spec.name,
            "version": version,
            "version_source": version_source,
            "default_enabled": spec.default_enabled,
            "registered_version": registered.get(spec.name),
        })
    return {
        "ok": True,
        **store,
        "registered_versions": registered,
        "factors": factors,
    }


# ─── 财务链路（P0.5，唯一触网点在 factors/finance.py）─────────────────────


def _today() -> str:
    return clock.now(engine.SHANGHAI).date().isoformat()


def _candidate_codes(trade_date: str) -> list[str]:
    scan = engine.canonical_scan(trade_date)
    if not scan:
        raise ValueError(f"{trade_date} 无 v2 扫描记录，无法确定财务观测候选池")
    rows = _scan_store().get_scan_stocks(scan["id"]) or []
    codes = sorted({row["code"] for row in rows if row.get("code")})
    if not codes:
        raise ValueError(f"{trade_date} 扫描 {scan['id']} 无候选标的")
    return codes


def fin_sync(*, snapshot: bool = False, backfill: bool = False,
             date: Optional[str] = None, from_period: Optional[str] = None,
             to_period: Optional[str] = None, force: bool = False,
             host: Optional[str] = None, db_path=None,
             services=None) -> dict:
    """``factor fin sync``：日度观测（当日）或按报告期回填（可历史）。"""
    if snapshot == backfill:
        raise ValueError("fin sync 需要且只能指定 --snapshot 或 --backfill")
    from . import finance

    if snapshot:
        trade_date = normalize_date(date) if date else _today()
        if trade_date != _today():
            raise ValueError(
                f"财务观测仅当日可采（same_day_only）：{trade_date} != 今天 {_today()}")
        codes = _candidate_codes(trade_date)
        payload = finance.sync_snapshots(trade_date, codes, db_path=db_path,
                                         services=services)
        return {"ok": payload.get("status") != "error", "mode": "snapshot",
                **payload}

    if from_period and to_period and normalize_date(from_period) > normalize_date(to_period):
        raise ValueError(f"--from-period({from_period}) 不能晚于 --to-period({to_period})")
    payload = finance.sync_backfill(
        periods=None,
        from_period=normalize_date(from_period) if from_period else None,
        to_period=normalize_date(to_period) if to_period else None,
        force=force, host=host, db_path=db_path, services=services)
    ok = not payload.get("failed") or payload.get("inserted", 0) > 0
    return {"ok": ok, "mode": "backfill", **payload}


def fin_calibrate(*, sample: int = 20, period: Optional[str] = None,
                  host: Optional[str] = None, db_path=None,
                  services=None) -> dict:
    from . import finance

    if int(sample) < 1:
        raise ValueError("--sample 必须 ≥ 1")
    payload = finance.calibrate_field_map(
        sample=int(sample), period=normalize_date(period) if period else None,
        host=host, db_path=db_path, services=services)
    return {"ok": payload.get("status") == "verified", "mode": "calibrate", **payload}


def fin_status(*, db_path=None) -> dict:
    from . import finance
    return finance.status(db_path=db_path)


# ─── 矩阵导出 / 因子评估（P1）──────────────────────────────────────────────


def export_matrix(date_from: str, date_to: str, *, names, version=None,
                  codes=None, clean=None, fmt: str = "csv",
                  out_path=None, db_path=None, specs=None) -> dict:
    """``factor export``：长表 → ``date × code`` 矩阵 + sidecar。"""
    from .matrix import export_matrix as _export
    return _export(
        date_from, date_to, names=names, version=version, codes=codes,
        clean=clean, fmt=fmt, out_path=out_path, db_path=db_path, specs=specs)


def evaluate_factor(name: str, date_from: str, date_to: str, *, data,
                    horizon: int = 1, groups: int = 2, version=None,
                    min_days: int = 20, min_cross_section: int = 10,
                    pit_policy: str = "strict", db_path=None, specs=None) -> dict:
    """``factor eval``：RankIC / ICIR / NW-t / 分组 / 覆盖率 / PIT 口径。"""
    from .evaluation import evaluate_factor as _evaluate
    payload = _evaluate(
        name, date_from, date_to, horizon=horizon, groups=groups,
        version=version, data=data, min_days=min_days,
        min_cross_section=min_cross_section, pit_policy=pit_policy,
        db_path=db_path, specs=specs)
    # CLI 以 ok 决定退出码；insufficient_data 是有效结论（exit 0），不是失败。
    payload.setdefault("ok", True)
    return payload


DECISION_REVIEW_SOURCES = ("prep", "auction")


def decision_review(source: str, date_from: str, date_to: str, *, data,
                    horizons=None, cost_bps: float = 13.0,
                    min_days: int = 20, min_group_samples: int = 30,
                    include_samples: bool = False) -> dict:
    """``factor decision-review``：既有 prep/auction 决策的分组回测（只读）。

    只读冻结快照 + 注入行情，不要求 ``factor build``、不写任何表；参数错误抛
    ``ValueError``（CLI exit 2），``insufficient_data`` 是有效结论（exit 0）。
    """
    from . import decision_review as core
    from . import decision_review_store as store_mod

    if source not in DECISION_REVIEW_SOURCES:
        raise ValueError(
            f"未知决策回测来源: {source!r}（合法值 {' / '.join(DECISION_REVIEW_SOURCES)}）")
    if data is None:
        raise ValueError("decision_review 需要注入 data（MarketData 鸭子类型）")
    start = normalize_date(date_from)
    end = normalize_date(date_to)
    if start > end:
        raise ValueError(f"--from({start}) 不能晚于 --to({end})")
    adapter = core.build_adapter(source, store_mod.build_store(source))
    payload = core.run_decision_review(
        adapter, market=data, date_from=start, date_to=end,
        horizons=horizons, cost_bps=cost_bps, min_days=min_days,
        min_group_samples=min_group_samples, include_samples=include_samples)
    payload.setdefault("ok", True)
    return payload
