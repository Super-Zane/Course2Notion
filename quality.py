"""Deterministic verification independent of the model that proposed an edit."""
from collections import Counter
from difflib import SequenceMatcher
import re
import unicodedata

from utils import format_timestamp

WORD = re.compile(r"[A-Za-zÄÖÜäöüßẞ]{4,40}")
TIMES = re.compile(r"(?m)^\[(\d{1,3}:\d\d(?::\d\d)?)\]")
TARGET = re.compile(r"[a-zA-ZÄÖÜäöüßẞ-]+(?: [a-zA-ZÄÖÜäöüßẞ-]+){0,2}")
ORIGINAL = re.compile(r"[a-zA-ZÄÖÜäöüßẞ\u3400-\u9fff-]+(?: [a-zA-ZÄÖÜäöüßẞ\u3400-\u9fff-]+){0,2}")


def terms_in(text):
    return WORD.findall(unicodedata.normalize("NFC", text))


def vocabulary(handout, cue=""):
    """Prioritize locally visible stems, not a long generic prompt for every minute."""
    clean = "\n".join(line for line in handout.splitlines()
                      if not line.startswith(("#", ">", "<!", "|---")) and "待核实" not in line)
    count = Counter(w for w in terms_in(clean) if w.lower() not in
                    {"https","http","eine","dies","aber","dass","dann","nicht","oder",
                     "auch","noch","sind","sich","haben","werden","word","docx","text"})
    visible={w.casefold() for w in terms_in(cue)}
    return sorted(count, key=lambda w: (-int(w.casefold() in visible),
                                        -int(bool(re.search("[äöüßÄÖÜ]", w))),
                                        -min(count[w],4), -len(w), w))[:40]


def excerpts(handout, cue):
    terms = {w.lower() for w in terms_in(cue)}
    ranked = []
    for line in handout.splitlines():
        if line.startswith((">", "#", "<!")) or "待核实" in line:
            continue
        for i in range(0,len(line),300):
            sample = line[i:i+300].strip()
            score = len(terms.intersection(w.lower() for w in terms_in(sample)))
            if score:
                ranked.append((score,sample))
    return "\n".join(dict.fromkeys(t for _, t in sorted(ranked,reverse=True)[:18]))[:1800]


def locations(word, text):
    # A German word can immediately follow or precede Chinese text.
    return list(re.finditer(r"(?<![A-Za-zÄÖÜäöüßẞ])"+re.escape(word)+r"(?![A-Za-zÄÖÜäöüßẞ])", text))


def verify_changes(primary, images, review, reference, replay, stamp):
    """All changes use immutable sources. No chaining, global replacements or free rewrites."""
    inputs = {-1:primary, **{f["index"]:f["text"] for f in review["frames"]}}
    edits, issues, accepted = {}, [], []
    candidates = review["changes"]
    for c in candidates:
        i, old, new = c["index"], c["original"], c["replacement"]
        if c["intentional"] or old == new:
            continue
        line = inputs[i]
        source = "语音" if i == -1 else "画面"
        when = stamp if i == -1 else format_timestamp(images[i]["time"], True)
        if not (2 <= len(old) <= 45 and 2 <= len(new) <= 45 and
                TARGET.fullmatch(new) and ORIGINAL.fullmatch(old) and new.strip("- ")):
            issues.append(when+" 候选格式异常，保留原文")
            continue
        spots = locations(old,line)
        conflicting = any(x is not c and x["index"] == i and
                          (x["original"] in old or old in x["original"]) for x in candidates)
        board = images if i == -1 else [images[i]]
        visual = any(locations(new, f["local"]) for f in board)
        repeated = (len(locations(new, replay)) > len(locations(new, primary))
                    and not locations(old, replay))
        agrees = (repeated and (not images or visual)) if i == -1 else (
            visual and bool(locations(new,primary)) and not review["frames"][i]["unclear"])
        protected = re.search(r"错[写读]|反例|口误|故意|学生原话|falsch|不要说|不能说",line,re.I)
        if (len(spots)!=1 or conflicting or protected or review["uncertain"]
                or not agrees or not locations(new,reference) or locations(old,reference)):
            issues.append(f"{when} {source}「{old}」候选「{new}」证据不足或冲突，保留原文")
            continue
        span = spots[0].span()
        edits.setdefault(i, []).append((span, new, old))
        proof = ["讲义", "无词表复听" if i == -1 else "语音"]
        if visual:
            proof.append("本机画面 OCR")
        accepted.append(dict(source=source,time=when[1:-1],raw=old,target=new,
                             state="多源一致",evidence=proof,proof="",index=i,start=span[0]))
    result = inputs.copy()
    for idx, replacements in edits.items():
        offset = 0
        back = []
        for (a,b),new,old in sorted(replacements):
            if back and a+offset < back[-1][1]:
                raise ValueError("校对位置重叠，未发布")
            back.append((a+offset,a+offset+len(new),old))
            offset += len(new)-len(old)
        for (a,b),new,old in sorted(replacements,reverse=True):
            result[idx] = result[idx][:a] + new + result[idx][b:]
        undo = result[idx]
        for a,b,old in reversed(back):
            undo = undo[:a]+old+undo[b:]
        if undo != inputs[idx]:
            raise ValueError("校对前后未能逐字还原，未发布")
    return result, accepted, issues


def validate_ranges(rows, duration):
    edge = 0
    for row in rows:
        start, end = row["start"],row["end"]
        if abs(start-edge)>.002 or not start < end or end > duration+.002:
            raise ValueError("时间轴有缺口、重叠或越界，未发布")
        if not row["text"].strip() and not row["silent"]:
            raise ValueError("非静音片段没有正文，未发布")
        times = row["frames"]
        if times != sorted(set(times)) or any(t<start or t>=end for t in times):
            raise ValueError("抽帧时间异常，未发布")
        edge = end
    if not rows or abs(edge-duration) > .002 or not any(r["text"].strip() for r in rows):
        raise ValueError("没有有效逐字稿或未覆盖结尾，未发布")


def seconds(label):
    n = 0
    for part in label.split(":"):
        n = 60*n + int(part)
    return n


def audit(texts, duration, records, checks, kind, precision, media=None):
    from coverage_check import intervals, interval_line
    issues = list(precision.get("issues",[])) + list(checks.get("visual_issues",[]))
    for item in records:
        for page in item["review_pages"]:
            issues.append(f"{item['name']} 第 {page} 页图文待核实")
        if "待核实" in item["status"] and not item["review_pages"]:
            issues.append(item["name"]+" 图片待核实")
    for c in checks["corrections"]:
        if c["state"]=="待核实":
            issues.append(f"[{c['time']}] {c['source']}「{c['raw']}」候选「{c['target']}」")
    roles = checks["roles"]
    if kind != "doc_only":
        times = [seconds(t) for t in TIMES.findall(texts[1])]
        if not times:
            issues.append("缺少可检查的语音时间标记")
        elif times!=sorted(times) or (duration and times[-1]>duration+1):
            issues.append("语音时间顺序或范围异常")
        elif not precision and duration:
            checks["intervals"] = intervals(texts[1], duration, media)
            issues.extend(interval_line(r) for r in checks["intervals"] if r["flag"])
        if not roles:
            issues.append("未取得可靠的说话人标签，请勿推断老师或学生身份")
        elif any("待核实" in t for t in roles.values()):
            issues.append("身份待核实　"+"、".join(t for t in roles.values() if "待核实" in t))
        if kind=="video" and not TIMES.search(texts[2]):
            issues.append("未识别到带时间的课堂板书")
    if kind=="video":
        board = [seconds(t) for t in TIMES.findall(texts[2])]
        if board!=sorted(board) or (duration and board and max(board)>duration+1):
            issues.append("画面时间顺序或范围异常")
    for item in records:
        if item.get("page_source")=="PDF" and item.get("pages"):
            actual=[page["page"] for page in item.get("detail",[])]
            if actual!=list(range(1,item["pages"]+1)):
                raise ValueError(item["name"]+" 原件页码缺失、重复或顺序异常")
    issues = list(dict.fromkeys(issues))
    fixed = sum(c["state"]!="待核实" for c in checks["corrections"])
    label = "OpenAI 中德精校" if precision else "常规转录"
    overview = f"{label} · {fixed} 处校正 · {len(issues)} 项待核实"
    if precision:
        overview += f" · {precision['count']} 段 · {precision['frames']} 帧 · 复听 {precision['replays']} 段"
    lines = ["# 自动核验", "", overview, ""]
    if precision:
        lines.extend([f"语音 {precision['asr']} · 画面 {precision['vision']} · 本轮请求 {precision['calls']} 次，复用缓存 {precision['reused']} 次",""])
    if precision and precision.get("escalated"):
        lines.append(f"疑难段额外复核 {precision['escalated']} 次，无法一致时保留原文。")
    if issues:
        lines += ["## 优先关注", ""] + ["- "+i for i in issues[:3]]
        if len(issues)>3:
            lines.append(f"\n另有 {len(issues)-3} 项，已保留原识别，详见下方。")
    else:
        lines.append("自动检查未发现异常。")
    lines.extend(["", "## 检查范围", "", f"- 归档原件 {len(records)} 份，PDF 共 "+
                  str(sum(r["pages"] or 0 for r in records if r.get("page_source")=="PDF"))+" 页"])
    counts = checks.get("visual_counts",{})
    lines.append(f"- 图示定位 {counts.get('figures',0)} 处 · 带时间的画面描述 {counts.get('scenes',0)} 条。图数为检测结果，分类和相邻发言不构成答案。")
    if precision:
        lines.extend(["- 已检查时间窗首尾、抽帧时间与替换可逆性。仅核验实际抽取的画面。",
                      f"- OpenAI 估算累计费用 \u0024{precision['usd']:.4f}，实际以平台账单为准。其他服务单独计费。"])
    else:
        lines.append("- 已检查讲义、时间标记、说话人标签和现有校对记录。未进行 OpenAI 多模态复验。")
    lines.append("- 时间覆盖不能证明每句话都识别正确，待核实项不纳入确定答案。")
    if checks.get("intervals"):
        lines += ["", "## 长时间段检查", "", "非静音时长按音量估计。长发言与低音量间隔保留在这里，不直接判定漏转。"]
        lines += ["- "+interval_line(r) for r in checks["intervals"]]
    if fixed:
        lines += ["", "## 已校正", ""] + [
            f"- [{c['time']}] {c['source']}　{c['raw']} → {c['target']}　{'、'.join(c['evidence'])}"
            for c in checks["corrections"] if c["state"]!="待核实"]
    if len(issues)>3:
        lines += ["","## 其余疑点",""] + ["- "+i for i in issues[3:]]
    return "\n".join(lines)+"\n",overview,issues


def align_turns(start, end, text, reference):
    """Conservatively map utterance boundaries. Never use a guessed role or rewrite the words."""
    turns = [(t,label,line) for t,label,line in reference if start<=t<end]
    fallback = [(start,"",text)]
    if not turns or not text or not all(x[2].strip() for x in turns):
        return fallback
    original = "".join(x[2] for x in turns)
    matcher = SequenceMatcher(None,original.lower(),text.lower(),autojunk=False)
    if matcher.ratio()<.80:
        return fallback
    lookup = {a+k:b+k for a,b,n in matcher.get_matching_blocks() for k in range(n)}
    marks = [0]
    edge = 0
    for _,_,phrase in turns[:-1]:
        edge += len(phrase)
        if edge not in lookup or lookup[edge]<=marks[-1]:
            return fallback
        marks.append(lookup[edge])
    marks.append(len(text))
    rows = [(t,label,text[marks[i]:marks[i+1]]) for i,(t,label,_) in enumerate(turns)]
    if "".join(row[2] for row in rows)!=text or any(not row[2].strip() for row in rows):
        return fallback
    return rows
