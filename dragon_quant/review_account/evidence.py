"""兼容门面：证据因子增量准备实现已下沉到 ``infra.factor.evidence``。

历史回测写入口（review-account）通过本模块调用；只读入口不得调用。
"""

from __future__ import annotations

from dragon_quant.infra.factor.evidence import ensure_evidence_factors

__all__ = ["ensure_evidence_factors"]
