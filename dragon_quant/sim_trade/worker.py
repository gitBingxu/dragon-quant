"""受管 sim-trade 子进程入口（由 ``lifecycle.start_run`` 启动）。

安全约定：
* 只接受生命周期记录中 run_id + nonce 哈希匹配的内部握手环境；
* 凭证只经既有配置/环境读取，不进入 argv、状态文件或日志；
* 启动失败/异常写安全终态（按值脱敏），不伪装就绪；
* 交易循环仍完全复用 ``run_sim_trade``，不复制规则。
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable, Mapping, Optional

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.sim_trade import lifecycle, observability


class _RedactingStream:
    """包装文本流，按已知凭证值脱敏（保留其余输出）。"""

    def __init__(self, inner, secret_getter):
        self._inner = inner
        self._secret_getter = secret_getter

    def write(self, data):
        text = str(data)
        secrets_values = self._secret_getter() if callable(
            self._secret_getter) else self._secret_getter
        return self._inner.write(lifecycle.redact_text(text, secrets_values))

    def flush(self):
        return self._inner.flush()

    def isatty(self):
        try:
            return bool(self._inner.isatty())
        except Exception:  # noqa: BLE001
            return False

    def fileno(self):
        return self._inner.fileno()

    @property
    def encoding(self):
        return getattr(self._inner, "encoding", "utf-8")

    @property
    def errors(self):
        return getattr(self._inner, "errors", "replace")

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _selection_dict(selection) -> Optional[dict]:
    if selection is None:
        return None
    data = selection.to_dict()
    return json.loads(json.dumps(data, ensure_ascii=False, default=str))


def _resolve_selection(workspace, strategy_name):
    from dragon_quant.sim_trade.strategy_identity import resolve_sim_selection

    return resolve_sim_selection(workspace, strategy_name)


def _build_services():
    from dragon_quant.app import build_services
    from dragon_quant.infra.provider.bundle import build_provider_bundle
    return build_services(providers=build_provider_bundle())


def execute(*, env: Mapping[str, str] | None = None,
            services=None, data=None, broker_factory=None, clock_obj=None,
            prep_fn=None, max_iterations: int | None = None,
            out: Callable[[str], None] | None = None,
            wrap_stdio: bool = False) -> int:
    """受管 worker 主体；可注入依赖用于隔离测试。返回退出码。"""
    env_map = dict(os.environ if env is None else env)
    run_id = str(env_map.get("DQ_SIM_TRADE_RUN_ID") or "").strip()
    nonce = str(env_map.get("DQ_SIM_TRADE_NONCE") or "").strip()
    account_id = str(env_map.get("DQ_SIM_TRADE_ACCOUNT_ID") or "").strip()
    emit = out or (lambda line: print(line, flush=True))
    secrets_values: list[str] = []
    wrappers = None
    if wrap_stdio:
        wrappers = (sys.stdout, sys.stderr)
        sys.stdout = _RedactingStream(wrappers[0], lambda: secrets_values)
        sys.stderr = _RedactingStream(wrappers[1], lambda: secrets_values)

    def safe_emit(line: str) -> None:
        emit(lifecycle.redact_text(line, secrets_values))

    def safe_error(message: str) -> None:
        text = lifecycle.redact_text(message, secrets_values)
        if out is not None:
            emit(text)
        else:
            print(text, file=sys.stderr, flush=True)

    session = None
    observer = None

    def emit_start_failed(code: str, message: str) -> None:
        if observer is None:
            return
        observer.emit(
            "run.start_failed", kind="control", level="error",
            data={"stage": "startup", "error_code": code,
                  "message": str(code or "start_failed"),
                  "owner_kind": "managed", "persisted": True,
                  "status_source": "local_db"})

    def finish_failed(code: str, message: str, phase: str = "startup") -> bool:
        try:
            session.note_failure(code, str(code or "failed"), phase=phase)
        except Exception:  # noqa: BLE001
            pass
        return session.finish("failed", message)

    def record_state() -> str:
        try:
            rec, corrupt = lifecycle._read_json(
                lifecycle.record_path(account_id))
            if corrupt or not isinstance(rec, dict):
                return ""
            if str(rec.get("run_id") or "") != str(run_id):
                return ""
            return str(rec.get("state") or "")
        except Exception:  # noqa: BLE001
            return ""

    try:
        if not run_id or not nonce or not account_id:
            safe_error("受管模拟交易子进程缺少内部握手环境；拒绝运行")
            return 2
        try:
            peek_record = lifecycle.peek_worker_start(
                account_id, run_id, nonce)
        except lifecycle.LifecycleError as exc:
            try:
                early = lifecycle.ActiveRun(
                    account_id, run_id, nonce, owner_kind="managed")
                early.note_failure("handshake_failed", "handshake_failed",
                                   phase="startup")
            except Exception:  # noqa: BLE001
                pass
            safe_error(f"受管模拟交易子进程握手失败：{exc}")
            return 2
        trade_date_hint = str((peek_record or {}).get("trade_date") or "")
        if not trade_date_hint:
            frozen_hint = (peek_record or {}).get("frozen")
            if isinstance(frozen_hint, dict):
                trade_date_hint = str(frozen_hint.get("trade_date") or "")
        if not trade_date_hint:
            trade_date_hint = runtime_clock.now(
                lifecycle.SHANGHAI).strftime("%Y-%m-%d")
        observer = observability.open_observer(
            account_id=account_id, run_id=run_id,
            trade_date=trade_date_hint, source="worker",
            secret_values=[env_map.get("DQ_JIMENG_TOKEN", "") or ""],
            clock_obj=clock_obj,
            lease_probe=lambda rid: lifecycle.lease_busy(account_id, rid),
            current_run_id=run_id)
        session = lifecycle.ActiveRun(
            account_id, run_id, nonce, owner_kind="managed")
        try:
            session.acquire_lease()
            record = lifecycle.accept_worker_start(account_id, run_id, nonce)
        except lifecycle.LifecycleError as exc:
            try:
                session.note_failure("handshake_failed", "handshake_failed",
                                     phase="startup")
            except Exception:  # noqa: BLE001
                pass
            emit_start_failed("handshake_failed", "handshake_failed")
            safe_error(f"受管模拟交易子进程握手/租约失败：{exc}")
            return 2
        session.log_path = str(record.get("log_path") or "")

        def _stop_now(context: str) -> int | None:
            if not session.stop_requested():
                return None
            if session.control_lost_reason:
                reason = session.control_lost_reason
                finished = finish_failed("control_lost", reason, phase="control")
                if observer is not None:
                    observer.emit(
                        "run.exit", kind="control", level="error",
                        data={"outcome": "failed",
                              "error_code": ("control_lost" if finished
                                             else "lifecycle_finish_failed"),
                              "cleanup_ok": False, "control_lost": True,
                              "message": ("control_lost" if finished
                                          else "lifecycle_finish_failed"),
                              "stage": context[:40], "persisted": bool(finished),
                              "status_source": "local_db"})
                safe_error(f"模拟交易控制丢失（{context}）：{reason}")
                return 1
            finished = session.finish("stopped")
            if observer is not None:
                observer.emit(
                    "stop.requested", kind="control", level="info",
                    data={"reason_code": "stop_requested",
                          "stage": context[:40], "persisted": True,
                          "status_source": "local_db"})
                if finished:
                    observer.emit(
                        "run.stopped", kind="control", level="info",
                        data={"outcome": "stopped", "cleanup_ok": True,
                              "control_lost": False, "stage": context[:40],
                              "persisted": True, "status_source": "local_db"})
                else:
                    observer.emit(
                        "run.exit", kind="control", level="error",
                        data={"outcome": "finalize_failed",
                              "error_code": "lifecycle_finish_failed",
                              "cleanup_ok": False, "control_lost": False,
                              "message": "lifecycle_finish_failed",
                              "stage": context[:40], "persisted": False,
                              "status_source": "local_db"})
            safe_emit(f"模拟交易启动已被停止请求取消（{context}）")
            return 0 if finished else 1

        stopped_code = _stop_now("握手后")
        if stopped_code is not None:
            return stopped_code

        from dragon_quant.sim_trade.config import load_config, validate_for_run
        from dragon_quant.sim_trade.main import run_sim_trade
        from dragon_quant.sim_trade.trust import (
            normalize_authorization_identity, simulation_authorization_identity,
        )
        from dragon_quant.sim_trade.loop import SHANGHAI
        from dragon_quant.infra import clock as runtime_clock

        try:
            cfg = load_config(env=env_map)
            validate_for_run(cfg)
        except Exception as exc:  # noqa: BLE001
            message = lifecycle.redact_text(
                f"配置无效：{type(exc).__name__}: {exc}", secrets_values)
            finish_failed("config_invalid", message)
            emit_start_failed("config_invalid", message)
            safe_error(f"模拟交易配置无效：{exc}")
            return 1
        candidate_secrets = [cfg.token, env_map.get("DQ_JIMENG_TOKEN", "")]
        secrets_values.extend([item for item in candidate_secrets if item])
        if observer is not None and getattr(observer, "enabled", False):
            extra = [str(item) for item in candidate_secrets if item
                     and str(item) not in observer._secret_values]
            if extra:
                observer._secret_values = (*observer._secret_values, *extra)

        frozen = record.get("frozen") if isinstance(record.get("frozen"), dict) else {}
        if cfg.token and lifecycle._contains_text(frozen, cfg.token):
            message = "运行记录冻结配置包含凭证内容，拒绝启动"
            finish_failed("frozen_token_leak", message)
            emit_start_failed("frozen_token_leak", message)
            safe_error(message)
            return 1
        frozen_cfg = frozen.get("config") if isinstance(
            frozen.get("config"), dict) else {}
        mismatches = []
        if str(cfg.account_id) != str(frozen_cfg.get("account_id") or ""):
            mismatches.append("account_id")
        if str(cfg.strategy_id) != str(frozen_cfg.get("strategy_id") or ""):
            mismatches.append("strategy_id")
        if str(cfg.endpoint) != str(frozen_cfg.get("endpoint") or ""):
            mismatches.append("endpoint")
        if str(cfg.sidecar_cmd or "") != str(frozen_cfg.get("sidecar_cmd") or ""):
            mismatches.append("sidecar_cmd")
        frozen_authorization = normalize_authorization_identity(
            frozen.get("simulation_authorization"))
        current_authorization = simulation_authorization_identity(cfg)
        if frozen_authorization != current_authorization:
            mismatches.append("simulation_authorization")
        if mismatches:
            message = ("配置在启动过程中已变化，冻结账户/策略/终端不一致："
                       + ", ".join(mismatches))
            finish_failed("config_changed", message)
            emit_start_failed("config_changed", message)
            safe_error(message)
            return 1

        now = (clock_obj or runtime_clock).now(SHANGHAI)
        continuous_requested = bool(frozen.get("continuous"))
        frozen_day = str(frozen.get("trade_date") or "")
        if (not continuous_requested and frozen_day
                and now.strftime("%Y-%m-%d") != frozen_day):
            message = "启动日期已变化，拒绝沿用旧启动记录；请重新 start"
            finish_failed("date_changed", message)
            emit_start_failed("date_changed", message)
            safe_error(message)
            return 1
        if (not continuous_requested
                and now.strftime("%H:%M:%S") >= "15:00:00"):
            message = "当前已收盘（15:00 后不允许启动新模拟交易）"
            finish_failed("market_closed", message)
            emit_start_failed("market_closed", message)
            safe_error(message)
            return 1

        try:
            selection = _resolve_selection(frozen.get("workspace"),
                                           frozen.get("strategy"))
        except Exception as exc:  # noqa: BLE001
            message = lifecycle.redact_text(
                f"策略选择解析失败：{type(exc).__name__}: {exc}",
                secrets_values)
            finish_failed("selection_invalid", message)
            emit_start_failed("selection_invalid", message)
            safe_error(message)
            return 1
        frozen_selection = frozen.get("selection")
        if _selection_dict(selection) != frozen_selection:
            message = "策略选择在启动过程中已变化，拒绝启动以免切换账户/策略"
            finish_failed("selection_changed", message)
            emit_start_failed("selection_changed", message)
            safe_error(message)
            return 1

        if session.control_lost_reason:
            reason = session.control_lost_reason
            finished = finish_failed("control_lost", reason, phase="control")
            if observer is not None:
                observer.emit(
                    "run.exit", kind="control", level="error",
                    data={"outcome": "failed",
                          "error_code": ("control_lost" if finished
                                         else "lifecycle_finish_failed"),
                          "control_lost": True,
                          "message": ("control_lost" if finished
                                      else "lifecycle_finish_failed"),
                          "stage": "pre_trade", "persisted": bool(finished),
                          "status_source": "local_db"})
            safe_error(f"模拟交易控制丢失（配置后）：{reason}")
            return 1
        stopped_code = _stop_now("交易前检查")
        if stopped_code is not None:
            return stopped_code
        if not session.verify_control():
            if session.stop_requested() and not session.control_lost_reason:
                return _stop_now("交易前检查") or 0
            reason = session.control_lost_reason or "运行控制失效"
            finish_failed("control_verify_failed", reason)
            emit_start_failed("control_verify_failed", reason)
            safe_error(f"模拟交易控制校验失败：{reason}")
            return 1

        if services is None and data is None:
            try:
                services = _build_services()
            except Exception as exc:  # noqa: BLE001
                message = lifecycle.redact_text(
                    f"行情服务初始化失败：{type(exc).__name__}: {exc}",
                    secrets_values)
                finish_failed("services_unavailable", message)
                emit_start_failed("services_unavailable", message)
                safe_error(message)
                return 1

        try:
            payload = run_sim_trade(
                once=False, dry_run=False,
                poll_seconds=int(frozen.get("poll_seconds") or 60),
                strategy_params=frozen.get("strategy_params"),
                services=services, selection=selection,
                cli_overrides=None, env=env_map, as_json=False,
                out=safe_emit, clock_obj=clock_obj, max_iterations=max_iterations,
                data=data, prep_fn=prep_fn, broker_factory=broker_factory,
                lifecycle=session, account_config=cfg, observer=observer,
                astra_shadow=bool(frozen.get("astra_shadow")),
                continuous=continuous_requested)
        except Exception as exc:  # noqa: BLE001
            message = lifecycle.redact_text(
                f"{type(exc).__name__}: {exc}", secrets_values)
            already = record_state() in lifecycle.FINAL_STATES
            if already:
                finished = record_state() == "failed"
            else:
                finished = finish_failed("worker_exception", message,
                                         phase="worker")
                if observer is not None:
                    observer.emit(
                        "run.exit", kind="control", level="error",
                        data={"outcome": "failed",
                              "error_code": ("worker_exception" if finished
                                             else "lifecycle_finish_failed"),
                              "message": ("worker_exception" if finished
                                          else "lifecycle_finish_failed"),
                              "stage": "worker", "persisted": bool(finished),
                              "status_source": "local_db"})
            safe_error(f"模拟交易异常终止：{message}")
            return 1
        finished = True
        if payload.get("lifecycle_finish_failed"):
            finished = False
        elif payload.get("stopped"):
            if session.control_lost_reason:
                finished = finish_failed("control_lost",
                                         session.control_lost_reason,
                                         phase="control")
            else:
                finished = session.finish("stopped")
        elif not session.stop_requested() and not session.control_lost_reason:
            error = "" if payload.get("ok", True) else "运行完成但摘要存在未解决/错误项"
            finished = session.finish("completed", error)
        elif session.control_lost_reason:
            finished = finish_failed("control_lost",
                                     session.control_lost_reason,
                                     phase="control")
        if not finished:
            if (observer is not None
                    and not getattr(session, "_terminal_exit_emitted", False)):
                observer.emit(
                    "run.exit", kind="control", level="error",
                    data={"outcome": "finalize_failed",
                          "error_code": "lifecycle_finish_failed",
                          "message": "lifecycle_finish_failed",
                          "stage": "worker", "persisted": False,
                          "status_source": "local_db"})
        ok = (bool(payload.get("ok", True))
              or bool(payload.get("stopped"))) and not payload.get(
                  "lifecycle_finish_failed") and bool(finished)
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        message = lifecycle.redact_text(f"{type(exc).__name__}: {exc}",
                                        secrets_values)
        finished = False
        already = record_state() in lifecycle.FINAL_STATES
        if session is not None and not already:
            try:
                finished = finish_failed("worker_exception", message,
                                         phase="worker")
            except Exception:  # noqa: BLE001
                finished = False
            if observer is not None:
                observer.emit(
                    "run.exit", kind="control", level="error",
                    data={"outcome": ("failed" if finished
                                      else "finalize_failed"),
                          "error_code": ("worker_exception" if finished
                                         else "lifecycle_finish_failed"),
                          "message": ("worker_exception" if finished
                                      else "lifecycle_finish_failed"),
                          "stage": "worker", "persisted": bool(finished),
                          "status_source": "local_db"})
        elif already:
            finished = record_state() == "failed"
        safe_error(f"受管模拟交易子进程失败：{message}")
        return 1
    finally:
        if observer is not None:
            try:
                observer.flush(0.2)
                observer.close(0.3)
            except Exception:  # noqa: BLE001
                pass
        if session is not None:
            try:
                session.release_lease()
            except Exception:  # noqa: BLE001
                pass
        if wrappers is not None:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:  # noqa: BLE001
                pass
            sys.stdout, sys.stderr = wrappers


def main() -> int:
    return execute(env=os.environ, wrap_stdio=True)


if __name__ == "__main__":
    sys.exit(main())
