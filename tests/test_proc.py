"""裏で起こす処理は全部ウィンドウを出さない。付け忘れると、pythonw のアプリで黒いウィンドウがちらつく。"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from company import proc  # noqa: E402

# 人に見せるために起こす物（更新の Setup、フォルダを開く）は隠さない
VISIBLE = ('subprocess.Popen([str(setup)]', 'subprocess.Popen(["open"', 'subprocess.Popen(["xdg-open"')


class NoWindowTest(unittest.TestCase):
    def test_every_spawn_is_hidden(self):
        missing = []
        for path in [ROOT / "app.py", *sorted((ROOT / "company").glob("*.py"))]:
            text = path.read_text(encoding="utf-8")
            for m in re.finditer(r"subprocess\.(?:run|Popen|check_output|call)\(", text):
                if text[m.start():].startswith(VISIBLE):
                    continue
                depth, i = 0, m.end() - 1
                while True:  # 呼び出しの閉じ括弧まで
                    depth += {"(": 1, ")": -1}.get(text[i], 0)
                    if depth == 0:
                        break
                    i += 1
                if "hidden()" not in text[m.start():i]:
                    missing.append(f"{path.name}:{text.count(chr(10), 0, m.start()) + 1}")
        self.assertEqual(missing, [], "**hidden() を付ける（company/proc.py）")

    def test_hidden_is_empty_off_windows_and_flags_on_windows(self):
        if sys.platform == "win32":
            self.assertIn("creationflags", proc.hidden())
        else:
            self.assertEqual(proc.hidden(), {})


if __name__ == "__main__":
    unittest.main()
