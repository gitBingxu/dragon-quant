"""Public facade for the optional native C replay acceleration capability.

The private compiled module (``replay._accel``) is deliberately hidden behind
this facade: callers pass their Python fallback and always get the same
contract whether native is available or disabled.

- ``DQ_DISABLE_NATIVE=1`` forces the compatible pure-Python implementation.
- ``DQ_NATIVE_REQUIRED=1`` makes missing extension or an unexpected native
  fallback an explicit error (never silently report Python fallback as native).
- All functions are exact-compatibility fast paths: the C module returns a
  fallback sentinel/None for value domains it does not cover, and the original
  Python implementation then handles that input unchanged.
"""

from __future__ import annotations

import os

from dragon_quant.infra.models import KBar


class NativeExtensionError(RuntimeError):
    """Explicit native mode requested but extension/operation unavailable."""


def _load():
    if os.environ.get("DQ_DISABLE_NATIVE") == "1":
        return None, "disabled by DQ_DISABLE_NATIVE=1"
    try:
        from . import _accel
    except Exception as exc:  # noqa: BLE001 - report exact import failure
        return None, f"{type(exc).__name__}: {exc}"
    return _accel, None


_NATIVE, _LOAD_ERROR = _load()
_STRICT = os.environ.get("DQ_NATIVE_REQUIRED") == "1"

if _STRICT and _NATIVE is None:
    raise NativeExtensionError(
        f"DQ_NATIVE_REQUIRED=1 but native extension is unavailable: {_LOAD_ERROR}")


def available() -> bool:
    return _NATIVE is not None


def strict_mode() -> bool:
    return _STRICT


def module_path() -> str | None:
    return getattr(_NATIVE, "__file__", None)


def load_error() -> str | None:
    return _LOAD_ERROR


def require_available() -> None:
    if _NATIVE is None:
        raise NativeExtensionError(
            f"native extension is unavailable: {_LOAD_ERROR}")


def _fallback_error(operation: str) -> None:
    if _STRICT:
        raise NativeExtensionError(
            f"native fast path declined input for {operation} (DQ_NATIVE_REQUIRED=1)")


def enrich_daily_klines(klines, fallback):
    if _NATIVE is not None:
        result = _NATIVE.enrich_daily_klines(klines)
        if result is not None:
            return result
        _fallback_error("enrich_daily_klines")
    return fallback(klines)


def copy_rows(rows, fallback):
    if _NATIVE is not None:
        result = _NATIVE.copy_rows(rows)
        if result is not None:
            return result
        _fallback_error("copy_rows")
    return fallback(rows)


def rows_equal(left, right) -> bool:
    if _NATIVE is not None:
        result = _NATIVE.rows_equal(left, right)
        if result is not None:
            return bool(result)
        _fallback_error("rows_equal")
    return left == right


def copy_rows_flat(rows):
    """Return a validated flat-scalar row snapshot, or None (legacy fallback)."""
    if _NATIVE is None:
        return None
    result = _NATIVE.copy_rows_flat(rows)
    if result is None:
        _fallback_error("copy_rows_flat")
    return result


def rows_equal_flat(left, right):
    """Strict type/sign/order flat row compare; None means legacy fallback."""
    if _NATIVE is None:
        return None
    result = _NATIVE.rows_equal_flat(left, right)
    if result is None:
        _fallback_error("rows_equal_flat")
        return None
    return bool(result)


def bar_snapshots(bars):
    """Immutable exact-KBar field snapshots, or None (legacy fallback)."""
    if _NATIVE is None:
        return None
    result = _NATIVE.bar_snapshots(bars, KBar)
    if result is None:
        _fallback_error("bar_snapshots")
    return result


def bar_prefix_match(bars, snapshots):
    """Check raw KBar objects match cached field snapshots; None=fallback."""
    if _NATIVE is None:
        return None
    result = _NATIVE.bar_prefix_match(bars, snapshots, KBar)
    if result is None:
        _fallback_error("bar_prefix_match")
        return None
    return bool(result)


def try_freeze_plain(value):
    """Return (ok, frozen_value) for exact JSON-like builtins."""
    if _NATIVE is None:
        return False, None
    result = _NATIVE.freeze_plain(value)
    if result is _NATIVE.FALLBACK:
        _fallback_error("freeze_plain")
        return False, None
    return True, result


def freeze_plain_or(value, fallback):
    ok, result = try_freeze_plain(value)
    if ok:
        return result
    return fallback(value)


def stats() -> dict:
    if _NATIVE is None:
        return {}
    return dict(_NATIVE.stats())
