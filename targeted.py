"""Read existing C2N deliveries. Recheck bounded excerpts without overwriting originals."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import re
import tempfile

from coverage_check import intervals, interval_line
from lesson_review import relabel
from media_processor import probe_duration
import output_names as names
from page_ocr import checksum
import precision
from quality import vocabulary, seconds, excerpts, verify_changes, terms_in
from review_api import ASR, EXPERT, VISION, Session, fingerprint
from utils import format_timestamp, save_json
from visual_index import raster, encode

# Extra conservative per-request holds, not actual charges. No retries on ambiguous failures.
HOLDS = {ASR:.01, VISION:.05, EXPERT:.16}
REVIEW = "增量复核"


def safe_child(parent, name):
    here = parent/name
    if here.is_symlink() or not here.resolve().is_relative_to(parent.resolve()):
        raise ValueError("档案路径异常")
    return here


def destination(doc):
    return safe_child(names.status_path(doc).parent, REVIEW)


def results(doc):
    """Only expose artifacts still tied to this exact delivery."""
    try:
        root = destination(doc)
        latest = safe_child(root,"latest.json")
        if not latest.is_file():
            return {}
        meta = json.loads(latest.read_text())
        if meta['original'] != checksum(doc) or not re.fullmatch('[0-9a-f]{64}',meta['id']):
            return {}
        folder = safe_child(root,meta['id'])
        files = [safe_child(folder,n) for n in ('复核报告.md',doc.name)]
        if [checksum(p) for p in files]!=meta['digests']:
            return {}
        return dict(report=str(files[0]),enriched=str(files[1]),summary=meta['summary'])
    except (OSError,ValueError,KeyError,TypeError):
        return {}


@dataclass
class Course:
    path: Path
    uid: str
    sha: str
    media: Path
    duration: float
    records: dict
    handout: str
    ear: str
    board: str
    video: bool

    @classmethod
    def load(cls,root,path):
        path = Path(path)
        uid = names.delivery_id(path)
        if not uid or path.name.startswith(".") or root.resolve()!=path.parent.resolve():
            raise ValueError("请选当前课程库中的合并稿")
        store = safe_child(safe_child(root,names.INTERNAL_DIR),uid)
        info = json.loads(safe_child(store,names.TASK_INFO).read_text())
        if info.get('delivery_id')!=uid:
            raise ValueError("课程标识不匹配")
        src = safe_child(store,'原始识别')
        rec = json.loads(safe_child(src,'核对记录.json').read_text())
        for f in rec['files']:
            orig = safe_child(store,f['archive'])
            if not orig.resolve().is_relative_to((store/'原件').resolve()) or checksum(orig)!=f['sha256']:
                raise ValueError("讲义原件与清单不一致")
        body = path.read_text()
        handout = body.split('<!-- c2n-materials -->')[-1].split('## 材料二')[0]
        return cls(path,uid,checksum(path),Path(info.get('source_video') or ''),
                   float(info.get('total_duration') or 0),rec,handout,
                   safe_child(src,'语音.md').read_text(),safe_child(src,'画面.md').read_text(),
                   info.get('media_kind')=='video')

    def pages(self):
        for f in self.records['files']:
            if f.get('page_source')!='PDF':
                continue
            for n in dict.fromkeys(f['review_pages']):
                if type(n)!=int or not 1<=n<=f['pages']:
                    raise ValueError("讲义页码异常")
                yield f,n

    def audio_ready(self):
        if not math.isfinite(self.duration) or self.duration<0:
            raise ValueError("课程时长异常")
        if not self.duration or not self.media.is_file():
            return False
        if self.media.is_symlink() or not self.media.is_absolute():
            raise ValueError("需核对原音视频路径")
        if abs(probe_duration(self.media)-self.duration)>1.0:
            raise ValueError("原音视频时长发生变化，请核实后重试")
        return True


def pick_clips(course, rows):
    """Choose flagged windows first. Use one bilingual control for a clean transcript."""
    if not course.duration:
        return []
    candidates = [(seconds(c["time"]), "原有词汇疑点") for c in course.records['corrections']
                  if c['state']=='待核实' and c.get('time')]
    candidates.extend((r['start'],"音文覆盖疑点") for r in rows if r['flag'])
    if not candidates:
        bilingual = [(len(set(terms_in(line))),seconds(t)) for t,line in
                     re.findall(r'(?m)^\[([\d:]+)\](.*)',course.ear)
                     if re.search('[\u4e00-\u9fff]',line) and terms_in(line)]
        if bilingual:
            candidates = [(max(bilingual)[1],"中德混讲抽查")]
    selected = []
    for start,reason in candidates:
        if start>=course.duration-1 or any(abs(start-t)<45 for t,_ in selected):
            continue
        selected.append((start,reason))
    return selected


@contextmanager
def locked(folder):
    folder.mkdir(parents=True,mode=0o700,exist_ok=True)
    with safe_child(folder,'review.lock').open('a') as handle:
        try:
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("另一个复核正在进行，请勿重复提交") from None
        yield


def read_cost(path, key):
    value = json.loads(path.read_text())[key] if path.exists() else 0
    if not isinstance(value,(float,int)) or not math.isfinite(value) or value<0:
        raise ValueError("复核预算记录异常")
    return value


class Budget:
    """Durable one-way reservation before each send. No refunds, including after a timeout."""
    def __init__(self,folder,ids,cap):
        if not math.isfinite(cap) or not 0<cap<=100:
            raise ValueError("复核总预算应大于 0 且不超过 100 美元")
        self.path = safe_child(folder,fingerprint(sorted(ids))+'.json')
        self.limit = cap
        self.held = read_cost(self.path,"held")

    def reserve(self,model,estimate):
        if not math.isfinite(estimate) or estimate<0:
            raise ValueError("请求估算异常")
        amount = round(self.held+max(HOLDS[model],estimate),8)
        if amount>self.limit:
            raise RuntimeError("已达到这组课的累计预算，复核暂停。完成的请求已缓存。")
        save_json(self.path,dict(held=amount))
        self.held = amount


def nearby(track, start, end):
    return "\n".join(line for t,line in re.findall(r'(?m)^\[([\d:]+)\](.*)',track)
                     if start<=seconds(t)<end)[:2000]


def clean(s):
    # Model text is evidence, never active Markdown, an attachment or a command.
    return " ".join(s.replace('<','＜').replace('>','＞').replace('](',']（').split())


def supported_variants(old, heard, handout, board, prior):
    """Report differences, never rewrite learners' speech or silently pick a name."""
    from difflib import SequenceMatcher
    words = re.compile(r"[a-zA-ZÄÖÜäöüßẞ]{2,}")
    a,b = words.findall(old),words.findall(heard)
    page,screen = set(words.findall(handout)),set(words.findall(board))
    pairs = [(c["raw"],c["target"]) for c in prior if c.get("state")=="待核实"]
    matcher = SequenceMatcher(None,[w.lower() for w in a],[w.lower() for w in b],autojunk=False)
    for action,i,j,k,l in matcher.get_opcodes():
        if (action=="replace" and j-i==l-k==1 and i and k and j<len(a) and l<len(b)
                and a[i-1].lower()==b[k-1].lower() and a[j].lower()==b[l].lower()):
            pairs.append((a[i],b[k]))
    return [(x,y) for x,y in dict.fromkeys(pairs)
            if x.lower()!=y.lower() and len(y)>=4 and a.count(x)==1 and y in b
            and x not in b and y in page and y in screen and x not in page and x not in screen][:5]


def clip_check(course, session, tmp, start, reason):
    end = min(course.duration,start+45)
    stamp = format_timestamp(start,True)
    old = nearby(course.ear,start,end)
    board = nearby(course.board,max(0,start-30),end)
    with tempfile.TemporaryDirectory(dir=tmp) as scratch:
        path = Path(scratch)
        audio,_,silent = precision.audio_window(course.media,path,start,end)
        if silent:
            return f"{stamp} 本段音量过低，未发出请求。", True
        frames = []
        if course.video:
            frames = precision.images_for(course.media,path,tmp/'frames',start,end,.025)
            if len(frames)>2:
                frames = [frames[0],frames[-1]]
        context = old+'\n'+board+'\n'+'\n'.join(f['local'] for f in frames)
        terms = vocabulary(course.handout,context)
        heard = session.hear(audio,end-start,terms)
        if not heard["text"]:
            raise ValueError("复听无正文，未发布")
        transcript = heard["text"]
        sample = excerpts(course.handout,transcript+"\n"+context)
        reply = session.compare(transcript,sample,frames)
        # Cached ASR is an independent reference. Do not pay for a third transcript.
        values, changes, alerts = verify_changes(transcript,frames,reply,sample,old,stamp)
        conflict = reply['uncertain'] or any(f['unclear'] for f in reply['frames']) or bool(alerts)
        if conflict:
            second = session.compare(transcript,sample,frames,model=EXPERT)
            values, changes, notes = precision.consensus(transcript,frames,reply,second,sample,old,stamp)
            alerts.extend(notes)
        suspect = conflict or heard['weak'] or not old
        heading = f"### {stamp}–{format_timestamp(end,True)} · {reason}"
        labels = ["- 原转录（按发言起点截取）　"+clean(old)[:580],
                  "- 复听　"+clean(values[-1])]
        for i,f in enumerate(frames):
            if values[i].strip():
                labels.append("- "+format_timestamp(f["time"],True)+" 画面　"+clean(values[i]))
        for c in changes:
            labels.append("- 交叉核对　"+clean(c['raw'])+" → "+clean(c['target']))
        visible = board+" "+" ".join(f["text"] for f in reply["frames"])
        prior = [c for c in course.records["corrections"] if c.get("time") and
                 start<=seconds(c["time"])<end]
        for raw,new in supported_variants(old,transcript,course.handout,visible,prior):
            labels.insert(0,f"- 识别差异 · 原稿 {clean(raw)}，复听、讲义与画面均出现 {clean(new)}。仅作候选，未改原话。")
        if suspect:
            labels.append("- 待核实 · 可能存在识别分歧，沿用旧稿。")
        return "\n".join([heading,"",*labels]),suspect


def page_check(course,session,record,n,allow_expert=True):
    path = safe_child(names.status_path(course.path).parent,record['archive'])
    if checksum(path)!=record["sha256"]:
        raise ValueError("PDF 已变化，停止复核")
    image = encode(raster(path,n))
    result = session.describe([image],page=True)[0]
    baseline = next(p for p in record['detail'] if p['page']==n)
    old = " ".join(t['text'] for t in baseline.get('raw_ocr',[]))
    # Lexical overlap is only a disagreement signal, never a correctness score.
    words = {x.lower() for x in terms_in(old)}
    new = {x.lower() for x in terms_in(result['description'])}
    contested = result['unclear'] or (len(words)>8 and len(words & new)<len(words)*.2)
    lines = [f"### {record['name']} · 第 {n} 页","",
             f"- 本机文字层 {baseline['native_chars']} 字 · OCR {baseline['ocr_chars']} 字",
             "- 图文转述　"+clean(result['description'])]
    if contested and allow_expert:
        extra = session.describe([image],model=EXPERT,page=True)[0]
        lines.extend(["- 独立复核　"+clean(extra['description']),"- 待核实 · 图文有歧义，保留原页依据。"])
    elif contested:
        lines.append("- 待核实 · 已到本课四页深度复核上限，保留原页依据。")
    return "\n".join(lines),contested



def publish(course, lines, summary, details, online):
    """Immutable supplement + complete sendable copy. The original remains authoritative."""
    if checksum(course.path)!=course.sha:
        raise ValueError("原稿发生变化，已停止发布")
    base = destination(course.path)
    base.mkdir(mode=0o700,exist_ok=True)
    note = "\n\n".join(lines).strip()+"\n"
    identifier = fingerprint([course.sha, note, details, summary])
    target = safe_child(base,identifier)
    with tempfile.TemporaryDirectory(dir=base) as td:
        draft = Path(td)/"review"
        draft.mkdir(mode=0o700)
        report = draft/'复核报告.md'
        if course.path.name==report.name:
            raise ValueError("请更改课程文件名后重试")
        report.write_text("# "+course.path.stem+" · "+summary+"\n\n"+note)
        original = course.path.read_text()
        if checksum(course.path)!=course.sha:
            raise ValueError("复核时原稿有更改")
        # Preserve all original characters, timestamps and the delivery ID.
        enhanced = draft/course.path.name
        enhanced.write_text(original+"\n\n---\n\n## 补充核验 · 保留课堂原话\n\n"+note)
        save_json(draft/'核验.json',details)
        hashes = [checksum(report),checksum(enhanced)]
        if not target.exists():
            draft.rename(target)
        if [checksum(target/p.name) for p in (report,enhanced)]!=hashes:
            raise ValueError("已有复核稿被修改，不覆盖")
    meta = dict(id=identifier,original=course.sha,digests=hashes,summary=summary,online=online)
    # Local-only runs cannot hide or replace an existing cloud result.
    latest = base/'latest.json'
    if not online and latest.exists() and json.loads(latest.read_text()).get("online"):
        save_json(base/'local.json',meta)
    else:
        save_json(latest,meta)
    return target/'复核报告.md'


def review_one(course, session, progress):
    ready = course.audio_ready()
    report = []
    rows = intervals(course.ear,course.duration,course.media if ready else None)
    _,roles = relabel(course.ear,'course')
    report.append("### 说话人 · 本课教学线索推断\n\n"+
                  (" · ".join(roles.values()) or "身份待核实，保留原编号"))
    flags = [interval_line(r) for r in rows if r["flag"]]
    if not ready and course.duration:
        flags.append("原音视频不在原位置，只能检查存档文本及讲义。")
    if rows:
        report.append("### 长间隔 · 非静音不等于语音，抽查不能证明无遗漏\n\n"+
                      "\n".join("- "+interval_line(r) for r in rows))
    selected = pick_clips(course,rows) if ready else []
    pages = list(course.pages())
    clips_done = pages_done = 0
    if session:
        for start,reason in selected[:3]:
            progress(f"{course.path.stem} · 复听 {format_timestamp(start,True)}")
            text,unclear = clip_check(course,session,session.cache,start,reason)
            report.append(text)
            clips_done+=1
            if unclear:
                flags.append(format_timestamp(start,True)+" 复听仍有疑点")
        disputes = 0
        for i,(f,n) in enumerate(pages):
            progress(f"{course.path.stem} · 讲义复核 {i+1}/{len(pages)}")
            text,unclear = page_check(course,session,f,n,disputes<4)
            disputes += int(unclear)
            report.append(text)
            pages_done+=1
            if unclear:
                flags.append(f"{f['name']} 第 {n} 页仍有疑点")
    if len(selected)>clips_done:
        flags.append(f"{len(selected)-clips_done} 个时间段未做云端抽查")
    if len(pages)>pages_done:
        flags.append(f"{len(pages)-pages_done} 个讲义页未做云端复核")
    if not roles or any('待核实' in r for r in roles.values()):
        flags.append("部分说话人身份待核实")
    flags = list(dict.fromkeys(flags))
    summary = f"{'OpenAI' if session else '本机'}复核 · {clips_done} 段 · {pages_done} 页 · {len(flags)} 项提醒"
    scope = "仅附补充证据。旧稿及其核验提示原样保留。未抽查的图文及说话人身份不视为已确认。"
    variants = [line for item in report for line in item.splitlines() if line.startswith("- 识别差异")]
    if variants:
        scope += "\n\n"+"\n".join(variants)
    if flags:
        scope += "\n\n"+"\n".join("- "+f for f in flags)
    details = dict(original=course.sha,intervals=rows,roles=roles,clips=clips_done,pages=pages_done,
                   flags=flags,online=bool(session))
    path = publish(course,[scope,*report],summary,details,bool(session))
    return dict(name=course.path.stem,summary=summary,report=str(path),**details)


def run_batch(settings, paths, cap, online=False, progress=lambda text:None, cancelled=lambda:False):
    if not paths or len(paths)>20:
        raise ValueError("每批请选择 1–20 节课")
    root = settings.output_dir
    if any(Path(p).parent.resolve()!=root.resolve() for p in paths):
        raise ValueError("请选当前课程库中的合并稿")
    ids = [names.delivery_id(Path(p)) for p in paths]
    if not all(ids) or len(ids)!=len(set(ids)):
        raise ValueError("课程标识无效或重复")
    key = precision.credentials(settings)
    if online and not key:
        raise ValueError("请在设置中填写 OpenAI 专用 API Key")
    base = safe_child(safe_child(root,names.INTERNAL_DIR),'复核用量')
    def stop():
        if cancelled():
            raise RuntimeError("已停止，现有缓存可复用")
    with locked(base):
        budget = Budget(base,ids,cap)
        result = dict(courses=[],calls=0,hits=0,usd=0,held=budget.held,limit=cap,models={})
        for path in paths:
            stop()
            course = Course.load(root,path)
            progress(course.path.stem+" · 核对本机缓存")
            session = None
            if online:
                cache = settings.work_dir/'.review52'/course.uid
                ledger = safe_child(base,course.uid+'.json')
                limit = settings.review_limit
                single = Budget(base,[course.uid,"single"],limit)
                def reserve(model,estimate):
                    charge = max(HOLDS[model],estimate)
                    if single.held+charge>limit+1e-9:
                        raise RuntimeError("单课保留额度不足，已暂停并保留缓存")
                    budget.reserve(model,estimate)
                    single.reserve(model,estimate)
                session = Session(key,cache,limit,ledger=ledger,guard=reserve)
                session.on_step = stop
            try:
                entry = review_one(course,session,progress)
                if session:
                    result['calls'] += session.calls
                    result['hits'] += session.hits
                    delta = round(session.used-session.initial,8)
                    entry.update(usd=delta,cumulative=session.used,models=session.usage,
                                 calls=session.calls,hits=session.hits)
                    result['usd'] = round(result['usd']+delta,8)
                    for model,total in session.usage.items():
                        result['models'][model] = round(result['models'].get(model,0)+total,8)
                    result['held'] = budget.held
                result['courses'].append(entry)
            finally:
                if session:
                    session.client.close()
                    precision.record_success(settings,session)
        return result
