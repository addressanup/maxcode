"""Human-friendly `maxcode` CLI layered on Maxcode's durable runtime engine.

Provides an interactive prompt (`maxcode`) and one-shot coding flow
(`maxcode "fix the login bug"`) comparable to `claude` and `codex`, while
preserving Maxcode's background supervision, isolated Git worktrees, OS
sandboxing, verification, and explicit patch acceptance.
"""

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, TextIO

from harness_state import NotFound, StateError

from . import VERSION, claude_adapter, codex_adapter, credentials, mcp_client, providers, verification
from .agent_gate import CODE_INTELLIGENCE_TOOLS
from .control import Runtime, state_directory
from .eval_runner import ALLOWED_COMMANDS, STRUCTURED_TOOLS
from .git_workspace import Git, Workspaces, workspace_request
from .parallel import load_prompts_from_file, run_parallel
from .sandbox import capability as sandbox_capability
from .store import agent_config, claude_config, codex_config
from .tui import launch_tui
from .xcode import capability as xcode_capability

SUBCOMMANDS = frozenset({
    "tasks", "list", "status", "attach", "diff", "apply", "pr", "cancel",
    "doctor", "models", "mcp", "ui", "tui", "update", "login", "help",
})
TERMINAL_STATES = frozenset({"finished", "failed", "cancelled", "interrupted"})
IGNORED_DIFF_PARTS = frozenset({".git", ".build", ".swiftpm", "__pycache__", "node_modules"})


class UxError(Exception):
    """User-facing error with a concise, plain-English message."""


class _Style:
    """Minimal ANSI color helper (automatically disabled when stdout is not a TTY)."""

    def __init__(self, stream: TextIO):
        self.enabled = bool(getattr(stream, "isatty", lambda: False)()) and not os.environ.get("NO_COLOR")

    def _wrap(self, code: str, text: str) -> str:
        return "\033[%sm%s\033[0m" % (code, text) if self.enabled else text

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)


def detect_repository(start: Optional[Path] = None) -> Optional[Path]:
    """Return the enclosing Git repository root, or None if outside a repo."""
    cwd = Path(start) if start is not None else Path.cwd()
    if not cwd.exists():
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0 or not completed.stdout.strip():
        return None
    return Path(completed.stdout.strip()).resolve()


def parse_check_command(command_text: str) -> list[str]:
    """Parse a user-supplied check command string into an argv list."""
    parts = shlex.split(command_text)
    if not parts:
        raise UxError("Check command cannot be empty.")
    resolved = shutil.which(parts[0])
    if resolved and not os.path.isabs(parts[0]):
        parts[0] = resolved
    return parts


def detect_check_command(repo_root: Path) -> Optional[list[str]]:
    """Auto-detect a sensible local test command for `repo_root`, or None."""
    root = Path(repo_root)
    if (root / "Package.swift").is_file() and os.access("/usr/bin/swift", os.X_OK):
        return ["/usr/bin/swift", "test"]
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file():
        venv_pytest = root / ".venv" / "bin" / "pytest"
        if venv_pytest.is_file() and os.access(str(venv_pytest), os.X_OK):
            return [str(venv_pytest)]
        found_pytest = shutil.which("pytest")
        if found_pytest:
            return [found_pytest]
        venv_py = root / ".venv" / "bin" / "python"
        if (root / "tests").is_dir():
            py = str(venv_py) if venv_py.is_file() else sys.executable
            return [py, "-m", "unittest", "discover", "-s", "tests"]
    if (root / "package.json").is_file():
        try:
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pkg = {}
        test_script = str(((pkg.get("scripts") or {}).get("test")) or "").strip()
        if test_script and "no test specified" not in test_script.lower():
            npm = shutil.which("npm")
            if npm:
                return [npm, "test"]
    if (root / "Cargo.toml").is_file():
        cargo = shutil.which("cargo")
        if cargo:
            return [cargo, "test"]
    if (root / "go.mod").is_file():
        go_bin = shutil.which("go")
        if go_bin:
            return [go_bin, "test", "./..."]
    return None


def build_contract(check_argv: Optional[Sequence[str]]) -> Optional[dict[str, Any]]:
    if not check_argv:
        return None
    return {
        "checks": [
            {"id": "tests", "argv": list(check_argv), "timeout_seconds": 300}
        ]
    }


def resolve_engine(
    preferred: str = "auto",
    *,
    credential_root: Optional[Path] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
) -> dict[str, Any]:
    """Select an available coding engine (`codex`, `claude`, or built-in `agent`)."""
    if preferred not in ("auto", "codex", "claude", "agent"):
        raise UxError("Unknown engine %r. Choose auto, codex, claude, or agent." % preferred)

    def _try_codex() -> Optional[dict[str, Any]]:
        found = codex_adapter.discover()
        if found.get("available") and found.get("compatible"):
            return {
                "engine": "codex",
                "binary": found["path"],
                "label": "codex (%s)" % found["version"],
            }
        return None

    def _try_claude() -> Optional[dict[str, Any]]:
        found = claude_adapter.discover()
        if found.get("available"):
            return {
                "engine": "claude",
                "binary": found["path"],
                "label": "claude (%s)" % (found.get("version") or "installed"),
            }
        return None

    def _resolve_model_agent(model_id: str) -> dict[str, Any]:
        try:
            prof = providers.profile(model_id)
        except NotFound:
            raise UxError(
                "Unknown model %r. Run `maxcode models` to see supported cloud and local models."
                % model_id
            )
        provider_name = str(prof["provider"])
        if provider_name == "ollama":
            target_url = base_url or prof.get("default_base_url")
            cred = credentials.ensure_local_profile(base_url=target_url, root=credential_root)
            return {
                "engine": "agent",
                "model": model_id,
                "credential": cred["id"],
                "label": "agent (%s)" % model_id,
            }
        try:
            status = credentials.status(root=credential_root)
        except Exception:
            status = {"profiles": []}
        match = next(
            (
                p for p in status.get("profiles") or []
                if p.get("available")
                and p.get("provider") == provider_name
                and p.get("mode") in prof["credential_modes"]
                and p.get("mode") == "api_key"
            ),
            None,
        )
        if match is None:
            raise UxError(
                "No saved %s API key found for %s. Add one with: harness auth add-key --provider %s"
                % (provider_name, model_id, provider_name)
            )
        return {
            "engine": "agent",
            "model": model_id,
            "credential": match["id"],
            "label": "agent (%s)" % model_id,
        }

    def _try_agent() -> Optional[dict[str, Any]]:
        if model:
            return _resolve_model_agent(model)
        try:
            status = credentials.status(root=credential_root)
        except Exception:
            return None
        profiles = [p for p in status.get("profiles") or [] if p.get("available")]
        api_profiles = [p for p in profiles if p.get("mode") == "api_key"]
        for provider_name, default_model in (
            ("anthropic", "claude-haiku-5-5"),
            ("gemini", "gemini-2.5-flash"),
            ("openai", "gpt-6.1-sol"),
            ("openrouter", "openrouter-auto"),
        ):
            match = next((p for p in api_profiles if p["provider"] == provider_name), None)
            if match:
                return {
                    "engine": "agent",
                    "model": default_model,
                    "credential": match["id"],
                    "label": "agent (%s)" % default_model,
                }
        local_match = next(
            (p for p in profiles if p.get("provider") == "ollama" and p.get("mode") == "local"),
            None,
        )
        if local_match:
            discovered = providers.discover_local_models(timeout=0.5)
            local_models = discovered.get("models") or []
            chosen_model = "ollama/" + local_models[0] if local_models else None
            if chosen_model:
                return {
                    "engine": "agent",
                    "model": chosen_model,
                    "credential": local_match["id"],
                    "label": "agent (%s)" % chosen_model,
                }
        return None

    if model and preferred == "auto":
        return _resolve_model_agent(model)

    if preferred == "codex":
        found = codex_adapter.discover()
        if not found.get("available"):
            raise UxError("Codex CLI was not found on PATH. Install Codex or pass --engine claude|agent.")
        if not found.get("compatible"):
            raise UxError(
                "Installed Codex CLI %s does not match Maxcode's tested version %s."
                % (found.get("version"), codex_adapter.TESTED_VERSION)
            )
        return {"engine": "codex", "binary": found["path"], "label": "codex (%s)" % found["version"]}

    if preferred == "claude":
        res = _try_claude()
        if res is None:
            raise UxError("Claude Code CLI was not found on PATH. Install Claude Code or pass --engine codex|agent.")
        return res

    if preferred == "agent":
        res = _try_agent()
        if res is None:
            raise UxError(
                "No usable API key or local Ollama/MLX model is configured.\n"
                "  • Add an API key: harness auth add-key --provider gemini|anthropic|openai|openrouter\n"
                "  • Or pick a local model: maxcode --model ollama/qwen2.5-coder:14b \"your task\""
            )
        return res

    for probe_fn in (_try_codex, _try_claude, _try_agent):
        chosen = probe_fn()
        if chosen is not None:
            return chosen
    raise UxError(
        "No ready AI engine found.\n"
        "  • Sign in to Codex CLI (codex login)\n"
        "  • Or install Claude Code (claude)\n"
        "  • Or add an API key (harness auth add-key --provider gemini|anthropic|openai|openrouter)\n"
        "  • Or run a local model (maxcode --model ollama/qwen2.5-coder:14b \"your task\")"
    )


def resolve_task_id(runtime: Runtime, query: Optional[str] = None) -> str:
    """Resolve an exact task ID, unique short prefix, or latest task when omitted."""
    tasks = runtime.store.list_tasks(limit=100)
    if not tasks:
        raise UxError("No Maxcode tasks found yet.")
    if not query:
        return str(tasks[0]["task_id"])
    clean = query.strip()
    for item in tasks:
        if item["task_id"] == clean:
            return str(item["task_id"])
    matches = [
        item["task_id"]
        for item in tasks
        if item["task_id"].startswith(clean)
        or item["task_id"].startswith("task-" + clean)
    ]
    if len(matches) == 1:
        return str(matches[0])
    if len(matches) > 1:
        raise UxError("Multiple tasks match %r: %s" % (clean, ", ".join(matches[:5])))
    raise UxError("No task matching %r." % clean)


class _OutputRenderer:
    """Turns raw engine output chunks into clean, human-readable terminal lines."""

    def __init__(self, fixture: str, style: _Style, out: TextIO):
        self.fixture = fixture
        self.style = style
        self.out = out
        self._buffer = ""
        self._claude_chunks: list[str] = []

    def feed(self, data: bytes) -> None:
        text = data.decode("utf-8", "replace")
        if self.fixture == "claude":
            self._claude_chunks.append(text)
            return
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._render_line(line)

    def finish(self) -> None:
        if self.fixture == "claude":
            combined = "".join(self._claude_chunks).strip()
            if not combined:
                return
            parsed = claude_adapter.parse_result(combined)
            if parsed.get("parse") == "ok" and parsed.get("result"):
                self.out.write("\n" + str(parsed["result"]).strip() + "\n")
                self.out.flush()
            else:
                self.out.write(combined + "\n")
                self.out.flush()
            return
        if self._buffer.strip():
            self._render_line(self._buffer)
            self._buffer = ""

    def _render_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return
        if self.fixture == "codex":
            if stripped.startswith("{"):
                try:
                    event = json.loads(stripped)
                except ValueError:
                    return
                if type(event) is not dict:
                    return
                kind = event.get("type")
                if kind == "item.completed" and type(event.get("item")) is dict:
                    item = event["item"]
                    item_type = item.get("type")
                    if item_type == "agent_message" and item.get("text"):
                        self.out.write("\n" + str(item["text"]).strip() + "\n")
                        self.out.flush()
                    elif item_type == "command_execution":
                        cmd = str(item.get("command") or "").strip()
                        exit_code = item.get("exit_code")
                        if cmd:
                            short_cmd = cmd if len(cmd) <= 90 else cmd[:87] + "..."
                            suffix = "" if exit_code is None else " (exit %s)" % exit_code
                            self.out.write(self.style.dim("  $ %s%s\n" % (short_cmd, suffix)))
                            self.out.flush()
                    elif item_type == "file_change":
                        changes = item.get("changes") or []
                        paths = [str(c.get("path")) for c in changes if type(c) is dict and c.get("path")]
                        if paths:
                            self.out.write(self.style.dim("  ✎ %s\n" % ", ".join(paths)))
                            self.out.flush()
                elif kind in ("turn.failed", "error"):
                    err = event.get("error") or event.get("message") or "Codex reported an error"
                    if type(err) is dict:
                        err = err.get("message") or str(err)
                    self.out.write(self.style.red("  ✗ %s\n" % err))
                    self.out.flush()
                return
            # Ignore benign Codex startup warnings on stderr.
            if stripped.startswith("WARNING:"):
                return
        self.out.write(line + "\n")
        self.out.flush()


def _task_prompt_text(snapshot: dict[str, Any]) -> str:
    config = snapshot.get("config") or {}
    return str(config.get("task") or config.get("fixture") or "")


def _short_id(task_id: str) -> str:
    return task_id[5:13] if task_id.startswith("task-") else task_id[:8]


def _status_badge(snapshot: dict[str, Any], style: _Style) -> str:
    run_state = snapshot.get("run_state") or "unknown"
    task_state = snapshot.get("task_state") or run_state
    if task_state == "completed":
        return style.green("✓ accepted")
    if run_state == "finished":
        ver = snapshot.get("verification_state")
        if ver == "passed":
            return style.green("✓ verified")
        if ver == "failed":
            return style.red("✗ checks failed")
        return style.cyan("● ready")
    if run_state in ("running", "starting", "queued"):
        return style.yellow("⋯ " + run_state)
    if run_state == "cancelled":
        return style.dim("○ cancelled")
    return style.red("✗ " + run_state)


def _format_diff_color(diff_text: str, style: _Style) -> str:
    if not style.enabled:
        return diff_text
    colored: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            colored.append(style.bold(line))
        elif line.startswith("+"):
            colored.append(style.green(line))
        elif line.startswith("-"):
            colored.append(style.red(line))
        elif line.startswith("@@"):
            colored.append(style.cyan(line))
        else:
            colored.append(line)
    return "\n".join(colored) + ("\n" if diff_text.endswith("\n") else "")


def _workspace_diff_info(runtime: Runtime, task_id: str) -> dict[str, Any]:
    """Return decoded diff text, tracked changed files, and filtered untracked files."""
    report = Workspaces(runtime).diff(task_id)
    diff_obj = report["diff"]
    patch_bytes = base64.b64decode(diff_obj["data"])
    raw_untracked = base64.b64decode(diff_obj["untracked_paths_base64"]).decode("utf-8", "replace")
    untracked = [
        p for p in raw_untracked.split("\0")
        if p and not any(part in IGNORED_DIFF_PARTS for part in Path(p).parts)
    ]
    patch_text = patch_bytes.decode("utf-8", "replace")
    tracked: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split(" b/", 1)
            if len(parts) == 2:
                tracked.append(parts[1])
    return {
        "repository": Path(report["workspace"]["plan"]["repository"]),
        "worktree": Path(report["workspace"]["plan"]["path"]),
        "base_revision": report["workspace"]["plan"]["base_revision"],
        "patch_bytes": patch_bytes,
        "patch_text": patch_text,
        "tracked_files": tracked,
        "untracked_files": untracked,
    }


def _stream_until_settled(
    runtime: Runtime,
    task_id: str,
    *,
    style: _Style,
    out: TextIO,
    poll_seconds: float = 0.25,
    start_offset: int = 0,
) -> tuple[dict[str, Any], bool, int]:
    """Stream task output until settled. Returns (snapshot, detached_by_user, next_offset)."""
    snapshot = runtime.status(task_id)
    fixture = str((snapshot.get("config") or {}).get("fixture") or "agent")
    renderer = _OutputRenderer(fixture, style, out)
    offset = start_offset
    try:
        while True:
            page = runtime.store.output_after(
                task_id,
                {"stream": "fixture_output", "task_id": task_id, "offset": offset},
            )
            chunk = base64.b64decode(page["data"])
            if chunk:
                renderer.feed(chunk)
                offset = page["cursor"]["offset"]
            snapshot = runtime.status(task_id)
            if snapshot["run_state"] in TERMINAL_STATES:
                # Drain any trailing bytes written right before finish.
                while True:
                    tail = runtime.store.output_after(
                        task_id,
                        {"stream": "fixture_output", "task_id": task_id, "offset": offset},
                    )
                    tail_chunk = base64.b64decode(tail["data"])
                    if not tail_chunk:
                        break
                    renderer.feed(tail_chunk)
                    offset = tail["cursor"]["offset"]
                break
            time.sleep(poll_seconds)
    except KeyboardInterrupt:
        out.write("\n")
        out.write(style.yellow(
            "Detached — task %s is still running in the background.\n" % _short_id(task_id)
        ))
        out.write(style.dim(
            "Run `maxcode attach %s` to reconnect or `maxcode cancel %s` to stop it.\n"
            % (_short_id(task_id), _short_id(task_id))
        ))
        out.flush()
        return runtime.status(task_id), True, offset
    renderer.finish()
    return snapshot, False, offset


def _build_submission_config(
    engine_info: dict[str, Any],
    prompt: str,
    contract: Optional[dict[str, Any]],
    *,
    timeout_seconds: int = 600,
    repo: Optional[Path] = None,
    enable_mcp: bool = True,
    config_root: Optional[Path] = None,
) -> dict[str, Any]:
    engine = engine_info["engine"]
    if engine == "codex":
        return codex_config({
            "fixture": "codex",
            "task": prompt,
            "binary": engine_info["binary"],
            "timeout_seconds": timeout_seconds,
            "output_limit": 65536,
            "contract": contract,
        })
    if engine == "claude":
        return claude_config({
            "fixture": "claude",
            "task": prompt,
            "binary": engine_info["binary"],
            "timeout_seconds": timeout_seconds,
            "output_limit": 65536,
            "contract": contract,
        })
    tools = [dict(t) for t in (*STRUCTURED_TOOLS, *CODE_INTELLIGENCE_TOOLS)]
    policy: dict[str, Any] = {
        "allowed_commands": ALLOWED_COMMANDS,
        "command_timeout_seconds": 120,
        "network": False,
        "budget": {"max_seconds": timeout_seconds},
    }
    if enable_mcp:
        try:
            servers = mcp_client.load_mcp_config(repo=repo, config_root=config_root)
        except mcp_client.McpError as exc:
            raise UxError(str(exc)) from exc
        if servers:
            budget_slots = max(0, 64 - len(tools))
            mcp_defs, mcp_map, _ = mcp_client.discover_tools(
                servers, workspace=repo, max_tools=budget_slots
            )
            if mcp_defs:
                tools.extend(mcp_defs)
                used_servers = {entry["server"] for entry in mcp_map.values()}
                policy["mcp_servers"] = {
                    name: servers[name] for name in sorted(used_servers) if name in servers
                }
                policy["mcp_tools"] = mcp_map
    return agent_config(
        {
            "fixture": "agent",
            "model": engine_info["model"],
            "credential": engine_info["credential"],
            "task": prompt,
            "instructions": [
                {
                    "authority": "system",
                    "text": (
                        "You are a coding assistant editing a local Git workspace. "
                        "Use search_code, glob_files, code_outline, read_file, edit_file, "
                        "write_file, run_command, and any available MCP tools to inspect "
                        "code, make minimal focused edits, run tests, and summarize changes."
                    ),
                }
            ],
            "tools": tools,
            "policy": policy,
            "contract": contract,
            "max_steps": 32,
            "output_limit": 65536,
            "guidance": [],
            "context": [],
        },
        workspace=True,
    )


def _apply_patch_to_repo(
    repo: Path,
    patch_bytes: bytes,
    *,
    untracked_files: Sequence[str] = (),
    worktree: Optional[Path] = None,
) -> list[str]:
    """Safely check then apply a patch (and optional untracked files) to `repo`."""
    applied: list[str] = []
    if patch_bytes:
        with tempfile.NamedTemporaryFile(prefix="maxcode-apply-", suffix=".patch", delete=False) as tmp:
            tmp.write(patch_bytes)
            patch_path = Path(tmp.name)
        try:
            check = subprocess.run(
                ["git", "-C", str(repo), "apply", "--check", str(patch_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            if check.returncode != 0:
                raise UxError(
                    "Could not apply changes cleanly (your repo may have conflicting edits):\n%s"
                    % (check.stderr.strip() or check.stdout.strip())
                )
            apply_res = subprocess.run(
                ["git", "-C", str(repo), "apply", str(patch_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            if apply_res.returncode != 0:
                raise UxError("git apply failed: %s" % apply_res.stderr.strip())
        finally:
            patch_path.unlink(missing_ok=True)
        for line in patch_bytes.decode("utf-8", "replace").splitlines():
            if line.startswith("diff --git "):
                parts = line.split(" b/", 1)
                if len(parts) == 2:
                    applied.append(parts[1])
    if untracked_files and worktree is not None:
        for rel in untracked_files:
            src = worktree / rel
            dst = repo / rel
            if not src.is_file():
                continue
            if dst.exists():
                raise UxError("Refusing to overwrite existing untracked file: %s" % rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            applied.append(rel)
    return sorted(set(applied))


def apply_task(
    runtime: Runtime,
    task_id: str,
    *,
    style: _Style,
    out: TextIO,
    credential_root: Optional[Path] = None,
) -> int:
    """Verify (if configured), accept, export, and apply a task's changes to its repo."""
    snapshot = runtime.status(task_id)
    if snapshot["run_state"] != "finished":
        raise UxError("Task %s is %s, not finished." % (_short_id(task_id), snapshot["run_state"]))
    info = _workspace_diff_info(runtime, task_id)
    if not info["tracked_files"] and not info["untracked_files"]:
        out.write(style.dim("No file changes to apply.\n"))
        return 0

    contract = (snapshot.get("config") or {}).get("contract")
    if contract and contract.get("checks"):
        candidate = snapshot.get("candidate")
        if not candidate or candidate.get("verification_state") != "passed":
            out.write(style.dim("Running verification checks...\n"))
            out.flush()
            candidate = verification.verify(runtime, task_id)
        if candidate["verification_state"] != "passed":
            for check in candidate.get("checks") or []:
                mark = style.green("✓") if check["outcome"] == "passed" else style.red("✗")
                out.write("  %s %s (%s)\n" % (mark, check["check_id"], check["outcome"]))
            raise UxError("Verification checks failed — changes were not applied.")
        verification.accept(runtime, task_id, candidate["candidate_id"])
        with tempfile.TemporaryDirectory(prefix="maxcode-ux-export-") as tmpdir:
            export_dir = Path(tmpdir) / "bundle"
            verification.export(runtime, task_id, export_dir, credential_root=credential_root)
            patch_bytes = (export_dir / "candidate.patch").read_bytes()
        applied = _apply_patch_to_repo(info["repository"], patch_bytes)
    else:
        applied = _apply_patch_to_repo(
            info["repository"],
            info["patch_bytes"],
            untracked_files=info["untracked_files"],
            worktree=info["worktree"],
        )

    out.write(style.green("✓ Applied %d file(s) to %s:\n" % (len(applied), info["repository"].name)))
    for name in applied:
        out.write("  • %s\n" % name)
    out.flush()
    return 0


def _slugify(text: str, *, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    slug = slug[:max_len].strip("-")
    return slug or "changes"


def _default_pr_title(prompt_text: str) -> str:
    cleaned = prompt_text.split("\n\n--- Verification failure feedback ---\n", 1)[0].strip()
    first_line = cleaned.splitlines()[0].strip() if cleaned else "Maxcode verified changes"
    return first_line if len(first_line) <= 72 else first_line[:69].rstrip() + "..."


def _build_pr_body(
    snapshot: dict[str, Any],
    changed_files: Sequence[str],
    candidate: Optional[dict[str, Any]],
) -> str:
    config = snapshot.get("config") or {}
    raw_prompt = str(config.get("task") or "").split("\n\n--- Verification failure feedback ---\n", 1)[0].strip()
    engine = str(config.get("fixture") or "unknown")
    lines = [
        "## Summary",
        "",
        raw_prompt or "Changes prepared by Maxcode.",
        "",
        "- **Task ID:** `%s`" % snapshot["task_id"],
        "- **Engine:** `%s`" % engine,
        "- **Base revision:** `%s`" % ((snapshot.get("workspace") or {}).get("plan", {}).get("base_revision") or "unknown")[:12],
        "",
        "## Changed files (%d)" % len(changed_files),
        "",
    ]
    for name in changed_files:
        lines.append("- `%s`" % name)
    lines.append("")
    lines.append("## Verification proof")
    lines.append("")
    if candidate is not None and candidate.get("checks"):
        lines.append("| Check | Command | Result | Time |")
        lines.append("|---|---|---|---|")
        for check in candidate["checks"]:
            cmd = " ".join(str(p) for p in check.get("argv") or ())
            elapsed = "%.1fs" % ((check.get("elapsed_ms") or 0) / 1000.0)
            outcome = check.get("outcome") or "unknown"
            badge = "PASS" if outcome == "passed" else outcome.upper()
            lines.append("| `%s` | `%s` | **%s** | %s |" % (check["check_id"], cmd, badge, elapsed))
        lines.append("")
        lines.append(
            "Verified candidate `%s` (tree `%s`)."
            % (candidate["candidate_id"], str(candidate.get("tree") or "")[:12])
        )
    else:
        lines.append("_No automated check contract was configured for this task (`--no-check`)._")
    lines.append("")
    lines.append("_Prepared locally by [Maxcode](https://github.com/addressanup/maxcode) in an isolated Git worktree._")
    return "\n".join(lines) + "\n"


def pr_task(
    runtime: Runtime,
    task_id: str,
    *,
    style: _Style,
    out: TextIO,
    branch: Optional[str] = None,
    title: Optional[str] = None,
    base: Optional[str] = None,
    draft: bool = False,
    dry_run: bool = False,
    credential_root: Optional[Path] = None,
) -> int:
    """Create a branch in a clean temp worktree, commit verified changes, and open a PR."""
    snapshot = runtime.status(task_id)
    if snapshot["run_state"] != "finished":
        raise UxError("Task %s is %s, not finished." % (_short_id(task_id), snapshot["run_state"]))
    info = _workspace_diff_info(runtime, task_id)
    if not info["tracked_files"] and not info["untracked_files"]:
        raise UxError("Task %s has no file changes to open a PR with." % _short_id(task_id))

    contract = (snapshot.get("config") or {}).get("contract")
    candidate: Optional[dict[str, Any]] = None
    untracked_for_apply: list[str] = []
    if contract and contract.get("checks"):
        candidate = snapshot.get("candidate")
        if not candidate or candidate.get("verification_state") != "passed":
            out.write(style.dim("Running verification checks before opening PR...\n"))
            out.flush()
            candidate = verification.verify(runtime, task_id)
        if candidate is None or candidate.get("verification_state") != "passed":
            raise UxError("Verification checks failed — refusing to open a PR.")
        verification.accept(runtime, task_id, candidate["candidate_id"])
        with tempfile.TemporaryDirectory(prefix="maxcode-pr-export-") as export_tmp:
            export_dir = Path(export_tmp) / "bundle"
            verification.export(runtime, task_id, export_dir, credential_root=credential_root)
            patch_bytes = (export_dir / "candidate.patch").read_bytes()
    else:
        patch_bytes = info["patch_bytes"]
        untracked_for_apply = list(info["untracked_files"])

    raw_prompt = str((snapshot.get("config") or {}).get("task") or "")
    pr_title = title or _default_pr_title(raw_prompt)
    pr_branch = branch or ("maxcode/%s-%s" % (_slugify(pr_title), _short_id(task_id)))
    changed_files = sorted(set(info["tracked_files"]) | set(info["untracked_files"]))
    pr_body = _build_pr_body(snapshot, changed_files, candidate)
    repo = info["repository"]

    if not dry_run and not shutil.which("gh"):
        raise UxError("GitHub CLI (`gh`) is required to open PRs. Install `gh` or run with --dry-run.")

    with tempfile.TemporaryDirectory(prefix="maxcode-pr-wt-") as tmpdir:
        wt_path = Path(tmpdir) / "worktree"
        body_path = Path(tmpdir) / "pr-body.md"
        body_path.write_text(pr_body, encoding="utf-8")

        add_wt = subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", pr_branch, str(wt_path), info["base_revision"]],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
        )
        if add_wt.returncode != 0:
            raise UxError("Could not create PR branch %s: %s" % (pr_branch, add_wt.stderr.strip()))
        try:
            applied = _apply_patch_to_repo(
                wt_path, patch_bytes, untracked_files=untracked_for_apply, worktree=info["worktree"]
            )
            add_res = subprocess.run(
                ["git", "-C", str(wt_path), "add", "--all"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
            )
            if add_res.returncode != 0:
                raise UxError("git add failed in PR worktree: %s" % add_res.stderr.strip())
            commit_res = subprocess.run(
                [
                    "git", "-C", str(wt_path),
                    "-c", "commit.gpgSign=false",
                    "commit", "-m", pr_title,
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
            )
            if commit_res.returncode != 0:
                raise UxError("git commit failed in PR worktree: %s" % (commit_res.stderr.strip() or commit_res.stdout.strip()))

            if dry_run:
                out.write(style.bold("PR Dry Run (nothing pushed)\n"))
                out.write("  Branch: %s\n" % pr_branch)
                out.write("  Title:  %s\n" % pr_title)
                out.write("  Files:  %d (%s)\n\n" % (len(applied), ", ".join(applied)))
                out.write(pr_body)
                out.flush()
                return 0

            push_res = subprocess.run(
                ["git", "-C", str(wt_path), "push", "-u", "origin", pr_branch],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
            )
            if push_res.returncode != 0:
                raise UxError("git push failed: %s" % push_res.stderr.strip())

            gh_cmd = [
                "gh", "pr", "create",
                "--head", pr_branch,
                "--title", pr_title,
                "--body-file", str(body_path),
            ]
            if base:
                gh_cmd += ["--base", base]
            if draft:
                gh_cmd.append("--draft")
            gh_res = subprocess.run(
                gh_cmd, cwd=str(wt_path),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
            )
            if gh_res.returncode != 0:
                raise UxError("gh pr create failed: %s" % (gh_res.stderr.strip() or gh_res.stdout.strip()))
            pr_url = gh_res.stdout.strip()
            out.write(style.green("✓ Opened verified PR: %s\n" % pr_url))
            out.flush()
            return 0
        finally:
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
            if dry_run:
                subprocess.run(
                    ["git", "-C", str(repo), "branch", "-D", pr_branch],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )


def _format_failure_feedback(candidate: dict[str, Any], attempt: int, max_attempts: int) -> str:
    parts = [
        "Verification failed on attempt %d of %d. Your earlier edits are still in this workspace. "
        "Fix the failing checks below without breaking passing tests:" % (attempt, max_attempts)
    ]
    for check in candidate.get("checks") or []:
        if check.get("outcome") == "passed":
            continue
        cmd = " ".join(str(p) for p in check.get("argv") or ())
        classification = check.get("classification")
        cls_note = " [%s]" % classification if classification else ""
        tail = (check.get("output_tail") or "").strip()[-1500:]
        parts.append(
            "\nCheck `%s` (`%s`) -> %s (exit %s)%s:\n%s"
            % (check.get("check_id"), cmd, check.get("outcome"), check.get("exit_code"), cls_note, tail)
        )
    text = "\n".join(parts).strip()
    return text[:7800]


def run_prompt(
    runtime: Runtime,
    repo: Path,
    prompt: str,
    engine_info: dict[str, Any],
    *,
    check_argv: Optional[Sequence[str]],
    sandbox_required: bool = False,
    detach: bool = False,
    auto_yes: bool = False,
    no_apply: bool = False,
    open_pr: bool = False,
    pr_branch: Optional[str] = None,
    pr_title: Optional[str] = None,
    pr_base: Optional[str] = None,
    pr_draft: bool = False,
    pr_dry_run: bool = False,
    until_pass: bool = False,
    max_retries: int = 3,
    fallback_engine: Optional[dict[str, Any]] = None,
    enable_mcp: bool = True,
    timeout_seconds: int = 600,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> tuple[int, str]:
    """Submit a task, stream progress, verify (retrying under --until-pass), and offer apply/PR."""
    contract = build_contract(check_argv)
    if until_pass and contract is None:
        raise UxError(
            "--until-pass needs a test check command (none auto-detected for this repo; pass --check \"CMD\")."
        )
    config = _build_submission_config(
        engine_info,
        prompt,
        contract,
        timeout_seconds=timeout_seconds,
        repo=repo,
        enable_mcp=enable_mcp,
        config_root=credential_root,
    )
    receipt = runtime.store.submit(
        config,
        idempotency_key="ux-" + uuid.uuid4().hex[:12],
        workspace_request=workspace_request(str(repo)),
        sandbox_required=sandbox_required,
    )
    task_id = str(receipt["snapshot"]["task_id"])
    supervisor_proc = runtime.launch(task_id)

    check_note = " | check: %s" % " ".join(check_argv) if check_argv else ""
    retry_note = " | until-pass (max %d retries)" % max_retries if until_pass else ""
    out.write(
        style.bold("maxcode")
        + style.dim(" [%s] %s%s%s\n" % (_short_id(task_id), engine_info["label"], check_note, retry_note))
    )
    out.flush()

    if detach:
        out.write("Running in background: %s\n" % task_id)
        out.write(style.dim("Use `maxcode attach %s` to watch.\n" % _short_id(task_id)))
        out.flush()
        return 0, task_id

    max_attempts = 1 + (max_retries if until_pass else 0)
    stream_offset = 0
    checks_passed = True
    info: Optional[dict[str, Any]] = None
    changed: list[str] = []

    for attempt in range(1, max_attempts + 1):
        snapshot, detached, stream_offset = _stream_until_settled(
            runtime, task_id, style=style, out=out, start_offset=stream_offset
        )
        if detached:
            return 0, task_id
        if supervisor_proc is not None:
            try:
                supervisor_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

        if snapshot["run_state"] != "finished":
            reason = snapshot.get("reason_code") or snapshot["run_state"]
            out.write(style.red("\n✗ Task %s ended: %s\n" % (_short_id(task_id), reason)))
            out.flush()
            return 1, task_id

        info = _workspace_diff_info(runtime, task_id)
        changed = sorted(set(info["tracked_files"]) | set(info["untracked_files"]))
        if not changed and not contract:
            out.write(style.dim("\nNo files were changed.\n"))
            out.flush()
            return 0, task_id

        if changed:
            out.write("\n" + style.bold("Changed files (%d):\n" % len(changed)))
            for name in changed:
                out.write("  • %s\n" % name)
            out.flush()

        checks_passed = True
        if contract:
            out.write(style.dim("Running checks (attempt %d/%d)...\n" % (attempt, max_attempts)))
            out.flush()
            candidate = verification.verify(runtime, task_id)
            checks_passed = candidate["verification_state"] == "passed"
            for check in candidate.get("checks") or []:
                elapsed = (check.get("elapsed_ms") or 0) / 1000.0
                if check["outcome"] == "passed":
                    out.write(style.green("  ✓ %s passed (%.1fs)\n" % (check["check_id"], elapsed)))
                else:
                    out.write(style.red("  ✗ %s %s (exit %s)\n" % (
                        check["check_id"], check["outcome"], check.get("exit_code"))))
                    tail = (check.get("output_tail") or "").strip()
                    if tail:
                        out.write(style.dim("    " + tail.splitlines()[-1][:140] + "\n"))
            out.flush()

            if not checks_passed and attempt < max_attempts:
                feedback = _format_failure_feedback(candidate, attempt, max_attempts)
                escalating = (
                    attempt == 1
                    and fallback_engine is not None
                    and engine_info["engine"] == "agent"
                    and fallback_engine.get("model")
                    and fallback_engine.get("model") != engine_info.get("model")
                )
                if escalating and fallback_engine is not None:
                    out.write(style.yellow(
                        "\n↻ Checks failed (attempt %d/%d) — escalating model %s → %s...\n"
                        % (attempt, max_attempts, engine_info.get("model"), fallback_engine["model"])
                    ))
                else:
                    out.write(style.yellow(
                        "\n↻ Checks failed (attempt %d/%d) — sending failure output back to %s...\n"
                        % (attempt, max_attempts, engine_info["engine"])
                    ))
                out.flush()
                runtime.store.retry_for_fix(
                    task_id,
                    feedback,
                    idempotency_key="ux-retry-%s-%d-%s" % (task_id, attempt, uuid.uuid4().hex[:6]),
                )
                if escalating and fallback_engine is not None:
                    runtime.store.swap_model(
                        task_id,
                        fallback_engine["model"],
                        credential=fallback_engine["credential"],
                        idempotency_key="ux-escalate-%s-%s" % (task_id, uuid.uuid4().hex[:6]),
                    )
                supervisor_proc = runtime.launch(task_id)
                continue
        break

    if not changed:
        out.write(style.dim("\nNo files were changed.\n"))
        out.flush()
        return (0 if checks_passed else 1), task_id

    if no_apply:
        out.write(style.dim(
            "Inspect with `maxcode diff %s`, apply with `maxcode apply %s`, or open a PR with `maxcode pr %s`.\n"
            % (_short_id(task_id), _short_id(task_id), _short_id(task_id))
        ))
        out.flush()
        return (0 if checks_passed else 1), task_id

    if not checks_passed:
        out.write(style.yellow(
            "Checks failed — changes stayed in the isolated worktree. "
            "Inspect with `maxcode diff %s`.\n" % _short_id(task_id)
        ))
        out.flush()
        return 1, task_id

    if open_pr:
        return pr_task(
            runtime,
            task_id,
            style=style,
            out=out,
            branch=pr_branch,
            title=pr_title,
            base=pr_base,
            draft=pr_draft,
            dry_run=pr_dry_run,
            credential_root=credential_root,
        ), task_id

    action = "y" if auto_yes else ""
    if not auto_yes:
        if getattr(sys.stdin, "isatty", lambda: False)() or prompt_fn is not input:
            try:
                answer = prompt_fn("Apply changes to %s? [y/N/d(iff)/p(r)] " % repo.name).strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = "n"
            if answer in ("d", "diff") and info is not None:
                out.write("\n" + _format_diff_color(info["patch_text"], style))
                out.flush()
                try:
                    answer = prompt_fn("Apply changes to %s? [y/N/p(r)] " % repo.name).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    answer = "n"
            action = answer
        else:
            out.write(style.dim(
                "Run `maxcode apply %s` or `maxcode pr %s` (or pass --yes).\n"
                % (_short_id(task_id), _short_id(task_id))
            ))
            out.flush()
            return 0, task_id

    if action in ("y", "yes"):
        return apply_task(runtime, task_id, style=style, out=out, credential_root=credential_root), task_id
    if action in ("p", "pr"):
        return pr_task(runtime, task_id, style=style, out=out, credential_root=credential_root), task_id

    out.write(style.dim(
        "Kept safely in worktree. Run `maxcode apply %s` or `maxcode pr %s` anytime.\n"
        % (_short_id(task_id), _short_id(task_id))
    ))
    out.flush()
    return 0, task_id


def cmd_update(
    style: _Style,
    out: TextIO,
    *,
    version: Optional[str] = None,
    ref: str = "main",
    from_path: Optional[str] = None,
) -> int:
    """Self-update the global Maxcode installation via `install.sh`."""
    import urllib.error
    import urllib.request

    installer_args: list[str] = []
    if version:
        installer_args.extend(["--version", version])
    elif from_path:
        installer_args.extend(["--from", from_path])
    else:
        installer_args.extend(["--ref", ref])

    local_script: Optional[Path] = None
    if from_path:
        candidate = Path(from_path).expanduser().resolve() / "install.sh"
        if candidate.is_file():
            local_script = candidate

    with tempfile.TemporaryDirectory(prefix="maxcode-update-") as tmpdir:
        if local_script is not None:
            script_path = local_script
            out.write(style.bold("Updating Maxcode from %s...\n" % from_path))
        else:
            url = "https://raw.githubusercontent.com/addressanup/maxcode/%s/install.sh" % ref
            out.write(style.bold("Fetching latest Maxcode installer (%s)...\n" % (version or ref)))
            out.flush()
            try:
                with urllib.request.urlopen(url, timeout=30) as response:
                    script_bytes = response.read()
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise UxError("Could not download installer from %s: %s" % (url, exc)) from exc
            script_path = Path(tmpdir) / "install.sh"
            script_path.write_bytes(script_bytes)
        out.flush()
        completed = subprocess.run(["sh", str(script_path), *installer_args], check=False)
        if completed.returncode != 0:
            raise UxError("Maxcode update exited with status %d." % completed.returncode)
    return 0


def cmd_login(
    engine_info: dict[str, Any],
    style: _Style,
    out: TextIO,
) -> int:
    """Run the active engine's interactive sign-in flow."""
    engine = engine_info.get("engine")
    if engine == "claude":
        out.write(style.dim("Launching Claude Code sign-in...\n"))
        out.flush()
        completed = subprocess.run([str(engine_info["binary"]), "auth", "login"], check=False)
        if completed.returncode != 0:
            raise UxError("Claude Code login exited with status %d." % completed.returncode)
        return 0
    if engine == "codex":
        out.write(style.dim("Launching Codex CLI sign-in...\n"))
        out.flush()
        completed = subprocess.run([str(engine_info["binary"]), "login"], check=False)
        if completed.returncode != 0:
            raise UxError("Codex CLI login exited with status %d." % completed.returncode)
        return 0
    out.write(
        "Built-in agent uses saved provider API keys or local models:\n"
        "  • Add an API key: harness auth add-key --provider gemini|anthropic|openai|openrouter\n"
        "  • Or switch to a local model: /model ollama/qwen2.5-coder:14b\n"
    )
    out.flush()
    return 0


def cmd_doctor(style: _Style, out: TextIO, *, credential_root: Optional[Path] = None) -> int:
    sb = sandbox_capability()
    codex = codex_adapter.discover()
    claude = claude_adapter.discover()
    xc = xcode_capability()
    try:
        creds = credentials.status(root=credential_root)
    except Exception:
        creds = {"profiles": []}

    out.write(style.bold("Maxcode %s — System Check\n" % VERSION))
    out.write("  %s Sandbox: %s\n" % (
        style.green("✓") if sb["available"] else style.red("✗"),
        sb["backend"] if sb["available"] else (sb["reason_code"] or "unavailable"),
    ))
    if codex.get("available") and codex.get("compatible"):
        out.write("  %s Codex CLI: %s (ready)\n" % (style.green("✓"), codex["version"]))
    elif codex.get("available"):
        out.write("  %s Codex CLI: %s (needs %s)\n" % (
            style.yellow("!"), codex.get("version"), codex_adapter.TESTED_VERSION))
    else:
        out.write("  %s Codex CLI: not installed\n" % style.dim("○"))

    if claude.get("available"):
        out.write("  %s Claude Code: %s (ready)\n" % (style.green("✓"), claude.get("version") or "installed"))
    else:
        out.write("  %s Claude Code: not installed\n" % style.dim("○"))

    profiles = creds.get("profiles") or []
    if profiles:
        labels = ", ".join("%s (%s)" % (p["provider"], p["mode"]) for p in profiles)
        out.write("  %s Saved credentials: %s\n" % (style.green("✓"), labels))
    else:
        out.write("  %s Saved credentials: none\n" % style.dim("○"))

    ollama = providers.discover_local_models(timeout=0.75)
    if ollama["reachable"]:
        count = len(ollama["models"])
        out.write("  %s Local Ollama (%s): %d model(s) ready\n" % (
            style.green("✓"), ollama["base_url"], count))
    else:
        out.write("  %s Local Ollama: not running (%s)\n" % (style.dim("○"), ollama["base_url"]))

    mlx = providers.discover_local_models(providers.MLX_BASE_URL, timeout=0.5)
    if mlx["reachable"]:
        out.write("  %s Local MLX (%s): %d model(s) ready\n" % (
            style.green("✓"), mlx["base_url"], len(mlx["models"])))

    if sys.platform == "darwin":
        if xc.get("available"):
            out.write("  %s Xcode: %s\n" % (style.green("✓"), xc.get("xcode_version") or "ready"))
        else:
            out.write("  %s Xcode: %s\n" % (style.yellow("!"), xc.get("reason_code") or "unavailable"))
    out.flush()
    return 0


def cmd_models(style: _Style, out: TextIO, *, credential_root: Optional[Path] = None) -> int:
    try:
        creds = credentials.status(root=credential_root)
    except Exception:
        creds = {"profiles": []}
    ready_providers = {
        p["provider"]
        for p in creds.get("profiles") or []
        if p.get("available") and p.get("mode") in ("api_key", "local")
    }

    out.write(style.bold("Cloud models\n"))
    for model_id, prof in providers.PROFILES.items():
        prov = prof["provider"]
        if prov in ready_providers:
            badge = style.green("✓ ready")
        else:
            badge = style.dim("○ add key: harness auth add-key --provider %s" % prov)
        out.write("  %-22s  %-10s  %s\n" % (style.bold(model_id), prov, badge))

    out.write("\n" + style.bold("Open prefixes (pass with --model)\n"))
    or_badge = (
        style.green("✓ ready")
        if "openrouter" in ready_providers
        else style.dim("○ add key: harness auth add-key --provider openrouter")
    )
    out.write("  %-22s  %-10s  %s\n" % (style.bold("openrouter/<id>"), "openrouter", or_badge))
    out.write("  %-22s  %-10s  %s\n" % (
        style.bold("ollama/<model>"), "local", style.dim("no API key needed (default :11434)")))
    out.write("  %-22s  %-10s  %s\n" % (
        style.bold("mlx/<model>"), "local", style.dim("Apple Silicon MLX server (default :8080)")))

    ollama = providers.discover_local_models(timeout=0.75)
    mlx = providers.discover_local_models(providers.MLX_BASE_URL, timeout=0.5)
    if ollama["reachable"] or mlx["reachable"]:
        out.write("\n" + style.bold("Detected local models\n"))
        for name in ollama["models"]:
            out.write("  %s ollama/%s\n" % (style.green("✓"), name))
        for name in mlx["models"]:
            out.write("  %s mlx/%s\n" % (style.green("✓"), name))
        if not ollama["models"] and not mlx["models"]:
            out.write(style.dim("  Server reachable, no models pulled yet.\n"))
    out.flush()
    return 0


def cmd_mcp(
    style: _Style,
    out: TextIO,
    *,
    repo: Optional[Path] = None,
    config_root: Optional[Path] = None,
) -> int:
    try:
        servers = mcp_client.load_mcp_config(repo=repo, config_root=config_root)
    except mcp_client.McpError as exc:
        raise UxError(str(exc)) from exc
    if not servers:
        out.write(style.bold("MCP Servers\n"))
        out.write("  No MCP servers configured yet.\n\n")
        out.write(style.dim(
            "Add `.maxcode/mcp.json` in your repo (or `mcp.json` in your Maxcode config dir):\n"
            '  {\n'
            '    "mcpServers": {\n'
            '      "docs": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."] }\n'
            '    }\n'
            '  }\n'
        ))
        out.flush()
        return 0
    _, _, report = mcp_client.discover_tools(servers, workspace=repo)
    out.write(style.bold("MCP Servers (%d)\n" % len(report)))
    for entry in report:
        if entry["reachable"]:
            tools = entry["tools"]
            out.write("  %s %s — %d tool(s)\n" % (style.green("✓"), style.bold(entry["server"]), len(tools)))
            for name in tools:
                out.write("      • %s\n" % name)
        else:
            out.write("  %s %s — %s\n" % (style.red("✗"), style.bold(entry["server"]), entry["error"]))
    out.flush()
    return 0


def cmd_tasks(runtime: Runtime, style: _Style, out: TextIO, *, limit: int = 15) -> int:
    tasks = runtime.store.list_tasks(limit=limit)
    if not tasks:
        out.write("No tasks yet. Run `maxcode \"your task\"` inside a Git repo.\n")
        return 0
    for item in tasks:
        short = _short_id(item["task_id"])
        badge = _status_badge(item, style)
        fixture = (item.get("config") or {}).get("fixture") or "?"
        prompt = _task_prompt_text(item).replace("\n", " ").strip()
        if len(prompt) > 58:
            prompt = prompt[:55] + "..."
        out.write("  %s  %-18s  %-6s  %s\n" % (style.bold(short), badge, fixture, prompt))
    out.flush()
    return 0


def cmd_status(runtime: Runtime, task_id: str, style: _Style, out: TextIO) -> int:
    snap = runtime.status(task_id)
    out.write("%s  %s\n" % (style.bold(task_id), _status_badge(snap, style)))
    out.write("  Engine: %s\n" % ((snap.get("config") or {}).get("fixture") or "unknown"))
    out.write("  Task:   %s\n" % _task_prompt_text(snap))
    out.write("  Reason: %s\n" % (snap.get("reason_code") or "none"))
    ws = snap.get("workspace") or {}
    if ws.get("plan"):
        out.write("  Repo:   %s\n" % ws["plan"]["repository"])
    out.flush()
    return 0


def cmd_diff(runtime: Runtime, task_id: str, style: _Style, out: TextIO) -> int:
    info = _workspace_diff_info(runtime, task_id)
    if not info["patch_text"] and not info["untracked_files"]:
        out.write("No changes recorded for %s.\n" % _short_id(task_id))
        return 0
    if info["patch_text"]:
        out.write(_format_diff_color(info["patch_text"], style))
    if info["untracked_files"]:
        out.write(style.bold("\nNew files:\n"))
        for name in info["untracked_files"]:
            out.write("  + %s\n" % name)
    out.flush()
    return 0


def cmd_cancel(runtime: Runtime, task_id: str, style: _Style, out: TextIO) -> int:
    runtime.store.cancel(task_id, idempotency_key="ux-cancel-" + uuid.uuid4().hex[:8])
    deadline = time.monotonic() + 10.0
    snap = runtime.status(task_id)
    while snap["run_state"] not in TERMINAL_STATES and time.monotonic() < deadline:
        time.sleep(0.15)
        snap = runtime.status(task_id)
    out.write("Task %s is now %s.\n" % (_short_id(task_id), snap["run_state"]))
    out.flush()
    return 0


def _print_help(style: _Style, out: TextIO) -> None:
    out.write(
        style.bold("maxcode") + " — safe local coding assistant\n\n"
        "Usage:\n"
        '  maxcode                      Start interactive mode in this repo\n'
        '  maxcode "fix the bug"        Run a task, verify, and offer to apply or PR\n'
        '  maxcode --until-pass "fix"   Keep iterating automatically until tests pass\n'
        '  maxcode parallel "a" "b"     Run multiple tasks at once in isolated worktrees\n'
        "  maxcode ui                   Open the live Terminal UI (tasks, diffs, approvals, cost)\n"
        "  maxcode tasks                List recent tasks\n"
        "  maxcode status [ID]          Show status (defaults to latest task)\n"
        "  maxcode attach [ID]          Reconnect to a running task\n"
        "  maxcode diff [ID]            Show changes from a task\n"
        "  maxcode apply [ID]           Verify and apply changes to your repo\n"
        "  maxcode pr [ID]              Open a GitHub PR with verified test proof\n"
        "  maxcode cancel [ID]          Stop a running task\n"
        "  maxcode models               List ready cloud and local Ollama/MLX models\n"
        "  maxcode mcp                  List configured MCP servers and tools\n"
        "  maxcode update               Update Maxcode to the latest release from GitHub\n"
        "  maxcode doctor               Check sandbox, Codex, Claude, models, and keys\n\n"
        "Options:\n"
        "  --engine auto|codex|claude|agent   Pick which AI engine to use\n"
        "  --model ID                         Model (gemini-2.5-pro, openrouter/..., ollama/..., mlx/...)\n"
        "  --fallback-model ID                Escalate to a stronger model on --until-pass retry\n"
        "  --base-url URL                     Custom local Ollama/MLX server URL\n"
        "  --check \"CMD\" / --no-check         Set or disable test verification\n"
        "  --until-pass                       Auto-retry with test failures until green\n"
        "  --max-retries N                    Max auto-fix retries (default: 3)\n"
        "  --concurrency N / -j N             Max parallel tasks (1-8, default: 3)\n"
        "  --from-file PATH                   Load parallel task prompts from a file\n"
        "  --repo PATH                        Target Git repo (default: current dir)\n"
        "  --yes / -y                         Auto-apply safe passing changes\n"
        "  --pr                               Open verified GitHub PR(s) when passing\n"
        "  --no-apply                         Keep changes in worktree without asking\n"
        "  --detach                           Run in background and return immediately\n"
        "  --sandbox                          Add Maxcode's outer OS sandbox\n"
        "  --no-mcp                           Skip loading MCP servers from mcp.json\n"
        "  --once                             Print a one-shot snapshot (with `maxcode ui`)\n\n"
        "PR options (with `maxcode pr`):\n"
        "  --branch NAME / --title TEXT / --base BRANCH / --draft / --dry-run\n\n"
        "Update options (with `maxcode update`):\n"
        "  --version X.Y.Z / --ref BRANCH / --from PATH\n"
    )
    out.flush()


def interactive_loop(
    runtime: Runtime,
    repo: Path,
    *,
    engine_pref: str,
    model: Optional[str],
    fallback_model: Optional[str] = None,
    base_url: Optional[str] = None,
    check_argv: Optional[list[str]],
    sandbox_required: bool,
    enable_mcp: bool = True,
    until_pass: bool = False,
    max_retries: int = 3,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> int:
    """Interactive REPL modeled on `claude` and `codex`."""
    try:
        import readline  # noqa: F401
    except ImportError:
        pass

    engine_info = resolve_engine(
        engine_pref, credential_root=credential_root, model=model, base_url=base_url
    )
    fallback_info = (
        resolve_engine("agent", credential_root=credential_root, model=fallback_model, base_url=base_url)
        if fallback_model
        else None
    )
    active_check = list(check_argv) if check_argv else None
    autofix_enabled = until_pass
    autofix_retries = max_retries
    last_task_id: Optional[str] = None

    def _banner() -> None:
        check_label = " ".join(active_check) if active_check else "none"
        autofix_label = " | autofix: %d" % autofix_retries if autofix_enabled else ""
        out.write(
            "\n"
            + style.bold("maxcode")
            + " — %s " % repo.name
            + style.dim("(%s | check: %s%s)\n" % (engine_info["label"], check_label, autofix_label))
        )
        out.write(style.dim("Type a coding task, or /help for commands. Ctrl+D to exit.\n\n"))
        out.flush()

    _banner()
    while True:
        try:
            line = prompt_fn(style.cyan("maxcode> ")).strip()
        except EOFError:
            out.write("\n")
            return 0
        except KeyboardInterrupt:
            out.write("\n")
            continue
        if not line:
            continue
        if line in ("/quit", "/exit", "exit", "quit"):
            return 0
        if line in ("/help", "help"):
            out.write(
                "  /tasks             List recent tasks\n"
                "  /ui                Open the live Terminal UI dashboard\n"
                "  /status [id]       Show status of last or named task\n"
                "  /attach [id]       Reconnect to a running task\n"
                "  /diff [id]         Show diff for last or named task\n"
                "  /apply [id]        Verify and apply changes to this repo\n"
                "  /pr [id]           Open a GitHub PR with verified test proof\n"
                "  /cancel [id]       Stop a running task\n"
                "  /autofix [on|off|N] Toggle auto-fix retries until checks pass\n"
                "  /parallel a ;; b   Run multiple tasks in parallel worktrees\n"
                "  /models            List available cloud and local models\n"
                "  /model <id>        Switch to a specific model (e.g. gemini-2.5-pro, ollama/...)\n"
                "  /mcp               Inspect configured MCP servers and tools\n"
                "  /engine [name]     Switch engine (auto, codex, claude, agent)\n"
                "  /login             Sign in to the active engine (Claude or Codex)\n"
                "  /check [cmd|off]   Set check command, 'auto', or 'off'\n"
                "  /doctor            Check local machine setup\n"
                "  /quit              Exit\n"
            )
            out.flush()
            continue
        try:
            if line.startswith("/"):
                parts = line.split(None, 1)
                cmd = parts[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else None
                if cmd in ("/tasks", "/list"):
                    cmd_tasks(runtime, style, out)
                elif cmd in ("/ui", "/tui"):
                    launch_tui(
                        runtime,
                        repo=repo,
                        engine_info=engine_info,
                        check_argv=active_check,
                        sandbox_required=sandbox_required,
                        enable_mcp=enable_mcp,
                        credential_root=credential_root,
                        out=out,
                    )
                elif cmd == "/doctor":
                    cmd_doctor(style, out, credential_root=credential_root)
                elif cmd == "/login":
                    cmd_login(engine_info, style, out)
                elif cmd == "/models":
                    cmd_models(style, out, credential_root=credential_root)
                elif cmd == "/mcp":
                    cmd_mcp(style, out, repo=repo, config_root=credential_root)
                elif cmd == "/model":
                    if not arg:
                        out.write("Current engine: %s\n" % engine_info["label"])
                    else:
                        engine_info = resolve_engine(
                            "agent", credential_root=credential_root, model=arg, base_url=base_url
                        )
                        out.write("Switched to %s\n" % engine_info["label"])
                elif cmd == "/autofix":
                    if not arg:
                        out.write("Autofix: %s (max retries: %d)\n" % (
                            "on" if autofix_enabled else "off", autofix_retries))
                    elif arg in ("on", "true"):
                        autofix_enabled = True
                        out.write("Autofix enabled (up to %d retries).\n" % autofix_retries)
                    elif arg in ("off", "false", "0"):
                        autofix_enabled = False
                        out.write("Autofix disabled.\n")
                    elif arg.isdigit() and 1 <= int(arg) <= 10:
                        autofix_enabled = True
                        autofix_retries = int(arg)
                        out.write("Autofix enabled (up to %d retries).\n" % autofix_retries)
                    else:
                        out.write(style.yellow("Usage: /autofix on|off|1..10\n"))
                elif cmd == "/engine":
                    if not arg:
                        out.write("Current engine: %s\n" % engine_info["label"])
                    else:
                        engine_info = resolve_engine(arg, credential_root=credential_root, model=model)
                        out.write("Switched to %s\n" % engine_info["label"])
                elif cmd == "/check":
                    if not arg:
                        out.write("Current check: %s\n" % (" ".join(active_check) if active_check else "none"))
                    elif arg in ("off", "none"):
                        active_check = None
                        out.write("Checks disabled.\n")
                    elif arg == "auto":
                        active_check = detect_check_command(repo)
                        out.write("Auto check: %s\n" % (" ".join(active_check) if active_check else "none"))
                    else:
                        active_check = parse_check_command(arg)
                        out.write("Check set to: %s\n" % " ".join(active_check))
                elif cmd == "/status":
                    tid = resolve_task_id(runtime, arg or last_task_id)
                    cmd_status(runtime, tid, style, out)
                elif cmd == "/attach":
                    tid = resolve_task_id(runtime, arg or last_task_id)
                    _stream_until_settled(runtime, tid, style=style, out=out)
                elif cmd == "/diff":
                    tid = resolve_task_id(runtime, arg or last_task_id)
                    cmd_diff(runtime, tid, style, out)
                elif cmd == "/apply":
                    tid = resolve_task_id(runtime, arg or last_task_id)
                    apply_task(runtime, tid, style=style, out=out, credential_root=credential_root)
                elif cmd == "/pr":
                    tid = resolve_task_id(runtime, arg or last_task_id)
                    pr_task(runtime, tid, style=style, out=out, credential_root=credential_root)
                elif cmd == "/cancel":
                    tid = resolve_task_id(runtime, arg or last_task_id)
                    cmd_cancel(runtime, tid, style, out)
                elif cmd in ("/parallel", "/p"):
                    if not arg:
                        out.write(style.yellow("Usage: /parallel task 1 ;; task 2 ;; task 3\n"))
                    else:
                        batch = [part.strip() for part in arg.split(";;") if part.strip()]
                        _, batch_ids = run_parallel(
                            runtime,
                            repo,
                            batch,
                            engine_info,
                            check_argv=active_check,
                            sandbox_required=sandbox_required,
                            until_pass=autofix_enabled,
                            max_retries=autofix_retries,
                            fallback_engine=fallback_info,
                            enable_mcp=enable_mcp,
                            style=style,
                            out=out,
                            prompt_fn=prompt_fn,
                            credential_root=credential_root,
                        )
                        if batch_ids:
                            last_task_id = batch_ids[-1]
                else:
                    out.write(style.yellow("Unknown command %s. Type /help.\n" % cmd))
                out.flush()
                continue

            _, last_task_id = run_prompt(
                runtime,
                repo,
                line,
                engine_info,
                check_argv=active_check,
                sandbox_required=sandbox_required,
                until_pass=autofix_enabled,
                max_retries=autofix_retries,
                fallback_engine=fallback_info,
                enable_mcp=enable_mcp,
                style=style,
                out=out,
                prompt_fn=prompt_fn,
                credential_root=credential_root,
            )
            out.write("\n")
            out.flush()
        except (UxError, StateError) as exc:
            out.write(style.red("Error: %s\n" % exc))
            out.flush()


def _parse_argv(argv: Sequence[str]) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "state_dir": None,
        "repo": None,
        "engine": "auto",
        "model": None,
        "fallback_model": None,
        "base_url": None,
        "check": None,
        "no_check": False,
        "yes": False,
        "no_apply": False,
        "detach": False,
        "sandbox": False,
        "no_mcp": False,
        "once": False,
        "until_pass": False,
        "max_retries": 3,
        "concurrency": 3,
        "from_file": None,
        "open_pr": False,
        "branch": None,
        "title": None,
        "base": None,
        "draft": False,
        "dry_run": False,
        "update_version": None,
        "update_ref": "main",
        "update_from": None,
        "timeout": 600,
        "force_prompt": None,
        "positionals": [],
    }
    i = 0
    items = list(argv)
    while i < len(items):
        tok = items[i]
        if tok in ("-h", "--help"):
            opts["positionals"] = ["help"]
            return opts
        if tok == "--":
            opts["positionals"].extend(items[i + 1:])
            break
        if tok in ("--yes", "-y"):
            opts["yes"] = True
        elif tok == "--no-apply":
            opts["no_apply"] = True
        elif tok == "--no-check":
            opts["no_check"] = True
        elif tok == "--detach":
            opts["detach"] = True
        elif tok == "--sandbox":
            opts["sandbox"] = True
        elif tok == "--no-mcp":
            opts["no_mcp"] = True
        elif tok == "--once":
            opts["once"] = True
        elif tok == "--until-pass":
            opts["until_pass"] = True
        elif tok == "--pr":
            opts["open_pr"] = True
        elif tok == "--draft":
            opts["draft"] = True
        elif tok == "--dry-run":
            opts["dry_run"] = True
        elif tok in (
            "--state-dir", "--repo", "--engine", "--model", "--fallback-model",
            "--base-url", "--check",
            "--timeout", "--max-retries", "--concurrency", "-j", "--from-file",
            "--branch", "--title", "--base",
            "--version", "--ref", "--from",
            "-p", "--prompt",
        ):
            if i + 1 >= len(items):
                raise UxError("Option %s requires a value." % tok)
            val = items[i + 1]
            i += 1
            if tok == "--state-dir":
                opts["state_dir"] = val
            elif tok == "--repo":
                opts["repo"] = val
            elif tok == "--engine":
                opts["engine"] = val
            elif tok == "--model":
                opts["model"] = val
            elif tok == "--fallback-model":
                opts["fallback_model"] = val
            elif tok == "--base-url":
                opts["base_url"] = val
            elif tok == "--check":
                opts["check"] = val
            elif tok == "--from-file":
                opts["from_file"] = val
            elif tok == "--version":
                opts["update_version"] = val
            elif tok == "--ref":
                opts["update_ref"] = val
            elif tok == "--from":
                opts["update_from"] = val
            elif tok in ("--concurrency", "-j"):
                try:
                    c = int(val)
                except ValueError:
                    raise UxError("--concurrency must be an integer from 1 to 8.")
                if not 1 <= c <= 8:
                    raise UxError("--concurrency must be between 1 and 8.")
                opts["concurrency"] = c
            elif tok == "--branch":
                opts["branch"] = val
            elif tok == "--title":
                opts["title"] = val
            elif tok == "--base":
                opts["base"] = val
            elif tok == "--max-retries":
                try:
                    n = int(val)
                except ValueError:
                    raise UxError("--max-retries must be an integer from 0 to 10.")
                if not 0 <= n <= 10:
                    raise UxError("--max-retries must be between 0 and 10.")
                opts["max_retries"] = n
                if n > 0:
                    opts["until_pass"] = True
            elif tok == "--timeout":
                try:
                    opts["timeout"] = int(val)
                except ValueError:
                    raise UxError("--timeout must be an integer number of seconds.")
            else:
                opts["force_prompt"] = val
        elif tok.startswith("-"):
            raise UxError("Unknown option: %s (run `maxcode --help`)." % tok)
        else:
            opts["positionals"].append(tok)
        i += 1
    return opts


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> int:
    out_stream = out or sys.stdout
    err_stream = err or sys.stderr
    style = _Style(out_stream)
    try:
        opts = _parse_argv(sys.argv[1:] if argv is None else argv)
        pos = opts["positionals"]
        if pos and pos[0] == "help":
            _print_help(style, out_stream)
            return 0
        if pos and pos[0] == "doctor" and opts["force_prompt"] is None:
            return cmd_doctor(style, out_stream, credential_root=credential_root)
        if pos and pos[0] == "models" and opts["force_prompt"] is None:
            return cmd_models(style, out_stream, credential_root=credential_root)
        if pos and pos[0] == "mcp" and opts["force_prompt"] is None:
            maybe_repo = detect_repository(Path(opts["repo"]) if opts["repo"] else None)
            return cmd_mcp(style, out_stream, repo=maybe_repo, config_root=credential_root)
        if pos and pos[0] == "update" and opts["force_prompt"] is None:
            return cmd_update(
                style,
                out_stream,
                version=opts["update_version"],
                ref=opts["update_ref"],
                from_path=opts["update_from"],
            )
        if pos and pos[0] == "login" and opts["force_prompt"] is None:
            login_engine = resolve_engine(
                opts["engine"],
                credential_root=credential_root,
                model=opts["model"],
                base_url=opts["base_url"],
            )
            return cmd_login(login_engine, style, out_stream)

        runtime = Runtime(state_directory(opts["state_dir"], create=True))

        if opts["force_prompt"] is None and pos and pos[0] in SUBCOMMANDS:
            cmd = pos[0]
            arg = pos[1] if len(pos) > 1 else None
            if cmd in ("tasks", "list"):
                return cmd_tasks(runtime, style, out_stream)
            if cmd in ("ui", "tui"):
                maybe_repo = detect_repository(Path(opts["repo"]) if opts["repo"] else None)
                ui_check: Optional[list[str]] = None
                if maybe_repo is not None and not opts["no_check"]:
                    ui_check = (
                        parse_check_command(opts["check"])
                        if opts["check"]
                        else detect_check_command(maybe_repo)
                    )
                ui_engine: Optional[dict[str, Any]] = None
                if opts["model"] or opts["engine"] != "auto":
                    ui_engine = resolve_engine(
                        opts["engine"],
                        credential_root=credential_root,
                        model=opts["model"],
                        base_url=opts["base_url"],
                    )
                return launch_tui(
                    runtime,
                    repo=maybe_repo,
                    engine_info=ui_engine,
                    check_argv=ui_check,
                    sandbox_required=opts["sandbox"],
                    enable_mcp=not opts["no_mcp"],
                    credential_root=credential_root,
                    once=opts["once"],
                    out=out_stream,
                )
            tid = resolve_task_id(runtime, arg)
            if cmd == "status":
                return cmd_status(runtime, tid, style, out_stream)
            if cmd == "attach":
                _stream_until_settled(runtime, tid, style=style, out=out_stream)
                return 0
            if cmd == "diff":
                return cmd_diff(runtime, tid, style, out_stream)
            if cmd == "apply":
                return apply_task(runtime, tid, style=style, out=out_stream, credential_root=credential_root)
            if cmd == "pr":
                return pr_task(
                    runtime,
                    tid,
                    style=style,
                    out=out_stream,
                    branch=opts["branch"],
                    title=opts["title"],
                    base=opts["base"],
                    draft=opts["draft"],
                    dry_run=opts["dry_run"],
                    credential_root=credential_root,
                )
            if cmd == "cancel":
                return cmd_cancel(runtime, tid, style, out_stream)

        repo = detect_repository(Path(opts["repo"]) if opts["repo"] else None)
        if repo is None:
            raise UxError("Not inside a Git repository. `cd` into a repo or pass --repo PATH.")
        # Verify git is usable before launching anything.
        Git()

        if opts["no_check"]:
            check_argv: Optional[list[str]] = None
        elif opts["check"]:
            check_argv = parse_check_command(opts["check"])
        else:
            check_argv = detect_check_command(repo)

        if opts["force_prompt"] is None and pos and pos[0] == "parallel":
            prompts = list(pos[1:])
            if opts["from_file"]:
                prompts = load_prompts_from_file(Path(opts["from_file"])) + prompts
            engine_info = resolve_engine(
                opts["engine"],
                credential_root=credential_root,
                model=opts["model"],
                base_url=opts["base_url"],
            )
            fallback_info = (
                resolve_engine(
                    "agent",
                    credential_root=credential_root,
                    model=opts["fallback_model"],
                    base_url=opts["base_url"],
                )
                if opts["fallback_model"]
                else None
            )
            code, _ = run_parallel(
                runtime,
                repo,
                prompts,
                engine_info,
                check_argv=check_argv,
                concurrency=opts["concurrency"],
                sandbox_required=opts["sandbox"],
                until_pass=opts["until_pass"],
                max_retries=opts["max_retries"],
                fallback_engine=fallback_info,
                enable_mcp=not opts["no_mcp"],
                timeout_seconds=opts["timeout"],
                detach=opts["detach"],
                auto_yes=opts["yes"],
                no_apply=opts["no_apply"],
                open_prs=opts["open_pr"],
                pr_draft=opts["draft"],
                pr_dry_run=opts["dry_run"],
                pr_base=opts["base"],
                style=style,
                out=out_stream,
                prompt_fn=prompt_fn,
                credential_root=credential_root,
            )
            return code

        prompt_text = opts["force_prompt"]
        if prompt_text is None and pos:
            prompt_text = " ".join(pos).strip()

        if prompt_text:
            engine_info = resolve_engine(
                opts["engine"],
                credential_root=credential_root,
                model=opts["model"],
                base_url=opts["base_url"],
            )
            fallback_info = (
                resolve_engine(
                    "agent",
                    credential_root=credential_root,
                    model=opts["fallback_model"],
                    base_url=opts["base_url"],
                )
                if opts["fallback_model"]
                else None
            )
            code, _ = run_prompt(
                runtime,
                repo,
                prompt_text,
                engine_info,
                check_argv=check_argv,
                sandbox_required=opts["sandbox"],
                detach=opts["detach"],
                auto_yes=opts["yes"],
                no_apply=opts["no_apply"],
                open_pr=opts["open_pr"],
                pr_branch=opts["branch"],
                pr_title=opts["title"],
                pr_base=opts["base"],
                pr_draft=opts["draft"],
                pr_dry_run=opts["dry_run"],
                until_pass=opts["until_pass"],
                max_retries=opts["max_retries"],
                fallback_engine=fallback_info,
                enable_mcp=not opts["no_mcp"],
                timeout_seconds=opts["timeout"],
                style=style,
                out=out_stream,
                prompt_fn=prompt_fn,
                credential_root=credential_root,
            )
            return code

        return interactive_loop(
            runtime,
            repo,
            engine_pref=opts["engine"],
            model=opts["model"],
            fallback_model=opts["fallback_model"],
            base_url=opts["base_url"],
            check_argv=check_argv,
            sandbox_required=opts["sandbox"],
            enable_mcp=not opts["no_mcp"],
            until_pass=opts["until_pass"],
            max_retries=opts["max_retries"],
            style=style,
            out=out_stream,
            prompt_fn=prompt_fn,
            credential_root=credential_root,
        )
    except (UxError, StateError) as exc:
        err_stream.write(style.red("Error: %s\n" % exc))
        err_stream.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
