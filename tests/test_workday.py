"""人のように働く一日の順番: 出社前は何もせず、朝会、採用された案、案探し、作る仕事、退社。"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from company import server, workday  # noqa: E402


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

    def test_pressing_the_button_is_answered_before_the_next_round(self):
        """休業と出勤は、次の見回り（起動の直後は 10 分後）を待たずに state に出る。押しても表示が変わらないと、
        社員を止めたことに気づけない（B-047）。"""
        w = workday.Workday(clock=lambda: at(14))
        w.enabled = False
        self.assertIn("休業中", w.status()["state"])
        w.tick()
        w.enabled = True
        self.assertEqual(w.status()["state"], "まもなく出社します", "止めていた間の表示が、出勤に戻しても残っている")
        self.assertEqual(workday.Workday(clock=lambda: at(5)).status()["state"], "出社前")

    def test_status_names_the_running_run(self):
        """社員が自分で始めた実行を、画面が見つけられる（B-047）。"""
        w = workday.Workday(clock=lambda: at(10))
        reg = workday.runner.Registry()
        with mock.patch.object(workday.runner, "REGISTRY", reg):
            self.assertIsNone(w.status()["run_id"])
            run = reg.create("cycle", "review")
            self.assertEqual(w.status()["run_id"], run.id)
            run.status = "done"
            self.assertIsNone(w.status()["run_id"])


class RestartTest(unittest.TestCase):
    """画面で決めた休業と夜勤なしは、アプリを起動し直しても残る。残らないと、止めたはずの社員が勝手に出勤する（B-042）。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(workday.runner, "SETTINGS_PATH", Path(tmp.name) / "settings.json").start()
        mock.patch.object(workday.tasks, "TASKS_PATH", Path(tmp.name) / "tasks.json").start()
        mock.patch.object(workday.threading, "Thread").start()   # 常駐は回さない

    def boot(self):
        """アプリの起動と同じく、新しい勤務を作って始める。"""
        w = workday.Workday(clock=lambda: at(10))
        mock.patch.object(workday, "WORKDAY", w).start()
        w.start()
        return w

    def test_day_off_and_no_night_survive_a_restart(self):
        first = self.boot().status()
        self.assertEqual((first["enabled"], first["night_enabled"]), (True, True))   # 何も決めていなければ出勤する
        server.set_workday({"enabled": False})
        server.set_workday({"night_enabled": False})
        w = self.boot()
        got = w.status()
        self.assertEqual((got["enabled"], got["night_enabled"]), (False, False))
        self.assertIn("休業中", got["state"])   # 最初の見回り（10 分後）を待たずに見せる
        w.tick()
        self.assertEqual(w.log, [])
        server.set_workday({"enabled": True})
        got = self.boot().status()
        self.assertEqual((got["enabled"], got["night_enabled"]), (True, False))
        self.assertNotIn("休業中", got["state"])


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
             mock.patch.object(workday.tasks, "sync", lambda reg, now: None), \
             mock.patch.object(workday.guard, "patrol", lambda now: {"findings": []}), \
             mock.patch.object(workday, "_adopted", lambda: []), \
             mock.patch.object(workday.Workday, "_prepare_model", lambda self, now: None), \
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


class FakeRun:
    """runner.Run の代わり。終わり方だけを持つ。"""

    def __init__(self, run_id, target, status="done", text="できました", error=""):
        self.id, self.target, self.status = run_id, target, status
        self.events = [{"type": "error", "text": error}] if error else []
        self._texts = [{"role": target, "text": text}] if text and not error else []
        self.started_at = run_id

    def final_texts(self):
        return self._texts


class CompanyCase(unittest.TestCase):
    """仮の帳簿と時計で tick を回す土台。模型と回線には触らず、役職の実行だけを差し替える。"""

    settings = {"provider": "openai_compatible", "model": "m"}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.now = at(9)
        self.runs, self.started, self.ends = [], [], {}
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(workday.tasks, "TASKS_PATH", self.tmp / "tasks.json").start()
        mock.patch.object(workday.ideas, "IDEAS_PATH", self.tmp / "ideas.jsonl").start()
        mock.patch.object(workday.ideas, "generate", lambda *a, **k: []).start()
        mock.patch.object(workday.runner, "SETTINGS_PATH", self.tmp / "settings.json").start()
        mock.patch.object(workday.runner.REGISTRY, "all", lambda: list(self.runs)).start()
        mock.patch.object(workday.runner.REGISTRY, "get", lambda i: next((r for r in self.runs if r.id == i), None)).start()
        mock.patch.object(workday.runner, "start_role", self.start).start()
        mock.patch.object(workday.runner, "start_cycle", self.start).start()
        mock.patch.object(workday.task_links, "sync_all", lambda: []).start()
        mock.patch.object(workday.monitor, "check_all", lambda: []).start()
        mock.patch.object(workday.Workday, "_facility", lambda self, now: None).start()
        workday.runner.save_settings(self.settings)
        self.w = workday.Workday(clock=lambda: self.now)

    def start(self, target, instruction=None):
        run = FakeRun(f"r{len(self.runs)}", target, **self.ends.get(target, {}))
        self.runs.append(run)
        self.started.append((target, instruction or ""))
        return run

    def work(self, hours, step=31):
        end = self.now + timedelta(hours=hours)
        while self.now < end:
            self.w.tick()
            self.now += timedelta(minutes=step)

    def task(self, task_id):
        return next(r for r in workday.tasks.listing() if r["id"] == task_id)


class BrokenLedgerTest(CompanyCase):
    def test_workday_goes_on_with_a_text_priority_in_the_ledger(self):
        """優先度が文字の行が帳簿に残っていても、勤務は例外で止まらず、積まれた仕事を片付ける（B-030）。"""
        a, b = workday.tasks.add("一"), workday.tasks.add("二")
        path = workday.tasks.TASKS_PATH
        rows = json.loads(path.read_text(encoding="utf-8"))
        rows[1]["priority"] = "1"
        path.write_text(json.dumps(rows), encoding="utf-8")
        self.work(4)
        self.assertEqual([self.task(t["id"])["status"] for t in (a, b)], ["done", "done"])


class FakeDownloads:
    """local_llm.DOWNLOADS の代わり。本物のモデルは取りに行かず、頼まれた物と進み具合だけを持つ。"""

    def __init__(self):
        self.asked = []

    def status(self, model_id):
        d = next((d for d in self.asked if d.model_id == model_id and not d.finished), None)
        return d.as_dict() if d else None

    def start(self, model_id):
        self.asked.append(workday.local_llm.Download(model_id=model_id, total=100))
        return self.asked[-1]


class ModelReadyTest(CompanyCase):
    """AI のモデルが使えない間は仕事を始めず、最初の起動では自分でモデルを用意する（dist-5）。"""

    settings = {"provider": "builtin", "model": ""}
    MODEL = "qwen2.5-0.5b"

    def setUp(self):
        super().setUp()
        self.downloads = FakeDownloads()
        self.free = 10 ** 12
        mock.patch.object(workday.local_llm, "MODELS_DIR", self.tmp / "models").start()
        mock.patch.object(workday.local_llm, "DOWNLOADS", self.downloads).start()
        mock.patch.object(workday.local_llm, "recommended", lambda *a: self.MODEL).start()
        mock.patch.object(workday.shutil, "disk_usage", lambda path: mock.Mock(free=self.free)).start()

    def finish(self):
        workday.local_llm.model_path(self.MODEL).write_bytes(b"GGUF")
        self.downloads.asked[-1].finished = True

    def test_nothing_is_started_or_failed_while_the_model_is_missing(self):
        """モデルの無いまま 1 日回しても、タスクは未着手のままで、「始めました」も書かれず、理由が state に出る。"""
        t = workday.tasks.add("先に積んだ仕事")
        self.work(23)
        self.assertEqual(self.task(t["id"])["status"], "todo")
        self.assertEqual(self.started, [])
        self.assertNotIn("始めました", "".join(self.w.log))
        self.assertTrue(self.w.status()["state"].startswith("AI の準備待ち（"), self.w.status()["state"])

    def test_first_start_gets_the_recommended_model_and_then_works(self):
        """最初の起動では、勧めるモデルを 1 回だけ取り始め、取り終えたら設定に入れて、積まれた仕事を片付ける。"""
        t = workday.tasks.add("先に積んだ仕事")
        self.w.tick()
        self.downloads.asked[0].done = 34
        self.now += timedelta(minutes=1)
        self.w.tick()
        self.assertEqual([d.model_id for d in self.downloads.asked], [self.MODEL])
        self.assertIn("34%", self.w.status()["state"])
        self.finish()
        self.work(4)
        self.assertEqual(workday.runner.load_settings()["model"], self.MODEL)
        self.assertEqual(self.task(t["id"])["status"], "done")
        self.assertEqual(len(self.downloads.asked), 1)

    def test_state_tells_the_wait_before_the_first_round(self):
        """起動してから最初の見回りまでの間も、「出社前」ではなく、AI を待っていて自動で用意することを出す。"""
        with mock.patch.object(workday.threading, "Thread"):
            self.w.start()
        self.assertRegex(self.w.status()["state"], "^AI の準備待ち（まもなく")

    def test_small_disk_is_told_and_nothing_is_fetched(self):
        """空きがモデルの大きさの 2 倍より少ないときは、取らずに、空きが足りないことを state に出す。"""
        self.free = 491400032 * 2 - 1
        self.w.tick()
        self.assertEqual(self.downloads.asked, [])
        self.assertRegex(self.w.status()["state"], "^AI の準備待ち（.*空き")

    def test_failed_download_is_told_and_tried_again_later(self):
        """取るのに失敗したら、理由を出して待ち、すぐには繰り返さず、時間を置いて取り直す。"""
        self.w.tick()
        self.downloads.asked[0].error, self.downloads.asked[0].finished = "回線が切れました", True
        for _ in range(3):
            self.now += timedelta(minutes=1)
            self.w.tick()
        self.assertEqual(len(self.downloads.asked), 1)
        self.assertIn("回線が切れました", self.w.status()["state"])
        self.now += timedelta(minutes=workday.MODEL_RETRY_MINUTES)
        self.w.tick()
        self.assertEqual(len(self.downloads.asked), 2)

    def test_owner_choice_wins_over_the_automatic_model(self):
        """取っている間にオーナーが別の AI を選んだら、取り終えても設定を書き換えず、選んだ AI で働く。"""
        self.w.tick()
        workday.runner.save_settings({"provider": "openai_compatible", "model": "mine"})
        self.finish()
        self.work(1)
        saved = workday.runner.load_settings()
        self.assertEqual((saved["provider"], saved["model"]), ("openai_compatible", "mine"))
        self.assertTrue(self.started)

    def test_already_taken_model_is_not_fetched_again(self):
        """モデルを既に取り込んでいる機械では、別のモデルを勝手に取らない。"""
        (self.tmp / "models").mkdir()
        (self.tmp / "models" / "own.gguf").write_bytes(b"GGUF")
        self.w.tick()
        self.assertEqual(self.downloads.asked, [])
        self.assertTrue(self.w.status()["state"].startswith("AI の準備待ち（"))

    def test_role_with_its_own_ai_keeps_working(self):
        """全体のモデルが空でも、自分の AI を選んである役職の仕事は進み、モデルも勝手に取らない。"""
        workday.runner.save_settings({"roles": {"builder": {"provider": "openai_compatible", "model": "m"}}})
        mine, other = workday.tasks.add("作る", role="builder"), workday.tasks.add("決める", role="ceo")
        self.work(4)
        self.assertEqual((self.task(mine["id"])["status"], self.task(other["id"])["status"]), ("done", "todo"))
        self.assertEqual(self.downloads.asked, [])


class CannotStartTest(CompanyCase):
    """無い役職の仕事 1 件が、ほかの仕事を止めない（surface-4）。"""

    def test_task_of_a_missing_role_fails_with_a_reason_and_the_next_one_goes(self):
        """前の版が帳簿に入れた「無い役職」の仕事が先頭にあっても、理由を付けて失敗にし、次の仕事を片付ける。"""
        bad, good = workday.tasks.add("始められない", priority=1), workday.tasks.add("できる")
        path = workday.tasks.TASKS_PATH
        path.write_text(path.read_text(encoding="utf-8").replace('"role": "ceo"', '"role": "エンジニア"', 1), encoding="utf-8")
        self.work(4)
        self.assertEqual((self.task(bad["id"])["status"], self.task(good["id"])["status"]), ("failed", "done"))
        self.assertIn("エンジニア", self.task(bad["id"])["result"])

    def test_adopted_idea_of_a_missing_role_does_not_block_the_day(self):
        """採用した案の渡す先が無い役職でも、その案を失敗にして、次の案とタスクへ進む。"""
        row = {"kind": "提案", "status": "adopted", "text": "案"}
        workday.ideas._save([{**row, "id": "bad", "role": "エンジニア"}, {**row, "id": "good", "role": "cto"}])
        t = workday.tasks.add("できる")
        self.work(5)
        self.assertEqual({r["id"]: r["status"] for r in workday.ideas._load()}, {"bad": "failed", "good": "done"})
        self.assertEqual(self.task(t["id"])["status"], "done")


class RetryTest(CompanyCase):
    """一時の失敗（回線、モデル）で仕事を失わず、同じ仕事を回し続けもしない（life-4）。"""

    DOWN = {"status": "error", "error": "http://localhost:11434/v1 に接続できません: 繋ぐ先に断られました。"}

    def test_task_waits_and_is_done_after_the_connection_returns(self):
        """回線の失敗では未着手に戻り、時間を置いてからやり直し、戻ったら完了になる。その間も次の仕事は進む。"""
        self.ends = {"ceo": self.DOWN}
        bad, good = workday.tasks.add("決める", role="ceo"), workday.tasks.add("調べる", role="cto")
        self.work(3)
        row = self.task(bad["id"])
        self.assertEqual(row["status"], "todo")
        self.assertIn("接続できません", row["result"])
        self.assertEqual(self.task(good["id"])["status"], "done")
        self.ends = {}
        self.work(5)
        self.assertEqual(self.task(bad["id"])["status"], "done")

    def test_unexpected_failure_to_start_lets_the_next_task_go(self):
        """始めるときの思わぬ例外でも、その仕事を選び直し続けず、次の仕事を先に片付ける。"""
        bad, good = workday.tasks.add("決める", role="ceo"), workday.tasks.add("調べる", role="cto")

        def start(target, instruction=None):
            if target == "ceo":
                raise RuntimeError("始められません")
            return self.start(target, instruction)
        with mock.patch.object(workday.runner, "start_role", start):
            self.work(3)
        self.assertEqual((self.task(bad["id"])["status"], self.task(good["id"])["status"]), ("todo", "done"))

    def test_retries_stop_at_the_limit(self):
        """直らない失敗は、決めた回数で「うまくいかず」になる。オーナーが未着手に戻せば、数え直してすぐ始める。"""
        self.ends = {"ceo": self.DOWN}
        t = workday.tasks.add("決める", role="ceo")
        self.work(72)
        tried = [i for r, i in self.started if "決める" in i]
        self.assertEqual((self.task(t["id"])["status"], len(tried)), ("failed", workday.tasks.MAX_TRIES))
        workday.tasks.update(t["id"], status="todo")
        self.assertIsNotNone(workday.tasks.next_todo(now=self.now))

    def test_real_failure_is_not_repeated(self):
        """やり直しても同じになる失敗（一時の物でない）は、1 回で「うまくいかず」にする。"""
        self.ends = {"ceo": {"status": "error", "error": "コンテキスト長（8192）を超えました。"}}
        t = workday.tasks.add("決める", role="ceo")
        self.work(6)
        self.assertEqual(self.task(t["id"])["status"], "failed")
        self.assertEqual(len([1 for r, i in self.started if "決める" in i]), 1)

    def test_adopted_idea_is_done_only_when_its_run_is_done(self):
        """採用した案は、実行が終わる前や、回線の失敗では「済み」にならず、やり直して終わったときに済みになる。"""
        workday.ideas._save([{"id": "a", "kind": "提案", "status": "adopted", "text": "案", "role": "cto"}])
        self.ends = {"cto": self.DOWN}
        self.work(1.5)
        self.assertEqual(workday.ideas._load()[0]["status"], "adopted")
        self.ends = {}
        self.work(5)
        self.assertEqual(workday.ideas._load()[0]["status"], "done")

    def test_log_does_not_say_finished_for_a_failed_run(self):
        """失敗した実行を、勤務の記録に「終えました」と書かない。"""
        self.ends = {"review": self.DOWN}
        self.w.tick()
        self.now += timedelta(minutes=1)
        self.w.tick()
        self.assertNotIn("終えました", "".join(self.w.log))
        self.assertIn("接続できません", "".join(self.w.log))


if __name__ == "__main__":
    unittest.main()
