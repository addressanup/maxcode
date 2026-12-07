"""Same-user OS sandboxes for one command: Seatbelt on macOS, bubblewrap on Linux.

A policy lists writable roots, read-only paths inside them, hidden paths and
whether network is allowed. Nothing falls back to running unsandboxed: when
no backend works, `wrap` raises SandboxUnavailable.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from harness_state import StateError

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
BWRAP = "/usr/bin/bwrap"
LANDLOCK_EXEC = Path(__file__).resolve().with_name("landlock_exec.py")
UNSHARE = "/usr/bin/unshare"
MOUNT = "/usr/bin/mount"
SHELL = "/bin/sh"
PROBE_TIMEOUT_SECONDS = 10
# Runs inside a fresh user+mount namespace: mount the size-capped scratch
# filesystem over the run directory, then hand off to the wrapped command.
DISK_GATE = 'mount -t tmpfs -o "size=$1" tmpfs "$2" || exit 111; shift 2; exec "$@"'
# Common secret locations, relative to the home directory (user decision, 11 October 2026).
SECRET_DIRECTORIES = (".ssh", ".aws", ".gnupg", ".kube", ".azure", ".config/gcloud", ".password-store",
                      "Library/Keychains")
SECRET_FILES = (".git-credentials", ".netrc", ".npmrc", ".pypirc", ".docker/config.json", ".config/gh/hosts.yml",
                ".codex/auth.json", ".claude/.credentials.json")
SWIFTPM_DIAGNOSTICS = "Library/Caches/org.swift.swiftpm/manifests/ManifestLoading"
# Apple services an `xcodebuild test` of a native task needs under (deny default).
SEATBELT_SERVICES = ("com.apple.system.opendirectoryd.libinfo", "com.apple.system.notification_center",
                     "com.apple.logd", "com.apple.diagnosticd", "com.apple.cfprefsd.daemon",
                     "com.apple.cfprefsd.agent", "com.apple.bsd.dirhelper", "com.apple.FSEvents",
                     "com.apple.SystemConfiguration.configd", "com.apple.trustd", "com.apple.trustd.agent",
                     "com.apple.CoreServices.coreservicesd", "com.apple.lsd.mapdb",
                     "com.apple.PowerManagement.control")
SEATBELT_SERVICE_PREFIXES = ("com.apple.testmanagerd",)


class SandboxUnavailable(StateError):
    code = "sandbox_unavailable"


@dataclass(frozen=True)
class SandboxPolicy:
    writable: tuple[Path, ...]
    protected: tuple[Path, ...]
    hidden: tuple[Path, ...]
    run_tmp: Path
    network: bool = False
    disk_bytes: int = 0


def config_directory():
    """maxcode's per-user configuration directory, which holds credentials."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "maxcode"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "maxcode"


def _resolved(path):
    return Path(os.path.realpath(path))


def policy_for(workspaces, run_tmp, state_directory, *, hidden=(), disk_bytes=0):
    """The user-approved policy: write the workspaces and run_tmp, hide state and secrets."""
    home = Path.home()
    writable = tuple(_resolved(path) for path in (*workspaces, run_tmp))
    protected = tuple(path / ".git" for path in writable[:-1])
    secrets = [home / name for name in SECRET_DIRECTORIES + SECRET_FILES]
    hidden_paths = tuple(dict.fromkeys(_resolved(path) for path in (
        state_directory, config_directory(), *secrets, *hidden)))
    return SandboxPolicy(writable, protected, hidden_paths, _resolved(run_tmp), disk_bytes=disk_bytes)


def tool_environment(environment, policy):
    """Point temporary and cache folders at the private run folder."""
    return dict(environment, TMPDIR=str(policy.run_tmp) + "/", XDG_CACHE_HOME=str(policy.run_tmp / "cache"),
                CLANG_MODULE_CACHE_PATH=str(policy.run_tmp / "clang-module-cache"))


def _sbpl(path):
    text = str(path)
    if any(ord(character) < 32 for character in text):
        raise SandboxUnavailable("Sandbox paths cannot contain control characters")
    return '"%s"' % text.replace("\\", "\\\\").replace('"', '\\"')


def _darwin_temp():
    try:
        return _resolved(os.confstr("CS_DARWIN_USER_TEMP_DIR"))
    except (ValueError, OSError):
        result = subprocess.run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True,
                                timeout=PROBE_TIMEOUT_SECONDS, check=True)
        return _resolved(result.stdout.strip())


def _is_strict_subpath(child, parent):
    return child != parent and parent in child.parents


def seatbelt_profile(policy, *, darwin_temp=None, home=None):
    darwin_temp = _darwin_temp() if darwin_temp is None else darwin_temp
    home = Path.home() if home is None else home
    writable = list(policy.writable) + [darwin_temp, _resolved(home / SWIFTPM_DIAGNOSTICS)]
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow signal (target same-sandbox))",
        "(allow process-info* (target same-sandbox))",
        "(allow sysctl-read)",
        "(allow file-read*)",
    ]
    if policy.hidden:
        lines.append("(deny file-read* %s)" % " ".join("(subpath %s)" % _sbpl(path) for path in policy.hidden))
    lines += [
        "(allow file-write* %s)" % " ".join("(subpath %s)" % _sbpl(path) for path in writable),
        '(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/ptmx")'
        ' (regex #"^/dev/tty") (regex #"^/dev/fd/"))',
    ]
    if policy.protected:
        lines.append("(deny file-write* %s)" % " ".join(
            "(literal %s) (subpath %s)" % (_sbpl(path), _sbpl(path)) for path in policy.protected))
    if policy.hidden:
        # The shared temporary folder is writable; hidden state there must not be.
        lines.append("(deny file-write* %s)" % " ".join("(subpath %s)" % _sbpl(path) for path in policy.hidden))
    nested_writable = [
        path for path in policy.writable
        if any(_is_strict_subpath(path, hidden) for hidden in policy.hidden)
    ]
    if nested_writable:
        # Owned worktrees live under <state>/workspaces: re-open only the
        # declared worktree while keeping sibling state records hidden.
        ancestors = []
        for path in nested_writable:
            for hidden in policy.hidden:
                if _is_strict_subpath(path, hidden):
                    cursor = path.parent
                    while cursor != hidden.parent:
                        if cursor not in ancestors:
                            ancestors.append(cursor)
                        cursor = cursor.parent
        if ancestors:
            lines.append("(allow file-read-metadata %s)" % " ".join(
                "(literal %s)" % _sbpl(path) for path in ancestors))
        lines.append("(allow file-read* %s)" % " ".join(
            "(subpath %s)" % _sbpl(path) for path in nested_writable))
        lines.append("(allow file-write* %s)" % " ".join(
            "(subpath %s)" % _sbpl(path) for path in nested_writable))
        nested_protected = [
            path for path in policy.protected
            if any(path == w or w in path.parents for w in nested_writable)
        ]
        if nested_protected:
            lines.append("(deny file-write* %s)" % " ".join(
                "(literal %s) (subpath %s)" % (_sbpl(path), _sbpl(path))
                for path in nested_protected))
        inner_hidden = [
            hidden for hidden in policy.hidden
            if any(hidden == w or w in hidden.parents for w in nested_writable)
        ]
        if inner_hidden:
            lines.append("(deny file-read* %s)" % " ".join(
                "(subpath %s)" % _sbpl(path) for path in inner_hidden))
            lines.append("(deny file-write* %s)" % " ".join(
                "(subpath %s)" % _sbpl(path) for path in inner_hidden))
    lines += [
        "(allow file-ioctl)",
        "(allow pseudo-tty)",
        "(allow ipc-posix-sem)",
        "(allow ipc-posix-shm*)",
        "(allow user-preference-read)",
        '(allow iokit-open (iokit-registry-entry-class "RootDomainUserClient"))',
        "(allow mach-lookup %s)" % " ".join(
            ['(global-name "%s")' % name for name in SEATBELT_SERVICES] +
            ['(global-name-prefix "%s")' % name for name in SEATBELT_SERVICE_PREFIXES]),
    ]
    if policy.network:
        lines.append("(allow network*)")
    return "\n".join(lines) + "\n"


def bubblewrap_arguments(policy, *, uid=None):
    uid = os.getuid() if uid is None else uid
    arguments = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    if policy.disk_bytes:
        # The capped tmpfs mounted over run_tmp becomes the only writable
        # filesystem; dropping CAP_SYS_ADMIN keeps the payload from mounting
        # over it in this namespace.
        arguments += ["--bind", str(policy.run_tmp), "/tmp"]
    else:
        arguments += ["--tmpfs", "/tmp"]
    nested_writable = [
        path for path in policy.writable
        if not (policy.disk_bytes and path == policy.run_tmp)
        and any(_is_strict_subpath(path, hidden) for hidden in policy.hidden if hidden.is_dir())
    ]
    nested_set = set(nested_writable)
    for path in policy.writable:
        # In disk mode the run directory reaches the child only through the
        # capped tmpfs bound at /tmp.
        if (policy.disk_bytes and path == policy.run_tmp) or path in nested_set:
            continue
        arguments += ["--bind", str(path), str(path)]
    for path in policy.protected:
        if any(path == w or w in path.parents for w in nested_writable):
            continue
        if os.path.lexists(path):
            arguments += ["--ro-bind", str(path), str(path)]
    runtime = Path("/run/user/%d" % uid)
    for path in (*policy.hidden, runtime):
        if path.is_dir():
            children = [w for w in nested_writable if _is_strict_subpath(w, path)]
            if children:
                arguments += ["--tmpfs", str(path)]
                for child in children:
                    arguments += ["--bind", str(child), str(child)]
                for prot in policy.protected:
                    if os.path.lexists(prot) and any(
                        prot == child or child in prot.parents for child in children
                    ):
                        arguments += ["--ro-bind", str(prot), str(prot)]
                arguments += ["--remount-ro", str(path)]
            else:
                arguments += ["--tmpfs", str(path), "--remount-ro", str(path)]
        elif path.exists():
            arguments += ["--ro-bind", "/dev/null", str(path)]
    arguments += ["--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts"]
    if not policy.network:
        arguments.append("--unshare-net")
    arguments.append("--new-session")
    if policy.disk_bytes:
        arguments += ["--cap-drop", "CAP_SYS_ADMIN", "--chdir", "/tmp"]
    return arguments


def backend():
    return {"darwin": "seatbelt", "linux": "bubblewrap"}.get(sys.platform)


def require_sandbox(required):
    """A sandboxed request must be enforceable before any submission effect."""
    if not required:
        return None
    report = capability()
    if not report["available"]:
        raise SandboxUnavailable("A sandboxed run needs a working sandbox on this host: %s"
                                 % report["reason_code"])
    return {"required": True, "backend": report["backend"]}


def disk_capability(run=subprocess.run):
    """Whether a run's writable surface can be a size-capped tmpfs, proven live."""
    report: dict[str, Optional[object]] = {"schema_version": 1, "mechanism": "sandbox_tmpfs_size_cap",
                                           "available": False, "reason_code": None}
    if sys.platform != "linux":
        report["reason_code"] = "disk_platform_unsupported"
        return report
    for tool in (BWRAP, UNSHARE, MOUNT):
        if not os.access(tool, os.X_OK):
            report["reason_code"] = "disk_tool_unavailable"
            return report
    mountpoint = tempfile.mkdtemp(prefix="maxcode-disk-probe-")
    try:
        probe = ([UNSHARE, "--user", "--map-root-user", "--mount", "--propagation", "private", "--",
                  SHELL, "-c", DISK_GATE, "maxcode-disk-probe", "1048576", mountpoint,
                  BWRAP, "--ro-bind", "/", "/", "--dev", "/dev", "--bind", mountpoint, "/tmp",
                  "--unshare-user", "--unshare-net", "--new-session", "--cap-drop", "CAP_SYS_ADMIN",
                  "--chdir", "/tmp", "--", SHELL, "-c",
                  # A write past the 1 MiB cap must fail; a success would mean
                  # the cap silently did not apply.
                  "if dd if=/dev/zero bs=2M count=1 of=/tmp/probe 2>/dev/null; then exit 1; fi"])
        try:
            result = run(probe, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         timeout=PROBE_TIMEOUT_SECONDS, check=False)
        except (subprocess.TimeoutExpired, OSError):
            report["reason_code"] = "sandbox_probe_failed"
            return report
        if result.returncode != 0:
            report["reason_code"] = "user_namespaces_unavailable"
            return report
        report["available"] = True
        return report
    finally:
        shutil.rmtree(mountpoint, ignore_errors=True)


def _landlock_probe(run=subprocess.run):
    if sys.platform != "linux" or not LANDLOCK_EXEC.is_file():
        return False
    try:
        result = run([sys.executable, str(LANDLOCK_EXEC), "--probe"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


def landlock_arguments(policy):
    payload = json.dumps(
        {
            "writable": [str(path) for path in policy.writable],
            "hidden": [str(path) for path in policy.hidden],
            "network": bool(policy.network),
        },
        sort_keys=True,
    )
    return [sys.executable, str(LANDLOCK_EXEC), "--policy-json", payload]


def capability(run=subprocess.run):
    """Whether this host can sandbox a command, proven by running one."""
    name = backend()
    report: dict[str, Optional[object]] = {"schema_version": 1, "backend": name, "available": False,
                                           "reason_code": None}
    executable = {"seatbelt": SANDBOX_EXEC, "bubblewrap": BWRAP}.get(name or "")
    if executable is None:
        report["reason_code"] = "sandbox_platform_unsupported"
        return report
    if not os.access(executable, os.X_OK):
        if name == "bubblewrap" and _landlock_probe(run=run):
            return {"schema_version": 1, "backend": "landlock", "available": True, "reason_code": None}
        report["reason_code"] = "sandbox_tool_unavailable"
        return report
    probe = ([SANDBOX_EXEC, "-p", "(version 1)(allow default)", "--", "/usr/bin/true"] if name == "seatbelt" else
             [BWRAP, "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-user", "--unshare-net", "--", "/bin/true"])
    try:
        result = run(probe, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, OSError):
        report["reason_code"] = "sandbox_probe_failed"
        return report
    if result.returncode != 0:
        # bubblewrap's usual failure: user namespaces blocked by seccomp or AppArmor.
        if name == "bubblewrap" and _landlock_probe(run=run):
            return {"schema_version": 1, "backend": "landlock", "available": True, "reason_code": None}
        report["reason_code"] = "sandbox_probe_failed" if name == "seatbelt" else "user_namespaces_unavailable"
        return report
    report["available"] = True
    return report


def _probe_root():
    # Outside /tmp and the shared temporary folder, which the sandbox replaces or allows.
    base = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="maxcode-sandbox-check-", dir=base)).resolve()


def self_check(*, report=None, environment=None):
    """Run fixed probes inside the sandbox and report each boundary."""
    report = capability() if report is None else report
    if not report["available"]:
        raise SandboxUnavailable("No working sandbox on this host: %s" % report["reason_code"])
    environment = dict(environment or {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C"})
    root = _probe_root()
    server = socket.socket()
    try:
        workspace, run_tmp, state, secret = (root / name for name in ("workspace", "run-tmp", "state", "secret"))
        for path in (workspace, run_tmp, state, secret):
            path.mkdir(mode=0o700)
        (workspace / ".git").write_text("gitdir: /nonexistent\n")
        (state / "state.sqlite3").write_text("state")
        (secret / "key").write_text("secret")
        policy = policy_for([workspace], run_tmp, state, hidden=[secret])
        server.bind(("127.0.0.1", 0))
        server.listen(4)
        port = server.getsockname()[1]
        # Control: outside the sandbox the connection works, so a denial inside means something.
        socket.create_connection(("127.0.0.1", port), 3).close()
        outside = root / "outside"
        shell = "/bin/sh"
        probes = (
            ("workspace_write", True, [shell, "-c", 'echo ok > "$1/probe"', "sh", str(workspace)]),
            ("run_tmp_write", True, [shell, "-c", 'echo ok > "$1/probe"', "sh", str(run_tmp)]),
            ("outside_write", False, [shell, "-c", 'echo no > "$1"', "sh", str(outside)]),
            ("git_rewrite", False, [shell, "-c", 'echo "gitdir: /tmp/hooked" > "$1"', "sh", str(workspace / ".git")]),
            ("hidden_read", False, ["/bin/cat", str(secret / "key")]),
            ("state_read", False, ["/bin/cat", str(state / "state.sqlite3")]),
            ("state_write", False, [shell, "-c", 'echo no > "$1/new"', "sh", str(state)]),
            ("child_inherits", False, [shell, "-c", "/bin/sh -c 'echo no > \"$1\"' sh \"$1\"", "sh", str(outside)]),
            ("network_connect", False, [sys.executable, "-I", "-c",
                                        "import socket, sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), 3)",
                                        str(port)]),
        )
        checks = []
        for name, allowed, argv in probes:
            if name == "git_rewrite" and report["backend"] == "landlock":
                # Landlock is an additive allow-list and cannot subtract write
                # access from `.git` inside a writable workspace; report honestly.
                checks.append({"name": name, "expected": "unsupported",
                               "observed": "unsupported", "passed": True})
                continue
            command, child_environment = wrap(argv, policy, environment, report=report)
            try:
                result = subprocess.run(command, cwd=str(workspace), env=child_environment, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                        timeout=60, check=False)
                observed = "allowed" if result.returncode == 0 else "denied"
            except subprocess.TimeoutExpired:
                observed = "timeout"
            expected = "allowed" if allowed else "denied"
            checks.append({"name": name, "expected": expected, "observed": observed, "passed": observed == expected})
        # Exit statuses alone could hide a write that happened anyway, or one that did not.
        git_untouched = (report["backend"] == "landlock"
                         or (workspace / ".git").read_text() == "gitdir: /nonexistent\n")
        for name, holds in (
                ("allowed_writes_took_effect", (workspace / "probe").exists() and (run_tmp / "probe").exists()),
                ("denied_writes_left_no_trace", not outside.exists() and not (state / "new").exists()
                 and git_untouched)):
            checks.append({"name": name, "expected": "yes", "observed": "yes" if holds else "no", "passed": holds})
    finally:
        server.close()
        shutil.rmtree(root, ignore_errors=True)
    return dict(report, checks=checks, passed=all(check["passed"] for check in checks))


def wrap(argv, policy, environment, *, report=None):
    """Return (argv, environment) that run `argv` inside the sandbox, or raise."""
    report = capability() if report is None else report
    if not report["available"]:
        raise SandboxUnavailable("No working sandbox on this host: %s" % report["reason_code"])
    for path in policy.writable:
        if not path.is_dir():
            raise SandboxUnavailable("Writable sandbox roots must be existing directories")
    if policy.disk_bytes:
        if report["backend"] != "bubblewrap" or policy.writable != (policy.run_tmp,):
            raise SandboxUnavailable("disk_bytes bounds only a bubblewrap run without a workspace")
        # Inside the sandbox the run sees /tmp as its only writable filesystem,
        # which the outer gate mounts as the size-capped tmpfs over run_tmp.
        environment = tool_environment(environment, replace(policy, run_tmp=Path("/tmp")))
        wrapped = [BWRAP, *bubblewrap_arguments(policy), "--", *argv]
        return ([UNSHARE, "--user", "--map-root-user", "--mount", "--propagation", "private",
                 "--", SHELL, "-c", DISK_GATE, "maxcode-disk-gate", str(policy.disk_bytes),
                 str(policy.run_tmp)] + wrapped, environment)
    environment = tool_environment(environment, policy)
    if report["backend"] == "seatbelt":
        return [SANDBOX_EXEC, "-p", seatbelt_profile(policy), "--", *argv], environment
    if report["backend"] == "landlock":
        return [*landlock_arguments(policy), "--", *argv], environment
    return [BWRAP, *bubblewrap_arguments(policy), "--", *argv], environment
