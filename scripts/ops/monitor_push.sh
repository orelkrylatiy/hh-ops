#!/usr/bin/env bash
# Push anonymous aggregates from a separate worktree of the same repository.
# No pull, fetch, reset, install, or branch switch in the running checkout.
set -euo pipefail

SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ROOT="$(cd "${OPS_RUNTIME_ROOT:-$SOURCE}" && pwd)"
DEST="${OPS_MONITOR_DIR:-$HOME/hh-ops-monitoring}"
PYTHON_BIN="${OPS_PYTHON:-$SOURCE/.venv/bin/python}"
BRANCH=monitoring

cd "$ROOT"
DEST="$(cd "$DEST" && pwd)"
if [[ "$DEST" == "$ROOT" || "$DEST" == "$ROOT/"* || "$DEST" == "$SOURCE" || "$DEST" == "$SOURCE/"* ]]; then
    echo "monitor: use a separate worktree outside HH Ops" >&2
    exit 2
fi
if [[ "$(git -C "$DEST" rev-parse --show-toplevel)" != "$DEST" || ! -f "$DEST/.git" ]]; then
    echo "monitor: destination must be a linked Git worktree" >&2
    exit 2
fi
ROOT_GIT="$(git -C "$ROOT" rev-parse --path-format=absolute --git-common-dir)"
DEST_GIT="$(git -C "$DEST" rev-parse --path-format=absolute --git-common-dir)"
if [[ "$ROOT_GIT" != "$DEST_GIT" || "$(git -C "$DEST" branch --show-current)" != "$BRANCH" ]]; then
    echo "monitor: expected monitoring worktree of runtime repository" >&2
    exit 2
fi
# Serialize publishers across this repository's worktrees, not HH workers.
exec 9>"$DEST_GIT/ops-monitor.lock"
if ! flock -n 9; then
    echo "monitor: another publisher is running"
    exit 0
fi
if [[ -n "$(git -C "$DEST" status --porcelain --untracked-files=all)" ]]; then
    echo "monitor: destination has local changes; not publishing" >&2
    exit 2
fi
# This branch is initialized with only a README and generated aggregate JSONs.
# Never stage or push a worktree containing runtime source or backup files.
while IFS= read -r path; do
    if [[ ! "$path" =~ ^(README\.md|ops/(latest|runtime|llm-usage)\.json|ops/daily/[0-9]{4}-[0-9]{2}-[0-9]{2}\.json)$ ]]; then
        echo "monitor: unexpected tracked path; not publishing" >&2
        exit 2
    fi
done < <(git -C "$DEST" ls-files)
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
"$PYTHON_BIN" "$SOURCE/scripts/ops/monitor_snapshot.py" --root "$ROOT" --output-dir "$TMP"

if [[ -L "$DEST/ops" || -L "$DEST/ops/daily" ]]; then
    echo "monitor: refusing symlink destinations" >&2
    exit 2
fi
mkdir -p "$DEST/ops/daily"
FILES=(ops/latest.json ops/runtime.json ops/llm-usage.json)
shopt -s nullglob
REPORTS=("$TMP"/daily/*.json)
if (( ${#REPORTS[@]} == 0 )); then
    echo "monitor: no daily reports produced" >&2
    exit 2
fi
for report in "${REPORTS[@]}"; do
    name="$(basename "$report")"
    if [[ ! "$name" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}\.json$ ]]; then
        echo "monitor: invalid report destination" >&2
        exit 2
    fi
    FILES+=("ops/daily/$name")
done
for file in "${FILES[@]}"; do
    if [[ -L "$DEST/$file" ]]; then
        echo "monitor: refusing symlink destinations" >&2
        exit 2
    fi
    cp -- "$TMP/${file#ops/}" "$DEST/$file"
done
git -C "$DEST" add -- "${FILES[@]}"
if ! git -C "$DEST" diff --cached --quiet -- "${FILES[@]}"; then
    git -C "$DEST" -c core.hooksPath=/dev/null commit -m "ops: aggregate monitoring snapshot" -- "${FILES[@]}"
fi
# Rejected push leaves local commits intact. No force-push or auto-merge.
GIT_TERMINAL_PROMPT=0 git -C "$DEST" -c core.hooksPath=/dev/null push --no-follow-tags origin "HEAD:refs/heads/$BRANCH"
echo "monitor: aggregate snapshot published"
