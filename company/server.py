"""HTTPサーバー。UIを配信し、実行を開始し、進捗をSSEで流す。

ブラウザからも、pywebview のウィンドウからも同じものを見る。
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .proc import hidden
from . import controls, gemini, local_llm, localonly, mcp_http, org, partners, repos, runner, updater
from . import config as config_module
from . import paths
from .config import ROOT, load_config
from .providers import ProviderError, answer_check, make_provider, provider_catalog

UI_DIR = paths.APP_ROOT / "ui"   # 画面はプログラム側。作業場（ROOT）ではない



@contextlib.asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    """起動したら、社員の勤務と、開けてあったスマホの口を動かし始める。"""
    from . import phone, workday  # noqa: PLC0415
    workday.WORKDAY.start()
    phone.reopen()
    yield


app = FastAPI(title="Company", docs_url=None, redoc_url=None, lifespan=_lifespan)
app.add_middleware(localonly.LocalOnly)   # 別のサイトのスクリプトと、名前を向け直す手口から /api と /mcp を守る
app.include_router(mcp_http.router)
# キャラクターの絵とアイコン。画面は依存なしの 1 ファイルだが、絵だけは別に置く（HTML に埋めると 1 MB を超える）
app.mount("/characters", StaticFiles(directory=UI_DIR / "characters"), name="characters")
app.mount("/icon", StaticFiles(directory=UI_DIR / "icon"), name="icon")
if (UI_DIR / "staff").is_dir():
    app.mount("/staff", StaticFiles(directory=UI_DIR / "staff"), name="staff")


@app.exception_handler(Exception)
def _unexpected(_: Request, exc: Exception) -> JSONResponse:
    """拾っていない失敗も、英語の Internal Server Error ではなく、画面がそのまま出せる文にする。中身は uvicorn が記録に残す。"""
    return JSONResponse({"detail": f"会社の中で失敗しました（{type(exc).__name__}）。くわしくは作業場の logs/app.log を見てください"}, status_code=500)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(UI_DIR / "index.html")


@app.get("/api/state")
def state() -> dict[str, Any]:
    config = load_config()
    return {
        "version": updater.current(),
        "company": config.company,
        "autonomy": config.autonomy,
        "cadences": {k: v for k, v in config.raw.get("cadence", {}).items()},
        "roles": runner.list_roles(),
        "settings": runner.public_settings(),
        "runs": runner.REGISTRY.history(),
        "workspace": str(ROOT),
    }


class SettingsPatch(BaseModel):
    provider: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    temperature: float | None = None
    max_turns: int | None = None
    max_tokens_per_run: int | None = None
    roles: dict[str, dict[str, Any]] | None = None
    webhook_url: str | None = None
    notify_on: str | None = None
    ui_animation: bool | None = None   # 動き（社員の揺れ、跳ね、点滅）。重い機械では切れる
    ui_characters: bool | None = None  # 社員の絵そのもの。切ると名前だけの軽い表示になる
    ui_theme: str | None = None        # system | dark | light
    context: int | None = None
    gpu_layers: int | None = None


@app.get("/api/voice")
def api_voice_status() -> dict[str, Any]:
    """声で指示できるか（Windows の音声認識が入っているか）。"""
    from . import voice  # noqa: PLC0415
    return voice.status()


@app.post("/api/voice/listen")
async def api_voice_listen(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """マイクから 1 回分を聞き取る。認識は別のスレッドで行い、画面は待てる。"""
    import asyncio  # noqa: PLC0415
    from . import voice  # noqa: PLC0415
    try:
        seconds = int((body or {}).get("seconds") or 15)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(400, "seconds は秒の数で渡してください") from exc
    return await asyncio.to_thread(voice.listen, seconds)


@app.post("/api/settings")
def update_settings(patch: SettingsPatch) -> dict[str, Any]:
    try:
        runner.save_settings(patch.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return runner.public_settings()


@app.get("/api/providers")
def providers() -> dict[str, Any]:
    return {"providers": provider_catalog()}


@app.get("/api/hardware")
def api_hardware() -> dict[str, Any]:
    """この機械の力（メモリ、GPU、内蔵エンジンの版）と、入る中で一番大きい模型。"""
    from . import hardware  # noqa: PLC0415
    ctx = int(runner.load_settings().get("context", 8192) or 8192)
    return {**hardware.status(ctx), "recommended": local_llm.recommended(ctx), "plan": dict(local_llm.LAST_PLAN)}


@app.get("/api/workday")
def get_workday() -> dict[str, Any]:
    from . import workday  # noqa: PLC0415
    return workday.WORKDAY.status()


@app.post("/api/workday")
def set_workday(body: dict[str, Any]) -> dict[str, Any]:
    from . import workday  # noqa: PLC0415
    shift = {key: bool(body[key]) for key in ("enabled", "night_enabled") if key in body}
    if shift:
        workday.WORKDAY.set_shift(**shift)
    return workday.WORKDAY.status()


@app.get("/api/tasks")
def get_tasks() -> dict[str, Any]:
    from . import tasks  # noqa: PLC0415
    return {"tasks": tasks.listing(), "labels": tasks.LABELS, "roles": runner.list_roles(), "kinds": tasks.KINDS}


@app.post("/api/tasks")
def post_task(body: dict[str, Any]) -> Any:
    from fastapi.responses import JSONResponse  # noqa: PLC0415
    from . import tasks  # noqa: PLC0415
    if error := tasks.role_error(body.get("role")):
        return JSONResponse({"error": error}, status_code=400)
    row = tasks.add(body.get("title", ""), body.get("role") or "", body.get("note", ""),
                    priority=body.get("priority", 2), kind=body.get("kind") or "その他",
                    night=bool(body.get("night")))
    return JSONResponse(row, status_code=400) if "error" in row else row


@app.post("/api/tasks/{task_id}")
def patch_task(task_id: str, body: dict[str, Any]) -> Any:
    from fastapi.responses import JSONResponse  # noqa: PLC0415
    from . import tasks  # noqa: PLC0415
    if body.get("remove"):
        return tasks.remove(task_id)
    row = tasks.update(task_id, **{k: body.get(k) for k in ("title", "role", "note", "priority", "status")})
    return JSONResponse(row, status_code=400) if "error" in row else row


@app.get("/api/phone")
def get_phone() -> dict[str, Any]:
    from . import phone  # noqa: PLC0415
    return phone.status()


@app.post("/api/phone")
def post_phone(body: dict[str, Any]) -> dict[str, Any]:
    from . import phone  # noqa: PLC0415
    if body.get("forget"):
        phone.forget_all()
        return phone.status()
    return phone.start() if body.get("on", True) else phone.stop()


@app.get("/api/watches")
def get_watches() -> dict[str, Any]:
    from . import monitor  # noqa: PLC0415
    try:
        return {"watches": monitor.listing(strict=True)}
    except monitor.WatchesReadError as exc:   # 0 件に見せると、監視が消えたように見える
        return {"watches": [], "unreadable": str(exc)}


@app.post("/api/watches")
def post_watch(body: dict[str, Any]) -> dict[str, Any]:
    from . import monitor  # noqa: PLC0415
    if body.get("remove"):
        return monitor.remove(body["remove"])
    if body.get("check"):
        monitor.check_all()
        return {"watches": monitor.listing()}
    return monitor.add(body.get("target", ""), body.get("name", ""))


def _facility() -> dict[str, Any]:
    from . import guard, janitor  # noqa: PLC0415
    return {"janitor": janitor.last(), "guard": guard.last()}


@app.get("/api/facility")
def get_facility() -> dict[str, Any]:
    """清掃員と警備の、最後の結果。まだ動いていない方は null。"""
    return _facility()


@app.post("/api/facility")
def post_facility(body: dict[str, Any]) -> dict[str, Any]:
    from . import guard, janitor  # noqa: PLC0415
    if body.get("sweep"):
        janitor.sweep()
    if body.get("patrol"):
        guard.patrol()
    return _facility()


@app.get("/api/task-links")
def get_task_links() -> dict[str, Any]:
    from . import task_links  # noqa: PLC0415
    return {"links": task_links.listing(), "kinds": task_links.KINDS}


@app.post("/api/task-links")
def post_task_link(body: dict[str, Any]) -> dict[str, Any]:
    from . import task_links  # noqa: PLC0415
    if body.get("remove"):
        return task_links.remove(body["remove"])
    if body.get("sync"):
        return {"synced": task_links.sync_all()}
    out = task_links.add(body.get("kind", ""), body.get("token", ""), body.get("target", ""),
                         body.get("name", ""), body.get("role") or "ceo")
    if "error" not in out and out["kind"] != "mcp":
        out["synced"] = task_links.sync_all()
    return out


@app.get("/api/ideas")
def api_ideas(limit: int = 50) -> dict[str, Any]:
    """溜まっているアイデアと提案（新しい順）。"""
    from . import ideas  # noqa: PLC0415
    return {"ideas": ideas.listing(limit)}


@app.post("/api/ideas")
async def api_ideas_generate(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """アイデアと提案を出す。IDEAMAN がつながれば溜まった案を、無ければ会社の状態と材料から出す。"""
    import asyncio  # noqa: PLC0415
    from . import ideas  # noqa: PLC0415
    count = int((body or {}).get("count") or 5)
    return await asyncio.to_thread(ideas.generate, max(1, min(count, 20)))


@app.post("/api/ideas/{idea_id}/rate")
def api_ideas_rate(idea_id: str, body: dict[str, Any]) -> dict[str, Any]:
    from . import ideas  # noqa: PLC0415
    return ideas.rate(idea_id, int(body.get("score", 0)))


@app.post("/api/ideas/{idea_id}/adopt")
def api_ideas_adopt(idea_id: str) -> dict[str, Any]:
    from . import ideas  # noqa: PLC0415
    return ideas.adopt(idea_id)


@app.get("/api/gpu")
def api_gpu(check: bool = False) -> dict[str, Any]:
    """内蔵エンジンの GPU 版の状態。check=true で取り先が生きているかも見る（取らない）。"""
    from . import gpu  # noqa: PLC0415
    out = {**gpu.state(), "message": gpu.message()}
    if check:
        out["sources"] = gpu.check_sources()
    return out


@app.get("/api/engines")
async def api_engines() -> dict[str, Any]:
    """手元で動いている AI のエンジン（Strata、Ollama、LM Studio、AdaptiveAIStudio）。URL を書かずに「使う」で選べる。"""
    import asyncio  # noqa: PLC0415
    from . import engines  # noqa: PLC0415
    return {"engines": await asyncio.to_thread(engines.detect)}


class ModelsRequest(BaseModel):
    provider: str
    base_url: str = ""
    api_key: str = ""
    context: int = 0


@app.post("/api/models")
def models_post(req: ModelsRequest) -> dict[str, Any]:
    """画面はこちらを使う。鍵を URL のクエリに入れると、記録や履歴に残る。"""
    return models(req.provider, req.base_url, req.api_key, req.context)


@app.get("/api/models")
def models(provider: str, base_url: str = "", api_key: str = "", context: int = 0) -> dict[str, Any]:
    if provider == "builtin":
        ctx = int(context or runner.load_settings().get("context", 8192) or 8192)
        catalog = local_llm.list_models(ctx)
        return {"models": [m["id"] for m in catalog if m["downloaded"]], "catalog": catalog}
    try:
        # モデル名は一覧取得に不要なのでダミーを入れる
        if not api_key or api_key == runner.KEPT:   # 画面は保存した鍵を持っていない。そのサービス用に保存した鍵で確かめる
            api_key = runner.saved_key_for(provider)
        p = make_provider({"provider": provider, "base_url": base_url, "api_key": api_key, "model": "-"})
        return {"models": p.list_models()}
    except ProviderError as exc:
        return {"models": [], "error": str(exc)}


class CheckRequest(BaseModel):
    provider: str
    model: str
    base_url: str = ""
    api_key: str = ""
    context: int | None = None
    gpu_layers: int | None = None
    role: str | None = None   # 役職の上書きで確かめるとき


@app.post("/api/check")
def check(req: CheckRequest) -> dict[str, Any]:
    """選んだ AI に 1 問送って、本当に答えるかを見る。設定の正しさはこれでしか分からない。"""
    asked = req.model_dump(exclude_none=True)
    saved = runner.load_settings()
    if asked.get("api_key") in ("", runner.KEPT):   # 画面は保存した鍵を持っていない。そのサービス用に保存した鍵で確かめる
        asked["api_key"] = runner.saved_key_for(req.provider, saved)
    settings = {**saved, **asked}
    if req.role:
        settings = runner.settings_for_role(settings, req.role)
    try:
        return answer_check(settings)
    except ProviderError as exc:
        return {"error": str(exc), "kind": exc.kind}


class DownloadRequest(BaseModel):
    model_id: str


@app.post("/api/download")
def download(req: DownloadRequest) -> dict[str, Any]:
    try:
        return local_llm.DOWNLOADS.start(req.model_id).as_dict()
    except ProviderError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/download/{model_id}")
def download_status(model_id: str) -> dict[str, Any]:
    d = local_llm.DOWNLOADS._active.get(model_id)
    if d is None:
        raise HTTPException(404, "ダウンロード中ではありません")
    return d.as_dict()


class StartRequest(BaseModel):
    kind: str            # cycle | role
    target: str          # cadence 名 or 役職名
    instruction: str | None = None


@app.post("/api/runs")
def start(req: StartRequest) -> dict[str, Any]:
    try:
        if req.kind == "cycle":
            run = runner.start_cycle(req.target, req.instruction)
        elif req.kind == "role":
            run = runner.start_role(req.target, req.instruction)
        else:
            raise HTTPException(400, f"kind は cycle か role: {req.kind}")
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return run.summary()


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    data = runner.REGISTRY.load(run_id)
    if data is None:
        raise HTTPException(404, "run not found")
    return data


@app.delete("/api/runs/{run_id}")
def delete_run(run_id: str) -> dict[str, Any]:
    """履歴から 1 件消す。実行中は消せない。"""
    if not runner.REGISTRY.delete(run_id):
        raise HTTPException(409, "実行中か、記録がありません")
    return {"deleted": run_id}


@app.post("/api/workspace/open")
def workspace_open() -> dict[str, Any]:
    """作業場をファイルの画面（エクスプローラー）で開く。中身を自分で見られるように。"""
    import subprocess  # noqa: PLC0415
    target = str(ROOT)
    try:
        if sys.platform == "win32":
            os.startfile(target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
    except OSError as exc:
        return {"error": f"開けません: {exc}", "path": target}
    return {"path": target}


@app.get("/api/workspace")
def workspace_info() -> dict[str, Any]:
    """作業場に何があるか。画面の「このアプリ」とメニューの「作業場」で見せる。"""
    items = []
    for name in ("company.yaml", "org.yaml", "agents", "product", "docs", "data", "logs", ".claude", "README.md", "CLAUDE.md"):
        p = ROOT / name
        if not p.exists():
            continue
        if p.is_dir():
            n = sum(1 for _ in p.rglob("*") if _.is_file())
            items.append({"name": name + "/", "what": WORKSPACE_WHAT.get(name, ""), "count": n})
        else:
            items.append({"name": name, "what": WORKSPACE_WHAT.get(name, ""), "count": None})
    return {"path": str(ROOT), "items": items, "git": (ROOT / ".git").exists()}


WORKSPACE_WHAT = {
    "company.yaml": "会社の設定（名前、使命、承認なしでやること、KPI）",
    "org.yaml": "会社の形（親会社 → 子会社 → 部門 → 部署 → 課）",
    "agents": "役職の定義（1 役職 1 ファイル）",
    "product": "会社が作る製品",
    "docs": "憲章、手順書、知識、報告",
    "data": "記録（実行の履歴、意思決定、実績、設定、模型）",
    "logs": "起動の記録（起動しないときはここを見る）",
    ".claude": "働き方のスキル（Ciel）",
    "README.md": "説明",
    "CLAUDE.md": "作業の決まり",
}


@app.get("/api/deliverables")
def deliverables() -> dict[str, Any]:
    """成果物の一覧。意思決定の記録、製品の変更（git log）、報告、実績。中身は /api/files で読む。"""
    import subprocess  # noqa: PLC0415

    decisions = []
    ddir = ROOT / "data" / "decisions"
    if ddir.is_dir():
        for path in sorted(ddir.glob("*.md"), reverse=True):
            text = path.read_text(encoding="utf-8", errors="replace")
            first = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.strip()), path.stem)
            decisions.append({"path": str(path.relative_to(ROOT)).replace("\\", "/"), "title": first,
                              "size": len(text), "mtime": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="minutes")})
    commits: list[dict[str, Any]] = []
    try:
        out = subprocess.run(["git", "log", "--date=iso-strict", "--pretty=%h%x1f%ad%x1f%s", "--stat=120", "-n", "40"],
                             cwd=ROOT, capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace", **hidden())
        block: dict[str, Any] | None = None
        for line in out.stdout.splitlines():
            if "\x1f" in line:
                h, d, msg = line.split("\x1f", 2)
                block = {"hash": h, "date": d[:16].replace("T", " "), "message": msg, "files": []}
                commits.append(block)
            elif block is not None and line.strip() and "|" in line:
                block["files"].append(line.strip().split("|")[0].strip())
    except (OSError, subprocess.SubprocessError):
        pass
    reports = []
    rdir = ROOT / "docs" / "reports"
    if rdir.is_dir():
        for path in sorted(rdir.rglob("*.md")):
            reports.append({"path": str(path.relative_to(ROOT)).replace("\\", "/"), "title": path.stem,
                            "mtime": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="minutes")})
    rows = []
    if config_module.RUNS_PATH.exists():
        import csv  # noqa: PLC0415
        with config_module.RUNS_PATH.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))[-200:]
    return {"decisions": decisions, "commits": commits, "reports": reports, "runs": list(reversed(rows)), "workspace": str(ROOT)}


@app.post("/api/runs/{run_id}/stop")
def stop_run(run_id: str) -> dict[str, Any]:
    run = runner.REGISTRY.get(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    run.stop.set()
    return run.summary()


@app.get("/api/runs/{run_id}/events")
def events(run_id: str) -> StreamingResponse:
    run = runner.REGISTRY.get(run_id)
    if run is None:
        raise HTTPException(404, "run not found")

    def stream():
        index = 0
        while True:
            batch = run.wait_for(index, timeout=15)
            for event in batch:
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            index += len(batch)
            if run.status != "running" and index >= len(run.events):
                yield f"event: end\ndata: {json.dumps(run.summary())}\n\n"
                return
            if not batch:
                yield ": keepalive\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/files/{path:path}")
def read_repo_file(path: str) -> dict[str, Any]:
    if "\0" in path:
        raise HTTPException(400, "ファイルの名前に使えない文字が入っています")
    target = (ROOT / path).resolve()
    try:
        target.relative_to(ROOT.resolve())
    except ValueError:
        raise HTTPException(403, "リポジトリの外です")
    if not target.is_file():
        raise HTTPException(404, "not found")
    if paths.is_key_file(target):
        raise HTTPException(403, paths.KEY_FILE_REFUSAL)
    return {"path": path, "content": target.read_text(encoding="utf-8", errors="replace")}


# --------------------------------------------------------------------------- #
# アプリ本体の更新（CharacterDesigner の「更新を確かめる」と同じ）
# --------------------------------------------------------------------------- #


@app.get("/api/update")
def update_check(quiet: bool = True) -> dict[str, Any]:
    """新しい版が出ていないか見るだけ。quiet=false はユーザーが押したときで、確かめられない理由も返す。"""
    try:
        found = updater.check(quiet=quiet)
    except Exception as exc:
        return {"current": updater.current(), "error": f"確かめられませんでした: {exc}"}
    return {"current": updater.current(), "newer": found}


@app.post("/api/update")
def update_apply() -> dict[str, Any]:
    """新しい Setup.exe を取って起こす。入れるかどうかはその案内でユーザーが決める。"""
    if any(r.status == "running" for r in runner.REGISTRY.all()):
        raise HTTPException(409, "いま実行中です。終わってから更新してください")
    try:
        found = updater.check(quiet=False)
    except Exception as exc:
        raise HTTPException(502, f"確かめられませんでした: {exc}") from exc
    if not found or not found.get("setup"):
        return {"current": updater.current(), "newer": None}
    try:
        path = updater.download(found["setup"], digest=found.get("digest"))
        started = updater.launch(path)
    except Exception as exc:
        raise HTTPException(500, f"更新を取れませんでした: {exc}") from exc
    return {"current": updater.current(), "newer": found, "setup": str(path), "started": started,
            "verified": bool(updater.LAST_DOWNLOAD.get("verified"))}


# --------------------------------------------------------------------------- #
# AI Studio / Gemini 側から会社を操作するための入口
# --------------------------------------------------------------------------- #


# ---------- 同じ作者のツールとの連携 ----------

@app.get("/api/partners")
def partners_list() -> dict[str, Any]:
    """相手ごとに生きているかを短く見る。落ちている相手は理由つきで出す。"""
    return {"partners": [partners.probe(p) for p in partners.load()],
            "file": str(partners.PARTNERS_FILE), "register_error": partners.REGISTER_ERROR["text"]}


@app.get("/api/staff")
def staff_list() -> dict[str, Any]:
    """子会社ごとの社員（デフォルメのアニメ調のイラスト）。tools/staff_build.py が書く。"""
    path = UI_DIR / "staff" / "staff.json"
    if not path.exists():
        return {"staff": []}
    return {"staff": json.loads(path.read_text(encoding="utf-8"))}


@app.get("/api/org")
def org_tree() -> dict[str, Any]:
    """会社の形（親会社 → 子会社 → 部門 → 部署 → 課）に、席のつながりを乗せて返す。"""
    tree = org.load()
    probes = {p["id"]: partners.probe(p) for p in partners.load()}
    known_roles = {r["role"] for r in runner.list_roles()}
    return {"tree": org.annotate(tree, probes), "file": str(org.ORG_PATH),
            "errors": org.validate(tree, set(probes), known_roles)}


@app.get("/api/repos")
def repos_list() -> dict[str, Any]:
    cache = repos.load_cache()
    return {**cache, "stale": repos.stale(cache.get("repos", [])), "owner": repos.owner_from_env(),
            "token": bool(repos.token_from_env())}


class ReposSync(BaseModel):
    owner: str = ""
    token: str = ""


@app.post("/api/repos/sync")
def repos_sync(req: ReposSync) -> dict[str, Any]:
    """GitHub からリポジトリを取り、業種ごとの子会社として会社の形に足す。
    トークンは環境変数（GITHUB_TOKEN）か、この呼び出しの中でだけ使い、保存しない。"""
    owner = req.owner or repos.owner_from_env()
    token = req.token or repos.token_from_env()
    try:
        return repos.sync(owner, token, org.manual_names())
    except RuntimeError as exc:
        return {"error": str(exc)}


class OrgPatch(BaseModel):
    tree: dict[str, Any]


@app.post("/api/org")
def org_save(patch: OrgPatch) -> dict[str, Any]:
    """木を丸ごと置き換える。誤り（無い席、無い役職、二重の席）があれば保存しない。"""
    known_roles = {r["role"] for r in runner.list_roles()}
    errors = org.validate(patch.tree, {p["id"] for p in partners.load()}, known_roles)
    if errors:
        raise HTTPException(400, "；".join(errors))
    org.save(patch.tree)
    return {"file": str(org.ORG_PATH), "sections": len(org.sections(patch.tree))}


@app.get("/api/partners/{partner_id}/tools")
def partner_tools(partner_id: str) -> dict[str, Any]:
    p = partners.get(partner_id)
    if p is None:
        raise HTTPException(404, f"相手がありません: {partner_id}")
    if not p.get("mcp"):
        return {"tools": [], "note": "この相手は MCP の口を持ちません"}
    try:
        return {"tools": partners.list_tools(p)}
    except partners.PartnerError as exc:
        return {"tools": [], "error": str(exc)}


class PartnerCall(BaseModel):
    tool: str
    args: dict[str, Any] = {}


@app.post("/api/partners/{partner_id}/call")
def partner_call(partner_id: str, req: PartnerCall) -> dict[str, Any]:
    p = partners.get(partner_id)
    if p is None or not p.get("mcp"):
        raise HTTPException(404, f"MCP の口を持つ相手がありません: {partner_id}")
    try:
        return partners.call_tool(p, req.tool, req.args)
    except partners.PartnerError as exc:
        return {"error": str(exc)}


@app.post("/api/partners/aas/register")
def partner_aas_register(request: Request) -> dict[str, Any]:
    """AdaptiveAIStudio の設定に、この Company の /mcp を書く。向こうから会社を動かせるようにする。"""
    base = str(request.base_url).rstrip("/")
    return partners.register_with_aas(f"{base}/mcp")


class PartnersPatch(BaseModel):
    entries: list[dict[str, Any]]


@app.post("/api/partners")
def partners_save(patch: PartnersPatch) -> dict[str, Any]:
    """partners.json を丸ごと置き換える（非公開のツールや置き場の違いはここに書く）。"""
    partners.save_extra(patch.entries)
    return {"file": str(partners.PARTNERS_FILE), "count": len(patch.entries)}


@app.get("/api/gemini/functions")
def gemini_functions() -> dict[str, Any]:
    """Gemini API の tools にそのまま渡せる関数定義。AI Studio の Function calling 設定にも貼れる。"""
    return gemini.company_tool_declarations()


class FunctionCall(BaseModel):
    name: str
    args: dict[str, Any] = {}


@app.post("/api/gemini/call")
def gemini_call(call: FunctionCall) -> dict[str, Any]:
    """関数名と引数で会社を操作する。Gemini の functionCall をそのまま中継できる。"""
    return controls.dispatch(call.name, call.args)
