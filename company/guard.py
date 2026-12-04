"""警備。会社の中の危ない所を見回って知らせる。

鍵がファイルに書かれたまま、鍵を持つファイルが git に入ったまま、鍵を暗号なしで送る設定、開けたままの口。
どれも、気づかないうちに外へ漏れる形になる。LLM もネットワークも使わない決まった処理で、1 時間に 1 回見る。

見つけても勝手に直さない。鍵を消す・作り直す・設定を変えるのは、持ち主の判断が要る。
重大だけを急ぎのタスクにし、同じ物を見回りのたびに積み増さない（知らせた id を覚えておく）。
鍵そのものは、結果にも記録にもタスクにも書かない。先頭の 4 文字だけを出す。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import config, partners, tasks
from .proc import hidden

CRITICAL = "重大"
WARNING = "注意"
MAX_BYTES = 1_000_000
SKIP_DIRS = {".git", "data", "node_modules", ".claude", "tests"}
KEY_FILES = ("settings.json", "task_links.json", "phone.json")   # data/ の中の、鍵を持つファイル
PHONE_OPEN_HOURS = 24
PHONE_FAILED = 5
FINDINGS_MAX = 50
GIT_TIMEOUT = 30
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_LOCK = threading.Lock()   # 勤務の見回りと「今すぐ見回り」が重ならないようにする

# 形が決まっていて、ふつうの文にはまず出ない型だけ。当てずっぽうの型（長い英数字など）は入れない。
# まちがいの知らせが多いと、本物の知らせが読まれなくなる
SECRET_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    ("aws", "AWS の鍵", re.compile(r"(?<![0-9A-Za-z])AKIA[0-9A-Z]{16}(?![0-9A-Za-z])")),
    ("github", "GitHub の鍵", re.compile(r"(?<![0-9A-Za-z])ghp_[0-9A-Za-z]{36}(?![0-9A-Za-z])")),
    ("github-pat", "GitHub の鍵", re.compile(r"(?<![0-9A-Za-z])github_pat_[0-9A-Za-z]{22}_[0-9A-Za-z]{59}(?![0-9A-Za-z])")),
    ("anthropic", "Anthropic の鍵", re.compile(r"(?<![0-9A-Za-z])sk-ant-[0-9A-Za-z_-]{40,}")),
    ("google", "Google の鍵", re.compile(r"(?<![0-9A-Za-z])AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])")),
    ("slack", "Slack の鍵", re.compile(r"(?<![0-9A-Za-z])xox[baprs]-[0-9A-Za-z-]{10,}")),
    ("private-key", "秘密鍵", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
]


def _when(now: datetime | float | None) -> datetime:
    if now is None:
        return datetime.now()
    return now if isinstance(now, datetime) else datetime.fromtimestamp(float(now))


def mask(secret: str) -> str:
    """先頭の 4 文字だけを残す。どの鍵かの見当は付き、鍵としては使えない。"""
    return secret[:4] + "…（残りは伏せています）"


def _finding(fid: str, level: str, text: str, fix: str) -> dict[str, str]:
    return {"id": fid, "level": level, "text": text, "fix": fix}


def _git(root: Path, *args: str) -> list[str] | None:
    """git の出力を名前の並びで返す。git が無い・リポジトリでないときは None（配布版の作業場は git が無いことがある）。"""
    try:
        out = subprocess.run(["git", "-C", str(root), args[0], "-z", *args[1:]], capture_output=True, timeout=GIT_TIMEOUT,
                             check=False, **hidden())
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return [n for n in out.stdout.decode("utf-8", errors="replace").split("\0") if n]


def _walk(root: Path) -> list[str]:
    names: list[str] = []
    for top, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel = Path(top).relative_to(root)
        names.extend((rel / f).as_posix() for f in files)
    return names


def _text_files(root: Path) -> list[tuple[str, Path]]:
    """見る対象。追跡しているファイルと、無視していない新しいファイルのうち、小さくてバイナリでない物。"""
    names = _git(root, "ls-files", "-co", "--exclude-standard")
    if names is None:
        names = _walk(root)
    out: list[tuple[str, Path]] = []
    for name in sorted(set(names)):
        if SKIP_DIRS & set(Path(name).parts):
            continue
        path = root / name
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
                continue
            path.resolve().relative_to(root)
        except (OSError, ValueError):
            continue
        out.append((name, path))
    return out


def scan_secrets(root: Path) -> list[dict[str, str]]:
    """作業場のテキストに、鍵らしい文字列が無いか。ファイルと型ごとに 1 件にまとめる（行が動いても id が変わらないように）。"""
    found: list[dict[str, str]] = []
    for name, path in _text_files(root):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\0" in raw[:8192]:
            continue
        hits: dict[str, tuple[str, int, str, int]] = {}   # 型 → (呼び名, 最初の行, 伏せた形, 件数)
        for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            for kind, label, pattern in SECRET_PATTERNS:
                m = pattern.search(line)
                if not m:
                    continue
                first = hits.get(kind)
                hits[kind] = (label, lineno, mask(m.group(0)), 1) if first is None else (*first[:3], first[3] + 1)
        for kind, (label, lineno, shown, count) in hits.items():
            more = f"（ほか {count - 1} 行）" if count > 1 else ""
            found.append(_finding(
                f"secret:{kind}:{name}", CRITICAL,
                f"{name}:{lineno} に {label}らしい文字列があります: {shown}{more}",
                "その鍵を発行元で無効にして作り直し、ファイルから消してください（git に入れていたら履歴にも残っています）"))
    return found


def tracked_key_files(root: Path, data: Path) -> list[dict[str, str]] | None:
    """鍵を持つファイルが git に追跡されていないか。git で確かめられないときは None。"""
    try:
        rel = data.relative_to(root)
    except ValueError:
        return None
    names = [(rel / f).as_posix() for f in KEY_FILES]
    tracked = _git(root, "ls-files", "--", *names)
    if tracked is None:
        return None
    return [_finding(f"tracked:{n}", CRITICAL, f"鍵を持つファイル {n} が git に追跡されています",
                     f"git rm --cached {n} で追跡を外し、中の鍵を作り直してください")
            for n in names if n in tracked]


def _plain_http(url: Any) -> str:
    """暗号なし（http://）で PC の外へ出る URL なら、相手の名前を返す。URL そのものは返さない（鍵を含むことがある）。"""
    if not isinstance(url, str) or not url.strip().lower().startswith("http://"):
        return ""
    host = urlsplit(url.strip()).hostname or ""
    return "" if host in LOCAL_HOSTS else (host or "（相手の名前なし）")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def check_webhook(data: Path) -> list[dict[str, str]]:
    settings = _read_json(data / "settings.json")
    host = _plain_http(settings.get("webhook_url")) if isinstance(settings, dict) else ""
    if not host:
        return []
    return [_finding("webhook:http", WARNING, f"知らせの送り先（{host}）が http:// です。URL に含まれる鍵が暗号なしで流れます",
                     "設定の webhook の URL を https:// の物に変えてください")]


def check_links(data: Path, partners_file: Path) -> list[dict[str, str]]:
    """トークンを持つのに http:// のつなぎ先。トークンが暗号なしで流れる。"""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    links = _read_json(data / "task_links.json")
    for link in links if isinstance(links, list) else []:
        if not isinstance(link, dict) or not link.get("token"):
            continue
        host = _plain_http(link.get("target"))
        if host:
            seen.add(str(link.get("id")))
            out.append(_finding(f"link:{link.get('id')}", WARNING,
                                f"外のタスク管理「{link.get('name') or link.get('id')}」（{host}）は http:// なのにトークンを送っています",
                                "URL を https:// の物でつなぎ直してください"))
    extra = _read_json(partners_file)
    for p in extra if isinstance(extra, list) else []:
        if not isinstance(p, dict) or str(p.get("id")) in seen:
            continue   # MCP のつなぎ先は相手にも同じ id で載る。二重に知らせない
        parts = [v for v in (p.get("mcp"), p.get("http")) if isinstance(v, dict)]
        has_token = bool(p.get("token")) or any(v.get("headers") or v.get("token") for v in parts)
        host = next((h for h in (_plain_http(v.get("url") or v.get("base_url")) for v in parts) if h), "")
        if has_token and host:
            out.append(_finding(f"partner:{p.get('id')}", WARNING,
                                f"追加の相手「{p.get('name') or p.get('id')}」（{host}）は http:// なのにトークンを送っています",
                                "URL を https:// の物でつなぎ直してください"))
    return out


def _since(value: Any) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(float(value))
        if isinstance(value, str) and value:
            return datetime.fromisoformat(value).replace(tzinfo=None)
    except (ValueError, OSError, OverflowError):
        return None
    return None


def check_phone(when: datetime) -> list[dict[str, str]] | None:
    """スマホの口。読むだけ。開いた時刻も、まちがえた回数も分からなければ None（見ていない）。"""
    from . import phone  # noqa: PLC0415  口を開く物（uvicorn）を、見回りのたびに読み込まないため
    status = phone.status()
    out: list[dict[str, str]] = []
    looked = False
    opened = _since(status.get("since"))
    if opened is not None:
        looked = True
        if status.get("on", True) and when - opened > timedelta(hours=PHONE_OPEN_HOURS):
            out.append(_finding("phone:open", WARNING,
                                f"スマホの口が {opened:%m/%d %H:%M} から開けたままです",
                                "使い終えたら、タスク欄の「スマホから依頼する」で「閉じる」を押してください"))
    if "failed" in status:
        looked = True
        if int(status.get("failed") or 0) >= PHONE_FAILED:
            out.append(_finding("phone:failed", WARNING, "数字を何度もまちがえたスマホがありました",
                                "心当たりが無ければ口を閉じ、「つないだスマホを忘れる」を押してからつなぎ直してください"))
    return out if looked else None


def _state(data: Path) -> dict[str, Any]:
    d = _read_json(data / "guard.json")
    return d if isinstance(d, dict) else {}


def _notify(new: list[dict[str, str]], tasks_path: Path | None) -> bool:
    """新しい重大を、急ぎのタスク 1 件にまとめて積む。何件あっても 1 件にするのは、帳簿を知らせで埋めないため。"""
    title = "セキュリティ: " + new[0]["text"] + (f"（ほか {len(new) - 1} 件）" if len(new) > 1 else "")
    note = "\n".join(f"・{f['text']}\n　直し方: {f['fix']}" for f in new)
    row = tasks.add(title, role="ops", note=note, kind="トラブル", priority=1, by="警備", path=tasks_path)
    return "error" not in row


def patrol(now: datetime | float | None = None, root: Path | str | None = None,
           data_dir: Path | str | None = None) -> dict[str, Any]:
    """見回って、見つけた物を返す。最後の結果と知らせた id は data/guard.json に書く。

    root と data_dir は試験が仮の作業場を渡すための物。渡さなければ本物の作業場を見る。"""
    when = _when(now)
    ws = Path(root or config.ROOT).resolve()
    data = Path(data_dir or config.DATA_DIR).resolve()
    custom = root is not None or data_dir is not None
    findings: list[dict[str, str]] = []
    checked: list[str] = []
    skipped: list[str] = []

    def look(name: str, fn: Any) -> None:
        try:
            got = fn()
        except Exception as exc:  # noqa: BLE001  1 つの確認の失敗で、ほかの確認を止めない。理由は結果に出す
            skipped.append(f"{name}: {type(exc).__name__}: {exc}")
            return
        if got is None:
            skipped.append(f"{name}: 確かめる手段がありません")
            return
        checked.append(name)
        findings.extend(got)

    with _LOCK:
        look("作業場の鍵", lambda: scan_secrets(ws))
        look("git に入った鍵のファイル", lambda: tracked_key_files(ws, data))
        look("知らせの送り先", lambda: check_webhook(data))
        look("つなぎ先の通信", lambda: check_links(data, data / "partners.json" if custom else partners.PARTNERS_FILE))
        look("スマホの口", lambda: check_phone(when))
        findings = findings[:FINDINGS_MAX]
        told = {str(t) for t in _state(data).get("told") or []}
        current = {f["id"] for f in findings if f["level"] == CRITICAL}
        new = [f for f in findings if f["level"] == CRITICAL and f["id"] not in told]
        told &= current   # 消えた物は忘れる。また出たら、また知らせる
        if new and _notify(new, data / "tasks.json" if custom else None):
            told |= {f["id"] for f in new}
        result: dict[str, Any] = {"at": when.isoformat(timespec="seconds"), "findings": findings, "checked": checked}
        if skipped:
            result["skipped"] = skipped
        try:
            data.mkdir(parents=True, exist_ok=True)
            (data / "guard.json").write_text(json.dumps({"last": result, "told": sorted(told)}, ensure_ascii=False, indent=1),
                                             encoding="utf-8")
        except OSError as exc:
            result["error"] = f"guard.json: {exc}"
    return result


def last(data_dir: Path | str | None = None) -> dict[str, Any] | None:
    """最後の見回りの結果。まだ 1 回も見回っていなければ None。"""
    got = _state(Path(data_dir or config.DATA_DIR)).get("last")
    return got if isinstance(got, dict) else None
