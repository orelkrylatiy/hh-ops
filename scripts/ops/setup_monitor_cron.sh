#!/usr/bin/env bash
# Install only monitoring cron. Leave all application schedules untouched.
set -euo pipefail

SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ROOT="$(cd "${OPS_RUNTIME_ROOT:-$SOURCE}" && pwd)"
DEST="${OPS_MONITOR_DIR:-$HOME/hh-ops-monitoring}"
PYTHON_BIN="${OPS_PYTHON:-$SOURCE/.venv/bin/python}"
SCHEDULE="30 2 * * *"
case "${1:-}" in
    "") ;;
    --every-30-minutes) SCHEDULE="*/30 * * * *" ;;
    --every-2-hours) SCHEDULE="0 */2 * * *" ;;
    *) echo "Usage: $0 [--every-30-minutes|--every-2-hours]" >&2; exit 2 ;;
esac
if (( $# > 1 )); then exit 2; fi
if [[ ! -x "$PYTHON_BIN" || ! -f "$DEST/.git" ]]; then
    echo "monitor cron: install Python environment and monitoring worktree first" >&2
    exit 2
fi
# Cron treats percent and newlines specially. Use ordinary absolute VPS paths.
for path in "$SOURCE" "$ROOT" "$DEST" "$PYTHON_BIN"; do
    if [[ ! "$path" =~ ^/[A-Za-z0-9_./-]+$ ]]; then
        echo "monitor cron: unsupported path" >&2
        exit 2
    fi
done
mkdir -p "$ROOT/logs"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
if ! LC_ALL=C crontab -l > "$TMP/old" 2>"$TMP/error"; then
    if ! grep -qi 'no crontab for' "$TMP/error"; then
        cat "$TMP/error" >&2
        exit 1
    fi
fi
awk -v root="$ROOT" '
    $0 == "# work-optimization ops snapshots" {next}
    /^# ops auto-publish disabled;/ {next}
    index($0, root "/scripts/ops/daily_report.py ") {next}
    index($0, root "/scripts/ops/daily_publish.sh ") {next}
    index($0, root "/scripts/ops/monitor_push.sh") {next}
    /# hh-ops-monitoring$/ {next}
    {print}
' "$TMP/old" > "$TMP/new"
printf '%s OPS_RUNTIME_ROOT=%s OPS_MONITOR_DIR=%s OPS_PYTHON=%s /bin/bash %s/scripts/ops/monitor_push.sh >> %s/logs/ops-monitor.log 2>&1 # hh-ops-monitoring\n' \
    "$SCHEDULE" "$ROOT" "$DEST" "$PYTHON_BIN" "$SOURCE" "$ROOT" >> "$TMP/new"
crontab "$TMP/new"
echo "monitor cron installed: $SCHEDULE (server cron timezone)"
