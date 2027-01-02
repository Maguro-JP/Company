"""社員が人のように働く一日。

オーナーがボタンを押さなくても、会社は出社し、朝会で状況を見て、自分で仕事を選び、終えたら休み、
時間になれば退社する。動かすのは AI だが、決まった手順を走らせる道具ではなく、
仕事を見つけて片付ける働き手として振る舞わせるためのもの。
"""
from __future__ import annotations

import shutil
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

import yaml

from . import config, guard, ideas, janitor, local_llm, monitor, runner, task_links, tasks
from .providers import make_provider

START_HOUR = 9
END_HOUR = 18
REST_MINUTES = 30
FIRST_DELAY = 600  # 起動直後はオーナーの操作を先に受ける
TASK_SYNC_MINUTES = 15  # 外のタスク管理を見に行く間隔（向こうに負担をかけない）
PATROL_MINUTES = 60     # 警備の見回りの間隔。作業場のファイルを全部読むので、監視（5 分）ほど細かくしない
# 夜勤組。人の会社の夜勤と同じく、日勤が帰ったあとに「夜に回す」と頼まれた仕事（開発、資料の準備、調査）、
# 監視とトラブル対応、作る仕事を受け持つ。判断の要る仕事（方針、お金、外向けの文）は朝の日勤に残す。
NIGHT_ROLES = ("builder", "cto", "ops")
MODEL_RETRY_MINUTES = 30  # モデルを用意できなかったあと、次に試すまでの時間（推測の値）
MODEL_DISK_TIMES = 2      # モデルの大きさの何倍の空きがあれば取り始めるか（推測の値。取ったあとに機械を満杯にしない）
DAY_OFF = "休業中（オーナーが止めています）"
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
             urgent: dict[str, Any] | None = None, can_meet: bool = True) -> dict[str, Any] | None:
    """今やる仕事を 1 つ選ぶ。人の一日と同じ順にする: 朝会、頼まれた仕事、自分で見つけた仕事。
    トラブルは別で、昼でも夜でも、休憩中でも朝会の前でも先に拾う（人の会社の当番と同じ）。
    can_meet が偽のとき（朝会に出る役職の AI がまだ使えない）は、朝会を待たずに始められる仕事をする。"""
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
    if not day.morning_done and can_meet:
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


def _settle_ideas(now: datetime) -> None:
    """取り組んだ案を、実行の終わり方に合わせて済みか失敗にする。一時の失敗は採用のまま残し、時間を置いてやり直す。"""
    with ideas.editing() as rows:
        for row in rows:
            if row.get("status") != "adopted" or not row.get("run_id"):
                continue
            run = runner.REGISTRY.get(row["run_id"])
            if run is not None and run.status == "running":
                continue
            row["run_id"] = None   # 再起動で実行の記録が消えていたら、採用のまま残してやり直す
            if run is None:
                continue
            error = tasks.run_error(run)
            if run.status == "error" and tasks.is_temporary(error):
                row.update(tasks.retry_fields(row, error, now, waiting="adopted"))
            else:
                row.update(status="done" if run.status == "done" else "failed", result=error)


def _adopted() -> list[dict[str, Any]]:
    return [r for r in ideas._load() if r.get("status") == "adopted"]


def _not_ready(role: str) -> str:
    """この役職の AI が今は使えない理由。使えるなら空。

    使えないまま始めると、積まれた仕事が「失敗」として消費されていく。回線には触らず、設定とファイルだけで
    分かることを見る（クラウドや手元のエンジンを選んだ会社は、設定が揃っていれば止めない）。"""
    settings = runner.settings_for_role(runner.load_settings(), role)
    model = settings.get("model") or ""
    if not model:
        return "モデルがまだ選ばれていません。設定で選んでください"
    if settings.get("provider") == "builtin" and not local_llm.model_path(model).exists():
        taking = local_llm.DOWNLOADS.status(model)
        return (f"モデル {model} を取っています {taking['percent']:.0f}%" if taking
                else f"モデル {model} がこの機械にありません。設定で取ってください")
    try:
        make_provider(settings)
    except Exception as exc:  # noqa: BLE001  鍵が無い、設定の値が違うなど。相手の種類ごとに例外が違うので、理由の文にして出す
        return str(exc) or type(exc).__name__
    return ""


class CannotStart(RuntimeError):
    """やり直しても始められない仕事（役職の定義が無い、読めない）。"""


def _start(role: str, instruction: str) -> runner.Run:
    try:
        config.load_agent(role)
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        raise CannotStart(f"担当「{role}」の役職の定義を読めないため、始められませんでした") from exc
    return runner.start_role(role, instruction)


def _give_up(job: dict[str, Any], reason: str) -> None:
    """始められない仕事を、理由を付けて失敗にする。残しておくと、毎回それを選んで、後ろの仕事が進まない。"""
    if job["kind"] == "task":
        tasks.update(job["id"], status="failed", result=reason)
        return
    with ideas.editing() as rows:
        for row in rows:
            if row["id"] == job["id"]:
                row.update(status="failed", result=reason)


def _put_off(job: dict[str, Any], reason: str, now: datetime) -> None:
    """始めるときに思わぬ失敗をした仕事を、時間を置いてやり直す。すぐ選び直すと、同じ仕事だけを回し続ける。"""
    if job["kind"] == "task":
        for row in tasks.listing("todo"):
            if row["id"] == job["id"]:
                tasks.update(row["id"], **tasks.retry_fields(row, reason, now))
    elif job["kind"] == "idea":
        with ideas.editing() as rows:
            for row in rows:
                if row["id"] == job["id"]:
                    row.update(tasks.retry_fields(row, reason, now, waiting="adopted"))


def _do(job: dict[str, Any], day: Day) -> None:
    day.run_id = None
    if job.get("night") and job["kind"] == "cycle":
        day.night_builds += 1
    if job.get("mark") == "morning":
        day.morning_done = True
    if job["kind"] == "ideas":
        day.ideas_done = True
        ideas.generate()
        return
    if job["kind"] == "idea":
        row = next(r for r in ideas._load() if r["id"] == job["id"])
        instruction = row["text"] if row.get("kind") == "提案" else f"次の問いを考え、答えを 3 行以内で書いてください。{row['text']}"
        run = _start(job["target"], instruction)
        with ideas.editing() as rows:
            for r in rows:
                if r["id"] == job["id"]:
                    r["run_id"] = run.id   # 済みにするのは、この実行が終わってから（_settle_ideas）
    elif job["kind"] == "task":
        row = next(r for r in tasks.listing("todo") if r["id"] == job["id"])
        run = _start(job["target"], tasks.instruction_for(row))
        tasks.update(row["id"], status="doing", run_id=run.id)
    else:
        run = runner.start_cycle(job["target"])
    day.run_id = run.id


def _owner_chose_ai(settings: dict[str, Any]) -> bool:
    """全体か、どれかの役職で、オーナーが AI を選んであるか。"""
    return bool(settings.get("model") or settings.get("provider") != "builtin" or any(
        isinstance(o, dict) and (o.get("model") or o.get("provider")) for o in (settings.get("roles") or {}).values()))


class Workday:
    def __init__(self, clock: Callable[[], datetime] = datetime.now) -> None:
        self.clock = clock
        self.day = Day()
        self.enabled = True
        self.night_enabled = True
        self.current: str | None = None
        self._run_id: str | None = None   # current の実行。日付が変わると Day は作り直されるので、こちらに持つ
        self.log: list[str] = []
        self._thread: threading.Thread | None = None
        self._last_task_sync: datetime | None = None
        self._last_monitor: datetime | None = None
        self._last_patrol: datetime | None = None
        self._download: local_llm.Download | None = None   # 最初の起動で、自分で取り始めたモデル
        self._model_note = ""    # モデルの用意の様子。state の「AI の準備待ち」に添える
        self._model_next: datetime | None = None
        self._swept_night = ""   # 清掃を済ませた夜（1 晩に 1 回）

    def busy(self) -> bool:
        return any(r.status == "running" for r in runner.REGISTRY.all())

    def _prepare_model(self, now: datetime) -> None:
        """入れた直後（内蔵の AI で、モデルが 1 つも無く、何も選ばれていない）なら、この機械に合うモデルを裏で取り、
        取り終えたら設定に入れる。オーナーに設定をさせずに、積まれた仕事を始められるようにするため。
        オーナーが選んだ物があれば何もしない（取っている間に選んだときも、その選択を残す）。"""
        settings = runner.load_settings()
        if _owner_chose_ai(settings):
            self._download, self._model_note, self._model_next = None, "", None
            return
        d = self._download
        if d is not None and not d.finished:
            self._model_note = f"モデル {d.model_id} を取っています {d.as_dict()['percent']:.0f}%"
            return
        if d is not None:
            self._download = None
            if not d.error:
                runner.save_settings({"model": d.model_id})
                self._model_note = ""
                self.log.append(f"{now:%H:%M} AI のモデルを用意しました: {d.model_id}")
                return
            self._model_next = now + timedelta(minutes=MODEL_RETRY_MINUTES)
            self._model_note = f"モデル {d.model_id} を取れませんでした: {d.error}。{self._model_next:%H:%M} に取り直します"
            self.log.append(f"{now:%H:%M} {self._model_note}")
            return
        if self._model_next and now < self._model_next:
            return
        self._model_next = now + timedelta(minutes=MODEL_RETRY_MINUTES)
        try:
            self._model_note = self._start_download(now, int(settings.get("context") or 8192))
        except (OSError, RuntimeError, ValueError) as exc:   # 用意に失敗しても、見回りや監視は止めない
            self._model_note = f"モデルを用意できませんでした: {exc}"

    def _start_download(self, now: datetime, n_ctx: int) -> str:
        models = local_llm.list_models(n_ctx)
        if any(m["downloaded"] for m in models):
            return "取り込んだモデルがあります。設定で選んでください"
        # オーナーが画面で取り始めた物があれば、それを待つ（start は、取っている最中の物をそのまま返す）
        taking = next((m["id"] for m in models if m["downloading"]), None)
        model_id = taking or local_llm.recommended(n_ctx)
        if model_id is None:
            return "この機械に合うモデルを決められませんでした（メモリの空きが足りないか、量を読めません）。設定で AI を選んでください"
        if not taking:
            size = next(m["bytes"] for m in models if m["id"] == model_id)
            free = shutil.disk_usage(local_llm.MODELS_DIR).free
            if free < size * MODEL_DISK_TIMES:
                return (f"モデル {model_id} を取るには、ディスクの空きが足りません。"
                        f"要 {size * MODEL_DISK_TIMES / 1e9:.1f} GB、空き {free / 1e9:.1f} GB")
        self._download = local_llm.DOWNLOADS.start(model_id)
        self.log.append(f"{now:%H:%M} AI のモデルを取っています: {model_id}")
        return f"モデル {model_id} を取っています 0%"

    def _wait_for_ai(self, reason: str) -> None:
        self.day.state = f"AI の準備待ち（{self._model_note or reason}）"

    def tick(self) -> None:
        if not self.enabled:
            return
        now = self.clock()
        self._prepare_model(now)
        tasks.sync({r.id: r for r in runner.REGISTRY.all()}, now=now)
        _settle_ideas(now)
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
            run = runner.REGISTRY.get(self._run_id) if self._run_id else None
            if run is not None and run.status == "error":
                self.log.append(f"{now:%H:%M} うまくいきませんでした: {self.current}（{tasks.run_error(run) or '理由は実行の記録にあります'}）")
            elif run is not None and run.status == "stopped":
                self.log.append(f"{now:%H:%M} 途中で止まりました: {self.current}")
            else:
                self.log.append(f"{now:%H:%M} 終えました: {self.current}")
            self.current = None
            self.day.rest_until = now + timedelta(minutes=REST_MINUTES)
        reasons: dict[str, str] = {}   # 1 回の tick の中では、同じ役職を何度も調べない

        def reason(role: str) -> str:
            if role not in reasons:
                reasons[role] = _not_ready(role)
            return reasons[role]

        def cycle_reason(cadence: str) -> str:
            return next((r for r in map(reason, config.load_config().roles_for(cadence)) if r), "")

        def ok(row: dict[str, Any]) -> bool:
            return not reason(row["role"])

        adopted = [r for r in _adopted() if tasks.due(r, now) and not reason(r.get("role") or "ceo")]
        todo, night_todo = tasks.next_todo(ok=ok, now=now), tasks.next_todo(night=True, ok=ok, now=now)
        job = next_job(now, self.day, adopted, was_busy, todo,
                       night_todo=night_todo, night_enabled=self.night_enabled, urgent=tasks.urgent(ok=ok, now=now),
                       can_meet=not (adopted or todo) or not cycle_reason("review"))
        if job is None:
            waiting = tasks.next_todo(night=True, now=now)
            if (waiting and not night_todo and self.night_enabled and not was_busy
                    and not START_HOUR <= now.hour < END_HOUR
                    and not (self.day.rest_until and now < self.day.rest_until)):
                self._wait_for_ai(reason(waiting["role"]))   # 頼まれた仕事があるのに「見回り中」と見せない
            return
        blocked = cycle_reason(job["target"]) if job["kind"] == "cycle" else ""
        if blocked:
            self._wait_for_ai(blocked)
            return
        self.current = job["label"]
        self.day.state = job["label"]
        self.log.append(f"{now:%H:%M} 始めました: {job['label']}")
        self.log = self.log[-50:]
        try:
            _do(job, self.day)
            self._run_id = self.day.run_id
        except CannotStart as exc:   # 何も始めていないので休まず、次の tick で次の仕事へ進む
            _give_up(job, str(exc))
            self.log.append(f"{now:%H:%M} うまくいきませんでした: {job['label']}（{exc}）")
            self.current = None
        except Exception as exc:  # 1 件の失敗で一日を止めない
            _put_off(job, f"{type(exc).__name__}: {exc}", now)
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
        settings = runner.load_settings()   # オーナーが決めた休業と夜勤なしを、起動し直しても守る
        self.enabled, self.night_enabled = bool(settings["workday_enabled"]), bool(settings["night_enabled"])
        # 再起動前に「作業中」だったタスクは、実行の記録がメモリから消えていて二度と進まない。
        # 固まったままにせず、理由を残して未着手に戻す
        tasks.recover_orphans({r.id: r for r in runner.REGISTRY.all()})
        blocked = _not_ready("ceo")   # 最初の見回りまでの間も、待っている理由を画面に出す
        if blocked:
            self._wait_for_ai(blocked if _owner_chose_ai(runner.load_settings())
                              else "まもなく、この機械に合うモデルを確かめて用意します。設定で選ぶこともできます")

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

    def set_shift(self, enabled: bool | None = None, night_enabled: bool | None = None) -> None:
        """休業・出勤と夜勤の有無を切り替えて、設定に残す。残せなくても、止める指示は先に効かせる。"""
        if enabled is not None:
            self.enabled = enabled
        if night_enabled is not None:
            self.night_enabled = night_enabled
        runner.save_settings({"workday_enabled": self.enabled, "night_enabled": self.night_enabled})

    def status(self) -> dict[str, Any]:
        # 休業と出勤は押した時点で効く。次の見回り（1 分ごと、起動の直後は 10 分後）まで前の表示を返すと、
        # 押しても何も変わらないように見え、社員を止めたことに気づけない
        state = self.day.state
        if not self.enabled:
            state = DAY_OFF
        elif state == "出社前":
            state = "まもなく出社します" if START_HOUR <= self.clock().hour < END_HOUR else "出社前"
        run = next((r for r in runner.REGISTRY.all() if r.status == "running"), None)
        return {"enabled": self.enabled, "night_enabled": self.night_enabled, "state": state,
                "run_id": run.id if run else None,
                "log": self.log[-10:], "hours": f"{START_HOUR}:00〜{END_HOUR}:00",
                "night": f"{END_HOUR}:00〜{START_HOUR}:00（{'・'.join(NIGHT_ROLES)}）"}


WORKDAY = Workday()
