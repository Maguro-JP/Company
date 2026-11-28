# オーナーのクリエイティブツールのシリーズ（部署の単位で分ける）

オーナーは、同じ決まり（置き場、配布、起動、Ciel のスキル）で作ったツールを一つのシリーズとして育てている。
Company はその一員で、ほかのツールを「相手が得意なこと」に使う。
ここは、部門 → 部署 → 仕事の単位まで分けた台帳。Company は部署ごとに役職（担当の AI）を置き、
仕事の単位ごとに相手のツールの口（MCP の道具）を当てる。1 つの部署が 1 つの口を持つ形にしておくと、
ツールが増えても部署を足すだけで済み、責任の境界がツールの境界と一致する。

public のリポジトリなので、公開しているツールだけを名前で書く。非公開のものは作業場の `data/partners.json` に置く。

## Company の位置づけ

Company はオマケではなく、既製品のソフトやユーザーの自作ツールも AI で動かす製品。自社製品は当たり前に使えるというだけで、抱き合わせにしない。売りは Company にしか無い機能（細かな検品、セキュリティ、法令遵守）。詳しくは [group-strategy.md](group-strategy.md) の 0。

## 共通の決まり（シリーズ全体）

- 置き場: プログラムは `C:\Program Files\<App>`、設定・記録・部品は `C:\ProgramData\<App>`、模型は `C:\LLM`（`gguf\`、`huggingface\`）で共有
- 配布: NSIS の Setup.exe。Linux の Actions で組み、Windows のランナーで入れて起動まで見てから Release に置く。更新はアプリの「更新を確かめる」
- 起動: アプリのウィンドウ（pywebview、Electron、PySide6）。CLI にしない。ショートカットを 1 つ置く
- 連携: ユーザーの設定作業を要らせない。相手が入っていれば置き場を自動で探し、口（HTTP、MCP、ファイル）だけでつなぐ。相手の中身には触らない
- 自動で連結: 各ツールは起動したときに自分の口を共有の登録簿 `%ProgramData%\Maguro\services.json`（1 ファイル。id ごとに name、about、dept、http、mcp、files）に書き、他のツールの口をそこから読む。Company は `company` の項目に `/mcp` を書く。新しいツールはこの決まりに従うだけで、Company の画面と /mcp に自動で現れる
- 作業の決まり: どのリポジトリにも Ciel のスキルと CLAUDE.md が入り、同じ働き方で開発する
- 役割の分担: 各ツールは AI のために作り、同時に人が当たり前に使えるように作る（口と画面の両方が一級。人が使いやすい物は AI も使いやすいので、オーナーが使い勝手を確かめながら作る。人は自分で作りたがるので、ツールは人が作る側に立てる形にする）。Company は AI 特化で、全ツールを MCP で AI から使える唯一の層。Company の `/mcp` を 1 つ繋げば、つながっている子会社の道具が `<相手>__<道具>` で全部出る

## 部門と部署

会社の木そのものは `org.yaml`（親会社 = Company、子会社 = 各ツール、部門 = ツールの機能別、部署・課 = 機能・道具・作業用エージェント）にあり、画面の「会社の形」と `/api/org` がそれを使う。この表は、課に当てる仕事の単位と席の id の一覧。

状態の列は、○ が今ある口、△ が相手はあるが口が無い、空欄がこれから作るもの。
「席の id」は `company/partners.py` の相手の id で、役職の AI から `<席の id>__<道具>` で見える名前になる。

### 経営部門

| 部署 | 仕事の単位 | ツール | 席の id | 状態 |
|---|---|---|---|---|
| 経営 | 何をやらないかを決める、週の一点集中 | Company（CEO） | （自分） | ○ |
| 財務 | 費用の記録、採算 | Company（CFO） | （自分） | ○ |
| 運営 | 実行の記録、ルーティン、判断待ち | Company（Ops） | （自分） | ○ |

### 開発部門

| 部署 | 仕事の単位 | ツール | 席の id | 状態 |
|---|---|---|---|---|
| 設計・実装 | 画面で AI に作業を頼む、作業場で書く | AdaptiveAIStudio | `aas` | ○（HTTP、Company を自動登録） |
| 作法・スキル | 働き方のスキルを作り・配る | Ciel | `ciel` | ○（`.claude/skills` を読む） |
| 製品 | product/ を育てる | Company（Builder、CTO） | （自分） | ○ |
| 品質 | テスト、検品の数字 | Company（run_command） | （自分） | ○ |
| 配布 | Setup.exe、Release、更新 | 各ツールの packaging と updater | — | ○（Company は自分の分だけ） |

### 企画部門（社内。IDEAMAN）

IDEAMAN は子会社ではなく、親会社 Company の中の部署として採用する。アイデア・提案・新しい情報を会社に入れる係で、
裏で考え続けて案を溜め、評価で育つ。口は MCP（`python -m ideaman.mcp_server`）と HTTP（`:8000`、在庫は `/api/stock`）。
CEO は方針に迷ったとき `ideaman__ideaman_receive_idea` で案を受け取り、使った案を `ideaman__ideaman_rate_idea` で評価して返す。

| 課 | 仕事の単位 | 口 | 席の id |
|---|---|---|---|
| 着想課 | 溜めた案を受け取り、評価して育てる | MCP の receive・rate | `ideaman` |
| 提案課 | 取り組んでいるテーマと材料を教える | MCP の register_theme | — |
| 情報収集課 | 新しい情報を採って材料にする | IDEAMAN の harvest、リポジトリの取り込み | — |

### アトリエ部門（AtelIer と Designer 系）

AtelIer は人が使う、AI が使う、AI を使うペイントソフトの本体で、Designer 系のツールはその拡張として載る（各ツールの install.ps1 が `C:\ProgramData\AtelIer\extensions\<名前>` に入れる）。
だから会社の形では AtelIer を上に置き、Designer 系をその下の子会社にする。絵（CharacterDesigner）→ 立体（3DDesigner）→ 動き（映像）→ 声（ボイス）の流れの起点。

| 子会社 | 仕事の単位 | 単独の口 | 席の id | 状態 |
|---|---|---|---|---|
| AtelIer（本体） | 人が描く、言葉で頼んで描く、赤ペンで直す、PSD 書き出し | 画面のみ | `atelier` | 拡張の置き場の中身の数を見る |
| CharacterDesigner | 設定資料、三面図、表情差分、キャラクターファイル | 画面のみ | `characterdesigner` | 描いた絵の置き場を見る |
| 3DDesigner | 輪郭や 4 方向の絵から 3D のメッシュ、OBJ・GLB | HTTP `:8766` | `3ddesigner` | 口があれば疎通を見る |
| FashionDesigner | 服の形を輪郭で作り、3DDesigner に渡す | 画面のみ | `fashiondesigner` | |
| VirtualDesigner | アバター・空間・道具 | HTTP `:8770` | `virtualdesigner` | |
| LogoDesigner | ロゴ、タグライン | 画面のみ | `logodesigner` | |
| EmblemDesigner | 盾・クレスト・バッジの紋章 | HTTP `:8768` | `emblemdesigner` | |
| StampMaker | 認印・丸印・角印 | 画面のみ | `stampmaker` | |

3DDesigner の下には、まだツールの無い席（質感 `texture`、リグ `rig`、モーション `motion`、書き出し `export3d`、レンダリング `render3d`）を予定として置く。

### 映像部門

| 部署 | 仕事の単位 | ツール | 席の id | 状態 |
|---|---|---|---|---|
| 企画・絵コンテ | 台本から絵コンテ | （これから） | `storyboard` | |
| 動画生成 | 絵と文から動画 | （これから） | `video_gen` | |
| 編集 | 切る、つなぐ、テロップ | （これから） | `video_edit` | |
| 字幕・翻訳 | 字幕、多言語 | （これから） | `subtitle` | |
| 書き出し・配信 | 形式、サイズ、配信先 | （これから） | `video_publish` | |

### 音響部門

| 部署 | 仕事の単位 | ツール | 席の id | 状態 |
|---|---|---|---|---|
| 作曲 | 曲の生成、BGM | （これから） | `compose` | |
| 効果音 | SE の生成、当て込み | （これから） | `sfx` | |
| 環境音・集中音 | 眠りと集中の音 | （公開の予定があれば名前を書く） | `ambient` | |
| ミックス・マスタリング | 音量、整音、書き出し | （これから） | `mix` | |

### ボイス部門

| 部署 | 仕事の単位 | ツール | 席の id | 状態 |
|---|---|---|---|---|
| 台本 | 台詞、読み上げ原稿 | Company（CMO が書く） | （自分） | ○ |
| 合成音声 | 文を声にする（TTS） | （これから） | `tts` | |
| 声のキャスト | キャラクターごとの声の管理 | （これから） | `voice_cast` | |
| 吹き替え・字幕合わせ | 動画に声を当てる | （これから） | `dubbing` | |
| 文字起こし | 音声を文に | （これから。手話と文字起こしの試作がある） | `transcribe` | |

### 情報システム部門

| 部署 | 仕事の単位 | ツール | 席の id | 状態 |
|---|---|---|---|---|
| 台帳 | 機器・拠点・保守期限 | NetVision | `netvision` | ○（MCP で list と call を確認） |
| 備品 | 棚卸、周期 | （公開の予定があれば名前を書く） | `inventory` | |
| 脆弱性 | 週 1 回の見回り | Ciel の vuln-watch | — | ○（ルーティン） |

## 席の付け方（新しいツールができたとき）

1. この表の「仕事の単位」に合う行を見つける。無ければ部署を 1 行足す
2. `company/partners.py` の既定に同じ id で席を足す（`planned` を外し、置き場の自動検出と口を書く）
3. 自動検出は Setup.exe の鍵（`HKLM\Software\<App>\InstallDir`）、Program Files、`C:\<App>` の順
4. 役職の AI の指示（agents/*.md）に、その部署の道具を使う場面を 1 行足す
5. 動いた物だけを「状態」に ○ で書く
