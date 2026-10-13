"""P3 state removal: delete retained state explicitly, never silently.

Removal previews first, blocks on live or unverifiable work, and deletes
only files this runtime owns. Retained workspaces and credentials need
their own explicit flags; foreign files in the state directory are left
untouched and reported.
"""

from contextlib import ExitStack
from pathlib import Path
import shutil
import sqlite3

from harness_state import Conflict, StateError, StorageError
from . import credentials
from .control import _file_lock, state_directory
from .sandbox import config_directory
from .service_install import installer_for
from .store import TERMINAL, TaskStore
from .systemd_units import SupervisorUnitStateUnknown, SupervisorUnitsUnavailable

_DATABASE = ("state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm")


def _locks(directory, held):
    """Probe every lock file; acquired leases stay held by `held`.

    Returns (probed names, blockers) so apply can spot a lock file created
    between its probe glob and the deletion window.
    """
    blockers = []
    probed = set()
    for lock in sorted(directory.glob("*.lock")):
        probed.add(lock.name)
        try:
            acquired = held.enter_context(_file_lock(lock))
        except (OSError, StorageError):
            blockers.append({"code": "lock_unverifiable", "detail": lock.name})
            continue
        if not acquired:
            blockers.append({"code": "lock_held", "detail": lock.name})
    return probed, blockers


def _tasks(directory):
    """Settled-ness from a read-only open; unreadable state blocks removal."""
    database = directory / "state.sqlite3"
    if not database.exists() and not database.is_symlink():
        return {"tasks": 0, "active": 0, "incompatible": False}
    try:
        snapshots = TaskStore(database, read_only=True).list_tasks()
    except (StateError, OSError, sqlite3.Error):
        return {"tasks": None, "active": None, "incompatible": True}
    active = sum(1 for task in snapshots if task["run_state"] not in TERMINAL)
    return {"tasks": len(snapshots), "active": active, "incompatible": False}


def _service_installed(directory):
    try:
        return installer_for(directory).path.exists()
    except (SupervisorUnitsUnavailable, SupervisorUnitStateUnknown):
        return None


def _credential_profiles():
    try:
        return credentials.status()["profiles"]
    except (StateError, OSError):
        return None


def preview(directory, *, remove_workspaces=False, remove_credentials=False):
    """What removal would delete and what blocks it. Never writes."""
    result = {"exists": False, "state_directory": str(directory),
              "remove_workspaces": remove_workspaces,
              "remove_credentials": remove_credentials,
              "tasks": None, "workspaces": [], "files": [], "backups": [],
              "locks": [], "foreign": [], "service_installed": None,
              "credential_profiles": None, "credential_directory": None,
              "blockers": []}
    try:
        directory = state_directory(directory, create=False)
    except FileNotFoundError:
        return result
    result.update({"exists": True, "state_directory": str(directory)})
    with ExitStack() as held:
        probed, lock_blockers = _locks(directory, held)
        result["blockers"] += lock_blockers
        result["locks"] = sorted(probed)

        tasks = _tasks(directory)
        result["tasks"] = tasks["tasks"]
        if tasks["incompatible"]:
            result["blockers"].append(
                {"code": "state_incompatible",
                 "detail": "open it with a binary matching the stored format first"})
        elif tasks["active"]:
            result["blockers"].append(
                {"code": "active_runs",
                 "detail": "%d task(s) are not settled" % tasks["active"]})

        workspaces = directory / "workspaces"
        if workspaces.is_dir() and not workspaces.is_symlink():
            result["workspaces"] = sorted(child.name for child in workspaces.iterdir())
            if result["workspaces"] and not remove_workspaces:
                result["blockers"].append(
                    {"code": "retained_workspaces",
                     "detail": "unintegrated work is preserved by default; clean "
                               "each workspace or pass --remove-workspaces"})

        result["backups"] = sorted(candidate.name for candidate in
                                   directory.glob("state.pre-*.sqlite3"))
        owned = set(_DATABASE) | set(result["locks"]) | set(result["backups"])
        result["files"] = sorted(name for name in owned if
                                 (directory / name).exists() or (directory / name).is_symlink())
        known = set(result["files"]) | {"workspaces"}
        result["foreign"] = sorted(
            child.name for child in directory.iterdir()
            if child.name not in known and not child.name.startswith("state.pre-"))

        installed = _service_installed(directory)
        result["service_installed"] = installed
        if installed:
            result["blockers"].append(
                {"code": "service_installed",
                 "detail": "an installed queue-service unit would recreate state; "
                           "run harness service uninstall first"})

        profiles = _credential_profiles()
        try:
            result["credential_directory"] = str(config_directory())
        except RuntimeError:
            pass
        if profiles is not None:
            result["credential_profiles"] = len(profiles)
        if profiles is None and remove_credentials:
            result["blockers"].append(
                {"code": "credential_index_unreadable",
                 "detail": "credentials fail closed; remove them with auth logout"})
        return result


def apply(directory, *, remove_workspaces=False, remove_credentials=False):
    """Re-verify under held locks, then delete only owned content."""
    plan = preview(directory, remove_workspaces=remove_workspaces,
                   remove_credentials=remove_credentials)
    if not plan["exists"]:
        if remove_credentials and _credential_profiles() is None:
            raise Conflict("Credential removal is blocked: the profile index "
                           "could not be read")
        plan.update({"removed": False, "reason": "no_state_directory",
                     "removed_entries": [], "directory_removed": False,
                     "credentials_removed": _remove_credentials()
                     if remove_credentials else 0})
        return plan
    if plan["blockers"]:
        raise Conflict("State removal is blocked: " + "; ".join(
            "%s (%s)" % (b["code"], b["detail"]) for b in plan["blockers"]))
    directory = Path(plan["state_directory"])

    removed = []
    with ExitStack() as held:
        probed, lock_blockers = _locks(directory, held)
        # A lock file created between this probe and the deletion window is
        # work that arrived unverified — refuse rather than unlink its lease.
        for lock in sorted(directory.glob("*.lock")):
            if lock.name not in probed:
                lock_blockers.append({"code": "lock_unverifiable", "detail": lock.name})
        check = _tasks(directory)
        if check["incompatible"]:
            lock_blockers.append({"code": "state_incompatible",
                                  "detail": "open it with a binary matching the stored format first"})
        elif check["active"]:
            lock_blockers.append({"code": "active_runs",
                                  "detail": "%d task(s) are not settled" % check["active"]})
        if lock_blockers:
            raise Conflict("State removal is blocked: " + "; ".join(
                "%s (%s)" % (b["code"], b["detail"]) for b in lock_blockers))
        workspaces = directory / "workspaces"
        if workspaces.is_dir() and not workspaces.is_symlink() and remove_workspaces:
            for child in sorted(workspaces.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
                removed.append("workspaces/" + child.name)
        for name in plan["files"]:
            candidate = directory / name
            if candidate.is_symlink() or candidate.is_file():
                candidate.unlink()
                removed.append(name)
        for stale in directory.glob("state.pre-*.tmp"):
            stale.unlink()
            removed.append(stale.name)
        for empty in (workspaces, directory):
            try:
                empty.rmdir()
            except OSError:
                pass
        plan.update({"removed": True, "reason": None, "removed_entries": removed,
                     "directory_removed": not directory.exists(),
                     "foreign": sorted(child.name for child in directory.iterdir())
                     if directory.exists() else []})

    plan["credentials_removed"] = (_remove_credentials() if remove_credentials else 0)
    return plan


def _remove_credentials():
    """Delete every profile's stored secret, then the index and store dir."""
    removed = 0
    for profile in _credential_profiles() or []:
        credentials.remove(profile["id"])
        removed += 1
    try:
        config = config_directory()
    except RuntimeError:
        return removed
    (config / credentials.INDEX_NAME).unlink(missing_ok=True)
    for empty in (config / "credentials", config):
        try:
            empty.rmdir()
        except OSError:
            pass
    return removed
