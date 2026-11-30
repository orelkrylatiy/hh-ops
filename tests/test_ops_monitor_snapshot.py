from __future__ import annotations

import json
import os
import re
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
    with (profile / "secret-account-123-apply.log").open("a") as handle:
        handle.write("📨 Отправили отклик на вакансию https://hh.ru/vacancy/private-id\n".replace("\\n", "\n"))
        handle.write("HH_APPLY_METRIC mode=live event=considered\n")
        handle.write("HH_APPLY_METRIC mode=dry-run event=considered\n")
        handle.write("HH_APPLY_METRIC mode=live event=secret_unknown\n")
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
    profiles = json.loads(daily)["profiles"]
    assert len(profiles) == 1
    alias = next(iter(profiles))
    assert re.fullmatch(r"account-[a-f0-9]{20}", alias)
    assert profiles[alias]["apply"]["sent"] == 1
    assert profiles[alias]["application_observations"] == {
        "live": {"considered": 1}, "dry-run": {"considered": 1}
    }
    assert "secret_unknown" not in daily
    assert profiles[alias]["runs"]["apply"]["started"] == 1
    assert "private-id" not in daily
    assert (root / "logs" / ".monitor-profile-key").stat().st_mode & 0o777 == 0o600
    aliases = subprocess.check_output(
        [sys.executable, str(SCRIPT), "--root", str(root), "--timezone", "UTC", "--show-profile-aliases"],
        text=True,
        env=env,
    )
    assert json.loads(aliases) == {"secret-account-123": alias}
    subprocess.run(proc.args, env=env, check=True, capture_output=True)
    assert alias in json.loads((output / "latest.json").read_text())["profiles"]
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    assert (output / "daily" / f"{yesterday}.json").is_file()
    assert json.loads(daily)["date"] == today.isoformat()


def test_monitor_exports_only_allowlisted_provider_diagnostics(tmp_path):
    root = tmp_path / "runtime"
    (root / "logs").mkdir(parents=True)
    path = tmp_path / "telemetry.jsonl"
    event = {
        "event": "generation",
        "timestamp": datetime.now(UTC).isoformat(),
        "project": "hh-ops",
        "status": "success",
        "provider_attempt_details": [
            {"provider": "deepseek-http", "status": "error", "error": "deepseek-http (HTTP_401)"},
            {"provider": "zai-http", "status": "error", "error": "private-token-xyz"},
            {"provider": "kimi-http", "status": "success"},
            {"provider": "private-provider", "status": "error", "error": "private-provider (private_key)"},
        ],
        "private": "do-not-export-this",
    }
    path.write_text(json.dumps(event) + "\n" + json.dumps({**event, "project": "different"}) + "\n")
    output = tmp_path / "monitor"
    subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), "--output-dir", str(output),
         "--timezone", "UTC", "--humanizer", str(path)],
        check=True, capture_output=True, text=True,
    )
    raw = (output / "llm-usage.json").read_text()
    diagnostics = json.loads(raw)["diagnostics_days_1"]
    assert diagnostics["generation_status"] == {"success": 1}
    assert diagnostics["provider_attempts"] == {
        "deepseek-http": {"HTTP_401": 1},
        "kimi-http": {"success": 1},
        "zai-http": {"other_error": 1},
        "other": {"other_error": 1},
    }
    assert "private-token" not in raw
    assert "private-provider" not in raw
    assert "do-not-export-this" not in raw
