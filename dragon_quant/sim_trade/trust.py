"""仿真账户证据校验（fail-closed）与本地确认绑定授权。

可信 SDK 渠道证据（``gm_account_channel`` + ``Type_Simulate``）仍是唯一能证明
仿真类型的证据来源；SDK 明确返回已知限制结构
（``sdk_no_trusted_channel_type_api``）时，仅允许由操作者显式写入本地配置并
与生效账户/掘金策略 ID/终端地址精确匹配的确认绑定放行。授权与证据分开表达：
``simulation_ok`` 表示允许交易，``simulation_evidence.verified`` 仍如实反映
SDK 证据是否已验证。任何缺失、畸形、其他账号、实盘或未知结构都 fail-closed；
公开摘要只回稳定状态/原因码，不泄露异常原文或任意输入字符串。
"""

from __future__ import annotations

from typing import Any

SIMULATION_EVIDENCE_SCHEMA = 1
TRUSTED_SIMULATION_SOURCES = frozenset({"gm_account_channel"})
KNOWN_SDK_UNVERIFIED_REASON = "sdk_no_trusted_channel_type_api"
BINDING_KEYS = ("account_id", "strategy_id", "endpoint")
SIMULATION_BLOCK_REASONS = frozenset({
    "simulation_evidence_missing",
    "simulation_evidence_invalid",
    "simulation_evidence_unverified",
    "simulation_evidence_account_mismatch",
    "simulation_account_missing",
    "simulation_account_live",
    "simulation_channel_unverified",
})


def _account_anchor(account_id: Any) -> str:
    if not isinstance(account_id, str):
        return ""
    return account_id.strip()


def _known_unverified_evidence(evidence: Any, account_id: str) -> bool:
    """严格的 SDK 已知未验证结构（不得作为通用降级入口）。"""
    if not isinstance(evidence, dict):
        return False
    if set(evidence.keys()) != {
            "schema", "account_id", "source", "account_type",
            "channel_type", "channel_id", "reason"}:
        return False
    anchor = _account_anchor(account_id)
    if not anchor:
        return False
    if evidence.get("schema") != SIMULATION_EVIDENCE_SCHEMA:
        return False
    account = evidence.get("account_id")
    if not isinstance(account, str) or account.strip() != anchor:
        return False
    if evidence.get("source") != "unverified":
        return False
    if evidence.get("account_type") != "unverified":
        return False
    if evidence.get("channel_type") != "unknown":
        return False
    channel_id = evidence.get("channel_id")
    if not isinstance(channel_id, str) or channel_id.strip():
        return False
    return evidence.get("reason") == KNOWN_SDK_UNVERIFIED_REASON


def validate_simulation_evidence(evidence: Any, account_id: str) -> tuple[bool, str]:
    """返回 ``(ok, reason)``；reason 为空表示 SDK 渠道证据验证通过。

    这是纯 SDK 证据验证；本地确认绑定由 ``evaluate_simulation`` /
    ``broker_simulation_status`` / ``check_broker_simulation`` 叠加。
    """
    anchor = _account_anchor(account_id)
    if not anchor:
        return False, "simulation_account_missing"
    if evidence is None:
        return False, "simulation_evidence_missing"
    if not isinstance(evidence, dict):
        return False, "simulation_evidence_invalid"
    if not evidence:
        return False, "simulation_evidence_missing"
    reason = evidence.get("reason")
    if reason is not None and not isinstance(reason, str):
        return False, "simulation_evidence_invalid"
    if evidence.get("schema") != SIMULATION_EVIDENCE_SCHEMA:
        return False, "simulation_evidence_invalid"
    evidence_account = evidence.get("account_id")
    if not isinstance(evidence_account, str) or not evidence_account.strip():
        return False, "simulation_evidence_account_mismatch"
    if evidence_account.strip() != anchor:
        return False, "simulation_evidence_account_mismatch"
    source = evidence.get("source")
    account_type = evidence.get("account_type")
    channel_type = evidence.get("channel_type")
    channel_id = evidence.get("channel_id")
    if not all(isinstance(value, str)
               for value in (source, account_type, channel_type, channel_id)):
        return False, "simulation_evidence_invalid"
    if str(reason or "").strip() or account_type == "unverified" or source == "unverified":
        return False, "simulation_evidence_unverified"
    if source not in TRUSTED_SIMULATION_SOURCES:
        return False, "simulation_evidence_invalid"
    if account_type == "live":
        return False, "simulation_account_live"
    if account_type != "simulate":
        return False, "simulation_evidence_invalid"
    if channel_type != "Type_Simulate" or not channel_id.strip():
        return False, "simulation_channel_unverified"
    return True, ""


# ── 本地确认绑定授权（与 SDK 证据分开） ─────────────────────────────────

def config_simulation_authorization(cfg: Any) -> dict:
    """从有效配置派生可验证的确认绑定；未确认/不匹配返回空字典。"""
    if cfg is None or not bool(getattr(cfg, "simulation_account_confirmed", False)):
        return {}
    binding = getattr(cfg, "simulation_binding", None)
    if not isinstance(binding, dict):
        return {}
    if binding.get("confirmed") is not True:
        return {}
    for key in BINDING_KEYS:
        cfg_value = str(getattr(cfg, key, "") or "").strip()
        bound = binding.get(key)
        if not isinstance(bound, str) or not bound.strip():
            return {}
        if not cfg_value or bound.strip() != cfg_value:
            return {}
    return {
        "source": "confirmed_config",
        "confirmed": True,
        **{key: str(getattr(cfg, key)).strip() for key in BINDING_KEYS},
    }


def simulation_authorization_identity(cfg: Any) -> dict:
    """生命周期/worker 冻结比较用的授权身份（旧记录缺省未确认）。"""
    auth = config_simulation_authorization(cfg)
    if not auth:
        return {"confirmed": False, "account_id": "", "strategy_id": "",
                "endpoint": ""}
    return {"confirmed": True,
            **{key: auth[key] for key in BINDING_KEYS}}


def normalize_authorization_identity(value: Any) -> dict:
    """归一化旧/新记录的授权身份；缺失或畸形一律按未确认处理。"""
    if not isinstance(value, dict) or value.get("confirmed") is not True:
        return {"confirmed": False, "account_id": "", "strategy_id": "",
                "endpoint": ""}
    out = {"confirmed": True}
    for key in BINDING_KEYS:
        item = value.get(key)
        if not isinstance(item, str) or not item.strip():
            return {"confirmed": False, "account_id": "",
                    "strategy_id": "", "endpoint": ""}
        out[key] = item.strip()
    return out


def _normalize_authorization(authorization: Any, account_id: str) -> dict | None:
    if not isinstance(authorization, dict) or not authorization:
        return None
    if authorization.get("source") != "confirmed_config":
        return None
    if authorization.get("confirmed") is not True:
        return None
    anchor = _account_anchor(account_id)
    if not anchor:
        return None
    out = {"source": "confirmed_config", "confirmed": True}
    for key in BINDING_KEYS:
        value = authorization.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
        out[key] = value.strip()
    if out["account_id"] != anchor:
        return None
    return out


def _broker_authorization(broker: Any, account_id: str,
                          authorization: Any = None) -> dict | None:
    """获取绑定授权：显式 host 参数优先，否则读取 broker 自有 getter。"""
    if authorization is not None:
        return _normalize_authorization(authorization, account_id)
    for attr in ("get_configured_simulation_authorization",
                 "get_simulation_authorization"):
        getter = getattr(broker, attr, None)
        if callable(getter):
            try:
                value = getter()
            except Exception:  # noqa: BLE001
                return None
            return _normalize_authorization(value, account_id)
    return None


def _public_failure(reason: str) -> dict:
    return {
        "verified": False,
        "source": "",
        "account_type": "unverified",
        "channel_type": "",
        "channel_id": "",
        "reason": str(reason or "simulation_evidence_unverified"),
        "authorized": False,
        "authorization_source": "",
    }


def evaluate_simulation(evidence: Any, account_id: str, *,
                        authorization: Any = None) -> dict:
    """统一评估：返回 permitted/verified/reason/authorization_source/public。"""
    anchor = _account_anchor(account_id)
    if not anchor:
        return {"permitted": False, "reason": "simulation_account_missing",
                "verified": False, "authorization_source": "",
                "public": _public_failure("simulation_account_missing")}
    ok, reason = validate_simulation_evidence(evidence, anchor)
    if ok:
        public = public_simulation_evidence(
            evidence, anchor, ok=True, reason="", verified=True,
            authorized=True, authorization_source="sdk_account_channel")
        return {"permitted": True, "reason": "", "verified": True,
                "authorization_source": "sdk_account_channel",
                "public": public}
    # 实盘/错账户/畸形/缺失/未知结构永远不被本地绑定放行。
    if _known_unverified_evidence(evidence, anchor):
        auth = _normalize_authorization(authorization, anchor)
        if auth is not None:
            public = public_simulation_evidence(
                evidence, anchor, ok=True, reason=KNOWN_SDK_UNVERIFIED_REASON,
                verified=False, authorized=True,
                authorization_source="confirmed_config")
            return {"permitted": True, "reason": "", "verified": False,
                    "authorization_source": "confirmed_config",
                    "public": public}
        public = _public_failure("simulation_evidence_unverified")
        return {"permitted": False, "reason": "simulation_evidence_unverified",
                "verified": False, "authorization_source": "",
                "public": public}
    public = _public_failure(reason)
    return {"permitted": False, "reason": reason, "verified": False,
            "authorization_source": "", "public": public}


def public_simulation_evidence(
        evidence: Any, account_id: str, *,
        ok: bool | None = None, reason: str | None = None,
        verified: bool | None = None,
        authorized: bool | None = None,
        authorization_source: str = "") -> dict:
    """脱敏公开摘要；必须提供有效配置 account_id 锚点。

    若调用方已持有同一次校验结果（``ok``/``reason``），直接复用；未提供时按
    有效配置 account_id 仅做 SDK 证据校验（不含本地绑定）。公开字段区分
    ``verified``（SDK 证据）与 ``authorized``/``authorization_source``（允许
    交易的授权依据）。
    """
    anchor = _account_anchor(account_id)
    legacy = verified is None and authorized is None
    if ok is None or reason is None:
        if not anchor:
            ok, reason = False, "simulation_account_missing"
        elif legacy:
            ok, reason = validate_simulation_evidence(evidence, anchor)
        else:
            result = evaluate_simulation(evidence, anchor)
            ok, reason = result["permitted"], result["reason"]
            verified = result["verified"]
            authorized = result["permitted"]
            authorization_source = result["authorization_source"]
    if not ok:
        out = _public_failure(str(reason or "simulation_evidence_unverified"))
        return out
    if not isinstance(evidence, dict):
        return _public_failure("simulation_evidence_invalid")
    if verified is False:
        # 已确认绑定 + 已知 SDK 未验证结构：保留真实未验证字段与原因。
        source = evidence.get("source")
        account_type = evidence.get("account_type")
        channel_type = evidence.get("channel_type")
        channel_id = evidence.get("channel_id")
        if not all(isinstance(value, str)
                   for value in (source, account_type, channel_type, channel_id)):
            return _public_failure("simulation_evidence_invalid")
        return {
            "verified": False,
            "source": source,
            "account_type": account_type,
            "channel_type": channel_type,
            "channel_id": channel_id,
            "reason": str(reason or KNOWN_SDK_UNVERIFIED_REASON),
            "authorized": bool(authorized if authorized is not None else True),
            "authorization_source": authorization_source,
        }
    # 仅在验证通过后输出安全的结构化字段（此时字段类型/内容均已校验）。
    safe_fields = {}
    for key in ("source", "account_type", "channel_type", "channel_id"):
        value = evidence.get(key)
        if not isinstance(value, str):
            return _public_failure("simulation_evidence_invalid")
        safe_fields[key] = value
    return {
        "verified": True,
        "source": safe_fields["source"],
        "account_type": safe_fields["account_type"],
        "channel_type": safe_fields["channel_type"],
        "channel_id": safe_fields["channel_id"],
        "reason": "",
        "authorized": bool(authorized if authorized is not None else True),
        "authorization_source": (
            authorization_source or "sdk_account_channel"),
    }


def _read_broker_evidence(broker: Any) -> tuple[Any, str]:
    getter = getattr(broker, "get_simulation_evidence", None)
    if not callable(getter):
        return None, "simulation_evidence_missing"
    try:
        return getter(), ""
    except Exception:  # noqa: BLE001
        return None, "simulation_evidence_unverified"


def broker_simulation_status(broker: Any, account_id: str,
                             *, authorization: Any = None
                             ) -> tuple[bool, str, str]:
    """读取一次证据并叠加本地确认绑定；返回 ``(permitted, reason, source)``。

    ``source`` 为允许交易时的授权依据（``confirmed_config`` 或证据来源）。
    缺失证据方法视为未验证（绝不静默放行）。
    """
    evidence, read_error = _read_broker_evidence(broker)
    if read_error:
        return False, read_error, ""
    auth = _broker_authorization(broker, account_id, authorization)
    result = evaluate_simulation(evidence, account_id, authorization=auth)
    source = result["authorization_source"] if result["permitted"] else ""
    if result["permitted"] and result["verified"] and isinstance(evidence, dict):
        source = str(evidence.get("source") or source)
    return bool(result["permitted"]), str(result["reason"]), source


def check_broker_simulation(broker: Any, account_id: str,
                            *, authorization: Any = None
                            ) -> tuple[bool, str, dict]:
    """只读一次 broker 证据，返回同一次校验的 ``(permitted, reason, public)``。"""
    evidence, read_error = _read_broker_evidence(broker)
    if read_error:
        public = _public_failure(read_error)
        return False, read_error, public
    auth = _broker_authorization(broker, account_id, authorization)
    result = evaluate_simulation(evidence, account_id, authorization=auth)
    return bool(result["permitted"]), str(result["reason"]), result["public"]
