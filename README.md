# course2notion-b1

> 面向 **中、德、英句内混说德语 B1 网课视频 / 音频 + 随堂讲义（DOCX / PDF / PPTX）** 的本地自动化转录工作流与 macOS 原生桌面应用。
> 采用 **零本地大模型 + 免费层耳眼分离 + 三源精准对齐 + 断点续传** 架构，一键产出可直接发给 ChatGPT / AI 生成 Notion 精讲笔记的 Markdown 交付包。

---

## 核心特性

- **零本地大模型**：本地仅用 `FFmpeg` 与文档解析器做轻量化预处理，全部识别走云端免费层 API，MacBook Air 也能流畅跑 2 小时高清网课。
- **耳眼分离 + 三源对齐**：
  1. **官方讲义 (`00_teacher_docx.md`)**：支持 `.docx`（按原文顺序交错解析段落、加粗/高亮与表格）、`.pdf`、`.pptx`、`.md/.txt`，作为德语拼写与教材原句的最高基准。
  2. **专职耳朵 (`01_ear_transcript.md`)**：支持 AssemblyAI（原生中德英句内切换 `speech_models=["assemblyai-stt-3-7", "universal-2"]` + `language_codes=["zh", "de", "en"]`）与 Deepgram Nova-3（`language="multi"`），带 `[MM:SS]` / `[HH:MM:SS]` 时间戳。
  3. **专职眼睛 (`02_eye_visual.md`)**：FFmpeg `-an` 彻底剥离音轨后抽帧切片，使用官方新版 `google-genai` SDK 与免费模型池（自动秒切降级 + `finally` 强制清理云端文件）专注提取 PPT、电子教材、语法表、手写板书与老师红笔圈画标注。
- **macOS 原生桌面工作台 (`德语B1课程转录.app`)**：
  - 支持直接拖拽 **视频 / 纯音频 / DOCX / PDF / PPTX / MD** 到窗口，文件齐全后点击确认，实时进度条展示 4 个阶段。
  - 内置 **⚙️ 设置页面**：无需手动找隐藏 `.env` 文件，直接在 App 内填写并安全保存 API Key（`~/.config/course2notion-b1/.env`，权限 `600`）。
  - 内置 **📚 领取历史 MD**：完成后一键复制 ChatGPT 提示词、一键复制合并包或超长自动切分段（`parts/part1.md`, `part2.md`...）。
- **断点续传 & 拥堵秒切**：每个阶段与每个视频分片独立缓存，遇 429/503/空响应毫秒级切换免费模型池，重跑绝不浪费免费额度。

---

## 快速开始

### 1. 环境准备（macOS）
```bash
brew install ffmpeg
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. 配置免费层 API Key
复制 `.env.example` 为 `.env`（或直接打开桌面 App 在 **⚙️ 设置** 中填写）：
- `ASSEMBLYAI_API_KEY`（专职耳朵，[AssemblyAI](https://www.assemblyai.com/) 免费额度）
- `GEMINI_API_KEY`（专职眼睛，[Google AI Studio](https://aistudio.google.com/apikey) 未绑卡免费层即可）
- `DEEPGRAM_API_KEY`（可选备选耳朵，切换 `EAR_PROVIDER=deepgram` 时使用）

### 3. 启动桌面 App 或打包独立 `.app`
- **直接运行桌面 GUI**：
  ```bash
  .venv/bin/python gui_app.py
  ```
- **一键打包完全独立的 macOS `.app`（内置代码、图标与虚拟环境，可拖到任意位置独立运行）**：
  ```bash
  ./build_mac_app.sh
  ```

### 4. 命令行 CLI 模式
```bash
# 单文件模式（可指定配套讲义）
python main.py /path/to/video.mp4 --doc /path/to/note.docx

# macOS iCloud 课程一键定位与唤醒下载
python main.py --test-icloud

# 目录监控模式（拖入视频自动处理）
python main.py --watch ./inbox

# 常用参数
# --force     忽略缓存重跑全流程
# --keep-tmp  保留 work/<视频名>/tmp/ 下的临时音视频切片
```

---

## 输出交付包结构 (`output/<YYYYMMDD>_<课程名>/`)
1. `00_teacher_docx.md` — 随堂讲义/课件解析（德语拼写最高基准）
2. `01_ear_transcript.md` — 专职耳朵音频逐字稿（带时间戳）
3. `02_eye_visual.md` — 专职眼睛纯画面 PPT / 板书 / 红笔圈画记录
4. `03_chatgpt_prompt.md` — 自动填入本课统计数据的 Notion B1 笔记生成提示词
5. `04_merged_pack.md` — 三源融合单文件包（超过 24,000 字自动在 `parts/` 下切分为 `part1.md`, `part2.md`...）
6. `status.json` — 断点续传状态与统计元数据

## License
MIT
