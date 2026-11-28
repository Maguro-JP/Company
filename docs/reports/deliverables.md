# 成果物

1つずつ完成させる。上から順に、状態が完成でない最初の行が「今の成果物」。
完成条件は、動かして確かめられる文で書く。状態は 未着手・進行中・確認待ち・完成 の4つ。

| # | 成果物 | 完成条件 | 状態 | 残り | 更新 |
|---|---|---|---|---|---|
| 1 | 内蔵エンジンのストリーミング表示 | `python -m unittest tests.test_local_llm` の StreamingTest が通り、画面で生成中の枠に文字が流れる | 完成 | マージ済み（#15） | 2026-11-07 |
| 2 | Webhook 通知 | `python -m unittest tests.test_notify` が通り、偽の受け口に run id 入りの JSON が 1 通届く | 完成 | マージ済み（#16） | 2026-11-07 |
| 3 | 停止条件の自動化（テストが落ちた状態でのコミットを止める） | `python -m unittest tests.test_tools` で、テストが落ちるときの `git commit` が拒まれ、通るときは通る | 完成 | マージ済み（#17） | 2026-11-07 |
| 4 | 実モデルでの初回実走の記録 | 実モデルで役職を 1 周回し、data/runs.csv に 1 行と docs/knowledge/tech.md に記録が残る | 完成 | Actions の Windows で内蔵の模型 qwen2.5-0.5b により CEO を 1 周（runs.csv に 1 行）。記録は tech.md | 2026-11-07 |
| 5 | 様々な AI を使える構成 | プリセット 10 件と役職ごとの割り当てが画面に出て、「本当に答えるか確かめる」で偽のサーバーから答えが返る | 完成 | マージ済み（#18） | 2026-11-07 |
| 6 | 役職のキャラクターとアニメーション | 画面の上に役職 6 人が並び、実行中の役職が thinking → working → done の順に動き、吹き出しに文が出る（Chromium で確認） | 完成 | マージ済み（#19） | 2026-11-07 |
| 7 | Windows の Setup.exe と Release | Actions の setup が通り、Windows ランナーで入れてテストとウィンドウが確認され、Releases に v0.1.0 が置かれる | 完成 | v0.1.0 公開済み | 2026-11-07 |
| 8 | キャラクターの絵とアプリのアイコン | ui/characters/ に 6 人の PNG、ui/icon/ に app.ico があり、画面と Setup.exe とショートカットに出る | 完成 | v0.1.1 公開、Windows の写しで確認 | 2026-11-07 |
| 9 | 配布版の置き場を他のアプリにそろえる | Program Files にプログラム、ProgramData\Company に作業場、C:\LLM\gguf に模型が置かれ、Actions の Windows で入れ直しても作業場が残る | 完成 | v0.2.0 公開。Actions の Windows で Program Files・ProgramData・C:\LLM を確認 | 2026-11-07 |
| 10 | アプリ本体の更新（「更新を確かめる」） | 右パネルの「更新を確かめる」が releases/latest と VERSION を比べ、新しい版があれば Setup.exe を updates\ に取って開く。偽の API で確かめる | 完成 | v0.2.0 に入っている | 2026-11-07 |
| 11 | 同じ作者のツールとの連携 | 右パネルに相手の一覧と疎通が出て、MCP の相手の道具を役職の AI が `<相手>__<道具>` で呼べ、AdaptiveAIStudio の設定に Company の /mcp を書ける。偽の MCP と Company 自身の /mcp で経路を通す | 完成 | tests/test_partners.py。本物の NetVision の MCP で list と call を確認（tech.md）。AdaptiveAIStudio は手元に無く未確認 | 2026-11-07 |
| 12 | 配布版が Windows で入れてすぐ動く | Actions の Windows で、入れる→起動→内蔵の模型を取る→1 問答える→CEO を 1 周→data/runs.csv に 1 行、まで緑 | 完成 | setup.yml の run 16 で緑（模型 491 MB を 30 秒で取り、1+1=2、CEO 1 周、runs.csv 1 行）。ユーザーの機械での不動は logs\\app.log で切り分ける | 2026-11-07 |
| 13 | 役職の AI がオーナーの働き方（Ciel のスキル）で動く | 毎回の指示の先頭に CLAUDE.md の決めたこと、lessons の「次から」、work-style ほかのスキルが模型の大きさに合わせて入り、配布版にもスキルが同梱される | 完成 | company/workstyle.py、tests/test_workstyle.py。実モデルでの効き目は未確認 | 2026-11-07 |
| 14 | 会社の形（親会社 → 子会社 → 部門 → 部署 → 課）で管理する | org.yaml の木に課ごとの席と役職が付き、右パネルの「会社の形」に課ごとのつながりが出て、GET/POST /api/org で読める・直せる。無い席・無い役職・二重の席は保存しない | 完成 | company/org.py、tests/test_org.py（5 件）。画面は Chromium の写しで確認 | 2026-11-07 |
| 16 | 子会社ごとの社員 | 子会社 7 社に社員（名前、役割、役職 6 人と同じ描き方のデフォルメのアニメ調の全身の絵）があり、会社の形の子会社の行に並び、/api/staff で取れる | 完成 | 7 人を同じ描き方で描き、写しで確認 | 2026-11-08 |
| 17 | 画面の作り直し（メニュー、画面の切り替え、履歴、成果物、設定、状態の帯） | メニューの帯（ファイル・実行・表示・会社・ヘルプ）、仕事・履歴・成果物・会社・設定の画面、状態の帯があり、履歴は起動し直しても残って 1 件ずつ開ける・消せる。成果物は意思決定の記録・製品の変更・報告・実績を一覧から開ける | 完成 | 各画面の写しで確認。実モデルでの実走は未確認 | 2026-11-08 |
| 18 | 更新で作業場の同梱物が新しくなる | 前の版を入れた作業場に新しい版を重ねると、手を入れていない company.yaml・org.yaml・agents・docs は新しい物に替わり、同梱から消えた物は消え、直した物はそのまま残る。偽の置き場のテストで確かめる | 完成 | tests/test_paths.py の RefreshBundledTest 4 件。Windows の実走では入れ直しの経路を未確認 | 2026-11-09 |
| 19 | 声で指示する（アプリのウィンドウで動く） | 「声で」を押すと Windows の音声認識（System.Speech）がマイクから聞き取り、指示の欄に入り、末尾が「実行」なら実行される。認識器が無いときは理由と代わりの手段が出る。Actions の Windows で認識器の一覧と模擬の認識が返る | 完成 | company/voice.py、/api/voice。マイクの実音は手元に無く未確認 | 2026-11-09 |
| 20 | 大きい模型が動く（機械を見て入る物を勧め、手元のエンジンに任せる） | 設定に機械のメモリ・GPU・内蔵エンジンの版が出て、模型ごとに入る/入らないと理由が付き、14B・32B を取れる。Strata・Ollama・LM Studio・AdaptiveAIStudio が動いていれば一覧に出て「使う」1 回で選べる。読めない模型は理由を数字で言う。偽のエンジンのテストで確かめる | 完成 | company/hardware.py、company/engines.py、tests/test_hardware.py。本物の Strata と GPU 版の内蔵エンジンは手元に無く未確認 | 2026-11-15 |
| 21 | 内蔵エンジンの GPU 版を自動で入れる | NVIDIA の GPU がある Windows では起動時に GPU 版（CUDA 12.4）を裏で取り、次の起動から GPU で動く。読み込めなければ CPU 版に戻り理由が設定に出る。偽の取り先のテストで、取る・置く・別プロセスで先に読み込む・壊れていれば戻る、を確かめる。Actions の Windows で取り先が生きていて大きさが合う | 完成 | company/gpu.py、tests/test_gpu.py（4 件）。本物の GPU での読み込みと速さは手元に GPU が無く未確認 | 2026-11-28 |
| 22 | AtelIer を Designer 系の上に置く | 会社の形で AtelIer が子会社になり、その下に CharacterDesigner・3DDesigner・FashionDesigner・VirtualDesigner・LogoDesigner・EmblemDesigner・StampMaker が子会社として並び、各席が連携の一覧に出る。木の検査が通る | 完成 | org.yaml、company/partners.py、tests/test_org.py。会社の画面の写しで確認 | 2026-11-28 |
| 23 | IDEAMAN を社内の企画部門として採用する | 会社の形で親会社の直下に企画部門（着想課・提案課・情報収集課）があり、着想課の席 ideaman が連携の一覧に出て、MCP の起こし方を自動で探す。CEO の指示に案の受け取りと評価の 1 行がある。木の検査が通る | 完成 | org.yaml、company/partners.py、agents/ceo.md、tests/test_org.py。本物の IDEAMAN の MCP で list と call は未確認（手元に無い） | 2026-11-29 |
| 24 | アイデアと提案を出す機能 | 「案を出す」で 5 件ほどの案が並ぶ。IDEAMAN がつながれば溜まった案を先に、無ければ会社の状態からの提案と材料の掛け合わせの着想。同じ案は二度出ない。👍/👎 で評価し、IDEAMAN の案は評価を返す。「指示にする」で役職への指示の欄に入る | 完成 | company/ideas.py、/api/ideas、tests/test_ideas.py（5 件）。画面の写しで確認。本物の IDEAMAN では未確認 | 2026-11-29 |
| 25 | 社員の絵をそろえ、Live2D のように動かす | 課の作業用エージェント 7 人、社内の部門（検品・セキュリティ・法務）と Designer 系の子会社の一般社員 8 人、新しいクリエイター部門の 6 人（イラスト、アニメーション、3D、作曲、シナリオ、声）に、役職と同じ描き方の絵があり、会社の画面に並ぶ。絵は頭・体・脚を別々に揺らし、頭がマウスの方を向く | 完成 | ui/staff（30 人）、org.yaml、tests/test_org.py。会社の画面の写しで確認。動きは写しでは止まって見える | 2026-11-29 |
| 26 | Designer 系の各社にも作業用エージェントの社員 | AtelIer の下の 7 社（CharacterDesigner、3DDesigner、FashionDesigner、VirtualDesigner、LogoDesigner、EmblemDesigner、StampMaker）の主な課に作業用エージェントがいて、同じ描き方の絵が会社の画面に並び、Live2D のように動く | 完成 | org.yaml、ui/staff（37 人）、tests/test_org.py の AgentStaffTest | 2026-11-29 |
| 27 | 社員が人のように働く一日 | オーナーが押さなくても、勤務時間に出社し、朝会（review）、採用された案、案探し、作る仕事（build）の順に自分で選び、終えたら休憩し、時間で退社する。画面の 🏢 に今の様子が出て、押すと休業と出勤を切り替えられる。test_workday が通る | 作業中 |  |  |
| 28 | タスク管理と、その MCP | 会社の画面のタスク欄でやることを積み、担当と優先度を選べ、終わったら印が付き、消せる。勤務中の社員が優先度の順に拾い、ランが終わったら完了か失敗と結果が付く。MCP の task_list・task_add・task_update・task_remove で同じ帳簿を触れる。test_tasks が通る | 作業中 | | |
| 29 | 外のタスク管理をつなぐ | 会社のタスク欄から Todoist・GitHub Issues・MCP を持つサービスをつなげる。Todoist と GitHub は開いている仕事を二重にせず取り込み、社員が終えたら向こうでも完了にする（GitHub は結果をコメントして閉じる）。MCP のサービスは道具が社員と Company の /mcp に並ぶ。鍵は画面と MCP に出さない。test_task_links が通る | 作業中 | | |
| 30 | 夜勤組 | 日勤が 18 時に退社したあと、夜勤組（builder・cto・ops）が翌朝 9 時まで、夜勤の担当のタスクと、一晩 2 回までの作る仕事を受け持ち、終われば見回りに移る。画面の 🌙 で夜勤のあり・なしを切り替えられる。test_workday が通る | 作業中 | | |
| 31 | アニメーションとキャラクターの ON/OFF | 設定の「詳しい設定」にアニメーションとキャラクターの切り替えがあり、既定はどちらも ON。OFF にすると動きが止まり（動きの数 0）、社員の絵が出なくなり、マウスに付いてくる計算もしない。次に開いても OFF のまま。test_ui_look が通る | 作業中 | | |
| 32 | 夜間の開発・監視・資料の準備・トラブル対応を普通に頼める | タスク欄で種類（開発・資料・調査・トラブル）を選べば担当が決まり、「🌙 夜に回す」で夜勤組に渡せる。監視欄に URL かつないだツールを足すと 5 分おきに見て、落ちたら急ぎのトラブル対応が積まれ、昼でも夜でも休憩中でも先に拾われ、戻れば復旧の確認が積まれる。MCP にも watch_list・watch_add・watch_remove と種類・夜の指定がある。test_monitor と test_tasks が通る | 作業中 | | |
| 33 | ダークモード | 詳しい設定の「見た目」でシステムに合わせる・ダークモード・ライトモードを選べ、既定はシステムに合わせる。選んだものは次に開いても残る。test_ui_look が通る | 作業中 | | |
| 34 | 大きいモデルを動かす載せ方と、速さ・メモリの最適化 | 内蔵エンジンが GGUF の層の数を読み、GPU に全部載るなら全部、載らなければ載る層だけ GPU に置いて残りを CPU（Strata と同じ分け方）、GPU 版では KV を q8_0 に縮めて flash attention を使う。メモリを超える模型も断らずにディスクから読んで動かし、遅いと言う。苦しいときは文脈を 4096 に縮める。15 分使わない模型は手放す。相手の道具の一覧は 2 分使い回す。社員の頭の向きの計算は描き替え 1 回に 1 回。test_hardware が通る | 作業中 | | |
