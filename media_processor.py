"""Stage 1B: FFmpeg audio extraction and muted chunked video generation."""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import List

from config import Settings
from run_control import TaskCancelled, get_gate, wait_if_paused
from utils import console, format_duration_human, load_json, save_json


@dataclass
class VideoChunk:
    index: int
    path: Path
    offset_seconds: float
    duration_seconds: float


@dataclass
class MediaArtifacts:
    source_video: Path
    total_duration: float
    audio_path: Path
    eye_chunks: List[VideoChunk]


def probe_duration(video_path: Path) -> float:
    """Return exact media duration in seconds using ffprobe."""
    wait_if_paused()
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)
    duration = float(data["format"]["duration"])
    if duration <= 0:
        raise ValueError(f"无效的视频时长 ({duration}s): {video_path}")
    return duration


def _run_ffmpeg(cmd: List[str], label: str) -> None:
    """Run FFmpeg while honouring queue pause/resume/delete.

    FFmpeg runs in its own process group.  On pause the group receives SIGSTOP,
    on resume SIGCONT and on task deletion SIGTERM, so even long media jobs
    react immediately rather than waiting for FFmpeg to finish.
    """
    gate = get_gate()
    if gate is not None:
        gate.wait_if_paused()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    registered = False
    try:
        if gate is not None:
            gate.register_process(proc)
            registered = True
        while True:
            try:
                _stdout, stderr = proc.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if gate is not None and gate.cancelled:
                    gate.terminate_process(proc)
                    try:
                        proc.communicate(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
                    raise TaskCancelled("任务已取消")
    except TaskCancelled:
        raise
    finally:
        if proc.poll() is None:
            # Cancelled or interrupted mid-encode: never leave an orphan FFmpeg.
            if gate is not None:
                gate.terminate_process(proc)
            else:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        if gate is not None and registered:
            gate.unregister_process(proc)
    if gate is not None:
        gate.wait_if_paused()
    if proc.returncode != 0:
        err_tail = "\n".join((stderr or "").strip().splitlines()[-15:])
        raise RuntimeError(f"FFmpeg 失败 [{label}] (code={proc.returncode}):\n{err_tail}")


def _extract_audio(video_path: Path, audio_path: Path, force: bool = False) -> Path:
    if audio_path.exists() and audio_path.stat().st_size > 1024 and not force:
        console.print(f"[dim]♻️ 复用已提取音轨: {audio_path.name}[/dim]")
        return audio_path

    tmp_out = audio_path.with_suffix(".tmp.mp3")
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "64k",
        str(tmp_out),
    ]
    console.print(f"[cyan]🎧 正在提取专职耳朵音轨:[/cyan] {audio_path.name}")
    _run_ffmpeg(cmd, f"audio:{audio_path.name}")
    tmp_out.replace(audio_path)
    size_mb = audio_path.stat().st_size / (1024 * 1024)
    console.print(f"[green]✅ 音轨提取完成:[/green] {audio_path.name} ({size_mb:.1f} MB)")
    return audio_path


def _extract_eye_chunk(
    video_path: Path,
    chunk: VideoChunk,
    eye_fps: float,
    force: bool = False,
    scene_detect: bool = True,
    scene_threshold: float = 0.025,
    scene_heartbeat_seconds: int = 15,
) -> VideoChunk:
    if chunk.path.exists() and chunk.path.stat().st_size > 1024 and not force:
        console.print(f"[dim]♻️ 复用已切片静音视频: {chunk.path.name}[/dim]")
        return chunk

    tmp_out = chunk.path.with_suffix(".tmp.mp4")
    if scene_detect:
        # Smart Scene Change Detection + periodic heartbeat with VFR to preserve exact real timestamps!
        vf_filter = (
            f"select='eq(n,0)+gt(scene,{scene_threshold})+gte(t-prev_selected_t,{scene_heartbeat_seconds})',"
            f"scale='min(1280,iw)':-2"
        )
        fps_args = ["-fps_mode", "vfr"]
        mode_desc = f"智能场景抽帧(th={scene_threshold}, hb={scene_heartbeat_seconds}s)"
    else:
        vf_filter = f"fps={eye_fps},scale='min(1280,iw)':-2"
        fps_args = []
        mode_desc = f"固定抽帧({eye_fps}fps)"

    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-ss",
        f"{chunk.offset_seconds:.3f}",
        "-i",
        str(video_path),
        "-t",
        f"{chunk.duration_seconds:.3f}",
        "-an",  # Strictly strip all audio tracks for Dedicated Eye
        "-vf",
        vf_filter,
        *fps_args,
        "-c:v",
        "libx264",
        "-crf",
        "28",
        "-preset",
        "fast",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(tmp_out),
    ]
    console.print(
        f"[cyan]👁️ 正在生成静音眼睛分片 {chunk.index:02d} [{mode_desc}]:[/cyan] "
        f"{chunk.path.name} (offset={format_duration_human(chunk.offset_seconds)}, "
        f"len={format_duration_human(chunk.duration_seconds)})"
    )
    _run_ffmpeg(cmd, f"eye_part_{chunk.index:02d}")
    tmp_out.replace(chunk.path)
    size_mb = chunk.path.stat().st_size / (1024 * 1024)
    console.print(
        f"[green]✅ 静音分片完成:[/green] {chunk.path.name} ({size_mb:.1f} MB)"
    )
    return chunk


def process_media(
    video_path: Path,
    tmp_dir: Path,
    settings: Settings,
    force: bool = False,
) -> MediaArtifacts:
    """
    Split source video into:
      - tmp_dir/audio.mp3 (16kHz mono 64kbps)
      - tmp_dir/video_eye_partXX.mp4 (muted, <=1280px wide, EYE_FPS, chunked by CHUNK_MINUTES)
    """
    tmp_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_dir / "media_manifest.json"

    total_duration = probe_duration(video_path)
    chunk_seconds = max(60, settings.chunk_minutes * 60)

    audio_path = tmp_dir / "audio.mp3"
    chunks: List[VideoChunk] = []

    offset = 0.0
    idx = 1
    while offset < total_duration - 0.5:
        remaining = total_duration - offset
        seg_len = min(float(chunk_seconds), remaining)
        chunks.append(
            VideoChunk(
                index=idx,
                path=tmp_dir / f"video_eye_part{idx:02d}.mp4",
                offset_seconds=offset,
                duration_seconds=seg_len,
            )
        )
        offset += seg_len
        idx += 1

    console.print(
        f"[bold blue]🎬 视频总时长:[/bold blue] {format_duration_human(total_duration)} "
        f"({total_duration:.1f}s) → 分为 [bold]{len(chunks)}[/bold] 个静音眼睛分片 "
        f"(FPS={settings.eye_fps}, 每片上限={settings.chunk_minutes}分钟)"
    )

    # Run audio extraction and eye chunking concurrently (cap workers to avoid saturating CPU)
    max_workers = min(4, 1 + len(chunks))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_extract_audio, video_path, audio_path, force)]
        for ch in chunks:
            futures.append(
                pool.submit(
                    _extract_eye_chunk,
                    video_path,
                    ch,
                    settings.eye_fps,
                    force,
                    settings.scene_detect,
                    settings.scene_threshold,
                    settings.scene_heartbeat_seconds,
                )
            )
        for fut in as_completed(futures):
            fut.result()

    # Save manifest for resumability
    manifest_data = {
        "source_video": str(video_path),
        "total_duration": total_duration,
        "eye_fps": settings.eye_fps,
        "chunk_minutes": settings.chunk_minutes,
        "audio_path": str(audio_path),
        "eye_chunks": [
            {
                "index": c.index,
                "path": str(c.path),
                "offset_seconds": c.offset_seconds,
                "duration_seconds": c.duration_seconds,
            }
            for c in chunks
        ],
    }
    save_json(manifest_path, manifest_data)

    return MediaArtifacts(
        source_video=video_path,
        total_duration=total_duration,
        audio_path=audio_path,
        eye_chunks=chunks,
    )


def process_audio_only(
    audio_source: Path,
    tmp_dir: Path,
    force: bool = False,
) -> MediaArtifacts:
    """Normalize an audio-only input (mp3/m4a/wav/etc.) into 16kHz mono 64kbps audio.mp3."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    total_duration = probe_duration(audio_source)
    audio_path = tmp_dir / "audio.mp3"
    _extract_audio(audio_source, audio_path, force=force)
    return MediaArtifacts(
        source_video=audio_source,
        total_duration=total_duration,
        audio_path=audio_path,
        eye_chunks=[],
    )


def load_cached_manifest(tmp_dir: Path) -> MediaArtifacts | None:
    """Reload MediaArtifacts from media_manifest.json if all files still exist."""
    manifest_path = tmp_dir / "media_manifest.json"
    data = load_json(manifest_path)
    if not data:
        return None
    try:
        audio_path = Path(data["audio_path"])
        if not audio_path.exists():
            return None
        chunks: List[VideoChunk] = []
        for item in data["eye_chunks"]:
            p = Path(item["path"])
            if not p.exists():
                return None
            chunks.append(
                VideoChunk(
                    index=int(item["index"]),
                    path=p,
                    offset_seconds=float(item["offset_seconds"]),
                    duration_seconds=float(item["duration_seconds"]),
                )
            )
        return MediaArtifacts(
            source_video=Path(data["source_video"]),
            total_duration=float(data["total_duration"]),
            audio_path=audio_path,
            eye_chunks=chunks,
        )
    except (KeyError, TypeError, ValueError):
        return None
