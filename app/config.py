"""Configuration. Reads .env; never logs secrets."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .providers import DEFAULT_OPENROUTER_MODEL

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    api_base_url: str = os.environ.get("API_BASE_URL", "http://localhost:8080")
    api_key: str = os.environ.get("API_KEY", "demo-key-1234")
    ui_port: int = _int("UI_PORT", 8000)
    llm_mode: str = os.environ.get("LLM_MODE", "replay")
    max_model_calls: int = _int("MAX_MODEL_CALLS_PER_RUN", 25)
    critical_confidence: float = _float("CRITICAL_CONFIDENCE", 0.85)
    gemini_model: str = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    # reserved for exactly one final-quality pass on the 12 fixtures; not used by
    # the batch, the CLI or the tests
    gemini_model_final: str = os.environ.get("GEMINI_MODEL_FINAL", "gemini-3.6-flash")
    # secondary provider; dedicated OPENROUTER_API_KEY env var, never logged.
    # Only :free vision-capable routes are accepted by app/providers.py.
    openrouter_model: str = os.environ.get("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL)

    @property
    def has_key(self) -> bool:
        return bool(os.environ.get("GEMINI_API_KEY"))

    @property
    def has_openrouter_key(self) -> bool:
        return bool(os.environ.get("OPENROUTER_API_KEY"))


settings = Settings()
