#!/usr/bin/env python3
"""
course2notion-b1 Native macOS Desktop GUI (powered by pywebview / WKWebView).
Drag & drop Video / Audio / PDF / Docx / PPTX -> Confirm -> Live Progress -> Claim .md files!
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

import webview
from webview.dom import DOMEventHandler

from config import Settings, save_user_env
from doc_parser import parse_materials_to_markdown
from ear_transcriber import transcribe_ear
from exporter import build_delivery_package
from eye_analyzer import analyze_eye
from icloud_locator import ensure_icloud_downloaded, locate_icloud_test_files
from media_processor import load_cached_manifest, process_audio_only, process_media
from utils import (
    AUDIO_EXTENSIONS,
    DOC_EXTENSIONS,
    VIDEO_EXTENSIONS,
    format_duration_human,
    load_json,
    now_iso,
    sanitize_filename,
    save_json,
)

ALL_SUPPORTED = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS | DOC_EXTENSIONS


def _copy_to_clipboard(text: str) -> None:
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)


def _classify_path(p: Path) -> Optional[str]:
    ext = p.suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    if ext in DOC_EXTENSIONS:
        return "doc"
    return None


def _human_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


class Course2NotionAPI:
    """Python backend exposed to the WKWebView UI."""

    def __init__(self, initial_paths: Optional[List[str]] = None) -> None:
        self.settings = Settings.load()
        self.window: Optional[webview.Window] = None
        self._lock = threading.Lock()
        self.staged_files: List[Dict[str, Any]] = []
        self.job: Dict[str, Any] = {
            "status": "idle",  # idle | running | done | error
            "progress": 0,
            "headline": "准备就绪",
            "stages": {
                "doc": "pending",
                "media": "pending",
                "cloud": "pending",
                "export": "pending",
            },
            "logs": [],
            "error": "",
            "output_dir": "",
            "deliverables": [],
        }

        if initial_paths:
            self.add_paths(initial_paths)

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.job["logs"].append(f"[{ts}] {msg}")
            if len(self.job["logs"]) > 200:
                self.job["logs"] = self.job["logs"][-200:]

    def _set_job(self, **kwargs: Any) -> None:
        with self._lock:
            self.job.update(kwargs)

    def _set_stage(self, stage: str, state: str) -> None:
        with self._lock:
            self.job["stages"][stage] = state

    # ------------------------------------------------------------------
    # File staging APIs
    # ------------------------------------------------------------------
    def add_paths(self, raw_paths: List[str]) -> Dict[str, Any]:
        added = 0
        skipped: List[str] = []
        existing = {item["path"] for item in self.staged_files}

        expanded: List[Path] = []
        for rp in raw_paths:
            if not rp:
                continue
            p = Path(rp).expanduser().resolve()
            if not p.exists():
                continue
            if p.is_dir():
                for child in sorted(p.iterdir()):
                    if child.is_file() and not child.name.startswith(".") and not child.name.startswith("~$"):
                        expanded.append(child)
            elif p.is_file() and not p.name.startswith("~$"):
                expanded.append(p)

        for p in expanded:
            kind = _classify_path(p)
            if kind is None:
                skipped.append(p.name)
                continue
            sp = str(p)
            if sp in existing:
                continue
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            self.staged_files.append(
                {
                    "path": sp,
                    "name": p.name,
                    "kind": kind,
                    "ext": p.suffix.lower().lstrip("."),
                    "size_human": _human_size(size),
                }
            )
            existing.add(sp)
            added += 1

        return {
            "files": self.staged_files,
            "added": added,
            "skipped": skipped,
        }

    def remove_file(self, path: str) -> List[Dict[str, Any]]:
        self.staged_files = [f for f in self.staged_files if f["path"] != path]
        return self.staged_files

    def clear_files(self) -> List[Dict[str, Any]]:
        self.staged_files = []
        return self.staged_files

    def get_staged_files(self) -> List[Dict[str, Any]]:
        return self.staged_files

    def pick_files(self) -> Dict[str, Any]:
        if self.window is None:
            return {"files": self.staged_files, "added": 0, "skipped": []}
        file_types = (
            "课程素材 (*.mp4;*.mkv;*.mov;*.webm;*.flv;*.mp3;*.m4a;*.wav;*.aac;*.flac;*.ogg;*.docx;*.pdf;*.pptx;*.txt;*.md)",
            "所有文件 (*.*)",
        )
        dialog_type = getattr(webview, "FileDialog", None)
        open_const = dialog_type.OPEN if dialog_type else webview.OPEN_DIALOG
        result = self.window.create_file_dialog(
            open_const,
            allow_multiple=True,
            file_types=file_types,
        )
        if not result:
            return {"files": self.staged_files, "added": 0, "skipped": []}
        return self.add_paths(list(result))

    def load_icloud_course(self) -> Dict[str, Any]:
        try:
            self.settings = Settings.load()
            loc = locate_icloud_test_files(
                icloud_root=self.settings.icloud_root,
                custom_subpath=self.settings.icloud_target_subpath,
                download=True,
            )
            paths = [str(loc.video_path)]
            if loc.docx_path is not None:
                paths.append(str(loc.docx_path))
            res = self.add_paths(paths)
            res["ok"] = True
            res["message"] = f"已加载 iCloud 课程：{loc.video_path.name}"
            return res
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc),
                "files": self.staged_files,
            }

    # ------------------------------------------------------------------
    # Pipeline execution
    # ------------------------------------------------------------------
    def start_job(self, force: bool = False, keep_tmp: bool = False) -> Dict[str, Any]:
        with self._lock:
            if self.job["status"] == "running":
                return {"ok": False, "error": "已有任务正在运行中"}

        self.settings = Settings.load()
        missing = self.settings.validate_api_keys()
        if missing:
            return {
                "ok": False,
                "error": "请在 .env 中填写以下 API Key：" + ", ".join(missing),
            }

        videos = [Path(f["path"]) for f in self.staged_files if f["kind"] == "video"]
        audios = [Path(f["path"]) for f in self.staged_files if f["kind"] == "audio"]
        docs = [Path(f["path"]) for f in self.staged_files if f["kind"] == "doc"]

        if not videos and not audios and not docs:
            return {"ok": False, "error": "请先拖入至少一个视频、音频或讲义文件"}

        with self._lock:
            self.job = {
                "status": "running",
                "progress": 5,
                "headline": "正在初始化任务...",
                "stages": {
                    "doc": "pending",
                    "media": "pending",
                    "cloud": "pending",
                    "export": "pending",
                },
                "logs": [],
                "error": "",
                "output_dir": "",
                "deliverables": [],
            }

        t = threading.Thread(
            target=self._run_worker,
            args=(videos, audios, docs, bool(force), bool(keep_tmp)),
            daemon=True,
        )
        t.start()
        return {"ok": True}

    def _run_worker(
        self,
        videos: List[Path],
        audios: List[Path],
        docs: List[Path],
        force: bool,
        keep_tmp: bool,
    ) -> None:
        try:
            primary_media = videos[0] if videos else (audios[0] if audios else None)
            is_video = bool(videos)
            is_audio_only = (not is_video) and bool(audios)

            lesson_name = (
                primary_media.stem
                if primary_media is not None
                else (docs[0].stem if docs else "B1_Course")
            )
            safe_stem = sanitize_filename(lesson_name)
            work_root = self.settings.work_dir / safe_stem
            tmp_dir = work_root / "tmp"
            cache_dir = work_root / "cache"
            status_path = work_root / "status.json"
            work_root.mkdir(parents=True, exist_ok=True)
            cache_dir.mkdir(parents=True, exist_ok=True)

            status = {} if force else load_json(status_path)
            status.setdefault("lesson_name", lesson_name)
            status.setdefault("source_video", str(primary_media) if primary_media else None)
            status.setdefault("source_docs", [str(d) for d in docs])
            status.setdefault("started_at", now_iso())
            status.setdefault("stages", {})
            save_json(status_path, status)

            # ---- Stage 1A: Parse all reference docs (docx / pdf / pptx / txt / md) ----
            self._set_stage("doc", "running")
            self._set_job(progress=12, headline="阶段 1/4：正在解析随堂讲义（Docx / PDF / PPTX）...")
            self._log(f"开始解析 {len(docs)} 份讲义资料...")
            docx_md_path = cache_dir / "00_teacher_docx.md"
            doc_text = parse_materials_to_markdown(docs, docx_md_path)
            self._log(f"✅ 讲义解析完成：00_teacher_docx.md（{len(doc_text):,} 字）")
            self._set_stage("doc", "done")
            status["stages"]["docx"] = {"done": True, "updated_at": now_iso()}
            save_json(status_path, status)

            # ---- Stage 1B: FFmpeg media processing ----
            ear_md_path = cache_dir / "01_ear_transcript.md"
            eye_md_path = cache_dir / "02_eye_visual.md"
            artifacts = None
            total_duration = 0.0

            self._set_stage("media", "running")
            if primary_media is None:
                self._log("ℹ️ 纯文档模式：未包含音视频，跳过 FFmpeg 预处理。")
                self._set_stage("media", "done")
                self._set_job(progress=40, headline="纯文档模式：跳过音视频预处理")
            elif is_audio_only:
                self._set_job(progress=25, headline="阶段 2/4：正在规范化音频轨...")
                self._log(f"🎧 纯音频模式：提取标准化音轨 ({primary_media.name})...")
                artifacts = process_audio_only(primary_media, tmp_dir, force=force)
                total_duration = artifacts.total_duration
                self._log(f"✅ 音频处理完成，时长 {format_duration_human(total_duration)}")
                self._set_stage("media", "done")
            else:
                self._set_job(progress=25, headline="阶段 2/4：FFmpeg 正在并发剥离音轨与静音分片...")
                need_ear = force or not (ear_md_path.exists() and ear_md_path.stat().st_size > 100)
                need_eye = force or not (eye_md_path.exists() and eye_md_path.stat().st_size > 100)
                artifacts = None if force else load_cached_manifest(tmp_dir)
                if artifacts is None and (need_ear or need_eye):
                    self._log(f"🎬 FFmpeg 正在处理视频：{primary_media.name}")
                    artifacts = process_media(primary_media, tmp_dir, self.settings, force=force)
                elif artifacts is not None:
                    self._log(f"♻️ 复用已缓存 FFmpeg 产物（{len(artifacts.eye_chunks)} 个静音分片）")
                total_duration = (
                    artifacts.total_duration
                    if artifacts is not None
                    else float(status.get("total_duration") or 0.0)
                )
                self._log(f"✅ 音画预处理完成，总时长 {format_duration_human(total_duration)}")
                self._set_stage("media", "done")

            status["total_duration"] = total_duration
            save_json(status_path, status)

            # ---- Stage 2: Cloud Recognition (Ear + Eye) ----
            self._set_stage("cloud", "running")
            if primary_media is None:
                ear_md_path.write_text(
                    "# 专职耳朵 (01_ear_transcript)\n\n> 本次为纯文档模式，无音频输入。\n",
                    encoding="utf-8",
                )
                eye_md_path.write_text(
                    "# 专职眼睛 (02_eye_visual)\n\n> 本次为纯文档模式，无视频画面输入。\n",
                    encoding="utf-8",
                )
                self._set_stage("cloud", "done")
            elif is_audio_only:
                self._set_job(
                    progress=55,
                    headline=f"阶段 3/4：专职耳朵 ({self.settings.ear_provider}) 正在逐字听写...",
                )
                self._log(f"🎧 启动专职耳朵 ASR ({self.settings.ear_provider})...")
                ear_meta = transcribe_ear(
                    audio_path=artifacts.audio_path,
                    total_duration=total_duration,
                    output_md_path=ear_md_path,
                    settings=self.settings,
                    force=force,
                )
                self._log(f"✅ 专职耳朵完成（{ear_meta.get('char_count', 0):,} 字）")
                eye_md_path.write_text(
                    "# 专职眼睛 (02_eye_visual)\n\n> 本次为纯音频输入，无视频 PPT/板书画面。\n",
                    encoding="utf-8",
                )
                status["stages"]["ear"] = {"done": True, "updated_at": now_iso(), **ear_meta}
                status["stages"]["eye"] = {"done": True, "skipped": True, "updated_at": now_iso()}
                self._set_stage("cloud", "done")
            else:
                self._set_job(
                    progress=50,
                    headline="阶段 3/4：双轨并发云端识别中（耳朵 ASR + 眼睛 Gemini）...",
                )
                self._log("⚡ 启动双轨并发：AssemblyAI/Deepgram 耳朵 + Gemini 免费模型池眼睛...")

                def _ear():
                    res = transcribe_ear(
                        audio_path=artifacts.audio_path if artifacts else (tmp_dir / "audio.mp3"),
                        total_duration=total_duration,
                        output_md_path=ear_md_path,
                        settings=self.settings,
                        force=force,
                    )
                    self._log(f"✅ 专职耳朵听写完成（{res.get('char_count', 0):,} 字）")
                    self._set_job(progress=72)
                    return res

                def _eye():
                    res = analyze_eye(
                        chunks=artifacts.eye_chunks if artifacts else [],
                        total_duration=total_duration,
                        cache_dir=cache_dir,
                        output_md_path=eye_md_path,
                        settings=self.settings,
                        force=force,
                    )
                    self._log(f"✅ 专职眼睛画面识别完成（{res.get('char_count', 0):,} 字）")
                    self._set_job(progress=88)
                    return res

                ear_err = None
                eye_err = None
                with ThreadPoolExecutor(max_workers=2) as pool:
                    f_ear = pool.submit(_ear)
                    f_eye = pool.submit(_eye)
                    try:
                        ear_meta = f_ear.result()
                        status["stages"]["ear"] = {"done": True, "updated_at": now_iso(), **ear_meta}
                    except Exception as exc:
                        ear_err = exc
                        self._log(f"❌ 耳朵轨道失败: {exc}")
                    try:
                        eye_meta = f_eye.result()
                        status["stages"]["eye"] = {"done": True, "updated_at": now_iso(), **eye_meta}
                    except Exception as exc:
                        eye_err = exc
                        self._log(f"❌ 眼睛轨道失败: {exc}")

                save_json(status_path, status)
                if ear_err or eye_err:
                    msgs = []
                    if ear_err:
                        msgs.append(f"耳朵轨道: {ear_err}")
                    if eye_err:
                        msgs.append(f"眼睛轨道: {eye_err}")
                    raise RuntimeError(" | ".join(msgs))
                self._set_stage("cloud", "done")

            # ---- Stage 3: Export & Package ----
            self._set_stage("export", "running")
            self._set_job(progress=92, headline="阶段 4/4：正在打包三源融合交付包与 ChatGPT 提示词...")
            out_dir = build_delivery_package(
                lesson_name=lesson_name,
                total_duration=total_duration,
                docx_md_path=docx_md_path,
                ear_md_path=ear_md_path,
                eye_md_path=eye_md_path,
                status_data=status,
                settings=self.settings,
                tmp_dir=tmp_dir,
                keep_tmp=keep_tmp,
            )
            self._set_stage("export", "done")
            deliverables = self._scan_deliverables(out_dir)
            self._log(f"🎉 全部完成！输出目录：{out_dir}")
            self._set_job(
                status="done",
                progress=100,
                headline=f"🎉 转录完成！共生成 {len(deliverables)} 份 Markdown 文件，可直接一键领取",
                output_dir=str(out_dir),
                deliverables=deliverables,
            )
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    f'display notification "《{lesson_name}》转录完成，快去领取 MD 笔记吧！" with title "course2notion-b1"',
                ],
                check=False,
            )
        except Exception as exc:
            self._log(f"❌ 任务出错：{exc}")
            self._set_job(
                status="error",
                headline="运行遇到错误（已完成阶段已自动缓存，可直接重试）",
                error=str(exc),
            )

    def get_job_status(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.job))

    # ------------------------------------------------------------------
    # Claim Deliverables & History
    # ------------------------------------------------------------------
    def _scan_deliverables(self, out_dir: Path) -> List[Dict[str, Any]]:
        if not out_dir.exists():
            return []
        order_priority = {
            "03_chatgpt_prompt.md": 1,
            "04_merged_pack.md": 2,
            "00_teacher_docx.md": 4,
            "01_ear_transcript.md": 5,
            "02_eye_visual.md": 6,
        }
        items: List[Dict[str, Any]] = []
        for p in sorted(out_dir.rglob("*.md")):
            rel = str(p.relative_to(out_dir))
            try:
                text = p.read_text(encoding="utf-8")
                chars = len(text)
            except OSError:
                chars = 0
            prio = order_priority.get(rel, 3 if rel.startswith("parts/") else 9)
            label_map = {
                "03_chatgpt_prompt.md": "ChatGPT / AI 专用提示词",
                "04_merged_pack.md": "三源融合完整合集包",
                "00_teacher_docx.md": "随堂讲义解析基准",
                "01_ear_transcript.md": "专职耳朵音频逐字稿",
                "02_eye_visual.md": "专职眼睛 PPT/板书记录",
            }
            desc = label_map.get(rel, f"超长自动切分段 ({p.name})" if rel.startswith("parts/") else p.name)
            items.append(
                {
                    "rel": rel,
                    "name": p.name,
                    "path": str(p),
                    "desc": desc,
                    "chars": chars,
                    "size_human": _human_size(p.stat().st_size),
                    "priority": prio,
                }
            )
        items.sort(key=lambda x: (x["priority"], x["rel"]))
        return items

    def list_history(self) -> List[Dict[str, Any]]:
        out_root = self.settings.output_dir
        if not out_root.exists():
            return []
        entries: List[Dict[str, Any]] = []
        for d in sorted(out_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not d.is_dir() or d.name.startswith("."):
                continue
            st = load_json(d / "status.json")
            stats = st.get("stats", {})
            entries.append(
                {
                    "name": d.name,
                    "path": str(d),
                    "duration": stats.get("duration_human", ""),
                    "merged_chars": stats.get("merged_chars", 0),
                    "completed_at": st.get("completed_at", ""),
                    "deliverables": self._scan_deliverables(d),
                }
            )
        return entries

    def copy_file_content(self, path: str) -> Dict[str, Any]:
        p = Path(path)
        if not p.exists():
            return {"ok": False, "error": "文件不存在"}
        text = p.read_text(encoding="utf-8")
        _copy_to_clipboard(text)
        return {"ok": True, "chars": len(text), "name": p.name}

    def read_file_preview(self, path: str) -> Dict[str, Any]:
        p = Path(path)
        if not p.exists():
            return {"ok": False, "error": "文件不存在"}
        text = p.read_text(encoding="utf-8")
        preview = text[:8000] + ("\n\n...（预览已截断，请点击复制或打开完整文件）" if len(text) > 8000 else "")
        return {"ok": True, "name": p.name, "chars": len(text), "content": preview}

    def open_in_finder(self, path: str) -> Dict[str, Any]:
        p = Path(path)
        if not p.exists():
            return {"ok": False, "error": "路径不存在"}
        if p.is_file():
            subprocess.run(["open", "-R", str(p)], check=False)
        else:
            subprocess.run(["open", str(p)], check=False)
        return {"ok": True}

    def open_file_default(self, path: str) -> Dict[str, Any]:
        p = Path(path)
        if not p.exists():
            return {"ok": False, "error": "文件不存在"}
        subprocess.run(["open", str(p)], check=False)
        return {"ok": True}

    # ------------------------------------------------------------------
    # In-App Settings API
    # ------------------------------------------------------------------
    def get_settings(self) -> Dict[str, Any]:
        self.settings = Settings.load()
        return {
            "ear_provider": self.settings.ear_provider,
            "assemblyai_api_key": self.settings.assemblyai_api_key,
            "assemblyai_speech_models": ",".join(self.settings.assemblyai_speech_models),
            "deepgram_api_key": self.settings.deepgram_api_key,
            "gemini_api_key": self.settings.gemini_api_key,
            "gemini_eye_models": ",".join(self.settings.gemini_eye_models),
            "eye_fps": str(self.settings.eye_fps),
            "chunk_minutes": str(self.settings.chunk_minutes),
            "max_merged_chars": str(self.settings.max_merged_chars),
            "output_dir": str(self.settings.output_dir),
            "env_path": str(self.settings.env_path),
            "missing_keys": self.settings.validate_api_keys(),
        }

    def save_settings(self, form: Dict[str, Any]) -> Dict[str, Any]:
        try:
            updates = {
                "EAR_PROVIDER": str(form.get("ear_provider", "assemblyai")).strip().lower(),
                "ASSEMBLYAI_API_KEY": str(form.get("assemblyai_api_key", "")).strip(),
                "ASSEMBLYAI_SPEECH_MODELS": str(
                    form.get("assemblyai_speech_models", "assemblyai-stt-3-7,universal-2")
                ).strip(),
                "DEEPGRAM_API_KEY": str(form.get("deepgram_api_key", "")).strip(),
                "GEMINI_API_KEY": str(form.get("gemini_api_key", "")).strip(),
                "GEMINI_EYE_MODELS": str(
                    form.get("gemini_eye_models", "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-4-hydrogen")
                ).strip(),
                "EYE_FPS": str(form.get("eye_fps", "0.25")).strip(),
                "CHUNK_MINUTES": str(form.get("chunk_minutes", "30")).strip(),
                "MAX_MERGED_CHARS": str(form.get("max_merged_chars", "24000")).strip(),
                "OUTPUT_DIR": str(form.get("output_dir", "")).strip(),
            }
            saved_path = save_user_env(updates)
            self.settings = Settings.load()
            return {
                "ok": True,
                "env_path": str(saved_path),
                "missing_keys": self.settings.validate_api_keys(),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


HTML_UI = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>德语 B1 课程转录 · course2notion-b1</title>
<style>
  :root {
    --bg: #f4f6fb;
    --surface: rgba(255, 255, 255, 0.92);
    --surface-solid: #ffffff;
    --border: rgba(15, 23, 42, 0.09);
    --text: #0f172a;
    --muted: #64748b;
    --primary: #4f46e5;
    --primary-hover: #4338ca;
    --primary-soft: rgba(79, 70, 229, 0.10);
    --green: #10b981;
    --green-soft: rgba(16, 185, 129, 0.12);
    --amber: #f59e0b;
    --amber-soft: rgba(245, 158, 11, 0.12);
    --red: #ef4444;
    --red-soft: rgba(239, 68, 68, 0.10);
    --shadow: 0 12px 32px rgba(15, 23, 42, 0.06);
    --radius: 16px;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", "Hiragino Sans GB", sans-serif;
    background: radial-gradient(circle at top right, #e0e7ff 0%, #f4f6fb 45%, #eef2ff 100%);
    color: var(--text);
    min-height: 100vh;
    padding: 20px 24px 28px;
    user-select: none;
    -webkit-font-smoothing: antialiased;
  }

  .app-shell {
    max-width: 920px;
    margin: 0 auto;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }

  /* Header */
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .brand-badge {
    width: 42px;
    height: 42px;
    border-radius: 12px;
    background: linear-gradient(135deg, #312e81 0%, #4f46e5 60%, #f59e0b 100%);
    display: flex;
    align-items: center;
    justify-content: center;
    color: white;
    font-weight: 800;
    font-size: 17px;
    box-shadow: 0 6px 16px rgba(79, 70, 229, 0.28);
  }
  .brand h1 {
    font-size: 19px;
    font-weight: 700;
    letter-spacing: -0.02em;
  }
  .brand p {
    font-size: 12px;
    color: var(--muted);
    margin-top: 2px;
  }

  .tabs {
    display: flex;
    background: rgba(255, 255, 255, 0.72);
    border: 1px solid var(--border);
    padding: 4px;
    border-radius: 12px;
    gap: 4px;
  }
  .tab-btn {
    border: none;
    background: transparent;
    padding: 7px 14px;
    border-radius: 9px;
    font-size: 13px;
    font-weight: 600;
    color: var(--muted);
    cursor: pointer;
    transition: all 0.18s ease;
  }
  .tab-btn.active {
    background: var(--surface-solid);
    color: var(--primary);
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.08);
  }

  /* Card */
  .card {
    background: var(--surface);
    backdrop-filter: blur(18px);
    -webkit-backdrop-filter: blur(18px);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 20px;
    box-shadow: var(--shadow);
  }

  /* Dropzone */
  .dropzone {
    border: 2px dashed rgba(79, 70, 229, 0.30);
    border-radius: 14px;
    background: linear-gradient(180deg, rgba(79, 70, 229, 0.03) 0%, rgba(255, 255, 255, 0.6) 100%);
    padding: 30px 20px;
    text-align: center;
    cursor: pointer;
    transition: all 0.2s ease;
  }
  .dropzone:hover, .dropzone.dragover {
    border-color: var(--primary);
    background: rgba(79, 70, 229, 0.08);
    transform: translateY(-1px);
  }
  .drop-icon {
    font-size: 36px;
    margin-bottom: 8px;
  }
  .drop-title {
    font-size: 15px;
    font-weight: 700;
    color: var(--text);
  }
  .drop-sub {
    font-size: 12.5px;
    color: var(--muted);
    margin-top: 5px;
    line-height: 1.5;
  }
  .format-pills {
    display: flex;
    justify-content: center;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 12px;
  }
  .pill {
    font-size: 11px;
    font-weight: 600;
    padding: 3px 9px;
    border-radius: 999px;
    background: white;
    border: 1px solid var(--border);
    color: var(--muted);
  }

  .quick-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-top: 14px;
    gap: 10px;
    flex-wrap: wrap;
  }

  /* Buttons */
  .btn {
    border: none;
    border-radius: 10px;
    padding: 9px 15px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    transition: all 0.16s ease;
  }
  .btn:disabled {
    opacity: 0.45;
    cursor: not-allowed;
  }
  .btn-primary {
    background: linear-gradient(135deg, #4f46e5 0%, #6366f1 100%);
    color: white;
    box-shadow: 0 6px 16px rgba(79, 70, 229, 0.25);
  }
  .btn-primary:hover:not(:disabled) {
    background: linear-gradient(135deg, #4338ca 0%, #4f46e5 100%);
    transform: translateY(-1px);
  }
  .btn-secondary {
    background: white;
    color: var(--text);
    border: 1px solid var(--border);
  }
  .btn-secondary:hover:not(:disabled) {
    background: #f8fafc;
    border-color: rgba(79, 70, 229, 0.35);
  }
  .btn-success {
    background: var(--green);
    color: white;
  }
  .btn-success:hover:not(:disabled) {
    background: #059669;
  }
  .btn-ghost {
    background: transparent;
    color: var(--muted);
    padding: 6px 10px;
  }
  .btn-ghost:hover {
    color: var(--red);
    background: var(--red-soft);
  }

  /* Staged File List */
  .staged-list {
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin-top: 14px;
  }
  .file-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: white;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 10px 14px;
    gap: 10px;
  }
  .file-left {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }
  .kind-tag {
    font-size: 11px;
    font-weight: 700;
    padding: 3px 8px;
    border-radius: 7px;
    white-space: nowrap;
  }
  .kind-video { background: var(--primary-soft); color: var(--primary); }
  .kind-audio { background: var(--amber-soft); color: #b45309; }
  .kind-doc   { background: var(--green-soft); color: #047857; }
  .file-name {
    font-size: 13.5px;
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .file-meta {
    font-size: 11.5px;
    color: var(--muted);
    white-space: nowrap;
  }

  /* Confirm Footer */
  .confirm-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-top: 16px;
    padding-top: 14px;
    border-top: 1px solid var(--border);
    gap: 12px;
    flex-wrap: wrap;
  }
  .options {
    display: flex;
    align-items: center;
    gap: 14px;
    font-size: 12.5px;
    color: var(--muted);
  }
  .options label {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    cursor: pointer;
  }

  /* Progress Section */
  .progress-wrap {
    margin-top: 4px;
  }
  .progress-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 10px;
  }
  .progress-title {
    font-size: 14px;
    font-weight: 700;
  }
  .progress-pct {
    font-size: 14px;
    font-weight: 800;
    color: var(--primary);
  }
  .bar-track {
    width: 100%;
    height: 10px;
    background: rgba(15, 23, 42, 0.08);
    border-radius: 999px;
    overflow: hidden;
  }
  .bar-fill {
    height: 100%;
    width: 0%;
    background: linear-gradient(90deg, #4f46e5, #818cf8, #10b981);
    background-size: 200% 100%;
    border-radius: 999px;
    transition: width 0.4s ease;
    animation: shimmer 2.2s linear infinite;
  }
  @keyframes shimmer {
    0% { background-position: 0% 50%; }
    100% { background-position: 200% 50%; }
  }

  .stages-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 8px;
    margin-top: 14px;
  }
  .stage-box {
    background: white;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 9px 10px;
    font-size: 12px;
    display: flex;
    align-items: center;
    gap: 7px;
    color: var(--muted);
    font-weight: 600;
  }
  .stage-box.running {
    border-color: var(--primary);
    background: var(--primary-soft);
    color: var(--primary);
  }
  .stage-box.done {
    border-color: rgba(16, 185, 129, 0.4);
    background: var(--green-soft);
    color: #047857;
  }

  .log-box {
    margin-top: 12px;
    background: #0f172a;
    color: #cbd5e1;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11.5px;
    line-height: 1.55;
    padding: 12px 14px;
    border-radius: 10px;
    max-height: 170px;
    overflow-y: auto;
    user-select: text;
    white-space: pre-wrap;
  }

  /* Deliverables */
  .deliver-hero {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
    background: linear-gradient(135deg, rgba(16, 185, 129, 0.12), rgba(79, 70, 229, 0.08));
    border: 1px solid rgba(16, 185, 129, 0.25);
    border-radius: 12px;
    padding: 14px 16px;
    margin-bottom: 14px;
  }
  .deliver-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 10px;
  }
  .md-card {
    background: white;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 12px 14px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .md-card-top {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 8px;
  }
  .md-title {
    font-size: 13.5px;
    font-weight: 700;
    color: var(--text);
  }
  .md-desc {
    font-size: 11.5px;
    color: var(--muted);
    margin-top: 2px;
  }
  .md-actions {
    display: flex;
    gap: 6px;
    flex-wrap: wrap;
  }
  .btn-xs {
    font-size: 11.5px;
    padding: 5px 10px;
    border-radius: 8px;
  }

  /* Modal Preview */
  .modal-bg {
    position: fixed;
    inset: 0;
    background: rgba(15, 23, 42, 0.45);
    backdrop-filter: blur(4px);
    display: none;
    align-items: center;
    justify-content: center;
    padding: 24px;
    z-index: 99;
  }
  .modal-bg.open { display: flex; }
  .modal-box {
    background: white;
    border-radius: 16px;
    width: 100%;
    max-width: 760px;
    max-height: 82vh;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    box-shadow: 0 24px 60px rgba(15, 23, 42, 0.25);
  }
  .modal-head {
    padding: 14px 18px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .modal-body {
    padding: 16px 18px;
    overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    line-height: 1.6;
    white-space: pre-wrap;
    user-select: text;
    color: #1e293b;
  }

  /* Toast */
  .toast {
    position: fixed;
    bottom: 20px;
    left: 50%;
    transform: translateX(-50%) translateY(20px);
    background: #0f172a;
    color: white;
    padding: 10px 18px;
    border-radius: 999px;
    font-size: 13px;
    font-weight: 600;
    opacity: 0;
    pointer-events: none;
    transition: all 0.25s ease;
    z-index: 100;
    box-shadow: 0 10px 25px rgba(15, 23, 42, 0.25);
  }
  .toast.show {
    opacity: 1;
    transform: translateX(-50%) translateY(0);
  }

  .hidden { display: none !important; }
  .form-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 12px;
  }
  .form-field {
    display: flex;
    flex-direction: column;
    gap: 5px;
  }
  .form-field.full { grid-column: 1 / -1; }
  .form-field label {
    font-size: 12px;
    font-weight: 700;
    color: var(--text);
  }
  .form-field input, .form-field select {
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 9px 12px;
    font-size: 13px;
    background: white;
    color: var(--text);
    outline: none;
    user-select: text;
  }
  .form-field input:focus, .form-field select:focus {
    border-color: var(--primary);
    box-shadow: 0 0 0 3px var(--primary-soft);
  }
  .form-hint {
    font-size: 11px;
    color: var(--muted);
  }
  .error-banner {
    margin-top: 12px;
    padding: 12px 14px;
    border-radius: 10px;
    background: var(--red-soft);
    border: 1px solid rgba(239, 68, 68, 0.3);
    color: #b91c1c;
    font-size: 12.5px;
    line-height: 1.5;
    user-select: text;
  }
</style>
</head>
<body>
<div class="app-shell">
  <!-- Top Bar -->
  <div class="topbar">
    <div class="brand">
      <div class="brand-badge">B1</div>
      <div>
        <h1>德语 B1 课程转录工作台</h1>
        <p>免费层耳眼分离 · 三源精准对齐 · 一键领取 Markdown 发给 AI 生成 Notion 笔记</p>
      </div>
    </div>
    <div class="tabs">
      <button class="tab-btn active" id="tabWork" onclick="switchTab('work')">✨ 新建转录</button>
      <button class="tab-btn" id="tabHistory" onclick="switchTab('history')">📚 领取历史 MD</button>
      <button class="tab-btn" id="tabSettings" onclick="switchTab('settings')">⚙️ 设置</button>
    </div>
  </div>

  <!-- WORK TAB -->
  <div id="viewWork">
    <div class="card">
      <div class="dropzone" id="dropzone" onclick="pickFiles()">
        <div class="drop-icon">📥</div>
        <div class="drop-title">把课程视频、音频或讲义拖到这里，或点击选择文件</div>
        <div class="drop-sub">支持同时拖入多个文件（例如 1 个网课视频 + 老师 Word / PDF / PPT 课件），文件齐全后点击下方确认</div>
        <div class="format-pills">
          <span class="pill">🎬 MP4 / MKV / MOV / WebM</span>
          <span class="pill">🎧 MP3 / M4A / WAV / FLAC</span>
          <span class="pill">📄 DOCX / PDF / PPTX / MD</span>
        </div>
      </div>

      <div class="quick-bar">
        <div style="display:flex; gap:8px; flex-wrap:wrap;">
          <button class="btn btn-secondary" onclick="pickFiles()">＋ 添加本地文件</button>
          <button class="btn btn-secondary" onclick="loadICloud()">☁️ 一键加载 iCloud 课程</button>
        </div>
        <button class="btn btn-ghost hidden" id="btnClear" onclick="clearFiles()">清空列表</button>
      </div>

      <div class="staged-list" id="stagedList"></div>

      <div class="confirm-bar">
        <div class="options">
          <span id="readySummary" style="font-weight:600; color:var(--text);">等待添加素材...</span>
          <label><input type="checkbox" id="chkForce" /> 强制重跑</label>
          <label><input type="checkbox" id="chkKeepTmp" /> 保留切片</label>
        </div>
        <button class="btn btn-primary" id="btnStart" disabled onclick="startJob()">🚀 确认并开始转录</button>
      </div>
    </div>

    <!-- Progress Card -->
    <div class="card hidden" id="progressCard" style="margin-top:16px;">
      <div class="progress-wrap">
        <div class="progress-head">
          <div class="progress-title" id="progHeadline">准备就绪</div>
          <div class="progress-pct" id="progPct">0%</div>
        </div>
        <div class="bar-track"><div class="bar-fill" id="progFill"></div></div>

        <div class="stages-grid">
          <div class="stage-box" id="st-doc">📄 1. 解析讲义</div>
          <div class="stage-box" id="st-media">🎬 2. 音画处理</div>
          <div class="stage-box" id="st-cloud">⚡ 3. 双轨识别</div>
          <div class="stage-box" id="st-export">📦 4. 打包交付</div>
        </div>

        <div class="error-banner hidden" id="errorBanner"></div>
        <div class="log-box" id="logBox">等待日志输出...</div>
      </div>
    </div>

    <!-- Claim Deliverables Card -->
    <div class="card hidden" id="claimCard" style="margin-top:16px;">
      <div class="deliver-hero">
        <div>
          <div style="font-size:15px; font-weight:700; color:#065f46;">🎉 转录完成！直接在这里领取你的 Markdown 文件</div>
          <div style="font-size:12px; color:#047857; margin-top:2px;" id="claimDirLabel"></div>
        </div>
        <div style="display:flex; gap:8px; flex-wrap:wrap;">
          <button class="btn btn-success" id="btnCopyPrompt">📋 复制 AI 提示词</button>
          <button class="btn btn-secondary" id="btnOpenFinder">📂 在访达中打开</button>
        </div>
      </div>
      <div class="deliver-grid" id="deliverGrid"></div>
    </div>
  </div>

  <!-- HISTORY TAB -->
  <div id="viewHistory" class="hidden">
    <div class="card">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:14px;">
        <div>
          <div style="font-size:15px; font-weight:700;">📚 已完成的课程交付包</div>
          <div style="font-size:12px; color:var(--muted); margin-top:2px;">随时一键复制提示词与合并包，直接发给你的 AI 助手生成 Notion 笔记</div>
        </div>
        <button class="btn btn-secondary" onclick="refreshHistory()">🔄 刷新</button>
      </div>
      <div id="historyContainer" style="display:flex; flex-direction:column; gap:14px;"></div>
    </div>
  </div>

  <!-- SETTINGS TAB -->
  <div id="viewSettings" class="hidden">
    <div class="card">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:16px;">
        <div>
          <div style="font-size:15px; font-weight:700;">⚙️ API 密钥与参数设置</div>
          <div style="font-size:12px; color:var(--muted); margin-top:2px;" id="settingsEnvPath">配置保存位置：~/.config/course2notion-b1/.env（仅本机权限 600）</div>
        </div>
        <button class="btn btn-primary" onclick="saveSettings()">💾 保存设置</button>
      </div>

      <div class="form-grid">
        <div class="form-field">
          <label>专职耳朵 ASR 引擎</label>
          <select id="setEarProvider">
            <option value="assemblyai">AssemblyAI（默认，中德英混说极准）</option>
            <option value="deepgram">Deepgram Nova-3（备选）</option>
          </select>
        </div>
        <div class="form-field">
          <label>AssemblyAI Speech Models</label>
          <input type="text" id="setAaiModels" placeholder="assemblyai-stt-3-7,universal-2" />
        </div>

        <div class="form-field full">
          <label>AssemblyAI API Key（专职耳朵，免费额度）</label>
          <input type="password" id="setAaiKey" placeholder="填入你的 AssemblyAI API Key" />
          <span class="form-hint">获取地址：https://www.assemblyai.com/</span>
        </div>

        <div class="form-field full">
          <label>Deepgram API Key（可选备选耳朵）</label>
          <input type="password" id="setDgKey" placeholder="仅在切换为 Deepgram 时需要" />
          <span class="form-hint">获取地址：https://console.deepgram.com/</span>
        </div>

        <div class="form-field full">
          <label>Gemini API Key（专职眼睛，Google AI Studio 免费层即可）</label>
          <input type="password" id="setGeminiKey" placeholder="填入你的 Google AI Studio API Key" />
          <span class="form-hint">获取地址：https://aistudio.google.com/apikey</span>
        </div>

        <div class="form-field full">
          <label>Gemini 眼睛免费模型池（按顺序自动秒切降级）</label>
          <input type="text" id="setGeminiModels" placeholder="gemini-3.8-flash,gemini-3.5-flash-lite,gemini-4-hydrogen" />
        </div>

        <div class="form-field">
          <label>眼睛抽帧率 (EYE_FPS)</label>
          <input type="text" id="setEyeFps" placeholder="0.25" />
          <span class="form-hint">默认 0.25 = 每 4 秒 1 帧</span>
        </div>

        <div class="form-field">
          <label>长视频切片时长（分钟）</label>
          <input type="text" id="setChunkMin" placeholder="30" />
        </div>

        <div class="form-field">
          <label>合并包切分阈值（字数）</label>
          <input type="text" id="setMaxChars" placeholder="24000" />
        </div>

        <div class="form-field">
          <label>自定义输出目录（留空用默认路径）</label>
          <input type="text" id="setOutputDir" placeholder="~/Documents/course2notion-b1/output" />
        </div>
      </div>

      <div style="margin-top:14px; display:flex; align-items:center; justify-content:space-between;">
        <label style="font-size:12px; color:var(--muted); display:inline-flex; align-items:center; gap:6px; cursor:pointer;">
          <input type="checkbox" onchange="toggleKeyVisibility(this.checked)" /> 显示明文 API Key
        </label>
        <button class="btn btn-primary" onclick="saveSettings()">💾 保存设置</button>
      </div>
    </div>
  </div>
</div>

<!-- Preview Modal -->
<div class="modal-bg" id="previewModal" onclick="if(event.target===this) closePreview()">
  <div class="modal-box">
    <div class="modal-head">
      <strong id="previewTitle">文件预览</strong>
      <button class="btn btn-secondary btn-xs" onclick="closePreview()">关闭</button>
    </div>
    <div class="modal-body" id="previewBody"></div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
  let pollTimer = null;

  function showToast(msg) {
    const el = document.getElementById('toast');
    el.textContent = msg;
    el.classList.add('show');
    setTimeout(() => el.classList.remove('show'), 2400);
  }

  function switchTab(tab) {
    document.getElementById('tabWork').classList.toggle('active', tab === 'work');
    document.getElementById('tabHistory').classList.toggle('active', tab === 'history');
    document.getElementById('tabSettings').classList.toggle('active', tab === 'settings');
    document.getElementById('viewWork').classList.toggle('hidden', tab !== 'work');
    document.getElementById('viewHistory').classList.toggle('hidden', tab !== 'history');
    document.getElementById('viewSettings').classList.toggle('hidden', tab !== 'settings');
    if (tab === 'history') refreshHistory();
    if (tab === 'settings') loadSettings();
  }

  function toggleKeyVisibility(show) {
    ['setAaiKey', 'setDgKey', 'setGeminiKey'].forEach(id => {
      document.getElementById(id).type = show ? 'text' : 'password';
    });
  }

  async function loadSettings() {
    const s = await window.pywebview.api.get_settings();
    document.getElementById('setEarProvider').value = s.ear_provider || 'assemblyai';
    document.getElementById('setAaiModels').value = s.assemblyai_speech_models || '';
    document.getElementById('setAaiKey').value = s.assemblyai_api_key || '';
    document.getElementById('setDgKey').value = s.deepgram_api_key || '';
    document.getElementById('setGeminiKey').value = s.gemini_api_key || '';
    document.getElementById('setGeminiModels').value = s.gemini_eye_models || '';
    document.getElementById('setEyeFps').value = s.eye_fps || '0.25';
    document.getElementById('setChunkMin').value = s.chunk_minutes || '30';
    document.getElementById('setMaxChars').value = s.max_merged_chars || '24000';
    document.getElementById('setOutputDir').value = s.output_dir || '';
    document.getElementById('settingsEnvPath').textContent = '配置保存位置：' + (s.env_path || '');
  }

  async function saveSettings() {
    const res = await window.pywebview.api.save_settings({
      ear_provider: document.getElementById('setEarProvider').value,
      assemblyai_speech_models: document.getElementById('setAaiModels').value,
      assemblyai_api_key: document.getElementById('setAaiKey').value,
      deepgram_api_key: document.getElementById('setDgKey').value,
      gemini_api_key: document.getElementById('setGeminiKey').value,
      gemini_eye_models: document.getElementById('setGeminiModels').value,
      eye_fps: document.getElementById('setEyeFps').value,
      chunk_minutes: document.getElementById('setChunkMin').value,
      max_merged_chars: document.getElementById('setMaxChars').value,
      output_dir: document.getElementById('setOutputDir').value,
    });
    if (res.ok) {
      showToast('✅ 设置已保存！');
    } else {
      showToast('❌ 保存失败：' + res.error);
    }
  }

  function renderStaged(files) {
    const list = document.getElementById('stagedList');
    const btnClear = document.getElementById('btnClear');
    const btnStart = document.getElementById('btnStart');
    const summary = document.getElementById('readySummary');

    list.innerHTML = '';
    if (!files || files.length === 0) {
      btnClear.classList.add('hidden');
      btnStart.disabled = true;
      summary.textContent = '等待添加素材...';
      return;
    }

    btnClear.classList.remove('hidden');
    btnStart.disabled = false;

    let vCount = 0, aCount = 0, dCount = 0;
    files.forEach(f => {
      if (f.kind === 'video') vCount++;
      else if (f.kind === 'audio') aCount++;
      else dCount++;

      const kindLabel = f.kind === 'video' ? '🎬 视频' : (f.kind === 'audio' ? '🎧 音频' : '📄 讲义');
      const kindCls = f.kind === 'video' ? 'kind-video' : (f.kind === 'audio' ? 'kind-audio' : 'kind-doc');

      const row = document.createElement('div');
      row.className = 'file-row';
      row.innerHTML = `
        <div class="file-left">
          <span class="kind-tag ${kindCls}">${kindLabel}</span>
          <span class="file-name" title="${f.path}">${f.name}</span>
        </div>
        <div style="display:flex; align-items:center; gap:10px;">
          <span class="file-meta">${f.ext.toUpperCase()} · ${f.size_human}</span>
          <button class="btn btn-ghost btn-xs" onclick="removeFile('${f.path.replace(/'/g, "\\'")}')">✕</button>
        </div>
      `;
      list.appendChild(row);
    });

    const parts = [];
    if (vCount) parts.push(`${vCount} 个视频`);
    if (aCount) parts.push(`${aCount} 个音频`);
    if (dCount) parts.push(`${dCount} 份讲义`);
    summary.textContent = `✅ 已就绪：${parts.join(' + ')}`;
  }

  async function pickFiles() {
    const res = await window.pywebview.api.pick_files();
    renderStaged(res.files);
    if (res.added > 0) showToast(`已添加 ${res.added} 个文件`);
  }

  async function loadICloud() {
    showToast('正在定位 iCloud 课程文件...');
    const res = await window.pywebview.api.load_icloud_course();
    renderStaged(res.files);
    if (res.ok) showToast(res.message);
    else showToast('定位失败：' + res.error);
  }

  async function removeFile(path) {
    const files = await window.pywebview.api.remove_file(path);
    renderStaged(files);
  }

  async function clearFiles() {
    const files = await window.pywebview.api.clear_files();
    renderStaged(files);
  }

  async function startJob() {
    const force = document.getElementById('chkForce').checked;
    const keepTmp = document.getElementById('chkKeepTmp').checked;
    const res = await window.pywebview.api.start_job(force, keepTmp);
    if (!res.ok) {
      showToast('❌ ' + res.error);
      return;
    }
    document.getElementById('btnStart').disabled = true;
    document.getElementById('progressCard').classList.remove('hidden');
    document.getElementById('claimCard').classList.add('hidden');
    document.getElementById('errorBanner').classList.add('hidden');
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollJob, 600);
    pollJob();
  }

  async function pollJob() {
    const job = await window.pywebview.api.get_job_status();
    document.getElementById('progHeadline').textContent = job.headline;
    document.getElementById('progPct').textContent = `${job.progress}%`;
    document.getElementById('progFill').style.width = `${job.progress}%`;

    ['doc', 'media', 'cloud', 'export'].forEach(k => {
      const el = document.getElementById('st-' + k);
      el.classList.remove('running', 'done');
      if (job.stages[k] === 'running') el.classList.add('running');
      if (job.stages[k] === 'done') el.classList.add('done');
    });

    const logBox = document.getElementById('logBox');
    logBox.textContent = (job.logs && job.logs.length) ? job.logs.join('\n') : '等待日志...';
    logBox.scrollTop = logBox.scrollHeight;

    if (job.status === 'done') {
      clearInterval(pollTimer);
      pollTimer = null;
      document.getElementById('btnStart').disabled = false;
      renderDeliverables(job.output_dir, job.deliverables);
      showToast('🎉 转录完成，快领取 MD 文件吧！');
    } else if (job.status === 'error') {
      clearInterval(pollTimer);
      pollTimer = null;
      document.getElementById('btnStart').disabled = false;
      const eb = document.getElementById('errorBanner');
      eb.textContent = '❌ ' + job.error;
      eb.classList.remove('hidden');
    }
  }

  function renderDeliverables(outDir, items) {
    document.getElementById('claimCard').classList.remove('hidden');
    document.getElementById('claimDirLabel').textContent = outDir;
    document.getElementById('btnOpenFinder').onclick = () => window.pywebview.api.open_in_finder(outDir);

    const promptItem = items.find(i => i.rel === '03_chatgpt_prompt.md');
    document.getElementById('btnCopyPrompt').onclick = () => {
      if (promptItem) copyFile(promptItem.path);
    };

    const grid = document.getElementById('deliverGrid');
    grid.innerHTML = '';
    items.forEach(item => {
      const card = document.createElement('div');
      card.className = 'md-card';
      const escPath = item.path.replace(/'/g, "\\'");
      card.innerHTML = `
        <div class="md-card-top">
          <div>
            <div class="md-title">${item.rel}</div>
            <div class="md-desc">${item.desc} · ${item.chars.toLocaleString()} 字</div>
          </div>
        </div>
        <div class="md-actions">
          <button class="btn btn-primary btn-xs" onclick="copyFile('${escPath}')">📋 复制全文</button>
          <button class="btn btn-secondary btn-xs" onclick="previewFile('${escPath}')">👁️ 预览</button>
          <button class="btn btn-secondary btn-xs" onclick="openFile('${escPath}')">↗️ 打开</button>
        </div>
      `;
      grid.appendChild(card);
    });
  }

  async function refreshHistory() {
    const entries = await window.pywebview.api.list_history();
    const box = document.getElementById('historyContainer');
    box.innerHTML = '';
    if (!entries.length) {
      box.innerHTML = '<div style="color:var(--muted); font-size:13px; padding:16px 0;">暂无已完成的转录记录。</div>';
      return;
    }
    entries.forEach(entry => {
      const wrap = document.createElement('div');
      wrap.style.cssText = 'border:1px solid var(--border); border-radius:12px; padding:14px; background:white;';
      const escDir = entry.path.replace(/'/g, "\\'");
      let cardsHtml = '';
      entry.deliverables.forEach(item => {
        const escP = item.path.replace(/'/g, "\\'");
        cardsHtml += `
          <div class="md-card" style="background:#f8fafc;">
            <div>
              <div class="md-title">${item.rel}</div>
              <div class="md-desc">${item.desc} · ${item.chars.toLocaleString()} 字</div>
            </div>
            <div class="md-actions">
              <button class="btn btn-primary btn-xs" onclick="copyFile('${escP}')">📋 复制</button>
              <button class="btn btn-secondary btn-xs" onclick="previewFile('${escP}')">👁️ 预览</button>
              <button class="btn btn-secondary btn-xs" onclick="openFile('${escP}')">↗️ 打开</button>
            </div>
          </div>
        `;
      });
      wrap.innerHTML = `
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; gap:8px; flex-wrap:wrap;">
          <div>
            <div style="font-size:14.5px; font-weight:700;">📁 ${entry.name}</div>
            <div style="font-size:12px; color:var(--muted);">${entry.duration ? '时长 ' + entry.duration + ' · ' : ''}合计 ${(entry.merged_chars || 0).toLocaleString()} 字 · ${entry.completed_at || ''}</div>
          </div>
          <button class="btn btn-secondary btn-xs" onclick="window.pywebview.api.open_in_finder('${escDir}')">📂 打开文件夹</button>
        </div>
        <div class="deliver-grid">${cardsHtml}</div>
      `;
      box.appendChild(wrap);
    });
  }

  async function copyFile(path) {
    const res = await window.pywebview.api.copy_file_content(path);
    if (res.ok) showToast(`✅ 已复制 ${res.name}（${res.chars.toLocaleString()} 字）到剪贴板`);
    else showToast('❌ ' + res.error);
  }

  async function previewFile(path) {
    const res = await window.pywebview.api.read_file_preview(path);
    if (!res.ok) return showToast('❌ ' + res.error);
    document.getElementById('previewTitle').textContent = `${res.name}（${res.chars.toLocaleString()} 字）`;
    document.getElementById('previewBody').textContent = res.content;
    document.getElementById('previewModal').classList.add('open');
  }

  function closePreview() {
    document.getElementById('previewModal').classList.remove('open');
  }

  function openFile(path) {
    window.pywebview.api.open_file_default(path);
  }

  // Drag visual feedback (actual file paths handled by Python pywebview DOM drop hook)
  const dz = document.getElementById('dropzone');
  ['dragenter', 'dragover'].forEach(evt => {
    document.addEventListener(evt, e => { e.preventDefault(); dz.classList.add('dragover'); });
  });
  ['dragleave', 'drop'].forEach(evt => {
    document.addEventListener(evt, e => { e.preventDefault(); dz.classList.remove('dragover'); });
  });

  window.addEventListener('pywebviewready', async () => {
    const files = await window.pywebview.api.get_staged_files();
    renderStaged(files);
  });

  // Called from Python after native macOS drop event
  window.__onNativeFilesDropped = function(files, added) {
    renderStaged(files);
    if (added > 0) showToast(`📥 已拖入 ${added} 个文件`);
  };
</script>
</body>
</html>
"""


def _bind_native_drop(window: webview.Window, api: Course2NotionAPI) -> None:
    """Bind pywebview DOM drop handler to receive real macOS POSIX file paths."""

    def on_drag(e):
        pass

    def on_drop(e):
        files = e.get("dataTransfer", {}).get("files", []) or []
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
        if paths:
            res = api.add_paths(paths)
            payload = json.dumps(res["files"], ensure_ascii=False)
            window.evaluate_js(
                f"window.__onNativeFilesDropped({payload}, {int(res['added'])});"
            )

    window.dom.document.events.dragenter += DOMEventHandler(on_drag, True, True)
    window.dom.document.events.dragover += DOMEventHandler(on_drag, True, True, debounce=200)
    window.dom.document.events.drop += DOMEventHandler(on_drop, True, True)


def launch_gui(initial_paths: Optional[List[str]] = None) -> None:
    api = Course2NotionAPI(initial_paths=initial_paths)
    window = webview.create_window(
        title="德语 B1 课程转录 · course2notion-b1",
        html=HTML_UI,
        js_api=api,
        width=980,
        height=760,
        min_size=(760, 600),
        background_color="#f4f6fb",
    )
    api.window = window
    webview.start(_bind_native_drop, (window, api))


if __name__ == "__main__":
    launch_gui(sys.argv[1:])
