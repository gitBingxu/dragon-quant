"""sim-trade 命令：模拟交易生命周期/配置/运行/只读验证。"""

from __future__ import annotations

import getpass
import json
import sys


def handle(args, services):
    action = getattr(args, "sim_trade_action", None)
    as_json = bool(getattr(args, "json", False))
    if action is None:
        print("用法: dragon-quant sim-trade {start,status,stop,check,run,config,recover} ...",
              file=sys.stderr)
        sys.exit(2)
    if action == "config":
        _handle_config(args, as_json)
        return
    if action == "start":
        _handle_start(args, as_json)
        return
    if action == "status":
        _handle_status(args, as_json)
        return
    if action == "stop":
        _handle_stop(args, as_json)
        return
    if action == "check":
        _handle_check(args, as_json)
        return
    if action == "run":
        _handle_run(args, services, as_json)
        return
    if action == "recover":
        _handle_recover(args, as_json)
        return
    print("未知 sim-trade 子命令", file=sys.stderr)  # pragma: no cover - argparse 保证
    sys.exit(2)


def _account_for_query(args):
    """显式 --account-id 优先；否则读当前生效配置（无需 token）。"""
    explicit = getattr(args, "account_id", None)
    if explicit:
        return str(explicit), True
    from dragon_quant.sim_trade import main as sim_main
    try:
        account = str(sim_main.load_account_identity() or "").strip()
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"无法解析当前模拟账户配置：{exc}") from exc
    return (account, True) if account else (None, False)


def _print_lifecycle_human(payload: dict) -> None:
    state = payload.get("state") or "unknown"
    account = payload.get("account_id") or "—"
    print(f"模拟交易状态：{state}（账户 {account}）")
    for key, label in (("run_id", "run_id"), ("pid", "pid"),
                       ("trade_date", "交易日"),
                       ("process_ready", "进程就绪"),
                       ("business_status", "业务状态"),
                       ("tradable", "可交易"),
                       ("buy_allowed", "允许买入"),
                       ("sell_allowed", "允许卖出"),
                       ("local_strategy_id", "本地策略"),
                       ("strategy_params_hash", "参数指纹"),
                       ("jimeng_strategy_id", "掘金策略ID"),
                       ("stop_requested", "停止请求"),
                       ("pending_stop", "停止处理中"),
                       ("last_update", "最近更新"),
                       ("log_path", "日志路径"), ("error", "错误")):
        value = payload.get(key)
        if value not in (None, "", False) or key in (
                "process_ready", "stop_requested", "pending_stop"):
            print(f"  {label}: {value}")
    business = payload.get("business") or {}
    warnings = business.get("warnings") or {}
    if warnings.get("missing_prerequisites"):
        print("  缺失/前置: " + ", ".join(
            str(x) for x in warnings["missing_prerequisites"]))
    if warnings.get("overnight_positions"):
        print("  隔夜持仓提醒: " + ", ".join(
            f"{x.get('code')}x{x.get('qty')}"
            for x in warnings["overnight_positions"]))
    if warnings.get("inflight_orders"):
        print("  在途委托提醒: " + ", ".join(
            f"{x.get('code')}/{x.get('side')}/{x.get('status')}"
            for x in warnings["inflight_orders"]))
    if warnings.get("anomalies"):
        print("  异常: " + ", ".join(
            str(x) for x in warnings["anomalies"][:5]))
    if payload.get("message"):
        print(f"  说明: {payload['message']}")
    tail = payload.get("log_tail") or []
    if tail:
        print("  最近日志:")
        for line in tail:
            print(f"    {line}")


def _handle_start(args, as_json: bool) -> None:
    from dragon_quant.commands import _shared
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.sim_trade import main as sim_main

    try:
        poll_seconds = int(getattr(args, "poll_seconds", 60))
        if poll_seconds < 5:
            raise ValueError("--poll-seconds 不能小于 5")
        cfg = sim_main.load_config()
        sim_main.validate_for_run(cfg)
        strategy_params = _shared.load_strategy_params(
            getattr(args, "config", None))
        workspace = getattr(args, "workspace", None)
        strategy = getattr(args, "strategy", None)
        selection = _resolve_selection(workspace, strategy)
        selection_dict = None
        if selection is not None:
            selection_dict = json.loads(json.dumps(
                selection.to_dict(), ensure_ascii=False, default=str))
        now = runtime_clock.now(sim_main.SHANGHAI)
        if now.strftime("%H:%M:%S") >= "15:00:00":
            raise ValueError(
                "当前已收盘（15:00 后不允许启动新模拟交易），请在下一交易日再试")
        payload = sim_main.lifecycle.start_run(
            cfg, poll_seconds=poll_seconds, workspace=workspace,
            strategy=strategy, strategy_params=strategy_params,
            selection=selection_dict, clock_obj=None)
        ok = bool(payload.get("ok"))
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        elif (ok and payload.get("state") == "running"
              and payload.get("ready") is True):
            note = "（已存在就绪运行，未新开进程）" if payload.get("already_running") else ""
            print(f"✅ 模拟交易已就绪运行{note}：账户 {payload.get('account_id')} "
                  f"run_id={payload.get('run_id')} pid={payload.get('pid')}")
            if payload.get("log_path"):
                print(f"  日志: {payload.get('log_path')}")
        elif payload.get("state") == "starting":
            print("⏳ 模拟交易启动中，尚未就绪（未报告 running）："
                  f"{payload.get('error') or '等待子进程握手'}", file=sys.stderr)
        elif payload.get("timed_out"):
            print("⏳ 模拟交易启动等待超时，尚未就绪（未报告 running）："
                  f"{payload.get('error') or '请用 status/stop 确认清理'}",
                  file=sys.stderr)
        elif payload.get("strategy_mismatch"):
            print(f"⏸ 同账户已有不同策略/参数的运行实例（未新开进程）："
                  f"{payload.get('error') or '旧实例未生效新策略'}", file=sys.stderr)
        elif payload.get("already_running"):
            print(f"⏳ 同账户已有未就绪/停止中的运行实例（state={payload.get('state')}）："
                  f"{payload.get('error') or '未新开进程'}", file=sys.stderr)
        else:
            print(f"⏸ 模拟交易启动失败：{payload.get('error') or payload.get('state')}",
                  file=sys.stderr)
        sys.exit(0 if ok else 1)
    except (ValueError, OSError, sim_main.SimConfigError,
            sim_main.lifecycle.LifecycleError) as exc:
        message = sim_main.lifecycle.redact_text(str(exc))
        if as_json:
            print(json.dumps({"ok": False, "action": "start", "error": message},
                             ensure_ascii=False))
        else:
            print(f"⏸ 模拟交易未启动：{message}", file=sys.stderr)
        sys.exit(1)


def _handle_status(args, as_json: bool) -> None:
    from dragon_quant.sim_trade import main as sim_main

    try:
        account_id, configured = _account_for_query(args)
        payload = sim_main.lifecycle.status_account(
            account_id, configured=configured)
    except Exception as exc:  # noqa: BLE001
        message = sim_main.lifecycle.redact_text(str(exc))
        if as_json:
            print(json.dumps({"ok": False, "action": "status", "error": message},
                             ensure_ascii=False))
        else:
            print(f"❌ 无法查询模拟交易状态：{message}", file=sys.stderr)
        sys.exit(1)
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        _print_lifecycle_human(payload)
    sys.exit(0 if payload.get("ok", True) else 1)


def _handle_stop(args, as_json: bool) -> None:
    from dragon_quant.sim_trade import main as sim_main

    try:
        account_id, configured = _account_for_query(args)
        payload = sim_main.lifecycle.stop_account(
            account_id, configured=configured)
    except Exception as exc:  # noqa: BLE001
        message = sim_main.lifecycle.redact_text(str(exc))
        if as_json:
            print(json.dumps({"ok": False, "action": "stop", "error": message},
                             ensure_ascii=False))
        else:
            print(f"❌ 无法停止模拟交易：{message}", file=sys.stderr)
        sys.exit(1)
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        if payload.get("ok"):
            print(f"✅ {payload.get('message') or '模拟交易已停止'}")
            print("  已停止新决策/发单；已有委托与持仓保留，不撤单/不清仓")
        else:
            print(f"⏳ {payload.get('message') or '停止尚未确认'}", file=sys.stderr)
            if payload.get("error"):
                print(f"  {payload['error']}", file=sys.stderr)
        _print_lifecycle_human(payload)
    sys.exit(0 if payload.get("ok") else 1)


def _handle_check(args, as_json: bool) -> None:
    from dragon_quant.commands import _shared
    from dragon_quant.sim_trade import main as sim_main

    try:
        strategy_params = _shared.load_strategy_params(
            getattr(args, "config", None))
        payload = sim_main.run_check(
            workspace=getattr(args, "workspace", None),
            strategy=getattr(args, "strategy", None),
            strategy_params=strategy_params)
    except (ValueError, sim_main.SimConfigError, sim_main.BrokerError,
            sim_main.SimTradeBusy) as exc:
        message = sim_main.lifecycle.redact_text(str(exc))
        payload = {"ok": False, "mode": "check", "state": "failed",
                   "verified": False, "error": message}
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        if payload.get("ok"):
            ev = payload.get("simulation_evidence") or {}
            print(f"✅ 模拟账户只读验证通过：账户 {payload.get('account_id')} "
                  f"持仓 {payload.get('positions_count', 0)} "
                  f"委托 {payload.get('orders_count', 0)} "
                  f"仿真来源 {ev.get('source') or '—'}")
            if payload.get("local_strategy_id"):
                print(f"  本地策略 {payload.get('local_strategy_id')}"
                      f" 参数指纹 {payload.get('strategy_params_hash') or '—'}"
                      f" 掘金策略ID {payload.get('jimeng_strategy_id') or '—'}")
        else:
            print(f"⏸ 模拟账户验证未通过：{payload.get('error') or '未知错误'}",
                  file=sys.stderr)
            if payload.get("issues"):
                print("  问题: " + "、".join(payload["issues"]), file=sys.stderr)
    sys.exit(0 if payload.get("ok") else 1)


def _handle_run(args, services, as_json: bool) -> None:
    from dragon_quant.commands import _shared
    from dragon_quant.sim_trade.main import (
        BrokerError, SimConfigError, SimTradeBusy, run_sim_trade,
    )

    try:
        if getattr(args, "token", None) is not None:
            raise ValueError(
                "不接受 --token 参数（凭证不应进入 argv/历史）；请使用 config set --token-stdin")
        selection = _resolve_selection(getattr(args, "workspace", None),
                                       getattr(args, "strategy", None))
        strategy_params = _shared.load_strategy_params(getattr(args, "config", None))
        overrides = {
            "account_id": getattr(args, "account_id", None),
            "token": getattr(args, "token", None),
            "strategy_id": getattr(args, "strategy_id", None),
            "endpoint": getattr(args, "endpoint", None),
            "sidecar_cmd": getattr(args, "sidecar_cmd", None),
        }
        payload = run_sim_trade(
            once=bool(getattr(args, "once", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            poll_seconds=int(getattr(args, "poll_seconds", 60)),
            strategy_params=strategy_params,
            services=services,
            selection=selection,
            cli_overrides=overrides,
            as_json=as_json,
        )
        if isinstance(payload, dict) and payload.get("ok") is False:
            if not as_json:
                print("⏸ 模拟交易存在未解决/错误项，退出非零", file=sys.stderr)
            sys.exit(1)
    except (ValueError, SimConfigError, BrokerError, SimTradeBusy) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"⏸ 模拟交易未执行：{exc}", file=sys.stderr)
        sys.exit(1)


def _handle_recover(args, as_json: bool) -> None:
    from dragon_quant.sim_trade.main import (
        BrokerError, SimConfigError, run_recover,
    )

    if getattr(args, "broker_order_id", None) and getattr(args, "confirm_not_sent", False):
        print("⏸ --broker-order-id 与 --confirm-not-sent 不能同时使用", file=sys.stderr)
        sys.exit(2)
    if not getattr(args, "broker_order_id", None) and not getattr(
            args, "confirm_not_sent", False):
        print("⏸ 需要 --broker-order-id（精确关联）或 --confirm-not-sent（人工确认未发单）",
              file=sys.stderr)
        sys.exit(2)
    overrides = {
        "account_id": getattr(args, "account_id", None),
        "token": getattr(args, "token", None),
        "strategy_id": getattr(args, "strategy_id", None),
        "endpoint": getattr(args, "endpoint", None),
        "sidecar_cmd": getattr(args, "sidecar_cmd", None),
    }
    try:
        if getattr(args, "token", None) is not None:
            raise ValueError(
                "不接受 --token 参数（凭证不应进入 argv/历史）；请使用 config set --token-stdin")
        run_recover(
            order_id=int(args.order_id),
            broker_order_id=getattr(args, "broker_order_id", None),
            cl_ord_id=getattr(args, "cl_ord_id", None),
            confirm_not_sent=bool(getattr(args, "confirm_not_sent", False)),
            note=getattr(args, "note", ""),
            cli_overrides=overrides,
            as_json=as_json,
        )
    except (ValueError, SimConfigError, BrokerError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"⏸ 恢复失败：{exc}", file=sys.stderr)
        sys.exit(1)


def _handle_config(args, as_json: bool) -> None:
    from dragon_quant.sim_trade import main as sim_main

    action = getattr(args, "sim_trade_config_action", None)
    if action is None:
        print("用法: dragon-quant sim-trade config {set,show,clear} ...", file=sys.stderr)
        sys.exit(2)
    try:
        if action == "set":
            payload = _config_set(args, sim_main)
        elif action == "show":
            payload = sim_main.show_config()
        elif action == "clear":
            payload = sim_main.clear_config()
        else:  # pragma: no cover - argparse 保证
            print("未知 sim-trade config 子命令", file=sys.stderr)
            sys.exit(2)
    except (ValueError, sim_main.SimConfigError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"❌ 模拟账户配置失败：{exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        from dragon_quant.commands._shared import is_lock_busy, lock_busy_payload

        if not is_lock_busy(exc):
            raise
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc),
                              **lock_busy_payload(exc)}, ensure_ascii=False))
        else:
            print(f"❌ 模拟账户配置失败：{exc}", file=sys.stderr)
        sys.exit(1)

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if action == "set":
        print(f"✅ 模拟账户配置已保存：{payload['path']}")
        _print_config_lines(payload)
    elif action == "show":
        print(f"模拟账户配置：{payload['path']}" +
              ("" if payload.get("exists") else "（不存在，使用默认/环境变量）"))
        _print_config_lines(payload)
    else:
        removed = "已删除" if payload.get("removed") else "文件不存在（无需删除）"
        print(f"✅ {removed}：{payload['path']}")


def _config_set(args, sim_main) -> dict:
    # sim_main 是 sim_trade 公共门面（config 动作不构造 provider）
    updates: dict[str, str | None] = {
        "account_id": getattr(args, "account_id", None),
        "strategy_id": getattr(args, "strategy_id", None),
        "endpoint": getattr(args, "endpoint", None),
        "sidecar_cmd": getattr(args, "sidecar_cmd", None),
    }
    token = getattr(args, "token", None)
    token_stdin = bool(getattr(args, "token_stdin", False))
    if token is not None:
        raise ValueError(
            "不接受 --token 参数（凭证不应进入 argv/历史）；请使用 --token-stdin 或交互终端无回显输入")
    if token_stdin:
        try:
            if sys.stdin.isatty():
                token = getpass.getpass("token: ").strip()
            else:
                token = sys.stdin.readline().strip()
        except EOFError as exc:
            raise ValueError("--token-stdin 未从 stdin 读到 token") from exc
        if not token:
            raise ValueError("--token-stdin 未从 stdin 读到 token")
    elif token is None and sys.stdin.isatty():
        entered = getpass.getpass("token（留空保持不变）: ").strip()
        if entered:
            token = entered
    if token is not None:
        updates["token"] = token
    effective = {k: v for k, v in updates.items() if v is not None}
    if not effective:
        raise ValueError("没有提供任何配置字段（可用: --account-id/--token-stdin/"
                         "--strategy-id/--endpoint/--sidecar-cmd）")
    existing = sim_main.load_config(env={})
    if not updates.get("token") and not existing.token:
        raise ValueError("缺少 token：请用 --token-stdin（或交互终端无回显输入）")
    path, _saved = sim_main.save_config(updates)
    return sim_main.show_config(env={}, path=path)


def _print_config_lines(payload: dict) -> None:
    sources = payload.get("sources") or {}

    def src(key: str) -> str:
        label = sources.get(key) or ""
        return f"（来源 {label}）" if label else ""

    token = ("已设置 " + payload.get("token_mask", "")) if payload.get("token_set") else "未设置"
    print(f"  account_id: {payload.get('account_id') or '—'}{src('account_id')}")
    print(f"  strategy_id: {payload.get('strategy_id') or '—'}{src('strategy_id')}")
    print(f"  endpoint: {payload.get('endpoint') or '—'}{src('endpoint')}")
    print(f"  sidecar_cmd: {payload.get('sidecar_cmd') or '（默认）'}{src('sidecar_cmd')}")
    print(f"  token: {token}{src('token')}")


def _resolve_selection(workspace, strategy_name):
    from dragon_quant.sim_trade import main as sim_main

    return sim_main.resolve_sim_selection(workspace, strategy_name)
