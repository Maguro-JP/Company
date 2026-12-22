"""本物の AdaptiveAIStudio のクライアントで、Company の道具を呼べることを確かめる（偽の相手ではなく）。

1. Company を空いている口で起こす。
2. Company 自身の登録（partners.register_with_aas）で、試しの置き場に aas.config.json を書く。
3. AdaptiveAIStudio の自分のコード（src/core/mcp-setup.ts の startMcpServers）にその設定を読ませ、
   つながった道具の数を数え、list_roles を 1 回呼ぶ。

使い方: python tools/aas_link.py <AdaptiveAIStudio の置き場>
出力は 1 行の JSON。道具が 0 件か、呼び出しが失敗なら終了コード 1。Node 22.6 以上が要る。
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from company import partners  # noqa: E402

SCRIPT = """
import { readFileSync } from 'node:fs';
import { startMcpServers } from '%(aas)s/src/core/mcp-setup.ts';
const config = JSON.parse(readFileSync(process.argv[2], 'utf8'));
const logs = [];
const clients = await startMcpServers(config, (lv, t) => logs.push(lv + ': ' + t));
const c = clients[0];
for (let i = 0; i < 40 && !(c && (c.tools ?? []).length) && !(c && c.failure); i++) await new Promise((r) => setTimeout(r, 250));
const tools = (c && c.tools) ?? [];
let called = null;
try { called = (await c.call('list_roles', {})).text.slice(0, 120); } catch (e) { called = 'error: ' + String(e); }
console.log(JSON.stringify({ logs, failure: (c && c.failure) ?? null, tools: tools.length, list_roles: called }));
process.exit(0);
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    if len(sys.argv) != 2 or not (Path(sys.argv[1]) / "src" / "core" / "mcp-setup.ts").is_file():
        print(__doc__)
        return 2
    aas = Path(sys.argv[1]).resolve()
    port = free_port()
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "company.server:app", "--host", "127.0.0.1",
                               "--port", str(port), "--log-level", "warning"], cwd=ROOT)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1).close()
                break
            except OSError:
                time.sleep(0.25)
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "aas.config.json"
            partners.register_with_aas(f"http://127.0.0.1:{port}/mcp", config)
            script = Path(tmp) / "link.ts"
            script.write_text(SCRIPT % {"aas": aas.as_posix()}, encoding="utf-8")
            out = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", str(script), str(config)],
                                 cwd=aas, capture_output=True, text=True, timeout=90)
        line = (out.stdout.strip().splitlines() or [""])[-1]
        print(line or json.dumps({"error": out.stderr.strip()[-400:]}, ensure_ascii=False))
        try:
            result = json.loads(line)
        except ValueError:
            return 1
        return 0 if result.get("tools") and not str(result.get("list_roles") or "error").startswith("error") else 1
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__ == "__main__":
    raise SystemExit(main())
