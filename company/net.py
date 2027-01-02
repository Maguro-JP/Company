"""外へつなぐ所の入口。http と https のほかの形（file: など）の URL を開かない。

urllib.request.urlopen は file: や ftp: も開く。設定、登録簿、相手の返事から来た URL をそのまま渡すと、
手元のファイルを読む口になる。開く前にここで形を確かめる。
断るときは URLError にする。呼ぶ側は「つながらない」として既に受けているので、新しい例外で実行を落とさない。
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ALLOWED_SCHEMES = ("http", "https")
LOOPBACK = ("127.0.0.1", "localhost", "::1")
# この PC の中の口（自分のサーバー、自社のツール）へは、PC のプロキシの設定を通さない。
# 通すと、127.0.0.1 あての要求がプロキシへ出て返らず、自分のサーバーの応答を待ったままウィンドウが開かない
_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def check_url(url: str) -> str:
    """http か https の URL なら、そのまま返す。ほかの形と、形の読めない物は URLError。"""
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
    except ValueError as exc:
        raise urllib.error.URLError(f"URL の形が読めません: {exc}") from exc
    if scheme not in ALLOWED_SCHEMES:
        raise urllib.error.URLError(f"開けるのは http:// か https:// の URL だけです: {str(url)[:80]}")
    return url


def urlopen(target: str | urllib.request.Request, timeout: float | None = None, **kw: Any) -> Any:
    """形を確かめてから開く urllib.request.urlopen。"""
    url = check_url(target.full_url if isinstance(target, urllib.request.Request) else target)
    if not kw and urllib.parse.urlsplit(url).hostname in LOOPBACK:
        return _direct.open(target) if timeout is None else _direct.open(target, timeout=timeout)
    if timeout is None:
        return urllib.request.urlopen(target, **kw)  # noqa: S310  # nosec B310  上で http と https だけに絞っている
    return urllib.request.urlopen(target, timeout=timeout, **kw)  # noqa: S310  # nosec B310  上で http と https だけに絞っている
