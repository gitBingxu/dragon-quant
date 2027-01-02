"""用户策略本地执行 worker（独立子进程，版本化 JSON 协议）。

HTTP 进程绝不导入/执行用户代码：账户回测通过本 worker 在子进程加载冻结快照
并逐事件返回决策。协议（每行一个 JSON）：

- 请求 init: ``{"op":"init","protocol":2,"capabilities":[...],
  "workspace_root":...,"snapshot_id":...,"descriptor_rel":...,"params":{...}}``
  （v2；``protocol:1`` 为旧版兼容路径，仅回 ``{"ok":true,"protocol":1}``）
- 请求 eval v1: ``{"op":"eval","kind":"entry"|"exit","context":{...}}``
- 请求 eval v2: ``{"op":"eval","kind":...,"context":{"format":2,...,
  "history":{"token":n,"rows":[...]?},"intraday":{"token":n,"count":n,"bars":[...]?}}}``
  - ``history.rows`` 只在该实际历史视图首次/变更时发送；worker 深冻结一次并缓存
    （有界 LRU，init 清空；未知 token 返回 ``unknown_history`` 让父进程重同步）。
  - ``intraday.bars`` 只在分时前缀增长时发送新增 bar；worker 按 count 返回不可变
    前缀副本，不暴露未来 bar。
- 请求 shutdown: ``{"op":"shutdown"}``
- 响应: ``{"ok":true,"protocol":1|2,...}`` 或 ``{"ok":false,"error":"..."}``；
  Context 重建阶段的协议错误额外带 ``error_code``（如 ``unknown_history`` /
  ``unknown_intraday`` / ``invalid_intraday_count``），策略求值错误永不带该字段。

worker 不是安全沙箱：它只是把用户代码与 HTTP 进程隔离并提供超时/取消/清理。
"""

from __future__ import annotations

import json
import sys
from collections import OrderedDict
from pathlib import Path

PROTOCOL_VERSION = 1
LATEST_PROTOCOL_VERSION = 2
SUPPORTED_PROTOCOLS = (1, 2)
PROTOCOL_CAPABILITIES = ("history_ref_v1", "intraday_stream_v1")
_MAX_HISTORY_BLOCKS = 512
_MAX_INTRADAY_STREAMS = 512
_OUT = sys.stdout


class ProtocolError(Exception):
    """Context 重建阶段的协议错误；父进程仅对显式 error_code 做一次重同步。"""

    code = "protocol_error"

    def __init__(self, message: str = "", code: str | None = None):
        if code is not None:
            self.code = code
        super().__init__(message or self.code)


class UnknownHistoryToken(ProtocolError, LookupError):
    code = "unknown_history"


class UnknownIntradayToken(ProtocolError, LookupError):
    code = "unknown_intraday"


class InvalidIntradayCount(ProtocolError, ValueError):
    code = "invalid_intraday_count"


def _reply(payload: dict) -> None:
    _OUT.write(json.dumps(payload, ensure_ascii=False) + "\n")
    _OUT.flush()


def _load_strategy(request: dict):
    from dragon_quant.workspace import catalog
    from dragon_quant.workspace.config import WorkspaceConfig
    from dragon_quant.workspace.loader import create_strategy

    root = Path(request["workspace_root"])
    descriptor_rel = request["descriptor_rel"]
    config = WorkspaceConfig(root=root, workspace_id=str(request.get("workspace_id") or ""),
                             revision=1, strategies=[descriptor_rel])
    descriptor = catalog.load_user_descriptor(root, descriptor_rel)
    if not descriptor.valid:
        raise ValueError("descriptor 非法：" + "；".join(descriptor.errors))
    instance, _merged = create_strategy(
        config, descriptor, dict(request.get("params") or {}),
        keep_workspace_root=True)  # worker 生命周期内保留 helpers 导入路径
    return instance


def _freeze_value(value):
    from dragon_quant.strategy_sdk.types import freeze

    try:
        from dragon_quant import native_bridge
    except ImportError:  # optional bridge missing only outside strict mode
        native_bridge = None
    # NativeExtensionError (strict mode: missing extension or declined input)
    # must propagate explicitly; never swallow it into the Python fallback.
    if native_bridge is not None:
        ok, frozen = native_bridge.try_freeze_plain(value)
        if ok:
            return frozen
    return freeze(value)


def _strict_count(message: dict) -> int:
    if "count" not in message:
        raise InvalidIntradayCount("intraday.count 缺失")
    count = message["count"]
    if type(count) is not int or count < 0:
        raise InvalidIntradayCount("intraday.count 非法")
    return count


def _resolve_history(message, blocks: "OrderedDict"):
    if message is None:
        return None
    if not isinstance(message, dict) or "token" not in message:
        raise ProtocolError("history 协议缺少 token", code="invalid_history_payload")
    token = message["token"]
    if "rows" in message:
        rows = message["rows"]
        if not isinstance(rows, list):
            raise ProtocolError("history.rows 必须是列表",
                                code="invalid_history_payload")
        block = _freeze_value(rows)
        blocks[token] = block
        blocks.move_to_end(token)
        while len(blocks) > _MAX_HISTORY_BLOCKS:
            blocks.popitem(last=False)
        return block
    try:
        block = blocks[token]
    except KeyError:
        raise UnknownHistoryToken(f"unknown_history:{token}") from None
    blocks.move_to_end(token)
    return block


def _resolve_intraday(message, streams: "OrderedDict") -> tuple:
    if message is None:
        return ()
    if not isinstance(message, dict) or "token" not in message:
        raise ProtocolError("intraday 协议缺少 token",
                            code="invalid_intraday_payload")
    token = message["token"]
    if "bars" in message:
        bars = message["bars"]
        if not isinstance(bars, list):
            raise ProtocolError("intraday.bars 必须是列表",
                                code="invalid_intraday_payload")
        # Validate / freeze every incoming bar before mutating any cache state.
        frozen = []
        for bar in bars:
            if not isinstance(bar, dict):
                raise ProtocolError("intraday bar 必须是对象",
                                    code="invalid_intraday_payload")
            frozen.append(_freeze_value(bar))
        count = _strict_count(message)
        stream = streams.get(token)
        if stream is None:
            # A previously unknown token with count != len(bars) is a delta for
            # a stream this worker evicted/lost: never treat it as a full block.
            if count != len(frozen):
                raise UnknownIntradayToken(f"unknown_intraday:{token}")
            new_stream = list(frozen)
        else:
            if count != len(stream) + len(frozen):
                raise InvalidIntradayCount(
                    f"intraday.count 与增量不匹配：{count}/{len(stream) + len(frozen)}")
            new_stream = list(stream) + frozen
        streams[token] = new_stream
        streams.move_to_end(token)
        while len(streams) > _MAX_INTRADAY_STREAMS:
            streams.popitem(last=False)
        stream = new_stream
    else:
        stream = streams.get(token)
        if stream is None:
            raise UnknownIntradayToken(f"unknown_intraday:{token}") from None
        count = _strict_count(message)
        if count != len(stream):
            raise InvalidIntradayCount(
                f"intraday.count 越界：{count}/{len(stream)}")
        streams.move_to_end(token)
    return tuple(stream[:count])


def _context_from_payload_v2(payload: dict, history_blocks: "OrderedDict",
                             intraday_streams: "OrderedDict"):
    from types import MappingProxyType

    from dragon_quant.strategy_sdk import FactorValue, StrategyContext
    from dragon_quant.strategy_sdk.types import freeze

    history_block = _resolve_history(payload.get("history"), history_blocks)
    row_payload = payload.get("row")
    if row_payload is None:
        row = None
    else:
        if not isinstance(row_payload, dict):
            raise ValueError("row 必须是对象或 null")
        intraday_prefix = _resolve_intraday(
            payload.get("intraday"), intraday_streams)
        frozen_fields = _freeze_value(row_payload)
        mapping = {}
        for key, value in frozen_fields.items():
            if key == "hist_rows" and history_block is not None:
                value = history_block
            elif key == "intraday_bars":
                value = intraday_prefix
            mapping[key] = value
        row = MappingProxyType(mapping)
    factors = {
        name: FactorValue(**dict(item))
        for name, item in (payload.get("factors") or {}).items()
    }
    return StrategyContext(
        timestamp=int(payload["timestamp"]),
        trade_date=str(payload["trade_date"]),
        phase=str(payload["phase"]),
        candidate=_freeze_value(payload.get("candidate") or {}),
        row=row,
        position=(_freeze_value(payload.get("position"))
                  if payload.get("position") is not None else None),
        account=_freeze_value(payload.get("account") or {}),
        parameters=_freeze_value(payload.get("parameters") or {}),
        factors=freeze(factors),
    )


def main() -> int:
    from dragon_quant.strategy_sdk import (
        context_from_payload, intent_to_payload, validate_intent,
    )
    from dragon_quant.workspace.loader import coerce_intent

    # 用户代码的 print/日志绝不能污染协议 stdout：重定向到 stderr。
    sys.stdout = sys.stderr
    instance = None
    history_blocks: "OrderedDict" = OrderedDict()
    intraday_streams: "OrderedDict" = OrderedDict()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            _reply({"ok": False, "error": f"bad json: {exc}"})
            continue
        op = request.get("op")
        try:
            if op == "init":
                protocol = request.get("protocol")
                if protocol not in SUPPORTED_PROTOCOLS:
                    raise ValueError(f"协议版本不兼容：{protocol}")
                # Worker reinit clears all streamed history/intraday caches.
                history_blocks.clear()
                intraday_streams.clear()
                instance = _load_strategy(request)
                if protocol == 2:
                    requested = request.get("capabilities")
                    requested = set(requested) if isinstance(requested, list) else set()
                    capabilities = [name for name in PROTOCOL_CAPABILITIES
                                    if name in requested]
                    _reply({"ok": True, "protocol": 2,
                            "capabilities": capabilities})
                else:
                    _reply({"ok": True, "protocol": 1})
            elif op == "eval":
                if instance is None:
                    raise ValueError("worker 尚未 init")
                kind = request.get("kind")
                method = "evaluate_entry" if kind == "entry" else "evaluate_exit"
                expected = "buy" if kind == "entry" else "sell"
                context_payload = request.get("context")
                try:
                    if isinstance(context_payload, dict) \
                            and context_payload.get("format") == 2:
                        ctx = _context_from_payload_v2(
                            context_payload, history_blocks, intraday_streams)
                    else:
                        ctx = context_from_payload(context_payload)
                except ProtocolError as exc:
                    # Only Context-rebuild protocol errors carry an explicit
                    # error_code. Strategy evaluation exceptions below never
                    # do, so they can never be retried as a resync.
                    _reply({"ok": False, "error_code": exc.code,
                            "error": f"{type(exc).__name__}: {exc}"})
                    continue
                result = getattr(instance, method)(ctx)
                intent = coerce_intent(result, expected_action=expected)
                if intent is not None:
                    intent = validate_intent(intent, expected_action=expected)
                _reply({"ok": True, "intent": intent_to_payload(intent)})
            elif op == "shutdown":
                _reply({"ok": True, "bye": True})
                return 0
            else:
                raise ValueError(f"未知 op: {op!r}")
        except Exception as exc:  # noqa: BLE001 - 协议错误逐条返回，不污染 stdout 日志
            _reply({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
