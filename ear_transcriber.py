"""Stage 2A: Dedicated Ear (multilingual code-switching ASR via AssemblyAI / Deepgram)."""

from __future__ import annotations

import time
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx

from config import Settings
from run_control import interruptible_sleep, wait_if_paused
from utils import console, format_timestamp

ASSEMBLYAI_BASE = "https://api.assemblyai.com/v2"
DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"


def _infer_speaker_roles(
    utterances: List[Tuple[str, float, str]],
    mode: str = "course",
) -> Tuple[Dict[str, str], str]:
    """
    Assign human-friendly speaker tags based on scenario mode:
      - 'course'    : 【老师 (A)】 / 【我 / 学生 (B)】 / 【说话人 C】
      - 'meeting'   : 【主讲 / 主持人 (A)】 / 【参会者 B】 / 【参会者 C】
      - 'interview' : 【受访者 / 嘉宾 (A)】 / 【主持人 / 提问者 (B)】 / 【嘉宾 C】
      - 'generic'   : 【说话人 A】 / 【说话人 B】 / 【说话人 C】 (neutral, zero role assumption)
    """
    char_counts: Dict[str, int] = {}
    calls_teacher: Dict[str, int] = {}
    question_counts: Dict[str, int] = {}
    for spk, _, text in utterances:
        char_counts[spk] = char_counts.get(spk, 0) + len(text)
        if "老师" in text:
            calls_teacher[spk] = calls_teacher.get(spk, 0) + text.count("老师")
        question_counts[spk] = question_counts.get(spk, 0) + text.count("?") + text.count("？")

    if not char_counts:
        return {}, ""

    ranked = sorted(char_counts.keys(), key=lambda s: char_counts[s], reverse=True)
    total_chars = max(1, sum(char_counts.values()))
    role_map: Dict[str, str] = {}
    mode = (mode or "course").strip().lower()

    if mode == "generic":
        for s in ranked:
            role_map[s] = f"【说话人 {s}】"
    elif mode == "meeting":
        role_map[ranked[0]] = f"【主讲 / 主持人 ({ranked[0]})】"
        for s in ranked[1:]:
            role_map[s] = f"【参会者 {s}】"
    elif mode == "interview":
        if len(ranked) == 1:
            role_map[ranked[0]] = f"【主讲人 ({ranked[0]})】"
        else:
            s_top, s_sec = ranked[0], ranked[1]
            # Guest typically speaks more; interviewer asks more questions
            if question_counts.get(s_top, 0) > question_counts.get(s_sec, 0) * 2 and char_counts[s_top] < char_counts[s_sec] * 1.4:
                host_id, guest_id = s_top, s_sec
            else:
                guest_id, host_id = s_top, s_sec
            role_map[guest_id] = f"【受访者 / 嘉宾 ({guest_id})】"
            role_map[host_id] = f"【主持人 / 提问者 ({host_id})】"
            for s in ranked[2:]:
                role_map[s] = f"【嘉宾 {s}】"
    else:  # course (default)
        if len(ranked) == 1:
            s0 = ranked[0]
            role_map[s0] = f"【老师 / 主讲 ({s0})】"
        else:
            s_top, s_sec = ranked[0], ranked[1]
            if calls_teacher.get(s_top, 0) >= 3 and calls_teacher.get(s_top, 0) > calls_teacher.get(s_sec, 0) * 2:
                teacher_id, student_id = s_sec, s_top
            else:
                teacher_id, student_id = s_top, s_sec

            role_map[teacher_id] = f"【老师 ({teacher_id})】"
            role_map[student_id] = f"【我 / 学生 ({student_id})】"
            for other in ranked[2:]:
                role_map[other] = f"【说话人 {other}】"

    summary_parts = [
        f"{role_map[s]} 占比 {char_counts[s] * 100.0 / total_chars:.1f}% ({char_counts[s]:,} 字)"
        for s in ranked
    ]
    summary = " | ".join(summary_parts)
    return role_map, summary


def _iter_file_chunks(path: Path, chunk_size: int = 5 * 1024 * 1024):
    with path.open("rb") as f:
        while True:
            data = f.read(chunk_size)
            if not data:
                break
            yield data


def _request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    max_retries: int = 4,
    **kwargs: Any,
) -> httpx.Response:
    delay = 3.0
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        wait_if_paused()
        try:
            resp = client.request(method, url, **kwargs)
            if resp.status_code in (429, 500, 502, 503, 504):
                console.print(
                    f"[yellow]⚠️ ASR 请求返回 HTTP {resp.status_code} (第 {attempt}/{max_retries} 次)，{delay:.0f}s 后重试...[/yellow]"
                )
                interruptible_sleep(delay)
                delay *= 2
                continue
            return resp
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            console.print(
                f"[yellow]⚠️ ASR 网络波动 ({exc}) (第 {attempt}/{max_retries} 次)，{delay:.0f}s 后重试...[/yellow]"
            )
            interruptible_sleep(delay)
            delay *= 2
    if last_exc:
        raise last_exc
    raise RuntimeError(f"ASR 请求多次重试失败: {method} {url}")


def _transcribe_assemblyai(
    audio_path: Path,
    total_duration: float,
    settings: Settings,
) -> Tuple[str, Dict[str, Any]]:
    if not settings.assemblyai_api_key:
        raise ValueError("缺少 ASSEMBLYAI_API_KEY，请在 .env 中填写。")

    headers = {"authorization": settings.assemblyai_api_key}
    force_hours = total_duration >= 3600

    with httpx.Client(timeout=httpx.Timeout(120.0, write=300.0)) as client:
        # 1. Stream-upload audio
        console.print(f"[cyan]🎧 [AssemblyAI] 正在上传音轨:[/cyan] {audio_path.name}")
        upload_resp = _request_with_retry(
            client,
            "POST",
            f"{ASSEMBLYAI_BASE}/upload",
            headers={**headers, "content-type": "application/octet-stream"},
            content=_iter_file_chunks(audio_path),
        )
        if upload_resp.status_code >= 400:
            raise RuntimeError(
                f"AssemblyAI 上传失败 (HTTP {upload_resp.status_code}): {upload_resp.text}"
            )
        upload_url = upload_resp.json()["upload_url"]

        # 2. Submit transcription job
        # CRITICAL: Do NOT pass language_detection, language_code, or prompt alongside
        # speech_models + language_codes (AssemblyAI rejects mutually exclusive params with 400).
        payload: Dict[str, Any] = {
            "audio_url": upload_url,
            "speech_models": settings.assemblyai_speech_models,
            "language_codes": ["zh", "de", "en"],
            "disfluencies": False,
        }
        if settings.speaker_diarization:
            payload["speaker_labels"] = True
        console.print(
            f"[cyan]🎧 [AssemblyAI] 提交多语种听写任务:[/cyan] "
            f"speech_models={payload['speech_models']}, language_codes={payload['language_codes']}, "
            f"speaker_labels={payload.get('speaker_labels', False)}"
        )
        job_resp = _request_with_retry(
            client,
            "POST",
            f"{ASSEMBLYAI_BASE}/transcript",
            headers={**headers, "content-type": "application/json"},
            json=payload,
        )
        if job_resp.status_code >= 400:
            raise RuntimeError(
                f"AssemblyAI 提交任务失败 (HTTP {job_resp.status_code}): {job_resp.text}"
            )
        transcript_id = job_resp.json()["id"]
        console.print(f"[dim]🎧 [AssemblyAI] 任务 ID: {transcript_id}，等待云端听写完成...[/dim]")

        # 3. Poll until completed
        poll_url = f"{ASSEMBLYAI_BASE}/transcript/{transcript_id}"
        poll_interval = 4.0
        result_json: Dict[str, Any] = {}
        while True:
            wait_if_paused()
            poll_resp = _request_with_retry(client, "GET", poll_url, headers=headers)
            if poll_resp.status_code >= 400:
                raise RuntimeError(
                    f"AssemblyAI 轮询失败 (HTTP {poll_resp.status_code}): {poll_resp.text}"
                )
            result_json = poll_resp.json()
            status = result_json.get("status")
            if status == "completed":
                break
            if status == "error":
                raise RuntimeError(
                    f"AssemblyAI 转录报错: {result_json.get('error', 'unknown error')}"
                )
            interruptible_sleep(poll_interval)
            poll_interval = min(10.0, poll_interval + 1.0)

        # 4. Prefer speaker-diarized utterances when speaker_labels is enabled
        lines: List[str] = []
        speaker_summary = ""
        raw_utterances = result_json.get("utterances") or []
        if settings.speaker_diarization and raw_utterances:
            parsed_utts: List[Tuple[str, float, str]] = []
            for utt in raw_utterances:
                text = (utt.get("text") or "").strip()
                if not text:
                    continue
                spk = str(utt.get("speaker") or "A")
                start_sec = float(utt.get("start", 0)) / 1000.0
                parsed_utts.append((spk, start_sec, text))
            role_map, speaker_summary = _infer_speaker_roles(parsed_utts, mode=settings.diarization_mode)
            for spk, start_sec, text in parsed_utts:
                ts = format_timestamp(start_sec, force_hours=force_hours)
                tag = role_map.get(spk, f"【说话人 {spk}】")
                lines.append(f"{ts} **{tag}** {text}")

        # Fallback to sentence-level timestamps when diarization disabled or unavailable
        if not lines:
            sent_resp = _request_with_retry(
                client,
                "GET",
                f"{ASSEMBLYAI_BASE}/transcript/{transcript_id}/sentences",
                headers=headers,
            )
            if sent_resp.status_code == 200:
                sentences = sent_resp.json().get("sentences") or []
                for sent in sentences:
                    text = (sent.get("text") or "").strip()
                    if not text:
                        continue
                    start_sec = float(sent.get("start", 0)) / 1000.0
                    ts = format_timestamp(start_sec, force_hours=force_hours)
                    lines.append(f"{ts} {text}")

        # Fallback if /sentences returned nothing
        if not lines:
            words = result_json.get("words") or []
            if words:
                buf: List[str] = []
                seg_start = float(words[0].get("start", 0)) / 1000.0
                for w in words:
                    token = (w.get("text") or "").strip()
                    if not token:
                        continue
                    buf.append(token)
                    if token.endswith((".", "?", "!", "。", "？", "！")) or len(buf) >= 24:
                        ts = format_timestamp(seg_start, force_hours=force_hours)
                        lines.append(f"{ts} {' '.join(buf)}")
                        buf = []
                        seg_start = float(w.get("end", 0)) / 1000.0
                if buf:
                    ts = format_timestamp(seg_start, force_hours=force_hours)
                    lines.append(f"{ts} {' '.join(buf)}")
            else:
                raw_text = (result_json.get("text") or "").strip()
                if raw_text:
                    lines.append(f"{format_timestamp(0, force_hours=force_hours)} {raw_text}")

    header = [
        "# 课堂录音逐字稿（中德英混说，按时间记录）",
        "",
        f"> ASR 引擎：AssemblyAI (`speech_models={settings.assemblyai_speech_models}`, `language_codes=['zh', 'de', 'en']`, `speaker_labels={settings.speaker_diarization}`)",
        f"> 句段总数：{len(lines)}",
    ]
    if speaker_summary:
        header.append(f"> 说话人自动区分（模式：`{settings.diarization_mode}`）：{speaker_summary}")
    header.extend(["", "---", ""])
    md = "\n".join(header + lines).strip() + "\n"
    meta = {
        "provider": "assemblyai",
        "transcript_id": transcript_id,
        "speech_models": settings.assemblyai_speech_models,
        "sentence_count": len(lines),
        "char_count": len(md),
    }
    return md, meta


def _transcribe_deepgram(
    audio_path: Path,
    total_duration: float,
    settings: Settings,
) -> Tuple[str, Dict[str, Any]]:
    if not settings.deepgram_api_key:
        raise ValueError("缺少 DEEPGRAM_API_KEY，请在 .env 中填写。")

    force_hours = total_duration >= 3600
    params = {
        "model": "nova-3",
        "language": "multi",
        "smart_format": "true",
        "utterances": "true",
        "diarize": "true" if settings.speaker_diarization else "false",
    }
    headers = {
        "Authorization": f"Token {settings.deepgram_api_key}",
        "Content-Type": "audio/mpeg",
    }

    console.print(f"[cyan]🎧 [Deepgram Nova-3] 正在上传并听写音轨:[/cyan] {audio_path.name}")
    with httpx.Client(timeout=httpx.Timeout(300.0, write=300.0)) as client:
        resp = _request_with_retry(
            client,
            "POST",
            DEEPGRAM_URL,
            params=params,
            headers=headers,
            content=_iter_file_chunks(audio_path),
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Deepgram 转录失败 (HTTP {resp.status_code}): {resp.text}"
            )
        data = resp.json()

    results = data.get("results", {})
    utterances = results.get("utterances") or []
    lines: List[str] = []
    speaker_summary = ""
    if settings.speaker_diarization and utterances and any("speaker" in u for u in utterances):
        parsed_utts: List[Tuple[str, float, str]] = []
        for utt in utterances:
            text = (utt.get("transcript") or "").strip()
            if not text:
                continue
            spk = str(utt.get("speaker", 0))
            start_sec = float(utt.get("start", 0.0))
            parsed_utts.append((spk, start_sec, text))
        role_map, speaker_summary = _infer_speaker_roles(parsed_utts, mode=settings.diarization_mode)
        for spk, start_sec, text in parsed_utts:
            ts = format_timestamp(start_sec, force_hours=force_hours)
            tag = role_map.get(spk, f"【说话人 {spk}】")
            lines.append(f"{ts} **{tag}** {text}")
    else:
        for utt in utterances:
            text = (utt.get("transcript") or "").strip()
            if not text:
                continue
            start_sec = float(utt.get("start", 0.0))
            ts = format_timestamp(start_sec, force_hours=force_hours)
            lines.append(f"{ts} {text}")

    if not lines:
        channels = results.get("channels") or []
        if channels:
            alts = channels[0].get("alternatives") or []
            if alts:
                transcript = (alts[0].get("transcript") or "").strip()
                if transcript:
                    lines.append(f"{format_timestamp(0, force_hours=force_hours)} {transcript}")

    header = [
        "# 课堂录音逐字稿（中德英混说，按时间记录）",
        "",
        f"> ASR 引擎：Deepgram (`model=nova-3`, `language=multi`, `smart_format=true`, `utterances=true`, `diarize={settings.speaker_diarization}`)",
        f"> 句段总数：{len(lines)}",
    ]
    if speaker_summary:
        header.append(f"> 说话人自动区分（模式：`{settings.diarization_mode}`）：{speaker_summary}")
    header.extend(["", "---", ""])
    md = "\n".join(header + lines).strip() + "\n"
    meta = {
        "provider": "deepgram",
        "model": "nova-3",
        "sentence_count": len(lines),
        "char_count": len(md),
    }
    return md, meta


def _transcribe_openai_compat_provider(
    audio_path: Path,
    total_duration: float,
    provider_spec: str,
    settings: Settings,
) -> Tuple[str, Dict[str, Any]]:
    """Transcribe audio via any OpenAI-compatible /audio/transcriptions provider (auto-chunks >20MB)."""
    import subprocess
    from providers import get_provider_by_id

    rest = provider_spec[len("prov:") :]
    pid, _, model = rest.partition(":")
    prov = get_provider_by_id(pid, settings)
    if not prov:
        raise ValueError(f"未找到自定义耳朵服务商: {pid}")
    api_key = prov.get("api_key", "")
    if not api_key:
        raise ValueError(f"服务商 {prov.get('name')} 未配置 API Key")
    base_url = (prov.get("base_url") or "https://api.openai.com/v1").rstrip("/")
    endpoint = f"{base_url}/audio/transcriptions"
    force_hours = total_duration >= 3600

    # JSON-only file transcription has no segment timestamps. Keep a coarse
    # position for replay without suggesting speaker labels or word timings.
    json_only = model == "gpt-transcribe"
    seg_len = 300.0 if json_only else 1200.0
    seg_dir = audio_path.parent / "_ear_segs"
    seg_files: List[Tuple[Path, float]] = []
    if audio_path.stat().st_size > 20 * 1024 * 1024 or (json_only and total_duration > seg_len):
        seg_dir.mkdir(parents=True, exist_ok=True)
        offset = 0.0
        idx = 1
        while offset < total_duration - 0.5:
            wait_if_paused()
            out_seg = seg_dir / f"seg_{idx:02d}.mp3"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-ss", f"{offset:.2f}", "-i", str(audio_path),
                    "-t", f"{seg_len:.2f}", "-c", "copy", str(out_seg),
                ],
                check=True,
            )
            seg_files.append((out_seg, offset))
            offset += seg_len
            idx += 1
    else:
        seg_files.append((audio_path, 0.0))

    lines: List[str] = []
    headers = {"Authorization": f"Bearer {api_key}"}

    with httpx.Client(timeout=httpx.Timeout(240.0)) as client:
        for seg_path, seg_offset in seg_files:
            console.print(
                f"[cyan]🎧 [{prov.get('name')}/{model}] 正在听写音频分段:[/cyan] {seg_path.name}"
            )
            with seg_path.open("rb") as f:
                files = {"file": (seg_path.name, f, "audio/mpeg")}
                data = {"model": model, "response_format": "json" if json_only else "verbose_json"}
                resp = _request_with_retry(
                    client, "POST", endpoint, headers=headers, files=files, data=data
                )
                if not json_only and resp.status_code == 400 and "verbose_json" in resp.text:
                    f.seek(0)
                    resp = _request_with_retry(
                        client,
                        "POST",
                        endpoint,
                        headers=headers,
                        files={"file": (seg_path.name, f, "audio/mpeg")},
                        data={"model": model, "response_format": "json"},
                    )
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenAI 兼容 ASR 失败 (HTTP {resp.status_code}): {resp.text[:400]}")
            res_json = resp.json()
            segments = res_json.get("segments") or []
            if segments:
                for seg in segments:
                    txt = (seg.get("text") or "").strip()
                    if not txt:
                        continue
                    ts = format_timestamp(seg_offset + float(seg.get("start", 0.0)), force_hours=force_hours)
                    lines.append(f"{ts} {txt}")
            else:
                txt = (res_json.get("text") or "").strip()
                if txt:
                    stamp = format_timestamp(seg_offset, force_hours=force_hours)
                    lines.append(f"{stamp} 【片段起点】{txt}")
                elif json_only:
                    lines.append(f"{format_timestamp(seg_offset, force_hours=force_hours)} 【片段起点】本段未识别出文字，待回听。")

    header = [
        "# 课堂录音逐字稿（中德英混说，按时间记录）",
        "",
        f"> ASR 引擎：{prov.get('name')} (`{model}`, OpenAI 兼容协议)",
        f"> 句段总数：{len(lines)}",
        "",
        "---",
        "",
    ]
    if json_only:
        header[0] = "# 课堂录音逐字稿"
        header[3] = f"> 片段共 {len(lines)} 个。时间只表示片段起点，未区分说话人。"
    md = "\n".join(header + lines).strip() + "\n"
    meta = {
        "provider": f"{prov.get('name')}:{model}",
        "sentence_count": len(lines),
        "char_count": len(md),
    }
    return md, meta


def transcript_cache(cache_dir: Path, provider: str) -> Path:
    """Keep opt-in OpenAI transcripts separate from legacy speaker-labelled ASR."""
    if provider.startswith("prov:") and provider.endswith(":gpt-transcribe"):
        tag = hashlib.sha256(provider.encode()).hexdigest()[:12]
        return cache_dir / f"ear_gpt_transcribe_{tag}.md"
    return cache_dir / "01_ear_transcript.md"


def transcribe_ear(
    audio_path: Path,
    total_duration: float,
    output_md_path: Path,
    settings: Settings,
    force: bool = False,
) -> Dict[str, Any]:
    """Run Dedicated Ear transcription with caching."""
    output_md_path.parent.mkdir(parents=True, exist_ok=True)
    if output_md_path.exists() and output_md_path.stat().st_size > 100 and not force:
        console.print(f"[dim]♻️ 复用已缓存耳朵逐字稿: {output_md_path.name}[/dim]")
        text = output_md_path.read_text(encoding="utf-8")
        return {
            "provider": settings.ear_provider,
            "cached": True,
            "char_count": len(text),
        }

    ep = settings.ear_provider
    if ep.lower() == "assemblyai":
        md, meta = _transcribe_assemblyai(audio_path, total_duration, settings)
    elif ep.lower() == "deepgram":
        md, meta = _transcribe_deepgram(audio_path, total_duration, settings)
    elif ep.startswith("prov:"):
        md, meta = _transcribe_openai_compat_provider(audio_path, total_duration, ep, settings)
    else:
        raise ValueError(f"不支持的 EAR_PROVIDER: {settings.ear_provider}")

    output_md_path.write_text(md, encoding="utf-8")
    console.print(
        f"[green]✅ 专职耳朵听写完成 ({meta['provider']}):[/green] "
        f"{meta['sentence_count']} 条句段，共 {meta['char_count']} 字"
    )
    return meta
