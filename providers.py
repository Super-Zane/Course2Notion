"""Universal Cloud API Provider Manager (OpenAI-compatible, Anthropic Claude, Google Gemini)."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from config import Settings, USER_CONFIG_DIR

PROVIDERS_FILE = USER_CONFIG_DIR / "providers.json"

PROTOCOL_PRESETS: Dict[str, Dict[str, Any]] = {
    "openai": {
        "label": "OpenAI 兼容协议",
        "default_base_url": "https://api.openai.com/v1",
        "default_models": ["gpt-4.1", "gpt-4o", "gpt-4o-mini"],
        "default_roles": ["note", "eye"],
    },
    "anthropic": {
        "label": "Anthropic Claude 协议",
        "default_base_url": "https://api.anthropic.com/v1",
        "default_models": ["claude-sonnet-4-20250514", "claude-3-7-sonnet-20250219"],
        "default_roles": ["note", "eye"],
    },
    "gemini": {
        "label": "Google Gemini 原生协议",
        "default_base_url": "",
        "default_models": ["gemini-3.8-flash", "gemini-3.5-flash-lite"],
        "default_roles": ["note", "eye"],
    },
}


def _normalize_models(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(m).strip() for m in raw if str(m).strip()]
    if isinstance(raw, str):
        return [m.strip() for m in raw.replace("\n", ",").split(",") if m.strip()]
    return []


def _seed_from_settings(settings: Settings) -> List[Dict[str, Any]]:
    """Migrate any existing .env keys into providers.json on first v4 run."""
    seeded: List[Dict[str, Any]] = []
    if settings.gemini_api_key:
        seeded.append(
            {
                "id": "prov_gemini_default",
                "name": "Google Gemini（免费层）",
                "protocol": "gemini",
                "base_url": "",
                "api_key": settings.gemini_api_key,
                "models": list(settings.gemini_eye_models or ["gemini-3.8-flash", "gemini-3.5-flash-lite"]),
                "roles": ["note", "eye"],
                "enabled": True,
            }
        )
    if settings.deepseek_api_key:
        seeded.append(
            {
                "id": "prov_deepseek_default",
                "name": "DeepSeek 官方",
                "protocol": "openai",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": settings.deepseek_api_key,
                "models": ["deepseek-chat", "deepseek-reasoner"],
                "roles": ["note"],
                "enabled": True,
            }
        )
    if settings.openai_api_key:
        seeded.append(
            {
                "id": "prov_openai_default",
                "name": "OpenAI",
                "protocol": "openai",
                "base_url": settings.openai_base_url or "https://api.openai.com/v1",
                "api_key": settings.openai_api_key,
                "models": [settings.openai_model or "gpt-4.1", "gpt-4o", "whisper-1"],
                "roles": ["note", "eye", "ear"],
                "enabled": True,
            }
        )
    if settings.custom_llm_base_url and settings.custom_llm_api_key:
        seeded.append(
            {
                "id": "prov_custom_default",
                "name": "自定义兼容服务商",
                "protocol": "openai",
                "base_url": settings.custom_llm_base_url,
                "api_key": settings.custom_llm_api_key,
                "models": [settings.custom_llm_model or "custom-model"],
                "roles": ["note", "eye"],
                "enabled": True,
            }
        )
    return seeded


def load_providers(settings: Optional[Settings] = None) -> List[Dict[str, Any]]:
    """Load custom providers from ~/.config/course2notion-b1/providers.json."""
    if not PROVIDERS_FILE.exists():
        if settings is None:
            settings = Settings.load()
        seeded = _seed_from_settings(settings)
        if seeded:
            save_providers(seeded)
        return seeded

    try:
        data = json.loads(PROVIDERS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return []


def save_providers(providers: List[Dict[str, Any]]) -> Path:
    PROVIDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROVIDERS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(providers, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PROVIDERS_FILE)
    try:
        os.chmod(PROVIDERS_FILE, 0o600)
    except OSError:
        pass
    return PROVIDERS_FILE


def upsert_provider(entry: Dict[str, Any], settings: Optional[Settings] = None) -> List[Dict[str, Any]]:
    providers = load_providers(settings)
    pid = str(entry.get("id") or "").strip() or f"prov_{uuid.uuid4().hex[:8]}"
    protocol = str(entry.get("protocol") or "openai").strip().lower()
    if protocol not in ("openai", "anthropic", "gemini"):
        protocol = "openai"

    preset = PROTOCOL_PRESETS[protocol]
    normalized = {
        "id": pid,
        "name": str(entry.get("name") or preset["label"]).strip(),
        "protocol": protocol,
        "base_url": str(entry.get("base_url") if entry.get("base_url") is not None else preset["default_base_url"]).strip(),
        "api_key": str(entry.get("api_key") or "").strip(),
        "models": _normalize_models(entry.get("models")) or list(preset["default_models"]),
        "roles": [r for r in (entry.get("roles") or preset["default_roles"]) if r in ("ear", "eye", "note")],
        "enabled": bool(entry.get("enabled", True)),
    }

    updated = False
    for i, p in enumerate(providers):
        if p.get("id") == pid:
            providers[i] = normalized
            updated = True
            break
    if not updated:
        providers.append(normalized)

    save_providers(providers)
    return providers


def delete_provider(provider_id: str, settings: Optional[Settings] = None) -> List[Dict[str, Any]]:
    providers = [p for p in load_providers(settings) if p.get("id") != provider_id]
    save_providers(providers)
    return providers


def get_provider_by_id(provider_id: str, settings: Optional[Settings] = None) -> Optional[Dict[str, Any]]:
    for p in load_providers(settings):
        if p.get("id") == provider_id:
            return p
    return None


def fetch_remote_models(protocol: str, base_url: str, api_key: str) -> List[str]:
    """Query a provider's /models endpoint to discover available models automatically."""
    if not api_key:
        raise ValueError("请先填写 API Key")
    protocol = protocol.strip().lower()

    if protocol == "openai":
        endpoint = (base_url.strip() or "https://api.openai.com/v1").rstrip("/") + "/models"
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(endpoint, headers={"Authorization": f"Bearer {api_key}"})
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
        models = [m.get("id") for m in (data.get("data") or []) if m.get("id")]
        return sorted(set(models))

    if protocol == "anthropic":
        endpoint = (base_url.strip() or "https://api.anthropic.com/v1").rstrip("/") + "/models"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(endpoint, headers=headers)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
        models = [m.get("id") for m in (data.get("data") or []) if m.get("id")]
        return sorted(set(models))

    if protocol == "gemini":
        from google import genai

        client = genai.Client(api_key=api_key)
        names: List[str] = []
        for m in client.models.list():
            name = getattr(m, "name", "") or ""
            if name.startswith("models/"):
                name = name[len("models/") :]
            if name and "gemini" in name:
                names.append(name)
        return sorted(set(names))

    raise ValueError(f"不支持的协议类型: {protocol}")
