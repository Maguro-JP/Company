"""実行の管理。設定の永続化、サイクルの組み立て、実行中のランの保持。

UI（server.py）とCLI（run.py）の両方がここを使う。
"""

from __future__ import annotations

import csv
import itertools
import json
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import context as context_builder
from . import notify
from . import partners, paths, workstyle
from . import tools as toolkit
from . import config as config_module
from .config import AGENTS_DIR, DATA_DIR, DECISIONS_DIR, Config, load_agent, load_config
from .loop import Event, LoopResult, run_loop
from .providers import ProviderError, make_provider

SETTINGS_PATH = DATA_DIR / "settings.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    "provider": "builtin",
    "base_url": "http://localhost:11434/v1",
    "model": "",
    "api_key": "",
    "temperature": 0.2,
    "max_turns": 60,
    "max_tokens_per_run": 0,   # 1つの役職の実行あたりの入力＋出力トークン上限。0 = 無制限
    "saved_keys": {},   # サービス（provider）ごとに覚えておく鍵。サービスを替えても前の鍵を消さず、別のサービスにも送らない
    "roles": {},         # 役職ごとの上書き {"ceo": {"provider": "...", "model": "...", "api_key": "..."}}
    "webhook_url": "",         # Slack / Discord の incoming webhook。空なら知らせない
    "notify_on": "always",     # always | error
    "workday_enabled": True,   # False = 休業。起動し直しても、止めた社員を勝手に出勤させない
    "night_enabled": True,     # False = 夜勤なし
    "ui_animation": True,      # 動き。重い機械では切れる
    "ui_characters": True,     # 社員の絵。切ると名前だけの軽い表示
    "ui_theme": "system",      # system | dark | light
    "context": 8192,     # 内蔵エンジンのコンテキスト長
    "gpu_layers": -1,    # 内蔵エンジン。-1 = GPU があれば全部載せる
}

# 実装系の役職だけ書き込みツールを持つ
WRITER_ROLES = {"builder", "cto", "cmo"}

BUILD_TASK = """
# 今回のタスク

product/ にあるプロダクトを、顧客にとって価値が1つ増える状態にしてください。
何を作るかはあなたが決めます。ただし、以下を満たすまでが1タスクです。

1. list_files（pattern は product/**）と read_file で現状を把握する
2. 実装する（write_file。直すだけなら edit_file）
3. product/tests/ にテストを足す
4. run_command で `cd product && python -m unittest discover -s tests` を実行し、通ることを確認する
5. 通ってから run_command で `git add -A && git commit -m "..."` する（落ちたままコミットしない）

大きく作らないこと。1サイクルで1つ、確実に動くものを足す方が価値が高い。
既にあるものを壊さないこと。終わったら、何を足したかを3行以内で報告してください。
""".strip()

REVIEW_TASK = """
# 今回のタスク

リポジトリの現状を実際に読んで確認し、あなたの役割定義の形式で報告してください。
推測で書かず、read_file で確かめること。テストの状態は、テストのコードと残っている実行の記録を read_file で読んで確認し、実行していないことは実行していないと書くこと。
""".strip()


def load_settings() -> dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    if SETTINGS_PATH.exists():
        try:
            settings.update(json.loads(SETTINGS_PATH.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            pass
    return settings


KEPT = "********"   # 画面に返す「保存済み」の印。この値のまま保存されたら、元の鍵を残す


def _mask_url(url: str) -> str:
    """Webhook の URL は、どこのサービスかだけを見せる（道の部分が鍵）。"""
    from urllib.parse import urlsplit  # noqa: PLC0415
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/{KEPT}" if parts.scheme and parts.netloc else KEPT


def public_settings(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """画面と API に返す設定。鍵そのものは返さない（画面は、変えるときだけ打ち直せばよい）。
    保存した鍵を HTTP で返すと、この PC の番地に届いた相手がだれでも読めてしまう。"""
    out = dict(load_settings() if settings is None else settings)
    out.pop("saved_keys", None)   # 覚えているだけの鍵は、画面にも API にも出さない
    if out.get("api_key"):
        out["api_key"] = KEPT
    if out.get("webhook_url"):
        out["webhook_url"] = _mask_url(str(out["webhook_url"]))
    roles = {}
    for role, over in (out.get("roles") or {}).items():
        over = dict(over) if isinstance(over, dict) else over
        if isinstance(over, dict) and over.get("api_key"):
            over["api_key"] = KEPT
        roles[role] = over
    out["roles"] = roles
    return out


def saved_key_for(provider: str, settings: dict[str, Any] | None = None) -> str:
    """そのサービスのために保存してある鍵。保存した鍵は、保存したときのサービスにだけ使う
    （別のサービスに替えたときに前の鍵を送ると、鍵がよその会社に渡る）。無ければ空（環境変数に落ちる）。"""
    settings = load_settings() if settings is None else settings
    if provider == settings.get("provider"):
        return str(settings.get("api_key") or "")
    kept = settings.get("saved_keys")
    return str((kept if isinstance(kept, dict) else {}).get(provider) or "")


def _keep_secrets(patch: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """画面が「保存済み」の印のまま送り返した鍵を、元の値に戻す。サービスを替える保存では、前のサービスの鍵を引き継がない。"""
    patch = dict(patch)
    old = str(current.get("provider") or "")
    new = str(patch.get("provider") or old)
    if new != old:
        # 前のサービスの鍵は覚えておき（戻したら使える）、新しいサービスには、打たれた鍵か、前にそのサービス用に覚えた鍵だけを使う
        kept = dict(current.get("saved_keys") or {}) if isinstance(current.get("saved_keys"), dict) else {}
        if current.get("api_key"):
            kept[old] = current["api_key"]
        if patch.get("api_key") in (None, "", KEPT):   # 画面は、サービスを替えると鍵の欄を空にして送ってくる
            patch["api_key"] = kept.get(new, "")
        kept.pop(new, None)
        patch["saved_keys"] = kept
        if patch.get("base_url") is None:
            patch["base_url"] = ""   # 番地もサービスごとの物。空なら、そのサービスの既定に落ちる
    elif patch.get("api_key") == KEPT:
        patch["api_key"] = current.get("api_key", "")
    if current.get("webhook_url") and patch.get("webhook_url") == _mask_url(str(current["webhook_url"])):
        patch["webhook_url"] = current["webhook_url"]
    if isinstance(patch.get("roles"), dict):
        was = current.get("roles") if isinstance(current.get("roles"), dict) else {}
        roles = {}
        for role, over in patch["roles"].items():
            if isinstance(over, dict) and over.get("api_key") == KEPT:
                prev = was.get(role) or {}
                same = str(over.get("provider") or new) == str(prev.get("provider") or old)   # その役職が使うサービスが変わっていないか
                over = {**over, "api_key": prev.get("api_key", "") if same else ""}
            roles[role] = over
        patch["roles"] = _keep_role_extras(roles, was, old, new)
    elif new != old:
        # 役職の鍵で、サービスの指定が無い物は、前の全体のサービスの鍵。新しいサービスには持ち込まない
        roles = {}
        for role, over in (current.get("roles") or {}).items():
            if isinstance(over, dict) and over.get("api_key") and not over.get("provider"):
                over = {**over, "api_key": ""}
            roles[role] = over
        patch["roles"] = roles
    return patch


def _keep_role_extras(roles: dict[str, Any], was: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    """画面が送ってくるのは、役職ごとのサービスとモデルだけ。API から入れた、ほかの上書き（鍵、番地、温度、上限）を、
    画面の保存で消さない。鍵と番地は、その役職のサービスが変わらないときだけ残す。"""
    out = dict(roles)
    for role, prev in was.items():
        if not isinstance(prev, dict):
            continue
        over = out.get(role)
        if over is None:
            if not prev.get("provider") and not prev.get("model"):   # 画面には出ていないので、送られてこないだけ
                over = {}
            else:
                continue   # 画面で「全体に従う」に戻した
        if not isinstance(over, dict):
            continue
        same = str(over.get("provider") or new) == str(prev.get("provider") or old)
        keep = {k: v for k, v in prev.items() if k not in over and k not in ("provider", "model") and (same or k not in ("api_key", "base_url"))}
        if over or keep:
            out[role] = {**over, **keep}
    return out


def _check_secrets(patch: dict[str, Any]) -> None:
    """伏せ字の印が混ざった鍵は、画面や API の返事を写しただけの物で、鍵ではない。保存すると、本物の鍵が消える。"""
    found = [("鍵", patch.get("api_key")), ("通知の URL", patch.get("webhook_url"))]
    roles = patch.get("roles") if isinstance(patch.get("roles"), dict) else {}
    found += [(f"{role} の鍵", over.get("api_key")) for role, over in roles.items() if isinstance(over, dict)]
    for label, value in found:
        if KEPT in str(value or ""):
            raise ValueError(f"{label}に伏せ字（{KEPT}）が混ざっています。変えるなら全部を打ち直し、変えないなら伏せ字のまま送ってください")


def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    settings = load_settings()
    patch = _keep_secrets(patch, settings)
    _check_secrets(patch)   # 保存済みの印だけの物は、上で元の鍵に戻っている
    for key in DEFAULT_SETTINGS:
        if key in patch:
            settings[key] = patch[key]
    if not isinstance(settings.get("roles"), dict):
        settings["roles"] = {}
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_PATH)
    return settings


ROLE_OVERRIDE_KEYS = ("provider", "model", "api_key", "base_url", "temperature", "max_turns", "max_tokens_per_run")


def settings_for_role(settings: dict[str, Any], role: str) -> dict[str, Any]:
    """役職ごとの上書きを被せる。空の値は上書きしない（「全体に従う」の意味）。"""
    merged = dict(settings)
    override = (settings.get("roles") or {}).get(role) or {}
    provider = override.get("provider") or settings.get("provider")
    if provider != settings.get("provider"):
        # 役職だけ別のサービスにしたとき、全体のサービスの鍵と番地を持ち込まない（鍵がよその会社に渡り、番地は別の相手を指す）
        merged["api_key"] = saved_key_for(str(provider), settings)
        merged["base_url"] = ""
    for key in ROLE_OVERRIDE_KEYS:
        value = override.get(key)
        if value not in (None, ""):
            merged[key] = value
    return merged


def list_roles() -> list[dict[str, str]]:
    roles = []
    for path in sorted(AGENTS_DIR.glob("*.md")):
        agent = load_agent(path.stem)
        roles.append({"role": agent.role, "title": agent.title, "writes": agent.role in WRITER_ROLES})
    return roles


RUNS_DIR = DATA_DIR / "runs"


@dataclass
class Run:
    id: str
    kind: str                 # cycle | role
    target: str               # cadence 名 or 役職名
    started_at: str
    events: list[Event] = field(default_factory=list)
    status: str = "running"   # running | done | error | stopped
    instruction: str = ""
    stop: threading.Event = field(default_factory=threading.Event)
    _cv: threading.Condition = field(default_factory=threading.Condition)

    def emit(self, event: Event) -> None:
        with self._cv:
            event.setdefault("at", datetime.now().strftime("%H:%M:%S"))
            self.events.append(event)
            self._cv.notify_all()
        # 出来事は 1 行ずつ追記する。起動し直しても履歴が読めるように（画面の「履歴」が読む）
        try:
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            with (RUNS_DIR / f"{self.id}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def finish(self, status: str) -> None:
        with self._cv:
            self.status = status
            self._cv.notify_all()
        try:
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            paths.write_text_atomic(RUNS_DIR / f"{self.id}.json", json.dumps(self.summary(), ensure_ascii=False, indent=1))
        except OSError:
            pass

    def final_texts(self) -> list[dict[str, str]]:
        """役職ごとの最後の text（成果の要約）。履歴の一覧に出す。"""
        out: dict[str, str] = {}
        for ev in self.events:
            if ev.get("type") == "text" and ev.get("role") and not ev.get("interim"):  # 道具と一緒に出た前置きは成果ではない
                out[ev["role"]] = str(ev.get("text", ""))
        return [{"role": r, "text": t} for r, t in out.items()]

    def wait_for(self, index: int, timeout: float) -> list[Event]:
        """index 以降のイベントを返す。無ければ timeout まで待つ。"""
        with self._cv:
            if len(self.events) <= index and self.status == "running":
                self._cv.wait(timeout)
            return self.events[index:]

    def summary(self) -> dict[str, Any]:
        usage = {"input": 0, "output": 0}
        turns = 0
        for ev in self.events:
            if ev.get("type") == "role_end":
                usage["input"] += int((ev.get("usage") or {}).get("input", 0) or 0)
                usage["output"] += int((ev.get("usage") or {}).get("output", 0) or 0)
                turns += int(ev.get("turns", 0) or 0)
        return {
            "id": self.id,
            "kind": self.kind,
            "target": self.target,
            "started_at": self.started_at,
            "status": self.status,
            "events": len(self.events),
            "instruction": self.instruction,
            "turns": turns,
            "usage": usage,
            "results": self.final_texts(),
        }


KEEP_FINISHED = 50   # 私の推測の値。終わった実行をメモリに残す数（画面の続きの表示と、タスクの帳簿との突き合わせに足りる分）


class Registry:
    def __init__(self):
        self._runs: dict[str, Run] = {}
        self._lock = threading.Lock()

    def _prune(self) -> None:
        """終わった実行を、新しい KEEP_FINISHED 件だけ残す。社員は毎日働き続けるので、残し続けると
        出来事ごとメモリに溜まる。外した実行は、記録（data/runs）から history と load で読める。"""
        finished = sorted((r for r in self._runs.values() if r.status != "running"), key=lambda r: r.started_at)
        for run in finished[:max(0, len(finished) - KEEP_FINISHED)]:
            self._runs.pop(run.id, None)

    def create(self, kind: str, target: str, instruction: str | None = None) -> Run:
        run = Run(id=uuid.uuid4().hex[:8], kind=kind, target=target,
                  started_at=datetime.now().isoformat(timespec="seconds"), instruction=instruction or "")
        with self._lock:
            self._runs[run.id] = run
            self._prune()
        return run

    def get(self, run_id: str) -> Run | None:
        return self._runs.get(run_id)

    def all(self) -> list[Run]:
        return sorted(self._runs.values(), key=lambda r: r.started_at, reverse=True)

    def history(self, limit: int = 200) -> list[dict[str, Any]]:
        """今の実行と、記録に残っている過去の実行を合わせて新しい順に。"""
        seen = {r.id: r.summary() for r in self._runs.values()}
        if RUNS_DIR.is_dir():
            for path in RUNS_DIR.glob("*.json"):
                if path.stem in seen:
                    continue
                try:
                    seen[path.stem] = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
        return sorted(seen.values(), key=lambda r: r.get("started_at", ""), reverse=True)[:limit]

    def load(self, run_id: str) -> dict[str, Any] | None:
        """記録から 1 件（出来事つき）。今の実行なら REGISTRY のものを使う。"""
        run = self._runs.get(run_id)
        if run is not None:
            return {**run.summary(), "events": run.events}
        meta = RUNS_DIR / f"{run_id}.json"
        log = RUNS_DIR / f"{run_id}.jsonl"
        if not meta.exists() and not log.exists():
            return None
        try:
            summary = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {"id": run_id, "status": "error"}
        except json.JSONDecodeError:
            summary = {"id": run_id, "status": "error"}
        events: list[dict[str, Any]] = []
        if log.exists():
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return {**summary, "events": events}

    def delete(self, run_id: str) -> bool:
        if run_id in self._runs and self._runs[run_id].status == "running":
            return False
        self._runs.pop(run_id, None)
        removed = False
        for path in (RUNS_DIR / f"{run_id}.json", RUNS_DIR / f"{run_id}.jsonl"):
            if path.exists():
                path.unlink()
                removed = True
        return removed


REGISTRY = Registry()


INSTRUCTED_TASK = """
# オーナーの指示（これだけをやる）

{instruction}

上の指示をそのまま行ってください。指示に無いこと（別の機能を足す、方針を決め直す、提案で止める）はしないでください。
手順は、必要なら list_files と read_file で現状を見てから、指示の通りに作り、テストが要るなら run_command で通し、
終わったら何をしたかを 3 行以内で報告してください。指示が読むだけのものなら、読んだ結果だけを報告してください。
この文や会社の要点を答えに書き写さないでください。答えは指示への返事だけにしてください。
""".strip()


def _task_for(role: str, shared: str, instruction: str | None) -> str:
    """役職の仕事の文。オーナーの指示があるときは、それを先頭に置き、それだけをやらせる。
    末尾に付けると、長い文脈の後ろで小さい模型が指示を無視した（ユーザーの機械で起きた）。"""
    if instruction:
        return f"{INSTRUCTED_TASK.format(instruction=instruction.strip())}\n\n{shared}"
    base = BUILD_TASK if role in WRITER_ROLES else REVIEW_TASK
    return f"{shared}\n\n{base}"


def context_for(settings: dict[str, Any]) -> int:
    """その設定で、実際に使う文脈の長さ。内蔵エンジンは、メモリが足りないと設定の値より縮めて読み込む。
    文の長さを設定の値で決めると、縮んだ機械で、2 回目の道具の結果が入りきらなくなる。"""
    ctx = int(settings.get("context", 8192) or 8192)
    if settings.get("provider") != "builtin":
        return ctx
    from . import local_llm  # noqa: PLC0415
    try:
        layers = int(settings.get("gpu_layers", -1))
    except (TypeError, ValueError):  # 設定の値が壊れている。理由は、このあとの相手を作る所が画面に出す
        return ctx
    return local_llm.planned_context(str(settings.get("model") or ""), ctx, layers)


# 内蔵エンジンの文脈の割り当て（割合は推測の値）。文脈の大きさに合わせて決めた文字数を渡していたが、働き方・道具の一覧・
# 会社の現状だけで文脈の 5〜7 割を使い、道具の結果が 1 つしか入らなかった（読んでから書く仕事が、書く前に打ち切られた）。
# いつも渡す文は、合わせて文脈の半分までにし、残りを、道具の往復と答えに空ける。
# 文字から字句への換算は、デフォルトのモデル（qwen2.5）の字句器で数えた値で、少なめに見る:
# 日本語の文は 1 字句が 1.44〜1.67 文字、道具の一覧の行は 1.9〜2.15 文字、コードは 2.9 文字ほど。
JA_CHARS_PER_TOKEN = 1.5
TOOL_CHARS_PER_TOKEN = 2.0
WORKSTYLE_SHARE = 0.12   # 働き方
TOOLS_SHARE = 0.145      # 道具の一覧（会社の道具と、つないだツールの道具）
DECISIONS_SHARE = 0.08   # 直近の意思決定記録
SMALL_CONTEXT = 4096     # ここまでの文脈では、会社の現状を要点だけにする


def result_chars_for(settings: dict[str, Any], ctx: int | None = None) -> int:
    """道具の結果 1 つの上限の文字数。内蔵エンジンは、文脈の 6 割の文字数（コードなら文脈の 2 割、日本語の文なら 4 割ほど）で切る。
    これは粗い上限で、字句で数えた切り詰めは、内蔵エンジンが呼び出しのたびにする（local_llm.fit_messages）。
    クラウドのモデルは大きいので切らない。"""
    if settings.get("provider") != "builtin":
        return 0
    ctx = context_for(settings) if ctx is None else ctx
    return max(1200, int(ctx * 0.3) * 2)


def notes_chars_for(settings: dict[str, Any], ctx: int | None = None) -> int:
    """文脈がいっぱいになったときに渡し直す、道具の結果の控えの上限の文字数（値は推測）。
    内蔵エンジンの 4096 では、4,000 文字の控えだけで文脈が埋まり、答えを書く余りが無くなる。"""
    if settings.get("provider") != "builtin":
        return 4000
    ctx = context_for(settings) if ctx is None else ctx
    return 1200 if ctx <= 4096 else 4000


def decisions_chars_for(settings: dict[str, Any], ctx: int | None = None) -> int:
    """直近の意思決定記録に使う文字数の上限。内蔵エンジンは、文脈の割り当て（DECISIONS_SHARE）に収める。"""
    if settings.get("provider") != "builtin":
        return context_builder.DECISIONS_CHARS
    ctx = context_for(settings) if ctx is None else ctx
    return min(context_builder.DECISIONS_CHARS, int(ctx * DECISIONS_SHARE * JA_CHARS_PER_TOKEN))


def workstyle_chars_for(settings: dict[str, Any], ctx: int | None = None) -> int:
    """働き方の文に使う文字数の上限。内蔵エンジンは、文脈の割り当て（WORKSTYLE_SHARE）に収める。"""
    ctx = context_for(settings) if ctx is None else ctx
    if settings.get("provider") != "builtin":
        return workstyle.budget_for(ctx)
    return min(workstyle.budget_for(ctx), int(ctx * WORKSTYLE_SHARE * JA_CHARS_PER_TOKEN))


def brief_only(settings: dict[str, Any], ctx: int | None = None) -> bool:
    """会社の現状を、要点だけにするか。内蔵エンジンの小さい文脈では、全文（千字句ほど）が文脈の 3 割を使う。
    詳しい現状は、役職が read_file で読める。"""
    if settings.get("provider") != "builtin":
        return False
    return (context_for(settings) if ctx is None else ctx) <= SMALL_CONTEXT


def _partner_tool_order(extra: dict[str, Any], *hints: str) -> list[str]:
    """相手の道具を、渡す順に並べる。hints（オーナーの指示、役職の定義の順）に名前の出た道具、名前の出た相手の道具の順に先にし、
    残りは相手ごとに 1 つずつ回す（先に登録された相手の道具だけで上限が埋まって、ほかの相手の道具が 1 つも渡らない、を避ける）。"""
    def tool_named(name: str, low: str) -> bool:
        bare = name.partition("__")[2].lower()
        # 相手の名前を付けずに書かれた道具の名前も拾う。ほかの相手の同じ名前の道具を、完全な名前の中の一致で拾わない
        return name.lower() in low or (bool(bare) and re.search(rf"(?<![a-z0-9_]){re.escape(bare)}(?![a-z0-9_])", low) is not None)

    def partner_named(name: str, low: str) -> bool:
        label = extra[name][0].description.partition("]")[0].lstrip("[").strip().lower()  # 説明の頭の [相手の名前]
        return any(word and word in low for word in (name.partition("__")[0].lower(), label))

    first: list[str] = []
    for hint in hints:
        low = hint.lower()
        for named in (tool_named, partner_named):
            first += [name for name in extra if low and name not in first and named(name, low)]
    seen = set(first)
    groups: dict[str, list[str]] = {}
    for name in extra:
        if name not in seen:
            groups.setdefault(name.partition("__")[0], []).append(name)
    rest = [name for row in itertools.zip_longest(*groups.values()) for name in row if name]
    return first + rest


def tools_for(settings: dict[str, Any], can_write: bool, autonomy: dict[str, Any],
              ctx: int | None = None, hint: str = "", role_text: str = "") -> tuple[dict[str, Any], int]:
    """役職に渡す道具と、渡さなかった数。hint はオーナーの指示の文、role_text は役職の定義
    （名前の出た相手の道具を、指示、定義の順に先に渡す）。

    内蔵エンジンは、道具の一覧を指示の文に書く。つないだ相手のツールの道具が多いと、一覧だけで文脈が埋まって、
    最初の呼び出しから入りきらなくなる。会社の道具は全部渡し、相手の道具は、一覧の文字数が上限に収まる分だけ渡す。
    上限は、文脈の割り当て（TOOLS_SHARE）。"""
    core = toolkit.toolset(can_write, autonomy)
    extra = partners.toolset()
    if settings.get("provider") != "builtin" or not extra:
        return {**core, **extra}, 0
    from . import local_llm  # noqa: PLC0415
    ctx = context_for(settings) if ctx is None else ctx
    budget = int(ctx * TOOLS_SHARE * TOOL_CHARS_PER_TOKEN)
    used = len(local_llm.tool_instructions([spec for spec, _ in core.values()]))
    out, dropped = dict(core), 0
    for name in _partner_tool_order(extra, hint, role_text):
        spec, fn = extra[name]
        cost = len(local_llm.tool_line(spec)) + 1
        if used + cost > budget:
            dropped += 1
            continue
        out[name] = (spec, fn)
        used += cost
    return out, dropped


def _system_for(agent_instructions: str, settings: dict[str, Any], instructed: bool, ctx: int | None = None) -> str:
    """役職の system。オーナーの指示があるときは、その旨を一番先に置く（役職の定義より上）。"""
    ctx = context_for(settings) if ctx is None else ctx
    head = ("オーナーの指示が最優先です。役職の定義や会社の現状より、この後の「オーナーの指示」を優先し、指示に無いことはしないでください。\n\n"
            if instructed else "")
    return f"{head}{workstyle.build(max_chars=workstyle_chars_for(settings, ctx))}\n\n{agent_instructions}"


def run_role(
    run: Run, config: Config, settings: dict[str, Any], role: str, cadence: str,
    instruction: str | None = None,
) -> LoopResult | None:
    agent = load_agent(role)
    settings = settings_for_role(settings, role)
    ctx = context_for(settings)  # 1 回だけ数える（内蔵エンジンの見込みは、GPU の空きを調べるので軽くない）
    # 指示があるときは全文の文脈を渡さない。1.5B の模型が「参考」の全文を答えに書き写した（Windows の実走 run 34）
    shared = (context_builder.brief(config) if instruction or brief_only(settings, ctx)
              else context_builder.build(config, cadence, decisions_chars_for(settings, ctx)))
    can_write = role in WRITER_ROLES and bool(config.autonomy.get("write_code", True))

    run.emit({"type": "role_start", "role": role, "title": agent.title,
              "provider": settings.get("provider"), "model": settings.get("model"), "writes": can_write})
    try:
        provider = make_provider(settings)
    except ProviderError as exc:
        run.emit({"type": "error", "role": role, "text": str(exc), "kind": exc.kind})
        return None

    tools, dropped = tools_for(settings, can_write, config.autonomy, ctx, instruction or "", agent.instructions)
    if dropped:
        run.emit({"type": "status", "role": role,
                  "text": f"つないだツールの道具 {dropped} 件は、文脈に入りきらないので渡していません（設定でコンテキスト長を増やすか、クラウドの AI を選ぶと使えます）"})
    result = run_loop(
        provider=provider,
        system=_system_for(agent.instructions, settings, bool(instruction), ctx),
        task=_task_for(role, shared, instruction),
        tools=tools,
        emit=run.emit,
        max_turns=int(settings.get("max_turns", 60)),
        temperature=float(settings.get("temperature", 0.2)),
        stop=run.stop,
        role=role,
        max_total_tokens=int(settings.get("max_tokens_per_run", 0) or 0),
        result_chars=result_chars_for(settings, ctx),
        notes_chars=notes_chars_for(settings, ctx),
    )
    run.emit({"type": "role_end", "role": role, "turns": result.turns,
              "tool_calls": result.tool_calls, "usage": result.usage, "reason": result.stopped_reason})
    try:
        append_run_log(run, role, settings, result)
    except OSError as exc:  # 記録が書けなくても実行は成立している
        run.emit({"type": "status", "role": role, "text": f"実績を記録できませんでした: {exc}"})
    return result


RUN_LOG_FIELDS = ["at", "run_id", "kind", "target", "role", "provider", "model",
                  "turns", "tool_calls", "input_tokens", "output_tokens", "reason"]


def append_run_log(run: Run, role: str, settings: dict[str, Any], result: LoopResult) -> None:
    """役職の実行を1行で残す。後から「実際にどれだけ回ったか」を数字で見るため。"""
    path = config_module.RUNS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=RUN_LOG_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow({
            "at": datetime.now().isoformat(timespec="seconds"),
            "run_id": run.id, "kind": run.kind, "target": run.target, "role": role,
            "provider": settings.get("provider", ""), "model": settings.get("model", ""),
            "turns": result.turns, "tool_calls": result.tool_calls,
            "input_tokens": result.usage.get("input", 0), "output_tokens": result.usage.get("output", 0),
            "reason": result.stopped_reason,
        })


def write_record(config: Config, cadence: str, reports: list[tuple[str, str]]) -> Path:
    DECISIONS_DIR.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    existing = len(list(DECISIONS_DIR.glob(f"{today}-{cadence}*.md")))
    path = DECISIONS_DIR / f"{today}-{cadence}{'-' + str(existing + 1) if existing else ''}.md"
    lines = [f"# {today} {cadence} サイクル", "", f"- 会社: {config.company.get('name', '未設定')}", ""]
    for title, body in reports:
        lines += [f"## {title}", "", body or "（出力なし）", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# 打ち切った理由。画面とタスクの結果に出す
CUT_OFF_TEXT = {
    "max_turns": "ターン上限に達して途中で止まったので、完了にしません。続けるには、設定の最大ターン数を増やしてください。",
    "budget": "トークン上限に達して途中で止まったので、完了にしません。続けるには、設定のトークン上限を増やしてください。",
}


def _execute(run: Run, roles: list[str], cadence: str, instruction: str | None) -> None:
    try:
        config = load_config()
        settings = load_settings()
        reports: list[tuple[str, str]] = []
        usage = {"input": 0, "output": 0}
        status = "done"
        for role in roles:
            if run.stop.is_set():
                status = "stopped"
                break
            result = run_role(run, config, settings, role, cadence, instruction)
            if result is None:
                status = "error"
                break
            usage["input"] += result.usage.get("input", 0)
            usage["output"] += result.usage.get("output", 0)
            if result.stopped_reason == "stopped":
                status = "stopped"
                break
            if result.stopped_reason != "done":
                # 途中で落ちた・打ち切られたのに「完了」と記録すると、やっていない仕事のタスクが完了になり、
                # 外から来た仕事は向こうの Issue まで閉じる。書けた文は捨てずに、通知と結果に残す
                status = "error"
                if result.stopped_reason in CUT_OFF_TEXT:
                    run.emit({"type": "error", "role": role, "text": CUT_OFF_TEXT[result.stopped_reason]})
                if result.final_text:
                    reports.append((load_agent(role).title, result.final_text))
                break
            reports.append((load_agent(role).title, result.final_text))
        if reports and run.kind == "cycle" and status == "done":
            path = write_record(config, cadence, reports)
            run.emit({"type": "status", "role": "", "text": f"記録を書き出しました: {path.name}"})
        if notify.should_notify(settings, status):
            try:
                notify.send(settings["webhook_url"], notify.build_message(run.summary(), status, reports, usage))
                run.emit({"type": "status", "role": "", "text": "Webhook に知らせました"})
            except RuntimeError as exc:
                run.emit({"type": "status", "role": "", "text": f"Webhook に知らせられませんでした: {exc}"})
    except Exception as exc:  # どこで落ちてもランを「running」のまま残さない
        run.emit({"type": "error", "role": "", "text": f"実行中に落ちました: {type(exc).__name__}: {exc}"})
        status = "error"
    finally:
        run.finish(status)


def start_cycle(cadence: str, instruction: str | None = None) -> Run:
    config = load_config()
    roles = config.roles_for(cadence)
    if not roles:
        raise ValueError(f"cadence '{cadence}' が company.yaml にありません。")
    run = REGISTRY.create("cycle", cadence, instruction)
    threading.Thread(target=_execute, args=(run, roles, cadence, instruction), daemon=True).start()
    return run


def start_role(role: str, instruction: str | None = None) -> Run:
    load_agent(role)  # 存在確認
    run = REGISTRY.create("role", role, instruction)
    threading.Thread(target=_execute, args=(run, [role], "manual", instruction), daemon=True).start()
    return run
