"""更新の Setup.exe を、Release の digest（sha256）と照合してから置くことの検証（B-005）。

照合しないと、途中で差し替えられた物や壊れた物を、そのまま Setup.exe として起こしてしまう。
"""

from __future__ import annotations

import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import net, updater  # noqa: E402

BODY = b"fake setup body" * 1000


class DownloadDigestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        src = self.tmp / "src"
        src.mkdir()
        (src / "Company-Setup.exe").write_bytes(BODY)
        self.url = (src / "Company-Setup.exe").as_uri()
        self.out = self.tmp / "updates"
        for p in (mock.patch.object(updater, "updates_dir", return_value=self.out),
                  mock.patch.object(net, "ALLOWED_SCHEMES", ("http", "https", "file"))):   # 配布元の代わりに、手元のファイルを置く
            p.start()
            self.addCleanup(p.stop)

    def test_mismatched_digest_raises_and_leaves_nothing(self) -> None:
        with self.assertRaises(updater.DigestMismatch) as cm:
            updater.download(self.url, digest="sha256:" + "0" * 64)
        self.assertIn("一致しません", str(cm.exception))
        self.assertEqual(list(self.out.iterdir()), [])

    def test_matching_digest_passes(self) -> None:
        dest = updater.download(self.url, digest="sha256:" + hashlib.sha256(BODY).hexdigest())
        self.assertEqual(dest.read_bytes(), BODY)
        self.assertTrue(updater.LAST_DOWNLOAD["verified"])

    def test_no_digest_still_downloads_but_marks_unverified(self) -> None:
        dest = updater.download(self.url)
        self.assertEqual(dest.read_bytes(), BODY)
        self.assertFalse(updater.LAST_DOWNLOAD["verified"])

    def test_a_cut_download_says_so_and_leaves_nothing(self) -> None:
        """途中で切れた物を、差し替えられた物と言わない。"""
        class Cut(io.BytesIO):
            headers = {"Content-Length": str(len(BODY) + 5)}

        with mock.patch.object(updater.urllib.request, "urlopen", return_value=Cut(BODY)):
            with self.assertRaises(RuntimeError) as cm:
                updater.download(self.url, digest="sha256:" + hashlib.sha256(BODY + b"rest!").hexdigest())
        self.assertIn("途中で切れました", str(cm.exception))
        self.assertEqual(list(self.out.iterdir()), [])

    def test_setup_is_started_in_the_way_that_asks_for_the_administrator(self) -> None:
        """Setup.exe は管理者の権限が要る。subprocess では、確認が出ずに WinError 740 で落ちる。"""
        with mock.patch.object(updater.sys, "platform", "win32"), \
                mock.patch.object(updater.os, "startfile", create=True) as start:
            self.assertTrue(updater.launch(Path("Company-Setup.exe")))
            start.assert_called_once_with("Company-Setup.exe")
            refused = OSError("キャンセル")
            refused.winerror = 1223
            start.side_effect = refused
            self.assertFalse(updater.launch(Path("Company-Setup.exe")))
            start.side_effect = OSError("ほかの失敗")
            with self.assertRaises(OSError):
                updater.launch(Path("Company-Setup.exe"))

    def test_check_returns_digest(self) -> None:
        rel = self.tmp / "latest.json"
        rel.write_text('{"tag_name": "v999.0.0", "assets": [{"name": "Company-Setup.exe", '
                       '"browser_download_url": "x/Company-Setup.exe", "digest": "sha256:ab"}]}', encoding="utf-8")
        found = updater.check(rel.as_uri())
        self.assertEqual(found["digest"], "sha256:ab")


if __name__ == "__main__":
    unittest.main()
