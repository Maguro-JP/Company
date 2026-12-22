"""スマホの口: 数字が合ったスマホだけが依頼を積める。数字は 1 回で使い切り、切れ、総当たりで無効になる。"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient  # noqa: E402

from company import phone, tasks  # noqa: E402


class PhoneTest(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(phone, "STATE_PATH", d / "phone.json"),
                        mock.patch.object(tasks, "TASKS_PATH", d / "tasks.json")]
        for p in self.patches:
            p.start()
        self.client = TestClient(phone.app)

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_home_screen_icon_and_manifest(self):
        page = self.client.get("/").text
        self.assertIn('rel="apple-touch-icon" href="/icon.png"', page)   # iPhone のホーム画面のアイコン
        r = self.client.get("/icon.png")
        self.assertEqual((r.status_code, r.content[:4]), (200, b"\x89PNG"))   # 登録の前でもアイコンは取れる
        m = self.client.get("/manifest.webmanifest").json()
        self.assertEqual((m["start_url"], m["display"]), ("/", "standalone"))

    def test_unpaired_phone_can_do_nothing(self):
        self.assertEqual(self.client.get("/state").status_code, 401)
        self.assertEqual(self.client.post("/tasks", json={"title": "x"}).status_code, 401)
        self.assertEqual(tasks.listing(), [])

    def test_pair_then_request_then_see_it(self):
        code = phone.new_code()
        self.assertEqual(self.client.post("/pair", json={"code": "000000" if code != "000000" else "111111"}).status_code, 403)
        self.assertEqual(self.client.post("/pair", json={"code": code}).status_code, 200)
        r = self.client.post("/tasks", json={"title": "夜のうちに資料をまとめる", "kind": "資料", "night": True})
        self.assertEqual(r.status_code, 200)
        row = tasks.listing()[0]
        self.assertEqual((row["by"], row["kind"], row["night"], row["role"]), ("スマホ", "資料", True, "cmo"))
        st = self.client.get("/state").json()
        self.assertEqual(st["tasks"][0]["title"], "夜のうちに資料をまとめる")
        self.assertEqual(self.client.post("/tasks", json={"title": " "}).status_code, 400)
        # 数字は 1 回で使い切る。別のスマホは同じ数字では入れない
        self.assertEqual(TestClient(phone.app).post("/pair", json={"code": code}).status_code, 403)
        self.assertNotIn(code, (Path(phone.STATE_PATH)).read_text(encoding="utf-8"))

    def test_code_expires_and_locks_after_wrong_tries(self):
        code = phone.new_code(now=1000.0)
        self.assertIsNone(phone.pair(code, now=1000.0 + phone.CODE_TTL + 1))
        code = phone.new_code(now=2000.0)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(phone.MAX_TRIES):
            self.assertIsNone(phone.pair(wrong, now=2001.0))
        self.assertIsNone(phone.pair(code, now=2002.0))  # 正しい数字でも、もう通らない

    def test_forget_all_revokes(self):
        token = phone.pair(phone.new_code())
        self.assertTrue(phone.allowed(token))
        phone.forget_all()
        self.assertFalse(phone.allowed(token))

    def test_app_finds_the_pc_by_calling_out(self):
        """アプリが投げる呼びかけに、口の番号だけを答える。ほかの呼びかけには答えない。"""
        import socket
        beacon = phone.Beacon(tcp_port=8791, port=0)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(3)
                s.sendto(b"HELLO?", ("127.0.0.1", beacon.port))
                s.sendto(phone.PROBE, ("127.0.0.1", beacon.port))
                data, _ = s.recvfrom(64)
                self.assertEqual(data.decode("utf-8"), "COMPANY-PHONE! 8791")
                s.settimeout(0.3)
                with self.assertRaises(socket.timeout):
                    s.recvfrom(64)  # HELLO? への答えは来ていない
        finally:
            beacon.close()

    def test_phone_app_exposes_only_request_routes(self):
        paths = sorted(r.path for r in phone.app.routes)
        # 足したのはホーム画面のアイコンと manifest だけ（中身に秘密は無い）。設定・鍵・ファイル・道具の口は無い
        self.assertEqual(paths, ["/", "/icon.png", "/manifest.webmanifest", "/pair", "/state", "/tasks"])

    def test_page_is_read_from_the_program_side_not_the_workspace(self):
        """スマホのページはプログラム側（APP_ROOT）の ui/ にある。

        作業場（ROOT）から読むと、配布版では作業場に ui/ が写されていないため
        ページが開けない（FileNotFoundError で 500）。画面（server の UI_DIR）と同じ場所を見る。
        """
        from company import paths
        self.assertEqual(phone.PAGE, paths.APP_ROOT / "ui" / "phone.html")
        self.assertTrue(phone.PAGE.exists())


if __name__ == "__main__":
    unittest.main()
