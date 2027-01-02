#!/usr/bin/env zsh
# Builds a 100% self-contained, relocatable macOS GUI App: Course2Notion.app
# Optional: pass --dmg as 2nd arg to also generate Course2Notion-v5.2.0-arm64.dmg installer
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_NAME="Course2Notion.app"
OUT_DIR="${1:-$PROJECT_DIR}"
MAKE_DMG="${2:-}"
APP_PATH="$OUT_DIR/$APP_NAME"
ICON_ICNS="$PROJECT_DIR/assets/AppIcon.icns"
BUILD_TMP="$PROJECT_DIR/work/_build_app"

mkdir -p "$BUILD_TMP" "$OUT_DIR"
rm -rf "$APP_PATH"
mkdir -p "$APP_PATH/Contents/MacOS"
mkdir -p "$APP_PATH/Contents/Resources/app"
mkdir -p "$APP_PATH/Contents/Resources/bin"

# 1. Copy clean application source into bundle
for pyfile in main.py gui_app.py config.py utils.py run_control.py output_names.py delivery_parts.py update_checker.py providers.py skills.py icloud_locator.py doc_parser.py page_ocr.py pdf_material.py visual_index.py lesson_review.py review_api.py quality.py coverage_check.py targeted.py precision.py material_archive.py media_processor.py ear_transcriber.py eye_analyzer.py exporter.py note_synthesizer.py notion_sync.py; do
  if [[ -f "$PROJECT_DIR/$pyfile" ]]; then
    cp "$PROJECT_DIR/$pyfile" "$APP_PATH/Contents/Resources/app/"
  fi
done
cp -R "$PROJECT_DIR/prompts" "$APP_PATH/Contents/Resources/app/"
cp "$PROJECT_DIR/requirements.txt" "$APP_PATH/Contents/Resources/app/"

# 2. Bundle virtual environment inside the .app
VENV_DIR="$PROJECT_DIR/.venv"
BIN_SRC="$PROJECT_DIR/bin"
if [[ -n "${C2N_BASE_RESOURCES:-}" ]]; then
  VENV_DIR="$C2N_BASE_RESOURCES/app/.venv"
  BIN_SRC="$C2N_BASE_RESOURCES/bin"
fi
if [[ -d "$VENV_DIR" ]]; then
  echo "📦 正在将 Python 运行环境打包进 Course2Notion.app 内部..."
  EMBEDDED_VENV="$APP_PATH/Contents/Resources/app/.venv"
  cp -R "$VENV_DIR" "$EMBEDDED_VENV"
  # The v4.7.1 archive included an unused second environment inside the first.
  # Only touch the fresh bundle. Do not follow links into the base runtime.
  rm -rf "$EMBEDDED_VENV/.venv"
  find "$APP_PATH/Contents/Resources/app/.venv" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
else
  echo "❌ 未找到 .venv，请先创建并安装 requirements.txt"
  exit 1
fi

# 2b. Embed a C2N-branded copy of Python.app.
# Python.framework's bin/python is only a trampoline that re-execs Resources/Python.app;
# therefore the running process would otherwise be identified as org.python.python
# (Python rocket icon in Cmd+Tab, Dock and notifications).  Embedding a copy with our
# bundle id / name / icon makes LaunchServices identify the process as Course2Notion.
if [[ -n "${C2N_BASE_RESOURCES:-}" ]]; then
  PYTHON_APP_SRC="$C2N_BASE_RESOURCES/Python.app"
  sed -i '' '/^command = /d' "$APP_PATH/Contents/Resources/app/.venv/pyvenv.cfg"
else
PYTHON_REAL="$("$PROJECT_DIR/.venv/bin/python" -c 'import os,sys; print(os.path.realpath(sys.executable))')"
PYTHON_FRAMEWORK_VERSION="$(dirname "$(dirname "$PYTHON_REAL")")"
PYTHON_APP_SRC="$PYTHON_FRAMEWORK_VERSION/Resources/Python.app"
fi
PYTHON_APP_DST="$APP_PATH/Contents/Resources/Python.app"
if [[ ! -d "$PYTHON_APP_SRC" ]]; then
  echo "❌ 未找到 Python.app（来自 $PYTHON_APP_SRC）"
  exit 1
fi
cp -R "$PYTHON_APP_SRC" "$PYTHON_APP_DST"
rm -rf "$PYTHON_APP_DST/Contents/_CodeSignature"
PY_PLIST="$PYTHON_APP_DST/Contents/Info.plist"
plutil -replace CFBundleIdentifier -string local.course2notion.app.notify "$PY_PLIST"
plutil -replace CFBundleName -string Course2Notion "$PY_PLIST"
plutil -replace CFBundleDisplayName -string Course2Notion "$PY_PLIST"
plutil -replace CFBundleIconFile -string AppIcon.icns "$PY_PLIST"
cp "$ICON_ICNS" "$PYTHON_APP_DST/Contents/Resources/AppIcon.icns"
codesign --force --deep --sign - "$PYTHON_APP_DST"

# Keep the venv entry points inside the sealed bundle. The framework itself
# uses its normal python.org install path; no absolute symlinks are shipped.
for py in python python3 python3.13; do
  rm -f "$EMBEDDED_VENV/bin/$py"
  cp "$PYTHON_APP_DST/Contents/MacOS/Python" "$EMBEDDED_VENV/bin/$py"
done
test ! -d "$EMBEDDED_VENV/.venv"

# 3. Bundle static ffmpeg/ffprobe if placed in ./bin/ (or symlink/copy local binaries for self-contained use)
if [[ -f "$BIN_SRC/ffmpeg" ]]; then
  cp "$BIN_SRC/ffmpeg" "$APP_PATH/Contents/Resources/bin/ffmpeg"
  chmod +x "$APP_PATH/Contents/Resources/bin/ffmpeg"
fi
if [[ -f "$BIN_SRC/ffprobe" ]]; then
  cp "$BIN_SRC/ffprobe" "$APP_PATH/Contents/Resources/bin/ffprobe"
  chmod +x "$APP_PATH/Contents/Resources/bin/ffprobe"
fi

# 4. Compile relocatable native Mach-O launcher using _NSGetExecutablePath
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

    char *macos_dir = dirname(real_exe);
    char contents_dir[PATH_MAX];
    snprintf(contents_dir, sizeof(contents_dir), "%s/..", macos_dir);

    char app_dir[PATH_MAX];
    snprintf(app_dir, sizeof(app_dir), "%s/Resources/app", contents_dir);

    char bin_dir[PATH_MAX];
    snprintf(bin_dir, sizeof(bin_dir), "%s/Resources/bin", contents_dir);

    char path_env[PATH_MAX * 2];
    snprintf(path_env, sizeof(path_env), "%s:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", bin_dir);

    char python_launcher[PATH_MAX];
    snprintf(python_launcher, sizeof(python_launcher), "%s/.venv/bin/python", app_dir);

    char python_bin[PATH_MAX];
    snprintf(python_bin, sizeof(python_bin), "%s/Resources/Python.app/Contents/MacOS/Python", contents_dir);

    char gui_script[PATH_MAX];
    snprintf(gui_script, sizeof(gui_script), "%s/gui_app.py", app_dir);

    setenv("PATH", path_env, 1);
    setenv("PYTHONUNBUFFERED", "1", 1);
    setenv("PYTHONDONTWRITEBYTECODE", "1", 1);
    /* Make sys.executable / sys.prefix point to the bundled .venv while the
       actual Mach-O bundle is our C2N-branded Python.app copy. */
    setenv("__PYVENV_LAUNCHER__", python_launcher, 1);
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

clang -arch arm64 -mmacosx-version-min=12.0 -O2 -o "$APP_PATH/Contents/MacOS/Course2Notion" "$LAUNCHER_C"
rm -rf "$BUILD_TMP"

# 5. Embed custom Retina C2N AppIcon.icns
if [[ -f "$ICON_ICNS" ]]; then
  cp "$ICON_ICNS" "$APP_PATH/Contents/Resources/AppIcon.icns"
fi

# 6. Write Info.plist
cat <<'PLIST' > "$APP_PATH/Contents/Info.plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>Course2Notion</string>
  <key>CFBundleExecutable</key>
  <string>Course2Notion</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>local.course2notion.app</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>Course2Notion</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>5.2.0</string>
  <key>CFBundleVersion</key>
  <string>29</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSDocumentsFolderUsageDescription</key>
  <string>读取已保存的课程，保存转录稿、核验报告和讲义原件。</string>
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
LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
if [[ "${CI:-}" != "true" ]]; then
  "$LSREGISTER" -f "$PYTHON_APP_DST"
  "$LSREGISTER" -f "$APP_PATH"
fi
touch "$APP_PATH"
echo "✅ 已打包独立版 Course2Notion.app: $APP_PATH"

if [[ "$MAKE_DMG" == "--dmg" ]]; then
  DMG_STAGE="$PROJECT_DIR/work/_dmg_stage"
  DMG_OUT="$OUT_DIR/Course2Notion-v5.2.0-arm64.dmg"
  rm -rf "$DMG_STAGE" "$DMG_OUT"
  mkdir -p "$DMG_STAGE"
  cp -R "$APP_PATH" "$DMG_STAGE/"
  ln -s /Applications "$DMG_STAGE/Applications"
  hdiutil create -volname "Course2Notion v5.2.0" -srcfolder "$DMG_STAGE" -ov -format UDZO "$DMG_OUT"
  rm -rf "$DMG_STAGE"
  echo "💿 已生成 macOS 安装包: $DMG_OUT"
fi
