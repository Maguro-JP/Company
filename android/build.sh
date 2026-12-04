#!/bin/sh
# Company の Android アプリ（スマホ用の殻）を組む。
#
#   sh android/build.sh        dist/Company.apk と dist/Company.apk.shell（殻の中身の要約）を作る
#
# Gradle を使わず、Android SDK の道具（aapt2、d8、zipalign、apksigner）をそのまま呼ぶ。
# 殻は Java 1 本と画面 1 枚で、外の部品に依存しない。Gradle と AGP の版の組み合わせで組めなくなるのを避ける。
#
# 署名: ANDROID_SIGN_KEY_B64（PKCS#8 DER の秘密鍵）と ANDROID_SIGN_CERT_B64（X.509 PEM の証明書）があればそれで署名する。
# 無ければ、その場で作った鍵で署名する（入れて動くが、次に殻を変えた版は上書きで入らず、入れ直しになる）。
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
OUT="$ROOT/dist"
SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
[ -n "$SDK" ] && [ -d "$SDK" ] || { echo "Android SDK が無い（ANDROID_HOME）" >&2; exit 1; }
# 版は決め打ちにしない（ランナーの入れ替えで消える）。数字だけの platform の一番新しい物を使う（beta や ext は使わない）
BT="$(ls -d "$SDK"/build-tools/*/ 2>/dev/null | sort -V | tail -1)"
PLATFORM="$(ls -d "$SDK"/platforms/android-*/ 2>/dev/null | grep -E '/android-[0-9]+/$' | sort -V | tail -1)"
[ -n "$BT" ] && [ -n "$PLATFORM" ] || { echo "build-tools か platforms が無い: $SDK" >&2; exit 1; }
JAR="${PLATFORM}android.jar"
VERSION="$(cat "$ROOT/VERSION")"
CODE="$(echo "$VERSION" | awk -F. '{print $1 * 10000 + $2 * 100 + $3}')"
W="$(mktemp -d)"
trap 'rm -rf "$W"' EXIT
mkdir -p "$OUT" "$W/gen" "$W/classes" "$W/dex"

echo "== 道具: ${BT} / ${PLATFORM}"
"${BT}aapt2" compile --dir "$HERE/res" -o "$W/res.zip"
"${BT}aapt2" link -o "$W/base.apk" -I "$JAR" --manifest "$HERE/AndroidManifest.xml" --java "$W/gen" \
  --min-sdk-version 24 --target-sdk-version 34 --version-code "$CODE" --version-name "$VERSION" "$W/res.zip"
# shellcheck disable=SC2046
javac -encoding UTF-8 -source 11 -target 11 -Xlint:-options -classpath "$JAR" -d "$W/classes" \
  $(find "$HERE/src" "$W/gen" -name '*.java')
# shellcheck disable=SC2046
"${BT}d8" --release --min-api 24 --lib "$JAR" --output "$W/dex" $(find "$W/classes" -name '*.class')
(cd "$W/dex" && zip -q -X "$W/base.apk" classes.dex)
"${BT}zipalign" -f -p 4 "$W/base.apk" "$W/aligned.apk"

if [ -n "${ANDROID_SIGN_KEY_B64:-}" ] && [ -n "${ANDROID_SIGN_CERT_B64:-}" ]; then
  echo "== 署名: 決まった鍵"
  printf '%s' "$ANDROID_SIGN_KEY_B64" | base64 -d > "$W/key.pk8"
  printf '%s' "$ANDROID_SIGN_CERT_B64" | base64 -d > "$W/cert.pem"
  echo stable > "$OUT/Company.apk.key"
else
  echo "== 署名: この場で作った鍵"
  openssl req -x509 -newkey rsa:2048 -nodes -days 10950 -subj "/CN=Company" -keyout "$W/key.pem" -out "$W/cert.pem" 2>/dev/null
  openssl pkcs8 -topk8 -inform PEM -outform DER -nocrypt -in "$W/key.pem" -out "$W/key.pk8"
  echo ephemeral > "$OUT/Company.apk.key"
fi
"${BT}apksigner" sign --key "$W/key.pk8" --cert "$W/cert.pem" --out "$OUT/Company.apk" "$W/aligned.apk"
rm -f "$OUT/Company.apk.idsig"
"${BT}apksigner" verify --verbose "$OUT/Company.apk" | head -6

# 殻の中身の要約。公開のとき、前の版と同じ殻なら前の APK をそのまま使う（署名を変えず、上書きで入るようにするため）
(cd "$HERE" && find AndroidManifest.xml build.sh src res -type f | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -d' ' -f1) > "$OUT/Company.apk.shell"
ls -l "$OUT/Company.apk"
echo "殻: $(cat "$OUT/Company.apk.shell")"
