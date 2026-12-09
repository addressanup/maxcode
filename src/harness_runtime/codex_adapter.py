"""Version-pinned Codex exec adapter using the CLI's own saved sign-in."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .broker import _ProcessBroker
from .claude_adapter import environment as _external_environment
from .processes import ProcessStopped

ADAPTER_ID = "codex-cli"
TESTED_VERSION = "0.174.0"
MODEL = "gpt-6.1-sol"
PINNED_FLAGS = (
    "--ignore-user-config", "--ignore-rules", "--ephemeral",
    "--sandbox", "workspace-write", "--json", "--color", "never",
    "--model", MODEL,
    "-c", 'model_reasoning_effort="medium"',
    "-c", "features.multi_agent=false",
)
CAPABILITIES = {
    "adapter": ADAPTER_ID, "tested_version": TESTED_VERSION, "launch_mode": "exec",
    "enforced": [
        "prepared Git workspace cwd",
        "pinned Codex workspace-write sandbox and approval_policy=never",
        "ignored user configuration and execpolicy rules; child agents disabled",
        "ephemeral execution; no native session continuation",
        "pinned model gpt-6.1-sol with medium reasoning",
        "Maxcode lifetime cap, bounded output and owned process cancellation",
        "additional outer OS sandbox when --sandbox is requested",
    ],
    "not_enforced": [
        "Maxcode per-tool policy or approval gate inside Codex",
        "token or dollar budgets; provider usage is controlled by Codex",
        "mid-run pause or native session resume",
        "whole-tree descendant cleanup on macOS",
    ],
    "credentials": "Codex's own saved sign-in; Maxcode never opens its token store",
    "license": "User supplies the Codex CLI and its account access",
}


def discover(binary=None):
    path = binary or shutil.which("codex")
    if not path:
        return {"available": False, "path": None, "version": None,
                "error_code": "codex_binary_not_found"}
    try:
        result = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=environment(path), timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "path": path, "version": None,
                "error_code": "codex_version_probe_failed"}
    match = re.fullmatch(r"codex-cli (\d+\.\d+\.\d+)",
                         result.stdout[:65536].decode("utf-8", "replace").strip())
    if result.returncode or match is None:
        return {"available": False, "path": path, "version": None,
                "error_code": "codex_version_unreadable"}
    version = match.group(1)
    return {"available": True, "path": path, "version": version,
            "tested_version": TESTED_VERSION, "compatible": version == TESTED_VERSION,
            "error_code": None}


def build_argv(binary, task, *, model=None):
    flags = list(PINNED_FLAGS)
    if model:
        idx = flags.index("--model")
        flags[idx + 1] = str(model)
    return [binary, "-c", 'approval_policy="never"', "exec", *flags, "--", task]


def environment(binary=None):
    env = _external_environment(binary)
    if os.environ.get("CODEX_HOME"):
        env["CODEX_HOME"] = os.environ["CODEX_HOME"]
    return env


def parse_result(output):
    """Normalize a complete JSONL turn; stderr noise is not a terminal event."""
    if type(output) is bytes:
        output = output.decode("utf-8", "replace")
    thread, message, terminal, turns = None, "", None, 0
    failed = False
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            # stderr is merged into the spool; malformed JSON still fails closed.
            if line.lstrip().startswith(("{", "[")):
                return {"parse": "unreadable"}
            continue
        if type(event) is not dict:
            return {"parse": "unreadable"}
        kind = event.get("type")
        if kind == "thread.started":
            thread = event.get("thread_id")
        elif kind == "turn.started":
            terminal = None
        elif kind == "item.completed" and type(event.get("item")) is dict:
            item = event["item"]
            if item.get("type") == "agent_message" and type(item.get("text")) is str:
                message = item["text"][:4096]
        elif kind in ("turn.completed", "turn.failed", "error"):
            terminal = kind
            turns += kind == "turn.completed"
            failed = failed or kind != "turn.completed"
    if terminal is None or type(thread) is not str:
        return {"parse": "unreadable"}
    return {"parse": "ok", "is_error": failed or terminal != "turn.completed",
            "result": message, "session_id": thread, "num_turns": turns,
            "duration_ms": None, "cost_usd_millionths": None}


class CodexBroker(_ProcessBroker):
    _purpose = "external_agent"

    def run_codex(self, cwd):
        config = self._require_owner()["config"]
        found = discover(config.get("binary"))
        if not found["available"]:
            raise ProcessStopped(found["error_code"])
        if not found["compatible"]:
            raise ProcessStopped("codex_version_unsupported")
        argv = build_argv(found["path"], config["task"], model=config.get("model"))
        env = environment(found["path"])
        cap = config["output_limit"]
        captured = bytearray()

        def output(data):
            self._require_owner()
            self._owner.store.append_output(self._owner.task_id, self._token, data,
                                            expected_generation=self._generation)
            captured.extend(data[:max(0, cap - len(captured))])

        def started(pid):
            self._owner.store.started(self._owner.task_id, self._token, pid,
                                      expected_generation=self._generation)

        if self._sandbox:
            codex_home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
            argv, env, cwd = self._sandboxed(argv, env, cwd,
                                           extra_writable=[codex_home], network=True)
        try:
            result = self._run(argv, cwd=cwd, env=env,
                               timeout=config["timeout_seconds"], output_limit=cap,
                               merge_stderr=True, on_start=started, on_output=output)
        finally:
            if self._run_tmp:
                shutil.rmtree(self._run_tmp, ignore_errors=True)
        verdict = dict(parse_result(bytes(captured)), adapter=ADAPTER_ID,
                       version=found["version"], compatible=True,
                       launch_mode="exec", exit_code=result.returncode)
        self._owner.store.record_external_result(self._owner.task_id, self._token, verdict,
                                                 expected_generation=self._generation)
        return result, verdict
