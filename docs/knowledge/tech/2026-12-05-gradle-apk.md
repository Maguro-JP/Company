# Gradle を使わずに APK を組み、エミュレーターで確かめる

- 日付: 2026-12-05
- 語: android,apk,aapt2,d8,apksigner,emulator,署名

## 情報
- Actions の ubuntu のランナーには Android SDK が入っていて、置き場は `ANDROID_HOME=/usr/local/lib/android/sdk`。build-tools は複数の版、platforms には `android-37.2-beta3` や `android-36-ext19` のような名前も並ぶ。Java の既定は 17。`ubuntu-latest` は 2026 年 11 月から 26.04 を指す（https://raw.githubusercontent.com/actions/runner-images/main/images/ubuntu/Ubuntu2404-Readme.md 、2026-12-05 に読んだ。出所はこの 1 つ）
- エミュレーターは `reactivecircus/android-emulator-runner@v2` で立てる。ubuntu のランナーでは、先に udev の決まりを足して KVM を使えるようにする。`script` に書いた行がエミュレーターの立ち上がったあとに動く（https://raw.githubusercontent.com/ReactiveCircus/android-emulator-runner/main/README.md 、2026-12-05 に読んだ。出所はこの 1 つ）
- 手元（build-tools 35.0.0、platforms android-35、OpenJDK 21）で動かして確かめた: aapt2 → javac → d8 → zip → zipalign → apksigner の順で、Java 1 本と画面 1 枚の APK（約 107 KB）が組め、`apksigner verify` が v2 と v3 で通る
- このセッションからは、リポジトリの Actions の secrets を読むことも書くこともできない（`gh api repos/<owner>/<repo>/actions/secrets` が 403。2026-12-05 に試した）

## 知識
- 外の部品に依存しない小さな Android アプリは、Gradle が無くても SDK の道具だけで組める。Gradle と AGP は版の組み合わせで組めなくなることがあり、wrapper の jar をリポジトリに置くことにもなるので、殻だけのアプリでは使わない方が長持ちする。AndroidX や Kotlin を使うアプリには向かない（依存の解決を自分で書くことになる）
- SDK の版は決め打ちにしない。ランナーの入れ替えで消える。build-tools は一番新しい物、platforms は名前が数字だけの物の一番新しい物を選ぶ（beta や ext を拾わない）
- Android は、入っているアプリと署名の違う APK を上書きで入れない。署名の鍵を版をまたいで保てない間は、(1) アプリを殻にして中身をサーバー側（ここでは PC）に置き、殻をめったに変えない、(2) 公開のとき、殻が前の版と同じなら前の APK をそのまま置き直す、の 2 つで、入れ直しを起こさない
- エミュレーターの中からは、動かしている機械の 127.0.0.1 が 10.0.2.2 に見える。Actions のエミュレーターでは、255.255.255.255 への UDP の呼びかけが動かしている機械に届き、10.0.2.2 から答えが返った（run 47367719179 で見た。届かないと思い込んで番地の欄を待つ手順を書き、1 回落とした）
- 画面を押す確かめは `uiautomator dump` で部品の場所を取り、`input tap` と `input text` で押す。`input text` は ASCII だけで、空白は `%s` と書く

## アルゴリズム
入力: `android/`（AndroidManifest.xml、res、src）と VERSION。出力: 署名済みの `dist/Company.apk` と、殻の中身の要約 `dist/Company.apk.shell`。
1. `aapt2 compile --dir res -o res.zip`
2. `aapt2 link -o base.apk -I android.jar --manifest AndroidManifest.xml --java gen --min-sdk-version 24 --target-sdk-version 34 --version-code N --version-name V res.zip`（N は VERSION の a.b.c から a×10000＋b×100＋c）
3. `javac -source 11 -target 11 -classpath android.jar -d classes`（src と gen の .java）
4. `d8 --release --min-api 24 --lib android.jar --output dex`（classes の .class）
5. `zip base.apk classes.dex` → `zipalign -f -p 4` → `apksigner sign --key key.pk8 --cert cert.pem`
6. 鍵は、環境変数に決まった鍵があればそれ、無ければ openssl でその場に作る（30 年の自己署名）
7. 殻の要約は、android/ のファイルを名前の順に並べた sha256 の一覧の sha256
端の場合: SDK が無ければ止まって理由を言う。費用: 手元で 1 回 10 秒ほど。エミュレーターの確かめは Actions で数分。

## 技術
- 場所: `android/build.sh`（組む）、`android/e2e.py`（エミュレーターで、番地を打つ → 数字でつなぐ → 依頼を積む、を押して確かめる）、`company/phone.py` の `Beacon`（アプリの呼びかけに口の番号を答える）
- テスト: `tests/test_phone.py` の `test_app_finds_the_pc_by_calling_out`、Actions の `.github/workflows/setup.yml` の `android` のジョブ

## 実装
スマホから依頼を出す口（`company/phone.py`）を開くアプリとして `Company.apk` を作り、`setup.yml` の `android` のジョブで組んでエミュレーターで確かめ、`release` のジョブで `Company-Setup.exe` と並べて Release に置く。手元で組んだときの出力:

```
== 道具: /opt/android-sdk/build-tools/35.0.0/ / /opt/android-sdk/platforms/android-35/
== 署名: この場で作った鍵
Verifies
Verified using v2 scheme (APK Signature Scheme v2): true
Verified using v3 scheme (APK Signature Scheme v3): true
-rw-r--r-- 1 root root 107360 Dec  4 15:35 dist/Company.apk
```
