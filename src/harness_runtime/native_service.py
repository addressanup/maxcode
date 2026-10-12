"""Read-only observations of the per-user service manager."""

import os
import stat
import subprocess
import sys
from pathlib import Path


PROBE_TIMEOUT_SECONDS = 2
# macOS keeps background jobs out of these without a privacy grant.
PROTECTED = ("Desktop", "Documents", "Downloads", "Library/Mobile Documents")


def protected_location(path):
    """The protected macOS folder that contains `path`, or None."""
    path = Path(path).expanduser().absolute()
    home = Path.home()
    for name in PROTECTED:
        folder = home / name
        if path == folder or folder in path.parents:
            return str(folder)
    if path.parts[:2] == ("/", "Volumes"):
        return "/Volumes"
    return None


def runtime_location_problem():
    """Why background jobs cannot run this interpreter and package, or None."""
    package = Path(__file__).resolve().parent.parent
    for name, path in (("interpreter", sys.executable), ("interpreter prefix", sys.prefix),
                       ("installed package", package)):
        folder = protected_location(path)
        if folder is not None:
            return name, folder
    return None


def _user_manager_socket(uid):
    directory = Path("/run/user") / str(uid)
    manager_directory = directory / "systemd"
    socket = manager_directory / "private"
    try:
        for path in (directory, manager_directory):
            info = path.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or
                    info.st_mode & (0o077 if path == directory else 0o022)):
                return None, "user_manager_socket_unsafe"
        info = socket.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != uid:
            return None, "user_manager_socket_unsafe"
    except OSError:
        return None, "user_manager_socket_unavailable"
    return directory, None


def preflight():
    manager = {"darwin": "launchd", "linux": "systemd"}.get(sys.platform)
    report = {
        "schema_version": 2,
        "profile": "logged_in_user",
        "manager": manager,
        "manager_reachable": False,
        "probe_reason_code": "service_platform_unsupported",
        "installation_supported": False,
        "reason_code": "native_service_backend_unavailable",
        "logout_survival_supported": False,
    }
    if manager is None:
        return report
    uid = os.getuid()
    if uid == 0 or uid != os.geteuid():
        report["probe_reason_code"] = "service_user_identity_unsupported"
        return report
    executable = "/bin/launchctl" if manager == "launchd" else "/usr/bin/systemctl"
    if not Path(executable).is_file() or not os.access(executable, os.X_OK):
        report["probe_reason_code"] = "service_manager_executable_unavailable"
        return report
    environment = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C"}
    if manager == "launchd":
        command = [executable, "print", "gui/%d" % uid]
    else:
        directory, reason = _user_manager_socket(uid)
        if directory is None:
            report["probe_reason_code"] = reason
            return report
        environment.update(XDG_RUNTIME_DIR=str(directory),
                           DBUS_SESSION_BUS_ADDRESS="unix:path=%s/systemd/private" % directory)
        command = [executable, "--user", "--no-pager", "--no-ask-password", "show", "--property=Version"]
    try:
        result = subprocess.run(command, env=environment, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                close_fds=True, timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        report["probe_reason_code"] = "service_manager_query_timeout"
    except OSError:
        report["probe_reason_code"] = "service_manager_query_unavailable"
    else:
        report["manager_reachable"] = result.returncode == 0
        report["probe_reason_code"] = ("service_manager_observed" if result.returncode == 0
                                       else "service_manager_query_failed")
    if report["manager_reachable"]:
        if manager == "launchd" and runtime_location_problem() is not None:
            report["reason_code"] = "service_runtime_in_protected_folder"
        else:
            report["installation_supported"], report["reason_code"] = True, None
    return report
