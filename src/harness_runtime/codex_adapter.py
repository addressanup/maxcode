"""Version-pinned Codex exec adapter using the CLI's own saved sign-in."""

import json
import re
import shutil
import subprocess
from pathlib import Path

from .broker import _ProcessBroker
from .control import external_binary, external_environment
from .external_output import (
    DIAGNOSTIC_LIMIT, MAX_SAFE_INTEGER, JsonLines, bounded_text, token_total,
)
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
        "medium reasoning; default model gpt-6.1-sol can be overridden",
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
    path = external_binary("codex", binary)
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
    return external_environment("codex", binary)


class _Result:
    def __init__(self):
        self.thread = self.terminal = None
        self.message = ""
        self.turns = self.tokens = 0
        self.failed = self.malformed = False

    def inspect(self, line):
        if not line.strip() or self.malformed:
            return
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            if line.lstrip().startswith((b"{", b"[")):
                self.malformed = True
            return
        if type(event) is not dict:
            self.malformed = True
            return
        kind = event.get("type")
        if kind == "thread.started":
            self.thread = bounded_text(event.get("thread_id"), 128)
        elif kind == "turn.started":
            self.terminal = None
        elif kind == "item.completed" and type(event.get("item")) is dict:
            item = event["item"]
            if item.get("type") == "agent_message" and type(item.get("text")) is str:
                self.message = bounded_text(item["text"], 4096)
        elif kind in ("turn.completed", "turn.failed", "error"):
            self.terminal = kind
            self.turns += kind == "turn.completed"
            self.failed = self.failed or kind != "turn.completed"
            self.tokens = min(MAX_SAFE_INTEGER, self.tokens + token_total(
                event.get("usage"), "input_tokens", "output_tokens"))

    def verdict(self):
        if self.malformed or self.terminal is None or not self.thread:
            return {"parse": "unreadable"}
        return {"parse": "ok", "is_error": self.failed or self.terminal != "turn.completed",
                "result": self.message, "session_id": self.thread, "num_turns": self.turns,
                "duration_ms": None, "cost_usd_millionths": None, "tokens": self.tokens}


def parse_result(output):
    """Normalize a complete JSONL turn."""
    parsed = _Result()
    frames = JsonLines(parsed.inspect)
    frames.feed(output if type(output) is bytes else output.encode("utf-8", "replace"))
    frames.finish()
    return parsed.verdict()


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
        parsed = _Result()
        frames = JsonLines(parsed.inspect)
        stderr = bytearray()

        def output(data):
            self._require_owner()
            self._owner.store.append_output(self._owner.task_id, self._token, data,
                                            expected_generation=self._generation)
            frames.feed(data)

        def diagnostic(data):
            stderr.extend(data[:max(0, DIAGNOSTIC_LIMIT - len(stderr))])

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
                               on_start=started, on_output=output, on_stderr=diagnostic)
        finally:
            if self._run_tmp:
                shutil.rmtree(self._run_tmp, ignore_errors=True)
        frames.finish()
        verdict = dict(parsed.verdict(), adapter=ADAPTER_ID,
                       version=found["version"], compatible=True,
                       launch_mode="exec", exit_code=result.returncode)
        if stderr and (result.returncode or verdict["parse"] != "ok" or verdict.get("is_error")):
            verdict["diagnostic"] = stderr.decode("utf-8", "replace").strip()
        self._owner.store.record_external_result(self._owner.task_id, self._token, verdict,
                                                 expected_generation=self._generation)
        return result, verdict
