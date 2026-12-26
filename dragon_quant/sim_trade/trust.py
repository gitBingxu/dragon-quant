"""仿真账户证据校验（fail-closed）。

只接受由受信任 broker 适配器上报的结构化证据：
- schema=1、account_id 与**调用方有效配置账户**一致（不得用证据自身 ID 自证）；
- ``source`` 必须是已知的 SDK 渠道证据来源（不接受配置布尔值/账户名/ID 格式/
  MODE_LIVE 或测试替身标记作为证据）；
- ``account_type`` 必须为 ``simulate``，且 ``channel_type`` 必须为
  ``Type_Simulate``（不能用整数/名称猜测）。
任何缺失、空白、类型异常、其他账号或未验证证据一律拒绝发单；公开摘要只回
稳定状态/原因码，不泄露异常原文或任意输入字符串。
"""

from __future__ import annotations

from typing import Any

SIMULATION_EVIDENCE_SCHEMA = 1
TRUSTED_SIMULATION_SOURCES = frozenset({"gm_account_channel"})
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


def validate_simulation_evidence(evidence: Any, account_id: str) -> tuple[bool, str]:
    """返回 ``(ok, reason)``；reason 为空表示验证通过，否则为稳定错误码。"""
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


def public_simulation_evidence(
        evidence: Any, account_id: str, *,
        ok: bool | None = None, reason: str | None = None) -> dict:
    """脱敏公开摘要；必须提供有效配置 account_id 锚点。

    若调用方已持有同一次校验结果（``ok``/``reason``），直接复用，不重复自验；
    未提供时按有效配置 account_id 重新校验。失败时只返回稳定原因码与固定字段，
    不回显证据中的任意原文（避免敏感内容泄露）。
    """
    anchor = _account_anchor(account_id)
    if ok is None or reason is None:
        if not anchor:
            ok, reason = False, "simulation_account_missing"
        else:
            ok, reason = validate_simulation_evidence(evidence, anchor)
    if not ok:
        return {
            "verified": False,
            "source": "",
            "account_type": "unverified",
            "channel_type": "",
            "channel_id": "",
            "reason": str(reason or "simulation_evidence_unverified"),
        }
    # 仅在验证通过后输出安全的结构化字段（此时字段类型/内容均已校验）。
    if not isinstance(evidence, dict):
        return {
            "verified": False, "source": "", "account_type": "unverified",
            "channel_type": "", "channel_id": "",
            "reason": "simulation_evidence_invalid",
        }
    safe_fields = {}
    for key in ("source", "account_type", "channel_type", "channel_id"):
        value = evidence.get(key)
        if not isinstance(value, str):
            return {
                "verified": False, "source": "",
                "account_type": "unverified", "channel_type": "",
                "channel_id": "", "reason": "simulation_evidence_invalid",
            }
        safe_fields[key] = value
    return {
        "verified": True,
        "source": safe_fields["source"],
        "account_type": safe_fields["account_type"],
        "channel_type": safe_fields["channel_type"],
        "channel_id": safe_fields["channel_id"],
        "reason": "",
    }


def _read_broker_evidence(broker: Any) -> tuple[Any, str]:
    getter = getattr(broker, "get_simulation_evidence", None)
    if not callable(getter):
        return None, "simulation_evidence_missing"
    try:
        return getter(), ""
    except Exception:  # noqa: BLE001
        return None, "simulation_evidence_unverified"


def broker_simulation_status(broker: Any, account_id: str) -> tuple[bool, str, str]:
    """从 broker 可选 ``get_simulation_evidence`` 读取一次并校验。

    返回 ``(ok, reason, source)``；缺失方法视为未验证（绝不静默放行）。
    """
    evidence, read_error = _read_broker_evidence(broker)
    if read_error:
        return False, read_error, ""
    ok, reason = validate_simulation_evidence(evidence, account_id)
    source = str(evidence.get("source") or "") if ok and isinstance(
        evidence, dict) else ""
    return ok, reason, source


def check_broker_simulation(broker: Any, account_id: str
                            ) -> tuple[bool, str, dict]:
    """只读一次 broker 证据，返回同一次校验的 ``(ok, reason, public)``。"""
    evidence, read_error = _read_broker_evidence(broker)
    if read_error:
        public = public_simulation_evidence(
            None, account_id, ok=False, reason=read_error)
        return False, read_error, public
    anchor = _account_anchor(account_id)
    if not anchor:
        ok, reason = False, "simulation_account_missing"
    else:
        ok, reason = validate_simulation_evidence(evidence, anchor)
    public = public_simulation_evidence(
        evidence, account_id, ok=ok, reason=reason)
    return ok, reason, public
