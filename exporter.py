"""Stage 3: Package deliverables, render ChatGPT prompt, split oversized merged packs, clean tmp."""

from __future__ import annotations

import math
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from config import Settings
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
    """Create output/<YYYYMMDD>_<video_stem>/ with all deliverables.

    ``output_dir`` lets the GUI pass an already allocated, sequence-prefixed
    folder (e.g. 20261224_01_第1节) so queued lessons never collide.
    """
    date_prefix = datetime.now().strftime("%Y%m%d")
    safe_stem = sanitize_filename(lesson_name)
    out_dir = Path(output_dir) if output_dir is not None else settings.output_dir / f"{date_prefix}_{safe_stem}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1-3. Copy the three core source markdown files
    out_docx = out_dir / "00_teacher_docx.md"
    out_ear = out_dir / "01_ear_transcript.md"
    out_eye = out_dir / "02_eye_visual.md"

    shutil.copy2(docx_md_path, out_docx)
    shutil.copy2(ear_md_path, out_ear)
    shutil.copy2(eye_md_path, out_eye)

    docx_text = out_docx.read_text(encoding="utf-8")
    ear_text = out_ear.read_text(encoding="utf-8")
    eye_text = out_eye.read_text(encoding="utf-8")

    # 4. Build 04_merged_pack.md
    merged_text = (
        f"# 课程三源融合材料包：{lesson_name}\n\n"
        f"- 课程时长：{format_duration_human(total_duration)}\n"
        f"- 随堂讲义字数：{len(docx_text):,}\n"
        f"- 耳朵逐字稿字数：{len(ear_text):,}\n"
        f"- 眼睛画面记录字数：{len(eye_text):,}\n\n"
        "========================================================================\n"
        "【材料一 / 最高基准】00_teacher_docx.md（老师原版随堂课堂笔记）\n"
        "========================================================================\n\n"
        f"{docx_text.strip()}\n\n"
        "========================================================================\n"
        "【材料二 / 专职耳朵】01_ear_transcript.md（中德英混说音频逐字稿）\n"
        "========================================================================\n\n"
        f"{ear_text.strip()}\n\n"
        "========================================================================\n"
        "【材料三 / 专职眼睛】02_eye_visual.md（PPT / 电子教材 / 板书 / 红笔标注）\n"
        "========================================================================\n\n"
        f"{eye_text.strip()}\n"
    )
    out_merged = out_dir / "04_merged_pack.md"
    out_merged.write_text(merged_text, encoding="utf-8")

    # 5. Split into parts/ if total chars exceed MAX_MERGED_CHARS (default 24,000)
    parts_dir = out_dir / "parts"
    part_files: List[Path] = []
    if len(merged_text) > settings.max_merged_chars:
        parts_dir.mkdir(parents=True, exist_ok=True)
        # Clean old parts if re-running
        for old in parts_dir.glob("part*.md"):
            old.unlink()

        chunks = _split_text_into_parts(merged_text, settings.max_merged_chars)
        total_parts = len(chunks)
        for i, chunk_text in enumerate(chunks, start=1):
            p_path = parts_dir / f"part{i}.md"
            part_header = (
                f"<!-- 第 {i}/{total_parts} 部分 | 课程：{lesson_name} | "
                f"本段字数：{len(chunk_text):,} -->\n\n"
            )
            p_path.write_text(part_header + chunk_text, encoding="utf-8")
            part_files.append(p_path)
    elif parts_dir.exists():
        shutil.rmtree(parts_dir)

    # 6. Render 03_chatgpt_prompt.md (skipped cleanly when skill_id == "none" for pure transcription)
    chosen_skill_id = skill_id if skill_id is not None else (getattr(settings, "default_skill_id", "") or "")
    out_prompt = out_dir / "03_chatgpt_prompt.md"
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
            "- `00_teacher_docx.md`（老师随堂讲义原稿，拼写与教材原句最高基准）",
            "- `01_ear_transcript.md`（音频逐字稿，中德英混说讲解与考点提示）",
            "- `02_eye_visual.md`（纯画面 PPT / 教材 / 语法表 / 红笔标注）",
            "- `04_merged_pack.md`（以上三份材料的单文件合集）",
        ]
        if part_files:
            for pf in part_files:
                file_list_lines.append(f"- `parts/{pf.name}`（超长自动切分版）")

        if part_files:
            part_names = "、".join(f"`parts/{p.name}`" for p in part_files)
            split_notice = (
                f"> ⚠️ **超长内容分轮发送提醒**：本课合并材料总字数为 **{len(merged_text):,} 字**，"
                f"已超过 `{settings.max_merged_chars:,}` 字阈值，系统已在 `parts/` 目录自动切分为 "
                f"**{len(part_files)} 个分段**（{part_names}）。\n"
                f"> 请按以下两步/分轮方式发送给 ChatGPT：\n"
                f"> 1. 先发送本提示词 + `parts/part1.md`，并在末尾注明“这是第 1/{len(part_files)} 部分，请先接收并记住内容，等我发完最后一部分再统一输出完整 Notion 笔记”。\n"
                f"> 2. 依次发送剩余分段，最后发送 `parts/part{len(part_files)}.md` 并指令“材料已全部发送完毕，请现在按模板输出完整笔记”。"
            )
        else:
            split_notice = (
                f"> ✅ **单轮直发提示**：本课合并材料总字数为 **{len(merged_text):,} 字**"
                f"（未超过 {settings.max_merged_chars:,} 字），可直接将本提示词与 `04_merged_pack.md`（或三份独立文件）一次性发给 ChatGPT。"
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

        out_prompt.write_text(rendered_prompt, encoding="utf-8")

    # 7. Write status.json into output directory
    final_status = {
        **status_data,
        "completed_at": now_iso(),
        "output_dir": str(out_dir),
        "stats": {
            "duration_seconds": round(total_duration, 2),
            "duration_human": format_duration_human(total_duration),
            "docx_chars": len(docx_text),
            "ear_chars": len(ear_text),
            "eye_chars": len(eye_text),
            "merged_chars": len(merged_text),
            "split_parts": [f"parts/{p.name}" for p in part_files],
        },
    }
    save_json(out_dir / "status.json", final_status)

    # 8. Cleanup tmp/ unless --keep-tmp
    if not keep_tmp and tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
        console.print(f"[dim]🧹 已清理临时音视频目录: {tmp_dir}[/dim]")
    elif keep_tmp:
        console.print(f"[dim]💾 已保留临时音视频目录 (--keep-tmp): {tmp_dir}[/dim]")

    return out_dir
