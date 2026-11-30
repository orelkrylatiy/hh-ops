#!/usr/bin/env bash
# Push only generated aggregates from a dedicated PRIVATE monitoring checkout.
# Never pull, fetch, reset, or install anything in the running HH Ops checkout.
set -euo pipefail

SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ROOT="$(cd "${OPS_RUNTIME_ROOT:-$SOURCE}" && pwd)"
DEST="${OPS_MONITOR_DIR:-$HOME/hh-ops-monitoring}"
PYTHON_BIN="${OPS_PYTHON:-$SOURCE/.venv/bin/python}"
BRANCH="${OPS_MONITOR_BRANCH:-main}"

cd "$ROOT"
DEST="$(cd "$DEST" && pwd)"
if [[ "$DEST" == "$ROOT" || "$DEST" == "$ROOT/"* || "$DEST" == "$SOURCE" || "$DEST" == "$SOURCE/"* ]]; then
    echo "monitor: use a separate checkout outside HH Ops" >&2
    exit 2
fi
if [[ "$(git -C "$DEST" rev-parse --show-toplevel)" != "$DEST" || ! -d "$DEST/.git" ]]; then
    echo "monitor: destination must be a standalone Git clone" >&2
    exit 2
fi
if [[ "$(git -C "$DEST" branch --show-current)" != "$BRANCH" ]]; then
    echo "monitor: unexpected destination branch" >&2
    exit 2
fi
# Serialize only monitoring publishers, not application workers.
exec 9>"$DEST/.git/ops-monitor.lock"
if ! flock -n 9; then
    echo "monitor: another publisher is running"
    exit 0
fi
if [[ -n "$(git -C "$DEST" status --porcelain)" ]]; then
    echo "monitor: destination has local changes; not publishing" >&2
    exit 2
fi
# Check the actual push target, not a possibly unrelated default gh remote.
URL="$(git -C "$DEST" remote get-url --push --all origin)"
if [[ "$URL" =~ ^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$ || "$URL" =~ ^git@github\.com:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$ ]]; then
    REPO="${BASH_REMATCH[1]%.git}"
else
    echo "monitor: unsupported GitHub origin URL" >&2
    exit 2
fi
if ! command -v gh >/dev/null || [[ "$(gh repo view "$REPO" --json visibility --jq .visibility)" != "PRIVATE" ]]; then
    echo "monitor: cannot verify PRIVATE visibility; not publishing" >&2
    exit 2
fi
# A failed or rejected push leaves a local commit. The next invocation
# may push it together with a fresh snapshot; never force-push.
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
"$PYTHON_BIN" "$SOURCE/scripts/ops/monitor_snapshot.py" --root "$ROOT" --output-dir "$TMP"

if [[ -L "$DEST/daily" || -L "$DEST/latest.json" || -L "$DEST/runtime.json" || -L "$DEST/llm-usage.json" ]]; then
    echo "monitor: refusing symlink destinations" >&2
    exit 2
fi
mkdir -p "$DEST/daily"
REPORT="$(basename "$(find "$TMP/daily" -maxdepth 1 -type f -name '*.json' -print -quit)")"
if [[ ! "$REPORT" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}\.json$ || -L "$DEST/daily/$REPORT" ]]; then
    echo "monitor: invalid report destination" >&2
    exit 2
fi
for file in latest.json runtime.json llm-usage.json "daily/$REPORT"; do
    cp -- "$TMP/$file" "$DEST/$file"
done
FILES=(latest.json runtime.json llm-usage.json "daily/$REPORT")
git -C "$DEST" add -- "${FILES[@]}"
if ! git -C "$DEST" diff --cached --quiet -- "${FILES[@]}"; then
    git -C "$DEST" -c core.hooksPath=/dev/null commit -m "ops: aggregate monitoring snapshot" -- "${FILES[@]}"
fi
git -C "$DEST" -c core.hooksPath=/dev/null push --no-follow-tags origin "HEAD:refs/heads/$BRANCH"
echo "monitor: aggregate snapshot published"
