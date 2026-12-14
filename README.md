# Course2Notion (v3.0)

> **主打云端轻量化**的课程视频 / 音频 + 随堂讲义（DOCX / PDF / PPTX）自动化转录与 Notion 笔记桌面应用（macOS）。
> 零本地大模型、免费层耳眼分离、智能场景变化抽帧、批量队列、多模型笔记直出对比、一键同步 Notion API。

---

## v3.0 核心功能

1. **云端轻量化 + 耳眼分离三源对齐**
   - **随堂讲义 (`00_teacher_docx.md`)**：支持 `.docx`（段落、加粗/高亮、表格原序解析）、`.pdf`、`.pptx`、`.md/.txt`。
   - **专职耳朵 (`01_ear_transcript.md`)**：支持 AssemblyAI（中/德/英句内混说极准）与 Deepgram Nova-3 备选。
   - **专职眼睛 (`02_eye_visual.md`)**：FFmpeg `-an` 彻底静音 + **智能场景变化抽帧（Scene Change Detection）**，自动过滤静止 PPT 帧同时保留真实 `[MM:SS]` / `[HH:MM:SS]` 时间戳，速度提升 3～5 倍；Gemini 免费模型池遇 429/503/空响应毫秒级自动切换。
2. **批量任务队列**：一次拖入多节课程视频/音频与讲义，自动排队顺序处理并实时展示每节课进度。
3. **多模型 API 适配 + 并排对比**：可选一键直出最终 Notion 笔记，适配 **Gemini / DeepSeek / OpenAI / 自定义 OpenAI 兼容 API（OpenRouter、Qwen、Kimi、Claude 等）**，勾选多个模型可并行生成并排对比。
4. **Notion API 一键同步**：在设置中填入 Notion Integration Token 与目标页面/数据库 ID，即可一键将任意生成的 Markdown 笔记推送为排版美观的 Notion 页面。
5. **独立可移植 macOS App (`Course2Notion.app`)**：内置定制图标与运行环境，支持图形化选择输出目录与内置 **⚙️ 设置** 管理全部 API Key（`~/.config/course2notion-b1/.env`，权限 `600`）。

---

## 快速构建与运行（macOS）

```bash
brew install ffmpeg
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 打包完全独立的 Course2Notion.app（可拖入 /Applications 独立运行）
./build_mac_app.sh /Applications
```

## License
MIT
