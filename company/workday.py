"""社員が人のように働く一日。

オーナーがボタンを押さなくても、会社は出社し、朝会で状況を見て、自分で仕事を選び、終えたら休み、
時間になれば退社する。動かすのは AI だが、決まった手順を走らせる道具ではなく、
仕事を見つけて片付ける働き手として振る舞わせるためのもの。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

from . import guard, ideas, janitor, monitor, runner, task_links, tasks

START_HOUR = 9
END_HOUR = 18
REST_MINUTES = 30
FIRST_DELAY = 600  # 起動直後はオーナーの操作を先に受ける
TASK_SYNC_MINUTES = 15  # 外のタスク管理を見に行く間隔（向こうに負担をかけない）
PATROL_MINUTES = 60     # 警備の見回りの間隔。作業場のファイルを全部読むので、監視（5 分）ほど細かくしない
# 夜勤組。人の会社の夜勤と同じく、日勤が帰ったあとに「夜に回す」と頼まれた仕事（開発、資料の準備、調査）、
# 監視とトラブル対応、作る仕事を受け持つ。判断の要る仕事（方針、お金、外向けの文）は朝の日勤に残す。
NIGHT_ROLES = ("builder", "cto", "ops")
NIGHT_BUILDS = 2  # 夜通し回し続けて朝に読み切れない量を残さないため


class Day:
    def __init__(self) -> None:
        self.date = ""
        self.morning_done = False
        self.ideas_done = False
        self.jobs: list[dict[str, Any]] = []
        self.rest_until: datetime | None = None
        self.state = "出社前"
        self.run_id: str | None = None
        self.night = ""
        self.night_builds = 0
        self.night_log: list[str] = []

    def reset(self, today: str) -> None:
        if self.date != today:
            self.__init__()
            self.date = today


def next_job(now: datetime, day: Day, adopted: list[dict[str, Any]], busy: bool,
             todo: dict[str, Any] | None = None, start: int = START_HOUR, end: int = END_HOUR,
             night_todo: dict[str, Any] | None = None, night_enabled: bool = True,
             urgent: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """今やる仕事を 1 つ選ぶ。人の一日と同じ順にする: 朝会、頼まれた仕事、自分で見つけた仕事。
    トラブルは別で、昼でも夜でも、休憩中でも朝会の前でも先に拾う（人の会社の当番と同じ）。"""
    if start <= now.hour < end:
        day.reset(now.date().isoformat())
    if urgent and not busy and (night_enabled or start <= now.hour < end):
        return {"kind": "task", "target": urgent["role"], "id": urgent["id"],
                "label": f"トラブル対応中: {urgent['title'][:40]}"}
    if now.hour < start:
        return _night_job(now, day, busy, night_todo, night_enabled)
    if now.hour >= end:
        return _night_job(now, day, busy, night_todo, night_enabled)
    if busy:
        return None
    if day.rest_until and now < day.rest_until:
        day.state = f"休憩中（{day.rest_until:%H:%M} に戻ります）"
        return None
    if not day.morning_done:
        return {"kind": "cycle", "target": "review", "label": "朝会で進み具合と数字を見ています", "mark": "morning"}
    if adopted:
        row = adopted[0]
        return {"kind": "idea", "target": row.get("role") or "ceo", "id": row["id"],
                "label": f"採用された案に取り組んでいます: {row['text'][:40]}"}
    if todo:
        return {"kind": "task", "target": todo["role"], "id": todo["id"],
                "label": f"タスクに取り組んでいます: {todo['title'][:40]}"}
    if not day.ideas_done:
        return {"kind": "ideas", "label": "次の仕事の種を企画部門で探しています", "mark": "ideas"}
    return {"kind": "cycle", "target": "build", "label": "次の一手を決めて作っています"}


def _night_job(now: datetime, day: Day, busy: bool, todo: dict[str, Any] | None,
               enabled: bool) -> dict[str, Any] | None:
    """日勤が帰ったあとの夜勤組の仕事。夜をまたいでも同じ夜として数える。"""
    if not enabled:
        day.state = "退社しました（夜勤なし）" if now.hour >= END_HOUR else "出社前"
        return None
    night = (now - timedelta(hours=END_HOUR)).date().isoformat() if now.hour < START_HOUR else now.date().isoformat()
    if day.night != night:
        day.night, day.night_builds = night, 0
    if busy:
        return None
    if day.rest_until and now < day.rest_until:
        day.state = f"夜勤: 休憩中（{day.rest_until:%H:%M} に戻ります）"
        return None
    if todo:
        return {"kind": "task", "target": todo["role"], "id": todo["id"], "night": True,
                "label": f"夜勤: タスクに取り組んでいます: {todo['title'][:40]}"}
    if day.night_builds < NIGHT_BUILDS:
        return {"kind": "cycle", "target": "build", "night": True, "label": "夜勤: 次の一手を作っています"}
    day.state = "夜勤: 見回り中（外のタスク管理を見て、急ぎが来たら拾います）"
    return None


def _adopted() -> list[dict[str, Any]]:
    return [r for r in ideas._load() if r.get("status") == "adopted"]


def _do(job: dict[str, Any], day: Day) -> None:
    if job.get("night") and job["kind"] == "cycle":
        day.night_builds += 1
    if job.get("mark") == "morning":
        day.morning_done = True
    if job["kind"] == "ideas":
        day.ideas_done = True
        ideas.generate()
        return
    if job["kind"] == "idea":
        rows = ideas._load()
        row = next(r for r in rows if r["id"] == job["id"])
        instruction = row["text"] if row.get("kind") == "提案" else f"次の問いを考え、答えを 3 行以内で書いてください。{row['text']}"
        run = runner.start_role(job["target"], instruction)
        row["status"] = "done"
        ideas._save(rows)
    elif job["kind"] == "task":
        row = next(r for r in tasks.listing("todo") if r["id"] == job["id"])
        run = runner.start_role(job["target"], tasks.instruction_for(row))
        tasks.update(row["id"], status="doing", run_id=run.id)
    else:
        run = runner.start_cycle(job["target"])
    day.run_id = run.id


class Workday:
    def __init__(self, clock: Callable[[], datetime] = datetime.now) -> None:
        self.clock = clock
        self.day = Day()
        self.enabled = True
        self.night_enabled = True
        self.current: str | None = None
        self.log: list[str] = []
        self._thread: threading.Thread | None = None
        self._last_task_sync: datetime | None = None
        self._last_monitor: datetime | None = None
        self._last_patrol: datetime | None = None
        self._swept_night = ""   # 清掃を済ませた夜（1 晩に 1 回）

    def busy(self) -> bool:
        return any(r.status == "running" for r in runner.REGISTRY.all())

    def tick(self) -> None:
        if not self.enabled:
            self.day.state = "休業中（オーナーが止めています）"
            return
        now = self.clock()
        tasks.sync({r.id: r for r in runner.REGISTRY.all()})
        # 間隔の判定は「前回からどれだけ経ったか」で見る。分の剰りで見ると、tick 本体に時間がかかって
        # 開始時刻がずれ、その分に tick が来なかった回の分が丸ごと飛ぶ
        if self._last_task_sync is None or now - self._last_task_sync >= timedelta(minutes=TASK_SYNC_MINUTES):
            task_links.sync_all()
            self._last_task_sync = now
        if self._last_monitor is None or now - self._last_monitor >= timedelta(minutes=monitor.INTERVAL_MIN):
            for row in monitor.check_all():
                self.log.append(f"{now:%H:%M} 監視: {row['name']} が{'落ちました' if row['status'] == 'down' else '戻りました'}（{row['detail']}）")
            self._last_monitor = now
        self._facility(now)
        was_busy = self.busy()
        if not was_busy and self.current:
            self.log.append(f"{now:%H:%M} 終えました: {self.current}")
            self.current = None
            self.day.rest_until = now + timedelta(minutes=REST_MINUTES)
        job = next_job(now, self.day, _adopted(), was_busy, tasks.next_todo(),
                       night_todo=tasks.next_todo(night=True), night_enabled=self.night_enabled,
                       urgent=tasks.urgent())
        if job is None:
            return
        self.current = job["label"]
        self.day.state = job["label"]
        self.log.append(f"{now:%H:%M} 始めました: {job['label']}")
        self.log = self.log[-50:]
        try:
            _do(job, self.day)
        except Exception as exc:  # 1 件の失敗で一日を止めない
            self.log.append(f"{now:%H:%M} うまくいきませんでした: {type(exc).__name__}: {exc}")
            self.current = None
            self.day.rest_until = now + timedelta(minutes=REST_MINUTES)

    def _facility(self, now: datetime) -> None:
        """警備の見回り（1 時間に 1 回）と清掃（1 晩に 1 回、退社の時刻を過ぎた最初の tick）。

        どちらも LLM を使わないので、社員が作業中でも動かす。失敗しても一日は止めず、log に残す。"""
        if self._last_patrol is None or now - self._last_patrol >= timedelta(minutes=PATROL_MINUTES):
            self._last_patrol = now
            try:
                found = guard.patrol(now)["findings"]
                if found:
                    bad = sum(1 for f in found if f["level"] == guard.CRITICAL)
                    self.log.append(f"{now:%H:%M} 警備: 重大 {bad} 件・注意 {len(found) - bad} 件")
            except Exception as exc:  # noqa: BLE001
                self.log.append(f"{now:%H:%M} 警備の見回りがうまくいきませんでした: {type(exc).__name__}: {exc}")
        if now.hour >= END_HOUR or now.hour < START_HOUR:
            night = (now - timedelta(hours=END_HOUR)).date().isoformat()   # 夜をまたいでも同じ夜として数える
            if self._swept_night != night:
                self._swept_night = night
                try:
                    swept = janitor.sweep(now)
                    if swept["moved"]:
                        size = swept["bytes"]   # 小さいごみを「0.0 MB」と書かない
                        shown = f"{size / 1_000_000:.1f} MB" if size >= 100_000 else f"{max(1, round(size / 1000))} KB"
                        self.log.append(f"{now:%H:%M} 清掃: ごみ {swept['moved']} 件（{shown}）を片付けました")
                    if swept.get("error"):
                        self.log.append(f"{now:%H:%M} 清掃で片付けられない物がありました: {swept['error']}")
                except Exception as exc:  # noqa: BLE001
                    self.log.append(f"{now:%H:%M} 清掃がうまくいきませんでした: {type(exc).__name__}: {exc}")
        self.log = self.log[-50:]   # 仕事が始まらない夜も、見回りの行で log を伸ばし続けない

    def start(self) -> None:
        if self._thread:
            return
        # 再起動前に「作業中」だったタスクは、実行の記録がメモリから消えていて二度と進まない。
        # 固まったままにせず、理由を残して未着手に戻す
        tasks.recover_orphans({r.id: r for r in runner.REGISTRY.all()})

        def loop() -> None:
            time.sleep(FIRST_DELAY)
            while True:
                try:
                    self.tick()
                except Exception as exc:  # noqa: BLE001
                    self.log.append(f"{datetime.now():%H:%M} 常駐の処理がうまくいきませんでした: {type(exc).__name__}: {exc}")
                    self.log = self.log[-50:]
                time.sleep(60)

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def status(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "night_enabled": self.night_enabled, "state": self.day.state,
                "log": self.log[-10:], "hours": f"{START_HOUR}:00〜{END_HOUR}:00",
                "night": f"{END_HOUR}:00〜{START_HOUR}:00（{'・'.join(NIGHT_ROLES)}）"}


WORKDAY = Workday()
