import json
import time

from hh_applicant_tool.utils.llm_usage import opencode_usage, record_usage, usage_path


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
