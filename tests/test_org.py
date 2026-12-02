"""会社の形（company/org.py、org.yaml）。5 段の木、席と役職の検証、API。"""

from __future__ import annotations
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  本物の登録簿から切り離す

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from company import org, partners, repos, runner, server  # noqa: E402


class OrgTest(unittest.TestCase):
    def test_default_tree_is_valid_and_five_levels(self):
        tree = org.load()
        known = {p["id"] for p in partners.load()}
        roles = {r["role"] for r in runner.list_roles()}
        self.assertEqual(org.validate(tree, known, roles), [])
        kinds = {n.get("kind") for _, n in org.walk(tree)}
        self.assertEqual(kinds, set(org.KINDS))
        self.assertEqual(tree["kind"], "holding")
        self.assertEqual(tree["name"], "Company")
        self.assertEqual({c["kind"] for c in tree["children"]}, {"company", "division"})
        self.assertIn("法務部門", [c["name"] for c in tree["children"]])
        # IDEAMAN は子会社ではなく社内の部署（企画部門）
        kikaku = next(c for c in tree["children"] if c["name"] == "企画部門")
        self.assertEqual(kikaku["kind"], "division")
        self.assertIn("ideaman", org.seat_index(tree))
        self.assertIn("企画部門", org.seat_index(tree)["ideaman"])
        # AtelIer は Designer 系の上に立つ（Designer 系は AtelIer の拡張）
        top = [c["name"] for c in tree["children"]]
        self.assertIn("AtelIer", top)
        self.assertNotIn("CharacterDesigner", top)
        atelier = next(c for c in tree["children"] if c["name"] == "AtelIer")
        under = {c["name"] for c in atelier["children"] if c.get("kind") == "company"}
        self.assertTrue({"CharacterDesigner", "3DDesigner", "FashionDesigner", "VirtualDesigner", "LogoDesigner", "EmblemDesigner", "StampMaker"} <= under)
        self.assertIn("ceo", tree["roles"])
        self.assertGreaterEqual(len(org.sections(tree)), 28)

    def test_every_seat_sits_in_exactly_one_section(self):
        tree = org.load()
        idx = org.seat_index(tree)
        for p in partners.load():
            self.assertIn(p["id"], idx, f"席 {p['id']} がどの課にも無い")

    def test_validate_reports_unknown_and_duplicate(self):
        tree = {"name": "x", "kind": "holding", "children": [
            {"name": "c", "kind": "company", "children": [
                {"name": "s1", "kind": "section", "seats": ["aas", "nope"], "roles": ["ceo", "king"]},
                {"name": "s2", "kind": "section", "seats": ["aas"]},
                {"name": "bad", "kind": "team"},
            ]}]}
        errs = org.validate(tree, {"aas"}, {"ceo"})
        joined = "\n".join(errs)
        self.assertIn("nope", joined)
        self.assertIn("king", joined)
        self.assertIn("にもあります", joined)
        self.assertIn("team", joined)

    def test_annotate_counts_alive_and_planned(self):
        tree = {"name": "h", "kind": "holding", "children": [
            {"name": "s", "kind": "section", "seats": ["a", "b", "c"]}]}
        probes = {"a": {"id": "a", "name": "A", "alive": True}, "b": {"id": "b", "name": "B", "alive": False},
                  "c": {"id": "c", "name": "C", "alive": False, "planned": True}}
        out = org.annotate(tree, probes)
        self.assertEqual((out["total"], out["alive"], out["planned"]), (3, 1, 1))
        self.assertEqual(out["label"], "親会社")
        self.assertEqual(out["children"][0]["label"], "課")

    def test_api_get_and_rejects_bad_tree(self):
        client = TestClient(server.app)
        r = client.get("/api/org").json()
        self.assertEqual(r["tree"]["kind"], "holding")
        self.assertEqual(r["errors"], [])
        bad = client.post("/api/org", json={"tree": {"name": "x", "kind": "holding", "children": [
            {"name": "s", "kind": "section", "seats": ["nope"]}]}})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("nope", bad.json()["detail"])


class OrgSaveRoundTripTest(unittest.TestCase):
    """GET で返った木（生成分と画面用の値を含む）をそのまま保存しても、生成分が手書きに焼き込まれないこと。

    POST /api/org は受け取った木をそのまま org.yaml に書く。読み込みは生成分を毎回足すので、
    生成分を含む木を保存すると次回の読み込みで二重になる（報告書 #11 の再現）。"""

    def test_saving_loaded_tree_keeps_generated_out_of_manual_file(self):
        with tempfile.TemporaryDirectory() as d:
            manual = Path(d) / "org.yaml"
            gen = Path(d) / "org.generated.yaml"
            org.save({"name": "Company", "kind": "holding", "children": [
                {"name": "手書き部門", "kind": "division", "children": []}]}, manual)
            repos.write_generated([{"name": "ゲームグループ", "kind": "division", "generated": True,
                                    "children": [{"name": "TrendGame", "kind": "company", "repo": "o/TrendGame",
                                                  "seats": [], "children": []}]}], gen)
            with mock.patch.object(repos, "GENERATED_PATH", gen):
                tree = org.load(manual)
                self.assertEqual([c["name"] for c in tree["children"]].count("ゲームグループ"), 1)
                # 画面が受け取る形（annotate 済み）を、そのまま保存する往復
                org.save(org.annotate(tree, {}), manual)
                again = org.load(manual)
            names = [c["name"] for c in again["children"]]
            self.assertEqual(names.count("ゲームグループ"), 1, "生成分が org.yaml に焼き込まれて二重になった")
            self.assertEqual(names.count("手書き部門"), 1)
            saved = yaml.safe_load(manual.read_text(encoding="utf-8"))
            self.assertEqual([c["name"] for c in saved["children"]], ["手書き部門"])
            self.assertNotIn("label", saved, "画面用の値が org.yaml に残った")
            self.assertNotIn("total", saved, "画面用の値が org.yaml に残った")


if __name__ == "__main__":
    unittest.main()


class AgentStaffTest(unittest.TestCase):
    """課に付いている作業用エージェントには、みな社員の絵がある（会社の画面に並ぶ）。"""

    def test_every_agent_in_the_tree_has_staff_art(self):
        import json
        root = Path(__file__).resolve().parents[1]
        staff = json.loads((root / "ui" / "staff" / "staff.json").read_text(encoding="utf-8"))
        by_agent = {s["agent"]: s for s in staff if s.get("agent")}
        agents = {a for _, n in org.walk(org.load()) for a in n.get("agents") or []}
        self.assertTrue(agents)
        for a in agents:
            self.assertIn(a, by_agent, f"作業用エージェント {a} に社員の絵が無い")
            self.assertTrue((root / "ui" / by_agent[a]["art"].lstrip("/")).exists())


class GeneralStaffTest(unittest.TestCase):
    """子会社と社内の部門には一般社員がいて、クリエイター部門には作る人がそろっている。"""

    def test_staff_ids_have_art_and_creators_are_six(self):
        import json
        root = Path(__file__).resolve().parents[1]
        staff = json.loads((root / "ui" / "staff" / "staff.json").read_text(encoding="utf-8"))
        by_company = {}
        for s in staff:
            if s.get("company"):
                by_company.setdefault(s["company"], []).append(s)
        tree = org.load()
        for trail, n in org.walk(tree):
            if n.get("staff_id"):
                self.assertIn(n["staff_id"], by_company, f"{'/'.join(trail)} に社員がいない")
                for s in by_company[n["staff_id"]]:
                    self.assertTrue((root / "ui" / s["art"].lstrip("/")).exists(), s["art"])
        for name in ("検品部門", "セキュリティ部門", "法務部門", "クリエイター部門"):
            node = next(c for c in tree["children"] if c["name"] == name)
            self.assertTrue(node.get("staff_id"), name)
        self.assertEqual(len(by_company["creators"]), 6)
