from __future__ import annotations

from unittest.mock import patch

import pytest
from humanizer_framework.providers import HarnessProvider

from hh_applicant_tool.ai import framework_provider
from hh_applicant_tool.ai.framework_provider import generation_provider


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    """Keep local settings and credentials out of these tests."""
    monkeypatch.setenv("HUMANIZER_ENV_FILE", str(tmp_path / "absent.env"))
    for leg in ("DEEPSEEK", "ZAI", "OPENAI", "KIMI"):
        monkeypatch.setenv(f"HUMANIZER_{leg}_ENABLED", "1")
        monkeypatch.delenv(f"{leg}_API_KEY", raising=False)
        for suffix in (
            "MODEL",
            "API_MODEL",
            "TIMEOUT",
            "BASE_URL",
            "THINKING",
            "REASONING_EFFORT",
            "TEMPERATURE",
            "MAX_TOKENS",
            "MAX_TOKENS_FLOOR",
        ):
            monkeypatch.delenv(f"HUMANIZER_{leg}_{suffix}", raising=False)


def test_generation_provider_delegates_to_humanizer():
    with patch.object(framework_provider, "default_provider") as factory:
        assert generation_provider() is factory.return_value
        factory.assert_called_once_with()


def test_generation_provider_uses_shared_http_chain():
    provider = generation_provider()
    assert isinstance(provider, HarnessProvider)
    assert [leg.name for leg in provider.providers] == [
        "deepseek-http",
        "zai-http",
        "openai-http",
        "kimi-http",
    ]
    assert provider.providers[-1].model == "kimi-k3.1-pro"


def test_generation_provider_honors_shared_env_file(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HUMANIZER_KIMI_MODEL=custom-model\n"
        "HUMANIZER_KIMI_REASONING_EFFORT=low\n"
        "HUMANIZER_KIMI_TIMEOUT=90\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HUMANIZER_ENV_FILE", str(env_file))
    provider = generation_provider()
    kimi = provider.providers[-1]
    assert kimi.model == "custom-model"
    assert kimi.extra_payload["reasoning_effort"] == "low"
    assert kimi.timeout_seconds == 90


def test_generation_provider_respects_enabled_flags(monkeypatch):
    for leg in ("ZAI", "OPENAI", "KIMI"):
        monkeypatch.setenv(f"HUMANIZER_{leg}_ENABLED", "0")
    provider = generation_provider()
    assert [leg.name for leg in provider.providers] == ["deepseek-http"]


def test_generation_provider_default_env_path(monkeypatch):
    monkeypatch.delenv("HUMANIZER_ENV_FILE", raising=False)
    with patch.object(framework_provider, "default_provider"):
        generation_provider()
    import os

    assert os.environ["HUMANIZER_ENV_FILE"].endswith("/.env")
