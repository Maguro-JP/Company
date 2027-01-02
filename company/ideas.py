"""アイデアと提案を出す（社内の企画部門の仕事）。

出どころは 3 つで、上から順に使う。
1. IDEAMAN（社内に採用した企画部門）。MCP がつながれば、裏で考え続けて溜めた案を受け取る
2. 気づき: 会社の今の状態（予定のままの席、つながっていない相手、答えの無い判断待ち、落ちた実行）から、
   次の一手を提案にする。事実から出すので外れが少ない
3. 着想: 会社の材料（課の仕事、最近のコミットの語）と、遠い操作・試し方を掛け合わせる（SCAMPER と同じ原理。
   LLM もネットも要らない）

出した案は data/ideas.jsonl に溜め、👍 / 👎 で評価する。IDEAMAN の案は評価を IDEAMAN に返して育てる。
「指示にする」で、案をそのまま役職への指示にできる（人が選び、AI が動く）。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .proc import hidden
from .config import DATA_DIR, ROOT

IDEAS_PATH = DATA_DIR / "ideas.jsonl"
_LOCK = threading.Lock()

ASPECTS = ["順番", "待ち時間", "失敗したときの扱い", "最初の 1 分", "片付け", "見え方", "手数", "記録の残り方", "人に渡すところ", "止め方"]
OPERATIONS = ["半分にする", "逆の順でやる", "1 つにまとめる", "2 つに分ける", "自動にする", "人に見せる形にする", "先に済ませておく", "やめてみる"]
PROBES = ["まず 15 分だけ試して捨てる", "5 件だけ手で作ってみる", "1 人分だけ作って見せる", "今日の実行 1 回で確かめる", "数字を 1 つ決めて測る"]
QUESTIONS = ["なぜ今の形なのか", "無くしたら誰が困るのか", "10 倍に増えたらどこが詰まるのか"]


# ---------------------------------------------------------------- 保存

def _read(path: Path | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """溜めた案と、案として読めない行。"""
    path = path or IDEAS_PATH
    if not path.exists():
        return [], []
    rows, broken = [], []
    for line in path.read_text(encoding="utf-8").split("\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            row = None
        if isinstance(row, dict) and "id" in row:
            rows.append(row)
        else:
            broken.append(line)
    return rows, broken


def _load(path: Path | None = None) -> list[dict[str, Any]]:
    return _read(path)[0]


@contextmanager
def editing(path: Path | None = None) -> Iterator[list[dict[str, Any]]]:
    """溜めた案を書き換える。読んでから書くまでロックを持つので、中で外の相手を呼ばない（待つ間に、評価と採用が止まる）。

    読めない行は、そのまま書き戻す。捨てると、手で直し損ねた案が、次の評価や採用で消える。"""
    with _LOCK:
        rows, broken = _read(path)
        before = json.dumps(rows)
        yield rows
        if json.dumps(rows) != before:
            _save(rows, path, broken)


def _save(rows: list[dict[str, Any]], path: Path | None = None, broken: list[str] | None = None) -> None:
    path = path or IDEAS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(line + "\n" for line in (*(json.dumps(r, ensure_ascii=False) for r in rows), *(broken or ()))), encoding="utf-8")
    tmp.replace(path)


def listing(limit: int = 50, path: Path | None = None) -> list[dict[str, Any]]:
    rows = _load(path)
    return list(reversed(rows))[:limit]


def _add(rows: list[dict[str, Any]], text: str, kind: str, source: str, **extra: Any) -> dict[str, Any] | None:
    key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]
    if any(r["id"] == key for r in rows):
        return None  # 同じ案は二度出さない
    row = {"id": key, "text": text, "kind": kind, "source": source, "score": 0,
           "status": "new", "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **extra}
    rows.append(row)
    return row


# ---------------------------------------------------------------- 材料

def materials(root: Path | None = None) -> list[str]:
    """会社の材料。課の名前と、最近のコミットの題の名詞らしい語。"""
    from . import org  # noqa: PLC0415
    words: list[str] = []
    for trail, node in org.walk(org.load()):
        if node.get("kind") == "section":
            words.append(str(node["name"]).rstrip("課"))
    try:
        log = subprocess.run(["git", "log", "-30", "--format=%s"], cwd=root or ROOT, capture_output=True,
                             text=True, timeout=5, check=False, **hidden()).stdout
        for w in re.findall(r"[ァ-ヴー]{3,}|[一-龥]{2,6}", log):
            words.append(w)
    except (OSError, subprocess.SubprocessError):
        pass
    seen, out = set(), []
    for w in words:
        if w not in seen and 2 <= len(w) <= 12:
            seen.add(w)
            out.append(w)
    return out


# ---------------------------------------------------------------- 気づき（状態から出す提案）

def insights() -> list[tuple[str, str]]:
    """(提案の文, 役職) の組。会社の状態の事実から出す。"""
    from . import partners  # noqa: PLC0415
    from .config import DATA_DIR as D  # noqa: PLC0415
    out: list[tuple[str, str]] = []
    plist = partners.load()
    planned = [p for p in plist if p.get("planned")]
    if planned:
        p = random.choice(planned)
        out.append((f"席「{p['name']}」はまだ予定のままです。{p.get('about', '')}を受け持つ口を 1 つ決め、まず 15 分で試せる形を作ってください。", "cto"))
    pending = (ROOT / "docs" / "reports" / "pending.md")
    if pending.exists():
        blocks = re.split(r"\n## ", pending.read_text(encoding="utf-8"))
        open_items = [b.splitlines()[0] for b in blocks if "- 答え:\n" in b + "\n" and re.search(r"- 答え:\s*$", b, re.M)]
        if open_items:
            out.append((f"判断待ち「{open_items[0][:40]}」に答えが付いていません。推す案のまま進めてよいか、オーナーに 1 行で聞いてください。", "ceo"))
    runs = D / "runs.csv"
    if runs.exists():
        lines = runs.read_text(encoding="utf-8").splitlines()[1:][-20:]
        bad = [ln for ln in lines if ln.endswith(",error") or ln.endswith(",max_turns")]
        if bad:
            out.append((f"直近 20 回の実行のうち {len(bad)} 回が途中で止まっています。止まった回の記録を読み、原因を 1 つ直してください。", "cto"))
    return out


# ---------------------------------------------------------------- 着想（掛け合わせ）

def spark(mats: list[str], rng: random.Random | None = None) -> tuple[str, str]:
    rng = rng or random.Random()
    m = rng.choice(mats) if mats else "会社"
    a = rng.choice(ASPECTS)
    if rng.random() < 0.7:
        return f"{m}の{a}を{rng.choice(OPERATIONS)}。{rng.choice(PROBES)}。", "提案"
    return f"{m}の{a}は、{rng.choice(QUESTIONS)}。", "問い"


# ---------------------------------------------------------------- IDEAMAN

def _ideaman() -> dict[str, Any] | None:
    from . import partners  # noqa: PLC0415
    p = next((x for x in partners.load() if x["id"] == "ideaman"), None)
    if not p or not p.get("mcp") or not (p["mcp"].get("cwd") or p["mcp"].get("url")):
        return None  # clone が見つからないときは起こさない（無駄に待たせない）
    return p


def from_ideaman(n: int = 2) -> list[dict[str, Any]]:
    from . import partners  # noqa: PLC0415
    p = _ideaman()
    if not p:
        return []
    out = []
    try:
        for _ in range(n):
            res = partners.call_tool(p, "ideaman_receive_idea", {})
            text = partners._text_of(res)
            if res.get("isError") or not text.strip():
                break
            m = re.search(r'"id"\s*:\s*(\d+)', text) or re.search(r"#(\d+)", text)
            body = text
            try:
                data = json.loads(text)
                body = data.get("text") or data.get("idea") or text
                m = m or (re.match(r"(\d+)", str(data.get("id", ""))) if data.get("id") else None)
            except (json.JSONDecodeError, AttributeError):
                pass
            out.append({"text": str(body).strip(), "ideaman_id": int(m.group(1)) if m else None})
    except Exception:  # noqa: BLE001  # IDEAMAN が止まっていても、自前の案で続ける
        return out
    return out


# ---------------------------------------------------------------- 出す・評価・採用

def generate(count: int = 5, path: Path | None = None, use_ideaman: bool = True, seed: int | None = None) -> dict[str, Any]:
    """案を count 件ほど出して溜める。出どころの内訳も返す。"""
    made: list[dict[str, Any]] = []
    # 時間のかかる物を先に集める。溜めた案を読んだあとに待つと、その間の評価と採用を古い中身で上書きする
    received = from_ideaman(min(2, count)) if use_ideaman else []
    noticed = insights()
    mats = materials()
    rng = random.Random(seed)
    with editing(path) as rows:
        for item in received:
            r = _add(rows, item["text"], "提案", "IDEAMAN", ideaman_id=item.get("ideaman_id"))
            if r:
                made.append(r)
        for text, role in noticed:
            if len(made) >= count:
                break
            r = _add(rows, text, "提案", "気づき", role=role)
            if r:
                made.append(r)
        tries = 0
        while len(made) < count and tries < count * 6:
            tries += 1
            text, kind = spark(mats, rng)
            r = _add(rows, text, kind, "着想", role="ceo")
            if r:
                made.append(r)
    return {"made": made, "sources": sorted({m["source"] for m in made})}


def rate(idea_id: str, score: int, path: Path | None = None) -> dict[str, Any]:
    with editing(path) as rows:
        row = next((r for r in rows if r["id"] == idea_id), None)
        if not row:
            return {"error": "その案はありません"}
        row["score"] = max(-1, min(1, int(score)))
    if row.get("source") == "IDEAMAN" and row.get("ideaman_id") is not None:
        p = _ideaman()
        if p:
            try:
                from . import partners  # noqa: PLC0415
                partners.call_tool(p, "ideaman_rate_idea", {"idea_id": row["ideaman_id"], "score": row["score"]})
                row["returned"] = True
            except Exception:  # noqa: BLE001
                row["returned"] = False
            # returned は上の保存より後に決まる。保存し直さないとファイルに残らなかった
            with editing(path) as rows:
                for r in rows:
                    if r["id"] == idea_id:
                        r["returned"] = row["returned"]
    return row


def adopt(idea_id: str, path: Path | None = None) -> dict[str, Any]:
    """案を採用し、役職への指示の文にして返す。"""
    with editing(path) as rows:
        row = next((r for r in rows if r["id"] == idea_id), None)
        if not row:
            return {"error": "その案はありません"}
        row["status"] = "adopted"
    instruction = row["text"] if row["kind"] == "提案" else f"次の問いを考え、答えを 3 行以内で書いてください。{row['text']}"
    return {"id": idea_id, "instruction": instruction, "role": row.get("role") or "ceo"}
