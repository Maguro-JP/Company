"""タスクの帳簿: 積む、並べる、変える、消す、ランが終わったら完了にする、MCP から触れる。"""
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


if __name__ == "__main__":
    unittest.main()
