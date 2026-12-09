"""The Claude Code external-agent adapter boundary.

One pinned launch mode: `claude -p TASK --output-format json
--permission-mode bypassPermissions --permission-prompts none
--no-session-persistence --prompt-suggestions false`. Print mode is the
non-interactive surface; the JSON output is the versioned result wire.

The runtime enforces the process boundary — a workspace cwd, the OS
sandbox when requested, a lifetime cap, bounded output and the shared
cancellation path. Claude Code's internal tools keep their native cycle:
the pinned permission mode bypasses its prompts, so the sandbox is the
real containment, and the capability report says so. The child needs the
user's HOME to reach its own sign-in; this runtime never reads Claude
Code's credentials. `--no-session-persistence` is pinned because a
restored transcript is not resumed execution (R3).
"""

import json
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path

from .broker import _ProcessBroker
from .control import child_environment
from .processes import ProcessStopped

ADAPTER_ID = "claude-code"
TESTED_VERSION = "2.1.291"
VERSION_TIMEOUT = 5
VERSION_CAP = 65536
TASK_CAP = 16384

PINNED_FLAGS = (
    "--output-format", "json",
    "--permission-mode", "bypassPermissions",
    "--permission-prompts", "none",
    "--no-session-persistence",
    "--prompt-suggestions", "false",
)

# What the adapter actually enforces, for capability reports. Internal
# tool decisions stay native; claiming otherwise would be a lie.
CAPABILITIES = {
    "adapter": ADAPTER_ID,
    "tested_version": TESTED_VERSION,
    "launch_mode": "print",
    "enforced": [
        "workspace cwd binding",
        "OS sandbox filesystem confinement when --sandbox is declared",
        "lifetime cap via the shared timeout path",
        "bounded output capture on the task's output stream",
        "SIGTERM/SIGKILL cancellation through the owned resource record",
    ],
    "not_enforced": [
        "Claude Code internal tool permissioning (pinned bypass mode)",
        "mid-run pause (cancellation only)",
        "native session resume or transcript import",
        "token or dollar budgets",
        "network confinement (the agent's own API needs it)",
    ],
    "credentials": ("the user's own Claude sign-in; the runtime launches "
                    "the binary and never reads its credentials"),
    "license": "Anthropic Commercial Terms apply to redistribution",
}


def discover(binary=None):
    """Locate the claude binary and read its version, bounded and timed.

    Returns {available, path, version, error_code} — discovery failure is
    a report, not an exception, so doctor surfaces stay honest.
    """
    path = binary or shutil.which("claude")
    if not path:
        return {"available": False, "path": None, "version": None,
                "error_code": "claude_binary_not_found"}
    try:
        probe = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               env=environment(path),
                               timeout=VERSION_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "path": path, "version": None,
                "error_code": "claude_version_probe_failed"}
    text = probe.stdout[:VERSION_CAP].decode("utf-8", errors="replace").strip()
    match = re.match(r"^(\d+\.\d+\.\d+)", text)
    if probe.returncode != 0 or match is None:
        return {"available": False, "path": path, "version": None,
                "error_code": "claude_version_unreadable"}
    version = match.group(1)
    return {"available": True, "path": path, "version": version,
            "tested_version": TESTED_VERSION,
            "compatible": version.split(".")[0] == TESTED_VERSION.split(".")[0],
            "error_code": None}


def build_argv(binary, task, *, model=None, stream=False):
    flags = list(PINNED_FLAGS)
    if stream:
        idx = flags.index("--output-format")
        flags[idx + 1] = "stream-json"
        flags.insert(idx + 2, "--verbose")
    if model:
        flags.extend(["--model", str(model)])
    return [binary, "-p", task] + flags


_STANDARD_TOOL_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin")


def _current_user():
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        return None


def environment(binary=None):
    """The child's environment: our credentials stay hidden, while HOME and USER
    are resolved from the OS account when missing so claude reaches the user's
    own sign-in (including macOS Keychain) — which we never open."""
    env = child_environment()
    for key in ("HOME", "TERM", "USER", "LOGNAME", "TMPDIR", "CLAUDE_CONFIG_DIR"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    env.setdefault("HOME", str(Path.home()))
    user = _current_user()
    if user:
        env.setdefault("USER", user)
        env.setdefault("LOGNAME", user)
    path_parts = []
    if binary:
        path_parts.append(str(Path(binary).parent))
    path_parts.extend(p for p in env["PATH"].split(os.pathsep) if p)
    for extra_dir in _STANDARD_TOOL_DIRS:
        if os.path.isdir(extra_dir):
            path_parts.append(extra_dir)
    env["PATH"] = os.pathsep.join(dict.fromkeys(path_parts))
    env.pop("PYTHONPATH", None)
    return env


def parse_result(output):
    """Normalize the final JSON result object; garbage is `unreadable`.

    `--output-format json` emits one document; anything else means the
    wire changed or the child never reached its result phase.
    """
    if type(output) is bytes:
        text = output.decode("utf-8", errors="replace")
    else:
        text = output
    document = None
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                document = json.loads(line)
            except ValueError:
                continue
            break
    if document is None and text.strip().startswith("{"):
        try:
            document = json.loads(text)
        except ValueError:
            document = None
    if type(document) is not dict or document.get("type") != "result":
        return {"parse": "unreadable"}
    # Canonical records carry integers, not floats: cost lands as
    # micro-dollars and durations as whole milliseconds.
    cost = document.get("total_cost_usd")
    duration = document.get("duration_ms")
    return {
        "parse": "ok",
        "is_error": bool(document.get("is_error")),
        "result": (document.get("result") or "")[:4096],
        "session_id": document.get("session_id"),
        "num_turns": document.get("num_turns"),
        "duration_ms": (int(duration)
                        if isinstance(duration, (int, float))
                        and not isinstance(duration, bool) else None),
        "cost_usd_millionths": (int(round(cost * 1000000))
                                if isinstance(cost, (int, float))
                                and not isinstance(cost, bool) else None),
    }


class ClaudeBroker(_ProcessBroker):
    """Supervisor-owned handle for one bounded claude print-mode run.

    Same lifecycle as the diagnostic fixtures: one admitted child, owned
    cancellation, bounded output mirrored to the task stream, and the
    JSON result parsed into the settled event payload. Nothing in this
    process opens Claude's credential stores — the child reads its own
    sign-in under the user's HOME.
    """

    _purpose = "external_agent"

    def __init__(self, owner, lease):
        super().__init__(owner, lease)
        self._captured = bytearray()
        self._cap = 0
        self._line_buf = bytearray()
        self._last_result_line = None

    def run_claude(self, cwd):
        """Run the pinned launch mode; return (ProcessResult, verdict)."""
        config = self._require_owner()["config"]
        found = discover(config.get("binary"))
        if not found["available"]:
            raise ProcessStopped(found["error_code"])
        argv = build_argv(
            found["path"],
            config["task"],
            model=config.get("model"),
            stream=bool(config.get("stream")),
        )
        env = environment(found["path"])
        timeout = config["timeout_seconds"]
        self._cap = config["output_limit"]
        if self._sandbox:
            extra = [Path.home() / ".claude"] if (Path.home() / ".claude").is_dir() else []
            argv, env, cwd = self._sandboxed(argv, env, cwd,
                                           extra_writable=extra, network=True)
        try:
            result = self._run(argv, cwd=cwd, env=env, timeout=timeout + 5,
                               output_limit=self._cap,
                               merge_stderr=True,
                               on_start=self._started, on_output=self._output)
        finally:
            if self._run_tmp:
                shutil.rmtree(self._run_tmp, ignore_errors=True)
        if self._line_buf:
            self._inspect_line(bytes(self._line_buf))
            self._line_buf.clear()
        parsed = (
            parse_result(self._last_result_line)
            if self._last_result_line is not None
            else parse_result(bytes(self._captured))
        )
        verdict = dict(parsed,
                       adapter=ADAPTER_ID, version=found["version"],
                       compatible=found.get("compatible"),
                       launch_mode="print", exit_code=result.returncode)
        self._owner.store.record_external_result(
            self._owner.task_id, self._token, verdict,
            expected_generation=self._generation)
        return result, verdict

    def _inspect_line(self, raw_line):
        stripped = raw_line.strip()
        if not stripped.startswith(b"{") or b'"result"' not in stripped:
            return
        try:
            doc = json.loads(stripped.decode("utf-8", errors="replace"))
        except ValueError:
            return
        if type(doc) is dict and doc.get("type") == "result":
            self._last_result_line = stripped

    def _output(self, data):
        self._require_owner()
        self._owner.store.append_output(self._owner.task_id, self._token, data,
                                        expected_generation=self._generation)
        remaining = self._cap - len(self._captured)
        if remaining > 0:
            self._captured += data[:remaining]
        self._line_buf += data
        while b"\n" in self._line_buf:
            nl = self._line_buf.index(b"\n")
            raw_line = bytes(self._line_buf[:nl])
            del self._line_buf[:nl + 1]
            self._inspect_line(raw_line)
