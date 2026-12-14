# Course2Notion (v4.2)

> **主打云端轻量化、极强自定义**的课程视频 / 音频 + 随堂讲义（DOCX / PDF / PPTX）自动化转录与 Notion 笔记 macOS 原生桌面应用。

---

## v4.2 核心亮点

- **🎙️ 说话人区分（自动标注【老师】与【我 / 学生】）**：AssemblyAI 与 Deepgram Nova-3 原生声纹区分 + 智能课堂角色推断，清晰分开老师核心讲解与学生提问/口语错句，让 AI 精准抓重点。
- **🧠 笔记输出 Skill 模板库**：内置 5 套精选模板 + 无限自定义 Skill，随时按课切换输出风格。
- **通用多服务商中心（支持无限添加 OpenAI / Anthropic Claude / Google Gemini 协议 API Key）**：
  - 兼容任意官方与中转站（OpenAI、Anthropic Claude、DeepSeek、OpenRouter、Qwen、Kimi、硅基流动、Groq 等），支持 **🔍 一键拉取远程模型列表**。
- **耳朵 / 眼睛 / 笔记全角色自由指派**：
  - **🎧 专职耳朵**：支持内置免费层 AssemblyAI / Deepgram Nova-3，也支持指派任意 OpenAI 兼容 `/v1/audio/transcriptions` 服务商（如 `whisper-1` / `gpt-4o-transcribe` / Groq Whisper）。
  - **👁️ 专职眼睛**：支持内置 Gemini 免费层模型池（视频直传 + 拥堵秒切），也支持指派任意 **OpenAI 兼容视觉模型** 或 **Anthropic Claude 视觉模型**（自动抽取关键帧批量识别）。
  - **✍️ 笔记生成与多模型并排对比**：自由勾选任意多家服务商 × 模型，云端并行生成并排对比。
- **智能场景变化抽帧（Scene Change Detection）**：FFmpeg VFR 自动过滤静止 PPT 帧、保留精确真实时间戳，提速 3～5 倍。
- **批量任务队列 + Notion API 一键同步 + 图形化选择输出目录**。
- **开箱即用 `.dmg` 安装包**：请前往 [GitHub Releases](https://github.com/Super-Zane/Course2Notion/releases) 下载最新 `.dmg`，拖入「应用程序」文件夹即可双击运行！

---

## 从源码构建 `.app` 与 `.dmg`（macOS）

```bash
brew install ffmpeg
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 打包独立 .app 并生成 .dmg 安装包
./build_mac_app.sh ./dist --dmg
```

## License
MIT
