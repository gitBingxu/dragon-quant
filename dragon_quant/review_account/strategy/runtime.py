"""策略装配与统一运行时：内建规则 Adapter + 用户 workspace 策略（方案 §13.2）。

关键契约（main 验收修订）：

- 冻结优先：任何已知 ``strategy_ref`` 都只从快照执行；即使 strategy_id 与活动策略
  相同也不得冒用当前源码/参数。快照缺失/损坏/不兼容 → 明确拒绝，不静默退当前或内建。
- 只有真正无 ref 的旧仓才走 legacy 内建；内建旧仓使用自己冻结的参数。
- 用户 Context 按可得时点裁剪：开盘/盘中不暴露当日最终 OHLCV，分时按事件切片，
  KBar 转为不可变纯数据（不共享可变引用）。
"""

from __future__ import annotations

import dataclasses
import os
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import asdict
from datetime import date
from typing import Optional

from dragon_quant import native_bridge

from dragon_quant.review_account.models import Position, StrategyConfig
from dragon_quant.review_account.strategy.main import evaluate_buy, evaluate_sell
from dragon_quant.strategy_sdk import (
    FACTOR_STATUS_MISSING,
    StrategyContext,
    StrategyIntent,
    context_to_payload,
    validate_intent,
)
from dragon_quant.strategy_sdk import types as sdk_types
from dragon_quant.workspace.config import (
    BUILTIN_STRATEGY_ID,
    LEGACY_BUILTIN_STRATEGY_ID,
    LEGACY_BUILTIN_STRATEGY_IDS,
)
from dragon_quant.workspace.loader import coerce_intent, create_strategy

STRATEGY_SOURCE_BUILTIN = "builtin"
STRATEGY_SOURCE_USER = "user"

#: 用户 Context 中「当日最终」聚合字段：close 之前一律不得暴露。
_DAILY_AGGREGATE_FIELDS = ("close", "high", "low", "pct", "amount", "turnover", "volume")
#: daily_fallback 开盘事件可公开的字段（其余派生指标都含当日最终值，必须删除）。
#: 需要均线等历史指标时读 ``row["prev_row"]``（上一交易日已完成数据）。
_DAILY_FALLBACK_OPEN_FIELDS = frozenset({
    "date", "phase", "observed_at", "data_quality", "execution_price",
    "execution_timestamp", "open", "open_gap_pct", "prev_close", "prev_volume",
    "prev_high", "prev_low", "limit_up", "limit_down", "previous_ma5",
    "bar_high", "bar_low", "bar_close", "bar_timestamp", "prev_row", "hist_rows",
})


class StrategyRuntimeError(ValueError, RuntimeError):
    """用户策略执行失败（带策略 ID / 版本，不得静默退内建）。

    同时继承 ``ValueError``：CLI/Web 的既有域错误通道会把它映射为可操作错误
    （非零退出 / 400），而不是未捕获 traceback。
    """

    def __init__(self, strategy_id: str, message: str):
        self.strategy_id = strategy_id
        super().__init__(f"策略 {strategy_id} 执行失败：{message}")


class WorkerProtocolError(StrategyRuntimeError):
    """worker 在 Context 重建阶段返回的显式协议错误（带 error_code）。

    只有这类显式协议错误允许触发一次流状态重同步；策略自身求值异常即使文案
    含同名子串也走普通 ``StrategyRuntimeError``，绝不重试。
    """

    def __init__(self, strategy_id: str, code: str, message: str):
        self.code = code
        super().__init__(strategy_id, message or code)


class EvidenceFactorError(StrategyRuntimeError):
    """证据因子读取/版本/reader 基础设施故障（必须阻断新买，卖出保持独立）。

    与合法的单票/单日缺失（FactorValue=MISSING 且原因正常）严格区分：
    读取异常、未冻结/漂移版本、reader 不可用、损坏的因子行均上抛本异常，
    不得降级为 MISSING 让策略按旧基础预算继续买入。
    """

    evidence_error = True


class FrozenReferenceError(StrategyRuntimeError):
    """已知归属的策略快照缺失/损坏/环境不兼容：拒绝本次写操作。"""


class BuiltinStrategyRuntime:
    """内建规则适配器：包装既有 `evaluate_buy` / `evaluate_sell`。

    ``controls`` 可为该持仓冻结的内建参数；``evaluate_*`` 收到的 ``cfg`` 是账户
    级基础配置，用于该持仓时优先使用冻结参数，避免「旧仓用当前 cfg 止损」。
    """

    source = STRATEGY_SOURCE_BUILTIN

    def __init__(self, *, parameters: Optional[dict] = None,
                 strategy_ref: Optional[dict] = None,
                 controls: Optional[StrategyConfig] = None):
        self.parameters = dict(parameters or {})
        self.strategy_ref = dict(strategy_ref or {})
        # 内建身份来自冻结引用（唯一内建 builtin:bs_optimized，或历史冻结的退役旧 ID），
        # 规则体仍是同一 Adapter。
        self.strategy_id = str(self.strategy_ref.get("strategy_id")
                               or BUILTIN_STRATEGY_ID)
        self.controls = controls
        self.last_note: Optional[str] = None
        self.last_note_code: Optional[str] = None

    def _cfg(self, base: StrategyConfig) -> StrategyConfig:
        return self.controls if self.controls is not None else base

    def evaluate_entry(self, *, candidate, row, cfg, prev_row, hist_rows,
                       intraday_bars, sentiment_pct, trade_date, timestamp,
                       phase, account) -> Optional[dict]:
        self.last_note = None
        self.last_note_code = None
        return evaluate_buy(candidate, row, self._cfg(cfg), prev_row, hist_rows,
                            intraday_bars, sentiment_pct)

    def evaluate_exit(self, *, position, row, hold_days, cfg, intraday_bars,
                      trade_date, timestamp, phase, account) -> Optional[dict]:
        signals = evaluate_sell(position, row, hold_days, self._cfg(cfg), intraday_bars)
        return signals[0] if signals else None

    def explain_buy_candidate(self, *args, **kwargs):
        from dragon_quant.review_account.strategy.main import explain_buy_candidate

        if self.controls is not None and len(args) >= 3:
            args = list(args)
            args[2] = self.controls
            args = tuple(args)
        return explain_buy_candidate(*args, **kwargs)

    def explain_buy_checks(self, *args, **kwargs):
        from dragon_quant.review_account.strategy.main import explain_buy_checks

        return explain_buy_checks(*args, **kwargs)


def _freeze_bar(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value


def _safe_intraday_bars(bars, timestamp: int) -> list[dict]:
    """只暴露截至事件时点的已完成分时，并转为纯 dict（不共享 KBar 可变对象）。"""
    result: list[dict] = []
    for bar in bars or []:
        bar_timestamp = getattr(bar, "timestamp", None)
        if isinstance(bar, dict):
            bar_timestamp = bar.get("timestamp", bar_timestamp)
        if bar_timestamp is not None and int(bar_timestamp) > int(timestamp):
            continue
        result.append(_freeze_bar(bar))
    return result


def sanitize_row_for_context(row: Optional[dict], *, phase: str,
                             timestamp: int) -> Optional[dict]:
    """按可得时点裁剪用户 Context 的行情行（白名单优先，避免补漏）。

    - ``daily_fallback`` 的 **open** 事件使用当日完整日K构造 row，其 close/high/low/
      volume 及全部派生指标（ma5/ma10/ma20/volume_ma5/amount_ma5/close_to_ma5_pct/
      return_3d/return_5d/max_drawdown_5d/avg_amplitude_5/atr 等）都含未来信息：
      只公开「开盘价 + 上一交易日/历史 + 当前 bar_* + 限制/事件字段」。
      需要均线等历史指标时读 ``row["prev_row"]``。
    - 分时 ``build_row`` 的当日累计值只由已完成的 bars 计算，属可知数据，保留；
      ``intraday_bars`` 仍按事件时间切片并转纯 dict。
    - 内建引擎读原始 row，golden 行为不变。
    """
    if row is None:
        return None
    if row.get("data_quality") == "daily_fallback" and phase == "open":
        sanitized = {key: row[key] for key in _DAILY_FALLBACK_OPEN_FIELDS if key in row}
    else:
        sanitized = dict(row)
    sanitized["intraday_bars"] = _safe_intraday_bars(
        row.get("intraday_bars"), timestamp)
    return sanitized


class UserStrategyRuntime:
    """用户 workspace 策略运行时：构造只读 Context，校验 Intent，转成引擎信号。"""

    source = STRATEGY_SOURCE_USER

    def __init__(self, *, selection, instance, controls: StrategyConfig,
                 factor_reader=None, strategy_ref: Optional[dict] = None,
                 required_factors=None, factor_versions=None,
                 evidence_factors=None, trading_calendar=None):
        self.selection = selection
        self.instance = instance
        self.controls = controls
        self.factor_reader = factor_reader
        self.strategy_id = selection.strategy_id
        self.descriptor = selection.descriptor
        self.parameters = dict(selection.parameters)
        self.strategy_ref = dict(strategy_ref or {})
        self.required_factors = tuple(
            required_factors if required_factors is not None
            else selection.descriptor.required_factors or ())
        raw_evidence = (
            evidence_factors if evidence_factors is not None
            else getattr(selection.descriptor, "evidence_factors", None) or ())
        self.evidence_factors = tuple(
            name for name in raw_evidence
            if name and name not in self.required_factors)
        self.factor_versions = dict(factor_versions or {})
        self.trading_calendar: tuple[str, ...] = ()
        self.set_trading_calendar(trading_calendar)
        self.last_note: Optional[str] = None
        self.last_note_code: Optional[str] = None
        self.last_evidence_degraded: Optional[str] = None

    # ── 决策 ──
    def evaluate_entry(self, *, candidate, row, cfg, prev_row, hist_rows,
                       intraday_bars, sentiment_pct, trade_date, timestamp,
                       phase, account) -> Optional[dict]:
        self.last_note = None
        self.last_note_code = None
        if row is None:
            return None
        candidate = candidate or {}
        factors = self._required_factors(
            code=candidate.get("code"),
            factor_date=candidate.get("trade_date") or row.get("date"),
            timestamp=timestamp, phase=phase)
        if not self._required_factors_ok(factors):
            return None
        evidence = self._evidence_factors(
            candidate=candidate, trade_date=trade_date,
            timestamp=timestamp, phase=phase)
        if evidence:
            factors = {**factors, **evidence}
        ctx = self._context(candidate=candidate, row=row, position=None,
                            account=account, trade_date=trade_date,
                            timestamp=timestamp, phase=phase, factors=factors)
        intent = self._call("evaluate_entry", ctx)
        if intent is None:
            return None
        intent = self._validate(intent, "buy", "evaluate_entry")
        return self._entry_signal(intent, row, candidate)

    def evaluate_exit(self, *, position, row, hold_days, cfg, intraday_bars,
                      trade_date, timestamp, phase, account) -> Optional[dict]:
        self.last_note = None
        self.last_note_code = None
        if row is None:
            return None
        # 退出只读取 required_factors；证据因子（evidence_factors）不参与退出，
        # 因此不会因证据缺失/读取故障阻断卖出。
        factors = self._required_factors(code=position.code,
                                         factor_date=row.get("date"),
                                         timestamp=timestamp, phase=phase)
        # 退出的缺失处理显式声明：必要因子缺失 → 不产生自定义退出信号并告警。
        if not self._required_factors_ok(factors, for_exit=True):
            return None
        ctx = self._context(candidate={"code": position.code},
                            row=row, position=asdict(position),
                            account=account, trade_date=trade_date,
                            timestamp=timestamp, phase=phase, factors=factors)
        intent = self._call("evaluate_exit", ctx)
        if intent is None:
            return None
        intent = self._validate(intent, "sell", "evaluate_exit")
        return self._exit_signal(intent, row, position)

    def _validate(self, intent, action: str, method: str) -> StrategyIntent:
        try:
            return validate_intent(intent, expected_action=action)
        except Exception as exc:  # noqa: BLE001
            raise StrategyRuntimeError(
                self.strategy_id, f"{method} 返回非法：{exc}") from exc

    def _call(self, method: str, ctx: StrategyContext):
        fn = getattr(self.instance, method)
        try:
            result = fn(ctx)
        except Exception as exc:  # noqa: BLE001 - 用户代码异常必须显式失败
            raise StrategyRuntimeError(
                self.strategy_id, f"{method} 抛出 {type(exc).__name__}: {exc}") from exc
        try:
            return coerce_intent(
                result, expected_action=("buy" if method == "evaluate_entry" else "sell"))
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, StrategyRuntimeError):
                raise
            raise StrategyRuntimeError(
                self.strategy_id, f"{method} 返回非法：{exc}") from exc

    # ── Context 构造 ──
    def _context(self, *, candidate, row, position, account, trade_date,
                 timestamp, phase, factors) -> StrategyContext:
        return StrategyContext.build(
            timestamp=timestamp, trade_date=trade_date, phase=phase,
            candidate=candidate,
            row=sanitize_row_for_context(row, phase=phase, timestamp=timestamp),
            position=position, account=account,
            parameters=dict(self.parameters), factors=factors)

    def _required_factors(self, *, code, factor_date, timestamp, phase) -> dict:
        if not self.required_factors or self.factor_reader is None:
            return {}
        if not code:
            return {}
        try:
            return self.factor_reader.values_for(
                trade_date=factor_date, code=code, as_of_ms=timestamp,
                phase=phase, versions=self.factor_versions,
                names=self.required_factors)
        except Exception as exc:  # noqa: BLE001 - 读取故障必须显式失败，不伪造缺失
            raise StrategyRuntimeError(
                self.strategy_id, f"因子读取失败：{type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _iso_day(value) -> Optional[date]:
        if not isinstance(value, str):
            return None
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None

    def set_trading_calendar(self, calendar) -> None:
        """注入引擎权威交易日列表（仅用于证据严格 T-1 校验；不猜自然日/最近快照）。"""
        if not isinstance(calendar, (list, tuple, set, frozenset)):
            self.trading_calendar = ()
            return
        days: list[str] = []
        for item in calendar:
            if not isinstance(item, str):
                continue
            parsed = self._iso_day(item)
            if parsed is not None:
                text = parsed.isoformat()
                if text not in days:
                    days.append(text)
        self.trading_calendar = tuple(sorted(days))

    def _strict_prev_trading_day(self, trade_date) -> Optional[str]:
        parsed_t = self._iso_day(trade_date)
        if parsed_t is None:
            return None
        prev: Optional[date] = None
        for raw in self.trading_calendar:
            day = self._iso_day(raw)
            if day is None:
                continue
            if day < parsed_t and (prev is None or day > prev):
                prev = day
        return prev.isoformat() if prev is not None else None

    def _evidence_prep_date(self, candidate, trade_date):
        """prep 证据必须精确等于引擎权威日历推算的严格 T-1。"""
        entry_priority = (candidate.get("entry_priority")
                          if isinstance(candidate, dict) else None)
        prep_block = (entry_priority.get("prep")
                      if isinstance(entry_priority, dict) else None)
        source_date = (prep_block.get("source_date")
                       if isinstance(prep_block, dict) else None)
        parsed_source = self._iso_day(source_date)
        if parsed_source is None:
            return None, "prep_source_date_invalid"
        parsed_t = self._iso_day(trade_date)
        if parsed_t is None:
            return None, "trade_date_invalid"
        if not (parsed_source < parsed_t):
            return None, "prep_source_date_not_before_t"
        strict_prev = self._strict_prev_trading_day(trade_date)
        if strict_prev is None:
            return None, "prep_strict_prev_unavailable"
        if parsed_source.isoformat() != strict_prev:
            return None, "prep_source_date_not_strict_prev"
        return strict_prev, None

    def _evidence_factors(self, *, candidate, trade_date, timestamp, phase) -> dict:
        """读取证据因子：合法单票缺失回落旧预算；读取/版本/reader 故障上抛。"""
        self.last_evidence_degraded = None
        if not self.evidence_factors:
            return {}
        from dragon_quant.infra.factor.registry import compute_version, get_spec
        from dragon_quant.strategy_sdk import (
            FACTOR_STATUS_MISSING, FACTOR_STATUS_OK, FACTOR_STATUS_UNAVAILABLE,
            FactorValue,
        )

        def _missing(names, reason):
            return {name: FactorValue(name=name, status=FACTOR_STATUS_MISSING,
                                      reason=reason) for name in names}

        # 版本与来源配置预检：缺冻结版本/版本漂移/未知来源均属于基础设施故障。
        groups: dict[str, list[str]] = {}
        for name in self.evidence_factors:
            try:
                spec = get_spec(name)
            except Exception as exc:  # noqa: BLE001
                raise EvidenceFactorError(
                    self.strategy_id, f"证据因子未注册：{name}") from exc
            frozen = self.factor_versions.get(name)
            if not isinstance(frozen, str) or not frozen:
                raise EvidenceFactorError(
                    self.strategy_id, f"证据因子缺少冻结版本：{name}")
            current = compute_version(spec)
            if current != frozen:
                raise EvidenceFactorError(
                    self.strategy_id,
                    f"证据因子版本不一致：{name} 冻结={frozen} 当前={current}")
            source = getattr(spec, "source", "") or ""
            if source not in ("prep", "auction"):
                raise EvidenceFactorError(
                    self.strategy_id,
                    f"证据因子来源不支持：{name} source={source!r}")
            groups.setdefault(source, []).append(name)
        code = candidate.get("code") if isinstance(candidate, dict) else None
        if not isinstance(code, str) or not code.strip():
            out: dict = {}
            for names in groups.values():
                out.update(_missing(names, "candidate_code_missing"))
            return out
        if self.factor_reader is None:
            raise EvidenceFactorError(
                self.strategy_id, "证据因子读取器不可用（factor_reader=None）")
        trade_date_text = trade_date if isinstance(trade_date, str) else ""
        result: dict = {}
        infra_markers = (
            "version_not_frozen", "version_mismatch", "factor_read_error",
            "factor_reader_unavailable", "available_at 无法解析",
            "factor_value_missing", "read_error", "not_frozen",
        )
        for source, names in groups.items():
            if source == "prep":
                group_date, reason = self._evidence_prep_date(
                    candidate, trade_date_text)
            else:
                group_date = trade_date_text
                reason = (None if self._iso_day(trade_date_text) is not None
                          else "trade_date_invalid")
            if reason or not group_date:
                result.update(_missing(names, reason or "factor_date_invalid"))
                continue
            try:
                values = self.factor_reader.values_for(
                    trade_date=group_date, code=code, as_of_ms=timestamp,
                    phase=phase, versions=self.factor_versions,
                    names=tuple(names))
            except Exception as exc:  # noqa: BLE001 - 读取故障必须上抛禁止新买
                message = (f"证据因子读取失败（{source}@{group_date}）："
                           f"{type(exc).__name__}: {exc}")
                self.last_evidence_degraded = message
                raise EvidenceFactorError(self.strategy_id, message) from exc
            if not isinstance(values, Mapping):
                message = (f"证据因子读取结果非法（{source}@{group_date}）："
                           f"{type(values).__name__}")
                self.last_evidence_degraded = message
                raise EvidenceFactorError(self.strategy_id, message)
            for name in names:
                value = values.get(name)
                if value is None:
                    message = f"证据因子读取结果缺失：{name}@{group_date}"
                    self.last_evidence_degraded = message
                    raise EvidenceFactorError(self.strategy_id, message)
                if isinstance(value, Mapping):
                    status = value.get("status")
                    reason_text = str(value.get("reason") or "")
                else:
                    status = getattr(value, "status", None)
                    reason_text = str(getattr(value, "reason", "") or "")
                if status == FACTOR_STATUS_OK:
                    result[name] = value
                    continue
                has_infra = any(marker in reason_text for marker in infra_markers)
                if status in (FACTOR_STATUS_MISSING, FACTOR_STATUS_UNAVAILABLE) \
                        and not has_infra:
                    # 合法单票/单时点缺失：沿用旧逻辑（策略跳过双证据上限）。
                    result[name] = value
                    continue
                message = (f"证据因子不可用：{name} status={status!r} "
                           f"reason={reason_text or 'unknown'}")
                self.last_evidence_degraded = message
                raise EvidenceFactorError(self.strategy_id, message)
        return result

    def _required_factors_ok(self, factors: dict, *, for_exit: bool = False) -> bool:
        if not self.required_factors:
            return True
        missing = [name for name in self.required_factors
                   if name not in factors or factors[name].value is None
                   or factors[name].status == FACTOR_STATUS_MISSING]
        if not missing:
            return True
        self.last_note_code = "strategy_required_factor_missing"
        self.last_note = f"必要因子缺失：{'、'.join(missing)}"
        if for_exit:
            self.last_note = f"自定义退出跳过：{self.last_note}"
        return False

    # ── Intent → 引擎信号 ──
    def _entry_signal(self, intent: StrategyIntent, row: dict, candidate: dict) -> dict:
        priority = int(round(intent.priority))
        signal = {
            "strategy_id": self.strategy_id,
            "strategy_source": STRATEGY_SOURCE_USER,
            "strategy_ref": dict(self.strategy_ref),
            "reason_code": intent.reason_code,
            "position_pct": intent.position_pct,
            "evidence": dict(intent.evidence),
            "date": row.get("date"),
            "phase": row.get("phase"),
            "observed_at": row.get("observed_at"),
            "candidate_trade_date": (candidate or {}).get("trade_date"),
            "rank": (candidate or {}).get("rank"),
        }
        return {"action": "BUY", "code": intent.reason_code,
                "reason_text": intent.reason_text or intent.reason_code,
                "priority": priority, "signal": signal}

    def _exit_signal(self, intent: StrategyIntent, row: dict, position: Position) -> dict:
        fraction = float(intent.exit_fraction or 1.0)
        signal = {
            "strategy_id": self.strategy_id,
            "strategy_source": STRATEGY_SOURCE_USER,
            "strategy_ref": dict(self.strategy_ref),
            "reason_code": intent.reason_code,
            "exit_fraction": fraction,
            "evidence": dict(intent.evidence),
            "date": row.get("date"),
            "phase": row.get("phase"),
            "observed_at": row.get("observed_at"),
        }
        return {"action": "SELL", "code": intent.reason_code,
                "reason_text": intent.reason_text or intent.reason_code,
                "signal": signal}

    def explain_buy_candidate(self, candidate, row, cfg, prev_row=None,
                              hist_rows=None, intraday_bars=None,
                              sentiment_pct=None):
        detail = {
            "code": (candidate or {}).get("code"),
            "name": (candidate or {}).get("name", ""),
            "rank": (candidate or {}).get("rank"),
            "passed": False, "reason_code": "no_signal",
            "reason_text": "策略未给出买入信号",
            "signal": {}, "full_signal": None,
            "observed_at": (row or {}).get("observed_at"),
            "phase": (row or {}).get("phase"),
            "checks": [],
            "strategy_id": self.strategy_id,
        }
        if row is None:
            detail["reason_code"] = "no_row"
            detail["reason_text"] = "缺少行情行"
            return detail
        try:
            signal = self.evaluate_entry(
                candidate=candidate, row=row, cfg=self.controls, prev_row=prev_row,
                hist_rows=hist_rows, intraday_bars=intraday_bars,
                sentiment_pct=sentiment_pct, trade_date=row.get("date", ""),
                timestamp=int(row.get("observed_at") or 0),
                phase=row.get("phase", ""), account={"cash": 0, "position_count": 0})
        except StrategyRuntimeError:
            raise
        if signal:
            detail.update({"passed": True, "reason_code": signal["code"],
                           "reason_text": signal["reason_text"],
                           "signal": signal.get("signal") or {},
                           "full_signal": signal})
        elif self.last_note:
            detail["reason_code"] = self.last_note_code or "no_signal"
            detail["reason_text"] = self.last_note
        return detail

    def explain_buy_checks(self, *args, **kwargs):
        return []


# ─── 独立进程 worker 运行时（Web 执行用户代码的唯一入口） ────────────────


class _LegacyProtocolFallback(Exception):
    """v2 内容快照不支持该输入时，本事件安全退回旧 v1 完整 Context 协议。"""


class _WorkerContext:
    """Raw per-event context handed to the worker serializer (no parent freeze)."""

    __slots__ = ("timestamp", "trade_date", "phase", "candidate", "row",
                 "position", "account", "parameters", "factors",
                 "raw_intraday_bars", "raw_row")

    def __init__(self, *, timestamp, trade_date, phase, candidate, row,
                 position, account, parameters, factors, raw_intraday_bars,
                 raw_row):
        self.timestamp = timestamp
        self.trade_date = trade_date
        self.phase = phase
        self.candidate = candidate
        self.row = row
        self.position = position
        self.account = account
        self.parameters = parameters
        self.factors = factors
        self.raw_intraday_bars = raw_intraday_bars
        self.raw_row = raw_row


def _raw_intraday_prefix(bars, timestamp: int) -> list:
    """Same timestamp cutoff as _safe_intraday_bars, keeping raw bar objects."""
    result = []
    for bar in bars or []:
        bar_timestamp = getattr(bar, "timestamp", None)
        if isinstance(bar, dict):
            bar_timestamp = bar.get("timestamp", bar_timestamp)
        if bar_timestamp is not None and int(bar_timestamp) > int(timestamp):
            continue
        result.append(bar)
    return result


def _worker_sanitize_row(row: Optional[dict], *, phase: str,
                         timestamp: int) -> tuple[Optional[dict], list]:
    """sanitize_row_for_context without eagerly converting intraday bars."""
    if row is None:
        return None, []
    if row.get("data_quality") == "daily_fallback" and phase == "open":
        sanitized = {key: row[key] for key in _DAILY_FALLBACK_OPEN_FIELDS if key in row}
    else:
        sanitized = dict(row)
    raw_bars = _raw_intraday_prefix(row.get("intraday_bars"), timestamp)
    # Placeholder: protocol v2 streams/freezes the intraday prefix separately
    # while preserving key presence and insertion order.
    sanitized["intraday_bars"] = None
    return sanitized, raw_bars


class WorkerUserStrategyRuntime(UserStrategyRuntime):
    """在独立子进程中执行用户策略；父进程只收发版本化 JSON。

    因子读取仍在本进程（只读存储，不执行用户代码）；用户代码异常/超时/坏输出
    显式失败并清理子进程。worker 不是安全沙箱。

    协议：优先协商 v2（能力 history_ref_v1/intraday_stream_v1：完整历史块每个
    实际历史视图只发送/冻结一次，分时按前缀增量发送）；旧 worker 拒绝 v2 时
    回退 v1 逐事件完整 Context（保持旧协议兼容）。
    """

    _HISTORY_CACHE_LIMIT = 64
    _INTRADAY_CACHE_LIMIT = 64
    _RESYNC_CODES = frozenset({"unknown_history", "unknown_intraday"})

    def __init__(self, *, selection, controls: StrategyConfig, init_payload: dict,
                 factor_reader=None, strategy_ref=None, required_factors=None,
                 factor_versions=None, evidence_factors=None,
                 trading_calendar=None, timeout: float = 20.0,
                 stream_protocol: bool = False):
        super().__init__(selection=selection, instance=None, controls=controls,
                         factor_reader=factor_reader, strategy_ref=strategy_ref,
                         required_factors=required_factors,
                         factor_versions=factor_versions,
                         evidence_factors=evidence_factors,
                         trading_calendar=trading_calendar)
        import queue
        import subprocess
        import sys
        import threading

        self.timeout = timeout
        self._stream_protocol = bool(stream_protocol)
        self._init_payload = dict(init_payload)
        self._protocol = 1
        self._capabilities: frozenset = frozenset()
        self._wire_bytes = 0
        self._wire_messages = 0
        self._wire_evals = 0
        self._next_token = 0
        self._history_cache: OrderedDict = OrderedDict()
        self._intraday_cache: OrderedDict = OrderedDict()
        self._queue: "queue.Queue" = queue.Queue()
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "dragon_quant.workspace.worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        try:
            self._init_worker(init_payload)
        except Exception:
            self.close()
            raise

    def _reset_stream_state(self) -> None:
        """Bounded per-worker protocol caches; cleared on init/resync."""
        self._history_cache = OrderedDict()
        self._intraday_cache = OrderedDict()

    def _init_worker(self, init_payload: dict) -> None:
        self._reset_stream_state()
        forced = os.environ.get("DQ_WORKER_PROTOCOL", "").strip()
        requested = bool(getattr(self, "_stream_protocol", False))
        want_v2 = requested or forced == "2"
        if forced == "1" or (want_v2 and not native_bridge.available()):
            want_v2 = False
        if not want_v2:
            # Legacy v1 handshake is the default for non-replay paths and the
            # compatibility/fault fallback for every deployment.
            self._send({"op": "init", "protocol": 1, **init_payload})
            reply = self._recv()
            self._protocol = int(reply.get("protocol") or 1)
            self._capabilities = frozenset(reply.get("capabilities") or ())
            return
        self._send({"op": "init", "protocol": 2,
                    "capabilities": ["history_ref_v1", "intraday_stream_v1"],
                    **init_payload})
        try:
            reply = self._recv()
        except StrategyRuntimeError as exc:
            # Old worker (protocol 1) rejects protocol 2 without dying; retry
            # the legacy handshake so mixed-version deployments keep working.
            if "协议版本不兼容" not in str(exc) and "协议不兼容" not in str(exc):
                raise
            self._send({"op": "init", "protocol": 1, **init_payload})
            reply = self._recv()
            self._protocol = int(reply.get("protocol") or 1)
            self._capabilities = frozenset(reply.get("capabilities") or ())
            return
        protocol = int(reply.get("protocol") or 1)
        capabilities = frozenset(reply.get("capabilities") or ())
        required = frozenset({"history_ref_v1", "intraday_stream_v1"})
        if protocol == 2 and required <= capabilities:
            self._protocol = 2
            self._capabilities = capabilities
        else:
            self._protocol = 1
            self._capabilities = capabilities

    def _read_loop(self) -> None:
        try:
            for line in self._proc.stdout:  # type: ignore[union-attr]
                self._queue.put(line)
        finally:
            self._queue.put(None)

    def _send(self, payload: dict) -> None:
        import json

        try:
            assert self._proc.stdin is not None
            text = json.dumps(payload, ensure_ascii=False) + "\n"
            self._wire_bytes += len(text.encode("utf-8"))
            self._wire_messages += 1
            if payload.get("op") == "eval":
                self._wire_evals += 1
            self._proc.stdin.write(text)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise StrategyRuntimeError(self.strategy_id, f"worker 进程已退出：{exc}") from exc

    def _recv(self) -> dict:
        import json

        try:
            line = self._queue.get(timeout=self.timeout)
        except Exception as exc:  # queue.Empty
            self.close()
            raise StrategyRuntimeError(
                self.strategy_id, f"worker 超时（>{self.timeout}s）或已崩溃") from exc
        if line is None:
            self.close()
            raise StrategyRuntimeError(self.strategy_id, "worker 进程无响应（EOF）")
        try:
            reply = json.loads(line)
        except json.JSONDecodeError as exc:
            self.close()
            raise StrategyRuntimeError(self.strategy_id, f"worker 返回坏 JSON：{exc}") from exc
        if not reply.get("ok"):
            error_code = reply.get("error_code")
            if error_code:
                raise WorkerProtocolError(
                    self.strategy_id, str(error_code),
                    str(reply.get("error") or error_code))
            raise StrategyRuntimeError(self.strategy_id, str(reply.get("error")))
        return reply

    def _context(self, *, candidate, row, position, account, trade_date,
                 timestamp, phase, factors):
        if self._protocol == 2:
            sanitized, raw_bars = _worker_sanitize_row(
                row, phase=phase, timestamp=timestamp)
        else:
            sanitized = sanitize_row_for_context(row, phase=phase,
                                                 timestamp=timestamp)
            raw_bars = None
        return _WorkerContext(
            timestamp=int(timestamp),
            trade_date=str(trade_date),
            phase=str(phase),
            candidate=candidate or {},
            row=sanitized,
            position=position,
            account=account or {},
            parameters=dict(self.parameters),
            factors=factors,
            raw_intraday_bars=raw_bars,
            raw_row=row)

    def _legacy_eval_payload(self, kind: str, ctx, *,
                             resanitize: bool = False) -> dict:
        if isinstance(ctx, StrategyContext):
            context = ctx
        else:
            row = ctx.row
            if resanitize:
                row = sanitize_row_for_context(
                    getattr(ctx, "raw_row", None),
                    phase=ctx.phase, timestamp=ctx.timestamp)
            context = StrategyContext.build(
                timestamp=ctx.timestamp, trade_date=ctx.trade_date,
                phase=ctx.phase, candidate=ctx.candidate, row=row,
                position=ctx.position, account=ctx.account,
                parameters=ctx.parameters, factors=ctx.factors)
        return {"op": "eval", "kind": kind,
                "context": context_to_payload(context)}

    @staticmethod
    def _context_code(ctx) -> str:
        for source in (getattr(ctx, "candidate", None),
                       getattr(ctx, "position", None)):
            if isinstance(source, Mapping):
                code = source.get("code")
                if code:
                    return str(code)
        return ""

    def _history_message(self, code: str, day, hist_rows: list) -> dict:
        key = (code, day)
        entry = self._history_cache.get(key)
        if entry is not None:
            equal = native_bridge.rows_equal_flat(entry["rows"], hist_rows)
            if equal is None:
                raise _LegacyProtocolFallback()
            if equal:
                self._history_cache.move_to_end(key)
                return {"token": entry["token"]}
        # Only verified flat-scalar dict rows are cached/snapshotted; nested or
        # special values safely fall back to the legacy full-context protocol.
        snapshot = native_bridge.copy_rows_flat(hist_rows)
        if snapshot is None:
            raise _LegacyProtocolFallback()
        token = self._next_token
        self._next_token += 1
        self._history_cache[key] = {"token": token, "rows": snapshot}
        self._history_cache.move_to_end(key)
        while len(self._history_cache) > self._HISTORY_CACHE_LIMIT:
            self._history_cache.popitem(last=False)
        payload_rows = native_bridge.copy_rows(
            snapshot, lambda value: [dict(row) for row in value])
        return {"token": token, "rows": payload_rows}

    def _intraday_message(self, code: str, day, raw_bars: list) -> Optional[dict]:
        key = (code, day)
        if not raw_bars:
            self._intraday_cache.pop(key, None)
            return None
        entry = self._intraday_cache.get(key)
        if entry is not None:
            snapshots = entry["snapshots"]
            if len(raw_bars) >= len(snapshots):
                match = native_bridge.bar_prefix_match(raw_bars, snapshots)
                if match is None:
                    raise _LegacyProtocolFallback()
                if match:
                    new_bars = raw_bars[len(snapshots):]
                    if new_bars:
                        new_snapshots = native_bridge.bar_snapshots(new_bars)
                        if new_snapshots is None:
                            raise _LegacyProtocolFallback()
                        message = {"token": entry["token"],
                                   "count": len(raw_bars),
                                   "bars": sdk_types._plain(
                                       [_freeze_bar(bar) for bar in new_bars])}
                        snapshots.extend(new_snapshots)
                    else:
                        message = {"token": entry["token"],
                                   "count": len(raw_bars)}
                    self._intraday_cache.move_to_end(key)
                    return message
        snapshots = native_bridge.bar_snapshots(raw_bars)
        if snapshots is None:
            raise _LegacyProtocolFallback()
        bars_plain = sdk_types._plain([_freeze_bar(bar) for bar in raw_bars])
        token = self._next_token
        self._next_token += 1
        self._intraday_cache[key] = {"token": token, "snapshots": snapshots}
        self._intraday_cache.move_to_end(key)
        while len(self._intraday_cache) > self._INTRADAY_CACHE_LIMIT:
            self._intraday_cache.popitem(last=False)
        return {"token": token, "bars": bars_plain, "count": len(raw_bars)}

    @staticmethod
    def _factors_payload(factors) -> dict:
        return {
            name: {
                "name": value.name, "value": value.value,
                "version": value.version, "available_at": value.available_at,
                "status": value.status, "reason": value.reason,
            }
            for name, value in (factors or {}).items()
        }

    def _build_v2_eval_payload(self, kind: str, ctx: _WorkerContext) -> dict:
        row_raw = ctx.row
        row_plain = None
        history_msg = None
        intraday_msg = None
        if row_raw is not None:
            code = self._context_code(ctx)
            day = row_raw.get("date") or ctx.trade_date
            hist_rows = row_raw.get("hist_rows")
            extract_history = isinstance(hist_rows, list)
            row_fields = {}
            for key, value in row_raw.items():
                if key == "hist_rows" and extract_history:
                    row_fields[key] = None
                else:
                    row_fields[key] = value
            if extract_history:
                history_msg = self._history_message(code, day, hist_rows)
            intraday_msg = self._intraday_message(
                code, day, getattr(ctx, "raw_intraday_bars", None) or [])
            row_plain = sdk_types._plain(row_fields)
        return {
            "op": "eval", "kind": kind,
            "context": {
                "format": 2,
                "timestamp": ctx.timestamp,
                "trade_date": ctx.trade_date,
                "phase": ctx.phase,
                "candidate": sdk_types._plain(ctx.candidate or {}),
                "row": row_plain,
                "position": (sdk_types._plain(ctx.position)
                             if ctx.position is not None else None),
                "account": sdk_types._plain(ctx.account or {}),
                "parameters": sdk_types._plain(ctx.parameters or {}),
                "factors": self._factors_payload(ctx.factors),
                "history": history_msg,
                "intraday": intraday_msg,
            },
        }

    def _call(self, method: str, ctx: StrategyContext):
        kind = "entry" if method == "evaluate_entry" else "exit"
        if self._protocol != 2 or isinstance(ctx, StrategyContext):
            self._send(self._legacy_eval_payload(kind, ctx))
            reply = self._recv()
        else:
            for attempt in (0, 1):
                try:
                    payload = self._build_v2_eval_payload(kind, ctx)
                    self._send(payload)
                except (TypeError, ValueError, _LegacyProtocolFallback):
                    # Non-JSON/non-plain/unsupported-snapshot values: fall back
                    # to the exact legacy Context freeze/plain path; retry
                    # next events from a fresh stream state.
                    self._reset_stream_state()
                    self._send(self._legacy_eval_payload(
                        kind, ctx, resanitize=True))
                    reply = self._recv()
                    break
                try:
                    reply = self._recv()
                    break
                except WorkerProtocolError as exc:
                    if attempt == 0 and exc.code in self._RESYNC_CODES:
                        self._reset_stream_state()
                        continue
                    raise
        intent = reply.get("intent")
        if intent is None:
            return None
        return StrategyIntent(**intent)

    def close(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True
        try:
            if self._proc.poll() is None:
                self._send({"op": "shutdown"})
        except Exception:  # noqa: BLE001
            pass
        try:
            self._proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            try:
                self._proc.kill()
            except Exception:  # noqa: BLE001
                pass


# ─── 运行时装配 ────────────────────────────────────────────────────────────


def build_builtin_runtime(cfg: StrategyConfig, *, parameters=None,
                          strategy_ref=None) -> BuiltinStrategyRuntime:
    params = dict(parameters or {})
    ref = dict(strategy_ref or {"schema_version": 1,
                                "strategy_id": BUILTIN_STRATEGY_ID})
    controls = None
    if ref.get("strategy_id") == LEGACY_BUILTIN_STRATEGY_ID:
        # 早期内建引用可能只冻结覆盖项。历史基准配置已知时尊重该配置；
        # 由当前策略解析旧仓时则使用旧默认，显式冻结的参数优先。
        legacy_values = cfg.to_json_dict()
        if cfg.strategy_name not in LEGACY_BUILTIN_STRATEGY_IDS:
            legacy_values.update(strategy_name=LEGACY_BUILTIN_STRATEGY_ID,
                                 require_rising_ma5=False)
        controls = StrategyConfig.from_dict({**legacy_values, **params})
    elif params:
        try:
            controls = StrategyConfig.from_dict({**cfg.to_json_dict(), **params})
        except (TypeError, ValueError):
            controls = None
    return BuiltinStrategyRuntime(parameters=params, strategy_ref=ref,
                                  controls=controls)


def build_legacy_builtin_runtime(cfg: StrategyConfig) -> BuiltinStrategyRuntime:
    """无归属旧仓（legacy）的退出运行时：历史身份 + 旧默认（require_rising_ma5=False）。

    无 ``strategy_ref`` 的历史持仓仍走旧退出规则，不冒用当前唯一内建 profile
    的新身份或新默认参数。
    """
    legacy_cfg = StrategyConfig.from_dict({
        **cfg.to_json_dict(),
        "strategy_name": LEGACY_BUILTIN_STRATEGY_ID,
        "require_rising_ma5": False,
    })
    return BuiltinStrategyRuntime(
        parameters={},
        strategy_ref={"schema_version": 1,
                      "strategy_id": LEGACY_BUILTIN_STRATEGY_ID},
        controls=legacy_cfg)


def build_user_runtime(selection, controls: StrategyConfig, *,
                       factor_reader=None, strategy_ref=None,
                       required_factors=None, factor_versions=None,
                       evidence_factors=None,
                       trading_calendar=None) -> UserStrategyRuntime:
    """构造用户策略实例（显式执行路径才导入模块）。"""
    config = selection.workspace
    if config is None:
        raise StrategyRuntimeError(selection.strategy_id, "缺少 workspace")
    try:
        instance, _merged = create_strategy(config, selection.descriptor,
                                            selection.parameters)
    except Exception as exc:  # noqa: BLE001
        raise StrategyRuntimeError(selection.strategy_id, str(exc)) from exc
    return UserStrategyRuntime(
        selection=selection, instance=instance, controls=controls,
        factor_reader=factor_reader,
        strategy_ref=(strategy_ref or {"schema_version": 1,
                                       "strategy_id": selection.strategy_id}),
        required_factors=required_factors, factor_versions=factor_versions,
        evidence_factors=evidence_factors,
        trading_calendar=trading_calendar)


def build_runtime_for_selection(selection, controls: StrategyConfig, *,
                                factor_reader=None, strategy_ref=None,
                                required_factors=None, factor_versions=None,
                                evidence_factors=None,
                                trading_calendar=None):
    if selection.descriptor.source == "builtin":
        return build_builtin_runtime(controls, parameters=selection.parameters,
                                     strategy_ref=strategy_ref)
    return build_user_runtime(selection, controls, factor_reader=factor_reader,
                              strategy_ref=strategy_ref,
                              required_factors=required_factors,
                              factor_versions=factor_versions,
                              evidence_factors=evidence_factors,
                              trading_calendar=trading_calendar)


def ref_identity(ref: Optional[dict]) -> tuple:
    """冻结身份（不含展示字段）；相同身份才允许复用活动运行时。"""
    ref = ref or {}
    versions = ref.get("factor_versions") or {}
    version_key = tuple(sorted((str(k), str(v)) for k, v in versions.items()))
    evidence = ref.get("evidence_factors")
    evidence_key = (tuple(sorted(str(n) for n in evidence))
                    if isinstance(evidence, (list, tuple)) else ())
    return (ref.get("workspace_id"), ref.get("strategy_id"), ref.get("snapshot_id"),
            ref.get("params_hash"), version_key, evidence_key)


class FrozenRuntimeProvider:
    """按 ``strategy_ref`` 构造冻结运行时（缓存 + 缺失即拒绝）。"""

    def __init__(self, controls: StrategyConfig, *, factor_reader_factory=None,
                 worker_factory=None):
        self.controls = controls
        self.factor_reader_factory = factor_reader_factory
        self.worker_factory = worker_factory
        self._cache: dict[tuple, object] = {}

    # 供引擎/服务复用
    def resolve(self, strategy_id: str, ref: dict):
        ref = dict(ref or {})
        if strategy_id:
            ref.setdefault("strategy_id", strategy_id)
        return self.build(ref)

    def close(self) -> None:
        for runtime in self._cache.values():
            closer = getattr(runtime, "close", None)
            if callable(closer):
                closer()

    def build(self, ref: dict, *, fresh: bool = False):
        ref = dict(ref or {})
        self._verify_ref(ref)
        key = ref_identity(ref)
        if not fresh and key in self._cache:
            return self._cache[key]
        if not ref.get("strategy_id"):
            raise FrozenReferenceError("<unknown>", "缺少 strategy_id，无法解析策略版本")
        runtime = self._build(ref)
        if not fresh:
            # fresh=True 用于独立模拟（每个 split / 参数变体各建实例），不跨实验复用。
            self._cache[key] = runtime
        return runtime

    @staticmethod
    def _verify_ref(ref: dict) -> None:
        """引用自洽性：params 必须与其 params_hash 一致（缓存前校验，防伪造复用）。"""
        strategy_id = str(ref.get("strategy_id") or "<unknown>")
        from dragon_quant.workspace import snapshots

        params = dict(ref.get("params") or {})
        expected = snapshots.params_hash(params)
        if strategy_id.startswith("user:"):
            if not ref.get("params_hash") or ref["params_hash"] != expected:
                raise FrozenReferenceError(
                    strategy_id, "params 与 params_hash 不一致（拒绝伪造引用）")
            return
        # 内建：冻结参数必须与 params_hash 自洽（缺失 params_hash 的旧引用保持兼容）。
        if ref.get("params_hash") and ref["params_hash"] != expected:
            raise FrozenReferenceError(
                strategy_id, "params 与 params_hash 不一致（拒绝伪造引用）")

    def _build(self, ref: dict):
        strategy_id = str(ref["strategy_id"])
        if strategy_id.startswith("user:"):
            return self._from_snapshot(ref)
        return self._builtin(ref)

    def _builtin(self, ref: dict):
        from dragon_quant.workspace import snapshots

        strategy_id = str(ref["strategy_id"])
        frozen_version = ref.get("toolkit_version")
        current = snapshots.builtin_ref(strategy_id=strategy_id,
                                        params=ref.get("params") or {})
        if frozen_version and frozen_version != current.get("toolkit_version"):
            raise FrozenReferenceError(
                strategy_id,
                f"内建实现版本不一致（冻结 {frozen_version}，当前 "
                f"{current.get('toolkit_version')}），请用匹配版本环境续算")
        return build_builtin_runtime(self.controls, parameters=ref.get("params") or {},
                                     strategy_ref=ref)

    def _from_snapshot(self, ref: dict):
        from pathlib import Path

        from dragon_quant.workspace import catalog, snapshots
        from dragon_quant.workspace.config import WorkspaceConfig
        from dragon_quant.workspace.main import StrategySelection

        strategy_id = str(ref["strategy_id"])
        snapshot_id = ref.get("snapshot_id")
        root = ref.get("workspace")
        if not snapshot_id or not root:
            raise FrozenReferenceError(
                strategy_id, "缺少冻结快照路径/ID，拒绝执行（不冒用当前源码）")
        workspace_id = str(ref.get("workspace_id") or "")
        probe = WorkspaceConfig(root=Path(root), workspace_id=workspace_id, revision=1)
        try:
            snapshot_root = snapshots.snapshot_dir(probe, str(snapshot_id))
            manifest = snapshots.read_snapshot(probe, str(snapshot_id))
        except Exception as exc:  # noqa: BLE001
            raise FrozenReferenceError(
                strategy_id, f"冻结快照 {snapshot_id} 缺失或损坏：{exc}") from exc
        ok, reason = snapshots.snapshot_compatible(manifest)
        if not ok:
            raise FrozenReferenceError(strategy_id, reason)
        verified = snapshots.verify_snapshot(probe, str(snapshot_id))
        if not verified["ok"]:
            raise FrozenReferenceError(
                strategy_id, "冻结快照内容哈希不一致（源码被篡改或损坏）")
        parameters = dict(ref.get("params") or {})
        expected_hash = snapshots.params_hash(parameters)
        if ref.get("params_hash") and ref["params_hash"] != expected_hash:
            raise FrozenReferenceError(
                strategy_id, "params 与 params_hash 不一致（拒绝伪造引用）")
        if manifest.get("params_hash") != expected_hash:
            raise FrozenReferenceError(
                strategy_id, "快照参数哈希与引用不一致（拒绝伪造引用）")
        files = manifest.get("files") or {}
        descriptor_rel = next(
            (rel for rel in files if rel == "strategy.json"
             or rel.endswith("/strategy.json")), None)
        if descriptor_rel is None:
            raise FrozenReferenceError(strategy_id, "冻结快照缺少 strategy.json")
        config = WorkspaceConfig(
            root=snapshot_root, workspace_id=workspace_id, revision=1,
            strategies=[descriptor_rel],
            factors=sorted(rel for rel in files if rel.startswith("factors/")))
        descriptor = catalog.load_user_descriptor(snapshot_root, descriptor_rel)
        if not descriptor.valid:
            raise FrozenReferenceError(
                strategy_id, "冻结快照 descriptor 非法：" + "；".join(descriptor.errors))
        selection = StrategySelection(strategy_id=strategy_id, descriptor=descriptor,
                                      workspace=config, parameters=parameters)
        required = tuple(ref.get("required_factors") or descriptor.required_factors or ())
        # 旧 ref 无 evidence_factors → []（历史冻结身份不可改写）。
        raw_evidence = (ref.get("evidence_factors")
                        if "evidence_factors" in ref else ())
        evidence = tuple(
            name for name in (raw_evidence or ())
            if name and name not in required)
        versions = dict(ref.get("factor_versions") or {})
        names = tuple(dict.fromkeys((*required, *evidence)))
        reader = (self.factor_reader_factory(names, versions)
                  if self.factor_reader_factory is not None and names else None)
        if self.worker_factory is not None:
            return self.worker_factory(selection, self.controls, ref,
                                       required, versions, snapshot_root, reader)
        return build_user_runtime(selection, self.controls, factor_reader=reader,
                                  strategy_ref=ref, required_factors=required,
                                  factor_versions=versions,
                                  evidence_factors=evidence)


def make_runtime_resolver(base_selection, controls: StrategyConfig, *,
                          factor_reader_factory=None, worker_factory=None):
    """混合归属退出运行时解析器：严格按持仓 ``strategy_ref`` 冻结身份构造。"""
    provider = FrozenRuntimeProvider(controls, factor_reader_factory=factor_reader_factory,
                                     worker_factory=worker_factory)
    return provider.resolve


def make_frozen_runtime_factories(provider: "FrozenRuntimeProvider", ref: dict):
    """实验用运行时工厂（基线 / 参数变体），每次调用都新建独立实例。

    工厂模式：把「按冻结身份构造运行时」与「参数变体快照发布」收敛到唯一实现，
    研究编排与回归测试共用同一条生产路径，避免测试自建等价逻辑而漏掉真实缺陷。

    - ``baseline_factory``：同一冻结引用，``fresh=True`` 绕过缓存（split / 成本
      压力各自独立，禁止有状态策略跨 split 污染）。
    - ``variant_factory(params)``：基于**已冻结源码**发布新参数快照
      （新 ``snapshot_id`` / ``params_hash``），再构造独立实例；绝不读取当前
      workspace 源码，也不允许改 ``params`` 复用旧引用。
    """
    frozen = dict(ref or {})

    def baseline_factory():
        return provider.build(frozen, fresh=True)

    def variant_factory(params):
        from dragon_quant.workspace import snapshots

        merged = {**(frozen.get("params") or {}), **dict(params or {})}
        variant_ref = snapshots.publish_parameter_variant(frozen, merged)
        return provider.build(variant_ref, fresh=True)

    return baseline_factory, variant_factory


def make_worker_factory(timeout: float = 20.0, *, stream_protocol: bool = False):
    """构造 worker 运行时工厂（Web 执行用户代码用）。

    ``stream_protocol=True`` 仅用于历史 replay（review-account 全量/增量）；
    其他 live/continuous/影子路径默认保持既有 v1 协议语义。
    """

    def factory(selection, controls, ref, required, versions, snapshot_root, reader):
        workspace = selection.workspace
        descriptor_rel = (workspace.strategies[0] if workspace is not None
                          and workspace.strategies else "strategy.json")
        init_payload = {
            "workspace_root": str(snapshot_root),
            "workspace_id": ref.get("workspace_id"),
            "descriptor_rel": descriptor_rel,
            "params": ref.get("params") or {},
        }
        evidence = tuple(name for name in (
            ref.get("evidence_factors") or ()) if name and name not in required)
        return WorkerUserStrategyRuntime(
            selection=selection, controls=controls, init_payload=init_payload,
            factor_reader=reader, strategy_ref=ref, required_factors=required,
            factor_versions=versions, evidence_factors=evidence,
            timeout=timeout, stream_protocol=stream_protocol)

    return factory


def make_provider(controls: StrategyConfig, *, factor_reader_factory=None,
                  worker_factory=None) -> FrozenRuntimeProvider:
    return FrozenRuntimeProvider(controls, factor_reader_factory=factor_reader_factory,
                                 worker_factory=worker_factory)
