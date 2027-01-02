"""模拟交易有效策略身份与参数指纹（本地策略 ID ≠ 掘金策略 ID）。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from dragon_quant.workspace.account_defaults import account_defaults_of


BUILTIN_DEFAULT_ID = "builtin:bs_optimized"


def _normalize_value(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key in sorted(value, key=lambda item: str(item)):
            item = value[key]
            if item is None:
                continue
            out[str(key)] = _normalize_value(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _normalize_workspace_path(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text


def _selection_summary(selection: Any) -> dict:
    """把 StrategySelection 对象与 selection.to_dict() 归一为同一语义结构。

    忽略展示字段（label）、workspace revision 与值为 None 的可选字段，避免仅
    因对象/dict 形态不同产生假身份差异。
    """
    if selection is None:
        return {}
    if isinstance(selection, dict):
        raw = selection
        strategy_id = str(raw.get("strategy_id") or "")
        source = str(raw.get("source") or "")
        parameters = raw.get("parameters") if isinstance(
            raw.get("parameters"), dict) else {}
        workspace = _normalize_workspace_path(raw.get("workspace"))
        workspace_id = str(raw.get("workspace_id") or "")
    else:
        strategy_id = str(getattr(selection, "strategy_id", "") or "")
        descriptor = getattr(selection, "descriptor", None)
        source = str(getattr(descriptor, "source", "") or "")
        parameters = getattr(selection, "parameters", None)
        parameters = parameters if isinstance(parameters, dict) else {}
        workspace_obj = getattr(selection, "workspace", None)
        workspace = _normalize_workspace_path(
            getattr(workspace_obj, "root", "") if workspace_obj is not None else "")
        workspace_id = str(getattr(workspace_obj, "workspace_id", "") or "")
    if not source and strategy_id:
        if strategy_id.startswith("builtin:"):
            source = "builtin"
        elif strategy_id.startswith("user:"):
            source = "user"
    return {
        "strategy_id": strategy_id,
        "source": source,
        "workspace": workspace,
        "workspace_id": workspace_id,
        "parameters": _normalize_value(parameters),
    }


def resolve_sim_selection(workspace: str | None = None,
                          strategy: str | None = None):
    """按 CLI/worker/check 共用的当前有效选择解析（只读，不构造 provider）。"""
    from dragon_quant.workspace.config import resolve_workspace_path

    looks_like_id = bool(strategy and ":" in strategy)
    if not (workspace or looks_like_id
            or resolve_workspace_path(None) is not None):
        return None
    from dragon_quant.workspace.main import resolve_selection

    return resolve_selection(explicit_workspace=workspace,
                             explicit_strategy_id=strategy)


def _raw_selection_parameters(selection: Any) -> dict:
    if selection is None:
        return {}
    if isinstance(selection, dict):
        params = selection.get("parameters")
        return dict(params) if isinstance(params, dict) else {}
    params = getattr(selection, "parameters", None)
    return dict(params) if isinstance(params, dict) else {}


def strategy_source_identity(selection: Any = None) -> dict:
    """只读计算 user 策略当前源码快照身份（不创建快照/不导入用户代码）。

    复用 workspace 既有只读摘要函数：``collect_snapshot_files`` /
    ``compute_snapshot_id``；失败明确返回 ``verifiable=False``，不伪造一致。
    """
    summary = _selection_summary(selection)
    local_id = str(summary.get("strategy_id") or "")
    source = str(summary.get("source") or "")
    if not source:
        source = "user" if local_id.startswith("user:") else "builtin"
    if source == "builtin":
        return {"source_kind": "builtin", "verifiable": True,
                "source_snapshot_id": "", "source_files_hash": "",
                "reason": ""}
    if source != "user" or not local_id:
        return {"source_kind": source or "unknown", "verifiable": False,
                "source_snapshot_id": "", "source_files_hash": "",
                "reason": "source_identity_unavailable"}
    try:
        from dragon_quant.workspace import snapshots
        from dragon_quant.workspace.catalog import find_descriptor
        from dragon_quant.workspace.config import load_workspace

        workspace_obj = (getattr(selection, "workspace", None)
                         if not isinstance(selection, dict) else None)
        if workspace_obj is not None and hasattr(workspace_obj, "root"):
            config = workspace_obj
        else:
            root = str(summary.get("workspace") or "").strip()
            if not root:
                raise ValueError("workspace path missing")
            config = load_workspace(root)
        descriptor = find_descriptor(config, local_id)
        files = snapshots.collect_snapshot_files(config, descriptor)
        if not files:
            return {"source_kind": "user", "verifiable": False,
                    "source_snapshot_id": "", "source_files_hash": "",
                    "reason": "source_files_missing"}
        raw_params = _raw_selection_parameters(selection)
        files_hash = hashlib.sha256(
            snapshots.canonical_json(files).encode("utf-8")).hexdigest()[:16]
        snapshot_id = snapshots.compute_snapshot_id(files, raw_params)
        return {"source_kind": "user", "verifiable": True,
                "source_snapshot_id": snapshot_id,
                "source_files_hash": files_hash, "reason": ""}
    except Exception:  # noqa: BLE001
        return {"source_kind": "user", "verifiable": False,
                "source_snapshot_id": "", "source_files_hash": "",
                "reason": "source_identity_unavailable"}


def verify_user_source_snapshot(selection: Any, snapshot_id: str) -> tuple[bool, str]:
    """只读校验运行时冻结快照仍存在且文件哈希未损坏（不创建/不导入）。"""
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        return False, "snapshot_missing"
    summary = _selection_summary(selection)
    try:
        from dragon_quant.workspace import snapshots
        from dragon_quant.workspace.config import load_workspace

        workspace_obj = (getattr(selection, "workspace", None)
                         if not isinstance(selection, dict) else None)
        if workspace_obj is not None and hasattr(workspace_obj, "root"):
            config = workspace_obj
        else:
            root = str(summary.get("workspace") or "").strip()
            if not root:
                return False, "workspace_missing"
            config = load_workspace(root)
        verified = snapshots.verify_snapshot(config, snapshot_id)
        manifest_id = str((verified.get("manifest") or {}).get(
            "snapshot_id") or "")
        if not verified.get("ok") or (manifest_id and manifest_id != snapshot_id):
            return False, "snapshot_unverifiable"
        return True, ""
    except Exception:  # noqa: BLE001
        return False, "snapshot_unverifiable"


def strategy_identity(selection: Any = None,
                      strategy_params: dict | None = None) -> dict:
    """返回 ``{local_strategy_id, strategy_params_hash, selection}``。

    - 对象与 ``to_dict()`` 归一为同一结构；label/revision/None 不参与身份。
    - 内建策略身份 = 本地策略 ID + 与回测共享的实际生效 ``StrategyConfig``
      （显式/默认/选择参数只要有效结果相同指纹就一致）；用户策略额外包含
      workspace 与规范化用户参数。
    - 无法用 StrategyConfig 解析时退化为规范化原始身份哈希，仍保持对象/dict一致。
    """
    summary = _selection_summary(selection)
    local_id = str(summary.get("strategy_id") or "")
    source = str(summary.get("source") or "")
    if not source:
        source = "user" if local_id.startswith("user:") else "builtin"
    selection_params = summary.get("parameters") or {}
    cleaned_strategy_params = _normalize_value(strategy_params or {})
    try:
        from dragon_quant.review_account.live_trade.live_engine import (
            build_live_config,
        )
        normalized_selection = SimpleNamespace(
            descriptor=SimpleNamespace(
                source=source,
                account_defaults=account_defaults_of(selection),
            ),
            parameters=(dict(selection_params)
                        if isinstance(selection_params, dict) else {}),
        )
        cfg = build_live_config("v2", cleaned_strategy_params or {},
                                normalized_selection)
        payload = cfg.to_json_dict()
        if not local_id:
            local_id = str(payload.get("strategy_name") or BUILTIN_DEFAULT_ID)
        if source == "builtin":
            canonical_obj = {
                "strategy_id": local_id,
                "source": "builtin",
                "config": payload,
            }
        else:
            canonical_obj = {
                "strategy_id": local_id,
                "source": source or "user",
                "workspace": summary.get("workspace") or "",
                "workspace_id": summary.get("workspace_id") or "",
                "parameters": selection_params,
                "config": payload,
            }
    except Exception:  # noqa: BLE001
        if not local_id:
            try:
                from dragon_quant.workspace.config import BUILTIN_STRATEGY_ID
                local_id = BUILTIN_STRATEGY_ID
            except Exception:  # noqa: BLE001
                local_id = BUILTIN_DEFAULT_ID
        canonical_obj = {
            "strategy_id": local_id,
            "source": source,
            "selection": summary,
            "strategy_params": cleaned_strategy_params,
        }
    canonical = json.dumps(
        canonical_obj, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return {"local_strategy_id": local_id, "strategy_params_hash": digest,
            "selection": summary,
            "source_identity": strategy_source_identity(selection)}
