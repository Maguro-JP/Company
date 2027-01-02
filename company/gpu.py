"""内蔵エンジンの GPU 版を、NVIDIA の GPU がある機械にだけ自動で入れて使う。

配布版に同梱しているのは CPU 版（どの機械でも動く。Setup.exe を小さく保つ）で、GPU があっても載らなかった。
GPU 版は 840 MB あるので同梱せず、起動時に GPU を見つけたら裏で取り、次の起動から使う。ユーザーは何も押さない。
置き場は模型と同じ共有の場所（C:\\LLM\\engines）。プログラムの置き場（Program Files）は書き換えない。
読み込めなかったら CPU 版に戻り、理由を残す（GPU 版のせいで動かなくなることを避ける）。

中身: llama-cpp-python の CUDA 12.4 版と、それが要る NVIDIA の実行時の DLL（cudart、cublas）。
CUDA 版の Windows の配布は 0.3.4 までなので、その版に固定する。
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from . import net, paths
from .proc import hidden

PARTS: list[dict[str, Any]] = [
    {"name": "llama_cpp_python-0.3.4-cu124", "bytes": 443367954, "sha256": "",
     "url": "https://github.com/abetlen/llama-cpp-python/releases/download/v0.3.4-cu124/llama_cpp_python-0.3.4-cp312-cp312-win_amd64.whl"},
    {"name": "nvidia_cuda_runtime_cu12-12.4.127", "bytes": 878808,
     "sha256": "09c2e35f48359752dfa822c09918211844a3d93c100a715d79b59591130c5e1e",
     "url": "https://files.pythonhosted.org/packages/a8/8b/450e93fab75d85a69b50ea2d5fdd4ff44541e0138db16f9cd90123ef4de4/nvidia_cuda_runtime_cu12-12.4.127-py3-none-win_amd64.whl"},
    {"name": "nvidia_cublas_cu12-12.4.5.8", "bytes": 396895858,
     "sha256": "5a796786da89203a0657eda402bcdcec6180254a8ac22d72213abc42069522dc",
     "url": "https://files.pythonhosted.org/packages/e2/2a/4f27ca96232e8b5269074a72e03b4e0d43aa68c9b965058b1684d07c6ff8/nvidia_cublas_cu12-12.4.5.8-py3-none-win_amd64.whl"},
]
MARKER = "installed.json"
_LOCK = threading.Lock()
_ACTIVATE_LOCK = threading.Lock()   # 起動のあとの裏の読み込みと、役職の実行が、同時に読み込まないように
PROBE_TIMEOUT = 180   # 推測の値。440 MB の DLL を、ウイルス対策が見ながら読む時間
# 別の処理で GPU 版を読み込んでみる。DLL の中で落ちると Python の例外にならず、Company ごと消えるため
PROBE = """
import os, sys
root, dirs = sys.argv[1], sys.argv[2:]
sys.path.insert(0, root)
for d in dirs:
    if hasattr(os, "add_dll_directory"):
        os.add_dll_directory(d)
    os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
import llama_cpp
for name in ("llama_backend_init", "llama_supports_gpu_offload"):
    fn = getattr(llama_cpp, name, None)
    if fn:
        fn()
"""
_STATE: dict[str, Any] = {"running": False, "done": 0, "total": 0, "error": "", "active": False, "load_error": ""}


def gpu_dir() -> Path:
    """GPU 版の置き場。COMPANY_GPU_DIR で移せる（検査用）。既定は模型の置き場の隣の engines。"""
    if os.environ.get("COMPANY_GPU_DIR"):
        return Path(os.environ["COMPANY_GPU_DIR"])
    return paths.models_dir().parent / "engines" / "llama-cu124"


def installed(root: Path | None = None) -> bool:
    return ((root or gpu_dir()) / MARKER).exists()


def supported() -> bool:
    """GPU 版の部品は Windows の 64 bit・Python 3.12 用。それ以外では取らない。"""
    return os.environ.get("COMPANY_GPU_FORCE") == "1" or (sys.platform == "win32" and sys.version_info[:2] == (3, 12))


def state() -> dict[str, Any]:
    total = sum(p["bytes"] for p in PARTS)
    with _LOCK:
        s = dict(_STATE)
    s.update({"installed": installed(), "supported": supported(), "dir": str(gpu_dir()), "bytes": total,
              "percent": int(s["done"] * 100 / s["total"]) if s["total"] else 0})
    return s


def _dll_dirs(root: Path) -> list[Path]:
    dirs = [d for d in (root / "nvidia").glob("*/bin") if d.is_dir()]
    lib = root / "llama_cpp" / "lib"
    return dirs + ([lib] if lib.is_dir() else [])


def _probe(root: Path) -> str:
    """GPU 版を別の処理で読み込んでみる。読めれば空、読めなければ理由。"""
    try:
        done = subprocess.run([sys.executable, "-c", PROBE, str(root), *map(str, _dll_dirs(root))], capture_output=True,
                              encoding="utf-8", errors="replace", timeout=PROBE_TIMEOUT, check=False, **hidden())
    except subprocess.TimeoutExpired:
        return f"{PROBE_TIMEOUT} 秒たっても読み込みが終わりません"
    except OSError as exc:
        return str(exc)
    if done.returncode == 0:
        return ""
    lines = done.stderr.strip().splitlines()
    return lines[-1] if lines else f"読み込みの途中で落ちました（終了コード {done.returncode & 0xFFFFFFFF:#x}）"


def activate(root: Path | None = None) -> bool:
    """GPU 版を使えるようにする（中身は _activate）。同時に呼ばれたら、先の 1 つが終わるまで待つ。"""
    with _ACTIVATE_LOCK:
        return _activate(root or gpu_dir())


def _activate(root: Path) -> bool:
    """GPU 版が入っていれば、llama_cpp を読み込む前にそちらを先に見せる。読み込めなければ CPU 版に戻す。
    llama_cpp を 1 回読み込んだあとでは替えられないので、llama_cpp を読み込む前に呼ぶ。"""
    if _STATE["active"]:
        return True
    if not installed(root) or "llama_cpp" in sys.modules or _STATE["load_error"]:   # 読めなかった物は、次の起動まで試さない
        return False
    if reason := _probe(root):
        with _LOCK:
            _STATE["load_error"] = f"GPU 版を読み込めなかったので CPU 版で動かします: {reason[:200]}"
        return False
    sys.path.insert(0, str(root))
    handles = []
    try:
        for d in _dll_dirs(root):
            if hasattr(os, "add_dll_directory"):
                handles.append(os.add_dll_directory(str(d)))
            os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
        importlib.import_module("llama_cpp")
    except Exception as exc:  # noqa: BLE001  # DLL が無い、ドライバが古い、など。CPU 版で動かし続ける
        if str(root) in sys.path:
            sys.path.remove(str(root))
        for name in [m for m in sys.modules if m == "llama_cpp" or m.startswith("llama_cpp.")]:
            del sys.modules[name]
        for h in handles:
            try:
                h.close()
            except Exception:  # noqa: BLE001
                pass
        with _LOCK:
            _STATE["load_error"] = f"GPU 版を読み込めなかったので CPU 版で動かします: {str(exc)[:200]}"
        return False
    with _LOCK:
        _STATE["active"] = True
    return True


def _download(part: dict[str, Any], dest: Path) -> None:
    """続きから取れる形で 1 つ取る。大きさと（分かっていれば）ハッシュを確かめる。"""
    start = dest.stat().st_size if dest.exists() else 0
    if start > part["bytes"]:
        dest.unlink()
        start = 0
    if start < part["bytes"]:
        req = urllib.request.Request(part["url"], headers={"Range": f"bytes={start}-"} if start else {})
        with net.urlopen(req, timeout=60) as resp, dest.open("ab" if start and resp.status == 206 else "wb") as fh:
            if start and resp.status != 206:
                with _LOCK:
                    _STATE["done"] -= start
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                with _LOCK:
                    _STATE["done"] += len(chunk)
    if dest.stat().st_size != part["bytes"]:
        raise OSError(f"{part['name']} の大きさが合いません（{dest.stat().st_size} / {part['bytes']}）")
    if part.get("sha256"):
        h = hashlib.sha256()
        with dest.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != part["sha256"]:
            dest.unlink()
            raise OSError(f"{part['name']} の中身が合いません（ハッシュ違い）")


def install(root: Path | None = None, parts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """GPU 版を取って置く。途中で止まっても、次に呼べば続きから取る。"""
    root = root or gpu_dir()
    parts = PARTS if parts is None else parts
    total = sum(p["bytes"] for p in parts)
    dl = root / "_dl"
    with _LOCK:
        if _STATE["running"]:
            return {"running": True}
        _STATE.update({"running": True, "error": "", "total": total,
                       "done": sum((dl / f"{p['name']}.whl").stat().st_size for p in parts if (dl / f"{p['name']}.whl").exists())})
    try:
        dl.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(root).free
        if free < total * 2.2:
            raise OSError(f"空きが足りません（要 {total * 2.2 / 1e9:.1f} GB、空き {free / 1e9:.1f} GB）")
        for part in parts:
            _download(part, dl / f"{part['name']}.whl")
        for part in parts:
            with zipfile.ZipFile(dl / f"{part['name']}.whl") as zf:
                for member in zf.namelist():
                    target = (root / member).resolve()
                    if not str(target).startswith(str(root.resolve())):
                        raise OSError(f"置き場の外を指すファイルがある: {member}")
                zf.extractall(root)
        shutil.rmtree(dl, ignore_errors=True)
        paths.write_text_atomic(root / MARKER, json.dumps({"parts": [p["name"] for p in parts]}, ensure_ascii=False))
        return {"installed": True, "dir": str(root)}
    except Exception as exc:  # noqa: BLE001  # 取れなくても CPU 版で動く。理由だけ残す
        with _LOCK:
            _STATE["error"] = f"GPU 版を取れませんでした: {str(exc)[:200]}"
        return {"error": _STATE["error"]}
    finally:
        with _LOCK:
            _STATE["running"] = False


def ensure_async(has_gpu: bool | None = None) -> bool:
    """NVIDIA の GPU があり、まだ入っていなければ、裏で取り始める。始めたら True。"""
    if not supported() or installed():
        return False
    if has_gpu is None:
        from . import hardware  # noqa: PLC0415
        has_gpu = bool(hardware.gpus())
    if not has_gpu:
        return False
    threading.Thread(target=install, name="gpu-engine", daemon=True).start()
    return True


def check_sources(timeout: float = 20.0) -> list[dict[str, Any]]:
    """取り先が生きていて大きさが合うかを、取らずに見る（Windows の実走で使う）。"""
    out = []
    for part in PARTS:
        row: dict[str, Any] = {"name": part["name"], "bytes": part["bytes"], "ok": False}
        try:
            req = urllib.request.Request(part["url"], method="HEAD")
            with net.urlopen(req, timeout=timeout) as resp:
                row["remote_bytes"] = int(resp.headers.get("Content-Length") or 0)
                row["ok"] = row["remote_bytes"] == part["bytes"]
        except Exception as exc:  # noqa: BLE001
            row["error"] = str(exc)[:120]
        out.append(row)
    return out


def message() -> str:
    """画面に出す 1 行。"""
    s = state()
    if s["active"]:
        return "内蔵エンジンは GPU 版で動いています"
    if s["running"]:
        return f"GPU 版の内蔵エンジンを取っています（{s['percent']}%、{s['bytes'] / 1e9:.1f} GB）。終わったら次の起動から GPU で動きます"
    if s["load_error"]:
        return s["load_error"]
    if s["error"]:
        return s["error"] + "。次の起動でもう一度取ります"
    if s["installed"]:
        return "GPU 版の内蔵エンジンを取りました。次の起動から GPU で動きます"
    return ""
