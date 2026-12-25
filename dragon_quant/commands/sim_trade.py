"""sim-trade 命令：模拟账户自动交易（run）+ 配置管理（config set/show/clear）。"""

from __future__ import annotations

import getpass
import json
import sys


def handle(args, services):
    action = getattr(args, "sim_trade_action", None)
    as_json = bool(getattr(args, "json", False))
    if action is None:
        print("用法: dragon-quant sim-trade {run,config} ...", file=sys.stderr)
        sys.exit(2)
    if action == "config":
        _handle_config(args, as_json)
        return
    if action == "run":
        _handle_run(args, services, as_json)
        return
    if action == "recover":
        _handle_recover(args, as_json)
        return
    print("未知 sim-trade 子命令", file=sys.stderr)  # pragma: no cover - argparse 保证
    sys.exit(2)


def _handle_run(args, services, as_json: bool) -> None:
    from dragon_quant.commands import _shared
    from dragon_quant.sim_trade.main import (
        BrokerError, SimConfigError, SimTradeBusy, run_sim_trade,
    )

    try:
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
    if token is not None and token_stdin:
        raise ValueError("--token 与 --token-stdin 不能同时使用")
    if token_stdin:
        line = sys.stdin.readline()
        token = line.strip()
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
        raise ValueError("没有提供任何配置字段（可用: --account-id/--token/--token-stdin/"
                         "--strategy-id/--endpoint/--sidecar-cmd）")
    existing = sim_main.load_config(env={})
    if not updates.get("token") and not existing.token:
        raise ValueError("缺少 token：请用 --token 或 --token-stdin（或交互终端输入）")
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
    from dragon_quant.workspace.config import resolve_workspace_path

    looks_like_id = bool(strategy_name and ":" in strategy_name)
    if not (workspace or looks_like_id or resolve_workspace_path(None) is not None):
        return None
    from dragon_quant.workspace.main import resolve_selection

    return resolve_selection(explicit_workspace=workspace,
                             explicit_strategy_id=strategy_name)
