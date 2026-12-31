#!/usr/bin/env python3
"""掘金 gm SDK sidecar（独立脚本，不 import dragon_quant）。

协议：JSON Lines over stdin/stdout，一行一请求/响应：
  {"id": 1, "method": "hello", "params": {}}
  {"id": 1, "ok": true, "result": {...}}  或
  {"id": 1, "ok": false, "error": {"code": "sdk_missing", "message": "...", "detail": ""}}

实现要点：
- ``run(strategy_id=..., filename=<gm_strategy_stub>, mode=MODE_LIVE, token=..., serv_addr=...)``
  必须在**主线程**执行（gm 注册 signal handler 且内部 ``while running: gmi_poll()``）；
  后台线程处理 stdin JSONL 请求，并从线程安全调用 gm 查询/交易函数（已在真实终端验证）。
- 进程真实 stdout 通过 ``os.dup`` 保留给协议；fd 1 重定向到 stderr，避免 gm 的
  splash / 日志污染 JSON Lines。
- token 只经 stdin 的 login 请求传入，不打印、不落盘。
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import threading
import time
import traceback

PROTOCOL = 1
LOGIN_TIMEOUT_SECONDS = 60
POLL_INTERVAL_SECONDS = 0.2
CAPABILITIES = [
    "simulation_evidence_v1",
    "trading_dates_v1",
    "execution_reports_v1",
    "configured_simulation_account_v1",
]
EVIDENCE_SCHEMA = 1
KNOWN_UNVERIFIED_REASON = "sdk_no_trusted_channel_type_api"
BINDING_KEYS = ("account_id", "strategy_id", "endpoint")


def _simulation_evidence(account_id):
    """构造账户仿真证据（只接受可信 SDK 渠道类型）。

    离线核查 gm 3.0.194：AccountStatus 仅暴露 channel_id，Python SDK 没有把
    channel_id 映射到 AccountChannel.Type 的查询接口；AccountInfo.properties、
    账户名称、ID 格式与 MODE_LIVE 均不足以证明仿真。没有可信渠道证据时明确返回
    unverified，绝不伪造 SDK 认证。
    """
    return {
        "schema": EVIDENCE_SCHEMA,
        "account_id": str(account_id or ""),
        "source": "unverified",
        "account_type": "unverified",
        "channel_type": "unknown",
        "channel_id": "",
        "reason": "sdk_no_trusted_channel_type_api",
    }


def _evidence_verified(evidence, account_id):
    if not isinstance(evidence, dict):
        return False
    return bool(
        evidence.get("schema") == EVIDENCE_SCHEMA
        and str(evidence.get("account_id") or "") == str(account_id or "")
        and evidence.get("source") == "gm_account_channel"
        and evidence.get("account_type") == "simulate"
        and evidence.get("channel_type") == "Type_Simulate"
        and str(evidence.get("channel_id") or "").strip()
        and not evidence.get("reason")
    )


def _known_unverified_evidence(evidence, account_id):
    """只接受 SDK 已知限制的精确未验证结构；不接受通用降级。"""
    if not isinstance(evidence, dict):
        return False
    if set(evidence.keys()) != {
            "schema", "account_id", "source", "account_type",
            "channel_type", "channel_id", "reason"}:
        return False
    return bool(
        evidence.get("schema") == EVIDENCE_SCHEMA
        and str(evidence.get("account_id") or "").strip() == str(account_id or "").strip()
        and evidence.get("source") == "unverified"
        and evidence.get("account_type") == "unverified"
        and evidence.get("channel_type") == "unknown"
        and isinstance(evidence.get("channel_id"), str)
        and not evidence.get("channel_id").strip()
        and evidence.get("reason") == KNOWN_UNVERIFIED_REASON
    )


def _binding_well_formed(binding):
    if not isinstance(binding, dict):
        return False
    if set(binding.keys()) != set(BINDING_KEYS):
        return False
    return all(isinstance(binding.get(key), str)
               and bool(binding.get(key).strip()) for key in BINDING_KEYS)


def _configured_binding_valid(binding, *, account_id, strategy_id,
                              endpoint, cash_account_id=None):
    if not _binding_well_formed(binding):
        return False
    account = str(account_id or "").strip()
    strategy = str(strategy_id or "").strip()
    server = str(endpoint or "").strip()
    if not (account and strategy and server):
        return False
    if (binding["account_id"].strip() != account
            or binding["strategy_id"].strip() != strategy
            or binding["endpoint"].strip() != server):
        return False
    if cash_account_id is not None:
        cash_id = str(cash_account_id or "").strip()
        if not cash_id or cash_id != account:
            return False
    return True


def _jsonable(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "to_dict"):
        try:
            return _jsonable(value.to_dict())
        except Exception:
            pass
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            pass
    return str(value)


def _supports_cl_ord_id(fn) -> bool:
    """提交前判定 order_volume 是否支持 cl_ord_id（签名不可得时保守假设支持）。"""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    params = signature.parameters
    if "cl_ord_id" in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


class Sidecar:
    def __init__(self, out):
        self._out = out
        self._write_lock = threading.Lock()
        self._login_event = threading.Event()
        self._exit_event = threading.Event()
        self._run_error = None
        self._params = {}
        self._account_id = ""
        self._connected = False
        self._import_error = None
        self._gm = None
        self._simulation_evidence = None
        self._configured_binding = {}

    # ── 协议读写 ──────────────────────────────────────────────────────────
    def send(self, payload):
        line = json.dumps(_jsonable(payload), ensure_ascii=False)
        with self._write_lock:
            self._out.write(line + "\n")
            self._out.flush()

    def ok(self, request_id, result=None):
        self.send({"id": request_id, "ok": True,
                   "result": result if result is not None else {}})

    def err(self, request_id, code, message, detail=""):
        self.send({"id": request_id, "ok": False,
                   "error": {"code": code, "message": message, "detail": detail}})

    # ── worker：stdin 请求循环 ───────────────────────────────────────────
    def serve(self):
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                request_id = None
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict):
                        raise ValueError("请求必须是 JSON 对象")
                    request_id = request.get("id")
                    method = request.get("method")
                    params = request.get("params") or {}
                    if not isinstance(params, dict):
                        raise ValueError("params 必须是 JSON 对象")
                    if method == "shutdown":
                        self.ok(request_id, {"stopped": True})
                        break
                    self._dispatch(request_id, method, params)
                except Exception as exc:
                    self.err(request_id, "bad_request",
                             f"sidecar 请求错误: {type(exc).__name__}: {exc}")
        finally:
            self._exit_event.set()
            self._login_event.set()
            gm = self._gm
            if gm is not None:
                try:
                    gm["basic"].running = False
                except Exception:
                    pass

    def _require_gm(self, request_id):
        if self._gm is None:
            self.err(request_id, "sdk_missing",
                     "掘金 gm SDK 不可用", self._import_error or "")
            return False
        return True

    def _require_connected(self, request_id):
        if not self._require_gm(request_id):
            return False
        if not self._connected:
            self.err(request_id, "not_logged_in", "尚未登录模拟账户（先调用 login）")
            return False
        return True

    def _dispatch(self, request_id, method, params):
        if method == "hello":
            if self._gm is None:
                self.ok(request_id, {"protocol": PROTOCOL, "sdk_available": False,
                                     "capabilities": list(CAPABILITIES),
                                     "detail": self._import_error or ""})
            else:
                self.ok(request_id, {"protocol": PROTOCOL, "sdk_available": True,
                                     "capabilities": list(CAPABILITIES),
                                     "gm_version": self._gm["version"]})
            return
        if method == "login":
            self._handle_login(request_id, params)
            return
        if method == "get_cash":
            if not self._require_connected(request_id):
                return
            try:
                cash = self._gm["query"].get_cash(account_id=self._account_id)
            except Exception as exc:
                self.err(request_id, "broker_error",
                         f"查询资金失败: {type(exc).__name__}: {exc}")
                return
            self.ok(request_id, {"cash": cash})
            return
        if method == "get_positions":
            if not self._require_connected(request_id):
                return
            try:
                positions = self._gm["query"].get_position(account_id=self._account_id)
            except Exception as exc:
                self.err(request_id, "broker_error",
                         f"查询持仓失败: {type(exc).__name__}: {exc}")
                return
            # 保留原始容器语义：缺失/畸形交给 host 严格校验，不 coerce 为 []
            if isinstance(positions, tuple):
                positions = list(positions)
            self.ok(request_id, {"positions": positions})
            return
        if method == "get_orders":
            if not self._require_connected(request_id):
                return
            try:
                orders = self._gm["trade"].get_orders()
            except Exception as exc:
                self.err(request_id, "broker_error",
                         f"查询委托失败: {type(exc).__name__}: {exc}")
                return
            if isinstance(orders, tuple):
                orders = list(orders)
            if isinstance(orders, list):
                orders = [o for o in orders
                          if not isinstance(o, dict) or not o.get("account_id")
                          or o.get("account_id") == self._account_id]
            self.ok(request_id, {"orders": orders})
            return
        if method == "get_execution_reports":
            if not self._require_connected(request_id):
                return
            try:
                reports = self._gm["trade"].get_execution_reports()
            except Exception as exc:
                self.err(request_id, "broker_error",
                         f"查询成交回报失败: {type(exc).__name__}: {exc}")
                return
            if isinstance(reports, tuple):
                reports = list(reports)
            if isinstance(reports, list):
                reports = [r for r in reports
                           if not isinstance(r, dict) or not r.get("account_id")
                           or r.get("account_id") == self._account_id]
            self.ok(request_id, {"execution_reports": reports})
            return
        if method == "get_trading_dates":
            if not self._require_connected(request_id):
                return
            start = str(params.get("start_date") or "").strip()
            end = str(params.get("end_date") or "").strip()
            exchange = str(params.get("exchange") or "SHSE").strip() or "SHSE"
            fn = getattr(self._gm.get("query"), "get_trading_dates", None)
            if not callable(fn):
                self.err(request_id, "capability_missing",
                         "当前 gm SDK 不支持 get_trading_dates 交易日历查询")
                return
            if not start or not end:
                self.err(request_id, "bad_request",
                         "get_trading_dates 需要 start_date/end_date")
                return
            try:
                dates = fn(exchange, start, end)
            except Exception as exc:
                self.err(request_id, "broker_error",
                         f"查询交易日历失败: {type(exc).__name__}: {exc}")
                return
            if not isinstance(dates, (list, tuple)):
                self.err(request_id, "bad_response", "交易日历响应格式非法")
                return
            cleaned = [str(item).strip() for item in dates
                       if str(item or "").strip()]
            self.ok(request_id, {"dates": cleaned})
            return
        if method == "order_volume":
            if not self._require_connected(request_id):
                return
            if not self._order_authorized():
                self.err(request_id, "simulation_unverified",
                         "账户仿真证据未验证且无有效本地确认绑定，拒绝发送委托",
                         "sidecar 仅接受可信 SDK 渠道类型证据或与登录输入/账户精确匹配的"
                         "显式本地确认绑定；当前 gm SDK 未提供渠道类型接口")
                return
            if not self._recheck_cash_for_order(request_id):
                return
            self._handle_order(request_id, params)
            return
        self.err(request_id, "bad_request", f"未知 sidecar 方法: {method}")

    def _parse_login_binding(self, request_id, params, *, account_id,
                             strategy_id, endpoint):
        raw_binding = params.get("simulation_binding")
        if raw_binding is None:
            return {}, True
        if not _configured_binding_valid(
                raw_binding, account_id=account_id,
                strategy_id=strategy_id, endpoint=endpoint):
            self.err(request_id, "simulation_binding_invalid",
                     "login 的仿真账户确认绑定与登录输入不一致或格式非法")
            return {}, False
        return {key: str(raw_binding[key]).strip() for key in BINDING_KEYS}, True

    def _order_authorized(self):
        if _evidence_verified(self._simulation_evidence, self._account_id):
            return True
        if not _known_unverified_evidence(
                self._simulation_evidence, self._account_id):
            return False
        if not self._configured_binding:
            return False
        return _configured_binding_valid(
            self._configured_binding,
            account_id=self._account_id,
            strategy_id=self._params.get("strategy_id"),
            endpoint=self._params.get("endpoint"))

    def _recheck_cash_for_order(self, request_id):
        try:
            cash = self._gm["query"].get_cash(account_id=self._account_id)
        except Exception as exc:
            self.err(request_id, "broker_error",
                     f"下单前复核资金账户失败: {type(exc).__name__}: {exc}")
            return False
        if not isinstance(cash, dict):
            self.err(request_id, "simulation_account_mismatch",
                     "下单前复核资金账户响应格式非法，拒绝发送委托")
            return False
        cash_account = str(cash.get("account_id") or "").strip()
        if not cash_account or cash_account != self._account_id:
            self.err(request_id, "simulation_account_mismatch",
                     "下单前复核资金账户身份不一致，拒绝发送委托")
            return False
        if self._configured_binding and not _configured_binding_valid(
                self._configured_binding,
                account_id=self._account_id,
                strategy_id=self._params.get("strategy_id"),
                endpoint=self._params.get("endpoint"),
                cash_account_id=cash_account):
            self.err(request_id, "simulation_account_mismatch",
                     "下单前复核账户与确认绑定不一致，拒绝发送委托")
            return False
        return True

    def _handle_login(self, request_id, params):
        if not self._require_gm(request_id):
            return
        account_id = str(params.get("account_id") or "").strip()
        token = str(params.get("token") or "").strip()
        strategy_id = str(params.get("strategy_id") or "").strip()
        endpoint = str(params.get("endpoint") or "").strip()
        if not (account_id and token and strategy_id and endpoint):
            self.err(request_id, "bad_request",
                     "login 需要 account_id/token/strategy_id/endpoint")
            return
        binding, binding_ok = self._parse_login_binding(
            request_id, params, account_id=account_id,
            strategy_id=strategy_id, endpoint=endpoint)
        if not binding_ok:
            return
        if self._connected:
            # 重复 login 不得切换账户/输入/绑定状态（无绕过升级）
            expected = self._params
            same_inputs = (
                account_id == str(expected.get("account_id") or "")
                and token == str(expected.get("token") or "")
                and strategy_id == str(expected.get("strategy_id") or "")
                and endpoint == str(expected.get("endpoint") or ""))
            if not same_inputs or binding != self._configured_binding:
                self.err(request_id, "login_conflict",
                         "已登录 sidecar 拒绝更换账户/终端/策略或确认绑定")
                return
            self.ok(request_id, {"account_id": self._account_id,
                                 "accounts": [self._account_id],
                                 "simulation_evidence": self._simulation_evidence,
                                 "capabilities": list(CAPABILITIES)})
            return
        self._account_id = account_id
        self._configured_binding = binding
        self._params = {"account_id": account_id, "token": token,
                        "strategy_id": strategy_id, "endpoint": endpoint}
        self._login_event.set()
        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self._run_error:
                self.err(request_id, "login_failed", self._run_error)
                return
            if self._exit_event.is_set():
                self.err(request_id, "cancelled", "sidecar 已退出")
                return
            try:
                inside = dict(getattr(self._gm["context"], "inside_accounts", None) or {})
            except Exception:
                inside = {}
            if account_id in inside:
                try:
                    cash = self._gm["query"].get_cash(account_id=account_id)
                except Exception:
                    last_error = "cash_query_failed"
                else:
                    if isinstance(cash, dict) and cash.get("account_id"):
                        if binding and not _configured_binding_valid(
                                binding, account_id=account_id,
                                strategy_id=strategy_id, endpoint=endpoint,
                                cash_account_id=str(cash.get("account_id") or "")):
                            self.err(request_id,
                                     "simulation_binding_account_mismatch",
                                     "登录返回的资金账户与确认绑定不一致")
                            return
                        self._connected = True
                        evidence = _simulation_evidence(account_id)
                        self._simulation_evidence = evidence
                        self.ok(request_id, {
                            "account_id": account_id,
                            "accounts": sorted(inside.keys()),
                            "cash": cash,
                            "simulation_evidence": evidence,
                            "capabilities": list(CAPABILITIES),
                        })
                        return
                    if binding:
                        self.err(request_id,
                                 "simulation_binding_account_mismatch",
                                 "登录返回的资金账户缺失或与确认绑定不一致")
                        return
            time.sleep(POLL_INTERVAL_SECONDS)
        self.err(request_id, "timeout",
                 "等待掘金终端策略上下文超时（确认终端已登录、策略已切到量化交易并关联仿真账户）")

    def _handle_order(self, request_id, params):
        symbol = str(params.get("symbol") or "").strip()
        try:
            volume = int(params.get("volume"))
        except (TypeError, ValueError):
            volume = 0
        side = str(params.get("side") or "").upper()
        effect = str(params.get("position_effect") or "").lower()
        order_type = str(params.get("order_type") or "market").lower()
        try:
            price = float(params.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        api = self._gm["api"]
        side_map = {"BUY": getattr(api, "OrderSide_Buy", 1),
                    "SELL": getattr(api, "OrderSide_Sell", 2)}
        effect_map = {"open": getattr(api, "PositionEffect_Open", 1),
                      "close": getattr(api, "PositionEffect_Close", 2)}
        type_map = {"market": getattr(api, "OrderType_Market", 2),
                    "limit": getattr(api, "OrderType_Limit", 1)}
        if not symbol or volume <= 0 or side not in side_map or effect not in effect_map \
                or order_type not in type_map:
            self.err(request_id, "bad_request",
                     f"order_volume 参数非法: symbol={symbol!r} volume={volume} "
                     f"side={side!r} position_effect={effect!r} order_type={order_type!r}")
            return
        try:
            kwargs = dict(
                symbol=symbol, volume=volume, side=side_map[side],
                order_type=type_map[order_type], position_effect=effect_map[effect],
                price=price, account=self._account_id)
            if params.get("cl_ord_id") and _supports_cl_ord_id(
                    self._gm["trade"].order_volume):
                kwargs["cl_ord_id"] = str(params.get("cl_ord_id"))
            # 提交前按能力选择签名；任何运行时 TypeError/异常均为模糊结果，
            # 只调用一次 order_volume，绝不自动重发（避免重复运输/丢失关联 ID）。
            orders = self._gm["trade"].order_volume(**kwargs)
        except Exception as exc:
            self.err(request_id, "order_failed",
                     f"下单失败: {type(exc).__name__}: {exc}",
                     traceback.format_exc(limit=3))
            return
        if isinstance(orders, tuple):
            orders = list(orders)
        self.ok(request_id, {"orders": orders})


def _load_gm():
    try:
        import gm
        from gm.__version__ import __version__ as gm_version
        from gm.api import MODE_LIVE, basic, query, trade
        from gm.model.storage import context
    except Exception as exc:  # pragma: no cover - 依赖 sidecar 环境
        return None, f"{type(exc).__name__}: {exc}"
    return {
        "gm": gm,
        "version": str(gm_version or getattr(gm, "__version__", "unknown")),
        "api": gm.api,
        "basic": basic,
        "query": query,
        "trade": trade,
        "context": context,
        "MODE_LIVE": MODE_LIVE,
    }, None


def _prepare_protocol_stream():
    """保留原 stdout 为 JSONL 协议流，其余输出改道 stderr（Windows 同步 Win32 句柄）。"""
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.SetStdHandle.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
            kernel32.SetStdHandle.restype = ctypes.c_int
            stderr_handle = msvcrt.get_osfhandle(2)
            # STD_OUTPUT_HANDLE = -11 (0xFFFFFFF5)：避免原生 SDK 直写 Win32 stdout 污染协议。
            kernel32.SetStdHandle(0xFFFFFFF5, ctypes.c_void_p(stderr_handle))
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    return os.fdopen(protocol_fd, "w", encoding="utf-8", buffering=1, newline="\n")


def _stub_import_path(path, separator=None):
    """gm.api.run 会把 sys.path 统一为 '/' 后做前缀匹配，stub 路径须使用正斜杠。"""
    return path.replace(os.sep if separator is None else separator, "/")


def main():  # pragma: no cover - 由集成/E2E 通过子进程覆盖
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    out = _prepare_protocol_stream()
    sidecar = Sidecar(out)
    gm_ctx, import_error = _load_gm()
    sidecar._gm = gm_ctx
    sidecar._import_error = import_error
    worker = threading.Thread(target=sidecar.serve, daemon=True)
    worker.start()
    if gm_ctx is None:
        worker.join()
        return
    sidecar._login_event.wait()
    if sidecar._exit_event.is_set() or not sidecar._params:
        return
    params = sidecar._params
    stub = _stub_import_path(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "gm_strategy_stub.py"))
    try:
        sys.argv = [sys.argv[0]]
        gm_ctx["basic"].run(
            strategy_id=params["strategy_id"], filename=stub,
            mode=gm_ctx["MODE_LIVE"], token=params["token"],
            serv_addr=params["endpoint"])
    except SystemExit as exc:
        sidecar._run_error = f"gm run 退出: {exc}"
    except Exception as exc:
        sidecar._run_error = f"{type(exc).__name__}: {exc}"
    finally:
        sidecar._exit_event.set()
        try:
            out.flush()
        except Exception:
            pass
        try:
            worker.join(timeout=1.5)
        except Exception:
            pass


if __name__ == "__main__":  # pragma: no cover
    main()
