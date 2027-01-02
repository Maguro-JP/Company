"""MCP（Streamable HTTP）の口。AdaptiveAIStudio がここに繋いで、会社を道具として使う。

AdaptiveAIStudio の MCP クライアント（src/mcp/client.ts）が話す形に合わせる:
  - POST に JSON-RPC を1つ。返事は JSON（SSE でなくてよい）
  - 通知（id なし）には 202 を返す
  - 繋ぎの名前は mcp-session-id ヘッダで渡す。DELETE で切る
  - tools/list は cursor で頁送り（こちらは1頁で全部返す）
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Request, Response

from . import controls, partners, paths

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"


def _version() -> str:
    """版は VERSION ファイルが正本（updater.current と同じ読み方）。直書きすると版上げでずれる。"""
    try:
        return (paths.APP_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0"


SERVER_INFO = {"name": "company", "version": _version()}

router = APIRouter()
# 道具はこの中で動かす。イベントループの上で相手の返事を待つと、画面も API も全部止まる。
# 画面の API が使うスレッドと分け、相手待ちが溜まっても画面の分を使い切らない。16 は推測の値
_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="mcp")
MAX_SESSIONS = 256   # 私の推測の値。同時につなぐクライアントは数個なので、十分に余る
SESSION_TTL = 24 * 60 * 60   # 私の推測の値。1 日使われなかった id は忘れる（クライアントは initialize からやり直せる）
_sessions: dict[str, float] = {}   # id → 最後に使った時刻。使った順に並ぶ。DELETE を送らないクライアントの分が溜まり続けないよう、古い物から捨てる


def _forget_stale(now: float) -> None:
    for sid in [s for s, used in _sessions.items() if now - used > SESSION_TTL]:
        _sessions.pop(sid, None)


def _tools() -> list[dict[str, Any]]:
    """会社の道具に、つながっている子会社（相手のツール）の道具を <相手>__<道具> で足す。
    Company を 1 つ繋げば、オーナーの全ツールが MCP で使える、が売り。相手が落ちていればその分は出ない。"""
    own = [
        {"name": f["name"], "description": f["description"], "inputSchema": f["parameters"]}
        for f in controls.FUNCTIONS
    ]
    theirs = [
        {"name": spec.name, "description": spec.description, "inputSchema": spec.parameters}
        for spec, _ in partners.toolset().values()
    ]
    return own + theirs


def _result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    """1つの JSON-RPC メッセージを処理する。通知なら None。"""
    method = message.get("method")
    req_id = message.get("id")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(req_id, -32602, "params はオブジェクトで渡してください")
    if req_id is None:
        return None  # 通知（notifications/initialized など）。返事は無い
    if method == "initialize":
        return _result(req_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": "AIが経営する会社を操作する道具。start_cycle / start_role で動かし、get_run で進捗を見る。",
        })
    if method == "ping":
        return _result(req_id, {})
    if method == "tools/list":
        return _result(req_id, {"tools": _tools()})
    if method == "tools/call":
        name = params.get("name", "")
        if not isinstance(name, str):
            return _error(req_id, -32602, "name は文字で渡してください")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _error(req_id, -32602, "arguments はオブジェクトで渡してください")
        if "__" in name:
            # 子会社の道具。相手の MCP へそのまま渡し、文で返す
            entry = partners.toolset().get(name)
            if entry is None:
                return _result(req_id, {"content": [{"type": "text", "text": f"道具がありません: {name}"}], "isError": True})
            text = entry[1](args)
            failed = text.startswith("（相手が失敗と言っています）") or "が失敗しました:" in text[:80]
            return _result(req_id, {"content": [{"type": "text", "text": text}], "isError": failed})
        out = controls.dispatch(name, args)
        is_error = "error" in out and len(out) == 1
        return _result(req_id, {
            "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1)}],
            "isError": is_error,
        })
    return _error(req_id, -32601, f"未対応のメソッドです: {method}")


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    try:
        payload = json.loads(await request.body() or b"null")
    except ValueError:   # JSON でない、UTF-8 でない
        return Response(json.dumps(_error(None, -32700, "JSON として読めません")), status_code=400, media_type="application/json")

    session = request.headers.get("mcp-session-id") or ""
    _forget_stale(time.time())
    messages = payload if isinstance(payload, list) else [payload]
    if not all(isinstance(m, dict) for m in messages):
        return Response(json.dumps(_error(None, -32600, "JSON-RPC の形ではありません")), status_code=400, media_type="application/json")

    headers: dict[str, str] = {}
    if any(m.get("method") == "initialize" for m in messages):
        session = uuid.uuid4().hex
        _sessions[session] = time.time()
        while len(_sessions) > MAX_SESSIONS:
            _sessions.pop(next(iter(_sessions)))
    elif session and session not in _sessions:
        # 発行した id は検証する。DELETE で閉じたあとや、発行されていない id は通さない
        # （id を出さない＝セッションを使わない繋ぎ方は従来どおり受ける）
        return Response(json.dumps(_error(None, -32001, "セッションがありません。initialize からやり直してください")), status_code=404, media_type="application/json")
    if session:
        if session in _sessions:
            _sessions.pop(session)
            _sessions[session] = time.time()   # 使っている物を新しい側に回し、捨てられないようにする
        headers["mcp-session-id"] = session

    def answer(message: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return handle(message)
        except Exception as exc:  # noqa: BLE001  1 つの道具の失敗を、相手に読める返事にする（理由の無い 500 にしない）
            log.exception("MCP の %s の途中で落ちました", message.get("method"))
            return _error(message.get("id"), -32603, f"会社の中で失敗しました: {type(exc).__name__}: {exc}")

    def work() -> list[dict[str, Any]]:
        return [r for r in (answer(m) for m in messages) if r is not None]

    replies = await asyncio.get_running_loop().run_in_executor(_pool, work)
    if not replies:
        return Response(status_code=202, headers=headers)
    body = replies[0] if not isinstance(payload, list) else replies
    return Response(json.dumps(body, ensure_ascii=False), media_type="application/json", headers=headers)


@router.get("/mcp")
async def mcp_get() -> Response:
    # 相手発の流れ（サーバーからの通知）は使わない。開かせない
    return Response(status_code=405)


@router.delete("/mcp")
async def mcp_delete(request: Request) -> Response:
    _sessions.pop(request.headers.get("mcp-session-id") or "", None)
    return Response(status_code=204)
