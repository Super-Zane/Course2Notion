"""macOS iCloud Drive auto-locator and placeholder downloader."""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from utils import VIDEO_EXTENSIONS, console


@dataclass
class ICloudCourseFiles:
    video_path: Path
    docx_path: Optional[Path]
    course_dir: Path
    notes_dir: Optional[Path]


def _normalize(text: str) -> str:
    """Remove whitespace and punctuation for resilient Chinese/German folder matching."""
    return re.sub(r"[\s_\-·・/]+", "", text).lower()


def is_icloud_placeholder(path: Path) -> bool:
    """Return True if path is a macOS iCloud stub file like '.video.mp4.icloud'."""
    return path.name.startswith(".") and path.name.endswith(".icloud")


def real_path_from_placeholder(placeholder: Path) -> Path:
    """Convert '.foo.mp4.icloud' -> 'foo.mp4'."""
    name = placeholder.name
    if name.startswith(".") and name.endswith(".icloud"):
        real_name = name[1 : -len(".icloud")]
        return placeholder.with_name(real_name)
    return placeholder


def ensure_icloud_downloaded(
    path: Path,
    timeout_seconds: int = 600,
    poll_interval: float = 2.0,
) -> Path:
    """Wake an iCloud placeholder via `brctl download` and wait until materialized."""
    if not is_icloud_placeholder(path):
        if path.exists():
            return path
        # Check if a placeholder exists for the requested real path
        candidate_placeholder = path.with_name(f".{path.name}.icloud")
        if candidate_placeholder.exists():
            path = candidate_placeholder
        else:
            raise FileNotFoundError(f"iCloud file not found: {path}")

    real_target = real_path_from_placeholder(path)
    console.print(
        f"[yellow]☁️ 检测到 iCloud 云端占位文件，正在调用 brctl download 唤醒下载:[/yellow] {real_target.name}"
    )

    subprocess.run(
        ["brctl", "download", str(path)],
        check=False,
        capture_output=True,
        text=True,
    )

    deadline = time.time() + timeout_seconds
    last_size = -1
    stable_count = 0

    while time.time() < deadline:
        if real_target.exists() and not is_icloud_placeholder(real_target):
            try:
                size = real_target.stat().st_size
            except OSError:
                size = 0
            if size > 0:
                if size == last_size:
                    stable_count += 1
                    if stable_count >= 2:
                        console.print(
                            f"[green]✅ iCloud 文件下载完成:[/green] {real_target} ({size / (1024 * 1024):.1f} MB)"
                        )
                        return real_target
                else:
                    last_size = size
                    stable_count = 0
        time.sleep(poll_interval)

    raise TimeoutError(
        f"等待 iCloud 文件下载超时 ({timeout_seconds}s): {real_target}"
    )


def _match_dir_candidates(
    parent: Path,
    keywords_groups: List[List[str]],
) -> List[Path]:
    """Find child directories whose normalized name matches any keyword group."""
    if not parent.exists() or not parent.is_dir():
        return []

    scored: List[Tuple[int, Path]] = []
    try:
        children = [p for p in parent.iterdir() if p.is_dir() and not p.name.startswith(".")]
    except PermissionError:
        return []

    for child in children:
        norm = _normalize(child.name)
        for priority, keywords in enumerate(keywords_groups):
            if all(_normalize(k) in norm for k in keywords):
                scored.append((priority, child))
                break

    scored.sort(key=lambda item: (item[0], item[1].name))
    return [p for _, p in scored]


def _resolve_target_course_dir(icloud_root: Path, custom_subpath: str = "") -> Path:
    """Resolve the 1-on-1 course folder under iCloud Drive with fuzzy matching."""
    if not icloud_root.exists():
        raise FileNotFoundError(
            f"未找到 macOS iCloud Drive 根目录: {icloud_root}"
        )

    # 1. Explicit subpath override
    if custom_subpath:
        exact = icloud_root / custom_subpath
        if exact.exists() and exact.is_dir():
            return exact

    # 2. Try exact default path first
    default_exact = icloud_root / "德语 B1 备考资料" / "聚趣备考资料" / "1 对 1 课程"
    if default_exact.exists() and default_exact.is_dir():
        return default_exact

    # 3. Fuzzy multi-level traversal:
    # Level 1: 德语 B1 备考资料 / B1备考材料 / 德语B1备考 / B1
    lvl1_candidates = _match_dir_candidates(
        icloud_root,
        [
            ["德语", "b1", "备考"],
            ["b1", "备考"],
            ["b1", "材料"],
            ["德语", "备考"],
        ],
    )

    for lvl1 in lvl1_candidates:
        # Level 2: 聚趣备考资料 / 聚趣 B1 备考资料 / 聚趣
        lvl2_candidates = _match_dir_candidates(
            lvl1,
            [
                ["聚趣", "备考"],
                ["聚趣"],
            ],
        )
        for lvl2 in lvl2_candidates:
            # Level 3: 1 对 1 课程 / 1对1课程 / 1v1
            lvl3_candidates = _match_dir_candidates(
                lvl2,
                [
                    ["1对1", "课程"],
                    ["1对1"],
                    ["1v1"],
                ],
            )
            if lvl3_candidates:
                return lvl3_candidates[0]

    # 4. Fallback bounded breadth-first search (max depth 4) for '1对1课程' under '聚趣'
    for path in icloud_root.rglob("*"):
        try:
            rel_parts = path.relative_to(icloud_root).parts
        except ValueError:
            continue
        if len(rel_parts) > 4:
            continue
        if path.is_dir():
            norm_name = _normalize(path.name)
            norm_full = _normalize("/".join(rel_parts))
            if ("1对1" in norm_name or "1v1" in norm_name) and "聚趣" in norm_full:
                return path

    raise FileNotFoundError(
        "在 iCloud Drive 中未能定位到目标课程目录（尝试匹配：B1备考资料/材料 -> 聚趣备考资料 -> 1 对 1 课程）。"
        "可在 .env 中设置 ICLOUD_TARGET_SUBPATH 指定相对路径。"
    )


def list_media_candidates(directory: Path) -> List[Path]:
    """List video files (including .icloud placeholders) in directory."""
    candidates: List[Path] = []
    if not directory.exists() or not directory.is_dir():
        return candidates

    for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_dir():
            continue
        if is_icloud_placeholder(entry):
            real_p = real_path_from_placeholder(entry)
            if real_p.suffix.lower() in VIDEO_EXTENSIONS:
                candidates.append(entry)
        elif not entry.name.startswith(".") and entry.suffix.lower() in VIDEO_EXTENSIONS:
            candidates.append(entry)
    return candidates


def find_notes_docx(course_dir: Path, video_stem: str = "") -> Tuple[Optional[Path], Optional[Path]]:
    """
    Search child, sibling, and parent directories for a '课堂笔记' folder
    and return (docx_path, notes_dir). Ignores Word temp lock files (~$*).
    """
    search_roots = [
        course_dir,          # child: 1 对 1 课程/课堂笔记
        course_dir.parent,   # sibling: 聚趣 B1 备考资料/课堂笔记
        course_dir.parent.parent,  # parent-sibling: B1备考材料/课堂笔记
    ]

    notes_dirs: List[Path] = []
    for root in search_roots:
        if not root.exists() or not root.is_dir():
            continue
        matches = _match_dir_candidates(root, [["课堂笔记"], ["笔记"]])
        for m in matches:
            if m not in notes_dirs:
                notes_dirs.append(m)

    for notes_dir in notes_dirs:
        docx_candidates: List[Path] = []
        for entry in sorted(notes_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir():
                continue
            if is_icloud_placeholder(entry):
                real_p = real_path_from_placeholder(entry)
                if real_p.name.startswith("~$"):
                    continue
                if real_p.suffix.lower() == ".docx":
                    docx_candidates.append(entry)
            else:
                if entry.name.startswith("~$") or entry.name.startswith("."):
                    continue
                if entry.suffix.lower() == ".docx":
                    docx_candidates.append(entry)

        if docx_candidates:
            # Prefer a docx whose stem matches the video stem if multiple exist
            if video_stem and len(docx_candidates) > 1:
                norm_vid = _normalize(video_stem)
                for cand in docx_candidates:
                    real_stem = real_path_from_placeholder(cand).stem
                    if norm_vid and norm_vid in _normalize(real_stem):
                        return cand, notes_dir
            # Otherwise pick most recently modified (or first sorted)
            docx_candidates.sort(
                key=lambda p: p.stat().st_mtime if p.exists() else 0,
                reverse=True,
            )
            return docx_candidates[0], notes_dir

    return None, None


def locate_icloud_test_files(
    icloud_root: Path,
    custom_subpath: str = "",
    video_index: int = 0,
    download: bool = True,
) -> ICloudCourseFiles:
    """Locate the target iCloud test video and accompanying .docx note."""
    course_dir = _resolve_target_course_dir(icloud_root, custom_subpath)
    videos = list_media_candidates(course_dir)
    if not videos:
        raise FileNotFoundError(f"在目标目录中未找到任何视频文件: {course_dir}")

    if video_index < 0 or video_index >= len(videos):
        raise IndexError(
            f"video_index={video_index} 超出范围，共找到 {len(videos)} 个视频: {[v.name for v in videos]}"
        )

    chosen_video = videos[video_index]
    video_stem = real_path_from_placeholder(chosen_video).stem
    chosen_docx, notes_dir = find_notes_docx(course_dir, video_stem=video_stem)

    if download:
        chosen_video = ensure_icloud_downloaded(chosen_video)
        if chosen_docx is not None:
            chosen_docx = ensure_icloud_downloaded(chosen_docx)

    return ICloudCourseFiles(
        video_path=chosen_video,
        docx_path=chosen_docx,
        course_dir=course_dir,
        notes_dir=notes_dir,
    )
