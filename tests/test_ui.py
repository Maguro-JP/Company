"""画面のファイルの検証。役職とキャラクターがそろっているかを見る。"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company.config import AGENTS_DIR, ROOT  # noqa: E402

UI = ROOT / "ui" / "index.html"


class CharacterTest(unittest.TestCase):
    def test_every_role_has_a_look(self):
        html = UI.read_text(encoding="utf-8")
        looks = re.search(r"const LOOKS = \{(.*?)\n  \};", html, re.S).group(1)
        for path in AGENTS_DIR.glob("*.md"):
            self.assertRegex(looks, rf"\n\s*{path.stem}:\s*\{{", f"{path.stem} のキャラクターが LOOKS に無い")

    def test_every_role_has_a_picture(self):
        for path in AGENTS_DIR.glob("*.md"):
            pic = ROOT / "ui" / "characters" / f"{path.stem}.png"
            self.assertTrue(pic.exists(), f"{pic} が無い")
            self.assertEqual(pic.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_icon_exists(self):
        self.assertTrue((ROOT / "ui" / "icon" / "app.ico").exists())
        self.assertTrue((ROOT / "ui" / "icon" / "app-64.png").exists())

    def test_stage_and_states_exist(self):
        html = UI.read_text(encoding="utf-8")
        self.assertIn('id="stage"', html)
        for cls in ("thinking", "talking", "working", "done", "error"):
            self.assertIn(f".chara.{cls}", html)

    def test_task_role_select_uses_role_keys_not_titles(self):
        """タスク画面の担当の選択肢は、役職キー（r.role）を値にする。

        list_roles() の返す辞書に name は無いのに r.name を値にしていたため、
        日本語の肩書きが role に入って保存され、そのタスクは担当を読み込めず
        二度と実行されなくなっていた。
        """
        html = UI.read_text(encoding="utf-8")
        self.assertNotIn("r.name", html)
        self.assertIn("r.role === t.role", html)


class SettingsScreenTest(unittest.TestCase):
    def test_settings_screen_behaviour(self):
        """設定の画面の動き（打っている途中の鍵、モデルの一覧）を、ui/index.html の本物のコードを node で動かして確かめる。"""
        node = shutil.which("node")
        if not node:
            self.skipTest("node が無い")
        done = subprocess.run([node, "--test", str(ROOT / "tests" / "ui_settings_test.cjs")],
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
