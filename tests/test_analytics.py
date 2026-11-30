from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from hh_applicant_tool.analytics import negotiation_cohort, observed_status_changes
from hh_applicant_tool.storage.utils import init_db


def test_cohort_and_observed_changes_are_separate():
    with sqlite3.connect(":memory:") as conn:
        init_db(conn)
        today = datetime.now(UTC).date().isoformat()
        conn.executemany(
            "INSERT INTO negotiations(id,state,vacancy_id,chat_id,created_at) VALUES(?,?,?,?,?)",
            [(1, "response", 1, 1, today), (2, "rejection", 2, 2, today),
             (3, "invitation", 3, 3, "2000-01-01")],
        )
        assert observed_status_changes(conn, 7)["states"]["discard"] == 0
        conn.execute("UPDATE negotiations SET state='invitation' WHERE id=1")
        conn.execute("UPDATE negotiations SET state='invitation' WHERE id=1")
        cohort = negotiation_cohort(conn, 7)
        assert cohort["total"] == 2
        assert cohort["progress_rate"] == 50.0
        assert cohort["rejection_rate"] == 50.0
        assert observed_status_changes(conn, 7)["states"]["invitation"] == 1


def test_legacy_db_has_no_status_change_history():
    with sqlite3.connect(":memory:") as conn:
        assert observed_status_changes(conn, 7) == {"available": False, "states": None}
