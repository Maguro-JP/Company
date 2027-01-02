"""内蔵の推論エンジン。外部サーバーに依存せず、アプリ単体でモデルを動かす。

llama.cpp（llama-cpp-python）で GGUF を読み込む。ツール呼び出しはチャットテンプレートに
頼らず、プロンプトで形式を指定して自前で解釈する。モデルを変えても同じ経路で動かすため。
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.request
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import net, paths
from .providers import ProviderError, ToolCall, ToolSpec, Turn

MODELS_DIR = paths.models_dir()   # 配布版と Windows は共有の C:\LLM\gguf、開発中は data/models

# 初回にアプリ内からダウンロードできるモデル。全て Qwen 公式の GGUF。
CATALOG: list[dict[str, Any]] = [
    {
        "id": "qwen2.5-coder-32b",
        "label": "Qwen2.5 Coder 32B（最高の質・要メモリ 24GB か GPU 24GB）",
        "file": "qwen2.5-coder-32b-instruct-q4_k_m.gguf",
        "url": "https://huggingface.co/Qwen/Qwen2.5-Coder-32B-Instruct-GGUF/resolve/main/qwen2.5-coder-32b-instruct-q4_k_m.gguf",
        "bytes": 19851335872,
    },
    {
        "id": "qwen2.5-coder-14b",
        "label": "Qwen2.5 Coder 14B（高い質・要メモリ 12GB）",
        "file": "qwen2.5-coder-14b-instruct-q4_k_m.gguf",
        "url": "https://huggingface.co/Qwen/Qwen2.5-Coder-14B-Instruct-GGUF/resolve/main/qwen2.5-coder-14b-instruct-q4_k_m.gguf",
        "bytes": 8988110272,
    },
    {
        "id": "qwen2.5-coder-7b",
        "label": "Qwen2.5 Coder 7B（推奨・要メモリ 8GB）",
        "file": "qwen2.5-coder-7b-instruct-q4_k_m.gguf",
        "url": "https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF/resolve/main/qwen2.5-coder-7b-instruct-q4_k_m.gguf",
        "bytes": 4683073536,
    },
    {
        "id": "qwen2.5-coder-3b",
        "label": "Qwen2.5 Coder 3B（軽量・要メモリ 4GB）",
        "file": "qwen2.5-coder-3b-instruct-q4_k_m.gguf",
        "url": "https://huggingface.co/Qwen/Qwen2.5-Coder-3B-Instruct-GGUF/resolve/main/qwen2.5-coder-3b-instruct-q4_k_m.gguf",
        "bytes": 2104932800,
    },
    {
        "id": "qwen2.5-coder-1.5b",
        "label": "Qwen2.5 Coder 1.5B（最軽量）",
        "file": "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf",
        "url": "https://huggingface.co/Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF/resolve/main/qwen2.5-coder-1.5b-instruct-q4_k_m.gguf",
        "bytes": 1117320768,
    },
    {
        "id": "qwen2.5-0.5b",
        "label": "Qwen2.5 0.5B（動作確認用。実用には弱い）",
        "file": "qwen2.5-0.5b-instruct-q4_k_m.gguf",
        "url": "https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf",
        "bytes": 491400032,
    },
]

TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*(?:</tool_call>|$)", re.DOTALL)
# ``` の囲みの始まり。小さいモデルは、囲みに付ける言語の名前を json に限らない（3B の実走では、道具の呼び出しに yaml と付けた）
_FENCE = r"```[A-Za-z0-9_+.#-]*"
JSON_BLOCK_RE = re.compile(_FENCE + r"\s*(\{.*?\})\s*```", re.DOTALL)


# --------------------------------------------------------------------------- #
# モデルファイルの管理
# --------------------------------------------------------------------------- #


def model_path(model_id: str) -> Path:
    for entry in CATALOG:
        if entry["id"] == model_id:
            return MODELS_DIR / entry["file"]
    # カタログ外: data/models に置かれた任意の .gguf
    candidate = MODELS_DIR / model_id
    if candidate.suffix == ".gguf":
        return candidate
    return MODELS_DIR / f"{model_id}.gguf"


def list_models(n_ctx: int = 8192) -> list[dict[str, Any]]:
    """カタログと data/models 内の GGUF を、ダウンロード状況と「この機械に入るか」付きで返す。"""
    from . import hardware  # noqa: PLC0415
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    mem, g, backend = hardware.memory(), hardware.gpus(), hardware.engine_backend()
    seen = set()
    out = []
    for entry in CATALOG:
        path = MODELS_DIR / entry["file"]
        seen.add(path.name)
        out.append({
            "id": entry["id"], "label": entry["label"], "bytes": entry["bytes"],
            "downloaded": path.exists() and path.stat().st_size >= entry["bytes"],
            "downloading": DOWNLOADS.status(entry["id"]),
            "fit": hardware.fit(entry["bytes"], n_ctx, mem, g, backend),
        })
    for path in sorted(MODELS_DIR.glob("*.gguf")):
        if path.name in seen:
            continue
        size = path.stat().st_size
        out.append({"id": path.name, "label": path.name, "bytes": size,
                    "downloaded": True, "downloading": None, "fit": hardware.fit(size, n_ctx, mem, g, backend)})
    return out


def recommended(n_ctx: int = 8192) -> str | None:
    """この機械のメモリ（か GPU）に収まる中で、一番大きいカタログの模型。

    メモリを超える模型も fit は「動く（遅い）」と返すが、勧めはしない。勧めに従うと 20GB を取ったうえで実用にならず、
    最初の起動で自動で取る物にもなる。どれも収まらない機械では、一番小さい物を返す。
    メモリの量が取れない機械では、確かめずに大きい物を勧めないよう None を返す。"""
    from . import hardware  # noqa: PLC0415
    known = {e["id"] for e in CATALOG}
    models = [m for m in list_models(n_ctx) if m["id"] in known and m["fit"]["fits"]]
    for m in models:
        if not m["fit"].get("slow") and (m["fit"]["where"] == "gpu" or hardware.memory().get("total")):
            return m["id"]
    if not hardware.memory().get("total"):
        return None
    return min(models, key=lambda m: m["bytes"])["id"] if models else None


@dataclass
class Download:
    model_id: str
    total: int
    done: int = 0
    error: str | None = None
    finished: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"model_id": self.model_id, "total": self.total, "done": self.done,
                "percent": round(self.done * 100 / self.total, 1) if self.total else 0,
                "error": self.error, "finished": self.finished}


def _put_in_place(partial: Path, final: Path) -> None:
    """取り終えた物の名前を替える。ウイルス対策などがファイルを掴んでいる間は替えられないので、少し待ってやり直す。"""
    for wait in (1, 2, 4, 0):   # 推測の値
        try:
            partial.replace(final)
            return
        except PermissionError:
            if not wait:
                raise
            time.sleep(wait)


class DownloadManager:
    def __init__(self):
        self._active: dict[str, Download] = {}
        self._lock = threading.Lock()

    def status(self, model_id: str) -> dict[str, Any] | None:
        d = self._active.get(model_id)
        return d.as_dict() if d and not d.finished else None

    def start(self, model_id: str) -> Download:
        entry = next((e for e in CATALOG if e["id"] == model_id), None)
        if entry is None:
            raise ProviderError(f"カタログにないモデルです: {model_id}")
        with self._lock:
            existing = self._active.get(model_id)
            if existing and not existing.finished:
                return existing
            d = Download(model_id=model_id, total=entry["bytes"])
            self._active[model_id] = d
        threading.Thread(target=self._fetch, args=(d, entry), daemon=True).start()
        return d

    def _fetch(self, d: Download, entry: dict[str, Any]) -> None:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        final = MODELS_DIR / entry["file"]
        partial = final.with_suffix(".part")
        try:
            start = partial.stat().st_size if partial.exists() else 0
            if start >= d.total > 0:
                # 全部そろった .part に続きを頼むと、416 が返って、何度押しても取れない。ちょうどなら名前を替えるだけ、超えていれば取り直す
                if start == d.total:
                    d.done = start
                    _put_in_place(partial, final)
                    return
                start = 0
            req = urllib.request.Request(entry["url"], headers={"Range": f"bytes={start}-"} if start else {})
            with net.urlopen(req, timeout=60) as resp, partial.open("ab" if start else "wb") as fh:
                d.done = start if resp.status == 206 else 0
                if resp.status != 206 and start:
                    fh.seek(0); fh.truncate()
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    fh.write(chunk)
                    d.done += len(chunk)
            if d.done < d.total:
                raise ProviderError(f"途中で切れました（{d.done}/{d.total} bytes）。もう一度押すと続きから再開します。")
            _put_in_place(partial, final)
        except Exception as exc:  # ネットワーク断など。UIに見せる
            d.error = str(exc)
        finally:
            d.finished = True


DOWNLOADS = DownloadManager()


# --------------------------------------------------------------------------- #
# 推論
# --------------------------------------------------------------------------- #

_ENGINES: dict[tuple[str, int, int], Any] = {}
LAST_PLAN: dict[str, Any] = {}  # 最後に模型を載せたときの計画（設定の画面に出す）
IDLE_UNLOAD_SEC = 15 * 60  # 使っていない模型は手放す（数 GB のメモリを他のアプリに返す）
_last_used = [0.0]
_reaper: list[Any] = []


def _touch() -> None:
    import threading  # noqa: PLC0415
    _last_used[0] = time.monotonic()
    if _reaper:
        return

    def reap() -> None:
        while True:
            time.sleep(60)
            unload_if_idle()

    t = threading.Thread(target=reap, daemon=True)
    _reaper.append(t)
    t.start()


def unload_if_idle(now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    if not _ENGINES or now - _last_used[0] < IDLE_UNLOAD_SEC:
        return False
    if not _ENGINE_LOCK.acquire(blocking=False):
        return False  # 答えている最中は手放さない
    try:
        _ENGINES.clear()
        import gc  # noqa: PLC0415
        gc.collect()
        return True
    finally:
        _ENGINE_LOCK.release()


_ENGINE_LOCK = threading.Lock()   # llama.cpp は同時に1つしか動かせない


LOAD_RETRIES = 6
LOAD_WAIT = 3.0


class _mmap_only:
    """メモリより大きい模型を読むとき、llama.cpp が CPU 向けに重みを並べ替えた写し（AMX などの
    extra buffer）を作らないようにする。写しは模型と同じ大きさをメモリに取るので、mmap でディスクから
    読む意味が消え、「unable to allocate AMX buffer」で落ちる（32B を 16 GB の機械で読んだときに起きた）。
    llama-cpp-python の引数に無いので、既定の model params を一時的に差し替える。"""

    def __init__(self, on: bool):
        self.on = on
        self.saved = None

    def __enter__(self):
        if not self.on:
            return self
        try:
            from llama_cpp import llama_cpp as c  # noqa: PLC0415
        except ImportError:
            return self
        if "use_extra_bufts" not in [f[0] for f in c.llama_model_params._fields_]:
            return self  # 古い版にはこの写しが無い
        self.mod, self.saved = c, c.llama_model_default_params

        def params():
            p = self.saved()
            p.use_extra_bufts = False
            return p
        c.llama_model_default_params = params
        return self

    def __exit__(self, *exc):
        if self.saved is not None:
            self.mod.llama_model_default_params = self.saved
        return False


def _load_with_retry(Llama, path: Path, n_ctx: int, n_gpu_layers: int, sleep=None, extra: dict | None = None):
    """取り終えた直後のモデルは、Windows では読めないことがある（ウイルス対策の検査が新しい大きなファイルを掴んでいる間、
    llama.cpp の「Failed to load model from file」になる。Windows の実走 run 46 で、取り終えて 0.04 秒後に起きた）。
    最近できたファイルのときだけ、少し待って読み直す。古いファイルの失敗は本当の失敗なので、すぐ返す。"""
    sleep = sleep or time.sleep
    last: Exception | None = None
    extra = dict(extra or {})
    no_extra_bufts = extra.pop("_no_extra_bufts", False)
    for attempt in range(LOAD_RETRIES):
        try:
            with _mmap_only(no_extra_bufts):
                return Llama(model_path=str(path), n_ctx=n_ctx, n_gpu_layers=n_gpu_layers, verbose=False,
                             use_mmap=True, use_mlock=False, **extra)
        except (ValueError, RuntimeError, OSError) as exc:
            last = exc
            try:
                fresh = time.time() - path.stat().st_mtime < 300
            except OSError:
                fresh = False
            if not fresh or attempt == LOAD_RETRIES - 1:
                raise
            sleep(LOAD_WAIT)
    raise last  # pragma: no cover


def _engine(path: Path, n_ctx: int, n_gpu_layers: int):
    try:
        from . import gpu  # noqa: PLC0415
        gpu.activate()  # GPU 版が入っていれば、読み込む前にそちらを先に見せる
        from llama_cpp import Llama  # noqa: PLC0415
    except ImportError as exc:
        raise ProviderError(
            "内蔵エンジン（llama-cpp-python）が入っていません。run.bat を実行し直すか、"
            "pip install llama-cpp-python --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu"
        ) from exc
    except (RuntimeError, OSError) as exc:  # 入っているのに、要る DLL が無くて読めない
        raise ProviderError("内蔵エンジンを読み込めません。Company を入れ直しても直らないときは、Microsoft の "
                            f"Visual C++ 再頒布可能パッケージ（x64）を入れてください。元のエラー: {str(exc)[:300]}") from exc
    key = (str(path), n_ctx, n_gpu_layers)
    with _ENGINE_LOCK:
        _touch()
        if key not in _ENGINES:
            _ENGINES.clear()  # メモリを食うので同時に1つだけ保持する
            n_ctx_use, layers, extra = n_ctx, n_gpu_layers, {}
            if n_gpu_layers == -1:  # 「おまかせ」のときだけ、機械に合わせて載せ方を決める
                from . import hardware  # noqa: PLC0415
                p = hardware.plan(path.stat().st_size, hardware.gguf_block_count(path), n_ctx)
                n_ctx_use, layers = p["n_ctx"], p["n_gpu_layers"]
                if p["flash_attn"]:
                    extra["flash_attn"] = True
                if p["kv_q8"]:
                    extra.update(type_k=8, type_v=8)  # GGML_TYPE_Q8_0
                if p["slow"]:
                    extra["_no_extra_bufts"] = True
                LAST_PLAN.clear()
                LAST_PLAN.update(p)
            try:
                try:
                    _ENGINES[key] = _load_with_retry(Llama, path, n_ctx_use, layers, extra=extra)
                except (TypeError, ValueError, RuntimeError):
                    if not extra:
                        raise
                    # 古い llama-cpp-python は flash_attn や KV の型を知らない。縮めずに読み直す
                    _ENGINES[key] = _load_with_retry(Llama, path, n_ctx_use, layers)
            except (MemoryError, ValueError, RuntimeError, OSError) as exc:
                # 大きい模型が読めないときは、理由を機械の数字で言う（「動かない」だけでは直せない）
                from . import hardware  # noqa: PLC0415
                f = hardware.fit(path.stat().st_size if path.exists() else 0, n_ctx)
                raise ProviderError(f"模型 {path.name} を読み込めません。{f['note']}（{hardware.status(n_ctx)['summary']}）。元のエラー: {str(exc)[:200]}") from exc
        return _ENGINES[key]


MIN_ANSWER_TOKENS = 256   # 推測の値。答えを書く余りがこれより少ないときは、生成させずに「文脈がいっぱい」として扱う
PER_MESSAGE_TOKENS = 8    # 推測の値。チャットの雛形が 1 通ごとに足す字句（役割の印と区切り）の見積もり


def _context_of(engine, fallback: int) -> int:
    """エンジンが実際に持っている文脈の長さ。機械に合わせて縮めて読み込んだときは、設定の値より小さい。"""
    n_ctx = getattr(engine, "n_ctx", None)
    try:
        value = int(n_ctx()) if callable(n_ctx) else int(n_ctx or 0)
    except (TypeError, ValueError, AttributeError, RuntimeError):  # 閉じたエンジンや、古い版の違う形
        value = 0
    return value if value > 0 else fallback


def planned_context(model_id: str, n_ctx: int = 8192, n_gpu_layers: int = -1) -> int:
    """そのモデルを読み込むときに、実際に使う文脈の長さ。「おまかせ」では、メモリが足りないと 4096 に縮む。

    道具の結果や働き方の文の長さは、設定の値ではなく、この値に合わせる。縮んだのに設定の値のつもりで渡すと、
    2 回目の道具の結果で文脈が溢れる。読み込み済みならその値を、まだなら同じ計算（hardware.plan）の結果を返す。"""
    path = model_path(model_id)
    engine = _ENGINES.get((str(path), n_ctx, n_gpu_layers))  # 鍵は取らない。生成中の鍵を待つと、次の役職が何分も始まらない
    if engine is not None:
        return _context_of(engine, n_ctx)
    if n_gpu_layers != -1:
        return n_ctx
    try:
        from . import hardware  # noqa: PLC0415
        return int(hardware.plan(path.stat().st_size, hardware.gguf_block_count(path), n_ctx)["n_ctx"])
    except (OSError, KeyError, TypeError, ValueError):
        return n_ctx  # モデルがまだ無い、読めない。見込みを出せないので、設定の値のまま


def _count_tokens(engine, text: str) -> int:
    """エンジンの字句器で数える。無ければ 4 文字 1 トークンで概算する。"""
    tokenize = getattr(engine, "tokenize", None)
    if tokenize is not None:
        try:
            return len(tokenize(text.encode("utf-8"), add_bos=False))
        except RuntimeError:   # llama.cpp が数えられないとき。例外の文には渡した本文が丸ごと入るので、記録に出さない
            print(f"字句を数えられないので、長さ（{len(text)} 文字）から見積もります", file=sys.stderr)
    return max(1, len(text) // 4) if text else 0


def tool_line(t: ToolSpec) -> str:
    """道具の一覧の 1 行。内蔵エンジンは道具を指示の文に書くので、1 行の長さがそのまま文脈を使う。"""
    props = t.parameters.get("properties", {})
    required = set(t.parameters.get("required", []))
    args = ", ".join(f"{k}{'' if k in required else '?'}: {v.get('description', v.get('type', ''))}" for k, v in props.items())
    return f"- {t.name}({args}) — {t.description}"


def tool_instructions(tools: list[ToolSpec]) -> str:
    if not tools:
        return ""
    lines = [
        "",
        "# ツールの使い方",
        "ツールを使うときは、次の形式**だけ**を返してください（前後に文章を付けない）:",
        '<tool_call>{"name": "ツール名", "arguments": {"引数": "値"}}</tool_call>',
        "1回の返答で呼べるツールは1つです。結果はユーザーのメッセージとして返ってきます。",
        "ツールが不要になったら、タグを使わず普通の文章で答えてください。",
        "",
        "使えるツール:",
    ]
    lines += [tool_line(t) for t in tools]
    # 小さいモデルは説明だけだと書式を落とす。1つ例を見せると安定する。
    first = tools[0]
    example_args = {k: "..." for k in first.parameters.get("required", [])}
    lines += [
        "",
        "例:",
        f"ユーザー: {first.description.split('。')[0]}",
        f'あなた: <tool_call>{json.dumps({"name": first.name, "arguments": example_args}, ensure_ascii=False)}</tool_call>',
    ]
    return "\n".join(lines)


# 仕事の文の最後に足す一言。小さいモデルは、道具の使い方を system に書いただけでは、計画や手順の文を答えにして、
# 道具を 1 回も呼ばない（3B の実走で、作る役職も読む指示の役職も 3 回中 0 回。足すと 3 回中 3 回）。文は推測で決めた
FIRST_CALL_NOTE = ("\n\nまず、道具を 1 つだけ呼んでください。計画や手順は書かず、"
                   '<tool_call>{"name": "道具の名前", "arguments": {…}}</tool_call> の形だけを返してください。')
AFTER_RESULT_NOTE = ("\n\nこの結果で指示に答えられるなら、道具を呼ばずに、答えだけを文で書いてください。"
                     "足りないときだけ、まだ試していない道具を 1 つ呼んでください。")


def _first_json_object(text: str, start: int) -> tuple[str, int, int] | None:
    """start 以降の最初の { から、括弧の釣り合う } までを返す（文字列の中の括弧は数えない）。"""
    i = text.find("{", start)
    if i < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for j in range(i, len(text)):
        c = text[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[i:j + 1], i, j + 1
    return None


_TOOL_BLOCK = re.compile(_FENCE + r"\s*\{[^`]*?\"name\"\s*:[^`]*?\"arguments\"\s*:[^`]*?\}\s*```", re.S)


def strip_tool_shapes(raw: str) -> str:
    """道具を渡していない回の返事から、道具の呼び出しの形（タグ、``` の囲みの塊、裸の JSON）を落として文だけを残す。
    落とさないと、作業の結果に道具の JSON がそのまま載る。"""
    text = raw.replace("<tool_call>", "").replace("</tool_call>", "")
    text = _TOOL_BLOCK.sub("", text)
    start = text.find("{")
    while start != -1:
        found = _first_json_object(text, start)
        if not found:
            break
        body, a, b = found
        try:
            obj = json.loads(body, strict=False)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and "name" in obj and "arguments" in obj:
            text = text[:a] + text[b:]
            start = text.find("{", a)
        else:
            start = text.find("{", b)
    return text.strip()


# 返事の頭が、道具の呼び出しの JSON（``` の囲みつきも含む）。読めなかったときに、答えの文と区別するのに使う
_CALL_SHAPE = re.compile(r"\s*(?:" + _FENCE + r'\s*)?\{\s*"name"\s*:')


_FENCE_EDGES = re.compile(r"\A\s*" + _FENCE + r"\s*|\s*```\s*\Z")


def _is_call(data: Any, tagged: bool, known: Collection[str] | None) -> bool:
    """読めた JSON が、道具の呼び出しか。<tool_call> のタグの無い JSON は、arguments か parameters があるか、
    名前が渡した道具にあるときだけ（答えに載った package.json の塊を、道具の呼び出しと読まない）。"""
    if not isinstance(data, dict) or not isinstance(data.get("name"), str):
        return False
    return tagged or "arguments" in data or "parameters" in data or (known is not None and data["name"] in known)


def parse_tool_call(text: str, known: Collection[str] | None = None) -> tuple[str, ToolCall | None]:
    """返答からツール呼び出しを取り出す。無ければ (本文, None)。known は、渡した道具の名前。

    小さいモデルは </tool_call> を閉じずに <tool_call> を何個も続けて吐くことがある（Windows の実走で 1,300 トークン分出た）。
    最初の 1 個だけを、括弧の釣り合いで切り出す。残りは捨てる（次のターンで道具の結果を見てから続ける）。"""
    raw, at, tagged = None, 0, False
    tag = text.find("<tool_call>")
    if tag >= 0:
        found = _first_json_object(text, tag)
        if found:
            raw, at, tagged = found[0], tag, True
    if raw is None:
        m = JSON_BLOCK_RE.search(text)
        if m:
            raw, at = m.group(1), m.start()
    if raw is None:
        # 1.5B は <tool_call> を付けずに {"name": ..., "arguments": ...} だけを吐くことがある（Windows の実走 run 35）。
        # 本文がその 1 個の JSON だけなら道具の呼び出しとして読む。``` を開いたまま閉じずに終わった返事も、同じに読む
        stripped = _FENCE_EDGES.sub("", text).strip()
        if stripped.startswith("{") and stripped.endswith("}") and '"name"' in stripped:
            found = _first_json_object(stripped, 0)
            if found and found[2] >= len(stripped) - 1:
                raw = found[0]
    if raw is None:
        return text.strip(), None
    try:
        data = json.loads(raw, strict=False)  # 小さいモデルは、文字列の中に改行をそのまま書く（書き込むファイルの中身）
    except json.JSONDecodeError:
        return text.strip(), None
    if not _is_call(data, tagged, known):
        return text.strip(), None
    args = data.get("arguments") or data.get("parameters") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args, strict=False)
        except json.JSONDecodeError:
            args = {"_raw": args}
    if not isinstance(args, dict):
        args = {"_raw": args}  # 配列や数字。道具の側が「引数が不正です」と返して、モデルに直させる
    return text[:at].strip(), ToolCall(id=f"call_{abs(hash(raw)) % 10**8}", name=data["name"], arguments=args)


MAX_CALLS = 3   # 1 回の返事から実行する道具の数の上限（値は推測）


def more_calls(raw: str, first: ToolCall, known: Collection[str]) -> list[ToolCall]:
    """最初の呼び出しの後ろに、別の ``` の囲みで並んだ呼び出し。

    3B は「読む」と「書く」を 1 回の返事に並べて書く。最初だけを実行すると、書き込みが毎回捨てられ、モデルは済んだと思って
    また読むので、何も作らないまま終わる（B-057 の実走）。同じ呼び出しの繰り返しと、知らない道具は数えない。
    同じ返事で読んだファイルへの書き込みは、中身を見ずに書いた物なので、読んだ結果を見てから書かせる。"""
    calls = [first]
    for block in JSON_BLOCK_RE.finditer(raw):
        _, call = parse_tool_call(block.group(0), known)
        if call is None or call.name not in known:
            break
        if any((c.name, c.arguments) == (call.name, call.arguments) for c in calls):
            continue
        path = call.arguments.get("path")
        if call.name in ("write_file", "edit_file") and any(c.name == "read_file" and c.arguments.get("path") == path for c in calls):
            break
        calls.append(call)
        if len(calls) >= MAX_CALLS:
            break
    return calls[1:]


def enough_calls(text: str) -> bool:
    """書きかけの返事に、もう実行する分の呼び出しがそろったか。上限まで並んだか、同じ囲みが 2 回出たら、そろったとみなす。"""
    blocks = [b for b in JSON_BLOCK_RE.findall(text) if _CALL_SHAPE.match(b)]
    return len(blocks) >= MAX_CALLS or len(set(blocks)) < len(blocks)


def broken_call(raw: str, known: Collection[str]) -> bool:
    """返事の頭が道具の呼び出しの JSON の形なのに、読めなかったか。答えに載っただけの JSON（読めて、呼び出しではない物）は数えない。"""
    if not _CALL_SHAPE.match(raw):
        return False
    found = _first_json_object(raw, 0)
    if not found:
        return True  # 括弧が閉じていない（途中で終わった）
    try:
        return _is_call(json.loads(found[0], strict=False), False, known)
    except json.JSONDecodeError:
        return True


ANSWER_SHARE = 4         # 答えを書く余りに空ける、文脈の割合の逆数（4 分の 1。値は推測）
STUB_CHARS = 240         # 古い道具の結果を頭だけにするときに残す文字数（値は推測）
MIN_RESULT_TOKENS = 96   # 最後の道具の結果を切り詰めるときに、残す最低の字句の数（値は推測）
_RESULT_HEAD = '<tool_result name="'
_STUB_NOTE = "\n…（前の結果なので、ここから先を省きました。要るときは、同じ道具でもう一度読んでください）\n</tool_result>"
_CLIP_NOTE = "\n…（文脈に入りきらないので、ここから先を省きました）\n</tool_result>"


def _is_result(message: dict) -> bool:
    """道具の結果を運ぶ発話か（BuiltinProvider.tool_results が作る形）。指示の文と、やり直しの一言は縮めない。"""
    return message.get("role") == "user" and str(message.get("content") or "").startswith(_RESULT_HEAD)


def _stub(content: str) -> str:
    """古い道具の結果を、頭だけにする。縮まらない短い結果は、そのまま返す。"""
    if len(content) <= STUB_CHARS + len(_STUB_NOTE):
        return content
    head = content[:STUB_CHARS]
    nl = head.rfind("\n")
    return (head[:nl] if nl > STUB_CHARS // 2 else head) + _STUB_NOTE


def _clip_to(engine, content: str, limit: int) -> str:
    """道具の結果を、字句の数が limit に収まる所まで切り詰める。文字と字句の比は中身で変わるので、数え直しながら縮める。"""
    # 結果の後ろに足した一言（AFTER_RESULT_NOTE）は残す。後ろから切るので、分けないと、長い結果のときだけ消える
    note = AFTER_RESULT_NOTE if content.endswith(AFTER_RESULT_NOTE) else ""
    content = content.removesuffix(AFTER_RESULT_NOTE)
    have, keep, cut = _count_tokens(engine, content + note), len(content), content + note
    for _ in range(8):
        if have <= limit:
            break
        keep = max(1, int(keep * limit / max(1, have) * 0.95))
        cut = content[:keep] + _CLIP_NOTE + note
        have = _count_tokens(engine, cut)
    return cut


def answer_room(ctx: int, max_tokens: int) -> int:
    """答えを書くために空けておく字句の数。道具の呼び出し（書き込むファイルの中身を含む）も、ここに書く。"""
    return min(max_tokens, max(MIN_ANSWER_TOKENS, ctx // ANSWER_SHARE))


def fit_messages(engine, messages: list[dict], ctx: int, room: int) -> tuple[list[dict], int]:
    """履歴を文脈に収める。返すのは、エンジンに渡す発話の並びと、数えた字句の数。元の並びは書き換えない。

    道具の結果は、読んだあとは要点しか要らないのに、履歴に全文が残り続ける。文脈の小さいモデルでは、
    2 つ目の結果で文脈が埋まり、読んでから書く仕事が、書く前に打ち切られていた。
    古い結果から順に頭だけにし、それでも入らなければ、最後の結果を空いている分に切り詰める。
    毎回、元の履歴から同じ順で決めるので、いちど縮めた結果は次の回も同じ形になる（先頭からの一致が崩れず、エンジンの読み直しが増えない）。
    """
    def size(message: dict) -> int:
        return _count_tokens(engine, str(message.get("content") or "")) + PER_MESSAGE_TOKENS

    sizes = [size(m) for m in messages]
    total = sum(sizes)
    if total + room <= ctx:
        return messages, total
    fitted = list(messages)
    results = [i for i, m in enumerate(fitted) if _is_result(m)]
    for i in results[:-1]:
        if total + room <= ctx:
            break
        content = str(fitted[i]["content"])
        short = _stub(content)
        if short == content:
            continue
        fitted[i] = {**fitted[i], "content": short}
        shrunk = size(fitted[i])
        total += shrunk - sizes[i]
        sizes[i] = shrunk
    if total + room > ctx and results:
        last = results[-1]
        free = ctx - (total - sizes[last])  # 最後の結果と答えに使える字句の数
        # 答えの余りを空けて残る分を結果に使う。それでは結果がほとんど残らないときは、半分ずつに分ける（答えには最低の余りを残す）
        spare = max(free - room, min(free // 2, free - MIN_ANSWER_TOKENS))
        if MIN_RESULT_TOKENS <= spare < sizes[last]:
            fitted[last] = {**fitted[last], "content": _clip_to(engine, str(fitted[last]["content"]), spare - PER_MESSAGE_TOKENS)}
            total += size(fitted[last]) - sizes[last]
    return fitted, total


def with_call_note(history: list[dict]) -> list[dict]:
    """その回にすることの一言を足した並びを返す。元の履歴は書き換えないので、画面と記録には出ない。

    道具の結果がまだ無い回は、仕事の文の最後に「まず道具を」を足す。結果が載ったら外し、いちばん新しい結果の後ろに
    「答えられるなら答えを」を足す。「まず道具を」を残すと、3B は上限まで道具を呼び続け、答えを書かなかった（実走）。
    外すと仕事の文から後ろは計算し直しになるが、長い system（働き方の文と道具の一覧）は先頭からの一致に残る。"""
    if any(_is_result(m) for m in history):
        last = history[-1]
        if not _is_result(last):
            return history
        return [*history[:-1], {**last, "content": str(last.get("content") or "") + AFTER_RESULT_NOTE}]
    for i, message in enumerate(history):
        if message.get("role") == "user" and not _is_result(message):
            noted = {**message, "content": str(message.get("content") or "") + FIRST_CALL_NOTE}
            return [*history[:i], noted, *history[i + 1:]]
    return history


class _NoRoom(Exception):
    """答えを書く余りが文脈に無い。"""


class BuiltinProvider:
    """アプリ内で llama.cpp を動かす。履歴は OpenAI 形式の dict。"""

    name = "builtin"

    def __init__(self, model: str, n_ctx: int = 8192, n_gpu_layers: int = -1, max_tokens: int = 2048):
        self.model_id = model
        self.path = model_path(model)
        self.n_ctx = n_ctx
        self.n_gpu_layers = n_gpu_layers
        self.max_tokens = max_tokens

    def list_models(self) -> list[str]:
        return [m["id"] for m in list_models() if m["downloaded"]]

    def user_message(self, text: str) -> Any:
        return {"role": "user", "content": text}

    def tool_results(self, results: list[tuple[ToolCall, str]]) -> list[Any]:
        # tool ロールを知らないテンプレートが多いので、ユーザー発話として渡す
        body = "\n\n".join(f"<tool_result name=\"{call.name}\">\n{output}\n</tool_result>" for call, output in results)
        return [{"role": "user", "content": body}]

    def complete(self, system, history, tools, temperature) -> Turn:
        if not self.path.exists():
            raise ProviderError(f"モデルがまだダウンロードされていません: {self.model_id}。「設定」から取得してください。")
        engine = _engine(self.path, self.n_ctx, self.n_gpu_layers)
        _touch()
        ctx = _context_of(engine, self.n_ctx)
        messages = [{"role": "system", "content": system + tool_instructions(tools)}, *(with_call_note(history) if tools else history)]
        on_delta = getattr(self, "on_delta", None)
        finish = None
        roomy = False
        try:
            with _ENGINE_LOCK:
                # 答えを書く余りを先に数える。余りが無いまま生成させると、llama.cpp は残りの数字句だけを書いて黙って切り、
                # 切れた道具の呼び出しが答えとして残る（Windows の実走で、答えが read_file の JSON の途中で終わった）
                room = answer_room(ctx, self.max_tokens)
                messages, asked = fit_messages(engine, messages, ctx, room)
                if asked + MIN_ANSWER_TOKENS > ctx:
                    raise _NoRoom
                roomy = asked + room <= ctx
                if on_delta is None:
                    resp = engine.create_chat_completion(
                        messages=messages, temperature=temperature, max_tokens=self.max_tokens, repeat_penalty=1.15,
                        stop=["</tool_call>", "<tool_result", "\n<tool_call>"],
                    )
                    finish = ((resp.get("choices") or [{}])[0] or {}).get("finish_reason")
                else:
                    # 生成中の文字を流す。使い終わるまで _ENGINE_LOCK を持つ（llama.cpp は同時に1つ）
                    parts: list[str] = []
                    usage_seen: dict = {}
                    for chunk in engine.create_chat_completion(
                        messages=messages, temperature=temperature, max_tokens=self.max_tokens, repeat_penalty=1.15,
                        stop=["</tool_call>", "<tool_result", "\n<tool_call>"], stream=True,
                    ):
                        choice = (chunk.get("choices") or [{}])[0] or {}
                        delta = (choice.get("delta") or {}).get("content") or ""
                        if delta:
                            parts.append(delta)
                            on_delta(delta)
                        finish = choice.get("finish_reason") or finish
                        if chunk.get("usage"):
                            usage_seen = chunk["usage"]
                        if tools and "`" in delta and enough_calls("".join(parts)):
                            finish = "stop"
                            break   # 残りは実行しない。止めないと、同じ囲みを出力の上限まで書き続けて 8 分かかった（3B の実走）
                    text_out = "".join(parts)
                    if not usage_seen:
                        # llama.cpp のストリームは usage を返さない。字句器で数える（トークン上限の判定に使うため）
                        usage_seen = {
                            "prompt_tokens": _count_tokens(engine, "\n".join(m.get("content") or "" for m in messages)),
                            "completion_tokens": _count_tokens(engine, text_out),
                        }
                    resp = {"choices": [{"message": {"content": text_out}}], "usage": usage_seen}
        except _NoRoom:
            raise ProviderError(self._context_text(ctx), "context_too_long") from None
        except Exception as exc:
            msg = str(exc)
            if "exceed" in msg or "context" in msg.lower():
                raise ProviderError(self._context_text(ctx), "context_too_long") from exc
            raise ProviderError(f"内蔵エンジンのエラー: {exc}") from exc

        raw = (resp["choices"][0]["message"].get("content") or "")
        usage = resp.get("usage") or {}
        cut = False
        if finish == "length":
            # length は、出力の上限まで書いたか、文脈の端に当たったかのどちらか。llama.cpp は出力の上限を文脈の残りに縮めるので、
            # 上限より手前で切れていれば、文脈の端。どちらの返事も途中で切れているので、答えにも道具の呼び出しにもしない
            # 文脈の端でも、答えの余りを空けてあったなら、余りを使い切るほど長い返事を書いたということ。短く書き直させれば入る
            written = int(usage.get("completion_tokens", 0))
            if written + max(8, self.max_tokens // 50) < self.max_tokens and not roomy:  # 字句の数え直しのずれを見込む
                raise ProviderError(self._context_text(ctx), "context_too_long")
            cut = True
        return self._turn_from(raw, usage, tools, cut)

    def _context_text(self, ctx: int) -> str:
        if ctx < self.n_ctx:
            return (f"コンテキスト長（{ctx}）を超えました。メモリが足りないので、設定の {self.n_ctx} から {ctx} に縮めて動かしています。"
                    "ほかのアプリを閉じてメモリを空けるか、小さいモデルを選んでください。")
        return f"コンテキスト長（{ctx}）を超えました。設定でコンテキスト長を増やすか、ターン数を減らしてください。"

    def _turn_from(self, raw: str, usage: dict[str, Any], tools: list[Any], cut: bool = False) -> Turn:
        if tools:
            known = {str(getattr(tool, "name", "")) for tool in tools}
            text, call = parse_tool_call(raw, known)
            malformed = call is None and broken_call(raw, known)
            calls = [call, *more_calls(raw, call, known)] if call else []
        else:
            # 道具を渡していないのに道具の形を書いたら、それは答えではないので文だけを残す（上限で答えを書かせる 1 回）
            text, call, malformed, calls = strip_tool_shapes(raw), None, False, []
        return Turn(
            text=text,
            tool_calls=calls,
            assistant_message={"role": "assistant", "content": raw.strip() + ("</tool_call>" if call and "</tool_call>" not in raw else "")},
            usage={"input": int(usage.get("prompt_tokens", 0)), "output": int(usage.get("completion_tokens", 0))},
            cut=cut and call is None,
            malformed=malformed,
        )
