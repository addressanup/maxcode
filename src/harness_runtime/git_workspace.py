"""Local Git workspace preparation and observational diffs; no removal or setup.

Git hooks and optional helpers are disabled. Repositories needing external
filters, partial clones, submodules, or conditional configuration are outside
this first workspace boundary. Worktrees separate edits, not permissions.
"""

import base64
import os
import re
import shutil
import stat
import unicodedata
from pathlib import Path

from harness_state import Conflict, InvalidSnapshot, StateError
from .processes import ProcessLaunchFailed, ProcessStopped, run_process

OUTPUT_LIMIT = 2 * 1024 * 1024
GIT_TIMEOUT = 30


class WorkspaceError(StateError):
    code = "workspace_failure"


class WorkspaceUnsupported(WorkspaceError):
    code = "workspace_unsupported"


class GitInterrupted(WorkspaceError):
    code = "git_operation_unconfirmed"


def workspace_request(repository, base_revision=None):
    if type(repository) is not str or not repository or "\0" in repository:
        raise InvalidSnapshot("Repository must be a local directory path")
    if base_revision is not None and (type(base_revision) is not str or
                                     not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base_revision)):
        raise InvalidSnapshot("Base revision must be a full Git commit ID")
    return {"repository": str(Path(repository).expanduser().resolve()),
            "base_revision": base_revision.lower() if base_revision else None}


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def _directory_identity(path):
    try:
        info = Path(path).lstat()
    except FileNotFoundError as exc:
        raise Conflict("A recorded workspace directory is missing") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise Conflict("Expected the recorded directory, not a symlink or file")
    # These are opaque filesystem identities, not JSON arithmetic counters.
    return {"device": str(info.st_dev), "inode": str(info.st_ino)}


def _path_within(path, parent):
    # resolve() follows symlinks but does not normalize case on macOS. Treat
    # case/Unicode variants as overlapping even on case-sensitive filesystems;
    # a conservative false positive is safer than deleting an aliased source.
    path = Path(unicodedata.normalize("NFC", str(path)).casefold())
    parent = Path(unicodedata.normalize("NFC", str(parent)).casefold())
    return path == parent or parent in path.parents


class Git:
    def __init__(self, process_owner=None):
        self.process_owner = process_owner
        self.executable = shutil.which("git", path=os.defpath)
        if not self.executable:
            raise WorkspaceUnsupported("System Git is unavailable")
        # Never inherit Git configuration injection, credentials, pager, or diff
        # helpers from a client environment. Local config is inspected below.
        self.environment = {
            "PATH": os.defpath, "LANG": "C", "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
            "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
            "GIT_COMMITTER_NAME": "Maxcode Runtime", "GIT_COMMITTER_EMAIL": "runtime@maxcode.invalid",
        }
        self.version = self.run(os.path.sep, "--version").decode("ascii", "replace").strip()
        match = re.match(r"git version (\d+)\.(\d+)", self.version)
        if match is None or tuple(map(int, match.groups())) < (2, 31):
            raise WorkspaceUnsupported("Git 2.31 or newer is required")

    def run(self, directory, *arguments, allowed=(0,), env_extra=None):
        command = [self.executable, "--no-pager", "-c", "core.hooksPath=" + os.devnull,
                   "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
                   "-c", "core.attributesFile=" + os.devnull, "-c", "submodule.recurse=false",
                   "-c", "gc.auto=0", "-c", "maintenance.auto=false", *arguments]
        env = self.environment if env_extra is None else dict(self.environment, **env_extra)
        try:
            if self.process_owner is not None:
                # The store imports workspace_request from this module; defer
                # the runtime-dependent broker import until execution.
                from .broker import WorkspaceGitBroker
                broker = WorkspaceGitBroker(self.process_owner, self.process_owner.lease)
                result = broker.run_git(command, cwd=directory, env=env,
                                        timeout=GIT_TIMEOUT, output_limit=OUTPUT_LIMIT)
            else:
                result = run_process(command, cwd=directory, env=env,
                                     timeout=GIT_TIMEOUT, output_limit=OUTPUT_LIMIT)
        except ProcessLaunchFailed as exc:
            raise WorkspaceError("Git process could not start") from exc
        except ProcessStopped as exc:
            # An owned scope failure must reach the supervisor's unconfirmed
            # interruption path, including when cancellation is already pending.
            if (exc.reason in ("cancellation_requested", "supervisor_shutdown") or
                    (self.process_owner is not None and not exc.confirmed)):
                raise
            raise GitInterrupted("Git did not produce a complete bounded result") from exc
        if result.returncode not in allowed:
            raise WorkspaceError("Git operation failed with exit code " + str(result.returncode))
        return result.stdout

    def check_configuration(self, directory):
        # --no-includes makes the rejection independent of include conditions.
        keys = self.run(directory, "config", "--no-includes", "--null", "--name-only", "--list")
        for raw in keys.split(b"\0"):
            key = raw.decode("utf-8", "replace").lower()
            if (key.startswith(("filter.", "include.", "includeif.")) or
                    key in ("extensions.partialclone", "extensions.worktreeconfig", "core.worktree",
                            "core.sparsecheckout", "core.sparsecheckoutcone") or
                    (key.startswith("remote.") and key.endswith(".promisor"))):
                raise WorkspaceUnsupported("Repository requires unsupported filters, includes, or checkout configuration")

    def path(self, directory, *arguments):
        raw = self.run(directory, *arguments)
        return Path(os.fsdecode(raw[:-1] if raw.endswith(b"\n") else raw)).resolve()

    def commit(self, directory, revision):
        value = self.run(directory, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}").strip()
        if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", value):
            raise WorkspaceError("Git did not return a full commit ID")
        return value.decode("ascii")

    def status(self, directory):
        return self.run(directory, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=all")


class Workspaces:
    def __init__(self, runtime, process_owner=None):
        self.runtime = runtime
        self.store = runtime.store
        self.process_owner = process_owner
        self.git = Git(process_owner)

    def prepare(self, task_id, owner):
        if (self.process_owner is None or self.process_owner.task_id != task_id or
                self.process_owner.owner != owner or self.process_owner.store is not self.store):
            raise Conflict("Workspace preparation requires its matching process owner")
        generation = self.process_owner.generation
        snapshot = self.store.get(task_id)
        workspace = snapshot["workspace"]
        request = workspace["request"]
        source = Path(request["repository"])
        self.git.check_configuration(source)
        if self.git.run(source, "rev-parse", "--is-bare-repository").strip() != b"false":
            raise WorkspaceUnsupported("A non-bare working repository is required")
        source = self.git.path(source, "rev-parse", "--show-toplevel")
        common = self.git.path(source, "rev-parse", "--path-format=absolute", "--git-common-dir")
        base = self.git.commit(source, request["base_revision"] or "HEAD")
        tree = self.git.run(source, "ls-tree", "-r", "-z", base)
        if any(entry.startswith(b"160000 ") for entry in tree.split(b"\0")):
            raise WorkspaceUnsupported("Submodules are not supported by this workspace slice")
        parent = self.runtime.directory / "workspaces"
        parent.mkdir(mode=0o700, exist_ok=True)
        parent_identity = _directory_identity(parent)
        destination = parent / workspace["workspace_id"]
        if destination.exists() or destination.is_symlink():
            raise Conflict("The workspace destination is already occupied")
        plan = {
            "repository": str(source), "repository_identity": _directory_identity(source),
            "common_dir": str(common), "common_identity": _directory_identity(common),
            "base_revision": base, "source_head_revision": self.git.commit(source, "HEAD"),
            "source_status_base64": _b64(self.git.status(source)),
            "branch": "maxcode/" + task_id, "path": str(destination),
            "parent_identity": parent_identity,
            "git_version": self.git.version,
        }
        # The intent is durable before Git changes references or creates files.
        self.store.workspace_preparing(task_id, owner, plan, expected_generation=generation)
        self.git.run(source, "worktree", "add", "--no-track", "--lock", "--reason",
                     "Owned by Maxcode " + task_id, "-b", plan["branch"], str(destination), base)
        if self.git.commit(destination, "HEAD") != base or self.git.status(destination):
            raise Conflict("New workspace is not a clean checkout of the recorded base")
        identity = self._identity(plan)
        self.store.workspace_ready(task_id, owner, identity, expected_generation=generation)
        return destination

    def _identity(self, plan):
        path = Path(plan["path"])
        if _directory_identity(path.parent) != plan["parent_identity"]:
            raise Conflict("The workspace parent directory changed")
        directory = _directory_identity(path)
        if not stat.S_ISREG((path / ".git").lstat().st_mode):
            raise Conflict("The workspace Git link was replaced")
        self.git.check_configuration(path)
        if self.git.path(path, "rev-parse", "--show-toplevel") != path:
            raise Conflict("Workspace path no longer matches Git registration")
        common = self.git.path(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if str(common) != plan["common_dir"] or _directory_identity(common) != plan["common_identity"]:
            raise Conflict("Workspace repository identity changed")
        branch = self.git.run(path, "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1)).strip().decode("utf-8")
        if branch != "refs/heads/" + plan["branch"]:
            raise Conflict("Workspace is no longer on its recorded branch")
        git_dir = self.git.path(path, "rev-parse", "--absolute-git-dir")
        if git_dir.parent != common / "worktrees":
            raise Conflict("Workspace registration is outside the repository's linked worktrees")
        linked_path = Path(os.fsdecode((git_dir / "gitdir").read_bytes().rstrip(b"\n")))
        if linked_path != path / ".git":
            raise Conflict("Git registration no longer points to the owned workspace")
        return {"directory": directory, "git_dir": str(git_dir),
                "git_dir_identity": _directory_identity(git_dir),
                "git_link_base64": _b64((path / ".git").read_bytes())}

    def inspect(self, task_id):
        workspace = self.store.get(task_id)["workspace"]
        if workspace is None:
            raise WorkspaceUnsupported("This task has no Git workspace")
        if workspace["state"] != "ready":
            raise Conflict("The workspace is not ready; inspect its recorded preparation outcome")
        if workspace.get("cleanup") is not None:
            raise Conflict("Workspace cleanup is recorded; inspect status for its durable outcome")
        if self._identity(workspace["plan"]) != workspace["identity"]:
            raise Conflict("Workspace identity changed; automatic repair is unavailable")
        path = Path(workspace["plan"]["path"])
        return {"workspace": workspace, "head_revision": self.git.commit(path, "HEAD"),
                "status_base64": _b64(self.git.status(path)), "retained": True}

    def diff(self, task_id):
        report = self.inspect(task_id)
        plan = report["workspace"]["plan"]
        path = Path(plan["path"])
        data = self.git.run(path, "diff", "--no-ext-diff", "--no-textconv", "--binary",
                            "--no-renames", plan["base_revision"], "--")
        untracked = self.git.run(path, "ls-files", "--others", "--exclude-standard", "-z")
        report["diff"] = {"encoding": "base64", "data": _b64(data),
                          "base_revision": plan["base_revision"], "untracked_paths_base64": _b64(untracked),
                          "untracked_content_included": False, "immutable_snapshot": False}
        # This remains an observational diff, not a verified candidate or a lock on user edits.
        self.inspect(task_id)
        return report

    def capture(self, task_id):
        """Freeze the owned worktree as a stable Git tree digest.

        A temporary index seeded from the recorded base revision is synced
        to the worktree (`add -A` covers tracked edits, deletions, modes,
        symlink targets and included untracked files; ignored paths stay
        excluded) and `write-tree` names the result immutably. The
        worktree's own index and HEAD are untouched.
        """
        report = self.inspect(task_id)
        plan = report["workspace"]["plan"]
        path = Path(plan["path"])
        index = Path(report["workspace"]["identity"]["git_dir"]) / "maxcode-verify.index"
        env = {"GIT_INDEX_FILE": str(index)}
        try:
            self.git.run(path, "read-tree", plan["base_revision"], env_extra=env)
            self.git.run(path, "add", "-A", "--", ".", env_extra=env)
            tree = self.git.run(path, "write-tree", env_extra=env).strip().decode("ascii")
        finally:
            try:
                index.unlink()
            except FileNotFoundError:
                pass
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
            raise WorkspaceError("Git did not return a full tree ID")
        report = self.inspect(task_id)
        return {"tree": tree, "base_revision": plan["base_revision"],
                "status_base64": report["status_base64"],
                "worktree": str(path)}
