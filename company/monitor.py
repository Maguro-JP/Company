"""監視。オーナーが「見ておいて」と頼んだ所を、日勤も夜勤も 5 分おきに見る。

落ちたら、その場で急ぎのトラブル対応のタスクを ops に積む（勤務中の社員は休憩中でも急ぎを先に拾う）。
同じ障害でタスクを積み続けないよう、正常 → 異常に変わったときだけ積み、戻ったら戻ったと記録する。
見る相手は URL（HTTP の応答）と、つないだ自社のツール（partners の疎通）。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from . import partners, tasks
from .config import DATA_DIR

WATCHES_PATH = DATA_DIR / "watches.json"
INTERVAL_MIN = 5
TIMEOUT = 10
_LOCK = threading.Lock()


def _load(path: Path | None = None) -> list[dict[str, Any]]:
    try:
        rows = json.loads((path or WATCHES_PATH).read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save(rows: list[dict[str, Any]], path: Path | None = None) -> None:
    path = path or WATCHES_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def listing(path: Path | None = None) -> list[dict[str, Any]]:
    return _load(path)


def add(target: str, name: str = "", path: Path | None = None) -> dict[str, Any]:
    target = (target or "").strip()
    if target.startswith(("http://", "https://")):
        kind = "url"
    elif partners.get(target):
        kind = "partner"
    else:
        return {"error": "URL（https://…）か、つないだツールの id（netvision など）を書いてください"}
    row = {"id": uuid.uuid4().hex[:6], "kind": kind, "target": target, "name": name.strip() or target,
           "status": "unknown", "detail": "", "checked": "", "since": ""}
    with _LOCK:
        rows = _load(path)
        rows.append(row)
        _save(rows, path)
    return row


def remove(watch_id: str, path: Path | None = None) -> dict[str, Any]:
    with _LOCK:
        rows = _load(path)
        left = [r for r in rows if r["id"] != watch_id]
        if len(left) == len(rows):
            return {"error": f"監視がありません: {watch_id}"}
        _save(left, path)
    return {"removed": watch_id}


def _probe_url(url: str) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=TIMEOUT) as resp:
            return resp.status < 400, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"つながりません: {getattr(exc, 'reason', exc)}"


def _probe(row: dict[str, Any]) -> tuple[bool, str]:
    if row["kind"] == "url":
        return _probe_url(row["target"])
    p = partners.get(row["target"])
    if not p:
        return False, "つないだツールの一覧にありません"
    r = partners.probe(p)
    return bool(r.get("alive")), str(r.get("detail") or "")


def check_all(probe: Callable[[dict[str, Any]], tuple[bool, str]] = _probe, path: Path | None = None,
              tasks_path: Path | None = None) -> list[dict[str, Any]]:
    """全部を見て、落ちたものにトラブル対応のタスクを積む。変わった行だけ返す。"""
    changed = []
    rows = _load(path)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for row in rows:
        ok, detail = probe(row)
        new = "ok" if ok else "down"
        row["checked"], row["detail"] = now, detail
        if new == row["status"]:
            continue
        before, row["status"], row["since"] = row["status"], new, now
        changed.append(row)
        if new == "down":
            tasks.add(f"トラブル対応: {row['name']} が落ちています", role="ops", by="監視", priority=1, kind="トラブル",
                      note=f"{row['target']} を見たところ「{detail}」でした。原因を調べ、直せるものは直し、"
                           "直せないものは何が要るかを書いてください。", path=tasks_path)
        elif before == "down":
            tasks.add(f"復旧の確認: {row['name']} が戻りました", role="ops", by="監視", priority=3, kind="トラブル",
                      note=f"{row['target']} が {detail} に戻りました。原因と再発を防ぐ手を 3 行で残してください。",
                      path=tasks_path)
    _save(rows, path)
    return changed
