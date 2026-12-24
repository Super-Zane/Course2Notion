"""Stage 3: Package deliverables, render ChatGPT prompt, split oversized merged packs, clean tmp."""

from __future__ import annotations

import math
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from config import Settings
from output_names import (
    AI_NOTE_PREFIX,
    AI_PROMPT,
    EAR_TRANSCRIPT,
    EYE_VISUAL,
    MERGED_PACK,
    SPLIT_DIR,
    TEACHER_HANDOUT,
    USAGE_GUIDE,
    localize_prompt_text,
    load_output_status,
    migrate_legacy_output_dir,
    split_part_filename,
    split_part_relpath,
    status_path,
)
from utils import (
    console,
    format_duration_human,
    now_iso,
    sanitize_filename,
    save_json,
)


def _split_text_into_parts(text: str, max_chars: int) -> List[str]:
    """Split text cleanly on line boundaries into roughly balanced parts <= max_chars."""
    if len(text) <= max_chars:
        return [text]

    num_parts = max(2, math.ceil(len(text) / max_chars))
    target_size = math.ceil(len(text) / num_parts)

    lines = text.splitlines(keepends=True)
    parts: List[str] = []
    current: List[str] = []
    current_len = 0

    for line in lines:
        if current and (current_len + len(line) > max_chars or (current_len >= target_size and len(parts) < num_parts - 1)):
            parts.append("".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line)

    if current:
        parts.append("".join(current))

    return parts


def _source_context_line(lesson_name: str, video_name: str) -> str:
    """A copy-paste-friendly line identifying the lesson and source video."""
    line = f"> 🎬 **本课**：{lesson_name}"
    if video_name:
        line += f" ｜ **视频文件**：{video_name}"
    return line


def _write_usage_guide(
    out_dir: Path,
    lesson_name: str,
    total_duration: float,
    docx_chars: int,
    ear_chars: int,
    eye_chars: int,
    merged_chars: int,
    has_prompt: bool,
    part_count: int,
    video_name: str = "",
) -> Path:
    """Write a plain-Chinese README explaining every file and its usage."""
    guide = out_dir / USAGE_GUIDE
    prompt_row = (
        f"| `{AI_PROMPT}` | 软件按你选的笔记 Skill 生成的 AI 整理要求 | 和 `{MERGED_PACK}` 一起发给 AI；纯转录模式下没有这个文件 |"
        if has_prompt
        else f"| （本次为纯转录模式，没有 `{AI_PROMPT}`） | 没有附带 AI 整理提示词，零额外大模型消耗 | 直接把 04 或 01+02+03 发给你自己的 AI 即可 |"
    )
    parts_row = (
        f"| `{SPLIT_DIR}/` | **拆分版**：把 `{MERGED_PACK}` 按长度切成的 {part_count} 份（内容还是同一份合集） | 04 一次发不完时，按 `第1部分` → `第2部分` → … 的顺序发 |"
        if part_count
        else ""
    )
    parts_tip = (
        f"如果出现了 `{SPLIT_DIR}/` 文件夹：按 `第1部分_共{part_count}部分.md` → "
        f"`第{part_count}部分_共{part_count}部分.md` 的顺序发；每一批都说“这是第 X/{part_count} 部分，请先记住，等我发完再统一整理”。"
        if part_count
        else f"如果文件夹里没有 `{SPLIT_DIR}/`，说明 `{MERGED_PACK}` 可以直接整篇发给 AI。"
    )
    video_line = f"- **视频文件**：{video_name}\n" if video_name else ""
    content = f"""<!-- course2notion-guide:v3 -->
# 先看这里：这些文件分别是什么？

> 这是 Course2Notion 自动生成的**课程材料包**，不是最终笔记。  
> 它把一节课拆成“老师讲义、录音逐字稿、画面板书”三份原始材料，方便你交给 AI 生成 Notion 笔记。文件已经改成中文名，并按编号排列。

- **课程**：{lesson_name}
{video_line}- **课程时长**：{format_duration_human(total_duration)}
- **字数统计**：老师讲义约 {docx_chars:,} 字；课堂录音约 {ear_chars:,} 字；课堂画面约 {eye_chars:,} 字；三份合并后约 {merged_chars:,} 字。

## 一眼看懂每个文件

| 文件 | 里面是什么 | 怎么用 |
|---|---|---|
| `{TEACHER_HANDOUT}` | 老师发的 Word / PDF / PPT 讲义；德语拼写、语法表和教材原句的最权威基准 | 用它校对单词拼写、词尾和固定搭配 |
| `{EAR_TRANSCRIPT}` | 把课堂里老师和你说的中文、德语、英语混合录音按时间写下来，并尽量标出【老师】/【我】等说话人 | 看老师怎么解释、怎么纠错、哪里是考点 |
| `{EYE_VISUAL}` | 只看视频画面：PPT、电子教材、语法表、手写板书、红笔/荧光笔标注 | 补全讲义里没有的板书、表格和画面重点 |
| `{MERGED_PACK}` | **全部合并版**：把 01 + 02 + 03 原样拼在一起（内容和三份独立文件完全相同） | 只想一次性发给 AI 时用这一份；不用重复读 |
{prompt_row}
{parts_row}

> **为什么 04 / 06 看起来和其他文件一样？**  
> `{MERGED_PACK}` 只是 01+02+03 的合集，`{SPLIT_DIR}/` 只是把 04 按长度切开的同内容拆分版。它们是为了一次性发给 AI 准备的“重复版本”，**不是新内容，不需要每份都看**。

> 如果你在软件里点了「直接出笔记」，这里还会多出 `{AI_NOTE_PREFIX}模型名.md`：这是已经整理好的最终笔记，可以直接打开或同步到 Notion。

## 推荐怎么用

**情况 A：文件夹里有 `05_AI整理提示词.md`（你在软件里选了 AI Skill）**

1. 打开 `{AI_PROMPT}`，复制整份提示词。
2. 把这份提示词和 `{MERGED_PACK}` 一起发给你常用的 AI（如 ChatGPT）。
3. {parts_tip}
4. AI 输出完整的 Notion 格式笔记后，复制到 Notion 或回到软件的「领取 MD / 直出笔记」里同步。

**情况 B：只有纯转录文件（没有 05 提示词）**

- 直接把 `{MERGED_PACK}`（或者 01、02、03 三份独立文件）发给你自己接入了笔记 Skill 的 AI 即可。

### 补充说明
- 三份材料的分工：**01 老师讲义 = 拼写最高基准**；**02 课堂录音 = 老师口头讲解**；**03 画面板书 = PPT/板书补充**。
- `{SPLIT_DIR}/` 只有在合并字数超过上限时才会出现；出现的分批发给 AI 时，按文件名里的“第 1 部分 / 第 2 部分”顺序发。
- `.course2notion/` 是软件内部使用的任务记录，平常不需要打开。
"""
    guide.write_text(content, encoding="utf-8")
    return guide


def ensure_usage_guide(out_dir: Path) -> Path:
    """Create 00_先看这里_文件说明.md for an existing/migrated output folder."""
    guide = out_dir / USAGE_GUIDE
    if guide.exists():
        try:
            if "<!-- course2notion-guide:v3 -->" in guide.read_text(encoding="utf-8"):
                return guide
        except OSError:
            pass
    if not any(
        (out_dir / name).exists()
        for name in (TEACHER_HANDOUT, EAR_TRANSCRIPT, EYE_VISUAL, MERGED_PACK)
    ):
        return guide
    st = load_output_status(out_dir)
    stats = st.get("stats", {})

    def _chars(filename: str, fallback: int) -> int:
        p = out_dir / filename
        try:
            return len(p.read_text(encoding="utf-8")) if p.exists() else fallback
        except OSError:
            return fallback

    parts_dir = out_dir / SPLIT_DIR
    part_count = len(list(parts_dir.glob("*.md"))) if parts_dir.exists() else 0
    lesson_name = st.get("lesson_name") or out_dir.name
    video_name = Path(str(st.get("source_video") or "")).name
    duration = float(stats.get("duration_seconds") or 0)
    return _write_usage_guide(
        out_dir=out_dir,
        lesson_name=lesson_name,
        total_duration=duration,
        docx_chars=_chars(TEACHER_HANDOUT, int(stats.get("docx_chars") or 0)),
        ear_chars=_chars(EAR_TRANSCRIPT, int(stats.get("ear_chars") or 0)),
        eye_chars=_chars(EYE_VISUAL, int(stats.get("eye_chars") or 0)),
        merged_chars=_chars(MERGED_PACK, int(stats.get("merged_chars") or 0)),
        has_prompt=(out_dir / AI_PROMPT).exists(),
        part_count=part_count,
        video_name=video_name,
    )


def build_delivery_package(
    lesson_name: str,
    total_duration: float,
    docx_md_path: Path,
    ear_md_path: Path,
    eye_md_path: Path,
    status_data: Dict[str, Any],
    settings: Settings,
    tmp_dir: Path,
    keep_tmp: bool = False,
    skill_id: str | None = None,
    output_dir: Path | None = None,
) -> Path:
    """Create output/<YYYYMMDD>_<序号>_<课程>/ with clearly named Chinese deliverables.

    ``output_dir`` lets the GUI pass an already allocated, sequence-prefixed
    folder (e.g. 20261224_01_第1节) so queued lessons never collide.
    """
    date_prefix = datetime.now().strftime("%Y%m%d")
    safe_stem = sanitize_filename(lesson_name)
    out_dir = Path(output_dir) if output_dir is not None else settings.output_dir / f"{date_prefix}_{safe_stem}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Upgrade an old-layout folder in place (old names -> Chinese names,
    # status.json -> hidden .course2notion/任务信息.json, old AI notes kept).
    migrate_legacy_output_dir(out_dir)

    source_video_raw = str(status_data.get("source_video") or "").strip()
    video_name = Path(source_video_raw).name if source_video_raw else ""
    context_line = _source_context_line(lesson_name, video_name)

    # 1-3. Copy the three core source markdown files under plain-Chinese names
    out_docx = out_dir / TEACHER_HANDOUT
    out_ear = out_dir / EAR_TRANSCRIPT
    out_eye = out_dir / EYE_VISUAL

    shutil.copy2(docx_md_path, out_docx)
    shutil.copy2(ear_md_path, out_ear)
    shutil.copy2(eye_md_path, out_eye)

    # Put the lesson + source-video name at the very top of all three materials
    # so an AI (or a human opening any single file) always knows which lesson it is.
    for material_path in (out_docx, out_ear, out_eye):
        material_text = material_path.read_text(encoding="utf-8")
        if "🎬 **本课**：" not in material_text[:600]:
            material_path.write_text(context_line + "\n\n" + material_text, encoding="utf-8")

    docx_text = out_docx.read_text(encoding="utf-8")
    ear_text = out_ear.read_text(encoding="utf-8")
    eye_text = out_eye.read_text(encoding="utf-8")

    # 4. Build the merged materials file
    merged_text = (
        f"# 全部合并版：{lesson_name}\n\n"
        f"> 本文件只是 `{TEACHER_HANDOUT}` + `{EAR_TRANSCRIPT}` + `{EYE_VISUAL}` 的完整合并版，"
        "内容与三份独立文件相同，仅用于一次性发给 AI；不需要重复阅读。\n\n"
        "## 📑 本文件包含三部分（往下翻就能看到）\n\n"
        "1. **老师原版讲义** —— 从下方开始，没有时间线\n"
        "2. **课堂录音逐字稿** —— 搜索 `【材料二` 或 `课堂录音逐字稿`，带时间线\n"
        "3. **课堂画面板书** —— 搜索 `【材料三` 或 `课堂画面板书`，带时间线\n\n"
        + (f"- 视频文件：{video_name}\n" if video_name else "")
        + f"- 课程时长：{format_duration_human(total_duration)}\n"
        f"- 老师原版讲义：{len(docx_text):,} 字\n"
        f"- 课堂录音逐字稿：{len(ear_text):,} 字\n"
        f"- 课堂画面板书：{len(eye_text):,} 字\n\n"
        "========================================================================\n"
        f"【材料一 · 老师原版讲义（拼写与教材原句的最高基准）】{TEACHER_HANDOUT}\n"
        "========================================================================\n\n"
        f"{docx_text.strip()}\n\n"
        "========================================================================\n"
        f"【材料二 · 课堂录音逐字稿（中德英混说，按时间记录）】{EAR_TRANSCRIPT}\n"
        "========================================================================\n\n"
        f"{ear_text.strip()}\n\n"
        "========================================================================\n"
        f"【材料三 · 课堂画面板书（PPT / 电子教材 / 语法表 / 手写板书 / 红笔标注）】{EYE_VISUAL}\n"
        "========================================================================\n\n"
        f"{eye_text.strip()}\n"
    )
    out_merged = out_dir / MERGED_PACK
    out_merged.write_text(merged_text, encoding="utf-8")

    # 5. Split into 06_拆分版_分批发给AI/ if chars exceed MAX_MERGED_CHARS
    parts_dir = out_dir / SPLIT_DIR
    part_files: List[Path] = []
    if len(merged_text) > settings.max_merged_chars:
        parts_dir.mkdir(parents=True, exist_ok=True)
        # Clean old parts if re-running
        for old in parts_dir.glob("*.md"):
            old.unlink()

        chunks = _split_text_into_parts(merged_text, settings.max_merged_chars)
        total_parts = len(chunks)
        for i, chunk_text in enumerate(chunks, start=1):
            p_path = parts_dir / split_part_filename(i, total_parts)
            part_header = (
                f"<!-- 第 {i} 部分 / 共 {total_parts} 部分 | 课程：{lesson_name} | "
                f"本段字数：{len(chunk_text):,} -->\n\n"
                f"> 📦 拆分版：这是 `{MERGED_PACK}` 的第 {i}/{total_parts} 部分，"
                "仅因为合并版太长而切开，内容仍是同一份全部材料。请按顺序发给 AI。"
                + (f" ｜ 视频：{video_name}" if video_name else "") + "\n\n"
            )
            p_path.write_text(part_header + chunk_text, encoding="utf-8")
            part_files.append(p_path)
    elif parts_dir.exists():
        shutil.rmtree(parts_dir)

    # 6. Render the AI prompt (skipped cleanly when skill_id == "none" for pure transcription)
    chosen_skill_id = skill_id if skill_id is not None else (getattr(settings, "default_skill_id", "") or "")
    out_prompt = out_dir / AI_PROMPT
    if chosen_skill_id == "none":
        if out_prompt.exists():
            out_prompt.unlink()
    else:
        template = ""
        try:
            from skills import get_skill_by_id

            skill = get_skill_by_id(chosen_skill_id)
            if skill and skill.get("content"):
                template = skill["content"]
        except Exception:
            template = ""

        if not template:
            template_path = settings.prompts_dir / "notion_b1_prompt.md"
            if template_path.exists():
                template = template_path.read_text(encoding="utf-8")
            else:
                template = (
                    "{{SPLIT_NOTICE}}\n\n"
                    "# 课程笔记整理指令\n\n"
                    "- 课程名称：{{LESSON_NAME}}\n"
                    "- 课程时长：{{DURATION}}\n"
                    "- 字数统计：讲义 {{DOCX_CHARS}} / 耳朵 {{EAR_CHARS}} / 眼睛 {{EYE_CHARS}} / 合计 {{TOTAL_CHARS}}\n\n"
                    "请结合以下文件生成结构化 Notion 复习笔记：\n{{FILE_LIST}}\n"
                )

        file_list_lines = [
            f"- `{TEACHER_HANDOUT}`（老师原版讲义：拼写与教材原句的最高基准）",
            f"- `{EAR_TRANSCRIPT}`（课堂录音逐字稿：中德英混说讲解与考点提示）",
            f"- `{EYE_VISUAL}`（课堂画面板书：PPT / 教材 / 语法表 / 红笔标注）",
            f"- `{MERGED_PACK}`（以上三份材料的完整合集）",
        ]
        if part_files:
            for pf in part_files:
                file_list_lines.append(f"- `{SPLIT_DIR}/{pf.name}`（超长自动切分版）")

        if part_files:
            part_names = "、".join(f"`{SPLIT_DIR}/{p.name}`" for p in part_files)
            split_notice = (
                f"> ⚠️ **超长内容分轮发送提醒**：本课合并材料总字数为 **{len(merged_text):,} 字**，"
                f"已超过 `{settings.max_merged_chars:,}` 字阈值，系统已在 `{SPLIT_DIR}/` 目录自动切分为 "
                f"**{len(part_files)} 个分段**（{part_names}）。\n"
                f"> 请按以下两步/分轮方式发送给 ChatGPT：\n"
                f"> 1. 先发送本提示词 + `{SPLIT_DIR}/{part_files[0].name}`，并在末尾注明“这是第 1/{len(part_files)} 部分，请先接收并记住内容，等我发完最后一部分再统一输出完整 Notion 笔记”。\n"
                f"> 2. 依次发送剩余分段，最后发送 `{SPLIT_DIR}/{part_files[-1].name}` 并指令“材料已全部发送完毕，请现在按模板输出完整笔记”。"
            )
        else:
            split_notice = (
                f"> ✅ **单轮直发提示**：本课合并材料总字数为 **{len(merged_text):,} 字**"
                f"（未超过 {settings.max_merged_chars:,} 字），可直接将本提示词与 `{MERGED_PACK}`（或 01/02/03 三份独立文件）一次性发给 ChatGPT。"
            )

        replacements = {
            "{{SPLIT_NOTICE}}": split_notice,
            "{{LESSON_NAME}}": lesson_name,
            "{{DURATION}}": format_duration_human(total_duration),
            "{{DOCX_CHARS}}": f"{len(docx_text):,}",
            "{{EAR_CHARS}}": f"{len(ear_text):,}",
            "{{EYE_CHARS}}": f"{len(eye_text):,}",
            "{{TOTAL_CHARS}}": f"{len(merged_text):,}",
            "{{FILE_LIST}}": "\n".join(file_list_lines),
        }
        rendered_prompt = template
        if "{{SPLIT_NOTICE}}" not in rendered_prompt:
            rendered_prompt = (
                f"{split_notice}\n\n"
                f"> 本课：`{lesson_name}` | 时长：`{format_duration_human(total_duration)}` | "
                f"字数：讲义 {len(docx_text):,} / 耳朵 {len(ear_text):,} / 眼睛 {len(eye_text):,} / 合计 {len(merged_text):,}\n\n"
                f"---\n\n"
                + rendered_prompt
            )
        for key, val in replacements.items():
            rendered_prompt = rendered_prompt.replace(key, val)

        rendered_prompt = localize_prompt_text(rendered_prompt, total_parts=len(part_files))
        if "🎬 **本课**：" not in rendered_prompt[:1000]:
            rendered_prompt = context_line + "\n\n" + rendered_prompt
        out_prompt.write_text(rendered_prompt, encoding="utf-8")

    # 6b. Explain every file in plain Chinese so the folder is self-documenting.
    _write_usage_guide(
        out_dir=out_dir,
        lesson_name=lesson_name,
        total_duration=total_duration,
        docx_chars=len(docx_text),
        ear_chars=len(ear_text),
        eye_chars=len(eye_text),
        merged_chars=len(merged_text),
        has_prompt=out_prompt.exists(),
        part_count=len(part_files),
        video_name=video_name,
    )

    # 7. Write internal task info into a hidden folder (keeps the visible root tidy)
    final_status = {
        **status_data,
        "completed_at": now_iso(),
        "output_dir": str(out_dir),
        "output_layout": "chinese-v1",
        "stats": {
            "duration_seconds": round(total_duration, 2),
            "duration_human": format_duration_human(total_duration),
            "docx_chars": len(docx_text),
            "ear_chars": len(ear_text),
            "eye_chars": len(eye_text),
            "merged_chars": len(merged_text),
            "split_parts": [split_part_relpath(i, len(part_files)) for i in range(1, len(part_files) + 1)],
        },
    }
    save_json(status_path(out_dir), final_status)

    # 8. Cleanup tmp/ unless --keep-tmp
    if not keep_tmp and tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
        console.print(f"[dim]🧹 已清理临时音视频目录: {tmp_dir}[/dim]")
    elif keep_tmp:
        console.print(f"[dim]💾 已保留临时音视频目录 (--keep-tmp): {tmp_dir}[/dim]")

    return out_dir
