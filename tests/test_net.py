"""外へつなぐ入口（company/net.py）が、http と https のほかの形の URL を開かないこと。

urlopen は file: も開く。設定や相手の返事から来た URL をそのまま渡すと、手元のファイルを読む口になるので、
開く前に形を確かめる。断るときは、呼ぶ側が既に受けている URLError で知らせる（新しい例外で実行を落とさない）。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import net  # noqa: E402  上で検索パスを足してから読む


class CheckUrlTest(unittest.TestCase):
    def test_http_and_https_pass(self):
        for url in ("http://127.0.0.1:8765/api/state", "https://example.com/v1/models", "HTTPS://EXAMPLE.COM/"):
            self.assertEqual(net.check_url(url), url)

    def test_other_schemes_are_refused_as_url_error(self):
        for url in ("file:///etc/hostname", "ftp://example.com/x", "data:text/plain,hi", "", "example.com/no-scheme"):
            with self.assertRaises(urllib.error.URLError, msg=url):
                net.check_url(url)

    def test_urlopen_does_not_read_a_local_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("secret")
        self.addCleanup(Path(f.name).unlink)
        with self.assertRaises(urllib.error.URLError):
            net.urlopen(Path(f.name).as_uri(), timeout=1)
        with self.assertRaises(urllib.error.URLError):
            net.urlopen(urllib.request.Request(Path(f.name).as_uri()), timeout=1)

    def test_every_module_opens_urls_through_here(self):
        """ほかのモジュールが urllib を直に開くと、形の確かめを抜ける。起動の確かめ（app.py）は、自分の番地だけなので除く。"""
        company = Path(net.__file__).parent
        direct = [p.name for p in sorted(company.glob("*.py")) if p.name != "net.py"
                  and ("request.urlopen(" in p.read_text(encoding="utf-8") or "import urlopen" in p.read_text(encoding="utf-8"))]
        self.assertEqual(direct, [])


class LoopbackTest(unittest.TestCase):
    def test_this_pc_is_reached_without_the_proxy(self):
        """PC にプロキシの設定があっても、127.0.0.1 の口には直につなぐ。外あてはプロキシに任せる。"""
        import http.server
        import threading
        from unittest import mock

        class Hello(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_):
                pass
        with http.server.HTTPServer(("127.0.0.1", 0), Hello) as srv, \
             mock.patch.dict("os.environ", {"http_proxy": "http://127.0.0.1:9", "no_proxy": ""}):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with net.urlopen(f"http://127.0.0.1:{srv.server_port}/", timeout=5) as res:
                    self.assertEqual(res.read(), b"ok")
                with self.assertRaises(OSError):
                    net.urlopen("http://example.invalid/", timeout=5)
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
