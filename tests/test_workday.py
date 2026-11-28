"""人のように働く一日の順番: 出社前は何もせず、朝会、採用された案、案探し、作る仕事、退社。"""
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from company import workday  # noqa: E402


def at(h, m=0):
    return datetime(2026, 11, 30, h, m)


class NextJobTest(unittest.TestCase):
    def test_order_of_a_day(self):
        day = workday.Day()
        self.assertIsNone(workday.next_job(at(8), day, [], False, night_enabled=False))
        self.assertEqual(day.state, "出社前")
        job = workday.next_job(at(9), day, [], False)
        self.assertEqual(job["target"], "review")
        day.morning_done = True
        job = workday.next_job(at(10), day, [{"id": "a", "text": "案", "role": "cfo"}], False)
        self.assertEqual((job["kind"], job["target"]), ("idea", "cfo"))
        job = workday.next_job(at(10), day, [], False, {"id": "t", "title": "タスク", "role": "ops"})
        self.assertEqual((job["kind"], job["target"]), ("task", "ops"))
        self.assertEqual(workday.next_job(at(10), day, [], False)["kind"], "ideas")
        day.ideas_done = True
        self.assertEqual(workday.next_job(at(11), day, [], False)["target"], "build")
        self.assertIsNone(workday.next_job(at(18), day, [], False, night_enabled=False))
        self.assertIn("退社しました", day.state)

    def test_night_shift_takes_over(self):
        day = workday.Day()
        night_task = {"id": "n", "title": "落ちるテストを直す", "role": "builder"}
        job = workday.next_job(at(20), day, [], False, night_todo=night_task)
        self.assertEqual((job["kind"], job["target"], job["night"]), ("task", "builder", True))
        for _ in range(workday.NIGHT_BUILDS):
            job = workday.next_job(at(22), day, [], False)
            self.assertEqual(job["target"], "build")
            day.night_builds += 1
        self.assertIsNone(workday.next_job(datetime(2026, 12, 1, 2), day, [], False))
        self.assertIn("見回り", day.state)  # 日付をまたいでも同じ夜として数える
        job = workday.next_job(datetime(2026, 12, 1, 20), day, [], False)
        self.assertEqual(job["target"], "build")  # 次の夜は数え直す

    def test_busy_and_rest_wait(self):
        day = workday.Day()
        self.assertIsNone(workday.next_job(at(10), day, [], True))
        day.reset("2026-11-30")
        day.rest_until = at(10, 30)
        self.assertIsNone(workday.next_job(at(10, 10), day, [], False))
        self.assertIn("休憩中", day.state)
        self.assertIsNotNone(workday.next_job(at(10, 31), day, [], False))

    def test_new_day_starts_with_morning_meeting(self):
        day = workday.Day()
        workday.next_job(at(9), day, [], False)
        day.morning_done = True
        job = workday.next_job(datetime(2026, 12, 1, 9), day, [], False)
        self.assertEqual(job["target"], "review")

    def test_disabled_does_nothing(self):
        w = workday.Workday(clock=lambda: at(10))
        w.enabled = False
        w.tick()
        self.assertIn("休業中", w.status()["state"])
        self.assertEqual(w.log, [])


if __name__ == "__main__":
    unittest.main()
