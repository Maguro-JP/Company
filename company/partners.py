"""同じ作者のツールどうしの連携。

Microsoft のソフトどうしのように、自作のツールは互いに呼べるのが普通。Company は
相手が得意なことを相手に任せ（台帳は NetVision、絵は CharacterDesigner、画面での AI 作業は
AdaptiveAIStudio、スキルは Ciel）、自分は会社の運営だけを持つ。境界で責任を分けるため、
相手の中身には触らず、相手が公開している口（HTTP、MCP、ファイル）だけを使う。

相手の一覧は、ここに書いた既定（公開の物）と、作業場の partners.json（非公開の物や置き場の違い）
を合わせたもの。このリポジトリは public なので、非公開のツールの名前はコードに書かず、
partners.json にだけ置く。

相手の口の種類:
  http       base_url を GET して生きているかを見る（probe）。
  mcp        MCP サーバー。url（Streamable HTTP）か command（標準入出力）。tools/list と tools/call を呼ぶ
  files      ディレクトリ。あるかどうかと中身の数だけを見る（CharacterDesigner の絵、Ciel のスキル）
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .proc import POLL_SEC, hidden, kill_tree, stop_requested
from . import net, paths
from .config import ROOT
from .providers import ToolSpec

PROBE_TIMEOUT = 2.0
CALL_TIMEOUT = 120.0
# 初期化と道具の一覧を待つ上限。推測の値（相手の起動は数秒だが、ウイルス対策が見る初回は遅い）
LIST_TIMEOUT = 30.0
# 黙った相手を、次に起こすまで空ける時間。推測の値。見るたびに LIST_TIMEOUT 待つのを避ける
SILENT_TTL = 60.0
MCP_PROTOCOL = "2025-06-18"

PARTNERS_FILE = ROOT / "data" / "partners.json"


def _pictures() -> str:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return str(home / "Pictures" / "CharacterDesigner")


def _reg_install_dir(app: str) -> str:
    """同じ作者のアプリは Setup.exe が HKLM\\Software\\<App>\\InstallDir に置き場を書く。そこから探す。"""
    if sys.platform != "win32":
        return ""
    try:
        import winreg  # noqa: PLC0415
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"Software\\{app}") as key:
            return str(winreg.QueryValueEx(key, "InstallDir")[0])
    except OSError:
        return ""


def _first_existing(cands: list[str]) -> str:
    for c in cands:
        if c and Path(c).exists():
            return c
    return ""


def find_netvision_mcp() -> dict[str, Any] | None:
    """NetVision の MCP の起こし方を、ユーザーに聞かずに探す。
    配布版は NetVision-mcp.bat、開発中は backend で python -m app.mcp_server。"""
    env = os.environ
    pf = env.get("ProgramFiles", "C:\\Program Files")
    drive = (env.get("SystemDrive") or "C:") + "\\"
    roots = [env.get("NETVISION_HOME", ""), _reg_install_dir("NetVision"), str(Path(pf) / "NetVision"),
             str(Path(drive) / "NetVision"), str(Path.home() / "NetVision"), str(Path.home() / "maguro-jp" / "netvision")]
    for root in roots:
        if not root:
            continue
        bat = Path(root) / "NetVision-mcp.bat"
        if bat.exists():
            return {"command": [str(bat)], "cwd": root}
        backend = Path(root) / "backend"
        if (backend / "app" / "mcp_server.py").exists():
            py = _first_existing([str(backend / ".venv" / "Scripts" / "python.exe"), str(backend / ".venv" / "bin" / "python")]) or sys.executable
            return {"command": [py, "-m", "app.mcp_server"], "cwd": str(backend)}
    return None


def find_ideaman_mcp() -> dict[str, Any] | None:
    """IDEAMAN の MCP（python -m ideaman.mcp_server）の起こし方を、ユーザーに聞かずに探す。
    clone した置き場の .venv の Python を先に使い、無ければ今の Python で起こす。"""
    env = os.environ
    roots = [env.get("IDEAMAN_HOME", ""), str(Path.home() / "IDEAMAN"), str(Path.home() / "maguro-jp" / "ideaman"),
             str(Path.home() / "src" / "IDEAMAN"), str(Path((env.get("SystemDrive") or "C:") + "\\") / "IDEAMAN")]
    for root in roots:
        if root and (Path(root) / "ideaman" / "mcp_server.py").exists():
            py = _first_existing([str(Path(root) / ".venv" / "Scripts" / "python.exe"), str(Path(root) / ".venv" / "bin" / "python")]) or sys.executable
            return {"command": [py, "-m", "ideaman.mcp_server"], "cwd": root}
    return None


def aas_installed() -> bool:
    """AdaptiveAIStudio が入っているか（置き場の鍵か、設定の置き場があるか）。"""
    return bool(_reg_install_dir("AdaptiveAIStudio")) or aas_config_path().parent.exists()


# 部門 → 部署の席。役職の AI からは <id>__<道具> で見える。部署が増えたらここに 1 行足す
PLANNED_SEATS: tuple[tuple[str, str, str, str], ...] = (
    # (id, 部門, 部署, 仕事の単位)
    ("character_design", "アトリエ", "キャラクターデザイン", "設定画、色指定、三面図"),
    ("illustration", "アトリエ", "作画", "チャットで頼んで描く、描き直し"),
    ("art_check", "アトリエ", "検品（絵）", "崩れを数字で見る、通す・戻す"),
    ("sprite", "アトリエ", "スプライト・アニメ", "ドット絵、歩き・待機のコマ"),
    ("background_art", "アトリエ", "背景・美術", "背景、小物、舞台"),
    ("ui_art", "アトリエ", "UI・アイコン", "アプリの画面の絵、アイコン"),
    ("storyboard", "映像", "企画・絵コンテ", "台本から絵コンテ"),
    ("video_gen", "映像", "動画生成", "絵と文から動画"),
    ("video_edit", "映像", "編集", "切る、つなぐ、テロップ"),
    ("subtitle", "映像", "字幕・翻訳", "字幕、多言語"),
    ("video_publish", "映像", "書き出し・配信", "形式、サイズ、配信先"),
    ("compose", "音響", "作曲", "曲の生成、BGM"),
    ("sfx", "音響", "効果音", "SE の生成、当て込み"),
    ("ambient", "音響", "環境音・集中音", "眠りと集中の音"),
    ("mix", "音響", "ミックス・マスタリング", "音量、整音、書き出し"),
    ("tts", "ボイス", "合成音声", "文を声にする"),
    ("voice_cast", "ボイス", "声のキャスト", "キャラクターごとの声の管理"),
    ("dubbing", "ボイス", "吹き替え・字幕合わせ", "動画に声を当てる"),
    ("transcribe", "ボイス", "文字起こし", "音声を文に"),
    ("model3d", "アトリエ（3DDesigner）", "モデリング", "設定画から 3D のモデル"),
    ("texture", "アトリエ（3DDesigner）", "質感", "テクスチャ、マテリアル、色"),
    ("rig", "アトリエ（3DDesigner）", "リグ", "骨と動かし方、表情"),
    ("motion", "アトリエ（3DDesigner）", "モーション", "歩き・待機・演技のモーション"),
    ("export3d", "アトリエ（3DDesigner）", "書き出し", "glTF・FBX・VRM の書き出し"),
    ("render3d", "アトリエ（3DDesigner）", "レンダリング", "静止画と動画のレンダリング"),
    ("inventory", "情報システム", "備品", "棚卸、周期"),
)


# (席の id, 名前, 何をするか, 単独で起動したときの口。無ければ None)
ATELIER_EXTENSIONS: tuple[tuple[str, str, str, str | None], ...] = (
    ("3ddesigner", "3DDesigner", "輪郭や 4 方向の絵から 3D のメッシュを作り、OBJ・GLB に書き出す", "http://127.0.0.1:8766"),
    ("fashiondesigner", "FashionDesigner", "服の形を輪郭で作り、3DDesigner に渡す", None),
    ("virtualdesigner", "VirtualDesigner", "アバター・空間・道具をパーツと色で作る", "http://127.0.0.1:8770"),
    ("logodesigner", "LogoDesigner", "ブランド名と形・色からロゴを作る", None),
    ("emblemdesigner", "EmblemDesigner", "名前とモットーから紋章（エンブレム）を作る", "http://127.0.0.1:8768"),
    ("stampmaker", "StampMaker", "名前と形から印影（はんこ）を作る", None),
)


def _atelier_extensions() -> str:
    """AtelIer の拡張の置き場（各ツールの install.ps1 が入れる所）。"""
    base = os.environ.get("ProgramData") or "C:\\ProgramData"
    return str(Path(base) / "AtelIer" / "extensions")


def _atelier_extension_seats() -> list[dict[str, Any]]:
    out = []
    for sid, name, about, http in ATELIER_EXTENSIONS:
        entry: dict[str, Any] = {"id": sid, "name": name, "dept": "アトリエ", "about": f"AtelIer の拡張。{about}",
                                 "files": {"dir": str(Path(_atelier_extensions()) / name), "glob": "*"}}
        if http:
            entry["http"] = {"base_url": http, "probe": "/"}
        out.append(entry)
    return out


def _planned_seats() -> list[dict[str, Any]]:
    return [{"id": i, "name": f"{dept}（{div}）", "about": job, "dept": div, "planned": True}
            for i, div, dept, job in PLANNED_SEATS]


def builtin() -> list[dict[str, Any]]:
    """公開のツールの既定。置き場は自動で探す。違うときだけ partners.json で同じ id を上書きする。"""
    return [
        {
            "id": "aas", "name": "AdaptiveAIStudio", "dept": "開発",
            "about": "画面で AI に作業を頼む土台。Company を MCP として登録すると、向こうから会社を動かせる",
            "http": {"base_url": "http://127.0.0.1:4174", "probe": "/api/state"},
            "mcp": None,
            "give": "register_mcp",
        },
        {
            "id": "netvision", "name": "NetVision", "dept": "情報システム",
            "about": "ネットワーク機器の台帳。機器・拠点・保守期限を MCP で引ける（読むだけ）",
            "http": {"base_url": "http://127.0.0.1:8000", "probe": "/api/v1/dashboard/summary"},
            "mcp": find_netvision_mcp() or {"command": ["python", "-m", "app.mcp_server"], "cwd": ""},
        },
        {
            "id": "atelier", "name": "AtelIer", "dept": "アトリエ",
            "about": "人が使う、AI が使う、AI を使うペイントソフト。Designer 系はこの拡張として載る。入っている拡張の数を見る",
            "files": {"dir": _atelier_extensions(), "glob": "*"},
        },
        {
            "id": "characterdesigner", "name": "CharacterDesigner", "dept": "アトリエ",
            "about": "AtelIer の拡張。設定資料、三面図、表情差分。描いた絵はピクチャの CharacterDesigner に出る",
            "files": {"dir": _pictures(), "glob": "*.png"},
        },
        {
            "id": "ideaman", "name": "IDEAMAN", "dept": "企画",
            "about": "社内の企画部門。自発的にアイデアを生み、溜め、評価で育つ。役職の AI は ideaman__ideaman_receive_idea などで受け取る",
            "http": {"base_url": "http://127.0.0.1:8000", "probe": "/api/stock"},
            "mcp": find_ideaman_mcp() or {"command": ["python", "-m", "ideaman.mcp_server"], "cwd": ""},
        },
        # AtelIer の拡張（Designer 系）。拡張の置き場に入っていれば在る。HTTP の口を持つ物はそれも見る
        *_atelier_extension_seats(),
        # 部署の単位の席（docs/knowledge/creative-series.md）。相手ができたら planned を外し、検出と口を足す
        *_planned_seats(),
        {
            "id": "ciel", "name": "Ciel", "dept": "開発",
            "about": "Claude Code のスキルを作り・配る。入っているスキルは .claude/skills",
            "files": {"dir": str(ROOT / ".claude" / "skills"), "glob": "*/SKILL.md"},
        },
    ]


# ---------- 自社のツールの登録簿（自動で連結するための共有の帳面） ----------
#
# シリーズの各ツールは、起動したときに自分の口（HTTP の URL、MCP の起こし方、出来た物の置き場）を
# この 1 つのファイルに書き、他のツールの口をここから読む。ユーザーは何も設定しない。
# 置き場は Windows では %ProgramData%\Maguro\services.json（どのアプリも書ける。icacls は Setup.exe が付ける）、
# それ以外では ~/.local/share/maguro/services.json。環境変数 MAGURO_SERVICES で移せる。
# 形: {"<id>": {"name", "about", "dept", "http": {...}, "mcp": {...}, "files": {...}, "pid", "updated_at"}}

def registry_path(env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    if env.get("MAGURO_SERVICES"):
        return Path(env["MAGURO_SERVICES"])
    if sys.platform == "win32":
        return Path(env.get("ProgramData") or "C:\\ProgramData") / "Maguro" / "services.json"
    return Path(env.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "maguro" / "services.json"


REGISTRY_RETRY = 0.2   # 読めなかった登録簿を読み直すまでの間。推測の値（ほかのツールが書き終えるのを待つ）


def _read_registry_raw(path: Path) -> dict[str, Any]:
    """登録簿の中身をそのまま返す。無いか空なら {}。読めなければ OSError か ValueError を上げる
    （「だれも居ない」と「読めない」を同じにすると、書くときにほかのツールの項目を消す）。"""
    try:
        text = path.read_text(encoding="utf-8-sig")  # BOM を付けて書くツールやエディタがある
    except FileNotFoundError:
        return {}
    data = json.loads(text or "{}")
    if not isinstance(data, dict):
        raise ValueError("先頭がオブジェクトではありません")
    return data


def read_registry(path: Path | None = None) -> dict[str, dict[str, Any]]:
    try:
        data = _read_registry_raw(path or registry_path())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)}


REGISTER_ERROR = {"text": ""}   # 起動のときに登録簿へ書けなかった理由。画面の「連携しているツール」に出す


def register_self(entry: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    out = _register(entry, path)
    REGISTER_ERROR["text"] = out.get("error", "")
    return out


def _register(entry: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """自分の口を登録簿に書く（他のツールの項目には触らない）。起動のたびに呼ぶ。
    登録簿が読めないときは書かずに理由を返す。上書きすると、ほかのツールの登録が全部消える。"""
    path = path or registry_path()
    for left in (2, 1, 0):
        try:
            current = _read_registry_raw(path)
            break
        except (OSError, ValueError) as exc:
            if not left:
                return {"error": f"登録簿が読めないので、書き換えていません（{path}）: {exc}。"
                                 "ファイルを直すか消してから、起動し直してください"}
            time.sleep(REGISTRY_RETRY)
    before = current.get(entry["id"])
    current[entry["id"]] = {**(before if isinstance(before, dict) else {}), **entry,
                            "pid": os.getpid(), "updated_at": int(time.time())}
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # 同時に起動したツールと、一時ファイルを取り合わない
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(current, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        return {"error": f"登録簿に書けません（{path}）: {exc}"}
    return {"path": str(path), "entries": len(current)}


def company_entry(base_url: str) -> dict[str, Any]:
    """Company 自身の口。他のツールはこれを読んで Company の /mcp を使う。"""
    return {"id": "company", "name": "Company", "dept": "経営",
            "about": "AI の役職が経営する親会社。/mcp を 1 つ繋げば、つながっている全ツールの道具が使える",
            "http": {"base_url": base_url, "probe": "/api/state"}, "mcp": {"url": f"{base_url}/mcp"}}


def _well_formed(entry: dict[str, Any]) -> dict[str, Any]:
    """口（http、mcp、files）の形が違えば、その口だけ外し、何が違ったかを shape_error に残す。
    外してから重ねるので、既定の正しい口は消えない。"""
    bad = [k for k in ("http", "mcp", "files") if entry.get(k) is not None and not isinstance(entry[k], dict)]
    if not bad:
        return entry
    return {**{k: v for k, v in entry.items() if k not in bad},
            "shape_error": f"設定の {'、'.join(bad)} の形が違います（オブジェクトで書きます）"}


def load(path: Path | None = None, registry: Path | None = None) -> list[dict[str, Any]]:
    """既定に、登録簿（他のツールが自分で書いた口）と partners.json を重ねる。同じ id は後が勝つ。
    置き場は呼ばれたときに見る（テストで差し替えるため。既定引数に書くと import の時に固定される）。"""
    path = path or PARTNERS_FILE
    out = {p["id"]: p for p in builtin()}
    for pid, entry in read_registry(registry).items():
        if pid == "company":
            continue  # 自分は相手ではない
        out[pid] = {**out.get(pid, {}), **_well_formed(entry), "id": pid, "registered": True}
    if path.exists():
        try:
            extra = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):  # ValueError は、JSON でないときと UTF-8 でないときの両方
            extra = []
        for p in extra if isinstance(extra, list) else []:
            if isinstance(p, dict) and p.get("id") and isinstance(p["id"], str):
                out[p["id"]] = {**out.get(p["id"], {}), **_well_formed(p)}
    return list(out.values())


def save_extra(entries: list[dict[str, Any]], path: Path | None = None) -> None:
    path = path or PARTNERS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def get(partner_id: str) -> dict[str, Any] | None:
    return next((p for p in load() if p["id"] == partner_id), None)


# ---------- 疎通 ----------

def _http_get(url: str, timeout: float = PROBE_TIMEOUT) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        # 全部は読まない。送り続けて終わらない口だと、生きているかを見るだけで戻らなくなる
        return resp.status, resp.read1(65536).decode("utf-8", errors="replace")


def probe(partner: dict[str, Any]) -> dict[str, Any]:
    """生きているかを 1 回だけ見る。待つのは短く（画面の一覧で全部を見るため）。"""
    out: dict[str, Any] = {"id": partner["id"], "name": partner.get("name", partner["id"]),
                           "about": partner.get("about", ""), "alive": False, "detail": "", "tools": 0,
                           "give": partner.get("give", ""), "planned": bool(partner.get("planned")),
                           "dept": partner.get("dept", ""), "registered": bool(partner.get("registered"))}
    if out["planned"]:
        out["detail"] = "まだ無い（予定）"
        return out
    web = partner.get("http")
    files = partner.get("files")
    mcp = partner.get("mcp")
    if web and web.get("base_url"):
        path = str(web.get("probe") or "/")
        url = str(web["base_url"]).rstrip("/") + path
        # 同じ番号の口で、別のアプリが動いていることがある（NetVision と IDEAMAN はどちらも 8000）。
        # 相手に在るはずの口が無い（404）か、API の口なのに画面の HTML が返る（画面も配るアプリは、知らないパスに 200 で返す）なら、相手ではない
        other = f"つながりません（{url}）: この番号の口では、別のアプリが動いています"
        try:
            status, body = _http_get(url)
            mine = not (path.startswith("/api/") and body.lstrip("\ufeff \t\r\n").startswith("<"))
            out["alive"] = mine and status < 500
            out["detail"] = f"HTTP {status} {url}" if mine else other
        except urllib.error.HTTPError as exc:
            mine = path == "/" or exc.code != 404
            out["alive"] = mine and exc.code < 500
            out["detail"] = f"HTTP {exc.code} {url}" if mine else other
        except (urllib.error.URLError, OSError) as exc:
            out["detail"] = f"つながりません（{url}）: {getattr(exc, 'reason', exc)}。起動しているか確かめてください"
        except (http.client.HTTPException, ValueError) as exc:
            out["detail"] = f"返事が読めません（{url}）: {type(exc).__name__}: {exc}"
    if files and files.get("dir"):
        sep = out["detail"] + " / " if out["detail"] else ""
        try:
            d = Path(files["dir"])
            if d.is_dir():
                n = len(list(d.glob(files.get("glob") or "*")))
                out["alive"] = True
                out["detail"] = f"{sep}{d}（{n} 件）"
                out["files"] = n
            else:
                out["detail"] = f"{sep}ディレクトリがありません: {d}"
        except (OSError, ValueError, TypeError, NotImplementedError) as exc:  # 後ろの 3 つは dir や glob の書き方の誤り
            out["detail"] = f"{sep}置き場を読めません（{files['dir']}）: {exc}"
    if mcp and (mcp.get("url") or (mcp.get("command") and mcp.get("cwd"))):
        try:
            tools = _list_tools_unless_silent(partner)
            out["tools"] = len(tools)
            out["tool_names"] = [t["name"] for t in tools]
            out["alive"] = True
            # MCP でつながっているのに、常駐していない HTTP の口の「つながりません」を前に出すと、
            # 動いている相手が落ちて見える（IDEAMAN を本物でつないだときに出た）
            if "つながりません" in out["detail"]:
                out["detail"] = f"MCP でつながっています（道具 {len(tools)} 個）"
        except PartnerError as exc:
            out["mcp_error"] = str(exc)
    elif mcp and mcp.get("command") and not mcp.get("cwd"):
        out["mcp_error"] = "入っている場所が見つかりません（Setup.exe で入れた物、C:\\NetVision、Program Files を探しました）"
    if partner.get("shape_error"):
        out["detail"] = " / ".join(x for x in (out["detail"], str(partner["shape_error"])) if x)
    return out


# ---------- MCP の呼び手 ----------

class PartnerError(Exception):
    pass


class PartnerTimeout(PartnerError):
    """相手が上限の時間まで黙っていた。"""


class PartnerStopped(PartnerTimeout):
    """相手を待つ間に「止める」が押された。相手の終わりを待たないのは、時間切れと同じ。"""


class McpClient:
    """相手の MCP サーバーを 1 回の用事（初期化、一覧か呼び出し）で使う。常駐させない。

    常駐させないのは、相手を Company の寿命に巻き込まないため。NetVision の MCP は呼ばれた
    ときだけ動く作りで、こちらもそれに合わせる。"""

    def __init__(self, spec: dict[str, Any]):
        self.spec = spec
        self._id = 0
        self._proc: subprocess.Popen | None = None
        self._session = ""
        self._readers: list[threading.Thread] = []
        self._err = ""

    def __enter__(self) -> "McpClient":
        if not self.spec.get("url"):
            cmd = self.spec.get("command")
            if not cmd:
                raise PartnerError("MCP の url か command がありません")
            try:
                self._proc = subprocess.Popen(
                    cmd if isinstance(cmd, list) else str(cmd), shell=not isinstance(cmd, list),
                    cwd=self.spec.get("cwd") or None, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                    start_new_session=sys.platform != "win32",
                    env={**os.environ, "PYTHONUTF8": "1", **(self.spec.get("env") or {})}, **hidden())
            except (OSError, ValueError, TypeError) as exc:  # 後ろの 2 つは、command や env の形が違うとき
                raise PartnerError(f"MCP を起こせません（{cmd}）: {exc}") from exc
            # 標準エラーは読み捨てずに末尾だけ持つ。読まないと、よく書く相手がパイプの詰まりで止まる
            self._readers = [threading.Thread(target=self._drain_err, args=(self._proc.stderr,), daemon=True)]
            self._readers[0].start()
        try:
            init = self._request("initialize", {"protocolVersion": MCP_PROTOCOL, "capabilities": {},
                                                "clientInfo": {"name": "company", "version": "0.2"}})
            self._notify("notifications/initialized")
        except BaseException:
            self._stop(force=True)  # with に入る前に落ちると __exit__ は呼ばれず、起こした処理が残る
            raise
        self.server_info = init.get("serverInfo") or {}
        return self

    def __exit__(self, exc_type: Any, *exc: Any) -> None:
        self._stop(force=exc_type is not None and issubclass(exc_type, PartnerTimeout))

    def _stop(self, force: bool = False) -> None:
        """起こした処理を終わらせる。force は、黙った相手に終わりを待たずに止めるとき。"""
        proc = self._proc
        if not proc:
            return
        if not force:
            try:
                proc.stdin.close()  # type: ignore[union-attr]
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                force = True
        if force:
            kill_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass  # OS が止めきれない処理を待ち続けない
        for t in self._readers:
            t.join(timeout=1)
        if any(t.is_alive() for t in self._readers):
            return  # まだ読み書きしているパイプを閉じると、閉じる側が待たされて戻らない
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass  # 書き残しを流す先がもう無い

    def _drain_err(self, pipe: Any) -> None:
        for chunk in iter(lambda: pipe.readline(4096), ""):
            self._err = (self._err + chunk)[-800:]

    def _within(self, fn: Any, seconds: float, what: str) -> Any:
        """パイプの読み書きを別スレッドで行い、seconds 秒で見切る。Windows のパイプは select で待てない。"""
        box: list[Any] = []

        def work() -> None:
            try:
                box.append((True, fn()))
            except Exception as exc:  # noqa: BLE001  呼んだ側のスレッドで上げ直す
                box.append((False, exc))
        t = threading.Thread(target=work, daemon=True)
        self._readers.append(t)
        t.start()
        deadline = time.monotonic() + seconds
        while t.is_alive() and (left := deadline - time.monotonic()) > 0:
            if stop_requested():
                raise PartnerStopped(f"MCP の {what} を待つ間に止められました")
            t.join(timeout=min(POLL_SEC, left))
        if not box:
            raise PartnerTimeout(f"MCP が {what} に答えません（時間切れ）")
        self._readers.remove(t)
        ok, value = box[0]
        if not ok:
            raise value
        return value

    def _send(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message["method"]
        limit = CALL_TIMEOUT if method == "tools/call" else LIST_TIMEOUT
        deadline = time.monotonic() + limit
        if self._proc:
            stdin, stdout = self._proc.stdin, self._proc.stdout
            assert stdin and stdout

            def write() -> None:
                stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                stdin.flush()
            try:
                self._within(write, limit, method)
            except (OSError, ValueError) as exc:
                raise PartnerError(f"MCP に書けません: {exc}") from exc
            if "id" not in message:
                return None
            line = self._within(stdout.readline, deadline - time.monotonic(), method)
            if not line:
                self._readers[0].join(timeout=1)  # 終わりぎわの標準エラーを読み切らせる
                raise PartnerError(f"MCP が答えずに終わりました: {self._err.strip() or '（標準エラーは空）'}")
            try:
                return json.loads(line)
            except json.JSONDecodeError as exc:
                raise PartnerError(f"MCP の返事が JSON ではありません: {line[:200]}") from exc
        if not isinstance(self.spec.get("headers") or {}, dict):
            raise PartnerError("MCP の headers の形が違います（オブジェクトで書きます）")
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   **(self.spec.get("headers") or {})}
        if self._session:
            headers["mcp-session-id"] = self._session
        try:
            req = urllib.request.Request(str(self.spec["url"]), data=json.dumps(message).encode("utf-8"),
                                         headers=headers, method="POST")
            with net.urlopen(req, timeout=limit) as resp:   # http と https のほかの形（file: など）は開かない
                self._session = resp.headers.get("mcp-session-id") or self._session
                # timeout は 1 回の読み取りごとの上限なので、少しずつ送り続ける相手は合計の時間で切る
                raw_body = b""
                while chunk := resp.read1(65536):
                    raw_body += chunk
                    if time.monotonic() > deadline:
                        raise PartnerTimeout(f"MCP が {method} の返事を送り終えません（時間切れ）")
                body = raw_body.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                why = repr(exc.read1(200))
            except (OSError, http.client.HTTPException, ValueError) as unread:
                why = f"（本文は読めません: {unread}）"
            raise PartnerError(f"MCP が HTTP {exc.code} を返しました: {why}") from exc
        except (urllib.error.URLError, OSError) as exc:
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
                raise PartnerTimeout(f"MCP が {method} に答えません（{self.spec['url']}、時間切れ）") from exc
            raise PartnerError(f"MCP につながりません（{self.spec['url']}）: {getattr(exc, 'reason', exc)}") from exc
        except (http.client.HTTPException, ValueError) as exc:
            raise PartnerError(f"MCP の返事が読めません（{self.spec['url']}）: {type(exc).__name__}: {exc}") from exc
        if "id" not in message or not body:
            return None
        if body.lstrip().startswith("event:") or body.lstrip().startswith("data:"):
            # SSE で返す相手。data: の行を拾う
            for raw in body.splitlines():
                if raw.startswith("data:"):
                    body = raw[5:].strip()
                    break
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise PartnerError(f"MCP の返事が JSON ではありません（{self.spec['url']}）: {body[:200]}") from exc

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._id += 1
        reply = self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        if reply is None:
            raise PartnerError(f"{method} に返事がありません")
        if not isinstance(reply, dict):
            raise PartnerError(f"{method} の返事の形が違います: {str(reply)[:200]}")
        if "error" in reply:
            err = reply["error"]
            raise PartnerError(f"{method} が断られました: {err.get('message', err) if isinstance(err, dict) else err}")
        result = reply.get("result") or {}
        if not isinstance(result, dict):
            raise PartnerError(f"{method} の結果の形が違います: {str(result)[:200]}")
        return result

    def _notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method})

    def list_tools(self) -> list[dict[str, Any]]:
        tools = self._request("tools/list", {}).get("tools") or []
        if not isinstance(tools, list) or not all(
                isinstance(t, dict) and isinstance(t.get("name"), str)
                and isinstance(t.get("inputSchema") or {}, dict) for t in tools):
            raise PartnerError(f"道具の一覧の形が違います: {str(tools)[:200]}")
        return tools

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = self._request("tools/call", {"name": name, "arguments": args})
        content = result.get("content") or []
        if not isinstance(content, list) or not all(isinstance(c, dict) for c in content):
            raise PartnerError(f"{name} の結果の形が違います: {str(content)[:200]}")
        return result


def list_tools(partner: dict[str, Any]) -> list[dict[str, Any]]:
    with McpClient(partner["mcp"]) as c:
        return c.list_tools()


_silent: dict[str, tuple[float, str]] = {}   # 相手の id と口 → 黙った時刻と理由


def _list_tools_unless_silent(partner: dict[str, Any]) -> list[dict[str, Any]]:
    """道具の一覧。直前に黙った相手は、SILENT_TTL のあいだ起こさずに同じ理由を返す。
    覚えるのは時間切れだけ。すぐ分かる失敗は、相手が戻ったらすぐ使えるよう毎回見る。"""
    key = json.dumps([partner["id"], partner["mcp"]], sort_keys=True, default=str)
    at, why = _silent.get(key, (0.0, ""))
    if why and time.monotonic() - at < SILENT_TTL:
        raise PartnerTimeout(why)
    try:
        tools = list_tools(partner)
    except PartnerTimeout as exc:
        _silent[key] = (time.monotonic(), str(exc))
        raise
    _silent.pop(key, None)
    return tools


def call_tool(partner: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
    with McpClient(partner["mcp"]) as c:
        return c.call(name, args)


def _text_of(result: dict[str, Any]) -> str:
    parts = [str(c.get("text") or "") for c in result.get("content") or [] if c.get("type") == "text"]
    text = "\n".join(p for p in parts if p) or json.dumps(result, ensure_ascii=False)
    return ("（相手が失敗と言っています）\n" + text) if result.get("isError") else text


# ---------- 役職の AI に渡す道具 ----------

TOOLSET_TTL = 120.0
_toolset_cache: list[Any] = [0.0, None, None]
_toolset_lock = threading.Lock()   # 同時に呼ばれても、相手を二重に起こさない（/mcp と役職の実行は別のスレッド）


def toolset(fresh: bool = False) -> dict[str, tuple[ToolSpec, Any]]:
    """つながっている相手の MCP の道具を、役職の AI の道具にする。名前は <相手>__<道具>。

    一覧を取るには相手の MCP を毎回起こす（数秒かかる）ので、2 分は前の一覧を使い回す。
    一覧が取れない相手は黙って外す（相手が落ちていても会社は回る）。"""
    # 相手の顔ぶれや口が変わったら、2 分を待たずに取り直す
    key = json.dumps([[p["id"], p.get("mcp")] for p in load() if p.get("mcp")], sort_keys=True, default=str)

    def cached() -> dict[str, tuple[ToolSpec, Any]] | None:
        at, tools, cached_key = _toolset_cache  # 1 度に取る。見てから返すまでに、ほかのスレッドが消すことがある
        return tools if cached_key == key and time.monotonic() - at < TOOLSET_TTL else None
    if not fresh and (hit := cached()) is not None:
        return hit
    with _toolset_lock:
        if not fresh and (hit := cached()) is not None:
            return hit  # 待っているあいだに、ほかのスレッドが取った
        out = _toolset_uncached()
        _toolset_cache[:] = [time.monotonic(), out, key]
        return out


def _toolset_uncached() -> dict[str, tuple[ToolSpec, Any]]:
    out: dict[str, tuple[ToolSpec, Any]] = {}
    for partner in load():
        mcp = partner.get("mcp")
        if not mcp or not (mcp.get("url") or (mcp.get("command") and mcp.get("cwd"))):
            continue
        try:
            tools = _list_tools_unless_silent(partner)
        except PartnerError:
            continue
        for t in tools:
            full = f"{partner['id']}__{t['name']}"
            spec = ToolSpec(name=full, description=f"[{partner.get('name', partner['id'])}] {t.get('description', '')}",
                            parameters=t.get("inputSchema") or {"type": "object", "properties": {}})

            def fn(args: dict[str, Any], _p=partner, _n=t["name"]) -> str:
                try:
                    return _text_of(call_tool(_p, _n, args))
                except PartnerError as exc:
                    return f"{_p.get('name', _p['id'])} の {_n} が失敗しました: {exc}"

            out[full] = (spec, fn)
    return out


# ---------- AdaptiveAIStudio に Company を登録する ----------

def aas_config_path(env: dict[str, str] | None = None) -> Path:
    """AdaptiveAIStudio の設定（aas.config.json）。AAS_CONFIG > AAS_HOME/aas.config.json > ~/.aas/aas.config.json。
    向こうの src/config.ts の探索順と同じ。"""
    env = os.environ if env is None else env
    if env.get("AAS_CONFIG"):
        return Path(env["AAS_CONFIG"])
    home = Path(env["AAS_HOME"]) if env.get("AAS_HOME") else Path(env.get("USERPROFILE") or Path.home()) / ".aas"
    return home / "aas.config.json"


def register_with_aas(company_mcp_url: str, config_path: Path | None = None) -> dict[str, Any]:
    """aas.config.json の mcp.servers.company に Company の /mcp を書く。他の項目には触らない。
    AAS は次に立ち上がったとき（か画面の「繋ぎ直す」）に読む。"""
    path = config_path or aas_config_path()
    current: dict[str, Any] = {}
    if path.exists():
        try:
            current = json.loads(path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as exc:
            return {"error": f"{path} が JSON として読めません: {exc}。手で直してから、もう一度押してください"}
        if not isinstance(current, dict):
            return {"error": f"{path} の先頭がオブジェクトではありません"}
    mcp = current.get("mcp") if isinstance(current.get("mcp"), dict) else {}
    servers = mcp.get("servers") if isinstance(mcp.get("servers"), dict) else {}
    before = servers.get("company")
    servers = {**servers, "company": {**(before if isinstance(before, dict) else {}), "url": company_mcp_url, "enabled": True}}
    current = {**current, "mcp": {**mcp, "servers": servers}}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        paths.write_text_atomic(path, json.dumps(current, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        return {"error": f"{path} に書けません: {exc}"}
    return {"path": str(path), "url": company_mcp_url, "changed": before != servers["company"]}


def auto_register_aas(company_mcp_url: str) -> dict[str, Any] | None:
    """起動のたびに、AdaptiveAIStudio が入っていれば黙って Company を登録する。ユーザーにボタンを押させない。
    入っていなければ何もしない（設定の置き場を勝手に作らない）。"""
    if not aas_installed():
        return None
    return register_with_aas(company_mcp_url)
