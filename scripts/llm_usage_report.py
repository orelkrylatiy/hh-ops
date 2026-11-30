#!/usr/bin/env python3
"""Read local LLM accounting; no network calls or external actions."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hh_applicant_tool.llm_usage import usage_path


def summarize(path: Path, days: int, prices: dict) -> list[dict]:
    cutoff = datetime.now(UTC).date() - timedelta(days=days - 1)
    groups = defaultdict(
        lambda: {
            "requests": 0,
            "errors": 0,
            "usage_known": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "reported_cost_usd": 0.0,
            "reported_cost_calls": 0,
            "native_cost": 0.0,
            "native_cost_calls": 0,
            "estimated_usd": 0.0,
            "estimated_calls": 0,
        }
    )
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                event = json.loads(line)
                if datetime.fromisoformat(event["timestamp"]).astimezone(UTC).date() < cutoff:
                    continue
                provider, model = event["provider"], event["model"]
                key = (provider, model, event["operation"])
                usage = event.get("usage") or {}
                if not isinstance(usage, dict):
                    continue
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            row = groups[key]
            row["requests"] += 1
            if event["status"] not in {"success", "http_success"}:
                row["errors"] += 1
            inp = usage.get("input_tokens", usage.get("prompt_tokens"))
            out = usage.get("output_tokens", usage.get("completion_tokens"))
            if inp is not None and out is not None:
                row["usage_known"] += 1
                row["input_tokens"] += inp
                row["output_tokens"] += out
            row["reasoning_tokens"] += usage.get("reasoning_tokens", 0)
            if "cost" in usage:
                row["native_cost"] += usage["cost"]
                row["native_cost_calls"] += 1
            cost = usage.get("cost_usd")
            if cost is not None:
                row["reported_cost_calls"] += 1
                row["reported_cost_usd"] += cost
            else:
                rate = prices.get(f"{provider}/{model}", {})
                if inp is not None and out is not None and all(
                    isinstance(rate.get(k), (int, float))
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
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be positive")
    if not args.path.is_file():
        print("No usage records yet.")
        return 0
    prices = json.loads(args.prices.read_text()) if args.prices else {}
    for row in summarize(args.path, args.days, prices):
        known = row["reported_cost_calls"]
        estimated = row["estimated_calls"]
        unknown = row["requests"] - known - estimated
        print(
            f"{row['provider']} / {row['model']} / {row['operation']}: "
            f"requests={row['requests']} errors={row['errors']} "
            f"input={row['input_tokens']} output={row['output_tokens']} "
            f"reasoning={row['reasoning_tokens']} usage_known={row['usage_known']} "
            f"reported_usd={row['reported_cost_usd']:.6f} ({known} calls) "
            f"estimated_usd={row['estimated_usd']:.6f} ({estimated} calls) "
            f"native_cost={row['native_cost']:.6f} ({row['native_cost_calls']} calls; currency unspecified) "
            f"unknown_usd_cost={unknown}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
