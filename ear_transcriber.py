"""Stage 2A: Dedicated Ear (multilingual code-switching ASR via AssemblyAI / Deepgram)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx

from config import Settings
from utils import console, format_timestamp

ASSEMBLYAI_BASE = "https://api.assemblyai.com/v2"
DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"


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
        try:
            resp = client.request(method, url, **kwargs)
            if resp.status_code in (429, 500, 502, 503, 504):
                console.print(
                    f"[yellow]⚠️ ASR 请求返回 HTTP {resp.status_code} (第 {attempt}/{max_retries} 次)，{delay:.0f}s 后重试...[/yellow]"
                )
                time.sleep(delay)
                delay *= 2
                continue
            return resp
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            console.print(
                f"[yellow]⚠️ ASR 网络波动 ({exc}) (第 {attempt}/{max_retries} 次)，{delay:.0f}s 后重试...[/yellow]"
            )
            time.sleep(delay)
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
        console.print(
            f"[cyan]🎧 [AssemblyAI] 提交多语种听写任务:[/cyan] "
            f"speech_models={payload['speech_models']}, language_codes={payload['language_codes']}"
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
            time.sleep(poll_interval)
            poll_interval = min(10.0, poll_interval + 1.0)

        # 4. Fetch sentence-level timestamps
        sent_resp = _request_with_retry(
            client,
            "GET",
            f"{ASSEMBLYAI_BASE}/transcript/{transcript_id}/sentences",
            headers=headers,
        )
        lines: List[str] = []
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
        "# 专职耳朵：课堂音频逐字稿 (01_ear_transcript)",
        "",
        f"> ASR 引擎：AssemblyAI (`speech_models={settings.assemblyai_speech_models}`, `language_codes=['zh', 'de', 'en']`)",
        f"> 句段总数：{len(lines)}",
        "",
        "---",
        "",
    ]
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
        "# 专职耳朵：课堂音频逐字稿 (01_ear_transcript)",
        "",
        "> ASR 引擎：Deepgram (`model=nova-3`, `language=multi`, `smart_format=true`, `utterances=true`)",
        f"> 句段总数：{len(lines)}",
        "",
        "---",
        "",
    ]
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

    # Split audio into 20-minute chunks if file > 20 MB (OpenAI Whisper limit is 25 MB)
    seg_dir = audio_path.parent / "_ear_segs"
    seg_files: List[Tuple[Path, float]] = []
    if audio_path.stat().st_size > 20 * 1024 * 1024:
        seg_dir.mkdir(parents=True, exist_ok=True)
        seg_len = 1200.0  # 20 min
        offset = 0.0
        idx = 1
        while offset < total_duration - 0.5:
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
                data = {"model": model, "response_format": "verbose_json"}
                resp = _request_with_retry(
                    client, "POST", endpoint, headers=headers, files=files, data=data
                )
                if resp.status_code == 400 and "verbose_json" in resp.text:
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
                    lines.append(f"{format_timestamp(seg_offset, force_hours=force_hours)} {txt}")

    header = [
        "# 专职耳朵：课堂音频逐字稿 (01_ear_transcript)",
        "",
        f"> ASR 引擎：{prov.get('name')} (`{model}`, OpenAI 兼容协议)",
        f"> 句段总数：{len(lines)}",
        "",
        "---",
        "",
    ]
    md = "\n".join(header + lines).strip() + "\n"
    meta = {
        "provider": f"{prov.get('name')}:{model}",
        "sentence_count": len(lines),
        "char_count": len(md),
    }
    return md, meta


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
