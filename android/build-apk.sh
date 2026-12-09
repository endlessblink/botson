#!/usr/bin/env bash
# Build the Android app that opens the publishing page, into dashboard/static/botson.apk (served at /static/botson.apk).
# Usage: build-apk.sh https://<dashboard host>/questions
# The signing key is created once in ~/.android, outside the repository. Keep it: updates need the same key,
# and config/question_bank.yaml android_app.sha256 must match it or Chrome shows an address bar in the app.
set -euo pipefail
SITE="${1:?the page address}"
HERE="$(cd "$(dirname "$0")" && pwd)"
KEY="$HOME/.android/botson-release.jks"
PASS="$HOME/.android/botson-release.pass"
if [ ! -f "$KEY" ]; then
  umask 077
  openssl rand -hex 16 > "$PASS"
  keytool -genkeypair -keystore "$KEY" -alias botson -keyalg RSA -keysize 4096 -validity 10000 \
    -storepass:file "$PASS" -keypass:file "$PASS" -dname "CN=Botson" >/dev/null
fi
umask 022
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Android/Sdk}"
cd "$HERE"
./gradlew -q assembleRelease -PsiteUrl="$SITE" -PversionCode="$(( $(date +%s) / 60 ))" -PversionName="1.$(date +%y%m%d.%H%M)"
cp app/build/outputs/apk/release/app-release.apk ../dashboard/static/botson.apk
keytool -list -v -keystore "$KEY" -alias botson -storepass:file "$PASS" | grep "SHA256:"
