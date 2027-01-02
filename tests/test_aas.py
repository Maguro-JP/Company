"""AdaptiveAIStudio 連携の検証。

- AAS → 会社: AAS の MCP クライアント（src/mcp/client.ts）が出す通りの HTTP を /mcp に送る
- 会社 → AAS: AAS の /api/send と /api/events を模した偽サーバーで、返事が1往復に畳まれること
"""

from __future__ import annotations
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  本物の登録簿から切り離す

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from company import aas, loop, runner, server  # noqa: E402
from company import config as config_module  # noqa: E402
from company import tools as toolkit  # noqa: E402
from company.loop import run_loop  # noqa: E402
from company.providers import ProviderError  # noqa: E402


class AasMcpClientTest(unittest.TestCase):
    """AdaptiveAIStudio が繋ぎに来たときの手順を、そのままなぞる。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._root, self._settings, self._runs = toolkit.ROOT, runner.SETTINGS_PATH, config_module.RUNS_PATH
        toolkit.ROOT = self.tmp
        runner.SETTINGS_PATH = self.tmp / "settings.json"
        config_module.RUNS_PATH = self.tmp / "runs.csv"
        self.client = TestClient(server.app)
        self.n = 0

    def tearDown(self):
        toolkit.ROOT, runner.SETTINGS_PATH, config_module.RUNS_PATH = self._root, self._settings, self._runs

    def _rpc(self, method, params=None, session=None, notify=False):
        self.n += 1
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            payload["id"] = self.n
        headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
        if session:
            headers["mcp-session-id"] = session
        return self.client.post("/mcp", content=json.dumps(payload), headers=headers)

    def test_handshake_then_list_then_call(self):
        init = self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "AdaptiveAIStudio", "version": "0.1.0"}})
        self.assertEqual(init.status_code, 200)
        self.assertEqual(init.json()["result"]["protocolVersion"], "2025-06-18")
        session = init.headers.get("mcp-session-id")
        self.assertTrue(session)

        note = self._rpc("notifications/initialized", session=session, notify=True)
        self.assertEqual(note.status_code, 202)

        listed = self._rpc("tools/list", {}, session=session).json()["result"]["tools"]
        names = {t["name"] for t in listed}
        self.assertEqual(names, {"list_roles", "start_cycle", "start_role", "get_run", "stop_run", "read_file", "task_list", "task_add", "task_update", "task_remove", "task_sync", "task_links", "watch_list", "watch_add", "watch_remove", "janitor_sweep", "guard_patrol"})
        self.assertIn("inputSchema", listed[0])

        called = self._rpc("tools/call", {"name": "list_roles", "arguments": {}}, session=session).json()["result"]
        self.assertFalse(called["isError"])
        self.assertIn("build", json.loads(called["content"][0]["text"])["cadences"])

        read = self._rpc("tools/call", {"name": "read_file", "arguments": {"path": "company.yaml"}}, session=session).json()["result"]
        self.assertIn("mission", read["content"][0]["text"])

    def test_tool_failure_is_is_error_not_rpc_error(self):
        r = self._rpc("tools/call", {"name": "get_run", "arguments": {"run_id": "nope"}}).json()
        self.assertIn("result", r)
        self.assertTrue(r["result"]["isError"])

    def test_unknown_method_is_rpc_error(self):
        r = self._rpc("resources/list").json()
        self.assertEqual(r["error"]["code"], -32601)

    def test_delete_closes_session_and_get_is_refused(self):
        self.assertEqual(self.client.delete("/mcp", headers={"mcp-session-id": "x"}).status_code, 204)
        self.assertEqual(self.client.get("/mcp").status_code, 405)

    def test_closed_or_unknown_session_is_refused(self):
        """発行したセッション id は検証する。閉じたあとや、発行されていない id では道具を呼ばせない。

        以前は id を発行するだけで検証が無く、DELETE で閉じたあとも偽の id でも通っていた。
        id を出さない（セッションを使わない）繋ぎ方は従来どおり受ける。
        """
        init = self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "AdaptiveAIStudio", "version": "0.1.0"}})
        session = init.headers.get("mcp-session-id")
        self.assertTrue(session)
        ok = self._rpc("tools/call", {"name": "list_roles", "arguments": {}}, session=session)
        self.assertEqual(ok.status_code, 200)

        self.assertEqual(self.client.delete("/mcp", headers={"mcp-session-id": session}).status_code, 204)
        closed = self._rpc("tools/call", {"name": "list_roles", "arguments": {}}, session=session)
        self.assertEqual(closed.status_code, 404)

        forged = self._rpc("tools/call", {"name": "list_roles", "arguments": {}}, session="no-such-session")
        self.assertEqual(forged.status_code, 404)

    def test_sessions_do_not_pile_up(self):
        """DELETE を送らないクライアントが何度つないでも、覚えておくセッションは上限まで。使っている物は残る。"""
        from company import mcp_http
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        mine = self.client.post("/mcp", json=init).headers["mcp-session-id"]
        for _ in range(mcp_http.MAX_SESSIONS + 20):
            self.client.post("/mcp", json=init)
            self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "ping"}, headers={"mcp-session-id": mine})
        self.assertLessEqual(len(mcp_http._sessions), mcp_http.MAX_SESSIONS)
        self.assertIn(mine, mcp_http._sessions)

    def test_unused_session_is_forgotten_after_a_day(self):
        """1 日使われなかった id は忘れる。そのあと同じ id で来たら、initialize からやり直させる。"""
        from unittest import mock
        from company import mcp_http
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        mine = self.client.post("/mcp", json=init).headers["mcp-session-id"]
        self.assertEqual(self.client.post("/mcp", json=ping, headers={"mcp-session-id": mine}).status_code, 200)
        later = mcp_http.time.time() + mcp_http.SESSION_TTL + 60
        with mock.patch.object(mcp_http.time, "time", return_value=later):
            self.assertEqual(self.client.post("/mcp", json=ping, headers={"mcp-session-id": mine}).status_code, 404)
        self.assertNotIn(mine, mcp_http._sessions)

    def test_start_role_from_aas_runs_the_company(self):
        from tests.test_loop import FakeLLM
        llm = FakeLLM([{"text": "見ました"}])
        try:
            self.client.post("/api/settings", json={"provider": "openai_compatible", "base_url": llm.url, "model": "fake"})
            started = json.loads(self._rpc("tools/call", {"name": "start_role", "arguments": {"role": "ops"}}).json()["result"]["content"][0]["text"])
            run = runner.REGISTRY.get(started["id"])
            for _ in range(100):
                if run.status != "running":
                    break
                run.wait_for(len(run.events), 0.1)
        finally:
            llm.close()
        self.assertEqual(run.status, "done")


class FakeAas:
    """/api/send で受け付け、/api/events で返事を流す偽の AdaptiveAIStudio。"""

    def __init__(self, reply: str = "直しました", refuse: str | None = None, endings: list[list[dict]] | None = None):
        """endings は、返事を流し終えたあとの出来事を、依頼の回ごとに並べたもの。無ければ busy:false だけで終える。"""
        outer = self
        endings = endings or [[{"type": "busy", "busy": False, "conversationId": "c1"}]]
        self.sent: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _json(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.startswith("/api/events/seq"):
                    return self._json(200, {"seq": 7})
                if self.path.startswith("/api/state"):
                    return self._json(200, {"model": "ollama:qwen3.5:9b"})
                if self.path.startswith("/api/events"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    cid = "c1"
                    for ev in [
                        {"type": "busy", "busy": True, "conversationId": cid},
                        {"type": "session", "conversationId": cid, "event": {"type": "text", "delta": reply[:3]}},
                        {"type": "session", "conversationId": "other", "event": {"type": "text", "delta": "無関係"}},
                        {"type": "session", "conversationId": cid, "event": {"type": "text", "delta": reply[3:]}},
                        *endings[min(len(outer.sent), len(endings)) - 1],
                    ]:
                        self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                        self.wfile.flush()
                    return
                self._json(404, {})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                outer.sent.append(json.loads(self.rfile.read(length)))
                if refuse:
                    return self._json(503, {"error": refuse})
                self._json(202, {"accepted": True, "conversationId": "c1", "loading": False})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class AasProviderTest(unittest.TestCase):
    def test_one_round_trip_collects_only_this_conversation(self):
        fake = FakeAas("直しました")
        try:
            p = aas.AasProvider(fake.url)
            turn = p.complete("決まり", [p.user_message("add を直して")], [], 0.2)
        finally:
            fake.close()
        self.assertEqual(turn.text, "直しました")
        self.assertEqual(turn.tool_calls, [])
        # 最初の往復には決まり（system）が添えられる
        self.assertTrue(fake.sent[0]["text"].startswith("決まり"))
        self.assertIn("add を直して", fake.sent[0]["text"])

    def test_runs_through_the_company_loop(self):
        fake = FakeAas("できました")
        events = []
        try:
            result = run_loop(aas.AasProvider(fake.url), "sys", "task", toolkit.toolset(False), events.append, role="builder")
        finally:
            fake.close()
        self.assertEqual(result.stopped_reason, "done")
        self.assertEqual(result.final_text, "できました")

    def test_refusal_is_explained(self):
        fake = FakeAas(refuse="モデルがありません")
        try:
            with self.assertRaises(ProviderError) as ctx:
                aas.AasProvider(fake.url).complete("s", [{"role": "user", "content": "x"}], [], 0.2)
        finally:
            fake.close()
        self.assertIn("モデルがありません", str(ctx.exception))

    # 終わり方の出来事。形は AdaptiveAIStudio の src/core/session.ts（finished、settled）と src/ui/server.ts（busy、log）に合わせる
    IDLE = {"type": "busy", "busy": False, "conversationId": "c1"}

    @classmethod
    def _ended(cls, reason: str, detail: str = "") -> list[dict]:
        return [{"type": "session", "conversationId": "c1", "event": {"type": "finished", "reason": reason, "detail": detail}},
                {"type": "session", "conversationId": "c1", "event": {"type": "settled", "reason": reason, "verified": False}},
                cls.IDLE]

    def _run(self, *endings: list[dict]):
        """会社の 1 役職として回す。やり直しの間だけ待たない。"""
        fake = FakeAas("途中までの答え", endings=list(endings))
        events: list[dict] = []
        try:
            with mock.patch.object(loop, "RETRY_WAITS", (0, 0)):
                result = run_loop(aas.AasProvider(fake.url), "sys", "task", {}, events.append, role="builder")
        finally:
            fake.close()
        return result, fake.sent, " ".join(e.get("text", "") for e in events if e["type"] == "error")

    def test_unfinished_answer_is_not_done(self):
        """終わりの合図の前に流れが切れた返事と、相手が終わっていないと言った返事は、完了にしない。"""
        cases = {"流れが切れた": ([], "途中で切れ"),
                 "回数の上限": (self._ended("maxTurns", "60ターンに到達しました。"), "60ターン"),
                 "止められた": (self._ended("aborted"), "止められ"),
                 "始められない": ([{"type": "log", "level": "error", "text": "記録を読めない"}, self.IDLE], "記録を読めない")}
        for name, (ending, why) in cases.items():
            with self.subTest(name):
                result, _, error = self._run(ending)
                self.assertEqual((result.stopped_reason, result.final_text), ("error", ""))
                self.assertIn(why, error)

    def test_temporary_failure_is_asked_again(self):
        """一時の失敗（流れの切れ、相手の先の制限）はやり直し、直らない失敗（鍵の誤り）はやり直さない。"""
        done = self._ended("completed")
        for name, ending in {"流れが切れた": [], "制限": self._ended("failed", "rate_limited: 混んでいます（3 秒）")}.items():
            with self.subTest(name):
                result, sent, _ = self._run(ending, done)
                self.assertEqual((result.stopped_reason, result.final_text, len(sent)), ("done", "途中までの答え", 2))
        result, sent, error = self._run(self._ended("failed", "auth: 鍵が違います（1 秒）"), done)
        self.assertEqual((result.stopped_reason, len(sent)), ("error", 1))
        self.assertIn("鍵が違います", error)

    def test_answer_cut_at_the_output_limit_is_rewritten(self):
        """出力の上限で切れた返事は、ほかのモデルと同じく、短く書き直させる。"""
        cut = self._ended("noProgress", "返事が出力の上限で切れました（2 回続きを求めましたが、言い終えませんでした）。")
        result, sent, _ = self._run(cut, self._ended("completed"))
        self.assertEqual((result.stopped_reason, len(sent)), ("done", 2))
        self.assertIn("短く書き直して", sent[1]["text"])

    def test_silent_partner_is_an_error_and_not_sent_twice(self):
        """黙ったままの相手は、まだ働いているかもしれない。理由を出して終え、同じ依頼を 2 回送らない。"""
        fake = FakeAas()
        try:
            with mock.patch.object(aas.urllib.request, "urlopen", side_effect=self._quiet(aas.urllib.request.urlopen)):
                result = run_loop(aas.AasProvider(fake.url), "sys", "task", {}, lambda e: None, role="builder")
        finally:
            fake.close()
        self.assertEqual((result.stopped_reason, len(fake.sent)), ("error", 1))

    @staticmethod
    def _quiet(real):
        def opener(req, timeout=None):
            resp = real(req, timeout=timeout)
            if "/api/events?" in req.full_url:
                resp.read()  # 偽の相手に最後まで書かせてから、黙ったことにする
                resp.readline = mock.Mock(side_effect=TimeoutError("timed out"))
            return resp
        return opener

    def test_unreachable_is_explained(self):
        with self.assertRaises(ProviderError) as ctx:
            aas.AasProvider("http://127.0.0.1:9").list_models()
        self.assertIn("起動しているか", str(ctx.exception))
        self.assertEqual(ctx.exception.kind, "unavailable")


if __name__ == "__main__":
    unittest.main()
