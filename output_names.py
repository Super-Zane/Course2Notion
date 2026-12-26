"""Chinese, self-explanatory names for every user-facing deliverable.

The old numeric/English names are kept as read-only compatibility aliases so
existing output folders remain visible in the History tab and still work with
the AI note synthesis / export-prompt features.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List


# ---- New user-facing names ------------------------------------------------
USAGE_GUIDE = "00_先看这里_文件说明.md"
TEACHER_HANDOUT = "01_老师原版讲义.md"
EAR_TRANSCRIPT = "02_课堂录音逐字稿.md"
EYE_VISUAL = "03_课堂画面板书.md"
MERGED_PACK = "04_全部合并版.md"
AI_PROMPT = "05_AI整理提示词.md"
SPLIT_DIR = "06_拆分版_分批发给AI"
AI_NOTE_PREFIX = "07_AI生成的最终笔记_"
INTERNAL_DIR = ".course2notion"
TASK_INFO = "任务信息.json"

# ---- Intermediate Chinese names (v4.6.0/v4.6.1) --------------------------
PREVIOUS_MERGED_PACK = "04_三份材料合并版.md"
PREVIOUS_SPLIT_DIR = "06_超长分段_分批发给AI"

# ---- Legacy names (files produced by v4.5.1 and earlier) -----------------
LEGACY_TEACHER_HANDOUT = "00_teacher_docx.md"
LEGACY_EAR_TRANSCRIPT = "01_ear_transcript.md"
LEGACY_EYE_VISUAL = "02_eye_visual.md"
LEGACY_AI_PROMPT = "03_chatgpt_prompt.md"
LEGACY_MERGED_PACK = "04_merged_pack.md"
LEGACY_SPLIT_DIR = "parts"
LEGACY_AI_NOTE_PREFIX = "05_notion_note_"
LEGACY_STATUS = "status.json"


def split_part_filename(index: int, total: int | None = None) -> str:
    if total:
        return f"第{index}部分_共{total}部分.md"
    return f"第{index}部分.md"


def split_part_relpath(index: int, total: int | None = None) -> str:
    return f"{SPLIT_DIR}/{split_part_filename(index, total)}"


def delivery_id(path: Path) -> str:
    if path.suffix.lower() != ".md" or not path.is_file() or path.is_symlink():
        return ""
    with path.open("rb") as f:
        match = re.fullmatch(rb"<!-- course2notion:([a-f0-9]{32}) -->", f.readline(100).strip())
    return match.group(1).decode() if match else ""


def status_path(out_dir: Path) -> Path:
    if out_dir.is_file():
        uid = delivery_id(out_dir)
        if not uid:
            raise ValueError("不是 C2N 课程文件")
        return out_dir.parent / INTERNAL_DIR / uid / TASK_INFO
    return out_dir / INTERNAL_DIR / TASK_INFO


def load_output_status(out_dir: Path) -> Dict[str, Any]:
    """Read the new hidden task info, falling back to the legacy root status.json."""
    for candidate in (status_path(out_dir), out_dir / LEGACY_STATUS):
        if candidate.exists():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except Exception:
                continue
    return {}


def prompt_path(out_dir: Path) -> Path:
    """Return the prompt file that exists, newer Chinese name first."""
    new = out_dir / AI_PROMPT
    return new if new.exists() else out_dir / LEGACY_AI_PROMPT


def merged_path(out_dir: Path) -> Path:
    if out_dir.is_file():
        return out_dir
    for name in (MERGED_PACK, PREVIOUS_MERGED_PACK, LEGACY_MERGED_PACK):
        p = out_dir / name
        if p.exists():
            return p
    return out_dir / MERGED_PACK


def localize_prompt_text(text: str, total_parts: int = 0) -> str:
    """Rewrite legacy doc names inside a Skill prompt to the new Chinese names."""
    # Personal Notion skills are sometimes exported with escaped underscores
    # and auto-linked as 00\_teacher\_[docx.md](http://docx.md). Normalise
    # those variants before the plain filename replacements below.
    notion_variants = {
        r"00\\*_teacher\\*_(?:\[docx\.md\]\([^)]*\)|docx\.md)": TEACHER_HANDOUT,
        r"01\\*_ear\\*_(?:\[transcript\.md\]\([^)]*\)|transcript\.md)": EAR_TRANSCRIPT,
        r"02\\*_eye\\*_(?:\[visual\.md\]\([^)]*\)|visual\.md)": EYE_VISUAL,
        r"04\\*_merged\\*_(?:\[pack\.md\]\([^)]*\)|pack\.md)": MERGED_PACK,
        r"03\\*_chatgpt\\*_(?:\[prompt\.md\]\([^)]*\)|prompt\.md)": AI_PROMPT,
    }
    for pattern, new in notion_variants.items():
        text = re.sub(pattern, new, text)

    replacements = {
        LEGACY_TEACHER_HANDOUT: TEACHER_HANDOUT,
        LEGACY_EAR_TRANSCRIPT: EAR_TRANSCRIPT,
        LEGACY_EYE_VISUAL: EYE_VISUAL,
        LEGACY_MERGED_PACK: MERGED_PACK,
        LEGACY_AI_PROMPT: AI_PROMPT,
        LEGACY_AI_NOTE_PREFIX: AI_NOTE_PREFIX,
        PREVIOUS_MERGED_PACK: MERGED_PACK,
        PREVIOUS_SPLIT_DIR: SPLIT_DIR,
    }
    for old, new in replacements.items():
        text = text.replace(old, new)

    def _part_repl(match: re.Match[str]) -> str:
        idx = int(match.group(1))
        return split_part_relpath(idx, total_parts or None)

    text = re.sub(r"parts/part(\d+)\.md", _part_repl, text)
    return text.replace("parts/", f"{SPLIT_DIR}/")


def legacy_to_new_relpaths(out_dir: Path) -> List[tuple[str, str]]:
    """(old relative name, new relative name) pairs for an existing old-layout folder."""
    pairs: List[tuple[str, str]] = [
        (LEGACY_TEACHER_HANDOUT, TEACHER_HANDOUT),
        (LEGACY_EAR_TRANSCRIPT, EAR_TRANSCRIPT),
        (LEGACY_EYE_VISUAL, EYE_VISUAL),
        (LEGACY_MERGED_PACK, MERGED_PACK),
        (LEGACY_AI_PROMPT, AI_PROMPT),
    ]
    legacy_parts = sorted((out_dir / LEGACY_SPLIT_DIR).glob("part*.md"))
    for p in legacy_parts:
        m = re.match(r"part(\d+)\.md$", p.name)
        if not m:
            continue
        idx = int(m.group(1))
        pairs.append((f"{LEGACY_SPLIT_DIR}/{p.name}", split_part_relpath(idx, len(legacy_parts))))
    for p in sorted(out_dir.glob(f"{LEGACY_AI_NOTE_PREFIX}*.md")):
        pairs.append((p.name, AI_NOTE_PREFIX + p.name[len(LEGACY_AI_NOTE_PREFIX):]))
    return pairs


def _part_number(path: Path) -> int:
    m = re.search(r"第(\d+)部分", path.name)
    return int(m.group(1)) if m else 0


def migrate_legacy_output_dir(out_dir: Path) -> int:
    """Upgrade any older layout (English/Chinese v1) to the current Chinese names.

    Idempotent, and never overwrites a file with a different name collision.
    Returns the number of paths changed.
    """
    changed = 0

    # v4.6.0/v4.6.1 -> current clearer names
    prev_merged = out_dir / PREVIOUS_MERGED_PACK
    if prev_merged.exists() and not (out_dir / MERGED_PACK).exists():
        prev_merged.rename(out_dir / MERGED_PACK)
        changed += 1
    prev_split = out_dir / PREVIOUS_SPLIT_DIR
    if prev_split.exists() and prev_split.is_dir() and not (out_dir / SPLIT_DIR).exists():
        prev_split.rename(out_dir / SPLIT_DIR)
        changed += 1

    # v4.5.1 and earlier -> Chinese names
    pairs = legacy_to_new_relpaths(out_dir)
    for old_rel, new_rel in pairs:
        src = out_dir / old_rel
        dst = out_dir / new_rel
        if src.exists() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            changed += 1
    # Remove now-empty legacy parts directory.
    legacy_parts_dir = out_dir / LEGACY_SPLIT_DIR
    if legacy_parts_dir.exists() and legacy_parts_dir.is_dir() and not any(legacy_parts_dir.iterdir()):
        legacy_parts_dir.rmdir()

    # Move status.json into the hidden internal folder (never overwrite an existing one).
    old_status = out_dir / LEGACY_STATUS
    new_status = status_path(out_dir)
    if old_status.exists() and not new_status.exists():
        new_status.parent.mkdir(parents=True, exist_ok=True)
        old_status.rename(new_status)
        changed += 1

    # Update prompt/guide text that references the previous Chinese names.
    for md in list(out_dir.glob("*.md")):
        try:
            text = md.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        new_text = text.replace(PREVIOUS_MERGED_PACK, MERGED_PACK).replace(PREVIOUS_SPLIT_DIR, SPLIT_DIR)
        if new_text != text:
            md.write_text(new_text, encoding="utf-8")
            changed += 1

    # Keep stats.split_parts in sync with the actual split folder.
    if new_status.exists():
        try:
            data = json.loads(new_status.read_text(encoding="utf-8"))
            stats = data.get("stats")
            if isinstance(stats, dict):
                part_dir = out_dir / SPLIT_DIR
                part_files = sorted(part_dir.glob("*.md"), key=_part_number) if part_dir.exists() else []
                if part_files:
                    stats["split_parts"] = [f"{SPLIT_DIR}/{p.name}" for p in part_files]
                elif stats.get("split_parts"):
                    stats["split_parts"] = [
                        re.sub(r"^(?:parts|" + re.escape(PREVIOUS_SPLIT_DIR) + r")/", SPLIT_DIR + "/", sp)
                        for sp in stats.get("split_parts", [])
                    ]
            data["output_layout"] = "chinese-v2"
            new_status.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return changed
