"""スマホから会社に依頼を出す口。

外出先や別の部屋から、やってほしいことを積み、進み具合を見る。PC のアプリ本体は 127.0.0.1 だけで聞いていて
外からは触れないので、スマホ用には別の小さな口を家の中のネットワーク（LAN）に向けて開く。

守ること:
・開くのはオーナーが「スマホをつなぐ」を押したときだけ。押すまで外向きの口は無い。
  開けたままアプリを起動し直したときは、つないだスマホがあれば開き直す（毎回 PC の前に戻らせない）。
  「閉じる」を押すか、つないだスマホを忘れると、次の起動では開かない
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
import unicodedata
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import paths, tasks
from .config import DATA_DIR

STATE_PATH = DATA_DIR / "phone.json"
PORT = 8787
CODE_TTL = 600
MAX_TRIES = 5
COOKIE = "company_phone"
# ページはプログラム側（APP_ROOT）の ui/ から読む。作業場（ROOT）には配布版で ui/ が
# 写されていないため、ROOT から読むと配布版でページが開けなかった（server の UI_DIR と同じ場所）
PAGE = paths.APP_ROOT / "ui" / "phone.html"

_lock = threading.Lock()
_state_lock = threading.Lock()  # phone.json の読んで書く間。登録と「閉じる」が重なっても、片方を消さない
_pair: dict[str, Any] = {"code": "", "until": 0.0, "tries": 0}
_server: dict[str, Any] = {"server": None, "thread": None, "port": 0, "since": "", "beacon": None}
_failed = [0]  # 数字をまちがえた回数（開いてからの合計）。警備が見る

# スマホのアプリが、番地を打たずに PC を見つけるための呼びかけと答え。
# アプリは家の中のネットワークに PROBE を投げ、PC は「ここにいる」と口の番号だけを答える。
# 答えるのは口を開いている間だけで、答えに名前や中身は入れない（いることと番号しか分からない）。
PROBE = b"COMPANY-PHONE?"
REPLY = "COMPANY-PHONE!"


def _load(path: Path | None = None) -> dict[str, Any]:
    try:
        d = json.loads((path or STATE_PATH).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save(d: dict[str, Any], path: Path | None = None) -> None:
    path = path or STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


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
    # 日本語の入力のまま打った全角の数字を半角に直す。数字でない文字は、まちがいとして下で数える
    # （compare_digest は ASCII でない str を受け取らず例外になるので、バイト列で比べる）
    typed = unicodedata.normalize("NFKC", code).strip().encode("utf-8", "replace")
    with _lock:
        if not _pair["code"] or now > _pair["until"]:
            return None
        if not hmac.compare_digest(typed, _pair["code"].encode("utf-8")):
            _pair["tries"] += 1
            _failed[0] += 1
            if _pair["tries"] >= MAX_TRIES:
                _pair.update(code="", until=0.0)  # 総当たりさせない。PC でもう一度出してもらう
            return None
        _pair.update(code="", until=0.0, tries=0)  # 1 回で使い切る
    token = secrets.token_urlsafe(32)
    with _state_lock:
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
    with _state_lock:
        d = _load(path)
        d["devices"] = []
        _save(d, path)


def _remember_open(on: bool) -> None:
    """開けたままか閉じたかを残す。次の起動で開き直すかを、これで決める。"""
    with _state_lock:
        d = _load()
        if bool(d.get("open")) != on:
            d["open"] = on
            _save(d)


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
ICON = PAGE.parent / "icon" / "app-256.png"   # ページと同じくプログラム側から読む（配布版の作業場に ui/ は無い）
MANIFEST = {"name": "Company", "short_name": "Company", "lang": "ja", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#131314", "theme_color": "#131314",
            "icons": [{"src": "/icon.png", "sizes": "256x256", "type": "image/png"}]}


@app.get("/icon.png")
def icon() -> FileResponse:
    return FileResponse(ICON, media_type="image/png")


@app.get("/manifest.webmanifest")
def manifest() -> JSONResponse:
    return JSONResponse(MANIFEST, media_type="application/manifest+json")


async def _body(request: Request) -> dict[str, Any] | None:
    """本文の JSON のオブジェクト。空、壊れた文字、配列などは None。"""
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def _unreadable() -> JSONResponse:
    return JSONResponse({"error": "送られた内容を読めませんでした。ページを開き直して、もう一度押してください"}, status_code=400)


@app.post("/pair")
async def do_pair(request: Request) -> JSONResponse:
    body = await _body(request)
    if body is None:
        return _unreadable()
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
    body = await _body(request)
    if body is None:
        return _unreadable()
    # 型の違う値は tasks.add が理由を付けて断る。ここで str や int に直すと、例外になるか、題が「None」の仕事になる
    row = tasks.add(body.get("title", ""), "", body.get("note", ""), by="スマホ",
                    priority=body.get("priority", 2), kind=body.get("kind") or "その他",
                    night=bool(body.get("night")))
    return JSONResponse(row, status_code=400 if "error" in row else 200)


# ---------- アプリから見つけてもらう ----------

class Beacon:
    """PROBE に REPLY を返すだけの小さな UDP の受け口。口（TCP）とは別のスレッドで動く。"""

    def __init__(self, tcp_port: int, port: int = PORT) -> None:
        self.tcp_port = tcp_port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", port))  # noqa: S104  家の中のスマホからの呼びかけを受けるため。口を開いている間だけ
        self.sock.settimeout(1.0)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, peer = self.sock.recvfrom(64)
            except socket.timeout:
                continue
            except OSError:
                return  # 閉じられた
            if data.strip() == PROBE:
                try:
                    self.sock.sendto(f"{REPLY} {self.tcp_port}".encode("utf-8"), peer)
                except OSError:
                    continue  # その相手には返せなかっただけ。次の呼びかけを待つ

    def close(self) -> None:
        self._stop.set()
        self.sock.close()


# ---------- 開く・閉じる ----------

def _open(port: int) -> str:
    """口を開く。もう開いていれば何もしない。開けなければ理由を返す。"""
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
            _server.update(server=server, thread=t, port=sock.getsockname()[1],
                           since=time.strftime("%Y-%m-%dT%H:%M:%S"))
            try:
                _server["beacon"] = Beacon(_server["port"])
            except OSError:
                _server["beacon"] = None  # 呼びかけの口が取れないだけ。番地を打てばつながる
            break
        else:
            return f"スマホ用の口を開けません: {last}"
    return ""


def start(port: int = PORT) -> dict[str, Any]:
    if error := _open(port):
        return {"error": error}
    _remember_open(True)
    return status(code=new_code())


def reopen() -> None:
    """アプリの起動時に呼ぶ。前に開けたままで、つないだスマホがあるときだけ開き直す。数字は出さない。"""
    d = _load()
    if d.get("open") and d.get("devices") and (error := _open(PORT)):
        print(error, flush=True)


def _close() -> None:
    server = _server["server"]
    if server is not None:
        server.should_exit = True
        if _server.get("beacon") is not None:
            _server["beacon"].close()
        _server.update(server=None, thread=None, port=0, since="", beacon=None)
    with _lock:
        _pair.update(code="", until=0.0)


def stop() -> dict[str, Any]:
    _close()
    _remember_open(False)
    return status()


def status(code: str | None = None) -> dict[str, Any]:
    on = _server["server"] is not None
    return {"on": on, "address": f"{lan_ip()}:{_server['port']}" if on else "",
            "code": code if code is not None else (_pair["code"] if time.time() <= _pair["until"] else ""),
            "minutes": CODE_TTL // 60, "devices": devices(),
            "since": _server["since"], "failed": _failed[0], "findable": _server.get("beacon") is not None}
