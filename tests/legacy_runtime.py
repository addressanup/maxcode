"""Build pre-F2 fixtures without leaving current session columns/evidence behind."""

import json


def remove_session_bindings(db):
    """Test-only downgrade inside a private fixture's transaction."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(runtime_tasks)")}
    for column in ("terminal", "resource_limits", "sandbox", "candidate",
                   "acceptance", "purged"):
        if column in columns:
            db.execute("ALTER TABLE runtime_tasks DROP COLUMN " + column)
    db.execute("DROP TABLE runtime_session_events")
    db.execute("DROP INDEX runtime_session_identity")
    db.execute("ALTER TABLE runtime_tasks DROP COLUMN session_id")
    for table in ("requests", "events", "snapshots", "artifacts"):
        db.execute("DELETE FROM " + table + " WHERE session_id IN "
                   "(SELECT session_id FROM sessions WHERE writer = 'diagnostic_runtime')")
    db.execute("DELETE FROM sessions WHERE writer = 'diagnostic_runtime'")
    for row in db.execute("SELECT task_id, sequence, body FROM runtime_events").fetchall():
        event = json.loads(row["body"])
        event["payload"].pop("session", None)
        db.execute("UPDATE runtime_events SET body = ? WHERE task_id = ? AND sequence = ?",
                   (json.dumps(event), row["task_id"], row["sequence"]))
    for row in db.execute("SELECT key, receipt FROM runtime_requests").fetchall():
        receipt = json.loads(row["receipt"])
        receipt["snapshot"].pop("session", None)
        db.execute("UPDATE runtime_requests SET receipt = ? WHERE key = ?",
                   (json.dumps(receipt), row["key"]))
