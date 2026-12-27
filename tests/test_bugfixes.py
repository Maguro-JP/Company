"""バグ捜し（2026-12）で見つけた確実な欠陥の回帰試験。

fastapi が要るモジュール（phone、mcp_http）の分は、それぞれの試験ファイルに置く。
ここは fastapi 無しで import できる物だけを集める。
"""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import controls, tasks  # noqa: E402
from company.config import AGENTS_DIR, load_config  # noqa: E402
from company.loop import run_loop  # noqa: E402
from company.providers import ProviderError, ToolCall, ToolSpec, Turn  # noqa: E402


class PartialTaskUpdateTest(unittest.TestCase):
    """タスクの部分更新（status を含まない更新）が必ずエラーになっていた。

    呼び出し側（controls.dispatch）は未指定のキーを None で渡し、tasks.update は
    None を「未指定」として飛ばすのに、status の検証だけが None の前に走っていた。
    画面は常に status を送るので動いて見えるが、MCP/Gemini 経由では確実に踏む。
    """

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "tasks.json"
        self.patch = mock.patch.object(tasks, "TASKS_PATH", self.path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_update_with_status_none_is_not_an_error(self):
        t = tasks.add("元の題", path=self.path)
        row = tasks.update(t["id"], path=self.path, title="新しい題", status=None)
        self.assertNotIn("error", row)
        self.assertEqual(row["title"], "新しい題")
        self.assertEqual(row["status"], "todo")

    def test_dispatch_partial_update_keeps_status(self):
        t = tasks.add("元の題")
        out = controls.dispatch("task_update", {"id": t["id"], "role": "cfo"})
        self.assertNotIn("error", out)
        self.assertEqual(out["role"], "cfo")
        self.assertEqual(out["status"], "todo")

    def test_bad_status_is_still_an_error(self):
        t = tasks.add("元の題", path=self.path)
        self.assertIn("error", tasks.update(t["id"], path=self.path, status="nope"))


class RecoverOrphansTest(unittest.TestCase):
    """再起動をまたぐと「作業中」のタスクが永久に固まっていた。

    実行の記録（REGISTRY）はメモリ上だけにある。再起動すると空になるのに、
    帳簿には doing と古い run_id が残り、sync は記録に無い run を素通りするので、
    完了にも失敗にも再実行にもならなかった。
    """

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "tasks.json"

    def test_doing_with_a_run_that_no_longer_exists_returns_to_todo(self):
        t = tasks.add("調べる", path=self.path)
        tasks.update(t["id"], path=self.path, status="doing", run_id="gone")
        self.assertEqual(tasks.recover_orphans({}, path=self.path), 1)
        row = tasks.listing(path=self.path)[0]
        self.assertEqual(row["status"], "todo")
        self.assertIsNone(row["run_id"])
        self.assertIn("再起動", row["result"])

    def test_doing_with_a_live_run_is_left_alone(self):
        t = tasks.add("調べる", path=self.path)
        tasks.update(t["id"], path=self.path, status="doing", run_id="r1")
        run = mock.Mock(status="running")
        self.assertEqual(tasks.recover_orphans({"r1": run}, path=self.path), 0)
        self.assertEqual(tasks.listing(path=self.path)[0]["status"], "doing")

    def test_todo_and_done_are_not_touched(self):
        tasks.add("まだ", path=self.path)
        done = tasks.add("済み", path=self.path)
        tasks.update(done["id"], path=self.path, status="done")
        self.assertEqual(tasks.recover_orphans({}, path=self.path), 0)


class RegistryKeepsFewFinishedRunsTest(unittest.TestCase):
    """社員は毎日働き続ける。終わった実行をメモリに残し続けると、出来事ごと溜まっていく。"""

    def test_finished_runs_leave_memory_but_stay_readable(self):
        import tempfile
        from unittest import mock
        from company import controls, runner
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(runner, "RUNS_DIR", Path(tmp)):
            reg = runner.Registry()
            running = reg.create("role", "ceo")
            first = reg.create("role", "cto")
            first.emit({"type": "final", "text": "古い実行の答え"})
            first.finish("done")
            for _ in range(runner.KEEP_FINISHED + 10):
                reg.create("role", "cto").finish("done")
            self.assertLessEqual(len(reg.all()), runner.KEEP_FINISHED + 2)
            self.assertIs(reg.get(running.id), running)          # 動いている実行は外さない
            self.assertIsNone(reg.get(first.id))                 # 古い終わった実行はメモリから外れる
            self.assertIn(first.id, [r["id"] for r in reg.history(limit=1000)])   # 記録からは読める
            with mock.patch.object(runner, "REGISTRY", reg):
                got = controls.dispatch("get_run", {"run_id": first.id})
            self.assertEqual(got.get("status"), "done")


class FunctionSchemaTest(unittest.TestCase):
    """task_add / task_update の道具定義で required が properties の中に入っていた。

    必須指定が効かないうえ、MCP の tools/list で無効な inputSchema を配っていた。
    """

    def test_required_is_not_inside_properties(self):
        for f in controls.FUNCTIONS:
            params = f["parameters"]
            self.assertNotIn("required", params.get("properties", {}), f["name"])
            for name in params.get("required", []):
                self.assertIn(name, params.get("properties", {}), f["name"])

    def test_task_functions_keep_their_requirements(self):
        by_name = {f["name"]: f for f in controls.FUNCTIONS}
        self.assertEqual(by_name["task_add"]["parameters"]["required"], ["title"])
        self.assertEqual(by_name["task_update"]["parameters"]["required"], ["id"])


class AnthropicSettingsTest(unittest.TestCase):
    """Anthropic で、画面の設定（鍵と temperature）がプロバイダに届いていなかった。"""

    def _fake_anthropic(self):
        captured: dict = {}

        class FakeMessages:
            def create(self, **kwargs):
                captured["create"] = kwargs
                block = types.SimpleNamespace(type="text", text="答え")
                usage = types.SimpleNamespace(input_tokens=3, output_tokens=2)
                return types.SimpleNamespace(content=[block], usage=usage)

        class FakeAnthropic:
            def __init__(self, **kwargs):
                captured["client"] = kwargs
                self.messages = FakeMessages()

        module = types.ModuleType("anthropic")
        module.Anthropic = FakeAnthropic  # type: ignore[attr-defined]
        return mock.patch.dict(sys.modules, {"anthropic": module}), captured

    def test_panel_api_key_and_temperature_reach_the_client(self):
        from company.providers import make_provider

        patcher, captured = self._fake_anthropic()
        with patcher:
            provider = make_provider({"provider": "anthropic", "model": "claude-test", "api_key": "sk-panel"})
            turn = provider.complete("sys", [provider.user_message("hi")], [], 0.7)
        self.assertEqual(captured["client"].get("api_key"), "sk-panel")
        self.assertEqual(captured["create"].get("temperature"), 0.7)
        self.assertEqual(turn.text, "答え")


class MalformedConsecutiveTest(unittest.TestCase):
    """道具の形が読めない回数は「2 回続いたら止める」が仕様。

    成功したターンを挟んでも数え直しにならず、実行全体の累積で 2 回目に
    なると止まっていた（malformed が成功ターンでリセットされない）。
    """

    class _P:
        name = "fake"

        def __init__(self, script):
            self.script = list(script)

        def user_message(self, text):
            return {"role": "user", "content": text}

        def tool_results(self, results):
            return [{"role": "user", "content": "結果"}]

        def complete(self, system, history, tools, temperature):
            step = self.script.pop(0)
            if step == "bad":
                text = '<tool_call>{"name": "x"'
                return Turn(text=text, tool_calls=[],
                            assistant_message={"role": "assistant", "content": text}, usage={})
            if step == "tool":
                return Turn(text="", tool_calls=[ToolCall(id="1", name="peek", arguments={})],
                            assistant_message={"role": "assistant", "content": ""}, usage={})
            return Turn(text=step, tool_calls=[],
                        assistant_message={"role": "assistant", "content": step}, usage={})

    def test_a_good_turn_resets_the_count(self):
        tools = {"peek": (ToolSpec(name="peek", description="", parameters={"type": "object", "properties": {}}),
                          lambda a: "ok")}
        r = run_loop(self._P(["bad", "tool", "bad", "答えです"]), "s", "t", tools,
                     lambda e: None, max_turns=6, role="ceo")
        self.assertEqual(r.stopped_reason, "done")
        self.assertEqual(r.final_text, "答えです")

    def test_two_in_a_row_still_stops(self):
        r = run_loop(self._P(["bad", "bad"]), "s", "t", {}, lambda e: None, max_turns=5, role="ceo")
        self.assertEqual(r.stopped_reason, "error")


class GeminiOverflowTest(unittest.TestCase):
    """文脈溢れの復旧で、Gemini では「ここまでに分かったこと」が常に空だった。

    復旧処理は content 文字列を持つ項目だけを拾うが、Gemini の履歴は
    {"role": "user", "parts": [...]} の形で content キーが無いため、
    道具の結果（functionResponse）まで全部捨てられていた。
    """

    def test_notes_include_gemini_tool_results(self):
        class P:
            name = "gemini-fake"
            calls = 0
            final_prompt = ""

            def user_message(self, text):
                return {"role": "user", "parts": [{"text": text}]}

            def tool_results(self, results):
                return [{"role": "user", "parts": [
                    {"functionResponse": {"name": c.name, "response": {"result": out}}}
                    for c, out in results]}]

            def complete(self, system, history, tools, temperature):
                P.calls += 1
                if P.calls == 1:
                    return Turn(text="", tool_calls=[ToolCall(id="1", name="echo", arguments={})],
                                assistant_message={"role": "model", "parts": [{"functionCall": {"name": "echo", "args": {}}}]},
                                usage={})
                if tools:
                    raise ProviderError("コンテキスト長（8192）を超えました。")
                P.final_prompt = history[0]["parts"][0]["text"]
                return Turn(text="まとめました", tool_calls=[],
                            assistant_message={"role": "model", "parts": [{"text": "まとめました"}]}, usage={})

        tools = {"echo": (ToolSpec(name="echo", description="", parameters={"type": "object", "properties": {}}),
                          lambda a: "調べた結果そのもの")}
        r = run_loop(P(), "s", "質問", tools, lambda e: None, max_turns=5)
        self.assertEqual(r.stopped_reason, "done")
        self.assertIn("調べた結果そのもの", P.final_prompt)


class RoleDefinitionTest(unittest.TestCase):
    """役職定義（agents/*.md）と company.yaml の不整合。

    cto.md が参照する autonomy.can_merge_pull_requests が company.yaml に無く、
    常に未定義（= false 扱い）だった。cmo.md の「禁止事項」には否定の無い文が
    入っていて、禁止か義務か逆に読めた。
    """

    def test_autonomy_key_referenced_by_cto_exists(self):
        self.assertIn("can_merge_pull_requests", load_config().autonomy)
        self.assertFalse(load_config().autonomy["can_merge_pull_requests"])

    def test_cmo_file_rule_is_written_as_a_prohibition(self):
        text = (AGENTS_DIR / "cmo.md").read_text(encoding="utf-8")
        section = text.split("## 禁止事項", 1)[1]
        self.assertNotIn("実際にファイルとして残すこと", section)
        self.assertIn("残さず", section)



class ReadRepoFileUnresolvedRootTest(unittest.TestCase):
    """ROOT が resolve されていない（.. を含む）ときも、中のファイルを読める。"""

    def test_reads_file_under_unresolved_root(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a.txt").write_text("x", encoding="utf-8")
            (Path(d) / "sub").mkdir()
            with mock.patch.object(controls, "ROOT", Path(d) / "sub" / ".."):
                self.assertEqual(controls.read_repo_file("a.txt").get("content"), "x")


if __name__ == "__main__":
    unittest.main()
