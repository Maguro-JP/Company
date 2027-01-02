"""監視: 落ちたら一度だけ急ぎのトラブル対応を積み、戻ったら復旧の確認を積む。勤務は休憩中でもトラブルを先に拾う。"""
import http.server
import socketserver
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from company import monitor, server, tasks, workday  # noqa: E402


class MonitorTest(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(tasks, "TASKS_PATH", d / "t.json"),
                        mock.patch.object(monitor, "WATCHES_PATH", d / "w.json")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_down_once_then_recover(self):
        self.assertIn("error", monitor.add("なにか"))
        monitor.add("https://example.test/health", "本番")
        state = {"ok": True}
        probe = lambda row: (state["ok"], "HTTP 200" if state["ok"] else "HTTP 503")  # noqa: E731
        monitor.check_all(probe)
        self.assertEqual(tasks.listing(), [])
        state["ok"] = False
        self.assertEqual(monitor.check_all(probe), [])  # 1 回だけの失敗は、回線の途切れかもしれないので積まない
        self.assertEqual(tasks.listing(), [])
        self.assertEqual(len(monitor.check_all(probe)), 1)
        monitor.check_all(probe)  # 落ちたままでは積み増さない
        rows = tasks.listing()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["role"], rows[0]["priority"]), ("トラブル", "ops", 1))
        self.assertIn("HTTP 503", rows[0]["note"])
        state["ok"] = True
        monitor.check_all(probe)
        self.assertEqual(len(tasks.listing()), 2)

    def test_japanese_url_reaches_server_encoded_once(self):
        """日本語の URL は % の形で 1 回だけ変換して届き、既に % で書かれた物は二重に変換しない。"""
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        for path in ("/日本 語?q=監視&a=%20", "/%E6%97%A5%E6%9C%AC"):
            self.assertEqual(monitor._probe_url(base + path), (True, "HTTP 200"))
        self.assertEqual(seen, ["/%E6%97%A5%E6%9C%AC%20%E8%AA%9E?q=%E7%9B%A3%E8%A6%96&a=%20", "/%E6%97%A5%E6%9C%AC"])
        self.assertEqual(monitor._clean_url("https://日本.example:8443/a"), "https://xn--wgv71a.example:8443/a")

    def test_bad_target_does_not_stop_others(self):
        """HTTP でない返事、壊れた URL、確認の中の想定外の例外があっても、理由が残り、ほかの行の確認は進む。"""
        srv = socketserver.TCPServer(("127.0.0.1", 0), type("H", (socketserver.BaseRequestHandler,), {
            "handle": lambda h: (h.request.recv(1024), h.request.sendall(b"hello\r\n"))}))
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        # 前の版で登録できてしまった壊れた URL も、帳簿に残っている
        targets = [f"http://127.0.0.1:{srv.server_address[1]}/", "http://[bad", "http://" + "あ" * 80 + ".example/", "boom", "good"]
        monitor._save([{"id": str(i), "kind": "url", "target": t, "name": t, "status": "unknown", "detail": "",
                        "checked": "", "since": ""} for i, t in enumerate(targets)])

        def probe(row):
            if row["target"] == "boom":
                raise RuntimeError("想定外")
            return (True, "HTTP 200") if row["target"] == "good" else monitor._probe(row)

        monitor.check_all(probe)
        rows = monitor.listing()
        self.assertTrue(all(r["checked"] and r["detail"] for r in rows), rows)
        self.assertIn("HTTP の形ではありません", rows[0]["detail"])
        self.assertIn("URL の形", rows[1]["detail"])
        self.assertIn("URL の形", rows[2]["detail"])
        self.assertIn("想定外", rows[3]["detail"])
        self.assertEqual(rows[4]["status"], "ok")

    def test_add_rejects_what_cannot_be_watched(self):
        """http と https のほかの形と、壊れた URL は、足すときに理由を付けて断る。"""
        for target in ("file:///etc/passwd", "ftp://example.test/", "http://[bad", "http://", "http://example.test:abc/"):
            self.assertIn("error", monitor.add(target), target)
        self.assertIn("http", monitor.add("file:///etc/passwd")["error"])
        self.assertEqual(monitor.listing(), [])
        self.assertNotIn("error", monitor.add("https://ja.example.test/wiki/日本"))

    def test_unreadable_list_is_not_overwritten(self):
        """読めない watches.json は、足す・外す・確認のどれでも書き換えず、理由を返す。"""
        for broken in ('[{"id": "a", "target": "https://example.test/"},]', '{"id": "a"}', '["a"]'):
            monitor.WATCHES_PATH.write_text(broken, encoding="utf-8")
            self.assertIn("読めない", monitor.add("https://example.test/b").get("error", ""))
            self.assertIn("読めない", monitor.remove("a").get("error", ""))
            told = monitor.check_all(lambda row: (True, "HTTP 200"))
            self.assertIn("読めない", told[0]["detail"])
            self.assertEqual(monitor.check_all(lambda row: (True, "HTTP 200")), [])  # 同じ理由を 5 分おきに繰り返さない
            self.assertEqual(monitor.WATCHES_PATH.read_text(encoding="utf-8"), broken)
            shown = server.get_watches()   # 0 件に見せず、読めない理由を画面に渡す（B-047）
            self.assertEqual(shown["watches"], [])
            self.assertIn("読めない", shown["unreadable"])
            monitor.WATCHES_PATH.unlink()
            self.assertEqual(monitor.check_all(), [])  # 読めるようになったら、次に読めないときはまた知らせる

    def test_add_and_remove_during_check_survive(self):
        """確認の最中に足した監視は残り、外した監視は戻らず、外した監視のタスクも積まない。"""
        kept = monitor.add("https://a.example.test/")
        gone = monitor.add("https://b.example.test/")
        monitor.check_all(lambda row: (False, "HTTP 503"))
        before = len(tasks.listing())

        def probe(row):
            if row["id"] == kept["id"]:
                monitor.add("https://c.example.test/")
                monitor.remove(gone["id"])
            return row["id"] == kept["id"], "HTTP 200"

        monitor.check_all(probe)
        self.assertEqual([(r["target"], r["status"]) for r in monitor.listing()],
                         [("https://a.example.test/", "ok"), ("https://c.example.test/", "unknown")])
        self.assertFalse([t for t in tasks.listing()[before:] if "b.example" in t["title"]])

    def _rounds(self, probe, times=monitor.FAILS_TO_DOWN):
        for _ in range(times):
            monitor.check_all(probe)

    def test_flapping_does_not_pile_up_tasks(self):
        """落ちたり戻ったりを繰り返しても、片付いていない同じ監視先のタスクがあれば積み増さない。片付いたあとの障害は積む。"""
        monitor.add("https://a.example.test/", "本番")
        down, up = (lambda row: (False, "HTTP 503")), (lambda row: (True, "HTTP 200"))
        for _ in range(3):
            self._rounds(down)
            monitor.check_all(up)
        rows = tasks.listing()
        self.assertEqual(sorted(t["title"][:6] for t in rows), ["トラブル対応", "復旧の確認:"])
        for t in rows:
            tasks.update(t["id"], status="done")
        self._rounds(down)
        self.assertEqual(len(tasks.listing("todo")), 1)

    def test_lost_line_is_one_task(self):
        """外の監視先の全部に同時につながらないときは、回線の問題として 1 件だけ積み、戻っても監視先の数だけ積まない。"""
        for i in range(5):
            monitor.add(f"https://s{i}.example.test/")
        monitor.add("http://127.0.0.1:8940/")  # 自分のパソコンの中は、回線が切れても見える
        lost = lambda row: ("127.0.0.1" in row["target"], "つながりません: 圏外")  # noqa: E731
        for _ in range(3):
            self._rounds(lost)
            monitor.check_all(lambda row: (True, "HTTP 200"))
        self.assertEqual([(t["title"], t["priority"]) for t in tasks.listing()], [(monitor.LINE_TITLE, 1)])

        # 回線が戻っても落ちたままの監視先は、その監視先の障害として積む
        self._rounds(lost)
        monitor.check_all(lambda row: ("s0" not in row["target"], "つながりません: 拒否"))
        self.assertEqual([t["title"] for t in tasks.listing() if "s0" in t["title"]],
                         ["トラブル対応: https://s0.example.test/ が落ちています"])

    def test_single_target_down_is_real_trouble(self):
        """外の監視先が 1 件だけのときは、つながらなくても回線のせいと決めず、その監視先の障害として積む。"""
        monitor.add("https://a.example.test/", "本番")
        self._rounds(lambda row: (False, "つながりません: 拒否"))
        self.assertEqual([t["title"] for t in tasks.listing()], ["トラブル対応: 本番 が落ちています"])

    def test_unwritable_ledger_is_retried(self):
        """タスクの帳簿が読めず積めなかった障害は、理由を行に残し、帳簿が読めるようになったら積む。"""
        monitor.add("https://a.example.test/", "本番")
        down = lambda row: (False, "HTTP 503")  # noqa: E731
        tasks.TASKS_PATH.write_text("[{},]", encoding="utf-8")
        self._rounds(down)
        self.assertIn("タスクを積めませんでした", monitor.listing()[0]["detail"])
        tasks.TASKS_PATH.unlink()
        monitor.check_all(down)
        self.assertEqual(len(tasks.listing()), 1)

    def test_trouble_jumps_rest_and_night(self):
        day = workday.Day()
        now = datetime(2026, 11, 30, 10)
        day.reset(now.date().isoformat())
        day.rest_until = now + timedelta(minutes=20)
        u = {"id": "u", "title": "落ちた", "role": "ops"}
        self.assertEqual(workday.next_job(now, day, [], False, urgent=u)["id"], "u")
        self.assertEqual(workday.next_job(datetime(2026, 11, 30, 3), day, [], False, urgent=u)["id"], "u")
        self.assertIsNone(workday.next_job(now, day, [], True, urgent=u))  # 手が空くまで待つ


if __name__ == "__main__":
    unittest.main()
