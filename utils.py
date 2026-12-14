"""Shared utilities for timestamps, status persistence, and logging."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from rich.console import Console

console = Console()

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".flv"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus", ".wma"}
DOC_EXTENSIONS = {".docx", ".pdf", ".pptx", ".txt", ".md"}


def format_timestamp(seconds: float, force_hours: bool = False) -> str:
    """Format seconds as [MM:SS] or [HH:MM:SS] when >= 1 hour or force_hours=True."""
    total_sec = max(0, int(round(seconds)))
    hours, rem = divmod(total_sec, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0 or force_hours:
        return f"[{hours:02d}:{minutes:02d}:{secs:02d}]"
    return f"[{minutes:02d}:{secs:02d}]"


def format_duration_human(seconds: float) -> str:
    """Format duration cleanly for display (e.g. 2h 10m 16s or 42m 15s)."""
    total_sec = max(0, int(round(seconds)))
    hours, rem = divmod(total_sec, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"


def sanitize_filename(name: str) -> str:
    """Make a safe filesystem stem while preserving Chinese/German characters."""
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "untitled"


def load_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")
