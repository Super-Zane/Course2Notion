"""Configuration loader & saver for course2notion-b1 (supports both dev repo and standalone .app)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

from dotenv import dotenv_values, load_dotenv

BASE_DIR = Path(__file__).resolve().parent
USER_CONFIG_DIR = Path.home() / ".config" / "course2notion-b1"
USER_ENV_PATH = USER_CONFIG_DIR / ".env"


def is_standalone_bundle() -> bool:
    """Return True when running inside a packaged macOS .app/Contents/Resources/app bundle."""
    return ".app/Contents/Resources" in str(BASE_DIR)


def resolve_env_path() -> Path:
    """Prefer local .env in dev mode; use ~/.config/course2notion-b1/.env in standalone .app mode."""
    local_env = BASE_DIR / ".env"
    if not is_standalone_bundle() and local_env.exists():
        return local_env
    if USER_ENV_PATH.exists():
        return USER_ENV_PATH
    return USER_ENV_PATH if is_standalone_bundle() else local_env


def _parse_csv(value: str | None, default: List[str]) -> List[str]:
    if not value:
        return list(default)
    items = [item.strip() for item in value.split(",") if item.strip()]
    return items or list(default)


@dataclass
class Settings:
    precision_key: str = field(default="", repr=False)
    review_limit: float = 5.0
    ear_provider: str = "assemblyai"
    eye_provider: str = "gemini_pool"
    default_skill_id: str = ""
    assemblyai_api_key: str = ""
    assemblyai_speech_models: List[str] = field(
        default_factory=lambda: ["assemblyai-stt-3-7", "universal-2"]
    )
    deepgram_api_key: str = ""

    gemini_api_key: str = ""
    gemini_eye_models: List[str] = field(
        default_factory=lambda: [
            "gemini-3.8-flash",
            "gemini-3.5-flash-lite",
            "gemini-4-hydrogen",
        ]
    )

    eye_fps: float = 0.25
    speaker_diarization: bool = True
    diarization_mode: str = "course"  # course | meeting | interview | generic
    scene_detect: bool = True
    scene_threshold: float = 0.025
    scene_heartbeat_seconds: int = 15
    chunk_minutes: int = 30
    max_merged_chars: int = 24000

    # Multi-provider LLM note synthesis (optional)
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4.1"
    deepseek_api_key: str = ""
    custom_llm_base_url: str = ""
    custom_llm_api_key: str = ""
    custom_llm_model: str = ""

    # Notion API sync (optional)
    notion_api_key: str = ""
    notion_parent_page_id: str = ""

    icloud_root: Path = field(
        default_factory=lambda: Path.home()
        / "Library"
        / "Mobile Documents"
        / "com~apple~CloudDocs"
    )
    icloud_target_subpath: str = ""

    work_dir: Path = field(default_factory=lambda: BASE_DIR / "work")
    output_dir: Path = field(default_factory=lambda: BASE_DIR / "output")
    prompts_dir: Path = field(default_factory=lambda: BASE_DIR / "prompts")
    env_path: Path = field(default_factory=resolve_env_path)

    @classmethod
    def load(cls, env_path: Path | None = None) -> "Settings":
        target_env = env_path or resolve_env_path()
        # Load user config first, then override with explicit target_env if different
        if USER_ENV_PATH.exists():
            load_dotenv(dotenv_path=USER_ENV_PATH, override=True)
        if target_env.exists():
            load_dotenv(dotenv_path=target_env, override=True)

        icloud_root_env = os.getenv("ICLOUD_ROOT", "").strip()
        icloud_root = (
            Path(icloud_root_env).expanduser()
            if icloud_root_env
            else Path.home()
            / "Library"
            / "Mobile Documents"
            / "com~apple~CloudDocs"
        )

        standalone = is_standalone_bundle()
        default_work = (
            Path.home() / "Library" / "Caches" / "course2notion-b1" / "work"
            if standalone
            else BASE_DIR / "work"
        )
        default_output = (
            Path.home() / "Documents" / "course2notion-b1" / "output"
            if standalone
            else BASE_DIR / "output"
        )
        output_env = os.getenv("OUTPUT_DIR", "").strip()
        output_dir = Path(output_env).expanduser() if output_env else default_output

        try:
            review_limit = float(os.getenv("C2N_REVIEW_LIMIT_USD","5"))
        except ValueError:
            review_limit = 0.0
        return cls(
            precision_key=os.getenv("C2N_PRECISION_KEY","").strip(),
            review_limit=review_limit if 0 < review_limit <= 100 else 0,
            ear_provider=os.getenv("EAR_PROVIDER", "assemblyai").strip(),
            eye_provider=os.getenv("EYE_PROVIDER", "gemini_pool").strip(),
            default_skill_id=os.getenv("DEFAULT_SKILL_ID", "").strip(),
            assemblyai_api_key=os.getenv("ASSEMBLYAI_API_KEY", "").strip(),
            assemblyai_speech_models=_parse_csv(
                os.getenv("ASSEMBLYAI_SPEECH_MODELS"),
                ["assemblyai-stt-3-7", "universal-2"],
            ),
            deepgram_api_key=os.getenv("DEEPGRAM_API_KEY", "").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_eye_models=_parse_csv(
                os.getenv("GEMINI_EYE_MODELS"),
                [
                    "gemini-3.8-flash",
                    "gemini-3.5-flash-lite",
                    "gemini-4-hydrogen",
                ],
            ),
            eye_fps=float(os.getenv("EYE_FPS", "0.25")),
            speaker_diarization=os.getenv("SPEAKER_DIARIZATION", "true").strip().lower() not in ("0", "false", "no", "off"),
            diarization_mode=os.getenv("DIARIZATION_MODE", "course").strip().lower() or "course",
            scene_detect=os.getenv("SCENE_DETECT", "true").strip().lower() not in ("0", "false", "no", "off"),
            scene_threshold=float(os.getenv("SCENE_THRESHOLD", "0.025")),
            scene_heartbeat_seconds=int(os.getenv("SCENE_HEARTBEAT_SECONDS", "15")),
            chunk_minutes=int(os.getenv("CHUNK_MINUTES", "30")),
            max_merged_chars=int(os.getenv("MAX_MERGED_CHARS", "24000")),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip(),
            openai_model=os.getenv("OPENAI_MODEL", "gpt-4.1").strip(),
            deepseek_api_key=os.getenv("DEEPSEEK_API_KEY", "").strip(),
            custom_llm_base_url=os.getenv("CUSTOM_LLM_BASE_URL", "").strip(),
            custom_llm_api_key=os.getenv("CUSTOM_LLM_API_KEY", "").strip(),
            custom_llm_model=os.getenv("CUSTOM_LLM_MODEL", "").strip(),
            notion_api_key=os.getenv("NOTION_API_KEY", "").strip(),
            notion_parent_page_id=os.getenv("NOTION_PARENT_PAGE_ID", "").strip(),
            icloud_root=icloud_root,
            icloud_target_subpath=os.getenv("ICLOUD_TARGET_SUBPATH", "").strip(),
            work_dir=default_work,
            output_dir=output_dir,
            prompts_dir=BASE_DIR / "prompts",
            env_path=target_env,
        )

    def validate_api_keys(self) -> List[str]:
        """Return a list of missing required API key names."""
        missing: List[str] = []
        ep = self.ear_provider.lower()
        if ep == "assemblyai":
            if not self.assemblyai_api_key:
                missing.append("ASSEMBLYAI_API_KEY")
        elif ep == "deepgram":
            if not self.deepgram_api_key:
                missing.append("DEEPGRAM_API_KEY")
        elif not self.ear_provider.startswith("prov:"):
            missing.append(f"EAR_PROVIDER (unsupported: {self.ear_provider})")

        if self.eye_provider == "gemini_pool" and not self.gemini_api_key:
            missing.append("GEMINI_API_KEY")
        return missing


def save_user_env(updates: Dict[str, str], env_path: Path | None = None) -> Path:
    """Persist settings safely to .env (chmod 600) and refresh process os.environ."""
    target = env_path or resolve_env_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    existing: Dict[str, str] = {}
    if target.exists():
        raw = dotenv_values(target)
        existing = {k: (v or "") for k, v in raw.items() if k}

    for k, v in updates.items():
        val = str(v).strip()
        existing[k] = val
        os.environ[k] = val

    ordered_keys = [
        "EAR_PROVIDER",
        "EYE_PROVIDER",
        "DEFAULT_SKILL_ID",
        "ASSEMBLYAI_API_KEY",
        "ASSEMBLYAI_SPEECH_MODELS",
        "DEEPGRAM_API_KEY",
        "GEMINI_API_KEY",
        "GEMINI_EYE_MODELS",
        "EYE_FPS",
        "SPEAKER_DIARIZATION",
        "DIARIZATION_MODE",
        "SCENE_DETECT",
        "SCENE_THRESHOLD",
        "SCENE_HEARTBEAT_SECONDS",
        "CHUNK_MINUTES",
        "MAX_MERGED_CHARS",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "DEEPSEEK_API_KEY",
        "CUSTOM_LLM_BASE_URL",
        "CUSTOM_LLM_API_KEY",
        "CUSTOM_LLM_MODEL",
        "NOTION_API_KEY",
        "NOTION_PARENT_PAGE_ID",
        "OUTPUT_DIR",
        "ICLOUD_ROOT",
        "ICLOUD_TARGET_SUBPATH",
    ]

    lines = [
        "# course2notion-b1 用户配置（由应用设置自动保存）",
        "",
    ]
    seen = set()
    for k in ordered_keys:
        if k in existing:
            lines.append(f"{k}={existing[k]}")
            seen.add(k)
    for k, v in existing.items():
        if k not in seen:
            lines.append(f"{k}={v}")

    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target
