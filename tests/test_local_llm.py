"""内蔵エンジンの検証。

解釈ロジックは常に走る。実推論は data/models に動作確認用モデルがあるときだけ走る
（無ければ skip。CI や初回クローンで落ちないように）。
"""

from __future__ import annotations

import contextlib
import sys
import tempfile
import io
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import local_llm, tools as toolkit  # noqa: E402
from company.loop import run_loop  # noqa: E402
from company.providers import ToolCall, ToolSpec  # noqa: E402
from tests.test_context_room import EngineCase  # noqa: E402

TINY = local_llm.MODELS_DIR / "qwen2.5-0.5b-instruct-q4_k_m.gguf"


class ParseTest(unittest.TestCase):
    def test_tagged_call(self):
        text, call = local_llm.parse_tool_call('<tool_call>{"name": "read_file", "arguments": {"path": "a.py"}}</tool_call>')
        self.assertEqual(text, "")
        self.assertEqual(call.name, "read_file")
        self.assertEqual(call.arguments, {"path": "a.py"})

    def test_missing_close_tag_is_tolerated(self):
        """stop トークンで切ると閉じタグが無い。それでも解釈できること。"""
        _, call = local_llm.parse_tool_call('<tool_call>{"name": "list_files", "arguments": {}}')
        self.assertEqual(call.name, "list_files")

    def test_text_before_call_is_kept(self):
        text, call = local_llm.parse_tool_call('まず一覧を見ます。\n<tool_call>{"name": "list_files", "arguments": {}}</tool_call>')
        self.assertEqual(text, "まず一覧を見ます。")
        self.assertIsNotNone(call)

    def test_json_fence_fallback(self):
        _, call = local_llm.parse_tool_call('```json\n{"name": "read_file", "arguments": {"path": "x"}}\n```')
        self.assertEqual(call.name, "read_file")

    def test_plain_text_has_no_call(self):
        text, call = local_llm.parse_tool_call("完了しました。")
        self.assertEqual(text, "完了しました。")
        self.assertIsNone(call)

    def test_broken_json_is_text(self):
        text, call = local_llm.parse_tool_call('<tool_call>{"name": "x", </tool_call>')
        self.assertIsNone(call)

    def test_string_arguments_are_decoded(self):
        _, call = local_llm.parse_tool_call('<tool_call>{"name": "f", "arguments": "{\\"a\\": 1}"}</tool_call>')
        self.assertEqual(call.arguments, {"a": 1})


class InstructionsTest(unittest.TestCase):
    def test_lists_tools_with_required_marking(self):
        spec = ToolSpec("read_file", "読む", {"type": "object", "properties": {"path": {"description": "パス"}, "n": {"type": "integer"}}, "required": ["path"]})
        text = local_llm.tool_instructions([spec])
        self.assertIn("read_file(path: パス, n?: integer)", text)
        self.assertIn("<tool_call>", text)

    def test_empty_when_no_tools(self):
        self.assertEqual(local_llm.tool_instructions([]), "")


class FakeEngine:
    """llama.cpp の create_chat_completion を模す。stream=True では塊を順に返す。"""

    def __init__(self, text: str):
        self.text = text
        self.calls: list[dict] = []

    def create_chat_completion(self, **kw):
        self.calls.append(kw)
        if kw.get("stream"):
            def gen():
                for i in range(0, len(self.text), 3):
                    yield {"choices": [{"delta": {"content": self.text[i:i + 3]}}]}
                yield {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 9, "completion_tokens": 4}}
            return gen()
        return {"choices": [{"message": {"content": self.text}}], "usage": {"prompt_tokens": 9, "completion_tokens": 4}}


class StreamingTest(unittest.TestCase):
    def setUp(self):
        self._engine = local_llm._engine
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "m.gguf").write_bytes(b"GGUF")
        self._root = toolkit.ROOT
        toolkit.ROOT = self.tmp

    def tearDown(self):
        local_llm._engine = self._engine
        toolkit.ROOT = self._root

    def _provider(self, text):
        engine = FakeEngine(text)
        local_llm._engine = lambda *a, **k: engine
        p = local_llm.BuiltinProvider("m.gguf")
        p.path = self.tmp / "m.gguf"
        return p, engine

    def test_deltas_are_streamed_when_a_listener_is_set(self):
        p, engine = self._provider("こんにちは、世界")
        got = []
        p.on_delta = got.append
        turn = p.complete("s", [p.user_message("hi")], [], 0.2)
        self.assertTrue(engine.calls[0]["stream"])
        self.assertEqual("".join(got), "こんにちは、世界")
        self.assertEqual(turn.text, "こんにちは、世界")
        self.assertEqual(turn.usage, {"input": 9, "output": 4})

    def test_usage_is_estimated_when_the_stream_has_none(self):
        p, engine = self._provider("abcdefgh")
        engine.create_chat_completion = lambda **kw: iter([{"choices": [{"delta": {"content": "abcdefgh"}}]}])
        p.on_delta = lambda d: None
        turn = p.complete("s", [p.user_message("hi")], [], 0.2)
        self.assertEqual(turn.usage["output"], 2)
        self.assertGreater(turn.usage["input"], 0)

    def test_without_listener_it_does_not_stream(self):
        p, engine = self._provider("x")
        p.complete("s", [p.user_message("hi")], [], 0.2)
        self.assertNotIn("stream", engine.calls[0])

    def test_tool_call_still_parsed_from_streamed_text(self):
        p, _ = self._provider('<tool_call>{"name": "list_files", "arguments": {}}')
        p.on_delta = lambda d: None
        from company.providers import ToolSpec
        spec = ToolSpec(name="list_files", description="", parameters={"type": "object", "properties": {}})
        turn = p.complete("s", [p.user_message("hi")], [spec], 0.2)  # 道具を渡した回だけ道具の形を読む
        self.assertEqual(turn.tool_calls[0].name, "list_files")

    def test_generation_stops_once_the_calls_to_run_are_there(self):
        """同じ囲みを書き続ける返事は、止めないと出力の上限まで続く（3B の実走で、1 回の返事に 8 分）。"""
        block = '```json\n{"name": "list_files", "arguments": {}}\n```\n\n'
        p, _ = self._provider(block * 50)
        got = []
        p.on_delta = got.append
        spec = ToolSpec(name="list_files", description="", parameters={"type": "object", "properties": {}})
        turn = p.complete("s", [p.user_message("hi")], [spec], 0.2)
        self.assertEqual([c.name for c in turn.tool_calls], ["list_files"])
        self.assertLess(len("".join(got)), len(block) * 3)

    def test_loop_emits_delta_events_before_the_final_text(self):
        p, _ = self._provider("終わりました")
        events = []
        run_loop(p, "s", "t", toolkit.toolset(False), events.append, max_turns=2, role="ops")
        kinds = [e["type"] for e in events]
        self.assertIn("delta", kinds)
        self.assertLess(kinds.index("delta"), kinds.index("text"))
        self.assertEqual("".join(e["text"] for e in events if e["type"] == "delta"), "終わりました")


class FirstCallNoteTest(unittest.TestCase):
    """道具を渡す回は、仕事の文の最後に「まず道具を 1 つ呼ぶ」の一言を足して、エンジンに渡す。
    3B は、道具の使い方を system に書いただけでは、計画や手順の文を答えにして、道具を 1 回も呼ばなかった（本物のモデルの実走）。"""

    setUp, tearDown, _provider = StreamingTest.setUp, StreamingTest.tearDown, StreamingTest._provider
    SPEC = ToolSpec("read_file", "ファイルを読む", {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]})

    def _sent(self, history, tools):
        p, engine = self._provider("はい")
        before = [dict(m) for m in history]
        p.complete("system", history, tools, 0.2)
        self.assertEqual(history, before, "渡した履歴は書き換えない（画面と記録には、足した一言を出さない）")
        return p, engine.calls[0]["messages"]

    def test_note_is_added_to_the_end_of_the_task_when_tools_are_given(self):
        _, sent = self._sent([{"role": "user", "content": "README を読んで 2 行で答えて"}], [self.SPEC])
        self.assertEqual([m["role"] for m in sent], ["system", "user"])
        self.assertEqual(sent[1]["content"], "README を読んで 2 行で答えて" + local_llm.FIRST_CALL_NOTE)
        self.assertIn("<tool_call>", local_llm.FIRST_CALL_NOTE)
        self.assertNotIn(local_llm.FIRST_CALL_NOTE.strip(), sent[0]["content"])

    def test_after_a_result_the_note_asks_for_the_answer_instead(self):
        """道具の結果が載ったら「まず道具を」を外し、いちばん新しい結果の後ろで、答えられるなら答えるように言う。
        外さないと、3B は上限まで道具を呼び続けて、答えを書かなかった（本物のモデルの実走）。やり直しの一言には足さない。"""
        p = local_llm.BuiltinProvider.__new__(local_llm.BuiltinProvider)
        call = ToolCall(id="c1", name="read_file", arguments={"path": "README.md"})
        history = [
            {"role": "user", "content": "仕事の文"},
            {"role": "assistant", "content": '<tool_call>{"name": "read_file", "arguments": {"path": "README.md"}}</tool_call>'},
            *p.tool_results([(call, "中身")]),
        ]
        _, sent = self._sent(history, [self.SPEC])
        said = [m["content"] for m in history]
        self.assertEqual([m["content"] for m in sent[1:]], [*said[:-1], said[-1] + local_llm.AFTER_RESULT_NOTE])
        retry = [*history, {"role": "assistant", "content": "長い文"}, {"role": "user", "content": "短く書き直してください"}]
        _, sent = self._sent(retry, [self.SPEC])
        self.assertEqual([m["content"] for m in sent[1:]], [m["content"] for m in retry])

    def test_no_note_without_tools(self):
        """道具を渡さない回（上限で答えを書かせる 1 回）には足さない。"""
        _, sent = self._sent([{"role": "user", "content": "仕事の文"}], [])
        self.assertEqual(sent[1]["content"], "仕事の文")


class LeftoverPartTest(unittest.TestCase):
    """前に残った .part から、モデルの取得を続ける（B-046。全部そろった .part に続きを頼むと、416 で、何度押しても取れなかった）。"""

    BODY = b"0123456789" * 100

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patch = mock.patch.object(local_llm, "MODELS_DIR", self.dir)
        patch.start()
        self.addCleanup(patch.stop)
        self.asked = []

    def fetch(self, left: bytes) -> local_llm.Download:
        (self.dir / "a.part").write_bytes(left)

        def urlopen(req, timeout=0):
            span = req.get_header("Range") or ""
            self.asked.append(span)
            start = int(span[6:-1]) if span else 0
            if start >= len(self.BODY):
                raise OSError("HTTP Error 416: Range Not Satisfiable")
            resp = io.BytesIO(self.BODY[start:])
            resp.status = 206 if span else 200
            return resp

        d = local_llm.Download(model_id="a", total=len(self.BODY))
        with mock.patch.object(local_llm.urllib.request, "urlopen", urlopen):
            local_llm.DownloadManager()._fetch(d, {"file": "a.gguf", "url": "https://example.invalid/a"})
        return d

    def check(self, left: bytes, asked: list):
        d = self.fetch(left)
        self.assertEqual((d.error, d.done, self.asked), (None, len(self.BODY), asked))
        self.assertEqual((self.dir / "a.gguf").read_bytes(), self.BODY)
        self.assertFalse((self.dir / "a.part").exists())

    def test_a_complete_part_only_needs_its_name(self):
        self.check(self.BODY, [])

    def test_half_goes_on(self):
        self.check(self.BODY[:400], ["bytes=400-"])

    def test_too_long_starts_over(self):
        self.check(self.BODY + b"x", [""])

    def test_a_file_held_by_another_program_is_tried_again(self):
        real, calls = Path.replace, []

        def replace(path, target):
            calls.append(path)
            if len(calls) < 3:
                raise PermissionError("使用中")
            return real(path, target)

        with mock.patch.object(Path, "replace", replace), mock.patch.object(local_llm.time, "sleep"):
            self.check(self.BODY, [])


class CatalogTest(unittest.TestCase):
    def test_catalog_entries_resolve_to_model_dir(self):
        for entry in local_llm.CATALOG:
            self.assertEqual(local_llm.model_path(entry["id"]), local_llm.MODELS_DIR / entry["file"])

    def test_unknown_gguf_name_is_allowed(self):
        self.assertEqual(local_llm.model_path("custom.gguf"), local_llm.MODELS_DIR / "custom.gguf")

    def test_list_models_marks_download_state(self):
        ids = {m["id"]: m for m in local_llm.list_models()}
        self.assertIn("qwen2.5-coder-7b", ids)
        self.assertIn("downloaded", ids["qwen2.5-coder-7b"])

    def test_missing_model_gives_actionable_error(self):
        from company.providers import ProviderError
        p = local_llm.BuiltinProvider("qwen2.5-coder-7b")
        if p.path.exists():
            self.skipTest("モデルが実在する")
        with self.assertRaises(ProviderError) as ctx:
            p.complete("s", [p.user_message("hi")], [], 0.2)
        self.assertIn("ダウンロード", str(ctx.exception))


@unittest.skipUnless(TINY.exists(), "動作確認用モデルが data/models にない")
class RealInferenceTest(unittest.TestCase):
    """本物の llama.cpp で、本物のツールを、0.5B モデルに呼ばせる。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "product").mkdir()
        (self.tmp / "product" / "detect.py").write_text("print('hello')\n")
        self._root = toolkit.ROOT
        toolkit.ROOT = self.tmp
        self.events = []

    def tearDown(self):
        toolkit.ROOT = self._root

    def test_model_calls_a_tool_through_the_loop(self):
        provider = local_llm.BuiltinProvider("qwen2.5-0.5b", n_ctx=4096, n_gpu_layers=0)
        result = run_loop(
            provider, "あなたは開発者です。", "product/ 配下のファイルを list_files で列挙し、終わったら一言で報告してください。",
            toolkit.toolset(can_write=False), self.events.append, max_turns=4, temperature=0.0, role="t",
        )
        names = [e["name"] for e in self.events if e["type"] == "tool_call"]
        self.assertIn("list_files", names, msg=f"events={self.events}")
        self.assertIn(result.stopped_reason, ("done", "max_turns"))
        self.assertGreater(result.usage["output"], 0)


class SeveralCallsTest(unittest.TestCase):
    """B-057: 1 回の返事に囲みで並べた呼び出しのうち、2 つ目から後ろ（書き込み）が、黙って捨てられていた。"""

    TOOLS = [ToolSpec(n, n, {}) for n in ("read_file", "write_file", "list_files")]

    def names(self, *calls):
        raw = "\n\n".join(f'```json\n{{"name": "{n}", "arguments": {{"path": "{p}"}}}}\n```' for n, p in calls)
        turn = local_llm.BuiltinProvider.__new__(local_llm.BuiltinProvider)._turn_from(raw, {}, self.TOOLS)
        return [(c.name, c.arguments["path"]) for c in turn.tool_calls]

    def test_distinct_calls_all_run_in_order(self):
        calls = [("read_file", "README.md"), ("write_file", "app.py")]
        self.assertEqual(self.names(*calls), calls)

    def test_repeats_unknown_tools_and_blind_overwrites_do_not_run(self):
        read = ("read_file", "a.md")
        self.assertEqual(self.names(read, read, read), [read])
        self.assertEqual(self.names(read, ("delete_all", "x"), ("write_file", "b.md")), [read])
        self.assertEqual(self.names(read, ("write_file", "a.md")), [read])
        self.assertEqual(len(self.names(*[("read_file", f"{i}.md") for i in range(9)])), local_llm.MAX_CALLS)


class CountTokensTest(unittest.TestCase):
    def test_engine_failure_falls_back_without_writing_the_text(self):
        """数えられなくても実行を続け、社員に渡した本文を記録に残さない。"""
        class Engine:
            def tokenize(self, data, add_bos=False):
                raise RuntimeError(f"Failed to tokenize: text={data!r}")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(local_llm._count_tokens(Engine(), "ひみつの本文です"), 2)
        self.assertIn("見積もります", err.getvalue())
        self.assertNotIn("ひみつ", err.getvalue())
        self.assertNotIn("\\xe3", err.getvalue())


if __name__ == "__main__":
    unittest.main()


class ToolCallParseTest(unittest.TestCase):
    def test_unclosed_repeated_tool_calls_take_only_the_first(self):
        from company.local_llm import parse_tool_call
        garbage = ('<tool_call>{"name": "read_file", "arguments": {"path": "README.md"}}\n'
                   '<tool_call>{"name": "run_tests", "arguments": {"code": "True"}}\n' * 50)
        before, call = parse_tool_call(garbage)
        self.assertIsNotNone(call)
        self.assertEqual(call.name, "read_file")
        self.assertEqual(call.arguments, {"path": "README.md"})
        self.assertEqual(before, "")

    def test_bare_json_tool_call_without_tag_is_accepted(self):
        from company.local_llm import parse_tool_call
        before, call = parse_tool_call('{"name": "read_file", "arguments": {"path": "company.yaml"}}')
        self.assertEqual(before, "")
        self.assertEqual(call.name, "read_file")
        self.assertEqual(call.arguments, {"path": "company.yaml"})

    def test_prose_mentioning_name_is_not_a_tool_call(self):
        from company.local_llm import parse_tool_call
        before, call = parse_tool_call('会社の状態は良好です。{"name": "x"} という形は使いません。')
        self.assertIsNone(call)
        self.assertTrue(before.startswith("会社の状態"))

    def test_no_tools_means_tool_shaped_text_is_just_text(self):
        from company.local_llm import BuiltinProvider
        p = BuiltinProvider.__new__(BuiltinProvider)
        raw = '<tool_call>{"name": "read_file", "arguments": {"path": "a"}}</tool_call>'
        # 道具なしの回に道具の形だけを書いたら、答えは空（道具の JSON を答えとして残さない。空なら作業は失敗と理由になる）
        t = p._turn_from(raw, {}, [])
        self.assertEqual((t.text, t.tool_calls), ("", []))
        self.assertEqual(p._turn_from(raw, {}, [object()]).tool_calls[0].name, "read_file")

    def test_braces_inside_strings_do_not_break_parsing(self):
        from company.local_llm import parse_tool_call
        text = '考えます。<tool_call>{"name": "write_file", "arguments": {"path": "a.py", "content": "d = {\\"x\\": 1}"}}</tool_call>'
        before, call = parse_tool_call(text)
        self.assertEqual(before, "考えます。")
        self.assertEqual(call.name, "write_file")
        self.assertIn("x", call.arguments["content"])


class CallShapesTest(unittest.TestCase):
    """小さいモデルが書く、崩れた形の道具の呼び出しと、道具の呼び出しに見える答えを読み分ける。"""

    KNOWN = {"read_file", "list_files", "write_file"}

    def test_raw_newlines_inside_a_string_are_read(self):
        """content の中に改行をそのまま書いた呼び出し（JSON としては不正）。書き込む中身を落とさずに読む。"""
        text = '<tool_call>{"name": "write_file", "arguments": {"path": "a.py", "content": "def f():\n    return 1\n"}}</tool_call>'
        _, call = local_llm.parse_tool_call(text, self.KNOWN)
        self.assertIsNotNone(call)
        self.assertEqual(call.arguments["content"], "def f():\n    return 1\n")

    def test_arguments_of_the_wrong_type_do_not_raise(self):
        """arguments が配列や数字。dict にできずに ValueError・TypeError が漏れて、実行ごと落ちていた。"""
        for bad in ('["product"]', "3"):
            with self.subTest(arguments=bad):
                _, call = local_llm.parse_tool_call(f'<tool_call>{{"name": "list_files", "arguments": {bad}}}</tool_call>', self.KNOWN)
                self.assertEqual(call.name, "list_files")
                self.assertIn("_raw", call.arguments)

    def test_json_in_an_answer_is_not_a_call(self):
        """答えに載せた package.json の塊（name はあるが、arguments が無く、渡した道具の名前でもない）。"""
        answer = 'package.json はこうです。\n```json\n{"name": "app", "version": "1.0.0", "scripts": {"test": "node test.js"}}\n```\n以上です。'
        text, call = local_llm.parse_tool_call(answer, self.KNOWN)
        self.assertIsNone(call)
        self.assertEqual(text, answer)

    def test_known_tool_without_arguments_is_still_a_call(self):
        """引数を省いた呼び出し（list_files）は、名前が渡した道具にあれば、囲みの中でも道具の呼び出し。"""
        _, call = local_llm.parse_tool_call('```json\n{"name": "list_files"}\n```', self.KNOWN)
        self.assertIsNotNone(call)
        self.assertEqual((call.name, call.arguments), ("list_files", {}))

    def test_unclosed_fence_with_a_whole_call_is_read(self):
        """``` を閉じずに終わった返事でも、JSON が最後までそろっていれば読む。"""
        _, call = local_llm.parse_tool_call('```json\n{"name": "read_file", "arguments": {"path": "a.md"}}\n', self.KNOWN)
        self.assertIsNotNone(call)
        self.assertEqual(call.arguments, {"path": "a.md"})

    def test_call_in_a_fence_with_another_language_name_is_read(self):
        """3B は、道具の呼び出しを ```yaml の囲みに入れて返した（本物のモデルの実走）。囲みの言語の名前で読み落とさない。"""
        fence = "`" * 3
        body = '{"name": "read_file", "arguments": {"path": "product/README.md"}}'
        for tag in ("yaml", "xml", "tool_call", "JSON", "c++"):
            for raw in (f"{fence}{tag}\n{body}\n{fence}", f"{fence}{tag}\n{body}\n", f"まず読みます。\n{fence}{tag}\n{body}\n{fence}"):
                text, call = local_llm.parse_tool_call(raw, self.KNOWN)
                self.assertIsNotNone(call, raw)
                self.assertEqual((call.name, call.arguments), ("read_file", {"path": "product/README.md"}))
                self.assertNotIn(fence, text)

    def test_other_json_in_a_fence_with_another_language_name_stays_an_answer(self):
        """答えに載った囲みの JSON（呼び出しではない物）は、言語の名前が何でも、道具の呼び出しにも、読めなかった呼び出しにもしない。"""
        fence = "`" * 3
        answer = f'{fence}yaml\n{{"name": "app", "version": "1.0.0"}}\n{fence}\nこれが設定です。'
        text, call = local_llm.parse_tool_call(answer, self.KNOWN)
        self.assertIsNone(call)
        self.assertEqual(text, answer)
        self.assertFalse(local_llm.broken_call(answer, self.KNOWN))

    def test_cut_call_in_a_fence_with_another_language_name_is_a_broken_call(self):
        """途中で切れた呼び出しは、囲みの言語の名前が何でも、答えにせずに言い直させる。"""
        fence = "`" * 3
        cut = f'{fence}yaml\n{{"name": "write_file", "arguments": {{"path": "a.txt", "content": "abc'
        self.assertEqual(local_llm.parse_tool_call(cut, self.KNOWN)[1], None)
        self.assertTrue(local_llm.broken_call(cut, self.KNOWN))

    def test_json_answer_is_not_marked_as_a_broken_call(self):
        """答えが JSON の塊で始まっていても、読めなかった道具の呼び出しとして言い直させない。"""
        p = local_llm.BuiltinProvider.__new__(local_llm.BuiltinProvider)
        spec = ToolSpec(name="read_file", description="", parameters={"type": "object", "properties": {}})
        turn = p._turn_from('```json\n{"name": "app", "version": "1.0.0"}\n```\nこれが package.json です。', {}, [spec])
        self.assertEqual((turn.tool_calls, turn.malformed), ([], False))
        self.assertIn("package.json", turn.text)


class CallShapesLoopTest(EngineCase):
    """崩れた形の呼び出しでも、実行の輪が落ちず、書く仕事が通り、答えを削らない。"""

    def run_with(self, script, write: bool = False):
        (self.dir / "a.md").write_text("中身です。", encoding="utf-8")
        p, engine = self.provider(script, 10 ** 6)
        events: list[dict] = []
        result = run_loop(p, "あなたは実装担当です。", "a.md を読んで", toolkit.toolset(write), events.append, max_turns=4, role="builder")
        return result, engine, events

    def test_arguments_of_the_wrong_type_go_back_to_the_model(self):
        """arguments が配列。実行ごと落とさず、「引数が不正です」を返して続けさせる。"""
        result, engine, _ = self.run_with(['<tool_call>{"name": "read_file", "arguments": ["a.md"]}</tool_call>', "読めませんでした。"])
        self.assertEqual((result.stopped_reason, result.final_text), ("done", "読めませんでした。"))
        self.assertIn("引数が不正です", engine.calls[1]["messages"][-1]["content"])

    def test_file_with_raw_newlines_is_written(self):
        """改行をそのまま書いた write_file で、ファイルができる（前は「道具の呼び方が読めなかった」で、書けなかった）。"""
        call = '<tool_call>{"name": "write_file", "arguments": {"path": "b.py", "content": "def f():\n    return 1\n"}}</tool_call>'
        result, _, events = self.run_with([call, "書きました。"], write=True)
        self.assertEqual(result.stopped_reason, "done")
        self.assertEqual((self.dir / "b.py").read_text(encoding="utf-8"), "def f():\n    return 1\n")
        self.assertFalse([e for e in events if e["type"] == "status" and "読めなかった" in e["text"]])

    def test_answer_with_a_json_block_is_the_answer(self):
        """答えに package.json の塊が入っている。道具の呼び出しと読んで、答えを途中で切らない。"""
        answer = 'package.json はこうです。\n```json\n{"name": "app", "version": "1.0.0"}\n```\n以上です。'
        result, _, _ = self.run_with([answer])
        self.assertEqual((result.stopped_reason, result.final_text, result.tool_calls), ("done", answer, 0))


class OutputCapTest(unittest.TestCase):
    def test_output_cap_grows_with_the_context(self):
        """1 回の返事の上限は、文脈の 4 分の 1（2048 に固定で、文脈の大きいモデルでも、長いファイルを 1 回で書けなかった）。"""
        from company.providers import make_provider
        caps = {ctx: make_provider({"provider": "builtin", "model": "m.gguf", "context": ctx}).max_tokens for ctx in (4096, 8192, 32768)}
        self.assertEqual(caps, {4096: 2048, 8192: 2048, 32768: 8192})


class LoadRetryTest(unittest.TestCase):
    """取り終えた直後のモデルが一時的に読めないときは待って読み直し、古いファイルの失敗はすぐ返す。"""

    def _file(self, age: float) -> Path:
        import os
        import tempfile
        import time
        p = Path(tempfile.mkdtemp()) / "m.gguf"
        p.write_bytes(b"x")
        t = time.time() - age
        os.utime(p, (t, t))
        return p

    def test_fresh_file_is_retried_until_it_loads(self):
        calls = []

        def Llama(**kw):
            calls.append(kw)
            if len(calls) < 3:
                raise ValueError("Failed to load model from file")
            return "engine"

        waits = []
        self.assertEqual(local_llm._load_with_retry(Llama, self._file(1), 4096, 0, sleep=waits.append), "engine")
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(waits), 2)

    def test_old_file_failure_is_not_retried(self):
        calls = []

        def Llama(**kw):
            calls.append(kw)
            raise ValueError("Failed to load model from file")

        with self.assertRaises(ValueError):
            local_llm._load_with_retry(Llama, self._file(3600), 4096, 0, sleep=lambda s: None)
        self.assertEqual(len(calls), 1)


class IdleUnloadTest(unittest.TestCase):
    def test_unloads_only_after_idle(self):
        local_llm._ENGINES[("m", 1, 1)] = object()
        local_llm._last_used[0] = 1000.0
        self.assertFalse(local_llm.unload_if_idle(1000.0 + 60))
        self.assertTrue(local_llm.unload_if_idle(1000.0 + local_llm.IDLE_UNLOAD_SEC + 1))
        self.assertEqual(local_llm._ENGINES, {})


class StripToolShapesTest(unittest.TestCase):
    """道具なしの回の返事から道具の形を落とす（3B の実走で、作業の結果に read_file の JSON が載った）。"""

    def test_drops_fenced_and_bare_calls_keeps_prose_and_other_json(self):
        fence = "`" * 3
        raw = (fence + 'json\n{\n  "name": "read_file",\n  "arguments": {"path": "data/"}\n}\n' + fence +
               '\n会社の名前は Company です。\n{"name": "x", "arguments": {}}\n設定は {"a": 1} です。<tool_call>')
        out = local_llm.strip_tool_shapes(raw)
        self.assertNotIn("read_file", out)
        self.assertNotIn('"arguments"', out)
        self.assertIn("会社の名前は Company です。", out)
        self.assertIn('{"a": 1}', out)

    def test_drops_a_call_in_a_fence_with_another_language_name(self):
        """囲みの言語の名前が json でなくても、囲みごと落とす（囲みの印だけが答えに残らない）。"""
        fence = "`" * 3
        raw = f'{fence}yaml\n{{"name": "read_file", "arguments": {{"path": "x"}}}}\n{fence}\n答えです。'
        self.assertEqual(local_llm.strip_tool_shapes(raw), "答えです。")

