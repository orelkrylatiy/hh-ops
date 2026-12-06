"""Small process launcher for handing an operator prompt to OpenCode."""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

from ..ai.openai import _normalize_captcha_text
from ..constants import (
    OPENCODE_CAPTCHA_MODEL,
    OPENCODE_COMMAND,
    OPENCODE_FALLBACK_MODEL,
    OPENCODE_PRIMARY_MODEL,
)
from ..llm_usage import opencode_usage, record_usage

logger = logging.getLogger(__name__)

_OPENCODE_DIAGNOSTIC_LIMIT = 4000
_KIMI_DEFAULT_BASE_URL = "https://api.moonshot.ai/v1"
_KIMI_DEFAULT_MODEL = "kimi-k3.1-pro"


def _kimi_api_key() -> str | None:
    """Read Kimi credentials from the process environment or project .env."""
    key = os.environ.get("KIMI_API_KEY", "").strip()
    if key:
        return key
    env_path = Path(__file__).resolve().parents[3] / ".env"
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                name, _, value = stripped.partition("=")
                if name.strip() == "KIMI_API_KEY":
                    return value.strip().strip("\"'") or None
    except OSError:
        pass
    return None


def _run_kimi_api(
    prompt: str,
    *,
    files: Sequence[str | Path] = (),
    timeout: float = 120,
) -> str | None:
    """Try Kimi K3.1 Pro as a fallback, including attached images."""
    api_key = _kimi_api_key()
    if not api_key:
        logger.info("Kimi API key is not configured; skipping Kimi fallback")
        return None

    content: str | list[dict[str, object]] = prompt
    if files:
        parts: list[dict[str, object]] = [{"type": "text", "text": prompt}]
        for file_path in files:
            path = Path(file_path)
            mime_type, _ = mimetypes.guess_type(path.name)
            if not mime_type or not mime_type.startswith("image/") or not path.is_file():
                logger.info("Kimi API cannot attach a non-image file; skipping Kimi fallback")
                return None
            try:
                encoded = base64.b64encode(path.read_bytes()).decode("ascii")
            except OSError as exc:
                logger.info(
                    "Kimi API cannot read an image file (%s); skipping Kimi fallback",
                    type(exc).__name__,
                )
                return None
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
                }
            )
        content = parts

    model = os.environ.get("HH_KIMI_MODEL", _KIMI_DEFAULT_MODEL).strip()
    base_url = os.environ.get("HH_KIMI_BASE_URL", _KIMI_DEFAULT_BASE_URL).rstrip("/")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": int(os.environ.get("HH_KIMI_MAX_TOKENS", "2048")),
        "temperature": 1.0,
        "reasoning_effort": os.environ.get("HH_KIMI_REASONING_EFFORT", "low").strip() or "low",
    }
    request_body = json.dumps(payload).encode("utf-8")
    started = time.monotonic()
    operation = "image" if files else "text"
    max_attempts = 3
    retry_delays = (5.0, 15.0)
    result = None
    for attempt in range(max_attempts):
        attempt_started = time.monotonic()
        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=request_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            record_usage(
                "kimi-http", model, started=attempt_started, operation=operation,
                status="http_error", http_status=exc.code,
            )
            if exc.code == 429 and attempt < max_attempts - 1:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    delay = float(retry_after) if retry_after else retry_delays[attempt]
                except (TypeError, ValueError):
                    delay = retry_delays[attempt]
                delay = min(max(delay, 1.0), 60.0)
                logger.warning(
                    "Kimi API rate limited (HTTP 429); retry %d/%d in %.1fs",
                    attempt + 1,
                    max_attempts - 1,
                    delay,
                )
                time.sleep(delay)
                continue
            logger.warning("Kimi API unavailable (HTTP %s); skipping Kimi fallback", exc.code)
            return None
        except Exception as exc:  # noqa: BLE001
            record_usage(
                "kimi-http", model, started=started, operation=operation, status="request_error",
            )
            logger.warning("Kimi API request failed (%s); skipping Kimi fallback", type(exc).__name__)
            return None
    if result is None:
        logger.warning("Kimi API returned no response after retries; skipping Kimi fallback")
        return None

    record_usage(
        "kimi-http", model, started=started, operation=operation, status="http_success",
        http_status=200, usage=result.get("usage") if isinstance(result, dict) else None,
    )
    choices = result.get("choices") or []
    message = choices[0].get("message", {}) if choices else {}
    answer = message.get("content")
    if isinstance(answer, list):
        answer = "".join(
            block.get("text", "")
            for block in answer
            if isinstance(block, dict) and block.get("type") == "text"
        )
    if isinstance(answer, str) and answer.strip():
        logger.info("Kimi API response received: model=%s chars=%d", model, len(answer.strip()))
        return answer.strip()
    logger.warning("Kimi API returned no text; skipping Kimi fallback")
    return None


def _redact_opencode_diagnostic(value: str) -> str:
    """Keep child-process diagnostics useful without leaking access URLs."""
    value = re.sub(
        r"(?i)(https?://[^\s]+(?:state|token|code|key)=[^\s]+)",
        "<redacted-url>",
        value,
    )
    if len(value) > _OPENCODE_DIAGNOSTIC_LIMIT:
        return value[:_OPENCODE_DIAGNOSTIC_LIMIT] + "…<truncated>"
    return value


def _captcha_ocr_variants(image_path: Path) -> list[Path]:
    """Create enlarged rotations so vision OCR can inspect curved HH text."""
    try:
        with Image.open(image_path) as source:
            base = ImageOps.autocontrast(source.convert("L"))
            base = ImageEnhance.Contrast(base).enhance(1.35)
            base = base.filter(ImageFilter.SHARPEN)
            paths: list[Path] = []
            for angle in (0, 90, 180, 270):
                rotated = base.rotate(angle, expand=True, fillcolor=255)
                enlarged = rotated.resize(
                    (rotated.width * 3, rotated.height * 3),
                    Image.Resampling.LANCZOS,
                )
                path = image_path.with_name(f"{image_path.stem}.ocr-{angle}.png")
                enlarged.save(path)
                paths.append(path)
            return paths
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not prepare captcha OCR variants: %s", exc)
        return [image_path]


def spawn_opencode(
    prompt: str,
    *,
    models: Sequence[str] = (OPENCODE_PRIMARY_MODEL, OPENCODE_FALLBACK_MODEL),
    cwd: str | None = None,
    files: Sequence[str | Path] = (),
    standalone: bool = False,
) -> subprocess.Popen[str]:
    """Start OpenCode with ``prompt`` and return without blocking the caller.

    The first model is tried first; fallback is used when the executable
    rejects that model during process start.  The executable can be overridden
    with ``OPENCODE_COMMAND`` for installations using a custom command.
    """
    if not prompt.strip():
        raise ValueError("OpenCode prompt must not be empty")
    command = os.environ.get("OPENCODE_COMMAND", OPENCODE_COMMAND)
    executable = shutil.which(command) or shutil.which(f"{command}.cmd")
    if executable is None:
        raise FileNotFoundError(f"OpenCode executable not found: {command}")

    last_error: OSError | None = None
    child_env = os.environ.copy()
    # Keep the child non-interactive. Without an explicit deny policy the
    # standalone server can wait for an approval prompt and never emit a
    # result when launched from cron/SSH.
    child_env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
        {"permission": {"*": "deny"}}, separators=(",", ":")
    )
    # apply.sh sources the HH account proxy from .env.  Passing that proxy to
    # the Windows OpenCode child makes its subscription/OAuth requests travel
    # through the HH/WSL proxy and hang, while the same command works from a
    # clean PowerShell.  OpenCode owns its transport; keep the HH proxy scoped
    # to requests/Playwright.
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        child_env.pop(key, None)
    for model in models:
        try:
            args = [executable, "run", "--format", "json"]
            if standalone:
                args.append("--standalone")
            args.extend(["--model", model])
            for file_path in files:
                args.extend(["--file", str(Path(file_path).resolve())])
            args.append(prompt)
            return subprocess.Popen(
                args,
                cwd=cwd,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env,
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            last_error = exc
    raise last_error or RuntimeError("Unable to start OpenCode")


def _run_opencode_cli(
    prompt: str,
    *,
    models: Sequence[str] = (OPENCODE_PRIMARY_MODEL, OPENCODE_FALLBACK_MODEL),
    cwd: str | None = None,
    timeout: float = 300,
    files: Sequence[str | Path] = (),
    standalone: bool = False,
    provider_sink: list[str] | None = None,
) -> str:
    """Run only the OpenCode CLI and return its textual answer."""
    started_at = time.monotonic()
    logger.info(
        "OpenCode start: models=%s standalone=%s files=%d timeout=%ss",
        ",".join(models),
        standalone,
        len(files),
        timeout,
    )
    if provider_sink is not None:
        provider_sink.append("opencode-cli")
    cli_started = time.monotonic()
    # Do not claim a particular model if the launcher had multiple candidates.
    cli_model = models[0] if len(models) == 1 else None
    operation = "image" if files else "text"
    try:
        process = spawn_opencode(
            prompt,
            models=models,
            cwd=cwd,
            files=files,
            standalone=standalone,
        )
    except Exception:
        record_usage(
            "opencode-cli", cli_model, started=cli_started, operation=operation,
            status="launch_error",
        )
        raise
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10,
            )
        else:
            # The standalone server inherits the pipes. Killing only the CLI
            # can leave both the server and communicate() hanging indefinitely.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            record_usage(
                "opencode-cli", cli_model, started=cli_started, operation=operation,
                status="timeout",
            )
            raise TimeoutError("OpenCode process tree did not close its pipes") from None

    answer, complete, event_types = _completed_opencode_text(stdout or "")
    record_usage(
        "opencode-cli", cli_model, started=cli_started, operation=operation,
        status="success" if complete and (timed_out or process.returncode == 0) else "error",
        usage=opencode_usage(stdout or ""),
    )
    logger.info(
        "OpenCode result: pid=%s elapsed=%.1fs returncode=%s timed_out=%s "
        "complete=%s events=%s output_chars=%d",
        process.pid, time.monotonic() - started_at, process.returncode,
        timed_out, complete, event_types, len(answer),
    )
    if complete and (timed_out or process.returncode == 0):
        if timed_out:
            logger.warning("OpenCode completed response recovered after shutdown timeout")
        return answer.strip()
    if timed_out:
        raise TimeoutError(
            f"OpenCode timed out after {timeout:g} seconds without a completed response"
        )
    # Provider errors are emitted on JSON stdout, often with empty stderr.
    errors = []
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "error":
            error = event.get("error") or {}
            if isinstance(error, dict):
                errors.append(str(error.get("type", "unknown")) + ": " + str(error.get("message", "")))
    detail = _redact_opencode_diagnostic("; ".join(errors + [(stderr or "").strip()]))
    raise RuntimeError(
        f"OpenCode failed: exit={process.returncode} complete={complete} "
        f"events={event_types} stderr={detail}"
    )


def run_opencode(
    prompt: str,
    *,
    models: Sequence[str] = (OPENCODE_PRIMARY_MODEL, OPENCODE_FALLBACK_MODEL),
    cwd: str | None = None,
    timeout: float = 300,
    files: Sequence[str | Path] = (),
    standalone: bool = False,
    provider_sink: list[str] | None = None,
    opencode_attempts: int = 1,
    allow_kimi_fallback: bool = True,
    response_is_valid: Callable[[str], bool] | None = None,
    response_sink: list[tuple[str, str]] | None = None,
) -> str:
    """Try OpenCode first, retry it as configured, then use Kimi as fallback."""
    if opencode_attempts < 1:
        raise ValueError("opencode_attempts must be at least one")

    cli_error: Exception | None = None
    for attempt in range(opencode_attempts):
        try:
            answer = _run_opencode_cli(
                prompt,
                models=models,
                cwd=cwd,
                timeout=timeout,
                files=files,
                standalone=standalone,
                provider_sink=provider_sink,
            )
            answer = answer.strip()
            if answer and response_sink is not None:
                response_sink.append(("opencode-cli", answer))
            if answer and (response_is_valid is None or response_is_valid(answer)):
                return answer
            cli_error = RuntimeError("OpenCode returned an empty or invalid response")
        except Exception as exc:  # noqa: BLE001
            cli_error = exc
        if attempt + 1 < opencode_attempts:
            logger.warning(
                "OpenCode attempt %d/%d failed; retrying the same provider",
                attempt + 1,
                opencode_attempts,
            )

    if not allow_kimi_fallback:
        if cli_error is not None:
            raise cli_error
        return ""

    if cli_error is not None:
        logger.warning(
            "OpenCode primary failed after %d attempt(s); trying Kimi fallback (%s)",
            opencode_attempts,
            type(cli_error).__name__,
        )
    kimi_answer = _run_kimi_api(prompt, files=files, timeout=timeout)
    if kimi_answer is not None:
        if response_sink is not None and kimi_answer.strip():
            response_sink.append(("kimi-http", kimi_answer.strip()))
        if provider_sink is not None:
            provider_sink.append("kimi-http")
        return kimi_answer
    if cli_error is not None:
        raise cli_error
    return ""


def _completed_opencode_text(output: str) -> tuple[str, bool, list[str]]:
    """Only accept text from a turn explicitly completed by the CLI."""
    parts: list[str] = []
    complete = False
    event_types: list[str] = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type", "unknown")
        event_types.append(str(kind))
        part = event.get("part") or {}
        if not isinstance(part, dict):
            continue
        if kind == "step_start":
            parts = []
            complete = False
        elif kind == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif kind == "step_finish":
            complete = part.get("reason") == "stop" and bool(parts)
        elif kind == "error":
            complete = False
    return "".join(parts), complete, event_types[-20:]


def solve_captcha_with_opencode(
    current_json: Path,
    *,
    provider_sink: list[str] | None = None,
    force_kimi: bool = False,
    force_opencode: bool = False,
    response_sink: list[tuple[str, str]] | None = None,
) -> str:
    """Ask OpenCode to inspect the image referenced by CURRENT.json."""
    metadata = json.loads(current_json.read_text(encoding="utf-8"))
    image_path = Path(metadata["image"])
    image_variants = _captcha_ocr_variants(image_path)
    prompt = (
        "Распознай фото на прикреплённых вариантах одного изображения, повёрнутых "
        "на 0, 90, 180 и 270 градусов. На ней два искажённых русских "
        "слова; отдельный символ может выглядеть как латинская M. Верни лучший "
        "возможный вариант ровно из двух слов через пробел, без пояснений. "
        "Перепиши все видимые буквы буквально: не исправляй грамматику, форму "
        "слова или смысл. Все буквы в нижнем регистре."
    )
    # A live HH pass must not spend several minutes retrying one image.  In
    # practice the model answers in ~10 seconds; longer waits are usually a
    # stuck OpenCode child/server and used to turn every live run into an
    # empty captcha result.
    # Standalone starts a private OpenCode server.  A warm direct call usually
    # finishes in ~13s, but Playwright/Edge load can push the cold start past
    # 20s; allow enough startup time without falling back to the shared server.
    # Astra Max with four image rotations exceeded 60s in the VPS smoke test.
    # Keep a bounded wait without retrying the same model after a timeout.
    timeout = float(os.environ.get("HH_CAPTCHA_OPENCODE_TIMEOUT", "120"))
    # CAPTCHA uses only the explicitly selected vision model. A timeout must
    # not silently repeat that model via the general text fallback setting.
    model = OPENCODE_CAPTCHA_MODEL
    used_providers = provider_sink if provider_sink is not None else []

    def valid_captcha_text(value: str) -> bool:
        return bool(
            re.fullmatch(r"[А-Яа-яЁёA-Za-z-]+ [А-Яа-яЁёA-Za-z-]+", value)
            and re.search(r"[А-Яа-яЁё]", value)
        )

    if force_kimi and force_opencode:
        raise ValueError("force_kimi and force_opencode cannot both be true")
    collected_responses: list[tuple[str, str]] = []
    if force_kimi:
        answer = _run_kimi_api(prompt, files=image_variants, timeout=timeout)
        if answer is None:
            return ""
        used_providers.append("kimi-http")
        if answer.strip():
            collected_responses.append(("kimi-http", answer.strip()))
    else:
        try:
            answer = run_opencode(
                prompt,
                models=(model,),
                cwd=str(current_json.parent.parent.parent),
                files=image_variants,
                timeout=timeout,
                standalone=True,
                provider_sink=used_providers,
                opencode_attempts=1 if force_opencode else 2,
                allow_kimi_fallback=not force_opencode,
                response_is_valid=lambda value: valid_captcha_text(
                    _normalize_captcha_text(value)
                ),
                response_sink=collected_responses,
            )
        except Exception as exc:
            logger.warning("CAPTCHA providers failed, including Kimi fallback: %s", exc)
            return ""
    normalized = _normalize_captcha_text(answer)
    if response_sink is not None:
        response_sink.extend(
            (provider, _normalize_captcha_text(value))
            for provider, value in collected_responses
            if _normalize_captcha_text(value)
        )

    if not valid_captcha_text(normalized):
        logger.warning("CAPTCHA response rejected: reason=invalid_ocr_format")
        return ""
    logger.info(
        "CAPTCHA OCR returned: provider=%s chars=%d",
        used_providers[-1] if used_providers else "unknown",
        len(normalized),
    )
    return normalized
