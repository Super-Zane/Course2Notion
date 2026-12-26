"""Inspect every page before deciding how to extract it. Preserve the source PDF separately."""
from collections import Counter
import re

from pypdf import PdfReader
import page_ocr
from run_control import wait_if_paused


def key(line):
    value = re.sub(r"\s+", " ", line).strip().casefold()
    return re.sub(r"\s+(?:seite |page )?\d{1,4}$", "", value) if len(value)>12 else value


def repeated_edges(pages):
    counts = Counter()
    for lines in pages:
        edges = lines[:1] + lines[-1:]
        counts.update({key(s) for s in edges if 1 < len(key(s)) < 90})
    return {s for s, count in counts.items() if count >= max(2, (len(pages)+1)//2)}


def strip_edges(lines, repeated):
    lines = [s for i,s in enumerate(lines) if not ((i<2 or i>=len(lines)-2) and key(s) in repeated)]
    while lines and key(lines[0]) in repeated:
        lines.pop(0)
    while lines and key(lines[-1]) in repeated:
        lines.pop()
    return lines


def _hex(values):
    if values and len(values) == 3:
        return "#" + "".join(f"{max(0, min(255, round(float(c)*255))):02X}" for c in values)
    return ""


def _annotations(page):
    result = []
    for ref in page.annotations or []:
        a = ref.get_object()
        kind = str(a.get("/Subtype", ""))[1:]
        if kind == "Popup":
            continue
        rich = str(a.get("/RC", ""))
        color = re.search(r"(?i)color\s*:\s*(#[a-f0-9]{6})", rich)
        result.append({"type": kind, "text": str(a.get("/Contents") or "").strip(),
                       "color": color[1].upper() if color else _hex(a.get("/C")),
                       "fill": _hex(a.get("/IC")), "opacity": float(a.get("/CA", 1)),
                       "rect": [float(x) for x in a.get("/Rect", [])]})
    return result


def _native(page):
    colors, stack = [], [""]
    def op(code, vals, cm, tm):
        if code == b"q":
            stack.append(stack[-1])
        elif code == b"Q" and len(stack)>1:
            stack.pop()
        elif code in (b"rg", b"g", b"k"):
            stack[-1] = _hex(vals) if code == b"rg" else ""
    def visit(text, cm, tm, font, size):
        if text.strip() and stack[-1] not in ("", "#000000", "#FFFFFF"):
            colors.append((stack[-1], text.strip()))
    try:
        body = page.extract_text(visitor_operand_before=op, visitor_text=visit) or ""
    except Exception:
        return [], [], True
    lines = [s.strip() for s in body.splitlines() if s.strip()]
    # Preserve column spacing when a native table was flattened by plain extraction.
    if lines:
        try:
            layout = page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False)
            if (len(re.findall(r"\S {3,}\S", layout)) >= 2 and
                    re.sub(r"\s", "", layout) == re.sub(r"\s", "", body)):
                lines = [s.rstrip() for s in layout.splitlines() if s.strip()]
        except Exception:
            pass
    return lines, colors, False


def _body(lines):
    return sum(c.isalpha() for s in lines for c in s)


def _ocr_columns(hits):
    # Facing book pages must not be interleaved when aligning rows.
    left = [r for r in hits if r["box"][0] + r["box"][2] <= .51]
    right = [r for r in hits if r["box"][0] >= .49 and r not in left]
    if len(hits) == len(left)+len(right) and min(len(left),len(right)) >= 5:
        return [left,right]
    return [hits]


def _render_cells(hits):
    """Group baselines only when several rows share a column boundary."""
    def mid(hit):
        return hit["box"][1]+hit["box"][3]/2
    rows=[]
    for hit in sorted(hits,key=mid):
        if rows and abs(mid(hit)-mid(rows[-1][0]))<min(.009,hit["box"][3]*.6):
            rows[-1].append(hit)
        else:
            rows.append([hit])
    for row in rows:
        row.sort(key=lambda h:h["box"][0])
    starts=Counter(round(h["box"][0]*20) for row in rows if len(row)>=2 for h in row[1:])
    if not starts or max(starts.values())<3:
        return "\n".join(r["text"] for r in hits)
    columns=sorted(k/20 for k,v in starts.items() if v>=3)
    output=["", "| 原位置行文 | "+" | ".join(f"列 {i+2}" for i in range(len(columns)))+" |",
            "| "+" | ".join(["---"]*(len(columns)+1))+" |"]
    for row in rows:
        cells=[""]*(len(columns)+1)
        for hit in row:
            x=hit["box"][0]
            idx=sum(x>=pos-.026 for pos in columns)
            cells[idx]=(cells[idx]+" "+hit["text"].replace("|",r"\|")).strip()
        output.append("| "+" | ".join(cells)+" |")
    return "\n".join(output)+"\n"


def _annotate(page, notes, hits):
    counts = Counter((a["type"], a["color"] or a["fill"]) for a in notes)
    lines = []
    if counts:
        lines.append("> 标注（原件保留位置与颜色） " + " · ".join(
            f"{kind} {color} ×{count}" for (kind,color),count in counts.items()))
    for a in notes:
        if a["text"]:
            lines.append(f'> 批注 {a["color"]} ' + a["text"].replace("\r","").replace("\n"," / "))
    if not hits or page.rotation:
        return lines
    box = page.cropbox
    emphasized = {}
    for a in notes:
        if a["type"] not in ("Highlight","Square","Underline","StrikeOut","Stamp","Ink") or len(a["rect"])!=4:
            continue
        x,y,X,Y = a["rect"]
        if X-x > float(box.width)*.65 or Y-y > float(box.height)*.065 or X-x < float(box.width)*.008:
            continue
        for hit in hits:
            l,t,w,h = hit["box"]
            left = float(box.left)+l*float(box.width)
            mid = float(box.top)-(t+h/2)*float(box.height)
            if y<=mid<=Y and left<X and x<left+w*float(box.width):
                emphasized.setdefault(hit["text"], set()).add(a["color"] or a["type"])
    for text, tags in emphasized.items():
        lines.append("> 标记所在行（位置估计） " + " / ".join(sorted(tags)) + " · " + text)
    return lines


def parse_pdf(path, record, cache):
    reader = PdfReader(path)
    pages = list(reader.pages)
    record.update(pages=len(pages), page_source="PDF", detail=[], missing_pages=[], review_pages=[])
    if not pages:
        raise ValueError("PDF 没有页面")
    native = [_native(p) for p in pages]
    edges = repeated_edges([lines for lines,_,_ in native])
    raw, scans = [], []
    for i, page in enumerate(pages,1):
        wait_if_paused()
        lines, colors, failed = native[i-1]
        edges_seen = [s.strip() for s in lines if key(s) in edges]
        lines = strip_edges(lines, edges)
        try:
            images = len(page.images)
        except Exception:
            images = -1
        notes = _annotations(page)
        reasons = []
        if not _body(lines) or failed:
            reasons.append("无有效文字层")
        elif _body(lines)<max(100,float(page.cropbox.width)*float(page.cropbox.height)/13000):
            reasons.append("低文字密度")
        if images:
            reasons.append("含图片")
        if any(a["type"] in ("Stamp","Ink") for a in notes):
            reasons.append("笔迹或印章")
        clean = bool(notes and images and not lines)
        hits, error = [], ""
        if reasons:
            try:
                hits = page_ocr.cached(cache, record["sha256"]+f"-{i}-{int(clean)}",
                                       lambda:page_ocr.pdf_ocr(path,i,clean))
            except Exception as exc:
                error = str(exc) or type(exc).__name__
        raw.append((lines, colors, notes, images, reasons, hits, error, edges_seen))
        scans.append([r["text"] for r in hits])
    ocr_edges = edges | repeated_edges(scans)
    out = [f"# 随堂 PDF 讲义：{path.name}", f"> 来源文件：`{path.name}`（共 {len(pages)} 页）"]
    for i,(lines,colors,notes,images,reasons,hits,error,edges_seen) in enumerate(raw,1):
        native_text = "\n".join(lines)
        known = re.sub(r"\W","",native_text).casefold()
        selected = []
        for r in hits:
            s = r["text"]
            if key(s) in edges or (key(s) in ocr_edges and (r["box"][1]<.13 or r["box"][1]>.86)):
                continue
            if known and re.sub(r"\W","",s).casefold() in known:
                continue
            selected.append({**r,"text":s if r["score"]>=.65 else s+"〔待核实〕"})
        ocr_count = _body([s["text"].replace("〔待核实〕","") for s in selected])
        count = _body(lines)+ocr_count
        missing = count==0
        visual = bool(images and _body(lines)<20 and ocr_count<80)
        if missing or error:
            record["missing_pages"].append(i)
        if missing or error or visual or any("待核实" in s["text"] for s in selected) or (images and reasons and not hits):
            record["review_pages"].append(i)
        state = ("失败" if error else "无识别文字" if reasons and not hits else
                 "已识别" if reasons else "无需")
        record["detail"].append(dict(page=i, images=images, native_chars=len(native_text),
            ocr_chars=sum(len(t["text"].replace("〔待核实〕","")) for t in selected), removed_edges=edges_seen, ocr=state, reasons=reasons, error=error,
            status="缺失" if missing or error else "待核实" if i in record["review_pages"] else "有正文",
            marks=notes, colors=colors, raw_ocr=hits))
        out.extend([f"## 第 {i} 页", f"> 文字层 {len(native_text)} 字 · OCR {state} · 图片 {images if images>=0 else '待核实'}"])
        for edge in edges_seen:
            if found:=re.search(r"\s+(\d{1,4})$",edge):
                out.append("> 原页印刷编号 "+found[1])
        if missing or error:
            out.append("**待核实 · 正文缺失或 OCR 失败** "+error)
        if visual:
            out.append("**看图页待核实** · 下列内容仅为图中可见文字，不能代替插图或推断标准答案。请对照原件。")
        if native_text:
            if re.search(r"\S {3,}\S",native_text):
                out.extend(["```text",native_text,"```"])
            else:
                out.append(native_text)
        if selected:
            out.extend(["**图片文字（OCR，需结合原件核对）**" if lines or visual else "**扫描正文（OCR）**", "\n\n".join(_render_cells(col) for col in _ocr_columns(selected))])
        colors = [(k,v) for k,v in colors if key(v) not in edges]
        if colors:
            out.append("> 彩色文字 " + " · ".join(k+" "+v.replace("\n"," ") for k,v in colors))
        out.extend(_annotate(pages[i-1],notes,hits))
    record["ocr_pages"] = [r["page"] for r in record["detail"] if r["reasons"]]
    record["ocr"] = "失败" if any(x["error"] for x in record["detail"]) else ("已执行" if record["ocr_pages"] else "无需")
    if record["missing_pages"]:
        raise ValueError(f'{path.name} 第 {record["missing_pages"]} 页正文缺失或 OCR 失败，请核实原件后重试')
    return "\n\n".join(out)
