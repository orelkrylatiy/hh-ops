from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "setup_monitor_cron.sh"


def test_monitor_cron_replaces_only_monitoring_jobs(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    dest = tmp_path / "monitor"
    dest.mkdir()
    (dest / ".git").write_text("gitdir: test\n")
    schedule = tmp_path / "crontab.txt"
    app_job = f"0 6 * * * /bin/bash {root}/scripts/scheduled-cycle.sh"
    unrelated_job = "15 1 * * * /usr/bin/true"
    schedule.write_text(
        f"{app_job}\n{unrelated_job}\n"
        "# work-optimization ops snapshots\n"
        f"20 2 * * * python3 {root}/scripts/ops/daily_report.py --date yesterday\n"
        f"30 2 * * * bash {root}/scripts/ops/daily_publish.sh yesterday\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "crontab"
    fake.write_text(
        '#!/bin/bash\n'
        'if [[ "$1" == -l ]]; then cat "$CRON_TEST_FILE"; else cp "$1" "$CRON_TEST_FILE"; fi\n'
    )
    fake.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "OPS_RUNTIME_ROOT": str(root),
        "OPS_MONITOR_DIR": str(dest),
        "OPS_PYTHON": sys.executable,
        "CRON_TEST_FILE": str(schedule),
    }
    for args in ([], [], ["--every-30-minutes"], ["--every-2-hours"]):
        subprocess.run(["bash", str(SCRIPT), *args], env=env, check=True)
        lines = schedule.read_text().splitlines()
        assert app_job in lines
        assert unrelated_job in lines
        assert len(lines) == 3
        assert lines[-1].endswith("# hh-ops-monitoring")
        expected = {"--every-30-minutes": "*/30 ", "--every-2-hours": "0 */2 ", "": "30 2 "}
        assert lines[-1].startswith(expected[args[0] if args else ""])
        assert "daily_publish.sh" not in schedule.read_text()
