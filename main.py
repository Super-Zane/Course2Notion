#!/usr/bin/env python3
"""
course2notion-b1: Local automated workflow for German B1 online course videos + .docx notes.
Free-tier Ear/Eye separation + 3-source alignment + resumable pipeline.
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from rich.panel import Panel
from rich.table import Table
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from config import Settings
from doc_parser import parse_docx_to_markdown
from ear_transcriber import transcribe_ear
from exporter import build_delivery_package
from eye_analyzer import analyze_eye
from icloud_locator import find_notes_docx, locate_icloud_test_files
from media_processor import load_cached_manifest, process_media
from utils import (
    VIDEO_EXTENSIONS,
    console,
    format_duration_human,
    load_json,
    now_iso,
    sanitize_filename,
    save_json,
)


def run_pipeline(
    video_path: Path,
    docx_path: Optional[Path],
    settings: Settings,
    force: bool = False,
    keep_tmp: bool = False,
) -> Path:
    """Execute the full 3-stage resumable course2notion-b1 pipeline."""
    video_path = video_path.expanduser().resolve()
    if not video_path.exists():
        raise FileNotFoundError(f"视频文件不存在: {video_path}")

    if docx_path is not None:
        docx_path = docx_path.expanduser().resolve()
        if not docx_path.exists():
            raise FileNotFoundError(f"课堂笔记 .docx 文件不存在: {docx_path}")

    missing_keys = settings.validate_api_keys()
    if missing_keys:
        raise RuntimeError(
            "缺少必要的免费层 API Key，请先在 .env 中填写以下配置后再运行：\n"
            + "\n".join(f"  - {k}" for k in missing_keys)
        )

    lesson_name = video_path.stem
    safe_stem = sanitize_filename(lesson_name)
    work_root = settings.work_dir / safe_stem
    tmp_dir = work_root / "tmp"
    cache_dir = work_root / "cache"
    status_path = work_root / "status.json"

    work_root.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    status = {} if force else load_json(status_path)
    status.setdefault("lesson_name", lesson_name)
    status.setdefault("source_video", str(video_path))
    status.setdefault("source_docx", str(docx_path) if docx_path else None)
    status.setdefault("started_at", now_iso())
    status.setdefault("stages", {})
    save_json(status_path, status)

    console.print(
        Panel.fit(
            f"[bold cyan]course2notion-b1 自动化流水线启动[/bold cyan]\n"
            f"视频: [white]{video_path}[/white]\n"
            f"讲义: [white]{docx_path if docx_path else '(未提供 .docx)'}[/white]\n"
            f"耳朵引擎: [green]{settings.ear_provider}[/green] | "
            f"眼睛模型池: [magenta]{', '.join(settings.gemini_eye_models)}[/magenta]",
            title="🚀 Pipeline Start",
        )
    )

    # ------------------------------------------------------------------
    # Stage 1A: Parse .docx -> 00_teacher_docx.md
    # ------------------------------------------------------------------
    docx_md_path = cache_dir / "00_teacher_docx.md"
    if docx_md_path.exists() and docx_md_path.stat().st_size > 20 and not force:
        console.print(f"[dim]♻️ [阶段 1A] 复用已解析讲义: {docx_md_path.name}[/dim]")
    else:
        console.print("[bold blue]📄 [阶段 1A] 正在解析老师随堂 .docx 笔记...[/bold blue]")
        docx_content = parse_docx_to_markdown(docx_path, docx_md_path)
        console.print(
            f"[green]✅ 讲义解析完成:[/green] {docx_md_path.name} ({len(docx_content):,} 字)"
        )
    status["stages"]["docx"] = {
        "done": True,
        "updated_at": now_iso(),
        "path": str(docx_md_path),
    }
    save_json(status_path, status)

    # ------------------------------------------------------------------
    # Stage 1B: FFmpeg audio/video separation & chunking
    # ------------------------------------------------------------------
    ear_md_path = cache_dir / "01_ear_transcript.md"
    eye_md_path = cache_dir / "02_eye_visual.md"

    need_ear = force or not (ear_md_path.exists() and ear_md_path.stat().st_size > 100)
    need_eye = force or not (eye_md_path.exists() and eye_md_path.stat().st_size > 100)

    artifacts = None if force else load_cached_manifest(tmp_dir)
    if artifacts is None and (need_ear or need_eye):
        console.print("[bold blue]🎬 [阶段 1B] 正在执行 FFmpeg 音画剥离与切片...[/bold blue]")
        artifacts = process_media(video_path, tmp_dir, settings, force=force)
    elif artifacts is not None:
        console.print(
            f"[dim]♻️ [阶段 1B] 复用已缓存 FFmpeg 产物 ({len(artifacts.eye_chunks)} 个静音分片)[/dim]"
        )

    total_duration = (
        artifacts.total_duration
        if artifacts is not None
        else float(status.get("total_duration") or 0.0)
    )
    if total_duration <= 0:
        from media_processor import probe_duration

        total_duration = probe_duration(video_path)
    status["total_duration"] = total_duration
    status["stages"]["media"] = {
        "done": True,
        "updated_at": now_iso(),
        "duration_seconds": round(total_duration, 2),
        "chunks_count": len(artifacts.eye_chunks) if artifacts else 0,
    }
    save_json(status_path, status)

    # ------------------------------------------------------------------
    # Stage 2: Concurrent Dual-Track Cloud Recognition (Ear + Eye)
    # ------------------------------------------------------------------
    console.print(
        "[bold blue]⚡ [阶段 2] 启动双轨并发云端识别（专职耳朵 ASR + 专职眼睛 Gemini）...[/bold blue]"
    )

    def _run_ear():
        return transcribe_ear(
            audio_path=artifacts.audio_path if artifacts else (tmp_dir / "audio.mp3"),
            total_duration=total_duration,
            output_md_path=ear_md_path,
            settings=settings,
            force=force,
        )

    def _run_eye():
        return analyze_eye(
            chunks=artifacts.eye_chunks if artifacts else [],
            total_duration=total_duration,
            cache_dir=cache_dir,
            output_md_path=eye_md_path,
            settings=settings,
            force=force,
        )

    ear_error: Exception | None = None
    eye_error: Exception | None = None
    ear_meta = None
    eye_meta = None

    with ThreadPoolExecutor(max_workers=2) as pool:
        ear_future = pool.submit(_run_ear)
        eye_future = pool.submit(_run_eye)

        try:
            ear_meta = ear_future.result()
            status["stages"]["ear"] = {
                "done": True,
                "updated_at": now_iso(),
                **ear_meta,
            }
        except Exception as exc:
            ear_error = exc
            status["stages"]["ear"] = {
                "done": False,
                "updated_at": now_iso(),
                "error": str(exc),
            }
            console.print(f"[bold red]❌ 专职耳朵轨道失败:[/bold red] {exc}")

        try:
            eye_meta = eye_future.result()
            status["stages"]["eye"] = {
                "done": True,
                "updated_at": now_iso(),
                **eye_meta,
            }
        except Exception as exc:
            eye_error = exc
            status["stages"]["eye"] = {
                "done": False,
                "updated_at": now_iso(),
                "error": str(exc),
            }
            console.print(f"[bold red]❌ 专职眼睛轨道失败:[/bold red] {exc}")

    save_json(status_path, status)

    if ear_error or eye_error:
        errs = []
        if ear_error:
            errs.append(f"耳朵轨道(ASR): {ear_error}")
        if eye_error:
            errs.append(f"眼睛轨道(Gemini): {eye_error}")
        raise RuntimeError(
            "阶段 2 存在失败轨道（已完成的轨道和分片均已缓存，重跑不会浪费免费额度）：\n"
            + "\n".join(f"  - {e}" for e in errs)
        )

    # ------------------------------------------------------------------
    # Stage 3: Package deliverables & cleanup
    # ------------------------------------------------------------------
    console.print("[bold blue]📦 [阶段 3] 正在打包三源融合交付目录...[/bold blue]")
    out_dir = build_delivery_package(
        lesson_name=lesson_name,
        total_duration=total_duration,
        docx_md_path=docx_md_path,
        ear_md_path=ear_md_path,
        eye_md_path=eye_md_path,
        status_data=status,
        settings=settings,
        tmp_dir=tmp_dir,
        keep_tmp=keep_tmp,
    )

    status["stages"]["export"] = {
        "done": True,
        "updated_at": now_iso(),
        "output_dir": str(out_dir),
    }
    save_json(status_path, status)

    _print_delivery_summary(out_dir, total_duration)
    return out_dir


def _print_delivery_summary(out_dir: Path, total_duration: float) -> None:
    table = Table(title=f"🎉 交付完成：{out_dir.name}")
    table.add_column("文件", style="cyan", no_wrap=True)
    table.add_column("大小 / 字数", style="green")
    table.add_column("路径", style="dim")

    for p in sorted(out_dir.rglob("*")):
        if p.is_dir():
            continue
        rel = p.relative_to(out_dir)
        size_kb = p.stat().st_size / 1024.0
        if p.suffix == ".md":
            chars = len(p.read_text(encoding="utf-8"))
            metric = f"{chars:,} 字 ({size_kb:.1f} KB)"
        else:
            metric = f"{size_kb:.1f} KB"
        table.add_row(str(rel), metric, str(p))

    console.print(table)
    console.print(
        f"[bold green]✅ 课程时长 {format_duration_human(total_duration)} 全部处理完成！[/bold green]\n"
        f"[bold]输出目录：[/bold]{out_dir}"
    )


def _wait_until_file_stable(path: Path, check_interval: float = 2.0, checks: int = 3) -> bool:
    last_size = -1
    stable = 0
    for _ in range(180):
        if not path.exists():
            return False
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if size > 0 and size == last_size:
            stable += 1
            if stable >= checks:
                return True
        else:
            last_size = size
            stable = 0
        time.sleep(check_interval)
    return False


def watch_directory(
    watch_dir: Path,
    settings: Settings,
    force: bool = False,
    keep_tmp: bool = False,
) -> None:
    """Watch a folder for newly added videos and run the pipeline automatically."""
    watch_dir = watch_dir.expanduser().resolve()
    watch_dir.mkdir(parents=True, exist_ok=True)
    processed: set[Path] = set()

    def _handle_video(v_path: Path) -> None:
        v_path = v_path.resolve()
        if v_path in processed or v_path.name.startswith("."):
            return
        if v_path.suffix.lower() not in VIDEO_EXTENSIONS:
            return
        console.print(f"[cyan]👀 检测到新视频:[/cyan] {v_path.name}，等待写入稳定...")
        if not _wait_until_file_stable(v_path):
            console.print(f"[yellow]⚠️ 文件不稳定或已移除，跳过:[/yellow] {v_path}")
            return
        processed.add(v_path)
        docx_path, _ = find_notes_docx(v_path.parent, video_stem=v_path.stem)
        if docx_path is None:
            same_stem_docx = v_path.with_suffix(".docx")
            if same_stem_docx.exists():
                docx_path = same_stem_docx
        try:
            run_pipeline(
                video_path=v_path,
                docx_path=docx_path,
                settings=settings,
                force=force,
                keep_tmp=keep_tmp,
            )
        except Exception as exc:
            console.print(f"[bold red]❌ 处理失败 ({v_path.name}):[/bold red] {exc}")

    class _VideoEventHandler(FileSystemEventHandler):
        def on_created(self, event):
            if not event.is_directory:
                _handle_video(Path(event.src_path))

        def on_moved(self, event):
            if not event.is_directory:
                _handle_video(Path(event.dest_path))

    console.print(
        Panel.fit(
            f"[bold cyan]👀 目录监控模式已启动[/bold cyan]\n"
            f"监控目录: [white]{watch_dir}[/white]\n"
            f"将视频（及可选同名 .docx 或 课堂笔记/*.docx）拖入该目录即可自动触发处理。\n"
            f"按 Ctrl+C 停止监控。",
            title="Watch Mode",
        )
    )

    observer = Observer()
    observer.schedule(_VideoEventHandler(), str(watch_dir), recursive=False)
    observer.start()
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        console.print("\n[yellow]⏹️ 已停止目录监控。[/yellow]")
        observer.stop()
    observer.join()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="course2notion-b1",
        description="德语 B1 网课视频 + 随堂 .docx 三源融合自动化工作流（免费层耳眼分离）",
    )
    parser.add_argument(
        "video",
        nargs="?",
        type=Path,
        help="单文件模式：待处理的视频文件路径 (.mp4/.mkv/.mov/.webm/.flv)",
    )
    parser.add_argument(
        "--doc",
        type=Path,
        default=None,
        help="配套随堂 .docx 笔记路径（可选；省略时将自动尝试查找同级/课堂笔记目录）",
    )
    parser.add_argument(
        "--test-icloud",
        action="store_true",
        help="自动定位 macOS iCloud Drive 中的真实 1对1 课程视频与课堂笔记并运行全流程",
    )
    parser.add_argument(
        "--dry-run-icloud",
        action="store_true",
        help="仅测试 iCloud 路径定位与文件检测，不调用任何云端 API",
    )
    parser.add_argument(
        "--video-index",
        type=int,
        default=0,
        help="当 iCloud 课程目录有多个视频时指定索引（默认 0）",
    )
    parser.add_argument(
        "--watch",
        type=Path,
        default=None,
        help="目录监控模式：监听指定文件夹（例如 ./inbox）自动处理新放入的视频",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略断点续传缓存，强制重新执行全部阶段",
    )
    parser.add_argument(
        "--keep-tmp",
        action="store_true",
        help="完成后保留 work/<视频名>/tmp/ 下的临时音视频切片",
    )
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    settings = Settings.load()

    try:
        if args.dry_run_icloud:
            located = locate_icloud_test_files(
                icloud_root=settings.icloud_root,
                custom_subpath=settings.icloud_target_subpath,
                video_index=args.video_index,
                download=False,
            )
            console.print(
                Panel.fit(
                    f"[bold green]✅ iCloud 真实课程定位成功（Dry-Run）[/bold green]\n"
                    f"课程目录: {located.course_dir}\n"
                    f"目标视频: {located.video_path}\n"
                    f"笔记目录: {located.notes_dir}\n"
                    f"目标讲义: {located.docx_path}",
                    title="☁️ iCloud Locator",
                )
            )
            return 0

        if args.test_icloud:
            located = locate_icloud_test_files(
                icloud_root=settings.icloud_root,
                custom_subpath=settings.icloud_target_subpath,
                video_index=args.video_index,
                download=True,
            )
            console.print(
                f"[green]☁️ 已定位 iCloud 课程视频:[/green] {located.video_path}\n"
                f"[green]☁️ 已定位 iCloud 课堂笔记:[/green] {located.docx_path}"
            )
            run_pipeline(
                video_path=located.video_path,
                docx_path=located.docx_path,
                settings=settings,
                force=args.force,
                keep_tmp=args.keep_tmp,
            )
            return 0

        if args.watch is not None:
            watch_directory(
                watch_dir=args.watch,
                settings=settings,
                force=args.force,
                keep_tmp=args.keep_tmp,
            )
            return 0

        if args.video is not None:
            docx_path = args.doc
            if docx_path is None:
                auto_docx, _ = find_notes_docx(
                    args.video.expanduser().resolve().parent,
                    video_stem=args.video.stem,
                )
                if auto_docx is not None:
                    console.print(f"[cyan]📄 自动匹配到配套课堂笔记:[/cyan] {auto_docx}")
                    docx_path = auto_docx
            run_pipeline(
                video_path=args.video,
                docx_path=docx_path,
                settings=settings,
                force=args.force,
                keep_tmp=args.keep_tmp,
            )
            return 0

        parser.print_help()
        return 1
    except Exception as exc:
        console.print(f"\n[bold red]❌ 运行中止:[/bold red] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
