"""Observational cleanup plans. Nothing here authorizes or performs removal."""

import hashlib
import json
import os
from pathlib import Path

from harness_state import Conflict, StateError
from harness_state.validation import canonical_json
from .git_workspace import Workspaces, WorkspaceUnsupported, _b64, _directory_identity

REFERENCE_LIMIT = 1000
BLOCKERS = {
    "workspace_not_ready": "Workspace preparation is not confirmed ready.",
    "run_active": "The run is queued or still active.",
    "ownership_unconfirmed": "Recorded process or run ownership remains uncertain.",
    "scope_unconfirmed": "The declared execution scope has no confirmed stop evidence.",
    "terminal_unconfirmed": "The terminal is not confirmed closed.",
    "inspection_incomplete": "Workspace, source or Git identity could not be fully inspected.",
    "workspace_lock_changed": "The recorded runtime Git lock is missing or changed.",
    "head_changed": "The task branch contains a different revision from its recorded base.",
    "worktree_changes": "Staged, unstaged, untracked or ignored work must be retained.",
    "index_flags": "Index flags can hide working-tree changes.",
    "workspace_referenced": "Another task, Git worktree or symbolic reference depends on the removal scope.",
    "retention_unresolved": "Imported session references have no workspace retention resolver.",
    "reference_scan_incomplete": "The bounded reference scan could not cover all records.",
    "observations_changed": "State, references or Git observations changed during inspection.",
}


def _digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _inside(path, parent):
    return path == parent or parent in path.parents


def _resolve(path):
    try:
        return Path(path).resolve()
    except RuntimeError as exc:
        # Python 3.9–3.12 report symlink loops as RuntimeError, not OSError.
        raise OSError("A recorded path cannot be resolved") from exc


class CleanupPreview:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.workspaces = Workspaces(runtime)
        self.git = self.workspaces.git

    def _state(self, task_id):
        # One SQLite read transaction, with no reconciliation or owner lock.
        with self.store.database._transaction() as db:
            snapshot = self.store._snapshot(self.store._row(db, task_id))
            workspace = snapshot["workspace"]
            if workspace is None:
                raise WorkspaceUnsupported("This task has no Git workspace")
            rows = db.execute("""SELECT task_id, version, workspace FROM runtime_tasks
                WHERE task_id != ? AND workspace IS NOT NULL ORDER BY task_id LIMIT ?""",
                              (task_id, REFERENCE_LIMIT + 1)).fetchall()
            sessions = db.execute("""SELECT session_id, latest_version FROM sessions
                WHERE writer != 'diagnostic_runtime' ORDER BY session_id LIMIT ?""",
                                  (REFERENCE_LIMIT + 1,)).fetchall()
            references = [dict(row) for row in rows[:REFERENCE_LIMIT]]
            retained_sessions = [dict(row) for row in sessions[:REFERENCE_LIMIT]]
        blockers = set()
        if snapshot["run_state"] not in ("finished", "failed", "cancelled", "interrupted"):
            blockers.add("run_active")
        if (snapshot["run_state"] == "interrupted" or
                any(r["state"] not in ("exited", "not_started") for r in snapshot["process_resources"])):
            blockers.add("ownership_unconfirmed")
        scope = snapshot["execution_scope"]
        if (snapshot["process_tracking"] not in ("direct_children", "linux_subreaper") or
                (scope["mode"] == "linux_subreaper" and scope["state"] != "empty")):
            blockers.add("scope_unconfirmed")
        if "terminal" in snapshot and snapshot["terminal"]["state"] != "closed":
            blockers.add("terminal_unconfirmed")
        if workspace["state"] != "ready":
            blockers.add("workspace_not_ready")
        blocking_tasks = []
        plan = workspace["plan"]
        complete = len(rows) <= REFERENCE_LIMIT and len(sessions) <= REFERENCE_LIMIT
        if plan is not None:
            target = Path(plan["path"])
            for reference in references:
                other = json.loads(reference["workspace"])
                other_plan = other["plan"]
                try:
                    source = _resolve(other["request"]["repository"])
                    overlap = _inside(source, target)
                    if other_plan is not None:
                        other_path = _resolve(other_plan["path"])
                        overlap |= (_inside(other_path, target) or _inside(target, other_path) or
                                    (other_plan["common_dir"] == plan["common_dir"] and
                                     other_plan["branch"] == plan["branch"]))
                except OSError:
                    complete = False
                    continue
                if overlap:
                    blocking_tasks.append(reference["task_id"])
            if blocking_tasks:
                blockers.add("workspace_referenced")
        if sessions:
            blockers.add("retention_unresolved")
        if not complete:
            blockers.add("reference_scan_incomplete")
        retention = {
            "scan_complete": complete, "task_references_scanned": len(references),
            "blocking_task_ids": blocking_tasks,
            "unresolved_session_ids": [r["session_id"] for r in retained_sessions],
            "fingerprint": _digest([references, retained_sessions, complete]),
        }
        return snapshot, retention, blockers

    def _git_observation(self, snapshot):
        workspace = snapshot["workspace"]
        if workspace["state"] != "ready":
            return None, set()
        try:
            return self._inspect_git(snapshot)
        except (StateError, OSError, UnicodeError) as exc:
            return {"error": {"code": getattr(exc, "code", "workspace_inspection_failed"),
                              "message": str(exc)}}, {"inspection_incomplete"}

    def _inspect_git(self, snapshot):
        workspace = snapshot["workspace"]
        plan = workspace["plan"]
        path = Path(plan["path"])
        source = Path(plan["repository"])
        expected = self.runtime.directory / "workspaces" / workspace["workspace_id"]
        if (path != expected or _resolve(path) != expected or
                plan["branch"] != "maxcode/" + snapshot["task_id"] or
                _inside(_resolve(source), path) or _inside(self.runtime.directory, path)):
            raise Conflict("Removal scope differs from the runtime-owned worktree and branch")
        if _directory_identity(source) != plan["repository_identity"]:
            raise Conflict("The originating checkout identity changed")
        self.git.check_configuration(source)
        if (self.git.path(source, "rev-parse", "--show-toplevel") != source or
                str(self.git.path(source, "rev-parse", "--path-format=absolute", "--git-common-dir")) != plan["common_dir"]):
            raise Conflict("The originating checkout repository changed")
        identity = self.workspaces._identity(plan)
        if identity != workspace["identity"]:
            raise Conflict("Recorded workspace identity changed")
        # Unlike observational diff, cleanup must account for ignored content
        # and index flags too. Never use a clean status alone as removal proof.
        head = self.git.commit(path, "HEAD")
        status = self.git.run(path, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                              "--ignored=matching", "--ignore-submodules=none")
        flags = self.git.run(path, "ls-files", "-v", "-z")
        hidden = b"\0".join(entry for entry in flags.split(b"\0") if entry and
                            (entry[:1].islower() or entry[:1] == b"S"))
        registration = self.git.run(path, "worktree", "list", "--porcelain", "-z")
        references = self.git.run(path, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)")
        lock_path = Path(identity["git_dir"]) / "locked"
        lock = None
        if lock_path.is_file() and not lock_path.is_symlink():
            with lock_path.open("rb") as stream:
                lock = stream.read(4097)
        blockers = set()
        if lock != ("Owned by Maxcode " + snapshot["task_id"] + "\n").encode():
            blockers.add("workspace_lock_changed")
        if head != plan["base_revision"]:
            blockers.add("head_changed")
        if status:
            blockers.add("worktree_changes")
        if hidden:
            blockers.add("index_flags")
        branch = b"refs/heads/" + plan["branch"].encode()
        for reference in references.splitlines():
            fields = reference.split(b"\0")
            if len(fields) != 3:
                raise Conflict("Git returned incomplete reference evidence")
            if fields[2] == branch:
                blockers.add("workspace_referenced")
        registered = 0
        for record in registration.split(b"\0\0"):
            fields = record.split(b"\0")
            if not fields[0].startswith(b"worktree "):
                continue
            other_path = _resolve(os.fsdecode(fields[0][9:]))
            if other_path == path and b"branch " + branch in fields:
                registered += 1
            if other_path != path and (_inside(other_path, path) or b"branch " + branch in fields):
                blockers.add("workspace_referenced")
        if registered != 1:
            raise Conflict("Git worktree inventory does not match the owned registration")
        return {
            "identity": identity, "head_revision": head, "status_base64": _b64(status),
            "hidden_index_entries_base64": _b64(hidden),
            "worktree_registration_base64": _b64(registration),
            "references_base64": _b64(references),
            "lock_base64": _b64(lock) if lock is not None else None,
            "git_version": self.git.version,
        }, blockers

    def preview(self, task_id):
        snapshot, retention, blockers = self._state(task_id)
        git, git_blockers = self._git_observation(snapshot)
        blockers |= git_blockers
        again_git, again_blockers = self._git_observation(snapshot)
        again_snapshot, again_retention, state_blockers = self._state(task_id)
        blockers |= again_blockers | state_blockers
        if (git != again_git or snapshot != again_snapshot or retention != again_retention):
            blockers.add("observations_changed")
        plan = snapshot["workspace"]["plan"]
        report = {
            "plan_version": 1, "preview_only": True, "apply_supported": False,
            "immutable_snapshot": False, "retained": True,
            "snapshot": snapshot,
            "removal_scope": None if plan is None else {
                "worktree": plan["path"], "branch": "refs/heads/" + plan["branch"],
                "git_registration": (snapshot["workspace"]["identity"] or {}).get("git_dir"),
            },
            "protected": {"source_checkout": plan["repository"] if plan else snapshot["workspace"]["request"]["repository"],
                          "database": str(self.store.database.path),
                          "task_history_and_blobs": True},
            "git": git, "retention": retention,
            "recheck_fingerprint": _digest([again_snapshot, again_retention, again_git]),
            "blockers": [{"code": code, "message": BLOCKERS[code]} for code in sorted(blockers)],
        }
        return {"cleanup": dict(report, plan_id="cleanup-preview-v1-" + _digest(report))}
