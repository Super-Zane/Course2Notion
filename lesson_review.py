"""Offline, per-lesson attribution and vocabulary review. Never edits input caches."""
from collections import Counter, defaultdict
import hashlib
import json
import re
import unicodedata


def course_roles(utterances):
    """Require repeated, independent teaching cues and responses, never speaker order."""
    ids = {s for s, _, _ in utterances}
    ids.discard("?")
    labels = {s:f"【说话人 {s} · 待核实】" for s,_,_ in utterances}
    teacher_turns, kinds, replies = Counter(), defaultdict(set), Counter()
    patterns = (r"你(?:先|再|来|读|看|试|回答|翻译)|请(?:看|读|回答|翻到)",
                r"我们(?:来|先|看|接着|继续)|这道题|下一题|今天(?:讲|学)",
                r"你(?:可以|需要|要注意|应该|一定要|得把|不能)|给你(?:讲|解释|举|说)",
                r"作业|同学们|这个词|这里要用|变位|词尾",
                r"\b(?:lesen sie|lies bitte|versuch mal|wiederholen sie|deine hausaufgabe)\b")
    last = None
    for s, _, text in utterances:
        if s not in ids:
            last=None
            continue
        cues = {i for i,pat in enumerate(patterns) if re.search(pat,text,re.I)}
        if cues:
            kinds[s].update(cues)
            teacher_turns[s] += 1
        if last and last!=s and not cues:
            replies[last,s] += 1
        last = s if cues else None
    scores = sorted(ids,key=lambda s:teacher_turns[s],reverse=True)
    if len(scores)<2:
        return labels
    teacher, other = scores[:2]
    if (teacher_turns[teacher] < 4 or len(kinds[teacher]) < 2 or
            teacher_turns[teacher] < 3*teacher_turns[other]+2):
        return labels
    responses = sorted((replies[teacher,s],s) for s in ids if s!=teacher)
    count,student = responses[-1]
    if count>=3:
        labels[teacher]=f"【老师 ({teacher})】"
        if len(responses)==1 or count>3*responses[-2][0]:
            labels[student]=f"【学生 ({student})】"
    return labels


_TURN = re.compile(r"^(\[\d{1,3}:\d\d(?::\d\d)?\]\s+\*\*)【(?:[^】(]*\(([^)]+)\)|说话人 ([^ ·】]+)(?: · 待核实)?)】\*\*(.*)$")
_TIME = re.compile(r"^\[(\d{1,3}:\d\d(?::\d\d)?)\]")
_WORD = re.compile(r"[A-Za-zÄÖÜäöüßẞ]{6,}")


def relabel(text,mode):
    if mode!="course":
        return text,{}
    lines = text.split("\n")
    turns = [(i,m,m[2] or m[3]) for i,line in enumerate(lines) if (m:=_TURN.match(line))]
    if not turns:
        return text,{}
    labels = course_roles([(s,i,m[4]) for i,m,s in turns])
    sizes = Counter()
    for i,m,s in turns:
        sizes[s]+=len(m[4].strip())
        lines[i]=m[1]+labels[s]+"**"+m[4]
    summary=" | ".join(f"{labels[s]} {size:,} 字" for s,size in sizes.items())
    for i,line in enumerate(lines):
        if line.startswith("> 说话人自动区分"):
            lines[i]="> 说话人自动区分（按本课教学指令与回答推断，仅作参考） "+summary
    return "\n".join(lines),labels


def fingerprint(ear,eye):
    return hashlib.sha256((ear.strip()+"\0"+eye.strip()).encode()).hexdigest()


def _pattern(word):
    return re.compile(r"(?<![A-Za-zÄÖÜäöüß])"+re.escape(word)+r"(?![A-Za-zÄÖÜäöüß])",re.I)


def _fold(word):
    return "".join(c for c in unicodedata.normalize("NFD",word.casefold()) if not unicodedata.combining(c))


def review(handout,ear,eye,mode,library):
    """Only confirmed items tied to an exact recording may replace text without corroboration."""
    glossary=library / ".course2notion" / "校对词表.json"
    config=json.loads(glossary.read_text(encoding="utf-8")) if glossary.is_file() else {}
    confirmed=config.get("confirmed",{}).get(fingerprint(ear,eye),{})
    ear,labels=relabel(ear,mode)
    sources={"讲义":handout,"语音":ear,"画面":eye}
    original=sources.copy()
    vocab=defaultdict(set)
    for name,material in sources.items():
        for word in set(_WORD.findall(material)):
            vocab[word.casefold()].add(name)
    preferred=defaultdict(set)
    for word in set(_WORD.findall(handout)):
        preferred[_fold(word)].add(word)
    log=[]
    for name,value in [("语音",ear),("画面",eye)]:
        other="画面" if name=="语音" else "语音"
        patterns=[]
        for rule in config.get("rules",[]):
            if rule["source"]==name and rule["raw"]:
                patterns.append((_pattern(rule["raw"]),rule))
        lines=value.split("\n")
        ts=""
        for i,line in enumerate(lines):
            if m:=_TIME.match(line):
                ts=m[1]
            if not ts or line.startswith("#"):
                continue
            seen=set()
            references=[]
            def change(m):
                before=m[0]
                if before in seen:
                    return before
                options=preferred.get(_fold(before),set())
                candidates={w for w in options if w.casefold()!=before.casefold() and other in vocab[w.casefold()]}
                if len(candidates)!=1 or before.casefold() in vocab and "讲义" in vocab[before.casefold()]:
                    return before
                seen.add(before)
                return note(before,next(iter(candidates)),["讲义",other],"",False)
            def note(raw,target,support,proof,accepted):
                state="已核对" if proof else "多源一致" if accepted else "待核实"
                log.append(dict(source=name,time=ts,raw=raw,target=target,evidence=support,
                                proof=proof,state=state))
                if state=="待核实":
                    return f"{raw}〔待核实，候选 {target}〕"
                references.append(f"〔{state}，原识别 {raw} → {target}〕")
                return target
            for rx,rule in patterns:
                if not rx.search(line):
                    continue
                target=rule["target"]
                proof=confirmed.get(f'{name}/{ts}/{rule["raw"]}',"")
                hits=[src for src in ("讲义",other) if _pattern(target).search(original[src])]
                context=any(s.casefold() in line.casefold() for s in rule.get("context",[]))
                if not proof and (not hits or not context):
                    continue
                line=rx.sub(lambda m: note(m[0],target,hits,proof,len(hits)==2),line)
            if not references and "原识别" not in line and "待核实，候选" not in line:
                line=_WORD.sub(change,line)
            lines[i]=line + (" "+" ".join(references) if references else "")
        sources[name]="\n".join(lines)
    return sources["语音"], sources["画面"], {"roles":labels,"corrections":log}
