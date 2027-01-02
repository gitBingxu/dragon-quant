"""Build-only compiler customization for native acceleration extensions.

Loaded by setuptools via ``[tool.setuptools.cmdclass]``; never import this
module from runtime, app or feature code (it is not part of the runtime API).
"""

from __future__ import annotations

from setuptools.command.build_ext import build_ext


def _compile_args(compiler_type: str) -> list[str]:
    """Verified optimization flags that preserve strict IEEE FP semantics."""
    if compiler_type == "msvc":
        return ["/O2", "/fp:strict"]
    return ["-O3", "-fno-fast-math", "-ffp-contract=off"]


class NativeBuildExt(build_ext):
    """Apply native extension compile flags while keeping optional fallback.

    Setuptools' build_ext catches compile/link errors for extensions declared
    ``optional = true``; this subclass only supplies the compiler flags.
    """

    def build_extension(self, ext) -> None:
        compiler_type = getattr(self.compiler, "compiler_type", "")
        ext.extra_compile_args = _compile_args(compiler_type)
        super().build_extension(ext)
