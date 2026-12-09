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

import re
import shutil
import subprocess
from pathlib import Path

from .broker import _ProcessBroker
from .control import external_binary, external_environment
from .external_output import (
    DIAGNOSTIC_LIMIT, FRAME_LIMIT, JsonLines, bounded_text, json_frame,
    nonnegative_int, token_total,
)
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
    path = external_binary("claude", binary)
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


def environment(binary=None):
    return external_environment("claude", binary)


def parse_result(output):
    """Normalize the final JSON result object; garbage is `unreadable`.

    `--output-format json` emits one document; anything else means the
    wire changed or the child never reached its result phase.
    """
    if len(output) <= FRAME_LIMIT:
        parsed = normalize_result(json_frame(output))
        if parsed["parse"] == "ok":
            return parsed
    for line in reversed(output.splitlines()):
        if len(line) > FRAME_LIMIT:
            continue
        parsed = normalize_result(json_frame(line))
        if parsed["parse"] == "ok":
            return parsed
    return {"parse": "unreadable"}


def normalize_result(document):
    if (type(document) is not dict or document.get("type") != "result"
            or type(document.get("is_error")) is not bool
            or ("result" in document and type(document["result"]) is not str)):
        return {"parse": "unreadable"}
    return {
        "parse": "ok",
        "is_error": document["is_error"],
        "result": bounded_text(document.get("result"), 4096),
        "session_id": bounded_text(document.get("session_id"), 128) or None,
        "num_turns": nonnegative_int(document.get("num_turns")),
        "duration_ms": nonnegative_int(document.get("duration_ms")),
        "cost_usd_millionths": nonnegative_int(document.get("total_cost_usd"), scale=1000000),
        "tokens": token_total(document.get("usage"), "input_tokens", "output_tokens",
                              "cache_read_input_tokens", "cache_creation_input_tokens"),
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
        self._stderr = bytearray()
        self._frames = JsonLines(self._inspect_line)
        self._verdict = None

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
        cap = config["output_limit"]
        if self._sandbox:
            extra = [Path.home() / ".claude"] if (Path.home() / ".claude").is_dir() else []
            argv, env, cwd = self._sandboxed(argv, env, cwd,
                                           extra_writable=extra, network=True)
        try:
            result = self._run(argv, cwd=cwd, env=env, timeout=timeout + 5,
                               output_limit=cap, on_start=self._started,
                               on_output=self._output, on_stderr=self._diagnostic)
        finally:
            if self._run_tmp:
                shutil.rmtree(self._run_tmp, ignore_errors=True)
        self._frames.finish()
        parsed = self._verdict if self._verdict is not None else parse_result(bytes(self._captured))
        verdict = dict(parsed,
                       adapter=ADAPTER_ID, version=found["version"],
                       compatible=found.get("compatible"),
                       launch_mode="print", exit_code=result.returncode)
        if self._stderr and (result.returncode or parsed.get("parse") != "ok" or parsed.get("is_error")):
            verdict["diagnostic"] = self._stderr.decode("utf-8", "replace").strip()
        self._owner.store.record_external_result(
            self._owner.task_id, self._token, verdict,
            expected_generation=self._generation)
        return result, verdict

    def _inspect_line(self, raw_line):
        doc = json_frame(raw_line)
        if type(doc) is dict and doc.get("type") == "result":
            self._verdict = normalize_result(doc)

    def _diagnostic(self, data):
        self._stderr.extend(data[:max(0, DIAGNOSTIC_LIMIT - len(self._stderr))])

    def _output(self, data):
        self._require_owner()
        self._owner.store.append_output(self._owner.task_id, self._token, data,
                                        expected_generation=self._generation)
        remaining = FRAME_LIMIT - len(self._captured)
        if remaining > 0:
            self._captured += data[:remaining]
        self._frames.feed(data)
