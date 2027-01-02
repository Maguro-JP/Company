"""文脈（コンテキスト長）に余りが無いときに、切れた返事を答えにしないことを確かめる試験。

内蔵エンジン（llama.cpp）は、文脈の残りが少ないと、残りの数字句だけを書いて黙って生成を切る。
切れた返事をそのまま受け取ると、道具の呼び出しの JSON の途中で終わった文が「答え」になり、実行は完了になる
（Windows の実走で、役職の答えが read_file の呼び出しの途中で終わった）。
確かめること:
- 文脈の端で切れた返事と、答えを書く余りの無い呼び出しは、文脈の失敗として扱われ、ここまでの控えから答えを書かせる
- 出力の上限で切れた返事は、答えにも道具の呼び出しにもならず、短く書き直させる
- 道具の呼び出しを書こうとして読めなかった返事は、答えにならない
- 控え、意思決定記録、道具の一覧の長さが、実際の文脈の長さに合わせて決まる
- 内蔵エンジンは、古い道具の結果を頭だけにして履歴を文脈に収め、道具の往復を続けられる。いつも渡す文は、往復の分を残す
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import config as config_module  # noqa: E402
from company import (
    context as context_builder,  # noqa: E402  上で検索パスを足してから読む
)
from company import hardware, local_llm, partners, runner  # noqa: E402
from company import tools as toolkit  # noqa: E402
from company.loop import run_loop  # noqa: E402
from company.providers import (  # noqa: E402
    OpenAICompatibleProvider,
    ProviderError,
    ToolSpec,
    Turn,
)
from tests.test_run_outcomes import OutcomeCase  # noqa: E402


class EdgeEngine:
    """llama.cpp の代わり。本物と同じ所で生成を切る。字句は、決めた文字数（既定は 1 文字）を 1 つと数える。

    本物（llama-cpp-python の Llama._create_completion）の動き:
    入力が n_ctx 以上なら ValueError。max_tokens は n_ctx の残りに縮める。そこまで書いて終わらなければ finish_reason は length。
    返事は、台本の文を順に返すか、関数（受け取った messages から文を決める）に書かせる。
    """

    def __init__(self, script, n_ctx: int, chars_per_token: int = 1):
        self.script = script if callable(script) else list(script)
        self._n_ctx = n_ctx
        self.per = chars_per_token
        self.calls: list[dict] = []

    def n_ctx(self) -> int:
        return self._n_ctx

    def tokenize(self, data: bytes, add_bos: bool = False) -> list[int]:
        return [0] * (len(data.decode("utf-8")) // self.per)

    def create_chat_completion(self, **kw):
        self.calls.append(kw)
        asked = sum(len(m.get("content") or "") for m in kw["messages"]) // self.per
        if asked >= self._n_ctx:
            raise ValueError(f"Requested tokens ({asked}) exceed context window of {self._n_ctx}")
        room = min(kw["max_tokens"], self._n_ctx - asked) * self.per
        text = self.script(kw["messages"]) if callable(self.script) else self.script.pop(0)
        finish = "stop"
        if len(text) > room:
            text, finish = text[:room], "length"
        if kw.get("stream"):  # 本物のストリームは usage を返さない。最後の塊が finish_reason を持つ
            return iter([{"choices": [{"delta": {"content": text}, "finish_reason": None}]},
                         {"choices": [{"delta": {}, "finish_reason": finish}]}])
        return {"choices": [{"message": {"content": text}, "finish_reason": finish}],
                "usage": {"prompt_tokens": asked, "completion_tokens": len(text) // self.per}}


class EngineCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "m.gguf").write_bytes(b"GGUF")
        for target, name, value in ((local_llm, "MODELS_DIR", self.dir), (toolkit, "ROOT", self.dir)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def provider(self, script, n_ctx: int, max_tokens: int = 2048, setting: int | None = None):
        engine = EdgeEngine(script, n_ctx)
        p = mock.patch.object(local_llm, "_engine", lambda *a, **k: engine)
        p.start()
        self.addCleanup(p.stop)
        return local_llm.BuiltinProvider("m.gguf", n_ctx=setting or n_ctx, max_tokens=max_tokens), engine


READ = ToolSpec("read_file", "読む", {"type": "object", "properties": {"path": {"description": "パス"}}, "required": ["path"]})
CUT_CALL = '```json\n{\n  "name": "read_file",\n  "arguments": {"path": "docs/a-very-long-file-name-that-does-not-fit.md"}\n}\n```'


class BuiltinCutTest(EngineCase):
    """内蔵エンジンが、切れた返事と、余りの無い呼び出しを見分ける。"""

    def test_reply_cut_at_the_context_edge_is_a_context_error(self):
        """答えの余り（文脈の 4 分の 1）を空けられないまま生成し、返事が文脈の端で切れた。切れた文を返さずに、文脈の失敗にする。"""
        for stream in (False, True):
            with self.subTest(stream=stream):
                p, _ = self.provider(["あ" * 1000], n_ctx=2000)  # 入力は 1600 字句で、余りは 400 字句（空けたい余りは 500）
                if stream:
                    p.on_delta = lambda _d: None
                with self.assertRaises(ProviderError) as ctx:
                    p.complete("s" * 1500, [p.user_message("t" * 84)], [], 0.2)
                self.assertEqual(ctx.exception.kind, "context_too_long")
                self.assertIn("コンテキスト長（2000）", str(ctx.exception))

    def test_long_reply_with_the_room_reserved_is_marked_cut(self):
        """答えの余りを空けてあったのに、それを使い切って文脈の端で切れた返事は、長すぎる返事。短く書き直させれば入るので、文脈の失敗にしない。"""
        p, _ = self.provider(["あ" * 3000], n_ctx=2000)  # 入力は 100 字句ほど。出力の上限（2048）より先に、文脈の端（1900）で切れる
        turn = p.complete("s" * 60, [p.user_message("t" * 20)], [], 0.2)
        self.assertTrue(turn.cut)
        self.assertLess(len(turn.text), 2048)

    def test_no_room_to_answer_is_refused_before_generating(self):
        """答えを書く余りが無い（残り 40 字句）。生成させると、切れた道具の呼び出しが返るので、生成の前に断る。"""
        p, engine = self.provider([CUT_CALL], n_ctx=1000)
        with self.assertRaises(ProviderError) as ctx:
            p.complete("s" * 900, [p.user_message("t" * 60)], [], 0.2)
        self.assertEqual(ctx.exception.kind, "context_too_long")
        self.assertEqual(engine.calls, [], "余りの無い呼び出しで生成させた")

    def test_reply_cut_at_the_output_cap_is_marked(self):
        """出力の上限まで書いて終わらなかった返事は、切れた印が付く。文脈には余りがあるので、文脈の失敗ではない。"""
        for stream in (False, True):
            with self.subTest(stream=stream):
                p, _ = self.provider(["あ" * 500], n_ctx=100000, max_tokens=300)
                if stream:
                    p.on_delta = lambda _d: None
                turn = p.complete("s", [p.user_message("t")], [], 0.2)
                self.assertTrue(turn.cut)
                self.assertEqual(len(turn.text), 300)

    def test_finished_reply_is_not_marked(self):
        p, _ = self.provider(["終わりました"], n_ctx=100000)
        turn = p.complete("s", [p.user_message("t")], [], 0.2)
        self.assertEqual((turn.text, turn.cut, turn.malformed), ("終わりました", False, False))

    def test_error_names_the_context_the_engine_really_has(self):
        """メモリが足りずに 4096 に縮めて読み込んだのに、設定の 8192 を言って「増やしてください」と案内していた。"""
        p, _ = self.provider(["x"], n_ctx=4096, setting=8192)
        with self.assertRaises(ProviderError) as ctx:
            p.complete("s" * 5000, [p.user_message("t")], [], 0.2)
        text = str(ctx.exception)
        self.assertIn("コンテキスト長（4096）", text)
        self.assertIn("8192 から 4096 に縮めて", text)
        self.assertNotIn("増やす", text)

    def test_unreadable_call_shape_is_marked_and_prose_is_not(self):
        """道具の呼び出しを書こうとして読めない返事（囲みの中の JSON が途中まで）は、答えの文と区別する。"""
        p, _ = self.provider(['```json\n{\n  "name": "read_file",\n  "arguments": {"path": "a.md"', "会社の名前は Company です"], n_ctx=100000)
        turn = p.complete("s", [p.user_message("t")], [READ], 0.2)
        self.assertEqual((turn.tool_calls, turn.malformed), ([], True))
        turn = p.complete("s", [p.user_message("t")], [READ], 0.2)
        self.assertEqual((turn.text, turn.malformed), ("会社の名前は Company です", False))


class LoopWithEngineTest(EngineCase):
    """実行の輪まで通す。Windows の実走と同じ並び（道具 2 回のあと、3 回目の返事の途中で文脈が尽きる）。"""

    ANSWER = "a.md には、会社の名前が Company だと書いてあります。"

    @staticmethod
    def model(messages: list[dict]) -> str:
        """小さいモデルの振る舞い。道具があれば a.md、b.md と読み、そのあともまだ読もうとする。道具が無ければ答えを書く。"""
        if "ツールの使い方" not in messages[0]["content"]:
            return LoopWithEngineTest.ANSWER
        read = sum("<tool_result" in (m.get("content") or "") for m in messages if m["role"] == "user")
        if read < 2:
            return "<tool_call>" + json.dumps({"name": "read_file", "arguments": {"path": ("a.md", "b.md")[read]}})
        return CUT_CALL

    def run_with(self, n_ctx: int, script=None, max_tokens: int = 2048, notes_chars: int = 400):
        (self.dir / "a.md").write_text("会社の名前は Company です。\n" + "あ" * 900, encoding="utf-8")
        (self.dir / "b.md").write_text("い" * 900, encoding="utf-8")
        p, engine = self.provider(script or self.model, n_ctx, max_tokens)
        events: list[dict] = []
        tools = {name: entry for name, entry in toolkit.toolset(False).items() if name == "read_file"}
        result = run_loop(p, "あなたは CEO です。", "a.md と b.md を読んで、会社の名前を答えて", tools, events.append,
                          max_turns=6, role="ceo", result_chars=600, notes_chars=notes_chars)
        return result, engine, events

    def third_call_size(self) -> int:
        """3 回目の呼び出しの入力の大きさを、広い文脈で 1 回動かして測る（文の長さを試験に書き写さない）。"""
        _, probe, _ = self.run_with(10 ** 6)
        return sum(len(m["content"]) for m in probe.calls[2]["messages"])

    def test_cut_tool_call_is_not_the_answer(self):
        """3 回目の返事を書く余りが 40 字句しか無い。切れた read_file の JSON を答えにせず、控えから答えを書かせる。"""
        result, engine, events = self.run_with(self.third_call_size() + 40)
        self.assertEqual((result.stopped_reason, result.final_text), ("done", self.ANSWER))
        self.assertNotIn('"name"', " ".join(e.get("text", "") for e in events if e["type"] == "text"))
        last = engine.calls[-1]["messages"]
        self.assertNotIn("ツールの使い方", last[0]["content"], "答えを書かせる回に、道具を渡した")
        self.assertIn("会社の名前は Company です。", last[1]["content"], "読んだ結果が控えに無い")

    def test_notes_are_kept_within_the_given_size(self):
        """控えは、渡した上限の文字数に収まる（小さい文脈で、控えだけで埋まらないようにする）。"""
        _, engine, _ = self.run_with(self.third_call_size() + 40, notes_chars=400)
        prompt = engine.calls[-1]["messages"][1]["content"]
        notes = prompt.split("ここまでに調べて分かったこと（抜粋）:\n", 1)[1].split("\n\n道具は使わずに", 1)[0]
        self.assertLessEqual(len(notes), 400)

    def test_reply_cut_at_the_output_cap_is_asked_again(self):
        """出力の上限で切れた返事は受け取らず、短く書き直させる。書き直した答えで終わる。"""
        result, engine, events = self.run_with(10 ** 6, ["あ" * 500, "短い答えです"], max_tokens=300)
        self.assertEqual((result.stopped_reason, result.final_text), ("done", "短い答えです"))
        self.assertTrue(any("途中で切れた" in e.get("text", "") for e in events if e["type"] == "status"))
        self.assertNotIn("あ" * 300, str(engine.calls[-1]["messages"]), "切れた返事を履歴に積んだ")

    def test_two_cut_replies_in_a_row_are_an_error(self):
        result, _, events = self.run_with(10 ** 6, ["あ" * 500, "い" * 500], max_tokens=300)
        self.assertEqual((result.stopped_reason, result.final_text), ("error", ""))
        self.assertTrue(any(e["type"] == "error" and "途中で切れ" in e["text"] for e in events))

    def test_unreadable_call_shape_is_asked_again(self):
        """囲みの中の JSON が途中までの返事は、道具の呼び方を言い直させる。答えにしない。"""
        result, _, events = self.run_with(10 ** 6, ['```json\n{\n  "name": "read_file",\n  "arguments": {"path": "a.md"', self.ANSWER])
        self.assertEqual((result.stopped_reason, result.final_text), ("done", self.ANSWER))
        self.assertTrue(any("道具の呼び方が読めなかった" in e.get("text", "") for e in events))


class WindowTest(EngineCase):
    """内蔵エンジンが、履歴を文脈に収めて、道具の往復を続ける（古い結果は頭だけ、最後の結果は空いている分まで）。"""

    FILES = ("a.md", "b.md", "c.md", "d.md", "e.md")
    ANSWER = "5 つとも読みました。"

    @staticmethod
    def model(messages: list[dict]) -> str:
        """a.md から e.md まで順に読み、全部読んだら答える。"""
        read = sum(local_llm._is_result(m) for m in messages)
        if read < len(WindowTest.FILES):
            return "<tool_call>" + json.dumps({"name": "read_file", "arguments": {"path": WindowTest.FILES[read]}})
        return WindowTest.ANSWER

    def run_with(self, n_ctx: int):
        for name in self.FILES:
            (self.dir / name).write_text(f"{name} の頭です。\n" + "あ" * 1500 + f"\n{name} の終わりです。", encoding="utf-8")
        p, engine = self.provider(self.model, n_ctx)
        events: list[dict] = []
        tools = {name: entry for name, entry in toolkit.toolset(False).items() if name == "read_file"}
        result = run_loop(p, "あなたは CEO です。", "a.md から e.md まで読んで", tools, events.append,
                          max_turns=8, role="ceo", result_chars=2000)
        return result, engine, events

    def test_work_goes_on_when_three_results_do_not_fit(self):
        """文脈は、道具の結果が 3 つ入らない大きさ。古い結果を頭だけにして 5 つ読み終え、モデルが自分で答える
        （前は、入らなくなった所で道具を取り上げて、答えを書かせていた）。"""
        _, probe, _ = self.run_with(10 ** 6)
        n_ctx = sum(len(m["content"]) for m in probe.calls[3]["messages"])  # 結果が 3 つ載った呼び出しの大きさ
        result, engine, events = self.run_with(n_ctx)
        self.assertEqual((result.stopped_reason, result.final_text, result.tool_calls), ("done", self.ANSWER, 5))
        self.assertFalse([e["text"] for e in events if e["type"] == "status" and "文脈がいっぱい" in e["text"]])
        last = engine.calls[-1]["messages"]
        results = [m["content"] for m in last if local_llm._is_result(m)]
        self.assertEqual(len(results), 5)
        self.assertIn("e.md の終わりです。", results[-1], "いま読ませる最後の結果を縮めた")
        self.assertIn("a.md の頭です。", results[0], "古い結果の頭を残していない")
        self.assertNotIn("a.md の終わりです。", results[0])
        self.assertIn("もう一度読んでください", results[0])
        self.assertEqual(last[1]["content"], "a.md から e.md まで読んで", "指示の文を縮めた")

    def test_one_huge_result_is_clipped_to_what_is_left(self):
        """最後の結果 1 つが、空いている分より大きい。文脈の失敗にせず、入る所まで切り詰めて読ませる。渡された履歴は書き換えない。"""
        p, engine = self.provider(["読みました。"], n_ctx=2000)
        history = [p.user_message("t" * 50), {"role": "assistant", "content": "c" * 75},
                   {"role": "user", "content": '<tool_result name="read_file">\n' + "あ" * 3000 + "\n</tool_result>"}]
        before = copy.deepcopy(history)
        turn = p.complete("s" * 300, history, [], 0.2)
        self.assertEqual((turn.text, turn.cut), ("読みました。", False))
        self.assertEqual(history, before)
        sent = engine.calls[0]["messages"]
        self.assertTrue(sent[-1]["content"].startswith('<tool_result name="read_file">\nあああ'))
        self.assertIn("文脈に入りきらない", sent[-1]["content"])
        asked = sum(len(m["content"]) + local_llm.PER_MESSAGE_TOKENS for m in sent)
        self.assertLessEqual(asked + local_llm.answer_room(2000, 2048), 2000, "答えを書く余りが残っていない")


class LoopCutTest(unittest.TestCase):
    """内蔵エンジンのほかの相手でも同じ扱いになること（印だけを見る）。"""

    class _P:
        def __init__(self, turns):
            self.turns = list(turns)
            self.offered: list[int] = []

        def user_message(self, text):
            return {"role": "user", "content": text}

        def tool_results(self, results):
            return [{"role": "user", "content": out} for _call, out in results]

        def complete(self, system, history, tools, temperature):
            self.offered.append(len(tools))
            step = self.turns.pop(0)
            if isinstance(step, Exception):
                raise step
            return step

    def test_cut_answer_after_the_context_recovery_is_an_error(self):
        """文脈がいっぱいになったあとの、答えを書かせる 1 回も途中で切れたら、完了にしない。"""
        from company.providers import ToolCall
        echo = {"echo": (ToolSpec("echo", "", {"type": "object", "properties": {}}), lambda a: "結果")}
        p = self._P([Turn(text="", tool_calls=[ToolCall(id="1", name="echo", arguments={})], assistant_message={"role": "assistant", "content": "x"}),
                     ProviderError("依頼が長すぎてモデルに収まりません。", "context_too_long"),
                     Turn(text="途中までの答", cut=True)])
        events: list[dict] = []
        result = run_loop(p, "s", "t", echo, events.append, max_turns=5)
        self.assertEqual((result.stopped_reason, result.final_text), ("error", ""))
        self.assertEqual(p.offered, [1, 1, 0])


class OtherProvidersCutTest(unittest.TestCase):
    """内蔵エンジンのほかの相手も、出力の上限で切れた返事に同じ印を付ける（印が無いと、切れた文が答えになって完了になる）。"""

    def serve(self, reply: dict) -> str:
        body = json.dumps(reply).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}"

    def test_openai_compatible_marks_finish_reason_length(self):
        for reason, expected in (("length", True), ("stop", False)):
            url = self.serve({"choices": [{"message": {"role": "assistant", "content": "途中までの"}, "finish_reason": reason}]})
            p = OpenAICompatibleProvider(url, "m")
            with self.subTest(finish_reason=reason):
                self.assertEqual(p.complete("s", [p.user_message("q")], [], 0.0).cut, expected)

    def test_gemini_marks_finish_reason_max_tokens(self):
        from company.gemini import GeminiProvider
        for reason, expected in (("MAX_TOKENS", True), ("STOP", False)):
            url = self.serve({"candidates": [{"content": {"role": "model", "parts": [{"text": "途中までの"}]}, "finishReason": reason}]})
            p = GeminiProvider("m", "k", base_url=url)
            with self.subTest(finishReason=reason):
                self.assertEqual(p.complete("s", [p.user_message("q")], [], 0.0).cut, expected)

    def anthropic(self, stop_reason: str):
        from company.providers import AnthropicProvider
        p = AnthropicProvider("m", api_key="k")
        reply = SimpleNamespace(content=[SimpleNamespace(type="text", text="途中までの")], stop_reason=stop_reason,
                                usage=SimpleNamespace(input_tokens=5, output_tokens=7))
        p.client = SimpleNamespace(messages=SimpleNamespace(create=lambda **_kw: reply))
        return p

    def test_anthropic_marks_stop_reason_max_tokens(self):
        for reason, expected in (("max_tokens", True), ("end_turn", False)):
            p = self.anthropic(reason)
            with self.subTest(stop_reason=reason):
                self.assertEqual(p.complete("s", [p.user_message("q")], [], 0.0).cut, expected)

    def test_anthropic_context_window_is_a_context_error(self):
        """文脈の端で止まった返事は、短く書き直させても入らない。文脈の失敗にして、控えから答えを書かせる側に回す。"""
        p = self.anthropic("model_context_window_exceeded")
        with self.assertRaises(ProviderError) as ctx:
            p.complete("s", [p.user_message("q")], [], 0.0)
        self.assertEqual(ctx.exception.kind, "context_too_long")


class DecisionsCapTest(unittest.TestCase):
    """意思決定記録がたまっても、会社の現状の文が膨らみ続けない（最初の呼び出しから文脈を超えない）。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for i in range(5):
            (self.dir / f"2026-12-0{i + 1}-review.md").write_text(f"# 記録 {i + 1}\n" + "長い報告。" * 4000, encoding="utf-8")
        p = mock.patch.object(context_builder, "DECISIONS_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def test_built_context_stays_small_and_says_where_the_rest_is(self):
        config = runner.load_config()
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        with mock.patch.object(context_builder, "DECISIONS_DIR", Path(empty.name)):
            base = len(context_builder.build(config, "review"))
        text = context_builder.build(config, "review", decisions_chars=2400)
        self.assertLess(len(text), base + 2400 + 600)
        for name in ("2026-12-03-review.md", "2026-12-04-review.md", "2026-12-05-review.md"):
            self.assertIn(name, text)
        self.assertIn("read_file", text)
        self.assertLess(len(context_builder.build(config, "review")), base + context_builder.DECISIONS_CHARS + 600)


class RunnerBudgetTest(OutcomeCase):
    """役職の実行が、実際の文脈の長さに合わせて、道具の結果・働き方の文・道具の一覧の長さを決める。"""

    def setUp(self):
        super().setUp()
        (self.dir / "m.gguf").write_bytes(b"GGUF")
        p = mock.patch.object(local_llm, "MODELS_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def shrunk(self):
        """メモリが足りなくて、読み込むときに 4096 に縮む機械。"""
        return mock.patch.object(hardware, "plan", return_value={"n_ctx": 4096, "n_gpu_layers": 0, "flash_attn": False,
                                                                 "kv_q8": False, "slow": False, "note": ""})

    def test_sizes_follow_the_planned_context_not_the_setting(self):
        settings = {"provider": "builtin", "model": "m.gguf", "context": 8192, "gpu_layers": -1}
        self.assertEqual(runner.result_chars_for(settings), 4914)
        with self.shrunk():
            self.assertEqual(runner.context_for(settings), 4096)
            self.assertEqual(runner.result_chars_for(settings), 2456)
            self.assertEqual(runner.notes_chars_for(settings), 1200)
            small = runner._system_for("# 役割", settings, False)
        self.assertLess(len(small), len(runner._system_for("# 役割", settings, False)))
        fixed = {**settings, "gpu_layers": 20}  # 層の数を自分で決めた人の文脈は、縮めない
        with self.shrunk():
            self.assertEqual(runner.context_for(fixed), 8192)
        self.assertEqual(runner.context_for({"provider": "anthropic", "context": 8192}), 8192)

    def many_partner_tools(self, n: int = 150):
        spec = {"type": "object", "properties": {"query": {"description": "探す言葉。空なら全部を返す"}}}
        tools = {f"aas__tool_{i}": (ToolSpec(f"aas__tool_{i}", f"[AdaptiveAIStudio] 道具 {i} の説明。何をする道具かを 1 文で書いてある", spec),
                                    lambda a: "ok") for i in range(n)}
        return mock.patch.object(partners, "toolset", lambda *a, **k: tools)

    def test_partner_tools_do_not_fill_the_builtin_context(self):
        """つないだ相手の道具が 150 件あっても、内蔵エンジンの最初の呼び出しが文脈に入る。渡さなかった数は画面に出す。
        字句は 2 文字で 1 つと数える（道具の一覧の割り当てと同じ換算）。"""
        engine = EdgeEngine(["こんにちは。特にありません。"], n_ctx=8192, chars_per_token=2)
        runner.save_settings({"provider": "builtin", "model": "m.gguf", "context": 8192, "gpu_layers": 0})
        run = runner.Run(id="r1", kind="role", target="t", started_at="2026-01-01T00:00:00")
        with self.many_partner_tools(), mock.patch.object(local_llm, "_engine", lambda *a, **k: engine):
            runner._execute(run, ["ceo"], "build", "あいさつして")
        self.assertEqual(run.status, "done", [e for e in run.events if e["type"] == "error"])
        system = engine.calls[0]["messages"][0]["content"]
        self.assertIn("read_file", system, "会社の道具まで落とした")
        self.assertIn("aas__tool_0 ", system.replace("(", " "))
        self.assertNotIn("aas__tool_149", system)
        self.assertTrue(any("渡していません" in e.get("text", "") for e in run.events if e["type"] == "status"))

    def test_standing_text_leaves_room_for_the_tool_round_trips(self):
        """いつも渡す文（働き方・役職・道具の一覧・会社の現状）と答えの余りを引いても、道具の往復に、文脈の 15% 以上が残る。
        つないだ相手の道具が 150 件、意思決定記録が長い、という重い場合で見る（前は、8192 でも残りが無かった）。
        字句は、割り当てと同じ換算（日本語の文は 1.5 文字、道具の一覧は 2 文字で 1 つ）で見積もる。本物の字句器では、これより 3〜7% 少なかった。"""
        records = self.dir / "long-decisions"
        records.mkdir()
        for i in range(3):
            (records / f"2026-12-0{i + 1}-review.md").write_text("長い報告。" * 4000, encoding="utf-8")
        config = runner.load_config()
        roles = sorted(path.stem for path in config_module.AGENTS_DIR.glob("*.md"))
        self.assertIn("builder", roles)
        with self.many_partner_tools(), mock.patch.object(context_builder, "DECISIONS_DIR", records):
            for ctx in (4096, 8192, 16384):
                settings = {"provider": "builtin", "model": "m.gguf", "context": ctx, "gpu_layers": 0}
                for role in roles:
                    agent = config_module.load_agent(role)
                    shared = (context_builder.brief(config) if runner.brief_only(settings, ctx)
                              else context_builder.build(config, "build", runner.decisions_chars_for(settings, ctx)))
                    prose = runner._system_for(agent.instructions, settings, False, ctx) + runner._task_for(role, shared, None)
                    tools, _ = runner.tools_for(settings, role in runner.WRITER_ROLES, config.autonomy, ctx, "", agent.instructions)
                    listing = local_llm.tool_instructions([spec for spec, _ in tools.values()])
                    standing = len(prose) / runner.JA_CHARS_PER_TOKEN + len(listing) / runner.TOOL_CHARS_PER_TOKEN
                    left = ctx - local_llm.answer_room(ctx, 2048) - standing
                    with self.subTest(ctx=ctx, role=role):
                        self.assertGreaterEqual(left, ctx * 0.15, f"いつも渡す文が {int(standing)} 字句")

    def test_tools_named_in_the_role_definition_come_before_the_rest(self):
        """役職の定義が名前を出している相手の道具（CEO の IDEAMAN）は、上限で落とさない側に回す。オーナーの指示に出た相手は、その前。"""
        settings = {"provider": "builtin", "model": "m.gguf", "context": 4096, "gpu_layers": 0}
        with self.two_partners():
            tools, _ = runner.tools_for(settings, False, {}, role_text="迷ったら chara__tool_3 で絵を 1 つ受け取る")
            self.assertIn("chara__tool_3", tools)
            # 渡す順で見る。上限の最後の余りに、ほかの相手の短い道具が 1 つ入ることはある
            self.assertTrue(next(name for name in tools if "__" in name).startswith("chara__"), "定義に出た相手より先に、ほかの相手の道具を渡した")
            tools, _ = runner.tools_for(settings, False, {}, hint="AdaptiveAIStudio で作って", role_text="迷ったら chara__tool_3 で絵を 1 つ受け取る")
            self.assertIn("aas__tool_0", tools)

    def test_other_providers_get_every_partner_tool(self):
        with self.many_partner_tools():
            tools, dropped = runner.tools_for({"provider": "anthropic"}, False, {})
        self.assertEqual(dropped, 0)
        self.assertIn("aas__tool_149", tools)

    def two_partners(self):
        """相手が 2 つ。先に登録された相手の道具だけで、上限が埋まる数。"""
        spec = {"type": "object", "properties": {"query": {"description": "探す言葉。空なら全部を返す"}}}
        tools = {}
        for partner, label in (("aas", "AdaptiveAIStudio"), ("chara", "CharacterDesigner")):
            for i in range(80):
                name = f"{partner}__tool_{i}"
                tools[name] = (ToolSpec(name, f"[{label}] 道具 {i} の説明。何をする道具かを 1 文で書いてある", spec), lambda a: "ok")
        return mock.patch.object(partners, "toolset", lambda *a, **k: tools)

    def test_every_partner_gets_a_share_of_the_budget(self):
        """上限で落とすときに、あとから登録された相手の道具が 1 つも渡らない、を避ける。"""
        settings = {"provider": "builtin", "model": "m.gguf", "context": 8192, "gpu_layers": 0}
        with self.two_partners():
            tools, dropped = runner.tools_for(settings, False, {})
        kept = {p: sum(name.startswith(p + "__") for name in tools) for p in ("aas", "chara")}
        self.assertGreater(dropped, 0)
        self.assertGreater(kept["chara"], 0, kept)
        self.assertLessEqual(abs(kept["aas"] - kept["chara"]), 1, kept)

    def test_partner_named_in_the_instruction_comes_first(self):
        """オーナーが名前を出した相手の道具は、上限で落とさない側に回す（頼まれた仕事の道具が無い、を避ける）。"""
        settings = {"provider": "builtin", "model": "m.gguf", "context": 8192, "gpu_layers": 0}
        with self.two_partners():
            tools, _ = runner.tools_for(settings, False, {}, hint="CharacterDesigner で社員の絵を作って")
        kept = {p: sum(name.startswith(p + "__") for name in tools) for p in ("aas", "chara")}
        self.assertGreater(kept["chara"], kept["aas"], kept)
        self.assertIn("chara__tool_0", tools)


if __name__ == "__main__":
    unittest.main()
