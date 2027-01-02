# Company

AIが経営する会社。次に何を作るかをAIが決め、AIが実装し、テストを通してコミットする。
Windows のアプリウィンドウ（またはブラウザ）から操作する。**モデルはアプリに内蔵**で、
他のソフトを入れずに単体で動く。Ollama / LM Studio や Anthropic API に切り替えることもできる。

![UI](docs/ui.png)

## 入れる（Windows）

[Releases](https://github.com/Maguro-JP/Company/releases) の `Company-Setup.exe` を実行する。
デスクトップとスタートメニューの「Company」で開く。置き場は自作の AdaptiveAIStudio・AtelIer と同じ並び。

| 置き場 | 中身 | 更新のとき |
|---|---|---|
| `C:\Program Files\Company\` | プログラム（company、ui、同梱の Python、app.py） | 丸ごと置き換える。書き換えない |
| `C:\ProgramData\Company\` | 作業場（company.yaml、agents、product、docs、data）。AI がここを書き換え、git のリポジトリとして履歴を持つ | 残す。新しい版で増えたファイルを足し、手を入れていない同梱物（会社の形、役職の指示など）は新しい版に替える。直した物と自分で作った物は触らず、消した同梱物は戻さない（`company.yaml` だけは戻す。`company/migrate.py`、配った版の表は `company/known_bundled.txt`） |
| `C:\LLM\gguf\` | 言葉の模型。自作のアプリどうしで共有する | 残す。アンインストールでも消さない |

作業場を ProgramData に置くのは、利用者名が全角だと AppData の道で llama.cpp が模型を開けないため。
環境変数 `COMPANY_HOME` で作業場を、`LLM_HOME` で模型の置き場を移せる（`company/paths.py`）。
更新は「設定」の「このアプリ」の「更新を確かめる」から。新しい版の Setup.exe を取って開き、案内に沿って入れる（`company/updater.py`）。
入れ方・置き場・更新・前の版からの移行は [docs/help/install.md](docs/help/install.md)。
前の版（利用者ごとに入れていた v0.1.x）があれば、Setup.exe が作業場と記録と模型を新しい置き場へ移してから前の版を消す。

Setup.exe は `packaging/company/build.sh` で組み、`.github/workflows/setup.yml` が main への push のたびに
Linux で組んで Windows のランナーに入れ、テストとウィンドウが開くことを見てから Release に置く。

## スマホから依頼する（Android）

[Releases](https://github.com/Maguro-JP/Company/releases) の `Company.apk` をスマホに入れる。
PC の Company の「会社」の画面で「📱 スマホをつなぐ」を押し、同じ Wi-Fi のスマホでアプリを開くと、アプリが PC を見つける。
PC の画面に出た 6 桁の数字を 1 回入れると、スマホから依頼（種類・優先度・夜に回す）を積めて、進み具合と結果が見える。
アプリを入れずに、スマホのブラウザで PC の画面に出た番地を開いても同じことができる。

スマホに開く口は、ボタンを押したときだけ家の中のネットワークに開く。
開けたままアプリを起動し直すと、つないだスマホがあるときはまた開く。「閉じる」を押すか、つないだスマホを忘れると、次の起動では開かない。
スマホからできるのは依頼を積むことと進み具合を見ることだけで、
設定・鍵・道具には届かない（`company/phone.py`）。アプリは PC のページを開くだけの殻で、家の中の番地にしかつながない（`android/`）。
`android/build.sh` が Gradle を使わずに SDK の道具で組み、`setup.yml` の `android` のジョブがエミュレーターに入れて、
つないで依頼を 1 件積むところまで見てから Release に置く（`android/e2e.py`）。

## 開発で起動する（Windows）

```
run.bat
```

初回は `.venv` を作って依存を入れる。以後はウィンドウが開くだけ。
ブラウザで開きたい場合は `run.bat --browser`。NVIDIA GPU で動かすなら `run-gpu.bat`。

要件: Python 3.11 以上。アプリウィンドウは Edge WebView2 を使う（Windows 10/11 には通常入っている）。

### 内蔵モデル（既定）

「設定」の「AI とモデル」の一覧から「取得」を押すとアプリ内にダウンロードされ、以後はオフラインで動く。
推論は同梱の llama.cpp が行うので、Ollama などの別ソフトは要らない。

| モデル | サイズ | 目安 |
|---|---|---|
| Qwen2.5 Coder 32B | 19.9 GB | 最高の質。メモリ 24GB 以上か GPU 24GB |
| Qwen2.5 Coder 14B | 9.0 GB | 高い質。メモリ 12GB 以上 |
| Qwen2.5 Coder 7B | 4.7 GB | 推奨。メモリ 8GB 以上。CPU だと 1 ターン数十秒 |
| Qwen2.5 Coder 3B | 2.1 GB | 軽量。メモリ 4GB 以上 |
| Qwen2.5 Coder 1.5B | 1.1 GB | 最軽量。判断は粗い |
| Qwen2.5 0.5B | 0.5 GB | 動作確認用。実用には弱い |

設定の「この機械」にメモリと GPU と内蔵エンジンの版（CPU か GPU）が出て、各模型に「入る / 入らない」と理由が付く（`company/hardware.py`）。入らない大きい模型は、手元で動いているエンジン（Strata、Ollama、LM Studio、AdaptiveAIStudio）を Company が見つけて「使う」1 回で選べる（`company/engines.py`）。Strata のように GPU と CPU に分けて動かすエンジンなら、内蔵エンジンに入らない模型も動く。

NVIDIA の GPU がある機械では、内蔵エンジンの GPU 版（CUDA 12.4、約 840 MB）を起動時に裏で取り、次の起動から GPU で動かす。ボタンも設定も要らない。置き場は模型と同じ共有の場所（`C:\LLM\engines`）で、読み込めなければ CPU 版に戻る（`company/gpu.py`）。

`data/models/` に自分で置いた `.gguf` も一覧に出る。
ダウンロードは途中で切れても、もう一度「取得」を押すと続きから再開する。

### 会社の形（親会社 → 子会社 → 部門 → 部署 → 課）

`org.yaml` に会社の木を書く。親会社は Company（AI の役職が経営）、子会社はオーナーの各ツール、部門はツールの機能別、その下が機能・道具・作業用エージェント。課にツールの席（`seats`。`company/partners.py` の id）、役職（`roles`。agents の名前）、相手側の担当（`agents`）が付き、
「会社」の画面の「会社の形」に、課ごとのつながり（緑）と予定（○）が出る。`GET /api/org` で木とつながりを、`POST /api/org` で木の置き換えを行う
（無い席、無い役職、二重の席は保存しない）。ツールが増えたら課を 1 行足し、`partners.py` の席の `planned` を外すだけでつながる。
部門と課の一覧は [docs/knowledge/creative-series.md](docs/knowledge/creative-series.md)。

子会社ごとの社員は `ui/staff/<会社の id>/<社員の id>.png`（役職 6 人と同じ描き方のデフォルメのアニメ調の絵）と `ui/staff/staff.json`。会社の形の子会社の行に並び、`/api/staff` で一覧が取れる。

### 同じ作者のツールと連携する

Company はオマケではない。既製品のソフトやユーザーの自作ツールも、MCP・HTTP・ファイルの口があれば 作業場の data の中の `partners.json` に書くだけで子会社として AI から使える。自社製品は当たり前に使えるというだけで、抱き合わせにしない。売りは Company にしか無い機能（検品、セキュリティ、法令遵守。会社の形の親会社直下の 3 部門）。
各ツールは AI のために作り、同時に人が当たり前に使えるように作る（口と画面の両方が一級。人が使いやすい物は AI も使いやすい）。Company は AI 特化の層で、Company の `/mcp` を 1 つ繋ぐと、つながっている全ツールの道具が `<相手>__<道具>` で出る（AI 側はツールごとの設定を持たない）。
「会社」の画面の「連携しているツール」に、同じ作者のツールが並ぶ（`company/partners.py`）。
緑はつながっていて、MCP の口を持つ相手の道具は役職の AI がそのまま使える（名前は `<相手>__<道具>`。例: `netvision__list_devices`）。
相手の中身には触らず、相手が公開している口だけを使う。境界で責任を分け、台帳は NetVision、絵は AtelIer と Designer 系（CharacterDesigner ほか）、
画面での AI 作業は AdaptiveAIStudio、スキルは Ciel に任せる。

| 相手 | 口 | Company からできること |
|---|---|---|
| AdaptiveAIStudio | HTTP（`:4174`）、MCP の登録先 | 入っていれば起動のたびに向こうの `aas.config.json` に `/mcp` を自動で書き、向こうから会社を動かせる。プロバイダに選べば、役職の仕事を向こうに頼む |
| NetVision | HTTP（`:8000`）、MCP（配布版の `NetVision-mcp.bat`、開発中は `python -m app.mcp_server`） | 機器・拠点・保守期限を役職の AI が `netvision__device_summary` などで引く（本物の MCP で list と call を確認。docs/knowledge/tech.md）。置き場は Setup.exe の鍵、`C:\NetVision`、Program Files から自動で探す |
| IDEAMAN（社内の企画部門） | MCP（`python -m ideaman.mcp_server`、置き場は clone を自動で探す）、HTTP（`:8000`） | 溜めたアイデアを役職の AI が `ideaman__ideaman_receive_idea` で受け取り、評価を返して育てる |
| AtelIer | `ProgramData\AtelIer\extensions` | 入っている拡張（Designer 系）の数を見る。会社の形では Designer 系の上に置く |
| CharacterDesigner（AtelIer の拡張） | ピクチャ\CharacterDesigner | 描いた絵の数を見る |
| 3DDesigner・VirtualDesigner・EmblemDesigner（AtelIer の拡張） | HTTP `:8766`・`:8770`・`:8768` | 起動していれば疎通を見る |
| Ciel | `.claude/skills` | 入っているスキルの数を見る |
| 部署の席（予定） | 席だけ | アトリエ（AtelIer と Designer 系）・映像・音響・ボイス・情報システムの部署ごとの席。ツールができたら口を足す（docs/knowledge/creative-series.md） |

「会社」の画面の「アイデアと提案」（仕事の画面の「💡 案」、メニューの「会社」→「アイデアと提案を出す」）で、企画部門が案を出す。IDEAMAN がつながっていれば溜まった案を受け取り、無ければ会社の状態（予定のままの席、答えの無い判断待ち、止まった実行）から次の一手を提案し、会社の材料を掛け合わせて着想を出す。👍 / 👎 で評価し（IDEAMAN の案は評価を返して育てる）、「指示にする」で役職への指示の欄に入る（`company/ideas.py`、`/api/ideas`）。

自社のツールは共有の登録簿（Windows は `%ProgramData%\Maguro\services.json`、環境変数 `MAGURO_SERVICES` で移せる）に起動時に自分の口を書き、Company はそこから他のツールを読む。Company 自身も `company` として `/mcp` を書く。この決まりに従うツールは、設定なしで Company の画面と /mcp に現れる。
置き場が違うとき、非公開のツールを足すときは、作業場の data の中の `partners.json` に `{"id", "name", "about", "http", "mcp", "files"}` の形で書く
（`POST /api/partners` でも書ける）。public のリポジトリなので、非公開のツールの名前はコードに書かない。

### AdaptiveAIStudio と連携する

[AdaptiveAIStudio](https://github.com/Maguro-JP/AdaptiveAIStudio) と、どちらからでも動かせる。
AAS 側の設定に `{ "mcp": { "servers": { "company": { "url": "http://127.0.0.1:8765/mcp" } } } }` を足せば、
AAS の画面から会社の役職を起こせる。逆に、会社のプロバイダを「AdaptiveAIStudio」にすれば、
会社の役職が AAS の本体（モデル・作業担当・作業場）に仕事を頼む。手順と確かめた内容は [docs/adaptiveaistudio.md](docs/adaptiveaistudio.md)。

### Google AI Studio（Gemini）と連携する

両方向で使える。

**アプリから AI Studio のモデルを使う。** 「設定」でプロバイダを「Google AI Studio（Gemini）」にし、
[aistudio.google.com/apikey](https://aistudio.google.com/apikey) で発行したキーを入れる（環境変数 `GEMINI_API_KEY` でも可）。
「↻」でモデル一覧が出る。Gemini のネイティブ function calling で会社のツールを呼ぶ。

**AI Studio 側から会社を動かす。** アプリを起動したまま、別のターミナルで:

```
python -m company.gemini_bridge
> build を回して
> 進捗は？
```

Gemini には会社の操作関数（`start_cycle` / `start_role` / `get_run` / `read_file` など）だけを渡し、
実際の処理は起動中のアプリに中継する。画面から動かしてもブリッジから動かしても、同じ履歴に載る。

自分で Gemini アプリを作る場合は、`GET /api/gemini/functions` が返す関数定義をそのまま `tools` に渡し、
返ってきた `functionCall` を `POST /api/gemini/call` に中継すれば同じことができる。

### ほかの AI を使う

「設定」のプロバイダは、内蔵・AdaptiveAIStudio・Google AI Studio・Anthropic のほかに、OpenAI 互換の口を持つサービスを一覧で選べる。
鍵は「設定」に入れるか、環境変数に置く（画面には「鍵あり」と出る。値は画面に出ない）。

| プロバイダ | 環境変数 | 備考 |
|---|---|---|
| OpenAI | `OPENAI_API_KEY` | |
| OpenRouter | `OPENROUTER_API_KEY` | 1 つの鍵で多数のモデル |
| Groq | `GROQ_API_KEY` | |
| DeepSeek | `DEEPSEEK_API_KEY` | |
| xAI（Grok） | `XAI_API_KEY` | |
| Mistral | `MISTRAL_API_KEY` | |
| Together AI | `TOGETHER_API_KEY` | |
| Perplexity | `PERPLEXITY_API_KEY` | |
| Ollama / LM Studio | 不要 | 手元で起動しておく |
| OpenAI 互換（URL を自分で書く） | 任意 | vLLM、llama-server、社内のプロキシなど |

一覧に無いサービスは `company/providers.py` の `PRESETS` に 1 行足すだけで画面に出る。

設定が合っているかは、モデルの下の「本当に答えるか確かめる」で見る。選んだ AI に `1+1=` を 1 問送り、
答えと秒数を出す。失敗したときは、鍵の拒否・利用制限・残高切れ・モデル無し・接続不可のどれかを人の言葉で出す。

### 役職ごとに別の AI を使う

「設定」の「役職ごとの AI」で、役職ごとにプロバイダとモデルを選べる。空なら全体の設定に従う。
例えば CEO だけ Anthropic、実装担当は内蔵モデル、という分け方ができる。実行の実績（data/runs.csv）には役職ごとに実際に使ったプロバイダとモデルが残る。

## 画面の使い方

上の帯がメニュー（ファイル、実行、表示、会社、ヘルプ）、その下が画面の切り替え、一番下が状態の帯。

| 画面 | 何ができるか |
|---|---|
| 仕事 | 左でサイクルか役職を選び、指示を書いて（または「声で」話して）実行する。声は Windows に入っている音声認識（System.Speech、オフライン）で聞き取る（`company/voice.py`）。役職のキャラクターが机で働く様子と、出来事の流れが出る |
| 履歴 | これまでの実行（起動し直しても残る）。日時・対象・結果・ターン・トークンの一覧から 1 件を開き、出来事を読む。要らない記録は消せる |
| 成果物 | 意思決定の記録（data/decisions）、製品の変更（git log）、報告（docs/reports）、実績（data/runs.csv）を一覧から開く |
| 会社 | 会社の形（親会社 → 子会社 → 部門 → 部署 → 課）と社員、連携しているツール、この会社の設定。社員の絵は頭・体・脚を別々に揺らして Live2D のように動き、頭がマウスの方を向く |
| 設定 | AI とモデル、詳しい設定、役職ごとの AI、通知、このアプリ（版と更新） |

Ctrl+1〜5 で画面を切り替え、Ctrl+Enter で実行、Esc で停止、Ctrl+, で設定。

## 作っているもの

`product/` は会社が作る製品の置き場で、最初は空。何を作るかは CEO が「会社の形」の子会社と
[docs/knowledge/group-strategy.md](docs/knowledge/group-strategy.md) を見て決め、実装担当が `product/tests/` のテストを通してからコミットする。
見本の製品は置かない（置いていた偽の製品は消した）。

## 会社の仕組み

```
company.yaml         前提と権限。autonomy のフラグが唯一の制御点
agents/*.md          役職ごとの判断基準（ceo / builder / cto / cmo / cfo / ops）
company/providers.py LLM抽象層。内蔵 / OpenAI 互換（プリセット 10 件） / Gemini / Anthropic / AAS を同じ形で扱う
company/local_llm.py 内蔵エンジン。llama.cpp で GGUF を動かす。カタログとダウンロードもここ
company/controls.py  外から会社を操作する関数（1つの表）。Gemini も MCP もここを呼ぶ
company/mcp_http.py  MCP（Streamable HTTP）の口。AdaptiveAIStudio がここに繋ぐ
company/aas.py       AdaptiveAIStudio をモデルとして使うプロバイダ
company/gemini.py    Google AI Studio 連携。Gemini プロバイダと、Gemini 側に渡す会社の関数定義
company/gemini_bridge.py  Gemini と会話して会社を操作するブリッジ
company/tools.py     エージェントのツール。read_file / write_file / edit_file / list_files / run_command
company/loop.py      ツール呼び出しループ。プロバイダ非依存
company/runner.py    サイクルの組み立て、設定の永続化、実行中ランの管理
company/notify.py    ランの終わりを Webhook（Slack / Discord）に1通知らせる
company/server.py    HTTP API と SSE（UIが使う）
app.py               起動。pywebview でウィンドウ、--browser でブラウザ
ui/index.html        画面。依存なしの単一ファイル。キャラクターの動き（CSS）もここ
ui/characters/       役職のキャラクターの絵（PNG、背景は透明）。無い役職は index.html の SVG の姿に落ちる
ui/icon/             アプリのアイコン（app.ico はショートカットと Setup.exe、app-256.png はウィンドウ、app-64.png は画面のタブ）
company/paths.py     置き場（プログラム・作業場・模型）を 1 か所で決める
tools/known_bundled.py  配った同梱物のハッシュの表を作る（コミットの前に 1 回）
company/migrate.py   配布版の作業場を整える。最初の起動と更新、前の版からの移行
company/updater.py   アプリ本体の更新。releases/latest と VERSION を比べ、Setup.exe を取って開く
company/partners.py  同じ作者のツールとの連携。疎通、MCP の呼び手、役職の道具への橋、AdaptiveAIStudio への登録
company/org.py       会社の形（親会社 → 子会社 → 部門 → 部署 → 課）。org.yaml を読み、席と役職を検証し、画面用に数を乗せる
docs/help/install.md 入れる・置き場・更新・前の版から・消す
CHANGELOG.md         版ごとの変更履歴
docs/knowledge/learning/user-tools.md  オーナーが作った道具の表（公開分。何か・起こし方・口・置き場）。参考にするとき・呼ぶときはここから
android/             スマホ用の殻（Company.apk）。build.sh が組み、e2e.py がエミュレーターで確かめる
packaging/company/   Setup.exe の組み方（build.sh、installer.nsi）。VERSION が版
product/             プロダクト本体
data/decisions/      review サイクルの記録
data/runs.csv        役職ごとの実行の実績（ターン・トークン・終了理由）。review の共有コンテキストに直近分が載る
```

実装系の役職（builder / cto / cmo）だけ `write_file`・`edit_file`・`run_command` を持つ。確認系（ceo / cfo / ops）は
読み取りの道具のみ。報告と実行が同じ権限だと、自分の作業を自分で承認する構造になるため。

ツールは全てリポジトリ内に閉じる。外のパスを指定するとエラーが返り、モデルはそれを見て別の手を打つ。
`git commit` は道具の側でテストを先に走らせ、落ちていればコミットしない（憲章 4 節をお願いではなく仕組みで守る）。

## 設計上の判断

**単体で動くことを既定にする。** 推論エンジン（llama.cpp）を同梱し、モデルはアプリ内から
ダウンロードする。「別ソフトを入れて起動しておく」という前提を置かない。

**ツール呼び出しをモデルのテンプレートに頼らない。** 内蔵エンジンでは、ツールの書式を
プロンプトで指定して自前で解釈する。GGUF ごとに異なるチャットテンプレートの function calling
対応に左右されないため。小さいモデルが書式を落とすので、例を1つ見せている。

**ループはプロバイダ非依存。** 内蔵も外部サーバーも Gemini も Anthropic も同じループを通る。
モデルを切り替えても挙動は変わらない。

**外から操作できることは1つの表で決める。** Gemini（`/api/gemini/call`）も AdaptiveAIStudio（`/mcp`）も
`company/controls.py` の同じ関数を呼ぶ。入口ごとに別の操作ができると、どこから何が起きたか追えなくなる。
画面・ブリッジ・外部のどれで始めても、同じ runner を叩くので履歴と状態は共有される。

**権限は設定ファイルに集約する。** `autonomy` の各フラグは共有コンテキストに埋め込まれ、
「true のものは確認を取らずに実行してください」と指示される。

**「禁止」と「手段が無い」を分ける。** 支払いや登記は、AIが遠慮しているのではなく実行手段が
存在しない（`blocked_on_owner`）。混ぜると、エージェントが本来できることまで自粛する。

**幻覚を経営判断の土台に入れない。** 会社の状態は `company/context.py` が組み立てたブロック
として渡し、そこに無い事実は「不明」と書かせる。

## テスト

```bash
python -m unittest discover -s tests -t .          # 会社の仕組み。data/models に 0.5B があれば実推論も走る
cd product && python -m unittest discover -s tests  # プロダクト
```

## 未着手

- Windows 実機での起動確認（Actions の Windows ランナーでは見る。手元の機械はオーナー作業）
- 停止条件の自動化（憲章 4 節）

会社の憲章（役職の AI が守る決まりと止まる条件）は [docs/charter.md](docs/charter.md)。
