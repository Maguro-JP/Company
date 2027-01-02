"""監視。オーナーが「見ておいて」と頼んだ所を、日勤も夜勤も 5 分おきに見る。

落ちたら、その場で急ぎのトラブル対応のタスクを ops に積む（勤務中の社員は休憩中でも急ぎを先に拾う）。
同じ障害でタスクを積み続けないよう、続けて落ちて異常に変わったときだけ積み、戻ったら戻ったと記録する。
外の監視先の全部に同時につながらないときは、監視先の数だけ積まず、回線の問題として 1 件にまとめる。
見る相手は URL（HTTP の応答）と、つないだ自社のツール（partners の疎通）。
"""
from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from . import partners, tasks
from .config import DATA_DIR

WATCHES_PATH = DATA_DIR / "watches.json"
INTERVAL_MIN = 5
TIMEOUT = 10
# 続けて何回失敗したら落ちたとするか。推測の値。1 回だと回線の一瞬の途切れやスリープ明けで急ぎのタスクが積まれ、
# 多いと本物の障害に気づくのが 1 回につき INTERVAL_MIN 分ずつ遅れる
FAILS_TO_DOWN = 2
# 外の監視先が何件以上、全部つながらなければ回線の問題とみるか。推測の値。1 件だけでは相手の障害と区別できない
LINE_MIN = 2
NO_CONNECT = "つながりません"
LINE_TITLE = "トラブル対応: 外の監視先のどこにもつながりません（回線の問題かもしれません）"
_LOCK = threading.Lock()
_told = ""  # check_all が最後に知らせた、一覧を読み書きできない理由。5 分おきに同じ行を積まないために覚える


class WatchesReadError(RuntimeError):
    """既存の監視の一覧を読めないため、書き換えを中止する。"""


def _load(path: Path | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    """strict は、書き換える前の読み込みに使う。読めない物を空とみなして上書きすると、元の監視が全部消えるため。"""
    path = path or WATCHES_PATH
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list) or not all(
                isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("target"), str) for r in rows):
            raise ValueError("監視の一覧ではありません")
        return rows
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        if strict:
            raise WatchesReadError(f"監視の一覧（{path.name}）を読めないため、元のファイルを変更しませんでした: {exc}") from exc
        return []


def _save(rows: list[dict[str, Any]], path: Path | None = None) -> None:
    path = path or WATCHES_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def listing(path: Path | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    return _load(path, strict=strict)


def _clean_url(url: str) -> str:
    """送れる形（ASCII）の URL にする。直せない URL は ValueError。

    urllib は日本語や空白の入った URL をそのまま送ろうとして例外になる。% を safe に入れるのは、
    既に % で書かれた URL を二重に変換しないため。
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host, _ = parts.hostname, parts.port  # port は読んだときに、数でなければ ValueError になる
        netloc = parts.netloc
        if host and not netloc.isascii():
            user, at, _ = netloc.rpartition("@")
            netloc = urllib.parse.quote(user, safe="%:") + at + host.encode("idna").decode("ascii")
            netloc += f":{parts.port}" if parts.port else ""
    except ValueError as exc:
        raise ValueError(f"URL の形が正しくありません: {exc}") from exc
    if parts.scheme not in ("http", "https"):
        raise ValueError("監視できる URL は、http:// か https:// で始まる物だけです")
    if not host or any(c.isspace() for c in netloc):
        raise ValueError("URL の形が正しくありません: ホスト名を読めません")
    safe = "/%:@!$&'()*+,;=~[]"
    return urllib.parse.urlunsplit((parts.scheme, netloc, urllib.parse.quote(parts.path, safe=safe),
                                    urllib.parse.quote(parts.query, safe=safe + "?"), ""))


def add(target: str, name: str = "", path: Path | None = None) -> dict[str, Any]:
    target = (target or "").strip()
    if "://" in target:
        try:
            _clean_url(target)
        except ValueError as exc:
            return {"error": str(exc)}
        kind = "url"
    elif partners.get(target):
        kind = "partner"
    else:
        return {"error": "URL（https://…）か、つないだツールの id（netvision など）を書いてください"}
    row = {"id": uuid.uuid4().hex[:6], "kind": kind, "target": target, "name": name.strip() or target,
           "status": "unknown", "detail": "", "checked": "", "since": ""}
    with _LOCK:
        try:
            rows = _load(path, strict=True)
        except WatchesReadError as exc:
            return {"error": str(exc)}
        rows.append(row)
        _save(rows, path)
    return row


def remove(watch_id: str, path: Path | None = None) -> dict[str, Any]:
    with _LOCK:
        try:
            rows = _load(path, strict=True)
        except WatchesReadError as exc:
            return {"error": str(exc)}
        left = [r for r in rows if r["id"] != watch_id]
        if len(left) == len(rows):
            return {"error": f"監視がありません: {watch_id}"}
        _save(left, path)
    return {"removed": watch_id}


def _probe_url(url: str) -> tuple[bool, str]:
    try:
        url = _clean_url(url)
    except ValueError as exc:
        return False, str(exc)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=TIMEOUT) as resp:
            return resp.status < 400, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"{NO_CONNECT}: {getattr(exc, 'reason', exc)}"
    except (http.client.HTTPException, ValueError) as exc:
        return False, f"返事が HTTP の形ではありません: {type(exc).__name__} {exc}"


def _probe(row: dict[str, Any]) -> tuple[bool, str]:
    if row.get("kind") == "url":
        return _probe_url(row["target"])
    p = partners.get(row["target"])
    if not p:
        return False, "つないだツールの一覧にありません"
    r = partners.probe(p)
    return bool(r.get("alive")), str(r.get("detail") or "")


def _tell(reason: str) -> list[dict[str, Any]]:
    """一覧そのものを読み書きできない理由を、変わったときだけ 1 行にして返す（勤務の記録に出る）。"""
    global _told
    if reason == _told:
        return []
    _told = reason
    return [{"id": "", "name": "監視の一覧", "status": "down", "detail": reason}] if reason else []


def check_all(probe: Callable[[dict[str, Any]], tuple[bool, str]] = _probe, path: Path | None = None,
              tasks_path: Path | None = None) -> list[dict[str, Any]]:
    """全部を見て、落ちたものにトラブル対応のタスクを積む。変わった行だけ返す。"""
    # 通信の間はロックを持たない（足す・外すを待たせない）。書く直前に読み直し、確かめた行の状態だけを反映する。
    # 最初に読んだ一覧で丸ごと上書きすると、確認中に足した監視が消え、外した監視が戻るため
    try:
        targets = _load(path, strict=True)
    except WatchesReadError as exc:
        return _tell(str(exc))
    results: dict[str, tuple[bool, str]] = {}
    for row in targets:
        try:
            results[row["id"]] = probe(row)
        except Exception as exc:  # noqa: BLE001  1 件の想定外で、ほかの監視と社員の一日を止めない。理由は行に残す
            results[row["id"]] = False, f"見られません: {type(exc).__name__}: {exc}"
    with _LOCK:
        try:
            rows = _load(path, strict=True)
        except WatchesReadError as exc:
            return _tell(str(exc))
        changed = _apply(rows, results, tasks_path)
        if results:
            try:
                _save(rows, path)
            except OSError as exc:
                return changed + _tell(f"監視の一覧を書けません: {exc}")
    _tell("")
    return changed


def _is_outside(row: dict[str, Any]) -> bool:
    """回線を通って見に行く監視先か。自分のパソコンの中と、つないだツールは、回線が切れても見えるので数えない。"""
    if row.get("kind") != "url":
        return False
    try:
        host = urllib.parse.urlsplit(row["target"]).hostname or ""
    except ValueError:
        return False
    return bool(host) and host not in ("localhost", "::1") and not host.startswith("127.")


def _add_task(title: str, note: str, priority: int, tasks_path: Path | None, same: str = "") -> str:
    """タスクを積む。片付いていない同じ種類のタスク（題の頭と、note の頭の監視先が同じ物）があれば積まない。

    積めなかったときは理由を返す。呼ぶ側は状態を変えずに残し、次の確認でもう一度積む。
    """
    head = title.split(":")[0]
    try:
        for t in tasks.listing(path=tasks_path):
            if t["status"] in ("todo", "doing") and t.get("by") == "監視" and \
                    (t["title"] == title or (same and t["title"].startswith(head) and t.get("note", "").startswith(same))):
                return ""
        res = tasks.add(title, role="ops", by="監視", priority=priority, kind="トラブル", note=note, path=tasks_path)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return str(res.get("error") or "")


def _apply(rows: list[dict[str, Any]], results: dict[str, tuple[bool, str]],
           tasks_path: Path | None) -> list[dict[str, Any]]:
    """確かめた結果を行に反映し、変わった行を返す。行の line は、回線の問題としてまとめた印。"""
    changed = []
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    outside = [r for r in rows if r["id"] in results and _is_outside(r)]
    lost = [r for r in outside if not results[r["id"]][0] and results[r["id"]][1].startswith(NO_CONNECT)]
    lost_ids = {r["id"] for r in lost} if len(outside) >= LINE_MIN and len(lost) == len(outside) else set()
    for row in rows:
        if row["id"] not in results:
            continue
        ok, detail = results[row["id"]]
        new = "ok" if ok else "down"
        row["checked"], row["detail"] = now, detail
        row.setdefault("name", row["target"])
        row["fails"] = 0 if ok else row.get("fails", 0) + 1
        before, by_line = row.get("status"), bool(row.get("line"))
        in_line = row["id"] in lost_ids
        # 回線の問題としてまとめた行が、回線が戻っても落ちたままなら、その監視先の障害として積み直す
        if new == before and not (new == "down" and by_line and not in_line):
            continue
        if new == "down" and before != "down" and row["fails"] < FAILS_TO_DOWN:
            row["detail"] = f"{detail}（{row['fails']} 回目の失敗。続けて {FAILS_TO_DOWN} 回失敗したら落ちたとします）"
            continue
        error = ""
        if new == "down" and in_line:
            error = _add_task(LINE_TITLE, "外の監視先の全部に、同時につながりませんでした。まずこのパソコンの回線を確かめ、"
                              "回線が正常なら監視先の側を調べてください。\n" + "\n".join(r["target"] for r in lost),
                              1, tasks_path)
        elif new == "down":
            error = _add_task(f"トラブル対応: {row['name']} が落ちています",
                              f"{row['target']} を見たところ「{detail}」でした。原因を調べ、直せるものは直し、"
                              "直せないものは何が要るかを書いてください。", 1, tasks_path, same=f"{row['target']} を見たところ")
        elif before == "down" and not by_line:
            error = _add_task(f"復旧の確認: {row['name']} が戻りました",
                              f"{row['target']} が {detail} に戻りました。原因と再発を防ぐ手を 3 行で残してください。",
                              3, tasks_path, same=f"{row['target']} が ")
        if error:
            row["detail"] = f"{detail}（タスクを積めませんでした: {error}）"
            continue
        row["line"] = in_line
        if new != before:
            row["status"], row["since"] = new, now
            changed.append(row)
    return changed
