"""Cross-store assertions for task-event checkpoint integration."""

import json


def assert_session_history(case, store, task):
    current = store.get(task)
    session_id = current["session"]["session_id"]
    events = store.events_after(task, {"stream": "task_control", "task_id": task, "sequence": 0},
                                limit=1000)["events"]
    with store.database._transaction() as db:
        links = [tuple(row) for row in db.execute("""SELECT sequence, session_id, state_version
            FROM runtime_session_events WHERE task_id = ? ORDER BY sequence""", (task,))]
        case.assertEqual(links, [(e["sequence"], session_id, e["payload"]["state_version"]) for e in events])
        for event in events:
            version = event["payload"]["state_version"]
            case.assertEqual(event["payload"]["session"], {"session_id": session_id, "state_version": version})
            checkpoint = store.database._load_snapshot(db, session_id, version)
            case.assertEqual((checkpoint["task_id"], checkpoint["run_id"]), (task, current["run_id"]))
            metadata = checkpoint["metadata"]
            case.assertEqual(metadata["task_event_id"], event["event_id"])
            case.assertEqual(metadata["task_control_cursor"],
                             {"stream": "task_control", "task_id": task, "sequence": event["sequence"]})
            row = db.execute("SELECT data FROM artifacts WHERE session_id = ? AND artifact_id = ?",
                             (session_id, metadata["runtime_state_ref"]["id"])).fetchone()
            state = json.loads(row[0])
            case.assertEqual(state["cursor"], metadata["task_control_cursor"])
            for key in ("state_version", "run_state", "reason_code"):
                case.assertEqual(state[key], event["payload"][key])
        case.assertEqual(db.execute("SELECT latest_version FROM sessions WHERE session_id = ?",
                                    (session_id,)).fetchone()[0], current["state_version"])
        case.assertEqual(db.execute("SELECT COUNT(*) FROM snapshots WHERE session_id = ?",
                                    (session_id,)).fetchone()[0], len(events))
        case.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
    # Output advances independently between control events. Every other field
    # must describe the current control state at the latest checkpoint.
    case.assertEqual({k: v for k, v in state.items() if k != "output"},
                     {k: v for k, v in current.items() if k != "output"})
    return checkpoint
