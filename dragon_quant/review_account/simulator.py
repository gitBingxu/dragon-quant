import logging
from dataclasses import asdict

from dragon_quant.review_account.data import MarketData, historical_events
from dragon_quant.review_account.engine import TradingEngine
from dragon_quant.review_account.indicators import post_exit_stats
from dragon_quant.review_account.market import (
    calendar_start, candidate_loader, collect_candidates_ex, load_market_sentiment,
)
from dragon_quant.review_account.models import (
    AccountState, ClosedPosition, Snapshot, StrategyConfig, TimelineEvent,
    UNAVAILABLE_SUSPENDED,
)

logger = logging.getLogger(__name__)


def annotate_post_exit(positions: list[ClosedPosition], data: MarketData) -> None:
    """为已平仓记录补算清仓后 5 日窗口指标（事后评估，不参与交易决策）。

    在 ``AccountSimulator.run()`` **之外**调用（service 落库前），保证回测核心保持纯 as-of。
    逐 code 只取一次日K；任一条失败仅将该 code 的三字段降级为 None/None/0，绝不中断回测。
    实现依赖 ``MarketData.daily`` 的内存缓存键（回测当天已对同一 code 取过日K），
    若未来修改 ``daily`` 的缓存键计算方式，需重新评估重复拉取成本。
    """
    groups: dict[str, list[ClosedPosition]] = {}
    for p in positions:
        groups.setdefault(p.code, []).append(p)
    for code, items in groups.items():
        history = None
        try:
            history = data.daily(code, min(p.exit_date for p in items))
        except Exception as exc:
            # 命名缓存未知覆盖缺口/损坏/冲突必须显式终止，不得静默降级为 None。
            from dragon_quant.review_account.market_cache_store import MarketCacheError
            if isinstance(exc, MarketCacheError):
                raise
            logger.warning("清仓后窗口指标补算失败（日K不可用）code=%s: %s", code, exc)
        for p in items:
            stats = {"post_exit_max_return": None, "post_exit_max_drawdown": None,
                     "post_exit_window_days": 0}
            if history is not None:
                try:
                    stats = post_exit_stats(history, p.exit_date, p.exit_price)
                except Exception as exc:
                    logger.warning("清仓后窗口指标计算失败 code=%s exit=%s: %s",
                                   code, p.exit_date, exc)
            p.post_exit_max_return = stats["post_exit_max_return"]
            p.post_exit_max_drawdown = stats["post_exit_max_drawdown"]
            p.post_exit_window_days = stats["post_exit_window_days"]


class AccountSimulator:
    def __init__(self, cfg: StrategyConfig, provider=None, data=None, *,
                 initial_state=None, base_equity=None, peak_equity=None,
                 start_realized_pnl=0.0, candidate_source=None,
                 auction_source=None, snapshot_loader=None,
                 sentiment_loader=None, factor_loader=None,
                 factor_model=None, runtime=None, runtime_resolver=None):
        """``initial_state`` / ``base_equity`` / ``peak_equity`` 是增量续算入口。

        三者缺省时与旧行为逐位一致：``AccountState(cfg.initial_cash)``、
        ``_base_equity = _peak = _previous = cfg.initial_cash``。买卖/成交/风控
        规则仍全部由 ``TradingEngine`` 复用，本类不复制任何规则。
        """
        self.cfg = StrategyConfig.from_dict(cfg.to_json_dict())
        self.data = data or MarketData(provider=provider)
        self.state = initial_state or AccountState(cfg.initial_cash)
        self.engine = TradingEngine(cfg, self.state, runtime=runtime,
                                    runtime_resolver=runtime_resolver)
        self.trades, self.snapshots, self.closed_positions, self.events = [], [], [], []
        self._base_equity = cfg.initial_cash if base_equity is None else base_equity
        self._peak = cfg.initial_cash if peak_equity is None else peak_equity
        self._previous = self._base_equity
        self._start_realized_pnl = float(start_realized_pnl or 0.0)
        # 实验编排注入的冻结输入（生产默认 None → 仍读活动仓储）。
        self._candidate_source = candidate_source
        self._auction_source = auction_source
        self._snapshot_loader = snapshot_loader
        self._sentiment_loader = sentiment_loader
        self._factor_loader = factor_loader
        self._factor_model = factor_model
        self._calendar = []
        self._day_quality = {}
        self._ranking_modes = {}
        self._pool_sources = {}
        self._fallback_reasons = {}
        self._prep_snapshot_dates = {}
        self._auction_rows = {}
        self._priority_degraded = []
        self._suspended_days = {}
        self._unavailable_days = {}
        self._data_degraded = []
        self._factor_degraded_days = []

    def run(self, date_from: str, date_to: str) -> dict:
        if date_from > date_to:
            raise ValueError("开始日期不能晚于结束日期")
        self._calendar = self.data.calendar(calendar_start(date_from, self.cfg.candidate_lookback_days), date_to)
        # 引擎权威交易日历注入活动运行时：证据因子严格 T-1 必须由该日历精确推算。
        active_runtime = getattr(self.engine, "runtime", None)
        setter = getattr(active_runtime, "set_trading_calendar", None)
        if callable(setter):
            setter(self._calendar)
        days = [d for d in self._calendar if date_from <= d <= date_to]
        from dragon_quant.review_account.market import DataCoverageError
        if not days:
            raise DataCoverageError("回测区间没有完整交易日")
        for day in days:
            candidates, ctx = collect_candidates_ex(
                self._calendar, day, self.cfg,
                self._candidate_source or candidate_loader(self.cfg.source),
                auction_loader=self._auction_source,
                snapshot_loader=self._snapshot_loader,
                factor_loader=self._factor_loader,
                factor_model=self._factor_model)
            if (self.cfg.factor_ranking_enabled
                    and ctx.get("factor_mode") == "degraded"):
                self._factor_degraded_days.append(day)
            self._ranking_modes[day] = ctx["ranking_mode"]
            self._pool_sources[day] = ctx["pool_source"]
            self._fallback_reasons[day] = ctx["fallback_reason"]
            self._prep_snapshot_dates[day] = ctx["prep_snapshot_date"]
            self._auction_rows[day] = ctx["auction_rows"]
            for note in ctx.get("degraded") or []:
                if note not in self._priority_degraded:
                    self._priority_degraded.append(note)
            self.state.sentiment_pct = (
                self._sentiment_loader(day) if self._sentiment_loader is not None
                else load_market_sentiment(self._calendar, day, self.cfg))
            codes = {c["code"] for c in candidates} | {p.code for p in self.state.positions}
            day_trades = []
            details = {}
            day_fired = []
            day_suspended, day_unavailable = set(), {}
            for event in historical_events(day, candidates, codes, self.data):
                day_unavailable.update(event.unavailable)
                day_suspended |= event.suspended
                if event.rows:
                    self._day_quality[day] = next(iter(event.rows.values())).get("data_quality", "strict_5min")
                result = self.engine.step(event)
                self.trades.extend(result["trades"])
                day_trades.extend(result["trades"])
                self.closed_positions.extend(result["positions"])
                for detail in result["details"]:
                    details[(detail["code"], detail["reason_code"])] = detail
                if result.get("fired_gate"):
                    day_fired.extend(result["fired_gate"])
                for trade in result["trades"]:
                    self.events.append(TimelineEvent(day, trade.side, f"{trade.side} {trade.name or trade.code}",
                                                     trade.reason_text, trade.reason_code, trade.code, trade.name,
                                                     self.state.cash, signal=trade.signal))
            if day_unavailable:
                self._unavailable_days[day] = dict(sorted(day_unavailable.items()))
                if day_suspended:
                    self._suspended_days[day] = sorted(day_suspended)
                    self._data_degraded.append(
                        f"{day} 停牌跳过 {len(day_suspended)} 只："
                        f"{'、'.join(sorted(day_suspended))}")
                others = sorted(c for c, r in day_unavailable.items()
                                if r != UNAVAILABLE_SUSPENDED)
                if others:
                    self._data_degraded.append(
                        f"{day} 日K不可用跳过 {len(others)} 只：{'、'.join(others)}")
            day_fired = list(dict.fromkeys(day_fired))  # 同一闸门逐事件去重
            snapshot = self._snapshot(day)
            if not day_trades:
                if not day_unavailable:
                    hold_text = "未出现可成交的新信号"
                elif len(day_unavailable) >= len(codes):
                    hold_text = "当日全部标的停牌/无行情，跳过评估"
                else:
                    hold_text = (f"当日 {len(day_unavailable)} 只停牌/无行情标的跳过，"
                                 "其余标的未出现可成交的新信号")
                self.events.append(TimelineEvent(day, "HOLD" if self.state.positions else "IDLE",
                    "继续持有" if self.state.positions else "空仓",
                    hold_text,
                    "no_execution",
                    cash=self.state.cash, total_equity=snapshot.total_equity, signal={}))
            # 决策记录：无论当日是否有成交，details 统一合并到该日第一条事件（M4）。
            first = next((e for e in self.events if e.event_date == day), None)
            if first is not None:
                first.signal = {
                    **(first.signal or {}),
                    "ranking_mode": ctx["ranking_mode"],
                    "pool_source": ctx["pool_source"],
                    "fallback_reason": ctx["fallback_reason"],
                    "details": list(details.values()),
                }
                if day_fired:
                    first.signal["fired_gate"] = day_fired
            for event in self.events:
                if event.event_date == day:
                    event.total_equity = snapshot.total_equity
        return self._result(date_from, date_to)

    def _snapshot(self, day):
        state = self.state
        market_value = sum(p.qty * state.marks.get(p.code, p.entry_price) for p in state.positions)
        equity = state.cash + market_value
        self._peak = max(self._peak, equity)
        p = state.positions[0] if len(state.positions) == 1 else None
        cost = sum(p.cost for p in state.positions)
        snapshot = Snapshot(day, state.cash, market_value, equity,
                            (equity / self._previous - 1) * 100,
                            (equity / self._base_equity - 1) * 100,
                            (equity / self._peak - 1) * 100,
                            p.code if p else "MULTI" if state.positions else "",
                            p.name if p else f"{len(state.positions)}只持仓" if state.positions else "",
                            sum(p.qty for p in state.positions), p.entry_price if p else None,
                            state.marks.get(p.code, p.entry_price) if p else None,
                            (market_value / cost - 1) * 100 if cost else None)
        import json
        # 快照时冻结每只持仓的盯市价，供下一段增量恢复「期初盯市价值」。
        for held in state.positions:
            held.mark = state.marks.get(held.code, held.entry_price)
        snapshot.positions_json = json.dumps([asdict(p) for p in state.positions], ensure_ascii=False)
        self.snapshots.append(snapshot)
        self._previous = equity
        return snapshot

    def _result(self, start, end):
        final = self.snapshots[-1].total_equity
        count = len(self.closed_positions)
        positions = list(self.closed_positions)
        fallback_days = sum(1 for q in self._day_quality.values() if q == "daily_fallback")
        quality = ("strict_5min" if not fallback_days
                   else "daily_fallback" if fallback_days == len(self._day_quality) else "mixed")
        modes = set(self._ranking_modes.values())
        ranking_mode = next(iter(modes)) if len(modes) == 1 else ("mixed" if modes else "legacy")
        return {"date_from": start, "date_to": end, "initial_cash": self.cfg.initial_cash,
                "ranking_mode": ranking_mode,
                "ranking_modes": dict(self._ranking_modes),
                "pool_sources": dict(self._pool_sources),
                "fallback_reasons": dict(self._fallback_reasons),
                "prep_snapshot_dates": dict(self._prep_snapshot_dates),
                "auction_rows": dict(self._auction_rows),
                "priority_degraded": list(self._priority_degraded),
                "suspended_days": {d: list(c) for d, c in self._suspended_days.items()},
                "suspended_codes": sorted({c for codes in self._suspended_days.values()
                                           for c in codes}),
                "suspended_days_count": len(self._suspended_days),
                "unavailable_days": {
                    d: {c: r for c, r in m.items() if r != UNAVAILABLE_SUSPENDED}
                    for d, m in self._unavailable_days.items()
                    if any(r != UNAVAILABLE_SUSPENDED for r in m.values())
                },
                "data_degraded": list(self._data_degraded),
                "final_equity": final, "total_return": (final / self._base_equity - 1) * 100,
                "base_equity": self._base_equity,
                "max_drawdown": min(s.drawdown for s in self.snapshots), "trade_count": len(self.trades),
                "win_rate": sum(p.realized_return > 0 for p in self.closed_positions) / count * 100 if count else None,
                "realized_pnl": sum(t.realized_pnl for t in self.trades
                                    if t.side == "SELL"),
                "start_realized_pnl": self._start_realized_pnl,
                "realized_pnl_total": (self._start_realized_pnl
                                       + sum(t.realized_pnl for t in self.trades
                                             if t.side == "SELL")),
                "trades": self.trades, "snapshots": self.snapshots, "positions": positions, "events": self.events,
                "account_state": self.state.to_dict(), "data_quality": quality,
                "fallback_days": fallback_days, "total_days": len(self._day_quality),
                "strategy_params": self.cfg.to_json_dict()}
