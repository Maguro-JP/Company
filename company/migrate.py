"""配布版の作業場を用意する。最初の起動と更新のたびに app.py が呼ぶ。Setup.exe も前の版からの移行で呼ぶ。

    python -m company.migrate                 Program Files の中身から作業場（ProgramData\\Company）を整える
    python -m company.migrate <前の版の場所>  v0.1.x（%LOCALAPPDATA%\\Programs\\Company）の作業場と記録を移す

決まり:
- 作業場に無い物は足す。ある物は、ユーザーも AI も直していない（これまで配った版のどれかと同じ）ときだけ新しい同梱物に替え、
  同梱から消えた物は消す。手の入った物は書き換えない（AI が直したプロダクトと記録を、更新で消さない）。
  「配った版と同じか」は company/known_bundled.txt（tools/known_bundled.py が作る）で見る
- 作業場に置いた同梱物の名前は data/bundled.json に残す。消すのはここに名前がある物だけ（空のファイルや写しは、
  ユーザーの作った物でも中身が配った物と同じになる）。名前があるのに作業場に無い物は、ユーザーが消した物なので戻さない
- 前の版の data/models の .gguf は共有の置き場（C:\\LLM\\gguf）へ移す。同じ名前があれば古い方を消す
- 失敗しても例外で止めない。記録は作業場の migrate.log に残す
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import paths
from .proc import hidden


def _log(root: Path, text: str) -> None:
    try:
        root.mkdir(parents=True, exist_ok=True)
        with (root / "migrate.log").open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().isoformat(timespec='seconds')} {text}\n")
    except OSError:
        pass


def copy_missing(src: Path, dst: Path) -> int:
    """src にあって dst に無いファイルだけを写す。写した数を返す。"""
    count = 0
    if src.is_file():
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            count += 1
        return count
    for item in src.rglob("*"):
        if item.is_dir() or "__pycache__" in item.parts or ".git" in item.parts:
            continue
        target = dst / item.relative_to(src)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            count += 1
    return count


def content_hash(data: bytes) -> str:
    """改行の違い（Windows の git は CRLF で取り出す）で別物に見えないよう、CRLF を LF にそろえて数える。"""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def _sha256(path: Path) -> str:
    return content_hash(path.read_bytes())


def known_hashes(app_root: Path) -> set[str]:
    """これまで配った同梱物のハッシュ。無ければ空（何も上書きしない）。"""
    f = app_root / "company" / "known_bundled.txt"
    try:
        return set(f.read_text(encoding="utf-8").split()) if f.exists() else set()
    except OSError:
        return set()


def _bundled_files(root: Path):
    for name in paths.WORKSPACE_ITEMS:
        src = root / name
        if src.is_file():
            yield Path(name), src
        elif src.is_dir():
            for item in src.rglob("*"):
                if item.is_file() and "__pycache__" not in item.parts and ".git" not in item.parts:
                    yield item.relative_to(root), item


EMPTY_HASH = content_hash(b"")
REQUIRED = frozenset({Path("company.yaml")})   # 無いとアプリが開けないので、消されていても戻す


def _load_placed(workspace: Path) -> set[Path] | None:
    """作業場に置いた同梱物の名前。記録が無い（前の版の作業場）か読めないときは None。"""
    try:
        names = json.loads((workspace / paths.BUNDLED_RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return None
    return {Path(n) for n in names}


def _save_placed(workspace: Path, placed: set[Path]) -> None:
    record = workspace / paths.BUNDLED_RECORD
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
        paths.write_text_atomic(record, json.dumps(sorted(p.as_posix() for p in placed), ensure_ascii=False, indent=0))
    except OSError as exc:
        _log(workspace, f"save {paths.BUNDLED_RECORD} failed: {exc}")


def refresh_bundled(app_root: Path, workspace: Path, known: set[str] | None = None) -> dict[str, int]:
    """更新で変わった同梱物を作業場に反映する。手の入っていない物（配った版のどれかと同じ）だけを替え・消す。"""
    known = known_hashes(app_root) if known is None else known
    result = {"updated": 0, "removed": 0, "kept": 0}
    if not known:
        return result
    bundled = {rel: src for rel, src in _bundled_files(app_root)}
    for rel, src in bundled.items():
        target = workspace / rel
        if not target.exists():
            continue
        try:
            cur = _sha256(target)
            if cur == _sha256(src):
                continue
            if cur in known:
                shutil.copy2(src, target)
                result["updated"] += 1
            else:
                result["kept"] += 1
        except OSError:
            result["kept"] += 1
    placed = _load_placed(workspace)
    for rel, item in list(_bundled_files(workspace)):
        if rel in bundled or (placed is not None and rel not in placed):
            continue
        try:
            cur = _sha256(item)
            # 空のファイルは、だれが作っても同じ中身なので、配った物とは言い切れない
            if cur in known and cur != EMPTY_HASH:
                item.unlink()
                result["removed"] += 1
        except OSError:
            pass
    return result


def ensure_ignore(workspace: Path) -> int:
    """作業場の .gitignore に足りない行だけを足す。オーナーの書いた行は残す。足した行数を返す。
    文字コードを決めつけて読むとオーナーの行を壊すので、バイトのまま比べて後ろに足す。"""
    ignore = workspace / ".gitignore"
    try:
        current = ignore.read_bytes() if ignore.exists() else b""
        have = {line.strip() for line in current.removeprefix(b"\xef\xbb\xbf").splitlines()}
        missing = [line.encode("utf-8") for line in paths.WORKSPACE_IGNORE if line.encode("utf-8") not in have]
        if missing:
            gap = b"\n" if current and not current.endswith(b"\n") else b""
            with ignore.open("ab") as fh:
                fh.write(gap + b"\n".join(missing) + b"\n")
        return len(missing)
    except OSError as exc:
        _log(workspace, f"ensure_ignore failed: {exc}")
        return 0


def untrack_keys(workspace: Path) -> int:
    """もう追跡されている鍵のファイルを、追跡から外す（.gitignore は追跡中の物には効かない）。ファイルは残す。
    外したことは次のコミットで履歴に入る。前のコミットに残った中身は消えない。外した数を返す。"""
    if not (workspace / ".git").exists() or not shutil.which("git"):
        return 0
    try:
        found = subprocess.run(["git", "ls-files", "-z", "-c", "-i", *(f"--exclude={p}" for p in paths.KEY_IGNORE)],
                               cwd=workspace, check=True, capture_output=True, timeout=60, **hidden()).stdout
        names = [n for n in found.decode("utf-8", "surrogateescape").split("\0") if n]
        if names:
            subprocess.run(["git", "--literal-pathspecs", "rm", "-q", "-f", "--cached", "--", *names],
                           cwd=workspace, check=True, capture_output=True, timeout=60, **hidden())
            _log(workspace, f"untrack_keys: {names}")
        return len(names)
    except (subprocess.SubprocessError, OSError) as exc:
        _log(workspace, f"untrack_keys failed: {exc}")
        return 0


def ensure_workspace(app_root: Path, workspace: Path) -> int:
    """作業場にプログラムの同梱物（company.yaml、agents、product、docs）を足し、更新で変わった物を反映する。
    手の入った物は触らない。返すのは足した数。"""
    if workspace.resolve() == app_root.resolve():
        return 0
    refreshed = refresh_bundled(app_root, workspace)
    if refreshed["updated"] or refreshed["removed"]:
        _log(workspace, f"refresh_bundled: {refreshed}")
    added = 0
    # 同梱から消えても作業場に残っている物は、次の起動でも見分けられるように名前を残す
    before = _load_placed(workspace) or set()
    placed = {rel for rel in before if (workspace / rel).exists()}
    try:
        for rel, src in _bundled_files(app_root):
            if rel not in before or rel in REQUIRED:
                added += copy_missing(src, workspace / rel)
            placed.add(rel)
    finally:
        # 途中で写せなくなっても、消された物を次の起動で戻さないように、それまでの名前を残す
        _save_placed(workspace, before | placed if sys.exc_info()[0] else placed)
    (workspace / "data" / "decisions").mkdir(parents=True, exist_ok=True)
    ensure_ignore(workspace)
    untrack_keys(workspace)
    if added:
        _log(workspace, f"ensure_workspace: {added} files added from {app_root}")
    return added


def move_models(old_models: Path, models_dir: Path) -> int:
    """前の置き場の .gguf を共有の置き場へ移す。"""
    moved = 0
    if not old_models.is_dir():
        return 0
    paths.ensure_models_dir(models_dir)
    for gguf in old_models.glob("*.gguf"):
        target = models_dir / gguf.name
        if target.exists() and target.stat().st_size >= gguf.stat().st_size:
            gguf.unlink()
        else:
            shutil.move(str(gguf), str(target))
        moved += 1
    return moved


def migrate_old(old_root: Path, workspace: Path, models_dir: Path) -> dict[str, int]:
    """v0.1.x の作業場と記録を新しい作業場へ移す。無い物だけ足す。"""
    result = {"files": 0, "models": 0}
    if not old_root.is_dir():
        return result
    for name in (*paths.WORKSPACE_ITEMS, "data"):
        src = old_root / name
        if name == "data" and src.is_dir():
            for sub in src.iterdir():
                if sub.name == "models":
                    continue
                result["files"] += copy_missing(sub, workspace / "data" / sub.name)
            continue
        if src.exists():
            result["files"] += copy_missing(src, workspace / name)
    result["models"] = move_models(old_root / "data" / "models", models_dir)
    _log(workspace, f"migrate_old from {old_root}: {result}")
    return result


def main(argv: list[str]) -> int:
    workspace = paths.workspace_root()
    models = paths.models_dir()
    try:
        ensure_workspace(paths.APP_ROOT, workspace)
        if argv:
            migrate_old(Path(argv[0]), workspace, models)
    except Exception as exc:  # 移行で止まるより、動く状態で起動させる
        _log(workspace, f"failed: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
