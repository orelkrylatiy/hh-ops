from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_vps.py"


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def fixture(tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-b", "main")
    git(upstream, "config", "user.name", "Test")
    git(upstream, "config", "user.email", "test@example.invalid")
    (upstream / "resumes/context").mkdir(parents=True)
    (upstream / "resumes/context/private.md").write_text("local document")
    (upstream / "docs/research").mkdir(parents=True)
    (upstream / "docs/research/resume-recruiter-review-private.md").write_text("private review")
    (upstream / "ops/daily").mkdir(parents=True)
    (upstream / "ops/daily/2026-12-01.json").write_text('{"profiles":{"account-id":{}}}')
    (upstream / "local.py").write_text("old\n")
    (upstream / "shared.py").write_text("base\n")
    git(upstream, "add", ".")
    git(upstream, "commit", "-m", "initial")
    local = tmp_path / "local"
    git(tmp_path, "clone", str(upstream), str(local))
    git(local, "config", "user.name", "Test")
    git(local, "config", "user.email", "test@example.invalid")
    (upstream / ".gitignore").write_text(
        "/resumes/context/*\n/docs/research/resume-recruiter-review-*.md\n/ops/daily/*.json\n"
    )
    git(
        upstream,
        "rm",
        "resumes/context/private.md",
        "docs/research/resume-recruiter-review-private.md",
        "ops/daily/2026-12-01.json",
    )
    (upstream / "shared.py").write_text("upstream\n")
    git(upstream, "add", ".")
    git(upstream, "commit", "-m", "new")
    return upstream, local


def invoke(local):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(local), "--workers-stopped"],
        capture_output=True, text=True, check=False,
        env={**os.environ, "XDG_STATE_HOME": str(local.parent / "state")},
    )


def test_update_preserves_local_changes_and_removed_private_document(tmp_path):
    upstream, local = fixture(tmp_path)
    (local / "local.py").write_text("local edit\n")
    (local / ".env").write_text("secret")
    result = invoke(local)
    assert result.returncode == 0, result.stderr
    assert git(local, "rev-parse", "HEAD") == git(upstream, "rev-parse", "HEAD")
    assert (local / "local.py").read_text() == "local edit\n"
    assert (local / "resumes/context/private.md").read_text() == "local document"
    review = local / "docs/research/resume-recruiter-review-private.md"
    assert review.read_text() == "private review"
    assert (local / "ops/daily/2026-12-01.json").read_text() == '{"profiles":{"account-id":{}}}'
    assert (local / ".env").read_text() == "secret"
    assert "private.md" not in git(local, "ls-files")
    assert "HH Ops VPS update" in git(local, "stash", "list")
    assert git(local, "branch", "--show-current") == "main"


def test_update_stops_on_conflict_without_dropping_stash(tmp_path):
    upstream, local = fixture(tmp_path)
    (local / "shared.py").write_text("local edit\n")
    result = invoke(local)
    assert result.returncode != 0
    assert "Update stopped" in result.stderr
    assert git(local, "rev-parse", "HEAD") == git(upstream, "rev-parse", "HEAD")
    assert "HH Ops VPS update" in git(local, "stash", "list")
    assert "UU shared.py" in git(local, "status", "--short")
    assert (local / "resumes/context/private.md").read_text() == "local document"
    review = local / "docs/research/resume-recruiter-review-private.md"
    assert review.read_text() == "private review"
    assert (local / "ops/daily/2026-12-01.json").read_text() == '{"profiles":{"account-id":{}}}'
