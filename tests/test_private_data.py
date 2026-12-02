from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "private_data.py"


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True)


def init(root):
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")


def run(root, *args, env=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        capture_output=True, text=True, env=env, check=False,
    )


def test_untrack_preserves_local_file(tmp_path):
    root = tmp_path / "source"
    init(root)
    context = root / "resumes/context/private.md"
    context.parent.mkdir(parents=True)
    context.write_text("personal context")
    (root / ".gitignore").write_text("/resumes/context/*\n")
    git(root, "add", ".gitignore")
    git(root, "add", "-f", "resumes/context/private.md")
    git(root, "commit", "-m", "fixture")
    assert "resumes/context/private.md" in run(root, "audit").stdout
    result = run(root, "untrack")
    assert result.returncode == 0, result.stderr
    assert context.read_text() == "personal context"
    assert "resumes/context/private.md" not in git(root, "ls-files")
    assert "D\tresumes/context/private.md" in git(root, "diff", "--cached", "--name-status")


def test_untrack_preserves_private_recruiter_review(tmp_path):
    root = tmp_path / "source"
    init(root)
    review = root / "docs/research/resume-recruiter-review-private.md"
    review.parent.mkdir(parents=True)
    review.write_text("private review")
    (root / ".gitignore").write_text("/docs/research/resume-recruiter-review-*.md\n")
    git(root, "add", ".gitignore")
    git(root, "add", "-f", str(review.relative_to(root)))
    git(root, "commit", "-m", "fixture")
    assert "docs/research/resume-recruiter-review-private.md" in run(root, "audit").stdout
    result = run(root, "untrack")
    assert result.returncode == 0, result.stderr
    assert review.read_text() == "private review"
    assert "resume-recruiter-review-private.md" not in git(root, "ls-files")


def test_untrack_preserves_raw_ops_snapshot(tmp_path):
    root = tmp_path / "source"
    init(root)
    snapshot = root / "ops/daily/2026-12-01.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text('{"profiles":{"account-id":{"sent":2}}}')
    (root / ".gitignore").write_text("/ops/daily/*.json\n/ops/latest.json\n")
    git(root, "add", ".gitignore")
    git(root, "add", "-f", str(snapshot.relative_to(root)))
    git(root, "commit", "-m", "fixture")
    assert "ops/daily/2026-12-01.json" in run(root, "audit").stdout
    result = run(root, "untrack")
    assert result.returncode == 0, result.stderr
    assert snapshot.exists()
    assert "ops/daily/2026-12-01.json" not in git(root, "ls-files")


def test_copy_requires_private_and_never_copies_credentials(tmp_path):
    source, dest = tmp_path / "source", tmp_path / "dest"
    init(source)
    init(dest)
    git(dest, "remote", "add", "origin", "https://github.com/example/private.git")
    context = source / "resumes/context/private.md"
    context.parent.mkdir(parents=True)
    context.write_text("personal context")
    review = source / "docs/research/resume-recruiter-review-private.md"
    review.parent.mkdir(parents=True)
    review.write_text("private review")
    snapshot = source / "ops/latest.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text('{"profiles":{"account-id":{"sent":2}}}')
    (source / ".env").write_text("API_KEY=never-copy")
    (source / "resumes/context/link.md").symlink_to(source / ".env")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\necho "$TEST_VISIBILITY"\n')
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "TEST_VISIBILITY": "PUBLIC"}
    assert run(source, "copy", "--dest", str(dest), env=env).returncode != 0
    assert not (dest / "resumes").exists()
    env["TEST_VISIBILITY"] = "PRIVATE"
    result = run(source, "copy", "--dest", str(dest), env=env)
    assert result.returncode == 0, result.stderr
    assert (dest / "resumes/context/private.md").read_text() == "personal context"
    copied_review = dest / "docs/research/resume-recruiter-review-private.md"
    assert copied_review.read_text() == "private review"
    assert not (dest / "ops/latest.json").exists()
    assert not (dest / ".env").exists()
    assert not (dest / "resumes/context/link.md").exists()
    assert git(dest, "ls-files") == ""
    context.write_text("changed")
    assert run(source, "copy", "--dest", str(dest), env=env).returncode != 0
    assert (dest / "resumes/context/private.md").read_text() == "personal context"
