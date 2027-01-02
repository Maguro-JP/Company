"""外のタスク管理（Todoist、GitHub Issues、MCP を持つ任意のサービス）を、会社のタスクの帳簿につなぐ。

オーナーが普段使っている所に積んだ仕事を社員が拾い、終えたら向こうでも完了にする。
向こうの帳簿を正とし、こちらは写しを持つ（二重に管理させないため）。MCP を持つサービス（Linear、Notion、
Jira、Asana など）は、道具を丸ごと社員と Company の /mcp に渡す。向こうの仕様に合わせた写しは作らない。
鍵は data/task_links.json に置き、リポジトリにも外にも出さない。
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from . import net, partners, tasks
from .config import DATA_DIR

LINKS_PATH = DATA_DIR / "task_links.json"
KINDS = {
    "todoist": "Todoist",
    "github": "GitHub Issues",
    "mcp": "MCP を持つサービス（Linear、Notion、Jira、Asana など）",
}
TIMEOUT = 20
MAX_PAGES = 20    # 1 回の同期で読むページの上限。トークンの無い GitHub は半分（1 時間に 60 回までで、同期は 15 分ごとのため）
_LOCK = threading.Lock()        # つなぎ先の一覧
_SYNC_LOCK = threading.Lock()   # 勤務と画面の同期が重なって、同じ仕事を 2 件積まないように、取り込みは 1 つずつ
_SEEN_LOCK = threading.Lock()   # 取り込んだ仕事の控え


class LinksReadError(RuntimeError):
    """既存のファイルを読めないため、書き換えを中止する。"""


Http = Callable[[str, str, dict[str, str], bytes | None], Any]


def _http(method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> Any:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with net.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}（鍵や置き場を確かめてください）") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"つながりません: {getattr(exc, 'reason', exc)}") from exc
    return json.loads(raw) if raw.strip() else None


def _read(path: Path, kind: type, what: str) -> Any:
    """無いときは空、読めないときは LinksReadError。読めない物を空とみなして上書きすると、元の中身が全部消えるため。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))   # 手で直すと BOM が付くことがある
        if not isinstance(data, kind) or not all(isinstance(r, dict) for r in (data.values() if kind is dict else data)):
            raise ValueError("中身の形が違います")
        return data
    except FileNotFoundError:
        return kind()
    except (OSError, ValueError) as exc:
        raise LinksReadError(f"{what}（{path.name}）を読めないため、元のファイルを変更しませんでした: {exc}") from exc


def _load(path: Path | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    """strict は、書き換える前の読み込みに使う。"""
    try:
        return _read(path or LINKS_PATH, list, "つなぎ先の一覧")
    except LinksReadError:
        if strict:
            raise
        return []


def _save(rows: Any, path: Path | None = None) -> None:
    path = path or LINKS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def public(link: dict[str, Any]) -> dict[str, Any]:
    """画面と MCP に返す形。鍵は伏せる。"""
    return {k: v for k, v in link.items() if k != "token"} | {"has_token": bool(link.get("token")),
                                                               "kind_label": KINDS.get(link["kind"], link["kind"])}


def listing(path: Path | None = None) -> list[dict[str, Any]]:
    return [public(r) for r in _load(path)]


def add(kind: str, token: str = "", target: str = "", name: str = "", role: str = "ceo",
        path: Path | None = None) -> dict[str, Any]:
    if kind not in KINDS:
        return {"error": f"種類は {', '.join(KINDS)} のどれかです"}
    target = (target or "").strip()
    if kind == "github" and target.count("/") != 1:
        return {"error": "GitHub は owner/repo の形でリポジトリを書いてください"}
    if kind == "mcp" and not target.startswith(("http://", "https://")):
        return {"error": "MCP の URL（https://…）を書いてください"}
    if kind == "todoist" and not token:
        return {"error": "Todoist の API トークンを書いてください（設定 → 連携 → 開発者）"}
    link = {"id": f"{kind}-{uuid.uuid4().hex[:6]}", "kind": kind, "token": token.strip(), "target": target,
            "name": name.strip() or (target or KINDS[kind]), "role": role or "ceo", "last": ""}
    try:
        with _LOCK:
            rows = _load(path, strict=True)
            if kind == "mcp":
                _register_mcp(link)   # こちらのファイルが読めないときは、どちらも書き換えない
            rows.append(link)
            _save(rows, path)
    except LinksReadError as exc:
        return {"error": str(exc)}
    return public(link)


def remove(link_id: str, path: Path | None = None) -> dict[str, Any]:
    try:
        with _LOCK:
            rows = _load(path, strict=True)
            left = [r for r in rows if r["id"] != link_id]
            if len(left) == len(rows):
                return {"error": f"つなぎ先がありません: {link_id}"}
            if any(r["id"] == link_id and r["kind"] == "mcp" for r in rows):
                _unregister_mcp(link_id)
            _save(left, path)
    except LinksReadError as exc:
        return {"error": str(exc)}
    return {"removed": link_id}


# ---------- MCP を持つサービス: 相手（partner）として足し、道具を丸ごと使う ----------

def _register_mcp(link: dict[str, Any]) -> None:
    entries = [e for e in _partner_extra() if e.get("id") != link["id"]]
    mcp: dict[str, Any] = {"url": link["target"]}
    if link.get("token"):
        mcp["headers"] = {"Authorization": f"Bearer {link['token']}"}
    entries.append({"id": link["id"], "name": link["name"], "kind": "task", "mcp": mcp,
                    "description": "外のタスク管理。道具は社員と Company の /mcp から使える"})
    partners.save_extra(entries)
    partners._toolset_cache[1] = None  # 新しい道具をすぐ見せる


def _unregister_mcp(link_id: str) -> None:
    entries = _partner_extra()
    left = [e for e in entries if e.get("id") != link_id]
    if len(left) != len(entries):
        partners.save_extra(left)
        partners._toolset_cache[1] = None


def _partner_extra() -> list[dict[str, Any]]:
    return _read(partners.PARTNERS_FILE, list, "つなぐ相手の一覧")


# ---------- 取り込み（向こう → 会社）と完了の書き戻し（会社 → 向こう） ----------
#
# 取り込んだ仕事の控え（data/task_links_seen.json）: {つなぎ先の id: {向こうの番号: 印}}
# 帳簿の行だけで取り込み済みかどうかを決めると、消した仕事と清掃が抜いた仕事が、次の同期で戻る。
# 向こうの一覧から無くなった番号は控えから外すので、向こうで開き直した仕事は、新しい仕事として取り込む。
# 印: sent = 完了を伝えた、unsent = 伝えられていない（次の同期で伝え直す）、missing = 1 回だけ一覧に無かった

def _seen_path(tasks_path: Path | None) -> Path:
    return (tasks_path or tasks.TASKS_PATH).with_name("task_links_seen.json")


def _load_seen(tasks_path: Path | None) -> dict[str, dict[str, Any]]:
    return _read(_seen_path(tasks_path), dict, "取り込んだ仕事の控え")


def _marks(seen: dict[str, dict[str, Any]], link_id: str, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """このつなぎ先の控え。控えを持たない前の版が取り込んだ仕事は、帳簿から拾う。"""
    if link_id not in seen:
        seen[link_id] = {str(r["ext_id"]): {} for r in rows if r.get("source") == link_id and r.get("ext_id")}
    return seen[link_id]


def _mark(link_id: str, ext_id: str, mark: dict[str, Any], tasks_path: Path | None = None) -> None:
    with _SEEN_LOCK:
        seen = _load_seen(tasks_path)
        _marks(seen, link_id, tasks._load(tasks_path, strict=True))[ext_id] = mark
        _save(seen, _seen_path(tasks_path))


def _fetch(link: dict[str, Any], http: Http) -> tuple[list[dict[str, Any]], int, bool]:
    """向こうの開いている仕事を {ext_id, title, note, priority} の並びで返す。読んだページの数と、最後まで読めたかも返す。"""
    out: list[dict[str, Any]] = []
    if link["kind"] == "todoist":
        cursor = None
        for page in range(1, MAX_PAGES + 1):
            q = {"limit": "200", **({"cursor": cursor} if cursor else {})}
            data = http("GET", "https://api.todoist.com/api/v1/tasks?" + urllib.parse.urlencode(q),
                        {"Authorization": f"Bearer {link['token']}"}, None)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise RuntimeError("向こうの答えの形が違います")   # 空とみなすと、開いている仕事を全部閉じてしまう
            for t in data["results"]:
                # Todoist の優先度は 4 が最も急ぎ。会社の帳簿は 1 が急ぎ
                p = t.get("priority", 1)
                out.append({"ext_id": str(t["id"]), "title": t.get("content", ""), "note": t.get("description", ""),
                            "priority": 1 if p >= 4 else 2 if p >= 2 else 3})
            cursor = data.get("next_cursor")
            if not cursor:
                return out, page, True
        return out, MAX_PAGES, False
    if link["kind"] == "github":
        limit = MAX_PAGES if link.get("token") else MAX_PAGES // 2
        headers = {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {link['token']}"} if link.get("token") else {})}
        for page in range(1, limit + 1):
            rows = http("GET", f"https://api.github.com/repos/{link['target']}/issues?state=open&per_page=100&page={page}", headers, None)
            if not isinstance(rows, list):
                raise RuntimeError("向こうの答えの形が違います")
            out += [{"ext_id": str(i["number"]), "title": i.get("title", ""), "note": (i.get("body") or "")[:2000],
                     "priority": 1 if any(lb.get("name") in ("urgent", "急ぎ", "bug") for lb in i.get("labels", [])) else 2}
                    for i in rows if "pull_request" not in i]
            if len(rows) < 100:
                return out, page, True
        return out, limit, False
    return [], 0, False  # MCP のサービスは道具で直接触る


def pull(link: dict[str, Any], http: Http = _http, tasks_path: Path | None = None) -> dict[str, Any]:
    """向こうの開いている仕事のうち、まだ取り込んでいないものを積み、向こうで終わったものを閉じる。"""
    with _SYNC_LOCK:
        tasks._load(tasks_path, strict=True)   # 読めないときは、通信の前に止める
        _load_seen(tasks_path)
        items, pages, complete = _fetch(link, http)
        opened = {it["ext_id"] for it in items}
        _resend(link, http, opened, tasks_path)
        with _SEEN_LOCK:
            rows = tasks._load(tasks_path, strict=True)
            seen = _load_seen(tasks_path)
            marks = _marks(seen, link["id"], rows)
            gone = _gone(marks, opened, pages) if complete else set()
            # 完了を伝えた仕事が無くなるのは当たり前。その行が未着手なら、オーナーがやり直しを頼んだ物なので閉じない
            ended = {e for e in gone if not marks.pop(e).get("sent")}
            closed = tasks.close_ended(link["id"], ended, tasks_path) if ended else 0
            active = {str(r.get("ext_id")) for r in rows if r.get("source") == link["id"] and r["status"] != "done"}
            added = 0
            try:
                for it in items:
                    if it["ext_id"] not in marks and it["ext_id"] not in active:
                        # 題の無い仕事が 1 件あるだけで、後ろの仕事まで取り込めなくならないようにする
                        title = it["title"] if str(it["title"] or "").strip() else f"（題の無い仕事 {it['ext_id']}）"
                        row = tasks.add(title, link.get("role") or "ceo", it["note"], by=link["name"],
                                        priority=it["priority"], path=tasks_path, source=link["id"], ext_id=it["ext_id"])
                        if "error" in row:
                            raise RuntimeError(row["error"])
                        added += 1
                    marks.setdefault(it["ext_id"], {})
            finally:
                _save(seen, _seen_path(tasks_path))
            unsent = sum(1 for m in marks.values() if m.get("unsent"))
    return {"link": link["id"], "seen": len(items), "added": added, "closed": closed, "unsent": unsent, "complete": complete}


def _gone(marks: dict[str, dict[str, Any]], opened: set[str], pages: int) -> set[str]:
    """向こうの一覧から無くなった番号。

    ページをまたいで読む間に 1 件閉じると、後ろのページがずれて、開いている仕事が一覧から漏れることがある。
    2 ページ以上のときは、続けて 2 回無かった物だけを、無くなったとみなす。"""
    gone = set()
    for ext_id, mark in marks.items():
        if ext_id in opened:
            mark.pop("missing", None)
        elif pages <= 1 or mark.get("missing"):
            gone.add(ext_id)
        else:
            mark["missing"] = True
    return gone


def _resend(link: dict[str, Any], http: Http, opened: set[str], tasks_path: Path | None) -> None:
    """前に伝えられなかった完了を、もう一度伝える。"""
    waiting = {e: m for e, m in _load_seen(tasks_path).get(link["id"], {}).items() if m.get("unsent") and e in opened}
    if not waiting:
        return
    active = {str(r.get("ext_id")) for r in tasks._load(tasks_path, strict=True)
              if r.get("source") == link["id"] and r["status"] != "done"}
    for ext_id, mark in waiting.items():
        if ext_id in active:
            _mark(link["id"], ext_id, {}, tasks_path)   # オーナーが未着手に戻したので、もう伝えない
            continue
        try:
            _close(link, ext_id, mark, http)
        except (RuntimeError, ValueError):
            _mark(link["id"], ext_id, mark, tasks_path)   # 残った件数は pull が数えて、つなぎ先の行に出す
        else:
            _mark(link["id"], ext_id, {"sent": True}, tasks_path)


def _close(link: dict[str, Any], ext_id: str, mark: dict[str, Any], http: Http) -> str | None:
    """向こうの仕事を閉じる。コメントを書けたら mark に残す（閉じるのだけ失敗したときに、二度書かないため）。"""
    if link["kind"] == "todoist":
        http("POST", f"https://api.todoist.com/api/v1/tasks/{ext_id}/close",
             {"Authorization": f"Bearer {link['token']}"}, None)
        return "closed"
    if link["kind"] == "github" and link.get("token"):
        headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {link['token']}",
                   "Content-Type": "application/json"}
        base = f"https://api.github.com/repos/{link['target']}/issues/{ext_id}"
        if mark.get("result"):
            http("POST", base + "/comments", headers,
                 json.dumps({"body": f"Company の社員が終えました。\n\n{mark['result']}"}).encode("utf-8"))
            mark["result"] = ""
        http("PATCH", base, headers, json.dumps({"state": "closed"}).encode("utf-8"))
        return "closed"
    return None


def push_done(row: dict[str, Any], http: Http = _http, path: Path | None = None) -> str | None:
    """会社で終えた仕事を、向こうでも完了にする。向こうに無い仕事なら何もしない。"""
    if not row.get("source") or not row.get("ext_id"):
        return None
    ext_id = str(row["ext_id"])
    mark = {"unsent": True, "result": row.get("result") or ""}
    try:
        link = next((r for r in _load(path, strict=True) if r["id"] == row["source"]), None)
        if not link:
            return None
        out = _close(link, ext_id, mark, http)
    except Exception:
        _mark(row["source"], ext_id, mark)   # 次の同期で伝え直す
        raise
    if out:
        _mark(link["id"], ext_id, {"sent": True})
    return out


def _last(res: dict[str, Any]) -> str:
    """つなぎ先の行に出す、前の同期の結果。"""
    return (f"取り込み {res['added']} 件（向こうに {res['seen']} 件）"
            + (f"・向こうで終わった {res['closed']} 件を閉じました" if res["closed"] else "")
            + (f"・完了を伝えられていない {res['unsent']} 件を、次の同期で伝え直します" if res["unsent"] else "")
            + ("" if res["complete"] else "・件数が多いので、途中まで読みました"))


def sync_all(http: Http = _http, path: Path | None = None) -> list[dict[str, Any]]:
    # 通信の間はロックを持たない（足す・消すを待たせない）。書く直前に読み直し、同期した行の last だけを反映する。
    # 古い rows で丸ごと上書きすると、同期中に足したリンクが消え、消したリンクが戻るため
    out: list[dict[str, Any]] = []
    lasts: dict[str, str] = {}
    try:
        for link in _load(path, strict=True):
            if link["kind"] == "mcp":
                continue
            try:
                res = pull(link, http)
                lasts[link["id"]] = _last(res)
            except (RuntimeError, KeyError, TypeError, ValueError) as exc:
                res = {"link": link["id"], "error": str(exc)}
                lasts[link["id"]] = f"失敗: {exc}"
            out.append(res)
        if lasts:
            with _LOCK:
                rows = _load(path, strict=True)
                for row in rows:
                    if row["id"] in lasts:
                        row["last"] = lasts[row["id"]]
                _save(rows, path)
    except LinksReadError as exc:
        out.append({"error": str(exc)})
    return out
