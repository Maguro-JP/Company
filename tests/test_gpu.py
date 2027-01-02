"""GPU 版の内蔵エンジンの取得と切り替えの検証。"""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from company import gpu

ROOT = Path(__file__).resolve().parents[1]


def wheel(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


class GpuEngineTest(unittest.TestCase):
    """偽の取り先から取って置き、別のプロセスで GPU 版が先に読み込まれること、壊れていれば CPU 版に戻ることを見る。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        good = wheel({"llama_cpp/__init__.py": "FAKE_GPU = True\n", "nvidia/cublas/bin/readme.txt": "dll\n"})
        bad = wheel({"llama_cpp/__init__.py": "raise OSError('cudart64_12.dll が無い')\n"})
        crash = wheel({"llama_cpp/__init__.py": "import os\nos._exit(77)\n"})   # DLL の中で落ちるのと同じく、例外にならずに処理が消える
        blobs = {"/good.whl": good, "/bad.whl": bad, "/crash.whl": crash}

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = blobs[self.path]
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.good = [{"name": "good", "bytes": len(good), "sha256": "", "url": base + "/good.whl"}]
        self.bad = [{"name": "bad", "bytes": len(bad), "sha256": "", "url": base + "/bad.whl"}]
        self.crash = [{"name": "crash", "bytes": len(crash), "sha256": "", "url": base + "/crash.whl"}]

    def tearDown(self):
        self.srv.shutdown()

    def _activate_in_child(self, root: Path) -> dict:
        code = ("import json,sys; from company import gpu; ok = gpu.activate(); "
                "import importlib; m = sys.modules.get('llama_cpp'); "
                "print(json.dumps({'ok': ok, 'fake': bool(getattr(m, 'FAKE_GPU', False)), 'err': gpu.state()['load_error'], 'path0': sys.path[0]}))")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60,
                             env={**os.environ, "COMPANY_GPU_DIR": str(root)})
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_a_crash_inside_the_engine_does_not_take_company_down(self):
        """GPU 版が読み込みの途中で処理ごと落ちても、Company は残り、CPU 版に戻って理由を言う。"""
        gpu.install(self.tmp / "crash", self.crash)
        got = self._activate_in_child(self.tmp / "crash")
        self.assertFalse(got["ok"])
        self.assertIn("CPU 版で動かします", got["err"])
        self.assertIn("0x4d", got["err"])

    def test_install_extracts_and_marks_and_child_uses_gpu_build(self):
        root = self.tmp / "gpu"
        r = gpu.install(root, self.good)
        self.assertTrue(r.get("installed"), r)
        self.assertTrue(gpu.installed(root))
        self.assertTrue((root / "llama_cpp" / "__init__.py").exists())
        self.assertFalse((root / "_dl").exists())
        child = self._activate_in_child(root)
        self.assertTrue(child["ok"])
        self.assertTrue(child["fake"])

    def test_broken_gpu_build_falls_back_to_cpu(self):
        root = self.tmp / "gpu-bad"
        self.assertTrue(gpu.install(root, self.bad).get("installed"))
        child = self._activate_in_child(root)
        self.assertFalse(child["ok"])
        self.assertIn("CPU 版で動かします", child["err"])
        self.assertNotEqual(child["path0"], str(root))

    def test_size_mismatch_is_an_error_and_not_marked(self):
        root = self.tmp / "gpu-size"
        parts = [{**self.good[0], "bytes": self.good[0]["bytes"] + 5}]
        r = gpu.install(root, parts)
        self.assertIn("error", r)
        self.assertFalse(gpu.installed(root))

    def test_no_gpu_means_no_download(self):
        self.assertFalse(gpu.ensure_async(has_gpu=False))


if __name__ == "__main__":
    unittest.main()
