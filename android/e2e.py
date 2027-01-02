"""エミュレーターに入れた Company.apk を、人と同じ手順で動かして確かめる（Actions の android のジョブから呼ぶ）。

PC 側は本物のスマホの口（company.phone.start）を立てる。アプリでは人と同じに、
番地を打つ → 6 桁の数字でつなぐ → 依頼を 1 件積む、を画面を押して行う。
確かめるのは PC 側に残った事実（つないだスマホが 1 台、スマホからの依頼が 1 件）で、画面の見た目ではない。

エミュレーターからは、動かしている機械が 10.0.2.2 に見える。アプリの呼びかけ（自動で PC を見つける道）が
届けばそのまま進み、届かなければ番地を打つ道を通す。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from company import phone, tasks  # noqa: E402

PKG = "io.github.magurojp.company"
OUT = Path(os.environ.get("E2E_OUT") or ROOT / "dist" / "android-e2e")
REQUEST = "apk e2e"

Node = dict[str, str]


def adb(*args: str, timeout: int = 90) -> str:
    r = subprocess.run(["adb", *args], capture_output=True, timeout=timeout, check=False)
    return r.stdout.decode("utf-8", "replace")


def dump() -> list[Node]:
    adb("shell", "uiautomator", "dump", "/sdcard/ui.xml")
    xml = adb("exec-out", "cat", "/sdcard/ui.xml")
    try:
        return [dict(n.attrib) for n in ET.fromstring(xml).iter("node")]
    except ET.ParseError:
        return []  # 画面が動いている最中は取れないことがある。呼ぶ側が取り直す


def keep(name: str) -> None:
    """落ちたときに何が出ていたかを後で見られるように、画面と部品の並びを残す。"""
    OUT.mkdir(parents=True, exist_ok=True)
    png = subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, timeout=60, check=False).stdout
    (OUT / f"{name}.png").write_bytes(png)
    rows = [{k: n.get(k, "") for k in ("class", "resource-id", "text", "bounds")} for n in dump()]
    (OUT / f"{name}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")


def stop(reason: str) -> None:
    keep("fail")
    (OUT / "logcat.txt").write_text(adb("logcat", "-d", "-t", "400"), encoding="utf-8")
    (OUT / "crash.txt").write_text(adb("logcat", "-b", "crash", "-d"), encoding="utf-8")   # アプリが落ちたのか、隠れたのかを見分ける
    print(f"NG: {reason}")
    raise SystemExit(1)


def wait_for(what: str, pred: Callable[[Node], bool], timeout: float = 90) -> Node:
    end = time.time() + timeout
    while time.time() < end:
        for n in dump():
            if pred(n):
                return n
        time.sleep(1.5)
    stop(f"画面に出てこない: {what}")
    raise AssertionError  # stop が終わらせる


def tap(node: Node) -> None:
    x1, y1, x2, y2 = (int(v) for v in re.findall(r"\d+", node["bounds"]))
    adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))


def type_text(text: str) -> None:
    adb("shell", "input", "text", text.replace(" ", "%s"))


def until(what: str, check: Callable[[], Any], timeout: float = 45) -> Any:
    end = time.time() + timeout
    while time.time() < end:
        got = check()
        if got:
            return got
        time.sleep(1)
    stop(f"PC 側に残らない: {what}")
    raise AssertionError


def rid(name: str) -> Callable[[Node], bool]:
    """殻の部品（io.github…:id/name）と、ページの部品（HTML の id がそのまま出る）のどちらも名前で探す。"""
    return lambda n: n.get("resource-id", "") in (name, f"{PKG}:id/{name}")


def main() -> None:
    st = phone.start()
    if st.get("error"):
        print(f"NG: {st['error']}")
        raise SystemExit(1)
    port = st["address"].rsplit(":", 1)[1]
    code = st["code"]
    try:
        out = adb("install", "-r", str(ROOT / "dist" / "Company.apk"), timeout=180)
        if "Success" not in out:
            stop(f"入らない: {out.strip()[-300:]}")
        # 起動の直後は、ホームの画面があとから前に出て、開いたアプリを隠すことがある。ホームが出てから開く
        wait_for("端末のホーム", lambda n: "launcher" in n.get("package", ""))
        print(adb("shell", "am", "start", "-W", "-n", f"{PKG}/.MainActivity").strip())

        # 1. アプリが PC を自分で見つければ、そのまま PC のページが開く。見つからなければ番地の欄が出るので、打ってつなぐ
        #    （Actions のエミュレーターでは呼びかけが届き、自分で見つけた。届かない所でも通るよう、両方を受ける）
        first = wait_for("PC のページの数字の欄か、番地の欄", lambda n: rid("code")(n) or rid("address")(n))
        found_by_itself = rid("code")(first)
        if not found_by_itself:
            tap(first)
            type_text(f"10.0.2.2:{port}")
            tap(wait_for("つなぐ（番地）", rid("open")))

        # 2. PC のページで、6 桁の数字でつなぐ
        tap(wait_for("数字の欄（PC のページ）", rid("code")))
        type_text(code)
        tap(wait_for("つなぐ（数字）", rid("pairBtn")))
        until("つないだスマホ", lambda: len(phone.devices()) == 1)
        keep("paired")

        # 3. 依頼を 1 件積む
        tap(wait_for("依頼の欄", rid("title")))
        type_text(REQUEST)
        tap(wait_for("依頼する", rid("send")))
        row = until("スマホからの依頼", lambda: next((t for t in tasks.listing() if t["title"] == REQUEST), None))
        if row["by"] != "スマホ":
            stop(f"依頼の出どころが違う: {row['by']}")
        keep("done")

        crash = adb("logcat", "-d", "-b", "crash")
        if PKG in crash:
            stop("アプリが落ちた記録がある:\n" + crash[-1500:])
        tasks.remove(row["id"])
        print("OK: " + json.dumps({"paired": phone.devices()[0]["name"], "request": row["title"], "by": row["by"],
                                   "port": port, "found_by_itself": found_by_itself}, ensure_ascii=False))
    finally:
        phone.forget_all()
        phone.stop()


if __name__ == "__main__":
    main()
