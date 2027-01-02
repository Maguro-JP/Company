"""起動（app.py）。ショートカット（pythonw）では stdout が無い。その形で落ちないことを見る。"""

from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn  # noqa: E402

import app  # noqa: E402
from company import net  # noqa: E402


class NoConsoleTest(unittest.TestCase):
    def test_uvicorn_logging_without_console(self):
        """pythonw と同じく stdout が None でも、記録の設定で落ちない（log_config=None）。
        既定の設定は isatty を呼んで落ちる。Windows ランナーで実際に落ちた形。"""
        with mock.patch.object(sys, "stdout", None), mock.patch.object(sys, "stderr", None):
            with self.assertRaises(ValueError):
                uvicorn.Config("company.server:app", log_level="warning").configure_logging()
            uvicorn.Config("company.server:app", log_level="warning", log_config=None).configure_logging()
        src = Path(app.__file__).read_text(encoding="utf-8")
        self.assertIn("log_config=None", src)

    def test_crash_is_written_to_log(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict("os.environ", {"COMPANY_HOME": d}):
                app._report_crash(RuntimeError("試しの失敗"), dialog=False)
                text = (Path(d) / "logs" / "app.log").read_text(encoding="utf-8")
        self.assertIn("起動に失敗", text)
        self.assertIn("試しの失敗", text)


class WorkspaceLockTest(unittest.TestCase):
    """二重の起動の判定を、処理を立てずに見る。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.lock = app.WorkspaceLock(self.work / "logs" / "app.lock")
        self.addCleanup(self.lock.release)

    def _other(self) -> app.WorkspaceLock:
        other = app.WorkspaceLock(self.lock.path)
        self.addCleanup(other.release)
        return other

    def test_only_one_holder_and_url_is_readable(self):
        """鍵は 1 つだけが取れ、持っている間も口の URL を読める。外れたら、前の URL を残さずに取り直せる。"""
        self.assertTrue(self.lock.acquire())
        self.lock.publish("http://127.0.0.1:1234")
        other = self._other()
        self.assertFalse(other.acquire())
        self.assertEqual(other.url(), "http://127.0.0.1:1234")
        self.lock.release()
        self.assertTrue(other.acquire())
        self.assertEqual(other.url(), "")

    def test_takes_over_when_the_first_dies_while_starting(self):
        """1 つ目が口を書く前に落ちたら、待っていた 2 つ目が会社を動かす。"""
        self.assertTrue(self.lock.acquire())
        with mock.patch.object(app.time, "sleep", side_effect=lambda _: self.lock.release()):
            self.assertIsNone(app._claim_workspace(self._other(), self.work))

    def test_hung_first_is_reported_not_doubled(self):
        """1 つ目が応答しないままなら、2 つ目を動かさずに理由を出す。"""
        self.assertTrue(self.lock.acquire())
        with self.assertRaisesRegex(RuntimeError, "応答しません"):
            app._claim_workspace(self._other(), self.work, timeout=0)

    def test_held_and_broken_lock_are_told_apart(self):
        """Windows の「使用中」（EACCES）は二重の起動。鍵を使えない置き場（ENOLCK）は、起動を止めない。"""
        with mock.patch.object(app, "_lock_byte", side_effect=OSError(errno.EACCES, "使用中")):
            self.assertFalse(self.lock.acquire())
        with mock.patch.object(app, "_lock_byte", side_effect=OSError(errno.ENOLCK, "使えない")), \
             mock.patch.object(sys, "stderr"):
            self.assertIsNone(app._claim_workspace(self.lock, self.work))

    def test_second_start_shows_the_running_screen(self):
        """2 つ目は、動いている口をアプリのウィンドウで開く。pywebview が無いときと --browser のときはブラウザで開く。"""
        url = "http://127.0.0.1:1234"
        for argv, window, browser in (([], True, False), ([], False, True), (["--browser"], True, True)):
            shown: list[str] = []

            def open_window(boot, window=window, shown=shown):
                if not window:
                    return None
                shown.append(boot())
                return 0
            with self.subTest(argv=argv, window=window), \
                 mock.patch.dict("os.environ", {"COMPANY_HOME": str(self.work)}), \
                 mock.patch.object(app, "_LOCK", None), mock.patch("builtins.print"), \
                 mock.patch.object(app.faulthandler, "enable"), \
                 mock.patch.object(app, "_claim_workspace", return_value=url), \
                 mock.patch.object(app, "_prepare_workspace") as prepare, \
                 mock.patch.object(app, "_open_window", side_effect=open_window), \
                 mock.patch.object(app.webbrowser, "open") as browsed:
                self.assertEqual(app.main(argv), 0)
                prepare.assert_not_called()
                self.assertEqual(shown, [] if browser else [url])
                self.assertEqual([c.args[0] for c in browsed.call_args_list], [url] if browser else [])


class WindowFirstTest(unittest.TestCase):
    """起動の準備が長くても失敗しても、先にウィンドウが出ていて、そこに様子が出る。"""

    def _open(self, boot) -> tuple[int | None, mock.MagicMock, list[str]]:
        seen: list[str] = []
        webview = mock.MagicMock()
        webview.create_window.side_effect = lambda *a, **k: (seen.append(k["html"]), mock.DEFAULT)[1]
        webview.start.side_effect = lambda func, **_: func()
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(sys.modules, {"webview": webview}), \
             mock.patch.dict("os.environ", {"COMPANY_HOME": d}), mock.patch.object(sys, "stderr"), \
             mock.patch.object(app, "_has_webview2", return_value=True):
            code = app._open_window(lambda: boot(seen))
            log = Path(d) / "logs" / "app.log"
            seen.append(log.read_text(encoding="utf-8") if log.exists() else "")
        return code, webview.create_window.return_value, seen

    def test_the_window_is_there_before_the_preparation(self):
        def boot(seen):
            self.assertIn("起動しています", seen[0])
            return "http://127.0.0.1:1"
        code, window, _ = self._open(boot)
        self.assertEqual(code, 0)
        window.load_url.assert_called_once_with("http://127.0.0.1:1")

    def test_a_failure_is_shown_in_the_window_and_the_log(self):
        def boot(_):
            raise RuntimeError("応答しません <b>")
        code, window, seen = self._open(boot)
        self.assertEqual(code, 1)
        window.load_url.assert_not_called()
        page = window.load_html.call_args[0][0]
        self.assertIn("応答しません &lt;b&gt;", page)
        self.assertIn("app.log", page)
        self.assertIn("応答しません", seen[-1])


@unittest.skipUnless(shutil.which("git"), "git が無い")
class WorkspaceGitNameTest(unittest.TestCase):
    """git の名前を設定していない PC でも、作業場で社員がコミットできる。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "ws"
        self.config = Path(tmp.name) / "gitconfig"
        self.config.write_text("", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(COMPANY_HOME=str(self.work), GIT_CONFIG_GLOBAL=str(self.config), GIT_CONFIG_NOSYSTEM="1")
        patch = mock.patch.dict("os.environ", env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def _git(self, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=self.work, capture_output=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def _commit(self) -> str:
        self._git("commit", "-q", "--allow-empty", "-m", "社員のコミット")
        return self._git("log", "-1", "--format=%an <%ae>")

    def test_new_and_existing_workspace_can_commit(self):
        app._prepare_workspace()
        self.assertEqual(self._commit(), "Company <company@localhost>")
        self._git("config", "--local", "--unset", "user.name")   # 前の版が作った作業場の形
        self._git("config", "--local", "--unset", "user.email")
        app._prepare_workspace()
        self.assertEqual(self._commit(), "Company <company@localhost>")
        self.assertEqual(self.config.read_text(encoding="utf-8"), "")   # 利用者の全体の設定は書き換えない

    def test_a_workspace_left_without_its_first_commit_is_finished(self):
        """前の起動で、最初のコミットまで行けなかった作業場（.git だけがある）は、次の起動で続きをする。"""
        app._prepare_workspace()
        for path in sorted((self.work / ".git").rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else (path.chmod(0o600), path.unlink())
        (self.work / ".git").rmdir()
        self._git("init", "-q")
        app._prepare_workspace()
        self.assertEqual(self._git("log", "--format=%s"), "作業場の初期状態")
        app._prepare_workspace()
        self.assertEqual(self._git("rev-list", "--count", "HEAD"), "1")

    def test_a_workspace_owned_by_the_installer_can_be_committed(self):
        """インストーラー（管理者）が作った作業場は、持ち主が利用者と違う。git は、そのままでは断る。"""
        with mock.patch.dict("os.environ", {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}):
            app._prepare_workspace()
            self.assertEqual(self._git("log", "--format=%s"), "作業場の初期状態")
            self.assertEqual(self.config.read_text(encoding="utf-8"), "")

    def test_owner_name_is_kept(self):
        self.config.write_text("[user]\n\tname = Owner\n\temail = owner@example.invalid\n", encoding="utf-8")
        app._prepare_workspace()
        self.assertEqual(self._commit(), "Owner <owner@example.invalid>")


class NoWebView2Test(unittest.TestCase):
    def test_says_why_and_leaves_it_to_the_browser(self):
        """WebView2 が無いと、pywebview は黙って古い IE の部品で開く。その前に理由を伝えて、ブラウザに任せる。"""
        fake = mock.MagicMock()
        with mock.patch.dict(sys.modules, {"webview": fake}), mock.patch.object(app, "_tell") as tell:
            with mock.patch.object(app, "_has_webview2", return_value=False):
                self.assertIsNone(app._open_window(lambda: "http://127.0.0.1:1"))
            fake.start.assert_not_called()
            self.assertIn("WebView2", tell.call_args[0][0])
            with mock.patch.object(app, "_has_webview2", return_value=True):
                self.assertEqual(app._open_window(lambda: "http://127.0.0.1:1"), 0)
            fake.start.assert_called_once()


class SecondStartTest(unittest.TestCase):
    """アイコンを 2 回押しても、会社が 2 つ動かない（同じ作業場では 1 つだけ）。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "ws"
        self.registry = Path(tmp.name) / "services.json"
        self.env = {**os.environ, "COMPANY_HOME": str(self.work), "MAGURO_SERVICES": str(self.registry),
                    "HOME": tmp.name, "USERPROFILE": tmp.name, "PYTHONIOENCODING": "utf-8",
                    "http_proxy": "http://127.0.0.1:9", "no_proxy": ""}   # 答えないプロキシ。自分のサーバーはプロキシを通さずに見る

    def _start(self) -> tuple[subprocess.Popen, str]:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        out = (self.work.parent / f"out-{port}.txt").open("wb")
        self.addCleanup(out.close)
        proc = subprocess.Popen([sys.executable, "-u", app.__file__, "--no-open", "--port", str(port)],
                                env=self.env, stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc, f"http://127.0.0.1:{port}"

    def _registered(self) -> str:
        try:
            return json.loads(self.registry.read_text(encoding="utf-8"))["company"]["http"]["base_url"]
        except (OSError, KeyError, ValueError):
            return ""

    def _wait_registered(self, proc: subprocess.Popen, url: str) -> None:
        deadline = time.time() + 90
        while time.time() < deadline and proc.poll() is None and self._registered() != url:
            time.sleep(0.2)
        self.assertEqual(self._registered(), url, "起動しない")

    def test_second_start_leaves_the_first_alone_and_a_crash_does_not_block(self):
        """2 つ目は、作業中のタスクも登録簿も変えずに終わる。1 つ目が落ちたあと（鍵のファイルは残る）は起動できる。"""
        first, url = self._start()
        self._wait_registered(first, url)
        book = self.work / "data" / "tasks.json"
        book.write_text(json.dumps([{"id": "t1", "title": "作業中", "role": "builder", "status": "doing",
                                     "run_id": "liverun1", "priority": 2, "created": "2026-01-01T00:00:00"}]), encoding="utf-8")

        second, _ = self._start()
        try:
            self.assertEqual(second.wait(timeout=60), 0)
        except subprocess.TimeoutExpired:
            self.fail(f"2 つ目が動き続けた。登録簿の口={self._registered()}（1 つ目は {url}）、"
                      f"タスク={json.loads(book.read_text(encoding='utf-8'))[0]['status']}")
        self.assertEqual(json.loads(book.read_text(encoding="utf-8"))[0]["status"], "doing")
        self.assertEqual(self._registered(), url)
        net.urlopen(f"{url}/api/state", timeout=10).close()   # 1 つ目は動いたまま

        first.kill()
        first.wait()
        third, url3 = self._start()
        self._wait_registered(third, url3)


if __name__ == "__main__":
    unittest.main()
