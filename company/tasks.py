"""会社のタスク。オーナーも社員も、ここに仕事を積み、担当を決め、終わったら終わったと書く。

人の会社と同じく、仕事は頭の中ではなく帳簿に置く。画面・MCP・勤務（workday）の 3 つの入口が
同じ帳簿を読むので、オーナーが積んだ仕事を社員が拾い、社員が終えた仕事をオーナーが見られる。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .config import DATA_DIR

TASKS_PATH = DATA_DIR / "tasks.json"
STATUSES = ("todo", "doing", "done", "failed")
LABELS = {"todo": "未着手", "doing": "作業中", "done": "完了", "failed": "うまくいかず"}
_LOCK = threading.Lock()


def _load(path: Path | None = None) -> list[dict[str, Any]]:
    path = path or TASKS_PATH
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save(rows: list[dict[str, Any]], path: Path | None = None) -> None:
    path = path or TASKS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def add(title: str, role: str = "ceo", note: str = "", by: str = "owner", priority: int = 2,
        path: Path | None = None) -> dict[str, Any]:
    title = (title or "").strip()
    if not title:
        return {"error": "タスクの題が空です"}
    row = {"id": uuid.uuid4().hex[:8], "title": title[:200], "note": note[:2000], "role": role or "ceo",
           "by": by, "priority": max(1, min(3, int(priority))), "status": "todo",
           "created": _now(), "updated": _now(), "run_id": None, "result": ""}
    with _LOCK:
        rows = _load(path)
        rows.append(row)
        _save(rows, path)
    return row


def listing(status: str | None = None, role: str | None = None, path: Path | None = None) -> list[dict[str, Any]]:
    rows = _load(path)
    if status:
        rows = [r for r in rows if r["status"] == status]
    if role:
        rows = [r for r in rows if r["role"] == role]
    order = {s: i for i, s in enumerate(("doing", "todo", "failed", "done"))}
    return sorted(rows, key=lambda r: (order.get(r["status"], 9), r["priority"], r["created"]))


def update(task_id: str, path: Path | None = None, **fields: Any) -> dict[str, Any]:
    allowed = {"title", "note", "role", "status", "priority", "run_id", "result", "source", "ext_id"}
    if "status" in fields and fields["status"] not in STATUSES:
        return {"error": f"状態は {', '.join(STATUSES)} のどれかです"}
    with _LOCK:
        rows = _load(path)
        row = next((r for r in rows if r["id"] == task_id), None)
        if row is None:
            return {"error": f"タスクがありません: {task_id}"}
        for k, v in fields.items():
            if k in allowed and v is not None:
                row[k] = v
        row["updated"] = _now()
        _save(rows, path)
    if fields.get("status") == "done" and row.get("source") and path is None:
        _push_done(row)
    return row


def _push_done(row: dict[str, Any]) -> None:
    """外のタスク管理から来た仕事なら、向こうでも完了にする。失敗しても会社の帳簿は完了のまま。"""
    from . import task_links  # noqa: PLC0415
    try:
        task_links.push_done(row)
    except Exception as exc:  # noqa: BLE001
        update(row["id"], path=None, note=(row.get("note", "") + f"\n（向こうを完了にできませんでした: {exc}）")[-2000:])


def remove(task_id: str, path: Path | None = None) -> dict[str, Any]:
    with _LOCK:
        rows = _load(path)
        left = [r for r in rows if r["id"] != task_id]
        if len(left) == len(rows):
            return {"error": f"タスクがありません: {task_id}"}
        _save(left, path)
    return {"removed": task_id}


def next_todo(path: Path | None = None) -> dict[str, Any] | None:
    todo = listing("todo", path=path)
    return todo[0] if todo else None


def instruction_for(row: dict[str, Any]) -> str:
    return f"タスク「{row['title']}」をやってください。" + (f"\n補足: {row['note']}" if row.get("note") else "") + \
        "\n終えたら、何をしたかと結果を 3 行以内で書いてください。"


def sync(runs: dict[str, Any], path: Path | None = None) -> int:
    """作業中のタスクのうち、ランが終わったものを完了か失敗にする。動かした件数を返す。"""
    changed = 0
    for row in listing("doing", path=path):
        run = runs.get(row.get("run_id") or "")
        if run is None or run.status == "running":
            continue
        texts = run.final_texts() if hasattr(run, "final_texts") else []
        result = (texts[-1]["text"] if texts else "")[:1000]
        update(row["id"], path=path, status="done" if run.status == "done" else "failed", result=result)
        changed += 1
    return changed
