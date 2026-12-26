"""Stage 1A: Parse teacher .docx notes preserving paragraph/table order, headings, bold/highlights."""

from __future__ import annotations

import re
import zipfile
import hashlib
from xml.etree import ElementTree as ET
from tempfile import TemporaryDirectory

import page_ocr
from pdf_material import parse_pdf
from utils import save_json
from run_control import TaskCancelled
from pathlib import Path
from typing import Iterator, Optional, Union

from docx import Document
from docx.document import Document as DocxDocument
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph


def _iter_block_items(doc: DocxDocument) -> Iterator[Union[Paragraph, Table]]:
    """Yield Paragraph and Table objects in exact document appearance order."""
    body = doc.element.body
    for child in body.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, doc)
        elif isinstance(child, CT_Tbl):
            yield Table(child, doc)


def _is_run_highlighted(run) -> bool:
    """Safely check Word highlight color (handles WPS/Pages w:val='none' without crashing)."""
    try:
        color = run.font.highlight_color
        return color is not None
    except ValueError:
        # Some editors emit <w:highlight w:val="none"/> which python-docx rejects
        r_pr = getattr(run._r, "rPr", None)
        if r_pr is None:
            return False
        hl = getattr(r_pr, "highlight", None)
        if hl is None:
            return False
        val = (hl.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val") or "").lower()
        return bool(val and val not in ("none", "auto"))


def _format_runs(paragraph: Paragraph) -> str:
    """Format paragraph runs preserving bold, italic, and Word highlight colors."""
    parts: list[str] = []
    for run in paragraph.runs:
        text = run.text
        if not text:
            continue

        # Preserve leading/trailing spaces outside markdown emphasis markers
        leading = len(text) - len(text.lstrip(" "))
        trailing = len(text) - len(text.rstrip(" "))
        core = text.strip(" ")
        if not core:
            parts.append(text)
            continue

        is_highlighted = _is_run_highlighted(run)
        is_bold = bool(run.bold)
        is_italic = bool(run.italic)

        formatted = core
        if is_bold and is_italic:
            formatted = f"***{formatted}***"
        elif is_bold:
            formatted = f"**{formatted}**"
        elif is_italic:
            formatted = f"*{formatted}*"

        if is_highlighted:
            formatted = f"=={formatted}=="
            color = run._r.xpath("./w:rPr/w:highlight/@w:val")
            if color:
                formatted += f"〔高亮 {color[0]}〕"
        rgb = run._r.xpath("./w:rPr/w:color/@w:val")
        if rgb and re.fullmatch("[0-9a-fA-F]{6}", rgb[0]) and rgb[0] != "000000":
            formatted += f"〔字色 #{rgb[0]}〕"

        parts.append((" " * leading) + formatted + (" " * trailing))

    result = "".join(parts)
    # Collapse accidental adjacent emphasis/highlight markers like **** or ====
    result = re.sub(r"\*\*\*\*(?!\*)", "", result)
    result = re.sub(r"====", "", result)
    return result.strip()


def _heading_level(paragraph: Paragraph) -> int:
    style_name = (paragraph.style.name or "").strip().lower() if paragraph.style else ""
    match = re.match(r"^heading\s*(\d+)$", style_name)
    if match:
        return min(6, max(1, int(match.group(1))))
    if style_name == "title":
        return 1
    if style_name == "subtitle":
        return 2
    return 0


def _is_list_item(paragraph: Paragraph) -> bool:
    style_name = (paragraph.style.name or "").strip().lower() if paragraph.style else ""
    if "list" in style_name or "bullet" in style_name:
        return True
    p_pr = paragraph._p.pPr
    if p_pr is not None and p_pr.numPr is not None:
        return True
    return False


def _clean_table_cell(text: str) -> str:
    cleaned = text.replace("|", "\\|").strip()
    cleaned = re.sub(r"\r?\n+", "<br>", cleaned)
    return cleaned


def _table_to_markdown(table: Table) -> str:
    rows_md: list[list[str]] = []
    for row in table.rows:
        cells = []
        for cell in row.cells:
            cell_paras = [_format_runs(p) for p in cell.paragraphs]
            cell_text = "\n".join(t for t in cell_paras if t)
            cells.append(_clean_table_cell(cell_text))
        if any(c for c in cells):
            rows_md.append(cells)

    if not rows_md:
        return ""

    col_count = max(len(r) for r in rows_md)
    normalized = [r + [""] * (col_count - len(r)) for r in rows_md]

    header = normalized[0]
    separator = ["---"] * col_count
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(separator) + " |",
    ]
    for row in normalized[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def parse_docx_to_markdown(
    docx_path: Optional[Path],
    output_md_path: Path,
) -> str:
    """
    Parse a teacher .docx file into structured Markdown and write to output_md_path.
    If docx_path is None, writes a placeholder note.
    """
    output_md_path.parent.mkdir(parents=True, exist_ok=True)

    if docx_path is None:
        content = (
            "# 老师原版讲义\n\n"
            "> 本次运行没有提供配套的 Word / PDF / PPT 讲义；请以《课堂录音逐字稿》和《课堂画面板书》为准。\n"
        )
        output_md_path.write_text(content, encoding="utf-8")
        return content

    if not docx_path.exists():
        raise FileNotFoundError(f"找不到课堂笔记文件: {docx_path}")

    doc = Document(str(docx_path))
    lines: list[str] = [
        f"# 老师原版讲义：{docx_path.name}",
        "",
        f"> 来源文件：`{docx_path}`",
        "> 说明：本文件按 Word 段落与表格顺序提取，版式以原件为准，作为德语拼写、语法表与教材原句的最高基准。",
        "",
        "---",
        "",
    ]

    for block in _iter_block_items(doc):
        if isinstance(block, Paragraph):
            text = _format_runs(block)
            if not text:
                continue
            level = _heading_level(block)
            if level > 0:
                lines.append(f"{'#' * level} {text}")
                lines.append("")
            elif _is_list_item(block):
                lines.append(f"- {text}")
            else:
                lines.append(text)
                lines.append("")
        elif isinstance(block, Table):
            md_table = _table_to_markdown(block)
            if md_table:
                lines.append("")
                lines.append(md_table)
                lines.append("")

    content = "\n".join(lines).strip() + "\n"
    # Normalize excessive blank lines
    content = re.sub(r"\n{3,}", "\n\n", content)
    output_md_path.write_text(content, encoding="utf-8")
    return content


def _parse_pdf_content(pdf_path: Path) -> str:
    return parse_pdf(pdf_path, {"sha256":page_ocr.checksum(pdf_path)}, None)


def _parse_pptx_content(pptx_path: Path) -> str:
    """Extract slide text, tables, and speaker notes from a PPTX file."""
    from pptx import Presentation

    prs = Presentation(str(pptx_path))
    lines: list[str] = [
        f"# 随堂 PPT 课件：{pptx_path.name}",
        "",
        f"> 来源文件：`{pptx_path}`（共 {len(prs.slides)} 页）",
        "",
        "---",
        "",
    ]
    for idx, slide in enumerate(prs.slides, start=1):
        lines.append(f"## Slide {idx}")
        lines.append("")
        for shape in slide.shapes:
            if shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    txt = p.text.strip()
                    if txt:
                        lines.append(f"- {txt}")
            if shape.has_table:
                tbl = shape.table
                rows_md: list[list[str]] = []
                for row in tbl.rows:
                    cells = [_clean_table_cell(c.text) for c in row.cells]
                    if any(cells):
                        rows_md.append(cells)
                if rows_md:
                    col_count = max(len(r) for r in rows_md)
                    norm = [r + [""] * (col_count - len(r)) for r in rows_md]
                    lines.append("")
                    lines.append("| " + " | ".join(norm[0]) + " |")
                    lines.append("| " + " | ".join(["---"] * col_count) + " |")
                    for r in norm[1:]:
                        lines.append("| " + " | ".join(r) + " |")
                    lines.append("")
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                lines.append("")
                lines.append(f"> **讲师备注**：{notes}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _office_extra(path, record, cache):
    prefix = "word" if path.suffix.lower() == ".docx" else "ppt"
    extra, figures = [], []
    with zipfile.ZipFile(path) as z:
        if prefix == "word":
            if "docProps/app.xml" in z.namelist():
                pages = ET.fromstring(z.read("docProps/app.xml")).findtext("{*}Pages")
                if pages and pages.isdigit() and int(pages):
                    record.update(pages=int(pages), page_source="Word 保存的页数，排版可能变化")
            if "word/comments.xml" in z.namelist():
                for c in ET.fromstring(z.read("word/comments.xml")):
                    extra.append("> Word 批注 " + "".join(t.text or "" for t in c.iterfind(".//{*}t")))
        else:
            record.update(pages=sum(bool(re.fullmatch(r"ppt/slides/slide\d+\.xml",name))
                                    for name in z.namelist()), page_source="幻灯片")
        for name in z.namelist():
            if not name.startswith(prefix+"/media/") or name.endswith("/"):
                continue
            if name.lower().endswith((".mp4",".mov",".wav",".mp3",".m4a")):
                continue
            blob = z.read(name)
            item = {"image":name}
            figures.append(item)
            try:
                hits = page_ocr.cached(cache,hashlib.sha256(blob).hexdigest(),lambda:page_ocr.image_ocr(blob))
                item.update(raw_ocr=hits, status="已识别" if hits else "未识别到文字")
            except Exception as exc:
                item.update(status="识别失败", error=str(exc))
                hits = []
            extra.append(f"### 插图 {len(figures)} · {Path(name).name} · OCR {item['status']}")
            if hits:
                extra.append("\n".join(r["text"]+("〔待核实〕" if r["score"]<.65 else "") for r in hits))
            else:
                extra.append("〔待核实〕请查看原件中的插图。")
    record["figures"] = figures
    if figures:
        record["ocr"] = f"插图 {len(figures)} 张，识别到文字 {sum(bool(x.get('raw_ocr')) for x in figures)} 张"
        if any(not s.get("raw_ocr") for s in figures):
            record["status"] = "插图待核实"
    return "\n\n".join(extra)


def _parse_material(path, record, cache):
    ext = path.suffix.lower()
    if ext == ".pdf":
        return parse_pdf(path, record, cache)
    if ext in (".docx", ".pptx"):
        if ext == ".docx":
            with TemporaryDirectory(dir=cache.parent) as td:
                text = parse_docx_to_markdown(path, Path(td)/"word.md")
        else:
            text = _parse_pptx_content(path)
        extra = _office_extra(path,record,cache)
        body = re.sub(r"(?m)^## Slide \d+\s*$", "", text.partition("\n---\n")[2])
        if not body.strip() and not any(f.get("raw_ocr") for f in record["figures"]):
            raise ValueError("文档没有可提取的正文")
        return text + "\n" + extra
    if ext in (".txt", ".md"):
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            raise ValueError("文本正文为空")
        return f"# 随堂文本资料：{path.name}\n\n> 来源文件：`{path}`\n\n---\n\n{raw}"
    raise ValueError(f"未支持的讲义格式 {ext}")


def parse_materials_to_markdown(doc_paths: list[Path], output_md_path: Path) -> str:
    """Write only verified handouts. A failed page prevents a success event and paid stages."""
    output_md_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = output_md_path.with_suffix(".materials.json")
    cache = output_md_path.parent / "ocr"
    records, sections = [], []
    if not doc_paths:
        save_json(manifest, {"files": []})
        return parse_docx_to_markdown(None,output_md_path)
    for path in doc_paths:
        rec = dict(name=path.name, pages=None, page_source="未记录", ocr="无需", missing_pages=[],
                   review_pages=[], status="已解析")
        records.append(rec)
        try:
            rec["sha256"] = page_ocr.checksum(path)
            sections.append(_parse_material(path,rec,cache).strip())
            if page_ocr.checksum(path) != rec["sha256"]:
                raise ValueError("文件在解析期间发生变化")
            if rec["review_pages"]:
                rec["status"] = "有待核实页"
        except TaskCancelled:
            raise
        except Exception as exc:
            rec.update(status="失败", error=str(exc))
    failed = [r["name"]+" "+r["error"] for r in records if "error" in r]
    if failed:
        save_json(manifest,{"files":records,"error":failed})
        raise ValueError("讲义未通过校验："+" / ".join(failed))
    combined = "\n\n---\n\n".join(sections).strip()+"\n"
    output_md_path.write_text(combined,encoding="utf-8")
    save_json(manifest,{"files":records,"markdown_sha256":page_ocr.checksum(output_md_path)})
    return combined
