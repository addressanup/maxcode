"""Linux Landlock fallback sandbox helper (ABI v4+, pure Python + ctypes).

Used on Linux when `bubblewrap` is unavailable (for example, Ubuntu hosts
restricting unprivileged user namespaces without the AppArmor profile, or
unprivileged containers). Landlock enforces an allow-list filesystem boundary
and TCP network denial (ABI v4, Linux 6.7+). It has no PID/mount namespaces
and cannot subtract write access from `.git` inside a writable workspace;
`sandbox.py` reports those limits honestly.
"""

import argparse
import ctypes
import ctypes.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

# Unified Linux syscall numbers (x86_64 and aarch64).
SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
PR_SET_NO_NEW_PRIVS = 38

LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
LANDLOCK_RULE_PATH_BENEATH = 1

# Filesystem access rights (ABI v1–v3, supported by ABI v4+).
FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REMOVE_DIR = 1 << 4
FS_REMOVE_FILE = 1 << 5
FS_MAKE_CHAR = 1 << 6
FS_MAKE_DIR = 1 << 7
FS_MAKE_REG = 1 << 8
FS_MAKE_SOCK = 1 << 9
FS_MAKE_FIFO = 1 << 10
FS_MAKE_BLOCK = 1 << 11
FS_MAKE_SYM = 1 << 12
FS_REFER = 1 << 13
FS_TRUNCATE = 1 << 14

FS_ALL_ABI4 = (
    FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_READ_DIR
    | FS_REMOVE_DIR | FS_REMOVE_FILE | FS_MAKE_CHAR | FS_MAKE_DIR
    | FS_MAKE_REG | FS_MAKE_SOCK | FS_MAKE_FIFO | FS_MAKE_BLOCK
    | FS_MAKE_SYM | FS_REFER | FS_TRUNCATE
)
FS_RO_DIR = FS_EXECUTE | FS_READ_FILE | FS_READ_DIR
FS_RO_FILE = FS_EXECUTE | FS_READ_FILE
FS_RW_DIR = (
    FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_READ_DIR
    | FS_REMOVE_DIR | FS_REMOVE_FILE | FS_MAKE_DIR | FS_MAKE_REG
    | FS_MAKE_FIFO | FS_MAKE_SYM | FS_REFER | FS_TRUNCATE
)
FS_RW_FILE = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_TRUNCATE

# Network access rights (ABI v4, Linux 6.7+).
NET_BIND_TCP = 1 << 0
NET_CONNECT_TCP = 1 << 1
NET_ALL_ABI4 = NET_BIND_TCP | NET_CONNECT_TCP
MIN_ABI_VERSION = 4

SYSTEM_RO_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt", "/proc", "/sys", "/dev")
SYSTEM_RW_DEVICES = ("/dev/null", "/dev/zero", "/dev/tty", "/dev/ptmx")

LANDLOCK_NOT_ENFORCED = (
    "pid_namespace",
    "mount_namespace",
    "udp_network",
    "readonly_git_inside_writable_workspace",
)


class LandlockRulesetAttr(ctypes.Structure):
    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
    ]


class LandlockPathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    ]


def _load_libc() -> Any:
    name = ctypes.util.find_library("c") or "libc.so.6"
    libc = ctypes.CDLL(name, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def abi_version() -> int:
    """Return the running kernel's Landlock ABI version, or 0 if unavailable."""
    if sys.platform != "linux":
        return 0
    try:
        libc = _load_libc()
    except OSError:
        return 0
    version = int(
        libc.syscall(
            ctypes.c_long(SYS_LANDLOCK_CREATE_RULESET),
            ctypes.c_void_p(0),
            ctypes.c_size_t(0),
            ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
        )
    )
    return version if version > 0 else 0


def _is_same_or_subpath(path: Path, ancestor: Path) -> bool:
    return path == ancestor or ancestor in path.parents


def _is_strict_ancestor(ancestor: Path, descendant: Path) -> bool:
    return ancestor != descendant and ancestor in descendant.parents


def expand_non_hidden_roots(
    roots: Sequence[Path],
    hidden: Sequence[Path],
    *,
    max_depth: int = 4,
) -> list[Path]:
    """Expand `roots` so no returned path equals, sits under, or encloses any hidden path."""
    resolved_hidden = [Path(os.path.realpath(str(p))) for p in hidden]
    accepted: list[Path] = []
    seen: set[Path] = set()

    def _visit(candidate: Path, depth: int) -> None:
        resolved = Path(os.path.realpath(str(candidate)))
        if resolved in seen or not resolved.exists():
            return
        if any(_is_same_or_subpath(resolved, h) for h in resolved_hidden):
            return
        encloses_hidden = any(_is_strict_ancestor(resolved, h) for h in resolved_hidden)
        if not encloses_hidden:
            seen.add(resolved)
            accepted.append(resolved)
            return
        if depth >= max_depth or not resolved.is_dir():
            return
        try:
            children = sorted(resolved.iterdir())
        except OSError:
            return
        for child in children:
            if child.is_symlink():
                continue
            _visit(child, depth + 1)

    for root in roots:
        _visit(Path(root), 0)
    return accepted


def build_rule_plan(
    writable: Sequence[str],
    hidden: Sequence[str],
    *,
    network: bool = False,
    uid: Optional[int] = None,
    extra_ro_roots: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute the concrete Landlock allow-list rule plan for a sandbox policy."""
    uid = os.getuid() if uid is None else uid
    hidden_paths = [Path(p) for p in hidden] + [Path("/run/user/%d" % uid)]
    writable_paths = [Path(p) for p in writable]

    ro_candidates = [Path(p) for p in SYSTEM_RO_ROOTS]
    for extra in extra_ro_roots:
        ro_candidates.append(Path(extra))
    # Ensure the Python interpreter prefix itself stays readable when installed outside /usr.
    for prefix in (sys.prefix, sys.base_prefix):
        if prefix:
            ro_candidates.append(Path(prefix))

    ro_allowed = expand_non_hidden_roots(ro_candidates, hidden_paths)
    # Owned worktrees live under <state>/workspaces/<id>: a hidden parent does
    # not cancel an explicitly granted child worktree, while hidden files inside
    # the writable root remain excluded.
    rw_allowed: list[Path] = []
    seen_rw: set[Path] = set()
    for candidate in writable_paths:
        resolved = Path(os.path.realpath(str(candidate)))
        inner_hidden = [
            h for h in hidden_paths
            if _is_same_or_subpath(Path(os.path.realpath(str(h))), resolved)
        ]
        for path in expand_non_hidden_roots([resolved], inner_hidden):
            if path not in seen_rw:
                seen_rw.add(path)
                rw_allowed.append(path)
    rw_devices = [Path(p) for p in SYSTEM_RW_DEVICES if Path(p).exists()]

    return {
        "handled_fs": FS_ALL_ABI4,
        "handled_net": 0 if network else NET_ALL_ABI4,
        "ro_paths": [str(p) for p in ro_allowed],
        "rw_paths": [str(p) for p in rw_allowed],
        "rw_devices": [str(p) for p in rw_devices],
        "network": bool(network),
        "not_enforced": list(LANDLOCK_NOT_ENFORCED),
    }


def _add_path_rule(libc: Any, ruleset_fd: int, path: Path, *, writable: bool) -> None:
    o_path = getattr(os, "O_PATH", 0o10000000)
    flags = o_path | os.O_CLOEXEC
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return
    try:
        is_dir = path.is_dir()
        if writable:
            rights = FS_RW_DIR if is_dir else FS_RW_FILE
        else:
            rights = FS_RO_DIR if is_dir else FS_RO_FILE
        attr = LandlockPathBeneathAttr(allowed_access=rights, parent_fd=fd)
        res = int(
            libc.syscall(
                ctypes.c_long(SYS_LANDLOCK_ADD_RULE),
                ctypes.c_int(ruleset_fd),
                ctypes.c_int(LANDLOCK_RULE_PATH_BENEATH),
                ctypes.byref(attr),
                ctypes.c_uint32(0),
            )
        )
        if res < 0:
            err = ctypes.get_errno()
            raise OSError(err, "landlock_add_rule failed for %s: %s" % (path, os.strerror(err)))
    finally:
        os.close(fd)


def apply_landlock(plan: dict[str, Any]) -> None:
    """Install the Landlock ruleset on this process (irreversible, inherited by children)."""
    ver = abi_version()
    if ver < MIN_ABI_VERSION:
        raise OSError("Landlock ABI %d is below required version %d" % (ver, MIN_ABI_VERSION))
    libc = _load_libc()
    attr = LandlockRulesetAttr(
        handled_access_fs=int(plan["handled_fs"]),
        handled_access_net=int(plan["handled_net"]),
    )
    ruleset_fd = int(
        libc.syscall(
            ctypes.c_long(SYS_LANDLOCK_CREATE_RULESET),
            ctypes.byref(attr),
            ctypes.c_size_t(ctypes.sizeof(attr)),
            ctypes.c_uint32(0),
        )
    )
    if ruleset_fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, "landlock_create_ruleset failed: %s" % os.strerror(err))
    try:
        for raw in plan["ro_paths"]:
            _add_path_rule(libc, ruleset_fd, Path(raw), writable=False)
        for raw in plan["rw_paths"]:
            _add_path_rule(libc, ruleset_fd, Path(raw), writable=True)
        for raw in plan["rw_devices"]:
            _add_path_rule(libc, ruleset_fd, Path(raw), writable=True)
        if int(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) != 0:
            err = ctypes.get_errno()
            raise OSError(err, "prctl(PR_SET_NO_NEW_PRIVS) failed: %s" % os.strerror(err))
        if int(
            libc.syscall(
                ctypes.c_long(SYS_LANDLOCK_RESTRICT_SELF),
                ctypes.c_int(ruleset_fd),
                ctypes.c_uint32(0),
            )
        ) != 0:
            err = ctypes.get_errno()
            raise OSError(err, "landlock_restrict_self failed: %s" % os.strerror(err))
    finally:
        os.close(ruleset_fd)


def probe() -> bool:
    """Prove Landlock ABI >= 4 can actually create and enforce a minimal ruleset."""
    ver = abi_version()
    if ver < MIN_ABI_VERSION:
        return False
    try:
        libc = _load_libc()
        attr = LandlockRulesetAttr(handled_access_fs=FS_ALL_ABI4, handled_access_net=NET_ALL_ABI4)
        fd = int(
            libc.syscall(
                ctypes.c_long(SYS_LANDLOCK_CREATE_RULESET),
                ctypes.byref(attr),
                ctypes.c_size_t(ctypes.sizeof(attr)),
                ctypes.c_uint32(0),
            )
        )
        if fd < 0:
            return False
        os.close(fd)
        return True
    except OSError:
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Apply Linux Landlock rules and exec a command.")
    parser.add_argument("--probe", action="store_true", help="Exit 0 if Landlock ABI >= 4 works.")
    parser.add_argument("--policy-json", default=None, help="Serialized Landlock policy JSON.")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Command to execute after `--`.")
    args = parser.parse_args(argv)

    if args.probe:
        return 0 if probe() else 1

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not args.policy_json or not command:
        print("landlock_exec requires --policy-json and a command", file=sys.stderr)
        return 2
    try:
        raw_policy = json.loads(args.policy_json)
        plan = build_rule_plan(
            writable=raw_policy.get("writable") or (),
            hidden=raw_policy.get("hidden") or (),
            network=bool(raw_policy.get("network")),
            extra_ro_roots=raw_policy.get("extra_ro_roots") or (),
        )
        apply_landlock(plan)
    except Exception as exc:
        print("landlock_exec failed: %s" % exc, file=sys.stderr)
        return 126
    os.execvp(command[0], command)
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
