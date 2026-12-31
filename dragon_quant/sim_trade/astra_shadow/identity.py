"""固定冻结 A 的身份/参数/摘要与配置错误预检（只读，零副作用）。

两类失败严格区分：
* 配置错误（本模块）：请求的 selection/源码指纹/参数不是固定 A，或已有
  活跃进程开关/身份不一致 → 启动前明确拒绝；
* 影子设施故障（observer/worker）：不阻塞 A，仅降级影子并明确 A-only。
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Optional

from dragon_quant.sim_trade.astra_shadow import (
    ASTRA_SHADOW_SCHEMA_VERSION,
    SHADOW_ACCOUNTS,
    SHADOW_PROGRAM_VERSION,
)

ASTRA_STRATEGY_ID = "user:astra_with_data"
ASTRA_SOURCE = "user"
ASTRA_STRATEGY_PY_REL = "strategies/astra_with_data/strategy.py"
ASTRA_STRATEGY_JSON_REL = "strategies/astra_with_data/strategy.json"
ASTRA_STRATEGY_PY_SHA256 = (
    "378bb69acabc6d115f36e5c3aec3ad3b4d2f8b37a84e96f551e2a33cd73dbe53")
ASTRA_STRATEGY_JSON_SHA256 = (
    "b6657045d64a80f269b1ae9daacd63840a16699cd901ea891be6f2512617e4fa")

# 固定 A 基线参数（7 项 descriptor 参数；任何覆盖/缺失均为参数不匹配）
ASTRA_DEFAULT_PARAMS = {
    "require_rising_ma5": True,
    "min_score": 50.0,
    "max_open_gap": 7.0,
    "stop_loss_pct": -5.0,
    "take_profit_pct": 12.0,
    "max_hold_days": 5,
    "max_positions": 5,
}
ASTRA_PARAMS_HASH = (
    "5e4c90764a5b1ce600b1b940d5c48be1f789c0a268262229aaf66a39c08317db")

ASTRA_EXPECTED_FILES = {
    ASTRA_STRATEGY_PY_REL: ASTRA_STRATEGY_PY_SHA256,
    ASTRA_STRATEGY_JSON_REL: ASTRA_STRATEGY_JSON_SHA256,
}

VARIANT_RULE_VERSIONS = {
    "virtual_a": "a-v2",
    "h_plus": "hplus-v1",
    "s": "s-v1",
    "r": "r-v1",
}
SHADOW_SDK_VERSION = 1

# 明确配置错误码
CODE_TARGET_MISMATCH = "astra_shadow_target_mismatch"
CODE_SOURCE_SHA_MISMATCH = "astra_shadow_source_sha_mismatch"
CODE_PARAMS_MISMATCH = "astra_shadow_params_mismatch"
CODE_SNAPSHOT_INVALID = "astra_shadow_snapshot_invalid"
CODE_SNAPSHOT_INCOMPATIBLE = "astra_shadow_snapshot_incompatible"
CODE_SOURCE_UNVERIFIABLE = "astra_shadow_source_unverifiable"
CODE_SHADOW_MISMATCH = "shadow_mismatch"
CODE_SHADOW_CHECK_INELIGIBLE = "shadow_check_ineligible"
CODE_PROGRAM_MISMATCH = "astra_shadow_program_mismatch"


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _toolkit_version() -> str:
    try:
        from dragon_quant._version import __version__
        return str(__version__)
    except Exception:  # pragma: no cover
        return "unknown"


def _sdk_version() -> int:
    try:
        from dragon_quant.strategy_sdk import SDK_VERSION
        return int(SDK_VERSION)
    except Exception:  # pragma: no cover
        return 1


def _selection_summary(selection: Any) -> dict:
    if selection is None:
        return {}
    if isinstance(selection, dict):
        descriptor = selection.get("descriptor") or {}
        params = selection.get("parameters")
        if not isinstance(params, dict):
            params = {}
        source = selection.get("source")
        if not source and isinstance(descriptor, dict):
            source = descriptor.get("source", "")
        return {
            "strategy_id": str(selection.get("strategy_id") or ""),
            "source": str(source or ""),
            "parameters": dict(params),
            "workspace": (selection.get("workspace") or selection.get("workspace_root")),
        }
    descriptor = getattr(selection, "descriptor", None)
    params = getattr(selection, "parameters", None)
    workspace_obj = getattr(selection, "workspace", None)
    root = None
    if workspace_obj is not None:
        if isinstance(workspace_obj, (str, Path)):
            root = workspace_obj
        else:
            root = getattr(workspace_obj, "root", workspace_obj)
    return {
        "strategy_id": str(getattr(selection, "strategy_id", "") or ""),
        "source": str(getattr(descriptor, "source", "") or ""),
        "parameters": dict(params) if isinstance(params, dict) else {},
        "workspace": str(root) if root else "",
    }


def _normalize_params(raw: Any) -> Optional[dict]:
    """把参数归一到固定 A 基线；缺失/多余/类型不符/数值不等返回 None。"""
    if not isinstance(raw, dict):
        return None
    if set(raw.keys()) != set(ASTRA_DEFAULT_PARAMS.keys()):
        return None
    out: dict = {}
    for key, default in ASTRA_DEFAULT_PARAMS.items():
        value = raw.get(key)
        if isinstance(default, bool):
            if not isinstance(value, bool) or value != default:
                return None
            out[key] = value
        elif isinstance(default, int):
            if isinstance(value, bool) or not isinstance(value, int):
                return None
            if value != default:
                return None
            out[key] = int(value)
        elif isinstance(default, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            number = float(value)
            if not math.isfinite(number) or number != default:
                return None
            out[key] = float(number)
    return out


def files_sha_digest(files: dict) -> str:
    return sha256_text(canonical_json(dict(sorted((files or {}).items()))))


def target_identity_digest(*, files: dict, params: dict) -> str:
    payload = {
        "strategy_id": ASTRA_STRATEGY_ID,
        "files_sha": files_sha_digest(files),
        "params": params,
        "params_hash": ASTRA_PARAMS_HASH,
        "sdk_version": _sdk_version(),
        "toolkit_version": _toolkit_version(),
        "schema_version": SHADOW_SDK_VERSION,
    }
    return sha256_text(canonical_json(payload))


def effective_shadow_cfg(cfg: Any) -> dict:
    """A 当前 StrategyConfig 的脱敏 canonical dict（initial_cash 归一 100000）。"""
    if cfg is None:
        return {}
    if isinstance(cfg, dict):
        data = dict(cfg)
    elif hasattr(cfg, "to_json_dict"):
        data = dict(cfg.to_json_dict())
    else:
        data = {}
    data["initial_cash"] = 100000.0
    return data


def effective_cfg_digest(cfg: Any) -> str:
    return sha256_text(canonical_json(effective_shadow_cfg(cfg)))


def program_identity_digest(*, target_digest: str, cfg_digest: str) -> str:
    payload = {
        "shadow_schema_version": ASTRA_SHADOW_SCHEMA_VERSION,
        "shadow_program_version": SHADOW_PROGRAM_VERSION,
        "target_identity_digest": target_digest,
        "effective_shadow_cfg_digest": cfg_digest,
        "variant_rule_versions": dict(VARIANT_RULE_VERSIONS),
    }
    return sha256_text(canonical_json(payload))


def scope_id_for(program_digest: str) -> str:
    return "scope_" + str(program_digest or "")[:24]


def _result(*, ok: bool, code: str, reason: str, info: Optional[dict] = None) -> dict:
    data = {
        "ok": bool(ok),
        "eligible": bool(ok),
        "code": str(code or ""),
        "reason": str(reason or ""),
        "strategy_id": ASTRA_STRATEGY_ID,
        "files_sha": {},
        "params": {},
        "params_hash": "",
        "target_identity_digest": "",
        "effective_cfg_digest": "",
        "program_identity_digest": "",
        "scope_id": "",
    }
    if info:
        data.update(info)
    return data


def _verify_current_workspace_files(summary: dict) -> tuple[Optional[dict], str, str]:
    """只读校验当前 workspace 源码文件 SHA（不发布快照/不导入用户代码）。"""
    workspace = summary.get("workspace")
    if not workspace:
        return None, CODE_SOURCE_UNVERIFIABLE, "workspace 缺失"
    try:
        from dragon_quant.workspace import snapshots
        from dragon_quant.workspace.catalog import find_descriptor
        from dragon_quant.workspace.config import load_workspace

        config = load_workspace(Path(str(workspace)))
        descriptor = find_descriptor(config, ASTRA_STRATEGY_ID)
        files = snapshots.collect_snapshot_files(config, descriptor)
    except Exception as exc:  # noqa: BLE001
        return None, CODE_SOURCE_UNVERIFIABLE, f"workspace 源码不可读取：{type(exc).__name__}"
    if not isinstance(files, dict) or not files:
        return None, CODE_SOURCE_UNVERIFIABLE, "workspace 源码文件缺失"
    unexpected = sorted(set(files) - set(ASTRA_EXPECTED_FILES))
    if unexpected:
        return None, CODE_SOURCE_SHA_MISMATCH, (
            "冻结 A 不得夹带未审阅 helpers/factors：" + ",".join(unexpected[:5]))
    if set(files) != set(ASTRA_EXPECTED_FILES):
        missing = sorted(set(ASTRA_EXPECTED_FILES) - set(files))
        return None, CODE_SOURCE_SHA_MISMATCH, "缺少固定 A 文件：" + ",".join(missing)
    for rel, expected in ASTRA_EXPECTED_FILES.items():
        if files.get(rel) != expected:
            return None, CODE_SOURCE_SHA_MISMATCH, f"固定 A 源码指纹不匹配：{rel}"
    return dict(files), "", ""


def _verify_frozen_ref(ref: dict) -> tuple[Optional[dict], str, str]:
    """校验冻结引用/已发布快照（只读，不写 workspace/snapshot）。"""
    if not isinstance(ref, dict) or not ref:
        return None, CODE_SNAPSHOT_INVALID, "缺少冻结策略引用"
    if str(ref.get("strategy_id") or "") != ASTRA_STRATEGY_ID:
        return None, CODE_TARGET_MISMATCH, "冻结引用策略不是固定 A"
    files_decl = ref.get("files")
    if not isinstance(files_decl, dict) or not files_decl:
        return None, CODE_SNAPSHOT_INVALID, "冻结引用缺少文件哈希"
    if set(files_decl) != set(ASTRA_EXPECTED_FILES):
        return None, CODE_SOURCE_SHA_MISMATCH, "冻结引用夹带未审阅文件或缺少固定文件"
    for rel, expected in ASTRA_EXPECTED_FILES.items():
        if files_decl.get(rel) != expected:
            return None, CODE_SOURCE_SHA_MISMATCH, f"冻结引用源码指纹不匹配：{rel}"
    workspace = str(ref.get("workspace") or "")
    snapshot_id = str(ref.get("snapshot_id") or "")
    if not workspace or not snapshot_id:
        return None, CODE_SNAPSHOT_INVALID, "冻结引用缺少 workspace/snapshot_id"
    try:
        from dragon_quant.workspace import snapshots
        from dragon_quant.workspace.config import WorkspaceConfig

        probe = WorkspaceConfig(root=Path(workspace),
                                workspace_id=str(ref.get("workspace_id") or ""),
                                revision=1)
        manifest = snapshots.read_snapshot(probe, snapshot_id)
        compatible, reason = snapshots.snapshot_compatible(manifest)
        if not compatible:
            return None, CODE_SNAPSHOT_INCOMPATIBLE, reason
        verified = snapshots.verify_snapshot(probe, snapshot_id)
        if not verified.get("ok"):
            return None, CODE_SNAPSHOT_INVALID, "冻结快照文件哈希不一致/损坏"
        files = manifest.get("files")
        if not isinstance(files, dict):
            return None, CODE_SNAPSHOT_INVALID, "冻结快照 manifest 缺少 files"
    except Exception as exc:  # noqa: BLE001
        return None, CODE_SNAPSHOT_INVALID, f"冻结快照缺失/损坏：{type(exc).__name__}"
    if set(files) != set(ASTRA_EXPECTED_FILES):
        return None, CODE_SOURCE_SHA_MISMATCH, "冻结快照夹带未审阅文件或缺少固定文件"
    for rel, expected in ASTRA_EXPECTED_FILES.items():
        if files.get(rel) != expected:
            return None, CODE_SOURCE_SHA_MISMATCH, f"冻结快照源码指纹不匹配：{rel}"
    if str(manifest.get("strategy_id") or "") != ASTRA_STRATEGY_ID:
        return None, CODE_TARGET_MISMATCH, "冻结快照策略不是固定 A"
    return dict(files), "", ""


def verify_astra_target(selection: Any = None, strategy_ref: Optional[dict] = None,
                        cfg: Any = None, strategy_params: Optional[dict] = None) -> dict:
    """只读验证目标是否为固定冻结 A（配置预检/worker check/check 共用）。

    优先使用 ``strategy_ref``（冻结 worker/运行期校验），否则读取 ``selection``
    当前 workspace 源码文件 SHA。参数始终必须等于固定 A 默认 7 参数。
    """
    summary = _selection_summary(selection) if selection is not None else {}
    strategy_id = str(summary.get("strategy_id") or "")
    source = str(summary.get("source") or "")
    if strategy_ref and isinstance(strategy_ref, dict):
        strategy_id = strategy_id or str(strategy_ref.get("strategy_id") or "")
    if strategy_id != ASTRA_STRATEGY_ID:
        return _result(ok=False, code=CODE_TARGET_MISMATCH,
                       reason=f"请求的策略不是固定 A（{ASTRA_STRATEGY_ID}）")
    if selection is not None and source not in ("", ASTRA_SOURCE):
        return _result(ok=False, code=CODE_TARGET_MISMATCH,
                       reason="请求的策略来源不是用户 workspace 策略")
    if selection is None and not strategy_ref:
        return _result(ok=False, code=CODE_TARGET_MISMATCH,
                       reason="缺少策略选择/冻结引用")
    # 参数：selection.parameters 必须严格等于固定默认 7 参数
    raw_params = summary.get("parameters") if selection is not None else None
    if raw_params is None and strategy_ref:
        raw_params = strategy_ref.get("params")
    if strategy_ref and isinstance(strategy_ref.get("params"), dict) \
            and selection is not None:
        # 冻结引用参数优先校验（必须与 selection 一致）
        ref_params = _normalize_params(strategy_ref.get("params"))
        if ref_params is None:
            return _result(ok=False, code=CODE_PARAMS_MISMATCH,
                           reason="冻结引用参数不是固定 A 基线参数")
    params = _normalize_params(raw_params)
    if params is None:
        return _result(ok=False, code=CODE_PARAMS_MISMATCH,
                       reason="参数不是固定 A 基线参数（禁止覆盖/缺失）")
    if strategy_ref and isinstance(strategy_ref.get("params_hash"), str) \
            and strategy_ref.get("params_hash") \
            and strategy_ref.get("params_hash") != ASTRA_PARAMS_HASH:
        return _result(ok=False, code=CODE_PARAMS_MISMATCH,
                       reason="冻结引用 params_hash 不是固定 A 基线")
    if strategy_ref and isinstance(strategy_ref.get("params_hash"), str) \
            and strategy_ref.get("params_hash") != ASTRA_PARAMS_HASH:
        return _result(ok=False, code=CODE_PARAMS_MISMATCH,
                       reason="冻结引用 params_hash 缺失或不匹配")
    if strategy_ref and strategy_ref.get("params") is not None:
        ref_params = _normalize_params(strategy_ref.get("params"))
        if ref_params is None or ref_params != params:
            return _result(ok=False, code=CODE_PARAMS_MISMATCH,
                           reason="冻结引用参数与固定 A 参数不一致")
    # 源码文件
    if strategy_ref:
        files, code, reason = _verify_frozen_ref(strategy_ref)
    else:
        files, code, reason = _verify_current_workspace_files(summary)
    if files is None:
        return _result(ok=False, code=code, reason=reason)
    target_digest = target_identity_digest(files=files, params=params)
    cfg_digest = effective_cfg_digest(cfg) if cfg is not None else ""
    program_digest = (program_identity_digest(target_digest=target_digest,
                                              cfg_digest=cfg_digest)
                      if cfg_digest else "")
    return _result(
        ok=True, code="", reason="", info={
            "files_sha": files,
            "params": params,
            "params_hash": ASTRA_PARAMS_HASH,
            "target_identity_digest": target_digest,
            "effective_cfg_digest": cfg_digest,
            "program_identity_digest": program_digest,
            "scope_id": scope_id_for(program_digest) if program_digest else "",
        })


def validate_shadow_request(selection: Any = None, strategy_ref: Optional[dict] = None,
                            cfg: Any = None,
                            strategy_params: Optional[dict] = None) -> dict:
    """配置错误预检（只读）：返回 ``{ok, code, reason, ...}``，不抛异常。"""
    try:
        return verify_astra_target(selection, strategy_ref=strategy_ref, cfg=cfg,
                                   strategy_params=strategy_params)
    except Exception as exc:  # noqa: BLE001
        return _result(ok=False, code=CODE_SOURCE_UNVERIFIABLE,
                       reason=f"预检异常：{type(exc).__name__}: {exc}")
