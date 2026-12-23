#!/bin/bash
# build.sh -- release-build the popup and assemble build/Yes-af.app. Installs nothing.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
APP="build/Yes-af.app"
swift build -c release
BIN="$(swift build -c release --show-bin-path)/YesAf"
[[ -x "$BIN" ]] || { echo "[ERROR] build produced no $BIN" >&2; exit 1; }
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
cp "$BIN" "$APP/Contents/MacOS/YesAf"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Yes-af</string>
  <key>CFBundleIdentifier</key><string>io.github.alex-foster-personal.yes-af</string>
  <key>CFBundleExecutable</key><string>YesAf</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
</dict>
</plist>
PLIST
plutil -lint "$APP/Contents/Info.plist" >/dev/null
codesign --force --sign - "$APP"
echo "[OK] built $APP"
