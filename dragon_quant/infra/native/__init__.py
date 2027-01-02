"""Native acceleration capabilities (leaf package; no eager imports).

Each capability lives in ``infra.native.<capability>/`` with its own public
facade (for example :mod:`dragon_quant.infra.native.replay`) and language /
runtime-private implementation files.  ``_build`` is a build-only helper for
setuptools and must never be imported by runtime, app or feature modules.
"""

from __future__ import annotations

__all__: list[str] = []
