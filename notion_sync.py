"""Lightweight Notion REST API uploader (zero heavy dependencies, pure httpx)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

import httpx

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"


def _clean_notion_id(raw_id: str) -> str:
    """Extract a 32-char UUID from a Notion URL or raw page/database ID."""
    cleaned = raw_id.strip()
    match = re.search(r"([0-9a-fA-F]{32})", cleaned.replace("-", ""))
    if match:
        h = match.group(1).lower()
        return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"
    return cleaned


def _rich_text(text: str) -> List[Dict[str, Any]]:
    """Split text into Notion rich_text chunks (<= 1900 chars each) preserving **bold**."""
    text = text.strip()
    if not text:
        return []
    chunks: List[Dict[str, Any]] = []
    # Simple bold parser (**...**)
    tokens = re.split(r"(\*\*[^*]+\*\*)", text)
    for tok in tokens:
        if not tok:
            continue
        is_bold = tok.startswith("**") and tok.endswith("**") and len(tok) > 4
        content = tok[2:-2] if is_bold else tok
        for i in range(0, len(content), 1900):
            seg = content[i : i + 1900]
            rt: Dict[str, Any] = {"type": "text", "text": {"content": seg}}
            if is_bold:
                rt["annotations"] = {"bold": True}
            chunks.append(rt)
    return chunks[:100]


def markdown_to_notion_blocks(md: str) -> List[Dict[str, Any]]:
    """Convert standard study-note Markdown into Notion API block objects."""
    blocks: List[Dict[str, Any]] = []
    lines = md.splitlines()
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i].rstrip()
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Divider
        if re.match(r"^[-*_]{3,}$", stripped):
            blocks.append({"object": "block", "type": "divider", "divider": {}})
            i += 1
            continue

        # Headings
        h_match = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        if h_match:
            lvl = len(h_match.group(1))
            htype = f"heading_{lvl}"
            blocks.append(
                {
                    "object": "block",
                    "type": htype,
                    htype: {"rich_text": _rich_text(h_match.group(2))},
                }
            )
            i += 1
            continue

        # Callout / Blockquote
        if stripped.startswith(">"):
            quote_text = stripped.lstrip(">").strip()
            blocks.append(
                {
                    "object": "block",
                    "type": "callout",
                    "callout": {
                        "rich_text": _rich_text(quote_text),
                        "icon": {"type": "emoji", "emoji": "💡"},
                    },
                }
            )
            i += 1
            continue

        # To-do checklist
        todo_match = re.match(r"^-\s+\[([ xX])\]\s+(.+)$", stripped)
        if todo_match:
            blocks.append(
                {
                    "object": "block",
                    "type": "to_do",
                    "to_do": {
                        "rich_text": _rich_text(todo_match.group(2)),
                        "checked": todo_match.group(1).lower() == "x",
                    },
                }
            )
            i += 1
            continue

        # Bullet list
        bullet_match = re.match(r"^[-*•]\s+(.+)$", stripped)
        if bullet_match:
            blocks.append(
                {
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": _rich_text(bullet_match.group(1))},
                }
            )
            i += 1
            continue

        # Numbered list
        num_match = re.match(r"^\d+\.\s+(.+)$", stripped)
        if num_match:
            blocks.append(
                {
                    "object": "block",
                    "type": "numbered_list_item",
                    "numbered_list_item": {"rich_text": _rich_text(num_match.group(1))},
                }
            )
            i += 1
            continue

        # Markdown Table
        if stripped.startswith("|") and stripped.endswith("|"):
            table_rows: List[List[str]] = []
            while i < n and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                row_str = lines[i].strip().strip("|")
                cells = [c.strip() for c in row_str.split("|")]
                # Skip separator row like | --- | --- |
                if not all(re.match(r"^:?-{2,}:?$", c) for c in cells if c):
                    table_rows.append(cells)
                i += 1
            if table_rows:
                width = max(len(r) for r in table_rows)
                children = []
                for r in table_rows[:90]:
                    padded = r + [""] * (width - len(r))
                    children.append(
                        {
                            "object": "block",
                            "type": "table_row",
                            "table_row": {
                                "cells": [_rich_text(c) for c in padded[:width]]
                            },
                        }
                    )
                blocks.append(
                    {
                        "object": "block",
                        "type": "table",
                        "table": {
                            "table_width": width,
                            "has_column_header": True,
                            "has_row_header": False,
                            "children": children,
                        },
                    }
                )
            continue

        # Normal paragraph
        blocks.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": _rich_text(stripped)},
            }
        )
        i += 1

    return blocks


def push_markdown_to_notion(
    md_path: Path,
    title: str,
    notion_api_key: str,
    parent_id: str,
) -> Dict[str, Any]:
    """Create a Notion page under parent_id (page or database) and append all blocks."""
    if not notion_api_key:
        raise ValueError("未配置 NOTION_API_KEY，请先在「⚙️ 设置」中填写 Notion Integration Token。")
    if not parent_id:
        raise ValueError("未配置 NOTION_PARENT_PAGE_ID，请先在「⚙️ 设置」中填写目标 Notion 页面或数据库 ID。")
    if not md_path.exists():
        raise FileNotFoundError(f"待同步文件不存在: {md_path}")

    md_text = md_path.read_text(encoding="utf-8")
    all_blocks = markdown_to_notion_blocks(md_text)
    clean_parent = _clean_notion_id(parent_id)

    headers = {
        "Authorization": f"Bearer {notion_api_key}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

    first_batch = all_blocks[:95]
    remaining = all_blocks[95:]

    with httpx.Client(timeout=httpx.Timeout(60.0)) as client:
        # Try creating under a Page first; if parent is a Database, fall back cleanly
        page_payload = {
            "parent": {"page_id": clean_parent},
            "properties": {
                "title": {"title": [{"type": "text", "text": {"content": title[:180]}}]}
            },
            "children": first_batch,
        }
        resp = client.post(f"{NOTION_API_BASE}/pages", headers=headers, json=page_payload)
        if resp.status_code == 400 and "database" in resp.text.lower():
            db_payload = {
                "parent": {"database_id": clean_parent},
                "properties": {
                    "Name": {"title": [{"type": "text", "text": {"content": title[:180]}}]}
                },
                "children": first_batch,
            }
            resp = client.post(f"{NOTION_API_BASE}/pages", headers=headers, json=db_payload)

        if resp.status_code >= 400:
            raise RuntimeError(f"Notion 创建页面失败 (HTTP {resp.status_code}): {resp.text[:500]}")

        page_data = resp.json()
        page_id = page_data["id"]
        page_url = page_data.get("url", "")

        # Append remaining blocks in batches of 95
        for idx in range(0, len(remaining), 95):
            batch = remaining[idx : idx + 95]
            app_resp = client.patch(
                f"{NOTION_API_BASE}/blocks/{page_id}/children",
                headers=headers,
                json={"children": batch},
            )
            if app_resp.status_code >= 400:
                raise RuntimeError(
                    f"Notion 追加内容失败 (HTTP {app_resp.status_code}): {app_resp.text[:400]}"
                )

    return {
        "ok": True,
        "page_id": page_id,
        "url": page_url,
        "blocks_count": len(all_blocks),
    }
