"""Build the optional review-account native acceleration extension.

Kept as a small setuptools ext_modules declaration so the existing
``pyproject.toml`` metadata remains the single source of package metadata.
"""

import sys

from setuptools import Extension, setup

if sys.platform == "win32":
    # MSVC: optimize but keep strict IEEE floating-point semantics.
    flags = ["/O2", "/fp:strict"]
else:
    # Clang/GCC: optimize without fast-math (compensated float sums and
    # historical IEEE rounding must stay bit-exact).
    flags = ["-O3", "-fno-fast-math", "-ffp-contract=off"]

setup(
    ext_modules=[
        Extension(
            "dragon_quant._native_accel",
            ["dragon_quant/_native_accel.c"],
            extra_compile_args=flags,
            # Optional: builds pure-Python fallback when no compiler is available
            # (setuptools' build_ext catches compiler errors for optional=True).
            optional=True,
        )
    ]
)
