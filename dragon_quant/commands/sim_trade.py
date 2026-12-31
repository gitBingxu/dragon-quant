"""sim-trade 命令：模拟交易生命周期/配置/运行/只读验证。"""

from __future__ import annotations

import getpass
import json
import sys
from datetime import datetime, timedelta, timezone


def handle(args, services):
    action = getattr(args, "sim_trade_action", None)
    as_json = bool(getattr(args, "json", False))
    if action is None:
        print("用法: dragon-quant sim-trade {start,status,stop,check,run,config,recover,logs} ...",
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
    if action == "logs":
        _handle_logs(args, as_json)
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
    health = payload.get("health") if isinstance(payload.get("health"), dict) else {}
    if health:
        def _known(value, default="未知"):
            return default if value in (None, "", "unknown") else str(value)

        def _count(value, default="未知"):
            return default if value is None else str(value)

        status = str(health.get("status") or "unknown")
        available = "可用" if health.get("available") else "不可用"
        summary = health.get("summary") if isinstance(
            health.get("summary"), dict) else {}
        acc_s = summary.get("account") if isinstance(
            summary.get("account"), dict) else {}
        mkt_s = summary.get("market") if isinstance(
            summary.get("market"), dict) else {}
        rec_s = summary.get("reconciliation") if isinstance(
            summary.get("reconciliation"), dict) else {}
        health_labels = {
            "healthy": "正常", "waiting": "等待中",
            "waiting_market": "休市/盘前等待", "first_cycle": "首轮未完成",
            "stalled": "疑似卡死", "clock_anomaly": "时钟异常",
            "process_dead": "进程已退出/陈旧", "degraded": "单轮失败",
            "unhealthy": "异常（连续失败/对账未解决）", "ended": "已结束",
            "unknown": "未知", "legacy_unknown": "旧记录未知",
        }
        acc_labels = {
            "ready": "已就绪", "running": "运行中", "starting": "启动中",
            "stopping": "停止中", "stopped": "已停止", "completed": "已完成",
            "failed": "失败", "blocked": "已阻断", "stale": "陈旧",
            "unmanaged": "未登记占用", "unverified": "未知",
            "unconfigured": "未配置", "unknown": "未知",
        }
        mkt_labels = {
            "ready": "就绪", "partial": "部分失败", "stale": "过期",
            "unavailable": "不可用", "empty_no_quotes": "空池无报价",
            "not_evaluated": "未评估", "unknown": "未知",
        }
        rec_labels = {
            "ok": "通过", "unresolved": "存在未解决项",
            "blocked": "已阻断", "unknown": "未知",
        }
        acc_status = _known(acc_s.get("status"), "未知") if acc_s.get("known") else "未知"
        mkt_status = _known(mkt_s.get("status"), "未知") if mkt_s.get("known") else "未知"
        rec_status = _known(rec_s.get("status"), "未知") if rec_s.get("known") else "未知"
        print(
            "  结论: 健康={}；账户={}；行情={}；对账={}".format(
                health_labels.get(status, status),
                acc_labels.get(acc_status, acc_status),
                mkt_labels.get(mkt_status, mkt_status),
                rec_labels.get(rec_status, rec_status)))
        duration = health.get("duration_ms")
        activity = health.get("activity") if isinstance(
            health.get("activity"), dict) else {}
        print(
            "  运行: 时长={} 最近周期={} 委托={} 成交={} 成交量={} 在途={}".format(
                f"{duration}ms" if duration is not None else "未知",
                (f"{health.get('last_cycle_duration_ms')}ms"
                 if health.get("last_cycle_duration_ms") is not None else "未知"),
                _count(activity.get("orders_submitted")),
                _count(activity.get("fills_applied")),
                _count(activity.get("filled_qty")),
                _count(activity.get("inflight"))))
        print(f"  健康: {status}（{available}）")
        progress = health.get("progress") if isinstance(
            health.get("progress"), dict) else {}
        if progress:
            print(
                "  进展: 阶段={} 周期={} 最近循环={} 最近成功={} 调度延迟={}ms".format(
                    progress.get("stage") or "未知",
                    progress.get("cycle") if progress.get("cycle") is not None else "未知",
                    progress.get("last_loop_at") or "未知",
                    progress.get("last_success_at") or "未知",
                    progress.get("schedule_delay_ms")
                    if progress.get("schedule_delay_ms") is not None else "未知"))
            if progress.get("waiting_until"):
                print(f"  等待至: {progress.get('waiting_until')}"
                      f"（{progress.get('waiting_reason') or '未知'}）")
        err = health.get("error") if isinstance(health.get("error"), dict) else {}
        if err:
            print("  错误: 累计={} 连续={} 恢复次数={} 最近恢复={}".format(
                err.get("total", 0), err.get("consecutive_failures", 0),
                err.get("recovery_count", 0),
                err.get("last_recovered_at") or "未知"))
            last_err = err.get("last")
            if isinstance(last_err, dict) and last_err:
                print(f"  最近错误: {last_err.get('code') or '未知'}"
                      f"@{last_err.get('phase') or '未知'}"
                      f" {last_err.get('at') or '未知'}"
                      f" {last_err.get('message') or ''}".rstrip())
        blocking = [str(x) for x in (health.get("blocking_reasons") or []) if x]
        if blocking:
            print("  阻断原因: " + ", ".join(blocking[:10]))
        clock = health.get("clock") if isinstance(health.get("clock"), dict) else {}
        if clock:
            print(f"  时钟: {clock.get('status') or 'unknown'}"
                  f" skew_ms={clock.get('skew_ms', 0)}")
        log_info = health.get("log") if isinstance(health.get("log"), dict) else {}
        if log_info:
            print(
                "  事件日志: {} 路径={} 大小={} 损坏行={} 截断={} 丢弃≈{} 写失败≈{} "
                "序列化失败={} 丢字段={} 初始化失败={}".format(
                    log_info.get("status") or "missing",
                    log_info.get("event_log_path") or "—",
                    log_info.get("size_bytes", 0),
                    log_info.get("corrupted_lines", 0),
                    bool(log_info.get("truncated")),
                    log_info.get("estimated_dropped", 0),
                    log_info.get("estimated_write_failed", 0),
                    log_info.get("serialize_failed", 0),
                    log_info.get("dropped_fields", 0),
                    bool(log_info.get("initialization_failed"))))
        if health.get("permissions_stale"):
            print("  ⚠️ 健康/进度状态陈旧：业务权限字段保持既有含义，仅健康状况为诊断")
        print("  说明: 健康状态仅为诊断，不代表允许交易")
    tail = payload.get("log_tail") or []
    if tail:
        print("  最近日志:")
        for line in tail:
            print(f"    {line}")


def _stdout_is_tty() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except Exception:  # noqa: BLE001
        return False


def _setup_error_payload(action: str, preflight: dict) -> dict:
    payload = {
        "ok": False,
        "action": action,
        "state": "failed",
        "error_code": str(preflight.get("error_code")
                          or "sidecar_setup_error"),
        "error": str(preflight.get("error") or "sidecar 准备失败"),
        "doc_url": str(preflight.get("doc_url") or ""),
        "setup_required": bool(preflight.get("setup_required")),
        "platform": str(preflight.get("platform") or ""),
        "install_dir": str(preflight.get("install_dir") or ""),
    }
    if preflight.get("probe") is not None:
        payload["probe"] = preflight.get("probe")
    if preflight.get("authorization"):
        payload["authorization"] = str(preflight.get("authorization"))
    return payload


def _run_human_monitor(*, account_id, run_id, date, status_provider,
                       min_level="info", events=None, order_id=None,
                       tail=20, filtered=False, startup_payload=None):
    from dragon_quant.sim_trade import main as sim_main

    monitor = sim_main.monitor
    return monitor.run_follow_monitor(
        account_id=account_id, run_id=run_id, date=date,
        min_level=min_level, events=events, order_id=order_id, tail=tail,
        out=lambda line: print(line, flush=True),
        status_provider=status_provider, filtered=filtered,
        startup_payload=startup_payload)


def _handle_start(args, as_json: bool) -> None:
    from dragon_quant.commands import _shared
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.sim_trade import main as sim_main

    monitor = sim_main.monitor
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
        continuous = bool(getattr(args, "continuous", False))
        now = runtime_clock.now(sim_main.SHANGHAI)
        if not continuous and now.strftime("%H:%M:%S") >= "15:00:00":
            raise ValueError(
                "当前已收盘（15:00 后不允许启动新模拟交易），请在下一交易日再试")
        from dragon_quant.sim_trade import sidecar_setup

        shadow_requested = bool(getattr(args, "astra_shadow", False))
        shadow_precheck_failed = False
        if shadow_requested:
            try:
                shadow_info = sim_main.shadow_preflight_info(
                    selection_dict if selection_dict is not None else selection,
                    strategy_params)
                shadow_precheck_failed = not bool(shadow_info.get("ok"))
            except Exception:  # noqa: BLE001
                shadow_precheck_failed = True
        if shadow_precheck_failed:
            # 已知影子策略不匹配：不触发 sidecar 安装，交给 start_run 返回既有
            # 结构化拒绝载荷（保持原有错误码/无副作用语义）。
            preflight = {
                "ok": True, "performed": False,
                "skipped": "shadow_precheck_failed",
            }
        else:
            preflight = sidecar_setup.preflight_sidecar_setup(
                cfg, action="start",
                assume_yes=bool(getattr(args, "yes", False)), as_json=as_json)
            if not preflight.get("ok"):
                payload = _setup_error_payload("start", preflight)
                if as_json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2,
                                     default=str))
                else:
                    print(f"⏸ 模拟交易未启动：{payload['error']}",
                          file=sys.stderr)
                sys.exit(1)
            if preflight.get("performed"):
                # 安装/探测完成后重新检查配置、策略与时间，再进入 start_run 的既有
                # 生命周期锁/租约/账户身份/仿真/原始快照门禁（不绕过停止门禁）。
                cfg = sim_main.load_config()
                sim_main.validate_for_run(cfg)
                strategy_params = _shared.load_strategy_params(
                    getattr(args, "config", None))
                selection = _resolve_selection(workspace, strategy)
                selection_dict = None
                if selection is not None:
                    selection_dict = json.loads(json.dumps(
                        selection.to_dict(), ensure_ascii=False, default=str))
                now = runtime_clock.now(sim_main.SHANGHAI)
                if not continuous and now.strftime("%H:%M:%S") >= "15:00:00":
                    raise ValueError(
                        "当前已收盘（15:00 后不允许启动新模拟交易），请在下一交易日再试")
        track = (_stdout_is_tty() and not as_json
                 and not bool(getattr(args, "detach", False)))
        if track:
            print(f"⏳ 正在启动模拟交易并等待就绪握手（账户 {cfg.account_id}；"
                  "等待受管子进程取得锁/租约与账户校验）...", flush=True)
        payload = sim_main.lifecycle.start_run(
            cfg, poll_seconds=poll_seconds, workspace=workspace,
            strategy=strategy, strategy_params=strategy_params,
            selection=selection_dict, clock_obj=None,
            astra_shadow=bool(getattr(args, "astra_shadow", False)),
            continuous=continuous)
        ok = bool(payload.get("ok"))
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        elif (ok and payload.get("state") == "running"
              and payload.get("ready") is True):
            account_id = payload.get("account_id") or cfg.account_id
            run_id = payload.get("run_id")
            trade_date = payload.get("trade_date")
            if track and account_id and run_id and trade_date:
                try:
                    result = _run_human_monitor(
                        account_id=str(account_id), run_id=str(run_id),
                        date=str(trade_date),
                        status_provider=lambda: sim_main.lifecycle.status_account(
                            str(account_id), configured=True),
                        tail=20, filtered=False,
                        startup_payload=payload)
                except KeyboardInterrupt:
                    print(f"已退出实时监控（Ctrl+C 仅退出观察）；后台受管交易继续运行。"
                          f"重新连接：{monitor.reconnect_command(account_id, run_id, trade_date)}",
                          flush=True)
                    sys.exit(130)
                except (sim_main.observability.ObservabilityPathError):
                    message = "事件日志读取失败（路径/安全校验拒绝）；已停止监控，后台交易不受影响"
                    print(f"❌ {message}", file=sys.stderr, flush=True)
                    sys.exit(2)
                except (sim_main.observability.ObservabilityError) as exc:
                    message = sim_main.lifecycle.redact_text(str(exc))
                    print(f"❌ 事件日志读取失败：{message}；已停止监控，后台交易不受影响",
                          file=sys.stderr, flush=True)
                    sys.exit(2)
                except OSError as exc:
                    print(f"❌ 事件日志读取失败：{type(exc).__name__}；"
                          "已停止监控，后台交易不受影响",
                          file=sys.stderr, flush=True)
                    sys.exit(1)
                sys.exit(int(result.get("exit_code") or 0))
            note = "（已存在就绪运行，未新开进程）" if payload.get("already_running") else ""
            print(f"✅ 模拟交易已就绪运行{note}：账户 {payload.get('account_id')} "
                  f"run_id={payload.get('run_id')} pid={payload.get('pid')}")
            shadow = payload.get("astra_shadow") if isinstance(
                payload.get("astra_shadow"), dict) else None
            if shadow and shadow.get("enabled"):
                from dragon_quant.sim_trade.main import _shadow_human_note
                print(_shadow_human_note(shadow).strip())
            if payload.get("log_path"):
                print(f"  日志: {payload.get('log_path')}")
            if account_id and run_id:
                print(f"  继续跟踪日志：{monitor.reconnect_command(account_id, run_id, trade_date)}")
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
            strategy_params=strategy_params,
            astra_shadow=bool(getattr(args, "astra_shadow", False)))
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
            shadow = payload.get("astra_shadow")
            if isinstance(shadow, dict) and shadow.get("requested"):
                print("  Astra 影子观察预检：" + (
                    "eligible" if shadow.get("eligible") else
                    f"不匹配（{shadow.get('code') or shadow.get('reason')}）"))
        else:
            print(f"⏸ 模拟账户验证未通过：{payload.get('error') or '未知错误'}",
                  file=sys.stderr)
            if payload.get("issues"):
                print("  问题: " + "、".join(payload["issues"]), file=sys.stderr)
    sys.exit(0 if payload.get("ok") else 1)


def _handle_run(args, services, as_json: bool) -> None:
    from dragon_quant.commands import _shared
    from dragon_quant.sim_trade import main as sim_main
    from dragon_quant.sim_trade.main import (
        BrokerError, SimConfigError, SimTradeBusy, run_sim_trade,
    )

    continuous = bool(getattr(args, "continuous", False))
    if continuous and (bool(getattr(args, "once", False))
                       or bool(getattr(args, "dry_run", False))):
        message = "--continuous 不能与 --once/--dry-run 同时使用"
        if as_json:
            print(json.dumps({"ok": False, "error": message},
                             ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        sys.exit(2)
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
        poll_seconds = int(getattr(args, "poll_seconds", 60))
        if not bool(getattr(args, "dry_run", False)):
            from dragon_quant.infra import clock as runtime_clock
            from dragon_quant.sim_trade import sidecar_setup

            if poll_seconds < 5:
                raise ValueError("--poll-seconds 不能小于 5")
            cfg_pre = sim_main.load_config(overrides=overrides)
            sim_main.validate_for_run(cfg_pre)
            sim_main.validate_run_preflight(
                once=bool(getattr(args, "once", False)),
                poll_seconds=poll_seconds,
                astra_shadow=bool(getattr(args, "astra_shadow", False)),
                selection=selection, strategy_params=strategy_params,
                now=runtime_clock.now(sim_main.SHANGHAI),
                continuous=continuous)
            preflight = sidecar_setup.preflight_sidecar_setup(
                cfg_pre, action="run",
                assume_yes=bool(getattr(args, "yes", False)),
                as_json=as_json)
            if not preflight.get("ok"):
                payload = _setup_error_payload("run", preflight)
                if as_json:
                    print(json.dumps({"mode": "run", **payload},
                                     ensure_ascii=False, default=str))
                else:
                    print(f"⏸ 模拟交易未执行：{payload['error']}",
                          file=sys.stderr)
                sys.exit(1)
            if preflight.get("performed"):
                # 安装/探测后重新解析当前策略选择与参数；run_sim_trade 内部
                # 会重新加载配置并重新检查时间/账户锁/生命周期门禁。
                selection = _resolve_selection(
                    getattr(args, "workspace", None),
                    getattr(args, "strategy", None))
                strategy_params = _shared.load_strategy_params(
                    getattr(args, "config", None))
        payload = run_sim_trade(
            once=bool(getattr(args, "once", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            poll_seconds=poll_seconds,
            strategy_params=strategy_params,
            services=services,
            selection=selection,
            cli_overrides=overrides,
            as_json=as_json,
            astra_shadow=bool(getattr(args, "astra_shadow", False)),
            continuous=continuous,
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


def _format_event_line(event: dict) -> str:
    ts_ms = event.get("ts_ms")
    try:
        ts = datetime.fromtimestamp(int(ts_ms) / 1000,
                                   timezone(timedelta(hours=8))).strftime(
            "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        ts = str(ts_ms)
    parts = [ts, str(event.get("level") or "info"),
             str(event.get("event") or "")]
    if event.get("tick_seq") is not None:
        parts.append(f"tick={event.get('tick_seq')}")
    if event.get("local_order_id") is not None:
        parts.append(f"order={event.get('local_order_id')}")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    summary = []
    for key in ("code", "side", "status", "qty", "price", "filled_qty",
                "reason_code", "block_reason", "local_skip_reason",
                "error_code", "duration_ms", "attempts"):
        value = data.get(key)
        if value not in (None, ""):
            summary.append(f"{key}={value}")
    if summary:
        parts.append(" ".join(summary[:6]))
    return " ".join(parts)


def _logs_fail(message: str, as_json: bool, code: int) -> None:
    from dragon_quant.sim_trade import main as sim_main
    safe = sim_main.lifecycle.redact_text(message)
    if as_json:
        print(json.dumps({"ok": False, "action": "logs", "error": safe},
                         ensure_ascii=False))
    else:
        print(f"❌ 无法查询模拟交易日志：{safe}", file=sys.stderr)
    sys.exit(code)


def _legacy_log_hint(account_id: str, result: dict, compact_date,
                     run_id) -> None:
    """旧 run 无事件文件时只给出旧 .log 路径提示（不解析旧文本）。"""
    from dragon_quant.sim_trade import main as sim_main
    try:
        payload = sim_main.lifecycle.status_account(account_id, configured=True)
    except Exception:  # noqa: BLE001
        return
    record_run = str(payload.get("run_id") or "")
    if not record_run:
        return
    if run_id and record_run != run_id:
        return
    record_day = str(payload.get("trade_date") or "")
    if compact_date and record_day:
        parsed = record_day.replace("-", "")
        if parsed and parsed != compact_date:
            return
    legacy_path = payload.get("log_path")
    try:
        expected_path = sim_main.lifecycle.log_path(account_id, record_run)
    except Exception:  # noqa: BLE001
        expected_path = None
    if (legacy_path and expected_path is not None
            and str(legacy_path) == str(expected_path)
            and "\n" not in str(legacy_path)
            and "\r" not in str(legacy_path)):
        result.setdefault("meta", {})["legacy_log_path"] = legacy_path
        if not result.get("run_id"):
            result["run_id"] = record_run
        if not result.get("trade_date") and record_day:
            result["trade_date"] = record_day


def _handle_logs(args, as_json: bool) -> None:
    from dragon_quant.sim_trade import main as sim_main
    lifecycle = sim_main.lifecycle
    observability = sim_main.observability
    try:
        account_id, configured = _account_for_query(args)
    except Exception as exc:  # noqa: BLE001
        _logs_fail(str(exc), as_json, 1)
        return
    try:
        compact_date = (observability.normalize_date(args.date)
                        if getattr(args, "date", None) else None)
        run_id = (observability.validate_run_id(args.run_id)
                  if getattr(args, "run_id", None) else None)
        raw_level = getattr(args, "level", None)
        raw_level_present = (
            raw_level is not None and str(raw_level) != "info"
        ) or any(
            a == "--level" or str(a).startswith("--level=")
            for a in sys.argv[1:]
        )
        level = str(raw_level or "info").lower()
        if level not in observability.LEVELS:
            raise ValueError("level 必须为 debug/info/warn/error")
        events = list(getattr(args, "event", None) or [])
        order_id = getattr(args, "order_id", None)
        if order_id is not None:
            order_id = int(order_id)
            if order_id <= 0:
                raise ValueError("--order-id 必须为正整数")
        tail = int(getattr(args, "tail", 100))
        if tail < 1 or tail > 1000:
            raise ValueError("--tail 范围 1-1000")
        follow = bool(getattr(args, "follow", False))
        shadow_mode = bool(getattr(args, "shadow", False))
        shadow_account = str(getattr(args, "shadow_account", "all") or "all")
        shadow_scope = getattr(args, "shadow_scope", None)
        if shadow_mode:
            conflicts = []
            if follow:
                conflicts.append("--follow")
            if raw_level_present:
                conflicts.append("--level")
            if events:
                conflicts.append("--event")
            if order_id is not None:
                conflicts.append("--order-id")
            if run_id is not None:
                conflicts.append("--run-id")
            if conflicts:
                raise ValueError(
                    "--shadow 与 " + "/".join(conflicts) + " 互斥")
        elif shadow_account != "all" or shadow_scope is not None:
            raise ValueError("--shadow-account/--shadow-scope 仅与 --shadow 同时使用")
    except (ValueError, observability.ObservabilityError) as exc:
        _logs_fail(str(exc), as_json, 2)
        return
    if shadow_mode:
        from dragon_quant.sim_trade import main as sim_main
        try:
            shadow_result = sim_main.query_shadow(
                account_id or "", trade_date=(args.date if getattr(args, "date", None)
                                              else None),
                shadow_account=shadow_account, scope_id=shadow_scope,
                tail=tail)
        except ValueError as exc:
            _logs_fail(str(exc), as_json, 2)
            return
        if as_json:
            print(json.dumps(shadow_result, ensure_ascii=False, indent=2,
                             default=str))
        else:
            print(sim_main.format_shadow_human(shadow_result))
        sys.exit(0 if shadow_result.get("ok", True) else 1)
    if not account_id:
        empty = {
            "ok": True, "account_id": None,
            "account_key": None, "run_id": run_id,
            "trade_date": (observability.display_date(compact_date)
                           if compact_date else None),
            "events": [],
            "meta": {"data_available": False, "matched": 0,
                     "returned": 0, "has_more": False,
                     "corrupted_lines": 0, "rotated_files": 0,
                     "truncated": False, "scan_limit_hit": False},
            "message": "未配置模拟账户",
        }
        if follow:
            summary = {
                "type": "summary", "ok": True, "account_id": None,
                "account_key": None, "run_id": run_id,
                "trade_date": (observability.display_date(compact_date)
                               if compact_date else None),
                "meta": {"data_available": False, "matched": 0,
                         "returned": 0, "has_more": False,
                         "corrupted_lines": 0, "rotated_files": 0,
                         "truncated": False, "scan_limit_hit": False,
                         "stream_resets": 0},
            }
            if as_json:
                print(json.dumps(summary, ensure_ascii=False,
                                 default=str), flush=True)
            else:
                print("无事件日志数据", flush=True)
        elif as_json:
            print(json.dumps(empty, ensure_ascii=False, indent=2, default=str))
        else:
            print("无事件日志数据")
        sys.exit(0)
    if not follow:
        try:
            result = observability.query_events(
                account_id=account_id, run_id=run_id, date=compact_date,
                min_level=level, event=events or None, order_id=order_id,
                tail=tail, follow=False)
        except observability.ObservabilityPathError as exc:
            _logs_fail(str(exc), as_json, 2)
            return
        except observability.ObservabilityError as exc:
            _logs_fail(str(exc), as_json, 2)
            return
        except OSError as exc:
            _logs_fail(f"日志读取失败：{type(exc).__name__}", as_json, 1)
            return
        result = {"ok": True, "account_id": account_id, **result}
        if not result.get("meta", {}).get("data_available"):
            _legacy_log_hint(account_id, result, compact_date, run_id)
        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            events_out = result.get("events") or []
            if not events_out:
                print("无事件日志数据")
            else:
                for item in events_out:
                    print(_format_event_line(item))
            meta = result.get("meta") or {}
            if meta.get("corrupted_lines"):
                print(f"⚠️ 已跳过损坏行 {meta.get('corrupted_lines')} 行")
            if meta.get("truncated") or meta.get("scan_limit_hit"):
                print("⚠️ 日志扫描被截断（超出上限）")
            if meta.get("has_more"):
                print("⚠️ 仍有更早匹配事件 "
                      f"{max(0, int(meta.get('matched', 0)) - int(meta.get('returned', 0)))} 条")
            if meta.get("legacy_log_path"):
                print(f"提示: 旧版纯文本日志（未解析）: {meta.get('legacy_log_path')}")
        sys.exit(0)

    def _terminal_check(selected_run) -> bool:
        try:
            status = lifecycle.status_account(account_id, configured=configured)
        except Exception:  # noqa: BLE001
            return True
        state = str(status.get("state") or "")
        record_run = str(status.get("run_id") or "")
        if not record_run:
            return True
        if selected_run and record_run != str(selected_run):
            return True
        return state in ("stopped", "completed", "failed", "stale",
                         "unmanaged", "unverified")

    try:
        if as_json:
            def _emit_follow(item: dict) -> None:
                print(json.dumps(item, ensure_ascii=False, default=str),
                      flush=True)

            observability.follow_events(
                account_id=account_id, run_id=run_id, date=compact_date,
                min_level=level, event=events, order_id=order_id, tail=tail,
                out=_emit_follow,
                run_info=lambda: lifecycle.status_account(
                    account_id, configured=configured),
                terminal_check=_terminal_check)
            sys.exit(0)
        filtered = bool(events) or order_id is not None or level != "info"
        result = _run_human_monitor(
            account_id=account_id, run_id=run_id,
            date=(observability.display_date(compact_date)
                  if compact_date else None),
            status_provider=lambda: lifecycle.status_account(
                account_id, configured=configured),
            min_level=level, events=events, order_id=order_id, tail=tail,
            filtered=filtered)
        sys.exit(int(result.get("exit_code") or 0))
    except KeyboardInterrupt:
        # JSON --follow 既有契约：仅以 130 退出，不向 NDJSON stdout 写非 JSON 文本。
        if not as_json:
            print("已退出日志跟踪（Ctrl+C）；后台交易不受影响", flush=True)
        sys.exit(130)
    except observability.ObservabilityPathError as exc:
        _logs_fail(str(exc) if as_json else f"事件日志读取失败：{exc}",
                   as_json, 2)
    except observability.ObservabilityError as exc:
        _logs_fail(str(exc) if as_json else f"事件日志读取失败：{exc}",
                   as_json, 2)
    except OSError as exc:
        _logs_fail(f"日志读取失败：{type(exc).__name__}" if as_json
                   else f"事件日志读取失败：{type(exc).__name__}",
                   as_json, 1)
    sys.exit(0)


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
    confirm = bool(getattr(args, "confirm_simulation_account", False))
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
    if not effective and not confirm:
        raise ValueError("没有提供任何配置字段（可用: --account-id/--token-stdin/"
                         "--strategy-id/--endpoint/--sidecar-cmd/"
                         "--confirm-simulation-account）")
    existing = sim_main.load_config(env={})
    if not updates.get("token") and not existing.token:
        raise ValueError("缺少 token：请用 --token-stdin（或交互终端无回显输入）")
    path, _saved = sim_main.save_config(
        updates, confirm_simulation_account=confirm)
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
    confirmed = bool(payload.get("simulation_account_confirmed"))
    print("  仿真账户确认: " + ("已确认（confirmed_config）" if confirmed else "未确认"))


def _resolve_selection(workspace, strategy_name):
    from dragon_quant.sim_trade import main as sim_main

    return sim_main.resolve_sim_selection(workspace, strategy_name)
