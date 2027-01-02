"""HTTP API の検証。偽のローカルLLMに向けて、UIが使う経路を一通り通す。"""

from __future__ import annotations
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  本物の登録簿から切り離す

import json
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from company import config as config_module  # noqa: E402
from company import context, runner, server  # noqa: E402
from company import tools as toolkit  # noqa: E402
from tests.test_loop import FakeLLM  # noqa: E402


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._root, self._settings, self._runs = toolkit.ROOT, runner.SETTINGS_PATH, config_module.RUNS_PATH
        toolkit.ROOT = self.tmp
        runner.SETTINGS_PATH = self.tmp / "settings.json"
        config_module.RUNS_PATH = self.tmp / "runs.csv"
        self.client = TestClient(server.app)

    def tearDown(self):
        toolkit.ROOT, runner.SETTINGS_PATH, config_module.RUNS_PATH = self._root, self._settings, self._runs

    def test_arguments_of_the_wrong_type_are_answered_in_words(self):
        """型の違う引数に、理由の無い Internal Server Error を返さない。直せる値は直して通す（B-048）。"""
        def call(name, args):
            got = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
            self.assertEqual(got.status_code, 200, got.text)
            return got.json()

        with mock.patch.object(server.controls.tasks, "add", lambda title, *a, **k: {"title": title, **k}):
            done = json.loads(call("task_add", {"title": 5, "note": None, "priority": "3", "night": "false"})["result"]["content"][0]["text"])
            self.assertEqual((done["title"], done["priority"], done["night"]), ("5", 3, False))
            for args, key in (({"title": "x", "priority": "急ぎ"}, "priority"), ({"title": ["x"]}, "title"), ({"title": "x", "night": "夜"}, "night")):
                got = call("task_add", args)["result"]
                self.assertTrue(got["isError"])
                self.assertIn(key, got["content"][0]["text"])
        self.assertIn("run_id", call("get_run", {"run_id": ["a"]})["result"]["content"][0]["text"])
        self.assertEqual(call(5, {})["error"]["code"], -32602)
        self.assertEqual(self.client.post("/mcp", content=b"\xff\xfe").status_code, 400)
        self.assertEqual(self.client.get("/api/files/a%00b").status_code, 400)
        self.assertEqual(self.client.post("/api/voice/listen", json={"seconds": "x"}).status_code, 400)

    def test_an_unexpected_failure_is_answered_in_words(self):
        quiet = TestClient(server.app, raise_server_exceptions=False)
        with mock.patch.object(server.controls, "dispatch", side_effect=OSError("ディスクが一杯")), self.assertLogs("company.mcp_http", "ERROR"):
            got = quiet.post("/mcp", json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "task_list"}}).json()
        self.assertEqual((got["id"], got["error"]["code"]), (7, -32603))
        self.assertIn("ディスクが一杯", got["error"]["message"])
        with mock.patch.object(server.runner, "list_roles", side_effect=OSError("x")):
            got = quiet.get("/api/state")
        self.assertEqual(got.status_code, 500)
        self.assertIn("会社の中で失敗しました", got.json()["detail"])

    def test_state_lists_roles_and_cadences(self):
        s = self.client.get("/api/state").json()
        self.assertIn("build", s["cadences"])
        self.assertIn("builder", [r["role"] for r in s["roles"]])
        self.assertEqual(s["settings"]["provider"], "builtin")

    def test_saved_keys_are_not_returned(self):
        """保存した鍵は HTTP で返さない。画面が印のまま保存し直しても、元の鍵が残る。"""
        hook = "https://hooks.example.com/services/T0/B0/secret-path"
        self.client.post("/api/settings", json={"api_key": "sk-real-key", "webhook_url": hook,
                                                "roles": {"ceo": {"api_key": "sk-role-key"}}})
        shown = self.client.get("/api/state").json()["settings"]
        body = json.dumps(shown)
        for secret in ("sk-real-key", "sk-role-key", "secret-path"):
            self.assertNotIn(secret, body)
        self.assertTrue(shown["api_key"] and shown["webhook_url"].startswith("https://hooks.example.com/"))
        self.client.post("/api/settings", json={k: shown[k] for k in ("api_key", "webhook_url", "roles")} | {"model": "m2"})
        saved = runner.load_settings()
        self.assertEqual((saved["api_key"], saved["webhook_url"], saved["roles"]["ceo"]["api_key"], saved["model"]),
                         ("sk-real-key", hook, "sk-role-key", "m2"))
        self.client.post("/api/settings", json={"api_key": ""})
        self.assertEqual(runner.load_settings()["api_key"], "")

    def test_other_sites_cannot_call_the_company(self):
        """ブラウザで開いた別のサイトと、名前を向け直す手口からは、/api と /mcp に届かない。AI のクライアントは届く。"""
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        for headers in ({"origin": "https://evil.example"}, {"origin": "null"}, {"sec-fetch-site": "cross-site"},
                        {"host": "evil.example"}, {"host": "evil.example:8000", "origin": "http://evil.example:8000"}):
            self.assertEqual(self.client.post("/mcp", json=call, headers=headers).status_code, 403, headers)
            self.assertEqual(self.client.get("/api/state", headers=headers).status_code, 403, headers)
        for headers in ({}, {"host": "127.0.0.1:8000"}, {"host": "localhost:8000", "origin": "http://localhost:8000"},
                        {"host": "127.0.0.1:8000", "origin": "http://127.0.0.1:8000", "sec-fetch-site": "same-origin"},
                        {"host": "[::1]:8000"}):
            self.assertEqual(self.client.post("/mcp", json=call, headers=headers).status_code, 200, headers)
            self.assertEqual(self.client.get("/api/state", headers=headers).status_code, 200, headers)
        self.assertEqual(self.client.get("/", headers={"sec-fetch-site": "cross-site"}).status_code, 200)

    def test_settings_round_trip(self):
        r = self.client.post("/api/settings", json={"model": "fake-7b", "temperature": 0.7, "max_tokens_per_run": 5000}).json()
        self.assertEqual(r["model"], "fake-7b")
        self.assertEqual(r["max_tokens_per_run"], 5000)
        self.assertEqual(self.client.get("/api/state").json()["settings"]["temperature"], 0.7)

    def test_models_endpoint_reports_unreachable_server(self):
        r = self.client.get("/api/models", params={"provider": "openai_compatible", "base_url": "http://127.0.0.1:9/v1"}).json()
        self.assertEqual(r["models"], [])
        self.assertIn("接続できません", r["error"])

    def test_role_run_streams_events_and_finishes(self):
        llm = FakeLLM([
            {"tool": ("write_file", {"path": "note.md", "content": "x"})},
            {"text": "追加しました"},
        ])
        try:
            self.client.post("/api/settings", json={"provider": "openai_compatible", "base_url": llm.url, "model": "fake-7b"})
            run = self.client.post("/api/runs", json={"kind": "role", "target": "builder", "instruction": "メモを書いて"}).json()
            with self.client.stream("GET", f"/api/runs/{run['id']}/events") as resp:
                body = "".join(resp.iter_text())
        finally:
            llm.close()
        events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1]["status"], "done")  # 最後は event: end の要約
        types = [e["type"] for e in events if "type" in e]
        self.assertEqual(types[0], "role_start")
        self.assertIn("tool_call", types)
        self.assertIn("text", types)
        self.assertEqual(self.client.get(f"/api/runs/{run['id']}").json()["status"], "done")
        self.assertTrue((self.tmp / "note.md").exists())
        # オーナーの指示がプロンプトに入っていること
        self.assertIn("メモを書いて", llm.requests[0]["messages"][-1]["content"])
        # 実績が1行残り、次の共有コンテキストに載ること
        rows = (self.tmp / "runs.csv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0].startswith("at,run_id,kind,target,role,"))
        self.assertIn(",builder,openai_compatible,fake-7b,2,1,20,10,done", rows[1])
        shared = context.build(runner.load_config(), "review")
        self.assertIn("直近の実行の実績", shared)
        self.assertIn("builder,openai_compatible,fake-7b", shared)

    def test_context_says_no_runs_yet(self):
        self.assertIn("まだ実行の実績がありません", context.build(runner.load_config(), "review"))

    def test_unknown_role_is_rejected(self):
        r = self.client.post("/api/runs", json={"kind": "role", "target": "nobody"})
        self.assertEqual(r.status_code, 400)

    def test_file_api_stays_inside_repo(self):
        self.assertEqual(self.client.get("/api/files/../../etc/passwd").status_code, 404)
        self.assertEqual(self.client.get("/api/files/company.yaml").status_code, 200)

    def test_key_files_are_not_read_out(self):
        """設定の画面が伏せる鍵を、ファイルを読む口（画面の API、MCP、役職の read_file）から読めない。"""
        from unittest import mock
        from company import controls
        (self.tmp / "data").mkdir()
        for name in ("settings.json", "task_links.json", "phone.json", "partners.json"):
            (self.tmp / "data" / name).write_text('{"api_key": "sk-real-key"}', encoding="utf-8")
        (self.tmp / ".env").write_text("TOKEN=sk-real-key", encoding="utf-8")
        (self.tmp / "data" / "tasks.json").write_text("[]", encoding="utf-8")
        with mock.patch.object(server, "ROOT", self.tmp), mock.patch.object(controls, "ROOT", self.tmp):
            for path in ("data/settings.json", "data/task_links.json", "data/phone.json", "data/partners.json", ".env", "data/../data/settings.json"):
                r = self.client.get(f"/api/files/{path}")
                self.assertEqual(r.status_code, 403, path)
                self.assertNotIn("sk-real-key", r.text)
                self.assertNotIn("sk-real-key", json.dumps(controls.read_repo_file(path)))
                self.assertNotIn("sk-real-key", toolkit.read_file({"path": path}))
            self.assertEqual(self.client.get("/api/files/data/tasks.json").json()["content"], "[]")
            self.assertEqual(toolkit.read_file({"path": "data/tasks.json"}), "[]")

    def test_models_list_takes_the_key_in_the_body(self):
        """画面は鍵を URL のクエリに入れない（記録や履歴に残る）。本文で送って、同じ一覧が返る。"""
        r = self.client.post("/api/models", json={"provider": "openai_compatible", "base_url": "http://127.0.0.1:9/v1", "api_key": "sk-x"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["models"], [])
        ui = (Path(server.UI_DIR) / "index.html").read_text(encoding="utf-8")
        self.assertNotRegex(ui, r"URLSearchParams\([^)]*api_key")

    def test_ui_is_served(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Company", r.text)


if __name__ == "__main__":
    unittest.main()
