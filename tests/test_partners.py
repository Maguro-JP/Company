"""同じ作者のツールとの連携（company/partners.py）。

本物の相手（NetVision、AdaptiveAIStudio）はこの環境に無いので、
標準入出力の偽の MCP サーバーと、Company 自身の /mcp（HTTP）で経路を通す。"""

from __future__ import annotations
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  本物の登録簿から切り離す

import http.server
import io
import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from company import partners, server  # noqa: E402

FAKE_MCP = textwrap.dedent('''
    import json, sys
    for line in sys.stdin:
        m = json.loads(line)
        if "id" not in m:
            continue
        if m["method"] == "initialize":
            r = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "1"}}
        elif m["method"] == "tools/list":
            r = {"tools": [{"name": "device_summary", "description": "台帳の内訳", "inputSchema": {"type": "object", "properties": {}}}]}
        elif m["method"] == "tools/call":
            r = {"content": [{"type": "text", "text": json.dumps({"total": 3, "args": m["params"]["arguments"]})}], "isError": False}
        else:
            r = None
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}) + "\\n")
        sys.stdout.flush()
''')


# 初期化に答えないまま生き続ける相手と、道具の呼び出しだけ遅い相手
SILENT_MCP = "import sys, time\nfor line in sys.stdin:\n    time.sleep(600)\n"
SLOW_MCP = FAKE_MCP.replace('elif m["method"] == "tools/call":', 'elif m["method"] == "tools/call":\n        import time; time.sleep(3)')


class SilentPartnerTest(unittest.TestCase):
    """黙る相手・遅い相手がいても、上限の時間で戻り、ほかの要求を止めない。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        for p in (mock.patch.object(partners, "builtin", return_value=[]),
                  mock.patch.object(partners, "PARTNERS_FILE", self.dir / "partners.json"),
                  mock.patch.object(partners, "LIST_TIMEOUT", 1.0, create=True),
                  mock.patch.object(partners, "_silent", {}, create=True)):
            p.start()
            self.addCleanup(p.stop)

    def spec(self, name, text):
        path = self.dir / f"{name}.py"
        path.write_text(text, encoding="utf-8")
        return {"command": [sys.executable, "-I", str(path)], "cwd": self.tmp.name}

    def within(self, seconds, fn):
        """fn を別スレッドで動かし、seconds 秒で戻らなければ落とす（直っていないときに試験ごと固まらないため）。"""
        box = []

        def work():
            try:
                box.append(fn())
            except Exception as exc:  # noqa: BLE001  呼んだ側で型を見る
                box.append(exc)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(seconds)
        self.assertFalse(t.is_alive(), f"{seconds} 秒たっても戻りません")
        return box[0]

    def test_silent_stdio_partner_is_an_error_and_its_process_is_stopped(self):
        """初期化に答えない相手は、上限の時間で PartnerError になり、起こした処理も残らない。"""
        started = []
        real = partners.subprocess.Popen

        def popen(*a, **k):
            started.append(real(*a, **k))
            return started[-1]
        with mock.patch.object(partners.subprocess, "Popen", popen):
            got = self.within(8, lambda: partners.list_tools({"id": "x", "mcp": self.spec("silent", SILENT_MCP)}))
        self.assertIsInstance(got, partners.PartnerError)
        self.assertIsNotNone(started[0].poll())

    @unittest.skipIf(sys.platform == "win32", "sh で包む形は Windows に無い")
    def test_silent_grandchild_does_not_hold_the_caller(self):
        """.bat のように、起こした処理のさらに子が黙っていても戻る（パイプを子が握り続けるため）。"""
        inner = self.spec("silent", SILENT_MCP)["command"]
        spec = {"command": ["sh", "-c", " ".join(inner) + "; true"], "cwd": self.tmp.name}
        got = self.within(8, lambda: partners.list_tools({"id": "x", "mcp": spec}))
        self.assertIsInstance(got, partners.PartnerError)

    def test_noisy_stderr_does_not_block_the_partner(self):
        """標準エラーに大量に書く相手が、パイプの詰まりで黙ったままにならない。"""
        noisy = "import sys\nsys.stderr.write('x' * 300000)\nsys.stderr.flush()\n" + FAKE_MCP
        with mock.patch.object(partners, "LIST_TIMEOUT", 10.0, create=True):
            got = self.within(15, lambda: partners.list_tools({"id": "x", "mcp": self.spec("noisy", noisy)}))
        self.assertEqual([t["name"] for t in got], ["device_summary"])

    def test_http_partner_that_drips_forever_is_an_error(self):
        """少しずつ送り続けて終わらない HTTP の相手も、合計の時間で切る。"""
        stop = threading.Event()
        self.addCleanup(stop.set)

        def drip(h):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            while not stop.wait(0.2):
                h.wfile.write(b": ping\n\n")
                h.wfile.flush()
        url = serve(self, drip)
        got = self.within(8, lambda: partners.list_tools({"id": "x", "mcp": {"url": url}}))
        self.assertIsInstance(got, partners.PartnerError)

    def test_silence_is_remembered_and_the_partner_comes_back(self):
        """黙った相手は少しのあいだ起こし直さず、時間が過ぎて答えれば、起動し直さなくても戻る。"""
        partner = {"id": "x", "name": "X", "mcp": self.spec("p", SILENT_MCP)}
        first = self.within(8, lambda: partners.probe(partner))
        self.assertIn("mcp_error", first)
        with mock.patch.object(partners, "McpClient", side_effect=AssertionError("起こし直した")):
            self.assertIn("mcp_error", partners.probe(partner))
        self.spec("p", FAKE_MCP)
        with mock.patch.object(partners, "SILENT_TTL", 0.0, create=True), mock.patch.object(partners, "LIST_TIMEOUT", 10.0, create=True):
            back = self.within(15, lambda: partners.probe(partner))
        self.assertEqual(back["tool_names"], ["device_summary"])

    def test_other_requests_answer_while_a_slow_partner_tool_runs(self):
        """/mcp が遅い相手の道具を待つあいだも、画面の使う API が 1 秒以内に返る。"""
        partners.save_extra([{"id": "slow", "name": "遅い", "mcp": self.spec("slow", SLOW_MCP)}])
        with mock.patch.object(partners, "LIST_TIMEOUT", 10.0, create=True), TestClient(server.app) as client:
            client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            box = []
            t = threading.Thread(target=lambda: box.append(client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "slow__device_summary", "arguments": {}}}).json()))
            t.start()
            time.sleep(0.7)
            began = time.monotonic()
            code = client.get("/api/workday").status_code
            took = time.monotonic() - began
            running = t.is_alive()
            t.join(20)
        self.assertEqual(code, 200)
        self.assertTrue(running, "遅い道具が先に終わっていて、待つあいだを見ていません")
        self.assertLess(took, 1.0)
        self.assertFalse(box[0]["result"]["isError"])


def serve(case, reply):
    """reply(handler) で返事を書く偽の HTTP の相手を立て、URL を返す。試験の終わりに閉じる。"""
    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                reply(self)
            except OSError:
                pass  # 呼び手が先に切った

        do_GET = do_POST

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    case.addCleanup(srv.server_close)
    case.addCleanup(srv.shutdown)
    return f"http://127.0.0.1:{srv.server_port}/mcp"


class BrokenPartnerTest(unittest.TestCase):
    """壊れた返事をする相手が 1 つあっても、理由をその相手の行に出し、ほかの相手は使える。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        for p in (mock.patch.object(partners, "builtin", return_value=[]),
                  mock.patch.object(partners, "PARTNERS_FILE", self.dir / "partners.json")):
            p.start()
            self.addCleanup(p.stop)
        script = self.dir / "fake_mcp.py"
        script.write_text(FAKE_MCP, encoding="utf-8")
        self.good = {"id": "ledger", "name": "台帳", "mcp": {"command": [sys.executable, "-I", str(script)], "cwd": self.tmp.name}}

    def http(self, body):
        def reply(h):
            h.send_response(200)
            h.end_headers()
            h.wfile.write(body)
        return serve(self, reply)

    def raw(self, data):
        """HTTP でない返事をする口。"""
        return serve(self, lambda h: h.wfile.write(data))

    def test_broken_partner_does_not_take_the_others_down(self):
        """HTML、配列、形の違う結果、HTTP でない返事、形の違う口のどれでも、API と道具の一覧が残る。"""
        result = b'{"jsonrpc": "2.0", "id": 1, "result": %s}'
        entries = {
            "html": {"mcp": {"url": self.http(b"<html>login</html>")}},
            "array": {"mcp": {"url": self.http(b"[1, 2]")}},
            "error_text": {"mcp": {"url": self.http(b'{"id": 1, "error": "no"}')}},
            "result_text": {"mcp": {"url": self.http(result % b'"ok"')}},
            "tools_text": {"mcp": {"url": self.http(result % b'{"tools": "x"}')}},
            "tools_noname": {"mcp": {"url": self.http(result % b'{"tools": [{}]}')}},
            "not_http": {"mcp": {"url": self.raw(b"hello\r\n")}},
            "bad_url": {"mcp": {"url": "ただの文"}},
            "headers_text": {"mcp": {"url": self.http(result % b"{}"), "headers": "x"}},
            "http_500": {"mcp": {"url": serve(self, lambda h: h.send_error(500, "down"))}},
            "url_number": {"mcp": {"url": 5}},
            "command_number": {"mcp": {"command": [1], "cwd": self.tmp.name}},
        }
        partners.save_extra([{"id": k, **v} for k, v in entries.items()] + [self.good])
        client = TestClient(server.app, raise_server_exceptions=False)
        listed = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(listed.status_code, 200)
        self.assertIn("ledger__device_summary", [t["name"] for t in listed.json()["result"]["tools"]])
        got = client.get("/api/partners")
        self.assertEqual(got.status_code, 200)
        rows = {p["id"]: p for p in got.json()["partners"]}
        self.assertEqual(rows["ledger"]["tools"], 1)
        for pid in entries:
            with self.subTest(pid):
                self.assertTrue(rows[pid].get("mcp_error"), rows[pid])
                self.assertFalse(rows[pid]["alive"])
        self.assertEqual(client.get("/api/org").status_code, 200)

    def test_another_app_on_the_same_port_is_not_the_partner(self):
        """NetVision と IDEAMAN は既定の口が同じ（8000）。動いている方だけを、つながっていると出す。

        NetVision は、画面を同じ口から配ると、知らないパスに画面の HTML を 200 で返す。配らなければ 404 を返す。
        IDEAMAN は、知らないパスに 404 を返す。"""
        known = {"netvision": "/api/v1/dashboard/summary", "ideaman": "/api/stock"}
        for running, screen in (("netvision", True), ("netvision", False), ("ideaman", False)):
            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_GET(self):
                    here = self.path == known[running]
                    body = b'{"count": 1}' if here else b"<!doctype html><title>NetVision</title>" if screen else b'{"detail": "Not Found"}'
                    self.send_response(200 if here or screen else 404)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with self.subTest(running=running, screen=screen):
                    for p in (x for x in partners.builtin() if x["id"] in known):
                        p = {**p, "mcp": None, "http": {**p["http"], "base_url": f"http://127.0.0.1:{srv.server_port}"}}
                        out = partners.probe(p)
                        self.assertEqual(out["alive"], p["id"] == running, out["detail"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_http_probe_of_a_non_http_port_is_a_reason(self):
        """画面の口が HTTP でない返事や読めない URL でも、probe は落ちずに理由を出す。"""
        for base in (self.raw(b"hello\r\n"), "ただの文", 5):
            with self.subTest(base):
                out = partners.probe({"id": "x", "http": {"base_url": base}})
                self.assertFalse(out["alive"])
                self.assertTrue(out["detail"])
        out = partners.probe({"id": "x", "files": {"dir": self.tmp.name, "glob": "/abs/*"}})
        self.assertFalse(out["alive"])
        self.assertIn("置き場を読めません", out["detail"])

    def test_malformed_entry_fields_are_dropped_with_a_reason(self):
        """口が辞書でない項目は、既定の口を壊さず、理由つきで一覧に残る。"""
        partners.save_extra([{"id": "a", "http": "http://127.0.0.1:9"}, {"id": ["x"]}, self.good])
        base = {"id": "a", "name": "A", "files": {"dir": self.tmp.name}}
        with mock.patch.object(partners, "builtin", return_value=[base]):
            rows = {p["id"]: partners.probe(p) for p in partners.load()}
        self.assertEqual(set(rows), {"a", "ledger"})
        self.assertTrue(rows["a"]["alive"])
        self.assertIn("http", rows["a"]["detail"])

    def test_broken_call_result_is_a_text_for_the_role(self):
        """道具の呼び出しの返事の形が違っても、役職には失敗の文が返り、例外で実行を落とさない。"""
        bad = FAKE_MCP.replace('[{"type": "text", "text": json.dumps({"total": 3, "args": m["params"]["arguments"]})}]', '["x"]')
        self.assertNotEqual(bad, FAKE_MCP)
        (self.dir / "fake_mcp.py").write_text(bad, encoding="utf-8")
        partners.save_extra([self.good])
        text = partners.toolset(fresh=True)["ledger__device_summary"][1]({})
        self.assertIn("が失敗しました", text)

    def test_non_utf8_output_is_a_partner_error(self):
        """UTF-8 でない文を返す標準入出力の相手（Windows の cp932 など）も PartnerError になる。"""
        (self.dir / "fake_mcp.py").write_text(
            "import sys\nsys.stdin.readline()\nsys.stdout.buffer.write(b'\\x91\\xe4\\n')\nsys.stdout.flush()\n", encoding="utf-8")
        with self.assertRaises(partners.PartnerError):
            partners.list_tools(self.good)


class StdioMcpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.script = Path(self.tmp.name) / "fake_mcp.py"
        self.script.write_text(FAKE_MCP, encoding="utf-8")
        self.spec = {"command": [sys.executable, "-I", str(self.script)], "cwd": self.tmp.name}

    def tearDown(self):
        self.tmp.cleanup()

    def test_list_and_call_over_stdio(self):
        with partners.McpClient(self.spec) as c:
            self.assertEqual(c.server_info.get("name"), "fake")
            tools = c.list_tools()
            self.assertEqual([t["name"] for t in tools], ["device_summary"])
            out = c.call("device_summary", {"q": "core"})
        self.assertFalse(out["isError"])
        self.assertIn('"total": 3', out["content"][0]["text"])

    def test_dead_command_is_a_partner_error(self):
        spec = {"command": [sys.executable, "-c", "import sys; sys.exit(3)"], "cwd": self.tmp.name}
        with self.assertRaises(partners.PartnerError):
            with partners.McpClient(spec):
                pass

    def test_toolset_names_tools_by_partner(self):
        entries = [{"id": "ledger", "name": "台帳", "mcp": self.spec}]
        with mock.patch.object(partners, "builtin", return_value=[]), \
             mock.patch.object(partners, "PARTNERS_FILE", Path(self.tmp.name) / "partners.json"):
            partners.save_extra(entries)
            tools = partners.toolset()
            self.assertIn("ledger__device_summary", tools)
            spec, fn = tools["ledger__device_summary"]
            self.assertTrue(spec.description.startswith("[台帳]"))
            text = fn({"q": "x"})
        self.assertIn('"total": 3', text)

    def test_probe_reports_tools_and_dead_http(self):
        p = {"id": "ledger", "name": "台帳", "http": {"base_url": "http://127.0.0.1:9", "probe": "/x"}, "mcp": self.spec}
        out = partners.probe(p)
        self.assertEqual(out["tools"], 1)
        self.assertTrue(out["alive"])
        # MCP でつながっていれば、常駐していない HTTP の口の失敗を前に出さない（動いている相手が落ちて見えるため）
        self.assertIn("MCP でつながっています", out["detail"])
        self.assertNotIn("つながりません", out["detail"])


class HttpMcpTest(unittest.TestCase):
    """Company 自身の /mcp を相手に見立てて、HTTP の経路を通す。"""

    def test_http_client_against_company_mcp(self):
        client = TestClient(server.app)

        def fake_urlopen(req, timeout=0):
            r = client.post(req.full_url, content=req.data, headers=dict(req.header_items()))

            class Resp:
                status = r.status_code
                headers = r.headers

                _body = io.BytesIO(r.content)

                def read1(self, n=-1):
                    return self._body.read1(n)

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False
            return Resp()

        with mock.patch.object(partners.urllib.request, "urlopen", fake_urlopen):
            with partners.McpClient({"url": "http://testserver/mcp"}) as c:
                names = [t["name"] for t in c.list_tools()]
                out = c.call("list_roles", {})
        self.assertIn("start_cycle", names)
        self.assertIn("roles", out["content"][0]["text"])


class AasRegisterTest(unittest.TestCase):
    def test_writes_company_into_mcp_servers_and_keeps_others(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "aas.config.json"
            path.write_text(json.dumps({"model": "x", "mcp": {"servers": {"github": {"url": "https://g/"}}}}), encoding="utf-8")
            r = partners.register_with_aas("http://127.0.0.1:8765/mcp", path)
            self.assertTrue(r["changed"])
            got = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(got["model"], "x")
            self.assertEqual(got["mcp"]["servers"]["github"], {"url": "https://g/"})
            self.assertEqual(got["mcp"]["servers"]["company"], {"url": "http://127.0.0.1:8765/mcp", "enabled": True})
            again = partners.register_with_aas("http://127.0.0.1:8765/mcp", path)
            self.assertFalse(again["changed"])

    def test_broken_json_is_reported_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "aas.config.json"
            path.write_text("{oops", encoding="utf-8")
            r = partners.register_with_aas("http://x/mcp", path)
            self.assertIn("error", r)
            self.assertEqual(path.read_text(encoding="utf-8"), "{oops")

    def test_config_path_follows_aas_order(self):
        self.assertEqual(partners.aas_config_path({"AAS_CONFIG": "/c/a.json"}), Path("/c/a.json"))
        self.assertEqual(partners.aas_config_path({"AAS_HOME": "/h"}), Path("/h/aas.config.json"))
        self.assertEqual(partners.aas_config_path({"USERPROFILE": "/u"}), Path("/u/.aas/aas.config.json"))


class PartnersApiTest(unittest.TestCase):
    def test_list_and_register_endpoints(self):
        client = TestClient(server.app)
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"AAS_CONFIG": str(Path(d) / "aas.config.json")}):
                r = client.get("/api/partners").json()
                ids = [p["id"] for p in r["partners"]]
                self.assertEqual(ids[:4], ["aas", "netvision", "atelier", "characterdesigner"])  # AtelIer が Designer 系の上
                self.assertIn("ciel", ids)
                planned = [p for p in r["partners"] if p["planned"]]
                self.assertIn("video_gen", [p["id"] for p in planned])
                self.assertIn("tts", [p["id"] for p in planned])
                self.assertEqual(len(planned), len(partners.PLANNED_SEATS))
                self.assertTrue(all(p["dept"] for p in r["partners"] if p["id"] != "ciel" or True))
                self.assertTrue(all(not p["alive"] for p in planned))
                reg = client.post("/api/partners/aas/register").json()
                self.assertEqual(reg["url"], "http://testserver/mcp")
                self.assertTrue(Path(reg["path"]).exists())
        self.assertEqual(client.get("/api/partners/nope/tools").status_code, 404)
        self.assertEqual(client.get("/api/partners/ciel/tools").json()["tools"], [])


if __name__ == "__main__":
    unittest.main()


class DiscoveryTest(unittest.TestCase):
    def test_netvision_found_from_bat_or_backend_without_user_input(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "NetVision"
            (root / "backend" / "app").mkdir(parents=True)
            (root / "backend" / "app" / "mcp_server.py").write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"NETVISION_HOME": str(root)}):
                got = partners.find_netvision_mcp()
            self.assertEqual(got["cwd"], str(root / "backend"))
            self.assertEqual(got["command"][1:], ["-m", "app.mcp_server"])
            (root / "NetVision-mcp.bat").write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"NETVISION_HOME": str(root)}):
                got = partners.find_netvision_mcp()
            self.assertEqual(got["command"], [str(root / "NetVision-mcp.bat")])

    def test_auto_register_only_when_aas_is_installed(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "nope" / "aas.config.json"
            with mock.patch.dict(os.environ, {"AAS_CONFIG": str(cfg)}):
                self.assertIsNone(partners.auto_register_aas("http://127.0.0.1:1/mcp"))
                self.assertFalse(cfg.exists())
            cfg.parent.mkdir()
            with mock.patch.dict(os.environ, {"AAS_CONFIG": str(cfg)}):
                r = partners.auto_register_aas("http://127.0.0.1:1/mcp")
            self.assertTrue(r["changed"])
            self.assertIn("company", json.loads(cfg.read_text(encoding="utf-8"))["mcp"]["servers"])


class AggregateMcpTest(unittest.TestCase):
    """Company の /mcp を 1 つ繋げば、子会社の道具も出る（売り）。偽の標準入出力の MCP で。"""

    def test_company_mcp_lists_and_calls_partner_tools(self):
        with tempfile.TemporaryDirectory() as d:
            script = Path(d) / "fake_mcp.py"
            script.write_text(FAKE_MCP, encoding="utf-8")
            entries = [{"id": "ledger", "name": "台帳", "mcp": {"command": [sys.executable, "-I", str(script)], "cwd": d}}]
            with mock.patch.object(partners, "builtin", return_value=[]), \
                 mock.patch.object(partners, "PARTNERS_FILE", Path(d) / "partners.json"):
                partners.save_extra(entries)
                client = TestClient(server.app)
                listed = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
                names = [t["name"] for t in listed["result"]["tools"]]
                self.assertIn("start_cycle", names)
                self.assertIn("ledger__device_summary", names)
                called = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                   "params": {"name": "ledger__device_summary", "arguments": {"q": "x"}}}).json()
                self.assertFalse(called["result"]["isError"])
                self.assertIn('"total": 3', called["result"]["content"][0]["text"])
                missing = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                                    "params": {"name": "nobody__x", "arguments": {}}}).json()
                self.assertTrue(missing["result"]["isError"])


class RegistryTest(unittest.TestCase):
    """自社のツールの登録簿。自分の口を書き、他のツールの口を読んで、設定なしで相手に出る。"""

    def test_register_self_and_load_others(self):
        with tempfile.TemporaryDirectory() as d:
            book = Path(d) / "services.json"
            with mock.patch.dict(os.environ, {"MAGURO_SERVICES": str(book)}):
                r = partners.register_self(partners.company_entry("http://127.0.0.1:8765"))
                self.assertEqual(r["entries"], 1)
                # 別のツールが自分で書いた項目
                data = json.loads(book.read_text(encoding="utf-8"))
                data["drawtool"] = {"name": "絵のツール", "dept": "ビジュアル", "about": "描く", "mcp": {"url": "http://127.0.0.1:9999/mcp"}}
                book.write_text(json.dumps(data), encoding="utf-8")
                ids = {p["id"]: p for p in partners.load(path=Path(d) / "none.json")}
            self.assertIn("drawtool", ids)
            self.assertTrue(ids["drawtool"]["registered"])
            self.assertNotIn("company", ids)  # 自分は相手に数えない
            self.assertEqual(data["company"]["mcp"]["url"], "http://127.0.0.1:8765/mcp")

    OTHERS = {"netvision": {"name": "NetVision"}, "atelier": {"name": "AtelIer"}}

    def test_register_keeps_other_entries(self):
        """自分の口を書いても、ほかのツールの項目は、知らない形の物も含めてそのまま残る。BOM が付いていても同じ。"""
        for encoding in ("utf-8", "utf-8-sig"):
            with self.subTest(encoding), tempfile.TemporaryDirectory() as d:
                book = Path(d) / "services.json"
                others = {**self.OTHERS, "_schema": 1}
                book.write_text(json.dumps(others), encoding=encoding)
                self.assertNotIn("error", partners.register_self({"id": "company", "name": "Company"}, book))
                data = json.loads(book.read_text(encoding="utf-8"))
                self.assertEqual({k: v for k, v in data.items() if k != "company"}, others)
                self.assertEqual(data["company"]["name"], "Company")
                self.assertEqual([p.name for p in Path(d).iterdir()], ["services.json"])

    def test_unreadable_registry_is_reported_not_overwritten(self):
        """読めない登録簿は 1 バイトも変えずに理由を返す（ほかのツールの登録を消さない）。load は落ちない。"""
        broken = {
            "comma": (json.dumps(self.OTHERS)[:-1] + ",}").encode("utf-8"),
            "cp932": json.dumps({"x": {"name": "絵"}}, ensure_ascii=False).encode("cp932"),
            "array": b"[]",
        }
        for name, raw in broken.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as d, \
                 mock.patch.object(partners, "REGISTRY_RETRY", 0.0, create=True):
                book = Path(d) / "services.json"
                book.write_bytes(raw)
                r = partners.register_self({"id": "company", "name": "Company"}, book)
                self.assertEqual(book.read_bytes(), raw)
                self.assertIn(str(book), r["error"])
                self.assertIn("aas", [p["id"] for p in partners.load(path=Path(d) / "none.json", registry=book)])

    def test_registry_caught_mid_write_is_read_again(self):
        """ほかのツールが書いている途中に当たっても、少し待って読み直し、両方の項目が残る。"""
        with tempfile.TemporaryDirectory() as d:
            book = Path(d) / "services.json"
            book.write_text("{", encoding="utf-8")

            def finish(_seconds):
                book.write_text(json.dumps(self.OTHERS), encoding="utf-8")
            with mock.patch.object(partners.time, "sleep", finish):
                partners.register_self({"id": "company", "name": "Company"}, book)
            self.assertEqual(set(json.loads(book.read_text(encoding="utf-8"))), {"company", *self.OTHERS})

    def test_registry_path_follows_platform(self):
        self.assertEqual(partners.registry_path({"MAGURO_SERVICES": "/x/s.json"}), Path("/x/s.json"))
