"""Audit sparse transcript intervals against local audio, without cloud calls."""
import re
import subprocess
from pathlib import Path

from run_control import wait_if_paused
from utils import format_timestamp

MARK = re.compile(r"(?m)^\[(\d{1,3}:\d\d(?::\d\d)?)\]")


def activity(media, start, end):
    """Return non-quiet seconds. Sound alone cannot establish the presence of speech."""
    if not media or not Path(media).is_file():
        return None
    duration = end-start
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-threads', '1',
           '-ss', str(start), '-t', str(duration), '-i', str(media), '-vn',
           '-map', '0:a:0', '-af', 'aformat=channel_layouts=mono,silencedetect=n=-38dB:d=0.45',
           '-progress', 'pipe:1', '-f', 'null', '-']
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=True)
        decoded = re.findall(r'(?m)^out_time_us=(\d+)', proc.stdout)
        if not decoded or int(decoded[-1]) / 1e6 < duration - 1:
            return None
        silence = sum(float(x) for x in re.findall(r'silence_duration: ([0-9.]+)', proc.stderr))
        return round(max(0, duration-silence), 1)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def intervals(text, duration, media=None):
    """Group duplicate timestamps before comparing written coverage and non-quiet time."""
    blocks = {}
    marks = list(MARK.finditer(text))
    for i, mark in enumerate(marks):
        at = 0
        for n in mark[1].split(':'):
            at = at*60+int(n)
        body = text[mark.end():marks[i+1].start() if i+1<len(marks) else len(text)]
        body = re.sub(r'【[^】]*】|〔[^〕]*〕|(?m:^[>#][^\n]*$)|[\W_]', '', body)
        blocks[at] = blocks.get(at,0) + len(body)
    if not blocks:
        return []
    times = sorted({0, *blocks, duration})
    rows = []
    for start,end in zip(times,times[1:]):
        length = end-start
        if length <= 120:
            continue
        wait_if_paused()
        count = blocks.get(start,0)
        busy = activity(media,start,end)
        # A timestamp is not a speech boundary. Never declare coverage just from length.
        if count >= max(180, 1.2*length):
            verdict = "长发言"
        elif busy is not None and busy <= 0.5:
            verdict = "近静音" if count < 8 else "音文不符"
        elif busy is not None and busy < length*.16 and count >= max(8, busy*.65):
            verdict = "以停顿为主"
        else:
            verdict = "需复听"
        rows.append(dict(start=start, end=end, chars=count, active=busy, state=verdict,
                         flag=verdict in ("需复听","音文不符")))
    return rows


def interval_line(item):
    span = '–'.join(format_timestamp(item[k],True) for k in ('start','end'))
    signal = "音轨未测" if item['active'] is None else f"非静音 {item['active']:g} 秒"
    return f"{span} {item['state']} · {item['chars']} 字 · {signal}"
