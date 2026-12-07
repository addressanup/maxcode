"""Benchmark runner and statistical analyzer for Maxcode model evaluations.

Drives Maxcode's real built-in agent lifecycle (`Runtime` + `supervise` +
`agent_run` + `agent_gate`) against isolated single-commit Git repositories,
keeps hidden grading checks out of the agent's environment, grades resulting
workspaces with fixed toolchain commands, records JSONL telemetry, and runs
the paired McNemar / Benjamini-Hochberg / bootstrap decision procedure from
`docs/artifacts/changes/model-evaluation-plan.md`.
"""

import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from . import providers
from .control import Runtime
from .git_workspace import Git, workspace_request
from .sandbox import policy_for, wrap
from .session_inference import SUMMARY_MEDIA
from .supervisor import supervise

PROMPT_TEMPLATE_REVISION = "mac-eval-v1"
SETUPS = ("S0", "S1", "S2", "S3")
SETUP_DESCRIPTIONS = {
    "S0": "Baseline: file tools + shell, working plan ON, full window",
    "S1": "Shell only: run_command only, working plan ON, full window",
    "S2": "No plan: file tools + shell, working plan OFF, full window",
    "S3": "Half window: file tools + shell, working plan ON, half window",
}

TASK_KEYS = {
    "schema_version", "id", "title", "category", "toolchain",
    "instruction", "timeout_seconds",
}
CATEGORIES = ("logic", "build", "manifest", "concurrency")
TOOLCHAINS = ("swiftpm", "xcodebuild")
PASSED_ENVIRONMENT = ("HOME", "TMPDIR", "DEVELOPER_DIR")
IGNORED_WORKSPACE_PARTS = frozenset({".git", ".build", ".swiftpm"})
_ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SCHEME_RE = re.compile(r"[A-Z][A-Za-z0-9]*")

# Fixed list prices (USD per million tokens) from model-evaluation-plan.md.
MODEL_PRICING: dict[str, dict[str, Any]] = {
    "gpt-6.1-sol": {
        "input_per_m": 2.0,
        "cached_per_m": 0.10,
        "cache_write_per_m": 2.50,
        "output_per_m": 10.0,
        "reprice_threshold": 272_000,
        "reprice_input_mult": 2.0,
        "reprice_output_mult": 1.5,
        "input_includes_cached": True,
    },
    "claude-haiku-5-5": {
        "input_per_m": 0.10,
        "cached_per_m": 0.01,
        "cache_write_per_m": 0.125,
        "output_per_m": 0.50,
        "reprice_threshold": 100_000,
        "reprice_input_mult": 5.0,
        "reprice_output_mult": 5.0,
        "input_includes_cached": False,
    },
}

# Pilot stop-and-replan thresholds (1.5x upper list-price estimate per task).
PILOT_COST_CAPS_USD: dict[str, float] = {
    "gpt-6.1-sol": 7.50,
    "claude-haiku-5-5": 0.38,
}

# Canonical tool definitions accepted by agent_gate.py.
READ_FILE_TOOL: dict[str, Any] = {
    "name": "read_file",
    "description": "Read a UTF-8 file inside the workspace.",
    "parameters": {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    },
}
WRITE_FILE_TOOL: dict[str, Any] = {
    "name": "write_file",
    "description": "Write a UTF-8 file atomically inside the workspace.",
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["path", "content"],
    },
}
EDIT_FILE_TOOL: dict[str, Any] = {
    "name": "edit_file",
    "description": "Replace one unique text span in a workspace file.",
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old": {"type": "string"},
            "new": {"type": "string"},
        },
        "required": ["path", "old", "new"],
    },
}
LIST_FILES_TOOL: dict[str, Any] = {
    "name": "list_files",
    "description": "List files inside the workspace or a relative subdirectory.",
    "parameters": {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": [],
    },
}
RUN_COMMAND_TOOL: dict[str, Any] = {
    "name": "run_command",
    "description": "Run an allowed command inside the sandboxed workspace.",
    "parameters": {
        "type": "object",
        "properties": {
            "argv": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["argv"],
    },
}

STRUCTURED_TOOLS: tuple[dict[str, Any], ...] = (
    LIST_FILES_TOOL,
    READ_FILE_TOOL,
    EDIT_FILE_TOOL,
    WRITE_FILE_TOOL,
    RUN_COMMAND_TOOL,
)
SHELL_ONLY_TOOLS: tuple[dict[str, Any], ...] = (RUN_COMMAND_TOOL,)

ALLOWED_COMMANDS: list[list[str]] = [
    ["/bin/sh", "-c"],
    ["sh", "-c"],
    ["/usr/bin/swift"],
    ["swift"],
    ["/usr/bin/xcodebuild"],
    ["xcodebuild"],
]


class EvalError(ValueError):
    """Raised when an evaluation task, setup, or result is invalid."""


def default_tasks_root() -> Path:
    """Locate `evals/macos-native/tasks` relative to a repository checkout."""
    return Path(__file__).resolve().parent.parent.parent / "evals" / "macos-native" / "tasks"


def task_directories(tasks_root: Optional[Path] = None) -> list[Path]:
    root = Path(tasks_root) if tasks_root is not None else default_tasks_root()
    if not root.is_dir():
        raise EvalError("Tasks directory does not exist: %s" % root)
    return sorted(path for path in root.iterdir() if path.is_dir())


def _relative_files(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file()
    )


def load_task(task_directory: Path) -> dict[str, Any]:
    """Validate one native Mac evaluation task directory and return its manifest."""
    task_directory = Path(task_directory)
    try:
        manifest = json.loads(
            (task_directory / "task.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise EvalError("Unreadable task manifest: %s" % exc) from exc
    if type(manifest) is not dict:
        raise EvalError("Task manifest must be an object")
    expected = TASK_KEYS | (
        {"scheme"} if manifest.get("toolchain") == "xcodebuild" else set()
    )
    if set(manifest) != expected:
        raise EvalError(
            "Task manifest must contain exactly %s" % ", ".join(sorted(expected))
        )
    if manifest["schema_version"] != 1 or type(manifest["schema_version"]) is not int:
        raise EvalError("Unsupported task schema version")
    if (
        type(manifest["id"]) is not str
        or _ID_RE.fullmatch(manifest["id"]) is None
        or manifest["id"] != task_directory.name
    ):
        raise EvalError("Task ID must match its lowercase hyphenated directory name")
    for key, limit in (("title", 80), ("instruction", 2000)):
        value = manifest[key]
        if (
            type(value) is not str
            or not value.strip()
            or value != value.strip()
            or len(value) > limit
        ):
            raise EvalError("Task %s must be trimmed nonempty text" % key)
    if manifest["category"] not in CATEGORIES or manifest["toolchain"] not in TOOLCHAINS:
        raise EvalError("Unknown task category or toolchain")
    if "scheme" in manifest and (
        type(manifest["scheme"]) is not str
        or _SCHEME_RE.fullmatch(manifest["scheme"]) is None
    ):
        raise EvalError("Xcode scheme must be a simple type-style name")
    timeout = manifest["timeout_seconds"]
    if type(timeout) is not int or not 60 <= timeout <= 1800:
        raise EvalError("Task timeout must be an integer from 60 to 1800 seconds")
    repository = _relative_files(task_directory / "repo")
    hidden = _relative_files(task_directory / "checks")
    fixes = _relative_files(task_directory / "solution")
    if "Package.swift" not in repository:
        raise EvalError("Task repository must be a Swift package")
    package_text = (task_directory / "repo" / "Package.swift").read_text(
        encoding="utf-8"
    )
    if ".package(" in package_text:
        raise EvalError("Task packages must not fetch dependencies")
    for name in repository + hidden + fixes:
        if any(part.startswith(".") for part in name.split("/")):
            raise EvalError("Task files must not include hidden or build paths: " + name)
    if not hidden or any(not name.startswith("Tests/") or name in repository for name in hidden):
        raise EvalError("Hidden checks must add new files under Tests/")
    if not fixes or any(name in hidden for name in fixes):
        raise EvalError("Reference solution must not touch hidden checks")
    return manifest


def task_digest(task_directory: Path) -> str:
    """Compute a deterministic SHA-256 digest of a task's manifest, repo, and checks."""
    task_directory = Path(task_directory)
    hasher = hashlib.sha256()
    manifest_bytes = (task_directory / "task.json").read_bytes()
    hasher.update(b"task.json\0")
    hasher.update(manifest_bytes)
    for folder in ("repo", "checks"):
        root = task_directory / folder
        for rel in _relative_files(root):
            hasher.update(("%s/%s\0" % (folder, rel)).encode("utf-8"))
            data = (root / rel).read_bytes()
            hasher.update(("%d\0" % len(data)).encode("utf-8"))
            hasher.update(data)
    return hasher.hexdigest()


def dataset_manifest(
    tasks_root: Optional[Path] = None,
    task_ids: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """Return a frozen manifest and combined digest for the selected tasks."""
    directories = task_directories(tasks_root)
    by_id = {directory.name: directory for directory in directories}
    if task_ids is not None:
        missing = [tid for tid in task_ids if tid not in by_id]
        if missing:
            raise EvalError("Unknown task IDs: %s" % ", ".join(missing))
        selected = [by_id[tid] for tid in task_ids]
    else:
        selected = directories
    entries = []
    combined = hashlib.sha256()
    for directory in selected:
        manifest = load_task(directory)
        digest = task_digest(directory)
        entries.append({
            "id": manifest["id"],
            "title": manifest["title"],
            "category": manifest["category"],
            "toolchain": manifest["toolchain"],
            "timeout_seconds": manifest["timeout_seconds"],
            "sha256": digest,
        })
        combined.update(("%s:%s\n" % (manifest["id"], digest)).encode("utf-8"))
    return {
        "prompt_revision": PROMPT_TEMPLATE_REVISION,
        "task_count": len(entries),
        "dataset_sha256": combined.hexdigest(),
        "tasks": entries,
    }


def setup_spec(model_id: str, setup_id: str) -> dict[str, Any]:
    """Build the concrete evaluation configuration for (model_id, setup_id)."""
    if setup_id not in SETUPS:
        raise EvalError("Unknown setup %r; expected one of %s" % (setup_id, ", ".join(SETUPS)))
    base = providers.profile(model_id)
    full_window = int(base["usable_window_tokens"])
    if setup_id == "S0":
        return {
            "setup": "S0",
            "tools": [dict(t) for t in STRUCTURED_TOOLS],
            "plan_enabled": True,
            "usable_window_tokens": full_window,
        }
    if setup_id == "S1":
        return {
            "setup": "S1",
            "tools": [dict(t) for t in SHELL_ONLY_TOOLS],
            "plan_enabled": True,
            "usable_window_tokens": full_window,
        }
    if setup_id == "S2":
        return {
            "setup": "S2",
            "tools": [dict(t) for t in STRUCTURED_TOOLS],
            "plan_enabled": False,
            "usable_window_tokens": full_window,
        }
    return {
        "setup": "S3",
        "tools": [dict(t) for t in STRUCTURED_TOOLS],
        "plan_enabled": True,
        "usable_window_tokens": full_window // 2,
    }


def system_instructions(manifest: dict[str, Any], spec: dict[str, Any]) -> str:
    """Pinned system instructions shared across setups for fair comparison."""
    tool_names = ", ".join(tool["name"] for tool in spec["tools"])
    if manifest["toolchain"] == "xcodebuild":
        build_hint = (
            "To build or test inside the sandbox, run xcodebuild with "
            "-IDEPackageSupportDisableManifestSandbox=YES and scratch paths under $TMPDIR "
            "(for example -derivedDataPath $TMPDIR/dd -scheme %s -destination platform=macOS test)."
            % manifest["scheme"]
        )
    else:
        build_hint = (
            "To build or test inside the sandbox, run swift test with "
            "--disable-sandbox --scratch-path $TMPDIR/build --manifest-cache local "
            "--cache-path $TMPDIR/cache."
        )
    return (
        "You are fixing a Swift package inside a local sandboxed workspace. "
        "Available tools: %s. "
        "There is no network access; do not add external package dependencies. "
        "Keep edits strictly inside the workspace and verify your changes before finishing. "
        "%s "
        "[prompt_revision=%s]"
        % (tool_names, build_hint, PROMPT_TEMPLATE_REVISION)
    )


def turn_cost_usd(model_id: str, usage: dict[str, Any], counted_input_tokens: int = 0) -> float:
    """Compute list-price USD cost for one billed turn, honoring repricing tiers."""
    pricing = MODEL_PRICING.get(model_id)
    if pricing is None:
        return 0.0
    raw_input = int(usage.get("input_tokens") or 0)
    cached = int(usage.get("cached_input_tokens") or 0)
    cache_write = int(usage.get("cache_write_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    if raw_input == 0 and cached == 0 and cache_write == 0 and counted_input_tokens > 0:
        raw_input = int(counted_input_tokens)
    if pricing["input_includes_cached"]:
        total_prompt = raw_input + cache_write
        uncached = max(0, raw_input - cached)
    else:
        uncached = raw_input
        total_prompt = uncached + cached + cache_write
    in_mult = 1.0
    out_mult = 1.0
    if total_prompt > pricing["reprice_threshold"]:
        in_mult = pricing["reprice_input_mult"]
        out_mult = pricing["reprice_output_mult"]
    cost = (
        (uncached * pricing["input_per_m"] * in_mult)
        + (cached * pricing["cached_per_m"] * in_mult)
        + (cache_write * pricing["cache_write_per_m"] * in_mult)
        + (output * pricing["output_per_m"] * out_mult)
    ) / 1_000_000.0
    return cost


def extract_session_metrics(session_store: Any, session_id: str, model_id: str) -> dict[str, Any]:
    """Extract evaluation telemetry from a completed canonical session."""
    snapshot = session_store.get(session_id)
    turns = 0
    elided_ops: set[str] = set()
    elision_turns = 0
    peak_projected = 0
    usage_totals = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "counted_input_tokens": 0,
    }
    cost_usd = 0.0
    for message in snapshot["conversation"]["messages"]:
        if message["role"] != "assistant":
            continue
        turns += 1
        blob = json.loads(session_store.get_artifact(session_id, message["content_ref"]))
        invocation = blob.get("invocation") or {}
        counted = int(invocation.get("counted_input_tokens") or 0)
        usage = invocation.get("usage") or {}
        context = invocation.get("context") or {}
        projected = int(context.get("projected_tokens") or counted)
        if projected > peak_projected:
            peak_projected = projected
        if context.get("outcome") == "elide":
            elision_turns += 1
        for op_id in context.get("elided") or ():
            elided_ops.add(str(op_id))
        usage_totals["counted_input_tokens"] += counted
        usage_totals["input_tokens"] += int(usage.get("input_tokens") or 0)
        usage_totals["cached_input_tokens"] += int(usage.get("cached_input_tokens") or 0)
        usage_totals["cache_write_tokens"] += int(usage.get("cache_write_tokens") or 0)
        usage_totals["output_tokens"] += int(usage.get("output_tokens") or 0)
        cost_usd += turn_cost_usd(
            invocation.get("model_profile") or model_id,
            usage,
            counted_input_tokens=counted,
        )
    summary_blobs = list(session_store.artifacts_by_media(session_id, SUMMARY_MEDIA))
    distillations = len(summary_blobs)
    for raw_blob in summary_blobs:
        distilled_by = json.loads(raw_blob).get("distilled_by") or {}
        counted = int(distilled_by.get("counted_input_tokens") or 0)
        usage = distilled_by.get("usage") or {}
        usage_totals["counted_input_tokens"] += counted
        usage_totals["input_tokens"] += int(usage.get("input_tokens") or 0)
        usage_totals["cached_input_tokens"] += int(usage.get("cached_input_tokens") or 0)
        usage_totals["cache_write_tokens"] += int(usage.get("cache_write_tokens") or 0)
        usage_totals["output_tokens"] += int(usage.get("output_tokens") or 0)
        cost_usd += turn_cost_usd(
            distilled_by.get("model_profile") or model_id,
            usage,
            counted_input_tokens=counted,
        )
    operations = snapshot["metadata"]["operations"]
    return {
        "turns": turns,
        "tool_calls": len(operations),
        "elisions": len(elided_ops),
        "elision_turns": elision_turns,
        "distillations": distillations,
        "peak_projected_tokens": peak_projected,
        "usage": usage_totals,
        "cost_usd": round(cost_usd, 6),
    }


def _check_command(
    manifest: dict[str, Any],
    package: Path,
    scratch: Path,
    *,
    private: Optional[Path] = None,
) -> list[str]:
    if manifest["toolchain"] == "swiftpm":
        extra = (
            []
            if private is None
            else [
                "--disable-sandbox",
                "--manifest-cache",
                "local",
                "--cache-path",
                str(private / "swiftpm-cache"),
                "--config-path",
                str(private / "swiftpm-config"),
                "--security-path",
                str(private / "swiftpm-security"),
            ]
        )
        return [
            "/usr/bin/swift",
            "test",
            *extra,
            "--package-path",
            str(package),
            "--scratch-path",
            str(scratch),
        ]
    extra = (
        []
        if private is None
        else [
            "-IDEPackageSupportDisableManifestSandbox=YES",
            "-clonedSourcePackagesDirPath",
            str(private / "packages"),
            "-packageCachePath",
            str(private / "package-cache"),
            "-resultBundlePath",
            str(private / "result.xcresult"),
        ]
    )
    return [
        "/usr/bin/xcodebuild",
        "-scheme",
        manifest["scheme"],
        "-destination",
        "platform=macOS",
        "-derivedDataPath",
        str(scratch),
        *extra,
        "test",
    ]


def _copy_clean_workspace(source: Path, destination: Path) -> None:
    """Copy a workspace for grading while stripping Git and Swift build artifacts."""
    def _ignore(_directory: str, names: list[str]) -> set[str]:
        return {name for name in names if name in IGNORED_WORKSPACE_PARTS}

    shutil.copytree(source, destination, ignore=_ignore)


def _overlay_directory(source: Path, target: Path) -> None:
    for rel in _relative_files(source):
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / rel, dest)


def grade_workspace(
    manifest: dict[str, Any],
    package_directory: Path,
    *,
    sandboxed: bool = False,
) -> tuple[bool, str]:
    """Run the fixed Swift/Xcode verifier on an already-overlaid grading directory."""
    if sys.platform != "darwin":
        raise EvalError("Native Mac task grading requires macOS")
    with tempfile.TemporaryDirectory(prefix="maxcode-mac-grade-") as temporary:
        temp_path = Path(temporary)
        environment = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
            "TZ": "UTC",
        }
        for key in PASSED_ENVIRONMENT:
            if key in os.environ:
                environment[key] = os.environ[key]
        if sandboxed:
            private = temp_path / "private"
            private.mkdir()
            command = _check_command(
                manifest, package_directory, private / "scratch", private=private
            )
            policy = policy_for([package_directory], private, temp_path / "no-state")
            command, environment = wrap(command, policy, environment)
        else:
            command = _check_command(manifest, package_directory, temp_path / "scratch")
        try:
            completed = subprocess.run(
                command,
                cwd=str(package_directory),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=manifest["timeout_seconds"],
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "timed out after %d seconds" % manifest["timeout_seconds"]
        return completed.returncode == 0, completed.stdout.decode("utf-8", "replace")[-4000:]


def _changed_files(git: Git, worktree: Path) -> list[str]:
    raw_output = git.run(worktree, "status", "--porcelain", "-uall")
    text = raw_output.decode("utf-8", "replace") if isinstance(raw_output, bytes) else str(raw_output)
    changed: list[str] = []
    for raw_line in text.splitlines():
        if len(raw_line) < 4:
            continue
        path_text = raw_line[3:].strip()
        if " -> " in path_text:
            path_text = path_text.split(" -> ", 1)[1].strip()
        path_text = path_text.strip('"')
        parts = Path(path_text).parts
        if any(part in IGNORED_WORKSPACE_PARTS for part in parts):
            continue
        changed.append(path_text)
    return sorted(set(changed))


def run_task(
    task_directory: Path,
    model_id: str,
    setup_id: str,
    credential_id: str,
    *,
    max_steps: int = 32,
    timeout_seconds: Optional[int] = None,
    command_timeout_seconds: int = 120,
    max_disk_bytes: int = 512 * 1024 * 1024,
    base_url: Optional[str] = None,
    credential_root: Optional[Path] = None,
    sandboxed_grader: bool = False,
    grader: Optional[Callable[[dict[str, Any], Path], tuple[bool, str]]] = None,
) -> dict[str, Any]:
    """Run one evaluation task through Maxcode's built-in agent and grade it."""
    task_directory = Path(task_directory)
    manifest = load_task(task_directory)
    spec = setup_spec(model_id, setup_id)
    effective_timeout = (
        int(timeout_seconds)
        if timeout_seconds is not None
        else int(manifest["timeout_seconds"])
    )
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="maxcode-eval-run-") as temporary:
        temp_root = Path(temporary)
        source_repo = temp_root / "source-repo"
        # Integrity: ONLY `repo/` enters the agent repository; `checks/` and
        # `solution/` never touch the agent's workspace or Git history.
        shutil.copytree(task_directory / "repo", source_repo)
        git = Git()
        git.run(source_repo, "init", "-q")
        git.run(source_repo, "config", "user.name", "Maxcode Eval")
        git.run(source_repo, "config", "user.email", "eval@maxcode.invalid")
        git.run(source_repo, "add", "--all")
        git.run(source_repo, "-c", "commit.gpgSign=false", "commit", "-qm", "base")

        runtime = Runtime(temp_root / "state")
        config = {
            "fixture": "agent",
            "model": model_id,
            "credential": credential_id,
            "task": manifest["instruction"],
            "instructions": [
                {"authority": "system", "text": system_instructions(manifest, spec)}
            ],
            "tools": spec["tools"],
            "policy": {
                "allowed_commands": ALLOWED_COMMANDS,
                "command_timeout_seconds": command_timeout_seconds,
                "network": False,
                "budget": {
                    "max_seconds": effective_timeout,
                    "max_disk_bytes": max_disk_bytes,
                },
            },
            "contract": None,
            "max_steps": max_steps,
            "output_limit": 65536,
            "guidance": [],
            "context": [],
        }
        receipt = runtime.store.submit(
            config,
            idempotency_key="eval-%s-%s-%s-%s"
            % (manifest["id"], model_id, setup_id, uuid.uuid4().hex[:8]),
            workspace_request=workspace_request(str(source_repo)),
        )
        task_id = receipt["snapshot"]["task_id"]
        with providers.profile_override(
            model_id,
            plan_enabled=spec["plan_enabled"],
            usable_window_tokens=spec["usable_window_tokens"],
        ):
            supervise(
                runtime,
                task_id,
                base_url=base_url,
                credential_root=credential_root,
            )

        snapshot = runtime.store.get(task_id)
        if snapshot["session"] is not None:
            metrics = extract_session_metrics(
                runtime.store.database,
                snapshot["session"]["session_id"],
                model_id,
            )
        else:
            metrics = {
                "turns": 0,
                "tool_calls": 0,
                "elisions": 0,
                "elision_turns": 0,
                "distillations": 0,
                "peak_projected_tokens": 0,
                "usage": {
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "counted_input_tokens": 0,
                },
                "cost_usd": 0.0,
            }

        workspace_plan = (snapshot.get("workspace") or {}).get("plan") or {}
        worktree_path = Path(workspace_plan["path"]) if workspace_plan.get("path") else None
        changed: list[str] = []
        passed = False
        grader_log = ""
        error_text: Optional[str] = None
        if worktree_path is not None and worktree_path.is_dir():
            changed = _changed_files(git, worktree_path)
            grading_dir = temp_root / "grade-repo"
            _copy_clean_workspace(worktree_path, grading_dir)
            _overlay_directory(task_directory / "checks", grading_dir)
            try:
                if grader is not None:
                    passed, grader_log = grader(manifest, grading_dir)
                else:
                    passed, grader_log = grade_workspace(
                        manifest, grading_dir, sandboxed=sandboxed_grader
                    )
            except Exception as exc:
                passed = False
                error_text = str(exc)
        else:
            error_text = "Workspace was not prepared: %s" % (snapshot.get("reason_code") or "unknown")

    duration = round(time.monotonic() - started, 3)
    return {
        "schema_version": 1,
        "task_id": manifest["id"],
        "category": manifest["category"],
        "toolchain": manifest["toolchain"],
        "model": model_id,
        "setup": setup_id,
        "prompt_revision": PROMPT_TEMPLATE_REVISION,
        "passed": bool(passed),
        "edited": bool(changed),
        "changed_files": changed,
        "run_state": snapshot["run_state"],
        "stop_reason": snapshot.get("reason_code") or "unknown",
        "turns": metrics["turns"],
        "tool_calls": metrics["tool_calls"],
        "elisions": metrics["elisions"],
        "elision_turns": metrics["elision_turns"],
        "distillations": metrics["distillations"],
        "peak_projected_tokens": metrics["peak_projected_tokens"],
        "usage": metrics["usage"],
        "cost_usd": metrics["cost_usd"],
        "duration_seconds": duration,
        "grader_log_tail": grader_log[-2000:],
        "error": error_text,
    }


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            text = raw.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except ValueError as exc:
                raise EvalError("Invalid JSON on line %d of %s: %s" % (line_no, path, exc)) from exc
            if type(item) is not dict:
                raise EvalError("Expected JSON object on line %d of %s" % (line_no, path))
            records.append(item)
    return records


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
        handle.flush()


def run_suite(
    tasks: Sequence[Path],
    models_and_credentials: Sequence[tuple[str, str]],
    setups: Sequence[str],
    *,
    output_path: Optional[Path] = None,
    resume: bool = True,
    max_cost_usd: Optional[float] = None,
    max_steps: int = 32,
    timeout_seconds: Optional[int] = None,
    command_timeout_seconds: int = 120,
    base_url: Optional[str] = None,
    credential_root: Optional[Path] = None,
    sandboxed_grader: bool = False,
    grader: Optional[Callable[[dict[str, Any], Path], tuple[bool, str]]] = None,
    on_result: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Run a grid of (model, setup, task) runs with JSONL resume and budget stop."""
    existing = load_jsonl(output_path) if (output_path is not None and resume) else []
    done_keys = {
        (item["task_id"], item["model"], item["setup"])
        for item in existing
        if "task_id" in item and "model" in item and "setup" in item
    }
    results = list(existing)
    spent_usd = sum(float(item.get("cost_usd") or 0.0) for item in existing)
    executed = 0
    skipped = 0
    stopped_reason: Optional[str] = None

    for model_id, credential_id in models_and_credentials:
        for setup_id in setups:
            for task_dir in tasks:
                key = (Path(task_dir).name, model_id, setup_id)
                if key in done_keys:
                    skipped += 1
                    continue
                if max_cost_usd is not None and spent_usd >= max_cost_usd:
                    stopped_reason = "budget_cap"
                    break
                record = run_task(
                    task_dir,
                    model_id,
                    setup_id,
                    credential_id,
                    max_steps=max_steps,
                    timeout_seconds=timeout_seconds,
                    command_timeout_seconds=command_timeout_seconds,
                    base_url=base_url,
                    credential_root=credential_root,
                    sandboxed_grader=sandboxed_grader,
                    grader=grader,
                )
                if output_path is not None:
                    append_jsonl(output_path, record)
                done_keys.add(key)
                results.append(record)
                spent_usd += float(record.get("cost_usd") or 0.0)
                executed += 1
                if on_result is not None:
                    on_result(record)
            if stopped_reason is not None:
                break
        if stopped_reason is not None:
            break

    return {
        "executed": executed,
        "skipped": skipped,
        "total_records": len(results),
        "total_cost_usd": round(spent_usd, 6),
        "stopped_reason": stopped_reason,
        "results": results,
    }


# --- Statistical comparison and decision rule --------------------------------


def mcnemar_exact_p(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value for discordant pairs (b, c)."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / float(2**n)
    return min(1.0, 2.0 * tail)


def benjamini_hochberg(p_values: Sequence[float]) -> list[float]:
    """Benjamini-Hochberg FDR-adjusted p-values preserving input order."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda pair: pair[1])
    adjusted = [0.0] * m
    running_min = 1.0
    for rank in range(m, 0, -1):
        orig_index, p_val = indexed[rank - 1]
        scaled = min(1.0, p_val * m / float(rank))
        running_min = min(running_min, scaled)
        adjusted[orig_index] = running_min
    return adjusted


def bootstrap_mean_diff_ci(
    diffs: Sequence[float],
    *,
    resamples: int = 2000,
    seed: int = 20261011,
) -> tuple[float, float]:
    """Paired bootstrap 95% confidence interval for the mean of `diffs`."""
    n = len(diffs)
    if n == 0:
        return (0.0, 0.0)
    if n == 1:
        val = float(diffs[0])
        return (val, val)
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(resamples):
        total = 0.0
        for _ in range(n):
            total += diffs[rng.randrange(n)]
        means.append(total / float(n))
    means.sort()
    low_idx = int(0.025 * (resamples - 1))
    high_idx = int(0.975 * (resamples - 1))
    return (round(means[low_idx], 6), round(means[high_idx], 6))


def _decide_winner(
    baseline_id: str,
    treatment_id: str,
    baseline_rate: float,
    treatment_rate: float,
    baseline_cost: float,
    treatment_cost: float,
    p_adjusted: float,
    *,
    alpha: float = 0.05,
    margin_points: float = 2.0,
) -> tuple[str, str]:
    """Apply the plan's pre-registered decision rule."""
    diff_pp = (treatment_rate - baseline_rate) * 100.0
    if p_adjusted < alpha:
        if treatment_rate > baseline_rate:
            return treatment_id, "significantly higher pass rate"
        return baseline_id, "significantly higher pass rate"
    if treatment_cost < baseline_cost:
        if diff_pp >= -margin_points:
            return treatment_id, "cheaper within %.1f-point margin" % margin_points
        return baseline_id, "treatment cheaper but more than %.1f points lower" % margin_points
    if baseline_cost < treatment_cost:
        if -diff_pp >= -margin_points:
            return baseline_id, "baseline cheaper within %.1f-point margin" % margin_points
        return treatment_id, "treatment more than %.1f points higher" % margin_points
    if treatment_rate > baseline_rate:
        return treatment_id, "equal cost, higher pass rate"
    return baseline_id, "equal cost, baseline kept"


def analyze_results(
    records: Sequence[dict[str, Any]],
    *,
    alpha: float = 0.05,
    margin_points: float = 2.0,
    resamples: int = 2000,
    seed: int = 20261011,
) -> dict[str, Any]:
    """Summarize pass rates, costs, pilot gates, and paired S1/S2/S3 vs S0 decisions."""
    by_model: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for record in records:
        model = str(record["model"])
        setup = str(record["setup"])
        task_id = str(record["task_id"])
        by_model.setdefault(model, {}).setdefault(setup, {})[task_id] = record

    model_reports: dict[str, Any] = {}
    for model_id in sorted(by_model):
        setups_map = by_model[model_id]
        setup_summaries: dict[str, Any] = {}
        for setup_id in sorted(setups_map):
            items = list(setups_map[setup_id].values())
            count = len(items)
            passed = sum(1 for item in items if item.get("passed"))
            edited = sum(1 for item in items if item.get("edited"))
            mean_cost = sum(float(item.get("cost_usd") or 0.0) for item in items) / float(count)
            mean_turns = sum(int(item.get("turns") or 0) for item in items) / float(count)
            cap = PILOT_COST_CAPS_USD.get(model_id)
            setup_summaries[setup_id] = {
                "tasks": count,
                "passed": passed,
                "pass_rate": round(passed / float(count), 4),
                "edited": edited,
                "mean_cost_usd": round(mean_cost, 6),
                "total_cost_usd": round(sum(float(item.get("cost_usd") or 0.0) for item in items), 6),
                "mean_turns": round(mean_turns, 2),
                "pilot_cost_cap_usd": cap,
                "exceeds_pilot_cost_cap": bool(cap is not None and mean_cost > cap),
            }

        comparisons: list[dict[str, Any]] = []
        s0_map = setups_map.get("S0") or {}
        raw_p: list[float] = []
        staged: list[dict[str, Any]] = []
        for treatment_id in ("S1", "S2", "S3"):
            tr_map = setups_map.get(treatment_id)
            if not tr_map or not s0_map:
                continue
            shared_ids = sorted(set(s0_map) & set(tr_map))
            if not shared_ids:
                continue
            s0_pass = sum(1 for tid in shared_ids if s0_map[tid].get("passed"))
            tr_pass = sum(1 for tid in shared_ids if tr_map[tid].get("passed"))
            b = sum(1 for tid in shared_ids if not s0_map[tid].get("passed") and tr_map[tid].get("passed"))
            c = sum(1 for tid in shared_ids if s0_map[tid].get("passed") and not tr_map[tid].get("passed"))
            p_val = mcnemar_exact_p(b, c)
            s0_costs = [float(s0_map[tid].get("cost_usd") or 0.0) for tid in shared_ids]
            tr_costs = [float(tr_map[tid].get("cost_usd") or 0.0) for tid in shared_ids]
            cost_diffs = [tr_c - s0_c for s0_c, tr_c in zip(s0_costs, tr_costs)]
            mean_s0_cost = sum(s0_costs) / float(len(shared_ids))
            mean_tr_cost = sum(tr_costs) / float(len(shared_ids))
            ci_low, ci_high = bootstrap_mean_diff_ci(cost_diffs, resamples=resamples, seed=seed)
            raw_p.append(p_val)
            staged.append({
                "treatment": treatment_id,
                "paired_tasks": len(shared_ids),
                "s0_pass_rate": round(s0_pass / float(len(shared_ids)), 4),
                "treatment_pass_rate": round(tr_pass / float(len(shared_ids)), 4),
                "pass_diff_points": round(((tr_pass - s0_pass) / float(len(shared_ids))) * 100.0, 2),
                "discordant_b_tr_only": b,
                "discordant_c_s0_only": c,
                "p_value": round(p_val, 6),
                "mean_s0_cost_usd": round(mean_s0_cost, 6),
                "mean_treatment_cost_usd": round(mean_tr_cost, 6),
                "mean_cost_diff_usd": round(mean_tr_cost - mean_s0_cost, 6),
                "cost_diff_ci95_usd": [ci_low, ci_high],
            })

        adjusted_p = benjamini_hochberg(raw_p)
        for entry, p_adj in zip(staged, adjusted_p):
            winner, reason = _decide_winner(
                "S0",
                entry["treatment"],
                entry["s0_pass_rate"],
                entry["treatment_pass_rate"],
                entry["mean_s0_cost_usd"],
                entry["mean_treatment_cost_usd"],
                p_adj,
                alpha=alpha,
                margin_points=margin_points,
            )
            entry["p_adjusted"] = round(p_adj, 6)
            entry["winner"] = winner
            entry["decision_reason"] = reason
            comparisons.append(entry)

        model_reports[model_id] = {
            "setups": setup_summaries,
            "comparisons": comparisons,
        }

    return {"models": model_reports}


def format_summary(report: dict[str, Any]) -> str:
    """Render an easy-to-read plain-English summary of an evaluation report."""
    models = report.get("models") or {}
    if not models:
        return "No benchmark results found."
    lines: list[str] = []
    for model_id, data in models.items():
        lines.append("Model: %s" % model_id)
        for setup_id, stats in data["setups"].items():
            cap_note = " [OVER PILOT COST CAP]" if stats["exceeds_pilot_cost_cap"] else ""
            lines.append(
                "  %s: %d/%d passed (%.1f%%), avg $%.4f/task, avg %.1f turns%s"
                % (
                    setup_id,
                    stats["passed"],
                    stats["tasks"],
                    stats["pass_rate"] * 100.0,
                    stats["mean_cost_usd"],
                    stats["mean_turns"],
                    cap_note,
                )
            )
        for comp in data["comparisons"]:
            lines.append(
                "  %s vs S0 (%d paired): %+.1f pts, cost %+.4f/task (95%% CI [%+.4f, %+.4f]), "
                "p_adj=%.4f -> Winner: %s (%s)"
                % (
                    comp["treatment"],
                    comp["paired_tasks"],
                    comp["pass_diff_points"],
                    comp["mean_cost_diff_usd"],
                    comp["cost_diff_ci95_usd"][0],
                    comp["cost_diff_ci95_usd"][1],
                    comp["p_adjusted"],
                    comp["winner"],
                    comp["decision_reason"],
                )
            )
    return "\n".join(lines)
