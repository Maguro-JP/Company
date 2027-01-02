"""会社のタスク。オーナーも社員も、ここに仕事を積み、担当を決め、終わったら終わったと書く。

人の会社と同じく、仕事は頭の中ではなく帳簿に置く。画面・MCP・勤務（workday）の 3 つの入口が
同じ帳簿を読むので、オーナーが積んだ仕事を社員が拾い、社員が終えた仕事をオーナーが見られる。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import config
from .config import DATA_DIR
from .providers import classify_http_error

TASKS_PATH = DATA_DIR / "tasks.json"
STATUSES = ("todo", "doing", "done", "failed")
# 仕事の種類ごとの既定の担当。オーナーは種類だけ選べば、誰に回すかを考えなくてよい
KINDS = {"開発": "builder", "資料": "cmo", "調査": "cto", "トラブル": "ops", "その他": "ceo"}
LABELS = {"todo": "未着手", "doing": "作業中", "done": "完了", "failed": "うまくいかず"}
MAX_TRIES = 5        # 一時の失敗を何回までやり直すか（推測の値。待ち時間と合わせて、15 時間ほどの停止を越えられる）
RETRY_MINUTES = 60   # 最初にやり直すまでの時間。失敗のたびに倍にする（推測の値。休憩の 30 分より長くして、次の仕事を先に通す）
_LOCK = threading.Lock()


class LedgerReadError(RuntimeError):
    """既存の帳簿を読めないため、書き換えを中止する。"""


def _number(value: Any) -> int:
    """優先度を 1〜3 の数にする。AI のクライアントは数を文字で渡すことがあるので、数に直せる文字は受ける。"""
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(value)
        number = int(value)
        if isinstance(value, float) and value != number:
            raise ValueError(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError("優先度は 1（急ぎ）、2、3 のどれかの数で書いてください") from exc
    return max(1, min(3, number))


def _text(value: Any, name: str, limit: int) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{name}は文字で書いてください")
    return str(value)[:limit]


def role_error(role: Any) -> str:
    """担当に書けない役職なら、使える役職を添えた理由。書けるなら空。

    無い役職のまま積むと、社員が拾っても始められない。役職の定義が 1 つも読めないときは、
    正しい名前かどうかを決められないので断らない。"""
    if role in (None, ""):
        return ""
    known = sorted(p.stem for p in config.AGENTS_DIR.glob("*.md"))
    if not known or role in known:
        return ""
    return f"担当「{str(role)[:40]}」という役職はありません。使える役職: {', '.join(known)}"


def _role(value: Any) -> str:
    error = role_error(value) or ("" if value else "担当が空です")
    if error:
        raise ValueError(error)
    return value


def _title(value: Any) -> str:
    title = _text("" if value is None else value, "タスクの題", 10_000).strip()
    if not title:
        raise ValueError("タスクの題が空です")
    return title[:200]


def _repair(row: dict[str, Any]) -> dict[str, Any]:
    """帳簿の 1 行を、読む側が当てにしている型に揃える。

    前の版は update で型を見ずに保存したので、優先度が文字の行などが帳簿に残っている。1 行のために
    一覧も勤務も止まり、画面から消すこともできなくなるので、読むときに直す（次の保存で帳簿も直る）。
    無くても困らない欄は足さない。清掃が、片付けた行を元の形のまま記録に残せるようにするため。"""
    fixed = dict(row)
    try:
        fixed["priority"] = _number(row.get("priority"))
    except ValueError:
        fixed["priority"] = 2
    for key in ("title", "note", "result", "created", "updated", "by"):
        if key not in row and key not in ("title", "created"):
            continue
        value = row.get(key)
        fixed[key] = value if isinstance(value, str) else "" if value is None else str(value)
    fixed["title"] = fixed["title"] or "（題が読めません）"
    if "kind" in row and not (isinstance(row["kind"], str) and row["kind"] in KINDS):
        fixed["kind"] = "その他"
    if "role" in row and not (isinstance(row["role"], str) and row["role"]):
        del fixed["role"]   # 読む側（listing）が、種類の既定の担当を入れる
    if not (isinstance(row.get("status"), str) and row["status"] in STATUSES):
        # 済んだ仕事かもしれないので、未着手に戻してやり直させない。オーナーが見て決められる「うまくいかず」にする
        fixed["status"] = "failed"
        fixed["result"] = fixed.get("result") or "帳簿の状態が読めませんでした"
    if not (row.get("run_id") is None or isinstance(row["run_id"], str)):
        fixed["run_id"] = None
    if "tries" in row and (isinstance(row["tries"], bool) or not isinstance(row["tries"], int)):
        fixed["tries"] = 0
    if not (isinstance(row.get("id"), str) and row["id"]):
        # 読むたびに変わる id では画面から消せないので、中身から決める
        fixed["id"] = hashlib.sha256(json.dumps(row, sort_keys=True).encode("utf-8")).hexdigest()[:8]
    return fixed


# 時間が経つか設定が直れば通る失敗の文。実行の記録には種類が残らず文だけが残るので、providers・local_llm・aas・
# gemini が出す文で見分ける
_TEMPORARY = re.compile(r"接続できません|時間切れ|流れが切れました|モデルが選択されていません|ダウンロードされていません|"
                        r"模型 .* を読み込めません|API キーが|認証情報がありません|Connection error|timed out")
_HTTP_STATUS = re.compile(r"(?:-> HTTP |Error code: )(\d{3})")
_TEMPORARY_KINDS = {"rate_limited", "quota_exhausted", "unavailable", "timeout", "auth", "model_missing"}


def is_temporary(reason: str) -> bool:
    """モデルが使えない、回線が切れたなどの、仕事のせいではない失敗か。仕事を捨てずにやり直す物を選ぶ。"""
    status = _HTTP_STATUS.search(reason)
    if status:
        return classify_http_error(int(status[1]), reason) in _TEMPORARY_KINDS
    return bool(_TEMPORARY.search(reason))


def retry_fields(row: dict[str, Any], reason: str, now: datetime, waiting: str = "todo") -> dict[str, Any]:
    """一時の失敗をした仕事を、時間を置いてやり直すための欄。上限まで来ていれば失敗にする欄。"""
    tries = int(row.get("tries") or 0) + 1
    if tries >= MAX_TRIES:
        return {"status": "failed", "tries": 0, "retry_at": "", "result": f"{tries} 回やり直しましたが、うまくいきませんでした: {reason}"[:1000]}
    at = now + timedelta(minutes=RETRY_MINUTES * 2 ** (tries - 1))
    return {"status": waiting, "tries": tries, "retry_at": at.isoformat(timespec="seconds"),
            "result": f"{at:%H:%M} にやり直します（{tries} 回目の失敗）: {reason}"[:1000]}


def due(row: dict[str, Any], now: datetime | None = None) -> bool:
    """やり直しを待つ時間が過ぎているか。待っていない仕事は、いつでも始められる。"""
    try:
        return not row.get("retry_at") or datetime.fromisoformat(row["retry_at"]) <= (now or datetime.now())
    except (TypeError, ValueError):
        return True


def run_error(run: Any) -> str:
    """実行が残した最後のエラーの文。無ければ空。"""
    errs = [str(e.get("text", "")) for e in getattr(run, "events", []) if e.get("type") == "error"]
    return errs[-1][:300] if errs else ""


def _load(path: Path | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    path = path or TASKS_PATH
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError("タスク一覧ではありません")
        return [_repair(r) for r in rows if isinstance(r, dict)]   # 辞書でない行はタスクではない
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
        path: Path | None = None, kind: str = "その他", night: bool = False, **origin: str) -> dict[str, Any]:
    """origin は、外のタスク管理から来た仕事の出どころ（source と ext_id）。"""
    try:
        title, note = _title(title), _text("" if note is None else note, "補足", 2000)
        priority = _number(2 if priority is None else priority)
    except ValueError as exc:
        return {"error": str(exc)}
    kind = kind if isinstance(kind, str) and kind in KINDS else "その他"
    # 画面と MCP からの無い役職は、入口（role_error）で断る。監視や外のタスク管理が積む仕事は、
    # 断ると仕事ごと消えるので、種類の既定の担当に回す
    row = {"id": uuid.uuid4().hex[:8], "title": title, "note": note,
           "role": KINDS[kind] if not role or role_error(role) else role,
           "kind": kind, "night": bool(night),
           "by": by, "priority": priority, "status": "todo",
           "created": _now(), "updated": _now(), "run_id": None, "result": "", **origin}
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
    for r in rows:
        r.setdefault("role", KINDS[r.get("kind", "その他")])
    if status:
        rows = [r for r in rows if r["status"] == status]
    if role:
        rows = [r for r in rows if r["role"] == role]
    order = {s: i for i, s in enumerate(("doing", "todo", "failed", "done"))}
    return sorted(rows, key=lambda r: (order.get(r["status"], 9), r["priority"], r["created"]))


def update(task_id: str, path: Path | None = None, **fields: Any) -> dict[str, Any]:
    allowed = {"title", "note", "role", "status", "priority", "run_id", "result", "source", "ext_id", "kind", "night",
               "tries", "retry_at"}
    # None は「未指定」。下の反映でも None は飛ばすので、検証も None を弾かない
    # （部分更新で status を渡さない呼び出しが、必ずエラーになっていた）
    if fields.get("status") is not None and fields["status"] not in STATUSES:
        return {"error": f"状態は {', '.join(STATUSES)} のどれかです"}
    # 型の違う値を帳簿に入れると、並べ替えで落ちて一覧も勤務も止まる。入れる前にここで直すか断る
    try:
        for key, fix in (("title", _title), ("priority", _number), ("note", lambda v: _text(v, "補足", 2000)),
                         ("role", _role)):
            if fields.get(key) is not None:
                fields[key] = fix(fields[key])
    except ValueError as exc:
        return {"error": str(exc)}
    with _LOCK:
        rows = _load(path)
        row = next((r for r in rows if r["id"] == task_id), None)
        if row is None:
            return {"error": f"タスクがありません: {task_id}"}
        for k, v in fields.items():
            if k in allowed and v is not None:
                row[k] = v
        if fields.get("status") not in (None, "doing") and not fields.get("retry_at"):
            row.pop("tries", None)      # 終わった仕事と、オーナーが未着手に戻した仕事は、数え直す
            row.pop("retry_at", None)
        row["updated"] = _now()
        _save(rows, path)
    if fields.get("status") == "done" and row.get("source") and path is None:
        _push_done(row)
    return row


def close_ended(source: str, ext_ids: set[str], path: Path | None = None) -> int:
    """外のタスク管理の側で終わった仕事のうち、まだ始めていない物を完了にする。閉じた件数を返す。

    update を使わないのは、向こうへの書き戻しを起こさないためと、社員が始めた瞬間の仕事を完了にしないため。"""
    with _LOCK:
        rows = _load(path, strict=True)
        ended = [r for r in rows if r["status"] == "todo" and r.get("source") == source and str(r.get("ext_id")) in ext_ids]
        for row in ended:
            row.update(status="done", result="向こうで終わりました", updated=_now())
            row.pop("tries", None)
            row.pop("retry_at", None)
        if ended:
            _save(rows, path)
    return len(ended)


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


def next_todo(path: Path | None = None, night: bool = False,
              ok: Callable[[dict[str, Any]], bool] | None = None, now: datetime | None = None) -> dict[str, Any] | None:
    """昼は「夜に回す」以外を、夜は「夜に回す」と急ぎ（トラブル）を拾う。急ぎは昼も夜も先に拾う。
    ok を渡すと、今は始められない仕事（担当の AI が使えないなど）を飛ばす。"""
    todo = [t for t in listing("todo", path=path) if due(t, now) and (ok is None or ok(t))]
    if night:
        todo = [t for t in todo if t.get("night") or t["priority"] == 1]
    else:
        todo = [t for t in todo if not t.get("night") or t["priority"] == 1]
    return todo[0] if todo else None


def urgent(path: Path | None = None, ok: Callable[[dict[str, Any]], bool] | None = None,
           now: datetime | None = None) -> dict[str, Any] | None:
    u = [t for t in listing("todo", path=path)
         if t["priority"] == 1 and t.get("kind") == "トラブル" and due(t, now) and (ok is None or ok(t))]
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


def sync(runs: dict[str, Any], path: Path | None = None, now: datetime | None = None) -> int:
    """作業中のタスクのうち、ランが終わったものを完了か失敗にする。動かした件数を返す。
    モデルや回線の一時の失敗は、仕事を捨てずに未着手へ戻し、時間を置いてやり直す。"""
    changed = 0
    for row in listing("doing", path=path):
        run = runs.get(row.get("run_id") or "")
        if run is None or run.status == "running":
            continue
        error = run_error(run) if run.status == "error" else ""
        if is_temporary(error):
            update(row["id"], path=path, **retry_fields(row, error, now or datetime.now()))
            changed += 1
            continue
        texts = run.final_texts() if hasattr(run, "final_texts") else []
        result = (texts[-1]["text"] if texts else "")[:1000]
        if not result:
            error = run_error(run)
            result = "答えが出ませんでした" + (f": {error}" if error else "")
        ok = run.status == "done" and not result.startswith("答えが出ませんでした")
        update(row["id"], path=path, status="done" if ok else "failed", result=result)
        changed += 1
    return changed
