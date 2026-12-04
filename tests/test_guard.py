"""警備（company/guard.py）。危ない所を見つけて知らせ、鍵そのものはどこにも書かないこと。

鍵の形の文字列は、この試験のファイルに続けて書かない（つなげて作る）。本物の鍵の検査に、偽物が引っかからないように。"""

from __future__ import annotations
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  本物の登録簿から切り離す

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import guard  # noqa: E402

NOW = datetime(2026, 12, 1, 10, 0)
FAKE_AWS = "AKIA" + "Q7XW2ZP4MD9K" + "T3RB"
FAKE_GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" + "k1L2m3N4o5P6q7R8"
FAKE_PEM = "-----BEGIN " + "RSA PRIVATE KEY-----"
SECRETS = (FAKE_AWS, FAKE_GITHUB, FAKE_AWS[4:], FAKE_GITHUB[4:])   # 頭の 4 文字を除いた残りも、出てはいけない


class GuardTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name).resolve() / "ws"
        self.data = self.ws / "data"
        self.data.mkdir(parents=True)
        (self.ws / "README.md").write_text("# 作業場\n鍵は書かない。\n", encoding="utf-8")
        (self.ws / "src").mkdir()
        (self.ws / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
        self.phone = {"on": False, "devices": []}
        patcher = mock.patch("company.phone.status", lambda: dict(self.phone))
        patcher.start()
        self.addCleanup(patcher.stop)

    def patrol(self, now: datetime = NOW) -> dict:
        return guard.patrol(now, root=self.ws, data_dir=self.data)

    def tasks(self) -> list[dict]:
        path = self.data / "tasks.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def git(self, *args: str) -> None:
        if not shutil.which("git"):
            self.skipTest("git がありません")
        subprocess.run(["git", "-C", str(self.ws), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       check=True, capture_output=True)

    def test_clean_workspace_reports_nothing(self):
        r = self.patrol()
        self.assertEqual(r["findings"], [])
        self.assertIn("作業場の鍵", r["checked"])
        self.assertIn("知らせの送り先", r["checked"])
        self.assertEqual(self.tasks(), [])

    def test_finds_fake_keys_without_ever_writing_them(self):
        (self.ws / "src" / "config.py").write_text(f"A = 1\nB = 2\nKEY = '{FAKE_AWS}'\nTOKEN = '{FAKE_GITHUB}'\n", encoding="utf-8")
        (self.ws / "deploy.pem").write_text(FAKE_PEM + "\nabc\n", encoding="utf-8")
        # 見ない所と、見ても読まない物
        for skipped in ("tests", "data", ".claude", "node_modules"):
            (self.ws / skipped).mkdir(exist_ok=True)
            (self.ws / skipped / "fixture.txt").write_text(FAKE_AWS, encoding="utf-8")
        (self.ws / "blob.bin").write_bytes(b"\0\1\2" + FAKE_AWS.encode())
        (self.ws / "big.txt").write_text("x" * guard.MAX_BYTES + "\n" + FAKE_AWS, encoding="utf-8")

        r = self.patrol()

        by_id = {f["id"]: f for f in r["findings"]}
        self.assertEqual(set(by_id), {"secret:aws:src/config.py", "secret:github:src/config.py", "secret:private-key:deploy.pem"})
        self.assertTrue(all(f["level"] == "重大" for f in r["findings"]))
        self.assertIn("src/config.py:3", by_id["secret:aws:src/config.py"]["text"])
        self.assertIn("AKIA…", by_id["secret:aws:src/config.py"]["text"])
        self.assertIn("src/config.py:4", by_id["secret:github:src/config.py"]["text"])
        tasks = self.tasks()
        self.assertEqual(len(tasks), 1)
        self.assertTrue(tasks[0]["title"].startswith("セキュリティ: "))
        self.assertEqual((tasks[0]["role"], tasks[0]["kind"], tasks[0]["priority"], tasks[0]["by"]), ("ops", "トラブル", 1, "警備"))
        written = json.dumps(r, ensure_ascii=False) + (self.data / "guard.json").read_text(encoding="utf-8") \
            + (self.data / "tasks.json").read_text(encoding="utf-8")
        for secret in SECRETS:
            self.assertNotIn(secret, written)

    def test_critical_becomes_one_task_and_is_not_piled_up(self):
        leak = self.ws / "notes.txt"
        leak.write_text(f"key {FAKE_AWS}\n", encoding="utf-8")
        self.patrol()
        self.patrol(NOW + timedelta(hours=1))
        self.assertEqual(len(self.tasks()), 1, "同じ物を見回りのたびに積み増さない")
        # 消えたら忘れ、また出たら、また知らせる
        leak.write_text("key は消しました\n", encoding="utf-8")
        self.assertEqual(self.patrol(NOW + timedelta(hours=2))["findings"], [])
        leak.write_text(f"\n\nkey {FAKE_AWS}\n", encoding="utf-8")
        self.patrol(NOW + timedelta(hours=3))
        self.assertEqual(len(self.tasks()), 2)

    def test_tracked_key_file_is_critical_and_untracked_is_not(self):
        self.git("init", "-q")
        (self.data / "settings.json").write_text('{"webhook_url": ""}', encoding="utf-8")
        (self.data / "phone.json").write_text("{}", encoding="utf-8")
        self.git("add", "data/settings.json", "README.md")
        self.git("commit", "-qm", "init")
        # git のある作業場では、git が無視している物（取ってきた依存や出力）は見ず、まだ足していない新しいファイルは見る
        (self.ws / ".gitignore").write_text("dist/\n", encoding="utf-8")
        (self.ws / "dist").mkdir()
        (self.ws / "dist" / "bundle.js").write_text(FAKE_AWS, encoding="utf-8")
        (self.ws / "new.txt").write_text(FAKE_AWS, encoding="utf-8")
        r = self.patrol()
        self.assertIn("git に入った鍵のファイル", r["checked"])
        self.assertEqual(sorted((f["id"], f["level"]) for f in r["findings"]),
                         [("secret:aws:new.txt", "重大"), ("tracked:data/settings.json", "重大")])

    def test_plain_http_with_secrets_is_a_warning_without_the_url(self):
        (self.data / "settings.json").write_text(json.dumps({"webhook_url": "http://hooks.example.com/T0/secretpath"}), encoding="utf-8")
        (self.data / "task_links.json").write_text(json.dumps([
            {"id": "mcp-1", "kind": "mcp", "name": "外", "token": "t0ken-value", "target": "http://tasks.example.com/mcp"},
            {"id": "mcp-2", "kind": "mcp", "name": "手元", "token": "t0ken-value", "target": "http://localhost:9000/mcp"},
            {"id": "mcp-3", "kind": "mcp", "name": "鍵なし", "token": "", "target": "http://open.example.com/mcp"},
            {"id": "mcp-4", "kind": "mcp", "name": "暗号あり", "token": "t0ken-value", "target": "https://safe.example.com/mcp"}]), encoding="utf-8")
        (self.data / "partners.json").write_text(json.dumps([
            {"id": "mcp-1", "name": "外", "mcp": {"url": "http://tasks.example.com/mcp", "headers": {"Authorization": "Bearer t0ken-value"}}},
            {"id": "extra", "name": "追加", "mcp": {"url": "http://other.example.com/mcp", "headers": {"Authorization": "Bearer t0ken-value"}}},
            {"id": "local", "name": "手元", "mcp": {"url": "http://127.0.0.1:1/mcp", "headers": {"Authorization": "Bearer t0ken-value"}}}]), encoding="utf-8")
        r = self.patrol()
        self.assertEqual({f["id"] for f in r["findings"]}, {"webhook:http", "link:mcp-1", "partner:extra"})
        self.assertTrue(all(f["level"] == "注意" for f in r["findings"]))
        text = json.dumps(r, ensure_ascii=False)
        self.assertNotIn("secretpath", text)
        self.assertNotIn("t0ken-value", text)
        self.assertEqual(self.tasks(), [], "注意はタスクにしない")

    def test_phone_left_open_and_wrong_codes_are_warnings(self):
        self.phone = {"on": True, "since": (NOW - timedelta(hours=23)).timestamp(), "failed": 4}
        r = self.patrol()
        self.assertIn("スマホの口", r["checked"])
        self.assertEqual(r["findings"], [])
        self.phone = {"on": True, "since": (NOW - timedelta(hours=25)).timestamp(), "failed": 5}
        r = self.patrol()
        self.assertEqual({f["id"]: f["level"] for f in r["findings"]}, {"phone:open": "注意", "phone:failed": "注意"})


if __name__ == "__main__":
    unittest.main()
