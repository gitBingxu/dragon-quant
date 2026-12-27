"""Shared pure helpers for research analysis ports (no I/O, no third-party)."""

from __future__ import annotations

import json
import math
from typing import Any, Iterable, Optional


def finite(value: Any) -> Optional[float]:
    """Mirror frontend ``finite``: null/empty/non-numeric/non-finite -> None."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        # JS Number(true)=1 but business numeric fields are never booleans; avoid
        # silently turning a boolean into an amount.
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def mean(values: Iterable[float]) -> Optional[float]:
    items = list(values)
    if not items:
        return None
    return sum(items) / len(items)


def canonical_json(value: Any) -> str:
    """Canonical JSON matching the frontend ``canonicalJson`` helper.

    Objects use sorted keys, arrays preserve order, scalars compact JSON.
    Non-JSON Python objects fall back to their string representation.
    """

    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float):
            if not math.isfinite(value):
                return "null"
            if value.is_integer():
                return str(int(value))
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        items: list[str] = []
        for key in sorted(value.keys(), key=lambda item: str(item)):
            items.append(
                f"{json.dumps(str(key), ensure_ascii=False)}:"
                f"{canonical_json(value[key])}"
            )
        return "{" + ",".join(items) + "}"
    return canonical_json(str(value))


def js_json_string(value: Any) -> str:
    """Compact JSON text for object-like values in display metadata."""
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                          default=str)
    except (TypeError, ValueError):
        return str(value)


def js_string(value: Any) -> str:
    """JS-like ``String(value)`` for scalar display metadata."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def truthy(value: Any) -> bool:
    """JS truthiness for scalar business flags."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)):
        return bool(value) and not (isinstance(value, float) and math.isnan(value))
    if isinstance(value, str):
        return value != ""
    return bool(value)
