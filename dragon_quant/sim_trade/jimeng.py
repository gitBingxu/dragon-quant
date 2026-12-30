"""掘金 gm sidecar 子进程客户端（JSON Lines over stdio）。

主进程不 import gm：通过本模块启动独立 sidecar（默认当前解释器 + 脚本；macOS 可传
Docker 命令），凭证只经 stdin 的 login 请求传入。读线程 + 队列实现请求超时与
stderr 尾部采集；任何传输异常映射为 :class:`BrokerError` 稳定错误码。
"""

from __future__ import annotations

import collections
import json
import queue
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

from dragon_quant.sim_trade.broker import BrokerError
from dragon_quant.sim_trade.trust import config_simulation_authorization


class JimengSidecarBroker:
    """BrokerPort 实现：驱动 ``jimeng_sidecar.py``（gm SDK）。"""

    def __init__(self, config, *, sidecar_cmd: str | None = None,
                 request_timeout: float = 20.0, login_timeout: float = 60.0):
        self._config = config
        self._sidecar_cmd = (sidecar_cmd or getattr(config, "sidecar_cmd", "") or "").strip()
        self._request_timeout = float(request_timeout)
        self._login_timeout = float(login_timeout)
        self._proc: subprocess.Popen | None = None
        self._queue: queue.Queue = queue.Queue()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=80)
        self._id = 0
        self._io_lock = threading.Lock()
        self._reader_thread = None
        self._stderr_thread = None
        self.protocol_version = None
        self.gm_version = ""
        self.login_result: dict = {}
        self.simulation_evidence: dict = {}
        self.capabilities: list = []
        self._configured_authorization: dict = config_simulation_authorization(
            config)

    REQUIRED_CAPABILITIES = frozenset({
        "simulation_evidence_v1",
        "trading_dates_v1",
    })
    CONFIGURED_ACCOUNT_CAPABILITY = "configured_simulation_account_v1"

    # ── 启动/关闭 ─────────────────────────────────────────────────────────
    def _command(self) -> list[str]:
        if self._sidecar_cmd:
            cmd = shlex.split(self._sidecar_cmd)
        else:
            cmd = [sys.executable, str(Path(__file__).with_name("jimeng_sidecar.py"))]
        if not cmd:
            raise BrokerError("bad_config", "sidecar 启动命令为空")
        return cmd

    def _tail_text(self) -> str:
        return "\n".join(self._stderr_tail)

    def _start_threads(self) -> None:
        assert self._proc is not None

        def _read_stdout():
            try:
                for line in self._proc.stdout:  # type: ignore[union-attr]
                    self._queue.put(line)
            except Exception:
                pass
            finally:
                self._queue.put(None)

        def _read_stderr():
            try:
                for line in self._proc.stderr:  # type: ignore[union-attr]
                    self._stderr_tail.append(line.rstrip("\n"))
            except Exception:
                pass

        self._reader_thread = threading.Thread(target=_read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

    def connect(self) -> None:
        if self._proc is not None:
            return
        cmd = self._command()
        try:
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", bufsize=1)
        except OSError as exc:
            raise BrokerError(
                "sidecar_exit", f"无法启动模拟交易 sidecar（{cmd[0]}）：{exc}",
                "请检查 sidecar_cmd（推荐 Windows 原生安装包 + SSH 启动器；Docker 为可选回退），或指定已安装 gm 的 Python/命令") from exc
        self._start_threads()
        try:
            hello = self.request("hello", {}, timeout=min(20.0, self._login_timeout))
            if int(hello.get("protocol") or 0) != 1:
                raise BrokerError("bad_response",
                                  f"sidecar 协议版本不兼容: {hello.get('protocol')!r}")
            if not hello.get("sdk_available"):
                raise BrokerError(
                    "sdk_missing",
                    "sidecar 未安装掘金 gm SDK",
                    str(hello.get("detail") or ""))
            caps = hello.get("capabilities")
            capabilities = [str(c) for c in caps] if isinstance(caps, list) else []
            required = set(self.REQUIRED_CAPABILITIES)
            if self._configured_authorization:
                required.add(self.CONFIGURED_ACCOUNT_CAPABILITY)
            missing = sorted(required - set(capabilities))
            if missing:
                raise BrokerError(
                    "sidecar_outdated",
                    "sidecar 版本过旧，缺少必要能力：" + ", ".join(missing),
                    "请更新 Windows 原生 sidecar 安装包（复制当前 jimeng_sidecar.py/gm_strategy_stub.py 并重装），或重建 docker/jimeng-sidecar 镜像后更新 sidecar_cmd")
            self.protocol_version = int(hello.get("protocol") or 0)
            self.gm_version = str(hello.get("gm_version") or "")
            self.capabilities = capabilities
            login_params = {
                "account_id": self._config.account_id,
                "token": self._config.token,
                "strategy_id": self._config.strategy_id,
                "endpoint": self._config.endpoint,
            }
            if self._configured_authorization:
                login_params["simulation_binding"] = {
                    key: self._configured_authorization[key]
                    for key in ("account_id", "strategy_id", "endpoint")}
            result = self.request("login", login_params,
                                  timeout=self._login_timeout)
            self.login_result = result or {}
            evidence = self.login_result.get("simulation_evidence")
            self.simulation_evidence = dict(evidence) if isinstance(evidence, dict) else {}
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None and not proc.stdin.closed:
                self._proc = proc
                try:
                    self.request("shutdown", {}, timeout=3.0)
                except BrokerError:
                    pass
                finally:
                    self._proc = None
        finally:
            for stream in (proc.stdin,):
                try:
                    if stream is not None and not stream.closed:
                        stream.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            for thread in (self._reader_thread, self._stderr_thread):
                if thread is not None:
                    thread.join(timeout=1.0)

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    # ── JSON Lines RPC ────────────────────────────────────────────────────
    def request(self, method: str, params: dict | None = None,
                timeout: float | None = None) -> dict:
        proc = self._proc
        if proc is None:
            raise BrokerError("sidecar_exit", "sidecar 尚未启动")
        limit = self._request_timeout if timeout is None else float(timeout)
        with self._io_lock:
            self._id += 1
            request_id = self._id
            payload = {"id": request_id, "method": method, "params": params or {}}
            try:
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise BrokerError(
                    "sidecar_exit", f"sidecar 连接已断开（{method}）：{exc}",
                    self._tail_text()) from exc
            deadline = time.monotonic() + limit
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BrokerError(
                        "timeout", f"sidecar 请求超时（{method}）", self._tail_text())
                try:
                    line = self._queue.get(timeout=remaining)
                except queue.Empty:
                    raise BrokerError(
                        "timeout", f"sidecar 请求超时（{method}）", self._tail_text())
                if line is None:
                    raise BrokerError(
                        "sidecar_exit", f"sidecar 进程已退出（{method}）",
                        self._tail_text())
                text = line.strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict) or message.get("id") != request_id:
                    continue
                if message.get("ok"):
                    result = message.get("result")
                    return result if isinstance(result, dict) else {}
                error = message.get("error") or {}
                raise BrokerError(
                    str(error.get("code") or "broker_error"),
                    str(error.get("message") or "sidecar 调用失败"),
                    str(error.get("detail") or ""))

    # ── BrokerPort 方法 ───────────────────────────────────────────────────
    def get_simulation_evidence(self) -> dict:
        """sidecar 登录时上报的仿真证据（未验证时为明确 unverified 结构）。"""
        return dict(self.simulation_evidence or {})

    def get_configured_simulation_authorization(self) -> dict:
        """host 配置派生的显式仿真账户确认绑定（非 sidecar 响应声明）。"""
        return dict(self._configured_authorization or {})

    def get_simulation_authorization(self) -> dict:
        return self.get_configured_simulation_authorization()

    def get_trading_dates(self, start_date: str, end_date: str,
                          exchange: str = "SHSE") -> list[str]:
        result = self.request("get_trading_dates", {
            "start_date": start_date,
            "end_date": end_date,
            "exchange": exchange,
        })
        dates = result.get("dates")
        return [str(item) for item in dates] if isinstance(dates, list) else []

    def get_cash(self) -> dict:
        result = self.request("get_cash")
        cash = result.get("cash") if isinstance(result, dict) else None
        if not isinstance(cash, dict):
            raise BrokerError("invalid_cash_payload",
                              "券商资金响应缺失或格式非法")
        return cash

    def get_positions(self) -> list[dict]:
        result = self.request("get_positions")
        positions = result.get("positions") if isinstance(result, dict) else None
        if not isinstance(positions, list):
            raise BrokerError("invalid_position_payload",
                              "券商持仓响应缺失或格式非法")
        return list(positions)

    def get_orders(self) -> list[dict]:
        result = self.request("get_orders")
        orders = result.get("orders") if isinstance(result, dict) else None
        if not isinstance(orders, list):
            raise BrokerError("invalid_order_payload",
                              "券商委托响应缺失或格式非法")
        return list(orders)

    def get_execution_reports(self) -> list[dict]:
        result = self.request("get_execution_reports")
        reports = (result.get("execution_reports")
                   if isinstance(result, dict) else None)
        if not isinstance(reports, list):
            raise BrokerError("invalid_execution_payload",
                              "券商成交回报响应缺失或格式非法")
        return list(reports)

    def order_volume(self, *, symbol: str, volume: int, side: str,
                     position_effect: str, order_type: str = "market",
                     price: float = 0.0, cl_ord_id: str = "") -> list[dict]:
        params = {"symbol": symbol, "volume": int(volume), "side": side,
                  "position_effect": position_effect, "order_type": order_type,
                  "price": float(price or 0)}
        if cl_ord_id:
            params["cl_ord_id"] = str(cl_ord_id)
        result = self.request("order_volume", params)
        orders = result.get("orders") if isinstance(result, dict) else None
        if not isinstance(orders, list):
            raise BrokerError("invalid_order_payload",
                              "券商委托回执缺失或格式非法")
        return list(orders)
