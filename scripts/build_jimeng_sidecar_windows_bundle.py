#!/usr/bin/env python3
"""构建 Windows 原生 gm sidecar 可携带 ZIP 包。

唯一源位于 ``dragon_quant/sim_trade/`` 包资源（.cmd/.ps1 + 两条 sidecar 源），
随 wheel/sdist 分发；打包入口只读取该单源，不维护副本。
默认输出到仓库跟踪的分发制品 artifacts/dragon-quant-windows-sidecar.zip；可用 --output 指定覆盖。
"""
from __future__ import annotations

import argparse
import hashlib
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO / "dragon_quant" / "sim_trade"
BUNDLE_FILES = {
    "setup_jimeng_sidecar_windows.cmd": PACKAGE_DIR / "setup_jimeng_sidecar_windows.cmd",
    "setup_jimeng_sidecar_windows.ps1": PACKAGE_DIR / "setup_jimeng_sidecar_windows.ps1",
    "jimeng_sidecar.py": PACKAGE_DIR / "jimeng_sidecar.py",
    "gm_strategy_stub.py": PACKAGE_DIR / "gm_strategy_stub.py",
}
DEFAULT_OUTPUT = REPO / "artifacts" / "dragon-quant-windows-sidecar.zip"
FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


def build_bundle(output: Path) -> list[dict]:
    missing = [str(path) for path in BUNDLE_FILES.values() if not path.is_file()]
    if missing:
        raise SystemExit("缺少打包源文件: " + ", ".join(missing))
    output.parent.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    tmp = output.with_name(output.name + ".tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arcname, source in BUNDLE_FILES.items():
                data = source.read_bytes()
                info = zipfile.ZipInfo(arcname, date_time=FIXED_TIMESTAMP)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, data)
                entries.append({
                    "name": arcname,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                })
        tmp.replace(output)
    finally:
        if tmp.exists():
            tmp.unlink()
    return entries


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    entries = build_bundle(args.output)
    print(f"已生成 {args.output} ({args.output.stat().st_size} bytes)")
    for entry in entries:
        print(f"  {entry['name']}  {entry['size']} bytes  sha256={entry['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
