"""Exercise the state foundation using the repository's synthetic fixture."""

import argparse
import base64
import copy
import json
import tempfile
from pathlib import Path

from harness_state import Artifact, SessionStore


def demonstrate(database):
    root = Path(__file__).resolve().parents[1]
    snapshot = json.loads((root / "schemas/examples/session-state.v1.json").read_text())
    fixture = json.loads((root / "schemas/examples/session-state.v1.artifacts.json").read_text())
    artifacts = [Artifact(name, entry["media_type"], base64.b64decode(entry["data"], validate=True))
                 for name, entry in fixture["artifacts"].items()]
    store = SessionStore(database)
    imported = store.create(snapshot, artifacts=artifacts, idempotency_key="demo-import")

    following = copy.deepcopy(snapshot)
    following["state_version"] += 1
    result = Artifact("artifact-demo-result", "text/plain; charset=utf-8", b"Synthetic file read result.\n")
    operation = following["metadata"]["operations"][0]
    operation.update(state="succeeded", result_ref=result.reference)
    saved = store.commit(following, expected_version=19, expected_epoch=4,
                         idempotency_key="demo-tool-result", artifacts=[result])

    reopened = SessionStore(database)
    if reopened.get("session-01") != following or reopened.get_artifact("session-01", result.reference) != result.data:
        raise RuntimeError("Stored demo data differs after reopening")
    print(json.dumps({
        "fixture_only": True,
        "imported_state_version": imported.snapshot["state_version"],
        "restored_state_version": saved.snapshot["state_version"],
        "model_epoch": saved.snapshot["model_epoch"],
        "completed_operation_origin_epoch": operation["origin_model_epoch"],
        "retained_events": len(reopened.events_after("session-01")),
        "idempotent_replay": saved.replayed,
        "artifact_bytes_verified": True,
    }, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, help="Keep a database in an existing directory")
    args = parser.parse_args()
    if args.database is not None:
        demonstrate(args.database)
    else:
        with tempfile.TemporaryDirectory(prefix="maxcode-state-demo-") as directory:
            demonstrate(Path(directory) / "demo.sqlite3")


if __name__ == "__main__":
    main()
