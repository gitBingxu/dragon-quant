"""Structural / packaging contract for the native acceleration layout."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_root_setup_and_legacy_native_paths_are_removed():
    assert not (REPO_ROOT / "setup.py").exists()
    assert not (REPO_ROOT / "dragon_quant" / "native_bridge.py").exists()
    assert not (REPO_ROOT / "dragon_quant" / "_native_accel.c").exists()
    assert (REPO_ROOT / "dragon_quant" / "infra" / "native" / "__init__.py").is_file()
    assert (REPO_ROOT / "dragon_quant" / "infra" / "native" / "_build.py").is_file()
    assert (REPO_ROOT / "dragon_quant" / "infra" / "native" / "replay" / "__init__.py").is_file()
    assert (REPO_ROOT / "dragon_quant" / "infra" / "native" / "replay" / "_accel.c").is_file()


def test_pyproject_declares_optional_capability_extension_and_build_helper():
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    build = config["build-system"]
    assert build["build-backend"] == "setuptools.build_meta"
    assert "setuptools>=77.0.0" in build["requires"]

    extensions = config["tool"]["setuptools"]["ext-modules"]
    native = [ext for ext in extensions
              if ext["name"] == "dragon_quant.infra.native.replay._accel"]
    assert len(native) == 1
    assert native[0]["sources"] == ["dragon_quant/infra/native/replay/_accel.c"]
    assert native[0]["optional"] is True
    assert config["tool"]["setuptools"]["cmdclass"]["build_ext"] == (
        "dragon_quant.infra.native._build.NativeBuildExt")


def test_native_package_has_no_eager_imports_and_build_helper_is_build_only(tmp_path):
    root = str(REPO_ROOT)
    env = dict(os.environ, PYTHONPATH=root)
    env["DQ_DATA_DIR"] = str(tmp_path / "data")
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    package_check = (
        "import sys\n"
        "import dragon_quant.infra.native\n"
        "assert 'dragon_quant.infra.native.replay' not in sys.modules\n"
        "assert 'dragon_quant.infra.native._build' not in sys.modules\n"
    )
    proc = subprocess.run([sys.executable, "-c", package_check],
                          cwd=str(tmp_path), env=env, text=True,
                          capture_output=True)
    assert proc.returncode == 0, proc.stderr

    build_check = (
        "import sys\n"
        "from dragon_quant.infra.native import _build\n"
        "assert _build._compile_args('msvc') == ['/O2', '/fp:strict']\n"
        "assert _build._compile_args('unix') == "
        "['-O3', '-fno-fast-math', '-ffp-contract=off']\n"
        "assert hasattr(_build, 'NativeBuildExt')\n"
        "for name in (\n"
        "    'dragon_quant.infra.native.replay',\n"
        "    'dragon_quant.infra.native.replay._accel',\n"
        "    'dragon_quant.review_account',\n"
        "    'dragon_quant.workspace.worker',\n"
        "):\n"
        "    assert name not in sys.modules, name\n"
    )
    proc2 = subprocess.run([sys.executable, "-c", build_check],
                           cwd=str(tmp_path), env=env, text=True,
                           capture_output=True)
    assert proc2.returncode == 0, proc2.stderr


def test_business_code_uses_replay_facade_not_private_accel():
    business_files = [
        REPO_ROOT / "dragon_quant" / "review_account" / "indicators.py",
        REPO_ROOT / "dragon_quant" / "review_account" / "market.py",
        REPO_ROOT / "dragon_quant" / "review_account" / "strategy" / "runtime.py",
        REPO_ROOT / "dragon_quant" / "workspace" / "worker.py",
    ]
    for path in business_files:
        text = path.read_text(encoding="utf-8")
        assert "from dragon_quant.infra.native import replay" in text, path
        assert "_accel" not in text, path
        assert "native_bridge" not in text, path

    private_refs = []
    for path in (REPO_ROOT / "dragon_quant").rglob("*.py"):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if "/tests/" in rel or rel.startswith("dragon_quant/infra/native/"):
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"\b_accel\b|\bnative_bridge\b", text):
            private_refs.append(rel)
    assert private_refs == []

    c_text = (REPO_ROOT / "dragon_quant" / "infra" / "native" / "replay" / "_accel.c").read_text(
        encoding="utf-8")
    assert "PyInit__accel" in c_text
    assert "PyInit__native_accel" not in c_text
    assert "_native_accel" not in c_text
