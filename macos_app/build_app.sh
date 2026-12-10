#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
APP_NAME="MediaInsight"
BUNDLE_ID="com.local.media-insight.app"
APP_DIR="/Applications/${APP_NAME}.app"
CONTENTS_DIR="${APP_DIR}/Contents"
MACOS_DIR="${CONTENTS_DIR}/MacOS"
RESOURCES_DIR="${CONTENTS_DIR}/Resources"

mkdir -p "${MACOS_DIR}" "${RESOURCES_DIR}"

echo "1. 编译 ${APP_NAME} (Swift arm64)..."
swiftc -O -swift-version 5 -framework Cocoa \
  "${SCRIPT_DIR}/main.swift" \
  -o "${MACOS_DIR}/${APP_NAME}"

echo "2. 生成应用图标 AppIcon.icns..."
ICONSET_DIR="$(mktemp -d)/AppIcon.iconset"
mkdir -p "${ICONSET_DIR}"
swift - "${ICONSET_DIR}/icon_512x512@2x.png" <<'SWIFT'
import Cocoa
let outPath = CommandLine.arguments[1]
let size = NSSize(width: 1024, height: 1024)
let img = NSImage(size: size)
img.lockFocus()
NSColor(calibratedRed: 0.06, green: 0.09, blue: 0.16, alpha: 1).setFill()
NSBezierPath(roundedRect: NSRect(origin: .zero, size: size), xRadius: 224, yRadius: 224).fill()
let tvRect = NSRect(x: 176, y: 260, width: 672, height: 496)
let tvPath = NSBezierPath(roundedRect: tvRect, xRadius: 112, yRadius: 112)
tvPath.lineWidth = 64
NSColor(calibratedRed: 0.22, green: 0.74, blue: 0.97, alpha: 1).setStroke()
tvPath.stroke()
let ant = NSBezierPath()
ant.lineWidth = 64
ant.lineCapStyle = .round
ant.move(to: NSPoint(x: 352, y: 864)); ant.line(to: NSPoint(x: 448, y: 756))
ant.move(to: NSPoint(x: 672, y: 864)); ant.line(to: NSPoint(x: 576, y: 756))
ant.stroke()
let play = NSBezierPath()
play.move(to: NSPoint(x: 432, y: 612))
play.line(to: NSPoint(x: 640, y: 508))
play.line(to: NSPoint(x: 432, y: 404))
play.close()
NSColor(calibratedRed: 0.98, green: 0.45, blue: 0.60, alpha: 1).setFill()
play.fill()
img.unlockFocus()
if let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
   let png = rep.representation(using: .png, properties: [:]) {
    try? png.write(to: URL(fileURLWithPath: outPath))
}
SWIFT
for sz in 16 32 128 256 512; do
  sips -z "${sz}" "${sz}" "${ICONSET_DIR}/icon_512x512@2x.png" --out "${ICONSET_DIR}/icon_${sz}x${sz}.png" >/dev/null
  sips -z "$((sz*2))" "$((sz*2))" "${ICONSET_DIR}/icon_512x512@2x.png" --out "${ICONSET_DIR}/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "${ICONSET_DIR}" -o "${RESOURCES_DIR}/AppIcon.icns"
rm -rf "$(dirname "${ICONSET_DIR}")"

echo "3. 写入 Info.plist..."
cat > "${CONTENTS_DIR}/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>${APP_NAME}</string>
  <key>CFBundleIdentifier</key><string>${BUNDLE_ID}</string>
  <key>CFBundleName</key><string>${APP_NAME}</string>
  <key>CFBundleDisplayName</key><string>${APP_NAME}</string>
  <key>CFBundleVersion</key><string>2</string>
  <key>CFBundleShortVersionString</key><string>0.2.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>MediaInsightProjectDir</key><string>${PROJECT_DIR}</string>
</dict>
</plist>
EOF

echo "4. 绑定签名 (Info.plist + Bundle ID)..."
codesign --force --deep --sign - --identifier "${BUNDLE_ID}" "${APP_DIR}"

echo "构建完成: ${APP_DIR}"
