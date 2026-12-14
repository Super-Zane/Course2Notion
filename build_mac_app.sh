#!/usr/bin/env zsh
# Builds a 100% self-contained, relocatable macOS GUI App: 德语B1课程转录.app
# Bundles Python source + prompts + .venv inside Contents/Resources/app/
# No external project files required once built!
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_NAME="德语B1课程转录.app"
OUT_DIR="${1:-$PROJECT_DIR}"
APP_PATH="$OUT_DIR/$APP_NAME"
ICON_ICNS="$PROJECT_DIR/assets/AppIcon.icns"
BUILD_TMP="$PROJECT_DIR/work/_build_app"

mkdir -p "$BUILD_TMP" "$OUT_DIR"
rm -rf "$APP_PATH"
mkdir -p "$APP_PATH/Contents/MacOS"
mkdir -p "$APP_PATH/Contents/Resources/app"

# 1. Copy clean application source into bundle
for pyfile in main.py gui_app.py config.py utils.py icloud_locator.py doc_parser.py media_processor.py ear_transcriber.py eye_analyzer.py exporter.py; do
  if [[ -f "$PROJECT_DIR/$pyfile" ]]; then
    cp "$PROJECT_DIR/$pyfile" "$APP_PATH/Contents/Resources/app/"
  fi
done
cp -R "$PROJECT_DIR/prompts" "$APP_PATH/Contents/Resources/app/"
cp "$PROJECT_DIR/requirements.txt" "$APP_PATH/Contents/Resources/app/"

# 2. Bundle virtual environment inside the .app (so it runs standalone without project folder)
if [[ -d "$PROJECT_DIR/.venv" ]]; then
  echo "📦 正在将 Python 虚拟环境打包进 App 内部..."
  cp -R "$PROJECT_DIR/.venv" "$APP_PATH/Contents/Resources/app/.venv"
  # Remove __pycache__ to keep bundle lean
  find "$APP_PATH/Contents/Resources/app/.venv" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
else
  echo "❌ 未找到 .venv，请先运行 python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  exit 1
fi

# 3. Compile relocatable native Mach-O launcher using _NSGetExecutablePath
LAUNCHER_C="$BUILD_TMP/_launcher.c"
cat <<'EOF' > "$LAUNCHER_C"
#include <mach-o/dyld.h>
#include <libgen.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    char exe_buf[PATH_MAX];
    uint32_t size = sizeof(exe_buf);
    if (_NSGetExecutablePath(exe_buf, &size) != 0) {
        fprintf(stderr, "Failed to resolve executable path\n");
        return 1;
    }

    char real_exe[PATH_MAX];
    if (!realpath(exe_buf, real_exe)) {
        strncpy(real_exe, exe_buf, sizeof(real_exe) - 1);
        real_exe[sizeof(real_exe) - 1] = '\0';
    }

    // real_exe = .../App.app/Contents/MacOS/course2notion-b1
    char *macos_dir = dirname(real_exe);
    char contents_dir[PATH_MAX];
    snprintf(contents_dir, sizeof(contents_dir), "%s/..", macos_dir);

    char app_dir[PATH_MAX];
    snprintf(app_dir, sizeof(app_dir), "%s/Resources/app", contents_dir);

    char python_bin[PATH_MAX];
    snprintf(python_bin, sizeof(python_bin), "%s/.venv/bin/python", app_dir);

    char gui_script[PATH_MAX];
    snprintf(gui_script, sizeof(gui_script), "%s/gui_app.py", app_dir);

    setenv("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", 1);
    setenv("PYTHONUNBUFFERED", "1", 1);
    chdir(app_dir);

    char **new_argv = (char **)calloc((size_t)(argc + 3), sizeof(char *));
    new_argv[0] = python_bin;
    new_argv[1] = gui_script;
    int j = 2;
    for (int i = 1; i < argc; i++) {
        if (strncmp(argv[i], "-psn", 4) == 0) continue;
        new_argv[j++] = argv[i];
    }
    new_argv[j] = NULL;

    execv(python_bin, new_argv);
    perror("execv failed");
    return 1;
}
EOF

clang -O2 -o "$APP_PATH/Contents/MacOS/course2notion-b1" "$LAUNCHER_C"
rm -rf "$BUILD_TMP"

# 4. Embed custom Retina AppIcon.icns
if [[ -f "$ICON_ICNS" ]]; then
  cp "$ICON_ICNS" "$APP_PATH/Contents/Resources/AppIcon.icns"
fi

# 5. Write Info.plist
cat <<'PLIST' > "$APP_PATH/Contents/Info.plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>德语B1课程转录</string>
  <key>CFBundleExecutable</key>
  <string>course2notion-b1</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>local.course2notion.b1.app</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>德语B1课程转录</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>2.1.0</string>
  <key>CFBundleVersion</key>
  <string>3</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>CFBundleDocumentTypes</key>
  <array>
    <dict>
      <key>CFBundleTypeName</key>
      <string>Course Media &amp; Documents</string>
      <key>CFBundleTypeRole</key>
      <string>Viewer</string>
      <key>LSItemContentTypes</key>
      <array>
        <string>public.movie</string>
        <string>public.audio</string>
        <string>com.adobe.pdf</string>
        <string>org.openxmlformats.wordprocessingml.document</string>
        <string>org.openxmlformats.presentationml.presentation</string>
        <string>public.plain-text</string>
        <string>public.folder</string>
      </array>
    </dict>
  </array>
</dict>
</plist>
PLIST

codesign --force --sign - "$APP_PATH"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP_PATH"
touch "$APP_PATH"
echo "✅ 已打包独立可移植 macOS App: $APP_PATH"
