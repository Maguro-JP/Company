"""本物のモデルで会社を 1 回まわして確かめる（偽サーバーではなく）。

1. 指定のモデルを取り、機械に合わせた載せ方（GPU に全部・分ける・CPU・ディスクから）で読み、本当に答えるかを見る
2. タスクを 1 件積み、勤務と同じ経路（workday._do → 役職が実行 → tasks.sync）で社員に片付けさせ、完了と結果を見る

使い方: python tools/real_run.py qwen2.5-coder-3b [--task] [--max-wait 1800]
出力は 1 行ずつの JSON。CI と手元の両方で使う。
"""
from __future__ import annotations

import json
import resource
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from company import hardware, local_llm, runner, tasks, workday  # noqa: E402


def say(**kw) -> None:
    print(json.dumps(kw, ensure_ascii=False), flush=True)


def rss_gb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024 / 1024, 2)


def fetch(model_id: str) -> Path:
    path = local_llm.model_path(model_id)
    if not path.exists():
        d = local_llm.DOWNLOADS.start(model_id)
        while not getattr(d, "finished", False) and not getattr(d, "error", None):
            time.sleep(5)
        if getattr(d, "error", None):
            raise SystemExit(f"取れません: {d.error}")
    return path


def ask(model_id: str, n_ctx: int) -> None:
    path = fetch(model_id)
    t0 = time.time()
    p = local_llm.BuiltinProvider(model_id, n_ctx=n_ctx, n_gpu_layers=-1, max_tokens=48)
    turn = p.complete("あなたは会社の社員です。日本語で短く答えます。", [p.user_message("1+1 はいくつ？数字だけ答えてください。")], [], 0.0)
    say(step="answer", model=model_id, bytes=path.stat().st_size, layers=hardware.gguf_block_count(path),
        plan=local_llm.LAST_PLAN, seconds=round(time.time() - t0, 1), rss_gb=rss_gb(), text=(turn.text or "")[:80])


def task(model_id: str, max_wait: int) -> None:
    runner.save_settings({"provider": "builtin", "model": model_id, "max_turns": 6})
    row = tasks.add("今の会社の名前と役職の数を 1 行で書く", kind="調査", priority=1)
    day = workday.Day()
    job = {"kind": "task", "target": row["role"], "id": row["id"], "label": "real_run"}
    t0 = time.time()
    workday._do(job, day)
    while time.time() - t0 < max_wait:
        tasks.sync({r.id: r for r in runner.REGISTRY.all()})
        now = next(r for r in tasks.listing() if r["id"] == row["id"])
        if now["status"] in ("done", "failed"):
            say(step="task", status=now["status"], role=now["role"], seconds=round(time.time() - t0, 1),
                result=now["result"][:200])
            tasks.remove(row["id"])
            return
        time.sleep(3)
    say(step="task", status="timeout", seconds=max_wait)
    raise SystemExit(1)


if __name__ == "__main__":
    model = sys.argv[1]
    ctx = 4096
    ask(model, ctx)
    if "--task" in sys.argv:
        wait = int(sys.argv[sys.argv.index("--max-wait") + 1]) if "--max-wait" in sys.argv else 1800
        task(model, wait)
