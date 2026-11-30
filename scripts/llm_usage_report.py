#!/usr/bin/env python3
"""Read local LLM accounting; no network calls or external actions."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from humanizer_framework.telemetry import safe_usage

from hh_applicant_tool.llm_usage import usage_path


def read_events(path: Path, *, framework: bool = False, project: str | None = None) -> Iterator[dict]:
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if not framework:
                yield event
                continue
            if event.get("event") != "generation" or (project and event.get("project") != project):
                continue
            calls = event.get("usage_calls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if isinstance(call, dict):
                    yield {
                        **call,
                        "timestamp": event.get("timestamp"),
                        "operation": "humanizer",
                        "status": call.get("status", "success"),
                    }


def summarize(
    path: Path,
    days: int,
    prices: dict,
    *,
    humanizer_path: Path | None = None,
    project: str | None = None,
) -> list[dict]:
    cutoff = datetime.now(UTC).date() - timedelta(days=days - 1)
    groups = defaultdict(
        lambda: {
            "requests": 0,
            "errors": 0,
            "usage_known": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "reported_cost_usd": 0.0,
            "reported_cost_calls": 0,
            "native_cost": 0.0,
            "native_cost_calls": 0,
            "estimated_usd": 0.0,
            "estimated_calls": 0,
        }
    )
    from itertools import chain

    events = read_events(path)
    if humanizer_path is not None and humanizer_path.resolve() != path.resolve():
        events = chain(events, read_events(humanizer_path, framework=True, project=project))
    for event in events:
        try:
            if datetime.fromisoformat(event["timestamp"]).astimezone(UTC).date() < cutoff:
                continue
            provider, model = event["provider"], event["model"]
            key = (provider, model, event["operation"])
            if not all(isinstance(value, str) for value in key):
                continue
            usage = safe_usage(event.get("usage"))
            status = event["status"]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        row = groups[key]
        row["requests"] += 1
        if status not in {"success", "http_success"}:
            row["errors"] += 1
        inp = usage.get("input_tokens", usage.get("prompt_tokens"))
        out = usage.get("output_tokens", usage.get("completion_tokens"))
        if inp is not None:
            row["input_tokens"] += inp
        if out is not None:
            row["output_tokens"] += out
        if inp is not None and out is not None:
            row["usage_known"] += 1
        row["total_tokens"] += usage.get(
            "total_tokens", inp + out if inp is not None and out is not None else 0
        )
        for field in (
            "reasoning_tokens", "cached_tokens", "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            row[field] += usage.get(field, 0)
        if "cost" in usage:
            row["native_cost"] += usage["cost"]
            row["native_cost_calls"] += 1
        cost = usage.get("cost_usd")
        if cost is not None:
            row["reported_cost_calls"] += 1
            row["reported_cost_usd"] += cost
        else:
            rate = prices.get(f"{provider}/{model}", {})
            if isinstance(rate, dict) and inp is not None and out is not None and all(
                isinstance(rate.get(k), (int, float))
                and not isinstance(rate[k], bool)
                and math.isfinite(rate[k])
                and rate[k] >= 0
                for k in ("input", "output")
            ):
                row["estimated_calls"] += 1
                row["estimated_usd"] += (inp * rate["input"] + out * rate["output"]) / 1e6
    return [
        {"provider": p, "model": m, "operation": o, **row}
        for (p, m, o), row in sorted(groups.items())
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=1)
    parser.add_argument("--path", type=Path, default=usage_path())
    parser.add_argument("--prices", type=Path)
    parser.add_argument("--humanizer", type=Path, help="Optional Humanizer generation JSONL")
    parser.add_argument("--project", help="Filter Humanizer events by project")
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be positive")
    prices = json.loads(args.prices.read_text()) if args.prices else {}
    if not isinstance(prices, dict):
        parser.error("--prices must contain a JSON object")
    rows = summarize(
        args.path, args.days, prices, humanizer_path=args.humanizer, project=args.project
    )
    if not rows:
        print("No usage records for the selected period.")
    for row in rows:
        known = row["reported_cost_calls"]
        estimated = row["estimated_calls"]
        unknown = row["requests"] - known - estimated
        print(
            f"{row['provider']} / {row['model']} / {row['operation']}: "
            f"requests={row['requests']} errors={row['errors']} "
            f"input={row['input_tokens']} output={row['output_tokens']} "
            f"total={row['total_tokens']} reasoning={row['reasoning_tokens']} "
            f"cached={row['cached_tokens']} cache_read={row['cache_read_input_tokens']} "
            f"cache_write={row['cache_creation_input_tokens']} usage_known={row['usage_known']} "
            f"reported_usd={row['reported_cost_usd']:.6f} ({known} calls) "
            f"estimated_usd={row['estimated_usd']:.6f} ({estimated} calls) "
            f"native_cost={row['native_cost']:.6f} ({row['native_cost_calls']} calls; currency unspecified) "
            f"unknown_usd_cost={unknown}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
