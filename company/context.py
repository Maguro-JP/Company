"""各エージェントに渡す共有コンテキストを組み立てる。

エージェントは「会社の現状」を推測してはいけない。ここで渡した事実だけを使う。
"""

from __future__ import annotations

import csv
from pathlib import Path

from . import config as config_module
from .config import Config, DECISIONS_DIR, METRICS_PATH

RECENT_DECISIONS = 3
RECENT_METRIC_ROWS = 8
DECISIONS_CHARS = 12000  # 推測の値。直近の意思決定記録に使う文字数の合計の上限。文脈の小さいモデルには、呼ぶ側がもっと小さい値を渡す


AUTONOMY_LABELS = {
    "write_code": "コードを書く", "run_tests": "テストを実行する", "commit": "コミットする", "push": "push する",
    "decide_roadmap": "次に何を作るかを決める", "decide_pricing": "価格を決める", "publish_externally": "対外的な文章を公開する",
    "spend_money": "お金を使う", "can_merge_pull_requests": "PR をマージする",
}


def _metrics_block(path: Path = METRICS_PATH) -> str:
    if not path.exists():
        return "（data/metrics.csv が存在しません。数値は「データなし」として扱うこと）"
    with path.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    rows = [r for r in rows if r]
    if len(rows) <= 1:
        return "（data/metrics.csv にヘッダ以外の行がありません。数値は「データなし」として扱うこと）"
    header, *body = rows
    recent = body[-RECENT_METRIC_ROWS:]
    lines = [",".join(header)] + [",".join(r) for r in recent]
    return "\n".join(lines)


def _decisions_block(directory: Path | None = None, max_chars: int = DECISIONS_CHARS) -> str:
    """直近の意思決定記録。1 件は、役職の報告を全部つないだ物なので、長さに上限が無い。

    全文を渡すと、記録がたまった会社では最初の呼び出しから文脈を超えて、朝会も制作も始まらなくなる。
    上限を件数で割った分だけを渡し、続きは read_file で読めると書く。"""
    directory = DECISIONS_DIR if directory is None else directory
    if not directory.exists():
        return "（過去の意思決定記録はまだありません）"
    files = sorted(directory.glob("*.md"))[-RECENT_DECISIONS:]
    if not files:
        return "（過去の意思決定記録はまだありません）"
    each = max(200, max_chars // len(files))
    parts = []
    for f in files:
        try:
            body = f.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:  # 読めない 1 件で、役職の実行ごと落とさない
            body = f"（読めませんでした: {exc}）"
        if len(body) > each:
            try:
                where = f.relative_to(config_module.ROOT).as_posix()
            except ValueError:
                where = f.name
            body = body[:each] + f"\n…（長いので {len(body) - each} 文字を省きました。全文は read_file で {where} を読めます）"
        parts.append(f"--- {f.name} ---\n{body}")
    return "\n\n".join(parts)


RECENT_RUNS = 8


def _runs_block() -> str:
    path = config_module.RUNS_PATH
    if not path.exists():
        return "（まだ実行の実績がありません）"
    with path.open(encoding="utf-8", newline="") as fh:
        rows = [r for r in csv.DictReader(fh)]
    if not rows:
        return "（まだ実行の実績がありません）"
    lines = ["at,role,provider,model,turns,tool_calls,input_tokens,output_tokens,reason"]
    for r in rows[-RECENT_RUNS:]:
        lines.append(",".join(str(r.get(k, "")) for k in
                              ("at", "role", "provider", "model", "turns", "tool_calls", "input_tokens", "output_tokens", "reason")))
    return "\n".join(lines)


def _group_block() -> str:
    """親会社の直下（子会社と業種グループ）を 1 行ずつ。CEO が「どの子会社に何を頼むか」を決める材料。"""
    from . import org, repos  # noqa: PLC0415
    tree = org.load()
    lines = []
    for child in tree.get("children") or []:
        if not isinstance(child, dict):
            continue
        if child.get("kind") == "division" and child.get("generated"):
            names = [c.get("name", "") for c in child.get("children") or []]
            lines.append(f"- {child['name']}: {', '.join(names[:12])}{'…' if len(names) > 12 else ''}")
        else:
            seats = sum(len(n.get("seats") or []) for _, n in org.walk(child))
            lines.append(f"- {child.get('name', '')}（席 {seats}）: {child.get('about', '')}")
    cache = repos.load_cache()
    old = repos.stale(cache.get("repos", []))
    if old:
        lines.append(f"- 90 日以上 push の無いリポジトリ: {', '.join(old[:10])}{'…' if len(old) > 10 else ''}")
    return "\n".join(lines) or "（子会社なし）"


def brief(config: Config) -> str:
    """指示があるときに渡す短い要約。全文を渡すと小さい模型が「参考」をそのまま書き写す（Windows の実走で起きた）。
    詳しく要るときは list_files と read_file で読める。"""
    company = config.company
    return "\n".join([
        "# 会社（要点だけ）",
        f"- 会社名: {company.get('name', '未設定')}",
        f"- ミッション: {company.get('mission', '未設定')}",
        f"- 北極星指標: {config.kpi.get('north_star', '未設定')}",
        "- 詳しい現状は company.yaml、org.yaml、data/ を read_file で読める。この要点を答えに書き写さないこと",
    ])


def build(config: Config, cadence: str, decisions_chars: int = DECISIONS_CHARS) -> str:
    company = config.company
    autonomy = config.autonomy
    lines = [
        "# 会社の現状",
        "",
        "## 基本情報",
        f"- 会社名: {company.get('name', '未設定')}",
        f"- ミッション: {company.get('mission', '未設定')}",
        f"- 顧客: {company.get('customer', '未設定')}",
        f"- 収益モデル: {company.get('business_model', '未設定')}",
        f"- ステージ: {company.get('stage', '未設定')}",
        f"- 北極星指標: {config.kpi.get('north_star', '未設定')}",
        "",
        "## 承認なしでやってよいこと（方針。道具の名前ではない）",
        "「できる」のものは、確認を取らずに進めてください。提案で止めないこと。道具は別に渡します。",
    ]
    lines += [f"- {AUTONOMY_LABELS.get(key, key)}: {'できる' if value else 'できない（オーナー作業）'}" for key, value in autonomy.items()]
    lines += [
        "",
        "## AIに手段が無いこと",
        "禁止ではなく、実行手段が存在しないという意味です。",
        "該当する作業は「オーナー作業」として切り出してください。",
    ]
    lines += [f"- {item}" for item in config.blocked_on_owner]
    lines += [
        "",
        "## 守るべきガードレール",
    ]
    lines += [f"- {item}" for item in config.kpi.get("guardrails", [])] or ["- （未設定）"]
    lines += [
        "",
        "## 直近の実測値 (data/metrics.csv)",
        "```csv",
        _metrics_block(),
        "```",
        "",
        "## 直近の実行の実績 (data/runs.csv)",
        "役職が実際にどれだけ回ったか。推測ではなくこの数字を使う。",
        "```csv",
        _runs_block(),
        "```",
        "",
        "## グループの子会社（会社の形。org.yaml とリポジトリの取り込み）",
        _group_block(),
        "",
        "## 直近の意思決定記録",
        _decisions_block(max_chars=decisions_chars),
        "",
        "## 今回のサイクル",
        f"- 種別: {cadence}",
        "",
        "上記に無い事実は「不明」として扱ってください。数値・事例・引用を創作しないこと。",
    ]
    return "\n".join(lines)
