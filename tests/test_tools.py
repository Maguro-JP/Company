"""run_command のコミットの関所。テストが落ちていれば git commit を実行しない。"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import loop, proc  # noqa: E402
from company import tools as toolkit  # noqa: E402
from company.providers import ToolCall, Turn  # noqa: E402

PY = f'"{sys.executable}"'   # 道に空白が入っても通るように包む（配布版の Program Files）


class CommitGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.tmp, check=True)
        subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "root"], cwd=self.tmp, check=True)
        (self.tmp / "a.txt").write_text("x")
        subprocess.run(["git", "add", "a.txt"], cwd=self.tmp, check=True)
        self._root, self._test = toolkit.ROOT, toolkit.TEST_COMMAND
        toolkit.ROOT = self.tmp

    def tearDown(self):
        toolkit.ROOT, toolkit.TEST_COMMAND = self._root, self._test

    def _commits(self) -> int:
        out = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=self.tmp, capture_output=True, text=True)
        return int(out.stdout.strip())

    def _commit(self) -> str:
        return toolkit.run_command({"command": 'git -c user.email=t@example.com -c user.name=t commit -q -m "add a"'})

    def test_failing_tests_block_the_commit(self):
        toolkit.TEST_COMMAND = f'{PY} -c "import sys; print(\'FAILED (failures=1)\'); sys.exit(1)"'
        out = self._commit()
        self.assertIn("コミットを止めました", out)
        self.assertIn("FAILED", out)
        self.assertEqual(self._commits(), 1)

    def test_passing_tests_let_the_commit_through(self):
        toolkit.TEST_COMMAND = f'{PY} -c "print(\'OK\')"'
        out = self._commit()
        self.assertIn("exit code: 0", out)
        self.assertEqual(self._commits(), 2)

    def test_non_commit_commands_do_not_run_tests(self):
        toolkit.TEST_COMMAND = f'{PY} -c "import sys; sys.exit(1)"'
        out = toolkit.run_command({"command": "git status --short"})
        self.assertNotIn("コミットを止めました", out)

    def test_commit_with_global_flags_is_still_guarded(self):
        toolkit.TEST_COMMAND = f'{PY} -c "import sys; sys.exit(1)"'
        out = toolkit.run_command({"command": 'git -C . -c user.email=t@example.com -c user.name=t commit -m x'})
        self.assertIn("コミットを止めました", out)
        self.assertEqual(self._commits(), 1)

    def test_empty_test_command_disables_the_guard(self):
        toolkit.TEST_COMMAND = ""
        self._commit()
        self.assertEqual(self._commits(), 2)


class ToolsetTest(unittest.TestCase):
    """読み取り専用の道具セットに、書き込みと同じことができる物が混ざっていないか。

    run_command はシェルそのもので、ファイルの作成・上書き・削除・git push まで何でもできる。
    「読み取り専用」の役職（ceo/cfo/ops）に渡すと、書き込み役職を builder/cto/cmo に
    限定する設計が道具の側で崩れる。
    """

    def test_read_only_toolset_has_no_run_command(self):
        names = set(toolkit.toolset(False))
        self.assertNotIn("run_command", names)
        self.assertNotIn("write_file", names)
        self.assertIn("read_file", names)
        self.assertIn("list_files", names)

    def test_writer_toolset_keeps_run_command(self):
        names = set(toolkit.toolset(True))
        self.assertIn("run_command", names)
        self.assertIn("write_file", names)


class AutonomyGuardTest(unittest.TestCase):
    """autonomy で false の操作（commit、push、PR のマージ）を、道具の側で実行しない（B-004）。"""

    def _run(self, autonomy, command):
        _, fn = toolkit.toolset(True, autonomy)["run_command"]
        with mock.patch.object(toolkit, "run_command", return_value="ran") as ran:
            out = fn({"command": command})
        return out, ran.called

    def test_false_keys_refuse_without_running(self):
        cases = [
            ({"commit": False}, "git commit -m x"),
            ({"push": False}, "git push origin HEAD"),
            ({"can_merge_pull_requests": False}, "gh pr merge 3 --squash"),
        ]
        for autonomy, command in cases:
            out, called = self._run(autonomy, command)
            self.assertFalse(called, command)
            self.assertIn(next(iter(autonomy)), out)

    def test_other_commands_still_run(self):
        autonomy = {"commit": False, "push": False, "can_merge_pull_requests": False}
        out, called = self._run(autonomy, "git log --grep push")
        self.assertTrue(called)
        self.assertEqual(out, "ran")


class WriteFileGuardTest(unittest.TestCase):
    """write_file は、言い間違いの 1 回でオーナーの物を消さない。

    小さいモデルは、content を付け忘れたり、名前を間違えたり、空で送ったりする。そのたびに既にあるファイルが
    0 バイトになると、コミットしていない資料やコードは戻せない。鍵を持つファイルは、読むのと同じく書くのも断る。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._root = toolkit.ROOT
        toolkit.ROOT = self.tmp
        self.addCleanup(setattr, toolkit, "ROOT", self._root)
        self.keep = self.tmp / "product" / "keep.py"
        self.keep.parent.mkdir(parents=True)
        self.keep.write_text("print('大事な中身')\n", encoding="utf-8")

    def test_missing_content_does_not_touch_the_file(self):
        for args in ({"path": "product/keep.py"}, {"path": "product/keep.py", "text": "x"}, {"path": "product/keep.py", "content": None}):
            out = toolkit.write_file(args)
            self.assertIn("書き換えていません", out, args)
            self.assertEqual(self.keep.read_text(encoding="utf-8"), "print('大事な中身')\n", args)

    def test_empty_content_does_not_wipe_an_existing_file_but_can_make_a_new_one(self):
        out = toolkit.write_file({"path": "product/keep.py", "content": ""})
        self.assertIn("書き換えていません", out)
        self.assertEqual(self.keep.read_text(encoding="utf-8"), "print('大事な中身')\n")
        self.assertIn("書き込みました", toolkit.write_file({"path": "product/__init__.py", "content": ""}))
        self.assertEqual((self.tmp / "product" / "__init__.py").read_text(encoding="utf-8"), "")

    def test_key_files_are_not_written(self):
        (self.tmp / "data").mkdir()
        secret = self.tmp / "data" / "settings.json"
        secret.write_text('{"api_key": "sk-real"}', encoding="utf-8")
        for path in ("data/settings.json", "data/task_links.json", ".env"):
            out = toolkit.write_file({"path": path, "content": "{}"})
            self.assertIn("書き換えていません", out, path)
        self.assertEqual(secret.read_text(encoding="utf-8"), '{"api_key": "sk-real"}')
        self.assertFalse((self.tmp / ".env").exists())

    def test_normal_write_still_works_and_leaves_no_temp_file(self):
        out = toolkit.write_file({"path": "product/new.py", "content": "x = 1\n"})
        self.assertIn("書き込みました", out)
        self.assertEqual((self.tmp / "product" / "new.py").read_bytes(), b"x = 1\n")   # 改行は LF のまま（Windows でも）
        self.assertEqual(sorted(p.name for p in (self.tmp / "product").iterdir()), ["keep.py", "new.py"])


if __name__ == "__main__":
    unittest.main()


class LongFileTest(unittest.TestCase):
    """道具の結果の上限より長いファイルでも、続きを読めて、直した所の外が消えない（B-039）。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patch = mock.patch.object(toolkit, "ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.lines = [f"{i} 行目です。中身を読み切れるかを見ます。" for i in range(1, 401)]
        self.file = self.root / "long.md"
        self.file.write_text("\n".join(self.lines) + "\n", encoding="utf-8", newline="\n")

    def limited(self, chars):
        token = proc.result_limit.set(chars)
        self.addCleanup(proc.result_limit.reset, token)

    def test_following_the_note_reads_the_whole_file_without_gaps(self):
        self.limited(1200)
        got, start = [], 1
        for _ in range(60):
            out = toolkit.read_file({"path": "long.md", "start_line": start})
            self.assertLessEqual(len(out), 1200)   # 超えると、loop がもう一度切って、続きの番号が合わなくなる
            body, _, note = out.partition("\n...（")
            got += body.split("\n")
            if not note:
                break
            start = int(re.search(r"start_line=(\d+)", note)[1])
        self.assertEqual([x for x in got if x], self.lines)

    def test_the_limit_of_the_run_reaches_the_tool(self):
        """実行の上限（内蔵エンジンは文脈に合わせて小さい）を道具が知っていて、loop が切り直さずに、続きの番号が残る。"""
        class Once:
            name, sent = "fake", []
            user_message = staticmethod(lambda text: {"role": "user", "content": text})

            def complete(self, system, history, tools, temperature):
                call = [] if len(history) > 1 else [ToolCall(id="1", name="read_file", arguments={"path": "long.md"})]
                return Turn(text="" if call else "読みました", tool_calls=call, assistant_message={"role": "assistant", "content": ""})

            def tool_results(self, results):
                self.sent += [out for _, out in results]
                return [{"role": "user", "content": out} for _, out in results]

        for stop in (None, threading.Event()):   # 止める合図があるときは、道具は別のスレッドで動く
            p = Once()
            p.sent = []
            loop.run_loop(p, "s", "読んで", toolkit.READ_ONLY, lambda ev: None, result_chars=1200, stop=stop)
            self.assertLessEqual(len(p.sent[0]), 1200)
            self.assertRegex(p.sent[0], r"start_line=\d+）$")

    def test_odd_start_lines(self):
        self.assertTrue(toolkit.read_file({"path": "long.md", "start_line": "10"}).startswith("10 行目"))
        self.assertIn("400 行", toolkit.read_file({"path": "long.md", "start_line": 999}))
        for bad in ("三", [], 0, -5, None):
            self.assertTrue(toolkit.read_file({"path": "long.md", "start_line": bad}).startswith("1 行目"), bad)

    def test_edit_changes_only_the_named_part(self):
        self.assertIn("直しました", toolkit.edit_file({"path": "long.md", "old": "399 行目です。", "new": "399 行目を直しました。"}))
        after = self.file.read_text(encoding="utf-8").split("\n")
        self.assertEqual([i for i, (a, b) in enumerate(zip(after, self.lines), 1) if a != b], [399])
        self.assertEqual(len(after), 401)

    def test_edit_refuses_what_it_cannot_place_and_writes_nothing(self):
        before = self.file.read_bytes()
        (self.root / "data").mkdir()
        (self.root / "data" / "settings.json").write_text('{"api_key": "x"}', encoding="utf-8")
        for args, why in (({"old": "無い文", "new": "x"}, "見つかりません"), ({"old": "中身を読み切れるか", "new": "x"}, "400 か所"),
                          ({"old": "", "new": "x"}, "old"), ({"old": "1 行目"}, "new")):
            self.assertIn(why, toolkit.edit_file({"path": "long.md", **args}))
        self.assertIn("鍵", toolkit.edit_file({"path": "data/settings.json", "old": "x", "new": "y"}))
        self.assertEqual(self.file.read_bytes(), before)

    def test_edit_keeps_windows_line_ends(self):
        self.file.write_bytes("一\r\n二\r\n三\r\n".encode())
        toolkit.edit_file({"path": "long.md", "old": "一\n二", "new": "一\n二の次"})
        self.assertEqual(self.file.read_bytes(), "一\r\n二の次\r\n三\r\n".encode())

    def test_overwriting_a_long_file_with_its_visible_part_is_refused(self):
        self.limited(1200)
        before = self.file.read_bytes()
        out = toolkit.write_file({"path": "long.md", "content": "\n".join(self.lines[:30])})
        self.assertIn("edit_file", out)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertIn("書き込みました", toolkit.write_file({"path": "long.md", "content": "\n".join(self.lines[:390])}))


class ListFilesDirectoryTest(unittest.TestCase):
    """ディレクトリの名前だけを渡されたら、その中を並べる。「該当なし」を返すと、read_file の「list_files を使ってください」と
    行き来して、3B が上限まで同じ 2 つを呼び続けた（B-051 の実走）。"""

    def test_directory_name_lists_its_contents(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "data" / "decisions").mkdir(parents=True)
        (tmp / "docs" / "sub").mkdir(parents=True)
        (tmp / "docs" / "sub" / "a.md").write_text("中", encoding="utf-8")
        with mock.patch.object(toolkit, "ROOT", tmp):
            self.assertEqual(toolkit.list_files({"pattern": "docs"}), "docs/sub/a.md")
            self.assertEqual(toolkit.list_files({"pattern": "docs/"}), "docs/sub/a.md")
            self.assertIn("空のディレクトリ", toolkit.list_files({"pattern": "data/decisions"}))
            self.assertEqual(toolkit.list_files({"pattern": "nothing"}), "（該当なし）")
            self.assertIn("docs/sub/a.md", toolkit.read_file({"path": "docs"}))   # 読もうとしたときも、中をその場で見せる

    def test_dot_directories_are_listed_only_when_named(self):
        """B-057: 3B の実装担当が、先頭に並んだ .claude の下の道具を読み続け、製品に触らなかった。"""
        tmp = Path(tempfile.mkdtemp())
        for name in (".claude/skills/a.py", ".gitignore", "product/app.py"):
            (tmp / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp / name).write_text("x = 1", encoding="utf-8")
        with mock.patch.object(toolkit, "ROOT", tmp):
            got = toolkit.list_files({"pattern": "**/*.py"})
            self.assertEqual(got.splitlines()[0], "product/app.py")
            self.assertNotIn("skills/a.py", got)
            self.assertIn("1 件は省きました", got)
            self.assertEqual(toolkit.list_files({"pattern": ".claude/**/*.py"}), ".claude/skills/a.py")
            self.assertEqual(toolkit.list_files({"pattern": ".claude"}), ".claude/skills/a.py")
            self.assertEqual(toolkit.list_files({"pattern": "*"}), ".gitignore")   # 点で始まるファイルそのものは見せる


class ListFilesBoundaryTest(unittest.TestCase):
    """list_files は、作業場の外にあるファイルの名前を返さない。

    read_file と write_file は外のパスを断る。list_files だけが断らないと、読むだけの役職でも、オーナーの PC の
    ほかの場所にあるファイルの名前が、道具の結果としてモデルの相手（クラウドの LLM）と報告に出る。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / "ws"
        (self.ws / "sub").mkdir(parents=True)
        (self.ws / "sub" / "a.txt").write_text("中", encoding="utf-8")
        (self.ws / "notes..txt").write_text("中", encoding="utf-8")       # 名前に点が 2 つ続くだけのファイル
        (self.tmp / "outside.txt").write_text("外", encoding="utf-8")
        (self.tmp / "private").mkdir()
        (self.tmp / "private" / "secret.txt").write_text("外", encoding="utf-8")
        self._root = toolkit.ROOT
        toolkit.ROOT = self.ws
        self.addCleanup(setattr, toolkit, "ROOT", self._root)

    def _listed(self, pattern: str) -> str:
        """モデルに返る文。断ったとき（PermissionError）は、ループが理由の文をそのまま返す。"""
        try:
            return toolkit.list_files({"pattern": pattern})
        except PermissionError as exc:
            return f"断った: {exc}"

    def test_patterns_that_climb_out_do_not_list_outside_names(self):
        for pattern in ("../*", "../**/*", "sub/../../*", "../private/*"):
            out = self._listed(pattern)
            self.assertNotIn("outside.txt", out, msg=pattern)
            self.assertNotIn("secret.txt", out, msg=pattern)
            self.assertIn("リポジトリの外", out, msg=pattern)      # 0 件に見せず、断った理由を返す
        # 名指しの形には、外にその名前があるか無いかも答えない（断る文は、頼まれたパターンを写すだけ）
        self.assertEqual(self._listed("../outside.txt").replace("outside", "X"), self._listed("../missing.txt").replace("missing", "X"))

    def test_absolute_patterns_are_refused_with_a_reason(self):
        for pattern in (str(self.tmp / "*"), str(self.tmp / "private" / "*")):
            out = self._listed(pattern)
            self.assertNotIn("secret.txt", out, msg=pattern)
            self.assertNotIn("outside.txt", out, msg=pattern)
            self.assertIn("リポジトリの外", out, msg=pattern)      # 例外の英語の文ではなく、理由を返す
        named = self._listed(str(self.tmp / "outside.txt"))
        self.assertEqual(named.replace("outside", "X"), self._listed(str(self.tmp / "missing.txt")).replace("missing", "X"))
        self.assertIn("リポジトリの外", named)

    def test_links_that_point_outside_are_not_listed(self):
        try:
            (self.ws / "link").symlink_to(self.tmp / "private", target_is_directory=True)
        except (OSError, NotImplementedError) as exc:              # Windows で、リンクを作る権限が無い
            self.skipTest(f"リンクを作れない: {exc}")
        for pattern in ("link/*", "**/*", "*/*"):
            self.assertNotIn("secret.txt", self._listed(pattern), msg=pattern)

    def test_inside_patterns_still_list(self):
        self.assertEqual(self._listed("sub/*"), "sub/a.txt")
        self.assertEqual(self._listed("**/*.txt").splitlines(), ["notes..txt", "sub/a.txt"])
        self.assertIn("sub/a.txt", toolkit.list_files({}))          # パターンを省いたら全部
