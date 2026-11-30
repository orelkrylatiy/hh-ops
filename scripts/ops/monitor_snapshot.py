#!/usr/bin/env python3
"""Build a read-only aggregate snapshot for an independent monitoring checkout."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from daily_report import DEFAULT_TIMEZONE, _resolve_date, _timezone, build_report, write_report

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def runtime_counts() -> dict:
    """Best-effort counts in this PID namespace; never export argv or PIDs."""
    try:
        proc = subprocess.run(
            ["ps", "-eo", "args="], capture_output=True, text=True, timeout=5, check=True
        )
    except (OSError, subprocess.SubprocessError):
        return {"available": False}
    counts = {"apply_workers": 0, "reply_workers": 0, "apply_wrappers": 0}
    for line in proc.stdout.splitlines():
        # Count actual CLI workers separately from shell wrappers. Exclude grep
        # and shell command strings, which may contain the same search terms.
        if re.match(r"^\s*(?:\S*/)?(?:python[\d.]*|hh-applicant-tool)\s", line):
            if re.search(r"(?:^|\s)apply-vacancies(?:\s|$)", line):
                counts["apply_workers"] += 1
            if re.search(r"(?:^|\s)\S*reply_iterative_ai\.py(?:\s|$)", line):
                counts["reply_workers"] += 1
        if re.match(r"^\s*(?:\S*/)?(?:ba)?sh\s", line) and re.search(
            r"(?:^|\s)\S*/apply\.sh(?:\s|$)", line
        ):
            counts["apply_wrappers"] += 1
    return {"available": True, **counts}


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def profile_alias_key(root: Path) -> bytes:
    """Keep the secret local so numeric profile IDs cannot be guessed from hashes."""
    path = root / "logs" / ".monitor-profile-key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(32))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("Monitor profile key must be a regular private file (0600)")
        key = handle.read(33)
    if len(key) != 32:
        raise ValueError("Invalid local monitor profile key; keep the original key")
    return key


def profile_alias(key: bytes, profile: str) -> str:
    return "account-" + hmac.digest(key, profile.encode("utf-8"), "sha256").hex()[:20]


def public_profiles(profiles: dict, key: bytes) -> dict:
    result = {}
    for name, profile in profiles.items():
        if name == "global":
            continue
        result[profile_alias(key, name)] = {
            "apply": {
                field: profile["apply"].get(field, 0)
                for field in ("sent", "dry_run_planned", "ai_errors", "quota_reached")
            },
            "application_observations": profile.get("application_observations", {}),
            "database_snapshot": {
                "available": profile["database"]["exists"] and not profile["database"]["read_error"],
                "table_counts": profile["database"]["tables"],
                "cohort_30d": profile["database"].get("cohort_30d"),
                "observed_status_changes_30d": profile["database"].get("observed_status_changes_30d"),
            },
            "reply": {
                field: profile["reply"].get(field, 0)
                for field in (
                    "candidates", "planned", "sent", "stale", "skipped", "ignored",
                    "manual", "errors", "fallback",
                )
            },
            "runs": {
                command: {
                    field: profile["runs"][command].get(field, 0)
                    for field in ("started", "failed", "skipped_busy")
                }
                for command in ("apply", "reply", "boost", "cleanup", "daily", "refresh", "update")
                if command in profile["runs"]
            },
        }
    return result


def provider_diagnostics(path: Path, project: str, days: int = 1) -> dict:
    """Publish fixed error categories only; never export raw exceptions or models."""
    providers = {"deepseek-http", "zai-http", "openai-http", "kimi-http"}
    categories = {
        "ProviderExecutionError", "HTTPProviderError", "TimeoutError", "URLError",
        "ConnectionError", "ValueError", "TypeError", "ImportError", "ModuleNotFoundError",
    }
    cutoff = datetime.now(UTC).date() - timedelta(days=days - 1)
    results = defaultdict(Counter)
    generation_status = Counter()
    if path.is_file():
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict) or event.get("event") != "generation":
                        continue
                    if event.get("project") != project:
                        continue
                    if datetime.fromisoformat(event["timestamp"]).astimezone(UTC).date() < cutoff:
                        continue
                except (ValueError, KeyError, TypeError):
                    continue
                status = event.get("status")
                generation_status[status if status in ("success", "error", "failed") else "other"] += 1
                details = event.get("provider_attempt_details")
                if not isinstance(details, list):
                    continue
                for item in details:
                    if not isinstance(item, dict) or item.get("status") not in ("success", "error"):
                        continue
                    provider = item.get("provider")
                    if not isinstance(provider, str) or provider not in providers:
                        provider = "other"
                    if item["status"] == "success":
                        results[provider]["success"] += 1
                        continue
                    raw = item.get("error")
                    match = (
                        re.fullmatch(r"[A-Za-z0-9_.-]+ \(([A-Za-z0-9_]+)\)", raw)
                        if isinstance(raw, str) else None
                    )
                    category = match.group(1) if match else ""
                    if category not in categories and not re.fullmatch(r"HTTP_[1-5][0-9]{2}", category):
                        category = "other_error"
                    results[provider][category] += 1
    return {
        "generation_status": dict(generation_status),
        "provider_attempts": {name: dict(counts) for name, counts in sorted(results.items())},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--show-profile-aliases", action="store_true", help="Local output only")
    parser.add_argument("--timezone", default=os.environ.get("OPS_TIMEZONE", DEFAULT_TIMEZONE))
    parser.add_argument("--humanizer", type=Path)
    parser.add_argument("--project", default="hh-ops")
    args = parser.parse_args()
    root = args.root.resolve()
    target = _resolve_date("today", _timezone(args.timezone))
    key = profile_alias_key(root)
    if args.show_profile_aliases:
        profiles = build_report(root, target, args.timezone)["profiles"]
        print(json.dumps({name: profile_alias(key, name) for name in sorted(profiles) if name != "global"}, ensure_ascii=False, indent=2))
        return 0
    if args.output_dir is None:
        parser.error("--output-dir is required when generating reports")
    output = args.output_dir.resolve()
    # Rebuild yesterday after midnight so a once-daily schedule retains complete
    # calendar-day totals. Write today last so latest.json is the current view.
    for day in (target - timedelta(days=1), target):
        report = build_report(root, day, args.timezone)
        profiles = report.pop("profiles")
        report["profiles"] = public_profiles(profiles, key)
        report["profile_count"] = len(report["profiles"])
        report["privacy"]["stable_pseudonyms_included"] = True
        report["schema_version"] = 2
        report["apply_events"] = {
            key: sum(profile["apply"].get(key, 0) for profile in profiles.values())
            for key in ("captcha_required", "captcha_failed", "quota_reached")
        }
        report["privacy"]["profile_identifiers_included"] = False
        write_report(report, output)
    write_json(
        output / "runtime.json",
        {
            "generated_at": datetime.now(_timezone(args.timezone)).isoformat(),
            "scope": "local PID namespace; counts are best-effort, not a proof of progress",
            **runtime_counts(),
        },
    )
    from llm_usage_report import summarize

    local_usage = Path(os.environ.get("HH_LLM_USAGE_PATH", root / "logs" / "llm-usage.jsonl"))
    humanizer_path = args.humanizer or Path(
        os.environ.get(
            "HUMANIZER_TELEMETRY_PATH",
            Path.home() / ".local/share/humanizer-framework/telemetry.jsonl",
        )
    )
    prices_path = root / "config" / "llm-prices.json"
    prices = json.loads(prices_path.read_text()) if prices_path.is_file() else {}
    if not isinstance(prices, dict):
        raise ValueError("LLM prices must be a JSON object")
    known_providers = {
        "kimi-http", "opencode-cli", "profile-http", "deepseek-http", "zai-http", "openai-http",
    }
    known_models = {"kimi-k3.1-pro", "deepseek-flash", "glm-5.3-flash", "gpt-4.1-mini"}
    known_operations = {"image", "text", "raw_text", "direct", "humanizer"}

    def safe_rows(days: int) -> list[dict]:
        rows = summarize(
            local_usage, days, prices, humanizer_path=humanizer_path, project=args.project
        )
        grouped = defaultdict(lambda: defaultdict(float))
        for row in rows:
            key = (
                row["provider"] if row["provider"] in known_providers else "other",
                row["model"] if row["model"] in known_models else "other",
                row["operation"] if row["operation"] in known_operations else "other",
            )
            for field, value in row.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    grouped[key][field] += value
        return [
            {"provider": provider, "model": model, "operation": operation, **counters}
            for (provider, model, operation), counters in sorted(grouped.items())
        ]

    write_json(
        output / "llm-usage.json",
        {
            "generated_at": datetime.now(_timezone(args.timezone)).isoformat(),
            "period_timezone": "UTC",
            "source_exists": {
                "hh_ops": local_usage.is_file(),
                "humanizer": humanizer_path.is_file(),
            },
            "diagnostics_days_1": provider_diagnostics(humanizer_path, args.project),
            "days_1": safe_rows(1),
            "days_7": safe_rows(7),
            "days_30": safe_rows(30),
            "note": "Unknown cost is not zero; estimates are not provider invoices.",
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
