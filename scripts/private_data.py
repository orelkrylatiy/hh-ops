#!/usr/bin/env python3
"""Audit or preserve local private documents. Never commit or push."""

from __future__ import annotations

import argparse
import filecmp
import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(root), *args])


def tracked_private(root: Path) -> list[str]:
    return [
        os.fsdecode(item)
        for item in git(root, "ls-files", "-z").split(b"\0")
        if item and is_private_path(os.fsdecode(item))
    ]


def is_private_path(name: str) -> bool:
    path = PurePosixPath(name)
    if path.parent == PurePosixPath("ops/daily") and path.suffix == ".json":
        return True
    if name in {"ops/latest.json", "ops/runtime.json", "ops/llm-usage.json"}:
        return True
    if (
        path.parent == PurePosixPath("docs/research")
        and path.name.startswith("resume-recruiter-review-")
        and path.suffix == ".md"
    ):
        return True
    if name in {"resumes/context/README.md", "config/.gitkeep", ".env.example"}:
        return False
    if name.startswith(
        ("resumes/context/", "resumes/downloaded/", "resumes/variants/",
         "config/", "logs/", "backups/", "output/", "tmp/")
    ):
        return True
    if name == ".profiles" or name == ".env" or name.startswith(".env."):
        return True
    if path.name.endswith((".local.txt", ".local.md")) and name.startswith("prompts/"):
        return True
    return ".bak-" in path.name or ".before-" in path.name


def untrack(root: Path) -> None:
    paths = tracked_private(root)
    if not paths:
        print("No tracked private paths in the supported categories.")
        return
    for name in paths:
        check = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "--no-index", "--quiet", "--", name],
            check=False,
        )
        if check.returncode:
            raise ValueError(f"Path is not ignored; update .gitignore first: {name}")
        if not (root / name).is_file():
            raise ValueError(f"Restore the local file from a trusted backup first: {name}")
    # Without -f: Git must reject incompatible staged/working-tree changes.
    subprocess.run(
        ["git", "-C", str(root), "--literal-pathspecs", "rm", "--cached", "--", *paths],
        check=True,
    )
    print("Index removals staged; local files retained. Review before committing.")


def verified_private_clone(root: Path, dest: Path) -> None:
    if dest.is_relative_to(root) or root.is_relative_to(dest):
        raise ValueError("Use a separate private clone outside the public working tree.")
    if not (dest / ".git").is_dir():
        raise ValueError("Destination must be a standalone Git clone.")
    if Path(os.fsdecode(git(dest, "rev-parse", "--show-toplevel")).strip()).resolve() != dest:
        raise ValueError("Destination must be the root of the private clone.")
    url = os.fsdecode(git(dest, "remote", "get-url", "--push", "--all", "origin")).strip()
    match = re.fullmatch(
        r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
        url,
    )
    if not match:
        raise ValueError("Expected exactly one GitHub origin push URL.")
    repository = match.group(1).removesuffix(".git")
    visibility = subprocess.check_output(
        ["gh", "repo", "view", repository, "--json", "visibility", "--jq", ".visibility"],
        text=True,
    ).strip()
    if visibility != "PRIVATE":
        raise ValueError("Destination visibility is not PRIVATE; refusing to copy.")


def regular_without_symlink(base: Path, relative: Path) -> bool:
    current = base
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return False
    return current.is_file()


def selected_documents(root: Path, *, include_pdfs: bool) -> list[Path]:
    candidates = []
    for folder, suffixes in (
        ("resumes/context", {".md", ".txt"}),
        ("resumes/variants", {".toml", ".md", ".txt"}),
    ):
        candidates.extend(
            p for p in (root / folder).rglob("*")
            if p.suffix.lower() in suffixes and p.name != "README.md"
        )
    candidates.extend((root / "docs/research").glob("resume-recruiter-review-*.md"))
    candidates.extend((root / "prompts").glob("*.local.txt"))
    candidates.extend((root / "prompts").glob("*.local.md"))
    if include_pdfs:
        for folder in ("resumes/downloaded", "output/pdf"):
            candidates.extend((root / folder).rglob("*.pdf"))
    return sorted(
        p.relative_to(root)
        for p in set(candidates)
        if regular_without_symlink(root, p.relative_to(root))
    )


def copy_private(root: Path, dest: Path, *, include_pdfs: bool) -> None:
    verified_private_clone(root, dest)
    paths = selected_documents(root, include_pdfs=include_pdfs)
    pending = []
    for relative in paths:
        target = dest / relative
        current = dest
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"Symlink destination refused: {relative}")
        if target.exists():
            if not target.is_file() or not filecmp.cmp(root / relative, target, shallow=False):
                raise ValueError(f"Destination differs; reconcile manually: {relative}")
        else:
            pending.append(relative)
    for relative in pending:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as output, (root / relative).open("rb") as source:
            shutil.copyfileobj(source, output)
    print(f"Copied {len(pending)} documents; {len(paths) - len(pending)} already identical.")
    print("No Git commit or push performed. Review the private checkout before staging.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("audit", help="List tracked private paths, not contents")
    sub.add_parser("untrack", help="Stage index removals without deleting files")
    export = sub.add_parser("copy", help="Copy selected documents to a verified private clone")
    export.add_argument("--dest", type=Path, required=True)
    export.add_argument("--include-pdfs", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel")).strip()).resolve() != root:
            raise ValueError("--root must be a Git checkout root")
        if args.action == "audit":
            paths = tracked_private(root)
            for path in paths:
                print(path)
            print(f"Tracked private paths in supported categories: {len(paths)}")
        elif args.action == "untrack":
            untrack(root)
        else:
            copy_private(root, args.dest.expanduser().resolve(), include_pdfs=args.include_pdfs)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Private data operation refused or failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
