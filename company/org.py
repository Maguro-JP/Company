"""会社の形（親会社 → 子会社 → 部門 → 部署 → 課）。

親会社は Company（AI の役職が経営する）、子会社はオーナーの各ツール、部門はツールの機能別、
その下は機能・道具（partners の席 = seats）・作業用エージェント（roles は Company の役職、agents は相手側の担当）。
Company は、どの課がどのツールの口を持つかをこの木で管理する。実際にツールを作るのはオーナーで、
Company は「席」を持っておき、相手ができたら口を当てる。

階層を固定の 5 段にしているのは、ツールが増えたときに「どこに置くか」を迷わせないため。
段を飛ばした書き方（部門の直下に課）も読めるが、画面の出し方は段で決める。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from . import paths
from .config import ROOT

ORG_PATH = ROOT / "org.yaml"
KINDS = ("holding", "company", "division", "department", "section")
KIND_LABEL = {"holding": "親会社", "company": "子会社", "division": "部門", "department": "部署", "section": "課"}


def load(path: Path = ORG_PATH, with_generated: bool = True) -> dict[str, Any]:
    """手書きの org.yaml に、リポジトリから生成した子会社（data/org.generated.yaml）を足して返す。
    生成分は親会社の直下に業種のグループとして付く。手書きの方が先。"""
    if not path.exists():
        data: dict[str, Any] = {"name": "Company", "kind": "holding", "children": []}
    else:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        data = loaded if isinstance(loaded, dict) else {"name": "Company", "kind": "holding", "children": []}
    if with_generated:
        from . import repos  # noqa: PLC0415  循環を避ける
        generated = repos.load_generated()
        if generated:
            data = {**data, "children": [*(data.get("children") or []), *generated]}
    return data


def manual_names(path: Path = ORG_PATH) -> set[str]:
    """手書きの子会社の名前。生成分と二重にしないため。"""
    tree = load(path, with_generated=False)
    return {str(c.get("name", "")) for c in tree.get("children") or [] if isinstance(c, dict)}


# annotate が画面用に足す値。org.yaml に書いても読み込みでは使われず、古い写しが残るだけなので保存前に落とす
DISPLAY_KEYS = ("label", "seat_states", "total", "alive", "planned")


def manual_tree(tree: dict[str, Any]) -> dict[str, Any]:
    """保存用の木。生成分（generated の節と、その下全部）と画面用の値を落とし、手書き分だけにする。

    読み込みは生成分を毎回足すので、GET で返った木のような生成分を含む木をそのまま書くと、
    次の読み込みで生成分が二重になる。落とすのは保存のときだけで、渡された木自体は変えない。"""
    def rec(node: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in node.items() if k not in DISPLAY_KEYS and k != "children"}
        if "children" in node:
            out["children"] = [rec(c) for c in node.get("children") or []
                               if isinstance(c, dict) and not c.get("generated")]
        return out
    return rec(tree)


def save(tree: dict[str, Any], path: Path = ORG_PATH) -> None:
    paths.write_text_atomic(path, yaml.safe_dump(manual_tree(tree), allow_unicode=True, sort_keys=False))


def walk(node: dict[str, Any], trail: tuple[str, ...] = ()):
    """(道, 節) を上から順に。道は名前の並び。"""
    here = (*trail, str(node.get("name", "")))
    yield here, node
    for child in node.get("children") or []:
        if isinstance(child, dict):
            yield from walk(child, here)


def sections(tree: dict[str, Any]) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    return [(trail, n) for trail, n in walk(tree) if n.get("kind") == "section"]


def seat_index(tree: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """席の id → その席がある課の道。"""
    out: dict[str, tuple[str, ...]] = {}
    for trail, node in sections(tree):
        for seat in node.get("seats") or []:
            out[str(seat)] = trail
    return out


def validate(tree: dict[str, Any], known_seats: set[str], known_roles: set[str]) -> list[str]:
    """木の誤り。kind が 5 段のどれか、席と役職が実在するか、同じ席が 2 つの課に無いか。
    生成した子会社は repo を持つので、席が無くてもよい。"""
    errors: list[str] = []
    seen: dict[str, tuple[str, ...]] = {}
    for trail, node in walk(tree):
        kind = node.get("kind")
        if kind not in KINDS:
            errors.append(f"{'/'.join(trail)}: kind が {KINDS} のどれでもありません: {kind!r}")
        for seat in node.get("seats") or []:
            if str(seat) not in known_seats:
                errors.append(f"{'/'.join(trail)}: 席 {seat} が partners にありません")
            if str(seat) in seen:
                errors.append(f"{'/'.join(trail)}: 席 {seat} は {'/'.join(seen[str(seat)])} にもあります")
            seen[str(seat)] = trail
        for role in node.get("roles") or []:
            if str(role) not in known_roles:
                errors.append(f"{'/'.join(trail)}: 役職 {role} が agents にありません")
    return errors


def annotate(tree: dict[str, Any], probes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """画面用。各節に、下にある席の数・つながった数・予定の数を足した写しを返す。元は変えない。"""
    def rec(node: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in node.items() if k != "children"}
        out["label"] = KIND_LABEL.get(str(node.get("kind")), str(node.get("kind")))
        out["children"] = [rec(c) for c in node.get("children") or [] if isinstance(c, dict)]
        seats = [probes.get(str(s)) for s in node.get("seats") or []]
        out["seat_states"] = [s for s in seats if s]
        total = len(out["seat_states"]) + sum(c["total"] for c in out["children"])
        alive = sum(1 for s in out["seat_states"] if s.get("alive")) + sum(c["alive"] for c in out["children"])
        planned = sum(1 for s in out["seat_states"] if s.get("planned")) + sum(c["planned"] for c in out["children"])
        out.update({"total": total, "alive": alive, "planned": planned})
        return out
    return rec(tree)
