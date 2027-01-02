"""Export one self-contained Markdown file per lesson."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import errno
import re
import shutil
import uuid

from config import Settings
import output_names as names
import material_archive
import visual_index
from lesson_review import review
from quality import audit
from utils import format_duration_human, now_iso, sanitize_filename, save_json

SECTIONS = (
    (names.TEACHER_HANDOUT, "材料一 · 老师原版讲义"),
    (names.EAR_TRANSCRIPT, "材料二 · 课堂录音逐字稿"),
    (names.EYE_VISUAL, "材料三 · 课堂画面板书"),
)
MATERIALS = "<!-- c2n-materials -->"


def source_report(records, issues, figures, scenes):
    """Facts only. The recipient chooses its own note format and destination."""
    lines = [f"> 来源核验 · 原件 {len(records)} 份 · 图示定位 {figures} 处 · 画面描述 {scenes} 条 · 待核实 {len(issues)} 项"]
    for i,rec in enumerate(records,1):
        pages = f"{rec['pages']} 页" if rec.get("pages") else "页数未记录"
        pending = "、".join(map(str,rec.get("review_pages",[]))) or "无"
        lines.append(f"> {i}. {Path(rec['name']).name} · {pages} · OCR {rec.get('ocr','未记录')} · 待核页 {pending}")
    lines += ["> 疑点 · "+x for x in issues[:12]]
    if len(issues)>12:
        lines.append(f"> 其余 {len(issues)-12} 项见本机自动核验报告。")
    return "\n".join(lines)


def source_labels(text: str) -> str:
    """Preserve document basenames and page counts, never share their local paths."""
    return re.sub(
        r"(?m)^(> 来源文件：`)(/[^\n`]+)(`)",
        lambda m: m[1] + Path(m[2]).name + m[3],
        text,
    )


def render_request(skill_id: str, lesson: str, stats: dict) -> str:
    if not skill_id or skill_id == "none":
        return ""
    from skills import get_skill_by_id

    skill = get_skill_by_id(skill_id)
    if not skill or skill.get("id") != skill_id:
        raise ValueError("所选模板不存在，请重新选择")
    prompt = names.localize_prompt_text(skill["content"])
    replacements = {
        "{{SPLIT_NOTICE}}": "",
        "{{LESSON_NAME}}": lesson,
        "{{DURATION}}": stats.get("duration_human", ""),
        "{{FILE_LIST}}": "\n".join("- " + title for _, title in SECTIONS),
        "{{DOCX_CHARS}}": str(stats.get("docx_chars", "")),
        "{{EAR_CHARS}}": str(stats.get("ear_chars", "")),
        "{{EYE_CHARS}}": str(stats.get("eye_chars", "")),
        "{{TOTAL_CHARS}}": str(stats.get("merged_chars", "")),
        names.MERGED_PACK: "本文件",
        **dict(SECTIONS),
    }
    for old, new in replacements.items():
        prompt = prompt.replace(old, new)
    return prompt.strip()


def publish_file(base: Path, text: str, metadata: dict, *, before_publish=None) -> Path:
    """Keep a stable ID across Finder renames. Never overwrite another lesson."""
    root = base.parent
    root.mkdir(parents=True, exist_ok=True)
    uid = uuid.uuid4().hex
    header = f"<!-- course2notion:{uid} -->\n"
    body = header + text.rstrip() + "\n"
    sidecar = root / names.INTERNAL_DIR / uid
    sidecar.mkdir(parents=True, exist_ok=False)
    if before_publish:
        try:
            before_publish(sidecar)
        except Exception:
            shutil.rmtree(sidecar, ignore_errors=True)
            raise
    temporary = sidecar / "pending"
    temporary.write_text(body, encoding="utf-8")
    stem = base.name.encode("utf-8")[:230].decode("utf-8", "ignore")
    index = 1
    try:
        while True:
            suffix = "" if index == 1 else f" ({index})"
            target = root / f"{stem}{suffix}.md"
            save_json(sidecar / names.TASK_INFO, {
                **metadata, "output_layout": "single-v1", "output_dir": str(root),
                "delivery_file": target.name, "delivery_id": uid,
            })
            try:
                # Publish only the completed UTF-8 file, with exclusive creation.
                target.hardlink_to(temporary)
                return target
            except FileExistsError:
                index += 1
            except OSError as exc:
                if exc.errno not in (errno.ENOTSUP, errno.EPERM, errno.EXDEV, errno.ENOSYS):
                    raise
                # Some external and network volumes cannot create hard links.
                try:
                    with target.open("x", encoding="utf-8") as dest:
                        dest.write(body)
                    return target
                except FileExistsError:
                    index += 1
    finally:
        temporary.unlink(missing_ok=True)


def build_delivery_package(
    lesson_name: str, total_duration: float, docx_md_path: Path, ear_md_path: Path,
    eye_md_path: Path, status_data: dict, settings: Settings, tmp_dir: Path,
    keep_tmp: bool = False, skill_id: str | None = None, output_dir: Path | None = None,
    precision_result: dict | None = None,
) -> Path:
    """The optional output_dir is the sequence-prefixed base path from the queue."""
    base = output_dir or settings.output_dir / (datetime.now().strftime("%Y%m%d_") + sanitize_filename(lesson_name))
    texts = [p.read_text(encoding="utf-8").strip() for p in (docx_md_path, ear_md_path, eye_md_path)]
    texts[0] = source_labels(texts[0])
    sources = [Path(s) for s in status_data.get("source_docs",[]) if s]
    if not sources and status_data.get("source_docx"):
        sources = [Path(status_data["source_docx"])]
    records = material_archive.receipt(docx_md_path, sources)
    if precision_result:
        texts[1:] = precision_result["tracks"]
        checks = precision_result["audit"]
    else:
        texts[1],texts[2],checks = review(*texts, settings.diarization_mode, base.parent)
    kind = status_data.get("media_kind") or ("video" if total_duration else "doc_only")
    client = None
    if precision_result and status_data.get("describe_handouts") is True and records:
        from precision import Session, credentials
        client = Session(credentials(settings), docx_md_path.parent/"requests", settings.review_limit)
    try:
        index, alerts, figures, scenes = visual_index.build(
            sources, records, texts, total_duration, docx_md_path.parent/"figure-labels",
            client.describe if client else None)
    finally:
        if client:
            client.client.close()
    if client:
        usage = precision_result["summary"]
        usage["calls"] += client.calls
        usage["reused"] += client.hits
        usage["usd"] = client.used
    checks["visual_issues"] = alerts
    checks["visual_counts"] = {"figures":figures, "scenes":scenes}
    report, overview, issues = audit(texts,total_duration,records,checks,kind,
                                     precision_result["summary"] if precision_result else {}, status_data.get("source_video"))
    def archive(folder):
        (folder/"自动核验.md").write_text(report,encoding="utf-8")
        material_archive.archive(folder,sources,records,checks,ear_md_path,eye_md_path)
    duration = format_duration_human(total_duration)
    video = Path(str(status_data.get("source_video") or "")).name
    title = f"# {lesson_name}"
    if video:
        title += f"\n\n> {video}"
    if total_duration:
        title += f"\n\n> {duration}"
    materials = "\n\n".join(f"## {heading}\n\n{value}" for (_, heading), value in zip(SECTIONS, texts) if value)
    if index:
        materials += "\n\n" + index
    stats = {
        "duration_seconds": round(total_duration, 2), "duration_human": duration,
        "docx_chars": len(texts[0]), "ear_chars": len(texts[1]), "eye_chars": len(texts[2]),
        "merged_chars": len(materials), "figure_count": figures, "scene_count": scenes,
    }
    selected = skill_id if skill_id is not None else settings.default_skill_id
    request = render_request(selected, lesson_name, stats)
    header = [title]
    if request:
        header.append(request)
    header.append(source_report(records, issues, figures, scenes))
    result = publish_file(
        base, "\n\n".join([*header, MATERIALS, materials]),
        {**status_data, "lesson_name": lesson_name, "skill_id": selected,
         "completed_at": now_iso(), "stats": stats, "archive_count":len(records),
         "review_count":len(issues),"quality_summary":overview},
        before_publish=archive,
    )
    if not keep_tmp and tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return result
