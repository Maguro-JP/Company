"""清掃員。Company 自身の data/ にたまるごみを片付ける。

社員が働くほど、書きかけの .tmp、古い実行の記録、終わったタスク、切れたダウンロードの残りが data/ にたまる。
放っておくと帳簿が重くなり、ディスクも減る。LLM もネットワークも使わない決まった処理で、1 晩に 1 回片付ける。

片付け方は「ごみ箱に移す」。まちがえて片付けても 7 日のあいだは data/trash/<日付>/ から戻せる。
触るのは data/ の中と、模型の置き場にある Company のカタログの名前の .part だけ。
オーナーの作業場のファイルや、ほかのアプリのファイルには触らない（模型の置き場はほかのアプリと共有のため）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import config, local_llm, paths, runner, tasks

TMP_HOURS = 1        # 書きかけの .tmp は、書いている最中の物を避けるため 1 時間待つ
RUNS_KEEP = 200      # 画面の履歴（runner.history）が出す件数と同じ
TASK_DAYS = 14       # 終わったタスクを帳簿に残す日数
PART_DAYS = 7        # 切れたダウンロードの残りを、続きから再開できるように残す日数
TRASH_DAYS = 7       # ごみ箱に置いておく日数
ITEMS_MAX = 20
TRASH = "trash"
ARCHIVE = "tasks-archive.jsonl"
DONE_STATUSES = ("done", "failed")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_LOCK = threading.Lock()   # 勤務の清掃と「今すぐ掃除」が重ならないようにする


def _when(now: datetime | float | None) -> datetime:
    if now is None:
        return datetime.now()
    return now if isinstance(now, datetime) else datetime.fromtimestamp(float(now))


def _unsafe(path: Path) -> str:
    """片付けてはいけない置き場なら理由を返す。設定のまちがいでルートやホームを丸ごと掃除しないため。"""
    if path == Path(path.anchor):
        return f"置き場がルートです: {path}"
    if path == Path.home().resolve():
        return f"置き場がホームです: {path}"
    return ""


def _inside(path: Path, base: Path) -> bool:
    """解決したあとの道が base の中か。リンクで外を指す物を弾く。"""
    try:
        path.resolve().relative_to(base)
    except (OSError, ValueError):
        return False
    return True


def _plain_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.lstat().st_mtime)


class _Sweep:
    def __init__(self, data: Path, when: datetime) -> None:
        self.data = data
        self.when = when
        self.bin = data / TRASH / when.strftime("%Y-%m-%d")
        self.moved = 0
        self.deleted = 0
        self.bytes = 0
        self.purged = 0
        self.items: list[str] = []
        self.errors: list[str] = []

    def note(self, name: str, size: int) -> None:
        self.moved += 1
        self.bytes += size
        if len(self.items) < ITEMS_MAX:
            self.items.append(name)

    def to_trash(self, src: Path) -> None:
        """data からの相対の名前のまま、ごみ箱に移す。同じ名前が先にあれば番号を付ける。"""
        if not _plain_file(src) or not _inside(src, self.data):
            return
        rel = src.relative_to(self.data)
        dest = self.bin / rel
        n = 0
        while dest.exists() or dest.is_symlink():
            n += 1
            dest = self.bin / rel.with_name(f"{rel.name}.{n}")
        try:
            size = src.lstat().st_size
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dest)
        except OSError as exc:
            self.errors.append(f"{rel.as_posix()}: {exc}")
            return
        self.note(rel.as_posix(), size)


def _purge_trash(s: _Sweep) -> None:
    """7 日たった日付フォルダを本当に消す。日付の形でない物は、清掃員が置いた物ではないので触らない。"""
    root = s.data / TRASH
    if not root.is_dir():
        return
    limit = (s.when - timedelta(days=TRASH_DAYS)).strftime("%Y-%m-%d")
    for day in sorted(root.iterdir()):
        if day.is_symlink() or not day.is_dir() or not _DATE.match(day.name) or day.name > limit:
            continue
        count = sum(len(files) for _, _, files in os.walk(day))
        try:
            shutil.rmtree(day)   # rmtree は中のリンクを辿らず、リンクそのものだけを消す
        except OSError as exc:
            s.errors.append(f"{TRASH}/{day.name}: {exc}")
            continue
        s.purged += count


def _sweep_tmp(s: _Sweep, skip: set[Path]) -> None:
    limit = s.when - timedelta(hours=TMP_HOURS)
    for top, dirs, files in os.walk(s.data, followlinks=False):
        here = Path(top)
        dirs[:] = [d for d in dirs if not (here / d).is_symlink() and (here / d).resolve() not in skip]
        for name in files:
            path = here / name
            if name.endswith(".tmp") and _plain_file(path) and _mtime(path) < limit:
                s.to_trash(path)


def _sweep_runs(s: _Sweep, running: set[str]) -> None:
    """履歴に出なくなった古い実行の記録を移す。.json（要約）と .jsonl（出来事）は対なので、いっしょに移す。

    .json は実行が終わったときに書かれる。.json の無い .jsonl は実行中かもしれないので触らない。"""
    runs = s.data / "runs"
    if not runs.is_dir() or runs.is_symlink():
        return
    rows: list[tuple[str, Path]] = []
    for meta in runs.glob("*.json"):
        if not _plain_file(meta) or meta.stem in running:
            continue
        try:
            started = str(json.loads(meta.read_text(encoding="utf-8")).get("started_at") or "")
        except (OSError, json.JSONDecodeError, AttributeError):
            started = ""
        # 読めない記録は履歴にも出ない。書かれた時刻で並べ、新しいうちは残す
        rows.append((started or _mtime(meta).isoformat(timespec="seconds"), meta))
    rows.sort(key=lambda r: r[0], reverse=True)
    for _, meta in rows[RUNS_KEEP:]:
        s.to_trash(meta)
        s.to_trash(meta.with_suffix(".jsonl"))


def _sweep_tasks(s: _Sweep) -> None:
    """終わって 14 日たったタスクを帳簿から抜き、ごみ箱の記録に 1 行ずつ残す。

    記録を先に書いてから帳簿を書く。途中で落ちても、タスクが帳簿にも記録にも無い、にはならない。"""
    path = s.data / "tasks.json"
    if not _plain_file(path) or not _inside(path, s.data):
        return
    limit = (s.when - timedelta(days=TASK_DAYS)).isoformat(timespec="seconds")
    with tasks._LOCK:
        rows = tasks._load(path)
        old = [r for r in rows if isinstance(r, dict) and r.get("status") in DONE_STATUSES
               and str(r.get("updated") or r.get("created") or "9") < limit]
        if not old:
            return
        lines = [json.dumps(r, ensure_ascii=False) + "\n" for r in old]
        try:
            s.bin.mkdir(parents=True, exist_ok=True)
            with (s.bin / ARCHIVE).open("a", encoding="utf-8") as fh:
                fh.writelines(lines)
            gone = {id(r) for r in old}
            tasks._save([r for r in rows if id(r) not in gone], path)
        except OSError as exc:
            s.errors.append(f"tasks.json: {exc}")
            return
    for row, line in zip(old, lines):
        s.note(f"タスク: {str(row.get('title', ''))[:40]}", len(line.encode("utf-8")))


def _sweep_parts(s: _Sweep, models: Path) -> None:
    """切れたダウンロードの残り。数 GB あり取り直せるので、ごみ箱に移さず消す。

    見るのはカタログの名前だけ。置き場はほかのアプリと共有で、同じ形の名前でもほかのアプリの物かもしれない。"""
    if not models.is_dir():
        return
    limit = s.when - timedelta(days=PART_DAYS)
    for entry in local_llm.CATALOG:
        part = models / Path(entry["file"]).with_suffix(".part").name
        if not _plain_file(part) or part.resolve().parent != models or _mtime(part) >= limit:
            continue
        if local_llm.DOWNLOADS.status(entry["id"]) is not None:
            continue   # 今ダウンロード中
        try:
            size = part.lstat().st_size
            part.unlink()
        except OSError as exc:
            s.errors.append(f"{part.name}: {exc}")
            continue
        s.deleted += 1
        s.note(f"{part.name}（消しました）", size)


def sweep(now: datetime | float | None = None, data_dir: Path | str | None = None,
          models_dir: Path | str | None = None) -> dict[str, Any]:
    """ごみを片付けて、何を片付けたかを返す。最後の結果は data/janitor.json に書く。"""
    when = _when(now)
    at = when.isoformat(timespec="seconds")
    data = Path(data_dir or config.DATA_DIR).resolve()
    models = Path(models_dir or local_llm.MODELS_DIR).resolve()
    bad = _unsafe(data)
    if bad:
        return {"at": at, "moved": 0, "bytes": 0, "purged": 0, "items": [], "error": bad}
    if not data.is_dir():
        return {"at": at, "moved": 0, "bytes": 0, "purged": 0, "items": []}
    trash = data / TRASH
    if trash.is_symlink():
        return {"at": at, "moved": 0, "bytes": 0, "purged": 0, "items": [],
                "error": "ごみ箱（data/trash）がリンクになっているので、何もしませんでした"}
    s = _Sweep(data, when)
    with _LOCK:
        _purge_trash(s)
        _sweep_tmp(s, {trash, models})
        _sweep_runs(s, {r.id for r in runner.REGISTRY.all() if r.status == "running"})
        _sweep_tasks(s)
        bad = _unsafe(models)
        if bad:
            s.errors.append(bad)
        else:
            _sweep_parts(s, models)
        result: dict[str, Any] = {"at": at, "moved": s.moved, "deleted": s.deleted, "bytes": s.bytes,
                                  "purged": s.purged, "items": s.items}
        if s.errors:
            result["error"] = "／".join(s.errors[:5])
        try:
            paths.write_text_atomic(data / "janitor.json", json.dumps(result, ensure_ascii=False, indent=1))
        except OSError as exc:
            result["error"] = (result.get("error", "") + f"／janitor.json: {exc}").lstrip("／")
    return result


def last(data_dir: Path | str | None = None) -> dict[str, Any] | None:
    """最後の清掃の結果。まだ 1 回も掃除していなければ None。"""
    try:
        d = json.loads((Path(data_dir or config.DATA_DIR) / "janitor.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return d if isinstance(d, dict) else None
