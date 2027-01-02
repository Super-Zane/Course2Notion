"""Opt-in bilingual workflow. Keep paid calls, verification and local artifacts distinct."""
from array import array
from dataclasses import replace
import hashlib
import io
import math
from pathlib import Path
import re
import tempfile
import wave

from ear_transcriber import transcribe_ear
from lesson_review import relabel
from media_processor import _run_ffmpeg, probe_duration, process_audio_only
import page_ocr
from quality import (align_turns, excerpts, validate_ranges, verify_changes,
                     vocabulary, seconds)
from review_api import Session, ASR, VISION, EXPERT, fingerprint
from run_control import wait_if_paused
from utils import format_timestamp, save_json

RATE = 16000
REVISION = "de-zh-v1"


def credentials(settings):
    if settings.precision_key.strip():
        return settings.precision_key.strip()
    if settings.openai_base_url.rstrip("/") == "https://api.openai.com/v1":
        return settings.openai_api_key.strip()
    return ""


def record_success(settings, session):
    """Keep a local dated receipt only for an actual parsed response, never cache hits."""
    if not session.usage:
        return
    from utils import now_iso
    path = settings.work_dir/".openai-check.json"
    save_json(path, dict(tag=fingerprint(["C2N check",credentials(settings)]),at=now_iso()))
    path.chmod(0o600)


def verified_at(settings):
    import json
    key = credentials(settings)
    if key:
        try:
            receipt = json.loads((settings.work_dir/".openai-check.json").read_text())
            if receipt["tag"]==fingerprint(["C2N check",key]):
                return str(receipt["at"])[:16].replace("T"," ")
        except (ValueError, KeyError, OSError, TypeError):
            pass
    return ""


def validate(settings, speaker=False):
    issues = []
    if not credentials(settings):
        issues.append("OpenAI 中德精校需先填写专用 API Key")
    if speaker and not settings.assemblyai_api_key:
        issues.append("说话人对齐需 AssemblyAI Key，也可取消勾选")
    if not 0 < settings.review_limit <= 100:
        issues.append("请设置有效的单课预算（0–100 美元）")
    return issues


def as_wave(samples):
    b = io.BytesIO()
    with wave.open(b,"wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", ""))
        w.writeframes(samples.tobytes())
    return b.getvalue()


def audio_window(media, folder, start, duration):
    """Decode only one window at a time, cutting near a local energy minimum."""
    length = min(60, duration-start)
    path = folder/"clip.wav"
    _run_ffmpeg(["ffmpeg","-nostdin","-v","error","-xerror","-y","-threads","1","-ss",str(start),
                 "-i",str(media),"-t",str(length),"-map","0:a:0","-ac","1",
                 "-ar",str(RATE),"-c:a","pcm_s16le",str(path)],"精校音频")
    with wave.open(str(path),"rb") as f:
        samples = array("h",f.readframes(f.getnframes()))
    if not samples or len(samples) < RATE*(length-.35):
        raise ValueError("音轨缺失或长度不足，未发布")
    end = min(duration,start+60)
    if duration-end > 0:
        step = RATE//10
        cuts = range(54*RATE,len(samples)-step,step)
        cut = min(cuts,key=lambda k: sum(abs(x) for x in samples[k:k+step:8]))
        samples = samples[:cut+step//2]
        end = start+len(samples)/RATE
    silent = max(map(abs,samples), default=0) < 20
    return as_wave(samples), end, silent


def images_for(media, folder, cache, start, end, threshold):
    # Keep the input presentation timestamps, not an assumed frame interval.
    vf = (f"select='eq(n,0)+gte(t-prev_selected_t,14)+"
          f"gt(scene,{threshold})*gte(t-prev_selected_t,3)',"
          "scale='min(1600,iw)':-2")
    _run_ffmpeg(["ffmpeg","-nostdin","-v","error","-xerror","-y","-threads","1","-ss",str(start),
                 "-t",str(end-start),"-i",str(media),"-an","-vf",vf,
                 "-fps_mode","vfr","-enc_time_base","1:1000","-frame_pts","1",
                 "-q:v","3",str(folder/"frame-%08d.jpg")],"精校画面")
    files = sorted(folder.glob("frame-*.jpg"))
    if not files:
        raise ValueError("视频片段没有有效画面，未发布")
    if len(files)>8:
        files = [files[round(i*(len(files)-1)/7)] for i in range(8)]
    seen, frames = set(), []
    for path in files:
        wait_if_paused()
        time = start+int(path.stem[6:])/1000
        if not start <= time < end:
            continue
        blob = path.read_bytes()
        digest = hashlib.sha256(blob).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        hits = page_ocr.cached(cache, digest, lambda: page_ocr.image_ocr(blob))
        local = "\n".join(h["text"] for h in hits if h["score"]>=.82)
        frames.append(dict(image=blob,time=time,local=local))
    if not frames:
        raise ValueError("画面时间超出音频窗口，未发布")
    return frames


def speaker_reference(path, settings, cache, tmp, duration):
    """Additional provider only after explicit per-task opt-in."""
    target = cache / ("speakers-"+fingerprint(settings.assemblyai_speech_models)[:16]+".md")
    if not target.exists() or target.stat().st_size < 100:
        artifacts = process_audio_only(path,tmp,force=True)
        transcribe_ear(artifacts.audio_path,duration,target,replace(settings,
                       ear_provider="assemblyai", speaker_diarization=True,diarization_mode="course"),True)
    raw = target.read_text()
    refs = []
    pattern = r"(?m)^\[([\d:]+)\] \*\*【(?:[^】(]*\(([^)]+)\)|说话人 ([^ ·】]+)(?: · 待核实)?)】\*\*(.*)$"
    for t,known,unknown,line in re.findall(pattern,raw):
        refs.append((seconds(t),known or unknown,line.strip()))
    return raw, refs


def consensus(source,frames,first,second,sample,replay,stamp):
    from copy import deepcopy
    checked = deepcopy(first)
    checked["uncertain"] |= second["uncertain"]
    for i,frame in enumerate(checked["frames"]):
        other = second["frames"][i]
        frame["unclear"] |= other["unclear"] or frame["text"] != other["text"]
    accepted = [v for v in checked["changes"] if v in second["changes"]]
    disputed = len(accepted)!=len(checked["changes"]) or len(accepted)!=len(second["changes"])
    checked["changes"] = accepted
    if disputed:
        checked["uncertain"] = True
    values, edits, notes = verify_changes(source,frames,checked,sample,replay,stamp)
    if checked["uncertain"]:
        notes.append(stamp+" 交叉复核未达成一致，保留原文")
    return values, edits, notes


def run(media, kind, handout, settings, work, identity, speakers, progress):
    errors = validate(settings,speakers)
    if errors:
        raise ValueError("、".join(errors))
    duration = probe_duration(media)
    if not math.isfinite(duration) or duration<=0:
        raise ValueError("无法读取音视频时长")
    cache = work/"cache"
    tmp = work/"tmp"
    tmp.mkdir(parents=True,exist_ok=True)
    terms = vocabulary(handout)
    escalated = 0
    session = Session(credentials(settings), cache/"requests",settings.review_limit)
    windows, issues, edits, originals, corrected = [], [], [], [], []
    raw_board, board, details, reference = [], [], [], []
    raw_speakers = ""
    count_replay = 0
    unscored = 0
    try:
        if speakers:
            progress(0,"生成说话人时间参考")
            raw_speakers, reference = speaker_reference(media,settings,cache,tmp,duration)
            if not reference:
                issues.append("说话人参考缺少可对齐的发言，已保留片段起点")
        start = 0.
        while start<duration:
            wait_if_paused()
            stamp = format_timestamp(start,True)
            progress(start/duration,f"{stamp} 听写与画面校对")
            with tempfile.TemporaryDirectory(dir=tmp) as scratch:
                folder = Path(scratch)
                audio, end, silent = audio_window(media,folder,start,duration)
                frames = images_for(media,folder,cache/"frames",start,end,settings.scene_threshold) if kind=="video" else []
                heard = ({"text":"","weak":False,"scored":False} if silent else
                         session.hear(audio,end-start,vocabulary(handout," ".join(f["local"] for f in frames)) if frames else terms))
                source = heard["text"]
                if not silent and not heard["scored"]:
                    unscored += 1
                cue = source+"\n"+"\n".join(f["local"] for f in frames)
                sample = excerpts(handout,cue)
                response = session.compare(source,sample,frames)
                skeptical = bool(heard["weak"] or response["uncertain"] or not source or
                                  any(c["index"]==-1 and not c["intentional"] for c in response["changes"]))
                replay = ""
                if skeptical and not silent:
                    replay = session.hear(audio,end-start,[],blind=True)["text"]
                    count_replay += 1
                originals.append(f"{stamp} {source}" if source else stamp+" 〔静音或无文本〕")
                if not silent and not source:
                    if not replay:
                        raise ValueError(stamp+" 有音频但两次均无正文，未发布")
                    source = replay
                    issues.append(stamp+" 首次听写为空，已复听补入，待核实")
                if response["uncertain"]:
                    issues.append(stamp+" 语音和讲义可能不一致，保留原文")
                if not silent and (end-start)>35 and len(source)<12:
                    issues.append(stamp+" 该时段语音文字很少，可能含停顿或漏听")
                preceding = windows[-1]["text"] if windows else ""
                if len(source)>35 and source==preceding:
                    issues.append(stamp+" 相邻语音内容完全相同，检查重复")
                verified, changes, alerts = verify_changes(source,frames,response,sample,replay,stamp)
                if not silent and heard["weak"] and not any(c["index"]==-1 for c in changes) and replay!=source:
                    alerts.append(stamp+" 低置信度词在复听中有差异，保留原文")
                if response["uncertain"] or (alerts and response["changes"]):
                    # A second model can veto, never bypass local evidence or erase a student's error.
                    second = session.compare(source,sample,frames,model=EXPERT)
                    escalated += 1
                    verified, changes, notes = consensus(source,frames,response,second,sample,replay,stamp)
                    alerts.extend(notes)
                edits.extend(changes)
                issues.extend(alerts)
                for i,f in enumerate(frames):
                    tag = format_timestamp(f["time"], True)
                    record = response["frames"][i]
                    raw_board.append(tag+" "+record["text"])
                    value = verified[i].strip()
                    if record["unclear"] or (not value and f["local"]):
                        issues.append(tag+" 板书局部不清，需对照画面")
                        value = (value or f["local"])+" 〔待核实〕"
                    if value and value.strip()!="〔待核实〕":
                        board.append(tag+" "+" ".join(value.split()))
                rows = align_turns(start,end,verified[-1],reference) if reference else [(start,"",verified[-1])]
                if source:
                    if response["uncertain"] or alerts:
                        corrected.append(stamp+" 〔本段有待核实项，保留原识别供回查〕")
                    for when,label,text in rows:
                        speaker = f"**【说话人 {label}】**" if label else "【片段起点】"
                        corrected.append(f"{format_timestamp(when,True)} {speaker} {text}")
                    if reference and not rows[0][1]:
                        issues.append(stamp+" 发言边界不确定，未分配身份")
                windows.append(dict(start=start,end=end,text=verified[-1],silent=silent,
                                    frames=[f["time"] for f in frames]))
                details.append(dict(time=stamp,score_available=heard["scored"],weak=heard["weak"],
                                    replay=replay,local_ocr=[f["local"] for f in frames],review=response))
                start = end
        validate_ranges(windows,duration)
        if unscored:
            issues.append(f"{unscored} 段未返回词级置信度，仅核对内容与来源")
        wait_if_paused()
        if page_ocr.checksum(media)!=identity:
            raise ValueError("处理过程中媒体文件发生变化，未发布")
        spoken, roles = relabel("\n".join(corrected),"course")
        track = "# 中德课堂逐字稿\n\n> 未对齐的时间为片段起点，不推断身份。\n\n"+spoken
        visual = "# 课堂画面板书\n\n"+("\n\n".join(board) or ("仅音频" if kind=="audio" else "未识别到有效板书"))
        paths = [cache/"voice.md",cache/"board.md"]
        paths[0].write_text("\n".join(originals))
        paths[1].write_text("\n".join(raw_board))
        summary = dict(count=len(windows),frames=sum(len(w["frames"]) for w in windows),
                       issues=issues,replays=count_replay,usd=session.used,calls=session.calls,
                       escalated=escalated, cost_by_model=session.usage, reused=session.hits,asr=ASR,vision=VISION,rev=REVISION)
        return dict(duration=duration,paths=paths,tracks=[track,visual],summary=summary,
                    audit=dict(roles=roles,corrections=edits,verification=summary,
                               windows=windows,details=details,speaker_reference=raw_speakers))
    finally:
        session.client.close()
        record_success(settings,session)
