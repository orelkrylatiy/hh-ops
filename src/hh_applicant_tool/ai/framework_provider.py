"""Delegate non-CAPTCHA text generation to the shared Humanizer chain."""

from __future__ import annotations

import os
from pathlib import Path

from humanizer_framework.providers import default_provider
from humanizer_framework.providers.base import Provider


def generation_provider() -> Provider:
    """Use Humanizer's independent HTTP providers, configured by its environment."""
    os.environ.setdefault(
        "HUMANIZER_ENV_FILE",
        str(Path(__file__).resolve().parents[3] / ".env"),
    )
    return default_provider()
