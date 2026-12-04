"""清掃員（company/janitor.py）。ごみだけを片付け、ごみでない物と data の外の物には触らないこと。"""

from __future__ import annotations
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  本物の登録簿から切り離す

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import janitor, local_llm  # noqa: E402

NOW = datetime(2026, 12, 1, 18, 5)


def put(path: Path, text: str = "x", age: timedelta = timedelta(0)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stamp = (NOW - age).timestamp()
    os.utime(path, (stamp, stamp))
    return path


class JanitorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.outside = base / "outside"
        self.data = base / "ws" / "data"
        self.models = base / "llm" / "gguf"
        for d in (self.outside, self.data, self.models):
            d.mkdir(parents=True)
        self.bin = self.data / "trash" / "2026-12-01"

    def sweep(self, now: datetime = NOW) -> dict:
        return janitor.sweep(now, data_dir=self.data, models_dir=self.models)

    def test_only_trash_moves_and_the_rest_stays(self):
        old_tmp = put(self.data / "tasks.tmp", "書きかけ", timedelta(hours=2))
        deep_tmp = put(self.data / "decisions" / "a.tmp", "abc", timedelta(days=3))
        new_tmp = put(self.data / "ideas.tmp", age=timedelta(minutes=10))        # 今書いている最中かもしれない
        settings = put(self.data / "settings.json", "{}", timedelta(days=400))   # 古くても、ごみではない
        runs = self.data / "runs"
        for i in range(janitor.RUNS_KEEP + 2):   # 番号の小さい方が古い
            started = (NOW - timedelta(days=30) + timedelta(minutes=i)).isoformat(timespec="seconds")
            put(runs / f"r{i:03d}.json", json.dumps({"id": f"r{i:03d}", "started_at": started}))
            put(runs / f"r{i:03d}.jsonl", "{}\n")
        running = put(runs / "live.jsonl", "{}\n", timedelta(days=60))   # 要約がまだ無い = 実行中かもしれない

        r = self.sweep()

        self.assertEqual(r["moved"], 2 + 4, r)
        self.assertNotIn("error", r)
        self.assertEqual(r["bytes"], len("書きかけ".encode()) + 3 + sum(
            (self.bin / "runs" / n).stat().st_size for n in ("r000.json", "r000.jsonl", "r001.json", "r001.jsonl")))
        self.assertFalse(old_tmp.exists())
        self.assertEqual((self.bin / "tasks.tmp").read_text(encoding="utf-8"), "書きかけ")
        self.assertFalse(deep_tmp.exists())
        self.assertTrue((self.bin / "decisions" / "a.tmp").exists(), "data からの相対の名前のまま移す")
        for keep in (new_tmp, settings, running, runs / "r002.json", runs / "r002.jsonl", runs / "r201.json"):
            self.assertTrue(keep.exists(), keep)
        self.assertEqual(len(list(runs.glob("*.json"))), janitor.RUNS_KEEP)
        self.assertEqual(json.loads((self.data / "janitor.json").read_text(encoding="utf-8")), r)
        self.assertIn("tasks.tmp", r["items"])
        # もう 1 回動かしても、ごみ箱の中の .tmp を片付け直さない
        again = self.sweep()
        self.assertEqual((again["moved"], again["purged"]), (0, 0))

    def test_trash_older_than_seven_days_is_deleted(self):
        old = put(self.data / "trash" / "2026-11-24" / "runs" / "a.json")
        put(self.data / "trash" / "2026-11-24" / "b.tmp")
        recent = put(self.data / "trash" / "2026-11-25" / "c.tmp")
        note = put(self.data / "trash" / "メモ" / "d.txt", age=timedelta(days=90))   # 日付の形でない物は清掃員の物ではない
        r = self.sweep()
        self.assertEqual(r["purged"], 2)
        self.assertFalse(old.parent.parent.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(note.exists())

    def test_symlinks_never_reach_outside_data(self):
        victim_tmp = put(self.outside / "victim.tmp", "外の物", timedelta(days=30))
        victim_dir = put(self.outside / "dir" / "inner.tmp", "外の物", timedelta(days=30))
        try:
            (self.data / "link.tmp").symlink_to(victim_tmp)
            old = (NOW - timedelta(days=30)).timestamp()
            if os.utime in os.supports_follow_symlinks:   # Windows はリンクそのものの時刻を変えられない（Actions の windows で落ちた）
                os.utime(self.data / "link.tmp", (old, old), follow_symlinks=False)   # リンクそのものも古く見せる
            (self.data / "linkdir").symlink_to(self.outside / "dir", target_is_directory=True)
            (self.data / "runs").symlink_to(self.outside / "dir", target_is_directory=True)
            (self.data / "trash" / "2026-01-01").parent.mkdir()
            (self.data / "trash" / "2026-01-01").symlink_to(self.outside / "dir", target_is_directory=True)
        except OSError:
            self.skipTest("この機械ではリンクを作れません")
        for i in range(janitor.RUNS_KEEP + 1):
            put(self.outside / "dir" / f"r{i:03d}.json", json.dumps({"started_at": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}"}))
        before = sorted(p.name for p in (self.outside / "dir").iterdir())

        r = self.sweep()

        self.assertEqual((r["moved"], r["purged"]), (0, 0), r)
        self.assertEqual(victim_tmp.read_text(encoding="utf-8"), "外の物")
        self.assertEqual(victim_dir.read_text(encoding="utf-8"), "外の物")
        self.assertEqual(sorted(p.name for p in (self.outside / "dir").iterdir()), before)

    def test_refuses_root_and_home(self):
        for bad in (Path(self.data.anchor), Path.home()):
            r = janitor.sweep(NOW, data_dir=bad, models_dir=self.models)
            self.assertIn("error", r)
            self.assertEqual(r["moved"], 0)
            self.assertFalse((bad / "janitor.json").exists())

    def test_old_finished_tasks_leave_the_ledger_and_stay_on_record(self):
        def row(tid: str, status: str, days: int) -> dict:
            at = (NOW - timedelta(days=days)).isoformat(timespec="seconds")
            return {"id": tid, "title": f"仕事 {tid}", "status": status, "priority": 2, "created": at, "updated": at}
        rows = [row("old-done", "done", 15), row("old-failed", "failed", 30), row("new-done", "done", 13),
                row("old-todo", "todo", 90), row("old-doing", "doing", 90)]
        (self.data / "tasks.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

        r = self.sweep()

        self.assertEqual(r["moved"], 2, r)
        left = json.loads((self.data / "tasks.json").read_text(encoding="utf-8"))
        self.assertEqual([t["id"] for t in left], ["new-done", "old-todo", "old-doing"])
        archived = [json.loads(line) for line in (self.bin / "tasks-archive.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(archived, rows[:2])
        # 同じ日にもう 1 件たまったら、記録に足す（前の記録を消さない）
        left.append(row("later", "done", 20))
        (self.data / "tasks.json").write_text(json.dumps(left, ensure_ascii=False), encoding="utf-8")
        self.sweep()
        lines = (self.bin / "tasks-archive.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["id"] for line in lines], ["old-done", "old-failed", "later"])

    def test_part_files_only_catalog_names_old_and_idle_are_deleted(self):
        ours, fresh, busy = (Path(e["file"]).with_suffix(".part").name for e in local_llm.CATALOG[:3])
        put(self.models / ours, "x" * 10, timedelta(days=8))
        put(self.models / fresh, age=timedelta(days=6))                      # 続きから再開できるうちは残す
        put(self.models / busy, age=timedelta(days=8))
        put(self.models / "other-app-model.part", age=timedelta(days=400))   # ほかのアプリの物
        put(self.models / "other-app-model.gguf", age=timedelta(days=400))
        going = local_llm.Download(model_id=local_llm.CATALOG[2]["id"], total=1)
        local_llm.DOWNLOADS._active[going.model_id] = going
        self.addCleanup(local_llm.DOWNLOADS._active.pop, going.model_id, None)

        r = self.sweep()

        self.assertEqual((r["moved"], r["deleted"], r["bytes"]), (1, 1, 10), r)
        self.assertEqual(sorted(p.name for p in self.models.iterdir()),
                         sorted([fresh, busy, "other-app-model.part", "other-app-model.gguf"]))
        self.assertFalse((self.data / "trash").exists(), "取り直せる大きい物は、ごみ箱に移さず消す")


if __name__ == "__main__":
    unittest.main()
