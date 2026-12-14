"""この PC の中からの呼び出しだけを受ける。

サーバーは 127.0.0.1 にしか開かないが、それだけでは、オーナーがブラウザで開いた別のサイトの
スクリプトが http://127.0.0.1:<port>/mcp に POST するのを止められない（会社を動かす口まで届く）。
名前を自分の番地に向け直す手口（DNS rebinding）なら、返事も読める（保存した鍵まで届く）。
そこで、Host がこの PC の名前でない要求と、別のサイトから来たと分かる要求（Origin、Sec-Fetch-Site）を断る。
AI のクライアントや自社のツールは Origin を付けずに 127.0.0.1 へ来るので、設定なしでそのまま通る。
同じ PC の中の別のプログラムは止めない（同じユーザーの持ち物で、ここで守る境界の外）。
"""

from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

LOCAL = {"127.0.0.1", "localhost", "::1"}
GUARDED = ("/api", "/mcp")   # 画面の HTML と絵は、読まれても困らないので見ない


def _name(host: str) -> str:
    """Host や Origin の「名前:ポート」から名前だけを取る（[::1]:8000 の形も）。"""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if ":" in host else host


def allowed_hosts() -> set[str]:
    extra = {h.strip().lower() for h in os.environ.get("COMPANY_EXTRA_HOSTS", "").split(",") if h.strip()}
    return LOCAL | extra


def refusal(path: str, headers: dict[str, str]) -> str:
    """断る理由を返す。通すなら空。headers のキーは小文字。"""
    if not path.startswith(GUARDED):
        return ""
    hosts = allowed_hosts()
    if _name(headers.get("host", "")) not in hosts:
        return "この PC の外の名前で呼ばれました"
    origin = headers.get("origin")
    if origin is not None:
        if _name(urlsplit(origin).netloc) not in hosts:   # "null"（file や sandbox の枠）もここで断る
            return "別のサイトからの呼び出しです"
    elif headers.get("sec-fetch-site", "").lower() == "cross-site":
        return "別のサイトからの呼び出しです"
    return ""


class LocalOnly:
    """ASGI のミドルウェア。SSE の流れを途中で溜めないよう、BaseHTTPMiddleware を使わない。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            why = refusal(scope.get("path", ""), headers)
            if why:
                body = json.dumps({"detail": why}, ensure_ascii=False).encode("utf-8")
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
