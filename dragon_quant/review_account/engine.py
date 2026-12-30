from dragon_quant.review_account.strategy.execution import (
    apply_sell_fill, buy_quantity, daily_fallback_sell_price, fee, fill_price, track_peak,
)
from dragon_quant.review_account.market import at, event_date
from dragon_quant.review_account.models import (
    AccountState, ClosedPosition, MarketEvent, Position, StrategyConfig, Trade,
    unavailable_text,
)
from dragon_quant.review_account.strategy.priority import TRI_LABELS, key_components, rank_key
from dragon_quant.review_account.strategy.risk import risk_governor
from dragon_quant.review_account.strategy.runtime import (
    StrategyRuntimeError, build_builtin_runtime, build_legacy_builtin_runtime,
)
from dragon_quant.review_account.strategy.main import (
    explain_buy_candidate, explain_buy_checks,
)


class TradingEngine:
    def __init__(self, cfg: StrategyConfig, state: AccountState, runtime=None,
                 runtime_resolver=None, buy_selector=None):
        self.cfg, self.state = cfg, state
        # runtime=None 时逐位复用既有内建规则（默认行为不变）。
        self.runtime = runtime or build_builtin_runtime(cfg)
        # 混合归属：按持仓冻结归属解析退出运行时（旧/未知归属回退内建）。
        self.runtime_resolver = runtime_resolver
        # 可选影子择优钩子：默认 None 严格走原排序取第一逻辑。
        self.buy_selector = buy_selector

    def _pick_signal(self, signals):
        if self.buy_selector is None:
            return 0
        try:
            index = self.buy_selector(signals, self.cfg)
        except Exception:  # noqa: BLE001 - 选择钩子失败保守回退原首选
            return 0
        if isinstance(index, bool) or not isinstance(index, int):
            return 0
        if index < 0 or index >= len(signals):
            return 0
        return index


    def step(self, event: MarketEvent) -> dict:
        state, cfg = self.state, self.cfg
        result = {"trades": [], "positions": [], "details": [], "reason_code": "no_signal"}
        if event.timestamp <= state.last_event:
            return {**result, "reason_code": "already_processed"}
        day = event_date(event.timestamp)
        if state.trade_date != day:
            state.pending = [o for o in state.pending if o["side"] == "SELL"]
            state.trade_date, state.sold_today, state.buys_today = day, False, 0
            state.realized_today = 0.0
        for code, row in event.rows.items():
            state.marks[code] = row.get("execution_price") or row["bar_close"]
        # 停牌/不可用持仓：不评估、不更新峰值，但按最近可得价格估值，避免净值回落成本价。
        for code, price in event.last_closes.items():
            if code not in event.rows:
                state.marks[code] = price
        for detail in self._unavailable_details(event):
            result["details"].append(detail)
        equity = self._equity()
        state.peak_equity = max(state.peak_equity, equity)
        _, risk_allow_buy, fired = risk_governor(cfg, state, equity)
        if fired:
            result.setdefault("fired_gate", []).extend(fired)
        for order in sorted(list(state.pending), key=lambda o: o["side"] != "SELL"):
            if order["created_at"] >= event.timestamp:
                continue
            row = event.rows.get(order["stock_code"])
            if not row:
                continue
            if row.get("execution_timestamp", event.timestamp) <= order["created_at"]:
                continue
            if order["side"] == "BUY" and (not event.allow_buy or not risk_allow_buy):
                continue
            if order["side"] == "BUY" and (state.sold_today or event.timestamp - order["created_at"] > 300_000
                    or state.buys_today >= cfg.max_daily_buys):
                state.pending.remove(order)
                continue
            price = fill_price(row, order["side"], cfg, raw=self._raw_fill_price(order, row))
            if price is None:
                if row.get("execution_price") is None:
                    continue
                result["reason_code"] = "untradable_price"
                if order["side"] == "BUY":
                    state.pending.remove(order)
                continue
            trade, closed = self._fill(order, row, price, day)
            state.pending.remove(order)
            if trade:
                result["trades"].append(trade)
            if closed:
                result["positions"].append(closed)
        if event.phase in {"open", "bar", "late", "close"}:
            for p in list(state.positions):
                row = event.rows.get(p.code)
                if not row:
                    continue
                entry_ts = p.entry_signal.get("fill_timestamp", at(p.entry_date, "15:00"))
                observation = row["bar_timestamp"]
                key = f"sell:{p.code}"
                if event.timestamp <= entry_ts or state.evaluated.get(key, 0) >= observation:
                    continue
                state.evaluated[key] = observation
                hold_days = sum(p.entry_date < r["date"] < day for r in row["hist_rows"]) + (day > p.entry_date)
                if event.phase != "close" and not any(
                        o["stock_code"] == p.code and o["side"] == "SELL"
                        for o in state.pending):
                    sell_row = row
                    if row["bar_timestamp"] <= entry_ts:
                        sell_row = {**row, "bar_low": row["bar_close"], "bar_high": row["bar_close"]}
                    runtime = self._runtime_for(p)
                    signal = runtime.evaluate_exit(
                        position=p, row=sell_row, hold_days=hold_days, cfg=cfg,
                        intraday_bars=row["intraday_bars"], trade_date=day,
                        timestamp=event.timestamp, phase=event.phase,
                        account=self._account_dict(equity))
                    if signal:
                        state.pending.append(self._order(p.code, p.name, signal, event.timestamp))
                # The current bar cannot activate protection retroactively within that same bar.
                track_peak(p, row, entry_ts)
            buy_window = (event.phase != "close" and event.allow_buy and risk_allow_buy
                          and not state.sold_today)
            if (buy_window and state.buys_today < cfg.max_daily_buys
                    and len(state.positions) < cfg.max_positions
                    and not any(o["side"] == "BUY" for o in state.pending)):
                signals = []
                held = {p.code for p in state.positions}
                for cand in event.candidates:
                    if cand["code"] in event.unavailable:
                        continue  # 已由 _unavailable_details 在闸门外输出
                    row = event.rows.get(cand["code"])
                    if cand["code"] in held:
                        checks = (explain_buy_checks(
                            cand, row, cfg, row.get("prev_row"), row.get("hist_rows"),
                            row.get("intraday_bars")) if row else [])
                        result["details"].append({
                            "code": cand["code"], "name": cand.get("name", ""),
                            "passed": False, "rank": cand.get("rank"),
                            "reason_code": "already_holding", "reason_text": "已持仓",
                            "signal": {}, "full_signal": None,
                            "observed_at": row.get("observed_at") if row else None,
                            "phase": row.get("phase") if row else None,
                            "checks": checks})
                        continue
                    key = f"buy:{cand['code']}"
                    if row and state.evaluated.get(key, 0) >= row["bar_timestamp"]:
                        continue
                    if row:
                        state.evaluated[key] = row["bar_timestamp"]
                    detail = self._entry_detail(cand, row, cfg, event, equity,
                                                state.sentiment_pct)
                    result["details"].append(detail)
                    if detail["passed"] and detail.get("full_signal"):
                        signals.append((detail["full_signal"], cand))
                # 择优：P/A 三值 tier → 五维综合分 → 买点得分 → 代码（两引擎共用 key）。
                signals.sort(key=lambda x: rank_key(
                    x[0], x[1], cfg.auction_ranking_enabled,
                    getattr(cfg, "factor_ranking_enabled", False)))
                if signals:
                    chosen_index = self._pick_signal(signals)
                    sig, cand = signals[chosen_index]
                    state.pending.append(self._order(cand["code"], cand.get("name", ""), sig, event.timestamp))
                    others = [item for idx, item in enumerate(signals)
                              if idx != chosen_index]
                    for position, (other_sig, other) in enumerate(others, start=2):
                        result["details"].append(
                            self._ranked_out_detail(
                                other, other_sig, position, cfg,
                                row=event.rows.get(other["code"])))
            elif (buy_window and state.buys_today >= cfg.max_daily_buys
                    and len(state.positions) < cfg.max_positions):
                # 当日买入次数已满：只记一次，避免在每个后续事件重复追加。
                limit_key = f"limit:{day}"
                if limit_key not in state.evaluated:
                    state.evaluated[limit_key] = 1
                    held = {p.code for p in state.positions}
                    for cand in event.candidates:
                        if cand["code"] in event.unavailable:
                            continue  # 已由 _unavailable_details 在闸门外输出
                        if cand["code"] in held:
                            continue
                        row = event.rows.get(cand["code"])
                        checks = (explain_buy_checks(
                            cand, row, cfg, row.get("prev_row"), row.get("hist_rows"),
                            row.get("intraday_bars")) if row else [])
                        result["details"].append(
                            self._unsignaled_detail(
                                cand, "daily_buy_limit",
                                f"当日买入次数已达上限 {cfg.max_daily_buys}", cfg,
                                row=row, checks=checks))
        state.last_event = event.timestamp
        result["pending"] = list(state.pending)
        if state.pending:
            result["reason_code"] = "pending_execution"
        return result

    @staticmethod
    def _order(code, name, signal, timestamp):
        payload = signal.get("signal") or {}
        return {"stock_code": code, "name": name, "side": signal["action"], "code": signal["code"],
                "reason_text": signal["reason_text"], "signal": signal["signal"], "created_at": timestamp,
                "exit_fraction": payload.get("exit_fraction"),
                "position_pct": payload.get("position_pct"),
                "strategy_ref": payload.get("strategy_ref")}

    def _unavailable_details(self, event) -> list[dict]:
        """停牌/不可用候选的 detail：在买窗闸门外产出，每 code 每日一条。"""
        details = []
        mark = at(event_date(event.timestamp), "00:00")
        for cand in event.candidates:
            reason = event.unavailable.get(cand["code"])
            if reason is None:
                continue
            key = f"unavailable:{cand['code']}"
            if self.state.evaluated.get(key, 0) >= mark:
                continue
            self.state.evaluated[key] = mark
            details.append(self._detail_base(cand, self.cfg, reason,
                                             unavailable_text(reason)))
        return details

    @staticmethod
    def _detail_base(candidate, cfg, reason_code, reason_text, signal=None,
                     row=None, checks=None):
        detail = {
            "code": candidate.get("code"), "name": candidate.get("name", ""),
            "rank": candidate.get("rank"), "passed": False,
            "reason_code": reason_code, "reason_text": reason_text,
            "signal": {}, "full_signal": None,
            "observed_at": row.get("observed_at") if row else None,
            "phase": row.get("phase") if row else None,
            "checks": checks or [],
            "entry_priority": candidate.get("entry_priority") or {},
            "priority_key": key_components(
                signal or {}, candidate, cfg.auction_ranking_enabled,
                getattr(cfg, "factor_ranking_enabled", False)),
        }
        block = detail["entry_priority"].get("auction")
        if isinstance(block, dict) and block.get("loaded"):
            detail["would_veto"] = block.get("state") is False
        return detail

    @classmethod
    def _ranked_out_detail(cls, candidate, signal, position, cfg, row=None):
        entry = candidate.get("entry_priority") or {}
        a_state = (entry.get("auction") or {}).get("state")
        p_state = (entry.get("prep") or {}).get("state")
        checks = (explain_buy_checks(
            candidate, row, cfg, row.get("prev_row"), row.get("hist_rows"),
            row.get("intraday_bars"), selected_rule=signal.get("code")) if row else [])
        return cls._detail_base(
            candidate, cfg, "ranked_out",
            f"排序第 {position}（A={TRI_LABELS.get(a_state, '未知')}, "
            f"P={TRI_LABELS.get(p_state, '未知')}），当日最多买入 {cfg.max_daily_buys} 只，未入选",
            signal=signal, row=row, checks=checks)

    @classmethod
    def _unsignaled_detail(cls, candidate, reason_code, reason_text, cfg,
                           row=None, checks=None):
        return cls._detail_base(candidate, cfg, reason_code, reason_text,
                                row=row, checks=checks)

    def _equity(self) -> float:
        return self.state.cash + sum(p.qty * self.state.marks.get(p.code, p.entry_price)
                                     for p in self.state.positions)

    def _account_dict(self, equity: float) -> dict:
        return {"cash": self.state.cash, "equity": equity,
                "position_count": len(self.state.positions),
                "sold_today": self.state.sold_today}

    def _active_ref(self) -> dict:
        """活跃策略的冻结归属（无 service 冻结时给最小可路由身份）。"""
        ref = dict(getattr(self.runtime, "strategy_ref", {}) or {})
        ref.setdefault("strategy_id", getattr(self.runtime, "strategy_id", ""))
        ref.setdefault("schema_version", 1)
        return ref

    def _runtime_for(self, position):
        """严格按持仓冻结身份选择退出运行时。

        - 无 ref 的旧仓 → legacy 内建（不冒用当前活动策略）；
        - 身份与活动运行时完全一致（含 snapshot/params_hash/factor_versions）才复用；
        - 其余已知归属必须由解析器从快照构造；构造失败显式上抛，不静默退当前/内建。
        """
        from dragon_quant.review_account.strategy.runtime import ref_identity

        ref = getattr(position, "strategy_ref", None) or {}
        owner = ref.get("strategy_id")
        if not owner:
            # 无归属旧仓：历史身份 + 旧退出规则（不冒用当前 profile/新身份）。
            return build_legacy_builtin_runtime(self.cfg)
        if ref_identity(ref) == ref_identity(getattr(self.runtime, "strategy_ref", {})):
            return self.runtime
        if self.runtime_resolver is None:
            raise StrategyRuntimeError(
                owner, "缺少冻结运行时解析器，拒绝用当前源码退出旧持仓")
        return self.runtime_resolver(owner, ref)

    def _entry_detail(self, cand, row, cfg, event, equity, sentiment_pct):
        """买入评估：内建走既有诊断投影；用户策略构造简化 detail。"""
        prev_row = row.get("prev_row") if row else None
        hist_rows = row.get("hist_rows") if row else None
        intraday = row.get("intraday_bars") if row else None
        if getattr(self.runtime, "source", "builtin") == "builtin":
            return explain_buy_candidate(cand, row, cfg, prev_row, hist_rows,
                                         intraday, sentiment_pct)
        try:
            signal = self.runtime.evaluate_entry(
                candidate=cand, row=row, cfg=cfg, prev_row=prev_row,
                hist_rows=hist_rows, intraday_bars=intraday,
                sentiment_pct=sentiment_pct, trade_date=event_date(event.timestamp),
                timestamp=event.timestamp, phase=event.phase,
                account=self._account_dict(equity))
        except StrategyRuntimeError:
            raise
        return self._user_detail(cand, row, signal)

    def _user_detail(self, cand, row, signal) -> dict:
        passed = bool(signal)
        detail = {
            "code": cand.get("code"), "name": cand.get("name", ""),
            "rank": cand.get("rank"), "passed": passed,
            "reason_code": (signal["code"] if signal
                            else (getattr(self.runtime, "last_note_code", None) or "no_signal")),
            "reason_text": (signal["reason_text"] if signal
                            else (getattr(self.runtime, "last_note", None) or "策略未给出买入信号")),
            "signal": (signal or {}).get("signal") or {},
            "full_signal": signal,
            "observed_at": row.get("observed_at") if row else None,
            "phase": row.get("phase") if row else None,
            "checks": [], "strategy_id": getattr(self.runtime, "strategy_id", ""),
        }
        if signal:
            detail["priority_key"] = key_components(
                signal, cand, self.cfg.auction_ranking_enabled,
                getattr(self.cfg, "factor_ranking_enabled", False))
        return detail

    def _raw_fill_price(self, order, row):
        """日K兜底日的卖出按原因近似定价；盘中及买入仍用 execution_price。"""
        if order["side"] == "SELL" and row.get("data_quality") == "daily_fallback":
            p = next((p for p in self.state.positions if p.code == order["stock_code"]), None)
            if p is not None:
                return daily_fallback_sell_price(p, row, order["code"], self.cfg)
        return None

    def _fill(self, order, row, price, day):
        state, cfg = self.state, self.cfg
        ref = order.get("strategy_ref") or (
            (order.get("signal") or {}).get("strategy_ref")) or self._active_ref()
        signal = {**order["signal"], "decision_timestamp": order["created_at"],
                  "fill_timestamp": row["observed_at"], "execution_price": row["execution_price"],
                  "delay_seconds": (row["observed_at"] - order["created_at"]) / 1000,
                  "strategy_ref": dict(ref)}
        code, side = order["stock_code"], order["side"]
        if side == "BUY":
            if any(p.code == code for p in state.positions) or len(state.positions) >= cfg.max_positions:
                return None, None
            equity = state.cash + sum(p.qty * state.marks.get(p.code, p.entry_price) for p in state.positions)
            delevel, _, _ = risk_governor(cfg, state, equity)
            budget_scale = delevel
            if cfg.sentiment_sizing_enabled and state.sentiment_pct is not None:
                budget_scale *= state.sentiment_pct
            # 用户策略的 position_pct 是建议上限，仍受共享仓位/现金/风险预算约束。
            pct = order.get("position_pct")
            if pct is not None and 0 < pct < 100:
                budget_scale *= pct / 100
            qty = buy_quantity(state.cash, equity, price, cfg, budget_scale)
            if not qty:
                return None, None
            amount, cost_fee = price * qty, fee(price * qty, side, cfg)
            state.cash -= amount + cost_fee
            p = Position(code, order["name"], qty, day, price, amount + cost_fee,
                         order["code"], order["reason_text"], signal, highest_price=price,
                         strategy_ref=dict(ref))
            state.positions.append(p)
            state.buys_today += 1
            return Trade(day, code, p.name, side, price, qty, amount, cost_fee, -cost_fee,
                         state.cash, qty, order["code"], order["reason_text"], signal), None
        p = next((p for p in state.positions if p.code == code), None)
        if p is None or p.entry_date >= day:
            return None, None
        # 出场信号携带持仓自己的冻结归属，而不是当前活动策略。
        signal["strategy_ref"] = dict(getattr(p, "strategy_ref", None) or {})
        fill = apply_sell_fill(p, price, order["code"], cfg, order.get("exit_fraction"))
        state.cash += fill["amount"] - fill["fee"]
        state.sold_today = True
        state.realized_today += fill["pnl"]
        closed = None
        if not fill["partial"]:
            days = sum(p.entry_date < r["date"] < day for r in row["hist_rows"]) + 1
            # 跨段归因：继承持仓以「期初盯市价值」为成本基准，只归本段盈亏；
            # 本段新仓取整笔净盈亏（含费用）。绝不把生命周期收益当本段贡献。
            if p.inherited and p.period_start_qty > 0:
                start_value = p.period_start_qty * (
                    p.period_start_mark or p.entry_price)
                pnl_this_run = p.realized_pnl - p.period_start_realized_pnl
                period_pnl = pnl_this_run + p.period_start_cost - start_value
            else:
                start_value = None
                period_pnl = p.realized_pnl
            closed = ClosedPosition(p.code, p.name, p.entry_date, p.entry_price, p.initial_qty,
                                    p.entry_reason_code, p.entry_signal, day, price, order["code"], signal,
                                    p.realized_pnl / p.initial_cost * 100, days,
                                    realized_pnl=p.realized_pnl,
                                    initial_cost=p.initial_cost,
                                    period_pnl=period_pnl,
                                    period_start_value=start_value,
                                    inherited=p.inherited)
            state.positions.remove(p)
            state.consecutive_losses = state.consecutive_losses + 1 if closed.realized_return < 0 else 0
        return Trade(day, code, p.name, side, price, fill["qty"], fill["amount"], fill["fee"],
                     fill["pnl"], state.cash, p.qty, order["code"], order["reason_text"], signal), closed
