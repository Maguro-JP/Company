"""機械の力（メモリ、GPU、CPU）を見て、どの模型が入るかを決める。

大きい模型が動かない理由の大半は「メモリに入らない」か「GPU に載せられない」で、そのどちらかを画面で言わないと
ユーザーには分からない。Strata のように、先に機械を見て、入る物だけを勧め、入らない物にはその理由を書く。
外の部品は使わない（Windows は GlobalMemoryStatusEx、Linux は /proc/meminfo、GPU は nvidia-smi があれば読む）。
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from typing import Any

from .proc import hidden

GB = 1024 ** 3


def memory() -> dict[str, int]:
    """物理メモリの合計と空き（バイト）。取れなければ 0。"""
    if sys.platform == "win32":
        class _Stat(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = _Stat()
        st.dwLength = ctypes.sizeof(_Stat)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return {"total": int(st.ullTotalPhys), "free": int(st.ullAvailPhys)}
        except Exception:  # noqa: BLE001
            pass
        return {"total": 0, "free": 0}
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                info[k.strip()] = int(v.split()[0]) * 1024
        return {"total": info.get("MemTotal", 0), "free": info.get("MemAvailable", info.get("MemFree", 0))}
    except (OSError, ValueError):
        return {"total": 0, "free": 0}


def gpus() -> list[dict[str, Any]]:
    """NVIDIA の GPU（名前、VRAM の合計と空き）。nvidia-smi が無ければ空。"""
    exe = shutil.which("nvidia-smi") or (r"C:\Windows\System32\nvidia-smi.exe" if sys.platform == "win32" else "")
    if not exe or not os.path.exists(exe):
        return []
    try:
        out = subprocess.run([exe, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5, check=False, **hidden()).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3 and parts[1].isdigit():
            found.append({"name": parts[0], "vram_total": int(parts[1]) * 1024 * 1024, "vram_free": int(parts[2]) * 1024 * 1024})
    return found


ENGINE_ERROR = {"text": ""}   # 入っているのに読み込めなかった理由（入っていないだけなら空）


def engine_backend() -> str:
    """同梱の llama.cpp が GPU を使えるか（cuda | cpu | none）。"""
    try:
        from . import gpu  # noqa: PLC0415
        gpu.activate()  # GPU 版が入っていれば、読み込む前にそちらを先に見せる
        import llama_cpp  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001  部品が無い（ImportError）ほか、DLL を読めないと RuntimeError や OSError になる
        ENGINE_ERROR["text"] = "" if isinstance(exc, ModuleNotFoundError) else str(exc)[:300]
        return "none"
    ENGINE_ERROR["text"] = ""
    try:
        from llama_cpp import llama_cpp as lib  # noqa: PLC0415
        fn = getattr(lib, "llama_supports_gpu_offload", None)
        if fn and fn():
            return "cuda"
    except Exception:  # noqa: BLE001
        pass
    return "cpu"


def need_bytes(model_bytes: int, n_ctx: int = 8192) -> int:
    """模型を動かすのに要るメモリの目安。重み + 文脈の KV（4096 で約 0.5GB）+ 余裕 1GB。"""
    return int(model_bytes * 1.1) + int(n_ctx / 4096 * 0.5 * GB) + GB


def status(n_ctx: int = 8192) -> dict[str, Any]:
    mem = memory()
    g = gpus()
    backend = engine_backend()
    return {
        "memory": mem, "gpus": g, "backend": backend,
        "cpu_count": os.cpu_count() or 0,
        "summary": summarize(mem, g, backend),
        "gpu_engine": _gpu_engine(), "engine_error": ENGINE_ERROR["text"],
    }


def _gpu_engine() -> dict[str, Any]:
    from . import gpu  # noqa: PLC0415
    return {**gpu.state(), "message": gpu.message()}


def summarize(mem: dict[str, int], g: list[dict[str, Any]], backend: str) -> str:
    parts = []
    if mem.get("total"):
        parts.append(f"メモリ {mem['total'] / GB:.0f} GB（空き {mem['free'] / GB:.1f} GB）")
    if g:
        parts.append("、".join(f"GPU {x['name']} {x['vram_total'] / GB:.0f} GB" for x in g))
    else:
        parts.append("GPU なし（または NVIDIA 以外）")
    parts.append({"cuda": "内蔵エンジンは GPU 版", "cpu": "内蔵エンジンは CPU 版", "none": "内蔵エンジン無し"}[backend])
    return "。".join(parts)


def fit(model_bytes: int, n_ctx: int = 8192, mem: dict[str, int] | None = None, g: list[dict[str, Any]] | None = None,
        backend: str | None = None) -> dict[str, Any]:
    """この模型が今の機械に入るか。入らないときは理由と代わりの手を書く。"""
    mem = memory() if mem is None else mem
    g = gpus() if g is None else g
    backend = engine_backend() if backend is None else backend
    need = need_bytes(model_bytes, n_ctx)
    out: dict[str, Any] = {"need": need, "fits": True, "where": "cpu", "note": ""}
    vram = max((x["vram_total"] for x in g), default=0)
    if backend == "cuda" and vram and need <= vram:
        out["where"] = "gpu"
        out["note"] = f"GPU に全部載ります（要 {need / GB:.1f} GB）"
        return out
    if not mem.get("total"):
        out["note"] = f"要 {need / GB:.1f} GB（メモリの量が取れないので入るかは未確認）"
        return out
    if need <= mem["total"]:
        if need > mem["free"]:
            out["note"] = f"要 {need / GB:.1f} GB。今の空き {mem['free'] / GB:.1f} GB では足りません。他のアプリを閉じるか、小さい模型を選んでください"
            out["fits"] = False
        else:
            out["note"] = (f"CPU で動きます（要 {need / GB:.1f} GB）。GPU 版の内蔵エンジンなら速くなります" if g and backend != "cuda"
                           else f"CPU で動きます（要 {need / GB:.1f} GB）")
        return out
    # メモリに入りきらない模型も止めない。GPU があれば層を分けて載せ、足りない分は重みをディスクから読む
    p = plan(model_bytes, None, n_ctx, mem, g, backend)
    out.update(fits=True, where=p["where"], slow=p["slow"], plan=p,
               note=f"要 {need / GB:.1f} GB でメモリ {mem['total'] / GB:.0f} GB を超えますが、{p['note']}")
    return out


# ---------- 大きい模型を動かす計画（Strata と同じ考え方: GPU に載る分だけ層を載せ、残りは CPU） ----------

def gguf_block_count(path) -> int | None:
    """GGUF の頭から層の数（*.block_count）だけを読む。重みは読まない（数 GB を開かずに済む）。"""
    import struct  # noqa: PLC0415
    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return None
            version, = struct.unpack("<I", f.read(4))
            if version < 2:
                return None
            _tensors, kv_count = struct.unpack("<QQ", f.read(16))

            def string() -> str:
                n, = struct.unpack("<Q", f.read(8))
                return f.read(n).decode("utf-8", "replace")

            def skip(t: int) -> None:
                if t in sizes:
                    f.seek(sizes[t], 1)
                elif t == 8:
                    string()
                elif t == 9:
                    at, n = struct.unpack("<IQ", f.read(12))
                    for _ in range(n):
                        skip(at)
                else:
                    raise ValueError(t)

            for _ in range(min(kv_count, 10000)):
                key = string()
                t, = struct.unpack("<I", f.read(4))
                if key.endswith(".block_count") and t in (4, 5, 10, 11):
                    raw = f.read(sizes[t])
                    return int.from_bytes(raw, "little", signed=t in (5, 11))
                skip(t)
    except (OSError, ValueError, struct.error):
        return None
    return None


def plan(model_bytes: int, n_layers: int | None, n_ctx: int = 8192, mem: dict[str, int] | None = None,
         g: list[dict[str, Any]] | None = None, backend: str | None = None) -> dict[str, Any]:
    """この機械で模型をどう載せるか。GPU に全部 → GPU と CPU に分ける → CPU だけ、の順に、入る形を選ぶ。

    ・GPU 版では KV を q8_0 に縮め（flash attention と組で、文脈のメモリが約半分）、空いた分だけ層を多く載せる。
    ・メモリに入りきらない模型も、mmap で重みをディスクから読みながら動かす（遅いが止まらない）。
    ・文脈が重いときは 8192 → 4096 に縮めて入れる。"""
    mem = memory() if mem is None else mem
    g = gpus() if g is None else g
    backend = engine_backend() if backend is None else backend
    layers = n_layers or 32
    vram = max((x.get("vram_free") or x["vram_total"] for x in g), default=0) if backend == "cuda" else 0
    ram = mem.get("total") or 0
    out: dict[str, Any] = {"n_ctx": n_ctx, "n_gpu_layers": 0, "flash_attn": False, "kv_q8": False,
                           "where": "cpu", "slow": False, "note": ""}
    if vram:
        out["flash_attn"] = out["kv_q8"] = True
        kv = int(n_ctx / 4096 * 0.25 * GB)  # q8_0 の KV は f16 の約半分
        room = vram - kv - int(0.8 * GB)  # 画面と CUDA の作業領域の分を残す
        per_layer = model_bytes / layers
        fit_layers = max(0, min(layers, int(room / per_layer))) if per_layer else 0
        if fit_layers >= layers:
            out.update(n_gpu_layers=-1, where="gpu", note=f"GPU に全部載せます（{layers} 層）")
            return out
        if fit_layers > 0:
            out.update(n_gpu_layers=fit_layers, where="split",
                       note=f"GPU に {fit_layers}/{layers} 層、残りを CPU で動かします（Strata と同じ分け方）")
    cpu_part = model_bytes * (1 - max(out["n_gpu_layers"], 0) / layers) if out["n_gpu_layers"] != -1 else 0
    need = int(cpu_part * 1.1) + (0 if vram else int(n_ctx / 4096 * 0.5 * GB)) + GB
    if ram and need > ram and n_ctx > 4096:
        smaller = plan(model_bytes, n_layers, 4096, mem, g, backend)
        smaller["note"] += "。メモリが足りないので文脈を 4096 に縮めました"
        return smaller
    if ram and need > ram:
        out.update(slow=True, note=(out["note"] + "。" if out["note"] else "") +
                   f"メモリ {ram / GB:.0f} GB に入りきらないので、重みをディスクから読みながら動かします（遅くなります）")
    elif not out["note"]:
        out["note"] = f"CPU で動かします（要 {need / GB:.1f} GB）"
    return out
