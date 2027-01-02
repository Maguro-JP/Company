"""会社を外から操作するための関数。Gemini・MCP（AdaptiveAIStudio）のどちらもここを呼ぶ。

入口は複数あっても、できることは1つの表で決める。入口ごとに別の操作が
できると、どこから何が起きたか追えなくなる。
"""

from __future__ import annotations

import re
from typing import Any

from . import guard, janitor, monitor, paths, runner, task_links, tasks
from .config import ROOT, load_config

TASK_FUNCTIONS: list[dict[str, Any]] = [
    {
        "name": "task_list",
        "description": "会社のタスクの一覧を返す。status（todo/doing/done/failed）と role で絞れる。",
        "parameters": {"type": "object", "properties": {
            "status": {"type": "string", "enum": ["todo", "doing", "done", "failed"]},
            "role": {"type": "string"}}},
    },
    {
        "name": "task_add",
        "description": "会社にタスクを積む。勤務中の社員が優先度の順に拾って片付ける。",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "やること"},
            "kind": {"type": "string", "enum": ["開発", "資料", "調査", "トラブル", "その他"],
                     "description": "種類。担当を決めなければ種類から決まる（開発 builder、資料 cmo、調査 cto、トラブル ops）"},
            "night": {"type": "boolean", "description": "夜に回す（夜勤組が日勤の退社後に片付ける）"},
            "role": {"type": "string", "description": "担当の役職"},
            "note": {"type": "string", "description": "補足"},
            "priority": {"type": "integer", "minimum": 1, "maximum": 3, "description": "1 が急ぎ"}},
            "required": ["title"]},
    },
    {
        "name": "task_update",
        "description": "タスクの題・担当・状態・優先度を変える。状態を done にすれば完了。",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string"}, "title": {"type": "string"}, "role": {"type": "string"},
            "note": {"type": "string"}, "priority": {"type": "integer", "minimum": 1, "maximum": 3},
            "status": {"type": "string", "enum": ["todo", "doing", "done", "failed"]}},
            "required": ["id"]},
    },
    {
        "name": "task_sync",
        "description": "つないだ外のタスク管理（Todoist、GitHub Issues）から、開いている仕事を会社のタスクに取り込む。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "task_links",
        "description": "つないだ外のタスク管理の一覧（鍵は伏せる）。MCP を持つサービスの道具は <id>__<道具> の名前で別に並ぶ。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "watch_list",
        "description": "監視している所（URL、つないだツール）と、今の状態の一覧。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "watch_add",
        "description": "監視を足す。URL（https://…）か、つないだツールの id。落ちたらトラブル対応のタスクが急ぎで積まれ、昼も夜も先に拾われる。",
        "parameters": {"type": "object", "properties": {"target": {"type": "string"}, "name": {"type": "string"}},
                       "required": ["target"]},
    },
    {
        "name": "watch_remove",
        "description": "監視を外す。",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
    {
        "name": "janitor_sweep",
        "description": "清掃員を今すぐ動かす。会社の data の中のごみ（古い書きかけ、古い実行の記録、終わって 14 日たったタスク、切れたダウンロードの残り）をごみ箱に移し、片付けた件数を返す。ごみ箱は 7 日で空になる。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "guard_patrol",
        "description": "警備を今すぐ見回らせる。作業場の鍵らしい文字列、git に入った鍵のファイル、暗号なしの送り先、開けたままのスマホの口を見て、見つけた物を返す（直しはしない。鍵そのものは返さない）。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "task_remove",
        "description": "タスクを消す。",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
]

FUNCTIONS: list[dict[str, Any]] = [
    {
        "name": "list_roles",
        "description": "会社の役職と、実行できるサイクルの一覧を返す。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "start_cycle",
        "description": "サイクル（build = 次の一手を決めて実装しコミットする / review = 進捗と数字を確認する）を開始する。run_id を返す。",
        "parameters": {
            "type": "object",
            "properties": {
                "cadence": {"type": "string", "description": "build または review"},
                "instruction": {"type": "string", "description": "オーナーからの指示（任意）"},
            },
            "required": ["cadence"],
        },
    },
    {
        "name": "start_role",
        "description": "役職を1つだけ動かす。run_id を返す。",
        "parameters": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "ceo / builder / cto / cmo / cfo / ops"},
                "instruction": {"type": "string", "description": "その役職への指示（任意）"},
            },
            "required": ["role"],
        },
    },
    {
        "name": "get_run",
        "description": "実行の状態と、これまでの出力（発言・ツール呼び出し）を返す。完了まで繰り返し呼んでよい。",
        "parameters": {"type": "object", "properties": {"run_id": {"type": "string"}}, "required": ["run_id"]},
    },
    {
        "name": "stop_run",
        "description": "実行中のランを止める。",
        "parameters": {"type": "object", "properties": {"run_id": {"type": "string"}}, "required": ["run_id"]},
    },
    {
        "name": "read_file",
        "description": "会社のリポジトリ内のファイルを読む（README.md, company.yaml, product/ 配下など）。",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "リポジトリルートからの相対パス"}},
            "required": ["path"],
        },
    },
]
FUNCTIONS += TASK_FUNCTIONS  # MCP と Gemini の両方から、画面と同じタスクの帳簿を触れるようにする

EVENT_TYPES_FOR_SUMMARY = ("text", "tool_call", "status", "error", "role_start", "role_end")


def read_repo_file(path: str) -> dict[str, Any]:
    if "\0" in path:
        return {"error": "ファイルの名前に使えない文字が入っています"}
    target = (ROOT / path).resolve()
    try:
        target.relative_to(ROOT.resolve())
    except ValueError:
        return {"error": "リポジトリの外です"}
    if not target.is_file():
        return {"error": f"ファイルがありません: {path}"}
    if paths.is_key_file(target):
        return {"error": paths.KEY_FILE_REFUSAL}
    return {"path": path, "content": target.read_text(encoding="utf-8", errors="replace")}


TYPE_TEXT = {"string": "文字", "integer": "整数", "boolean": "true か false"}


def fit_args(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """道具の定義にある型に合わせる。直せる値（数を文字で、文字を数で）は直し、直せない値は ValueError で何が違うかを言う。
    null は省略と同じに扱う。定義に無い引数は、そのまま通す。"""
    known = next((f["parameters"].get("properties", {}) for f in FUNCTIONS if f["name"] == name), {})
    out = {}
    for key, value in args.items():
        if value is None:
            continue
        kind = known.get(key, {}).get("type")
        if kind == "string" and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        elif kind == "integer" and isinstance(value, float) and value.is_integer():
            value = int(value)
        elif kind == "integer" and isinstance(value, str) and re.fullmatch(r"\s*-?\d{1,9}\s*", value):
            value = int(value)
        elif kind == "boolean" and isinstance(value, str) and value.strip().lower() in ("true", "false"):
            value = value.strip().lower() == "true"
        fits = {"string": isinstance(value, str), "integer": isinstance(value, int) and not isinstance(value, bool),
                "boolean": isinstance(value, bool) or value in (0, 1)}
        if kind in fits and not fits[kind]:
            raise ValueError(f"{key} は{TYPE_TEXT[kind]}で渡してください")
        out[key] = value
    return out


def dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """関数名と引数で会社を操作する。失敗は例外ではなく {"error": ...} で返す（外の相手に伝えるため）。"""
    if not isinstance(name, str):
        return {"error": "関数の名前は文字で渡してください"}
    try:
        args = fit_args(name, args)
        if name == "list_roles":
            return {"roles": runner.list_roles(), "cadences": load_config().raw.get("cadence", {})}
        if name == "start_cycle":
            return runner.start_cycle(args["cadence"], args.get("instruction")).summary()
        if name == "start_role":
            return runner.start_role(args["role"], args.get("instruction")).summary()
        if name in ("get_run", "stop_run"):
            run = runner.REGISTRY.get(args["run_id"])
            if run is None:
                past = runner.REGISTRY.load(args["run_id"]) if name == "get_run" else None   # メモリから外れた、終わった実行
                if past is not None:   # 動いている実行と同じ形に絞って返す
                    return {**past, "events": [
                        {k: (v[:600] + "…" if isinstance(v, str) and len(v) > 600 else v) for k, v in e.items()}
                        for e in past.get("events", []) if e.get("type") in EVENT_TYPES_FOR_SUMMARY]}
                return {"error": f"run が見つかりません: {args['run_id']}"}
            if name == "stop_run":
                run.stop.set()
                return run.summary()
            events = [
                {k: (v[:600] + "…" if isinstance(v, str) and len(v) > 600 else v) for k, v in e.items()}
                for e in run.events if e["type"] in EVENT_TYPES_FOR_SUMMARY
            ]
            return {**run.summary(), "events": events}
        if name == "task_list":
            return {"tasks": tasks.listing(args.get("status"), args.get("role"))}
        if name == "task_add":
            if error := tasks.role_error(args.get("role")):
                return {"error": error}
            return tasks.add(args["title"], args.get("role") or "", args.get("note", ""), by="mcp",
                             priority=args.get("priority", 2), kind=args.get("kind") or "その他",
                             night=bool(args.get("night")))
        if name == "task_update":
            fields = {k: args.get(k) for k in ("title", "role", "note", "priority", "status")}
            return tasks.update(args["id"], **fields)
        if name == "task_sync":
            return {"synced": task_links.sync_all()}
        if name == "task_links":
            return {"links": task_links.listing()}
        if name == "watch_list":
            return {"watches": monitor.listing()}
        if name == "watch_add":
            return monitor.add(args["target"], args.get("name", ""))
        if name == "watch_remove":
            return monitor.remove(args["id"])
        if name == "janitor_sweep":
            return janitor.sweep()
        if name == "guard_patrol":
            return guard.patrol()
        if name == "task_remove":
            return tasks.remove(args["id"])
        if name == "read_file":
            return read_repo_file(args["path"])
        return {"error": f"未知の関数です: {name}"}
    except KeyError as exc:
        return {"error": f"引数が足りません: {exc}"}
    except (ValueError, FileNotFoundError) as exc:
        return {"error": str(exc)}
