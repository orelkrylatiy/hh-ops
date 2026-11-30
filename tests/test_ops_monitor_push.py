from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "monitor_push.sh"


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.mark.parametrize("dirty", [False, True])
def test_monitor_push_does_not_modify_runtime_checkout(tmp_path, dirty):
    if not shutil.which("flock"):
        pytest.skip("monitor publisher requires Linux flock")
    runtime = tmp_path / "runtime"
    scripts = runtime / "scripts" / "ops"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
    (runtime / "local-settings.txt").write_text("private runtime settings")
    git(runtime, "init", "-b", "main")
    git(runtime, "config", "user.name", "Test")
    git(runtime, "config", "user.email", "test@example.invalid")
    (runtime / "README.md").write_text("monitor")
    git(runtime, "add", "README.md")
    git(runtime, "commit", "-m", "initial")
    git(runtime, "remote", "add", "origin", "https://github.com/example/monitor.git")
    dest = tmp_path / "monitor"
    git(runtime, "worktree", "add", "-b", "monitoring", str(dest))
    initial = git(dest, "rev-parse", "HEAD")
    if dirty:
        (dest / "unexpected.txt").write_text("not a report")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    real_git = shutil.which("git")
    wrapper = fake_bin / "git"
    wrapper.write_text(
        '#!/bin/bash\n'
        'printf "%s\\n" "$*" >> "$COMMANDS"\n'
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == push ]]; then exit 1; fi\n'
        'done\n'
        f'exec "{real_git}" "$@"\n'
    )
    collector = fake_bin / "collector"
    collector.write_text(
        '#!/bin/bash\n'
        'out="${@: -1}"\n'
        'mkdir -p "$out/daily"\n'
        'for name in latest.json runtime.json llm-usage.json daily/2026-01-01.json daily/2026-01-02.json; do\n'
        '  echo "{}" > "$out/$name"\n'
        'done\n'
    )
    for path in (wrapper, collector):
        path.chmod(0o755)
    commands = tmp_path / "commands"
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "OPS_MONITOR_DIR": str(dest),
        "OPS_PYTHON": str(collector),
        "COMMANDS": str(commands),
    }
    proc = subprocess.run(
        ["bash", str(scripts / SCRIPT.name)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert (runtime / "local-settings.txt").read_text() == "private runtime settings"
    recorded = commands.read_text().splitlines()
    assert not any(" pull " in line or " fetch " in line or " reset " in line for line in recorded)
    assert git(runtime, "branch", "--show-current") == "main"
    assert git(runtime, "rev-parse", "HEAD") == initial
    if dirty:
        assert git(dest, "rev-parse", "HEAD") == initial
        assert not any(" push " in line for line in recorded)
    else:
        assert git(dest, "rev-parse", "HEAD") != initial
        assert set(git(dest, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()) == {
            "ops/latest.json", "ops/runtime.json", "ops/llm-usage.json", "ops/daily/2026-01-01.json", "ops/daily/2026-01-02.json"
        }
        assert git(dest, "status", "--porcelain") == ""
        assert any(" push " in line for line in recorded)
