"""機械の力の見積もりと、手元のエンジンの検出の検証。"""

import unittest
from pathlib import Path
from unittest import mock

from company import engines, hardware


class HardwareTest(unittest.TestCase):
    def test_memory_and_summary_do_not_crash(self):
        st = hardware.status()
        self.assertIn("memory", st)
        self.assertIn("summary", st)
        self.assertTrue(st["summary"])

    def test_big_model_runs_from_disk_instead_of_refusing(self):
        # 以前は断っていた。今はメモリを超える模型も重みをディスクから読んで動かす（遅いと言う）
        mem = {"total": 8 * hardware.GB, "free": 6 * hardware.GB}
        f = hardware.fit(19_851_335_872, 8192, mem, [], "cpu")
        self.assertTrue(f["fits"])
        self.assertTrue(f["slow"])
        self.assertIn("ディスク", f["note"])

    def test_plan_splits_layers_between_gpu_and_cpu(self):
        mem = {"total": 32 * hardware.GB, "free": 24 * hardware.GB}
        g = [{"name": "RTX", "vram_total": 12 * hardware.GB, "vram_free": 11 * hardware.GB}]
        p = hardware.plan(19_851_335_872, 64, 8192, mem, g, "cuda")  # 32B q4 は約 18.5 GB
        self.assertEqual(p["where"], "split")
        self.assertTrue(0 < p["n_gpu_layers"] < 64)
        self.assertTrue(p["kv_q8"] and p["flash_attn"])
        small = hardware.plan(2_000_000_000, 36, 8192, mem, g, "cuda")
        self.assertEqual((small["where"], small["n_gpu_layers"]), ("gpu", -1))
        cpu = hardware.plan(2_000_000_000, 36, 8192, mem, [], "cpu")
        self.assertEqual((cpu["where"], cpu["n_gpu_layers"], cpu["kv_q8"]), ("cpu", 0, False))

    def test_plan_shrinks_context_when_tight(self):
        mem = {"total": 6 * hardware.GB, "free": 5 * hardware.GB}
        p = hardware.plan(4_500_000_000, 28, 8192, mem, [], "cpu")
        self.assertEqual(p["n_ctx"], 4096)

    def test_gguf_block_count_reads_header_only(self):
        import struct
        import tempfile
        from pathlib import Path

        def s(x):
            b = x.encode()
            return struct.pack("<Q", len(b)) + b
        body = b"GGUF" + struct.pack("<IQQ", 3, 0, 3)
        body += s("general.name") + struct.pack("<I", 8) + s("qwen")
        body += s("tokenizer.list") + struct.pack("<IIQ", 9, 4, 2) + struct.pack("<II", 1, 2)
        body += s("qwen2.block_count") + struct.pack("<II", 4, 36)
        p = Path(tempfile.mkdtemp()) / "m.gguf"
        p.write_bytes(body + b"\0" * 64)
        self.assertEqual(hardware.gguf_block_count(p), 36)
        p.write_bytes(b"NOPE")
        self.assertIsNone(hardware.gguf_block_count(p))

    def test_fit_warns_when_free_memory_is_short(self):
        mem = {"total": 16 * hardware.GB, "free": 2 * hardware.GB}
        f = hardware.fit(4_683_073_536, 8192, mem, [], "cpu")
        self.assertFalse(f["fits"])
        self.assertIn("空き", f["note"])

    def test_fit_prefers_gpu_when_backend_is_cuda_and_vram_is_enough(self):
        mem = {"total": 32 * hardware.GB, "free": 20 * hardware.GB}
        g = [{"name": "RTX", "vram_total": 24 * hardware.GB, "vram_free": 20 * hardware.GB}]
        f = hardware.fit(8_988_110_272, 8192, mem, g, "cuda")
        self.assertTrue(f["fits"])
        self.assertEqual(f["where"], "gpu")

    def test_recommended_is_the_largest_catalog_model_that_fits(self):
        from company import local_llm
        ids = [m["id"] for m in local_llm.list_models(4096)]
        self.assertIn("qwen2.5-coder-32b", ids)
        self.assertIn("qwen2.5-coder-14b", ids)
        rec = local_llm.recommended(4096)
        self.assertTrue(rec is None or rec in ids)

    def _recommended_on(self, total_gb: float, free_gb: float) -> str | None:
        from company import local_llm
        mem = {"total": int(total_gb * hardware.GB), "free": int(free_gb * hardware.GB)}
        with mock.patch.object(hardware, "memory", return_value=mem), mock.patch.object(hardware, "gpus", return_value=[]), \
                mock.patch.object(hardware, "engine_backend", return_value="cpu"):
            return local_llm.recommended(8192)

    def test_recommended_does_not_pick_a_model_larger_than_the_memory(self):
        """メモリを超える模型は「重みをディスクから読めば動く」だけで、勧める物ではない。
        勧めに従うと 20GB を取ったうえで朝会が 1 回も通らず、最初の起動で自動で取る物にもなる。"""
        self.assertEqual(self._recommended_on(16, 10), "qwen2.5-coder-7b")
        self.assertEqual(self._recommended_on(8, 5), "qwen2.5-coder-3b")     # 3B は 8192 の文脈で約 4.2GB 要る
        self.assertEqual(self._recommended_on(8, 4), "qwen2.5-coder-1.5b")   # 空きが 4GB なら、もう一段小さい物
        self.assertEqual(self._recommended_on(64, 48), "qwen2.5-coder-32b")

    def test_recommended_is_none_when_the_memory_cannot_be_read(self):
        """メモリの量が取れない機械で、確かめずに一番大きい物を勧めない。"""
        self.assertIsNone(self._recommended_on(0, 0))

    def test_recommended_on_a_tiny_machine_is_the_smallest_model(self):
        """どれもメモリに収まらない機械では、一番小さい物を勧める（一番大きい物を勧めない）。"""
        self.assertEqual(self._recommended_on(0.5, 0.2), "qwen2.5-0.5b")


class BrokenEngineTest(unittest.TestCase):
    """VC++ の DLL が無い Windows では、llama_cpp の読み込みが ImportError ではなく RuntimeError か OSError で落ちる（B-046）。"""

    def test_screens_answer_with_the_reason(self):
        import builtins
        from company import local_llm
        real = builtins.__import__

        def broken(name, *args, **kwargs):
            if name.split(".")[0] == "llama_cpp":
                raise RuntimeError("Failed to load shared library 'llama.dll'")
            return real(name, *args, **kwargs)

        self.addCleanup(hardware.ENGINE_ERROR.update, dict(hardware.ENGINE_ERROR))
        with mock.patch.object(builtins, "__import__", broken), mock.patch("company.gpu.activate", return_value=False):
            got = hardware.status()
            self.assertEqual(got["backend"], "none")
            self.assertIn("llama.dll", got["engine_error"])
            with self.assertRaises(local_llm.ProviderError) as cm:
                local_llm._engine(Path("m.gguf"), 4096, 0)
        self.assertIn("再頒布可能パッケージ", str(cm.exception))


class EnginesTest(unittest.TestCase):
    def test_candidates_include_strata_and_do_not_include_builtin(self):
        ids = [c["id"] for c in engines.candidates()]
        self.assertIn("strata", ids)
        self.assertIn("ollama", ids)
        self.assertNotIn("builtin", ids)

    def test_probe_of_closed_port_is_not_alive_and_is_quick(self):
        import time
        t = time.time()
        r = engines.probe({"id": "x", "label": "x", "base_url": "http://127.0.0.1:9/v1"}, timeout=0.3)
        self.assertFalse(r["alive"])
        self.assertLess(time.time() - t, 3)

    def test_detect_finds_a_fake_openai_server(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"data": [{"id": "big-model"}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r = engines.probe({"id": "strata", "label": "Strata", "base_url": f"http://127.0.0.1:{srv.server_port}/v1"})
            self.assertTrue(r["alive"])
            self.assertEqual(r["models"], ["big-model"])
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
