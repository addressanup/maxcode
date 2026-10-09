"""Cross-store assertions for task-event checkpoint integration."""

import json


def assert_session_history(case, store, task, *, after=0):
    current = store.get(task)
    session_id = current["session"]["session_id"]
    events = store.events_after(task, {"stream": "task_control", "task_id": task, "sequence": after},
                                limit=1000)["events"]
    with store.database._transaction() as db:
        links = [tuple(row) for row in db.execute("""SELECT sequence, session_id, state_version
            FROM runtime_session_events WHERE task_id = ? ORDER BY sequence""", (task,))]
        case.assertEqual(links, [(e["sequence"], session_id, e["payload"]["state_version"]) for e in events])
        stored_events = [tuple(row) for row in db.execute(
            "SELECT sequence, state_version, kind FROM events WHERE session_id = ? ORDER BY sequence", (session_id,))]
        case.assertEqual(stored_events, [(index + 1, event["payload"]["state_version"],
                                          "session.created" if index == 0 else "session.updated")
                                         for index, event in enumerate(events)])
        receipts = [tuple(row) for row in db.execute(
            "SELECT idempotency_key, state_version, event_sequence FROM requests WHERE session_id = ? ORDER BY event_sequence",
            (session_id,))]
        case.assertEqual(receipts, [(event["event_id"], event["payload"]["state_version"], index + 1)
                                   for index, event in enumerate(events)])
        headers = [tuple(row) for row in db.execute(
            "SELECT session_id, run_id, writer FROM sessions WHERE task_id = ?", (task,))]
        case.assertEqual(headers, [(session_id, current["run_id"], "diagnostic_runtime")])
        case.assertEqual(db.execute("SELECT COUNT(*) FROM artifacts WHERE session_id = ?",
                                    (session_id,)).fetchone()[0], len(events))
        if after:
            prior = [json.loads(row[0]) for row in db.execute(
                "SELECT body FROM runtime_events WHERE task_id = ? AND sequence <= ? ORDER BY sequence", (task, after))]
            case.assertEqual(len(prior), after)
            case.assertTrue(all("session" not in event["payload"] for event in prior))
            case.assertEqual(events[0]["type"], "task.session_bound")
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
            projection = store.session_projection(task, version=version)
            case.assertEqual(projection["task_event_id"], event["event_id"])
            case.assertEqual(projection["runtime_state_ref"], metadata["runtime_state_ref"])
            case.assertEqual(projection["execution_scope"], state["execution_scope"])
            case.assertEqual(projection["process_tracking"], state["process_tracking"])
            if "terminal" in state:
                case.assertEqual(projection["terminal"], state["terminal"])
            roots = [r for r in state["process_resources"] if r["scope"] == "direct_child"]
            case.assertEqual([o["root_resource_id"] for o in projection["operations"]],
                             [r["resource_id"] for r in roots])
            case.assertEqual(len(projection["resources"]), len(state["process_resources"]))
            for index, resource in enumerate(projection["resources"]):
                record = state["process_resources"][index]
                case.assertEqual(resource["source_pointer"], "/process_resources/%d" % index)
                # Reconstruct every original durable field: descriptors preserve
                # observations; the canonical fields preserve ownership/identity.
                reconstructed = dict(resource["descriptor"])
                reconstructed["state"] = reconstructed.pop("observed_state")
                if reconstructed["origin_resource_id"] is None:
                    reconstructed.pop("origin_resource_id")
                reconstructed.update(resource_id=resource["resource_id"], kind=resource["kind"],
                                     owner_token=resource["owner_ref"], owner_generation=resource["owner_generation"],
                                     task_id=projection["task_id"], run_id=projection["run_id"])
                case.assertEqual(reconstructed, record)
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
