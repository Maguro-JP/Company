"""人のように働く一日の順番: 出社前は何もせず、朝会、採用された案、案探し、作る仕事、退社。"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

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


class CadenceTest(unittest.TestCase):
    """tick の開始時刻がずれても、15 分おきの外部同期と 5 分おきの監視が飛ばないこと。

    本物のループは tick の後に 60 秒休むので、tick 本体に時間がかかると開始時刻は少しずつずれる。
    旧実装は「分の剰り」で判定していたため、tick がその分に来ない回は丸ごと飛んだ（報告書 #12 の再現）。
    ここでは本体に 5 秒かかる想定で開始時刻を 65 秒ずつずらして tick を回す。"""

    def test_cadence_survives_tick_drift(self):
        now = [datetime(2026, 11, 30, 10, 14, 58)]
        w = workday.Workday(clock=lambda: now[0])
        syncs: list[datetime] = []
        checks: list[datetime] = []
        with mock.patch.object(workday.task_links, "sync_all", lambda: syncs.append(now[0])), \
             mock.patch.object(workday.monitor, "check_all", lambda: checks.append(now[0]) or []), \
             mock.patch.object(workday.tasks, "sync", lambda reg: None), \
             mock.patch.object(workday.guard, "patrol", lambda now: {"findings": []}), \
             mock.patch.object(workday, "_adopted", lambda: []), \
             mock.patch.object(workday, "next_job", lambda *a, **k: None):
            for i in range(29):
                w.tick()
                if i == 9:
                    first_syncs, first_checks = len(syncs), len(checks)
                now[0] += timedelta(seconds=65)
        # 最初の 10 回（約 10 分）で、同期が最低 1 回・監視が最低 2 回は走っている
        # 旧実装では同期 0 回・監視 1 回で、10:15 の同期が丸ごと飛んでいた
        self.assertGreaterEqual(first_syncs, 1)
        self.assertGreaterEqual(first_checks, 2)
        # 全体（約 30 分）でも間隔どおりに走り、間隔より多くは走らない
        self.assertEqual(len(syncs), 3)
        self.assertEqual(len(checks), 6)


if __name__ == "__main__":
    unittest.main()
