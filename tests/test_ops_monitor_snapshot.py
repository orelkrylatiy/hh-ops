from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "monitor_snapshot.py"


def test_monitor_exports_aggregates_only(tmp_path):
    root = tmp_path / "runtime"
    logs = root / "logs"
    logs.mkdir(parents=True)
    event = {
        "timestamp": datetime.now(UTC).isoformat(),
        "provider": "kimi-http",
        "model": "private-model-secret",
        "operation": "text",
        "status": "http_success",
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        "private": "do-not-export-this",
    }
    usage = logs / "llm-usage.jsonl"
    usage.write_text(json.dumps(event) + "\n")
    profile = root / "logs" / "profiles"
    profile.mkdir()
    (profile / "secret-account-123-apply.log").write_text(
        f"[{datetime.now(UTC):%Y-%m-%d %H:%M:%S}] "
        "HH_RUN_START profile=secret-account-123 command=apply mode=live\n"
    )
    output = tmp_path / "monitor"
    env = {
        **os.environ,
        "CONFIG_DIR": str(root / "config"),
        "HH_LLM_USAGE_PATH": str(usage),
    }
    proc = subprocess.run(
        [
            sys.executable, str(SCRIPT), "--root", str(root),
            "--output-dir", str(output), "--timezone", "UTC",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert (output / "latest.json").is_file()
    assert (output / "runtime.json").is_file()
    report = json.loads((output / "llm-usage.json").read_text())
    assert report["days_1"][0]["input_tokens"] == 10
    assert report["days_1"][0]["requests"] == 1
    assert "do-not-export-this" not in (output / "llm-usage.json").read_text()
    assert report["days_1"][0]["model"] == "other"
    assert "private-model-secret" not in (output / "llm-usage.json").read_text()
    daily = (output / "latest.json").read_text()
    assert "secret-account-123" not in daily
    assert "profiles" not in json.loads(daily)
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    assert (output / "daily" / f"{yesterday}.json").is_file()
    assert json.loads(daily)["date"] == today.isoformat()
