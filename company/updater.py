"""アプリ本体の更新を確かめて、新しい Setup.exe を取る。CharacterDesigner の chatdraw/updater.py と同じ形。

公開されている最新の版（GitHub の releases/latest）と手元の VERSION を比べる。新しければ Setup.exe を更新の置き場
（作業場の updates\\）に取って、入れるかどうかはユーザーが決める（勝手に入れない）。
確かめられないとき（回線が無い、公開されていない）は、自分で押したときだけ理由を出し、起動時の確認は黙る。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import paths

REPO = "maguro-jp/company"
log = logging.getLogger(__name__)

# 最後に取った Setup.exe を照合したか。digest の無い古い Release では False（取ることは止めない）。
LAST_DOWNLOAD: dict[str, Any] = {"path": None, "verified": False}


class DigestMismatch(RuntimeError):
    """取った中身が Release の digest と合わないとき。壊れた物や差し替えられた物を起こさないために止める。"""


URL = os.environ.get("COMPANY_UPDATE_URL", f"https://api.github.com/repos/{REPO}/releases/latest")


def current() -> str:
    try:
        return (paths.APP_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0"


def _tuple(v: str) -> tuple:
    out = []
    for part in v.lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def newer(latest: str, mine: str) -> bool:
    return _tuple(latest) > _tuple(mine)


def updates_dir() -> Path:
    return paths.workspace_root() / "updates"


def check(url: str = URL, timeout: float = 8.0, quiet: bool = True) -> dict[str, Any] | None:
    """新しい版があれば {version, setup, page, notes} を返す。無い・確かめられないなら None。
    quiet=False なら、確かめられないときは例外のまま返す（押したのに「最新です」と出さない）。"""
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "Company"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        if not quiet:
            raise
        return None
    version = str(data.get("tag_name") or data.get("version") or "")
    if not version or not newer(version, current()):
        return None
    asset = next((a for a in data.get("assets", [])
                  if str(a.get("name", "")).lower().endswith(".exe")), None) or {}
    return {"version": version.lstrip("vV"), "setup": asset.get("browser_download_url"),
            "digest": asset.get("digest"), "page": data.get("html_url", ""),
            "notes": (data.get("body") or "").strip()[:400]}


def download(url: str, on_progress: Callable[[int, int], None] | None = None,
             digest: str | None = None) -> Path:
    """Setup.exe を更新の置き場に取る。途中で切れても壊れたファイルを残さないよう、別名で取ってから名前を替える。
    digest（Release の asset の "sha256:…"）があれば照合し、合わなければ .part を消して DigestMismatch を上げる。
    digest が無い古い Release は照合せずに取り、LAST_DOWNLOAD["verified"] を False にして記録に残す。"""
    dest = updates_dir() / url.rsplit("/", 1)[-1]
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    algo, _, want = (digest or "").partition(":")
    check_it = algo.lower() == "sha256" and bool(want)
    LAST_DOWNLOAD.update(path=None, verified=False)
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "Company"})
    with urllib.request.urlopen(req, timeout=60) as r, part.open("wb") as fh:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if on_progress:
                on_progress(done, total)
    if total and done < total:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"途中で切れました（{done}/{total} バイト）。もう一度押してください")
    if check_it:
        got = h.hexdigest()
        if got != want.strip().lower():
            part.unlink(missing_ok=True)
            raise DigestMismatch(f"取った Setup.exe の中身が公開されている物と一致しません（sha256 の期待値 {want[:12]}…、"
                                 f"実際 {got[:12]}…）。壊れているか差し替えられている恐れがあるので置きませんでした")
    else:
        log.warning("Release に sha256 の digest が無いので、%s の中身を照合していません", url)
    part.replace(dest)
    LAST_DOWNLOAD.update(path=str(dest), verified=check_it)
    return dest


UAC_REFUSED = 1223   # ERROR_CANCELLED。管理者の確認で「いいえ」を押した


def launch(setup: Path) -> bool:
    """取った Setup.exe を起こす。入れるのは Setup.exe の案内に沿ってユーザーが進める。Windows でだけ動く。
    管理者の確認で「いいえ」を押したときは False。Setup.exe は管理者の権限が要るので、その確認を出せる
    os.startfile で起こす（subprocess では、確認が出ずに、権限が足りないという失敗になる）。"""
    if sys.platform != "win32":
        raise RuntimeError("Setup.exe は Windows でだけ実行できます")
    try:
        os.startfile(str(setup))  # type: ignore[attr-defined]
    except OSError as exc:
        if getattr(exc, "winerror", None) == UAC_REFUSED:
            return False
        raise
    return True
