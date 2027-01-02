# 返事が途中で切れた理由を finish_reason で見分ける

- 日付: 2027-01-01
- 語: finish_reason,length,max_tokens,n_ctx,llama-cpp-python,コンテキスト長,文脈,切れた返事,stop_reason,finishReason

## 情報
- llama-cpp-python 0.3.38（PyPI の配布物。元のコードを取り出して 2027-01-01 に読んだ）の `llama_cpp/llama.py` の `_create_completion`: 入力の字句の数が `n_ctx` 以上だと `ValueError("Requested tokens (N) exceed context window of M")` を出す。`max_tokens` は、入力と合わせて `n_ctx` を超えるときに `n_ctx - 入力の字句の数` に縮められる。書いた字句の数が、縮めたあとの `max_tokens` に達すると `finish_reason` は `length`、EOS か stop の文字列で止まると `stop` になる。Context7 の `/abetlen/llama-cpp-python` でも同じ記述を読んだ（出所は 2 つ）
- 同じ版の `llama_chat_format.py` の `_convert_text_completion_chunks_to_chat`: 流す返事（`stream=True`）は、最後の塊が空の `delta` と `finish_reason` を持つ。流す返事の塊に `usage` は無い。`Llama.n_ctx()` は、読み込んだエンジンの文脈の長さを返す
- OpenAI の Chat Completions（openai-openapi の仕様。Context7 の `/openai/openai-openapi`、2027-01-01）: `finish_reason` の `length` は、要求で決めた最大の字句の数に達した印。JSON mode の説明には「`max_tokens` を超えたか、会話が文脈の長さの上限を超えた」ともある
- Gemini API（API reference。Context7 の `/websites/aistudio_google_api-reference`、2027-01-01）: `finishReason` の `MAX_TOKENS` は、要求で決めた最大の字句の数に達した印。`MALFORMED_FUNCTION_CALL` は、モデルの作った関数の呼び出しが無効だった印
- Anthropic の Python SDK 2.25.0（手元に入っている版の `types/message.py`）: `stop_reason` の `max_tokens` は、`max_tokens` の上限かモデルの最大に達した印。`model_context_window_exceeded` は、モデルが文脈の上限に達した印
- 動かして確かめたこと: 本物のモデル（qwen2.5-coder-3b、Q4_K_M、llama-cpp-python 0.3.38、CPU）で、文脈 4096 の役職の実行を回した。出力は「実装」の節に貼った

## 知識
- 返事が終わったのか、途中で切れたのかは、本文からは分からない。打ち切りの理由（`finish_reason`、`stop_reason`、`finishReason`）を毎回読む。読まないと、切れた文が答えとして残り、実行が「完了」になる
- llama.cpp の `length` には 2 つの場合がある。出力の上限（`max_tokens`）まで書いた場合と、文脈の端に当たった場合で、値は同じ。llama.cpp は `max_tokens` を文脈の残りに縮めるので、書いた字句の数が `max_tokens` より手前で `length` なら、文脈の端に当たっている
- 2 つは直し方が違う。出力の上限で切れた返事は、短く書き直させれば入る。文脈の端で切れた返事は、同じ履歴のままでは何度聞いても入らないので、履歴を減らす
- 文脈の残りが少ないときは、生成させる前に断る。残りが数十字句のまま生成させると、書き始めた道具の呼び出しの途中で切れて、切れた JSON が残る。入力の字句の数は、エンジンの字句器で先に数えられる
- 文脈の長さは、設定の値ではなく、読み込んだエンジンが持つ値（`n_ctx()`）を使う。メモリに合わせて縮めて読み込むと、設定の値より小さい
- 限界: 先に数える字句の数は見積もりで、チャットの雛形が足す分はモデルごとに違う。余りの下限（256）と、1 通ごとの見積もり（8）は、推測の値。クラウドの相手には、出力の上限と文脈の端を別の値で返す物（Anthropic）と、同じ値で返す物（OpenAI 互換）がある

## アルゴリズム
入力: system、履歴、道具の一覧、エンジン（文脈の長さと字句器）、`max_tokens`。出力: 返事（本文、道具の呼び出し、切れた印、読めなかった印）か、文脈の失敗（種類は `context_too_long`）。

1. 文脈の長さを、エンジンの `n_ctx()` から読む（読めなければ設定の値）
2. 入力の字句の数を数える。全部の本文を字句器で数え、1 通につき 8 を足す。数えた値に 256 を足して文脈の長さを超えるなら、生成させずに文脈の失敗にする
3. 生成させ、`finish_reason` を読む（流す返事では、最後の塊から読む）
4. `finish_reason` が `length` のとき、書いた字句の数に `max(8, max_tokens / 50)` を足しても `max_tokens` に届かなければ、文脈の失敗にする。届いていれば、切れた印を付ける
5. 道具の呼び出しが読めたときは、切れた印を付けない（呼び出しは最後までそろっている）。道具を渡した回で、返事の頭が道具の JSON の形なのに読めなければ、読めなかった印を付ける
6. 実行の輪は、切れた返事を履歴に積まず、「短く書き直してください」と 1 回だけ頼む。2 回続けて切れたら、失敗にする
7. 文脈の失敗のときは、履歴を「指示と、道具の結果の控え（上限つき）」の 1 通に替え、道具を渡さずに答えを書かせる。その答えが切れていたら、失敗にする

端の場合: 最初の呼び出しから入らないとき（履歴が 1 通）は、控えにする物が無いので、理由を出して失敗にする。費用: 字句を数えるのは呼び出しごとに 1 回。やり直しは多くて 1 回。

## 技術
- 場所: `company/local_llm.py` の `BuiltinProvider.complete`（余りの先読みと `finish_reason`）と `planned_context`、`company/loop.py` の `run_loop`（切れた返事と文脈の失敗の扱い）と `_notes`、`company/providers.py` の Turn（切れた印の cut と、読めなかった印の malformed）、`company/runner.py` の `context_for` と `tools_for`
- テスト: `tests/test_context_room.py`（llama.cpp と同じ所で生成を切る偽のエンジン `EdgeEngine` を使う）

## 実装
- 実装した所: 帳簿の B-037（`docs/reports/bugs.md`）。内蔵エンジン（`company/local_llm.py`）、実行の輪（`company/loop.py`）、OpenAI 互換・Anthropic・Gemini（`company/providers.py`、`company/gemini.py`）、長さの上限（`company/runner.py`、`company/context.py`）
- 直す前のコードに、新しい試験を当てた出力（内蔵エンジンと実行の輪の 16 本）: `FAILED (failures=5, errors=13)`。実行の輪は、切れた道具の呼び出しを答えにして完了にしていた: `('done', '```json\n{\n  "name": "read_file",\n  "argu')`
- 直す前のコードに、あとから足した試験を当てた出力（ほかの相手と、道具の一覧の 9 本）: `FAILED (failures=2, errors=10)`
- 直したコードの出力: `python3 -m unittest tests.test_context_room` は `Ran 22 tests in 3.328s` `OK`
- 本物のモデルで回した出力（qwen2.5-coder-3b、文脈 4096、CPU、指示は「会社の状態を 1 行で言うだけでよい」）: 直す前も直したあとも `完了（1 ターン, 0 ツール呼び出し）`、`"usage": {"input": 2078, "output": 278}`、100〜115 秒。モデルが道具を使わずに答えたので、切れる場面は、本物のモデルでは再現していない（再現は、偽のエンジンの試験だけ）
- 本物の字句器で数えた値（同じモデル）: 日本語の文は 1 文字が 0.56〜0.64 字句。文脈 4096 の朝会の最初の呼び出しは 2977 字句（72%）で、長さの見積もり（1 トークンが 2 文字）より多い。この配分の直しは、帳簿の B-050 に分けた
