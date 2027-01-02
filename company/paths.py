"""置き場所を 1 か所で決める。自作のアプリ（AdaptiveAIStudio、CharacterDesigner）と同じ並びにそろえる。

Windows の配布版:
    C:\\Program Files\\Company\\     プログラム（company、ui、python、app.py）。入れ直すたびに丸ごと置き換える。書き換えない
    C:\\ProgramData\\Company\\       作業場（company.yaml、agents、product、docs、data）。AI が書き換え、更新しても残る
    C:\\LLM\\gguf\\                  言葉の模型。自作のアプリどうしで共有する（.claude/skills/shared-models）

開発中（リポジトリから起動）: 作業場はリポジトリそのもの、模型は data/models。

データを ProgramData に置くのは、利用者名が全角だと AppData の道で llama.cpp が模型を開けないため。
ProgramData と C:\\LLM は必ず ASCII の道になる。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
WINDOWS = sys.platform == "win32"
APP = "Company"

# 作業場に置く物（配布版の最初の起動で Program Files からここへ写す。更新では無い物だけ足す）
WORKSPACE_ITEMS = ("company.yaml", "org.yaml", "agents", "product", "docs", "README.md", "CLAUDE.md", ".claude")


def is_installed(env: dict[str, str] | None = None, app_root: Path | None = None) -> bool:
    """配布版（Setup.exe で入れた物）か。同梱の Python があり、git のリポジトリではない物を配布版とみなす。"""
    root = app_root or APP_ROOT
    return (root / "python" / "python.exe").exists() and not (root / ".git").exists()


def workspace_root(env: dict[str, str] | None = None, app_root: Path | None = None) -> Path:
    """作業場。COMPANY_HOME > 配布版なら ProgramData\\Company > リポジトリそのもの。"""
    env = os.environ if env is None else env
    if env.get("COMPANY_HOME"):
        return Path(env["COMPANY_HOME"])
    if is_installed(env, app_root):
        return Path(env.get("ProgramData") or "C:\\ProgramData") / APP
    return app_root or APP_ROOT


def models_dir(env: dict[str, str] | None = None, app_root: Path | None = None) -> Path:
    """言葉の模型の置き場。LLM_HOME > Windows の C:\\LLM > 開発中は data/models。"""
    env = os.environ if env is None else env
    if env.get("LLM_HOME"):
        return Path(env["LLM_HOME"]) / "gguf"
    if WINDOWS or is_installed(env, app_root):
        drive = (env.get("SystemDrive") or "C:") + "\\"
        return Path(drive) / "LLM" / "gguf"
    return workspace_root(env, app_root) / "data" / "models"


LLM_README = """この置き場には、自作のアプリが共有して使う AI の模型が入っています。

gguf\\         言葉の模型（llama.cpp で読む .gguf）
huggingface\\  絵の模型など、Hugging Face の形のままの模型

複数のアプリが同じ模型を読みます。消すと、使っているアプリで取り直しになります。
"""


def ensure_models_dir(path: Path) -> Path:
    """模型の置き場を作る。共有の置き場なら README を置く（既にあれば書き換えない）。"""
    path.mkdir(parents=True, exist_ok=True)
    if path.name == "gguf":
        readme = path.parent / "README.txt"
        if not readme.exists():
            try:
                readme.write_text(LLM_README, encoding="utf-8")
            except OSError:
                pass
    return path


KEY_FILES = ("settings.json", "task_links.json", "phone.json", "partners.json")   # data/ の中の、鍵を持つファイル（partners.json は、足した MCP のサービスのトークンを持つ）
# 作業場の git に入れない物。社員は git add -A でコミットするので、ここに無い物は履歴に入る。
# 鍵を持つ物: KEY_FILES（つなぎ先の Authorization が入る partners.json を含む）と、鍵のファイルの書きかけ（.tmp）
KEY_IGNORE = (*(f"data/{name}" for name in KEY_FILES), "data/*.tmp", ".env")
# 後ろは、リポジトリの .gitignore にある記録と、配布版だけにできる物
WORKSPACE_IGNORE = (
    *KEY_IGNORE, "data/models/", "data/runs.csv", "data/org.generated.yaml", "data/repos.json", "data/runs/",
    "data/ideas.jsonl", "data/tasks.json", "data/task_links_seen.json", "data/watches.json", "data/trash/", "data/janitor.json",
    "data/guard.json", "data/bundled.json", "logs/", "updates/", "__pycache__/", "*.pyc", "migrate.log")
BUNDLED_RECORD = "data/bundled.json"   # 作業場に置いた同梱物の名前（company/migrate.py が書く）
KEY_FILE_REFUSAL = "鍵を持つファイルなので、中身は返しません"


def is_key_file(path: Path) -> bool:
    """中身をそのまま外（画面、MCP、AI の文脈）に出してはいけないファイルか。
    設定の画面は鍵を伏せて返すのに、ファイルを読む口から同じ鍵が読めては意味が無い。"""
    name = path.name.lower()
    if name == ".env" or name.startswith(".env."):
        return True
    return name in KEY_FILES and path.parent.name.lower() == "data"


def write_text_atomic(path: Path, text: str) -> None:
    """別名に書いてから名前を替える。書いている途中で落ちても、元のファイルが半分だけの中身にならない。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
