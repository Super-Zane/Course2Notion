"""Make bounded sending copies on demand. Never modify the source lesson."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from output_names import delivery_id, status_path


@dataclass(frozen=True)
class Part:
    content: str
    prefix: str = ""

    @property
    def text(self):
        return self.prefix + self.content


def _boundary(s: str, pos: int, target: int, low: int, high: int) -> int:
    """Prefer nearby headings/paragraphs, then timestamps, lines, sentences, words."""
    near = min(900, max(45, (target - pos) // 10))
    start, end = max(low, target - near, pos + 1), min(high, target + near)
    for pattern in (r"\n(?=#{1,4} )|\n\n+", r"\n(?=\[\d\d:)", r"\n",
                    r"[。！？.!?](?=\s|[\u4e00-\u9fff])", r"[，,、 ]"):
        cuts = [m.end() for m in re.compile(pattern).finditer(s, start-1, end+1)
                if start <= m.end() <= end]
        if cuts:
            return min(cuts, key=lambda v: abs(v - target))
    return target


def split_for_ai(text: str, title: str, limit: int) -> list[Part]:
    if limit <= 0 or len(text) <= limit:
        return [Part(text)]
    limit = max(limit, 1000)
    title = " ".join(title.split())[:80]
    batch = hashlib.sha256(f"v2/{limit}/{text}".encode()).hexdigest()[:12]
    def prefix(i, count):
        note = ("材料尚未收齐，按同一批次和编号保存，等全部收到再处理。"
                if i < count else
                "这是最后一份。先核对同一批次的全部编号，缺份或内容冲突仅报编号，收齐后按用户要求处理。")
        return f"【{title} · 第 {i}/{count} 份 · 批次 {batch}】\n{note}\n\n"

    # Include instructions in every limit. Balance lengths to avoid a tiny last part.
    count = max(2, (len(text) + limit - 1) // limit)
    while True:
        cap = limit - max(len(prefix(count, count)), len(prefix(count-1, count)))
        required = (len(text) + cap - 1) // cap
        if required <= count:
            break
        count = required
    parts, pos = [], 0
    for i in range(1, count):
        remaining = count - i
        target = pos + round((len(text) - pos) / (remaining + 1))
        low = len(text) - remaining * cap
        high = min(pos + cap, len(text) - remaining)
        cut = _boundary(text, pos, target, low, high)
        parts.append(Part(text[pos:cut], prefix(i, count)))
        pos = cut
    parts.append(Part(text[pos:], prefix(count, count)))
    return parts


def prepare(path: Path, limit: int):
    text = path.read_text(encoding="utf-8")
    key = hashlib.sha256(f"v2/{limit}/{path.name}/{text}".encode()).hexdigest()[:24]
    return key, split_for_ai(text, path.stem, limit)


def reveal_files(path: Path, key: str, parts: list[Part]) -> list[Path]:
    """Show only the numbered set in Finder. Original remains the only root file."""
    if len(parts) == 1:
        return [path]
    if not delivery_id(path) or not re.fullmatch("[0-9a-f]{24}", key):
        raise ValueError("课程文件标识不正确")
    root = status_path(path).parent / "发送副本"
    root.mkdir(parents=True, exist_ok=True)
    dest = root / key
    width = max(2, len(str(len(parts))))
    stem = path.stem.encode()[:180].decode("utf-8", "ignore")
    files = [dest / f"{i:0{width}d} 共{len(parts)}份 · {stem}.md" for i in range(1, len(parts)+1)]
    if not dest.exists():
        with TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp) / "parts"
            stage.mkdir()
            for f, part in zip(files, parts):
                (stage/f.name).write_text(part.text, encoding="utf-8")
            try:
                os.rename(stage, dest)
            except OSError:
                if not dest.is_dir():
                    raise
    if any(not f.is_file() or f.read_text(encoding="utf-8") != part.text for f,part in zip(files, parts)):
        raise ValueError("已有分段副本被移动或改过，已保留。请选择其他字数上限生成新的一组。")
    return files
