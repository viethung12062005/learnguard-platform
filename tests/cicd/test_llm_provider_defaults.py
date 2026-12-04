"""Regression guard: production LLM defaults point at DeepSeek and never at a missing ollama service."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy" / "digitalocean" / "docker-compose.prod.yml"
ENV_EXAMPLE = ROOT / "deploy" / "digitalocean" / ".env.prod.example"
BOOTSTRAP = ROOT / "scripts" / "oci" / "bootstrap-app.sh"


def _api_env_line(key: str) -> str:
    text = COMPOSE.read_text(encoding="utf-8")
    match = re.search(rf"^\s+{key}: (.+)$", text, re.MULTILINE)
    assert match, f"{key} missing from api environment in docker-compose.prod.yml"
    return match.group(1)


def test_primary_llm_defaults_to_deepseek() -> None:
    assert "https://api.deepseek.com" in _api_env_line("LLM_API_BASE")
    assert "deepseek/deepseek-flash" in _api_env_line("LLM_MODEL")
    assert "openrouter" not in COMPOSE.read_text(encoding="utf-8").lower()


def test_fallback_is_off_by_default() -> None:
    # The ollama service exists only under the llm-fallback profile, so an unset fallback
    # must resolve to empty rather than to http://ollama:11434.
    assert _api_env_line("LLM_FALLBACK_MODEL") == "${LLM_FALLBACK_MODEL:-}"
    assert _api_env_line("LLM_FALLBACK_API_BASE") == "${LLM_FALLBACK_API_BASE:-}"
    assert "ollama:11434" not in _api_env_line("LLM_FALLBACK_API_BASE")


def test_env_template_has_no_openrouter_primary() -> None:
    lines = [
        line
        for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    active = "\n".join(lines)
    assert "LLM_API_BASE=https://api.deepseek.com" in active
    assert "openrouter" not in active.lower()
    assert "LLM_FALLBACK_MODEL=\n" in active + "\n"


def test_bootstrap_migrates_old_openrouter_env() -> None:
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert 'get_kv LLM_API_BASE "${ENV_FILE}")" == *openrouter.ai*' in text
    assert 'set_kv LLM_API_KEY "" "${ENV_FILE}"' in text
