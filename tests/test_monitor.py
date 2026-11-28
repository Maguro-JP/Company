"""監視: 落ちたら一度だけ急ぎのトラブル対応を積み、戻ったら復旧の確認を積む。勤務は休憩中でもトラブルを先に拾う。"""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from company import monitor, tasks, workday  # noqa: E402


class MonitorTest(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(tasks, "TASKS_PATH", d / "t.json"),
                        mock.patch.object(monitor, "WATCHES_PATH", d / "w.json")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_down_once_then_recover(self):
        self.assertIn("error", monitor.add("なにか"))
        monitor.add("https://example.test/health", "本番")
        state = {"ok": True}
        probe = lambda row: (state["ok"], "HTTP 200" if state["ok"] else "HTTP 503")  # noqa: E731
        monitor.check_all(probe)
        self.assertEqual(tasks.listing(), [])
        state["ok"] = False
        self.assertEqual(len(monitor.check_all(probe)), 1)
        monitor.check_all(probe)  # 落ちたままでは積み増さない
        rows = tasks.listing()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["role"], rows[0]["priority"]), ("トラブル", "ops", 1))
        self.assertIn("HTTP 503", rows[0]["note"])
        state["ok"] = True
        monitor.check_all(probe)
        self.assertEqual(len(tasks.listing()), 2)

    def test_trouble_jumps_rest_and_night(self):
        day = workday.Day()
        now = datetime(2026, 11, 30, 10)
        day.reset(now.date().isoformat())
        day.rest_until = now + timedelta(minutes=20)
        u = {"id": "u", "title": "落ちた", "role": "ops"}
        self.assertEqual(workday.next_job(now, day, [], False, urgent=u)["id"], "u")
        self.assertEqual(workday.next_job(datetime(2026, 11, 30, 3), day, [], False, urgent=u)["id"], "u")
        self.assertIsNone(workday.next_job(now, day, [], True, urgent=u))  # 手が空くまで待つ


if __name__ == "__main__":
    unittest.main()
