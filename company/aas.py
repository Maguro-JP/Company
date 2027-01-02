"""AdaptiveAIStudio をモデル（と手）として使う。

AdaptiveAIStudio は画面の本体（/api/send）に依頼を受け取り、出来事の流れ（/api/events）で
返事を流す。ここではそれを1往復の complete() に畳む。ツールは渡さない。向こうは自分の
道具（read_file / write_file / run_command）と作業場を持っていて、こちらの道具は見ないため。
作業場を会社のリポジトリにして起動しておけば、向こうの作業担当がこのリポジトリに書く。
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.request
from typing import Any

from .providers import KIND_TEXT, ProviderError, ToolCall, ToolSpec, Turn, classify_http_error, explain_network_error, read_reply

DEFAULT_URL = "http://127.0.0.1:4174"

# AdaptiveAIStudio の終わり方（src/agent/loop.ts の finished、src/core/session.ts の settled）のうち、completed でないもの
UNFINISHED_TEXT = {
    "maxTurns": "往復の上限に達しました",
    "noProgress": "作業が進まなくなりました",
    "aborted": "途中で止められました",
    "failed": "失敗しました",
    "error": "始められませんでした",
}


def _lost(what: str, exc: BaseException) -> ProviderError:
    """受け付けたあとで連絡が途絶えた。切れたなら相手はもう働いていないので、やり直せる種類（unavailable）にする。
    黙っているだけなら、相手はまだ働いているかもしれない。同じ依頼を 2 回させないように、やり直さない種類のままにする。"""
    if isinstance(exc, TimeoutError):
        return ProviderError(f"{what}から返事がありません（時間切れ）。相手はまだ作業しているかもしれないので、同じ依頼は送り直しません。画面で様子を確かめてください。")
    return ProviderError(f"{what}が途中で切れました: {explain_network_error(exc)}", "unavailable")


def _unfinished(reason: str, detail: str) -> ProviderError:
    """向こうが「終わっていない」と言った回。種類は、detail の先頭の「種類: 文」（向こうの errors.ts。分け方はこちらと同じ）から取る。"""
    head = re.match(r"(\w+): ", detail)
    kind = head.group(1) if head and head.group(1) in KIND_TEXT else "invalid_request"
    why = UNFINISHED_TEXT.get(reason, reason)
    return ProviderError(f"AdaptiveAIStudio が最後まで終えていません。{why}" + (f": {detail}" if detail else ""), kind)


def _json(url: str, payload: dict | None = None, timeout: float = 30) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return resp.status, (read_reply(url, body) if body else {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"error": body[:300]}
    except urllib.error.URLError as exc:
        raise ProviderError(
            f"AdaptiveAIStudio に接続できません（{url}）: {exc.reason}。"
            "`npm run ui` か start.cmd で起動しているか確認してください。",
            "unavailable",
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise _lost(f"AdaptiveAIStudio（{url}）", exc) from exc


class AasProvider:
    """AdaptiveAIStudio の本体に依頼を送り、答えが出揃うまで待つ。"""

    name = "aas"

    def __init__(self, base_url: str = DEFAULT_URL, model: str = "", timeout: float = 1800):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    def list_models(self) -> list[str]:
        status, state = _json(f"{self.base_url}/api/state")
        if status != 200:
            raise ProviderError(f"AdaptiveAIStudio の状態を読めません（HTTP {status}）", classify_http_error(status, str(state)))
        # どのモデルを使うかは向こうの自動操縦が決める。こちらは「向こうに任せる」1つだけを出す
        name = (state.get("model") or state.get("candidate") or "自動（AdaptiveAIStudio が選ぶ）")
        return [str(name)]

    def user_message(self, text: str) -> Any:
        return {"role": "user", "content": text}

    def tool_results(self, results: list[tuple[ToolCall, str]]) -> list[Any]:
        return [{"role": "user", "content": output} for _, output in results]

    def complete(self, system, history, tools, temperature) -> Turn:
        # 向こうは会話を自分で持つので、送るのは最新の依頼だけ。決まり（system）は最初の1回だけ添える
        latest = next((m for m in reversed(history) if m.get("role") == "user"), None)
        text = latest["content"] if latest else ""
        if len(history) == 1:
            text = f"{system}\n\n---\n\n{text}"

        seq = self._events_seq()
        status, ack = _json(f"{self.base_url}/api/send", {"text": text}, timeout=120)
        if status == 503:
            raise ProviderError(f"AdaptiveAIStudio が受け付けませんでした: {ack.get('error', '')}", "unavailable")
        if status not in (200, 202):
            raise ProviderError(f"AdaptiveAIStudio への送信に失敗しました（HTTP {status}）: {ack.get('error', ack)}", classify_http_error(status, str(ack)))
        conversation = ack.get("conversationId")

        reply, cut = self._collect(conversation, seq)
        return Turn(text=reply.strip(), tool_calls=[], assistant_message={"role": "assistant", "content": reply.strip()}, cut=cut)

    def _events_seq(self) -> int:
        try:
            status, data = _json(f"{self.base_url}/api/events/seq")
            return int(data.get("seq", 0)) if status == 200 else 0
        except (ProviderError, ValueError, TypeError):
            return 0

    def _collect(self, conversation: str | None, since: int) -> tuple[str, bool]:
        """/api/events を読み、この会話の busy:false が来るまでの text を集める。2 つ目は、出力の上限で切れた返事か。

        最後まで書けた返事だけを返す。流れが切れた回と、向こうが終わっていないと言った回は、途中までの文を答えにせず失敗にする。"""
        url = f"{self.base_url}/api/events?since={since}"
        req = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
        deadline = time.time() + self.timeout
        text: list[str] = []
        started = settled = False
        reason = detail = trouble = ""  # 向こうが言った終わり方と、その理由。trouble は、終わり方を言わずに落ちたときの理由

        def finish() -> tuple[str, bool]:
            if reason == "completed" or not (reason or trouble):  # 終わり方を言わない古い版は、busy:false を終わりとする
                return "".join(text), False
            if reason == "noProgress" and "出力の上限で切れ" in detail:
                return "".join(text), True
            raise _unfinished(reason or "error", detail or trouble)

        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                buf = b""
                while time.time() < deadline:
                    chunk = resp.readline()
                    if not chunk:
                        break
                    buf += chunk
                    if chunk not in (b"\n", b"\r\n"):
                        continue
                    for line in buf.decode("utf-8", errors="replace").splitlines():
                        if not line.startswith("data:"):
                            continue
                        try:
                            ev = json.loads(line[5:].strip())
                        except json.JSONDecodeError:
                            continue
                        if conversation and ev.get("conversationId") not in (None, conversation):
                            continue
                        if ev.get("type") == "busy":
                            if ev.get("busy"):
                                started = True
                            elif started or text:
                                return finish()
                        elif ev.get("type") == "session":
                            inner = ev.get("event") or {}
                            if inner.get("type") == "text" and isinstance(inner.get("delta"), str):
                                text.append(inner["delta"])
                            elif inner.get("type") in ("finished", "settled"):  # settled が最後に来て、確かめまで含めた終わり方を言う
                                reason = str(inner.get("reason") or "")
                                settled = inner["type"] == "settled"
                                detail = str(inner.get("detail") or (detail if settled else ""))
                            elif inner.get("type") == "log" and inner.get("level") == "error":
                                trouble = str(inner.get("text") or "")
                            elif inner.get("type") == "failed":
                                error = inner.get("error") or {}
                                raise ProviderError(f"AdaptiveAIStudio 側で失敗しました: {error.get('message', '')}",
                                                    str(error.get("kind") or "invalid_request"))
                        elif ev.get("type") == "log" and ev.get("level") == "error":
                            trouble = str(ev.get("text") or "")
                            text.append(f"\n[AdaptiveAIStudio] {trouble}")
                    buf = b""
        except (OSError, http.client.HTTPException) as exc:  # URLError も OSError
            raise _lost("AdaptiveAIStudio の出来事の流れ", getattr(exc, "reason", exc)) from exc
        if settled:  # 最後の終わり方まで届いていれば、busy:false の前に切れても結末は分かっている
            return finish()
        if time.time() >= deadline:
            raise _lost("AdaptiveAIStudio の出来事の流れ", TimeoutError("timed out"))
        raise ProviderError("AdaptiveAIStudio の返事が、終わりの合図の前に途中で切れました。" + trouble, "unavailable")
