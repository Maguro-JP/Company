"""アプリの起動。

    python app.py            アプリウィンドウで開く（Windows: Edge WebView2）
    python app.py --browser  既定のブラウザで開く
    python app.py --port 8765
"""

from __future__ import annotations

import argparse
import errno
import faulthandler
import html
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable
from pathlib import Path

# Windows のコンソールは cp1252 のことがあり、日本語を print すると UnicodeEncodeError で起動ごと落ちる
# （Actions の Windows ランナーで実際に落ちた）。pythonw では stdout が無いので、その場合は触らない
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


def _free_port(preferred: int) -> int:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


def _wait_ready(url: str, timeout: float = 15, failed=None) -> bool:
    """応答するまで待つ。failed() が真になったら（サーバーのスレッドが死んだら）待たずに戻る。"""
    from company import net  # noqa: PLC0415  起動を軽くするため、使う所で読む
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            net.urlopen(url, timeout=1).close()
            return True
        except Exception:
            if failed and failed():
                return False
            time.sleep(0.2)
    return False


class WorkspaceLock:
    """同じ作業場で会社を 1 つだけ動かすための鍵（作業場の logs/app.lock）。

    ファイルの有る無しではなく、OS のファイルロックで判定する。落ちた処理のロックは OS が外すので、
    ファイルだけが残っても次の起動を止めない。中身は動いている口の URL で、2 つ目の起動が画面を開くのに読む。
    """

    # Windows のロックは、掛けた範囲をほかの処理が読めなくする。URL を読めるように、中身より後ろの 1 バイトに掛ける
    OFFSET = 1 << 20

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        """取れたら True。ほかの処理が持っていれば False。鍵の仕組みが使えないときは OSError。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
        try:
            _lock_byte(fd, self.OFFSET)
        except OSError as exc:
            os.close(fd)
            if _is_held(exc):
                return False
            raise
        self._fd = fd
        os.ftruncate(fd, 0)   # 前に落ちた処理の URL を、動いている口と取り違えさせない
        return True

    def publish(self, url: str) -> None:
        """自分の口を書く。鍵を持っていないときは何もしない。"""
        if self._fd is not None:
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, url.encode("ascii"))

    def url(self) -> str:
        """鍵を持っている処理の口。まだ書かれていなければ空。"""
        try:
            return self.path.read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            return ""

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def _lock_byte(fd: int, offset: int) -> None:
    """待たずにロックを取る。取れなければ OSError。"""
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415
        os.lseek(fd, offset, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl  # noqa: PLC0415
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _is_held(exc: OSError) -> bool:
    """ほかの処理が鍵を持っているという失敗か（Windows は EACCES、Linux は EWOULDBLOCK）。ほかは仕組みの故障。"""
    return exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK)


def _serves_workspace(url: str, workspace: Path) -> bool:
    """その口で、この作業場の Company が答えるか。口の番号は使い回されるので、作業場まで見る。"""
    from company import net  # noqa: PLC0415  起動を軽くするため、使う所で読む
    try:
        # 鍵のファイルに書いてある口が、この PC の中の物でなければ開かない（窓で開く先にもなる）
        if urllib.parse.urlsplit(url).hostname not in ("127.0.0.1", "localhost", "::1"):
            return False
        with net.urlopen(f"{url}/api/state", timeout=5) as res:
            return Path(json.loads(res.read())["workspace"]).resolve() == workspace.resolve()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _claim_workspace(lock: WorkspaceLock, workspace: Path, timeout: float = 130) -> str | None:
    """鍵を取れたら None（自分が会社を動かす）。もう動いていれば、その口の URL。
    1 つ目がまだ準備の途中なら答えるまで待ち、途中で落ちたら代わりに自分が動かす。"""
    deadline = time.time() + timeout   # 1 つ目がサーバーの応答を待つ上限（120 秒）より長く
    while True:
        try:
            if lock.acquire():
                return None
        except OSError as exc:   # 鍵を使えない置き場でも、起動はできるようにする
            print(f"二重の起動を見分けられません（{lock.path}）: {exc}", file=sys.stderr)
            return None
        url = lock.url()
        if url and _serves_workspace(url, workspace):
            return url
        if time.time() >= deadline:
            raise RuntimeError("Company はもう動いていますが、応答しません。タスク マネージャーで Company を終わらせてから、もう一度開いてください")
        time.sleep(0.3)


def _prepare_workspace() -> None:
    """配布版は、プログラム（Program Files）と作業場（ProgramData\\Company）を分ける（company/paths.py）。
    最初の起動で作業場を作り、更新のあとは無い物だけ足す。判断と実行の一次記録はコミット履歴（憲章 3 節）なので、
    git があれば作業場をリポジトリにする。git が無ければそのまま動き、コミットだけが失敗として報告される。"""
    import shutil  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    from company import migrate, paths  # noqa: PLC0415

    workspace = paths.workspace_root()
    if workspace.resolve() != paths.APP_ROOT.resolve():
        migrate.ensure_workspace(paths.APP_ROOT, workspace)
    if not shutil.which("git"):
        return
    from company.proc import hidden  # noqa: PLC0415
    _trust_workspace(workspace)
    if (workspace / ".git").exists():
        _ensure_git_name(workspace)
        try:
            first = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=workspace, capture_output=True, timeout=30, **hidden())
        except (subprocess.SubprocessError, OSError) as exc:
            print(f"作業場の git を見られませんでした: {exc!r}", file=sys.stderr)
            return
        if first.returncode != 1:   # 1 は「コミットがまだ無い」。前の起動で最初のコミットまで行けなかった作業場は、続きをする
            return
    try:
        subprocess.run(["git", "init", "-q"], cwd=workspace, check=True, timeout=30, **hidden())
        _ensure_git_name(workspace)
        subprocess.run(["git", "add", "-A"], cwd=workspace, check=True, timeout=120, **hidden())
        subprocess.run(["git", "-c", "user.name=Company", "-c", "user.email=company@localhost",
                        "commit", "-q", "-m", "作業場の初期状態"], cwd=workspace, check=True, timeout=120, **hidden())
    except (subprocess.SubprocessError, OSError) as exc:   # 会社は動く。コミットできない理由は記録に残す
        print(f"作業場の最初のコミットを作れませんでした: {exc!r}", file=sys.stderr)


def _trust_workspace(workspace: Path) -> None:
    """作業場はインストーラー（管理者）が作るので、持ち主が利用者と違い、git が「dubious ownership」で断ることがある。
    この会社が起こす git にだけ、環境変数で、この作業場を信じてよいと伝える。利用者の git の設定は書き換えない。"""
    have = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    os.environ.update({f"GIT_CONFIG_KEY_{have}": "safe.directory", f"GIT_CONFIG_VALUE_{have}": workspace.resolve().as_posix(),
                       "GIT_CONFIG_COUNT": str(have + 1)})


def _ensure_git_name(workspace: Path) -> None:
    """git の名前が未設定の PC では、社員のコミットが「Please tell me who you are」で必ず失敗する。
    未設定の項目だけを作業場の中の設定に入れる。オーナーが決めた名前と、PC 全体の設定は変えない。"""
    import subprocess  # noqa: PLC0415

    from company.proc import hidden  # noqa: PLC0415
    try:
        for key, value in (("user.name", "Company"), ("user.email", "company@localhost")):
            got = subprocess.run(["git", "config", "--get", key], cwd=workspace, capture_output=True, timeout=30, **hidden())
            if got.returncode == 1:   # 1 は「その項目が無い」。ほかの失敗（設定が壊れている等）では書かない
                subprocess.run(["git", "config", "--local", key, value], cwd=workspace, check=True, timeout=30, **hidden())
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"作業場の git に名前を入れられませんでした: {exc}", file=sys.stderr)


def _has_webview2() -> bool:
    """Windows で、画面を出す部品（Edge WebView2）があるか。pywebview 自身の判定を読む。Windows でなければ真。"""
    if sys.platform != "win32":
        return True
    try:
        from webview.platforms import winforms  # noqa: PLC0415
        return winforms.renderer != "mshtml"
    except Exception as exc:  # noqa: BLE001  判定できないだけなら止めない。開けなければ、開く所が理由を出す
        print(f"WebView2 の有無を確かめられません: {exc!r}", file=sys.stderr)
        return True


def _tell(text: str) -> None:
    """起動を止めずに、オーナーに 1 度だけ伝える（記録と、Windows ではメッセージボックス）。"""
    print(text, file=sys.stderr)
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415
        threading.Thread(target=lambda: ctypes.windll.user32.MessageBoxW(None, text, "Company", 0x40), daemon=True).start()


PAGE = """<!doctype html><html lang="ja"><meta charset="utf-8"><title>Company</title><style>
:root{color-scheme:light dark}body{margin:0;height:100vh;display:grid;place-content:center;gap:12px;text-align:center;
font:16px/1.7 "Yu Gothic UI","Meiryo",sans-serif;background:#f6f7f9;color:#1f2933}
p{margin:0;max-width:44em;padding:0 24px}.late{opacity:0;animation:show .3s 8s forwards}@keyframes show{to{opacity:1}}
@media (prefers-color-scheme:dark){body{background:#16191d;color:#e6e9ec}}</style>"""
STARTING = PAGE + """<p role="status">Company を起動しています</p>
<p class="late">初めての起動と更新のあとは、1〜2 分かかることがあります。このままお待ちください。</p></html>"""


def _failed_page(exc: BaseException) -> str:
    return (f"{PAGE}<p role=\"alert\">Company を起動できませんでした。</p><p>{html.escape(str(exc) or repr(exc))}</p>"
            f"<p>このウィンドウを閉じて、もう一度開いてください。くわしい記録は {html.escape(str(_log_path()))} にあります。</p></html>")


def _open_window(boot: Callable[[], str]) -> int | None:
    """先にアプリのウィンドウを出し、その裏で起動の準備（boot）をして、できたら会社の画面に替える。閉じられるまで待つ。
    準備を先にすると、終わるまで何も出ず、起動しないように見える。準備に失敗したら、理由を同じウィンドウに出す。
    返すのは終了コード。ウィンドウで開けないときは、準備をせずに None（呼び出し側がブラウザで開く）。"""
    try:
        import webview  # noqa: PLC0415
    except ImportError:
        print("pywebview が無いのでブラウザで開きます（pip install pywebview で窓になります）")
        return None
    if not _has_webview2():
        # pywebview は、黙って古い IE の部品に切り替える。この画面は IE では動かないので、ふだんのブラウザで開く
        _tell("Edge WebView2 が無いので、アプリのウィンドウではなく、ふだんのブラウザで開きます。\n\n"
              "ウィンドウで開くには、Microsoft の「WebView2 ランタイム」を入れてから、Company を開き直してください。")
        return None
    window = webview.create_window("Company", html=STARTING, width=1380, height=860, min_size=(960, 600))
    code = 0

    def prepare() -> None:
        nonlocal code
        try:
            url = boot()
        except BaseException as exc:  # noqa: BLE001  理由をウィンドウと記録に出す
            code = 1
            _report_crash(exc, dialog=False)
            window.load_html(_failed_page(exc))
        else:
            window.load_url(url)

    # Windows（WinForms）は .ico しか受けない。PNG を渡すと "must be a picture that can be used as a Icon" で落ちる
    icon_dir = Path(__file__).resolve().parent / "ui" / "icon"
    icon = str(icon_dir / ("app.ico" if sys.platform == "win32" else "app-256.png"))
    try:
        webview.start(prepare, icon=icon)
    except TypeError:  # icon を受けない古い pywebview
        webview.start(prepare)
    except Exception as exc:  # noqa: BLE001  WebView2 が無い、GUI の部品が読めない等
        raise RuntimeError(f"アプリのウィンドウを開けませんでした（Edge WebView2 が入っているか確かめてください）: {exc!r}") from exc
    return code


_LOCK: WorkspaceLock | None = None   # 処理が終わるまで持ち続ける（main の外に置き、途中で閉じられないようにする）


def _use_gpu() -> None:
    """NVIDIA の GPU がある機械では、GPU 版の内蔵エンジンを使い、無ければ取る（ユーザーは何も押さない）。
    大きい DLL を読むので、ウィンドウを待たせないように裏で動かす。先に役職が動けば、そちらがこの読み込みを待つ。"""
    from company import gpu  # noqa: PLC0415
    try:
        if not gpu.activate():
            gpu.ensure_async()
    except Exception as exc:  # noqa: BLE001  GPU 版が使えなくても、CPU 版で会社は動く
        print(f"GPU 版の内蔵エンジンを用意できません: {exc!r}", file=sys.stderr)


def _boot(preferred: int) -> tuple[str, bool]:
    """会社を動かし、画面の URL を返す。2 つ目の値は、この処理が会社を動かしているか（もう動いていれば False）。"""
    # 同じ作業場で 2 つ動くと、2 つ目が 1 つ目の作業中のタスクを未着手に戻し、登録簿の口も書き換える。
    # 作業場に触る前に見て、もう動いていれば、その画面を開くだけで終わる。鍵は処理が終わるときに OS が外す
    from company import paths  # noqa: PLC0415
    global _LOCK
    workspace = paths.workspace_root()
    _LOCK = WorkspaceLock(workspace / "logs" / "app.lock")
    running = _claim_workspace(_LOCK, workspace)
    if running:
        print(f"もう動いています: {running}")
        return running, False

    _prepare_workspace()
    port = _free_port(preferred)
    url = f"http://127.0.0.1:{port}"
    _LOCK.publish(url)

    import uvicorn  # noqa: PLC0415  読めないときの理由を _report_crash で見せるため、ここで読む

    # サーバーが落ちた理由を拾う。スレッドの中の例外は黙って消えるので、箱に入れて主から見る
    failure: dict[str, BaseException] = {}

    def serve() -> None:
        try:
            uvicorn.Server(uvicorn.Config("company.server:app", host="127.0.0.1", port=port, log_level="warning", log_config=None)).run()
        except BaseException as exc:  # noqa: BLE001
            failure["exc"] = exc

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    # 最初の起動は作業場の写しと部品の読み込みで時間がかかる（ウイルス対策が 1 ファイルずつ見る機械では 15 秒を超えた）
    if not _wait_ready(f"{url}/api/state", timeout=120, failed=lambda: not thread.is_alive()):
        if "exc" in failure:
            raise RuntimeError(f"サーバーが起動できませんでした: {failure['exc']!r}") from failure["exc"]
        raise RuntimeError("サーバーが 120 秒たっても応答しません（ウイルス対策か、ポートの制限の可能性）")
    print(f"起動: {url}")
    threading.Thread(target=_use_gpu, name="gpu-activate", daemon=True).start()
    # 同じ作者のツールへの登録は起動のたびに黙って行う（AdaptiveAIStudio が入っていれば aas.config.json に /mcp を書く）
    try:
        from company import partners  # noqa: PLC0415
        book = partners.register_self(partners.company_entry(url))
        if "error" in book:
            print(book["error"], file=sys.stderr)
        reg = partners.auto_register_aas(f"{url}/mcp")
        if reg and reg.get("changed"):
            print(f"AdaptiveAIStudio に登録: {reg.get('path')}")
    except Exception as exc:  # noqa: BLE001  登録に失敗しても会社は動く
        print(f"AdaptiveAIStudio への登録に失敗: {exc!r}", file=sys.stderr)
    try:
        log = _log_path()
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 起動 {url} python={sys.version.split()[0]} 作業場={_log_path().parent.parent}\n")
    except OSError:
        pass
    return url, True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AIが経営する会社を起動する")
    parser.add_argument("--browser", action="store_true", help="アプリウィンドウではなくブラウザで開く")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true", help="サーバーだけ起動する")
    args = parser.parse_args(argv)

    # pythonw（ショートカット）では stdout と stderr が None。uvicorn の記録の設定が isatty を呼んで
    # 「Unable to configure formatter 'default'」で落ち、サーバーが立たずに何も開かなかった（Windows ランナーで再現）。
    # 画面が無いときは、出力を logs\\app.log に向ける
    if sys.stdout is None or sys.stderr is None:
        try:
            log = _log_path()
            log.parent.mkdir(parents=True, exist_ok=True)
            fh = log.open("a", encoding="utf-8", buffering=1)
            if sys.stdout is None:
                sys.stdout = fh
            if sys.stderr is None:
                sys.stderr = fh
        except OSError:
            pass
    try:
        faulthandler.enable()   # DLL の中で落ちると、例外にならず何も残らない。どこで落ちたかを同じ記録に残す
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:   # 出力の先がファイルでない
        print(f"落ちた所の記録を始められません: {exc!r}", file=sys.stderr)

    if args.no_open or args.browser:
        opened = None
    else:
        opened = _open_window(lambda: _boot(args.port)[0])
    if opened is not None:
        return opened
    url, owner = _boot(args.port)
    if not args.no_open:
        webbrowser.open(url)
    if not owner:
        return 0
    print("終了するには Ctrl+C")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        return 0


def _log_path() -> Path:
    """起動の記録。pythonw（ショートカット）では画面に何も出ないので、ここに残す。
    作業場（配布版は ProgramData\\Company）の logs\\app.log。作業場が決まらないときはこの横。"""
    try:
        from company import paths  # noqa: PLC0415
        root = paths.workspace_root()
    except Exception:  # noqa: BLE001
        root = Path(__file__).resolve().parent
    return root / "logs" / "app.log"


def _report_crash(exc: BaseException, dialog: bool = True) -> None:
    """落ちた理由を logs\\app.log に書き、Windows ではメッセージボックスでも見せる。
    黙って消えるのが「そもそも動かない」の一番の原因になるため。"""
    import traceback  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    path = _log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] 起動に失敗\n{text}")
    except OSError:
        pass
    if sys.stderr is not None:
        print(text, file=sys.stderr)
    # メッセージボックスは人が閉じるまで戻らない。テストでは出さない（Windows ランナーで 6 分固まった）
    if dialog and sys.platform == "win32":
        try:
            import ctypes  # noqa: PLC0415
            last = text.strip().splitlines()[-1]
            ctypes.windll.user32.MessageBoxW(
                None, f"Company を起動できませんでした。\n\n{last}\n\n詳しい記録: {path}", "Company", 0x10)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    try:
        code = main()
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        _report_crash(exc)
        raise SystemExit(1) from exc
    raise SystemExit(code)
