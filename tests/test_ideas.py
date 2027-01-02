"""社員が案を出して選ぶ仕組みの検証。"""

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  本物の登録簿から切り離す
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from company import ideas


class IdeasTest(unittest.TestCase):
    """案を出す・溜める・二度出さない・評価する・指示にする。IDEAMAN が無くても会社の状態と材料から出る。"""

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "ideas.jsonl"

    def test_generate_without_ideaman_gives_insights_and_sparks(self):
        with mock.patch.object(ideas, "from_ideaman", return_value=[]):
            r = ideas.generate(6, path=self.path, seed=3)
        self.assertEqual(len(r["made"]), 6)
        self.assertTrue(set(r["sources"]) <= {"気づき", "着想"})
        for m in r["made"]:
            self.assertTrue(m["text"].endswith("。"))
            self.assertIn(m["kind"], {"提案", "問い"})
        self.assertEqual(len(ideas.listing(path=self.path)), 6)

    def test_same_text_is_not_stored_twice(self):
        rows = []
        self.assertIsNotNone(ideas._add(rows, "同じ案。", "提案", "着想"))
        self.assertIsNone(ideas._add(rows, "同じ案。", "提案", "着想"))

    def test_ideaman_ideas_come_first_and_rating_is_returned(self):
        calls = []

        def fake_call(partner, name, args):
            calls.append((name, args))
            if name == "ideaman_receive_idea":
                return {"content": [{"type": "text", "text": json.dumps({"id": 42, "text": "通知の順番を逆にする。"}, ensure_ascii=False)}]}
            return {"content": [{"type": "text", "text": "ok"}]}

        partner = {"id": "ideaman", "mcp": {"command": ["python"], "cwd": "/x"}}
        with mock.patch.object(ideas, "_ideaman", return_value=partner), mock.patch("company.partners.call_tool", side_effect=fake_call):
            r = ideas.generate(3, path=self.path, seed=1)
            first = r["made"][0]
            self.assertEqual(first["source"], "IDEAMAN")
            self.assertEqual(first["ideaman_id"], 42)
            rated = ideas.rate(first["id"], 1, path=self.path)
        self.assertEqual(rated["score"], 1)
        self.assertIn(("ideaman_rate_idea", {"idea_id": 42, "score": 1}), calls)

    def test_rating_returned_flag_is_saved_to_the_file(self):
        """評価を IDEAMAN に返した印（returned）が、保存の後に書かれていてファイルに残らなかった。"""
        def fake_call(partner, name, args):
            if name == "ideaman_receive_idea":
                return {"content": [{"type": "text", "text": json.dumps({"id": 7, "text": "並びを逆にする。"}, ensure_ascii=False)}]}
            return {"content": [{"type": "text", "text": "ok"}]}

        partner = {"id": "ideaman", "mcp": {"command": ["python"], "cwd": "/x"}}
        with mock.patch.object(ideas, "_ideaman", return_value=partner), mock.patch("company.partners.call_tool", side_effect=fake_call):
            first = ideas.generate(1, path=self.path, seed=1)["made"][0]
            ideas.rate(first["id"], 1, path=self.path)
        saved = next(r for r in ideas._load(self.path) if r["id"] == first["id"])
        self.assertTrue(saved.get("returned"))

    def test_adopt_turns_idea_into_an_instruction(self):
        with mock.patch.object(ideas, "from_ideaman", return_value=[]):
            r = ideas.generate(3, path=self.path, seed=2)
        a = ideas.adopt(r["made"][0]["id"], path=self.path)
        self.assertTrue(a["instruction"])
        self.assertIn(a["role"], {"ceo", "cto"})
        self.assertEqual(ideas.listing(path=self.path)[-1]["status"] if False else
                         next(x for x in ideas.listing(path=self.path) if x["id"] == a["id"])["status"], "adopted")

    def test_unknown_id(self):
        self.assertIn("error", ideas.rate("nope", 1, path=self.path))
        self.assertIn("error", ideas.adopt("nope", path=self.path))

    def test_changes_made_while_generating_are_kept(self):
        ideas._save([{"id": "a", "text": "案。", "kind": "提案", "status": "new", "score": 0}], self.path)

        def slow(n):
            ideas.adopt("a", path=self.path)   # 案を待っている間に、オーナーが採用した
            return []
        with mock.patch.object(ideas, "from_ideaman", side_effect=slow):
            made = ideas.generate(2, path=self.path, seed=1)["made"]
        rows = ideas._load(self.path)
        self.assertEqual(rows[0]["status"], "adopted")
        self.assertEqual(len(rows), 1 + len(made))

    def test_line_that_cannot_be_read_is_not_thrown_away(self):
        good = json.dumps({"id": "a", "text": "案。", "kind": "提案", "status": "new", "score": 0}, ensure_ascii=False)
        broken = '{"id": "b", "text": "手で直した案。",}'
        self.path.write_text(good + "\n" + broken + "\n", encoding="utf-8")
        ideas.rate("a", 1, path=self.path)
        self.assertIn(broken, self.path.read_text(encoding="utf-8").splitlines())
        self.assertEqual([r["score"] for r in ideas._load(self.path)], [1])


if __name__ == "__main__":
    unittest.main()
