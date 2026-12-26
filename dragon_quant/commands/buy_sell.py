"""buy / sell 命令：实盘辅助买卖信号（纯信号记账）。"""

from __future__ import annotations

import json
import sys


def handle_buy(args, services):
    """执行当前时点的买入信号（纯信号记账，非模拟账户）。"""
    from dragon_quant.commands import _shared
    from dragon_quant.review_account.live_trade.main import run_buy

    as_json = getattr(args, "json", False)
    raw_date = getattr(args, "date", None)
    trade_date = raw_date
    try:
        if getattr(args, "live", False):
            result = _run_live(args, services, "buy")
            if as_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _print_live_plan(result)
            return
        trade_date = _resolve_trade_date(raw_date)
        selection = _resolve_selection(getattr(args, "workspace", None),
                                       getattr(args, "strategy", None))
        call_kwargs = dict(
            source=args.source, verbose=not as_json, as_of=args.at,
            strategy_params=_shared.load_strategy_params(args.config),
            force=getattr(args, "force", False), services=services)
        if selection is not None:
            call_kwargs["selection"] = selection
        result = run_buy(trade_date, **call_kwargs)
        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except ValueError as e:
        if as_json:
            print(json.dumps({"ok": False, "mode": "buy",
                              "trade_date": trade_date or _resolve_trade_date(None),
                              "error": str(e)}, ensure_ascii=False, indent=2))
        else:
            print(f"⏸ 暂不执行买入：{e}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        from dragon_quant.commands._shared import is_lock_busy, lock_busy_payload

        if not is_lock_busy(exc):
            raise
        if as_json:
            print(json.dumps({"ok": False, "mode": "buy",
                              "trade_date": trade_date or _resolve_trade_date(None),
                              "error": str(exc),
                              **lock_busy_payload(exc)},
                             ensure_ascii=False, indent=2))
        else:
            print(f"⏸ 暂不执行买入：{exc}", file=sys.stderr)
        sys.exit(1)


def handle_sell(args, services):
    """执行当前时点的卖出信号（纯信号记账，非模拟账户）。"""
    from dragon_quant.commands import _shared
    from dragon_quant.review_account.live_trade.main import run_sell

    trade_date = _resolve_trade_date(args.date)
    as_json = getattr(args, "json", False)
    try:
        if getattr(args, "live", False):
            result = _run_live(args, services, "sell")
            if as_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _print_live_plan(result)
            return
        # sell 默认评估全部归属；--strategy 只筛选该归属持仓，不替换退出规则。
        selection = _resolve_active_selection(getattr(args, "workspace", None))
        call_kwargs = dict(
            source=args.source, verbose=not as_json, as_of=args.at,
            strategy_params=_shared.load_strategy_params(args.config),
            force=getattr(args, "force", False), services=services)
        if selection is not None:
            call_kwargs["selection"] = selection
        if getattr(args, "strategy", None) is not None:
            call_kwargs["only_strategy_id"] = args.strategy
        result = run_sell(trade_date, **call_kwargs)
        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except ValueError as e:
        if as_json:
            print(json.dumps({"ok": False, "mode": "sell",
                              "trade_date": trade_date,
                              "error": str(e)}, ensure_ascii=False, indent=2))
        else:
            print(f"⏸ 暂不执行卖出：{e}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        from dragon_quant.commands._shared import is_lock_busy, lock_busy_payload

        if not is_lock_busy(exc):
            raise
        if as_json:
            print(json.dumps({"ok": False, "mode": "sell",
                              "trade_date": trade_date,
                              "error": str(exc),
                              **lock_busy_payload(exc)},
                             ensure_ascii=False, indent=2))
        else:
            print(f"⏸ 暂不执行卖出：{exc}", file=sys.stderr)
        sys.exit(1)


def _resolve_selection(workspace, strategy_name):
    from dragon_quant.workspace.config import resolve_workspace_path

    looks_like_id = bool(strategy_name and ":" in strategy_name)
    if not (workspace or looks_like_id or resolve_workspace_path(None) is not None):
        return None
    from dragon_quant.workspace.main import resolve_selection

    return resolve_selection(explicit_workspace=workspace,
                             explicit_strategy_id=strategy_name)


def _resolve_active_selection(workspace):
    from dragon_quant.workspace.config import resolve_workspace_path

    if not (workspace or resolve_workspace_path(None) is not None):
        return None
    from dragon_quant.workspace.main import resolve_selection

    return resolve_selection(explicit_workspace=workspace)


def _resolve_trade_date(raw):
    from dragon_quant.commands._shared import resolve_trade_date
    return resolve_trade_date(raw)


def _run_live(args, services, command):
    """live 模式：拒绝冲突的旧回放参数，只读共享实时决策计划。"""
    legacy_conflicts = []
    if getattr(args, "date", None) is not None:
        legacy_conflicts.append("--date")
    if getattr(args, "at", None) is not None:
        legacy_conflicts.append("--at")
    if getattr(args, "force", False):
        legacy_conflicts.append("--force")
    if getattr(args, "source", "v2") != "v2":
        legacy_conflicts.append(f"--source {getattr(args, 'source', '')}")
    if legacy_conflicts:
        raise ValueError(
            "live 模式不接受历史/强制参数：" + "、".join(legacy_conflicts)
            + "（请去掉后重试；历史回放请去掉 --live）")
    from dragon_quant.commands import _shared
    from dragon_quant.review_account.live_trade.main import run_live_plan

    selection = (_resolve_selection(getattr(args, "workspace", None),
                                    getattr(args, "strategy", None))
                 if command == "buy" else
                 _resolve_active_selection(getattr(args, "workspace", None)))
    strategy_params = _shared.load_strategy_params(getattr(args, "config", None))
    only_strategy = getattr(args, "strategy", None) if command == "sell" else None
    result = run_live_plan(
        command, strategy_params=strategy_params, selection=selection,
        services=services, only_strategy_id=only_strategy)
    return result


def _print_live_plan(result: dict) -> None:
    tag = "买入" if result.get("mode") == "live_buy" else "卖出"
    print(f"【实时{tag}计划 · {result.get('trade_date')}】"
          f" {result.get('decision_time')} ｜{result.get('mode')}")
    if result.get("plan_only"):
        print("  阶段：09:25–09:30 开盘前计划（09:30 后需新鲜数据重新校验再执行）")
    for intent in result.get("intents") or []:
        side = "买入" if intent.get("side") == "BUY" else "卖出"
        print(f"  {side} {intent.get('name') or intent.get('code')}"
              f"（{intent.get('code')}）qty={intent.get('qty')} "
              f"参考价 {intent.get('ref_price')} 仓位 {intent.get('position_pct')}"
              f"［{intent.get('strategy_id') or '内建'}］决策 {_fmt_ms(intent.get('decision_ts'))}"
              f"｜{intent.get('reason_code')} {intent.get('reason_text')}"
              f"｜数据质量 {intent.get('data_quality')}｜状态 {intent.get('status')}")
    if not result.get("intents"):
        print(f"  {result.get('reason_text')}")
    for note in result.get("degraded") or []:
        print(f"  ⚠️ {note}")
    print("  （只读计划：不发送委托、不写入信号/持仓状态）")


def _fmt_ms(ms):
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(int(ms) / 1000, ZoneInfo("Asia/Shanghai")).strftime("%H:%M:%S")
    except Exception:
        return str(ms)
