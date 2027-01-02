"""裏で起こす処理（git、nvidia-smi、相手の MCP、道具のコマンド）に、ウィンドウを出させない。

アプリは pythonw（コンソール無し）で動く。そこからコンソールのプログラムを起こすと、Windows は起こすたびに
黒いウィンドウを新しく開いて閉じる。勤務・監視・相手の道具の一覧が数十秒おきに起こすので、画面がずっと
ちらつく。起こす所は全部 `**hidden()` を付ける（tests/test_proc.py が付け忘れを止める）。

起こした処理を子ごと止める `kill_tree` と、待つ側が「止める」を見るための `stop_requested` もここに置く。
"""
from __future__ import annotations

import contextvars
import os
import signal
import subprocess
import sys
import threading
from typing import Any

POLL_SEC = 0.2   # 待つ間に「止める」を見る間隔。推測の値

# いまの実行の「止める」の合図。道具の引数はモデルが書く物なので、合図は引数に混ぜずに、実行するスレッドに持たせる（loop.py が入れる）
current_stop: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar("current_stop", default=None)
# 道具の結果 1 つを模型に返す上限の文字数。0 なら上限なし。read_file が、続きの行の番号を見せた分に合わせるために見る
result_limit: contextvars.ContextVar[int] = contextvars.ContextVar("result_limit", default=0)


def stop_requested() -> bool:
    stop = current_stop.get()
    return stop is not None and stop.is_set()


def hidden() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    info = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # type: ignore[attr-defined]
    info.wShowWindow = 0  # SW_HIDE
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": info}  # type: ignore[attr-defined]


def kill_tree(proc: subprocess.Popen) -> None:
    """起こした処理を、その子ごと止める。.bat やシェルで包んだ相手は、包みだけ止めても中身が
    パイプを握ったまま残り、読み取りが終わらない。"""
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10, **hidden())
        except (OSError, subprocess.TimeoutExpired):
            pass  # 下の kill で、少なくとも起こした処理は止める
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # start_new_session で起こしているので、組の番号は pid と同じ
        except OSError:
            pass  # もう終わっている
    proc.kill()
