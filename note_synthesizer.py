"""Multi-provider cloud LLM note synthesizer (OpenAI-compat, Anthropic Claude, Google Gemini)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List

import httpx
from google import genai
from google.genai import types

from config import Settings
import output_names as outnames
from providers import get_provider_by_id, load_providers
from utils import sanitize_filename


def list_available_llm_targets(settings: Settings) -> List[Dict[str, Any]]:
    """Return all selectable note-generation models from configured universal providers."""
    targets: List[Dict[str, Any]] = []
    seen = set()

    for prov in load_providers(settings):
        if not prov.get("enabled", True):
            continue
        if "note" not in (prov.get("roles") or []):
            continue
        configured = bool(prov.get("api_key"))
        pid = prov["id"]
        pname = prov.get("name") or pid
        proto = prov.get("protocol", "openai")
        for model in prov.get("models") or []:
            tid = f"prov:{pid}:{model}"
            if tid in seen:
                continue
            seen.add(tid)
            targets.append(
                {
                    "id": tid,
                    "label": f"[{pname}] {model}",
                    "provider_name": pname,
                    "protocol": proto,
                    "model": model,
                    "configured": configured,
                }
            )

    # Always include built-in Gemini fallback if GEMINI_API_KEY exists and no Gemini provider was listed
    if settings.gemini_api_key and not any(t["protocol"] == "gemini" for t in targets):
        for model in settings.gemini_eye_models[:2]:
            tid = f"gemini:{model}"
            targets.append(
                {
                    "id": tid,
                    "label": f"[Gemini 默认] {model}",
                    "provider_name": "Gemini",
                    "protocol": "gemini",
                    "model": model,
                    "configured": True,
                }
            )

    return targets


def _call_gemini(prompt_text: str, merged_text: str, model: str, api_key: str) -> str:
    if not api_key:
        raise ValueError("未配置 Gemini API Key")
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=240_000),
    )
    full_input = f"{prompt_text}\n\n---\n\n以下是本课完整三源原始材料：\n\n{merged_text}"
    resp = client.models.generate_content(
        model=model,
        contents=full_input,
        config=types.GenerateContentConfig(temperature=0.25),
    )
    text = (resp.text or "").strip()
    if not text:
        raise RuntimeError(f"Gemini ({model}) 返回空内容")
    return text


def _call_openai_compat(
    prompt_text: str,
    merged_text: str,
    model: str,
    api_key: str,
    base_url: str,
) -> str:
    if not api_key:
        raise ValueError(f"未配置 {model} 对应的 API Key")
    endpoint = (base_url or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "temperature": 0.25,
        "messages": [
            {"role": "system", "content": prompt_text},
            {
                "role": "user",
                "content": f"请严格按照上述要求，根据以下三源原始材料输出完整的结构化 Notion 复习笔记：\n\n{merged_text}",
            },
        ],
    }
    with httpx.Client(timeout=httpx.Timeout(240.0)) as client:
        resp = client.post(endpoint, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"{model} 未返回任何 choices")
    if choices[0].get("finish_reason") in ("length", "content_filter"):
        raise RuntimeError(f"{model} 输出不完整，未保存为最终笔记")
    content = (choices[0].get("message", {}).get("content") or "").strip()
    if not content:
        raise RuntimeError(f"{model} 返回空文本")
    return content


def _call_anthropic_claude(
    prompt_text: str,
    merged_text: str,
    model: str,
    api_key: str,
    base_url: str,
) -> str:
    if not api_key:
        raise ValueError(f"未配置 Claude ({model}) API Key")
    endpoint = (base_url or "https://api.anthropic.com/v1").rstrip("/") + "/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    payload = {
        "model": model,
        "max_tokens": 8192,
        "temperature": 0.25,
        "system": prompt_text,
        "messages": [
            {
                "role": "user",
                "content": f"请严格按照系统要求，根据以下三源原始材料输出完整的结构化 Notion 复习笔记：\n\n{merged_text}",
            }
        ],
    }
    with httpx.Client(timeout=httpx.Timeout(240.0)) as client:
        resp = client.post(endpoint, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"Claude HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
    blocks = data.get("content") or []
    text = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
    if not text:
        raise RuntimeError(f"Claude ({model}) 返回空内容")
    return text


def synthesize_note_single(
    target_id: str,
    out_dir: Path,
    settings: Settings,
    skill_id: str | None = None,
) -> Dict[str, Any]:
    """Generate a Notion-ready study note using any configured provider (OpenAI / Claude / Gemini) and chosen Skill."""
    prompt_file = outnames.prompt_path(out_dir)
    merged_file = outnames.merged_path(out_dir)
    if not merged_file.exists():
        raise FileNotFoundError(f"未找到全部合并版: {merged_file}")

    prompt_text = ""
    if out_dir.is_file():
        from exporter import render_request
        info = outnames.load_output_status(out_dir)
        prompt_text = render_request(skill_id or info.get("skill_id"), info.get("lesson_name") or out_dir.stem, info.get("stats", {}))
    elif skill_id:
        from skills import get_skill_by_id

        sk = get_skill_by_id(skill_id)
        if sk and sk.get("content"):
            prompt_text = outnames.localize_prompt_text(
                sk["content"].replace("{{SPLIT_NOTICE}}", "").replace("{{LESSON_NAME}}", out_dir.name)
            )
    if not prompt_text:
        prompt_text = (
            prompt_file.read_text(encoding="utf-8")
            if prompt_file.exists()
            else "请将以下课堂材料整理为结构化 Notion 复习笔记。"
        )
    merged_text = merged_file.read_text(encoding="utf-8")

    if out_dir.is_file():
        from exporter import MATERIALS
        before, sep, after = merged_text.partition(MATERIALS)
        if sep:
            merged_text = f"课程名称 {out_dir.stem}\n{after}"

    provider_label = "Cloud LLM"
    model = ""

    if target_id.startswith("prov:"):
        # Format: prov:<provider_id>:<model_name>
        rest = target_id[len("prov:") :]
        pid, _, model = rest.partition(":")
        prov = get_provider_by_id(pid, settings)
        if not prov:
            raise ValueError(f"未找到服务商配置: {pid}")
        provider_label = prov.get("name") or pid
        proto = prov.get("protocol", "openai")
        api_key = prov.get("api_key", "")
        base_url = prov.get("base_url", "")

        if proto == "gemini":
            note_md = _call_gemini(prompt_text, merged_text, model, api_key)
        elif proto == "anthropic":
            note_md = _call_anthropic_claude(prompt_text, merged_text, model, api_key, base_url)
        elif proto == "openai":
            note_md = _call_openai_compat(prompt_text, merged_text, model, api_key, base_url)
        else:
            raise ValueError(f"不支持的协议: {proto}")
    elif target_id.startswith("gemini:"):
        model = target_id[len("gemini:") :]
        provider_label = "Gemini"
        note_md = _call_gemini(prompt_text, merged_text, model, settings.gemini_api_key)
    else:
        raise ValueError(f"无效的模型标识: {target_id}")

    safe_tag = sanitize_filename(f"{provider_label}_{model}").replace(" ", "_")
    folder = outnames.status_path(out_dir).parent if out_dir.is_file() else out_dir
    folder.mkdir(parents=True, exist_ok=True)
    number = 1
    while True:
        suffix = "" if number == 1 else f" ({number})"
        note_path = folder / f"{outnames.AI_NOTE_PREFIX}{safe_tag}{suffix}.md"
        try:
            with note_path.open("x", encoding="utf-8") as f:
                f.write(note_md + "\n")
            break
        except FileExistsError:
            number += 1

    return {
        "ok": True,
        "target_id": target_id,
        "provider": provider_label,
        "model": model,
        "path": str(note_path),
        "name": note_path.name,
        "chars": len(note_md),
        "content": note_md,
    }


def synthesize_notes_multi(
    target_ids: List[str],
    out_dir: Path,
    settings: Settings,
    skill_id: str | None = None,
) -> List[Dict[str, Any]]:
    if not target_ids:
        raise ValueError("请至少选择一个生成笔记的模型")

    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(4, len(target_ids))) as pool:
        future_map = {
            pool.submit(synthesize_note_single, tid, out_dir, settings, skill_id): tid
            for tid in target_ids
        }
        for fut in as_completed(future_map):
            tid = future_map[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                results.append({"ok": False, "target_id": tid, "error": str(exc)})

    order_idx = {tid: i for i, tid in enumerate(target_ids)}
    results.sort(key=lambda r: order_idx.get(r["target_id"], 99))
    return results
