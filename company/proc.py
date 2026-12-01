"""裏で起こす処理（git、nvidia-smi、相手の MCP、道具のコマンド）に、ウィンドウを出させない。

アプリは pythonw（コンソール無し）で動く。そこからコンソールのプログラムを起こすと、Windows は起こすたびに
黒いウィンドウを新しく開いて閉じる。勤務・監視・相手の道具の一覧が数十秒おきに起こすので、画面がずっと
ちらつく。起こす所は全部 `**hidden()` を付ける（tests/test_proc.py が付け忘れを止める）。
"""
from __future__ import annotations

import subprocess
import sys
from typing import Any


def hidden() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    info = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # type: ignore[attr-defined]
    info.wShowWindow = 0  # SW_HIDE
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": info}  # type: ignore[attr-defined]
