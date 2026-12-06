"""Persist CAPTCHA images for manual inspection and troubleshooting."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from ..constants import CAPTCHA_ARTIFACTS_DIR


def save_captcha_image(
    image_bytes: bytes,
    *,
    flow: str,
    attempt: int,
    profile_id: str = "default",
    root: Path | None = None,
) -> Path:
    """Save an image and update a stable pointer to the current challenge.

    ``CURRENT.json`` in the root always points to the most recently captured
    image, while the image itself retains its flow and attempt number.
    """
    base = Path(root or CAPTCHA_ARTIFACTS_DIR)
    safe_profile = re.sub(r"[^a-zA-Z0-9_-]+", "_", profile_id).strip("_") or "default"
    safe_flow = re.sub(r"[^a-zA-Z0-9_-]+", "_", flow).strip("_") or "captcha"
    run_dir = base / safe_profile / safe_flow
    run_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    image_path = run_dir / f"captcha_{safe_flow}_{stamp}_attempt_{attempt:02d}.png"
    image_path.write_bytes(image_bytes)
    metadata = {
        "flow": flow,
        "profile_id": profile_id,
        "attempt": attempt,
        "image": str(image_path.resolve()),
        "captured_at": datetime.now(UTC).isoformat(),
    }
    (run_dir / "CURRENT.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    base.mkdir(parents=True, exist_ok=True)
    (base / "CURRENT.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return image_path


def save_captcha_attempt_result(
    image_path: Path,
    *,
    provider: str,
    answer: str,
    accepted: bool | None = None,
) -> Path:
    """Append each provider result and update only its matching pending result.

    The single ``.json`` artifact remains backward-compatible through latest-
    result fields, while ``results`` preserves all model answers for the image.
    """
    result_path = image_path.with_suffix(".json")
    now = datetime.now(UTC).isoformat()
    records: list[dict[str, object]] = []
    prior: dict[str, object] = {}
    if result_path.is_file():
        try:
            loaded = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = {}
        if isinstance(loaded, dict):
            prior = loaded
            saved_results = loaded.get("results")
            if isinstance(saved_results, list):
                records = [
                    dict(item) for item in saved_results if isinstance(item, dict)
                ]
            elif isinstance(loaded.get("provider"), str):
                # Migrate the old one-result artifact without dropping its data.
                records.append(
                    {
                        "result_id": 1,
                        "provider": loaded.get("provider"),
                        "answer": loaded.get("answer", ""),
                        "accepted": loaded.get("accepted"),
                        "recorded_at": loaded.get("recorded_at", now),
                    }
                )

    selected: dict[str, object] | None = None
    if accepted is None:
        selected = {
            "result_id": max(
                (int(item.get("result_id", 0)) for item in records), default=0
            ) + 1,
            "provider": provider,
            "answer": answer,
            "accepted": None,
            "recorded_at": now,
        }
        records.append(selected)
    else:
        for item in reversed(records):
            if (
                item.get("provider") == provider
                and item.get("answer") == answer
                and item.get("accepted") is None
            ):
                item["accepted"] = accepted
                item["resolved_at"] = now
                selected = item
                break
        if selected is None:
            selected = {
                "result_id": max(
                    (int(item.get("result_id", 0)) for item in records), default=0
                ) + 1,
                "provider": provider,
                "answer": answer,
                "accepted": accepted,
                "recorded_at": now,
                "resolved_at": now,
            }
            records.append(selected)

    payload = {
        "schema_version": 2,
        "image": str(image_path.resolve()),
        "provider": selected.get("provider", provider),
        "answer": selected.get("answer", answer),
        "accepted": selected.get("accepted", accepted),
        "recorded_at": selected.get("recorded_at", now),
        "result_id": selected.get("result_id"),
        "results": records,
    }
    result_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result_path
