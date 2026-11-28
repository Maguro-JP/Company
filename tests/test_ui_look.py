"""アニメーションとキャラクターは既定で ON。設定で OFF にでき、画面に切り替えがある。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from company import runner  # noqa: E402


class LookTest(unittest.TestCase):
    def test_defaults_on_and_patch_is_kept(self):
        self.assertIs(runner.DEFAULT_SETTINGS["ui_animation"], True)
        self.assertIs(runner.DEFAULT_SETTINGS["ui_characters"], True)

    def test_ui_has_switches(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(runner.DEFAULT_SETTINGS["ui_theme"], "system")
        for needle in ('id="uiTheme"', ':root[data-theme="light"]', 'prefers-color-scheme: light', 'id="uiAnimation"', 'id="uiCharacters"', "body.no-anim", "body.no-chara",
                       "ui_animation: $('uiAnimation').checked"):
            self.assertIn(needle, html)


if __name__ == "__main__":
    unittest.main()
