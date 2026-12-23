#!/bin/bash
# phonefs APK 构建（在 WSL Ubuntu 里跑：bash /mnt/d/work/phonefs/apk/build.sh）
set -euo pipefail
A=/mnt/d/work/android-tools
JDK=$A/jdk/jdk-17.0.20.1+1/bin
BT=$A/android-14
AJ=$A/platform-29/android-10/android.jar
export PATH=$JDK:$PATH
cd "$(dirname "$0")"
rm -rf build
mkdir -p build/classes
$JDK/javac -source 8 -target 8 -classpath "$AJ:ort_classes.jar" -d build/classes src/com/yu/phonefs/MainActivity.java 2>&1 | grep -v "^warning" || true
$BT/d8 --min-api 23 --lib "$AJ" --output build build/classes/com/yu/phonefs/*.class ort_classes.jar
$BT/aapt2 link -o build/unsigned.apk -I "$AJ" --manifest AndroidManifest.xml --java build/gen
python3 - <<'EOF'
import zipfile
z = zipfile.ZipFile('build/unsigned.apk', 'a')
z.write('build/classes.dex', 'classes.dex')
for f in ('libonnxruntime.so', 'libonnxruntime4j_jni.so'):
    p = 'lib/arm64-v8a/' + f
    z.write(p, p)
z.close()
EOF
$BT/zipalign -f 4 build/unsigned.apk build/aligned.apk
KS="$(dirname "$0")/phonefs.keystore"
if [ ! -f "$KS" ]; then
  $JDK/keytool -genkeypair -keystore "$KS" -storepass android -alias debug -keypass android -dname "CN=phonefs" -keyalg RSA -validity 10000
fi
$BT/apksigner sign --ks "$KS" --ks-pass pass:android --key-pass pass:android --out build/phonefs.apk build/aligned.apk
$BT/apksigner verify build/phonefs.apk
ls -la build/phonefs.apk
