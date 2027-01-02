"""「止める」が、答えの生成中と道具の実行中にも効くこと。時間切れと「止める」で、コマンドの子の処理を残さないこと。"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import partners  # noqa: E402
from company import tools as toolkit  # noqa: E402
from company.loop import run_loop  # noqa: E402
from company.providers import ToolCall, ToolSpec, Turn  # noqa: E402

PY = f'"{sys.executable}"'

# 子の処理を起こして待つ。子は、生きている間だけ beat を書き足す（OS に依らずに、生き残りが分かる）。40 秒で自分から終わる
CHILD = """import pathlib, time
for _ in range(400):
    with pathlib.Path("beat").open("a") as fh:
        fh.write("x")
    time.sleep(0.1)
"""
PARENT = "import subprocess, sys\nsubprocess.run([sys.executable, 'child.py'])\n"


class StopCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        (self.tmp / "child.py").write_text(CHILD, encoding="utf-8")
        (self.tmp / "parent.py").write_text(PARENT, encoding="utf-8")
        patcher = mock.patch.object(toolkit, "ROOT", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stop = threading.Event()
        self.events = []

    def _beats(self) -> int:
        beat = self.tmp / "beat"
        return beat.stat().st_size if beat.exists() else 0

    def _stop_when_child_runs(self) -> None:
        def watch():
            until = time.monotonic() + 20
            while not self._beats() and time.monotonic() < until:
                time.sleep(0.05)
            self.stop.set()
        threading.Thread(target=watch, daemon=True).start()

    def _assert_child_gone(self) -> None:
        self.assertGreater(self._beats(), 0, "子の処理が動き始めていない（準備の失敗）")
        before = self._beats()
        time.sleep(1)
        self.assertEqual(self._beats(), before, "子の処理が残っている")

    def _loop(self, provider, tools):
        started = time.monotonic()
        result = run_loop(provider, "s", "t", tools, self.events.append, stop=self.stop, role="builder")
        return result, time.monotonic() - started


class _Provider:
    def user_message(self, text):
        return {"role": "user", "content": text}

    def tool_results(self, results):
        return [{"role": "user", "content": out} for _c, out in results]


class _Calls(_Provider):
    """最初の返事で道具を呼ぶ。"""

    def __init__(self, *calls):
        self.calls = [ToolCall(id=str(i), name=n, arguments=a) for i, (n, a) in enumerate(calls)]

    def complete(self, system, history, tools, temperature):
        calls, self.calls = self.calls, []
        return Turn(text="" if calls else "答え", tool_calls=calls, assistant_message={"role": "assistant", "content": ""})


class GenerationTest(StopCase):
    def test_stop_while_waiting_for_a_silent_reply(self):
        """まとめて返す相手（クラウド、Ollama）の返事を待つ間でも、返事を待たずに止まる。"""
        release = threading.Event()
        self.addCleanup(release.set)

        class P(_Provider):
            def complete(self, system, history, tools, temperature):
                release.wait(10)
                return Turn(text="答え", assistant_message={"role": "assistant", "content": "答え"})

        threading.Timer(0.2, self.stop.set).start()
        result, took = self._loop(P(), {})
        self.assertEqual((result.stopped_reason, result.final_text), ("stopped", ""))
        self.assertLess(took, 5)

    def test_stop_ends_the_streaming_generation(self):
        """流す相手（内蔵エンジン）は、次の文字で生成そのものをやめる。やめないと、エンジンを握ったまま次の実行を待たせる。"""
        ended, written = threading.Event(), []

        class P(_Provider):
            def complete(self, system, history, tools, temperature):
                try:
                    for _ in range(100):
                        self.on_delta("あ")
                        written.append(1)
                        time.sleep(0.05)
                finally:
                    ended.set()
                return Turn(text="答え", assistant_message={"role": "assistant", "content": "答え"})

        threading.Timer(0.3, self.stop.set).start()
        result, _took = self._loop(P(), {})
        self.assertEqual(result.stopped_reason, "stopped")
        self.assertTrue(ended.wait(2), "生成が続いている")
        self.assertLess(len(written), 100)
        self.assertEqual(self.events[-1]["text"], "停止しました")  # 止めたあとに、生成中の文字を画面に足さない


class ToolTest(StopCase):
    def test_stop_kills_the_command_and_its_children(self):
        self._stop_when_child_runs()
        result, took = self._loop(_Calls(("run_command", {"command": f"{PY} parent.py"})), toolkit.toolset(True))
        self.assertEqual(result.stopped_reason, "stopped")
        self.assertLess(took, 25)
        self._assert_child_gone()

    def test_stop_skips_the_remaining_tools_of_the_turn(self):
        def press(_args):
            self.stop.set()
            return "ok"

        tools = {**toolkit.toolset(True), "press": (ToolSpec(name="press", description="", parameters={}), press)}
        result, _took = self._loop(_Calls(("press", {}), ("write_file", {"path": "after.txt", "content": "x"})), tools)
        self.assertEqual(result.stopped_reason, "stopped")
        self.assertFalse((self.tmp / "after.txt").exists())

    def test_stop_during_the_tests_before_a_commit_does_not_commit(self):
        """コミットの前のテストの間に止めたら、テストの処理も残さず、コミットもしない。"""
        git = "git -c user.email=t@example.com -c user.name=t"
        subprocess.run(["git", "init", "-q"], cwd=self.tmp, check=True)
        self._stop_when_child_runs()
        with mock.patch.object(toolkit, "TEST_COMMAND", f"{PY} parent.py"):
            result, _took = self._loop(
                _Calls(("run_command", {"command": f"{git} commit -q --allow-empty -m x"})), toolkit.toolset(True))
        self.assertEqual(result.stopped_reason, "stopped")
        self._assert_child_gone()
        log = subprocess.run(["git", "rev-list", "--all", "--count"], cwd=self.tmp, capture_output=True, text=True, check=True)
        self.assertEqual(log.stdout.strip(), "0")

    def test_stop_kills_a_silent_partner(self):
        """つないだツールの MCP が答えないときも、120 秒を待たずに止まり、起こした処理を残さない。"""
        server = ("import json, subprocess, sys\n"
                  "for line in sys.stdin:\n"
                  "    m = json.loads(line)\n"
                  "    if m['method'] == 'initialize':\n"
                  "        print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': {}}), flush=True)\n"
                  "    elif m['method'] == 'tools/call':\n"
                  "        subprocess.run([sys.executable, 'child.py'])\n")
        (self.tmp / "server.py").write_text(server, encoding="utf-8")
        partner = {"id": "x", "mcp": {"command": [sys.executable, "server.py"], "cwd": str(self.tmp)}}
        tools = {"x__t": (ToolSpec(name="x__t", description="", parameters={}),
                          lambda args: str(partners.call_tool(partner, "t", args)))}
        self._stop_when_child_runs()
        result, took = self._loop(_Calls(("x__t", {})), tools)
        self.assertEqual(result.stopped_reason, "stopped")
        self.assertLess(took, 25)
        self._assert_child_gone()


class TimeoutTest(StopCase):
    def test_timeout_kills_the_children_too(self):
        with mock.patch.object(toolkit, "COMMAND_TIMEOUT_SEC", 3):
            out = toolkit.run_command({"command": f"{PY} parent.py"})
        self.assertIn("タイムアウト（3秒）", out)
        self._assert_child_gone()


if __name__ == "__main__":
    unittest.main()
