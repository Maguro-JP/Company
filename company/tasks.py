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
# 仕事の種類ごとの既定の担当。オーナーは種類だけ選べば、誰に回すかを考えなくてよい
KINDS = {"開発": "builder", "資料": "cmo", "調査": "cto", "トラブル": "ops", "その他": "ceo"}
LABELS = {"todo": "未着手", "doing": "作業中", "done": "完了", "failed": "うまくいかず"}
_LOCK = threading.Lock()


class LedgerReadError(RuntimeError):
    """既存の帳簿を読めないため、書き換えを中止する。"""


def _load(path: Path | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    path = path or TASKS_PATH
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError("タスク一覧ではありません")
        return rows
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        if strict:
            raise LedgerReadError("タスクの帳簿を読めないため、元のファイルを変更しませんでした") from exc
        return []


def _save(rows: list[dict[str, Any]], path: Path | None = None) -> None:
    path = path or TASKS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def add(title: str, role: str = "", note: str = "", by: str = "owner", priority: int = 2,
        path: Path | None = None, kind: str = "その他", night: bool = False) -> dict[str, Any]:
    title = (title or "").strip()
    if not title:
        return {"error": "タスクの題が空です"}
    kind = kind if kind in KINDS else "その他"
    row = {"id": uuid.uuid4().hex[:8], "title": title[:200], "note": note[:2000], "role": role or KINDS[kind],
           "kind": kind, "night": bool(night),
           "by": by, "priority": max(1, min(3, int(priority))), "status": "todo",
           "created": _now(), "updated": _now(), "run_id": None, "result": ""}
    with _LOCK:
        try:
            rows = _load(path, strict=True)
        except LedgerReadError as exc:
            return {"error": str(exc)}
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
    allowed = {"title", "note", "role", "status", "priority", "run_id", "result", "source", "ext_id", "kind", "night"}
    # None は「未指定」。下の反映でも None は飛ばすので、検証も None を弾かない
    # （部分更新で status を渡さない呼び出しが、必ずエラーになっていた）
    if fields.get("status") is not None and fields["status"] not in STATUSES:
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


def next_todo(path: Path | None = None, night: bool = False) -> dict[str, Any] | None:
    """昼は「夜に回す」以外を、夜は「夜に回す」と急ぎ（トラブル）を拾う。急ぎは昼も夜も先に拾う。"""
    todo = listing("todo", path=path)
    if night:
        todo = [t for t in todo if t.get("night") or t["priority"] == 1]
    else:
        todo = [t for t in todo if not t.get("night") or t["priority"] == 1]
    return todo[0] if todo else None


def urgent(path: Path | None = None) -> dict[str, Any] | None:
    u = [t for t in listing("todo", path=path) if t["priority"] == 1 and t.get("kind") == "トラブル"]
    return u[0] if u else None


GUIDE = {
    "開発": "作って、テストを流し、通ったものだけコミットしてください。",
    "資料": "オーナーがそのまま使える形（見出しと箇条書きの Markdown）で docs/ に書き、置き場を結果に書いてください。",
    "調査": "一次情報で確かめ、分かったことと根拠を書いてください。推測は推測と書いてください。",
    "トラブル": "まず影響を確かめ、直せるものは直し、直せないものは何が要るかを書いてください。",
}


def instruction_for(row: dict[str, Any]) -> str:
    return f"タスク「{row['title']}」をやってください。" + (f"\n補足: {row['note']}" if row.get("note") else "") + \
        (f"\n{GUIDE[row['kind']]}" if row.get("kind") in GUIDE else "") + \
        "\n終えたら、何をしたかと結果を 3 行以内で書いてください。"


def recover_orphans(runs: dict[str, Any], path: Path | None = None) -> int:
    """実行の記録に無い run_id のまま「作業中」になっているタスクを、未着手に戻す。戻した件数を返す。

    実行の記録（runner.REGISTRY）はメモリ上だけにある。アプリを再起動すると空になるのに、
    帳簿には doing と古い run_id が残り、sync は記録に無い run を素通りするので、
    そのタスクは完了にも失敗にも再実行にもならず固まっていた。起動時に 1 回だけ呼ぶ。
    理由は result に残す（画面でオーナーが見て分かるように）。
    """
    changed = 0
    with _LOCK:
        rows = _load(path)
        for row in rows:
            if row.get("status") != "doing":
                continue
            run_id = row.get("run_id") or ""
            if not run_id or run_id in runs:
                continue
            row["status"] = "todo"
            row["run_id"] = None
            row["result"] = "アプリの再起動で実行の記録が無くなったため、未着手に戻しました"
            row["updated"] = _now()
            changed += 1
        if changed:
            _save(rows, path)
    return changed


def sync(runs: dict[str, Any], path: Path | None = None) -> int:
    """作業中のタスクのうち、ランが終わったものを完了か失敗にする。動かした件数を返す。"""
    changed = 0
    for row in listing("doing", path=path):
        run = runs.get(row.get("run_id") or "")
        if run is None or run.status == "running":
            continue
        texts = run.final_texts() if hasattr(run, "final_texts") else []
        result = (texts[-1]["text"] if texts else "")[:1000]
        if not result:
            errs = [e.get("text", "") for e in getattr(run, "events", []) if e.get("type") == "error"]
            result = "答えが出ませんでした" + (f": {errs[-1][:300]}" if errs else "")
        ok = run.status == "done" and not result.startswith("答えが出ませんでした")
        update(row["id"], path=path, status="done" if ok else "failed", result=result)
        changed += 1
    return changed
