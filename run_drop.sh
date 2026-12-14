#!/usr/bin/env zsh
# Runner script invoked by 德语B1课程转录.app (drag-and-drop or double-click).
set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

cd "$PROJECT_DIR" || exit 1

notify() {
  local title="$1"
  local msg="$2"
  osascript -e "display notification \"${msg//\"/\\\"}\" with title \"${title//\"/\\\"}\"" 2>/dev/null || true
}

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "❌ 未找到 Python 虚拟环境: $PYTHON_BIN"
  notify "course2notion-b1 错误" "未找到 .venv 虚拟环境"
  exit 1
fi

# Special mode: --test-icloud
if [[ "${1:-}" == "--test-icloud" ]]; then
  echo "🚀 正在运行 iCloud 课程自动转录..."
  "$PYTHON_BIN" "$PROJECT_DIR/main.py" --test-icloud
  EXIT_CODE=$?
  if [[ $EXIT_CODE -eq 0 ]]; then
    notify "course2notion-b1 完成" "iCloud 课程转录已完成，正在打开输出目录！"
    open "$PROJECT_DIR/output"
  else
    notify "course2notion-b1 失败" "运行出错，请查看终端日志（已完成步骤已自动缓存）"
  fi
  echo ""
  echo "按任意键关闭此窗口..."
  read -k 1
  exit $EXIT_CODE
fi

# Separate dragged arguments into videos and docx files
typeset -a VIDEOS
typeset -a DOCXS

for item in "$@"; do
  if [[ -d "$item" ]]; then
    # Folder dropped: collect videos inside (non-hidden)
    for f in "$item"/*.(mp4|mkv|mov|webm|flv|MP4|MKV|MOV|WEBM|FLV)(N); do
      VIDEOS+=("$f")
    done
    for d in "$item"/*.docx(N); do
      [[ "${d:t}" == ~\$* ]] && continue
      DOCXS+=("$d")
    done
  elif [[ -f "$item" ]]; then
    ext="${item:e:l}"
    case "$ext" in
      mp4|mkv|mov|webm|flv)
        VIDEOS+=("$item")
        ;;
      docx)
        [[ "${item:t}" != ~\$* ]] && DOCXS+=("$item")
        ;;
    esac
  fi
done

if [[ ${#VIDEOS[@]} -eq 0 ]]; then
  echo "⚠️ 未检测到支持的视频文件（.mp4 / .mkv / .mov / .webm / .flv）。"
  echo "提示：你可以直接把视频（或 视频 + .docx 笔记一起）拖到 App 图标上。"
  notify "course2notion-b1 提示" "请拖入视频文件（可同时拖入 .docx 讲义）"
  echo ""
  echo "按任意键关闭此窗口..."
  read -k 1
  exit 1
fi

DOCX_ARG=""
if [[ ${#DOCXS[@]} -eq 1 ]]; then
  DOCX_ARG="${DOCXS[1]}"
fi

SUCCESS_COUNT=0
FAIL_COUNT=0

for video in "${VIDEOS[@]}"; do
  echo "============================================================"
  echo "🎬 开始处理: ${video:t}"
  echo "============================================================"
  if [[ -n "$DOCX_ARG" ]]; then
    "$PYTHON_BIN" "$PROJECT_DIR/main.py" "$video" --doc "$DOCX_ARG"
  else
    "$PYTHON_BIN" "$PROJECT_DIR/main.py" "$video"
  fi
  if [[ $? -eq 0 ]]; then
    ((SUCCESS_COUNT++))
  else
    ((FAIL_COUNT++))
  fi
done

echo ""
echo "============================================================"
echo "处理完成：成功 ${SUCCESS_COUNT} 个，失败 ${FAIL_COUNT} 个。"
echo "============================================================"

if [[ $SUCCESS_COUNT -gt 0 ]]; then
  notify "course2notion-b1 完成" "成功转录 ${SUCCESS_COUNT} 个课程，正在打开输出目录！"
  open "$PROJECT_DIR/output"
else
  notify "course2notion-b1 失败" "转录失败，请查看终端窗口中的错误信息"
fi

echo "按任意键关闭此窗口..."
read -k 1
