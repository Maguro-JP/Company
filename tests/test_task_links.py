"""外のタスク管理: Todoist と GitHub Issues から取り込み、二重に積まず、終えたら向こうでも閉じる。MCP は相手として足す。"""
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from company import janitor, partners, task_links, tasks  # noqa: E402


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


class TaskLinksBase(unittest.TestCase):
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


class TaskLinksTest(TaskLinksBase):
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

    def test_a_task_without_a_title_does_not_stop_the_rest(self):
        task_links.add("github", token="t", target="o/r")
        rows = [{"number": 1, "title": "先"}, {"number": 2, "title": "  "}, {"number": 3, "title": "後"}]
        got = task_links.sync_all(http=lambda *a: rows)[0]
        self.assertEqual(got.get("added"), 3, got)
        self.assertEqual([t["title"] for t in tasks.listing()], ["先", "（題の無い仕事 2）", "後"])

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


class Github:
    """開いている Issue の番号を返し、書き戻しを覚える偽の GitHub。"""

    def __init__(self, *numbers):
        self.open = list(numbers)
        self.down = False      # 書き戻しだけを失敗させる
        self.sent = []

    def __call__(self, method, url, headers, body):
        if method == "GET":
            page = int((url.split("&page=") + ["1"])[1])
            return [{"number": n, "title": f"仕事{n}"} for n in self.open[(page - 1) * 100:page * 100]]
        self.sent.append((method, url.rsplit("/", 1)[-1]))
        if self.down and method == "PATCH":
            raise RuntimeError("HTTP 503")
        if method == "PATCH":
            self.open.remove(int(url.rsplit("/", 1)[-1]))
        return None


class BrokenFileTest(TaskLinksBase):
    """読めない設定ファイルを空とみなして上書きしない（B-041）。"""

    def test_damaged_links_file_is_left_untouched(self):
        link = task_links.add("todoist", token="tok")
        damaged = task_links.LINKS_PATH.read_bytes().rstrip()[:-1] + b",]"
        task_links.LINKS_PATH.write_bytes(damaged)
        self.assertIn("error", task_links.add("github", target="o/r"))
        self.assertIn("error", task_links.remove(link["id"]))
        self.assertIn("error", task_links.sync_all(Github())[0])
        self.assertEqual(task_links.LINKS_PATH.read_bytes(), damaged)

    def test_links_file_damaged_during_sync_is_left_untouched(self):
        task_links.add("github", token="t", target="o/r")
        damaged = task_links.LINKS_PATH.read_bytes() + b","

        def http(*a):
            task_links.LINKS_PATH.write_bytes(damaged)
            return []
        self.assertIn("error", task_links.sync_all(http)[-1])
        self.assertEqual(task_links.LINKS_PATH.read_bytes(), damaged)

    def test_damaged_partners_file_is_left_untouched(self):
        link = task_links.add("mcp", token="k", target="https://mcp.example.test/mcp")
        links = task_links.LINKS_PATH.read_bytes()
        damaged = partners.PARTNERS_FILE.read_bytes().rstrip()[:-1] + b",]"
        partners.PARTNERS_FILE.write_bytes(damaged)
        self.assertIn("error", task_links.add("mcp", target="https://other.example.test/mcp"))
        self.assertIn("error", task_links.remove(link["id"]))
        self.assertEqual(partners.PARTNERS_FILE.read_bytes(), damaged)
        self.assertEqual(task_links.LINKS_PATH.read_bytes(), links)   # 片方だけ書き換えない


class SyncTest(TaskLinksBase):
    """同期を重ねても、消した・終えた・向こうで閉じた仕事をやり直さない（B-041）。"""

    def connect(self, token="t"):
        task_links.add("github", token=token, target="o/r")

    def sync(self, http):
        out = task_links.sync_all(http)[0]
        self.assertNotIn("error", out)
        return out

    def states(self):
        return sorted((r["ext_id"], r["status"]) for r in tasks.listing())

    def finish(self, http, row, result="直しました"):
        """本物と同じ入口（tasks.update）から完了にし、書き戻しだけを偽の GitHub に向ける。"""
        real = task_links.push_done
        with mock.patch.object(task_links, "push_done", lambda r: real(r, http)):
            tasks.update(row["id"], status="done", result=result)

    def test_removed_task_does_not_come_back(self):
        self.connect()
        http = Github(1, 2)
        self.sync(http)
        tasks.remove(next(r["id"] for r in tasks.listing() if r["ext_id"] == "1"))
        self.sync(http)
        self.assertEqual(self.states(), [("2", "todo")])

    def test_done_task_swept_by_janitor_does_not_come_back(self):
        self.connect(token="")      # トークンが無いので、向こうは開いたまま
        http = Github(1)
        self.sync(http)
        self.finish(http, tasks.listing()[0])
        with mock.patch.object(tasks, "_now", return_value="2000-01-01T00:00:00"):
            tasks.update(tasks.listing()[0]["id"], result="古い")
        janitor.sweep(data_dir=self.dir, now=datetime.now() + timedelta(days=1))
        self.assertEqual(tasks.listing(), [])
        self.sync(http)
        self.assertEqual(tasks.listing(), [])

    def test_task_closed_over_there_is_closed_here_without_writing_back(self):
        self.connect()
        http = Github(1, 2)
        self.sync(http)
        http.open.remove(1)
        self.sync(http)
        self.assertEqual(self.states(), [("1", "done"), ("2", "todo")])
        self.assertEqual(http.sent, [])

    def test_reopened_task_is_taken_again(self):
        self.connect()
        http = Github(1)
        self.sync(http)
        http.open = []
        self.sync(http)
        http.open = [1]
        self.sync(http)
        self.assertEqual(self.states(), [("1", "done"), ("1", "todo")])

    def test_task_the_owner_restarted_here_is_not_closed(self):
        self.connect()
        http = Github(1)
        self.sync(http)
        self.finish(http, tasks.listing()[0])
        tasks.update(tasks.listing()[0]["id"], status="todo")
        self.sync(http)
        self.sync(http)
        self.assertEqual(self.states(), [("1", "todo")])

    def test_failed_write_back_is_retried_without_a_second_comment(self):
        self.connect()
        http = Github(1)
        self.sync(http)
        http.down = True
        self.finish(http, tasks.listing()[0])
        self.assertEqual(self.sync(http)["unsent"], 1)
        http.down = False
        self.assertEqual(self.sync(http)["unsent"], 0)
        self.assertEqual(http.open, [])
        self.assertEqual([m for m, _ in http.sent], ["POST", "PATCH", "PATCH", "PATCH"])
        self.sync(http)
        self.assertEqual(self.states(), [("1", "done")])

    def test_two_syncs_at_once_add_each_task_once(self):
        self.connect()
        http = Github(1)

        def slow(*a):
            rows = http(*a)
            time.sleep(0.1)
            return rows
        threads = [threading.Thread(target=task_links.sync_all, args=(slow,)) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.states(), [("1", "todo")])

    def test_tasks_from_before_this_version_are_known(self):
        self.connect()
        row = tasks.add("前の版が取り込んだ仕事")
        tasks.update(row["id"], source=task_links._load()[0]["id"], ext_id="1")
        self.assertEqual(self.sync(Github(1))["added"], 0)
        self.sync(Github())
        self.assertEqual(self.states(), [("1", "done")])

    def test_github_reads_past_the_first_page(self):
        self.connect()
        self.assertEqual(self.sync(Github(*range(1, 251)))["added"], 250)

    def test_a_cut_list_closes_nothing_and_says_so(self):
        self.connect()
        self.sync(Github(999))
        with mock.patch.object(task_links, "MAX_PAGES", 1):
            self.sync(Github(*range(1, 151)))
        self.assertIn(("999", "todo"), self.states())
        self.assertIn("途中まで", task_links.listing()[0]["last"])

    def test_task_missed_between_pages_is_closed_only_after_two_syncs(self):
        """読んでいる間に 1 件閉じると次のページがずれ、開いている仕事が 1 回だけ一覧から漏れることがある。"""
        self.connect()
        self.sync(Github(*range(1, 151)))
        missed = Github(*(n for n in range(1, 151) if n != 101))
        self.sync(missed)
        self.assertIn(("101", "todo"), self.states())
        self.sync(missed)
        self.assertIn(("101", "done"), self.states())

    def test_unexpected_answer_closes_nothing(self):
        self.connect()
        self.sync(Github(1))
        self.assertIn("error", task_links.sync_all(lambda *a: {"message": "保守中"})[0])
        self.assertEqual(self.states(), [("1", "todo")])


if __name__ == "__main__":
    unittest.main()
