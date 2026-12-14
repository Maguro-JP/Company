"""外のタスク管理: Todoist と GitHub Issues から取り込み、二重に積まず、終えたら向こうでも閉じる。MCP は相手として足す。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from company import partners, task_links, tasks  # noqa: E402


class FakeHttp:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        for key, val in self.replies.items():
            if key in url:
                return val
        return None


class TaskLinksTest(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(tasks, "TASKS_PATH", d / "tasks.json"),
                        mock.patch.object(task_links, "LINKS_PATH", d / "links.json"),
                        mock.patch.object(partners, "PARTNERS_FILE", d / "partners.json")]
        for p in self.patches:
            p.start()
        self.dir = d

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_todoist_pull_dedup_and_close(self):
        link = task_links.add("todoist", token="tok")
        self.assertNotIn("token", link)
        http = FakeHttp({"/api/v1/tasks?": {"results": [
            {"id": "A1", "content": "請求書を送る", "description": "", "priority": 4},
            {"id": "B2", "content": "棚を片付ける", "description": "メモ", "priority": 1}], "next_cursor": None}})
        raw = task_links._load()[0]
        self.assertEqual(task_links.pull(raw, http)["added"], 2)
        self.assertEqual(task_links.pull(raw, http)["added"], 0)
        rows = tasks.listing()
        self.assertEqual(rows[0]["title"], "請求書を送る")
        self.assertEqual(rows[0]["priority"], 1)
        self.assertEqual(http.calls[0][2]["Authorization"], "Bearer tok")
        done = {**rows[0], "status": "done"}
        self.assertEqual(task_links.push_done(done, http), "closed")
        self.assertEqual(http.calls[-1][:2], ("POST", "https://api.todoist.com/api/v1/tasks/A1/close"))

    def test_github_issues_skip_pull_requests_and_close_with_comment(self):
        self.assertIn("error", task_links.add("github", target="no-slash"))
        task_links.add("github", token="t", target="o/r")
        http = FakeHttp({"/issues?state=open": [
            {"number": 5, "title": "落ちる", "body": "手順", "labels": [{"name": "bug"}]},
            {"number": 6, "title": "PR", "pull_request": {}}]})
        raw = task_links._load()[0]
        self.assertEqual(task_links.pull(raw, http)["added"], 1)
        row = {**tasks.listing()[0], "result": "直しました"}
        task_links.push_done(row, http)
        methods = [(c[0], c[1].rsplit("/", 2)[-2:]) for c in http.calls[1:]]
        self.assertEqual(methods, [("POST", ["5", "comments"]), ("PATCH", ["issues", "5"])])
        self.assertEqual(json.loads(http.calls[-1][3]), {"state": "closed"})

    def test_mcp_service_becomes_partner_and_is_removed(self):
        self.assertIn("error", task_links.add("mcp", target="ftp://x"))
        link = task_links.add("mcp", token="k", target="https://mcp.example.test/mcp", name="Linear")
        extra = json.loads((self.dir / "partners.json").read_text(encoding="utf-8"))
        self.assertEqual(extra[0]["mcp"]["headers"]["Authorization"], "Bearer k")
        task_links.remove(link["id"])
        self.assertEqual(json.loads((self.dir / "partners.json").read_text(encoding="utf-8")), [])

    def test_sync_leaves_a_damaged_ledger_untouched(self):
        task_links.add("todoist", token="tok")
        damaged = b'[{"id":"saved"},'
        tasks.TASKS_PATH.write_bytes(damaged)
        http = FakeHttp({})
        out = task_links.sync_all(http)
        self.assertIn("帳簿", out[0]["error"])
        self.assertEqual(tasks.TASKS_PATH.read_bytes(), damaged)
        self.assertEqual(http.calls, [])

    def test_sync_all_records_failure_without_raising(self):
        task_links.add("todoist", token="bad")

        def boom(*a):
            raise RuntimeError("HTTP 401")
        out = task_links.sync_all(boom)
        self.assertIn("error", out[0])
        self.assertIn("失敗", task_links.listing()[0]["last"])

    def test_sync_all_keeps_link_added_during_network(self):
        task_links.add("todoist", token="tok")

        def http(*a):
            task_links.add("github", target="o/r")  # 同期の通信中に足されたリンク
            return {"results": [], "next_cursor": None}
        task_links.sync_all(http)
        kinds = [r["kind"] for r in task_links.listing()]
        self.assertEqual(sorted(kinds), ["github", "todoist"])
        self.assertIn("取り込み", task_links.listing()[0]["last"])


if __name__ == "__main__":
    unittest.main()
