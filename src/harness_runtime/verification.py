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

import os
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from harness_state import Conflict, InvalidSnapshot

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


def verify(runtime, task_id):
    """Capture the task's workspace candidate and evaluate its contract."""
    store = runtime.store
    # status() reconciles first: a dead writer's task leaves "running"
    # through that path before verification refuses it.
    snapshot = runtime.status(task_id)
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
