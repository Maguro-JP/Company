"""同梱した site-packages の依存の抜けを、Windows の環境マーカーで見る。

pip は --platform を渡してもマーカーをこの機械（Linux）で評価する。だから Linux で組んだ中身は、
Windows で初めて import が落ちることがある。配る前に、各 wheel の METADATA の Requires-Dist を
Windows（win32、cp312）として評価し、無い物を並べて止める。

    python3 packaging/company/check_deps.py <site-packages>
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

try:
    from packaging.markers import Marker
    from packaging.requirements import Requirement
except ImportError:  # pragma: no cover
    sys.exit("packaging が要る: pip install packaging")

WIN = {
    "sys_platform": "win32", "os_name": "nt", "platform_system": "Windows", "platform_machine": "AMD64",
    "python_version": "3.12", "python_full_version": "3.12.10", "implementation_name": "cpython",
    "platform_python_implementation": "CPython", "platform_release": "10", "platform_version": "10.0",
}


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# Windows 本体には無く、VC++ の再頒布パッケージが持つ DLL
RUNTIME = re.compile(r"^(msvcp|vcruntime|vcomp|concrt|vcamp|vccorlib)\d+\w*\.dll$", re.I)


def missing_dlls(python_dir: Path) -> list[str]:
    """同梱の DLL と拡張モジュールが要る VC++ の DLL のうち、python.exe の横にも、その物の横にも無い物。"""
    beside_exe = {p.name.lower() for p in python_dir.glob("*.dll")}
    out = []
    for path in sorted(p for p in python_dir.rglob("*") if p.suffix.lower() in (".dll", ".pyd")):
        text = subprocess.run(["objdump", "-p", str(path)], capture_output=True, text=True, errors="replace").stdout
        needs = {m.lower() for m in re.findall(r"DLL Name: (\S+)", text)}
        near = beside_exe | {p.name.lower() for p in path.parent.glob("*.dll")}
        out += [f"{path.relative_to(python_dir)} -> {n}" for n in sorted(needs) if RUNTIME.match(n) and n not in near]
    return out


def main(sp: Path) -> int:
    have: dict[str, Path] = {}
    for d in sp.glob("*.dist-info"):
        have[norm(d.name.split("-")[0])] = d
    # dist-info の無い物（sdist から置いた proxy_tools）は、パッケージの名前で在るとみなす
    present = set(have) | {norm(e.stem) for e in sp.iterdir() if not e.name.endswith((".dist-info", ".pth"))}
    missing: list[str] = []
    for name, d in sorted(have.items()):
        meta = (d / "METADATA").read_text(encoding="utf-8", errors="replace")
        for line in meta.splitlines():
            if not line.startswith("Requires-Dist:"):
                continue
            req = Requirement(line.split(":", 1)[1].strip())
            if req.marker is not None:
                env = dict(WIN, extra="")
                if not req.marker.evaluate(env):
                    continue
            if norm(req.name) not in present:
                missing.append(f"{name} -> {req.name}")
    if missing:
        print("依存が抜けている:\n  " + "\n  ".join(missing))
        return 1
    python_dir = sp.parents[1]
    if not shutil.which("objdump"):
        sys.exit("objdump が要る: apt install binutils")
    lacking = missing_dlls(python_dir)
    if lacking:
        print("VC++ の DLL が抜けている:\n  " + "\n  ".join(lacking))
        return 1
    print(f"依存はそろっている（{len(have)} 個）")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
