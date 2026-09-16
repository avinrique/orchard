#!/bin/bash
# Rebuild DiskScope.app. Needs the build venv:
#   /opt/homebrew/opt/python@3.13/bin/python3.13 -m venv .build-venv
#   .build-venv/bin/pip install pywebview pyinstaller
set -e
cd "$(dirname "$0")"

# Icon: render the SVG at 1024 and fold it into an .icns.
if [ ! -f build/icon.icns ] || [ build/icon.html -nt build/icon.icns ]; then
  CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
  "$CHROME" --headless=new --disable-gpu --default-background-color=00000000 \
    --hide-scrollbars --window-size=1024,1024 \
    --screenshot=build/icon-1024.png "file://$PWD/build/icon.html" >/dev/null 2>&1
  rm -rf build/icon.iconset && mkdir -p build/icon.iconset
  for sz in 16 32 64 128 256 512; do
    sips -z $sz $sz build/icon-1024.png --out "build/icon.iconset/icon_${sz}x${sz}.png" >/dev/null
    sips -z $((sz*2)) $((sz*2)) build/icon-1024.png --out "build/icon.iconset/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  cp build/icon-1024.png build/icon.iconset/icon_512x512@2x.png
  iconutil -c icns build/icon.iconset -o build/icon.icns
fi

.build-venv/bin/pyinstaller --noconfirm --clean --windowed \
  --name DiskScope \
  --icon "$PWD/build/icon.icns" \
  --osx-bundle-identifier "${BUNDLE_ID:-io.github.orchard.diskscope}" \
  --hidden-import webview.platforms.cocoa \
  --exclude-module tkinter --exclude-module matplotlib --exclude-module numpy \
  --distpath dist --workpath build/work --specpath build \
  "$PWD/app.py"

# Ad-hoc signature so Gatekeeper lets it open locally.
codesign --force --deep --sign - dist/DiskScope.app
echo "built: $(du -sh dist/DiskScope.app | cut -f1)  dist/DiskScope.app"
