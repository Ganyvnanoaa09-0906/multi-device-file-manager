#!/bin/bash
# 验证构建出来的 APK 签名
A=/mnt/d/work/android-tools
JDK=$A/jdk/jdk-17.0.20.1+1/bin
BT=$A/android-14
export PATH=$JDK:$PATH
cd "$(dirname "$0")"
$BT/apksigner verify --verbose build/phonefs.apk
echo rc=$?
