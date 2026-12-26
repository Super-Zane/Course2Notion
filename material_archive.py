"""Immutable local handouts with checksums, provenance and raw recognition history."""
from pathlib import Path
import json
import shutil

from page_ocr import checksum
from utils import save_json


def list_pages(pages):
    return "、".join(map(str,pages)) or "无"


def receipt(doc_md, sources):
    if not sources:
        return []
    manifest = json.loads(doc_md.with_suffix(".materials.json").read_text(encoding="utf-8"))
    items = manifest["files"]
    if (manifest.get("error") or len(items)!=len(sources)
            or checksum(doc_md)!=manifest.get("markdown_sha256")):
        raise ValueError("当前讲义与解析清单不匹配，已停止导出")
    for src, rec in zip(sources,items):
        if rec["name"]!=src.name or checksum(src)!=rec["sha256"] or rec.get("missing_pages"):
            raise ValueError("原件已变化或正文不完整："+src.name)
    return items


def archive(folder, sources, records, review, ear_path, eye_path):
    original = folder / "原件"
    raw = folder / "原始识别"
    raw.mkdir(mode=0o700)
    for src, label in [(ear_path,"语音.md"), (eye_path,"画面.md")]:
        shutil.copyfile(src, raw / label)
        if checksum(raw/label)!=checksum(src):
            raise IOError("原始识别副本校验失败")
    if records:
        original.mkdir(mode=0o700)
    rows = ["# 原件清单", "", "原件按字节归档。Word 页数取自上次保存的文档属性。PDF 的版式、手写笔迹、表格与颜色以原件为准。", ""]
    for index,(source,item) in enumerate(zip(sources,records,strict=True),1):
        target=original/source.name
        if target.exists():
            sub=original/str(index)
            sub.mkdir()
            target=sub/source.name
        with source.open("rb") as inp, target.open("xb") as out:
            shutil.copyfileobj(inp,out)
        if checksum(target)!=item["sha256"] or checksum(source)!=item["sha256"]:
            raise IOError(f"原件校验失败 {source.name}")
        item.update(archive=str(target.relative_to(folder)), verified=True)
        pages=item.get("pages")
        lines=[f"## {source.name}", "", f"- 页数　{pages or '不详或不适用'}（{item['page_source']}）",
               f"- 解析　{item['status']}　·　缺失页　{list_pages(item['missing_pages'])}",
               f"- OCR　{item['ocr']}　·　待核实页　{list_pages(item['review_pages'])}",
               f"- SHA-256 一致　`{item['sha256']}`", f"- 存档　{item['archive']}",""]
        if item.get("detail"):
            lines += ["| 页 | 文字层字数 | OCR 字数 | 图片 | 标注 | OCR | 状态 |",
                      "|---:|---:|---:|---:|---:|---|---|"]
            for r in item["detail"]:
                lines.append(f"| {r['page']} | {r['native_chars']} | {r['ocr_chars']} | {r['images']} | {len(r['marks'])} | {r['ocr']} | {r['status']} |")
            lines.append("")
        rows.extend(lines)
    if not records:
        rows.extend(["本课未提供老师讲义。",""])
    if review["roles"]:
        rows.extend(["## 本课角色",""," · ".join(review["roles"].values()),""])
    if review["corrections"]:
        rows.extend(["## 识别复核","","原时间戳沿用缓存。下列回看时间仅作为补充定位。",""])
        for r in review["corrections"]:
            evidence="、".join(r["evidence"]+[r["proof"]] if r["proof"] else r["evidence"])
            rows.append(f"- {r['source']} {r['time']}　{r['raw']} → {r['target']}　{r['state']}（{evidence}）")
    (folder/"原件清单.md").write_text("\n".join(rows)+"\n",encoding="utf-8")
    save_json(raw/"核对记录.json",{"files":records,**review})
