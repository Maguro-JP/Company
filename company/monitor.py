"""監視。オーナーが「見ておいて」と頼んだ所を、日勤も夜勤も 5 分おきに見る。

落ちたら、その場で急ぎのトラブル対応のタスクを ops に積む（勤務中の社員は休憩中でも急ぎを先に拾う）。
同じ障害でタスクを積み続けないよう、正常 → 異常に変わったときだけ積み、戻ったら戻ったと記録する。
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


def listing(path: Path | None = None) -> list[dict[str, Any]]:
    return _load(path)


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
        return False, f"つながりません: {getattr(exc, 'reason', exc)}"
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
    global _told  # noqa: PLW0603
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


def _apply(rows: list[dict[str, Any]], results: dict[str, tuple[bool, str]],
           tasks_path: Path | None) -> list[dict[str, Any]]:
    """確かめた結果を行に反映し、変わった行を返す。"""
    changed = []
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for row in rows:
        if row["id"] not in results:
            continue
        ok, detail = results[row["id"]]
        new = "ok" if ok else "down"
        row["checked"], row["detail"] = now, detail
        row.setdefault("name", row["target"])
        if new == row.get("status"):
            continue
        before, row["status"], row["since"] = row.get("status"), new, now
        changed.append(row)
        if new == "down":
            tasks.add(f"トラブル対応: {row['name']} が落ちています", role="ops", by="監視", priority=1, kind="トラブル",
                      note=f"{row['target']} を見たところ「{detail}」でした。原因を調べ、直せるものは直し、"
                           "直せないものは何が要るかを書いてください。", path=tasks_path)
        elif before == "down":
            tasks.add(f"復旧の確認: {row['name']} が戻りました", role="ops", by="監視", priority=3, kind="トラブル",
                      note=f"{row['target']} が {detail} に戻りました。原因と再発を防ぐ手を 3 行で残してください。",
                      path=tasks_path)
    return changed
