"""Human-friendly `maxcode` CLI layered on Maxcode's durable runtime engine.

Provides an interactive prompt (`maxcode`) and one-shot coding flow
(`maxcode "fix the login bug"`) comparable to `claude` and `codex`, while
preserving Maxcode's background supervision, isolated Git worktrees, OS
sandboxing, verification, and explicit patch acceptance.
"""

import base64
import difflib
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

from . import (
    VERSION,
    chatgpt_auth,
    claude_adapter,
    codex_adapter,
    credentials,
    mcp_client,
    project_init,
    providers,
    verification,
)
from .agent_gate import CODE_INTELLIGENCE_TOOLS
from .control import Runtime, state_directory
from .eval_runner import ALLOWED_COMMANDS, STRUCTURED_TOOLS
from .git_workspace import Git, Workspaces, workspace_request
from .parallel import load_prompts_from_file, run_parallel
from .sandbox import capability as sandbox_capability
from .store import agent_config, claude_config, codex_config
from .tui import launch_tui, task_usage_summary
from .ux_ui import (
    APPLY_MODES,
    APPLY_MODE_LABELS,
    MenuOption,
    Spinner,
    Style,
    choose_option,
    detect_git_branch,
    load_preferences,
    read_secret_input,
    render_box,
    render_status_card,
    render_welcome_card,
    setup_readline_completion,
    update_preferences,
)
from .xcode import capability as xcode_capability

SUBCOMMANDS = frozenset({
    "tasks", "list", "status", "attach", "diff", "apply", "pr", "cancel",
    "doctor", "models", "model", "mcp", "ui", "tui", "update", "login",
    "logout", "setup", "onboarding", "init", "help",
})
REPL_COMMANDS = (
    "/help", "/model", "/models", "/login", "/logout", "/mode", "/status",
    "/cost", "/clear", "/new", "/compact", "/diff", "/review", "/apply",
    "/pr", "/resume", "/tasks", "/attach", "/cancel", "/parallel", "/init",
    "/check", "/autofix", "/sandbox", "/engine", "/mcp", "/doctor", "/ui",
    "/setup", "/update", "/quit", "/exit",
)
CLAUDE_MODEL_ALIASES = ("default", "sonnet", "opus", "haiku", "fable")
TERMINAL_STATES = frozenset({"finished", "failed", "cancelled", "interrupted"})
IGNORED_DIFF_PARTS = frozenset({".git", ".build", ".swiftpm", "__pycache__", "node_modules"})


class UxError(Exception):
    """User-facing error with a concise, plain-English message."""


_Style = Style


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

    chosen_model = model.strip() if isinstance(model, str) and model.strip() else None

    # Allow explicit engine prefixes like `claude:sonnet` or `codex:o3`.
    if chosen_model and chosen_model.startswith("claude:"):
        preferred = "claude"
        sub = chosen_model.split(":", 1)[1].strip()
        chosen_model = None if (not sub or sub == "default") else sub
    elif chosen_model and chosen_model.startswith("codex:"):
        preferred = "codex"
        sub = chosen_model.split(":", 1)[1].strip()
        chosen_model = None if (not sub or sub == "default") else sub

    def _try_codex(codex_model: Optional[str] = None) -> Optional[dict[str, Any]]:
        found = codex_adapter.discover()
        if found.get("available") and found.get("compatible"):
            eff_model = None if codex_model in (None, "default") else codex_model
            suffix = " · %s" % eff_model if eff_model else ""
            return {
                "engine": "codex",
                "binary": found["path"],
                "model": eff_model,
                "label": "codex (%s%s)" % (found["version"], suffix),
            }
        return None

    def _try_claude(claude_model: Optional[str] = None) -> Optional[dict[str, Any]]:
        found = claude_adapter.discover()
        if found.get("available"):
            eff_model = None if claude_model in (None, "default") else claude_model
            suffix = " · %s" % eff_model if eff_model else ""
            return {
                "engine": "claude",
                "binary": found["path"],
                "model": eff_model,
                "label": "claude (%s%s)" % (found.get("version") or "installed", suffix),
            }
        return None

    def _resolve_model_agent(model_id: str) -> dict[str, Any]:
        try:
            prof = providers.profile(model_id)
        except NotFound:
            raise UxError(
                "Unknown model %r. Run `/model` or `maxcode models` to see available models."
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
        allowed_modes = tuple(prof["credential_modes"])
        available = [
            p for p in status.get("profiles") or []
            if p.get("available")
            and p.get("provider") == provider_name
            and p.get("mode") in allowed_modes
        ]
        # Prefer api_key when both api_key and plan credentials exist.
        match = next((p for p in available if p.get("mode") == "api_key"), None) or (
            available[0] if available else None
        )
        if match is None:
            raise UxError(
                "No saved %s credentials found for %s. Run `/login %s` (or `maxcode login`) to sign in."
                % (provider_name, model_id, provider_name)
            )
        return {
            "engine": "agent",
            "model": model_id,
            "credential": match["id"],
            "label": "agent (%s)" % model_id,
        }

    def _try_agent() -> Optional[dict[str, Any]]:
        if chosen_model:
            return _resolve_model_agent(chosen_model)
        try:
            status = credentials.status(root=credential_root)
        except Exception:
            return None
        profiles = [p for p in status.get("profiles") or [] if p.get("available")]
        for provider_name, default_model in (
            ("anthropic", "claude-haiku-5-5"),
            ("gemini", "gemini-2.5-flash"),
            ("openai", "gpt-6.1-sol"),
            ("openrouter", "openrouter-auto"),
        ):
            prof = providers.profile(default_model)
            allowed = tuple(prof["credential_modes"])
            cands = [p for p in profiles if p.get("provider") == provider_name and p.get("mode") in allowed]
            match = next((p for p in cands if p.get("mode") == "api_key"), None) or (
                cands[0] if cands else None
            )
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
            chosen_local = "ollama/" + local_models[0] if local_models else None
            if chosen_local:
                return {
                    "engine": "agent",
                    "model": chosen_local,
                    "credential": local_match["id"],
                    "label": "agent (%s)" % chosen_local,
                }
        return None

    if chosen_model and preferred == "auto":
        if chosen_model in CLAUDE_MODEL_ALIASES:
            cl = _try_claude(chosen_model)
            if cl is not None:
                return cl
        return _resolve_model_agent(chosen_model)

    if preferred == "codex":
        found = codex_adapter.discover()
        if not found.get("available"):
            raise UxError("Codex CLI was not found on PATH. Run `maxcode login` or switch with `/model`.")
        if not found.get("compatible"):
            raise UxError(
                "Installed Codex CLI %s does not match Maxcode's tested version %s."
                % (found.get("version"), codex_adapter.TESTED_VERSION)
            )
        eff_model = None if chosen_model in (None, "default") else chosen_model
        suffix = " · %s" % eff_model if eff_model else ""
        return {
            "engine": "codex",
            "binary": found["path"],
            "model": eff_model,
            "label": "codex (%s%s)" % (found["version"], suffix),
        }

    if preferred == "claude":
        res = _try_claude(chosen_model)
        if res is None:
            raise UxError("Claude Code CLI was not found on PATH. Run `maxcode login` or switch with `/model`.")
        return res

    if preferred == "agent":
        res = _try_agent()
        if res is None:
            raise UxError(
                "No usable API key or local Ollama/MLX model is configured.\n"
                "  • Run `maxcode login` (or `/login`) to add an API key or connect Ollama/MLX\n"
                "  • Or pick a local model: maxcode --model ollama/qwen2.5-coder:14b"
            )
        return res

    for probe_fn in (_try_codex, _try_claude, _try_agent):
        chosen = probe_fn()
        if chosen is not None:
            return chosen
    raise UxError(
        "No ready AI provider found. Run `maxcode setup` (or `maxcode login`) to get started."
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

    def __init__(
        self,
        fixture: str,
        style: _Style,
        out: TextIO,
        *,
        on_output: Optional[Callable[[], None]] = None,
    ):
        self.fixture = fixture
        self.style = style
        self.out = out
        self._on_output = on_output
        self._buffer = ""
        self._claude_chunks: list[str] = []
        self._claude_streamed = False
        self._claude_printed_text = False
        self.assistant_texts: list[str] = []
        self.result_usage: dict[str, Any] = {}

    def _emit(self, text: str) -> None:
        if self._on_output is not None:
            self._on_output()
        self.out.write(text)
        self.out.flush()

    def _render_claude_event(self, event: dict[str, Any]) -> bool:
        kind = event.get("type")
        if kind == "assistant" and isinstance(event.get("message"), dict):
            self._claude_streamed = True
            content = event["message"].get("content") or []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use":
                    name = str(block.get("name") or "tool")
                    raw_inp = block.get("input")
                    inp: dict[str, Any] = raw_inp if isinstance(raw_inp, dict) else {}
                    if name == "Bash" and inp.get("command"):
                        cmd = str(inp["command"]).strip().splitlines()[0]
                        short_cmd = cmd if len(cmd) <= 86 else cmd[:83] + "..."
                        self._emit(self.style.dim("  $ %s\n" % short_cmd))
                    elif name in ("Edit", "Write", "NotebookEdit"):
                        target = str(inp.get("file_path") or inp.get("notebook_path") or "").strip()
                        label = Path(target).name if target else name
                        self._emit(self.style.dim("  ✎ %s %s\n" % (name, label)))
                    elif name in ("Read", "Glob", "Grep"):
                        target = str(inp.get("file_path") or inp.get("pattern") or inp.get("path") or "").strip()
                        short_t = target if len(target) <= 72 else "…" + target[-71:]
                        self._emit(self.style.dim("  ▸ %s %s\n" % (name, short_t)).rstrip() + "\n")
                    else:
                        self._emit(self.style.dim("  ▸ %s\n" % name))
                elif btype == "text" and block.get("text"):
                    txt = str(block["text"]).strip()
                    if txt:
                        self._claude_printed_text = True
                        self.assistant_texts.append(txt)
                        self._emit("\n" + txt + "\n")
            return True
        if kind == "result":
            cost = event.get("total_cost_usd")
            raw_usage = event.get("usage")
            usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                self.result_usage["cost_usd"] = float(cost)
            in_tok = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            if in_tok or out_tok:
                self.result_usage["tokens"] = in_tok + out_tok
            res_text = str(event.get("result") or "").strip()
            if res_text and (not self._claude_printed_text or event.get("is_error")):
                if not self._claude_printed_text:
                    self.assistant_texts.append(res_text)
                if event.get("is_error"):
                    self._emit("\n" + self.style.red(res_text) + "\n")
                else:
                    self._emit("\n" + res_text + "\n")
                self._claude_printed_text = True
            self._claude_streamed = True
            return True
        if kind in ("system", "user", "rate_limit_event", "stream_event"):
            self._claude_streamed = True
            return True
        return False

    def feed(self, data: bytes) -> None:
        text = data.decode("utf-8", "replace")
        if self.fixture == "claude":
            self._claude_chunks.append(text)
            self._buffer += text
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                stripped = line.strip()
                if stripped.startswith("{"):
                    try:
                        event = json.loads(stripped)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        self._render_claude_event(event)
            return
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._render_line(line)

    def finish(self) -> None:
        if self.fixture == "claude":
            if self._buffer.strip().startswith("{"):
                try:
                    event = json.loads(self._buffer.strip())
                except ValueError:
                    event = None
                if isinstance(event, dict) and self._render_claude_event(event):
                    self._buffer = ""
                    return
            if self._claude_streamed:
                return
            combined = "".join(self._claude_chunks).strip()
            if not combined:
                return
            parsed = claude_adapter.parse_result(combined)
            if parsed.get("parse") == "ok" and parsed.get("result"):
                res_text = str(parsed["result"]).strip()
                self.assistant_texts.append(res_text)
                self._emit("\n" + res_text + "\n")
            else:
                self._emit(combined + "\n")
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
                        msg = str(item["text"]).strip()
                        self.assistant_texts.append(msg)
                        self._emit("\n" + msg + "\n")
                    elif item_type == "command_execution":
                        cmd = str(item.get("command") or "").strip()
                        exit_code = item.get("exit_code")
                        if cmd:
                            short_cmd = cmd if len(cmd) <= 90 else cmd[:87] + "..."
                            suffix = "" if exit_code is None else " (exit %s)" % exit_code
                            self._emit(self.style.dim("  $ %s%s\n" % (short_cmd, suffix)))
                    elif item_type == "file_change":
                        changes = item.get("changes") or []
                        paths = [str(c.get("path")) for c in changes if type(c) is dict and c.get("path")]
                        if paths:
                            self._emit(self.style.dim("  ✎ %s\n" % ", ".join(paths)))
                elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                    tok = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
                    if tok:
                        self.result_usage["tokens"] = self.result_usage.get("tokens", 0) + tok
                elif kind in ("turn.failed", "error"):
                    err = event.get("error") or event.get("message") or "Codex reported an error"
                    if type(err) is dict:
                        err = err.get("message") or str(err)
                    self._emit(self.style.red("  ✗ %s\n" % err))
                return
            # Ignore benign Codex startup warnings on stderr.
            if stripped.startswith("WARNING:"):
                return
        self.assistant_texts.append(line)
        self._emit(line + "\n")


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
    turn_report: Optional[dict[str, Any]] = None,
) -> tuple[dict[str, Any], bool, int]:
    """Stream task output until settled. Returns (snapshot, detached_by_user, next_offset)."""
    snapshot = runtime.status(task_id)
    fixture = str((snapshot.get("config") or {}).get("fixture") or "agent")
    spinner = Spinner(style, out)
    renderer = _OutputRenderer(fixture, style, out, on_output=spinner.stop)
    offset = start_offset
    spinner.start("Thinking...")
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
        spinner.stop()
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
    finally:
        spinner.stop()
    renderer.finish()
    if turn_report is not None:
        turn_report["assistant_text"] = "\n".join(renderer.assistant_texts).strip()
        if renderer.result_usage:
            turn_report["usage"] = dict(renderer.result_usage)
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
    stream: bool = False,
) -> dict[str, Any]:
    engine = engine_info["engine"]
    if engine == "codex":
        cfg: dict[str, Any] = {
            "fixture": "codex",
            "task": prompt,
            "binary": engine_info["binary"],
            "timeout_seconds": timeout_seconds,
            "output_limit": 262144,
            "contract": contract,
        }
        if engine_info.get("model"):
            cfg["model"] = engine_info["model"]
        return codex_config(cfg)
    if engine == "claude":
        cfg = {
            "fixture": "claude",
            "task": prompt,
            "binary": engine_info["binary"],
            "timeout_seconds": timeout_seconds,
            "output_limit": 524288 if stream else 65536,
            "contract": contract,
        }
        if engine_info.get("model"):
            cfg["model"] = engine_info["model"]
        if stream:
            cfg["stream"] = True
        return claude_config(cfg)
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
    turn_report: Optional[dict[str, Any]] = None,
    conversational: bool = False,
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
        stream=(engine_info.get("engine") == "claude" and not detach),
    )
    receipt = runtime.store.submit(
        config,
        idempotency_key="ux-" + uuid.uuid4().hex[:12],
        workspace_request=workspace_request(str(repo)),
        sandbox_required=sandbox_required,
    )
    task_id = str(receipt["snapshot"]["task_id"])
    supervisor_proc = runtime.launch(task_id)

    check_note = " · check: %s" % Path(check_argv[0]).name if check_argv else ""
    retry_note = " · autofix (%d)" % max_retries if until_pass else ""
    out.write(
        style.dim("  ● %s [%s]%s%s\n" % (engine_info["label"], _short_id(task_id), check_note, retry_note))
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
    report = turn_report if turn_report is not None else {}

    for attempt in range(1, max_attempts + 1):
        snapshot, detached, stream_offset = _stream_until_settled(
            runtime,
            task_id,
            style=style,
            out=out,
            start_offset=stream_offset,
            turn_report=report,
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
        report["changed_files"] = list(changed)
        if not changed and not until_pass:
            if not conversational or not report.get("assistant_text"):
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
            check_spinner = Spinner(style, out)
            if style.enabled:
                check_spinner.start("Running checks (%d/%d)..." % (attempt, max_attempts))
            else:
                out.write(style.dim("Running checks (attempt %d/%d)...\n" % (attempt, max_attempts)))
                out.flush()
            try:
                candidate = verification.verify(runtime, task_id)
            finally:
                check_spinner.stop()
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
        if not conversational or not report.get("assistant_text"):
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


def _save_api_key_interactive(
    provider: str,
    *,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> dict[str, Any]:
    """Prompt securely for a provider API key and save it to the OS credential store."""
    out.write(style.dim("Paste your %s API key (stored securely, never printed):\n" % provider))
    out.flush()
    secret = read_secret_input("%s API key: " % provider.capitalize(), prompt_fn=prompt_fn)
    if not secret:
        raise UxError("Cancelled — no API key entered.")
    store = "file" if credential_root is not None else "auto"
    saved = credentials.add_key(provider, secret, store=store, root=credential_root)
    out.write(style.green("✓ Saved %s API key (%s).\n" % (provider, saved["id"])))
    out.flush()
    return saved


def _login_target(
    target: str,
    *,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> int:
    clean = target.strip().lower()
    if clean == "claude":
        found = claude_adapter.discover()
        if not found.get("available"):
            raise UxError("Claude Code CLI is not installed on PATH. Install Claude Code or add an Anthropic API key.")
        out.write(style.dim("Launching Claude Code sign-in...\n"))
        out.flush()
        completed = subprocess.run([str(found["path"]), "auth", "login"], check=False)
        if completed.returncode != 0:
            raise UxError("Claude Code login exited with status %d." % completed.returncode)
        out.write(style.green("✓ Claude Code sign-in finished.\n"))
        out.flush()
        return 0
    if clean == "codex":
        found = codex_adapter.discover()
        if not found.get("available"):
            raise UxError("Codex CLI is not installed on PATH. Install Codex or sign in with ChatGPT / OpenAI API key.")
        out.write(style.dim("Launching Codex CLI sign-in...\n"))
        out.flush()
        completed = subprocess.run([str(found["path"]), "login"], check=False)
        if completed.returncode != 0:
            raise UxError("Codex CLI login exited with status %d." % completed.returncode)
        out.write(style.green("✓ Codex CLI sign-in finished.\n"))
        out.flush()
        return 0
    if clean in ("chatgpt", "chatgpt_plan"):
        import webbrowser

        store = "file" if credential_root is not None else "auto"
        attempt = chatgpt_auth.begin_login(store=store, root=credential_root)
        opened = webbrowser.open(attempt["url"])
        if not opened:
            out.write("Open this URL in your browser to sign in:\n  %s\n" % attempt["url"])
        else:
            out.write(style.dim("Opened browser for ChatGPT sign-in. Waiting for callback...\n"))
        out.flush()
        profile = chatgpt_auth.finish_login(attempt, root=credential_root)
        out.write(style.green("✓ Signed in with ChatGPT plan (%s).\n" % profile["id"]))
        out.flush()
        return 0
    if clean in ("anthropic", "openai", "gemini", "openrouter"):
        _save_api_key_interactive(
            clean, style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
        )
        return 0
    if clean in ("ollama", "mlx", "local"):
        default_url = providers.MLX_BASE_URL if clean == "mlx" else providers.OLLAMA_BASE_URL
        try:
            entered = prompt_fn("Local server URL [%s]: " % default_url).strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        url = entered or default_url
        cred = credentials.ensure_local_profile(base_url=url, root=credential_root)
        out.write(style.green("✓ Connected local endpoint %s (%s).\n" % (url, cred["id"])))
        out.flush()
        return 0
    raise UxError(
        "Unknown provider %r. Choose claude, codex, chatgpt, anthropic, openai, gemini, openrouter, ollama, or mlx."
        % target
    )


def cmd_login(
    engine_info: Optional[dict[str, Any]],
    style: _Style,
    out: TextIO,
    *,
    target: Optional[str] = None,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> int:
    """Interactive sign-in and API key manager for all supported providers."""
    if target:
        return _login_target(
            target, style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
        )

    codex = codex_adapter.discover()
    claude = claude_adapter.discover()
    try:
        creds = credentials.status(root=credential_root)
    except Exception:
        creds = {"profiles": []}
    ready_modes = {
        (p.get("provider"), p.get("mode"))
        for p in creds.get("profiles") or []
        if p.get("available")
    }

    options: list[MenuOption] = [
        MenuOption(
            id="claude",
            label="Claude Code",
            detail="Anthropic subscription OAuth",
            badge="installed (%s)" % claude["version"] if claude.get("available") else "not installed",
            badge_tone="green" if claude.get("available") else "dim",
            group="Subscription CLIs",
        ),
        MenuOption(
            id="codex",
            label="Codex CLI",
            detail="OpenAI / ChatGPT CLI sign-in",
            badge="installed (%s)" % codex["version"] if codex.get("available") else "not installed",
            badge_tone="green" if codex.get("available") else "dim",
            group="Subscription CLIs",
        ),
        MenuOption(
            id="chatgpt",
            label="ChatGPT Plan",
            detail="Browser sign-in for OpenAI models",
            badge="✓ connected" if ("openai", "chatgpt_plan") in ready_modes else "browser OAuth",
            badge_tone="green" if ("openai", "chatgpt_plan") in ready_modes else "dim",
            group="Subscription CLIs",
        ),
    ]
    for prov, label, desc in (
        ("anthropic", "Anthropic API Key", "Claude models via API"),
        ("openai", "OpenAI API Key", "GPT / o-series via API"),
        ("gemini", "Gemini API Key", "Gemini 2.5 Pro & Flash"),
        ("openrouter", "OpenRouter API Key", "Any model via openrouter/..."),
    ):
        has_key = (prov, "api_key") in ready_modes
        options.append(
            MenuOption(
                id=prov,
                label=label,
                detail=desc,
                badge="✓ key saved" if has_key else "add key",
                badge_tone="green" if has_key else "dim",
                group="API Keys (saved in Keychain)",
            )
        )
    options.append(
        MenuOption(
            id="ollama",
            label="Local Ollama / MLX",
            detail="Free local models (no API key)",
            badge="✓ configured" if ("ollama", "local") in ready_modes else "local server",
            badge_tone="cyan" if ("ollama", "local") in ready_modes else "dim",
            group="Local Models",
        )
    )

    default_id = engine_info.get("engine") if engine_info and engine_info.get("engine") in ("claude", "codex") else "claude"
    chosen = choose_option(
        "Sign in or connect a provider",
        options,
        subtitle="Credentials are stored securely in your OS Keychain.",
        default_id=default_id,
        style=style,
        out=out,
        prompt_fn=prompt_fn,
    )
    if chosen is None:
        return 0
    return _login_target(
        chosen.id, style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
    )


def cmd_logout(
    style: _Style,
    out: TextIO,
    *,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> int:
    """Interactively disconnect a saved credential profile."""
    try:
        creds = credentials.status(root=credential_root)
    except Exception:
        creds = {"profiles": []}
    profiles = creds.get("profiles") or []
    if not profiles:
        out.write(style.dim("No saved Maxcode credentials to remove.\n"))
        out.flush()
        return 0
    options = [
        MenuOption(
            id=str(p["id"]),
            label="%s (%s)" % (p["provider"], p["mode"]),
            detail=p.get("label") or p["id"],
            badge="✓ active" if p.get("available") else "unavailable",
            badge_tone="green" if p.get("available") else "yellow",
            meta={"mode": p.get("mode")},
        )
        for p in profiles
    ]
    chosen = choose_option(
        "Remove a saved credential",
        options,
        style=style,
        out=out,
        prompt_fn=prompt_fn,
    )
    if chosen is None:
        return 0
    if chosen.meta.get("mode") == "chatgpt_plan":
        chatgpt_auth.logout(chosen.id, root=credential_root)
    else:
        credentials.remove(chosen.id, root=credential_root)
    out.write(style.green("✓ Removed %s.\n" % chosen.label))
    out.flush()
    return 0


def _collect_ready_providers(credential_root: Optional[Path] = None) -> set[str]:
    try:
        creds = credentials.status(root=credential_root)
    except Exception:
        return set()
    return {
        str(p["provider"])
        for p in creds.get("profiles") or []
        if p.get("available") and p.get("mode") in ("api_key", "chatgpt_plan", "local")
    }


def _switch_to_model_spec(
    spec: str,
    *,
    current_engine: Optional[dict[str, Any]],
    base_url: Optional[str],
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Switch to a named model/provider, offering inline API key entry if missing."""
    clean = spec.strip()
    target_engine = "auto"
    target_model: Optional[str] = clean

    if clean in ("claude", "claude:default"):
        target_engine, target_model = "claude", None
    elif clean.startswith("claude:"):
        target_engine, target_model = "claude", clean.split(":", 1)[1].strip() or None
    elif clean in ("codex", "codex:default"):
        target_engine, target_model = "codex", None
    elif clean.startswith("codex:"):
        target_engine, target_model = "codex", clean.split(":", 1)[1].strip() or None
    elif clean in CLAUDE_MODEL_ALIASES and current_engine and current_engine.get("engine") == "claude":
        target_engine = "claude"
        target_model = None if clean == "default" else clean
    elif current_engine and current_engine.get("engine") == "codex" and not any(
        clean.startswith(p) for p in ("openai/", "anthropic/", "gemini/", "openrouter/", "ollama/", "mlx/")
    ) and clean not in providers.PROFILES:
        target_engine = "codex"
        target_model = None if clean == "default" else clean
    else:
        target_engine = "agent"
        target_model = clean

    try:
        resolved = resolve_engine(
            target_engine,
            credential_root=credential_root,
            model=target_model,
            base_url=base_url,
        )
    except UxError:
        # If it's a known cloud model missing credentials, offer seamless inline key entry.
        if target_engine == "agent" and target_model:
            try:
                prof = providers.profile(target_model)
            except NotFound:
                raise
            prov = str(prof["provider"])
            if prov in ("anthropic", "openai", "gemini", "openrouter"):
                out.write(style.yellow("No %s credentials saved yet.\n" % prov))
                out.flush()
                _save_api_key_interactive(
                    prov, style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
                )
                resolved = resolve_engine(
                    "agent",
                    credential_root=credential_root,
                    model=target_model,
                    base_url=base_url,
                )
            else:
                raise
        else:
            raise

    if persist:
        update_preferences(
            credential_root,
            onboarded=True,
            engine=resolved["engine"],
            model=resolved.get("model"),
            base_url=base_url,
        )
    return resolved


def cmd_model_picker(
    current_engine: Optional[dict[str, Any]],
    *,
    arg: Optional[str] = None,
    base_url: Optional[str] = None,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Interactive provider & model selector (saves selection as default)."""
    if arg:
        resolved = _switch_to_model_spec(
            arg,
            current_engine=current_engine,
            base_url=base_url,
            style=style,
            out=out,
            prompt_fn=prompt_fn,
            credential_root=credential_root,
            persist=True,
        )
        out.write(style.green("✓ Switched to %s (saved as default).\n" % resolved["label"]))
        out.flush()
        return resolved

    claude = claude_adapter.discover()
    codex = codex_adapter.discover()
    ready = _collect_ready_providers(credential_root)
    ollama = providers.discover_local_models(timeout=0.4)
    mlx = providers.discover_local_models(providers.MLX_BASE_URL, timeout=0.3)

    active_eng = current_engine.get("engine") if current_engine else None
    active_mod = current_engine.get("model") if current_engine else None

    def _active_id() -> Optional[str]:
        if active_eng == "claude":
            return "claude:" + (active_mod or "default")
        if active_eng == "codex":
            return "codex:" + (active_mod or "default")
        if active_eng == "agent" and active_mod:
            return active_mod
        return None

    cur_id = _active_id()
    options: list[MenuOption] = []

    if claude.get("available"):
        for alias, desc in (
            ("default", "Claude Code default model"),
            ("sonnet", "Fast & balanced"),
            ("opus", "Deep reasoning"),
            ("haiku", "Quick & lightweight"),
        ):
            opt_id = "claude:" + alias
            is_cur = opt_id == cur_id
            options.append(
                MenuOption(
                    id=opt_id,
                    label="Claude Code · %s" % alias,
                    detail=desc,
                    badge="● active" if is_cur else "✓ ready",
                    badge_tone="cyan" if is_cur else "green",
                    group="Claude Code (v%s)" % (claude.get("version") or "installed"),
                )
            )

    if codex.get("available") and codex.get("compatible"):
        opt_id = "codex:default"
        is_cur = opt_id == cur_id
        options.append(
            MenuOption(
                id=opt_id,
                label="Codex CLI · %s" % codex_adapter.MODEL,
                detail="Codex workspace-write sandbox",
                badge="● active" if is_cur else "✓ ready",
                badge_tone="cyan" if is_cur else "green",
                group="Codex CLI (v%s)" % codex["version"],
            )
        )

    cloud_choices = (
        ("anthropic/claude-sonnet-4-6", "anthropic", "Anthropic Claude Sonnet 4.6"),
        ("openai/gpt-5.4", "openai", "OpenAI GPT-5.4"),
        ("gpt-6.1-sol", "openai", "OpenAI GPT-6.1 Sol"),
        ("gemini-2.5-pro", "gemini", "Google Gemini 2.5 Pro"),
        ("gemini-2.5-flash", "gemini", "Google Gemini 2.5 Flash"),
        ("claude-haiku-5-5", "anthropic", "Anthropic Claude Haiku 5.5"),
        ("openrouter-auto", "openrouter", "OpenRouter Auto"),
    )
    for mid, prov, desc in cloud_choices:
        is_cur = mid == cur_id
        is_ready = prov in ready
        options.append(
            MenuOption(
                id=mid,
                label=mid,
                detail=desc,
                badge="● active" if is_cur else ("✓ ready" if is_ready else "○ add key"),
                badge_tone="cyan" if is_cur else ("green" if is_ready else "dim"),
                group="Cloud API Models (Maxcode Agent)",
            )
        )

    for name in ollama.get("models") or []:
        mid = "ollama/" + name
        is_cur = mid == cur_id
        options.append(
            MenuOption(
                id=mid,
                label=mid,
                detail="Local Ollama",
                badge="● active" if is_cur else "free · local",
                badge_tone="cyan",
                group="Local Models",
            )
        )
    for name in mlx.get("models") or []:
        mid = "mlx/" + name
        is_cur = mid == cur_id
        options.append(
            MenuOption(
                id=mid,
                label=mid,
                detail="Apple Silicon MLX",
                badge="● active" if is_cur else "free · local",
                badge_tone="cyan",
                group="Local Models",
            )
        )

    options.append(
        MenuOption(
            id="__custom__",
            label="Enter custom model ID...",
            detail="openrouter/..., ollama/..., mlx/..., anthropic/..., openai/..., claude:..., codex:...",
            group="Other",
        )
    )

    chosen = choose_option(
        "Select model & provider",
        options,
        subtitle="Selection is saved as your default across sessions.",
        default_id=cur_id,
        style=style,
        out=out,
        prompt_fn=prompt_fn,
    )
    if chosen is None:
        return None
    spec = chosen.id
    if spec == "__custom__":
        try:
            spec = prompt_fn("Model ID (e.g. openrouter/anthropic/claude-sonnet-4, ollama/qwen2.5-coder:14b): ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not spec:
            return None
    resolved = _switch_to_model_spec(
        spec,
        current_engine=current_engine,
        base_url=base_url,
        style=style,
        out=out,
        prompt_fn=prompt_fn,
        credential_root=credential_root,
        persist=True,
    )
    out.write(style.green("✓ Switched to %s (saved as default).\n" % resolved["label"]))
    out.flush()
    return resolved


def cmd_mode_picker(
    current_mode: str,
    *,
    arg: Optional[str] = None,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> str:
    """Switch how Maxcode applies verified edits (persisted in preferences)."""
    aliases = {
        "ask": "ask",
        "safe": "ask",
        "review": "ask",
        "auto": "auto",
        "auto-apply": "auto",
        "yes": "auto",
        "pr": "pr",
        "auto-pr": "pr",
        "worktree": "worktree",
        "no-apply": "worktree",
    }
    if arg:
        mapped = aliases.get(arg.strip().lower())
        if mapped is None:
            raise UxError("Unknown mode %r. Choose ask, auto, pr, or worktree." % arg)
        update_preferences(credential_root, apply_mode=mapped)
        out.write(style.green("✓ Edit mode set to %s (saved as default).\n" % APPLY_MODE_LABELS[mapped]))
        out.flush()
        return mapped

    options = [
        MenuOption(
            id="ask",
            label="Safe review (Recommended)",
            detail="Run tests in worktree, then confirm [y/d/p/n] before touching your repo",
            badge="● active" if current_mode == "ask" else "",
            badge_tone="cyan",
        ),
        MenuOption(
            id="auto",
            label="Auto-apply",
            detail="Apply edits automatically as soon as tests pass",
            badge="● active" if current_mode == "auto" else "",
            badge_tone="cyan",
        ),
        MenuOption(
            id="pr",
            label="Auto-PR",
            detail="Open a verified GitHub PR automatically when tests pass",
            badge="● active" if current_mode == "pr" else "",
            badge_tone="cyan",
        ),
        MenuOption(
            id="worktree",
            label="Worktree only",
            detail="Keep changes isolated in the worktree until you run /apply or /pr",
            badge="● active" if current_mode == "worktree" else "",
            badge_tone="cyan",
        ),
    ]
    chosen = choose_option(
        "Choose how Maxcode applies edits",
        options,
        subtitle="Changes always run in an isolated Git worktree first.",
        default_id=current_mode,
        style=style,
        out=out,
        prompt_fn=prompt_fn,
    )
    if chosen is None:
        return current_mode
    update_preferences(credential_root, apply_mode=chosen.id)
    out.write(style.green("✓ Edit mode set to %s (saved as default).\n" % APPLY_MODE_LABELS[chosen.id]))
    out.flush()
    return chosen.id


def run_onboarding(
    *,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Guided first-run setup modeled on Claude Code & Codex CLI."""
    out.write("\n" + render_box(
        "Welcome to Maxcode v%s" % VERSION,
        [
            "Safe local coding assistant — every edit runs in an isolated",
            "Git worktree and is verified before touching your files.",
            "",
            style.dim("Let's pick your default AI provider and edit workflow (takes 10s)."),
        ],
        style,
    ) + "\n")
    out.flush()

    claude = claude_adapter.discover()
    codex = codex_adapter.discover()
    ready = _collect_ready_providers(credential_root)
    ollama = providers.discover_local_models(timeout=0.4)
    mlx = providers.discover_local_models(providers.MLX_BASE_URL, timeout=0.3)

    options: list[MenuOption] = []
    if claude.get("available"):
        options.append(
            MenuOption(
                id="claude:default",
                label="Claude Code",
                detail="Use your installed Claude Code CLI (v%s)" % (claude.get("version") or "installed"),
                badge="✓ ready",
                badge_tone="green",
                group="Ready on this machine",
            )
        )
    if codex.get("available") and codex.get("compatible"):
        options.append(
            MenuOption(
                id="codex:default",
                label="Codex CLI",
                detail="Use your installed Codex CLI (v%s)" % codex["version"],
                badge="✓ ready",
                badge_tone="green",
                group="Ready on this machine",
            )
        )
    for mid, prov, label in (
        ("anthropic/claude-sonnet-4-6", "anthropic", "Anthropic API (Claude Sonnet 4.6)"),
        ("gpt-6.1-sol", "openai", "OpenAI (GPT-6.1 Sol)"),
        ("gemini-2.5-pro", "gemini", "Google Gemini (2.5 Pro)"),
        ("openrouter-auto", "openrouter", "OpenRouter Auto"),
    ):
        if prov in ready:
            options.append(
                MenuOption(
                    id=mid,
                    label=label,
                    detail="Maxcode built-in agent",
                    badge="✓ ready",
                    badge_tone="green",
                    group="Ready on this machine",
                )
            )
    for name in (ollama.get("models") or [])[:3]:
        options.append(
            MenuOption(
                id="ollama/" + name,
                label="ollama/%s" % name,
                detail="Local Ollama",
                badge="free · local",
                badge_tone="cyan",
                group="Ready on this machine",
            )
        )
    for name in (mlx.get("models") or [])[:3]:
        options.append(
            MenuOption(
                id="mlx/" + name,
                label="mlx/%s" % name,
                detail="Apple Silicon MLX",
                badge="free · local",
                badge_tone="cyan",
                group="Ready on this machine",
            )
        )

    for prov, label, default_mid in (
        ("anthropic", "Add Anthropic API key", "anthropic/claude-sonnet-4-6"),
        ("openai", "Add OpenAI API key", "openai/gpt-5.4"),
        ("gemini", "Add Gemini API key", "gemini-2.5-pro"),
        ("openrouter", "Add OpenRouter API key", "openrouter-auto"),
    ):
        if prov not in ready:
            options.append(
                MenuOption(
                    id="setup:" + prov + ":" + default_mid,
                    label=label,
                    detail="Stored securely in Keychain",
                    badge="API key",
                    badge_tone="dim",
                    group="Connect a new provider",
                )
            )
    options.append(
        MenuOption(
            id="setup:ollama",
            label="Connect local Ollama / MLX server",
            detail="Run models locally with zero API cost",
            badge="local",
            badge_tone="dim",
            group="Connect a new provider",
        )
    )

    chosen = choose_option(
        "Step 1 of 2 — Choose your default AI provider",
        options,
        subtitle="You can switch anytime with `/model`.",
        style=style,
        out=out,
        prompt_fn=prompt_fn,
        allow_cancel=False,
    )
    if chosen is None:
        raise UxError("Setup cancelled. Run `maxcode setup` anytime.")

    engine_info: dict[str, Any]
    if chosen.id.startswith("setup:ollama"):
        _login_target("ollama", style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root)
        try:
            model_name = prompt_fn("Local model name (e.g. ollama/qwen2.5-coder:14b): ").strip()
        except (EOFError, KeyboardInterrupt):
            model_name = ""
        if not model_name:
            raise UxError("No local model name entered. Run `maxcode setup` again when ready.")
        if not model_name.startswith(("ollama/", "mlx/")):
            model_name = "ollama/" + model_name
        engine_info = _switch_to_model_spec(
            model_name,
            current_engine=None,
            base_url=None,
            style=style,
            out=out,
            prompt_fn=prompt_fn,
            credential_root=credential_root,
            persist=True,
        )
    elif chosen.id.startswith("setup:"):
        _, prov, default_mid = chosen.id.split(":", 2)
        _save_api_key_interactive(
            prov, style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
        )
        engine_info = _switch_to_model_spec(
            default_mid,
            current_engine=None,
            base_url=None,
            style=style,
            out=out,
            prompt_fn=prompt_fn,
            credential_root=credential_root,
            persist=True,
        )
    else:
        engine_info = _switch_to_model_spec(
            chosen.id,
            current_engine=None,
            base_url=None,
            style=style,
            out=out,
            prompt_fn=prompt_fn,
            credential_root=credential_root,
            persist=True,
        )

    out.write("\n")
    prefs = load_preferences(credential_root)
    mode = cmd_mode_picker(
        prefs["apply_mode"],
        style=style,
        out=out,
        prompt_fn=prompt_fn,
        credential_root=credential_root,
    )
    prefs = update_preferences(
        credential_root,
        onboarded=True,
        engine=engine_info["engine"],
        model=engine_info.get("model"),
        apply_mode=mode,
    )
    out.write(style.green("\n✓ Setup complete! Saved preferences for future sessions.\n"))
    out.flush()
    return engine_info, prefs


def cmd_doctor(style: _Style, out: TextIO, *, credential_root: Optional[Path] = None) -> int:
    sb = sandbox_capability()
    codex = codex_adapter.discover()
    claude = claude_adapter.discover()
    xc = xcode_capability()
    prefs = load_preferences(credential_root)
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
        out.write("  %s Saved credentials: none (run `maxcode login`)\n" % style.dim("○"))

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

    if prefs.get("onboarded"):
        default_desc = prefs["engine"] + ((" · " + prefs["model"]) if prefs.get("model") else "")
        out.write("  %s Saved defaults: %s | mode: %s\n" % (
            style.cyan("●"), default_desc, APPLY_MODE_LABELS.get(prefs["apply_mode"], prefs["apply_mode"])
        ))
    out.flush()
    return 0


def cmd_models(style: _Style, out: TextIO, *, credential_root: Optional[Path] = None) -> int:
    ready_providers = _collect_ready_providers(credential_root)
    claude = claude_adapter.discover()
    codex = codex_adapter.discover()

    if claude.get("available") or codex.get("available"):
        out.write(style.bold("Subscription CLIs\n"))
        if claude.get("available"):
            out.write("  %-22s  %-10s  %s\n" % (
                style.bold("claude:sonnet|opus"), "claude",
                style.green("✓ ready (%s)" % (claude.get("version") or "installed")),
            ))
        if codex.get("available"):
            badge = (
                style.green("✓ ready (%s)" % codex["version"])
                if codex.get("compatible")
                else style.yellow("! %s (needs %s)" % (codex.get("version"), codex_adapter.TESTED_VERSION))
            )
            out.write("  %-22s  %-10s  %s\n" % (style.bold("codex:default"), "codex", badge))
        out.write("\n")

    out.write(style.bold("Cloud models\n"))
    for model_id, prof in providers.PROFILES.items():
        prov = prof["provider"]
        if prov in ready_providers:
            badge = style.green("✓ ready")
        else:
            badge = style.dim("○ run `maxcode login %s`" % prov)
        out.write("  %-22s  %-10s  %s\n" % (style.bold(model_id), prov, badge))

    out.write("\n" + style.bold("Open prefixes (use with `/model` or `--model`)\n"))
    for prefix, prov, note in (
        ("anthropic/<id>", "anthropic", "any Anthropic model"),
        ("openai/<id>", "openai", "any OpenAI model"),
        ("gemini/<id>", "gemini", "any Gemini model"),
        ("openrouter/<id>", "openrouter", "any OpenRouter model"),
    ):
        badge = style.green("✓ ready") if prov in ready_providers else style.dim("○ run `maxcode login %s`" % prov)
        out.write("  %-22s  %-10s  %s\n" % (style.bold(prefix), prov, badge))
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


def cmd_init(repo: Path, style: _Style, out: TextIO, *, guidance_arg: Optional[str] = None) -> int:
    """Initialize maxcode.json and adopt project guidance (AGENTS.md / CLAUDE.md)."""
    guidance: list[str] = []
    if guidance_arg:
        guidance.append(guidance_arg)
    else:
        for candidate in ("AGENTS.md", "CLAUDE.md"):
            if (repo / candidate).is_file():
                guidance.append(candidate)
    report = project_init.init(repo, guidance=guidance)
    if report["state"] == "created":
        out.write(style.green("✓ Created %s" % Path(report["config"]).name))
    else:
        out.write(style.green("✓ Updated %s" % Path(report["config"]).name))
    if report["guidance_adopted"]:
        names = ", ".join(g["path"] for g in report["guidance_adopted"])
        out.write(" (adopted guidance: %s)" % names)
    out.write("\n")
    out.flush()
    return 0


def _git_working_diff(repo: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), "diff", "HEAD"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        completed = subprocess.run(
            ["git", "-C", str(repo), "diff"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
        )
    return completed.stdout


def cmd_resume_picker(
    runtime: Runtime,
    *,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> Optional[str]:
    """Interactively pick a recent task and choose an action (diff/apply/pr/status/attach)."""
    tasks = runtime.store.list_tasks(limit=15)
    if not tasks:
        out.write(style.dim("No recent tasks yet.\n"))
        out.flush()
        return None
    options: list[MenuOption] = []
    for item in tasks:
        tid = str(item["task_id"])
        prompt = _task_prompt_text(item).replace("\n", " ").strip()
        if len(prompt) > 54:
            prompt = prompt[:51] + "..."
        run_state = item.get("run_state") or "unknown"
        task_state = item.get("task_state") or run_state
        badge = "✓ accepted" if task_state == "completed" else (
            "✓ verified" if item.get("verification_state") == "passed" else run_state
        )
        tone = "green" if task_state == "completed" or item.get("verification_state") == "passed" else (
            "yellow" if run_state in ("running", "starting", "queued") else "dim"
        )
        options.append(
            MenuOption(
                id=tid,
                label=_short_id(tid),
                detail=prompt,
                badge=badge,
                badge_tone=tone,
            )
        )
    chosen = choose_option(
        "Recent tasks",
        options,
        subtitle="Select a task to inspect, apply, or open a PR.",
        style=style,
        out=out,
        prompt_fn=prompt_fn,
    )
    if chosen is None:
        return None
    tid = chosen.id
    snap = runtime.status(tid)
    actions = [
        MenuOption(id="diff", label="Show diff", detail="View colorized changes"),
        MenuOption(id="status", label="Show status", detail="Inspect task state and details"),
    ]
    if snap["run_state"] == "finished":
        actions.append(MenuOption(id="apply", label="Apply to repo", detail="Verify and apply changes"))
        actions.append(MenuOption(id="pr", label="Open GitHub PR", detail="Create a verified PR"))
    elif snap["run_state"] in ("running", "starting", "queued"):
        actions.append(MenuOption(id="attach", label="Attach", detail="Stream live task output"))
        actions.append(MenuOption(id="cancel", label="Cancel", detail="Stop running task"))
    action = choose_option(
        "Action for task %s" % _short_id(tid),
        actions,
        style=style,
        out=out,
        prompt_fn=prompt_fn,
    )
    if action is None:
        return tid
    if action.id == "diff":
        cmd_diff(runtime, tid, style, out)
    elif action.id == "status":
        cmd_status(runtime, tid, style, out)
    elif action.id == "apply":
        apply_task(runtime, tid, style=style, out=out, credential_root=credential_root)
    elif action.id == "pr":
        pr_task(runtime, tid, style=style, out=out, credential_root=credential_root)
    elif action.id == "attach":
        _stream_until_settled(runtime, tid, style=style, out=out)
    elif action.id == "cancel":
        cmd_cancel(runtime, tid, style, out)
    return tid


_AT_FILE_RE = re.compile(r"(?<!\S)@([A-Za-z0-9_./-]+)")


def _expand_at_files(prompt: str, repo: Path) -> str:
    """Resolve `@path` references inside `repo` and append clean file context."""
    matches = _AT_FILE_RE.findall(prompt)
    if not matches:
        return prompt
    repo_resolved = repo.resolve()
    attached: list[str] = []
    seen: set[str] = set()
    for rel in matches:
        clean = rel.rstrip(".,:;!?)\"'")
        if not clean or clean in seen:
            continue
        seen.add(clean)
        candidate = (repo_resolved / clean).resolve()
        try:
            candidate.relative_to(repo_resolved)
        except ValueError:
            continue
        if not candidate.is_file():
            continue
        try:
            content = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        excerpt = content[:4000]
        if len(content) > 4000:
            excerpt += "\n... (truncated)"
        attached.append("File `%s`:\n```\n%s\n```" % (clean, excerpt))
        if len(attached) >= 4:
            break
    if not attached:
        return prompt
    return prompt + "\n\nReferenced files:\n\n" + "\n\n".join(attached)


def _compose_repl_prompt(
    line: str,
    *,
    history: Sequence[dict[str, Any]],
    compacted_summary: str,
    repo: Path,
) -> str:
    """Attach `@file` references and recent conversation context within task length bounds."""
    body = _expand_at_files(line, repo)
    if not history and not compacted_summary:
        return body[:16000]
    ctx_parts: list[str] = []
    if compacted_summary:
        ctx_parts.append("Earlier session summary:\n" + compacted_summary)
    for turn in history[-4:]:
        u = str(turn.get("user") or "").strip()[:400]
        a = str(turn.get("assistant") or "").strip()[:500]
        files = turn.get("files") or []
        entry = "User: %s" % u
        if files:
            entry += "\nFiles changed: %s" % ", ".join(files[:10])
        if a:
            entry += "\nAssistant: %s" % a
        ctx_parts.append(entry)
    context_block = (
        "Conversation context from earlier turns in this session:\n"
        + "\n---\n".join(ctx_parts)
        + "\n\nCurrent request:\n"
    )
    budget = 16000 - len(body)
    if budget < 200:
        return body[:16000]
    return context_block[:budget] + body


def _compact_history(history: Sequence[dict[str, Any]], prior_summary: str) -> str:
    lines: list[str] = []
    if prior_summary:
        lines.append(prior_summary.strip())
    for idx, turn in enumerate(history, 1):
        u = str(turn.get("user") or "").replace("\n", " ").strip()[:160]
        files = turn.get("files") or []
        a = str(turn.get("assistant") or "").replace("\n", " ").strip()[:180]
        note = "- Turn %d: %s" % (idx, u)
        if files:
            note += " [edited: %s]" % ", ".join(files[:6])
        if a:
            note += " -> %s" % a
        lines.append(note)
    return "\n".join(lines)[-2400:]


def _print_repl_help(style: _Style, out: TextIO) -> None:
    sections = (
        ("Conversation", (
            ("/clear, /new", "Start a fresh conversation thread"),
            ("/compact", "Condense conversation history to save context"),
            ("/review [id]", "AI code review of latest task or repo diff"),
            ("/resume", "Pick a recent task to diff, apply, or open a PR"),
        )),
        ("Models & Auth", (
            ("/model [id]", "Interactive model & provider picker (saved as default)"),
            ("/models", "List ready cloud and local Ollama/MLX models"),
            ("/login [provider]", "Sign in to Claude/Codex/ChatGPT or add an API key"),
            ("/logout", "Remove a saved credential"),
            ("/engine [name]", "Switch engine directly (auto, claude, codex, agent)"),
        )),
        ("Workflow & Safety", (
            ("/mode [mode]", "Switch edit mode (ask, auto, pr, worktree)"),
            ("/check [cmd|auto|off]", "Set or disable automatic test verification"),
            ("/autofix [on|off|N]", "Toggle retry-until-tests-pass loop"),
            ("/sandbox [on|off]", "Toggle outer OS sandbox"),
            ("/init [file]", "Initialize project config and adopt AGENTS.md / CLAUDE.md"),
        )),
        ("Tasks & Git", (
            ("/diff [id]", "Show colorized diff (task or working tree)"),
            ("/apply [id]", "Verify and apply task changes to your repo"),
            ("/pr [id]", "Open a GitHub PR with verified test proof"),
            ("/parallel a ;; b", "Run tasks concurrently in isolated worktrees"),
            ("/tasks", "List recent tasks"),
            ("/status [id]", "Session status card (or details for task ID)"),
            ("/cost", "Session token usage and estimated cost"),
            ("/attach / /cancel [id]", "Reconnect to or stop a background task"),
        )),
        ("System", (
            ("/ui", "Open full-screen live Terminal UI dashboard"),
            ("/mcp", "Inspect configured MCP servers & tools"),
            ("/doctor", "Check sandbox, CLIs, models, and credentials"),
            ("/setup", "Re-run guided first-time setup"),
            ("/update", "Update Maxcode to the latest release"),
            ("/quit, /exit", "Exit Maxcode"),
        )),
    )
    for heading, items in sections:
        out.write(style.bold(heading) + "\n")
        for cmd_label, desc in items:
            out.write("  " + style.cyan("%-22s" % cmd_label) + " " + style.dim(desc) + "\n")
    out.write(style.dim("\nTip: use Tab to autocomplete /commands and @file paths.\n"))
    out.flush()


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
        "  maxcode model [ID]           Pick and save your default model & provider\n"
        "  maxcode login [PROVIDER]     Sign in (Claude, Codex, ChatGPT, API keys, Ollama)\n"
        "  maxcode logout               Remove a saved credential\n"
        "  maxcode setup                Run the guided first-time setup wizard\n"
        "  maxcode ui                   Open the live Terminal UI dashboard\n"
        "  maxcode init [FILE]          Initialize maxcode.json and adopt project guidance\n"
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
        "  --model ID                         Model (sonnet, gemini-2.5-pro, openrouter/..., ollama/...)\n"
        "  --engine auto|codex|claude|agent   Pick which AI engine to use\n"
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
    apply_mode: str = "ask",
    explicit_engine: bool = False,
    explicit_model: bool = False,
    style: _Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
) -> int:
    """Interactive REPL modeled on Claude Code and Codex CLI."""
    setup_readline_completion(REPL_COMMANDS, repo)
    prefs = load_preferences(credential_root)

    is_real_tty = (
        prompt_fn is input
        and style.enabled
        and getattr(sys.stdin, "isatty", lambda: False)()
    )

    engine_info: Optional[dict[str, Any]] = None
    if is_real_tty and not prefs.get("onboarded") and not explicit_engine and not explicit_model:
        engine_info, prefs = run_onboarding(
            style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
        )
        apply_mode = prefs["apply_mode"]
    else:
        try:
            engine_info = resolve_engine(
                engine_pref, credential_root=credential_root, model=model, base_url=base_url
            )
        except UxError:
            if not explicit_engine and not explicit_model:
                # Saved engine might be unavailable; try auto before launching onboarding.
                try:
                    engine_info = resolve_engine("auto", credential_root=credential_root, base_url=base_url)
                except UxError:
                    engine_info, prefs = run_onboarding(
                        style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
                    )
                    apply_mode = prefs["apply_mode"]
            else:
                raise

    assert engine_info is not None
    fallback_info = (
        resolve_engine("agent", credential_root=credential_root, model=fallback_model, base_url=base_url)
        if fallback_model
        else None
    )
    active_check = list(check_argv) if check_argv else None
    autofix_enabled = until_pass
    autofix_retries = max_retries
    active_mode = apply_mode if apply_mode in APPLY_MODES else "ask"
    active_sandbox = sandbox_required
    last_task_id: Optional[str] = None
    conversation: list[dict[str, Any]] = []
    compacted_summary = ""
    session_tokens = 0
    session_cost_usd = 0.0
    branch = detect_git_branch(repo)

    out.write(render_welcome_card(
        version=VERSION,
        model_label=engine_info["label"],
        repo=repo,
        branch=branch,
        apply_mode=active_mode,
        check_argv=active_check,
        autofix_enabled=autofix_enabled,
        autofix_retries=autofix_retries,
        sandbox_required=active_sandbox,
        style=style,
    ))
    out.flush()

    while True:
        try:
            line = prompt_fn(style.cyan("❯ ")).strip()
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
        if line in ("/", "/help", "help"):
            _print_repl_help(style, out)
            continue
        try:
            if line.startswith("/"):
                parts = line.split(None, 1)
                cmd = parts[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else None
                if cmd in ("/clear", "/new"):
                    conversation.clear()
                    compacted_summary = ""
                    out.write(style.green("✓ Conversation cleared.\n"))
                elif cmd == "/compact":
                    if not conversation:
                        out.write(style.dim("Nothing to compact yet.\n"))
                    else:
                        count = len(conversation)
                        compacted_summary = _compact_history(conversation, compacted_summary)
                        conversation.clear()
                        out.write(style.green("✓ Compacted %d turn(s) into a concise session summary.\n" % count))
                elif cmd in ("/tasks", "/list"):
                    cmd_tasks(runtime, style, out)
                elif cmd == "/resume":
                    picked = cmd_resume_picker(
                        runtime, style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
                    )
                    if picked:
                        last_task_id = picked
                elif cmd in ("/ui", "/tui"):
                    launch_tui(
                        runtime,
                        repo=repo,
                        engine_info=engine_info,
                        check_argv=active_check,
                        sandbox_required=active_sandbox,
                        enable_mcp=enable_mcp,
                        credential_root=credential_root,
                        out=out,
                    )
                elif cmd == "/doctor":
                    cmd_doctor(style, out, credential_root=credential_root)
                elif cmd in ("/setup", "/onboarding"):
                    engine_info, prefs = run_onboarding(
                        style=style, out=out, prompt_fn=prompt_fn, credential_root=credential_root
                    )
                    active_mode = prefs["apply_mode"]
                elif cmd == "/login":
                    cmd_login(
                        engine_info,
                        style,
                        out,
                        target=arg,
                        prompt_fn=prompt_fn,
                        credential_root=credential_root,
                    )
                elif cmd == "/logout":
                    cmd_logout(style, out, prompt_fn=prompt_fn, credential_root=credential_root)
                elif cmd == "/models":
                    cmd_models(style, out, credential_root=credential_root)
                elif cmd == "/mcp":
                    cmd_mcp(style, out, repo=repo, config_root=credential_root)
                elif cmd == "/model":
                    switched = cmd_model_picker(
                        engine_info,
                        arg=arg,
                        base_url=base_url,
                        style=style,
                        out=out,
                        prompt_fn=prompt_fn,
                        credential_root=credential_root,
                    )
                    if switched is not None:
                        engine_info = switched
                elif cmd == "/mode":
                    active_mode = cmd_mode_picker(
                        active_mode,
                        arg=arg,
                        style=style,
                        out=out,
                        prompt_fn=prompt_fn,
                        credential_root=credential_root,
                    )
                elif cmd == "/init":
                    cmd_init(repo, style, out, guidance_arg=arg)
                elif cmd == "/update":
                    cmd_update(style, out)
                elif cmd == "/sandbox":
                    if not arg:
                        out.write("Sandbox: %s\n" % ("on" if active_sandbox else "off"))
                    elif arg.lower() in ("on", "true", "1"):
                        active_sandbox = True
                        update_preferences(credential_root, sandbox=True)
                        out.write(style.green("✓ Outer OS sandbox enabled (saved).\n"))
                    elif arg.lower() in ("off", "false", "0"):
                        active_sandbox = False
                        update_preferences(credential_root, sandbox=False)
                        out.write("Outer OS sandbox disabled (saved).\n")
                    else:
                        out.write(style.yellow("Usage: /sandbox on|off\n"))
                elif cmd == "/autofix":
                    if not arg:
                        out.write("Autofix: %s (max retries: %d)\n" % (
                            "on" if autofix_enabled else "off", autofix_retries))
                    elif arg in ("on", "true"):
                        autofix_enabled = True
                        update_preferences(credential_root, autofix=True)
                        out.write(style.green("✓ Autofix enabled (up to %d retries).\n" % autofix_retries))
                    elif arg in ("off", "false", "0"):
                        autofix_enabled = False
                        update_preferences(credential_root, autofix=False)
                        out.write("Autofix disabled.\n")
                    elif arg.isdigit() and 1 <= int(arg) <= 10:
                        autofix_enabled = True
                        autofix_retries = int(arg)
                        update_preferences(credential_root, autofix=True, autofix_retries=autofix_retries)
                        out.write(style.green("✓ Autofix enabled (up to %d retries).\n" % autofix_retries))
                    else:
                        out.write(style.yellow("Usage: /autofix on|off|1..10\n"))
                elif cmd == "/engine":
                    if not arg:
                        out.write("Current engine: %s\n" % engine_info["label"])
                    else:
                        engine_info = resolve_engine(arg, credential_root=credential_root, base_url=base_url)
                        update_preferences(
                            credential_root,
                            onboarded=True,
                            engine=engine_info["engine"],
                            model=engine_info.get("model"),
                        )
                        out.write(style.green("✓ Switched to %s (saved as default).\n" % engine_info["label"]))
                elif cmd == "/check":
                    if not arg:
                        out.write("Current check: %s\n" % (" ".join(active_check) if active_check else "off"))
                    elif arg in ("off", "none"):
                        active_check = None
                        update_preferences(credential_root, checks="off")
                        out.write("Checks disabled (saved).\n")
                    elif arg == "auto":
                        active_check = detect_check_command(repo)
                        update_preferences(credential_root, checks="auto")
                        out.write("Auto check: %s\n" % (" ".join(active_check) if active_check else "none"))
                    else:
                        active_check = parse_check_command(arg)
                        update_preferences(credential_root, checks=arg)
                        out.write("Check set to: %s (saved)\n" % " ".join(active_check))
                elif cmd == "/cost":
                    tok_label = "%.1fk" % (session_tokens / 1000.0) if session_tokens >= 1000 else str(session_tokens)
                    out.write(style.bold("Session usage\n"))
                    out.write("  Turns:   %d\n" % len(conversation))
                    out.write("  Tokens:  %s\n" % tok_label)
                    out.write("  Est USD: $%.4f\n" % session_cost_usd)
                elif cmd == "/status":
                    if arg:
                        tid = resolve_task_id(runtime, arg)
                        cmd_status(runtime, tid, style, out)
                    else:
                        latest_note: Optional[str] = None
                        if last_task_id:
                            try:
                                snap = runtime.status(last_task_id)
                                latest_note = "%s (%s)" % (_short_id(last_task_id), snap.get("run_state") or "unknown")
                            except Exception:
                                latest_note = _short_id(last_task_id)
                        out.write(render_status_card(
                            version=VERSION,
                            model_label=engine_info["label"],
                            repo=repo,
                            branch=detect_git_branch(repo),
                            apply_mode=active_mode,
                            check_argv=active_check,
                            autofix_enabled=autofix_enabled,
                            autofix_retries=autofix_retries,
                            sandbox_required=active_sandbox,
                            turns=len(conversation),
                            total_tokens=session_tokens,
                            total_cost_usd=session_cost_usd,
                            last_task_summary=latest_note,
                            style=style,
                        ))
                elif cmd == "/attach":
                    tid = resolve_task_id(runtime, arg or last_task_id)
                    _stream_until_settled(runtime, tid, style=style, out=out)
                elif cmd == "/diff":
                    if arg or last_task_id:
                        tid = resolve_task_id(runtime, arg or last_task_id)
                        cmd_diff(runtime, tid, style, out)
                    else:
                        working_diff = _git_working_diff(repo)
                        if working_diff.strip():
                            out.write(_format_diff_color(working_diff, style))
                        else:
                            out.write(style.dim("No uncommitted changes in %s.\n" % repo.name))
                elif cmd == "/review":
                    diff_text = ""
                    if arg or last_task_id:
                        try:
                            tid = resolve_task_id(runtime, arg or last_task_id)
                            diff_text = _workspace_diff_info(runtime, tid)["patch_text"]
                        except UxError:
                            diff_text = ""
                    if not diff_text.strip():
                        diff_text = _git_working_diff(repo)
                    if not diff_text.strip():
                        out.write(style.dim("Nothing to review — no task diff or uncommitted changes found.\n"))
                    else:
                        review_prompt = (
                            "Review the following diff concisely for bugs, regressions, edge cases, "
                            "and security issues. Do not edit any files.\n\n```diff\n%s\n```"
                            % diff_text[:12000]
                        )
                        review_report: dict[str, Any] = {}
                        _, last_task_id = run_prompt(
                            runtime,
                            repo,
                            review_prompt,
                            engine_info,
                            check_argv=None,
                            sandbox_required=active_sandbox,
                            no_apply=True,
                            enable_mcp=enable_mcp,
                            style=style,
                            out=out,
                            prompt_fn=prompt_fn,
                            credential_root=credential_root,
                            turn_report=review_report,
                            conversational=True,
                        )
                        out.write("\n")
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
                            sandbox_required=active_sandbox,
                            until_pass=autofix_enabled,
                            max_retries=autofix_retries,
                            fallback_engine=fallback_info,
                            enable_mcp=enable_mcp,
                            auto_yes=(active_mode == "auto"),
                            no_apply=(active_mode == "worktree"),
                            open_prs=(active_mode == "pr"),
                            style=style,
                            out=out,
                            prompt_fn=prompt_fn,
                            credential_root=credential_root,
                        )
                        if batch_ids:
                            last_task_id = batch_ids[-1]
                else:
                    close = difflib.get_close_matches(cmd, REPL_COMMANDS, n=2, cutoff=0.5)
                    hint = (" Did you mean %s?" % " or ".join(close)) if close else ""
                    out.write(style.yellow("Unknown command %s.%s Type /help.\n" % (cmd, hint)))
                out.flush()
                continue

            composed = _compose_repl_prompt(
                line,
                history=conversation,
                compacted_summary=compacted_summary,
                repo=repo,
            )
            turn_report: dict[str, Any] = {}
            _, last_task_id = run_prompt(
                runtime,
                repo,
                composed,
                engine_info,
                check_argv=active_check,
                sandbox_required=active_sandbox,
                auto_yes=(active_mode == "auto"),
                no_apply=(active_mode == "worktree"),
                open_pr=(active_mode == "pr"),
                until_pass=autofix_enabled,
                max_retries=autofix_retries,
                fallback_engine=fallback_info,
                enable_mcp=enable_mcp,
                style=style,
                out=out,
                prompt_fn=prompt_fn,
                credential_root=credential_root,
                turn_report=turn_report,
                conversational=True,
            )
            conversation.append({
                "user": line,
                "assistant": turn_report.get("assistant_text") or "",
                "files": turn_report.get("changed_files") or [],
            })
            usage = turn_report.get("usage") or {}
            if usage:
                session_tokens += int(usage.get("tokens") or 0)
                session_cost_usd += float(usage.get("cost_usd") or 0.0)
            elif last_task_id and engine_info.get("engine") == "agent":
                try:
                    snap = runtime.status(last_task_id)
                    agent_u = task_usage_summary(runtime, snap)
                    session_tokens += agent_u["input_tokens"] + agent_u["output_tokens"]
                    session_cost_usd += agent_u["cost_usd"]
                except Exception:
                    pass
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
        "explicit_engine": False,
        "model": None,
        "explicit_model": False,
        "fallback_model": None,
        "base_url": None,
        "check": None,
        "no_check": False,
        "yes": False,
        "no_apply": False,
        "detach": False,
        "sandbox": False,
        "explicit_sandbox": False,
        "no_mcp": False,
        "once": False,
        "until_pass": False,
        "explicit_until_pass": False,
        "max_retries": 3,
        "explicit_max_retries": False,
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
            opts["explicit_sandbox"] = True
        elif tok == "--no-mcp":
            opts["no_mcp"] = True
        elif tok == "--once":
            opts["once"] = True
        elif tok == "--until-pass":
            opts["until_pass"] = True
            opts["explicit_until_pass"] = True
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
                opts["explicit_engine"] = True
            elif tok == "--model":
                opts["model"] = val
                opts["explicit_model"] = True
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
                opts["explicit_max_retries"] = True
                if n > 0:
                    opts["until_pass"] = True
                    opts["explicit_until_pass"] = True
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
        prefs = load_preferences(credential_root)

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
        if pos and pos[0] in ("setup", "onboarding") and opts["force_prompt"] is None:
            run_onboarding(
                style=style, out=out_stream, prompt_fn=prompt_fn, credential_root=credential_root
            )
            return 0
        if pos and pos[0] == "login" and opts["force_prompt"] is None:
            target = pos[1] if len(pos) > 1 else None
            if target is None and opts["explicit_engine"] and opts["engine"] in ("claude", "codex"):
                target = opts["engine"]
            cur_eng: Optional[dict[str, Any]] = None
            if target is None:
                try:
                    cur_eng = resolve_engine(
                        opts["engine"] if opts["explicit_engine"] else prefs["engine"],
                        credential_root=credential_root,
                        model=opts["model"] if opts["explicit_model"] else prefs["model"],
                        base_url=opts["base_url"] or prefs["base_url"],
                    )
                except UxError:
                    cur_eng = None
            return cmd_login(
                cur_eng,
                style,
                out_stream,
                target=target,
                prompt_fn=prompt_fn,
                credential_root=credential_root,
            )
        if pos and pos[0] == "logout" and opts["force_prompt"] is None:
            return cmd_logout(style, out_stream, prompt_fn=prompt_fn, credential_root=credential_root)
        if pos and pos[0] == "model" and opts["force_prompt"] is None:
            arg = pos[1] if len(pos) > 1 else opts["model"]
            cur_eng = None
            try:
                cur_eng = resolve_engine(
                    opts["engine"] if opts["explicit_engine"] else prefs["engine"],
                    credential_root=credential_root,
                    model=prefs["model"],
                    base_url=opts["base_url"] or prefs["base_url"],
                )
            except UxError:
                cur_eng = None
            cmd_model_picker(
                cur_eng,
                arg=arg,
                base_url=opts["base_url"] or prefs["base_url"],
                style=style,
                out=out_stream,
                prompt_fn=prompt_fn,
                credential_root=credential_root,
            )
            return 0
        if pos and pos[0] == "init" and opts["force_prompt"] is None:
            target_repo = detect_repository(Path(opts["repo"]) if opts["repo"] else None) or Path.cwd()
            return cmd_init(target_repo, style, out_stream, guidance_arg=(pos[1] if len(pos) > 1 else None))

        # Apply saved defaults when not overridden by CLI flags.
        eff_engine = opts["engine"] if opts["explicit_engine"] else (
            "auto" if opts["explicit_model"] else prefs["engine"]
        )
        eff_model = opts["model"] if opts["explicit_model"] else (
            None if opts["explicit_engine"] else prefs["model"]
        )
        eff_base_url = opts["base_url"] or prefs["base_url"]
        eff_fallback = opts["fallback_model"] or prefs["fallback_model"]
        eff_sandbox = opts["sandbox"] if opts["explicit_sandbox"] else bool(prefs["sandbox"])
        eff_until_pass = opts["until_pass"] if opts["explicit_until_pass"] else bool(prefs["autofix"])
        eff_retries = opts["max_retries"] if opts["explicit_max_retries"] else int(prefs["autofix_retries"])
        if opts["yes"]:
            eff_apply_mode = "auto"
        elif opts["open_pr"]:
            eff_apply_mode = "pr"
        elif opts["no_apply"]:
            eff_apply_mode = "worktree"
        else:
            eff_apply_mode = prefs["apply_mode"]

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
                    if opts["check"]:
                        ui_check = parse_check_command(opts["check"])
                    elif prefs["checks"] == "off":
                        ui_check = None
                    elif prefs["checks"] != "auto":
                        ui_check = parse_check_command(prefs["checks"])
                    else:
                        ui_check = detect_check_command(maybe_repo)
                ui_engine: Optional[dict[str, Any]] = None
                if eff_model or eff_engine != "auto":
                    ui_engine = resolve_engine(
                        eff_engine,
                        credential_root=credential_root,
                        model=eff_model,
                        base_url=eff_base_url,
                    )
                return launch_tui(
                    runtime,
                    repo=maybe_repo,
                    engine_info=ui_engine,
                    check_argv=ui_check,
                    sandbox_required=eff_sandbox,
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
        elif prefs["checks"] == "off":
            check_argv = None
        elif prefs["checks"] != "auto":
            check_argv = parse_check_command(prefs["checks"])
        else:
            check_argv = detect_check_command(repo)

        if opts["force_prompt"] is None and pos and pos[0] == "parallel":
            prompts = list(pos[1:])
            if opts["from_file"]:
                prompts = load_prompts_from_file(Path(opts["from_file"])) + prompts
            engine_info = resolve_engine(
                eff_engine,
                credential_root=credential_root,
                model=eff_model,
                base_url=eff_base_url,
            )
            fallback_info = (
                resolve_engine(
                    "agent",
                    credential_root=credential_root,
                    model=eff_fallback,
                    base_url=eff_base_url,
                )
                if eff_fallback
                else None
            )
            code, _ = run_parallel(
                runtime,
                repo,
                prompts,
                engine_info,
                check_argv=check_argv,
                concurrency=opts["concurrency"],
                sandbox_required=eff_sandbox,
                until_pass=eff_until_pass,
                max_retries=eff_retries,
                fallback_engine=fallback_info,
                enable_mcp=not opts["no_mcp"],
                timeout_seconds=opts["timeout"],
                detach=opts["detach"],
                auto_yes=(eff_apply_mode == "auto"),
                no_apply=(eff_apply_mode == "worktree"),
                open_prs=(eff_apply_mode == "pr"),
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
                eff_engine,
                credential_root=credential_root,
                model=eff_model,
                base_url=eff_base_url,
            )
            fallback_info = (
                resolve_engine(
                    "agent",
                    credential_root=credential_root,
                    model=eff_fallback,
                    base_url=eff_base_url,
                )
                if eff_fallback
                else None
            )
            code, _ = run_prompt(
                runtime,
                repo,
                _expand_at_files(prompt_text, repo),
                engine_info,
                check_argv=check_argv,
                sandbox_required=eff_sandbox,
                detach=opts["detach"],
                auto_yes=(eff_apply_mode == "auto"),
                no_apply=(eff_apply_mode == "worktree"),
                open_pr=(eff_apply_mode == "pr"),
                pr_branch=opts["branch"],
                pr_title=opts["title"],
                pr_base=opts["base"],
                pr_draft=opts["draft"],
                pr_dry_run=opts["dry_run"],
                until_pass=eff_until_pass,
                max_retries=eff_retries,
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
            engine_pref=eff_engine,
            model=eff_model,
            fallback_model=eff_fallback,
            base_url=eff_base_url,
            check_argv=check_argv,
            sandbox_required=eff_sandbox,
            enable_mcp=not opts["no_mcp"],
            until_pass=eff_until_pass,
            max_retries=eff_retries,
            apply_mode=eff_apply_mode,
            explicit_engine=opts["explicit_engine"],
            explicit_model=opts["explicit_model"],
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
