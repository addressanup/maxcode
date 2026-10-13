"""`harness init` — configure a project directory without replacing files.

B1/K1: init writes only `maxcode.json` — no existing file is touched and no
shell configuration changes. An existing foreign or unreadable file is an
actionable conflict, not a silent overwrite. Re-running init is idempotent:
a valid configuration answers `existing` without rewriting `created_at`.

`--guidance PATH` records an explicit, digest-bound adoption: user, project
scope, source path and exact content digest — the provenance K1 requires
before project text may be adopted at user instruction priority. Recording
adoption never loads the file into any run's instructions; unadopted or
changed content stays untrusted until a later context-assembly slice binds
it to a run. Re-adopting the same path re-digests it, which is how a changed
file gets a fresh, honest provenance record.
"""

import getpass
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from harness_state import Conflict, InvalidSnapshot

CONFIG_NAME = "maxcode.json"
MAX_GUIDANCE_BYTES = 1024 * 1024


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _adopter():
    try:
        return getpass.getuser()
    except Exception:
        # A uid with no passwd entry (containers, single-user sandboxes)
        # still identifies the adopter honestly.
        return "uid:%s" % os.getuid() if hasattr(os, "getuid") else "unknown"


def _guidance_record(path, root):
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = Path(root) / candidate
    resolved = Path(os.path.realpath(candidate))
    if not resolved.is_file():
        raise InvalidSnapshot("Guidance path is not a readable file: %s" % path)
    if not os.access(resolved, os.R_OK):
        raise InvalidSnapshot("Guidance path is not a readable file: %s" % path)
    data = resolved.read_bytes()
    if len(data) > MAX_GUIDANCE_BYTES:
        raise InvalidSnapshot("Guidance file exceeds the 1 MiB adoption bound: %s" % path)
    return {
        "path": str(path), "resolved": str(resolved),
        "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
        "adopted_by": _adopter(), "adopted_at": _now(),
        "scope": "project",
    }


def init(root, guidance=()):
    """Create or update the project configuration; return the init report."""
    root = Path(root)
    if not root.is_dir():
        raise InvalidSnapshot("Project root is not a directory: %s" % root)
    target = root / CONFIG_NAME
    # A symlinked config is a real user arrangement (dotfile repos): write
    # through to the resolved file rather than replacing the symlink itself.
    write_target = (Path(os.path.realpath(target))
                    if target.is_symlink() else target)
    existing = None
    if target.exists() or target.is_symlink():
        try:
            existing = json.loads(target.read_text())
        except (ValueError, OSError, UnicodeDecodeError):
            raise Conflict(
                "%s exists but is not a maxcode configuration — remove it or "
                "choose another project root" % target) from None
        if (type(existing) is not dict
                or existing.get("tool") != "maxcode"
                or existing.get("schema_version") != 1):
            raise Conflict(
                "%s exists but is not a maxcode configuration — remove it or "
                "choose another project root" % target) from None
        if type(existing.get("guidance")) is not list:
            raise Conflict(
                "%s holds a malformed guidance list — repair or remove it"
                % target)
    records = {}
    if existing is not None:
        for record in existing["guidance"]:
            if type(record) is not dict or type(record.get("resolved")) is not str:
                raise Conflict(
                    "%s holds a malformed guidance record — repair or remove it"
                    % target)
            records[record["resolved"]] = record
    adopted = []
    for path in guidance:
        record = _guidance_record(path, root)
        records[record["resolved"]] = record
        adopted.append(record)
    state = "existing" if existing is not None else "created"
    if existing is None or adopted:
        # Unknown top-level keys survive: a newer or extended configuration
        # must not lose fields a guidance adoption rewrites.
        config = dict(existing) if existing is not None else {
            "schema_version": 1, "tool": "maxcode", "created_at": _now()}
        config["guidance"] = sorted(
            records.values(), key=lambda r: r["resolved"])
        fd, temp = tempfile.mkstemp(
            prefix=".maxcode-", dir=str(write_target.parent))
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(json.dumps(config, indent=2, sort_keys=True) + "\n")
            os.chmod(temp, 0o600)
            os.replace(temp, write_target)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
    return {
        "state": state, "config": str(target),
        "guidance_adopted": [
            {"path": r["path"], "sha256": r["sha256"]} for r in adopted],
        "guidance_total": len(records),
        "written": existing is None or bool(adopted),
    }
