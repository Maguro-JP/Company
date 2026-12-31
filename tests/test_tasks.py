"""タスクの帳簿: 積む、並べる、変える、消す、ランが終わったら完了にする、MCP から触れる。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from company import controls, mcp_http, tasks  # noqa: E402


class TasksTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "tasks.json"
        self.patch = mock.patch.object(tasks, "TASKS_PATH", self.path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_add_list_update_remove(self):
        a = tasks.add("あとでやる", priority=3)
        b = tasks.add("急ぎ", role="cfo", priority=1)
        self.assertEqual([r["id"] for r in tasks.listing()], [b["id"], a["id"]])
        self.assertEqual(tasks.next_todo()["id"], b["id"])
        tasks.update(b["id"], status="doing")
        self.assertEqual(tasks.next_todo()["id"], a["id"])
        self.assertIn("error", tasks.update(a["id"], status="nope"))
        self.assertIn("error", tasks.add("  "))
        tasks.remove(a["id"])
        self.assertEqual(len(tasks.listing()), 1)

    def test_add_preserves_unreadable_ledger(self):
        for raw in (b'[{"id":"saved"},', b'{"id":"saved"}', b'\xff'):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                result = tasks.add("新しい仕事")
                self.assertIn("error", result)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_can_add_after_ledger_is_restored(self):
        first = tasks.add("先の仕事")
        saved = self.path.read_bytes()
        self.path.write_bytes(saved[:-4])
        self.assertIn("error", tasks.add("失敗する仕事"))
        self.path.write_bytes(saved)
        second = tasks.add("後の仕事")
        self.assertEqual({r["id"] for r in tasks.listing()}, {first["id"], second["id"]})

    def test_sync_marks_finished_runs(self):
        t = tasks.add("調べる")
        tasks.update(t["id"], status="doing", run_id="r1")
        run = mock.Mock(status="done")
        run.final_texts.return_value = [{"text": "調べました"}]
        self.assertEqual(tasks.sync({"r1": run}), 1)
        row = tasks.listing()[0]
        self.assertEqual((row["status"], row["result"]), ("done", "調べました"))

    def test_mcp_server_info_version_matches_the_version_file(self):
        version = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(mcp_http.SERVER_INFO["version"], version)

    def test_mcp_tools(self):
        names = [f["name"] for f in controls.FUNCTIONS]
        for n in ("task_list", "task_add", "task_update", "task_remove"):
            self.assertIn(n, names)
        out = mcp_http.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "task_add", "arguments": {"title": "MCP から"}}})
        self.assertFalse(out["result"]["isError"])
        self.assertEqual(controls.dispatch("task_list", {})["tasks"][0]["by"], "mcp")


class EmptyRunTest(unittest.TestCase):
    def test_run_without_answer_is_failed_with_reason(self):
        path = Path(tempfile.mkdtemp()) / "t.json"
        t = tasks.add("調べる", path=path)
        tasks.update(t["id"], path=path, status="doing", run_id="r")
        run = mock.Mock(status="done", events=[{"type": "error", "text": "コンテキスト長を超えました"}])
        run.final_texts.return_value = []
        tasks.sync({"r": run}, path=path)
        row = tasks.listing(path=path)[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("コンテキスト長", row["result"])


class NightAndTroubleTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "tasks.json"
        self.patch = mock.patch.object(tasks, "TASKS_PATH", self.path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_kind_decides_role_and_night_split(self):
        dev = tasks.add("夜にビルドを直す", kind="開発", night=True)
        doc = tasks.add("月次の資料", kind="資料")
        self.assertEqual((dev["role"], doc["role"]), ("builder", "cmo"))
        self.assertEqual(tasks.next_todo()["id"], doc["id"])
        self.assertEqual(tasks.next_todo(night=True)["id"], dev["id"])
        self.assertIn("docs/", tasks.instruction_for(doc))

    def test_trouble_is_urgent_day_and_night(self):
        self.assertIsNone(tasks.urgent())
        t = tasks.add("落ちた", kind="トラブル", priority=1)
        self.assertEqual(tasks.urgent()["id"], t["id"])
        self.assertEqual(tasks.next_todo(night=True)["id"], t["id"])


class WrongTypeTest(unittest.TestCase):
    """帳簿に型の違う値を入れさせない。前に入ってしまった値でも、一覧と勤務を止めない（B-030）。"""

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "tasks.json"
        self.patch = mock.patch.object(tasks, "TASKS_PATH", self.path)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_text_priority_from_mcp_becomes_a_number(self):
        """MCP の task_update が優先度を文字で渡しても、数で保存され、一覧と次の仕事が出る。"""
        a, b = tasks.add("先の仕事"), tasks.add("後の仕事")
        self.assertNotIn("error", controls.dispatch("task_update", {"id": b["id"], "priority": "1"}))
        self.assertEqual([(r["id"], r["priority"]) for r in tasks.listing()], [(b["id"], 1), (a["id"], 2)])
        self.assertEqual(tasks.next_todo()["id"], b["id"])

    def test_values_that_cannot_be_fixed_are_refused_with_a_reason(self):
        """数や文字に直せない値は、日本語の理由で断り、帳簿を変えない。足すときも変えるときも同じ。"""
        t = tasks.add("仕事")
        before = self.path.read_bytes()
        for bad in ({"priority": "急ぎ"}, {"priority": [1]}, {"priority": True}, {"priority": float("inf")},
                    {"title": {"a": 1}}, {"title": " "}, {"note": ["x"]}):
            with self.subTest(bad=bad):
                self.assertIn("error", controls.dispatch("task_update", {"id": t["id"], **bad}))
                self.assertIn("error", controls.dispatch("task_add", {"title": "別の仕事", **bad}))
        self.assertEqual(self.path.read_bytes(), before)

    def test_broken_rows_already_in_the_ledger_do_not_stop_the_list(self):
        """前の版が書いた壊れた行があっても、一覧が出て、その行を消せる。"""
        good = {"id": "g", "title": "良い", "role": "ceo", "status": "todo", "priority": 2, "created": "2026-01-01"}
        self.path.write_text(json.dumps([
            good, {**good, "id": "p", "priority": "1"}, {**good, "id": "q", "priority": "急ぎ"},
            {**good, "id": "s", "status": ["todo"]}, {**good, "id": "c", "created": None, "title": 5},
            {"title": "欄が無い"}, None]), encoding="utf-8")
        rows = tasks.listing()
        self.assertEqual(len(rows), 6)
        self.assertEqual(tasks.next_todo()["id"], "p")
        for r in rows:
            tasks.instruction_for(r)
            self.assertNotIn("error", tasks.remove(r["id"]))
        self.assertEqual(tasks.listing(), [])

    def test_api_answers_400_with_a_reason(self):
        """/api/tasks は、入力の誤りを 500 でも成功でもなく、400 と理由の文で返す。"""
        from fastapi.testclient import TestClient  # noqa: PLC0415
        from company import server  # noqa: PLC0415
        client = TestClient(server.app, base_url="http://127.0.0.1", raise_server_exceptions=False)
        t = client.post("/api/tasks", json={"title": "仕事", "priority": "3"}).json()
        self.assertEqual(t["priority"], 3)
        for url, body in (("/api/tasks", {"title": "x", "priority": "急ぎ"}), ("/api/tasks", {"title": ""}),
                          (f"/api/tasks/{t['id']}", {"priority": "急ぎ"})):
            r = client.post(url, json=body)
            self.assertEqual(r.status_code, 400, r.text)
            self.assertTrue(r.json()["error"])
        self.assertEqual(client.get("/api/tasks").status_code, 200)

    def test_unknown_role_is_refused_with_the_roles_that_exist(self):
        """無い役職は、使える役職を添えた理由で断る（MCP の足す・変える、API は 400）。"""
        from fastapi.testclient import TestClient  # noqa: PLC0415
        from company import server  # noqa: PLC0415
        t = tasks.add("仕事")
        for out in (controls.dispatch("task_add", {"title": "x", "role": "エンジニア"}),
                    controls.dispatch("task_update", {"id": t["id"], "role": "../agents/ceo"})):
            self.assertIn("builder", out["error"])
        client = TestClient(server.app, base_url="http://127.0.0.1")
        self.assertEqual(client.post("/api/tasks", json={"title": "x", "role": "エンジニア"}).status_code, 400)
        self.assertEqual(client.post(f"/api/tasks/{t['id']}", json={"role": "エンジニア"}).status_code, 400)
        self.assertEqual([r["role"] for r in tasks.listing()], ["ceo"])

    def test_internal_callers_fall_back_to_the_default_role(self):
        """監視や外のタスク管理が、無い役職で積んだときは、仕事を捨てずに種類の既定の担当に回す。"""
        self.assertEqual(tasks.add("落ちた", role="いない人", kind="トラブル")["role"], "ops")


class TemporaryFailureTest(unittest.TestCase):
    def test_messages_of_the_real_providers_are_told_apart(self):
        """本物の providers と local_llm が出す文で、やり直す失敗と、やり直しても同じ失敗を見分ける。"""
        from company import local_llm, providers  # noqa: PLC0415
        texts = []
        for settings in ({"provider": "builtin", "model": ""}, {"provider": "openai_compatible", "model": ""}):
            with self.assertRaises(providers.ProviderError) as e:
                providers.make_provider(settings)
            texts.append(str(e.exception))
        with self.assertRaises(providers.ProviderError) as e:
            local_llm.BuiltinProvider("no-such-model").complete("", [], [], 0)
        texts.append(str(e.exception))
        with self.assertRaises(providers.ProviderError) as e:
            providers.check_connect("http://127.0.0.1:8930", 1)
        texts.append(str(e.exception))
        texts += [str(providers.http_error("http://x", code, "")) for code in (401, 429, 503, 504)]
        for text in texts:
            self.assertTrue(tasks.is_temporary(text), text)
        for text in (str(providers.http_error("http://x", 400, "bad")), str(providers.http_error("http://x", 413, "")),
                     "コンテキスト長（8192）を超えました。", ""):
            self.assertFalse(tasks.is_temporary(text), text)


if __name__ == "__main__":
    unittest.main()
