"""Candidate capture and check evaluation for a settled task (Q1-Q3).

A task's completion contract (`contract.checks` in its config) names the
required evaluation commands. Verification freezes the owned worktree as
an immutable Git tree digest, materializes a disposable copy from that
tree, and runs each declared check inside the copy with a minimal
environment. Check writes stay inside the copy: a mutating check cannot
invalidate its own evidence or dirty the candidate under review.

Evidence binds to the exact captured tree. Missing tools, timeouts,
output-limit stops and launch failures record `error` — unresolved is
never silently a pass or a completed failure. The durable record commits
under a task-version compare-and-set, so a run resumed mid-verify
conflicts and the stale evidence is dropped rather than rebound.
"""

import base64
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from harness_state import Conflict, InvalidSnapshot
from harness_state.validation import canonical_json

from . import credentials
from .credentials import CredentialUnavailable
from .git_workspace import Workspaces
from .processes import ProcessLaunchFailed, ProcessStopped, run_process
from .store import _id, _now

CHECK_TIMEOUT = 300
CHECK_OUTPUT_LIMIT = 262144
EVIDENCE_TAIL = 8192


def _environment(root):
    return {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C",
            "HOME": str(root), "TMPDIR": str(root)}


def _run_check(check, cwd):
    timeout = min(check.get("timeout_seconds") or CHECK_TIMEOUT, CHECK_TIMEOUT)
    environment = {"cwd": "candidate-copy", "timeout_seconds": timeout,
                   "environment": "minimal-scrubbed"}
    started = time.monotonic()
    try:
        result = run_process(check["argv"], cwd=cwd, env=_environment(cwd),
                             timeout=timeout, output_limit=CHECK_OUTPUT_LIMIT,
                             merge_stderr=True)
    except (ProcessLaunchFailed, ProcessStopped) as exc:
        return {"check_id": check["id"], "argv": check["argv"],
                "outcome": "error",
                "reason_code": "process_launch_failed" if isinstance(
                    exc, ProcessLaunchFailed) else exc.reason,
                "exit_code": getattr(exc, "returncode", None),
                "output_tail": "", "output_capped": False,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                "environment": environment}
    return {"check_id": check["id"], "argv": check["argv"],
            "outcome": "passed" if result.returncode == 0 else "failed",
            "reason_code": None, "exit_code": result.returncode,
            "output_tail": result.stdout[-EVIDENCE_TAIL:].decode("utf-8", "replace"),
            "output_capped": len(result.stdout) >= CHECK_OUTPUT_LIMIT,
            "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
            "environment": environment}


def _extract(manager, worktree, tree, scratch):
    """Materialize the candidate tree into a disposable directory."""
    archive = str(scratch) + ".tar"
    manager.git.run(worktree, "archive", "--format=tar", "-o", archive, tree)
    with tarfile.open(archive) as bundle:
        for member in bundle.getmembers():
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise Conflict("The captured tree produced an unsafe archive member")
        bundle.extractall(scratch)


def _baseline_evidence(manager, worktree, base_revision, contract, scratch):
    """Re-run the declared checks against the recorded base revision.

    Q3 attribution: a failing candidate check is `pre_existing` when it
    also fails on the baseline, `introduced` when the baseline passes,
    and `unknown` whenever the comparison itself cannot run. All checks
    run in declared order on one baseline copy — later checks may depend
    on earlier checks' artifacts, so a clean-per-check run would
    misattribute. Baseline failure still blocks completion; the
    classification only records where the breakage started.
    """
    baseline_dir = Path(
        tempfile.mkdtemp(prefix="verify-base-", dir=str(scratch.parent)))
    try:
        try:
            _extract(manager, worktree, base_revision, baseline_dir)
        except Exception:
            return {check["id"]: {"state": "unavailable", "exit_code": None,
                                  "reason_code": "baseline_unavailable",
                                  "elapsed_ms": 0, "cwd": "baseline-copy"}
                    for check in contract["checks"]}
        results = {}
        for check in contract["checks"]:
            evidence = _run_check(check, baseline_dir)
            results[check["id"]] = {"state": evidence["outcome"],
                                    "exit_code": evidence["exit_code"],
                                    "reason_code": evidence["reason_code"],
                                    "elapsed_ms": evidence["elapsed_ms"],
                                    "cwd": "baseline-copy"}
        return results
    finally:
        try:
            os.unlink(str(baseline_dir) + ".tar")
        except FileNotFoundError:
            pass
        shutil.rmtree(baseline_dir, ignore_errors=True)


def _classify(outcome, baseline):
    if outcome == "passed":
        return None
    if outcome == "error" or baseline["state"] in ("error", "unavailable"):
        return "unknown"
    return "pre_existing" if baseline["state"] == "failed" else "introduced"


def verify(runtime, task_id):
    """Capture the task's workspace candidate and evaluate its contract."""
    store = runtime.store
    # status() reconciles first: a dead writer's task leaves "running"
    # through that path before verification refuses it.
    snapshot = runtime.status(task_id)
    if snapshot["purged"]:
        raise Conflict("A purged task retains no verifiable content")
    if snapshot["run_state"] != "finished":
        raise Conflict("Verification requires a settled run")
    contract = snapshot["config"].get("contract")
    if not contract or not contract.get("checks"):
        # Q1: an absent or empty check set can never yield a pass.
        raise InvalidSnapshot("The task declares no completion contract")
    manager = Workspaces(runtime)
    captured = manager.capture(task_id)
    scratch = Path(tempfile.mkdtemp(prefix="verify-", dir=str(runtime.directory)))
    try:
        _extract(manager, Path(captured["worktree"]), captured["tree"], scratch)
        checks = [_run_check(check, scratch) for check in contract["checks"]]
        if any(check["outcome"] != "passed" for check in checks):
            baseline = _baseline_evidence(manager, Path(captured["worktree"]),
                                          captured["base_revision"], contract,
                                          scratch)
        else:
            baseline = {check["id"]: {"state": "not_run", "exit_code": None,
                                      "reason_code": None, "elapsed_ms": 0,
                                      "cwd": None}
                        for check in contract["checks"]}
        checks = [dict(check, baseline=baseline[check["check_id"]],
                       classification=_classify(check["outcome"],
                                                baseline[check["check_id"]]))
                  for check in checks]
    finally:
        try:
            os.unlink(str(scratch) + ".tar")
        except FileNotFoundError:
            pass
        shutil.rmtree(scratch, ignore_errors=True)
    if any(check["outcome"] == "error" for check in checks):
        state = "unresolved"
    elif any(check["outcome"] == "failed" for check in checks):
        state = "failed"
    else:
        state = "passed"
    record = {"candidate_id": _id("candidate"), "tree": captured["tree"],
              "base_revision": captured["base_revision"],
              "status_base64": captured["status_base64"],
              "captured_at": _now(), "verified_at": _now(),
              "contract_checks": len(contract["checks"]),
              "verification_state": state, "checks": checks}
    store.record_verification(task_id, record,
                              expected_version=snapshot["state_version"])
    return record


def accept(runtime, task_id, candidate_id):
    """Record user acceptance bound to the named candidate.

    The decision is an atomic comparison, not a flag flip: the task must
    still hold the same candidate with passing evidence, and the live
    worktree must still hash to the same tree — a workspace that moved
    during review makes the acceptance conflict rather than bind newer
    content. A repeat accept of the same candidate returns the existing
    decision; everything else needs new evidence first.
    """
    store = runtime.store
    snapshot = runtime.status(task_id)
    if snapshot["purged"]:
        raise Conflict("A purged task retains no acceptable content")
    if snapshot["run_state"] != "finished":
        raise Conflict("Acceptance requires a settled run")
    candidate = snapshot.get("candidate")
    if candidate is None or candidate["candidate_id"] != candidate_id:
        raise Conflict("The expected candidate is not current")
    existing = snapshot.get("acceptance")
    if (existing and existing["state"] == "accepted"
            and existing["candidate_id"] == candidate_id):
        return existing
    if candidate["verification_state"] != "passed":
        raise Conflict("Acceptance requires passing check evidence")
    captured = Workspaces(runtime).capture(task_id)
    if captured["tree"] != candidate["tree"]:
        raise Conflict("The workspace changed since the candidate was captured")
    record = {"decision_id": _id("decision"), "candidate_id": candidate_id,
              "tree": candidate["tree"],
              "contract_checks": candidate["contract_checks"],
              "state": "accepted", "decided_at": _now(),
              "invalidated_at": None, "invalidation_reason": None}
    store.record_acceptance(task_id, record,
                            expected_version=snapshot["state_version"])
    return record


MIN_SECRET_BYTES = 8
REDACTION_MARKER = b"[redacted-secret]"


def _configured_secrets(credential_root):
    """Every configured secret value worth filtering from an export.

    Stored profile items contribute all their string fields (API keys,
    OAuth access/refresh/id tokens); environment-sourced provider keys
    count as configured values too. Values shorter than MIN_SECRET_BYTES
    are skipped — redacting them would corrupt unrelated content, and
    the manifest's redaction contract says so.
    """
    values = set()
    for name in credentials.ENVIRONMENT_KEYS.values():
        value = os.environ.get(name)
        if value and len(value.encode("utf-8")) >= MIN_SECRET_BYTES:
            values.add(value)
    try:
        document = credentials._load_index(credential_root)
    except CredentialUnavailable:
        return values, []
    unreadable = []
    for profile_id in sorted(document["profiles"]):
        try:
            item = credentials.read_secret(profile_id, root=credential_root)
        except CredentialUnavailable:
            unreadable.append(profile_id)
            continue
        values.update(value for value in item.values()
                      if type(value) is str
                      and len(value.encode("utf-8")) >= MIN_SECRET_BYTES)
    return values, unreadable


def _redact(data, secrets):
    """Replace each known secret value, literal and base64-encoded.

    Whole-file replacement covers matches that were split across
    streaming output chunks — the export sees complete payloads, so a
    chunked leak is still one contiguous match here.
    """
    hits = 0
    for value in sorted(secrets, key=len, reverse=True):
        raw = value.encode("utf-8")
        for needle in (raw, base64.b64encode(raw)):
            found = data.count(needle)
            if found:
                hits += found
                data = data.replace(needle, REDACTION_MARKER)
    return data, hits


def redact_replay(replay, *, credential_root=None):
    """Filter configured secret values out of a display replay (L2).

    Retained output and control events keep their raw bytes in the
    store — only the rendered page is filtered. Output decodes its
    base64 page, redacts, re-encodes; each event redacts its serialized
    JSON form, literal value plus its JSON-escaped and base64 encodings.
    A credential store that cannot enumerate its values
    fails closed rather than displaying unfiltered content. Each
    filtered object reports its hit count under `redacted_secrets`.
    """
    secrets, unreadable = _configured_secrets(credential_root)
    if unreadable:
        raise CredentialUnavailable(
            "%d configured credential(s) are unreadable; display cannot prove "
            "redaction" % len(unreadable))
    if not secrets:
        return replay
    control, output = replay["control"], replay["output"]
    data, found = _redact(base64.b64decode(output["data"]), secrets)
    if found:
        output = dict(output, data=base64.b64encode(data).decode("ascii"),
                      redacted_secrets=found)
    events, event_hits = [], 0
    for event in control["events"]:
        # Plain JSON, not canonical_json: display filtering must never
        # reject a legitimate event carrying a float or non-canonical value.
        serialized = json.dumps(event, sort_keys=True).encode("utf-8")
        redacted, found = _redact(serialized, secrets)
        for secret in secrets:
            needle = json.dumps(secret)[1:-1].encode("utf-8")
            if needle != secret.encode("utf-8"):
                hits = redacted.count(needle)
                if hits:
                    found += hits
                    redacted = redacted.replace(needle, REDACTION_MARKER)
        if found:
            event_hits += found
            event = json.loads(redacted)
        events.append(event)
    if event_hits:
        control = dict(control, events=events, redacted_secrets=event_hits)
    return {"control": control, "output": output}


def _changed_files(manager, worktree, base, tree):
    raw = manager.git.run(worktree, "diff", "--name-status", "-z",
                          base, tree)
    parts = raw.decode("utf-8", "replace").split("\0")
    entries = []
    index = 0
    while index < len(parts):
        status = parts[index]
        index += 1
        if not status:
            continue
        if status[0] in ("R", "C"):
            old, new = parts[index], parts[index + 1]
            index += 2
            entries.append({"status": status, "path": new, "old_path": old})
        else:
            entries.append({"status": status, "path": parts[index]})
            index += 1
    return entries


def export(runtime, task_id, destination, *, credential_root=None):
    """Write the accepted task's structured result and patch locally.

    The export binds the accepted candidate: the task must still hold
    the same candidate with passing evidence and the worktree must hash
    to the same tree. result.json carries the O1 record (changed files,
    candidate revision, checks, unresolved issues, execution and
    acceptance status); candidate.patch is the proposed, never-applied
    diff from base revision to candidate tree; manifest.json is written
    last so a partial export is visibly incomplete. Known configured
    secret values are filtered from every exported file. An existing
    non-empty destination is refused — exports never overwrite.
    """
    store = runtime.store
    snapshot = runtime.status(task_id)
    if snapshot["purged"]:
        raise Conflict("A purged task retains no exportable content")
    candidate = snapshot.get("candidate")
    acceptance = snapshot.get("acceptance")
    if (candidate is None or acceptance is None
            or acceptance["state"] != "accepted"
            or acceptance["candidate_id"] != candidate["candidate_id"]):
        raise Conflict("Export requires an accepted candidate")
    manager = Workspaces(runtime)
    captured = manager.capture(task_id)
    if captured["tree"] != candidate["tree"]:
        raise Conflict("The workspace changed since the candidate was accepted")
    secrets, unreadable = _configured_secrets(credential_root)
    if unreadable:
        raise CredentialUnavailable(
            "%d configured credential(s) are unreadable; export cannot prove redaction"
            % len(unreadable))
    destination = Path(destination)
    if destination.exists() and (not destination.is_dir()
                                 or any(destination.iterdir())):
        raise Conflict("The export destination is not empty")
    worktree = Path(captured["worktree"])
    base, tree = candidate["base_revision"], candidate["tree"]
    config = snapshot["config"]
    result = {
        "schema_version": 1, "kind": "task_result",
        "task_id": task_id, "run_id": snapshot["run_id"],
        "task": config.get("task"), "model": config.get("model"),
        "execution": {"run_state": snapshot["run_state"],
                      "reason_code": snapshot["reason_code"],
                      "exit_code": snapshot["exit_code"]},
        "candidate": {"candidate_id": candidate["candidate_id"],
                      "tree": tree, "base_revision": base,
                      "captured_at": candidate["captured_at"],
                      "verified_at": candidate["verified_at"]},
        "verification_state": candidate["verification_state"],
        "checks": candidate["checks"],
        "unresolved_issues": [check for check in candidate["checks"]
                              if check["outcome"] != "passed"],
        "changed_files": _changed_files(manager, worktree, base, tree),
        "patch": {"file": "candidate.patch", "state": "proposed",
                  "base_revision": base, "tree": tree},
        "acceptance": acceptance,
        "exported_at": _now()}
    patch, patch_hits = _redact(
        manager.git.run(worktree, "diff", "--binary", "--full-index",
                        base, tree), secrets)
    body, result_hits = _redact(canonical_json(result).encode("utf-8"),
                                secrets)
    entries = []
    files = {"result.json": (body, "application/json"),
             "candidate.patch": (patch, "text/x-diff")}
    destination.mkdir(parents=True, exist_ok=True)
    for name in ("result.json", "candidate.patch"):
        data, media_type = files[name]
        (destination / name).write_bytes(data)
        entries.append({"path": name, "media_type": media_type,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "byte_length": len(data)})
    session = snapshot.get("session")
    manifest = {
        "schema_version": 1, "kind": "export_manifest",
        "export_id": _id("export"), "task_id": task_id,
        "run_id": snapshot["run_id"], "created_at": _now(),
        "entries": entries,
        "artifact_refs": (store.database.artifact_index(session["session_id"])
                          if session else []),
        "redaction": {"contract": "known configured secret values, literal "
                                  "and base64 encodings, minimum %d bytes"
                                  % MIN_SECRET_BYTES,
                      "configured_values": len(secrets),
                      "filtered_occurrences": patch_hits + result_hits}}
    manifest_data = canonical_json(manifest).encode("utf-8")
    (destination / "manifest.json").write_bytes(manifest_data)
    record = {"export_id": manifest["export_id"],
              "destination": str(destination),
              "files": entries + [{"path": "manifest.json",
                                   "media_type": "application/json",
                                   "sha256": hashlib.sha256(manifest_data).hexdigest(),
                                   "byte_length": len(manifest_data)}],
              "redaction": manifest["redaction"]}
    store.record_export(task_id,
                        {"id": record["export_id"],
                         "files": [entry["path"] for entry in record["files"]]},
                        expected_version=snapshot["state_version"])
    return record
