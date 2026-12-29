#!/usr/bin/env bash
# Build a local, double-clickable launcher beside the source checkout.
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
APP_PATH="${PROJECT_DIR}/Dual Model Meeting Room.app"
PYTHON_BIN="${DUAL_ROOM_PYTHON_BIN:-${PROJECT_DIR}/.venv/bin/python3}"

if [ -e "$APP_PATH" ]; then
  echo "An app already exists at $APP_PATH. Move it aside before rebuilding." >&2
  exit 1
fi
OUT="$(mktemp -d "${PROJECT_DIR}/.app-build.XXXXXX")"
trap 'rm -rf -- "$OUT"' EXIT
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources"
"$PYTHON_BIN" "$PROJECT_DIR/launcher/generate_icon.py" "$OUT/Contents/Resources/AppIcon.icns"

cat > "$OUT/launcher.c" <<'C'
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(void) {
    char executable[PATH_MAX];
    char resolved[PATH_MAX];
    char script[PATH_MAX];
    uint32_t executable_size = sizeof(executable);
    if (_NSGetExecutablePath(executable, &executable_size) != 0 ||
        realpath(executable, resolved) == NULL) {
        return 1;
    }
    char *last_slash = strrchr(resolved, '/');
    if (last_slash == NULL) {
        return 1;
    }
    *last_slash = '\0';
    int length = snprintf(script, sizeof(script), "%s/../../../launcher/launch_room.sh", resolved);
    if (length < 0 || (size_t)length >= sizeof(script)) {
        return 1;
    }
    execl("/bin/bash", "bash", script, (char *)NULL);
    perror("execl");
    return 1;
}
C
clang -Wall -Wextra -O2 -o "$OUT/Contents/MacOS/DualRoomLauncher" "$OUT/launcher.c"
rm "$OUT/launcher.c"

cat > "$OUT/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDisplayName</key><string>双模会议室</string>
  <key>CFBundleExecutable</key><string>DualRoomLauncher</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundleIdentifier</key><string>org.dualmodelmeetingroom.launcher</string>
  <key>CFBundleName</key><string>Dual Model Meeting Room</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

codesign --force --sign - "$OUT"
mv "$OUT" "$APP_PATH"
echo "Built $APP_PATH"
