"""エージェントに渡すツール。全てリポジトリ内に閉じる。

パスは ROOT 配下に制限する。コマンド実行は ROOT を作業ディレクトリに、タイムアウト付き。
Windows / Linux の両方で動くよう shell=True で実行する。
"""

from __future__ import annotations

import re
import os
import subprocess
import sys
import time
from pathlib import Path, PurePath
from typing import Any, Callable

from . import paths
from .proc import POLL_SEC, hidden, kill_tree, result_limit, stop_requested
from .config import ROOT
from .providers import ToolSpec

MAX_OUTPUT_CHARS = 20_000
COMMAND_TIMEOUT_SEC = 300

# 憲章 4 節「テストが落ちた状態でコミットしない」を、お願いではなく道具の側で止める。
# コミットの直前にこのコマンドを走らせ、落ちていればコミット自体を実行しない。
# git の後ろに来てよいのは、オプション（-c key=val、-C path、-q など）だけ。`git log --grep commit` を巻き込まない
COMMIT_PATTERN = re.compile(r"\bgit(?:\s+-\S*(?:\s+[^-\s]\S*)?)*\s+commit\b")
# Python の道に空白が入る（C:\Program Files\Company\python）ので引用符で包む。包まずに落ちた
PYTHON = f'"{sys.executable}"'
TEST_COMMAND = f"cd product && {PYTHON} -m unittest discover -s tests"

ToolFn = Callable[[dict[str, Any]], str]


def _resolve(raw: str) -> Path:
    path = (ROOT / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    try:
        # ROOT も resolve する。Windows の短い名前（RUNNER~1）のまま比べると、同じ場所でも外と判定して書き込みを拒んだ
        path.relative_to(Path(ROOT).resolve())
    except ValueError:
        raise PermissionError(f"リポジトリの外は触れません: {raw}")
    return path


def _clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + f"\n...（{len(text) - MAX_OUTPUT_CHARS} 文字省略）"


def read_file(args: dict[str, Any]) -> str:
    path = _resolve(args["path"])
    if not path.exists():
        return f"ファイルが存在しません: {args['path']}"
    if path.is_dir():
        # 「list_files を使って」とだけ返すと、小さいモデルは 2 つの道具を往復した（3B の実走）。中を見せて終わらせる
        return f"ディレクトリなので、中の一覧を返します:\n{list_files({'pattern': args['path']})}"
    if paths.is_key_file(path):
        return f"読みませんでした: {paths.KEY_FILE_REFUSAL}（{args['path']}）"
    return _page(path.read_text(encoding="utf-8", errors="replace"), args.get("start_line"))


def _limit() -> int:
    """この実行で、道具の結果 1 つに見せられる文字数。"""
    return min(MAX_OUTPUT_CHARS, result_limit.get() or MAX_OUTPUT_CHARS)


PAGE_NOTE = 120   # 続きの案内のために空けておく文字数


def _page(text: str, start_line: Any) -> str:
    """start 行目から、上限に入る分だけを行の切れ目まで見せ、続きがあれば、次に読む行の番号を添える。

    前は頭の部分しか読めなかった。見えていない後ろを知らないままファイルを丸ごと書き直すと、後ろが消える。"""
    try:
        start = max(1, int(start_line))   # 小さいモデルは数を文字で送ることがある
    except (TypeError, ValueError, OverflowError):
        start = 1   # 読めない値は、断らずに頭から見せる
    limit = _limit()
    if start == 1 and len(text) <= limit:
        return text
    rows = text.split("\n")
    if rows[-1] == "":
        rows.pop()   # 最後の改行の後ろは、行に数えない
    if start > len(rows):
        return f"このファイルは {len(rows)} 行です。{start} 行目はありません"
    room, shown, used = max(1, limit - PAGE_NOTE), [], 0
    for row in rows[start - 1:]:
        if shown and used + len(row) + 1 > room:
            break
        shown.append(row[:room])
        used += len(row) + 1
    end = start + len(shown) - 1
    long = f"{start} 行目は長いので途中までです。" if len(rows[start - 1]) > room else ""
    more = f"続きは read_file の start_line={end + 1}" if end < len(rows) else ""
    return "\n".join(shown) + (f"\n...（{long}全 {len(rows)} 行のうち {start}〜{end} 行目。{more}）" if more or long else "")


def edit_file(args: dict[str, Any]) -> str:
    """ファイルの 1 か所だけを置き換える。長いファイルを丸ごと書き直さずに直せる。"""
    path, name = _resolve(args["path"]), args["path"]
    old, new = args.get("old"), args.get("new")
    if not isinstance(old, str) or not old:
        return f"引数が不正です: old（今ある文字列）がありません。{name} は書き換えていません。"
    if not isinstance(new, str):
        return f"引数が不正です: new（置き換えたあとの文字列）がありません。{name} は書き換えていません。"
    if paths.is_key_file(path):
        return f"鍵を持つファイルなので、{name} は書き換えていません（設定は会社の画面から変えます）。"
    if not path.is_file():
        return f"ファイルが存在しません: {name}"
    try:
        raw = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return f"UTF-8 の文字のファイルではないので、{name} は書き換えていません。"
    # 読むときは改行が \n に揃って見えるので、揃えてから探し、元の改行に戻して書く
    crlf = "\r\n" in raw
    text, old, new = (s.replace("\r\n", "\n") for s in (raw, old, new))
    found = text.count(old)
    if found != 1:
        why = "old の文字列が見つかりません。read_file で今の中身を読み、そのまま写してください" if not found else (
            f"old と同じ文字列が {found} か所にあります。前後の行も入れて、1 か所に決まる形にしてください")
        return f"{why}。{name} は書き換えていません。"
    text = text.replace(old, new)
    _write(path, text.replace("\n", "\r\n") if crlf else text)
    return f"1 か所を直しました: {name}"


def _write(path: Path, text: str) -> None:
    """書いている途中で落ちても、元のファイルが半分だけの中身にならないよう、別名に書いてから名前を替える。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    os.replace(tmp, path)


def write_file(args: dict[str, Any]) -> str:
    path = _resolve(args["path"])
    content = args.get("content")
    # 小さいモデルは content を付け忘れたり、別の名前で送ったりする。空として書くと、既にあるファイルが 0 バイトになり、
    # モデルには成功と返るので直しも入らない。中身が無い呼び出しは書かずに、言い直させる
    if not isinstance(content, str):
        return f"引数が不正です: content（書く中身の文字列）がありません。{args['path']} は書き換えていません。中身を content に入れて、もう一度呼んでください。"
    if paths.is_key_file(path):
        return f"鍵を持つファイルなので、{args['path']} は書き換えていません（設定は会社の画面から変えます）。"
    if content == "" and path.is_file() and path.stat().st_size > 0:
        return f"中身が空なので、{args['path']} は書き換えていません（既にある中身が消えます）。書く中身を content に入れてください。"
    have = len(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else 0
    # 1 回では読み切れない長さのファイルを、半分より短く書き直すのは、見えていた頭だけを書いた形（半分は推測の値）
    if have > _limit() and len(content) < have // 2:
        return (f"{args['path']} は {have} 文字あり、1 回では全部を読めません。{len(content)} 文字で書き直すと後ろが消えるので、書き換えていません。"
                "直す所だけを edit_file で置き換えてください。")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write(path, content)
    return f"書き込みました: {args['path']} ({len(content)} 文字)"


def _inside(path: Path, root: Path) -> bool:
    """リンクをたどった先が、作業場の中にあるか。"""
    try:
        path.resolve().relative_to(root)
    except (ValueError, OSError):
        return False
    return True


def list_files(args: dict[str, Any]) -> str:
    pattern = args.get("pattern") or "**/*"
    # read_file と write_file は _resolve で外を断る。ここだけ断らないと、上へ出る形（..）や絶対の形で、作業場の外にある
    # ファイルの名前が、道具の結果としてモデルの相手（クラウドの LLM）と報告に出る。0 件に見せず、断った理由を返す
    shape = PurePath(pattern)
    if shape.anchor or ".." in shape.parts:
        raise PermissionError(f"リポジトリの外は見られません: {pattern}（パターンは、リポジトリの中の相対の形で書いてください）")
    root = Path(ROOT).resolve()
    folder = pattern.rstrip("/\\")
    is_dir = bool(folder) and not any(c in folder for c in "*?[") and (Path(ROOT) / folder).is_dir()
    if is_dir:   # glob はディレクトリそのものしか返さず「該当なし」になる。名前だけ渡されたら、中を並べる
        pattern = f"{folder}/**/*"
    skip = {".git", "__pycache__", "node_modules", ".venv", "venv"}
    found = []
    # 点で始まる場所（.claude など、開発の道具）は、パターンで名指ししたときだけ見せる。始めの作業場では、**/*.py の答えが
    # 全部 .claude の下になり、小さいモデルは製品ではなくその 1 つを読み続けた。省いた数は答えに書く
    named = any(part.startswith(".") for part in PurePath(pattern).parts)
    base, hidden = len(Path(ROOT).parts), 0
    for path in sorted(ROOT.glob(pattern)):
        if any(part in skip for part in path.parts):
            continue
        if path.is_file() and _inside(path, root):   # 中に置いたリンクの先が外なら、名前も返さない
            if not named and any(part.startswith(".") for part in path.parts[base:-1]):
                hidden += 1
                continue
            found.append(path.relative_to(ROOT).as_posix())
        if len(found) >= 500:
            found.append("...（500件で打ち切り）")
            break
    lines = found or ["（空のディレクトリです。中にファイルはありません）" if is_dir else "（該当なし）"]
    if hidden:
        lines.append(f"（点で始まるディレクトリの {hidden} 件は省きました。見るときは .claude/** のように名指しします）")
    return "\n".join(lines)


class _Stopped(Exception):
    """コマンドの途中で「止める」が押された。"""


def _run(command: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """コマンドを動かす。時間切れと「止める」では、シェルの子も孫も一緒に止める。

    subprocess.run の時間切れはシェルだけを止めるので、シェルが起こしたテストやサーバーが残り続けた。"""
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=sys.platform != "win32", **hidden())
    deadline = time.monotonic() + COMMAND_TIMEOUT_SEC
    while True:
        try:
            out, err = proc.communicate(timeout=POLL_SEC)
            return subprocess.CompletedProcess(command, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            stopped = stop_requested()
            if not stopped and time.monotonic() < deadline:
                continue
        kill_tree(proc)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass  # OS が止めきれない処理を待ち続けない
        if stopped:
            raise _Stopped
        raise subprocess.TimeoutExpired(command, COMMAND_TIMEOUT_SEC)


def _tests_block_commit(command: str) -> str | None:
    """コミットなら先にテストを走らせ、落ちていれば断る文を返す。通れば None。"""
    if not COMMIT_PATTERN.search(command) or not TEST_COMMAND:
        return None
    try:
        proc = _run(TEST_COMMAND)
    except subprocess.TimeoutExpired:
        return f"コミットを止めました: テストが {COMMAND_TIMEOUT_SEC} 秒で終わりませんでした（{TEST_COMMAND}）"
    if proc.returncode == 0:
        return None
    tail = "\n".join((proc.stderr or proc.stdout or "").rstrip().splitlines()[-15:])
    return (
        "コミットを止めました: テストが落ちています（ガードレール「テストが落ちている状態でコミットしない」）。"
        f"先に直してください。\n実行: {TEST_COMMAND}\nexit code: {proc.returncode}\n{tail}"
    )


def _command_env() -> dict[str, str]:
    """配布版（同梱の Python）でも `python` が通るように、動かしている Python の場所を PATH の先頭に足す。"""
    env = dict(os.environ)
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    return env


def run_command(args: dict[str, Any]) -> str:
    command = args["command"]
    try:
        refusal = _tests_block_commit(command)
        if refusal:
            return _clip(refusal)
        proc = _run(command, _command_env())
    except _Stopped:
        return f"止められたので、途中でやめました: {command}"
    except subprocess.TimeoutExpired:
        return f"タイムアウト（{COMMAND_TIMEOUT_SEC}秒）: {command}"
    out = proc.stdout
    if proc.stderr:
        out += ("\n[stderr]\n" if out else "[stderr]\n") + proc.stderr
    out = out.rstrip() or "（出力なし）"
    return _clip(f"exit code: {proc.returncode}\n{out}")


READ_ONLY: dict[str, tuple[ToolSpec, ToolFn]] = {
    "read_file": (
        ToolSpec(
            name="read_file",
            description="リポジトリ内のファイルを読む。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "リポジトリルートからの相対パス"},
                    "start_line": {"type": "integer", "description": "続きを読むときの、読み始める行"},
                },
                "required": ["path"],
            },
        ),
        read_file,
    ),
    "list_files": (
        ToolSpec(
            name="list_files",
            description="リポジトリ内のファイルを glob で列挙する。例: 'product/**/*.py'",
            parameters={
                "type": "object",
                "properties": {"pattern": {"type": "string", "description": "glob パターン。省略時は全て"}},
            },
        ),
        list_files,
    ),
}

# run_command は読み取り専用には含めない。シェルそのもので、ファイルの作成・上書き・
# 削除・git push まで何でもできるため、実質は書き込みの道具。読み取り専用の役職
# （ceo/cfo/ops）に渡すと、書き込み役職を builder/cto/cmo に限る設計が崩れる。
WRITE: dict[str, tuple[ToolSpec, ToolFn]] = {
    **READ_ONLY,
    "run_command": (
        ToolSpec(
            name="run_command",
            description=(
                "シェルコマンドをリポジトリルートで実行し、終了コードと出力を返す。"
                f"テスト実行や git に使う。Python は `{Path(sys.executable).name}` で呼べる。"
            ),
            parameters={
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        ),
        run_command,
    ),
    "write_file": (
        ToolSpec(
            name="write_file",
            description="リポジトリ内のファイルを作成または上書きする。必要なディレクトリは自動で作る。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "リポジトリルートからの相対パス"},
                    "content": {"type": "string", "description": "ファイル全体の内容"},
                },
                "required": ["path", "content"],
            },
        ),
        write_file,
    ),
    "edit_file": (
        ToolSpec(
            name="edit_file",
            description="今あるファイルの 1 か所だけを置き換える。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "リポジトリルートからの相対パス"},
                    "old": {"type": "string", "description": "今ある文字列（1 か所に決まる長さ）"},
                    "new": {"type": "string"},
                },
                "required": ["path", "old", "new"],
            },
        ),
        edit_file,
    ),
}


# autonomy（company.yaml）のキーごとに、道具の側で止めるコマンドの形。write_code は toolset で書き込みの道具を渡さないことで止める。
# お願い（文脈の「できない」）だけだと、模型が読み飛ばして実行してしまうため、実行の前に断る。
AUTONOMY_PATTERNS: dict[str, re.Pattern] = {
    "commit": COMMIT_PATTERN,
    "push": re.compile(r"\bgit(?:\s+-\S*(?:\s+[^-\s]\S*)?)*\s+push\b"),
    "can_merge_pull_requests": re.compile(r"\bgh\s+pr\s+merge\b|/pulls/\d+/merge\b"),
}


def _autonomy_refusal(command: str, autonomy: dict[str, Any]) -> str | None:
    for key, pattern in AUTONOMY_PATTERNS.items():
        if not autonomy.get(key, True) and pattern.search(command):
            return f"実行しませんでした: autonomy の {key} が false です（company.yaml）。オーナー作業として書き出してください。"
    return None


def toolset(can_write: bool, autonomy: dict[str, Any] | None = None) -> dict[str, tuple[ToolSpec, ToolFn]]:
    if not can_write:
        return READ_ONLY
    if not autonomy or all(autonomy.get(key, True) for key in AUTONOMY_PATTERNS):
        return WRITE

    def guarded_run_command(args: dict[str, Any]) -> str:
        return _autonomy_refusal(args["command"], autonomy) or run_command(args)

    return {**WRITE, "run_command": (WRITE["run_command"][0], guarded_run_command)}
