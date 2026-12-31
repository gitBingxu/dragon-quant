"""Astra 影子 worker 子进程入口（白名单 env / 无 broker / 独立 SQLite 单写者）。

协议（stdin/stdout JSONL）：
* ``{"type":"init", ...}`` → ``{"type":"ack","kind":"init","ok":...}``
* ``{"type":"frame", ...}`` → ``{"type":"ack","kind":"frame","ok":...,"status":...}``
* ``{"type":"close","reason":...}`` → ``{"type":"ack","kind":"close","ok":...}``

安全边界：worker 不导入 broker/凭证/正式交易入口，不持有 broker 对象/真实配置；
只从冻结快照执行固定 A，只写独立影子库（惰性首次帧创建）。
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Callable, Optional

from dragon_quant.sim_trade.astra_shadow import (
    ASTRA_SHADOW_SCHEMA_VERSION, SHADOW_ACCOUNTS, SHADOW_PROGRAM_VERSION,
)
from dragon_quant.sim_trade.astra_shadow.identity import (
    CODE_PROGRAM_MISMATCH, CODE_TARGET_MISMATCH, validate_shadow_request,
    effective_cfg_digest, program_identity_digest, scope_id_for,
)
from dragon_quant.sim_trade.astra_shadow.models import json_safe


class ShadowWorkerInitError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _readonly_factor_reader_factory(names, versions):
    """影子 worker 的只读因子读取器（只读 factor_values；不写正式库/不发布快照）。"""
    from dragon_quant.workspace.factors import FactorReader

    return FactorReader(names, versions=versions)


class ShadowWorker:
    def __init__(self, *, base_runtime_factory: Optional[Callable] = None,
                 market_factory: Optional[Callable] = None,
                 store_factory: Optional[Callable] = None,
                 factor_reader_factory: Optional[Callable] = None,
                 data_dir: Optional[str] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.base_runtime_factory = base_runtime_factory
        self.market_factory = market_factory
        self.store_factory = store_factory
        self.factor_reader_factory = factor_reader_factory
        self.data_dir = data_dir
        self.clock = clock
        self.initialized = False
        self.payload: dict = {}
        self.store = None
        self.runner = None
        self.runtime = None
        self.resolver = None
        self.provider = None
        self.market = None
        self.degraded_reasons: list[str] = []
        self.last_error_code = ""
        self.frames_processed = 0

    def _fail(self, code: str, message: str = "") -> None:
        self.last_error_code = code
        if code not in self.degraded_reasons:
            self.degraded_reasons.append(code)

    def handle_init(self, payload: dict) -> dict:
        try:
            info = self._init(payload)
            self.initialized = True
            return {"type": "ack", "kind": "init", "ok": True, **info}
        except ShadowWorkerInitError as exc:
            self._fail(exc.code, str(exc))
            return {"type": "ack", "kind": "init", "ok": False,
                    "error_code": exc.code, "message": str(exc)[:240]}
        except Exception as exc:  # noqa: BLE001
            code = f"worker_init_error:{type(exc).__name__}"
            self._fail(code, str(exc))
            return {"type": "ack", "kind": "init", "ok": False,
                    "error_code": code, "message": str(exc)[:240]}

    def _init(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ShadowWorkerInitError("invalid_init_payload")
        account_key = str(payload.get("account_key") or "")
        scope_id = str(payload.get("scope_id") or "")
        ref = payload.get("strategy_ref") if isinstance(
            payload.get("strategy_ref"), dict) else {}
        cfg_dict = payload.get("shadow_cfg") if isinstance(
            payload.get("shadow_cfg"), dict) else {}
        if not account_key or not scope_id or not ref or not cfg_dict:
            raise ShadowWorkerInitError("invalid_init_payload")
        try:
            from dragon_quant.review_account.models import StrategyConfig
            cfg = StrategyConfig.from_dict(dict(cfg_dict))
        except Exception as exc:  # noqa: BLE001
            raise ShadowWorkerInitError("invalid_shadow_cfg", str(exc)) from exc
        cfg.initial_cash = 100000.0
        result = validate_shadow_request(None, strategy_ref=ref, cfg=cfg)
        if not result.get("ok"):
            raise ShadowWorkerInitError(result.get("code") or CODE_TARGET_MISMATCH,
                                        result.get("reason") or "")
        if str(result.get("target_identity_digest")) != str(
                payload.get("target_identity_digest") or ""):
            raise ShadowWorkerInitError(CODE_TARGET_MISMATCH, "target digest mismatch")
        if str(result.get("effective_cfg_digest")) != str(
                payload.get("effective_cfg_digest") or ""):
            raise ShadowWorkerInitError(CODE_TARGET_MISMATCH, "cfg digest mismatch")
        expected_program = str(payload.get("program_identity_digest") or "")
        if str(result.get("program_identity_digest")) != expected_program:
            raise ShadowWorkerInitError(CODE_PROGRAM_MISMATCH,
                                        "program digest mismatch")
        if scope_id_for(expected_program) != scope_id:
            raise ShadowWorkerInitError(CODE_PROGRAM_MISMATCH, "scope mismatch")
        # 冻结运行时构造（只读快照；不读当前 workspace 源码/不 publish）
        if self.base_runtime_factory is not None:
            runtime, resolver = self.base_runtime_factory(ref, cfg)
        else:
            from dragon_quant.review_account.strategy.runtime import (
                FrozenRuntimeProvider,
            )
            provider = FrozenRuntimeProvider(
                cfg,
                factor_reader_factory=(self.factor_reader_factory
                                       or _readonly_factor_reader_factory))
            try:
                runtime = provider.build(ref, fresh=True)
                resolver = provider.resolve
            except Exception as exc:  # noqa: BLE001
                raise ShadowWorkerInitError(
                    "strategy_runtime_error", f"{type(exc).__name__}: {exc}") from exc
            self.provider = provider
        # 能力校验
        descriptor = getattr(runtime, "descriptor", None)
        if descriptor is not None:
            entrypoint = str(getattr(descriptor, "entrypoint", "") or "")
            requirements = list(getattr(descriptor, "data_requirements", None) or [])
            if entrypoint != "create_strategy":
                raise ShadowWorkerInitError("capability_missing", "entrypoint")
            if "1d" not in requirements or "5m" not in requirements:
                raise ShadowWorkerInitError("capability_missing", "data_requirements")
        instance = getattr(runtime, "instance", runtime)
        if not all(callable(getattr(instance, name, None))
                   for name in ("evaluate_entry", "evaluate_exit")):
            raise ShadowWorkerInitError("capability_missing", "evaluate methods")
        str_id = str(getattr(runtime, "strategy_id", ""))
        if str_id != "user:astra_with_data":
            raise ShadowWorkerInitError(CODE_TARGET_MISMATCH, "runtime strategy_id")
        ref_match = getattr(runtime, "strategy_ref", {}) or {}
        if str(ref_match.get("params_hash") or "") != str(ref.get("params_hash") or ""):
            raise ShadowWorkerInitError(CODE_PROGRAM_MISMATCH, "runtime ref mismatch")
        self.runtime = runtime
        self.resolver = resolver
        self.payload = dict(payload)
        self.cfg = cfg
        self.runtime_ref = dict(ref)
        # 只读行情补读器（不联网/不写 cache/不触 broker）
        if self.market_factory is not None:
            self.market = self.market_factory(account_key, self.data_dir)
        else:
            from dragon_quant.sim_trade.astra_shadow.market import ShadowMarketReader
            self.market = ShadowMarketReader(
                account_key=account_key, data_dir=self.data_dir)
        from dragon_quant.sim_trade.astra_shadow.accounts import ShadowAccountRunner
        self.runner = ShadowAccountRunner(
            cfg=cfg, base_runtime=runtime, runtime_resolver=resolver,
            scope_id=scope_id, account_key=account_key,
            run_id=str(payload.get("run_id") or ""),
            source=str(payload.get("source") or "worker"),
            market=self.market,
            target_identity_digest=str(result["target_identity_digest"]),
            program_identity_digest=expected_program,
            target_identity_json={
                "strategy_id": result.get("strategy_id"),
                "files_sha": result.get("files_sha"),
                "params": result.get("params"),
                "params_hash": result.get("params_hash"),
            },
            effective_cfg_digest=str(result["effective_cfg_digest"]))
        return {"scope_id": scope_id,
                "target_identity_digest": result["target_identity_digest"],
                "program_identity_digest": expected_program}

    def _open_store(self):
        if self.store is not None:
            return self.store
        account_key = str(self.payload.get("account_key") or "")
        factory = self.store_factory
        if factory is not None:
            self.store = factory(account_key=account_key, data_dir=self.data_dir)
        else:
            from dragon_quant.sim_trade.astra_shadow.store import ShadowStore
            self.store = ShadowStore.open(account_key=account_key,
                                          data_dir=self.data_dir)
        return self.store

    def handle_frame(self, frame: dict) -> dict:
        if not self.initialized or self.runner is None:
            return {"type": "ack", "kind": "frame", "ok": False,
                    "frame_id": frame.get("frame_id") if isinstance(frame, dict) else None,
                    "error_code": "not_initialized"}
        if not isinstance(frame, dict):
            return {"type": "ack", "kind": "frame", "ok": False,
                    "error_code": "invalid_frame"}
        frame_id = frame.get("frame_id")
        if str(frame.get("scope_id") or "") != str(self.payload.get("scope_id") or ""):
            self._fail("frame_scope_mismatch")
            return {"type": "ack", "kind": "frame", "ok": False,
                    "frame_id": frame_id, "error_code": "frame_scope_mismatch"}
        if str(frame.get("program_identity_digest") or "") != str(
                self.payload.get("program_identity_digest") or ""):
            self._fail("frame_program_mismatch")
            return {"type": "ack", "kind": "frame", "ok": False,
                    "frame_id": frame_id, "error_code": "frame_program_mismatch"}
        try:
            store = self._open_store()
        except Exception as exc:  # noqa: BLE001
            self._fail("ledger_store_failed")
            return {"type": "ack", "kind": "frame", "ok": False,
                    "frame_id": frame_id, "error_code": "ledger_store_failed",
                    "message": f"{type(exc).__name__}: {exc}"[:200]}
        snapshot = self.runner.snapshot_state()
        try:
            with store.transaction():
                status, info = store.classify_frame(frame)
                if status == "duplicate":
                    store.mark_duplicate(str(frame_id))
                    return {"type": "ack", "kind": "frame", "ok": True,
                            "frame_id": frame_id, "status": "duplicate"}
                if status == "conflict":
                    store.insert_degradation(
                        scope_id=str(frame.get("scope_id") or ""),
                        run_id=str(frame.get("run_id") or ""),
                        trade_date=str(frame.get("trade_date") or ""),
                        as_of_ms=int(frame.get("as_of_ms") or 0),
                        account_id="", stage="frame", code="",
                        reason_code="frame_conflict",
                        valid_sample_effect=True,
                        detail={"existing_frame_id": info.get("frame_id"),
                                "incoming_frame_id": frame_id})
                    self._fail("frame_conflict")
                    return {"type": "ack", "kind": "frame", "ok": True,
                            "frame_id": frame_id, "status": "conflict",
                            "degraded_reasons": ["frame_conflict"]}
                if status == "stale":
                    store.insert_frame(
                        frame, status="stale", valid_sample=False,
                        pool_state="unavailable", pool_complete=False,
                        degraded=["frame_stale"])
                    store.insert_degradation(
                        scope_id=str(frame.get("scope_id") or ""),
                        run_id=str(frame.get("run_id") or ""),
                        trade_date=str(frame.get("trade_date") or ""),
                        as_of_ms=int(frame.get("as_of_ms") or 0),
                        account_id="", stage="frame", code="",
                        reason_code="frame_stale",
                        valid_sample_effect=True, detail=info)
                    self._fail("frame_stale")
                    return {"type": "ack", "kind": "frame", "ok": True,
                            "frame_id": frame_id, "status": "stale",
                            "degraded_reasons": ["frame_stale"]}
                summary = self.runner.process_frame(frame, store)
                self.frames_processed += 1
                degraded = list(summary.get("degradations") or [])
                return {"type": "ack", "kind": "frame", "ok": True,
                        "frame_id": frame_id, "status": "applied",
                        "valid_sample": summary.get("valid_sample"),
                        "pool_state": summary.get("pool_state"),
                        "degraded_reasons": self.degraded_reasons + degraded}
        except Exception as exc:  # noqa: BLE001
            # 事务已回滚：恢复 runner 内存到帧前快照，禁止旧状态在后续帧/关闭时落库
            self.runner.restore_state(snapshot)
            exc_module = str(getattr(type(exc), "__module__", "") or "").lower()
            code = "ledger_store_failed" if "sqlite" in exc_module \
                or "sqlite" in type(exc).__name__.lower() \
                or "store" in type(exc).__name__.lower() else (
                    f"worker_frame_error:{type(exc).__name__}")
            self._fail(code)
            recorded = False
            try:
                with store.transaction():
                    store.insert_degradation(
                        scope_id=str(frame.get("scope_id") or ""),
                        run_id=str(frame.get("run_id") or ""),
                        trade_date=str(frame.get("trade_date") or ""),
                        as_of_ms=int(frame.get("as_of_ms") or 0),
                        account_id="", stage="frame", code="",
                        reason_code=code, valid_sample_effect=True,
                        detail={"error": f"{type(exc).__name__}: {exc}"[:200]})
                recorded = True
            except Exception:  # noqa: BLE001
                recorded = False
            if not recorded:
                # 存储不可用：丢弃当前连接，后续帧/重启从 SQLite 恢复
                try:
                    store.close()
                except Exception:  # noqa: BLE001
                    pass
                self.store = None
            return {"type": "ack", "kind": "frame", "ok": False,
                    "frame_id": frame_id, "error_code": code,
                    "message": f"{type(exc).__name__}: {exc}"[:200]}

    def handle_close(self, payload: dict) -> dict:
        reason = str((payload or {}).get("reason") or "observer_closed")
        ok = True
        error_code = ""
        if self.store is not None and self.runner is not None:
            snap = self.runner.snapshot_state()
            try:
                with self.store.transaction():
                    self.runner.finalize_close(
                        self.store, reason=reason,
                        last_as_of_ms=self.runner._last_applied_as_of)
            except Exception as exc:  # noqa: BLE001
                self.runner.restore_state(snap)
                ok = False
                error_code = f"close_finalize_error:{type(exc).__name__}"
                self._fail(error_code)
        if self.store is not None:
            try:
                self.store.close()
            except Exception:  # noqa: BLE001
                pass
        return {"type": "ack", "kind": "close", "ok": ok,
                "error_code": error_code,
                "last_error_code": self.last_error_code,
                "degraded_reasons": list(self.degraded_reasons),
                "frames_processed": self.frames_processed}


def execute(*, stdin=None, stdout=None,
            base_runtime_factory: Optional[Callable] = None,
            market_factory: Optional[Callable] = None,
            store_factory: Optional[Callable] = None,
            data_dir: Optional[str] = None,
            max_messages: Optional[int] = None) -> int:
    """worker 主循环；测试可注入运行时/行情/存储工厂。"""
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    worker = ShadowWorker(
        base_runtime_factory=base_runtime_factory,
        market_factory=market_factory,
        store_factory=store_factory,
        data_dir=data_dir)
    count = 0
    for raw in inp:
        line = str(raw).strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:  # noqa: BLE001
            ack = {"type": "ack", "kind": "unknown", "ok": False,
                   "error_code": "invalid_json"}
        else:
            msg_type = str((msg or {}).get("type") or "")
            if msg_type == "init":
                ack = worker.handle_init(msg)
            elif msg_type == "frame":
                ack = worker.handle_frame(msg)
            elif msg_type == "close":
                ack = worker.handle_close(msg)
                out.write(json.dumps(ack, ensure_ascii=False) + "\n")
                out.flush()
                return 0 if ack.get("ok") else 1
            elif msg_type == "ping":
                ack = {"type": "pong", "ok": True,
                       "frames_processed": worker.frames_processed}
            elif msg_type == "health":
                ack = {"type": "health", "ok": True,
                       "degraded_reasons": list(worker.degraded_reasons),
                       "last_error_code": worker.last_error_code}
            else:
                ack = {"type": "ack", "kind": msg_type or "unknown",
                       "ok": False, "error_code": "unknown_message"}
        out.write(json.dumps(json_safe(ack), ensure_ascii=False) + "\n")
        out.flush()
        count += 1
        if max_messages is not None and count >= max_messages:
            break
    return 0


def main() -> int:
    return execute()


if __name__ == "__main__":
    sys.exit(main())
