# Course2Notion (v4.5.1)

> **主打云端轻量化、极强自定义**的课程视频 / 音频 + 随堂讲义（DOCX / PDF / PPTX）自动化转录与 Notion 笔记 macOS 原生桌面应用。

---

## v4.5 核心亮点

- **🧹 暂停后一键清空队列（v4.5.1）**：队列标题栏新增「清空队列」，可移除暂停中、运行中、排队中及已完成/失败的全部任务；暂停中的任务会被立即取消，已输出的文件不会被删除。支持 `⌘Z` 撤销恢复为待处理队列。
- **⏸ 暂停 / 继续 / 立即删除**：队列运行中可随时暂停当前课程（暂停 FFmpeg 子进程与云端轮询），继续后从原进度接着跑；也可直接删除排队中、已完成、失败、已暂停或正在运行的任务（运行中的任务会立即停止，不会影响下一节）。
- **📚 课程分组，顺序排队，独立输出文件夹**：一组 = 一节课（视频/音频 + 配套讲义）。先添加第 1 节课并「加入批量队列」，再点「新建下一组」添加第 2 节课；也可一次拖入，遇到第二个视频会自动开启下一组。每组自动编号并按序号输出为 `output/<日期>_01_<课程名>/`、`output/<日期>_02_<课程名>/`，顺序清晰不串讲义、不覆盖。
- **🖼 C2N 应用图标**：内嵌 C2N 品牌化的 Python.app 并由它启动，LaunchServices 将进程识别为 `Course2Notion`；Dock、⌘Tab、通知均显示 C2N 图标（不再显示 Python 火箭）。
- **⏹ 撤销兼容**：删除任务/分组仍支持 `⌘Z` 撤销；被删除的正在运行任务恢复为待处理，不会留下假运行状态。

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

## 通知权限

首次启动会通过 macOS UserNotifications 申请通知权限（请点击“允许”）。授权后，完成通知会显示 C2N 图标；若尚未授权或已拒绝，则自动回退到系统 AppleScript 通知，不会漏掉完成提醒。
