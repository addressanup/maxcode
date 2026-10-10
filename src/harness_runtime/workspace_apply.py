"""One explicitly requested cleanup attempt; uncertain effects are never replayed."""

import base64
import re
from pathlib import Path

from harness_state import Conflict, InvalidSnapshot, StateError
from .control import owner_lock
from .git_workspace import WorkspaceUnsupported, _b64, _directory_identity
from .store import _id, _now
from .workspace_cleanup import CleanupPreview


class CleanupUnconfirmed(StateError):
    code = "cleanup_ownership_unconfirmed"


def validate_plan_id(plan_id):
    if type(plan_id) is not str or not re.fullmatch(r"cleanup-v2-[0-9a-f]{64}", plan_id):
        raise InvalidSnapshot("Apply requires a version 2 cleanup plan ID from a fresh preview")


class CleanupApply:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store

    @staticmethod
    def _record(snapshot, plan_id):
        workspace = snapshot["workspace"]
        if workspace is None:
            raise WorkspaceUnsupported("This task has no Git workspace")
        record = workspace.get("cleanup")
        if record is not None and record["plan_id"] != plan_id:
            raise Conflict("A different cleanup attempt is already recorded; automatic retry is unavailable")
        return record

    def _lease(self, lease, snapshot):
        if (not lease or lease.directory != self.runtime.directory or lease.run_id != snapshot["run_id"]):
            raise CleanupUnconfirmed("Cleanup requires its original live run lock in the acquiring process")

    def _save(self, db, lease, snapshot, record):
        self._lease(lease, snapshot)
        workspace = dict(snapshot["workspace"], cleanup=record)
        self.store._workspace_update(db, snapshot["task_id"], workspace, "workspace.cleanup_" + record["state"])
        return self.store._snapshot(self.store._row(db, snapshot["task_id"]))

    def _unknown(self, lease, task_id, plan_id, reason, message):
        with self.store.database._transaction(write=True) as db:
            snapshot = self.store._snapshot(self.store._row(db, task_id))
            self._lease(lease, snapshot)
            record = self._record(snapshot, plan_id)
            if record["state"] == "dispatching":
                record = dict(record, state="unknown", reason_code=reason, message=message,
                              completed_at=_now())
                self._save(db, lease, snapshot, record)
            return record

    @staticmethod
    def _unblocked(report):
        codes = {b["code"] for b in report["blockers"]}
        if codes & {"ownership_unconfirmed", "scope_unconfirmed", "terminal_unconfirmed"}:
            raise CleanupUnconfirmed("Cleanup has no confirmed shutdown evidence; inspect preview blockers")
        if codes:
            raise Conflict("Cleanup is blocked: " + ", ".join(sorted(codes)))

    def apply(self, task_id, plan_id):
        validate_plan_id(plan_id)
        snapshot = self.store.get(task_id)
        record = self._record(snapshot, plan_id)
        # Stable completed/unknown receipts remain available even if Git or the
        # source later disappears. Never probe or touch a recreated path on retry.
        if record is not None and record["state"] != "dispatching":
            return record
        with owner_lock(self.runtime.directory, snapshot["run_id"]) as lease:
            if not lease:
                raise Conflict("The run ownership lock is held; cleanup cannot start or reconcile")
            if record is not None:
                return self._unknown(lease, task_id, plan_id, "cleanup_owner_lost",
                                     "The prior apply ended without a confirmed outcome; no effects were retried")
            preview = CleanupPreview(self.runtime)
            with self.store.database._transaction(write=True) as db:
                snapshot = self.store._snapshot(self.store._row(db, task_id))
                self._lease(lease, snapshot)
                # Another caller may have completed between our first read and
                # lock acquisition. Resolve its record before observing Git.
                record = self._record(snapshot, plan_id)
                if record is not None:
                    if record["state"] != "dispatching":
                        return record
                    raise CleanupUnconfirmed("A prior cleanup intent requires an evidence-only retry")
                report = preview.preview(task_id, db)["cleanup"]
                self._unblocked(report)
                if report["plan_id"] != plan_id:
                    raise Conflict("Cleanup plan changed; obtain and review a fresh preview")
                record = {
                    "operation_id": _id("cleanup"), "plan_id": plan_id, "state": "dispatching",
                    "reason_code": "cleanup_intent_committed",
                    "message": "Effects may be in progress; a retry will never repeat them",
                    "started_at": _now(), "completed_at": None,
                    "removal_scope": report["removal_scope"], "protected": report["protected"],
                }
                admitted = self._save(db, lease, snapshot, record)
            # The committed intent fences every following effect, even a crash
            # before the first Git invocation. No in-memory receipt authorizes a
            # restart. SQL/Git effects cannot share an atomic commit.
            try:
                return self._execute(preview, lease, admitted, report)
            except (Exception, KeyboardInterrupt) as exc:
                return self._unknown(lease, task_id, plan_id, "cleanup_effect_unconfirmed",
                                     str(exc) or "Cleanup was interrupted; effects require inspection")

    def _effect(self, preview, lease, snapshot, *arguments):
        self._lease(lease, snapshot)
        return preview.git.run(snapshot["workspace"]["plan"]["repository"], *arguments)

    def _execute(self, preview, lease, admitted, report):
        task_id = admitted["task_id"]
        plan = admitted["workspace"]["plan"]
        path = Path(plan["path"])
        git_dir = Path(admitted["workspace"]["identity"]["git_dir"])
        with self.store.database._transaction(write=True) as db:
            snapshot, retention, blockers = preview._state(task_id, db)
            self._lease(lease, snapshot)
            if (snapshot != admitted or retention != report["retention"] or blockers != {"cleanup_recorded"}):
                raise Conflict("Task or retained references changed after cleanup intent")
            for _ in range(2):
                git, blockers = preview._inspect_git(snapshot)
                if blockers or git != report["git"]:
                    raise Conflict("Workspace changed after cleanup intent")
            self._effect(preview, lease, snapshot, "worktree", "unlock", str(path))
            # Unlock is itself an effect. Recheck content/refs immediately before
            # unforced removal; its only expected evidence change is this lock.
            git, blockers = preview._inspect_git(snapshot)
            expected = dict(report["git"], lock_base64=None)
            registration = base64.b64decode(expected["worktree_registration_base64"])
            locked = ("locked Owned by Maxcode " + task_id).encode() + b"\0"
            if registration.count(locked) != 1:
                raise Conflict("The original worktree inventory has no unique runtime lock")
            expected["worktree_registration_base64"] = _b64(registration.replace(locked, b"", 1))
            if git != expected or blockers != {"workspace_lock_changed"}:
                raise Conflict("Workspace changed before removal")
            self._effect(preview, lease, snapshot, "worktree", "remove", str(path))
            self._removed_paths(path, git_dir)
            self._source(preview, plan)
            # A newly checked-out branch, symbolic ref, or changed reference
            # keeps the branch retained even after successful worktree removal.
            refs = preview.git.run(plan["repository"], "for-each-ref",
                                   "--format=%(refname)%00%(objectname)%00%(symref)")
            if _b64(refs) != report["git"]["references_base64"]:
                raise Conflict("References changed before branch removal")
            inventory = preview.git.run(plan["repository"], "worktree", "list", "--porcelain", "-z")
            if b"branch refs/heads/" + plan["branch"].encode() + b"\0" in inventory:
                raise Conflict("The branch is now in use by a worktree")
            self._effect(preview, lease, snapshot, "update-ref", "--no-deref", "-d",
                         "refs/heads/" + plan["branch"], plan["base_revision"])
            self._removed_paths(path, git_dir)
            self._source(preview, plan)
            if preview.git.run(plan["repository"], "for-each-ref", "--format=%(refname)",
                               "refs/heads/" + plan["branch"]):
                raise Conflict("Branch removal could not be confirmed")
            record = dict(admitted["workspace"]["cleanup"], state="removed", completed_at=_now(),
                          reason_code="cleanup_removed", message="Owned worktree, registration and branch removed")
            self._save(db, lease, snapshot, record)
            return record

    @staticmethod
    def _removed_paths(path, git_dir):
        if any(p.exists() or p.is_symlink() for p in (path, git_dir)):
            raise Conflict("Owned workspace/registration removal could not be confirmed")

    @staticmethod
    def _source(preview, plan):
        source = Path(plan["repository"])
        if (_directory_identity(source) != plan["repository_identity"] or
                _directory_identity(Path(plan["common_dir"])) != plan["common_identity"]):
            raise Conflict("Source repository identity changed during cleanup")
        preview.git.check_configuration(source)
        if (preview.git.path(source, "rev-parse", "--show-toplevel") != source or
                str(preview.git.path(source, "rev-parse", "--path-format=absolute", "--git-common-dir")) != plan["common_dir"]):
            raise Conflict("Source repository changed during cleanup")
