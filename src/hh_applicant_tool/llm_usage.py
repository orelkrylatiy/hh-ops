"""Local, metadata-only accounting for external model requests."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from humanizer_framework.telemetry import safe_usage

logger = logging.getLogger(__name__)


def usage_path() -> Path:
    configured = os.environ.get("HH_LLM_USAGE_PATH")
    if configured:
        return Path(configured).expanduser()
    root = Path(__file__).resolve().parents[2]
    if (root / "pyproject.toml").is_file():
        return root / "logs" / "llm-usage.jsonl"
    return Path.home() / ".local" / "share" / "hh-ops" / "llm-usage.jsonl"


def _label(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/#-]{1,120}", value):
        # Model IDs may contain a slash but must never contain a URL.
        if "://" not in value:
            return value
    return "unknown"


def record_usage(
    provider: str,
    model: str | None,
    *,
    started: float,
    status: str,
    operation: str,
    usage: Any = None,
    http_status: int | None = None,
    elapsed_ms: int | None = None,
) -> None:
    """Never save prompts, responses, files, URLs, credentials or account IDs."""
    if os.environ.get("HH_LLM_USAGE", "1").lower() in {"0", "false", "off", "no"}:
        return
    try:
        counters = safe_usage(usage)
        event = {
            "schema_version": 1,
            "timestamp": datetime.now(UTC).isoformat(),
            "provider": _label(provider),
            "model": _label(model),
            "operation": _label(operation),
            "status": _label(status),
            "elapsed_ms": (
                round((time.monotonic() - started) * 1000)
                if elapsed_ms is None
                else elapsed_ms
            ),
            "http_status": http_status,
            "usage": counters,
        }
        path = usage_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n").encode()
        # One append syscall per short JSON record; multiple Linux workers
        # can append without a shared Python process or a read/modify/write.
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError):
        logger.warning("LLM usage accounting write failed")


def opencode_usage(stdout: str) -> dict[str, int | float]:
    """Collect only numeric usage actually emitted in completed step events."""
    totals: dict[str, int | float] = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "step_finish":
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        tokens = part.get("tokens")
        raw = {"cost": part.get("cost")}
        if isinstance(tokens, dict):
            raw.update(
                input_tokens=tokens.get("input"),
                output_tokens=tokens.get("output"),
                reasoning_tokens=tokens.get("reasoning"),
                total_tokens=tokens.get("total"),
            )
            cache = tokens.get("cache")
            if isinstance(cache, dict):
                raw.update(
                    cache_read_input_tokens=cache.get("read"),
                    cache_creation_input_tokens=cache.get("write"),
                )
        for key, value in safe_usage(raw).items():
            totals[key] = totals.get(key, 0) + value
    return totals
