import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from hh_applicant_tool.llm_usage import opencode_usage, record_usage, usage_path


def test_usage_is_metadata_only():
    record_usage(
        "test-http",
        "test-model",
        started=time.monotonic(),
        status="http_success",
        operation="image",
        http_status=200,
        usage={
            "prompt_tokens": 123,
            "completion_tokens": 45,
            "completion_tokens_details": {"reasoning_tokens": 20},
            "secret": "private",
            "debug": 999,
        },
    )
    raw = usage_path().read_text()
    event = json.loads(raw)
    assert event["usage"] == {
        "prompt_tokens": 123,
        "completion_tokens": 45,
        "reasoning_tokens": 20,
    }
    assert "private" not in raw
    assert event["http_status"] == 200


def test_unknown_usage_not_zero():
    record_usage(
        "test-http", "test-model", started=time.monotonic(), status="http_error",
        operation="image", http_status=429,
    )
    event = json.loads(usage_path().read_text())
    assert event["usage"] == {}
    assert event["status"] == "http_error"


def test_opencode_numeric_step_usage():
    event = {
        "type": "step_finish",
        "part": {
            "cost": 0.1,
            "tokens": {"input": 10, "output": 4, "reasoning": 3},
            "text": "private",
        },
    }
    stdout = "\n".join([json.dumps(event), json.dumps(event), "invalid"])
    assert opencode_usage(stdout) == {
        "cost": 0.2,
        "input_tokens": 20,
        "output_tokens": 8,
        "reasoning_tokens": 6,
    }


def test_report_separates_known_estimated_and_unknown(tmp_path):
    record_usage(
        "test-http",
        "model",
        started=time.monotonic(),
        status="http_success",
        operation="image",
        usage={"prompt_tokens": 1000, "completion_tokens": 200, "reasoning_tokens": 50},
    )
    record_usage(
        "test-http",
        "model",
        started=time.monotonic(),
        status="http_error",
        operation="image",
        http_status=429,
    )
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"test-http/model": {"input": 1, "output": 5}}))
    humanizer = tmp_path / "humanizer.jsonl"
    event = {
        "event": "generation",
        "timestamp": datetime.now(UTC).isoformat(),
        "project": "hh-ops",
        "usage_calls": [
            {
                "provider": "deepseek-http",
                "model": "model",
                "status": "error",
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost_usd": 0.001},
            }
        ],
    }
    humanizer.write_text(json.dumps(event) + "\n")
    script = Path(__file__).resolve().parents[1] / "scripts" / "llm_usage_report.py"
    result = subprocess.run(
        [
            sys.executable, str(script), "--days", "1",
            "--prices", str(prices), "--humanizer", str(humanizer),
            "--project", "hh-ops",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "test-http / model / image: requests=2 errors=1" in result.stdout
    assert "estimated_usd=0.002000 (1 calls)" in result.stdout
    assert "unknown_usd_cost=1" in result.stdout
    assert "deepseek-http / model / humanizer: requests=1 errors=1" in result.stdout
    assert "reported_usd=0.001000 (1 calls)" in result.stdout
