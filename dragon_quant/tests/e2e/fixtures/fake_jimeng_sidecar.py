#!/usr/bin/env python3
"""E2E/单测用 fake 掘金 gm sidecar（stdlib only，JSON Lines over stdio）。

通过环境变量控制行为：
- ``DQ_FAKE_SIDECAR_MODE``：normal（默认，委托 accepted）/ fill（成交+回报）/
  reject（已拒）/ empty（order_volume 返回空 list）/ bad_login / crash / sdk_missing
- ``DQ_FAKE_SIDECAR_CASH``：JSON 对象（默认 available/nav/cum_inout=100000）
- ``DQ_FAKE_SIDECAR_POSITIONS``：JSON 数组（默认空）
- ``DQ_FAKE_SIDECAR_LOG``：调用日志文件路径（追加 JSON lines）
"""
from __future__ import annotations

import json
import os
import sys
import time

STATE = {"orders": [], "exec_reports": [], "seq": 0,
         "account_id": "", "binding": {}}
MODE = os.environ.get("DQ_FAKE_SIDECAR_MODE", "normal")
CAPABILITIES = ["simulation_evidence_v1", "trading_dates_v1",
                "execution_reports_v1", "configured_simulation_account_v1"]
BINDING_KEYS = ("account_id", "strategy_id", "endpoint")
KNOWN_REASON = "sdk_no_trusted_channel_type_api"


def _log(method: str, params: dict, ok: bool, id_):
    path = os.environ.get("DQ_FAKE_SIDECAR_LOG")
    if not path:
        return
    safe_params = dict(params or {})
    if "token" in safe_params:
        safe_params["token"] = "***REDACTED***"
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"method": method, "params": safe_params,
                                     "ok": ok, "id": id_},
                                    ensure_ascii=False) + "\n")
    except OSError:
        pass


def _cash(account_id: str) -> dict:
    raw = os.environ.get("DQ_FAKE_SIDECAR_CASH")
    if raw:
        try:
            base = json.loads(raw)
        except ValueError:
            base = {}
    else:
        base = {}
    base.setdefault("account_id", account_id)
    base.setdefault("available", 100000.0)
    base.setdefault("nav", base["available"])
    base.setdefault("cum_inout", base["available"])
    base.setdefault("frozen", 0.0)
    base.setdefault("order_frozen", 0.0)
    base.setdefault("market_value", 0.0)
    return base


def _positions() -> list[dict]:
    raw = os.environ.get("DQ_FAKE_SIDECAR_POSITIONS")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _respond(request_id, ok, result=None, error=None):
    payload = {"id": request_id, "ok": ok}
    if ok:
        payload["result"] = result if result is not None else {}
    else:
        payload["error"] = error or {}
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _simulation_evidence(account_id: str) -> dict:
    mode = os.environ.get("DQ_FAKE_SIDECAR_EVIDENCE", "simulate")
    if mode == "simulate":
        return {"schema": 1, "account_id": account_id,
                "source": "gm_account_channel", "account_type": "simulate",
                "channel_type": "Type_Simulate", "channel_id": "chan-sim-1",
                "reason": ""}
    if mode == "live":
        return {"schema": 1, "account_id": account_id,
                "source": "gm_account_channel", "account_type": "live",
                "channel_type": "Type_Live", "channel_id": "chan-live-1",
                "reason": ""}
    if mode == "mismatch":
        return {"schema": 1, "account_id": "other-account",
                "source": "gm_account_channel", "account_type": "simulate",
                "channel_type": "Type_Simulate", "channel_id": "chan-sim-1",
                "reason": ""}
    if mode in ("known_unverified", "sdk_no_trusted_channel_type_api"):
        return {"schema": 1, "account_id": account_id,
                "source": "unverified", "account_type": "unverified",
                "channel_type": "unknown", "channel_id": "",
                "reason": KNOWN_REASON}
    return {"schema": 1, "account_id": account_id,
            "source": "unverified", "account_type": "unverified",
            "channel_type": "unknown", "channel_id": "",
            "reason": "fake_unverified"}


def _binding_valid(binding, *, account_id: str, strategy_id: str,
                   endpoint: str) -> bool:
    if not isinstance(binding, dict) or set(binding.keys()) != set(BINDING_KEYS):
        return False
    if not all(isinstance(binding.get(key), str)
               and binding.get(key).strip() for key in BINDING_KEYS):
        return False
    return (binding["account_id"].strip() == str(account_id)
            and binding["strategy_id"].strip() == str(strategy_id)
            and binding["endpoint"].strip() == str(endpoint))


def _maybe_fail_method(method: str) -> None:
    raw = os.environ.get("DQ_FAKE_SIDECAR_FAIL_METHOD", "")
    names = {item.strip() for item in raw.split(",") if item.strip()}
    if method in names:
        raise FakeError("broker_error", f"fake {method} failure")


def _handle(request_id, method, params, account_id, logged_in):
    if method == "hello":
        if MODE == "sdk_missing":
            return {"protocol": 1, "sdk_available": False, "detail": "fake sdk missing"}
        if MODE == "old_sidecar":
            return {"protocol": 1, "sdk_available": True, "gm_version": "fake-3.0.194"}
        if MODE == "old_no_configured":
            return {"protocol": 1, "sdk_available": True,
                    "gm_version": "fake-3.0.194",
                    "capabilities": ["simulation_evidence_v1",
                                     "trading_dates_v1",
                                     "execution_reports_v1"]}
        return {"protocol": 1, "sdk_available": True, "gm_version": "fake-3.0.194",
                "capabilities": list(CAPABILITIES)}
    if method == "login":
        if MODE == "bad_login":
            raise FakeError("login_failed", "模拟账户登录失败")
        if MODE == "crash":
            sys.exit(3)
        if not (params.get("account_id") and params.get("token")
                and params.get("strategy_id") and params.get("endpoint")):
            raise FakeError("bad_request", "缺少登录参数")
        account_id = str(params["account_id"])
        binding = params.get("simulation_binding")
        if binding is not None and not _binding_valid(
                binding, account_id=account_id,
                strategy_id=str(params["strategy_id"]),
                endpoint=str(params["endpoint"])):
            raise FakeError("simulation_binding_invalid", "绑定与登录输入不一致")
        STATE["account_id"] = account_id
        STATE["strategy_id"] = str(params.get("strategy_id") or "")
        STATE["endpoint"] = str(params.get("endpoint") or "")
        STATE["binding"] = dict(binding) if isinstance(binding, dict) else {}
        cash = _cash(account_id)
        if binding is not None and str(cash.get("account_id") or "") != account_id:
            raise FakeError("simulation_binding_account_mismatch",
                            "登录返回资金账户与绑定不一致")
        return {"account_id": account_id, "accounts": [account_id],
                "cash": cash,
                "simulation_evidence": _simulation_evidence(account_id),
                "capabilities": list(CAPABILITIES)}
    if method == "shutdown":
        return {"stopped": True}
    if not logged_in:
        raise FakeError("not_logged_in", "尚未登录")
    _maybe_fail_method(method)
    if method == "get_cash":
        return {"cash": _cash(account_id)}
    if method == "get_positions":
        return {"positions": _positions()}
    if method == "get_orders":
        return {"orders": list(STATE["orders"])}
    if method == "get_execution_reports":
        return {"execution_reports": list(STATE["exec_reports"])}
    if method == "get_trading_dates":
        if MODE == "calendar_error":
            raise FakeError("broker_error", "交易日历查询失败")
        raw = os.environ.get("DQ_FAKE_SIDECAR_TRADING_DATES")
        if raw is not None:
            try:
                data = json.loads(raw)
            except ValueError:
                data = []
            return {"dates": data if isinstance(data, list) else []}
        return {"dates": []}
    if method == "order_volume":
        evidence = _simulation_evidence(account_id)
        binding = STATE.get("binding") or {}
        evidence_ok = (evidence.get("account_type") == "simulate"
                       and evidence.get("source") == "gm_account_channel")
        binding_ok = bool(
            evidence.get("source") == "unverified"
            and evidence.get("account_type") == "unverified"
            and evidence.get("channel_type") == "unknown"
            and not str(evidence.get("channel_id") or "").strip()
            and evidence.get("reason") == KNOWN_REASON
            and _binding_valid(binding, account_id=account_id,
                               strategy_id=str(STATE.get("strategy_id") or ""),
                               endpoint=str(STATE.get("endpoint") or "")))
        if not (evidence_ok or binding_ok):
            raise FakeError("simulation_unverified",
                            "账户仿真证据未验证且无有效绑定，拒绝发送委托")
        cash_now = _cash(account_id)
        if str(cash_now.get("account_id") or "") != account_id:
            raise FakeError("simulation_account_mismatch",
                            "下单前复核资金账户不一致")
        if binding_ok and str(cash_now.get("account_id") or "") != str(
                binding.get("account_id") or ""):
            raise FakeError("simulation_account_mismatch",
                            "下单前复核账户与绑定不一致")
        if MODE == "empty":
            return {"orders": []}
        STATE["seq"] += 1
        seq = STATE["seq"]
        cl_ord_id = f"fake-{seq}"
        symbol = params.get("symbol")
        volume = int(params.get("volume") or 0)
        side = 1 if str(params.get("side")).upper() == "BUY" else 2
        if MODE == "reject":
            status, reject = 8, "资金不足"
        elif MODE == "fill":
            status, reject = 3, ""
        else:
            status, reject = 1, ""
        order = {
            "account_id": account_id, "cl_ord_id": cl_ord_id,
            "order_id": f"O{seq}", "symbol": symbol, "side": side,
            "status": status, "volume": volume,
            "price": float(params.get("price") or 0),
            "filled_volume": volume if MODE == "fill" else 0,
            "filled_vwap": 10.0 if MODE == "fill" else 0.0,
            "filled_commission": 5.0 if MODE == "fill" else 0.0,
            "ord_rej_reason_detail": reject,
            "created_at": "2026-09-07 09:35:00",
            "updated_at": "2026-09-07 09:35:00",
        }
        STATE["orders"].append(order)
        if MODE == "fill":
            STATE["exec_reports"].append({
                "account_id": account_id, "cl_ord_id": cl_ord_id,
                "order_id": f"O{seq}", "exec_id": f"E{seq}", "symbol": symbol,
                "side": side, "exec_type": 15, "price": 10.0, "volume": volume,
                "amount": 10.0 * volume, "commission": 5.0,
                "created_at": "2026-09-07 09:35:01",
            })
        return {"orders": [order]}
    raise FakeError("bad_request", f"未知方法: {method}")


class FakeError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def main():
    logged_in = False
    account_id = ""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}
        if method == "shutdown":
            _log(method, params, True, request_id)
            _respond(request_id, True, {"stopped": True})
            break
        try:
            result = _handle(request_id, method, params, account_id, logged_in)
        except FakeError as exc:
            _log(method, params, False, request_id)
            _respond(request_id, False, error={"code": exc.code,
                                               "message": exc.message, "detail": ""})
            continue
        except Exception as exc:
            _log(method, params, False, request_id)
            _respond(request_id, False, error={"code": "broker_error",
                                               "message": f"{type(exc).__name__}: {exc}",
                                               "detail": ""})
            continue
        if method == "login":
            logged_in = True
            account_id = str(params.get("account_id") or "")
        _log(method, params, True, request_id)
        _respond(request_id, True, result)
        if method == "login" and MODE == "crash":
            sys.exit(3)
    return 0


if __name__ == "__main__":
    sys.exit(main())
