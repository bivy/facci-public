#!/bin/sh
# Build ExecutorIcon.app into the folder given as $1. Needs swiftc (the command line tools). It starts nothing.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
app=${1:?usage: build.sh <folder for ExecutorIcon.app>}/ExecutorIcon.app
rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
swiftc -O -o "$app/Contents/MacOS/ExecutorIcon" "$here/main.swift"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>org.facci.executor-icon</string>
  <key>CFBundleName</key><string>ExecutorIcon</string>
  <key>CFBundleExecutable</key><string>ExecutorIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSUIElement</key><true/>
</dict>
</plist>
PLIST
echo "built $app"
