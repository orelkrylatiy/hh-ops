"""Read-only aggregate analytics of local HH snapshots."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta

STATES = ("response", "invitation", "interview", "hired", "discard", "other")
APPLY_EVENTS = (
    "considered",
    "routing_skipped",
    "basic_skipped",
    "ai_skipped",
    "already_claimed",
    "send_not_accepted",
    "ai_error",
)


def normalize_state(state: str | None) -> str:
    if state == "rejection":
        return "discard"
    if state == "phone_interview":
        return "interview"
    return state if state is not None and state in STATES else "other"


def empty_states() -> dict[str, int]:
    return dict.fromkeys(STATES, 0)


def state_summary(counts: dict[str, int]) -> dict:
    states = empty_states()
    for state, count in counts.items():
        states[normalize_state(state)] += count
    total = sum(states.values())
    progressed = states["invitation"] + states["interview"] + states["hired"]
    return {
        "total": total,
        "states": states,
        "progress_rate": round(100 * progressed / total, 1) if total else None,
        "rejection_rate": round(100 * states["discard"] / total, 1) if total else None,
    }


def negotiation_cohort(conn: sqlite3.Connection, days: int, today: date | None = None) -> dict:
    """Creation-date cohort grouped by current local status, not event date."""
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=days - 1)
    daily = {
        (start + timedelta(days=offset)).isoformat(): empty_states()
        for offset in range(days)
    }
    for day, state, count in conn.execute(
        """SELECT date(created_at), state, count(*) FROM negotiations
           WHERE date(created_at) BETWEEN ? AND ?
           GROUP BY date(created_at), state""",
        (start.isoformat(), today.isoformat()),
    ):
        daily[day][normalize_state(state)] += int(count)
    counts = empty_states()
    for states in daily.values():
        for key, count in states.items():
            counts[key] += count
    return {
        "from": start.isoformat(),
        "to": today.isoformat(),
        **state_summary(counts),
        "daily": [
            {"day": day, "cnt": sum(states.values()), "states": states}
            for day, states in daily.items()
        ],
    }


def observed_status_changes(conn: sqlite3.Connection, days: int, today: date | None = None) -> dict:
    """Counts of changes observed on sync; no backfill or fabricated dates."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='negotiation_status_counts'"
    ).fetchone()
    if not exists:
        return {"available": False, "states": None}
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=days - 1)
    counts = empty_states()
    for state, count in conn.execute(
        "SELECT state, sum(count) FROM negotiation_status_counts WHERE day BETWEEN ? AND ? GROUP BY state",
        (start.isoformat(), today.isoformat()),
    ):
        counts[normalize_state(state)] += int(count)
    return {"available": True, "states": counts, "from": start.isoformat(), "to": today.isoformat()}
