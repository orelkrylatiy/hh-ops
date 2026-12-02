#!/usr/bin/env python3
"""Fast-forward a stopped HH Ops checkout, preserving local work and documents."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def git(root: Path, *args: str, capture: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        stdout=subprocess.PIPE if capture else None,
        text=True,
    )
    return result.stdout.strip() if capture else ""


def paths(root: Path, *args: str) -> list[str]:
    return [
        os.fsdecode(value)
        for value in subprocess.check_output(["git", "-C", str(root), *args]).split(b"\0")
        if value
    ]


def private_document(name: str) -> bool:
    # Preserve deleted local documents, not obsolete public monitoring JSON.
    recruiter_review = (
        name.startswith("docs/research/resume-recruiter-review-")
        and name.endswith(".md")
    )
    ops_snapshot = name.startswith("ops/daily/") and name.endswith(".json")
    private_prefix = name.startswith(
        ("resumes/", "config/", "output/", "backups/", "logs/")
    )
    return (
        private_prefix
        or recruiter_review
        or ops_snapshot
        or name in {".env", ".profiles"}
        or name.startswith(".env.")
        or (name.startswith("prompts/") and name.endswith((".local.md", ".local.txt")))
    ) and name not in {"resumes/context/README.md", "config/.gitkeep", ".env.example"}


def backup_removed(root: Path, backup: Path) -> list[str]:
    saved = []
    for name in paths(root, "diff", "--no-renames", "--name-only", "--diff-filter=D", "-z", "HEAD", "origin/main"):
        if not private_document(name):
            continue
        src = root / name
        if not src.exists() and not src.is_symlink():
            continue
        if src.is_symlink() or not src.is_file() or src.resolve() != src:
            raise ValueError(f"Cannot safely back up non-regular private path: {name}")
        dst = backup / name
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(src, dst)
        dst.chmod(0o600)
        saved.append(name)
    return saved


def restore_removed(root: Path, backup: Path, saved: list[str]) -> None:
    for name in saved:
        dst = root / name
        if dst.exists() or dst.is_symlink():
            continue
        if dst.resolve() != dst:
            raise ValueError(f"Refusing restore through symlink: {name}")
        ignored = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "--no-index", "--quiet", "--", name],
            check=False,
        )
        if ignored.returncode != 0:
            raise ValueError(f"Restoration requires an ignore rule: {name}; backup retained")
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as target, (backup / name).open("rb") as source:
            shutil.copyfileobj(source, target)


def update(root: Path, *, setup_monitoring: bool) -> None:
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("Run against the HH Ops checkout root.")
    if git(root, "branch", "--show-current") != "main":
        raise ValueError("Expected main; refusing to switch branches automatically.")
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        if Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
            raise ValueError("Finish the current Git operation first.")
    if paths(root, "diff", "--cached", "--name-only", "-z"):
        raise ValueError("Staged changes present; review the index before updating.")
    git(root, "fetch", "origin", capture=False)
    git(root, "merge-base", "--is-ancestor", "HEAD", "origin/main")
    state = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
    recovery = state / "hh-ops" / "vps-updates"
    recovery.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = Path(tempfile.mkdtemp(prefix="update-", dir=recovery))
    print(f"Local recovery directory (0700): {backup}", flush=True)
    (backup / "previous-head").write_text(git(root, "rev-parse", "HEAD") + "\n")
    saved = backup_removed(root, backup)
    stash = ""
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        git(root, "stash", "push", "-m", "HH Ops VPS update (local only)", capture=False)
        stash = git(root, "rev-parse", "refs/stash")
        (backup / "stash-sha").write_text(stash + "\n")
        print(f"Local stash preserved: {stash}", flush=True)

    git(root, "merge", "--ff-only", "--no-overwrite-ignore", "origin/main", capture=False)
    try:
        if stash:
            git(root, "stash", "apply", stash, capture=False)
    finally:
        # Even if the stash has conflicts, never silently lose documents removed
        # by an earlier upstream cleanup. Do not overwrite any conflict files.
        restore_removed(root, backup, saved)

    git(root, "status", "--short", "--branch", capture=False)
    if not setup_monitoring:
        return
    python = root / ".venv/bin/python"
    if not python.is_file():
        raise ValueError("Expected the existing .venv/bin/python on the VPS.")
    subprocess.run(
        [str(python), "-m", "pip", "install", "-e", ".[playwright,pillow]"],
        cwd=root,
        check=True,
    )
    dest = Path(os.environ.get("OPS_MONITOR_DIR", str(Path.home() / "hh-ops-monitoring"))).expanduser().resolve()
    if not dest.exists():
        git(root, "fetch", "origin", "refs/heads/monitoring:refs/remotes/origin/monitoring", capture=False)
        branches = git(root, "branch", "--list", "monitoring")
        if branches:
            git(root, "worktree", "add", str(dest), "monitoring", capture=False)
        else:
            git(root, "worktree", "add", "-b", "monitoring", str(dest), "origin/monitoring", capture=False)
    env = {**os.environ, "OPS_RUNTIME_ROOT": str(root), "OPS_MONITOR_DIR": str(dest), "OPS_PYTHON": str(python)}
    subprocess.run(["bash", "scripts/ops/monitor_push.sh"], cwd=root, env=env, check=True)
    subprocess.run(
        ["bash", "scripts/ops/setup_monitor_cron.sh", "--every-2-hours"],
        cwd=root,
        env=env,
        check=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--workers-stopped", action="store_true", help="Confirm runtime jobs are stopped")
    parser.add_argument("--setup-monitoring", action="store_true", help="Install dependencies, worktree and cron")
    args = parser.parse_args()
    if not args.workers_stopped:
        parser.error("Stop the HH workers and pause their scheduler first; then confirm --workers-stopped.")
    try:
        update(args.root.resolve(), setup_monitoring=args.setup_monitoring)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(
            1,
            f"Update stopped: {exc}\n"
            "Inspect git status and the printed local recovery directory. "
            "Do not reset, clean or drop the stash. No local code was pushed.\n",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
