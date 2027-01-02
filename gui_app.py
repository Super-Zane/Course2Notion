#!/usr/bin/env python3
"""
Course2Notion v3.0 — Lightweight Cloud Course Transcription Desktop App (macOS WKWebView).
Features:
  - Multi-format Drag & Drop (Video / Audio / DOCX / PDF / PPTX / MD)
  - Batch Task Queue (sequential multi-course processing with live progress)
  - Smart Scene Change Detection + Free-tier Ear/Eye Separation
  - Multi-Provider Cloud LLM Note Synthesis & Side-by-Side Model Comparison
  - Optional One-Click Notion API Sync
  - In-App Settings (saves securely to ~/.config/course2notion-b1/.env)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import webview
from webview.dom import DOMEventHandler

from config import Settings, save_user_env
from doc_parser import parse_materials_to_markdown
from ear_transcriber import transcribe_ear, transcript_cache
from exporter import build_delivery_package, render_request, source_labels
import output_names as outnames
import delivery_parts
import page_ocr
import precision
import targeted
import update_checker as updater
from eye_analyzer import analyze_eye
from media_processor import load_cached_manifest, process_audio_only, process_media
from note_synthesizer import list_available_llm_targets, synthesize_notes_multi
from notion_sync import push_markdown_to_notion
from providers import (
    delete_provider,
    fetch_remote_models,
    load_providers,
    upsert_provider,
)
from run_control import RunGate, TaskCancelled, set_gate, wait_if_paused
from skills import (
    delete_custom_skill,
    list_all_skills,
    upsert_custom_skill,
)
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


def _copy_to_clipboard(text: str) -> None:
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)


_NOTIFY_STATE: Dict[str, Any] = {"status": None}
_NOTIFY_DELEGATE: Any = None


def _request_notification_authorization() -> bool:
    """Ask macOS for alert+sound notification permission (prompt on first use)."""
    try:
        from UserNotifications import (
            UNAuthorizationOptionAlert,
            UNAuthorizationOptionSound,
            UNUserNotificationCenter,
        )

        center = UNUserNotificationCenter.currentNotificationCenter()

        def _on_granted(granted, error):
            # 2 = authorized, 1 = denied
            _NOTIFY_STATE["status"] = 2 if granted else 1

        center.requestAuthorizationWithOptions_completionHandler_(
            UNAuthorizationOptionAlert | UNAuthorizationOptionSound,
            _on_granted,
        )
        return True
    except Exception:
        return False


def _refresh_notification_settings() -> None:
    """Read the current authorization status without triggering a prompt.

    Requesting permission only happens when the user clicks the in-app
    "请求通知权限" button, so the macOS prompt appears while the user is
    actually looking at the app (it can time out if shown while away).
    """
    try:
        from UserNotifications import UNUserNotificationCenter

        center = UNUserNotificationCenter.currentNotificationCenter()

        def _on_settings(settings):
            try:
                status = int(settings.authorizationStatus())
            except Exception:
                return
            _NOTIFY_STATE["status"] = status

        center.getNotificationSettingsWithCompletionHandler_(_on_settings)
    except Exception:
        pass


def _setup_notifications() -> None:
    """Register the foreground presenter and check/request notification permission."""
    global _NOTIFY_DELEGATE
    if sys.platform != "darwin":
        return
    try:
        from Foundation import NSObject
        from UserNotifications import (
            UNNotificationPresentationOptionBanner,
            UNNotificationPresentationOptionList,
            UNNotificationPresentationOptionSound,
            UNUserNotificationCenter,
        )
    except Exception:
        return

    class _NotificationDelegate(NSObject):
        def userNotificationCenter_willPresentNotification_withCompletionHandler_(
            self, center, notification, completion_handler
        ):
            # Without this a foreground app silences its own notifications.
            completion_handler(
                UNNotificationPresentationOptionBanner
                | UNNotificationPresentationOptionList
                | UNNotificationPresentationOptionSound
            )

    center = UNUserNotificationCenter.currentNotificationCenter()
    _NOTIFY_DELEGATE = _NotificationDelegate.alloc().init()
    try:
        center.setDelegate_(_NOTIFY_DELEGATE)
    except Exception:
        pass
    _refresh_notification_settings()


def _send_notification(title: str, message: str) -> bool:
    """Post a completion notification with the app's own C2N icon.

    UserNotifications is called from our C2N app bundle, so the notification
    icon is the app icon. If macOS has not authorized notifications yet, we
    keep the old osascript notification as a graceful fallback.
    """
    if sys.platform == "darwin" and _NOTIFY_STATE.get("status") in (2, 3, 4):
        try:
            from UserNotifications import (
                UNMutableNotificationContent,
                UNNotificationRequest,
                UNUserNotificationCenter,
            )

            content = UNMutableNotificationContent.alloc().init()
            content.setTitle_(title)
            content.setBody_(message)
            ident = "course2notion-" + uuid.uuid4().hex[:10]
            request = UNNotificationRequest.requestWithIdentifier_content_trigger_(
                ident, content, None
            )
            UNUserNotificationCenter.currentNotificationCenter().addNotificationRequest_withCompletionHandler_(
                request, lambda error: None
            )
            return True
        except Exception:
            pass

    safe_msg = message.replace('"', '\\"').replace("\n", " ")
    subprocess.run(
        ["osascript", "-e", f'display notification "{safe_msg}" with title "{title}"'],
        check=False,
    )
    return False


def _resolve_app_icon_path() -> Optional[Path]:
    app_base = Path(__file__).resolve().parent
    candidates = [
        app_base.parent / "AppIcon.icns",          # packaged .app: Contents/Resources/AppIcon.icns
        app_base / "assets" / "AppIcon.icns",      # source checkout
        app_base / "assets" / "app_icon.png",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _apply_macos_dock_icon() -> None:
    """Force the C2N icon on the Cocoa application even when launched via Python."""
    if sys.platform != "darwin":
        return
    icon_path = _resolve_app_icon_path()
    if icon_path is None:
        return
    try:
        from AppKit import NSApplication, NSImage

        image = NSImage.alloc().initWithContentsOfFile_(str(icon_path))
        if image is not None:
            NSApplication.sharedApplication().setApplicationIconImage_(image)
    except Exception:
        pass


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
        # One group == one lesson (its video/audio plus any matching handouts).
        # staged_files carries group_id; this list preserves group order.
        self.staged_groups: List[Dict[str, Any]] = []
        self.active_group_id: str = ""
        self.queue: List[Dict[str, Any]] = []
        self._undo_stack: List[Dict[str, Any]] = []
        self._redo_stack: List[Dict[str, Any]] = []
        self._queue_running = False
        self._review_busy = False
        self._review_stop = threading.Event()
        self._review_progress = ""
        self._queue_paused = False
        self._paused_headline = ""
        self._gate: Optional[RunGate] = None
        self._active_task_id = ""
        self._next_sequence = 0
        self._last_update_info: Optional[Dict[str, Any]] = None
        self.job: Dict[str, Any] = {
            "status": "idle",  # idle | running | paused | done | error
            "progress": 0,
            "headline": "准备就绪",
            "active_task_id": "",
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
            if len(self.job["logs"]) > 250:
                self.job["logs"] = self.job["logs"][-250:]

    def _set_job(self, **kwargs: Any) -> None:
        with self._lock:
            self.job.update(kwargs)

    def _set_stage(self, stage: str, state: str) -> None:
        with self._lock:
            self.job["stages"][stage] = state

    def _update_queue_item(self, task_id: str, **kwargs: Any) -> None:
        with self._lock:
            for item in self.queue:
                if item["id"] == task_id:
                    item.update(kwargs)
                    break

    def _push_undo(self, label: str) -> None:
        """Snapshot staged files/groups + queue before a mutating action for Cmd+Z undo."""
        with self._lock:
            snap = {
                "label": label,
                "staged_files": json.loads(json.dumps(self.staged_files)),
                "staged_groups": json.loads(json.dumps(self.staged_groups)),
                "active_group_id": self.active_group_id,
                "queue": json.loads(json.dumps(self.queue)),
            }
            self._undo_stack.append(snap)
            if len(self._undo_stack) > 30:
                self._undo_stack.pop(0)
            self._redo_stack.clear()

    def _restore_queue_snapshot(self, snapshot_queue: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Keep the live worker's task; turn other formerly active snapshots back to pending."""
        active_items = [q for q in self.queue if q.get("status") in ("running", "paused")]
        active_ids = {q["id"] for q in active_items}
        restored: List[Dict[str, Any]] = []
        for raw in snapshot_queue:
            q = json.loads(json.dumps(raw))
            if q.get("id") in active_ids:
                continue
            if q.get("status") in ("running", "paused"):
                q["status"] = "pending"
                q["progress"] = 0
                q["error"] = ""
            restored.append(q)
        return active_items + restored

    def _restore_staging_snapshot(self, snap: Dict[str, Any]) -> None:
        self.staged_files = json.loads(json.dumps(snap.get("staged_files", [])))
        self.staged_groups = json.loads(json.dumps(snap.get("staged_groups", [])))
        self.active_group_id = snap.get("active_group_id", "")
        group_ids = {g["id"] for g in self.staged_groups}
        if self.staged_groups and self.active_group_id not in group_ids:
            self.active_group_id = self.staged_groups[-1]["id"]
        if not self.staged_groups:
            self.active_group_id = ""

    def undo_action(self) -> Dict[str, Any]:
        with self._lock:
            if not self._undo_stack:
                return {"ok": False, "error": "没有可撤销的操作"}
            prev = self._undo_stack.pop()
            self._redo_stack.append(
                {
                    "label": prev["label"],
                    "staged_files": json.loads(json.dumps(self.staged_files)),
                    "staged_groups": json.loads(json.dumps(self.staged_groups)),
                    "active_group_id": self.active_group_id,
                    "queue": json.loads(json.dumps(self.queue)),
                }
            )
            self._restore_staging_snapshot(prev)
            self.queue = self._restore_queue_snapshot(prev["queue"])
            return {
                "ok": True,
                "label": prev["label"],
                "files": json.loads(json.dumps(self.staged_files)),
                "groups": self._groups_payload_unlocked(),
                "queue": json.loads(json.dumps(self.queue)),
                "can_undo": len(self._undo_stack) > 0,
            }

    def redo_action(self) -> Dict[str, Any]:
        with self._lock:
            if not self._redo_stack:
                return {"ok": False, "error": "没有可重做的操作"}
            nxt = self._redo_stack.pop()
            self._undo_stack.append(
                {
                    "label": nxt["label"],
                    "staged_files": json.loads(json.dumps(self.staged_files)),
                    "staged_groups": json.loads(json.dumps(self.staged_groups)),
                    "active_group_id": self.active_group_id,
                    "queue": json.loads(json.dumps(self.queue)),
                }
            )
            self._restore_staging_snapshot(nxt)
            self.queue = self._restore_queue_snapshot(nxt["queue"])
            return {
                "ok": True,
                "label": nxt["label"],
                "files": json.loads(json.dumps(self.staged_files)),
                "groups": self._groups_payload_unlocked(),
                "queue": json.loads(json.dumps(self.queue)),
                "can_undo": len(self._undo_stack) > 0,
            }

    # ------------------------------------------------------------------
    # File staging & Batch Queue APIs
    # ------------------------------------------------------------------
    def _make_group(self, title: str = "") -> str:
        gid = uuid.uuid4().hex[:8]
        self.staged_groups.append({"id": gid, "title": title})
        self.active_group_id = gid
        return gid

    def _ensure_active_group(self) -> str:
        group_ids = [g["id"] for g in self.staged_groups]
        if self.active_group_id in group_ids:
            return self.active_group_id
        if self.staged_groups:
            self.active_group_id = self.staged_groups[-1]["id"]
            return self.active_group_id
        return self._make_group()

    def _group_files(self, group_id: str) -> List[Dict[str, Any]]:
        return [f for f in self.staged_files if f.get("group_id") == group_id]

    def _group_display_title(self, group: Dict[str, Any]) -> str:
        explicit = (group.get("title") or "").strip()
        if explicit:
            return explicit
        files = self._group_files(group["id"])
        for f in files:
            if f.get("kind") in ("video", "audio"):
                return Path(f["name"]).stem
        if files:
            return Path(files[0]["name"]).stem
        return "下一节课"

    def _groups_payload_unlocked(self) -> List[Dict[str, Any]]:
        payload: List[Dict[str, Any]] = []
        for idx, group in enumerate(self.staged_groups, start=1):
            files = self._group_files(group["id"])
            media = [f for f in files if f.get("kind") in ("video", "audio")]
            docs = [f for f in files if f.get("kind") == "doc"]
            payload.append(
                {
                    "id": group["id"],
                    "index": idx,
                    "title": self._group_display_title(group),
                    "custom_title": bool((group.get("title") or "").strip()),
                    "active": group["id"] == self.active_group_id,
                    "has_media": bool(media),
                    "media_count": len(media),
                    "doc_count": len(docs),
                    "files": json.loads(json.dumps(files)),
                }
            )
        return payload

    def get_staged_groups(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._groups_payload_unlocked()

    def new_group(self) -> List[Dict[str, Any]]:
        """Close the current lesson group and open an empty one for the next lesson."""
        if self.staged_groups and not self._group_files(self.staged_groups[-1]["id"]):
            return self.get_staged_groups()
        self._push_undo("新建下一节分组")
        with self._lock:
            self._make_group()
            return self._groups_payload_unlocked()

    def rename_group(self, group_id: str, title: str) -> List[Dict[str, Any]]:
        with self._lock:
            for group in self.staged_groups:
                if group["id"] == group_id:
                    group["title"] = (title or "").strip()
                    break
            return self._groups_payload_unlocked()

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

        # Build entries first (still inside undo snapshot semantics).
        new_entries: List[Dict[str, Any]] = []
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
            new_entries.append(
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

        if new_entries:
            self._push_undo(f"添加 {len(new_entries)} 个文件")
            # If this drop brings a new video/audio while the active lesson
            # already has media, the whole drop belongs to the next lesson
            # (even when its handout is listed before its video).
            if any(e["kind"] in ("video", "audio") for e in new_entries):
                gid = self._ensure_active_group()
                current_files = self._group_files(gid)
                if any(f.get("kind") in ("video", "audio") for f in current_files):
                    self._make_group()
            for entry in new_entries:
                gid = self._ensure_active_group()
                current_files = self._group_files(gid)
                current_has_media = any(f.get("kind") in ("video", "audio") for f in current_files)
                # Dropping a second video/audio starts a new lesson group automatically.
                if entry["kind"] in ("video", "audio") and current_has_media:
                    gid = self._make_group()
                entry["group_id"] = gid
                self.staged_files.append(entry)

        with self._lock:
            groups = self._groups_payload_unlocked()
            files = json.loads(json.dumps(self.staged_files))
        return {"files": files, "groups": groups, "added": added, "skipped": skipped}

    def remove_file(self, path: str) -> List[Dict[str, Any]]:
        if any(f["path"] == path for f in self.staged_files):
            self._push_undo(f"移除 {Path(path).name}")
            self.staged_files = [f for f in self.staged_files if f["path"] != path]
            for group in list(self.staged_groups):
                if not self._group_files(group["id"]):
                    self.staged_groups = [g for g in self.staged_groups if g["id"] != group["id"]]
                    if self.active_group_id == group["id"]:
                        self.active_group_id = (
                            self.staged_groups[-1]["id"] if self.staged_groups else ""
                        )
        return self.get_staged_groups()

    def clear_files(self) -> List[Dict[str, Any]]:
        if self.staged_files:
            self._push_undo(f"清空 {len(self.staged_files)} 个待选文件")
            self.staged_files = []
            self.staged_groups = []
            self.active_group_id = ""
        return self.get_staged_groups()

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
            open_const, allow_multiple=True, file_types=file_types
        )
        if not result:
            return {"files": self.staged_files, "groups": self.get_staged_groups(), "added": 0, "skipped": []}
        return self.add_paths(list(result))

    def _init_sequence_counter(self) -> None:
        """Continue numbering after existing tasks / today's already-created output folders."""
        if self._next_sequence > 0:
            return
        highest = 0
        for q in self.queue:
            try:
                highest = max(highest, int(q.get("sequence") or 0))
            except (TypeError, ValueError):
                pass
        date_prefix = datetime.now().strftime("%Y%m%d")
        out_root = self.settings.output_dir
        try:
            if out_root.exists():
                for child in out_root.iterdir():
                    m = re.match(rf"^{date_prefix}_(\d+)_", child.name)
                    if m:
                        highest = max(highest, int(m.group(1)))
        except OSError:
            pass
        self._next_sequence = highest + 1

    def _take_sequence(self) -> int:
        self._init_sequence_counter()
        seq = self._next_sequence
        self._next_sequence += 1
        return seq

    def _allocate_output_dir(self, task: Dict[str, Any]) -> Path:
        """Assign each queued lesson a stable, sequence-prefixed output folder."""
        existing = task.get("output_dir")
        if existing:
            return Path(existing)
        self._init_sequence_counter()
        out_root = self.settings.output_dir
        out_root.mkdir(parents=True, exist_ok=True)
        date_prefix = datetime.now().strftime("%Y%m%d")
        stem = sanitize_filename(task["title"]) or "lesson"
        try:
            seq = int(task.get("sequence") or 0)
        except (TypeError, ValueError):
            seq = 0
        if seq <= 0:
            seq = self._take_sequence()
        while True:
            candidate = out_root / f"{date_prefix}_{seq:02d}_{stem}"
            if not candidate.exists() and not candidate.with_name(candidate.name + ".md").exists():
                break
            seq += 1
        self._next_sequence = max(self._next_sequence, seq + 1)
        task["sequence"] = seq
        task["output_dir"] = str(candidate)
        return candidate

    def enqueue_staged(
        self,
        force: bool = False,
        keep_tmp: bool = False,
        skill_id: str = "",
        diarization_mode: str = "",
        auto_synthesize: bool = False,
        workflow: str = "standard",
        align_speakers: bool = False,
        describe_handouts: bool = False,
    ) -> Dict[str, Any]:
        """Convert each lesson group + its handouts into one ordered queue task."""
        if not self.staged_files:
            return {"ok": False, "error": "请先拖入至少一个视频、音频或讲义文件"}

        if self._review_busy:
            return {"ok":False,"error":"旧课复核中，请稍后重试"}
        if workflow not in ("standard","precision"):
            return {"ok":False,"error":"未知的转录模式"}
        if workflow == "precision" and any(f["kind"] in ("audio","video") for f in self.staged_files):
            missing = precision.validate(self.settings,align_speakers)
            if missing:
                return {"ok":False,"error":" · ".join(missing)}

        # Defensive: if old snapshots contain flat files without a group, wrap them.
        if not self.staged_groups:
            gid = self._make_group()
            for f in self.staged_files:
                f["group_id"] = gid

        created: List[Dict[str, Any]] = []

        def base_task(title: str, gid: str) -> Dict[str, Any]:
            return {
                "id": uuid.uuid4().hex[:8],
                "title": title,
                "group_id": gid,
                "sequence": self._take_sequence(),
                "force": bool(force),
                "keep_tmp": bool(keep_tmp),
                "skill_id": skill_id or self.settings.default_skill_id,
                "diarization_mode": diarization_mode or self.settings.diarization_mode,
                "auto_synthesize": bool(auto_synthesize),
                "workflow": workflow if media else "standard",
                "align_speakers": bool(media and workflow=="precision" and align_speakers),
                "describe_handouts": bool(media and docs and workflow=="precision" and describe_handouts is True),
                "status": "pending",
                "progress": 0,
                "output_dir": "",
                "error": "",
            }

        for group in self.staged_groups:
            files = self._group_files(group["id"])
            if not files:
                continue
            media = [f for f in files if f["kind"] in ("video", "audio")]
            docs = [f["path"] for f in files if f["kind"] == "doc"]
            display_title = self._group_display_title(group)
            if not media:
                task = base_task(display_title, group["id"])
                task.update(
                    {
                        "media_kind": "doc_only",
                        "media_path": "",
                        "doc_paths": list(docs),
                    }
                )
                created.append(task)
                continue

            for mf in media:
                mp = Path(mf["path"])
                # A single group has exactly one media item in the normal flow and
                # therefore owns all its handouts.  For legacy multi-media groups,
                # prefer stem-matched docs and otherwise attach the group's docs.
                if len(media) == 1:
                    title = display_title
                    assigned_docs = list(docs)
                else:
                    title = mp.stem
                    matched = [d for d in docs if mp.stem.lower() in Path(d).stem.lower()]
                    assigned_docs = matched or list(docs)
                task = base_task(title, group["id"])
                task.update(
                    {
                        "media_kind": mf["kind"],
                        "media_path": mf["path"],
                        "doc_paths": assigned_docs,
                    }
                )
                created.append(task)

        if not created:
            return {"ok": False, "error": "请先拖入至少一个视频、音频或讲义文件"}

        self._push_undo(f"加入 {len(created)} 个任务到队列")
        with self._lock:
            self.queue.extend(created)
        self.staged_files = []
        self.staged_groups = []
        self.active_group_id = ""
        return {
            "ok": True,
            "added": len(created),
            "queue": self.get_queue(),
            "groups": self.get_staged_groups(),
        }

    def get_queue(self) -> List[Dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self.queue))

    def remove_queue_item(self, task_id: str) -> List[Dict[str, Any]]:
        """Delete a queue item.  Deleting the active task cancels its pipeline at once."""
        target = next((q for q in self.queue if q["id"] == task_id), None)
        if target is None:
            return self.get_queue()
        self._push_undo(f"删除任务 {target.get('title', '')}")
        with self._lock:
            self.queue = [q for q in self.queue if q["id"] != task_id]
            active = task_id == self._active_task_id
            gate = self._gate if active else None
            if active and self.job.get("active_task_id") == task_id:
                self.job["status"] = "paused" if self._queue_paused else "idle"
                self.job["headline"] = (
                    "已暂停 · 当前任务已删除"
                    if self._queue_paused
                    else "当前任务已删除，准备下一个任务..."
                )
        if gate is not None:
            gate.cancel()
        return self.get_queue()

    def clear_finished_queue(self) -> List[Dict[str, Any]]:
        if any(q["status"] not in ("pending", "running", "paused") for q in self.queue):
            self._push_undo("清理已完成队列")
            with self._lock:
                self.queue = [q for q in self.queue if q["status"] in ("pending", "running", "paused")]
        return self.get_queue()

    def clear_queue(self) -> Dict[str, Any]:
        """Clear every task, including a paused/running one and all pending ones.

        The active task is cancelled cooperatively (FFmpeg children get
        SIGTERM, cloud polling raises TaskCancelled). Already exported
        deliverables on disk are deliberately left untouched.
        """
        with self._lock:
            count = len(self.queue)
            was_running = self._queue_running
            active_task = self._active_task_id
            gate = self._gate if was_running else None
        if count == 0 and not was_running and not active_task:
            return {"ok": True, "cleared": 0, "queue": []}

        self._push_undo(f"清空队列 {count} 个任务")
        with self._lock:
            self.queue = []
            self._queue_paused = False
            self._paused_headline = ""
            self._active_task_id = ""
            self.job["status"] = "idle"
            self.job["progress"] = 0
            self.job["active_task_id"] = ""
            self.job["error"] = ""
            self.job["headline"] = "🧹 队列已清空，等待添加新课程"
            self.job["stages"] = {
                "doc": "pending",
                "media": "pending",
                "cloud": "pending",
                "export": "pending",
            }
        if gate is not None:
            gate.cancel()
        self._log("🧹 已清空队列（已输出的文件不会被删除）")
        return {"ok": True, "cleared": count, "queue": self.get_queue()}

    def retry_queue_item(self, task_id: str) -> Dict[str, Any]:
        """Put one failed task back to pending (keeping its cache/output folder)."""
        start_worker = False
        with self._lock:
            if self._review_busy:
                return {"ok":False,"error":"旧课复核中，请稍后重试"}
            task = next((q for q in self.queue if q["id"] == task_id), None)
            if task is None:
                return {"ok": False, "error": "任务不存在（可能已被清空）"}
            if task.get("status") != "error":
                return {"ok": False, "error": "只有失败的任务可以重试"}
            task["status"] = "pending"
            task["progress"] = 0
            task["error"] = ""
            self.job["error"] = ""
            if not self._queue_running:
                self._queue_running = True
                self._queue_paused = False
                self._gate = RunGate()
                set_gate(self._gate)
                start_worker = True
        if start_worker:
            threading.Thread(target=self._run_queue_worker, daemon=True).start()
        self._log(f"🔄 已重试失败任务（继续复用已缓存的进度）")
        return {"ok": True, "queue": self.get_queue()}

    def pause_job(self) -> Dict[str, Any]:
        """Pause the active queue item (FFmpeg children get SIGSTOP, cloud polls wait)."""
        with self._lock:
            if not self._queue_running:
                return {"ok": False, "error": "当前没有正在运行的任务"}
            if self._queue_paused:
                return {"ok": True}
            self._queue_paused = True
            self._paused_headline = self.job.get("headline", "")
            for q in self.queue:
                if q.get("status") == "running":
                    q["status"] = "paused"
            if self.job.get("status") in ("running", "idle", "done"):
                self.job["status"] = "paused"
            self.job["headline"] = "⏸ 已暂停 · 点击「继续」恢复当前任务"
            gate = self._gate
        if gate is not None:
            gate.pause()
        self._log("⏸ 任务已暂停")
        return {"ok": True}

    def resume_job(self) -> Dict[str, Any]:
        """Resume a paused queue item exactly where it stopped."""
        with self._lock:
            if not self._queue_running:
                return {"ok": False, "error": "队列没有在运行；点击「运行队列」继续剩余任务"}
            if not self._queue_paused:
                return {"ok": True}
            self._queue_paused = False
            for q in self.queue:
                if q.get("status") == "paused":
                    q["status"] = "running"
            if self.job.get("status") == "paused":
                self.job["status"] = "running"
                if self._paused_headline:
                    self.job["headline"] = self._paused_headline
            gate = self._gate
        if gate is not None:
            gate.resume()
        self._log("▶️ 任务已继续")
        return {"ok": True}

    def start_job(
        self,
        force: bool = False,
        keep_tmp: bool = False,
        skill_id: str = "",
        diarization_mode: str = "",
        auto_synthesize: bool = False,
        workflow: str = "standard",
        align_speakers: bool = False,
        describe_handouts: bool = False,
    ) -> Dict[str, Any]:
        """Enqueue staged files (if any) and start processing the batch queue."""
        self.settings = Settings.load()
        if self._review_busy:
            return {"ok":False,"error":"旧课复核中，请稍后重试"}
        if workflow not in ("standard","precision"):
            return {"ok":False,"error":"未知的转录模式"}

        def eligible(q):
            return q["status"]=="pending" or (q["status"]=="error" and q.get("workflow","standard")==workflow)

        modes = [(q.get("workflow","standard"),q.get("align_speakers",False))
                 for q in self.queue if eligible(q) and q.get("media_kind")!="doc_only"]
        if any(f["kind"] in ("audio","video") for f in self.staged_files):
            modes.append((workflow,align_speakers))
        for mode,align in modes:
            missing = precision.validate(self.settings,align) if mode=="precision" else self.settings.validate_api_keys()
            if missing:
                return {"ok":False,"error":"请检查设置 · "+"、".join(missing)}

        if self.staged_files:
            enq = self.enqueue_staged(
                force=force,
                keep_tmp=keep_tmp,
                skill_id=skill_id,
                diarization_mode=diarization_mode,
                auto_synthesize=auto_synthesize, workflow=workflow, align_speakers=align_speakers,
                describe_handouts=describe_handouts,
            )
            if not enq.get("ok"):
                return enq

        with self._lock:
            if self._review_busy:
                return {"ok":False,"error":"旧课复核中，请稍后重试"}
            has_pending = any(eligible(q) for q in self.queue)
            if not has_pending:
                return {"ok": False, "error": "队列中没有待处理的任务"}
            for q in self.queue:
                if q["status"] == "error" and eligible(q):
                    q["status"] = "pending"
                    q["error"] = ""
            if self._queue_running:
                return {"ok": True, "message": "已加入正在运行的批量队列"}
            self._queue_running = True
            self._queue_paused = False
            self._gate = RunGate()
            set_gate(self._gate)

        t = threading.Thread(target=self._run_queue_worker, daemon=True)
        t.start()
        return {"ok": True}

    def _run_queue_worker(self) -> None:
        try:
            while True:
                gate = self._gate
                if gate is not None:
                    try:
                        gate.wait_if_paused()
                    except TaskCancelled:
                        break
                with self._lock:
                    next_task = next((q for q in self.queue if q["status"] == "pending"), None)
                if next_task is None:
                    break
                try:
                    self._execute_single_task(next_task)
                except TaskCancelled:
                    # Task was removed/queue cleared in the tiny window before
                    # the worker marked it as active; continue to next loop.
                    pass
                # A deleted task cancels the current gate; give the next task a fresh one.
                if self._gate is not None and self._gate.cancelled:
                    fresh = RunGate()
                    with self._lock:
                        self._gate = fresh
                        if self._queue_paused:
                            fresh.pause()
                    set_gate(fresh)
        finally:
            with self._lock:
                self._queue_running = False
                self._queue_paused = False
                self._active_task_id = ""
                self._gate = None
                if self.job.get("status") in ("running", "paused"):
                    self.job["status"] = "idle"
                    self.job["headline"] = "队列已停止，等待下一步操作"
            set_gate(None)

    def _resolve_work_root(
        self,
        default_root: Path,
        safe_stem: str,
        primary_media: Optional[Path],
        docs: List[Path],
    ) -> Path:
        """Reuse a matching existing cache after an app restart.

        Normal queued runs use a sequence-prefixed work dir. If the app was
        restarted (queue is in memory only) and the same source files are added
        again, recover the previous cache by comparing source_video/source_docs
        in status.json. This lets a failed/partial lesson resume instead of
        re-spending API quota from zero.
        """
        work_root = self.settings.work_dir
        if not work_root.exists():
            return default_root
        want_video = str(primary_media) if primary_media else None
        want_docs = {str(d) for d in docs}
        matches: List[tuple[float, Path]] = []
        for d in work_root.iterdir():
            if not d.is_dir():
                continue
            if d.name != safe_stem and not d.name.endswith("_" + safe_stem):
                continue
            st = load_json(d / "status.json")
            if not st:
                continue
            have_video = st.get("source_video")
            have_docs = {str(x) for x in (st.get("source_docs") or [])}
            if have_video == want_video and have_docs == want_docs:
                try:
                    matches.append((d.stat().st_mtime, d))
                except OSError:
                    pass
        if matches:
            matches.sort(reverse=True)
            chosen = matches[0][1]
            self._log(f"♻️ 已找到上次未完成的缓存目录，继续复用：{chosen.name}")
            return chosen
        if default_root.exists():
            # Same sequence/title can point to a completely different source.
            return work_root / f"{uuid.uuid4().hex[:10]}_{safe_stem}"
        return default_root

    def _execute_single_task(self, task: Dict[str, Any]) -> None:
        task_id = task["id"]
        wait_if_paused()
        with self._lock:
            self._active_task_id = task_id
        self._update_queue_item(task_id, status="running", progress=5, error="")
        self._set_job(
            status="running",
            progress=5,
            active_task_id=task_id,
            headline=f"正在处理：{task['title']}...",
            stages={"doc": "pending", "media": "pending", "cloud": "pending", "export": "pending"},
            error="",
        )
        self._log(f"━━━ 开始任务 [{task['title']}] ━━━")

        try:
            self.settings = Settings.load()
            if task.get("diarization_mode"):
                self.settings.diarization_mode = str(task["diarization_mode"])
            media_kind = task["media_kind"]
            primary_media = Path(task["media_path"]) if task["media_path"] else None
            docs = [Path(d) for d in task["doc_paths"]]
            force = bool(task.get("force", False))
            keep_tmp = bool(task.get("keep_tmp", False))

            lesson_name = task["title"]
            safe_stem = sanitize_filename(lesson_name)
            # Unique work dir per queued task/sequence: two lessons with the same
            # video stem must never share partial cache or overwrite each other.
            default_work_root = self.settings.work_dir / f"{int(task.get('sequence') or 0):02d}_{safe_stem}"
            is_precision = task.get("workflow")=="precision" and primary_media is not None
            if is_precision:
                identity = page_ocr.checksum(primary_media)
                suffix = "-"+task_id if force else ""
                work_root = self.settings.work_dir / ".precision" / precision.REVISION / (identity+suffix)
            else:
                work_root = self._resolve_work_root(default_work_root, safe_stem, primary_media, docs)
            tmp_dir = work_root / "tmp"
            cache_dir = work_root / "cache"
            status_path = work_root / "status.json"
            work_root.mkdir(parents=True, exist_ok=True)
            cache_dir.mkdir(parents=True, exist_ok=True)
            out_dir = self._allocate_output_dir(task)
            self._update_queue_item(task_id, output_dir=str(out_dir))

            status = {} if force else load_json(status_path)
            status["lesson_name"] = lesson_name
            status["workflow"] = "precision" if is_precision else "standard"
            status["media_kind"] = media_kind
            status["describe_handouts"] = is_precision and task.get("describe_handouts") is True
            if is_precision:
                status["source_video"] = str(primary_media)
            status.setdefault("source_video", str(primary_media) if primary_media else None)
            status["source_docs"] = [str(d) for d in docs]
            status.pop("source_docx",None)
            status.setdefault("started_at", now_iso())
            status.setdefault("stages", {})
            save_json(status_path, status)
            wait_if_paused()

            # Stage 1A: Docs
            self._set_stage("doc", "running")
            self._set_job(progress=12, headline=f"[{lesson_name}] 阶段 1/4：解析随堂讲义...")
            self._update_queue_item(task_id, progress=12)
            docx_md_path = cache_dir / "00_teacher_docx.md"
            doc_text = parse_materials_to_markdown(docs, docx_md_path)
            self._log(f"讲义检查完成，{len(doc_text):,} 字")
            for rec in load_json(docx_md_path.with_suffix(".materials.json")).get("files",[]):
                self._log(f"{rec['name']} · {rec['status']} · OCR {rec['ocr']} · 待核实页 {rec['review_pages'] or '无'}")
            self._set_stage("doc", "done")
            wait_if_paused()

            prepared = None
            if is_precision:
                self._set_stage("media","done")
                self._set_stage("cloud","running")

                def progress(ratio, message):
                    value = int(15+76*ratio)
                    self._set_job(progress=value,headline=f"[{lesson_name}] 精校 · {message}")
                    self._update_queue_item(task_id,progress=value)

                prepared = precision.run(primary_media,media_kind,source_labels(doc_text) if docs else "",
                                         self.settings,work_root,identity,task.get("align_speakers",False),progress)
                total_duration = prepared["duration"]
                ear_md_path,eye_md_path = prepared["paths"]
                status["total_duration"] = total_duration
                save_json(status_path,status)
                self._set_stage("cloud","done")
            else:
                # Stage 1B: FFmpeg Media
                ear_md_path = transcript_cache(cache_dir, self.settings.ear_provider)
                eye_md_path = cache_dir / "02_eye_visual.md"
                artifacts = None
                total_duration = 0.0

                self._set_stage("media", "running")
                if media_kind == "doc_only" or primary_media is None:
                    self._log("ℹ️ 纯文档模式，跳过音视频处理")
                    self._set_stage("media", "done")
                elif media_kind == "audio":
                    self._set_job(progress=28, headline=f"[{lesson_name}] 阶段 2/4：规范化音轨...")
                    self._update_queue_item(task_id, progress=28)
                    artifacts = process_audio_only(primary_media, tmp_dir, force=force)
                    total_duration = artifacts.total_duration
                    self._log(f"✅ 音频处理完成（{format_duration_human(total_duration)}）")
                    self._set_stage("media", "done")
                else:
                    mode_tag = "智能场景抽帧" if self.settings.scene_detect else f"固定 {self.settings.eye_fps}fps"
                    self._set_job(progress=28, headline=f"[{lesson_name}] 阶段 2/4：FFmpeg 音画分离 ({mode_tag})...")
                    self._update_queue_item(task_id, progress=28)
                    need_ear = force or not (ear_md_path.exists() and ear_md_path.stat().st_size > 100)
                    need_eye = force or not (eye_md_path.exists() and eye_md_path.stat().st_size > 100)
                    artifacts = None if force else load_cached_manifest(tmp_dir)
                    if artifacts is None and (need_ear or need_eye):
                        artifacts = process_media(primary_media, tmp_dir, self.settings, force=force)
                    total_duration = (
                        artifacts.total_duration
                        if artifacts is not None
                        else float(status.get("total_duration") or 0.0)
                    )
                    self._log(f"✅ 音画预处理完成（{format_duration_human(total_duration)}）")
                    self._set_stage("media", "done")

                status["total_duration"] = total_duration
                save_json(status_path, status)
                wait_if_paused()

                # Stage 2: Cloud Recognition
                self._set_stage("cloud", "running")
                if media_kind == "doc_only" or primary_media is None:
                    ear_md_path.write_text("# 课堂录音逐字稿\n\n> 纯文档模式，本次没有音频。\n", encoding="utf-8")
                    eye_md_path.write_text("# 课堂画面板书\n\n> 纯文档模式，本次没有视频画面。\n", encoding="utf-8")
                    self._set_stage("cloud", "done")
                elif media_kind == "audio":
                    self._set_job(progress=58, headline=f"[{lesson_name}] 阶段 3/4：专职耳朵 ({self.settings.ear_provider}) 听写中...")
                    self._update_queue_item(task_id, progress=58)
                    ear_meta = transcribe_ear(
                        audio_path=artifacts.audio_path,
                        total_duration=total_duration,
                        output_md_path=ear_md_path,
                        settings=self.settings,
                        force=force,
                    )
                    self._log(f"✅ 专职耳朵完成（{ear_meta.get('char_count', 0):,} 字）")
                    eye_md_path.write_text("# 课堂画面板书\n\n> 纯音频模式，本次没有视频画面。\n", encoding="utf-8")
                    self._set_stage("cloud", "done")
                else:
                    self._set_job(progress=52, headline=f"[{lesson_name}] 阶段 3/4：双轨并发云端识别中（耳朵 + 眼睛）...")
                    self._update_queue_item(task_id, progress=52)

                    def _ear():
                        res = transcribe_ear(
                            audio_path=artifacts.audio_path if artifacts else (tmp_dir / "audio.mp3"),
                            total_duration=total_duration,
                            output_md_path=ear_md_path,
                            settings=self.settings,
                            force=force,
                        )
                        wait_if_paused()
                        self._log(f"✅ 专职耳朵完成（{res.get('char_count', 0):,} 字）")
                        self._set_job(progress=72)
                        self._update_queue_item(task_id, progress=72)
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
                        wait_if_paused()
                        self._log(f"✅ 专职眼睛完成（{res.get('char_count', 0):,} 字）")
                        self._set_job(progress=88)
                        self._update_queue_item(task_id, progress=88)
                        return res

                    ear_err = eye_err = None
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        fe, fv = pool.submit(_ear), pool.submit(_eye)
                        try:
                            fe.result()
                        except Exception as exc:
                            ear_err = exc
                            if not isinstance(exc, TaskCancelled):
                                self._log(f"❌ 耳朵轨道失败: {exc}")
                        try:
                            fv.result()
                        except Exception as exc:
                            eye_err = exc
                            if not isinstance(exc, TaskCancelled):
                                self._log(f"❌ 眼睛轨道失败: {exc}")

                    if isinstance(ear_err, TaskCancelled) or isinstance(eye_err, TaskCancelled):
                        raise TaskCancelled("任务已取消")
                    if ear_err or eye_err:
                        raise RuntimeError(
                            " | ".join(
                                ([f"耳朵: {ear_err}"] if ear_err else [])
                                + ([f"眼睛: {eye_err}"] if eye_err else [])
                            )
                        )
                    self._set_stage("cloud", "done")

            # Stage 3: Export
            wait_if_paused()
            self._set_stage("export", "running")
            self._set_job(progress=94, headline=f"[{lesson_name}] 阶段 4/4：生成单份课程文件...")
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
                skill_id=task.get("skill_id") or self.settings.default_skill_id,
                output_dir=out_dir,
                **({"precision_result":prepared} if prepared else {}),
            )
            # Optional: auto-synthesize final Notion note when user enabled it with a Skill
            chosen_skill = task.get("skill_id") or ""
            if task.get("auto_synthesize") and chosen_skill and chosen_skill != "none":
                targets = [t for t in list_available_llm_targets(self.settings) if t.get("configured")]
                if targets:
                    self._set_job(
                        progress=97,
                        headline=f"[{lesson_name}] 正在调用 {targets[0]['label']} 直出最终笔记...",
                    )
                    self._log(f"✨ 正在调用 {targets[0]['label']} 直接生成转化后的笔记文件...")
                    try:
                        synthesize_notes_multi(
                            target_ids=[targets[0]["id"]],
                            out_dir=out_dir,
                            settings=self.settings,
                            skill_id=chosen_skill,
                        )
                        self._log("✅ 转化后的最终笔记文件已生成！")
                    except Exception as syn_exc:
                        self._log(f"⚠️ 自动直出笔记失败（原始转录文件已完整保存）：{syn_exc}")
            wait_if_paused()
            self._set_stage("export", "done")
            deliverables = self._scan_deliverables(out_dir)
            pending = outnames.load_output_status(out_dir).get("review_count", 0)
            result_text = f"有 {pending} 项待核实，点击「自动核验」查看重点" if pending else "可以发给 AI 了"
            self._update_queue_item(task_id, status="done", progress=100, output_dir=str(out_dir))
            self._set_job(
                status="done",
                progress=100,
                headline=f"🎉 《{lesson_name}》转录完成！{result_text}",
                output_dir=str(out_dir),
                deliverables=deliverables,
            )
            self._log(f"🎉 完成交付：{out_dir}")
            native_sent = _send_notification(
                "Course2Notion",
                f"《{lesson_name}》转录完成，{result_text}。",
            )
            if not native_sent:
                self._log("ℹ️ 通知权限未开启，本次使用系统脚本通知。点顶部「请求通知权限」并允许后，后续通知会显示 C2N 图标。")
        except TaskCancelled:
            self._log(f"⏹️ 已删除/取消任务 [{task['title']}]")
            with self._lock:
                if self._active_task_id == task_id:
                    self._active_task_id = ""
                if self.job.get("active_task_id") == task_id:
                    self.job["active_task_id"] = ""
        except Exception as exc:
            err_text = str(exc).strip() or exc.__class__.__name__
            self._log(f"❌ [{task['title']}] 失败：{err_text}")
            self._update_queue_item(task_id, status="error", error=err_text)
            if task.get("output_dir") and not Path(task["output_dir"]).exists():
                self._update_queue_item(task_id, output_dir="")
            self._set_job(status="error", headline=f"任务失败：{task['title']}", error=err_text)

    # ------------------------------------------------------------------
    # GitHub update check / download
    # ------------------------------------------------------------------
    def get_app_version(self) -> str:
        return updater.current_version()

    def check_for_update(self) -> Dict[str, Any]:
        result = updater.check_for_update()
        if result.get("ok"):
            self._last_update_info = result
        return result

    def download_update(self) -> Dict[str, Any]:
        info = self._last_update_info
        if not info or not info.get("ok"):
            info = self.check_for_update()
        if not info.get("ok"):
            return info
        if not info.get("has_update"):
            return {"ok": False, "error": "当前已经是最新版，不需要下载"}
        return updater.download_update_asset(info)

    def install_update(self) -> Dict[str, Any]:
        """Download, stage, swap-in the new .app and relaunch it automatically."""
        with self._lock:
            busy = self._review_busy or self._queue_running or any(
                q.get("status") in ("pending", "running", "paused") for q in self.queue
            )
        if busy:
            return {
                "ok": False,
                "error": "当前还有排队中 / 暂停中 / 正在运行的任务。请先等它完成，或点「清空队列」后再安装更新（避免更新打断转录）。",
            }
        info = self._last_update_info
        if not info or not info.get("ok"):
            info = self.check_for_update()
        if not info.get("ok"):
            return info
        if not info.get("has_update"):
            return {"ok": False, "error": "当前已经是最新版，不需要更新"}

        dmg = updater.download_update_asset(info)
        if not dmg.get("ok"):
            return dmg
        dmg_path = Path(dmg["path"])

        # gui_app.py lives at .../Course2Notion.app/Contents/Resources/app/gui_app.py
        target_app = Path(__file__).resolve().parents[3]
        prepared = updater.prepare_update_staging(
            dmg_path, target_app, str(info.get("latest_version") or "")
        )
        if not prepared.get("ok"):
            return {
                "ok": False,
                "error": f"{prepared.get('error', '准备更新失败')}（安装包已下载：{dmg_path}，可点「仅下载 DMG」手动安装）",
            }
        helper = updater.launch_swap_helper(os.getpid(), target_app, Path(prepared["staging"]))
        if not helper.get("ok"):
            shutil.rmtree(prepared["staging"], ignore_errors=True)
            return helper

        # Give the JS API response time to reach the UI, then exit. The detached
        # helper waits for this PID, swaps staging into target_app and reopens it.
        threading.Timer(1.8, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        self._log(f"🚀 准备自动更新到 v{info.get('latest_version')}，软件将退出并自动重启")
        return {
            "ok": True,
            "message": f"已准备好 v{info.get('latest_version')}，软件即将退出并自动重启。",
            "version": info.get("latest_version"),
        }

    def get_notification_status(self) -> Dict[str, Any]:
        _refresh_notification_settings()
        status = _NOTIFY_STATE.get("status")
        return {"ok": True, "status": status, "ready": status in (2, 3, 4)}

    def request_notification_permission(self) -> Dict[str, Any]:
        # Refresh first: status may have changed in System Settings.
        _refresh_notification_settings()
        _request_notification_authorization()
        return {"ok": True}

    def open_notification_settings(self) -> Dict[str, Any]:
        try:
            subprocess.run(
                ["open", "x-apple.systempreferences:com.apple.Notifications-Settings.extension"],
                check=False,
            )
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_job_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                **json.loads(json.dumps(self.job)),
                "queue": json.loads(json.dumps(self.queue)),
                "queue_running": self._queue_running,
                "queue_paused": self._queue_paused,
                "notifications_ready": _NOTIFY_STATE.get("status") in (2, 3, 4),
            }

    # ------------------------------------------------------------------
    # Multi-LLM Direct Note Generation & Comparison + Notion Sync
    # ------------------------------------------------------------------
    def get_llm_targets(self) -> List[Dict[str, Any]]:
        self.settings = Settings.load()
        return list_available_llm_targets(self.settings)

    def generate_notes_compare(
        self, out_dir: str, target_ids: List[str], skill_id: str = ""
    ) -> Dict[str, Any]:
        try:
            self.settings = Settings.load()
            results = synthesize_notes_multi(
                target_ids=target_ids,
                out_dir=Path(out_dir),
                settings=self.settings,
                skill_id=skill_id or self.settings.default_skill_id,
            )
            return {
                "ok": True,
                "results": results,
                "deliverables": self._scan_deliverables(Path(out_dir)),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def copy_prompt_template(self, out_dir: str, skill_id: str) -> Dict[str, Any]:
        try:
            target = Path(out_dir)
            info = outnames.load_output_status(target)
            prompt = render_request(skill_id, info.get("lesson_name") or target.stem, info.get("stats", {}))
            _copy_to_clipboard(prompt)
            return {"ok": True, "chars": len(prompt)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Note Skills Hub APIs
    # ------------------------------------------------------------------
    def get_skills(self) -> Dict[str, Any]:
        self.settings = Settings.load()
        skills = list_all_skills()
        default_id = self.settings.default_skill_id or "none"
        return {"skills": skills, "default_skill_id": default_id}

    def save_skill(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        try:
            skills = upsert_custom_skill(entry)
            return {"ok": True, "skills": skills}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def remove_skill(self, skill_id: str) -> Dict[str, Any]:
        try:
            skills = delete_custom_skill(skill_id)
            return {"ok": True, "skills": skills}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_default_skill(self, skill_id: str) -> Dict[str, Any]:
        try:
            save_user_env({"DEFAULT_SKILL_ID": skill_id})
            self.settings = Settings.load()
            return {"ok": True, "default_skill_id": skill_id}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def sync_to_notion(self, md_path: str, title: str = "") -> Dict[str, Any]:
        try:
            self.settings = Settings.load()
            p = Path(md_path)
            page_title = title.strip() or p.parent.name
            return push_markdown_to_notion(
                md_path=p,
                title=page_title,
                notion_api_key=self.settings.notion_api_key,
                parent_id=self.settings.notion_parent_page_id,
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_url(self, url: str) -> Dict[str, Any]:
        if url:
            subprocess.run(["open", url], check=False)
        return {"ok": True}

    # ------------------------------------------------------------------
    # Deliverables & History
    # ------------------------------------------------------------------
    def _scan_deliverables(self, out_dir: Path) -> List[Dict[str, Any]]:
        if not out_dir.exists():
            return []
        if out_dir.is_file():
            return [{
                "rel": out_dir.name, "name": out_dir.name, "path": str(out_dir),
                "desc": "直接把这份文件发给 AI", "priority": 0,
                "chars": len(out_dir.read_text(encoding="utf-8")),
                "size_human": _human_size(out_dir.stat().st_size),
            }]
        order_priority = {
            outnames.USAGE_GUIDE: 0,
            outnames.AI_PROMPT: 2,
            outnames.LEGACY_AI_PROMPT: 2,
            outnames.MERGED_PACK: 3,
            outnames.PREVIOUS_MERGED_PACK: 3,
            outnames.LEGACY_MERGED_PACK: 3,
            outnames.TEACHER_HANDOUT: 5,
            outnames.LEGACY_TEACHER_HANDOUT: 5,
            outnames.EAR_TRANSCRIPT: 6,
            outnames.LEGACY_EAR_TRANSCRIPT: 6,
            outnames.EYE_VISUAL: 7,
            outnames.LEGACY_EYE_VISUAL: 7,
        }
        label_map = {
            outnames.USAGE_GUIDE: "先看这里：文件用途与使用顺序",
            outnames.AI_PROMPT: "发给 AI 的整理提示词",
            outnames.LEGACY_AI_PROMPT: "发给 AI 的整理提示词（旧版文件名）",
            outnames.MERGED_PACK: "全部合并版（01+02+03 的完整合集，直接发给 AI）",
            outnames.PREVIOUS_MERGED_PACK: "全部合并版（旧文件名）",
            outnames.LEGACY_MERGED_PACK: "全部合并版（旧版文件名）",
            outnames.TEACHER_HANDOUT: "老师原版讲义（拼写与教材原句基准）",
            outnames.LEGACY_TEACHER_HANDOUT: "老师原版讲义（旧版文件名）",
            outnames.EAR_TRANSCRIPT: "课堂录音逐字稿（老师讲解与提问）",
            outnames.LEGACY_EAR_TRANSCRIPT: "课堂录音逐字稿（旧版文件名）",
            outnames.EYE_VISUAL: "课堂画面板书（PPT / 板书 / 红笔标注）",
            outnames.LEGACY_EYE_VISUAL: "课堂画面板书（旧版文件名）",
        }
        items: List[Dict[str, Any]] = []
        for p in sorted(out_dir.rglob("*.md")):
            rel = str(p.relative_to(out_dir))
            try:
                chars = len(p.read_text(encoding="utf-8"))
            except OSError:
                chars = 0
            if rel.startswith(outnames.AI_NOTE_PREFIX) or rel.startswith(outnames.LEGACY_AI_NOTE_PREFIX):
                prio = 1
                desc = "✨ AI 已整理好的最终笔记（可直接打开或同步 Notion）"
            elif rel.startswith(outnames.SPLIT_DIR + "/") or rel.startswith(outnames.PREVIOUS_SPLIT_DIR + "/") or rel.startswith(outnames.LEGACY_SPLIT_DIR + "/"):
                prio = 4
                desc = "拆分版（内容同 04_全部合并版，按文件名顺序发给 AI）"
            else:
                prio = order_priority.get(rel, 9)
                desc = label_map.get(rel, p.name)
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

    def _part_limit(self, limit):
        if limit is None:
            limit = self.settings.max_merged_chars
        return max(1000, int(limit)) if int(limit) > 0 else 0

    def use_part(self, path: str, limit: int, key: str, index: int, action: str) -> dict:
        try:
            p = Path(path)
            if p.parent.resolve() != self.settings.output_dir.resolve() or not outnames.delivery_id(p):
                raise ValueError("课程已移动，请刷新")
            actual, parts = delivery_parts.prepare(p, self._part_limit(limit))
            if actual != key or not 0 <= index < len(parts):
                raise ValueError("文件或分段已变化，请刷新后重试")
            item = parts[index]
            if action == "copy":
                _copy_to_clipboard(item.text)
            elif action == "preview":
                return {"ok": True, "content": item.text}
            elif action == "whole":
                return self.open_in_finder(str(p))
            elif action == "finder":
                files = delivery_parts.reveal_files(p, key, parts)
                return self.open_in_finder(str(files[index]))
            else:
                raise ValueError("未知的分段操作")
            return {"ok": True, "chars": len(item.text)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def read_library(self, limit=None) -> Dict[str, Any]:
        try:
            return {"ok": True, "entries": self.list_history(limit)}
        except PermissionError:
            return {"ok": False, "error": "无法读取课程目录。请检查系统设置中的隐私与安全性 → 文件与文件夹，确认 C2N 可以访问输出目录后点刷新。"}
        except OSError:
            return {"ok": False, "error": "课程目录暂时无法读取。请检查输出位置和磁盘连接后点刷新。"}

    def review_progress(self):
        return self._review_progress

    def stop_review(self):
        if self._review_busy:
            self._review_stop.set()

    def review_lessons(self, paths, cap, online=False):
        with self._lock:
            if self._queue_running or self._review_busy:
                return dict(ok=False,error="已有任务在运行，请稍后操作")
            self._review_busy = True
            self._review_progress = "正在检查本机档案…"
            self._review_stop.clear()
        try:
            if type(paths) is not list or not all(type(p) is str for p in paths):
                raise ValueError("请先选择课程")
            def update(msg):
                self._review_progress = msg
            result = targeted.run_batch(Settings.load(),paths,float(cap),online is True,
                                         update,self._review_stop.is_set)
            return dict(ok=True,calls=result['calls'],hits=result['hits'],held=result['held'],
                        usd=result['usd'],count=len(result['courses']))
        except (ValueError,RuntimeError) as exc:
            return dict(ok=False,error=str(exc)[:180])
        except Exception:
            return dict(ok=False,error="请核对课件、原始识别记录和文件权限。旧稿未改，已完成的请求可复用。")
        finally:
            with self._lock:
                self._review_busy = False

    def list_history(self, limit=None) -> List[Dict[str, Any]]:
        self.settings = Settings.load()
        out_root = self.settings.output_dir
        try:
            candidates = list(out_root.iterdir())
        except FileNotFoundError:
            return []
        entries: List[Dict[str, Any]] = []
        for d in candidates:
            if d.name.startswith(".") or d.is_symlink():
                continue
            if d.is_file():
                if not outnames.delivery_id(d):
                    continue
            elif not d.is_dir():
                continue
            st = outnames.load_output_status(d)
            stats = st.get("stats", {})
            plan = None
            if d.is_file():
                cap = self._part_limit(limit)
                key, parts = delivery_parts.prepare(d, cap)
                plan = {"key": key, "limit": cap, "sizes": [len(part.text) for part in parts]}
            entries.append(
                {
                    "name": d.stem if d.is_file() else d.name,
                    "path": str(d),
                    "plan": plan,
                    "can_review": bool(plan and (outnames.status_path(d).parent / "原始识别" / "核对记录.json").is_file()),
                    "review": targeted.results(d) if plan else {},
                    "archive": str(outnames.status_path(d).parent / "原件") if st.get("archive_count") else "",
                    "receipt": str(outnames.status_path(d).parent / "原件清单.md") if "archive_count" in st else "",
                    "review_count": st.get("review_count",0),
                    "audit": str(outnames.status_path(d).parent / "自动核验.md") if st.get("quality_summary") else "",
                    "summary": st.get("quality_summary",""),
                    "figures": stats.get("figure_count",0),
                    "scenes": stats.get("scene_count",0),
                    "seconds": stats.get("duration_seconds", 0),
                    "notes": [
                        {"name": n.name, "path": str(n)}
                        for n in sorted(outnames.status_path(d).parent.glob(outnames.AI_NOTE_PREFIX + "*.md"))
                    ] if d.is_file() else [],
                    "duration": stats.get("duration_human", ""),
                    "merged_chars": stats.get("merged_chars", 0),
                    "completed_at": st.get("completed_at", ""),
                    "deliverables": self._scan_deliverables(d),
                }
            )
        return sorted(entries, key=lambda e: e["completed_at"], reverse=True)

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
        # 10,000 chars was far too small: the teacher handout alone can exceed
        # that, so a merged file looked as if it contained only the handout.
        limit = 500_000
        truncated = len(text) > limit
        preview = text[:limit]
        if truncated:
            preview += "\n\n...（文件超过 50 万字，预览已截断；请点击复制或打开完整文件）"
        return {"ok": True, "name": p.name, "chars": len(text), "content": preview, "truncated": truncated}

    def open_in_finder(self, path: str) -> Dict[str, Any]:
        p = Path(path)
        if not p.exists():
            return {"ok": False, "error": "路径不存在"}
        subprocess.run(["open", "-R", str(p)] if p.is_file() else ["open", str(p)], check=False)
        return {"ok": True}

    def open_file_default(self, path: str) -> Dict[str, Any]:
        p = Path(path)
        if not p.exists():
            return {"ok": False, "error": "文件不存在"}
        subprocess.run(["open", str(p)], check=False)
        return {"ok": True}

    # ------------------------------------------------------------------
    # Settings API
    # ------------------------------------------------------------------
    def pick_output_dir(self) -> Dict[str, Any]:
        if self.window is None:
            return {"ok": False, "path": ""}
        dialog_type = getattr(webview, "FileDialog", None)
        folder_const = dialog_type.FOLDER if dialog_type else webview.FOLDER_DIALOG
        result = self.window.create_file_dialog(folder_const)
        if not result:
            return {"ok": False, "path": ""}
        chosen = result[0] if isinstance(result, (list, tuple)) else str(result)
        return {"ok": True, "path": chosen}

    # ------------------------------------------------------------------
    # Universal Provider Hub APIs (OpenAI / Anthropic Claude / Gemini)
    # ------------------------------------------------------------------
    def get_providers(self) -> List[Dict[str, Any]]:
        self.settings = Settings.load()
        return load_providers(self.settings)

    def save_provider(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        try:
            self.settings = Settings.load()
            provs = upsert_provider(entry, self.settings)
            return {"ok": True, "providers": provs}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def remove_provider(self, provider_id: str) -> Dict[str, Any]:
        try:
            self.settings = Settings.load()
            provs = delete_provider(provider_id, self.settings)
            return {"ok": True, "providers": provs}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def fetch_provider_models(self, protocol: str, base_url: str, api_key: str) -> Dict[str, Any]:
        try:
            models = fetch_remote_models(protocol, base_url, api_key)
            return {"ok": True, "models": models}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_role_options(self) -> Dict[str, Any]:
        """Return dynamic selectable Ear and Eye options combining built-ins + custom providers."""
        self.settings = Settings.load()
        provs = load_providers(self.settings)

        ear_opts = [
            {"value": "assemblyai", "label": "🎧 AssemblyAI（默认免费，中德英句内混说极准）"},
            {"value": "deepgram", "label": "🎧 Deepgram Nova-3（备选免费）"},
        ]
        eye_opts = [
            {"value": "gemini_pool", "label": "👁️ Gemini 免费层模型池（默认，视频直传 + 拥堵秒切）"},
        ]

        for p in provs:
            if not p.get("enabled", True) or not p.get("api_key"):
                continue
            pid = p["id"]
            pname = p.get("name") or pid
            proto = p.get("protocol", "openai")
            roles = p.get("roles") or []
            for m in p.get("models") or []:
                if "ear" in roles and proto == "openai":
                    hint = "5 分钟片段，无说话人标签" if m == "gpt-transcribe" else "OpenAI 兼容 ASR"
                    ear_opts.append(
                        {"value": f"prov:{pid}:{m}", "label": f"🎧 [{pname}] {m} ({hint})"}
                    )
                if "eye" in roles and proto in ("openai", "anthropic", "gemini"):
                    proto_tag = "Claude 视觉" if proto == "anthropic" else ("Gemini" if proto == "gemini" else "OpenAI 视觉")
                    eye_opts.append(
                        {"value": f"prov:{pid}:{m}", "label": f"👁️ [{pname}] {m} ({proto_tag})"}
                    )

        return {"ear": ear_opts, "eye": eye_opts}

    def get_settings(self) -> Dict[str, Any]:
        self.settings = Settings.load()
        return {
            "ear_provider": self.settings.ear_provider,
            "eye_provider": self.settings.eye_provider,
            "assemblyai_api_key": self.settings.assemblyai_api_key,
            "assemblyai_speech_models": ",".join(self.settings.assemblyai_speech_models),
            "deepgram_api_key": self.settings.deepgram_api_key,
            "gemini_api_key": self.settings.gemini_api_key,
            "gemini_eye_models": ",".join(self.settings.gemini_eye_models),
            "speaker_diarization": self.settings.speaker_diarization,
            "diarization_mode": self.settings.diarization_mode,
            "scene_detect": self.settings.scene_detect,
            "scene_threshold": str(self.settings.scene_threshold),
            "eye_fps": str(self.settings.eye_fps),
            "chunk_minutes": str(self.settings.chunk_minutes),
            "max_merged_chars": str(self.settings.max_merged_chars),
            "precision_ready": bool(precision.credentials(self.settings)),
            "precision_saved": bool(self.settings.precision_key.strip()),
            "precision_verified": precision.verified_at(self.settings),
            "review_limit": self.settings.review_limit,
            "openai_base_url": self.settings.openai_base_url,
            "openai_model": self.settings.openai_model,
            "deepseek_api_key": self.settings.deepseek_api_key,
            "custom_llm_base_url": self.settings.custom_llm_base_url,
            "custom_llm_api_key": self.settings.custom_llm_api_key,
            "custom_llm_model": self.settings.custom_llm_model,
            "notion_api_key": self.settings.notion_api_key,
            "notion_parent_page_id": self.settings.notion_parent_page_id,
            "output_dir": str(self.settings.output_dir),
            "env_path": str(self.settings.env_path),
            "missing_keys": self.settings.validate_api_keys(),
        }

    def save_settings(self, form: Dict[str, Any]) -> Dict[str, Any]:
        if self._review_busy:
            return dict(ok=False,error="复核中，请结束后再保存设置")
        try:
            updates = {
                "EAR_PROVIDER": str(form.get("ear_provider", "assemblyai")).strip(),
                "EYE_PROVIDER": str(form.get("eye_provider", "gemini_pool")).strip(),
                "ASSEMBLYAI_API_KEY": str(form.get("assemblyai_api_key", "")).strip(),
                "ASSEMBLYAI_SPEECH_MODELS": str(form.get("assemblyai_speech_models", "assemblyai-stt-3-7,universal-2")).strip(),
                "DEEPGRAM_API_KEY": str(form.get("deepgram_api_key", "")).strip(),
                "GEMINI_API_KEY": str(form.get("gemini_api_key", "")).strip(),
                "GEMINI_EYE_MODELS": str(form.get("gemini_eye_models", "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-4-hydrogen")).strip(),
                "SPEAKER_DIARIZATION": "true" if form.get("speaker_diarization", True) else "false",
                "DIARIZATION_MODE": str(form.get("diarization_mode", "course")).strip().lower() or "course",
                "SCENE_DETECT": "true" if form.get("scene_detect", True) else "false",
                "SCENE_THRESHOLD": str(form.get("scene_threshold", "0.025")).strip(),
                "EYE_FPS": str(form.get("eye_fps", "0.25")).strip(),
                "CHUNK_MINUTES": str(form.get("chunk_minutes", "30")).strip(),
                "MAX_MERGED_CHARS": str(form.get("max_merged_chars", "24000")).strip(),
                "OPENAI_API_KEY": str(form.get("openai_api_key", "")).strip(),
                "OPENAI_BASE_URL": str(form.get("openai_base_url", "https://api.openai.com/v1")).strip(),
                "OPENAI_MODEL": str(form.get("openai_model", "gpt-4.1")).strip(),
                "DEEPSEEK_API_KEY": str(form.get("deepseek_api_key", "")).strip(),
                "CUSTOM_LLM_BASE_URL": str(form.get("custom_llm_base_url", "")).strip(),
                "CUSTOM_LLM_API_KEY": str(form.get("custom_llm_api_key", "")).strip(),
                "CUSTOM_LLM_MODEL": str(form.get("custom_llm_model", "")).strip(),
                "NOTION_API_KEY": str(form.get("notion_api_key", "")).strip(),
                "NOTION_PARENT_PAGE_ID": str(form.get("notion_parent_page_id", "")).strip(),
                "OUTPUT_DIR": str(form.get("output_dir", "")).strip(),
            }
            updates = {k:v for k,v in updates.items() if k.lower() in form}
            key = str(form.get("precision_key","")).strip()
            if form.get("clear_precision_key"):
                updates["C2N_PRECISION_KEY"] = ""
            elif key:
                if not re.fullmatch(r"[A-Za-z0-9_.-]+",key):
                    return {"ok":False,"error":"请检查精校密钥格式"}
                updates["C2N_PRECISION_KEY"] = key
            if "review_limit" in form:
                limit = float(form["review_limit"] or 0)
                if not 0 < limit <= 100:
                    return {"ok":False,"error":"单课预算请填大于 0 且不超过 100 的美元金额"}
                updates["C2N_REVIEW_LIMIT_USD"] = str(limit)
            saved_path = save_user_env(updates)
            self.settings = Settings.load()
            return {"ok": True, "env_path": str(saved_path), "missing_keys": self.settings.validate_api_keys()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


HTML_UI = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Course2Notion · 轻量云端课程转录工作台</title>
<style>
  :root {
    --bg: #f4f6fb;
    --surface: rgba(255, 255, 255, 0.93);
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
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", sans-serif;
    background: radial-gradient(circle at top right, #e0e7ff 0%, #f4f6fb 45%, #eef2ff 100%);
    color: var(--text);
    min-height: 100vh;
    padding: 18px 22px 28px;
    user-select: none;
    -webkit-font-smoothing: antialiased;
  }
  .app-shell { max-width: 980px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
  .topbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
  .brand { display: flex; align-items: center; gap: 12px; }
  .brand-badge {
    width: 42px; height: 42px; border-radius: 12px;
    background: linear-gradient(135deg, #312e81 0%, #4f46e5 60%, #f59e0b 100%);
    display: flex; align-items: center; justify-content: center;
    color: white; font-weight: 800; font-size: 15px;
    box-shadow: 0 6px 16px rgba(79, 70, 229, 0.28);
  }
  .brand h1 { font-size: 18px; font-weight: 700; letter-spacing: -0.02em; }
  .brand p { font-size: 12px; color: var(--muted); margin-top: 2px; }

  .tabs {
    display: flex; background: rgba(255, 255, 255, 0.78);
    border: 1px solid var(--border); padding: 4px; border-radius: 12px; gap: 4px;
  }
  .tab-btn {
    border: none; background: transparent; padding: 7px 14px; border-radius: 9px;
    font-size: 13px; font-weight: 600; color: var(--muted); cursor: pointer; transition: all 0.16s;
  }
  .tab-btn.active { background: white; color: var(--primary); box-shadow: 0 2px 8px rgba(15, 23, 42, 0.08); }

  .card {
    background: var(--surface); backdrop-filter: blur(18px);
    border: 1px solid var(--border); border-radius: var(--radius);
    padding: 18px 20px; box-shadow: var(--shadow);
  }
  .dropzone {
    border: 2px dashed rgba(79, 70, 229, 0.30); border-radius: 14px;
    background: linear-gradient(180deg, rgba(79, 70, 229, 0.03) 0%, rgba(255, 255, 255, 0.65) 100%);
    padding: 26px 20px; text-align: center; cursor: pointer; transition: all 0.2s;
  }
  .dropzone:hover, .dropzone.dragover { border-color: var(--primary); background: rgba(79, 70, 229, 0.08); transform: translateY(-1px); }
  .drop-title { font-size: 15px; font-weight: 700; margin-top: 6px; }
  .drop-sub { font-size: 12.5px; color: var(--muted); margin-top: 4px; }
  .format-pills { display: flex; justify-content: center; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
  .pill { font-size: 11px; font-weight: 600; padding: 3px 9px; border-radius: 999px; background: white; border: 1px solid var(--border); color: var(--muted); }

  .workflow {display:flex;align-items:center;gap:10px 16px;flex-wrap:wrap;font-size:13px;margin-top:12px}
  .workflow label {display:inline-flex;align-items:center;gap:5px;cursor:pointer;font-weight:600}
  .workflow input {accent-color:#4f46e5;margin:0}
  .workflow div {color:var(--muted);font-size:12px;line-height:1.65}
  .audit-link {cursor:pointer;display:block;border:0;background:transparent;color:#14704c;padding:2px 0;font-size:12px;text-align:left}
  .audit-link.flagged {color:#965400}
  .audit-link:hover {text-decoration:underline}
  .quick-bar { display: flex; align-items: center; justify-content: space-between; margin-top: 12px; gap: 8px; flex-wrap: wrap; }
  .btn {
    border: none; border-radius: 10px; padding: 8px 14px; font-size: 13px; font-weight: 600;
    cursor: pointer; display: inline-flex; align-items: center; gap: 6px; transition: all 0.16s;
  }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary { background: linear-gradient(135deg, #4f46e5, #6366f1); color: white; box-shadow: 0 5px 14px rgba(79, 70, 229, 0.25); }
  .btn-primary:hover:not(:disabled) { background: linear-gradient(135deg, #4338ca, #4f46e5); }
  .btn-secondary { background: white; color: var(--text); border: 1px solid var(--border); }
  .btn-secondary:hover:not(:disabled) { background: #f8fafc; border-color: rgba(79, 70, 229, 0.35); }
  .btn-success { background: var(--green); color: white; }
  .btn-success:hover:not(:disabled) { background: #059669; }
  .btn-ghost { background: transparent; color: var(--muted); padding: 5px 9px; }
  .btn-ghost:hover { color: var(--red); background: var(--red-soft); }
  .btn-xs { font-size: 11.5px; padding: 5px 10px; border-radius: 8px; }

  .staged-list, .queue-list { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }
  .file-row, .queue-row {
    display: flex; align-items: center; justify-content: space-between;
    background: white; border: 1px solid var(--border); border-radius: 11px; padding: 9px 13px; gap: 10px;
  }
  .file-left { display: flex; align-items: center; gap: 9px; min-width: 0; }
  .kind-tag { font-size: 11px; font-weight: 700; padding: 3px 8px; border-radius: 7px; white-space: nowrap; }
  .kind-video { background: var(--primary-soft); color: var(--primary); }
  .kind-audio { background: var(--amber-soft); color: #b45309; }
  .kind-doc   { background: var(--green-soft); color: #047857; }
  .q-pending { background: #f1f5f9; color: #475569; }
  .q-running { background: var(--primary-soft); color: var(--primary); }
  .q-paused  { background: #ede9fe; color: #6d28d9; }
  .q-done    { background: var(--green-soft); color: #047857; }
  .q-error   { background: var(--red-soft); color: #b91c1c; }
  .queue-error { font-size: 11.5px; color: #b91c1c; background: var(--red-soft); border-radius: 8px; padding: 6px 9px; line-height: 1.55; white-space: pre-wrap; word-break: break-word; max-height: 104px; overflow: auto; user-select: text; }
  .btn-danger { background: #fff1f2; color: #be123c; border: 1px solid #fecdd3; }
  .btn-danger:hover:not(:disabled) { background: #ffe4e6; border-color: #fda4af; }
  .group-card { background: white; border: 1px solid var(--border); border-radius: 13px; overflow: hidden; }
  .group-card.active { border-color: rgba(79, 70, 229, 0.45); box-shadow: 0 0 0 3px rgba(79, 70, 229, 0.07); }
  .group-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 8px 12px; background: rgba(79, 70, 229, 0.045); }
  .group-index { font-size: 11.5px; font-weight: 800; color: var(--primary); background: var(--primary-soft); border-radius: 7px; padding: 3px 8px; white-space: nowrap; }
  .group-title { font-size: 12.5px; font-weight: 700; color: var(--text); }
  .group-name-input { font-size: 13px; font-weight: 700; color: var(--text); border: 1px solid transparent; background: transparent; border-radius: 7px; padding: 3px 7px; min-width: 180px; flex: 1; }
  .group-name-input:hover, .group-name-input:focus { border-color: var(--border); background: white; outline: none; }
  .group-file { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 12px; border-top: 1px solid var(--border); }
  .group-empty { padding: 10px 12px; border-top: 1px dashed var(--border); font-size: 11.5px; color: var(--muted); }
  .file-name { font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .file-meta { font-size: 11.5px; color: var(--muted); white-space: nowrap; }

  .confirm-bar {
    display: flex; align-items: center; justify-content: space-between;
    margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); gap: 10px; flex-wrap: wrap;
  }
  .options { display: flex; align-items: center; gap: 12px; font-size: 12.5px; color: var(--muted); }
  .options label { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; }

  .progress-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
  .progress-title { font-size: 13.5px; font-weight: 700; }
  .progress-pct { font-size: 14px; font-weight: 800; color: var(--primary); }
  .bar-track { width: 100%; height: 9px; background: rgba(15, 23, 42, 0.08); border-radius: 999px; overflow: hidden; }
  .bar-fill {
    height: 100%; width: 0%;
    background: linear-gradient(90deg, #4f46e5, #818cf8, #10b981);
    background-size: 200% 100%; border-radius: 999px; transition: width 0.35s ease;
    animation: shimmer 2.2s linear infinite;
  }
  @keyframes shimmer { 0% { background-position: 0% 50%; } 100% { background-position: 200% 50%; } }
  .stages-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-top: 12px; }
  .stage-box {
    background: white; border: 1px solid var(--border); border-radius: 10px;
    padding: 8px 10px; font-size: 12px; color: var(--muted); font-weight: 600;
  }
  .stage-box.running { border-color: var(--primary); background: var(--primary-soft); color: var(--primary); }
  .stage-box.done { border-color: rgba(16, 185, 129, 0.4); background: var(--green-soft); color: #047857; }
  .log-box {
    margin-top: 10px; background: #0f172a; color: #cbd5e1;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; line-height: 1.5;
    padding: 10px 12px; border-radius: 10px; max-height: 150px; overflow-y: auto; user-select: text; white-space: pre-wrap;
  }

  .deliver-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }
  .md-card { background: white; border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; display: flex; flex-direction: column; gap: 8px; }
  .md-title { font-size: 13px; font-weight: 700; }
  .md-desc { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
  .md-actions { display: flex; gap: 6px; flex-wrap: wrap; }

  .llm-panel {
    margin-top: 12px; padding: 13px 15px; border-radius: 12px;
    background: linear-gradient(135deg, rgba(79, 70, 229, 0.06), rgba(16, 185, 129, 0.06));
    border: 1px solid rgba(79, 70, 229, 0.2);
  }
  .llm-checks { display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0; }
  .llm-chip {
    display: inline-flex; align-items: center; gap: 6px; background: white;
    border: 1px solid var(--border); padding: 6px 10px; border-radius: 9px; font-size: 12px; cursor: pointer;
  }
  .llm-chip.disabled { opacity: 0.48; }

  .compare-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; }
  .compare-col {
    border: 1px solid var(--border); border-radius: 12px; background: #f8fafc;
    display: flex; flex-direction: column; max-height: 62vh; overflow: hidden;
  }
  .compare-col-head {
    padding: 10px 12px; background: white; border-bottom: 1px solid var(--border);
    display: flex; justify-content: space-between; align-items: center; gap: 6px;
  }
  .compare-col-body {
    padding: 12px; overflow-y: auto; font-family: ui-monospace, Menlo, monospace;
    font-size: 11.5px; line-height: 1.55; white-space: pre-wrap; user-select: text;
  }

  .form-section-title {
    grid-column: 1 / -1; font-size: 12.5px; font-weight: 800; color: var(--primary);
    margin-top: 8px; padding-bottom: 4px; border-bottom: 1px solid var(--border);
  }
  .form-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }
  .form-field { display: flex; flex-direction: column; gap: 4px; }
  .form-field.full { grid-column: 1 / -1; }
  .form-field label { font-size: 12px; font-weight: 700; }
  .form-field input, .form-field select {
    border: 1px solid var(--border); border-radius: 9px; padding: 8px 11px; font-size: 12.5px;
    background: white; color: var(--text); outline: none; user-select: text;
  }
  .form-field input:focus, .form-field select:focus { border-color: var(--primary); box-shadow: 0 0 0 3px var(--primary-soft); }
  .form-hint { font-size: 11px; color: var(--muted); }

  .modal-bg {
    position: fixed; inset: 0; background: rgba(15, 23, 42, 0.48); backdrop-filter: blur(4px);
    display: none; align-items: center; justify-content: center; padding: 20px; z-index: 99;
  }
  .modal-bg.open { display: flex; }
  .modal-box {
    background: white; border-radius: 16px; width: 100%; max-width: 900px; max-height: 85vh;
    display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 24px 60px rgba(15, 23, 42, 0.25);
  }
  .modal-head { padding: 13px 16px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
  .modal-body { padding: 14px 16px; overflow-y: auto; }

  .toast {
    position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%) translateY(20px);
    background: #0f172a; color: white; padding: 9px 18px; border-radius: 999px; font-size: 13px; font-weight: 600;
    opacity: 0; pointer-events: none; transition: all 0.25s; z-index: 120;
  }
  .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
  .hidden { display: none !important; }
  .error-banner {
    margin-top: 10px; padding: 10px 12px; border-radius: 10px;
    background: var(--red-soft); border: 1px solid rgba(239, 68, 68, 0.3); color: #b91c1c; font-size: 12px; user-select: text;
  }
  /* One lesson, one row. Keep the controls aligned across the entire library. */
  .app-shell {max-width:1180px}
  .brand p {max-width:380px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .library {background:#fff;padding:0;overflow:hidden}
  .library-head,.library-tools,.library-title,.lesson-actions,.part-picker,.extra-actions {display:flex;align-items:center;gap:8px}
  .library-head {justify-content:space-between;padding:18px 20px 10px;flex-wrap:wrap;gap:10px}
  .library-title {font-size:18px;font-weight:700;gap:12px}
  #totals,.library-tools label,.library-tip,.lesson-meta,.part-caption {font-size:12px;color:#59677c;font-weight:450;line-height:1.45}
  .library-tools input,.library-tools select {font:inherit;color:#334155;background:white;border:1px solid #dbe1eb;border-radius:8px;padding:0 9px;height:31px}
  .library-tools input {font-size:12px;width:140px;user-select:text}
  .library-tools label {display:flex;align-items:center;gap:6px}
  .library-tools .btn {height:31px}
  .library-tip {margin:0 20px 14px}
  #checkPanel {background:#f5f7ff;border:1px solid #dfe4f6;border-radius:10px;padding:9px 14px;margin:0 20px 14px;font-size:12px;color:#435272;line-height:1.5}
  #checkPanel summary {cursor:pointer;font-weight:650;color:#423ab9}
  #checkPanel summary span {color:#65708b;font-weight:400;margin-left:10px}
  #checkPanel p {margin:8px 0}
  #reviewCourses,.review-controls,.review-links {display:flex;gap:6px 12px;flex-wrap:wrap;align-items:center}
  #reviewCourses {margin:10px 0;max-height:140px;overflow:auto}
  #reviewCourses label {cursor:pointer;display:flex;align-items:center;gap:4px;overflow-wrap:anywhere}
  #reviewCourses input {width:auto;accent-color:#5145dd}
  #batchCap {width:72px;font-size:13px;padding:5px}
  #cancelReview[hidden] {display:none}
  #reviewStatus {display:block;font-weight:550;color:#332e91;overflow-wrap:anywhere}
  #reviewStatus:not(:empty) {margin-top:8px}
  .review-links .audit-link {color:#3c37aa}
  #keyState {font-size:12px;font-weight:500;line-height:1.5;color:#56627a}
  #keyState[data-verified="yes"] {color:#107052}
  .library button:focus-visible,.library select:focus-visible,.library input:focus-visible {outline:3px solid #a5b4fc;outline-offset:2px}
  .lesson {border-top:1px solid #e6eaf1}
  .lesson:hover {background:#fafbff}
  .lesson-row,.library-cols {display:grid;grid-template-columns:minmax(190px,1fr) 190px 300px;gap:14px;align-items:center;padding:14px 20px}
  .library-cols {background:#f6f8fc;color:#58657a;font-size:12px;font-weight:600;padding-block:8px;border-top:1px solid #e6eaf1}
  .lesson-info {display:flex;align-items:center;gap:12px;min-width:0}
  .lesson-doc {color:#5148ce;background:#eeedff;border-radius:10px;flex:none;width:36px;height:42px;display:grid;place-items:center}
  .lesson-heading {font-size:14.5px;line-height:1.5;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:650}
  .lesson-meta,.part-caption {margin-top:4px;font-variant-numeric:tabular-nums}
  .part-caption {font-size:11.5px}
  .part-picker {gap:4px;min-height:27px;flex-wrap:wrap;max-width:190px}
  .part-button {padding:0 4px;position:relative;cursor:pointer;border-radius:7px;border:1px solid #dce1eb;background:#fff;min-width:28px;min-height:28px;color:#475569;font:600 12px -apple-system,sans-serif}
  .part-button:hover {border-color:var(--primary)}
  .part-button.copied {border-color:#b9e7d9;background:#e7f8f2;color:#067354}
  .part-button[aria-pressed=true] {color:var(--primary);border-color:#7065e9;background:#ecebff;box-shadow:0 0 0 1px #7065e9 inset}
  .part-button.copied::after {content:"";position:absolute;right:2px;top:2px;width:4px;height:4px;background:#098967;border-radius:50%}
  .single-badge {display:inline-flex;align-items:center;height:26px;padding:0 10px;font-size:12px;background:#e8f6f1;color:#086552;border-radius:8px}
  .lesson-actions {gap:6px;justify-content:space-between}
  .lesson-actions .btn,.extra-actions .btn {font-size:12px;height:32px;justify-content:center;padding:0 10px;white-space:nowrap}
  .lesson-actions .btn-primary {min-width:92px;background:#5046d9;box-shadow:0 2px 3px #4338ca18}
  .lesson-actions .btn-primary:hover {background:#4138bc}
  .lesson-more {border:none;background:transparent;color:#535f76;font:600 12px -apple-system,sans-serif;min-height:32px;padding:0 4px;cursor:pointer}
  .extra-actions {flex-wrap:wrap}
  .lesson-detail {margin:0 20px 14px;padding:13px;background:#f6f8fc;border-radius:10px}
  .lesson-detail .llm-panel {background:transparent;border:none;border-top:1px solid #e0e5ee;margin-top:12px;padding:12px 0 0;border-radius:0}
  .lesson-detail .md-card {margin-top:6px;flex-direction:row;align-items:center;justify-content:space-between;flex-wrap:wrap}
  #noResults {text-align:center;font-size:13px;color:#677489;padding:30px}
  #deliverGrid {grid-template-columns:1fr}
  #deliverGrid .md-card {flex-direction:row;align-items:center;justify-content:space-between}
  @media(max-width:960px) {
    .brand p {display:none}
    .lesson-row,.library-cols {grid-template-columns:minmax(155px,1fr) 172px 286px;padding-inline:14px;gap:10px}
    .part-picker {max-width:172px}
    .part-button {min-width:25px;padding:0 3px}
    .lesson-doc {display:none}
    .lesson-meta {font-size:11px}
    .lesson-actions .btn {padding-inline:8px}
  }
  @media(max-width:760px) {
    .library-cols {display:none}
    .lesson-row {grid-template-columns:minmax(0,1fr) 172px}
    .lesson-actions {grid-column:1/-1;justify-content:flex-start}
  }
</style>
</head>
<body>
<div class="app-shell">
  <div class="topbar">
    <div class="brand">
      <div class="brand-badge">C2N</div>
      <div>
        <h1>Course2Notion</h1>
        <p>课程转录与笔记整理</p>
      </div>
    </div>
    <div class="tabs">
      <button class="tab-btn active" id="tabWork" onclick="switchTab('work')">✨ 批量工作台</button>
      <button class="tab-btn" id="tabHistory" onclick="switchTab('history')">📚 发给 AI</button>
      <button class="tab-btn" id="tabSkills" onclick="switchTab('skills')">🧠 笔记 Skill</button>
      <button class="tab-btn" id="tabSettings" onclick="switchTab('settings')">⚙️ 设置</button>
    </div>
  </div>

  <!-- WORK TAB -->
  <div id="viewWork">
    <div class="card hidden" id="notifyNotice" style="margin-bottom:14px; border-color:rgba(79,70,229,0.18); background:#eef2ff;">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap;">
        <div style="font-size:12.5px; line-height:1.6; color:#4338ca;">
          <b>🔔 完成通知还是脚本图标？</b> 因为 macOS 还没有允许 Course2Notion 发通知。允许后会改用带 C2N 图标的软件通知（只会请求一次）。
        </div>
        <div style="display:flex; gap:8px;">
          <button class="btn btn-primary btn-xs" id="btnAskNotify" onclick="askNotificationPermission()">请求通知权限</button>
          <button class="btn btn-secondary btn-xs" onclick="openNotificationSettings()">打开系统通知设置</button>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="dropzone" id="dropzone" onclick="pickFiles()">
        <div style="font-size:32px;">📥</div>
        <div class="drop-title">把视频、音频或讲义资料拖到这里（支持一次拖入多节课自动排队）</div>
        <div class="drop-sub">支持视频 + Word / PDF / PPT 组合拖入；文件齐全后可「加入队列」或直接「开始转录」</div>
        <div class="format-pills">
          <span class="pill">🎬 MP4 / MKV / MOV / WebM</span>
          <span class="pill">🎧 MP3 / M4A / WAV / FLAC</span>
          <span class="pill">📄 DOCX / PDF / PPTX / MD</span>
        </div>
      </div>

      <div class="workflow" role="group" aria-label="转录模式">
        <label><input type="radio" name="workflow" value="standard" checked onchange="updateMode()">常规转录</label>
        <label><input type="radio" name="workflow" id="usePrecision" value="precision" onchange="updateMode()">OpenAI 中德精校</label>
        <div id="standardHint">沿用当前语音和画面服务 · 仅讲义时本机解析</div>
        <div id="precisionHint" hidden>
          向 OpenAI 发送音频片段、抽帧与讲义节选，按 API 用量计费。仅讲义时本机解析。
          <button class="btn btn-secondary btn-xs" id="budgetHint" onclick="switchTab('settings')">设置密钥与预算</button><br>
          <label><input type="checkbox" id="alignSpeakers">另发音轨到 AssemblyAI 对齐说话人（独立计费）</label>
          <label><input type="checkbox" id="describeHandouts">将讲义图块发给 OpenAI 逐图描述（可能包含整页，另计入本课预算）</label>
          未勾选时讲义图片仅在本机分类。图示索引仅写文字。
        </div>
      </div>
      <div class="quick-bar">
        <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
          <button class="btn btn-secondary" onclick="pickFiles()">＋ 添加文件</button>
          <select id="workSkillSelect" onchange="updateSkillHint()" style="border:1px solid var(--border); border-radius:10px; padding:8px 10px; font-size:12.5px; background:white; color:var(--text); max-width:260px;" title="输出方式 · 仅转录或附加可选模板"></select>
          <select id="workSceneMode" style="border:1px solid var(--border); border-radius:10px; padding:8px 10px; font-size:12.5px; background:white; color:var(--text);" title="选择说话人角色场景模式">
            <option value="course">🎓 中德课堂（老师 / 学生）</option>
            <option value="meeting">💼 会议模式（主讲 / 参会者）</option>
            <option value="interview">🎙️ 访谈模式（嘉宾 / 主持人）</option>
            <option value="generic">🗣️ 通用模式（中英德 · 说话人编号）</option>
          </select>
        </div>
        <div style="display:flex; gap:6px; align-items:center;">
          <button class="btn btn-secondary btn-xs" id="btnUndo" onclick="undoAction()" title="快捷键 ⌘Z">↩️ 撤销 (⌘Z)</button>
          <button class="btn btn-ghost hidden" id="btnClear" onclick="clearFiles()">清空待选</button>
        </div>
      </div>

      <div id="skillHintBar" style="margin-top:10px; padding:7px 12px; border-radius:10px; font-size:12px; line-height:1.45; background:rgba(15,23,42,0.035); border:1px solid rgba(15,23,42,0.06); color:var(--muted);">
        <span id="skillHintText">每组一个 MD，含转录、图示线索和核验结果。可直接配合外部 Skill 使用。</span>
      </div>

      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; margin-top:12px;">
        <div style="font-size:12px; color:var(--muted); line-height:1.5;"><b style="color:var(--text);">📚 课程分组</b> · 一组 = 一节课（讲义 + 视频）。可先加第一节课并加入队列，再点右侧「新建下一组」加第二节课；也会按你的添加顺序自动排队，输出到 <code>日期_序号_课程名.md</code>。</div>
        <button class="btn btn-secondary btn-xs" id="btnNewGroup" onclick="newGroup()" disabled>➕ 新建下一组</button>
      </div>

      <div class="staged-list" id="stagedList"></div>

      <div class="confirm-bar">
        <div class="options">
          <span id="readySummary" style="font-weight:600; color:var(--text);">等待添加素材...</span>
          <label><input type="checkbox" id="chkForce" /> 强制重跑</label>
          <label><input type="checkbox" id="chkKeepTmp" /> 保留切片</label>
        </div>
        <div style="display:flex; gap:8px;">
          <button class="btn btn-secondary" id="btnEnqueue" disabled onclick="enqueueStaged()">➕ 加入批量队列</button>
          <button class="btn btn-primary" id="btnStart" disabled onclick="startJob()">🚀 确认并开始转录</button>
        </div>
      </div>
    </div>

    <!-- Batch Queue Card -->
    <div class="card hidden" id="queueCard" style="margin-top:14px;">
      <div style="display:flex; justify-content:space-between; align-items:center;">
        <div style="font-size:14px; font-weight:700;">📋 批量转录队列 (<span id="queueCount">0</span>)</div>
        <div style="display:flex; gap:8px;">
          <button class="btn btn-secondary btn-xs hidden" id="btnPauseQueue" onclick="togglePauseJob()">⏸ 暂停</button>
          <button class="btn btn-danger btn-xs" id="btnClearQueue" onclick="clearQueue()">🧹 清空队列</button>
          <button class="btn btn-secondary btn-xs" onclick="clearFinishedQueue()">清理已完成</button>
          <button class="btn btn-primary btn-xs" id="btnRunQueue" onclick="startJob()">▶ 运行队列</button>
        </div>
      </div>
      <div class="queue-list" id="queueList"></div>
    </div>

    <!-- Live Progress Card -->
    <div class="card hidden" id="progressCard" style="margin-top:14px;">
      <div class="progress-head">
        <div class="progress-title" id="progHeadline">准备就绪</div>
        <div class="progress-pct" id="progPct">0%</div>
      </div>
      <div class="bar-track"><div class="bar-fill" id="progFill"></div></div>
      <div class="stages-grid">
        <div class="stage-box" id="st-doc">📄 1. 解析讲义</div>
        <div class="stage-box" id="st-media">🎬 2. 智能抽帧</div>
        <div class="stage-box" id="st-cloud">⚡ 3. 双轨识别</div>
        <div class="stage-box" id="st-export">📦 4. 导出文件</div>
      </div>
      <div class="error-banner hidden" id="errorBanner"></div>
      <div class="log-box" id="logBox">等待日志...</div>
    </div>

    <!-- Latest Claim Card -->
    <div class="card hidden" id="claimCard" style="margin-top:14px;">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
        <div>
          <div style="font-size:15px; font-weight:700; color:#065f46;">🎉 发给 AI 的课程文件</div>
          <div style="font-size:11.5px; color:var(--muted);" id="claimDirLabel"></div>
        </div>
        <div style="display:flex; gap:8px;">
          <button class="btn btn-primary btn-xs" onclick="switchTab('history')">发给 AI →</button>
          <button class="btn btn-secondary btn-xs" id="btnCopyPrompt">复制全文</button>
          <button class="btn btn-secondary btn-xs" id="btnOpenFinder">📂 访达打开</button>
        </div>
      </div>
      <div class="deliver-grid" id="deliverGrid"></div>
    </div>
  </div>

  <!-- HISTORY + MULTI-MODEL NOTE SYNTHESIS TAB -->
  <div id="viewHistory" class="hidden">
    <div class="card library">
      <div class="library-head">
        <div class="library-title">课程文件 <span id="totals"></span></div>
        <div class="library-tools">
          <input id="findLesson" type="search" aria-label="搜索课程" placeholder="搜索课程" oninput="filterLibrary()">
          <label>每份上限
            <select id="partLimit" onchange="refreshHistory()">
              <option value="">跟随设置</option>
              <option value="12000">1.2 万字</option>
              <option value="24000">2.4 万字</option>
              <option value="40000">4 万字</option>
              <option value="60000">6 万字</option>
              <option value="0">不拆分</option>
            </select>
          </label>
          <button id="refreshLibrary" class="btn btn-secondary btn-xs" onclick="refreshHistory()">刷新</button>
        </div>
      </div>
      <div class="library-tip">上传文件请点「完整 MD」。分次粘贴请按编号发到同一对话，复制后自动选中下一份。</div>
      <details id="checkPanel">
        <summary>复核旧课<span>复用转录缓存 · 保留原稿</span></summary>
        <div id="reviewCourses"></div>
        <div class="review-controls">
          <button class="btn btn-secondary btn-xs" id="localReview" onclick="reviewSelected(false)">仅本机检查</button>
          <label>本组累计上限（美元） <input id="batchCap" type="number" step="0.01" min="0.01" max="100" value="5"></label>
          <button class="btn btn-primary btn-xs" id="cloudReview" onclick="reviewSelected(true)">用 OpenAI 复核所选课</button>
          <button class="btn btn-secondary btn-xs" id="cancelReview" hidden onclick="this.disabled=true;window.pywebview.api.stop_review()">停止后续请求</button>
        </div>
        <p>本机检查发言间隔、身份线索及原件。云端会发送待核 PDF 页、每课最多 3 段 45 秒音频、抽帧及相关讲义节选。疑点另用 GPT-5.4 复核，每课最多加查 4 页。按同组课程和单课分别累计预留，实际费用以账单为准。</p>
        <output id="reviewStatus" role="status"></output>
      </details>
      <div id="historyNotice" role="status" class="library-tip" hidden></div>
      <div id="historyContainer"></div>
      <div id="noResults" hidden>未找到匹配的课程</div>
    </div>
  </div>

  <!-- SKILLS TAB -->
  <div id="viewSkills" class="hidden">
    <div class="card">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; flex-wrap:wrap; gap:8px;">
        <div>
          <div style="font-size:15px; font-weight:700;">🧠 笔记输出 Skill 模板库</div>
          <div style="font-size:12px; color:var(--muted); margin-top:2px;">内置多套精选笔记模板，支持自由新建/编辑个人专属 Skill，并可随时设为默认或按课切换</div>
        </div>
        <button class="btn btn-primary btn-xs" onclick="resetSkillForm()">➕ 新建自定义 Skill</button>
      </div>

      <div id="skillsList" style="display:flex; flex-direction:column; gap:8px; margin-bottom:16px;"></div>

      <div style="border:1px dashed rgba(79,70,229,0.35); border-radius:12px; padding:14px; background:rgba(79,70,229,0.03);">
        <div style="font-size:13px; font-weight:700; margin-bottom:10px;" id="skillFormTitle">➕ 创建 / 编辑自定义 Skill</div>
        <input type="hidden" id="skillId" />
        <div class="form-grid">
          <div class="form-field">
            <label>Skill 名称</label>
            <input type="text" id="skillName" placeholder="例如：语言备考精讲笔记 / 技术实战笔记" />
          </div>
          <div class="form-field">
            <label>图标 Emoji</label>
            <input type="text" id="skillIcon" placeholder="🎧" value="📝" />
          </div>
          <div class="form-field full">
            <label>简介说明</label>
            <input type="text" id="skillDesc" placeholder="简短描述适用场景与输出结构" />
          </div>
          <div class="form-field full">
            <label>Skill 完整指令 / 提示词正文（可选占位符：{{LESSON_NAME}}、{{DURATION}}、{{SPLIT_NOTICE}}）</label>
            <textarea id="skillContent" rows="12" style="border:1px solid var(--border); border-radius:10px; padding:10px 12px; font-family:ui-monospace,Menlo,monospace; font-size:12px; line-height:1.55; resize:vertical; user-select:text;"></textarea>
          </div>
        </div>
        <div style="margin-top:10px; display:flex; justify-content:flex-end; gap:8px;">
          <button type="button" class="btn btn-secondary btn-xs" onclick="resetSkillForm()">清空重置</button>
          <button type="button" class="btn btn-primary btn-xs" onclick="saveSkillUI()">💾 保存 Skill</button>
        </div>
      </div>
    </div>
  </div>

  <!-- SETTINGS TAB -->
  <div id="viewSettings" class="hidden">
    <div class="card" id="updateCard" style="margin-bottom:14px;">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap;">
        <div>
          <div style="font-size:15px; font-weight:700;">🔄 检查更新</div>
          <div id="updateSubtitle" style="font-size:11.5px; color:var(--muted); margin-top:2px;">从 GitHub Releases 获取 Course2Notion 最新正式版</div>
        </div>
        <div style="display:flex; gap:8px; flex-wrap:wrap;">
          <button class="btn btn-primary btn-xs" id="btnCheckUpdate" onclick="checkUpdateUI()">🔄 检查更新</button>
          <button class="btn btn-success btn-xs hidden" id="btnInstallUpdate" onclick="installUpdateUI()">⚡ 安装更新并重启</button>
          <button class="btn btn-secondary btn-xs hidden" id="btnDownloadUpdate" onclick="downloadUpdateUI()">⬇️ 仅下载 DMG</button>
          <button class="btn btn-secondary btn-xs" id="btnOpenRelease" onclick="openUpdateRelease()">🌐 打开发布页</button>
        </div>
      </div>
      <div id="updateStatus" style="margin-top:10px; font-size:12.5px; color:var(--muted); line-height:1.6;">打开设置时会自动检查最新版本...</div>
    </div>

    <div class="card">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
        <div>
          <div style="font-size:15px; font-weight:700;">⚙️ 云端 API 密钥与参数设置</div>
          <div style="font-size:11.5px; color:var(--muted);" id="settingsEnvPath"></div>
        </div>
        <button class="btn btn-primary" onclick="saveSettings()">💾 保存设置</button>
      </div>

      <div class="form-grid">
        <div class="form-section-title">OpenAI 中德精校与旧课复核 · 按需调用</div>
        <div class="form-field">
          <label for="reviewKey">OpenAI 专用 API Key</label>
          <input id="reviewKey" type="password" autocomplete="off" placeholder="留空保留现有密钥">
          <div id="keyState" role="status"></div>
          <label><input id="clearReviewKey" type="checkbox" style="width:auto"> 清除专用密钥</label>
        </div>
        <div class="form-field">
          <label for="reviewLimit">每课预估费用上限（美元）</label>
          <input id="reviewLimit" type="number" min="0.01" max="100" step="0.01" value="5">
          <div style="font-size:12px;color:var(--muted)">预计超出会暂停并保存进度，实际费用以平台账单为准。可复用官方 OpenAI 地址的现有密钥。</div>
        </div>
        <div class="form-section-title">1. 常规转录 · 语音和画面服务</div>
        <div class="form-field full">
          <label>🎧 专职耳朵（语音听写 ASR — 可选内置或下方添加的任意 OpenAI 兼容服务商）</label>
          <select id="setEarProvider"></select>
        </div>
        <div class="form-field full">
          <label>👁️ 专职眼睛（画面 PPT/板书识别 — 可选 Gemini 免费池或下方任意 OpenAI / Claude 视觉模型）</label>
          <select id="setEyeProvider"></select>
        </div>

        <div class="form-section-title">2. 通用多模型服务商管理（支持无限添加 OpenAI / Claude / Gemini 协议 API Key）</div>
        <div class="form-field full">
          <div id="providerList" style="display:flex; flex-direction:column; gap:8px; margin-bottom:10px;"></div>
          <div style="border:1px dashed rgba(79,70,229,0.35); border-radius:12px; padding:12px; background:rgba(79,70,229,0.03);">
            <div style="font-size:12.5px; font-weight:700; margin-bottom:8px;" id="provFormTitle">➕ 添加新服务商（支持官方或任意中转站 / OpenRouter / DeepSeek / Claude / Kimi / Qwen）</div>
            <input type="hidden" id="provId" />
            <div class="form-grid">
              <div class="form-field">
                <label>服务商名称</label>
                <input type="text" id="provName" placeholder="例如：我的 Claude / OpenAI 中转 / DeepSeek" />
              </div>
              <div class="form-field">
                <label>API 协议类型</label>
                <select id="provProto" onchange="onProtoChange()">
                  <option value="openai">OpenAI 兼容协议 (/v1/chat/completions)</option>
                  <option value="anthropic">Anthropic Claude 协议 (/v1/messages)</option>
                  <option value="gemini">Google Gemini 原生协议</option>
                </select>
              </div>
              <div class="form-field">
                <label>Base URL（Gemini 原生可留空）</label>
                <input type="text" id="provBaseUrl" placeholder="https://api.openai.com/v1" />
              </div>
              <div class="form-field">
                <label>API Key</label>
                <input type="password" class="secret-input" id="provApiKey" placeholder="sk-... / sk-ant-... / AIza..." />
              </div>
              <div class="form-field full">
                <label>自定义模型列表（逗号分隔，或点右侧自动拉取）</label>
                <div style="display:flex; gap:8px;">
                  <input type="text" id="provModels" style="flex:1;" placeholder="转录可填 gpt-transcribe，笔记请单独配置" />
                  <button type="button" class="btn btn-secondary btn-xs" onclick="fetchRemoteModelsUI()">🔍 自动拉取模型</button>
                </div>
              </div>
              <div class="form-field full" style="flex-direction:row; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
                <div style="display:flex; gap:14px; font-size:12px;">
                  <label style="display:inline-flex; align-items:center; gap:5px; cursor:pointer;"><input type="checkbox" id="provRoleNote" checked /> ✍️ 笔记生成/对比</label>
                  <label style="display:inline-flex; align-items:center; gap:5px; cursor:pointer;"><input type="checkbox" id="provRoleEye" checked /> 👁️ 专职眼睛</label>
                  <label style="display:inline-flex; align-items:center; gap:5px; cursor:pointer;"><input type="checkbox" id="provRoleEar" /> 🎧 专职耳朵(ASR)</label>
                </div>
                <div style="display:flex; gap:6px;">
                  <button type="button" class="btn btn-secondary btn-xs" onclick="resetProvForm()">重置</button>
                  <button type="button" class="btn btn-primary btn-xs" onclick="saveProviderUI()">💾 保存此服务商</button>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div class="form-section-title">3. 内置免费层耳朵 / 眼睛默认密钥与抽帧参数</div>
        <div class="form-field">
          <label>AssemblyAI API Key（默认免费耳朵）</label>
          <input type="password" class="secret-input" id="setAaiKey" placeholder="填入 AssemblyAI 免费 API Key" />
        </div>
        <div class="form-field">
          <label>AssemblyAI Speech Models</label>
          <input type="text" id="setAaiModels" />
        </div>
        <div class="form-field">
          <label>Deepgram API Key（备选免费耳朵）</label>
          <input type="password" class="secret-input" id="setDgKey" placeholder="切换 Deepgram 时填写" />
        </div>
        <div class="form-field">
          <label>Gemini API Key（默认免费眼睛池）</label>
          <input type="password" class="secret-input" id="setGeminiKey" placeholder="填入 Gemini API Key" />
        </div>
        <div class="form-field full">
          <label>Gemini 免费模型池（拥堵/限流自动秒切）</label>
          <input type="text" id="setGeminiModels" />
        </div>
        <div class="form-field">
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer; margin-top:4px;">
            <input type="checkbox" id="setSceneDetect" /> 开启智能场景变化抽帧（推荐，提速 3-5 倍）
          </label>
          <span class="form-hint">自动过滤静止 PPT 帧，仅在翻页/板书变化时抽帧，保留真实时间戳</span>
        </div>
        <div class="form-field">
          <label>场景变化阈值 (0.015 ~ 0.08，越小越灵敏)</label>
          <input type="text" id="setSceneTh" placeholder="0.025" />
        </div>
        <div class="form-field">
          <label>关闭场景抽帧时的固定抽帧率 (EYE_FPS)</label>
          <input type="text" id="setEyeFps" placeholder="0.25" />
        </div>
        <div class="form-field">
          <label>长视频切片时长（分钟）</label>
          <input type="text" id="setChunkMin" placeholder="30" />
        </div>
        <div class="form-field">
          <label>发给 AI · 每份字数上限（0 表示不拆分）</label>
          <input type="number" min="0" id="setMaxChars" placeholder="24000" />
        </div>
        <div class="form-field">
          <label style="display:flex; align-items:center; gap:6px; cursor:pointer; margin-top:4px;">
            <input type="checkbox" id="setDiarize" /> 🎙️ 开启说话人区分（自动按场景标注发言者）
          </label>
          <span class="form-hint">AssemblyAI / Deepgram 自动按声纹区分不同发言人</span>
        </div>
        <div class="form-field">
          <label>默认说话人场景模式</label>
          <select id="setDiarizeMode">
            <option value="course">🎓 课堂模式（【老师】 / 【我 / 学生】）</option>
            <option value="meeting">💼 会议模式（【主讲 / 主持人】 / 【参会者】）</option>
            <option value="interview">🎙️ 访谈模式（【受访者 / 嘉宾】 / 【主持人】）</option>
            <option value="generic">🗣️ 通用模式（【说话人 A】 / 【说话人 B】）</option>
          </select>
        </div>

        <div class="form-section-title">4. 可选 · Notion 同步与输出目录</div>
        <div class="form-field full form-hint">同步会把选中的笔记新建为页面。需另行授权 Notion 集成并连接目标页。此操作不读取 Notion Skill，也不继承 ChatGPT 的连接。</div>
        <div class="form-field">
          <label>Notion Integration Token (NOTION_API_KEY)</label>
          <input type="password" class="secret-input" id="setNotionKey" placeholder="ntn_... 或 secret_..." />
        </div>
        <div class="form-field">
          <label>目标 Notion 页面或数据库 ID / 链接</label>
          <input type="text" id="setNotionParent" placeholder="粘贴 Notion 页面链接或 32 位 ID" />
        </div>
        <div class="form-field full">
          <label>输出目录（点击右侧按钮用图形化窗口选择）</label>
          <div style="display:flex; gap:8px; align-items:center;">
            <input type="text" id="setOutputDir" style="flex:1;" readonly placeholder="~/Documents/course2notion-b1/output" />
            <button type="button" class="btn btn-secondary" onclick="pickOutputDir()">📂 选择文件夹</button>
          </div>
        </div>
      </div>

      <div style="margin-top:14px; display:flex; justify-content:space-between; align-items:center;">
        <label style="font-size:12px; color:var(--muted); display:inline-flex; align-items:center; gap:6px; cursor:pointer;">
          <input type="checkbox" onchange="toggleKeyVisibility(this.checked)" /> 显示明文 API Key
        </label>
        <button class="btn btn-primary" onclick="saveSettings()">💾 保存设置</button>
      </div>
    </div>
  </div>
</div>

<!-- Preview / Multi-Model Compare Modal -->
<div class="modal-bg" id="previewModal" onclick="if(event.target===this) closePreview()">
  <div class="modal-box">
    <div class="modal-head">
      <strong id="previewTitle">预览</strong>
      <button class="btn btn-secondary btn-xs" onclick="closePreview()">关闭</button>
    </div>
    <div class="modal-body" id="previewBody"></div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
  let pollTimer = null;
  let cachedLLMTargets = [];
  let cachedSkills = [];
  let defaultSkillId = '';

  function showToast(msg) {
    const el = document.getElementById('toast');
    el.textContent = msg;
    el.classList.add('show');
    setTimeout(() => el.classList.remove('show'), 2800);
  }

  function esc(s) {
    return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function escJs(s) {
    return String(s || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'");
  }

  function switchTab(tab) {
    ['work', 'history', 'skills', 'settings'].forEach(t => {
      document.getElementById('tab' + t[0].toUpperCase() + t.slice(1)).classList.toggle('active', t === tab);
      document.getElementById('view' + t[0].toUpperCase() + t.slice(1)).classList.toggle('hidden', t !== tab);
    });
    if (tab === 'history') refreshHistory();
    if (tab === 'skills') refreshSkills();
    if (tab === 'settings') loadSettings();
  }

  async function refreshSkills() {
    const res = await window.pywebview.api.get_skills();
    cachedSkills = res.skills || [];
    defaultSkillId = res.default_skill_id || 'none';

    // Populate work dropdown (defaults to Pure Transcription / No Skill!)
    const workSel = document.getElementById('workSkillSelect');
    if (workSel) {
      const cur = workSel.value || defaultSkillId || 'none';
      const noneOpt = '<option value="none">📄 仅转录（无笔记指令）</option>';
      workSel.innerHTML = noneOpt + cachedSkills.map(s => `<option value="${esc(s.id)}">${esc(s.icon || '📝')} ${esc(s.name)}</option>`).join('');
      if (cur === 'none') workSel.value = 'none';
      else if (cur && cachedSkills.some(s => s.id === cur)) workSel.value = cur;
      else workSel.value = 'none';
      updateSkillHint();
    }

    // Render Skills management list
    const listBox = document.getElementById('skillsList');
    if (!listBox) return;
    listBox.innerHTML = cachedSkills.map(s => {
      const isDef = s.id === defaultSkillId;
      const badge = s.builtin ? '<span class="kind-tag q-pending">内置模板</span>' : '<span class="kind-tag kind-doc">自定义</span>';
      const defTag = isDef ? '<span class="kind-tag kind-video">⭐ 当前默认</span>' : '';
      return `
        <div class="file-row" style="align-items:flex-start;">
          <div style="min-width:0; flex:1;">
            <div style="display:flex; align-items:center; gap:7px; flex-wrap:wrap;">
              <span style="font-size:15px;">${esc(s.icon || '📝')}</span>
              <strong style="font-size:13.5px;">${esc(s.name)}</strong>
              ${badge} ${defTag}
            </div>
            <div style="font-size:12px; color:var(--muted); margin-top:4px;">${esc(s.description || '')}</div>
          </div>
          <div style="display:flex; gap:5px; flex-wrap:wrap;">
            ${!isDef ? `<button class="btn btn-secondary btn-xs" onclick="setDefaultSkillUI('${escJs(s.id)}')">⭐ 设为默认</button>` : ''}
            <button class="btn btn-secondary btn-xs" onclick="loadSkillIntoForm('${escJs(s.id)}', false)">${s.builtin ? '📋 复制修改' : '✏️ 编辑'}</button>
            ${!s.builtin ? `<button class="btn btn-ghost btn-xs" onclick="deleteSkillUI('${escJs(s.id)}')">删除</button>` : ''}
          </div>
        </div>
      `;
    }).join('');
  }

  function resetSkillForm() {
    document.getElementById('skillId').value = '';
    document.getElementById('skillName').value = '';
    document.getElementById('skillIcon').value = '📝';
    document.getElementById('skillDesc').value = '';
    document.getElementById('skillContent').value = '';
    document.getElementById('skillFormTitle').textContent = '➕ 创建新的自定义 Skill';
  }

  function loadSkillIntoForm(sid) {
    const s = cachedSkills.find(x => x.id === sid);
    if (!s) return;
    document.getElementById('skillId').value = s.builtin ? '' : s.id;
    document.getElementById('skillName').value = s.builtin ? (s.name + '（我的修改版）') : s.name;
    document.getElementById('skillIcon').value = s.icon || '📝';
    document.getElementById('skillDesc').value = s.description || '';
    document.getElementById('skillContent').value = s.content || '';
    document.getElementById('skillFormTitle').textContent = s.builtin ? `📋 基于内置模板创建自定义版：${s.name}` : `✏️ 正在编辑：${s.name}`;
    document.getElementById('skillContent').scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  async function saveSkillUI() {
    const res = await window.pywebview.api.save_skill({
      id: document.getElementById('skillId').value,
      name: document.getElementById('skillName').value,
      icon: document.getElementById('skillIcon').value,
      description: document.getElementById('skillDesc').value,
      content: document.getElementById('skillContent').value,
    });
    if (!res.ok) return showToast('❌ ' + res.error);
    resetSkillForm();
    await refreshSkills();
    showToast('✅ 笔记 Skill 已保存！');
  }

  async function setDefaultSkillUI(sid) {
    const res = await window.pywebview.api.set_default_skill(sid);
    if (!res.ok) return showToast('❌ ' + res.error);
    await refreshSkills();
    showToast('⭐ 已设为默认笔记输出 Skill');
  }

  async function deleteSkillUI(sid) {
    const res = await window.pywebview.api.remove_skill(sid);
    if (!res.ok) return showToast('❌ ' + res.error);
    await refreshSkills();
    showToast('🗑️ 已删除自定义 Skill');
  }

  function toggleKeyVisibility(show) {
    document.querySelectorAll('.secret-input').forEach(el => { el.type = show ? 'text' : 'password'; });
  }

  function renderStaged(groups) {
    groups = groups || [];
    const list = document.getElementById('stagedList');
    const btnClear = document.getElementById('btnClear');
    const btnStart = document.getElementById('btnStart');
    const btnEnq = document.getElementById('btnEnqueue');
    const summary = document.getElementById('readySummary');
    const btnNewGroup = document.getElementById('btnNewGroup');

    list.innerHTML = '';
    const allFiles = groups.reduce((acc, g) => acc.concat(g.files || []), []);
    if (!groups.length || !allFiles.length) {
      btnClear.classList.add('hidden');
      btnEnq.disabled = true;
      btnStart.disabled = (document.getElementById('queueList').children.length === 0);
      if (btnNewGroup) btnNewGroup.disabled = !groups.length;
      if (groups.length) {
        // A freshly created "next lesson" group can be empty while waiting for drops.
        groups.forEach(g => list.appendChild(buildGroupCard(g)));
        summary.textContent = '📚 下一组待添加：拖入本节课的讲义 + 视频（可继续拖入多节，自动排队）';
      } else {
        summary.textContent = '等待添加素材...';
      }
      return;
    }
    btnClear.classList.remove('hidden');
    btnEnq.disabled = false;
    btnStart.disabled = false;
    if (btnNewGroup) btnNewGroup.disabled = false;

    let v = 0, a = 0, d = 0;
    groups.forEach(g => list.appendChild(buildGroupCard(g, { v, a, d })));
    allFiles.forEach(f => { if (f.kind === 'video') v++; else if (f.kind === 'audio') a++; else d++; });
    const parts = [];
    if (v) parts.push(`${v} 个视频`);
    if (a) parts.push(`${a} 个音频`);
    if (d) parts.push(`${d} 份讲义`);
    summary.textContent = `✅ 已分 ${groups.length} 组：${parts.join(' + ')}`;
  }

  function buildGroupCard(g, counts) {
    const files = g.files || [];
    const card = document.createElement('div');
    card.className = 'group-card' + (g.active ? ' active' : '');
    const head = document.createElement('div');
    head.className = 'group-head';
    const nameHtml = files.length
      ? `<input class="group-name-input" value="${esc(g.title)}" title="课程名（默认取视频文件名，决定输出文件名与笔记标题）" onchange="renameGroup('${g.id}', this.value)" />`
      : `<span class="group-title">下一节课</span>`;
    head.innerHTML = `
      <div class="file-left" style="gap:7px; flex:1;">
        <span class="group-index">第 ${g.index} 组</span>
        ${nameHtml}
      </div>
      <div style="display:flex; gap:6px; align-items:center;">
        ${g.active ? '<span class="kind-tag q-running">当前组</span>' : ''}
        <span class="file-meta">${g.has_media ? '🎬 已含音视频' : '等待音视频'}</span>
      </div>
    `;
    card.appendChild(head);
    if (!files.length) {
      const empty = document.createElement('div');
      empty.className = 'group-empty';
      empty.textContent = '拖入下一节课的讲义和视频；加入队列后会自动排在上一节后面 → 每节课一个文件。';
      card.appendChild(empty);
      return card;
    }
    files.forEach(f => {
      const tag = f.kind === 'video' ? '🎬 视频' : (f.kind === 'audio' ? '🎧 音频' : '📄 讲义');
      const cls = f.kind === 'video' ? 'kind-video' : (f.kind === 'audio' ? 'kind-audio' : 'kind-doc');
      const row = document.createElement('div');
      row.className = 'group-file';
      row.innerHTML = `
        <div class="file-left">
          <span class="kind-tag ${cls}">${tag}</span>
          <span class="file-name" title="${esc(f.path)}">${esc(f.name)}</span>
        </div>
        <div style="display:flex; align-items:center; gap:8px;">
          <span class="file-meta">${f.ext.toUpperCase()} · ${f.size_human}</span>
          <button class="btn btn-ghost btn-xs" onclick="removeFile('${escJs(f.path)}')">✕</button>
        </div>
      `;
      card.appendChild(row);
    });
    return card;
  }

  function renderQueue(queue) {
    const card = document.getElementById('queueCard');
    const list = document.getElementById('queueList');
    document.getElementById('queueCount').textContent = queue.length;
    if (!queue.length) {
      card.classList.add('hidden');
      return;
    }
    card.classList.remove('hidden');
    list.innerHTML = '';
    const map = { pending: ['⏳ 排队中', 'q-pending'], running: ['🔄 处理中', 'q-running'], paused: ['⏸ 已暂停', 'q-paused'], done: ['✅ 已完成', 'q-done'], error: ['❌ 失败', 'q-error'] };
    queue.forEach(q => {
      const [label, cls] = map[q.status] || ['未知', 'q-pending'];
      const row = document.createElement('div');
      row.className = 'queue-row';
      const errorHtml = q.status === 'error'
        ? `<div class="queue-error"><b>失败原因：</b>${esc(q.error || '未知错误（没有记录到错误信息）')}</div>`
        : '';
      row.innerHTML = `
        <div style="display:flex; flex-direction:column; gap:6px; flex:1; min-width:0;">
          <div class="file-left">
            <span class="kind-tag ${cls}">${label}${(q.status === 'running' || q.status === 'paused') ? ' ' + q.progress + '%' : ''}</span>
            <span class="kind-tag q-pending">${q.media_kind==='doc_only'?'本机讲义':q.workflow==='precision'?((q.align_speakers?'OpenAI + 对齐':'OpenAI 精校')+(q.describe_handouts?' + 讲义图':'')):'常规'}</span>
            ${q.sequence ? `<span class="kind-tag q-pending" title="队列顺序号，同时用于输出文件名前缀">#${String(q.sequence).padStart(2, '0')}</span>` : ''}
            <span class="file-name">${esc(q.title)}</span>
            <span class="file-meta">${q.doc_paths.length ? '+ ' + q.doc_paths.length + ' 份讲义' : ''}</span>
          </div>
          ${errorHtml}
        </div>
        <div style="display:flex; gap:6px; flex-shrink:0;">
          ${q.status === 'error' ? `<button class="btn btn-primary btn-xs" onclick="retryQueueItem('${q.id}')">🔄 重试</button>` : ''}
          ${q.output_dir ? `<button class="btn btn-secondary btn-xs" onclick="window.pywebview.api.open_in_finder('${escJs(q.output_dir)}')">📂 打开</button>` : ''}
          ${q.status === 'running' ? `<button class="btn btn-secondary btn-xs" onclick="togglePauseJob()">⏸ 暂停</button>` : ''}
          ${q.status === 'paused' ? `<button class="btn btn-primary btn-xs" onclick="togglePauseJob()">▶ 继续</button>` : ''}
          <button class="btn btn-danger btn-xs" title="删除该任务（正在运行的任务会立即停止）" onclick="removeQueueItem('${q.id}')">🗑 删除</button>
        </div>
      `;
      list.appendChild(row);
    });
  }

  async function refreshNotificationNotice() {
    try {
      const st = await window.pywebview.api.get_notification_status();
      const box = document.getElementById('notifyNotice');
      if (!box) return;
      if (st && st.ready) box.classList.add('hidden'); else box.classList.remove('hidden');
      const ask = document.getElementById('btnAskNotify');
      if (ask) ask.classList.toggle('hidden', !!st && st.status === 1);
    } catch (e) {}
  }
  async function askNotificationPermission() {
    await window.pywebview.api.request_notification_permission();
    showToast('🔔 若系统弹出通知权限窗口，请点「允许」；若没弹出，请点「打开系统通知设置」开启 Course2Notion');
    setTimeout(refreshNotificationNotice, 1500);
    setTimeout(refreshNotificationNotice, 4000);
  }
  function openNotificationSettings() { window.pywebview.api.open_notification_settings(); }

  async function pickFiles() {
    const res = await window.pywebview.api.pick_files();
    renderStaged(res.groups || []);
    if (res.added) showToast(`已添加 ${res.added} 个文件`);
  }
  async function removeFile(p) { renderStaged(await window.pywebview.api.remove_file(p)); showToast('已移除文件（按 ⌘Z 可撤销）'); }
  async function clearFiles() { renderStaged(await window.pywebview.api.clear_files()); showToast('已清空待选列表（按 ⌘Z 可撤销）'); }
  async function newGroup() { renderStaged(await window.pywebview.api.new_group()); showToast('➕ 已新建下一组，拖入下一节课的讲义和视频即可'); }
  async function renameGroup(gid, title) { renderStaged(await window.pywebview.api.rename_group(gid, title)); }

  async function undoAction() {
    const res = await window.pywebview.api.undo_action();
    if (!res.ok) return showToast(res.error);
    renderStaged(res.groups || []);
    renderQueue(res.queue);
    showToast(`↩️ 已撤销：${res.label}`);
  }

  async function redoAction() {
    const res = await window.pywebview.api.redo_action();
    if (!res.ok) return showToast(res.error);
    renderStaged(res.groups || []);
    renderQueue(res.queue);
    showToast(`↪️ 已重做：${res.label}`);
  }

  // Global Cmd+Z (Undo) & Cmd+Shift+Z (Redo), keeping native text input undo intact
  document.addEventListener('keydown', (e) => {
    const tag = (document.activeElement && document.activeElement.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea') return;
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') {
      e.preventDefault();
      if (e.shiftKey) redoAction();
      else undoAction();
    }
  });

  function updateSkillHint() {
    const sel = document.getElementById('workSkillSelect');
    const bar = document.getElementById('skillHintBar');
    const txt = document.getElementById('skillHintText');
    if (!sel || !bar || !txt) return;
    if (sel.value === 'none') {
      bar.style.background = 'rgba(15, 23, 42, 0.035)';
      bar.style.borderColor = 'rgba(15, 23, 42, 0.06)';
      txt.style.color = 'var(--muted)';
      txt.textContent = '每组一个 MD，含转录、图示线索和核验结果。可直接配合外部 Skill 使用。';
    } else {
      bar.style.background = 'rgba(79, 70, 229, 0.055)';
      bar.style.borderColor = 'rgba(79, 70, 229, 0.14)';
      txt.style.color = '#4338ca';
      txt.textContent = '所选模板会放进同一个课程文件。不会自动调用笔记模型或写入 Notion。';
    }
  }

  async function enqueueStaged() {
    const skillVal = document.getElementById('workSkillSelect').value || '';
    const autoSyn = false;
    const res = await window.pywebview.api.enqueue_staged(
      document.getElementById('chkForce').checked,
      document.getElementById('chkKeepTmp').checked,
      skillVal,
      document.getElementById('workSceneMode').value || 'course',
      autoSyn,
      document.getElementById('usePrecision').checked ? 'precision' : 'standard',
      document.getElementById('alignSpeakers').checked,
      document.getElementById('describeHandouts').checked
    );
    if (!res.ok) return showToast('❌ ' + res.error);
    renderStaged(res.groups || []);
    renderQueue(res.queue);
    document.getElementById('btnStart').disabled = false;
    showToast(`➕ 已加入 ${res.added} 个课程到批量队列`);
  }
  async function removeQueueItem(id) {
    if (!confirm('确定删除这个任务吗？\n正在运行/暂停中的任务会立即停止；已输出的文件不会被删除。')) return;
    renderQueue(await window.pywebview.api.remove_queue_item(id));
    if (!pollTimer) { pollTimer = setInterval(pollJob, 700); pollJob(); }
  }
  async function clearFinishedQueue() { renderQueue(await window.pywebview.api.clear_finished_queue()); }
  async function retryQueueItem(id) {
    const res = await window.pywebview.api.retry_queue_item(id);
    if (!res.ok) return showToast('❌ ' + res.error);
    renderQueue(res.queue || []);
    document.getElementById('progressCard').classList.remove('hidden');
    document.getElementById('errorBanner').classList.add('hidden');
    if (!pollTimer) pollTimer = setInterval(pollJob, 700);
    pollJob();
    showToast('🔄 已开始重试，之前已完成的步骤会自动复用');
  }
  async function clearQueue() {
    if (!confirm('确定清空全部任务吗？\n暂停中 / 运行中的任务会立即停止，排队中的任务也会移除；已输出的文件不会被删除。')) return;
    const res = await window.pywebview.api.clear_queue();
    if (!res || res.ok === false) return showToast('❌ ' + ((res && res.error) || '清空失败'));
    renderQueue(res.queue || []);
    if (!pollTimer) { pollTimer = setInterval(pollJob, 700); }
    pollJob();
    showToast(`🧹 已清空 ${res.cleared || 0} 个任务`);
  }
  async function togglePauseJob() {
    const job = await window.pywebview.api.get_job_status();
    const res = job.queue_paused ? await window.pywebview.api.resume_job() : await window.pywebview.api.pause_job();
    if (!res.ok) return showToast('❌ ' + res.error);
    if (!pollTimer) pollTimer = setInterval(pollJob, 700);
    pollJob();
  }

  async function startJob() {
    const skillVal = document.getElementById('workSkillSelect').value || '';
    const autoSyn = false;
    const res = await window.pywebview.api.start_job(
      document.getElementById('chkForce').checked,
      document.getElementById('chkKeepTmp').checked,
      skillVal,
      document.getElementById('workSceneMode').value || 'course',
      autoSyn,
      document.getElementById('usePrecision').checked ? 'precision' : 'standard',
      document.getElementById('alignSpeakers').checked,
      document.getElementById('describeHandouts').checked
    );
    if (!res.ok) return showToast('❌ ' + res.error);
    renderStaged(await window.pywebview.api.get_staged_groups());
    document.getElementById('progressCard').classList.remove('hidden');
    document.getElementById('errorBanner').classList.add('hidden');
    if (!pollTimer) pollTimer = setInterval(pollJob, 700);
    pollJob();
  }

  async function pollJob() {
    const job = await window.pywebview.api.get_job_status();
    renderQueue(job.queue || []);
    if (job.notifications_ready !== undefined) {
      const notice = document.getElementById('notifyNotice');
      if (notice) notice.classList.toggle('hidden', !!job.notifications_ready);
    }
    const pauseBtn = document.getElementById('btnPauseQueue');
    if (pauseBtn) {
      if (job.queue_running) {
        pauseBtn.classList.remove('hidden');
        pauseBtn.textContent = job.queue_paused ? '▶ 继续' : '⏸ 暂停';
      } else {
        pauseBtn.classList.add('hidden');
      }
    }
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
    logBox.textContent = (job.logs || []).join('\n') || '等待日志...';
    logBox.scrollTop = logBox.scrollHeight;

    if (job.deliverables && job.deliverables.length && job.output_dir) {
      renderClaim(job.output_dir, job.deliverables);
    }
    if (job.error) {
      const eb = document.getElementById('errorBanner');
      eb.textContent = '❌ ' + job.error;
      eb.classList.remove('hidden');
    }
    if (!job.queue_running) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function renderClaim(outDir, items) {
    document.getElementById('claimCard').classList.remove('hidden');
    document.getElementById('claimDirLabel').textContent = outDir;
    document.getElementById('btnOpenFinder').onclick = () => window.pywebview.api.open_in_finder(outDir);
    document.getElementById('btnCopyPrompt').onclick = () => copyFile(items[0].path);
    const grid = document.getElementById('deliverGrid');
    grid.innerHTML = items.map(item => `
      <div class="md-card">
        <div>
          <div class="md-title">${esc(item.rel)}</div>
          <div class="md-desc">${esc(item.desc)} · ${item.chars.toLocaleString()} 字</div>
        </div>
        <div class="md-actions">
          <button class="btn btn-primary btn-xs" onclick="copyFile('${escJs(item.path)}')">📋 复制</button>
          <button class="btn btn-secondary btn-xs" onclick="previewFile('${escJs(item.path)}')">👁️ 预览</button>
        </div>
      </div>
    `).join('');
  }

  let courses = [];
  let historyLoading = false;
  const progressByKey = new Map();
  const rowProgress = e => {
    const id = e.plan.key;
    if (!progressByKey.has(id)) progressByKey.set(id, {index:0, copied:new Set(), busy:false});
    return progressByKey.get(id);
  };
  const nfmt = n => Number(n || 0).toLocaleString('en-US');
  const elapsed = s => s ? [Math.floor(s/3600), Math.floor(s/60)%60, Math.floor(s)%60].map(v=>String(v).padStart(2,'0')).join(':') : '';
  const escapeAttr = s => esc(s).replace(/"/g,'&quot;').replace(/'/g,'&#39;');
  const docIcon = '<span class="lesson-doc" aria-hidden="true"><svg width="21" height="24" viewBox="0 0 22 25" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linejoin="round" stroke-linecap="round"><path d="M4 2h9l5 5v14q0 2-2 2H5q-2 0-2-2V4q0-2 1-2z"/><path d="M12 2v6h6M7 13h7M7 17h5"/></svg></span>';
  function filterLibrary() {
    const q = document.getElementById('findLesson').value.trim().toLowerCase();
    let count=0;
    courses.forEach((e,i)=>{
      const el = document.getElementById('lesson-'+i);
      el.hidden = !e.name.toLowerCase().includes(q);
      if(!el.hidden) count++;
    });
    const empty = document.getElementById('noResults');
    empty.textContent = courses.length ? '未找到匹配的课程' : '还没有课程，完成转录后会显示在这里';
    empty.hidden = count!==0 || !document.getElementById('historyNotice').hidden;
  }
  function choose(i, index) {
    const e=courses[i], p=rowProgress(e);
    if(p.busy) return;
    p.index=Number(index);
    paintParts(i);
  }
  function paintParts(i) {
    const e=courses[i], p=rowProgress(e), sizes=e.plan.sizes, total=sizes.length;
    const items = document.getElementById('segments-'+i);
    let html='<span class="single-badge">整份发送</span>';
    if (total>1) {
      html=sizes.map((size,k)=>`<button class="part-button ${p.copied.has(k)?'copied':''}" aria-pressed="${k===p.index}" aria-label="第 ${k+1} 份，${nfmt(size)} 字${p.copied.has(k)?'，已复制':''}" title="第 ${k+1} 份 · ${nfmt(size)} 字" onclick="choose(${i},${k})">${k+1}</button>`).join('');
    }
    items.innerHTML='<div class="part-picker">'+html+'</div><div class="part-caption" aria-live="polite">'+
      (total>1 ? nfmt(sizes[p.index])+' 字 · 已复制 '+p.copied.size+'/'+total : (p.copied.size?'已复制全文':'无需拆分'))+'</div>';
    const copy=document.getElementById('send-'+i);
    copy.disabled=p.busy;
    copy.textContent=total===1?'复制全文':(p.copied.has(p.index)?'再复制':'复制')+'第 '+(p.index+1)+' 份';
  }
  async function deliveryAction(i, action) {
    const e=courses[i], p=rowProgress(e), k=p.index;
    if(p.busy) return;
    p.busy=true;
    document.getElementById('send-'+i).disabled=true;
    try {
      const r=await window.pywebview.api.use_part(e.path,e.plan.limit,e.plan.key,k,action);
      if(!r.ok) return showToast(r.error);
      const total=e.plan.sizes.length;
      if(action==='copy'){
        p.copied.add(k);
        if(p.copied.size<total) {
          let next=(k+1)%total;
          while(p.copied.has(next)) next=(next+1)%total;
          p.index=next;
        }
        showToast(total===1?'已复制全文':`已复制第 ${k+1}/${total} 份，请粘贴给 AI`);
      }
      if(action==='preview'){
        document.getElementById('previewTitle').textContent=e.name+' · '+(total>1?`第 ${k+1}/${total} 份 · `:'')+nfmt(r.content.length)+' 字';
        const pre=document.createElement('pre');
        pre.style.cssText='font:13px/1.6 -apple-system,sans-serif;white-space:pre-wrap;user-select:text;overflow-wrap:anywhere';
        pre.textContent=r.content;
        document.getElementById('previewBody').replaceChildren(pre);
        document.getElementById('previewModal').classList.add('open');
      }
    } catch(err) {showToast(String(err));}
    finally {p.busy=false; if(courses[i]===e) paintParts(i);}
  }
  function toggleDetails(i,btn){
    const node=document.getElementById('detail-'+i);
    node.hidden=!node.hidden;
    btn.setAttribute('aria-expanded',String(!node.hidden));
    btn.textContent=node.hidden?'更多 ▾':'收起 ▴';
  }
  let reviewing=false;
  async function reviewSelected(online) {
    if(reviewing || historyLoading) return;
    const output=document.getElementById('reviewStatus');
    const selected=[...document.querySelectorAll('#reviewCourses input:checked')].map(c=>courses[Number(c.value)].path);
    const cap=Number(document.getElementById('batchCap').value);
    if(!selected.length) { output.textContent='请先勾选要复核的课程。';return; }
    if(online && !(cap>0 && cap<=100)) { output.textContent='请输入 0.01 至 100 美元的总额度。';return; }
    reviewing=true;
    const stop=document.getElementById('cancelReview');
    stop.disabled=stop.hidden=false;
    const controls=document.querySelectorAll('#checkPanel input, #localReview, #cloudReview, #partLimit, #refreshLibrary');
    controls.forEach(n=>n.disabled=true);
    output.textContent='正在核对本机缓存…';
    const api=window.pywebview.api;
    const timer=setInterval(async()=>{
      const msg=await api.review_progress();
      if(reviewing && msg) output.textContent=msg;
    },1500);
    try {
      const r=await api.review_lessons(selected,online?cap:5,online);
      output.textContent=r.ok ? ('已复核 '+r.count+' 节 · '+(online?'复用 '+r.hits+' 次 · 新请求 '+r.calls+' 次 · 本次估算 $'+Number(r.usd).toFixed(4)+' · 本组累计预留 $'+Number(r.held).toFixed(2):'本机检查完成，未调用 API')) : r.error;
    } catch(err) { output.textContent='复核中断，请检查已保存的进度。'; }
    finally {
      clearInterval(timer);
      reviewing=false;
      stop.hidden=true;
      controls.forEach(n=>n.disabled=false);
      await refreshHistory();
      paintKeyState(await api.get_settings());
    }
  }
  async function refreshHistory() {
    if (reviewing || historyLoading) return;
    historyLoading=true;
    const notice=document.getElementById('historyNotice');
    const select=document.getElementById('partLimit');
    const refresh=document.getElementById('refreshLibrary');
    refresh.disabled=select.disabled=true;
    notice.textContent='正在读取课程…';
    notice.hidden=false;
    document.getElementById('noResults').hidden=true;
    const timer=setTimeout(()=>{
      notice.textContent='正在等待课程目录响应。如果 macOS 提示访问“文稿”，请确认是 Course2Notion 后选择允许。';
    },2500);
    try {
      const cap=select.value;
      const result=await window.pywebview.api.read_library(cap===''?null:Number(cap));
      if(!result.ok) {
        notice.textContent=result.error;
        return;
      }
      await refreshSkills();
      cachedLLMTargets=await window.pywebview.api.get_llm_targets();
      notice.hidden=true;
      renderHistory(result.entries, cap);
    } catch(err) {
      notice.hidden=false;
      notice.textContent='课程列表加载失败。请刷新重试，已保存的文件不会被修改。';
    } finally {
      clearTimeout(timer);
      refresh.disabled=select.disabled=false;
      historyLoading=false;
    }
  }
  function renderHistory(entries,cap) {
    courses=entries;
    const choices=document.getElementById('reviewCourses');
    if(choices) choices.innerHTML=entries.map((e,i)=>e.can_review?
      `<label><input type="checkbox" value="${i}">${esc(e.name)}</label>`:'').join('') || '当前没有保留原始识别记录的课程。';
    const box=document.getElementById('historyContainer');
    const seconds=entries.reduce((n,e)=>n+Number(e.seconds||0),0);
    document.getElementById('totals').textContent=entries.length+' 节'+(seconds?' · '+Math.floor(seconds/3600)+' 小时 '+Math.floor(seconds%3600/60)+' 分钟':'');
    const auto=entries.find(e=>e.plan);
    if(cap==='' && auto) document.querySelector('#partLimit option').textContent=auto.plan.limit?nfmt(auto.plan.limit)+' 字（默认）':'不拆分（默认）';
    const skillOptsHtml=[...cachedSkills].sort((a,b)=>Number(b.id==='builtin_general_record')-Number(a.id==='builtin_general_record')).map(s=>`<option value="${escapeAttr(s.id)}" ${s.id===defaultSkillId?'selected':''}>${esc(s.name)}</option>`).join('');
    box.innerHTML='<div class="library-cols"><span>课程 / 时长 / 字数 / 日期</span><span>发送顺序</span><span>操作</span></div>'+entries.map((e,i)=>{
      const meta=[elapsed(e.seconds)||e.duration,e.plan?nfmt(e.deliverables[0].chars)+' 字':'',String(e.completed_at||'').slice(0,10),e.figures?'图示 '+nfmt(e.figures):'',e.scenes?'画面 '+nfmt(e.scenes):''].filter(Boolean).join(' · ');
      const providerChips=cachedLLMTargets.map(t=>`<label class="llm-chip ${t.configured?'':'disabled'}"><input type="checkbox" class="llm-chk-${i}" value="${escapeAttr(t.id)}" ${t.configured?'':'disabled'} />${esc(t.label)}</label>`).join('');
      const legacy=e.plan?'':e.deliverables.map((d,j)=>`<div class="md-card"><span>${esc(d.rel)}</span><div class="md-actions"><button class="btn btn-xs btn-secondary" onclick="previewFile(courses[${i}].deliverables[${j}].path)">预览</button><button class="btn btn-xs btn-secondary" onclick="copyFile(courses[${i}].deliverables[${j}].path)">复制</button><button class="btn btn-xs btn-secondary" onclick="openFile(courses[${i}].deliverables[${j}].path)">打开</button><button class="btn btn-xs btn-secondary" onclick="syncNotion(courses[${i}].deliverables[${j}].path,courses[${i}].name)">同步 Notion</button></div></div>`).join('');
      return `<article id="lesson-${i}" class="lesson">
        <div class="lesson-row">
          <div class="lesson-info">${docIcon}<div style="min-width:0"><div class="lesson-heading" title="${escapeAttr(e.name)}">${esc(e.name)}</div><div class="lesson-meta">${esc(meta)}</div>
          ${e.audit?`<button class="audit-link ${e.review_count?'flagged':''}" title="${escapeAttr(e.summary)}" onclick="previewFile(courses[${i}].audit)">自动核验 · ${e.review_count?Number(e.review_count)+' 项待核实':'未发现异常'} ›</button>`:''}
          ${e.review && e.review.report?`<div class="review-links">
          <button class="audit-link" onclick="previewFile(courses[${i}].review.report)">${esc(e.review.summary)} ›</button>
          <button class="audit-link" title="在访达中选中含补充核验的整份文件" onclick="window.pywebview.api.open_in_finder(courses[${i}].review.enriched)">增强 MD ↗</button></div>`:''}</div></div>
          <div id="segments-${i}">${e.plan?'':'旧版目录'}</div>
          <div class="lesson-actions">
          ${e.plan?`<button id="send-${i}" class="btn btn-primary" onclick="deliveryAction(${i},'copy')">复制</button>
            <button class="btn btn-secondary" onclick="deliveryAction(${i},'preview')">预览</button>
            <button class="btn btn-secondary" title="在访达中选中完整文件" onclick="deliveryAction(${i},'whole')">完整 MD</button>`:`<button class="btn btn-secondary" onclick="window.pywebview.api.open_in_finder(courses[${i}].path)">打开目录</button>`}
            <button class="lesson-more" aria-controls="detail-${i}" aria-expanded="false" onclick="toggleDetails(${i},this)">更多 ▾</button>
          </div>
        </div>
        <div class="lesson-detail" id="detail-${i}" hidden>
          ${e.plan?`<div class="extra-actions">
            ${e.plan.sizes.length>1?`<button class="btn btn-secondary" onclick="deliveryAction(${i},'finder')">分段文件</button>`:''}
            <button class="btn btn-secondary" onclick="openFile(courses[${i}].path)">打开合并稿</button>
            ${e.archive?`<button class="btn btn-secondary" onclick="window.pywebview.api.open_in_finder(courses[${i}].archive)">老师原件</button>`:''}
            ${e.receipt?`<button class="btn btn-secondary" onclick="previewFile(courses[${i}].receipt)">原件清单${!e.audit && e.review_count?' · 待核实 '+Number(e.review_count):''}</button>`:''}
            <button class="btn btn-secondary" onclick="copyFile(courses[${i}].path)">复制全文</button>
            <button class="btn btn-secondary" onclick="progressByKey.delete(courses[${i}].plan.key);paintParts(${i})">重置复制进度</button>
          </div>`:legacy}
          <div class="llm-panel">
            <div class="extra-actions"><strong style="font-size:13px">手动生成笔记</strong>
              <select id="histSkill-${i}" style="max-width:205px;font-size:12px">${skillOptsHtml}</select>
              <button class="btn btn-secondary" onclick="exportPromptOnly(${i},courses[${i}].path)">复制提示词</button>
              <button class="btn btn-primary" id="btnGen-${i}" onclick="runMultiModel(${i},courses[${i}].path,courses[${i}].name)">一键生成 / 对比</button>
            </div>
            <div class="llm-checks">${providerChips}</div>
            ${(e.notes||[]).map((n,j)=>`<div class="extra-actions"><button class="btn btn-secondary" onclick="previewFile(courses[${i}].notes[${j}].path)">${esc(n.name)}</button><button class="btn btn-secondary" onclick="syncNotion(courses[${i}].notes[${j}].path,courses[${i}].name)">同步 Notion</button></div>`).join('')}
          </div>
        </div>
      </article>`;
    }).join('');
    courses.forEach((e,i)=>{if(e.plan) paintParts(i);});
    filterLibrary();
  }

  async function exportPromptOnly(idx, outDir) {
    const skillId = (document.getElementById(`histSkill-${idx}`) || {}).value || '';
    const res = await window.pywebview.api.copy_prompt_template(outDir, skillId);
    if (!res.ok) return showToast('❌ ' + res.error);
    showToast('✅ 已复制模板指令');
  }

  async function runMultiModel(idx, outDir, lessonTitle) {
    const selected = Array.from(document.querySelectorAll(`.llm-chk-${idx}:checked`)).map(el => el.value);
    if (!selected.length) return showToast('请先勾选至少 1 个已配置 Key 的模型');
    const skillId = (document.getElementById(`histSkill-${idx}`) || {}).value || '';
    const btn = document.getElementById(`btnGen-${idx}`);
    btn.disabled = true;
    btn.textContent = '⏳ 云端并行生成中...';
    showToast(`正在调用 ${selected.length} 个模型生成笔记，请稍候...`);

    const res = await window.pywebview.api.generate_notes_compare(outDir, selected, skillId);
    btn.disabled = false;
    btn.textContent = '⚡ 一键生成 / 对比';
    if (!res.ok) return showToast('❌ 生成失败：' + res.error);

    showCompareModal(lessonTitle, res.results);
    refreshHistory();
  }

  function showCompareModal(title, results) {
    document.getElementById('previewTitle').textContent = `✨ 多模型笔记对比：${title}`;
    const cols = results.map(r => {
      if (!r.ok) {
        return `<div class="compare-col"><div class="compare-col-head"><strong>${esc(r.target_id)}</strong><span style="color:var(--red);font-size:11px;">失败</span></div><div class="compare-col-body" style="color:#b91c1c;">❌ ${esc(r.error)}</div></div>`;
      }
      return `
        <div class="compare-col">
          <div class="compare-col-head">
            <div><strong style="font-size:12.5px;">${esc(r.provider)} / ${esc(r.model)}</strong><div style="font-size:11px;color:var(--muted);">${r.chars.toLocaleString()} 字</div></div>
            <div style="display:flex;gap:5px;">
              <button class="btn btn-primary btn-xs" onclick="copyFile('${escJs(r.path)}')">📋 复制</button>
              <button class="btn btn-success btn-xs" onclick="syncNotion('${escJs(r.path)}', '${escJs(title)}')">📤 Notion</button>
            </div>
          </div>
          <div class="compare-col-body">${esc(r.content)}</div>
        </div>
      `;
    }).join('');
    document.getElementById('previewBody').innerHTML = `<div class="compare-grid">${cols}</div>`;
    document.getElementById('previewModal').classList.add('open');
  }

  async function syncNotion(mdPath, title) {
    showToast('📤 正在同步到 Notion...');
    const res = await window.pywebview.api.sync_to_notion(mdPath, title);
    if (!res.ok) return showToast('❌ Notion 同步失败：' + res.error);
    showToast(`✅ 已同步到 Notion（${res.blocks_count} 个区块）！正在打开页面...`);
    if (res.url) window.pywebview.api.open_url(res.url);
  }

  async function copyFile(path) {
    const res = await window.pywebview.api.copy_file_content(path);
    showToast(res.ok ? `✅ 已复制 ${res.name}（${res.chars.toLocaleString()} 字）` : ('❌ ' + res.error));
  }
  async function previewFile(path) {
    const res = await window.pywebview.api.read_file_preview(path);
    if (!res.ok) return showToast('❌ ' + res.error);
    document.getElementById('previewTitle').textContent = `${res.name}（${res.chars.toLocaleString()} 字）`;
    document.getElementById('previewBody').innerHTML = `<pre style="font-family:ui-monospace,Menlo,monospace;font-size:12px;line-height:1.6;white-space:pre-wrap;user-select:text;">${esc(res.content)}</pre>`;
    document.getElementById('previewModal').classList.add('open');
  }
  function closePreview() { document.getElementById('previewModal').classList.remove('open'); }
  function openFile(path) { window.pywebview.api.open_file_default(path); }

  let cachedProviders = [];
  let updateChecked = false;
  let updateInfo = null;
  let updateBusy = false;

  function _renderUpdateNotes(notes) {
    const text = (notes || '').trim();
    if (!text) return '';
    const clip = text.length > 8000 ? text.slice(0, 8000) + '\n…（更新说明较长，完整内容请点「打开发布页」）' : text;
    return `<details style="margin-top:8px;"><summary style="cursor:pointer;color:var(--primary);font-weight:600;">📝 查看更新说明</summary><pre style="margin-top:6px;white-space:pre-wrap;font-family:inherit;font-size:11.5px;line-height:1.55;max-height:220px;overflow:auto;background:#f8fafc;border:1px solid var(--border);border-radius:8px;padding:8px;color:#334155;">${esc(clip)}</pre></details>`;
  }

  async function checkUpdateUI(autoCheck) {
    if (updateBusy) return;
    updateBusy = true;
    const btn = document.getElementById('btnCheckUpdate');
    const dl = document.getElementById('btnDownloadUpdate');
    const inst = document.getElementById('btnInstallUpdate');
    const st = document.getElementById('updateStatus');
    btn.disabled = true; btn.textContent = '⏳ 检查中...';
    dl.classList.add('hidden'); inst.classList.add('hidden');
    st.textContent = '正在连接 GitHub 检查最新版本...';
    try {
      const res = await window.pywebview.api.check_for_update();
      updateChecked = true;
      if (!res.ok) {
        st.innerHTML = `❌ ${esc(res.error || '检查更新失败')}`;
        return;
      }
      updateInfo = res;
      document.getElementById('updateSubtitle').textContent = `当前版本 v${res.current_version} · 最新正式版 v${res.latest_version}`;
      if (!res.has_update) {
        st.innerHTML = `✅ 当前已经是最新版 <b>v${esc(res.current_version)}</b>，无需更新。`;
      } else {
        const size = res.dmg_size ? ` · 安装包约 ${(res.dmg_size / 1048576).toFixed(1)} MB` : '';
        st.innerHTML = `🆕 发现新版本 <b>v${esc(res.latest_version)}</b>（当前 v${esc(res.current_version)}）${size}<br>点右侧「⚡ 安装更新并重启」会自动下载、安装到当前 App 并自动重启；如果自动安装失败，可点「⬇️ 仅下载 DMG」手动安装。${_renderUpdateNotes(res.notes)}`;
        dl.classList.remove('hidden'); inst.classList.remove('hidden');
      }
    } catch (e) {
      st.textContent = '❌ 检查更新失败：' + e;
    } finally {
      updateBusy = false;
      btn.disabled = false; btn.textContent = '🔄 检查更新';
    }
  }

  async function installUpdateUI() {
    if (updateBusy) return;
    updateBusy = true;
    const inst = document.getElementById('btnInstallUpdate');
    const dl = document.getElementById('btnDownloadUpdate');
    const st = document.getElementById('updateStatus');
    inst.disabled = true; dl.disabled = true; inst.textContent = '⏳ 正在准备更新...';
    st.textContent = '正在下载最新版、校验安装包并准备替换当前 App，请稍候。完成后软件会自动退出并重新打开新版本...';
    try {
      const res = await window.pywebview.api.install_update();
      if (!res.ok) {
        st.innerHTML = `❌ ${esc(res.error || '自动安装失败')}`;
        return;
      }
      st.innerHTML = `✅ ${esc(res.message || ('v' + (res.version || '') + ' 已准备好'))}<br>软件即将退出并自动重启，新版本打开后可以在设置里再次确认版本号。`;
      showToast('🚀 正在安装更新并重启软件...');
    } catch (e) {
      st.textContent = '❌ 自动安装失败：' + e;
    } finally {
      updateBusy = false;
      inst.disabled = false; dl.disabled = false; inst.textContent = '⚡ 安装更新并重启';
    }
  }

  async function downloadUpdateUI() {
    if (updateBusy) return;
    updateBusy = true;
    const dl = document.getElementById('btnDownloadUpdate');
    const st = document.getElementById('updateStatus');
    dl.disabled = true; dl.textContent = '⏳ 正在下载...';
    st.textContent = '正在从 GitHub 下载最新版安装包，完成后会自动打开 DMG，请稍候...';
    try {
      const res = await window.pywebview.api.download_update();
      if (!res.ok) {
        st.innerHTML = `❌ ${esc(res.error || '下载失败')}`;
        return;
      }
      const reused = res.already_downloaded ? '（已存在完整文件，直接复用）' : '';
      st.innerHTML = `✅ 已下载最新版安装包 <b>${esc(res.filename || '')}</b> 到 Downloads${reused}。<br><span style="color:var(--muted);">路径：${esc(res.path || '')}</span><br>已为你打开 DMG，把 Course2Notion 拖进「应用程序」并选择替换即可。`;
      await window.pywebview.api.open_file_default(res.path);
    } catch (e) {
      st.textContent = '❌ 下载失败：' + e;
    } finally {
      updateBusy = false;
      dl.disabled = false; dl.textContent = '⬇️ 下载最新版安装包';
    }
  }

  function openUpdateRelease() {
    const url = (updateInfo && updateInfo.release_url) || 'https://github.com/Super-Zane/Course2Notion/releases';
    window.pywebview.api.open_url(url);
  }


  function onProtoChange() {
    const proto = document.getElementById('provProto').value;
    const urlEl = document.getElementById('provBaseUrl');
    const modEl = document.getElementById('provModels');
    if (proto === 'openai') {
      if (!urlEl.value || urlEl.value.includes('anthropic')) urlEl.value = 'https://api.openai.com/v1';
      if (!modEl.value) modEl.value = 'gpt-4.1, gpt-4o';
    } else if (proto === 'anthropic') {
      if (!urlEl.value || urlEl.value.includes('openai')) urlEl.value = 'https://api.anthropic.com/v1';
      if (!modEl.value) modEl.value = 'claude-sonnet-4-20250514, claude-3-7-sonnet-20250219';
    } else if (proto === 'gemini') {
      urlEl.value = '';
      if (!modEl.value) modEl.value = 'gemini-3.8-flash, gemini-3.5-flash-lite';
    }
  }

  function resetProvForm() {
    document.getElementById('provId').value = '';
    document.getElementById('provName').value = '';
    document.getElementById('provProto').value = 'openai';
    document.getElementById('provBaseUrl').value = 'https://api.openai.com/v1';
    document.getElementById('provApiKey').value = '';
    document.getElementById('provModels').value = '';
    document.getElementById('provRoleNote').checked = true;
    document.getElementById('provRoleEye').checked = true;
    document.getElementById('provRoleEar').checked = false;
    document.getElementById('provFormTitle').textContent = '➕ 添加新服务商（支持官方或任意中转站 / OpenRouter / DeepSeek / Claude / Kimi / Qwen）';
  }

  function editProviderUI(pid) {
    const p = cachedProviders.find(x => x.id === pid);
    if (!p) return;
    document.getElementById('provId').value = p.id;
    document.getElementById('provName').value = p.name || '';
    document.getElementById('provProto').value = p.protocol || 'openai';
    document.getElementById('provBaseUrl').value = p.base_url || '';
    document.getElementById('provApiKey').value = p.api_key || '';
    document.getElementById('provModels').value = (p.models || []).join(', ');
    const roles = p.roles || [];
    document.getElementById('provRoleNote').checked = roles.includes('note');
    document.getElementById('provRoleEye').checked = roles.includes('eye');
    document.getElementById('provRoleEar').checked = roles.includes('ear');
    document.getElementById('provFormTitle').textContent = '✏️ 正在编辑服务商：' + p.name;
  }

  function renderProvidersList(provs) {
    cachedProviders = provs || [];
    const box = document.getElementById('providerList');
    if (!cachedProviders.length) {
      box.innerHTML = '<div style="font-size:12px; color:var(--muted);">尚未添加自定义服务商，可在下方自由添加任意 OpenAI / Claude / Gemini 兼容 API Key。</div>';
      return;
    }
    const protoMap = { openai: 'OpenAI 兼容', anthropic: 'Claude 协议', gemini: 'Gemini 原生' };
    box.innerHTML = cachedProviders.map(p => {
      const roles = (p.roles || []).map(r => r === 'note' ? '✍️笔记' : (r === 'eye' ? '👁️眼睛' : '🎧耳朵')).join(' ');
      return `
        <div class="file-row">
          <div class="file-left" style="flex-wrap:wrap;">
            <span class="kind-tag kind-video">${protoMap[p.protocol] || p.protocol}</span>
            <strong style="font-size:13px;">${esc(p.name)}</strong>
            <span class="file-meta">${esc((p.models || []).slice(0, 4).join(', '))}${(p.models || []).length > 4 ? ' ...' : ''}</span>
            <span class="file-meta">· ${roles}</span>
          </div>
          <div style="display:flex; gap:6px;">
            <button type="button" class="btn btn-secondary btn-xs" onclick="editProviderUI('${escJs(p.id)}')">编辑</button>
            <button type="button" class="btn btn-ghost btn-xs" onclick="removeProviderUI('${escJs(p.id)}')">删除</button>
          </div>
        </div>
      `;
    }).join('');
  }

  async function saveProviderUI() {
    const roles = [];
    if (document.getElementById('provRoleNote').checked) roles.push('note');
    if (document.getElementById('provRoleEye').checked) roles.push('eye');
    if (document.getElementById('provRoleEar').checked) roles.push('ear');
    const res = await window.pywebview.api.save_provider({
      id: document.getElementById('provId').value,
      name: document.getElementById('provName').value,
      protocol: document.getElementById('provProto').value,
      base_url: document.getElementById('provBaseUrl').value,
      api_key: document.getElementById('provApiKey').value,
      models: document.getElementById('provModels').value,
      roles: roles,
      enabled: true,
    });
    if (!res.ok) return showToast('❌ ' + res.error);
    renderProvidersList(res.providers);
    resetProvForm();
    await refreshRoleSelectors();
    showToast('✅ 服务商已保存，角色与模型池已即时更新！');
  }

  async function removeProviderUI(pid) {
    const res = await window.pywebview.api.remove_provider(pid);
    if (!res.ok) return showToast('❌ ' + res.error);
    renderProvidersList(res.providers);
    await refreshRoleSelectors();
    showToast('🗑️ 已删除服务商');
  }

  async function fetchRemoteModelsUI() {
    const proto = document.getElementById('provProto').value;
    const baseUrl = document.getElementById('provBaseUrl').value;
    const apiKey = document.getElementById('provApiKey').value;
    showToast('🔍 正在拉取远程模型列表...');
    const res = await window.pywebview.api.fetch_provider_models(proto, baseUrl, apiKey);
    if (!res.ok) return showToast('❌ 拉取失败：' + res.error);
    const picked = (res.models || []).slice(0, 12);
    document.getElementById('provModels').value = picked.join(', ');
    showToast(`✅ 拉取成功，已填入前 ${picked.length} 个模型（可手动精简）`);
  }

  async function refreshRoleSelectors(selectedEar, selectedEye) {
    const opts = await window.pywebview.api.get_role_options();
    const earEl = document.getElementById('setEarProvider');
    const eyeEl = document.getElementById('setEyeProvider');
    const curEar = selectedEar || earEl.value || 'assemblyai';
    const curEye = selectedEye || eyeEl.value || 'gemini_pool';

    earEl.innerHTML = (opts.ear || []).map(o => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
    eyeEl.innerHTML = (opts.eye || []).map(o => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
    earEl.value = curEar;
    eyeEl.value = curEye;
  }

  function updateMode() {
    const active=document.getElementById('usePrecision').checked;
    document.getElementById('standardHint').hidden=active;
    document.getElementById('precisionHint').hidden=!active;
    document.getElementById('workSceneMode').disabled=active;
    if(!active) {
      document.getElementById('alignSpeakers').checked=false;
      document.getElementById('describeHandouts').checked=false;
    }
  }
  function paintKeyState(s) {
    const status=document.getElementById('keyState');
    const verified=s.precision_verified;
    status.dataset.verified=verified?'yes':'no';
    const source=s.precision_saved?'专用密钥已保存':s.precision_ready?'使用现有 OpenAI 官方密钥':'尚未配置';
    status.textContent=source+(s.precision_ready?(verified?' · API 验证通过于 '+verified:' · 尚未验证，首次成功调用后更新'):'');
    document.getElementById('reviewKey').placeholder = s.precision_ready?'保存后隐藏，留空不变':'填写 OpenAI API Key';
  }
  function showBudget(s) {
    document.getElementById('budgetHint').textContent = s.precision_ready ? '每课约 $'+s.review_limit+' 上限 · 设置' : '未配置 · 去设置';
    paintKeyState(s);
    document.getElementById('reviewKey').value = '';
    document.getElementById('clearReviewKey').checked = false;
    document.getElementById('reviewLimit').value = s.review_limit;
  }

  async function loadSettings() {
    const [s, provs] = await Promise.all([
      window.pywebview.api.get_settings(),
      window.pywebview.api.get_providers(),
    ]);
    showBudget(s);
    renderProvidersList(provs);
    await refreshRoleSelectors(s.ear_provider || 'assemblyai', s.eye_provider || 'gemini_pool');
    document.getElementById('setAaiModels').value = s.assemblyai_speech_models || '';
    document.getElementById('setAaiKey').value = s.assemblyai_api_key || '';
    document.getElementById('setDgKey').value = s.deepgram_api_key || '';
    document.getElementById('setGeminiKey').value = s.gemini_api_key || '';
    document.getElementById('setGeminiModels').value = s.gemini_eye_models || '';
    document.getElementById('setDiarize').checked = (s.speaker_diarization !== false);
    document.getElementById('setDiarizeMode').value = s.diarization_mode || 'course';
    document.getElementById('setSceneDetect').checked = !!s.scene_detect;
    document.getElementById('setSceneTh').value = s.scene_threshold || '0.025';
    document.getElementById('setEyeFps').value = s.eye_fps || '0.25';
    document.getElementById('setChunkMin').value = s.chunk_minutes || '30';
    document.getElementById('setMaxChars').value = s.max_merged_chars || '24000';
    document.getElementById('setNotionKey').value = s.notion_api_key || '';
    document.getElementById('setNotionParent').value = s.notion_parent_page_id || '';
    document.getElementById('setOutputDir').value = s.output_dir || '';
    document.getElementById('settingsEnvPath').textContent = '配置保存位置：' + (s.env_path || '');
    try {
      const ver = await window.pywebview.api.get_app_version();
      if (!updateInfo) document.getElementById('updateSubtitle').textContent = `当前版本 v${ver} · 从 GitHub Releases 检查最新版`;
    } catch (e) {}
    if (!updateChecked) checkUpdateUI(true);
  }

  async function pickOutputDir() {
    const res = await window.pywebview.api.pick_output_dir();
    if (res.ok && res.path) {
      document.getElementById('setOutputDir').value = res.path;
      showToast('📂 已选择输出目录：' + res.path);
    }
  }

  async function saveSettings() {
    const res = await window.pywebview.api.save_settings({
      precision_key: document.getElementById('reviewKey').value,
      clear_precision_key: document.getElementById('clearReviewKey').checked,
      review_limit: document.getElementById('reviewLimit').value,
      ear_provider: document.getElementById('setEarProvider').value,
      eye_provider: document.getElementById('setEyeProvider').value,
      assemblyai_speech_models: document.getElementById('setAaiModels').value,
      assemblyai_api_key: document.getElementById('setAaiKey').value,
      deepgram_api_key: document.getElementById('setDgKey').value,
      gemini_api_key: document.getElementById('setGeminiKey').value,
      gemini_eye_models: document.getElementById('setGeminiModels').value,
      speaker_diarization: document.getElementById('setDiarize').checked,
      diarization_mode: document.getElementById('setDiarizeMode').value,
      scene_detect: document.getElementById('setSceneDetect').checked,
      scene_threshold: document.getElementById('setSceneTh').value,
      eye_fps: document.getElementById('setEyeFps').value,
      chunk_minutes: document.getElementById('setChunkMin').value,
      max_merged_chars: document.getElementById('setMaxChars').value,
      notion_api_key: document.getElementById('setNotionKey').value,
      notion_parent_page_id: document.getElementById('setNotionParent').value,
      output_dir: document.getElementById('setOutputDir').value,
    });
    if(res.ok) showBudget(await window.pywebview.api.get_settings());
    showToast(res.ok ? '设置已保存到本机，专用密钥不回显' : ('❌ 保存失败：' + res.error));
  }

  const dz = document.getElementById('dropzone');
  ['dragenter', 'dragover'].forEach(e => document.addEventListener(e, ev => { ev.preventDefault(); dz.classList.add('dragover'); }));
  ['dragleave', 'drop'].forEach(e => document.addEventListener(e, ev => { ev.preventDefault(); dz.classList.remove('dragover'); }));

  window.addEventListener('focus', () => { setTimeout(refreshNotificationNotice, 600); });

  window.addEventListener('pywebviewready', async () => {
    await refreshSkills();
    renderStaged(await window.pywebview.api.get_staged_groups());
    renderQueue(await window.pywebview.api.get_queue());
    refreshNotificationNotice();
    const s = await window.pywebview.api.get_settings();
    if (s.diarization_mode) {
      document.getElementById('workSceneMode').value = s.diarization_mode;
    }
    showBudget(s);
    updateMode();
  });

  window.__onNativeFilesDropped = function(groups, added) {
    renderStaged(groups);
    if (added > 0) showToast(`📥 已拖入 ${added} 个文件`);
  };
</script>
</body>
</html>
"""


def _bind_native_drop(window: webview.Window, api: Course2NotionAPI) -> None:
    # Re-apply on the Cocoa main thread after WebKit finishes starting.
    try:
        from PyObjCTools import AppHelper

        AppHelper.callAfter(_apply_macos_dock_icon)
        AppHelper.callAfter(_setup_notifications)
    except Exception:
        pass

    def on_drag(e):
        pass

    def on_drop(e):
        files = e.get("dataTransfer", {}).get("files", []) or []
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
        if paths:
            res = api.add_paths(paths)
            payload = json.dumps(res["groups"], ensure_ascii=False)
            window.evaluate_js(f"window.__onNativeFilesDropped({payload}, {int(res['added'])});")

    window.dom.document.events.dragenter += DOMEventHandler(on_drag, True, True)
    window.dom.document.events.dragover += DOMEventHandler(on_drag, True, True, debounce=200)
    window.dom.document.events.drop += DOMEventHandler(on_drop, True, True)


def launch_gui(initial_paths: Optional[List[str]] = None) -> None:
    api = Course2NotionAPI(initial_paths=initial_paths)
    window = webview.create_window(
        title="Course2Notion · 轻量云端课程转录工作台",
        html=HTML_UI,
        js_api=api,
        width=1020,
        height=780,
        min_size=(780, 620),
        background_color="#f4f6fb",
    )
    api.window = window
    # Explicit Dock icon: when the app is started through the Python interpreter
    # (e.g. `python gui_app.py`), macOS otherwise shows Python's rocket icon.
    icon_path = _resolve_app_icon_path()
    webview.start(_bind_native_drop, (window, api), icon=str(icon_path) if icon_path else None)


if __name__ == "__main__":
    launch_gui(sys.argv[1:])
