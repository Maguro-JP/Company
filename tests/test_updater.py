"""更新の Setup.exe を、Release の digest（sha256）と照合してから置くことの検証（B-005）。

照合しないと、途中で差し替えられた物や壊れた物を、そのまま Setup.exe として起こしてしまう。
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company import updater  # noqa: E402

BODY = b"fake setup body" * 1000


class DownloadDigestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        src = self.tmp / "src"
        src.mkdir()
        (src / "Company-Setup.exe").write_bytes(BODY)
        self.url = (src / "Company-Setup.exe").as_uri()
        self.out = self.tmp / "updates"
        p = mock.patch.object(updater, "updates_dir", return_value=self.out)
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

    def test_check_returns_digest(self) -> None:
        rel = self.tmp / "latest.json"
        rel.write_text('{"tag_name": "v999.0.0", "assets": [{"name": "Company-Setup.exe", '
                       '"browser_download_url": "x/Company-Setup.exe", "digest": "sha256:ab"}]}', encoding="utf-8")
        found = updater.check(rel.as_uri())
        self.assertEqual(found["digest"], "sha256:ab")


if __name__ == "__main__":
    unittest.main()
