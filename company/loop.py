"""プロバイダ非依存のエージェントループ。

モデルにツールを渡し、呼ばれたら実行して結果を返し、呼ばれなくなるまで回す。
途中経過はコールバックで外に出す（UIのストリーム表示に使う）。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .proc import POLL_SEC, current_stop, result_limit
from .providers import Provider, ProviderError, ToolCall, Turn
from .tools import ToolFn, ToolSpec

Event = dict[str, Any]
Emit = Callable[[Event], None]


# 待てば直ることがある失敗。鍵の誤りや枠切れは待っても直らないので入れない。
# Anthropic は SDK が自分でやり直し、種類も付かないので、ここでは二重にやり直さない
RETRY_KINDS = ("rate_limited", "unavailable", "timeout")
RETRY_WAITS = (2, 8, 30)      # 推測の値。やり直す前に待つ秒数。並べた数だけやり直す
RETRY_TOTAL_SECONDS = 900     # 推測の値。1 回の失敗に何分もかかる相手（生成の時間切れ）に、回数の分だけ付き合わない

_now = time.monotonic


def _wait(stop: threading.Event | None, seconds: float) -> bool:
    """待つ。待つ間に止められたら、すぐ True で戻る。試験はここを差し替えて、実際には待たない。"""
    if stop is None:
        time.sleep(seconds)
        return False
    return stop.wait(seconds)


class _Stopped(Exception):
    """答えか道具を待つ間に止められた。"""


TOOL_STOP_GRACE = 15.0   # 推測の値。止めた道具の後始末（子の処理を止める）を待つ上限。kill_tree と後の待ちの合計に合わせる


def _is_answer(turn: Turn) -> bool:
    """道具を渡さずに書かせた返事が、答えとして読めるか。"""
    return bool(turn.text) and not (turn.tool_calls or turn.cut or turn.malformed or "<tool_call>" in turn.text)


MAX_REPEATS = 3   # 推測の値。同じ結果の呼び出しがこれだけ続いたら、調べ終えたとみなす。上限まで回すと、時間だけがかかる
REPEAT_NOTE = "\n（前と同じ結果です。同じ呼び出しを繰り返さず、答えを書くか、別の道具を呼んでください）"


def _within(limit: int, fn: Callable[[dict[str, Any]], str], args: dict[str, Any]) -> str:
    """結果の上限を道具に知らせて動かす。道具のスレッドの中で呼ぶ（別のスレッドで置いた値は見えない）。"""
    token = result_limit.set(limit)
    try:
        return fn(args)
    finally:
        result_limit.reset(token)


def _until_stopped(fn: Callable[[], Any], stop: threading.Event | None, grace: float = 0.0) -> Any:
    """fn を別のスレッドで動かして待つ。待つ間に止められたら _Stopped で戻る。

    返事を待つ HTTP も、重みを読み込むエンジンも、途中で割り込めない。呼んだスレッドで待つと、終わるまで「止める」を見られない。
    grace は、止めたあとに fn が自分で片付けて終わるのを待つ秒数。それでも終わらなければ、待たずに置いていく（結果は捨てる）。"""
    if stop is None:
        return fn()
    box: list[tuple[bool, Any]] = []

    def work() -> None:
        current_stop.set(stop)
        try:
            box.append((True, fn()))
        except BaseException as exc:  # noqa: BLE001  呼んだ側のスレッドで上げ直す
            box.append((False, exc))

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    while worker.is_alive():
        if stop.is_set():
            worker.join(timeout=grace)
            raise _Stopped
        worker.join(timeout=POLL_SEC)
    ok, value = box[0]
    if not ok:
        raise value
    return value


@dataclass
class LoopResult:
    final_text: str
    turns: int
    tool_calls: int
    usage: dict[str, int] = field(default_factory=lambda: {"input": 0, "output": 0})
    stopped_reason: str = "done"  # done | max_turns | budget | stopped | error


def _history_text(item: Any) -> str:
    """履歴の 1 件から、人が読める文を取り出す。文脈溢れの復旧で「ここまでに分かったこと」を作るのに使う。

    プロバイダごとに履歴の形が違う。OpenAI 互換は {"role": "user", "content": 文字列}、
    Gemini は {"role": "user", "parts": [{"text": ...} / {"functionResponse": ...}]} で、
    content キーが無い。content だけを見ると Gemini では道具の結果まで全部落ちて、
    復旧の抜粋が常に空になっていた。自分の道具の呼び出し（assistant の項目）は渡さない。
    """
    if not isinstance(item, dict) or item.get("role") != "user":
        return ""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # Anthropic の tool_result をまとめた user メッセージ
        return "\n".join(str(b.get("content", "")) for b in content
                         if isinstance(b, dict) and b.get("type") == "tool_result")
    parts = item.get("parts")
    if isinstance(parts, list):  # Gemini
        texts: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                texts.append(part["text"])
            response = part.get("functionResponse")
            if isinstance(response, dict):
                result = (response.get("response") or {}).get("result")
                if isinstance(result, str):
                    texts.append(result)
        return "\n".join(texts)
    return ""


def _is_context_error(exc: ProviderError) -> bool:
    """文脈（コンテキスト長）に入りきらない、という失敗か。種類で見て、種類の付かない相手は文で見る。"""
    return exc.kind == "context_too_long" or "コンテキスト長" in str(exc)


def _notes(history: list[Any], limit: int) -> str:
    """ここまでの道具の結果の控え。文脈がいっぱいになったときに、途中の往復の代わりに渡す。

    自分の書いた道具の呼び出しは入れない。見せると、小さいモデルは答えの代わりにそれを真似る
    （3B の実走で、答えに read_file の JSON が混ざった）。先に読んだ物から順に、同じ結果は 1 回だけ。
    limit は全体の文字数の上限。小さい文脈（4096）に 4,000 文字の控えを渡すと、控えだけで埋まって答えを書く余りが無くなる。"""
    each = max(300, limit * 3 // 10)
    seen: list[str] = []
    for item in history[1:]:
        text = _history_text(item).replace(REPEAT_NOTE, "")
        if text and text[:each] not in seen:
            seen.append(text[:each])
    return "\n---\n".join(seen)[:limit]


def _args_preview(args: dict[str, Any], limit: int = 200) -> str:
    try:
        text = json.dumps(args, ensure_ascii=False)
    except TypeError:
        text = str(args)
    return text if len(text) <= limit else text[:limit] + "…"


def run_loop(
    provider: Provider,
    system: str,
    task: str,
    tools: dict[str, tuple[ToolSpec, ToolFn]],
    emit: Emit,
    max_turns: int = 60,
    temperature: float = 0.2,
    stop: threading.Event | None = None,
    role: str = "",
    max_total_tokens: int = 0,
    result_chars: int = 0,
    notes_chars: int = 4000,
) -> LoopResult:
    """max_total_tokens は入力＋出力の合計の上限。0 なら無制限。
    超えたターンで止める（途中では切れないので、上限を少し超えて止まる）。
    result_chars は道具の結果 1 つを模型に返す上限の文字数。0 なら切らない。
    小さいコンテキスト（4096）で read_file の結果をそのまま返すと 2 回で溢れた（Windows の実走 run 36）。
    notes_chars は、文脈がいっぱいになったときに渡し直す、道具の結果の控えの上限の文字数。"""
    history: list[Any] = [provider.user_message(task)]
    specs = [spec for spec, _ in tools.values()]
    turn_box = {"n": 0}

    def on_delta(delta: str) -> None:
        if stop is not None and stop.is_set():
            raise _Stopped  # 流しているプロバイダの生成を、ここでやめさせる
        emit({"type": "delta", "role": role, "text": delta, "turn": turn_box["n"]})

    # 流せるプロバイダ（内蔵エンジン）だけが見る。他は属性を無視する
    provider.on_delta = on_delta  # type: ignore[attr-defined]

    def complete(messages: list[Any], offered: list[ToolSpec]) -> Turn:
        return _until_stopped(lambda: provider.complete(system, messages, offered, temperature), stop)

    def ask(messages: list[Any], offered: list[ToolSpec]) -> Turn:
        """モデルに聞く。一時の失敗だけ、間を空けてやり直す（道具はやり直さないので、書き込みが 2 回になることは無い）。"""
        began = _now()
        for seconds in RETRY_WAITS:
            try:
                return complete(messages, offered)
            except ProviderError as exc:
                if exc.kind not in RETRY_KINDS or _now() - began > RETRY_TOTAL_SECONDS:
                    raise
                emit({"type": "status", "role": role, "text": f"{seconds} 秒待ってから、もう一度聞きます: {exc}"})
            if _wait(stop, seconds):
                raise _Stopped
        return complete(messages, offered)

    def conclude() -> Turn:
        """道具を渡さず、仕事の文と道具の結果の控えだけから、答えを書かせる。往復の履歴は渡さない。
        自分の道具の呼び出しが並んだ履歴を渡すと、小さいモデルは「道具はもう使えない」と言っても、呼び出しの形を書いた（実走）。"""
        nonlocal history
        history = [provider.user_message(
            task + "\n\nここまでに調べて分かったこと（抜粋）:\n" + _notes(history, notes_chars) +
            "\n\n道具は使わずに、指示への答えだけを短く書いてください。終わっていない作業があるときだけ、最後に 1 行で書いてください。")]
        last = ask(history, [])
        for key, value in (last.usage or {}).items():
            usage[key] = usage.get(key, 0) + int(value or 0)
        return last

    def stopped(turns: int) -> LoopResult:
        emit({"type": "status", "role": role, "text": "停止しました"})
        return LoopResult(final_text, turns, tool_calls_total, usage, "stopped")

    usage = {"input": 0, "output": 0}
    tool_calls_total = 0
    final_text = ""
    malformed = 0
    empty = 0
    cut = 0
    seen: dict[tuple[str, str], str] = {}   # 済んだ道具の呼び出しと、その結果
    repeats = 0                             # 新しいことが分からない呼び出しが、続いた数

    for turn in range(1, max_turns + 1):
        if stop is not None and stop.is_set():
            return stopped(turn - 1)

        started = time.time()
        turn_box["n"] = turn
        try:
            result = ask(history, specs)
        except _Stopped:
            return stopped(turn - 1)
        except ProviderError as exc:
            # 道具の結果が積もって文脈に入りきらなくなった。人ならメモを見返して結論を書く場面なので、
            # 途中の往復を落とし、道具なしで答えだけを書かせる（3B・8192 の実走で 3 回目の道具のあとに起きた）
            if _is_context_error(exc) and len(history) > 1:
                emit({"type": "status", "role": role, "text": "文脈がいっぱいになったので、ここまでで分かったことから答えをまとめさせます"})
                try:
                    result = conclude()
                except _Stopped:
                    return stopped(turn - 1)
                except ProviderError as exc2:
                    emit({"type": "error", "role": role, "text": str(exc2), "kind": exc2.kind})
                    return LoopResult(final_text, turn, tool_calls_total, usage, "error")
                if result.text and not result.cut:  # ここでも途中で切れた文は、答えにしない
                    final_text = result.text
                    emit({"type": "text", "role": role, "text": result.text, "turn": turn})
                    emit({"type": "status", "role": role, "text": f"完了（{turn} ターン, {tool_calls_total} ツール呼び出し）"})
                    return LoopResult(final_text, turn, tool_calls_total, usage, "done")
                emit({"type": "error", "role": role, "text": str(exc), "kind": exc.kind})
                return LoopResult(final_text, turn, tool_calls_total, usage, "error")
            emit({"type": "error", "role": role, "text": str(exc), "kind": exc.kind})
            return LoopResult(final_text, turn, tool_calls_total, usage, "error")

        usage["input"] += result.usage.get("input", 0)
        usage["output"] += result.usage.get("output", 0)

        # 出力の上限で途中で切れた返事。答えでも道具の呼び出しでもない（切れた引数で書き込むと、途中までのファイルができる）。
        # 履歴にも積まない。積むと、次の回の文脈を切れた文が埋める。短く書き直させ、2 回続いたら、その仕事は 1 回に書けないとして止める
        if result.cut:
            cut += 1
            if cut >= 2:
                emit({"type": "error", "role": role,
                      "text": "返事が 2 回続けて、長すぎて途中で切れました。最後まで書けていないので完了にしません。指示を小さく分けてください"})
                return LoopResult("", turn, tool_calls_total, usage, "error")
            emit({"type": "status", "role": role, "text": "返事が長すぎて途中で切れたので、短く書き直させます"})
            history.append(provider.user_message(
                "前の返事は、長すぎて途中で切れたので、受け取っていません。同じ内容を、もっと短く書き直してください。"
                "ファイルを書く途中だったなら、1 回に書く量を減らして、小さく分けて書いてください。"))
            continue
        cut = 0

        if result.text or result.tool_calls:  # 空の発言を積むと、次の依頼ごと断る相手がある
            history.append(result.assistant_message)

        # 道具の形を書こうとして読めなかった返事（閉じていない <tool_call>、途中までの JSON）
        unreadable = not result.tool_calls and (result.malformed or "<tool_call>" in (result.text or ""))

        # 道具の呼び出しの無い、読める文だけが答え。道具と一緒に出た文（「まず読みます」など）は途中の文で、
        # 答えとして扱うと、そのあとで落ちた実行に成果があるように見える
        answered = bool(result.text) and not result.tool_calls and not unreadable

        spent = usage["input"] + usage["output"]
        if max_total_tokens and spent >= max_total_tokens and not answered:  # 答えまで来ていれば、上限を超えても終わった仕事
            if result.text and result.tool_calls:
                emit({"type": "text", "role": role, "text": result.text, "turn": turn, "interim": True})
            emit({"type": "status", "role": role,
                  "text": f"トークン上限 {max_total_tokens} に達したので止めました（使用 {spent}）"})
            return LoopResult(final_text, turn, tool_calls_total, usage, "budget")

        # 道具の形が壊れている（<tool_call> と書いたのに読めない）。小さい模型が閉じずに繰り返すと起きる。
        # 本文として出さず、形を教えて言い直させる。2 回続いたら、その模型では無理として止める
        if unreadable:
            malformed += 1
            emit({"type": "status", "role": role, "text": f"道具の呼び方が読めなかったので言い直させます（{malformed} 回目）"})
            if malformed >= 2:
                emit({"type": "error", "role": role,
                      "text": "モデルが、道具の呼び方の形を 2 回続けて守れませんでした。小さいモデルでよく起きます。"
                              "指示を短く分けるか、設定で大きいモデルを選んでください"})
                return LoopResult("", turn, tool_calls_total, usage, "error")
            names = ", ".join(tools) or "（道具なし）"
            history.append(provider.user_message(
                "道具の呼び方が読めませんでした。道具を使うなら、1 回に 1 つだけ、"
                '<tool_call>{"name": "道具の名前", "arguments": {...}}</tool_call> の形で、閉じタグまで書いてください。'
                f"使える道具は {names} だけです。道具を使わずに答えるなら、<tool_call> を書かずに本文だけを書いてください。"))
            continue

        # 形の読めるターンが来たら数え直しにする。「2 回続いたら止める」が仕様で、
        # 成功したターンを挟んでも累積のまま数えると、別々の失敗で止まってしまう
        malformed = 0

        # 文も道具も無い返事。答えが無いのに「完了」とすると、やっていない仕事が終わったことになる
        if not result.text and not result.tool_calls:
            empty += 1
            if empty >= 2:
                emit({"type": "error", "role": role, "text": "模型の返事が 2 回続けて空でした。答えが無いので完了にしません"})
                return LoopResult("", turn, tool_calls_total, usage, "error")
            emit({"type": "status", "role": role, "text": "返事が空だったので、もう一度だけ聞きます"})
            history.append(provider.user_message("返事が空でした。道具を使うか、指示への答えを文で書いてください。"))
            continue
        empty = 0

        if result.text:
            event = {"type": "text", "role": role, "text": result.text, "turn": turn}
            if result.tool_calls:
                event["interim"] = True  # 画面には出すが、成果（Run.final_texts）には数えない
            else:
                final_text = result.text
            emit(event)

        if not result.tool_calls:
            emit({"type": "status", "role": role, "text": f"完了（{turn} ターン, {tool_calls_total} ツール呼び出し）"})
            return LoopResult(final_text, turn, tool_calls_total, usage, "done")

        results: list[tuple[ToolCall, str]] = []
        for call in result.tool_calls:
            if stop is not None and stop.is_set():  # 同じ返事の残りの道具（書き込みなど）も動かさない
                return stopped(turn)
            tool_calls_total += 1
            emit({"type": "tool_call", "role": role, "name": call.name, "args": _args_preview(call.arguments), "turn": turn})
            entry = tools.get(call.name)
            if entry is None:
                output = f"未知のツールです: {call.name}。使えるのは {', '.join(tools)} です。"
            else:
                _, fn = entry
                try:
                    output = _until_stopped(lambda: _within(result_chars, fn, call.arguments), stop, TOOL_STOP_GRACE)
                except _Stopped:
                    return stopped(turn)
                except (KeyError, TypeError) as exc:
                    output = f"引数が不正です: {exc}"
                except PermissionError as exc:
                    output = str(exc)
                except Exception as exc:  # ツール内部の失敗はモデルに返して続行させる
                    output = f"ツール実行エラー: {type(exc).__name__}: {exc}"
            if result_chars and len(output) > result_chars:
                output = output[:result_chars] + f"\n...（長いので {len(output) - result_chars} 文字を省きました。要る所だけを読み直してください）"
            key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False, default=str))
            # つないだツールの道具（名前に __）は、向こうの作業が終わるのを、同じ呼び出しで待つことがあるので数えない
            repeats = repeats + 1 if seen.get(key) == output and "__" not in call.name else 0
            seen[key] = output
            if repeats:
                output += REPEAT_NOTE
            results.append((call, output))
            emit({
                "type": "tool_result",
                "role": role,
                "name": call.name,
                "text": output if len(output) <= 1500 else output[:1500] + "\n…",
                "ms": int((time.time() - started) * 1000),
            })
        history.extend(provider.tool_results(results))
        if repeats >= MAX_REPEATS:
            emit({"type": "status", "role": role, "text": f"同じ道具を呼んで同じ結果になることが {repeats} 回続いたので、ここまでで分かったことから答えをまとめさせます"})
            break

    if stop is not None and stop.is_set():  # 最後のターンの道具の間に止められたら、答えを書かせに行かない
        return stopped(turn)
    looping = repeats >= MAX_REPEATS
    if not looping:
        emit({"type": "status", "role": role, "text": f"ターン上限 {max_turns} に達しました"})
    # 道具を呼び続けて答えを出さずにここへ来た（Windows の実走 run 37）。道具を渡さず、答えだけを書かせる。
    # 途中で前置きを出していても、それは答えではないので必ず書かせる。読めない返事なら、往復の履歴を外してもう一度だけ書かせる。
    # 同じ呼び出しを繰り返していたときは、履歴を見せるとまた呼び出しを書く（3B の実走で毎回）ので、最初から外す
    try:
        last = None
        if not looping:
            history.append(provider.user_message("道具はもう使えません。ここまでに分かったことから、指示への答えだけを文で書いてください。"))
            last = ask(history, [])
            for k, v in (last.usage or {}).items():
                usage[k] = usage.get(k, 0) + int(v or 0)
        if last is None or not _is_answer(last):
            last = conclude()
        if _is_answer(last):
            final_text = last.text
            emit({"type": "text", "role": role, "text": last.text, "turn": turn + 1})
            if looping:
                emit({"type": "status", "role": role, "text": f"完了（{turn} ターン, {tool_calls_total} ツール呼び出し）"})
                return LoopResult(final_text, turn, tool_calls_total, usage, "done")
    except _Stopped:
        return stopped(turn)
    except Exception as exc:  # noqa: BLE001  # 答えを書かせる所は失敗しても止めない
        emit({"type": "status", "role": role, "text": f"最後の答えを書かせられませんでした: {exc}"})
    if looping:
        emit({"type": "error", "role": role, "text": "モデルが同じ道具を呼び続けて、答えを書けませんでした。指示を短く分けるか、設定で大きいモデルを選んでください"})
        return LoopResult(final_text, turn, tool_calls_total, usage, "error")
    return LoopResult(final_text, max_turns, tool_calls_total, usage, "max_turns")
