"""Stage 1A: Parse teacher .docx notes preserving paragraph/table order, headings, bold/highlights."""

from __future__ import annotations

import re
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
            "# 官方随堂讲义 (00_teacher_docx)\n\n"
            "> 本次运行未提供配套 `.docx` 课堂笔记，请以 `01_ear_transcript.md` 与 `02_eye_visual.md` 为准。\n"
        )
        output_md_path.write_text(content, encoding="utf-8")
        return content

    if not docx_path.exists():
        raise FileNotFoundError(f"找不到课堂笔记文件: {docx_path}")

    doc = Document(str(docx_path))
    lines: list[str] = [
        f"# 官方随堂讲义：{docx_path.name}",
        "",
        f"> 来源文件：`{docx_path}`",
        "> 说明：本文件按 Word 原文档段落与表格出现顺序完整解析，作为德语拼写、语法表与教材原句的最高基准。",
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
    """Extract text page-by-page from a PDF file using pypdf."""
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    lines: list[str] = [
        f"# 随堂 PDF 讲义：{pdf_path.name}",
        "",
        f"> 来源文件：`{pdf_path}`（共 {len(reader.pages)} 页）",
        "",
        "---",
        "",
    ]
    for idx, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if not text:
            continue
        lines.append(f"## 第 {idx} 页")
        lines.append("")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).strip() + "\n"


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


def parse_materials_to_markdown(
    doc_paths: list[Path],
    output_md_path: Path,
) -> str:
    """Parse one or more .docx / .pdf / .pptx / .txt / .md files into a unified 00_teacher_docx.md."""
    output_md_path.parent.mkdir(parents=True, exist_ok=True)
    valid_paths = [p for p in doc_paths if p is not None and p.exists()]

    if not valid_paths:
        return parse_docx_to_markdown(None, output_md_path)

    if len(valid_paths) == 1 and valid_paths[0].suffix.lower() == ".docx":
        return parse_docx_to_markdown(valid_paths[0], output_md_path)

    sections: list[str] = []
    for p in valid_paths:
        ext = p.suffix.lower()
        if ext == ".docx":
            tmp_md = output_md_path.with_suffix(".single.tmp.md")
            sec = parse_docx_to_markdown(p, tmp_md)
            tmp_md.unlink(missing_ok=True)
            sections.append(sec.strip())
        elif ext == ".pdf":
            sections.append(_parse_pdf_content(p).strip())
        elif ext == ".pptx":
            sections.append(_parse_pptx_content(p).strip())
        elif ext in (".txt", ".md"):
            raw = p.read_text(encoding="utf-8", errors="replace").strip()
            sections.append(f"# 随堂文本资料：{p.name}\n\n> 来源文件：`{p}`\n\n---\n\n{raw}")

    combined = "\n\n---\n\n".join(s for s in sections if s).strip() + "\n"
    combined = re.sub(r"\n{3,}", "\n\n", combined)
    output_md_path.write_text(combined, encoding="utf-8")
    return combined
