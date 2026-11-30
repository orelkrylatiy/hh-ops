#!/usr/bin/env python3
"""Build a read-only aggregate snapshot for an independent monitoring checkout."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--timezone", default=os.environ.get("OPS_TIMEZONE", DEFAULT_TIMEZONE))
    parser.add_argument("--humanizer", type=Path)
    parser.add_argument("--project", default="hh-ops")
    args = parser.parse_args()
    root = args.root.resolve()
    target = _resolve_date("today", _timezone(args.timezone))
    output = args.output_dir.resolve()
    report = build_report(root, target, args.timezone)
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
    # Model labels are expected to be short identifiers, not arbitrary URLs.
    # Drop unexpected labels rather than exporting potentially sensitive text.
    def safe_rows(days: int) -> list[dict]:
        rows = summarize(
            local_usage, days, prices, humanizer_path=humanizer_path, project=args.project
        )
        return [
            row for row in rows
            if all(
                re.fullmatch(r"[A-Za-z0-9._/-]{1,120}", row[key])
                for key in ("provider", "model", "operation")
            )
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
            "days_1": safe_rows(1),
            "days_7": safe_rows(7),
            "days_30": safe_rows(30),
            "note": "Unknown cost is not zero; estimates are not provider invoices.",
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
