"""スマホから会社に依頼を出す口。

外出先や別の部屋から、やってほしいことを積み、進み具合を見る。PC のアプリ本体は 127.0.0.1 だけで聞いていて
外からは触れないので、スマホ用には別の小さな口を家の中のネットワーク（LAN）に向けて開く。

守ること:
・開くのはオーナーが「スマホをつなぐ」を押したときだけ。押すまで外向きの口は無い
・スマホに出すのは、依頼を積む・一覧を見る・勤務の様子を見る、だけ。設定、鍵、ファイル、道具には届かない
・最初の 1 回だけ、PC の画面に出た 6 桁の数字をスマホで打つ（テレビの機器の登録と同じ）。数字は 10 分で切れ、
  5 回まちがえると作り直す。通ったスマホには長い合言葉を cookie で渡し、PC 側にはそのハッシュだけを残す
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import tasks
from .config import DATA_DIR, ROOT

STATE_PATH = DATA_DIR / "phone.json"
PORT = 8787
CODE_TTL = 600
MAX_TRIES = 5
COOKIE = "company_phone"
PAGE = ROOT / "ui" / "phone.html"

_lock = threading.Lock()
_pair: dict[str, Any] = {"code": "", "until": 0.0, "tries": 0}
_server: dict[str, Any] = {"server": None, "thread": None, "port": 0}


def _load(path: Path | None = None) -> dict[str, Any]:
    try:
        d = json.loads((path or STATE_PATH).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save(d: dict[str, Any], path: Path | None = None) -> None:
    path = path or STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_code(now: float | None = None) -> str:
    now = time.time() if now is None else now
    with _lock:
        _pair.update(code=f"{secrets.randbelow(1_000_000):06d}", until=now + CODE_TTL, tries=0)
        return _pair["code"]


def pair(code: str, name: str = "", now: float | None = None, path: Path | None = None) -> str | None:
    """数字が合えば、そのスマホの合言葉を返す。合わなければ None。"""
    now = time.time() if now is None else now
    with _lock:
        if not _pair["code"] or now > _pair["until"]:
            return None
        if not hmac.compare_digest(str(code).strip(), _pair["code"]):
            _pair["tries"] += 1
            if _pair["tries"] >= MAX_TRIES:
                _pair.update(code="", until=0.0)  # 総当たりさせない。PC でもう一度出してもらう
            return None
        _pair.update(code="", until=0.0, tries=0)  # 1 回で使い切る
    token = secrets.token_urlsafe(32)
    d = _load(path)
    d.setdefault("devices", []).append({"hash": _hash(token), "name": (name or "スマホ")[:40],
                                        "paired": time.strftime("%Y-%m-%dT%H:%M:%S")})
    _save(d, path)
    return token


def allowed(token: str | None, path: Path | None = None) -> bool:
    if not token:
        return False
    h = _hash(token)
    return any(hmac.compare_digest(h, dev.get("hash", "")) for dev in _load(path).get("devices", []))


def devices(path: Path | None = None) -> list[dict[str, str]]:
    return [{"name": d["name"], "paired": d["paired"]} for d in _load(path).get("devices", [])]


def forget_all(path: Path | None = None) -> None:
    d = _load(path)
    d["devices"] = []
    _save(d, path)


def lan_ip() -> str:
    """家の中のネットワークでの、この PC の番地。外には何も送らない（UDP は connect だけでは出ていかない）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ---------- スマホに見せる小さなアプリ ----------

app = FastAPI(title="Company phone", docs_url=None, redoc_url=None, openapi_url=None)


def _ok(request: Request) -> bool:
    return allowed(request.cookies.get(COOKIE))


@app.get("/", response_class=HTMLResponse)
def page() -> str:
    return PAGE.read_text(encoding="utf-8")


# ホーム画面に入れるためのアイコンと manifest。登録の前でも渡す（iPhone はアイコンを cookie なしで取りに来る。中身に秘密は無い）
ICON = ROOT / "ui" / "icon" / "app-256.png"
MANIFEST = {"name": "Company", "short_name": "Company", "lang": "ja", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#131314", "theme_color": "#131314",
            "icons": [{"src": "/icon.png", "sizes": "256x256", "type": "image/png"}]}


@app.get("/icon.png")
def icon() -> FileResponse:
    return FileResponse(ICON, media_type="image/png")


@app.get("/manifest.webmanifest")
def manifest() -> JSONResponse:
    return JSONResponse(MANIFEST, media_type="application/manifest+json")


@app.post("/pair")
async def do_pair(request: Request) -> JSONResponse:
    body = await request.json()
    token = pair(str(body.get("code", "")), str(body.get("name", "")))
    if not token:
        return JSONResponse({"error": "数字が違うか、切れています。PC の画面で数字を出し直してください"}, status_code=403)
    res = JSONResponse({"ok": True})
    res.set_cookie(COOKIE, token, max_age=60 * 60 * 24 * 365, httponly=True, samesite="strict")
    return res


@app.get("/state")
def state(request: Request) -> JSONResponse:
    if not _ok(request):
        return JSONResponse({"paired": False}, status_code=401)
    from . import workday  # noqa: PLC0415
    rows = [{k: r.get(k) for k in ("id", "title", "kind", "night", "status", "priority", "result", "by")}
            for r in tasks.listing()][:60]
    return JSONResponse({"paired": True, "tasks": rows, "labels": tasks.LABELS, "kinds": list(tasks.KINDS),
                         "work": workday.WORKDAY.status()["state"]})


@app.post("/tasks")
async def add_task(request: Request) -> JSONResponse:
    if not _ok(request):
        return JSONResponse({"paired": False}, status_code=401)
    body = await request.json()
    row = tasks.add(str(body.get("title", "")), "", str(body.get("note", "")), by="スマホ",
                    priority=int(body.get("priority", 2) or 2), kind=str(body.get("kind") or "その他"),
                    night=bool(body.get("night")))
    return JSONResponse(row, status_code=400 if "error" in row else 200)


# ---------- 開く・閉じる ----------

def start(port: int = PORT) -> dict[str, Any]:
    import uvicorn  # noqa: PLC0415
    if _server["server"] is None:
        last: Exception | None = None
        for p in (port, port + 1, port + 2, 0):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("0.0.0.0", p))  # noqa: S104  家の中のスマホから届かせるため。開くのは押したときだけ
            except OSError as exc:
                last = exc
                sock.close()
                continue
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning", log_config=None))
            t = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
            t.start()
            _server.update(server=server, thread=t, port=sock.getsockname()[1])
            break
        else:
            return {"error": f"スマホ用の口を開けません: {last}"}
    return status(code=new_code())


def stop() -> dict[str, Any]:
    server = _server["server"]
    if server is not None:
        server.should_exit = True
        _server.update(server=None, thread=None, port=0)
    with _lock:
        _pair.update(code="", until=0.0)
    return status()


def status(code: str | None = None) -> dict[str, Any]:
    on = _server["server"] is not None
    return {"on": on, "address": f"{lan_ip()}:{_server['port']}" if on else "",
            "code": code if code is not None else (_pair["code"] if time.time() <= _pair["until"] else ""),
            "minutes": CODE_TTL // 60, "devices": devices()}
