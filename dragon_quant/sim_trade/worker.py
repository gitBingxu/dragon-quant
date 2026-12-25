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

from dragon_quant.sim_trade import lifecycle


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
    from dragon_quant.workspace.config import resolve_workspace_path

    looks_like_id = bool(strategy_name and ":" in strategy_name)
    if not (workspace or looks_like_id
            or resolve_workspace_path(None) is not None):
        return None
    from dragon_quant.workspace.main import resolve_selection
    return resolve_selection(explicit_workspace=workspace,
                             explicit_strategy_id=strategy_name)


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
    try:
        if not run_id or not nonce or not account_id:
            safe_error("受管模拟交易子进程缺少内部握手环境；拒绝运行")
            return 2
        try:
            lifecycle.peek_worker_start(account_id, run_id, nonce)
        except lifecycle.LifecycleError as exc:
            safe_error(f"受管模拟交易子进程握手失败：{exc}")
            return 2
        session = lifecycle.ActiveRun(
            account_id, run_id, nonce, owner_kind="managed")
        try:
            session.acquire_lease()
            record = lifecycle.accept_worker_start(account_id, run_id, nonce)
        except lifecycle.LifecycleError as exc:
            safe_error(f"受管模拟交易子进程握手/租约失败：{exc}")
            return 2
        session.log_path = str(record.get("log_path") or "")

        def _stop_now(context: str) -> int | None:
            if not session.stop_requested():
                return None
            if session.control_lost_reason:
                reason = session.control_lost_reason
                session.finish("failed", reason)
                safe_error(f"模拟交易控制丢失（{context}）：{reason}")
                return 1
            session.finish("stopped")
            safe_emit(f"模拟交易启动已被停止请求取消（{context}）")
            return 0

        stopped_code = _stop_now("握手后")
        if stopped_code is not None:
            return stopped_code

        from dragon_quant.sim_trade.config import load_config, validate_for_run
        from dragon_quant.sim_trade.main import run_sim_trade
        from dragon_quant.sim_trade.loop import SHANGHAI
        from dragon_quant.infra import clock as runtime_clock

        try:
            cfg = load_config(env=env_map)
            validate_for_run(cfg)
        except Exception as exc:  # noqa: BLE001
            session.finish("failed", f"配置无效：{type(exc).__name__}: {exc}")
            safe_error(f"模拟交易配置无效：{exc}")
            return 1
        candidate_secrets = [cfg.token, env_map.get("DQ_JIMENG_TOKEN", "")]
        secrets_values.extend([item for item in candidate_secrets if item])

        frozen = record.get("frozen") if isinstance(record.get("frozen"), dict) else {}
        if cfg.token and lifecycle._contains_text(frozen, cfg.token):
            message = "运行记录冻结配置包含凭证内容，拒绝启动"
            session.finish("failed", message)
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
        if mismatches:
            message = ("配置在启动过程中已变化，冻结账户/策略/终端不一致："
                       + ", ".join(mismatches))
            session.finish("failed", message)
            safe_error(message)
            return 1

        now = (clock_obj or runtime_clock).now(SHANGHAI)
        frozen_day = str(frozen.get("trade_date") or "")
        if frozen_day and now.strftime("%Y-%m-%d") != frozen_day:
            message = "启动日期已变化，拒绝沿用旧启动记录；请重新 start"
            session.finish("failed", message)
            safe_error(message)
            return 1
        if now.strftime("%H:%M:%S") >= "15:00:00":
            message = "当前已收盘（15:00 后不允许启动新模拟交易）"
            session.finish("failed", message)
            safe_error(message)
            return 1

        try:
            selection = _resolve_selection(frozen.get("workspace"),
                                           frozen.get("strategy"))
        except Exception as exc:  # noqa: BLE001
            message = lifecycle.redact_text(
                f"策略选择解析失败：{type(exc).__name__}: {exc}",
                secrets_values)
            session.finish("failed", message)
            safe_error(message)
            return 1
        frozen_selection = frozen.get("selection")
        if _selection_dict(selection) != frozen_selection:
            message = "策略选择在启动过程中已变化，拒绝启动以免切换账户/策略"
            session.finish("failed", message)
            safe_error(message)
            return 1

        if session.control_lost_reason:
            reason = session.control_lost_reason
            session.finish("failed", reason)
            safe_error(f"模拟交易控制丢失（配置后）：{reason}")
            return 1
        stopped_code = _stop_now("交易前检查")
        if stopped_code is not None:
            return stopped_code
        if not session.verify_control():
            if session.stop_requested() and not session.control_lost_reason:
                session.finish("stopped")
                safe_emit("模拟交易启动已被停止请求取消（交易前检查）")
                return 0
            reason = session.control_lost_reason or "运行控制失效"
            session.finish("failed", reason)
            safe_error(f"模拟交易控制校验失败：{reason}")
            return 1

        if services is None and data is None:
            try:
                services = _build_services()
            except Exception as exc:  # noqa: BLE001
                message = lifecycle.redact_text(
                    f"行情服务初始化失败：{type(exc).__name__}: {exc}",
                    secrets_values)
                session.finish("failed", message)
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
                lifecycle=session, account_config=cfg)
        except Exception as exc:  # noqa: BLE001
            message = lifecycle.redact_text(
                f"{type(exc).__name__}: {exc}", secrets_values)
            session.finish("failed", message)
            safe_error(f"模拟交易异常终止：{message}")
            return 1
        if payload.get("stopped"):
            if session.control_lost_reason:
                session.finish("failed", session.control_lost_reason)
            else:
                session.finish("stopped")
        elif not session.stop_requested() and not session.control_lost_reason:
            error = "" if payload.get("ok", True) else "运行完成但摘要存在未解决/错误项"
            session.finish("completed", error)
        elif session.control_lost_reason:
            session.finish("failed", session.control_lost_reason)
        ok = (bool(payload.get("ok", True))
              or bool(payload.get("stopped"))) and not payload.get(
                  "lifecycle_finish_failed")
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        message = lifecycle.redact_text(f"{type(exc).__name__}: {exc}",
                                        secrets_values)
        if session is not None:
            try:
                session.finish("failed", message)
            except Exception:  # noqa: BLE001
                pass
        safe_error(f"受管模拟交易子进程失败：{message}")
        return 1
    finally:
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
