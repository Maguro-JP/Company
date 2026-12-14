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

from . import partners, tasks
from .config import DATA_DIR

LINKS_PATH = DATA_DIR / "task_links.json"
KINDS = {
    "todoist": "Todoist",
    "github": "GitHub Issues",
    "mcp": "MCP を持つサービス（Linear、Notion、Jira、Asana など）",
}
TIMEOUT = 20
_LOCK = threading.Lock()

Http = Callable[[str, str, dict[str, str], bytes | None], Any]


def _http(method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> Any:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}（鍵や置き場を確かめてください）") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"つながりません: {getattr(exc, 'reason', exc)}") from exc
    return json.loads(raw) if raw.strip() else None


def _load(path: Path | None = None) -> list[dict[str, Any]]:
    try:
        rows = json.loads((path or LINKS_PATH).read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save(rows: list[dict[str, Any]], path: Path | None = None) -> None:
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
    with _LOCK:
        rows = _load(path)
        rows.append(link)
        _save(rows, path)
    if kind == "mcp":
        _register_mcp(link)
    return public(link)


def remove(link_id: str, path: Path | None = None) -> dict[str, Any]:
    with _LOCK:
        rows = _load(path)
        left = [r for r in rows if r["id"] != link_id]
        if len(left) == len(rows):
            return {"error": f"つなぎ先がありません: {link_id}"}
        _save(left, path)
    _unregister_mcp(link_id)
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
    try:
        rows = json.loads(partners.PARTNERS_FILE.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except (OSError, json.JSONDecodeError):
        return []


# ---------- 取り込み（向こう → 会社）と完了の書き戻し（会社 → 向こう） ----------

def _fetch(link: dict[str, Any], http: Http) -> list[dict[str, Any]]:
    """向こうの開いている仕事を {ext_id, title, note, priority} の並びで返す。"""
    if link["kind"] == "todoist":
        out, cursor = [], None
        for _ in range(20):
            q = {"limit": "200", **({"cursor": cursor} if cursor else {})}
            data = http("GET", "https://api.todoist.com/api/v1/tasks?" + urllib.parse.urlencode(q),
                        {"Authorization": f"Bearer {link['token']}"}, None) or {}
            for t in data.get("results", []):
                # Todoist の優先度は 4 が最も急ぎ。会社の帳簿は 1 が急ぎ
                p = t.get("priority", 1)
                out.append({"ext_id": t["id"], "title": t.get("content", ""), "note": t.get("description", ""),
                            "priority": 1 if p >= 4 else 2 if p >= 2 else 3})
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return out
    if link["kind"] == "github":
        headers = {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {link['token']}"} if link.get("token") else {})}
        rows = http("GET", f"https://api.github.com/repos/{link['target']}/issues?state=open&per_page=100", headers, None) or []
        return [{"ext_id": str(i["number"]), "title": i.get("title", ""), "note": (i.get("body") or "")[:2000],
                 "priority": 1 if any(lb.get("name") in ("urgent", "急ぎ", "bug") for lb in i.get("labels", [])) else 2}
                for i in rows if "pull_request" not in i]
    return []  # MCP のサービスは道具で直接触る


def pull(link: dict[str, Any], http: Http = _http, tasks_path: Path | None = None) -> dict[str, Any]:
    """向こうの開いている仕事のうち、まだ帳簿に無いものを積む。"""
    have = {(r.get("source"), r.get("ext_id")) for r in tasks._load(tasks_path, strict=True)}
    items = _fetch(link, http)
    added = 0
    for it in items:
        if (link["id"], it["ext_id"]) in have:
            continue
        row = tasks.add(it["title"], link.get("role") or "ceo", it["note"], by=link["name"],
                        priority=it["priority"], path=tasks_path)
        if "error" in row:
            raise RuntimeError(row["error"])
        tasks.update(row["id"], path=tasks_path, source=link["id"], ext_id=it["ext_id"])
        added += 1
    return {"link": link["id"], "seen": len(items), "added": added}


def push_done(row: dict[str, Any], http: Http = _http, path: Path | None = None) -> str | None:
    """会社で終えた仕事を、向こうでも完了にする。向こうに無い仕事なら何もしない。"""
    link = next((r for r in _load(path) if r["id"] == row.get("source")), None)
    if not link or not row.get("ext_id"):
        return None
    if link["kind"] == "todoist":
        http("POST", f"https://api.todoist.com/api/v1/tasks/{row['ext_id']}/close",
             {"Authorization": f"Bearer {link['token']}"}, None)
        return "closed"
    if link["kind"] == "github" and link.get("token"):
        headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {link['token']}",
                   "Content-Type": "application/json"}
        base = f"https://api.github.com/repos/{link['target']}/issues/{row['ext_id']}"
        if row.get("result"):
            http("POST", base + "/comments", headers,
                 json.dumps({"body": f"Company の社員が終えました。\n\n{row['result']}"}).encode("utf-8"))
        http("PATCH", base, headers, json.dumps({"state": "closed"}).encode("utf-8"))
        return "closed"
    return None


def sync_all(http: Http = _http, path: Path | None = None) -> list[dict[str, Any]]:
    # 通信の間はロックを持たない（足す・消すを待たせない）。書く直前に読み直し、同期した行の last だけを反映する。
    # 古い rows で丸ごと上書きすると、同期中に足したリンクが消え、消したリンクが戻るため
    out = []
    lasts: dict[str, str] = {}
    for link in _load(path):
        if link["kind"] == "mcp":
            continue
        try:
            res = pull(link, http)
            lasts[link["id"]] = f"取り込み {res['added']} 件（向こうに {res['seen']} 件）"
        except (RuntimeError, KeyError, TypeError, ValueError) as exc:
            res = {"link": link["id"], "error": str(exc)}
            lasts[link["id"]] = f"失敗: {exc}"
        out.append(res)
    if lasts:
        with _LOCK:
            rows = _load(path)
            for row in rows:
                if row["id"] in lasts:
                    row["last"] = lasts[row["id"]]
            _save(rows, path)
    return out
