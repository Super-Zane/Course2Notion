"""Multi-provider cloud LLM note synthesizer with parallel multi-model comparison."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List

import httpx
from google import genai
from google.genai import types

from config import Settings
from utils import sanitize_filename


@dataclass
class LLMTarget:
    id: str
    label: str
    provider: str  # gemini | openai | deepgram_none | deepseek | custom
    model: str
    configured: bool


def list_available_llm_targets(settings: Settings) -> List[Dict[str, Any]]:
    """Return selectable cloud LLM targets based on configured API keys."""
    targets: List[LLMTarget] = [
        LLMTarget(
            id="gemini:gemini-3.8-flash",
            label="Gemini 3.8 Flash（免费层推荐）",
            provider="gemini",
            model="gemini-3.8-flash",
            configured=bool(settings.gemini_api_key),
        ),
        LLMTarget(
            id="gemini:gemini-3.5-flash-lite",
            label="Gemini 3.5 Flash-Lite（极速免费）",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            configured=bool(settings.gemini_api_key),
        ),
        LLMTarget(
            id="deepseek:deepseek-chat",
            label="DeepSeek V3 (deepseek-chat)",
            provider="deepseek",
            model="deepseek-chat",
            configured=bool(settings.deepseek_api_key),
        ),
        LLMTarget(
            id="deepseek:deepseek-reasoner",
            label="DeepSeek R1 (deepseek-reasoner)",
            provider="deepseek",
            model="deepseek-reasoner",
            configured=bool(settings.deepseek_api_key),
        ),
        LLMTarget(
            id="openai:" + (settings.openai_model or "gpt-4.1"),
            label=f"OpenAI ({settings.openai_model or 'gpt-4.1'})",
            provider="openai",
            model=settings.openai_model or "gpt-4.1",
            configured=bool(settings.openai_api_key),
        ),
    ]
    if settings.custom_llm_base_url or settings.custom_llm_api_key or settings.custom_llm_model:
        custom_model = settings.custom_llm_model or "custom-model"
        targets.append(
            LLMTarget(
                id=f"custom:{custom_model}",
                label=f"自定义兼容 API ({custom_model})",
                provider="custom",
                model=custom_model,
                configured=bool(settings.custom_llm_base_url and settings.custom_llm_api_key),
            )
        )
    else:
        targets.append(
            LLMTarget(
                id="custom:custom-model",
                label="自定义 OpenAI 兼容 API（OpenRouter / Qwen / Kimi / Claude）",
                provider="custom",
                model="custom-model",
                configured=False,
            )
        )

    return [
        {
            "id": t.id,
            "label": t.label,
            "provider": t.provider,
            "model": t.model,
            "configured": t.configured,
        }
        for t in targets
    ]


def _call_gemini(prompt_text: str, merged_text: str, model: str, api_key: str) -> str:
    if not api_key:
        raise ValueError("未配置 GEMINI_API_KEY")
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
    endpoint = base_url.rstrip("/") + "/chat/completions"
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
                "content": f"请严格按照上述要求，根据以下三源原始材料输出完整的 Notion 德语 B1 精讲复习笔记：\n\n{merged_text}",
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
    content = (choices[0].get("message", {}).get("content") or "").strip()
    if not content:
        raise RuntimeError(f"{model} 返回空文本")
    return content


def synthesize_note_single(
    target_id: str,
    out_dir: Path,
    settings: Settings,
) -> Dict[str, Any]:
    """Generate a Notion-ready study note using a single cloud LLM target."""
    prompt_path = out_dir / "03_chatgpt_prompt.md"
    merged_path = out_dir / "04_merged_pack.md"
    if not merged_path.exists():
        raise FileNotFoundError(f"未找到合并材料包: {merged_path}")

    prompt_text = (
        prompt_path.read_text(encoding="utf-8")
        if prompt_path.exists()
        else "请将以下德语 B1 课堂材料整理为结构化 Notion 复习笔记。"
    )
    merged_text = merged_path.read_text(encoding="utf-8")

    provider, _, model = target_id.partition(":")
    if not model:
        raise ValueError(f"无效的模型标识: {target_id}")

    if provider == "gemini":
        note_md = _call_gemini(prompt_text, merged_text, model, settings.gemini_api_key)
    elif provider == "deepseek":
        note_md = _call_openai_compat(
            prompt_text,
            merged_text,
            model,
            settings.deepseek_api_key,
            "https://api.deepseek.com/v1",
        )
    elif provider == "openai":
        note_md = _call_openai_compat(
            prompt_text,
            merged_text,
            model,
            settings.openai_api_key,
            settings.openai_base_url or "https://api.openai.com/v1",
        )
    elif provider == "custom":
        note_md = _call_openai_compat(
            prompt_text,
            merged_text,
            settings.custom_llm_model or model,
            settings.custom_llm_api_key,
            settings.custom_llm_base_url,
        )
    else:
        raise ValueError(f"不支持的模型提供商: {provider}")

    safe_tag = sanitize_filename(f"{provider}_{model}").replace(" ", "_")
    note_path = out_dir / f"05_notion_note_{safe_tag}.md"
    note_path.write_text(note_md + "\n", encoding="utf-8")

    return {
        "ok": True,
        "target_id": target_id,
        "provider": provider,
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
) -> List[Dict[str, Any]]:
    """Run 1 or multiple cloud LLMs in parallel for single generation or side-by-side comparison."""
    if not target_ids:
        raise ValueError("请至少选择一个生成笔记的模型")

    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(4, len(target_ids))) as pool:
        future_map = {
            pool.submit(synthesize_note_single, tid, out_dir, settings): tid
            for tid in target_ids
        }
        for fut in as_completed(future_map):
            tid = future_map[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                results.append(
                    {
                        "ok": False,
                        "target_id": tid,
                        "error": str(exc),
                    }
                )

    # Preserve requested order
    order_idx = {tid: i for i, tid in enumerate(target_ids)}
    results.sort(key=lambda r: order_idx.get(r["target_id"], 99))
    return results
