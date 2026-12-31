"""実行の結末（Run.status）が、本当に起きたことと合っているかを確かめる試験。

done は「最後まで終わり、答えがある」ときだけ。途中で落ちた・打ち切られた・空だった実行が done になると、
やっていない仕事のタスクが完了になり、外の GitHub の Issue まで閉じてしまう。
偽の LLM サーバーに本物のプロバイダと本物の _execute を向けて、最後のタスクの帳簿まで通す。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import config as config_module  # noqa: E402
from company import loop, runner, task_links, tasks  # noqa: E402
from company import tools as toolkit  # noqa: E402
from tests.test_loop import FakeLLM  # noqa: E402

LOOK = ("list_files", {})


class OutcomeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for target, name, value in (
            (toolkit, "ROOT", self.dir),
            (runner, "SETTINGS_PATH", self.dir / "settings.json"),
            (runner, "RUNS_DIR", self.dir / "runs"),
            (runner, "DECISIONS_DIR", self.dir / "decisions"),
            (config_module, "RUNS_PATH", self.dir / "runs.csv"),
            (tasks, "TASKS_PATH", self.dir / "tasks.json"),
        ):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def execute(self, script, roles=("ceo",), kind="role", **settings):
        """台本の通りに答える相手で、_execute を最後まで回す（スレッドにせず、その場で終わりまで待つ）。"""
        llm = FakeLLM(script)
        self.addCleanup(llm.close)
        runner.save_settings({"provider": "openai_compatible", "base_url": llm.url, "model": "fake", **settings})
        run = runner.Run(id="r1", kind=kind, target="t", started_at="2026-01-01T00:00:00")
        runner._execute(run, list(roles), "build", "調べて")
        self.llm = llm
        return run

    def sync_task(self, run):
        """外（GitHub）から来た仕事をその実行に割り当てて帳簿を進める。帳簿の行と、向こうを閉じに行った回数を返す。"""
        row = tasks.add("外から来た仕事")
        tasks.update(row["id"], status="doing", run_id=run.id, source="link1", ext_id="5")
        with mock.patch.object(task_links, "push_done") as push:
            tasks.sync({run.id: run})
        return next(r for r in tasks.listing() if r["id"] == row["id"]), push.call_count


class FailedMidwayTest(OutcomeCase):
    """core-5: 前置きだけで落ちた実行と、空の答えの実行を完了にしない。"""

    def test_error_after_narration_is_error_and_narration_is_not_the_result(self):
        """前置きと道具のあとで相手が断ったら error。前置きは画面の出来事には残し、成果には入れない。"""
        # 400 は、やり直しても直らない失敗。鍵の誤り（401）や混雑は、帳簿が時間を置いてやり直すので、ここでは使わない
        run = self.execute([{"text": "まず読みます。", "tool": LOOK}, {"status": 400, "body": {"error": "no"}}])
        self.assertEqual(run.status, "error")
        self.assertEqual(run.final_texts(), [])
        self.assertIn("まず読みます。", [e["text"] for e in run.events if e["type"] == "text"])
        row, pushed = self.sync_task(run)
        self.assertEqual((row["status"], pushed), ("failed", 0))
        self.assertNotIn("まず読みます", row["result"])

    def test_cycle_failing_midway_writes_no_record(self):
        """サイクルの途中で落ちたら、前置きを意思決定記録に残さず、次の役職にも進まない。"""
        run = self.execute([{"text": "まず読みます。", "tool": LOOK}, {"status": 401, "body": {"error": "no"}},
                            {"text": "builder の答え"}], roles=("ceo", "builder"), kind="cycle")
        self.assertEqual(run.status, "error")
        self.assertFalse((self.dir / "decisions").exists())
        self.assertEqual(len(self.llm.requests), 2)

    def test_empty_answer_is_asked_once_more_then_error(self):
        """空の返事は 1 回だけ言い直させ、それでも空なら error。"""
        run = self.execute([{"text": ""}, {"text": None}, {"text": "3 回目は聞かない"}])
        self.assertEqual(run.status, "error")
        self.assertEqual(len(self.llm.requests), 2)

    def test_answer_after_an_empty_reply_is_done(self):
        """言い直して答えが来たら done。"""
        run = self.execute([{"text": ""}, {"text": "答えです"}])
        self.assertEqual((run.status, run.final_texts()[0]["text"]), ("done", "答えです"))

    def test_error_body_with_http_200_is_error(self):
        """HTTP 200 で本文が {"error": ...} の返事を、空の答えではなく相手の失敗として扱い、理由を出す。"""
        run = self.execute([{"status": 200, "body": {"error": {"message": "no such engine"}}}])
        self.assertEqual(run.status, "error")
        self.assertTrue(any("no such engine" in e["text"] for e in run.events if e["type"] == "error"))


class CutOffTest(OutcomeCase):
    """life-3: 打ち切られた実行を完了にせず、外の仕事を閉じに行かない。書けた文は結果に残す。"""

    def assert_not_closed(self, run, reason):
        ends = [e["reason"] for e in run.events if e["type"] == "role_end"]
        self.assertEqual(ends, [reason])
        row, pushed = self.sync_task(run)
        self.assertEqual((run.status, row["status"], pushed), ("error", "failed", 0))
        return row

    def test_turn_limit_keeps_the_text_but_is_not_done(self):
        """ターン上限。前置きがあっても最後の答えを書かせ、その文は残すが、完了にはしない。"""
        run = self.execute([{"text": "まず確認します。", "tool": LOOK}, {"text": "途中までの答えです。"}], max_turns=1)
        row = self.assert_not_closed(run, "max_turns")
        self.assertEqual(row["result"], "途中までの答えです。")
        self.assertTrue(any("ターン上限" in e["text"] for e in run.events if e["type"] == "error"))

    def test_token_budget_is_not_done(self):
        """トークン上限（偽サーバーは 1 ターン 15）。道具の途中で止まったら完了にせず、理由を結果に出す。"""
        run = self.execute([{"text": "まず確認します。", "tool": LOOK}], max_tokens_per_run=10)
        row = self.assert_not_closed(run, "budget")
        self.assertIn("トークン上限", row["result"])

    def test_error_midway_is_not_done(self):
        """途中の失敗（やり直しても直らない物）。"""
        run = self.execute([{"text": "まず確認します。", "tool": LOOK}, {"status": 400, "body": {"error": "no"}}])
        self.assert_not_closed(run, "error")

    def test_answer_that_crosses_the_budget_is_done(self):
        """答えまで書き終えたターンで上限を超えただけなら、終わった仕事なので完了にして向こうも閉じる。"""
        run = self.execute([{"text": "答えです。"}], max_tokens_per_run=10)
        row, pushed = self.sync_task(run)
        self.assertEqual((run.status, row["status"], pushed), ("done", "done", 1))


class TransientTest(OutcomeCase):
    """core-6: 一時の失敗 1 回で、サイクルを丸ごと落とさない。"""

    def test_one_503_does_not_end_the_cycle(self):
        """ceo の 1 回の 503 をやり直して、builder まで回り、記録が残る。"""
        with mock.patch.object(loop, "_wait", lambda stop, seconds: False, create=True):
            run = self.execute([{"status": 503, "body": {"error": "busy"}}, {"text": "ceo の答え"}, {"text": "builder の答え"}],
                               roles=("ceo", "builder"), kind="cycle")
        self.assertEqual(run.status, "done")
        self.assertEqual([r["text"] for r in run.final_texts()], ["ceo の答え", "builder の答え"])
        self.assertEqual(len(list((self.dir / "decisions").glob("*.md"))), 1)


if __name__ == "__main__":
    unittest.main()
