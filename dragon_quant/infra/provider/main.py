"""Provider public facade — the single import site for data-source adapters.

``StockProvider`` is the only provider ABC, ``ProviderBundle`` is defined once
in :mod:`dragon_quant.infra.provider.bundle`, and ``create_providers`` is the
provider factory (``tdx`` / ``ths`` / ``tencent``, same logger attachment).

雪球（xueqiu）数据源已退役：K 线走 TDX（tmdx / easy_tdx，无需 Cookie），
板块走同花顺，批量行情/收盘盘口走腾讯。任何来源都不再构造雪球 provider。
"""

from __future__ import annotations

from dragon_quant.infra.provider.base import StockProvider
from dragon_quant.infra.provider.bundle import (
    ProviderBundle,
    build_provider_bundle,
)
from dragon_quant.infra.provider.tdx import TdxProvider
from dragon_quant.infra.provider.tencent import TencentProvider
from dragon_quant.infra.provider.ths import THSProvider

__all__ = [
    "StockProvider",
    "THSProvider",
    "TdxProvider",
    "TencentProvider",
    "ProviderBundle",
    "build_provider_bundle",
    "create_providers",
]


def create_providers(logger=None) -> dict[str, StockProvider]:
    """Create all data-source adapters (``tdx`` / ``ths`` / ``tencent``)."""
    providers = {
        "tdx": TdxProvider(),
        "ths": THSProvider(),
        "tencent": TencentProvider(),
    }
    if logger:
        for provider in providers.values():
            provider.set_logger(logger)
    return providers
