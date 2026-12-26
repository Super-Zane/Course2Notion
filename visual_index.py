"""Text-only visual evidence for local deliveries. No credentials or outbound calls here."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import zipfile

from PIL import Image, ImageChops, ImageDraw, ImageFilter
from pypdf import PdfReader
from pypdf.generic import ContentStream
from page_ocr import checksum
from quality import seconds
from run_control import TaskCancelled, wait_if_paused
from utils import save_json

REV = "figures-1"
STAMP = re.compile(r"^\[(\d{1,3}:\d\d(?::\d\d)?)\]")
CUE = "【图示】"


def raster(path, number):
    import Quartz as Q
    import objc
    from Foundation import NSURL
    with objc.autorelease_pool():
        doc = Q.PDFDocument.alloc().initWithURL_(NSURL.fileURLWithPath_(str(path.resolve())))
        page = doc.pageAtIndex_(number-1)
        pic = page.thumbnailOfSize_forBox_((1920,1920),1)
        return Image.open(io.BytesIO(bytes(pic.TIFFRepresentation()))).convert("RGB")


def classify(blob):
    """Vision classification labels are cues, never an asserted action or answer."""
    import Quartz as Q
    import objc
    from Foundation import NSData, NSBundle, NSDictionary
    with objc.autorelease_pool():
        if not NSBundle.bundleWithPath_("/System/Library/Frameworks/Vision.framework").load():
            raise ValueError("本机视觉框架不可用")
        data = NSData.dataWithBytes_length_(blob, len(blob))
        src = Q.CGImageSourceCreateWithData(data, None)
        cg = Q.CGImageSourceCreateImageAtIndex(src, 0, None)
        req = objc.lookUpClass("VNClassifyImageRequest").alloc().init()
        handler = objc.lookUpClass("VNImageRequestHandler").alloc().initWithCGImage_options_(cg, NSDictionary.dictionary())
        ok = handler.performRequests_error_([req], objc.NULL)
        if not (ok[0] if isinstance(ok,tuple) else ok):
            raise ValueError("本机图像分类不可用")
        return [str(t.identifier()) for t in (req.results() or [])[:5] if t.confidence() >= .28]


def objects(page):
    """Read painted image placements, not the unordered list of resource objects."""
    boxes = []
    crop = page.cropbox
    if page.rotation:
        return []
    def place(matrix):
        a,b,c,d,x,y = matrix
        xs = [(v-float(crop.left))/float(crop.width) for v in (x,x+a,x+c,x+a+c)]
        ys = [(float(crop.top)-v)/float(crop.height) for v in (y,y+b,y+d,y+b+d)]
        rect = tuple(round(c,5) for c in (max(0,min(xs)),max(0,min(ys)),min(1,max(xs)),min(1,max(ys))))
        if rect[2]-rect[0]>.012 and rect[3]-rect[1]>.012 and rect not in boxes:
            boxes.append(rect)
    identity=(1,0,0,1,0,0)
    def combine(local,parent):
        a,b,c,d,e,f=map(float,local)
        A,B,C,D,E,F=parent
        return (a*A+b*C,a*B+b*D,c*A+d*C,c*B+d*D,e*A+f*C+E,e*B+f*D+F)

    def walk(stream,resources,ctm,parents):
        objects=resources.get("/XObject", {})
        if hasattr(objects,"get_object"):
            objects=objects.get_object()
        stack=[]
        for args,op in stream.operations:
            if op==b"q":
                stack.append(ctm)
            elif op==b"Q" and stack:
                ctm=stack.pop()
            elif op==b"cm":
                ctm=combine(args,ctm)
            elif op==b"INLINE IMAGE":
                place(ctm)
            elif op==b"Do" and args[0] in objects:
                obj=objects[args[0]].get_object()
                if obj.get("/Subtype")=="/Image":
                    place(ctm)
                elif obj.get("/Subtype")=="/Form" and id(obj) not in parents and len(parents)<12:
                    nested=obj["/Resources"] if "/Resources" in obj else resources
                    walk(ContentStream(obj,page.pdf),nested,combine(obj.get("/Matrix",identity),ctm),
                         parents|{id(obj)})
    content=page.get_contents()
    if content is not None:
        walk(content,page["/Resources"],identity,set())
    return boxes


def order(rects):
    """Group uneven rows by overlapping vertical centers, then order left to right."""
    rows=[]
    for r in sorted(rects,key=lambda b:b[1]+b[3]):
        mid=(r[1]+r[3])/2
        # Staggered arrangements often lack a single shared baseline.
        if not rows or (mid>max(t[3] for t in rows[-1]) and
                        mid-sum(rows[-1][-1][1::2])/2>.12):
            rows.append([])
        rows[-1].append(r)
    result=[]
    for row in rows:
        items=sorted(row)
        # Offset columns can contain a high picture before its inset neighbour.
        for i in range(1,len(items)):
            prev,cur=items[i-1:i+1]
            if cur[1]+.24<prev[1] and cur[0]-prev[2]<.04:
                items[i-1:i+1]=[cur,prev]
        result.extend(items)
    return result


def regions(im, boxes):
    """Locate vector-only artwork between raster placements on sparse slides."""
    thumb=im.copy()
    thumb.thumbnail((720,720))
    w,h=thumb.size
    bg=thumb.resize((1,1),Image.Resampling.NEAREST).getpixel((0,0))
    colors=thumb.getcolors(w*h)
    if colors:
        bg=max(colors)[1]
    diff=ImageChops.difference(thumb, Image.new("RGB",(w,h),bg))
    mask=diff.convert("L").point(lambda p:255 if p>36 else 0)
    draw=ImageDraw.Draw(mask)
    for l,t,r,b in boxes:
        draw.rectangle((int(l*w)-2,int(t*h)-2,int(r*w)+2,int(b*h)+2),fill=0)
    # Group letters and disjoint elements, discard narrow page furniture.
    mask=mask.filter(ImageFilter.MaxFilter(9))
    def groups(proj):
        for m in re.finditer("1+","".join("1" if x else "0" for x in proj)):
            yield m.span()
    extra=[]
    for top,bottom in groups(mask.getprojection()[1]):
        if bottom-top < h*.09 or bottom<h*.14 or top>h*.84:
            continue
        strip=mask.crop((0,top,w,bottom))
        for left,right in groups(strip.getprojection()[0]):
            area=strip.crop((left,0,right,bottom)).getbbox()
            if not area:
                continue
            x,y,X,Y=area
            if X-x<w*.05 or Y-y<h*.085 or top+Y<h*.14 or top+y>h*.84:
                continue
            extra.append(((left+x)/w,(top+y)/h,(left+X)/w,(top+Y)/h))
    return order(boxes+extra)


def encode(im):
    im.thumbnail((1280,1280))
    f=io.BytesIO()
    im.convert("RGB").save(f,"JPEG",quality=89)
    return f.getvalue()


def in_rect(hit,rect):
    x,y,w,h=hit["box"]
    l,t,r,b=rect
    return l<=x+w/2<=r and t<=y+h/2<=b


def compact(s,n=140):
    return " ".join(s.split())[:n].replace("|","／")


def reference(track):
    rows=[]
    for line in track.splitlines():
        match=STAMP.match(line)
        if match:
            rows.append((match[1],compact(line[match.end():],400)))
        elif rows and line.strip():
            t,value=rows[-1]
            rows[-1]=(t,compact(value+" "+line,850))
    return rows


def anchor(text,tracks):
    """Only point to a unique lexical match. This does not prove a picture's meaning."""
    words=set(re.findall(r"[A-Za-zäöüÄÖÜß]{5,}|[\u4e00-\u9fff]{3,}",text.casefold()))
    result=[]
    for label,rows in tracks:
        hits=[t for t,s in rows if any(re.search(r"(?<![a-zäöüß])"+re.escape(w)+r"(?![a-zäöüß])",s.casefold()) for w in words)]
        if len(hits)==1:
            result.append(label+" "+hits[0])
    return " · ".join(result)


def scenes(ear,eye,duration):
    """Link each explicitly observed scene to the nearest recorded speech, without inventing timestamps."""
    speech=reference(ear)
    rows=[]
    seen=set()
    issues=[]
    current=""
    for line in eye.splitlines():
        m=STAMP.match(line)
        if m:
            current=m[1]
        if CUE not in line:
            continue
        for value in line.split(CUE)[1:]:
            text=compact(value,280)
            if not text or not current or (duration and seconds(current)>duration+1):
                issues.append("图示缺少有效时间或描述")
                continue
            if (current,text) in seen:
                continue
            seen.add((current,text))
            t=seconds(current)
            near=min(speech,key=lambda x:abs(seconds(x[0])-t),default=None)
            note=""
            if near and abs(seconds(near[0])-t)<=15:
                note=f" · 邻近语音 {near[0]} {compact(near[1],90)}"
            if "待核" in text or "模糊" in text:
                issues.append(f"[{current}] 图示有歧义")
            rows.append(f"- 画面 {current} · {text}{note}")
    return rows,issues


def pictures(path,item,issues):
    """Yield one group at a time, so a full lecture never resides in RAM."""
    if path.suffix.lower()==".pdf":
        pdf=PdfReader(path)
        for info in item.get("detail",[]):
            wait_if_paused()
            n=info["page"]
            sparse=info["native_chars"]<70 and info["ocr_chars"]<150
            if not info["images"] and not sparse:
                continue
            try:
                page=pdf.pages[n-1]
                boxes=objects(page)
                if not boxes and not sparse and not info["images"]:
                    continue
                im=raster(path,n)
                rects=regions(im,boxes) if sparse else order(boxes)
                if not rects and info["images"]:
                    rects=[(0.,0.,1.,1.)]
                if info["images"]<0 or (len(boxes)<info["images"]):
                    issues.append(f"{path.name} 第 {n} 页对象与可定位图数不一致")
                if len(rects)>80:
                    issues.append(f"{path.name} 第 {n} 页图形密集，仅索引整页")
                    rects=[(0.,0.,1.,1.)]
                if not rects:
                    continue
                batch=[]
                for i,rect in enumerate(rects,1):
                    l,t,r,b=rect
                    hits=[h for h in info.get("raw_ocr",[]) if in_rect(h,rect)]
                    crop=im.crop((int(l*im.width),int(t*im.height),round(r*im.width),round(b*im.height)))
                    batch.append(dict(id=f"P{n}-{i:02}",rect=list(rect),ocr=compact(" ".join(h["text"] for h in hits)),
                                      image=encode(crop)))
                yield batch
            except TaskCancelled:
                raise
            except Exception:
                issues.append(f"{path.name} 第 {n} 页图示无法定位，需核对原件")
    elif item.get("figures"):
        with zipfile.ZipFile(path) as archive:
            for i,fig in enumerate(item["figures"],1):
                wait_if_paused()
                try:
                    with Image.open(io.BytesIO(archive.read(fig["image"]))) as im:
                        blob=encode(im)
                    yield [dict(id=f"Fig-{i:02}",rect=[],ocr=compact(" ".join(
                        h["text"] for h in fig.get("raw_ocr",[]))),image=blob)]
                except TaskCancelled:
                    raise
                except Exception:
                    issues.append(f"{path.name} 插图 {i} 无法解码")


def local_labels(blob,cache):
    key=hashlib.sha256(blob).hexdigest()
    path=cache/(REV+"-"+key+".json")
    try:
        if path.is_file():
            value=json.loads(path.read_text())
            if isinstance(value,list) and all(isinstance(x,str) for x in value):
                return value
        value=classify(blob)
        save_json(path,value)
        return value
    except TaskCancelled:
        raise
    except Exception:
        return []


def index_documents(sources,records,tracks,cache,describe=None):
    issues=[]
    index=[]
    for no,(path,item) in enumerate(zip(sources,records,strict=True),1):
        if not item.get("detail") and not item.get("figures"):
            continue
        if checksum(path)!=item["sha256"]:
            raise ValueError("原件发生变化，停止图示处理")
        local=[]
        for batch in pictures(path,item,issues):
            for start in range(0,len(batch),6):
                wait_if_paused()
                chunk=batch[start:start+6]
                result=describe([x["image"] for x in chunk]) if describe else None
                if result is not None and (len(result)!=len(chunk) or
                        [x["index"] for x in result]!=list(range(len(chunk)))):
                    raise ValueError("图示缺号或重复，未发布")
                for j,record in enumerate(chunk):
                    wait_if_paused()
                    label=record["id"]
                    blob=record.pop("image")
                    words=record["ocr"]
                    parts=[]
                    if result:
                        note=compact(result[j]["description"],240)
                        if note:
                            parts.append("画面描述（AI） "+note)
                        if not note or result[j]["unclear"]:
                            issues.append(f"{path.name} {label} 图意待核实")
                            parts.append("图意待核实")
                    else:
                        tags=local_labels(blob,cache)
                        if tags:
                            parts.append("本机分类候选 "+", ".join(tags))
                    if words:
                        parts.append("可见文字 "+words)
                    if not parts:
                        parts.append("无可靠文字或分类，图意待核实")
                    if related:=anchor(words,tracks):
                        parts.append("同词线索 "+related)
                    if record["rect"]:
                        l,t,r,b=record["rect"]
                        parts.insert(0,f"中心位置 横{(l+r)*50:.0f}% 纵{(t+b)*50:.0f}%")
                    local.append(f"- {label} · "+" · ".join(parts))
        if local:
            if not describe:
                issues.append(f"{path.name} 共 {len(local)} 处图示，只有本机线索，图意待核实")
            index.extend([f"### 文件 {no} · {compact(path.name,220)} · {len(local)} 处",*local])
    return index,issues


def build(sources,records,texts,duration,cache,describe=None):
    tracks=[("录",reference(texts[1])),("板",reference(texts[2]))]
    lines,issues=index_documents(sources,records,tracks,cache,describe)
    cues,alerts=scenes(*texts[1:],duration)
    count=sum(l.startswith("- ") for l in lines)
    if cues:
        lines.extend(["### 带时间的画面",*cues])
    if not lines:
        return "",issues+alerts,0,0
    message=("## 图示索引\n\n"
             f"原件定位 {count} 处 · 画面记录 {len(cues)} 条。按文件和位置区分图号。只含文字。"
             "版面检测可能漏图或拆错，分类、同词与邻近语音仅是线索，不能作为确定答案。\n\n")
    return message+"\n".join(lines),issues+alerts,count,len(cues)
