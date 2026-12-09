"""Inline terminal UI widgets, persistent preferences, and autocomplete for `maxcode`.

Designed around the scrollback-friendly inline CLI feel of Claude Code and
Codex CLI with zero third-party dependencies: framed welcome & status cards,
arrow-key interactive pickers (with deterministic non-TTY fallback for tests),
Braille progress spinner, masked secret input, and private `preferences.json`.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, TextIO

from .sandbox import config_directory

PREFERENCES_NAME = "preferences.json"
APPLY_MODES = ("ask", "auto", "pr", "worktree")
APPLY_MODE_LABELS = {
    "ask": "safe review",
    "auto": "auto-apply",
    "pr": "auto-PR",
    "worktree": "worktree only",
}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


class Style:
    """Minimal ANSI styling helper (automatically disabled when not a TTY or NO_COLOR)."""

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

    def magenta(self, text: str) -> str:
        return self._wrap("35", text)

    def inverse(self, text: str) -> str:
        return self._wrap("7", text)


def _visible_len(text: str) -> int:
    return len(_ANSI_RE.sub("", text))


def _pad_visible(text: str, width: int) -> str:
    vis = _visible_len(text)
    if vis >= width:
        return text
    return text + (" " * (width - vis))


def _truncate_plain(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    return text[: max_len - 1] + "…"


# ---------------------------------------------------------------------------
# Persistent user preferences (~/.config/maxcode/preferences.json or macOS App Support)
# ---------------------------------------------------------------------------


def default_preferences() -> dict[str, Any]:
    return {
        "version": 1,
        "onboarded": False,
        "engine": "auto",
        "model": None,
        "fallback_model": None,
        "base_url": None,
        "apply_mode": "ask",
        "checks": "auto",
        "autofix": False,
        "autofix_retries": 3,
        "sandbox": False,
    }


def preferences_path(config_root: Optional[Path] = None) -> Path:
    root = Path(config_root) if config_root is not None else config_directory()
    return root / PREFERENCES_NAME


def load_preferences(config_root: Optional[Path] = None) -> dict[str, Any]:
    prefs = default_preferences()
    path = preferences_path(config_root)
    if not path.is_file():
        return prefs
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return prefs
    if not isinstance(raw, dict):
        return prefs
    if isinstance(raw.get("onboarded"), bool):
        prefs["onboarded"] = raw["onboarded"]
    if raw.get("engine") in ("auto", "claude", "codex", "agent"):
        prefs["engine"] = raw["engine"]
    for key in ("model", "fallback_model", "base_url"):
        val = raw.get(key)
        if val is None or (isinstance(val, str) and val.strip()):
            prefs[key] = val.strip() if isinstance(val, str) else None
    if raw.get("apply_mode") in APPLY_MODES:
        prefs["apply_mode"] = raw["apply_mode"]
    checks = raw.get("checks")
    if isinstance(checks, str) and checks.strip():
        prefs["checks"] = checks.strip()
    if isinstance(raw.get("autofix"), bool):
        prefs["autofix"] = raw["autofix"]
    retries = raw.get("autofix_retries")
    if isinstance(retries, int) and not isinstance(retries, bool) and 0 <= retries <= 10:
        prefs["autofix_retries"] = retries
    if isinstance(raw.get("sandbox"), bool):
        prefs["sandbox"] = raw["sandbox"]
    return prefs


def save_preferences(prefs: dict[str, Any], config_root: Optional[Path] = None) -> Path:
    path = preferences_path(config_root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    merged = default_preferences()
    merged.update(prefs)
    merged["version"] = 1
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=PREFERENCES_NAME + ".")
    try:
        if sys.platform != "win32":
            os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(merged, indent=2, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def update_preferences(config_root: Optional[Path] = None, **updates: Any) -> dict[str, Any]:
    prefs = load_preferences(config_root)
    prefs.update(updates)
    save_preferences(prefs, config_root=config_root)
    return prefs


# ---------------------------------------------------------------------------
# Live Braille spinner
# ---------------------------------------------------------------------------


class Spinner:
    """Non-intrusive inline spinner; silent no-op when output is not a TTY."""

    def __init__(self, style: Style, out: TextIO):
        self._style = style
        self._out = out
        self._label = ""
        self._active = False
        self._started_at = 0.0
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self, label: str) -> None:
        if not self._style.enabled:
            return
        with self._lock:
            self._label = label
            self._started_at = time.monotonic()
            if self._active:
                return
            self._active = True
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def update(self, label: str) -> None:
        with self._lock:
            self._label = label

    def stop(self) -> None:
        if not self._style.enabled:
            return
        thread: Optional[threading.Thread] = None
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if thread is not None:
            thread.join(timeout=0.5)
        try:
            self._out.write("\r\033[2K")
            self._out.flush()
        except OSError:
            pass

    def _run(self) -> None:
        idx = 0
        while not self._stop_event.is_set():
            with self._lock:
                if not self._active:
                    break
                label = self._label
                elapsed = int(time.monotonic() - self._started_at)
            frame = _SPINNER_FRAMES[idx % len(_SPINNER_FRAMES)]
            idx += 1
            suffix = " %ds" % elapsed if elapsed >= 2 else ""
            line = "\r\033[2K" + self._style.cyan(frame) + " " + self._style.dim(label + suffix)
            try:
                self._out.write(line)
                self._out.flush()
            except OSError:
                break
            self._stop_event.wait(0.09)


# ---------------------------------------------------------------------------
# Inline arrow-key interactive picker (with non-TTY numbered fallback)
# ---------------------------------------------------------------------------


@dataclass
class MenuOption:
    id: str
    label: str
    detail: str = ""
    badge: str = ""
    badge_tone: str = "dim"  # dim | green | yellow | cyan | red
    group: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


def _format_badge(opt: MenuOption, style: Style) -> str:
    if not opt.badge:
        return ""
    if opt.badge_tone == "green":
        return style.green(opt.badge)
    if opt.badge_tone == "yellow":
        return style.yellow(opt.badge)
    if opt.badge_tone == "cyan":
        return style.cyan(opt.badge)
    if opt.badge_tone == "red":
        return style.red(opt.badge)
    return style.dim(opt.badge)


def _read_key_raw(fd: int) -> str:
    ch = os.read(fd, 1)
    if not ch:
        return "eof"
    if ch in (b"\r", b"\n"):
        return "enter"
    if ch == b"\x03":
        return "ctrl_c"
    if ch == b"\x04":
        return "eof"
    if ch == b"\x1b":
        ready, _, _ = select.select([fd], [], [], 0.05)
        if not ready:
            return "esc"
        nxt = os.read(fd, 1)
        if nxt in (b"[", b"O"):
            ready2, _, _ = select.select([fd], [], [], 0.05)
            if not ready2:
                return "esc"
            code = os.read(fd, 1)
            if code == b"A":
                return "up"
            if code == b"B":
                return "down"
        return "esc"
    text = ch.decode("utf-8", "ignore")
    if text == "k":
        return "up"
    if text == "j":
        return "down"
    if text == "q":
        return "esc"
    if text.isdigit():
        return "digit:" + text
    return text


def _build_menu_lines(
    title: str,
    subtitle: str,
    options: Sequence[MenuOption],
    selected: int,
    style: Style,
    *,
    show_numbers: bool,
) -> list[str]:
    lines: list[str] = []
    if title:
        lines.append(style.bold(title))
    if subtitle:
        lines.append(style.dim(subtitle))
    last_group = ""
    for idx, opt in enumerate(options):
        if opt.group and opt.group != last_group:
            lines.append("")
            lines.append(style.dim("  " + opt.group))
            last_group = opt.group
        is_sel = idx == selected
        pointer = style.cyan("❯") if is_sel else " "
        num_prefix = "%d. " % (idx + 1) if show_numbers else ""
        label_text = style.bold(style.cyan(opt.label)) if is_sel else opt.label
        parts = [" %s %s%s" % (pointer, num_prefix, label_text)]
        if opt.detail:
            parts.append(style.dim(" — " + opt.detail))
        if opt.badge:
            parts.append("  " + _format_badge(opt, style))
        lines.append("".join(parts))
    return lines


def choose_option(
    title: str,
    options: Sequence[MenuOption],
    *,
    subtitle: str = "",
    default_id: Optional[str] = None,
    style: Style,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    allow_cancel: bool = True,
) -> Optional[MenuOption]:
    """Show an inline arrow-key selector on TTYs, or a clean numbered prompt otherwise."""
    if not options:
        return None
    selected = 0
    if default_id is not None:
        for idx, opt in enumerate(options):
            if opt.id == default_id:
                selected = idx
                break

    use_raw_tty = (
        prompt_fn is input
        and style.enabled
        and sys.platform != "win32"
        and getattr(sys.stdin, "isatty", lambda: False)()
        and getattr(out, "isatty", lambda: False)()
    )

    if use_raw_tty:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        rendered_lines = 0

        def _render() -> None:
            nonlocal rendered_lines
            if rendered_lines > 0:
                out.write("\033[%dA\r\033[J" % rendered_lines)
            lines = _build_menu_lines(title, subtitle, options, selected, style, show_numbers=False)
            hint = "  ↑/↓ move · Enter select" + (" · Esc cancel" if allow_cancel else "")
            lines.append("")
            lines.append(style.dim(hint))
            out.write("\n".join(lines) + "\n")
            out.flush()
            rendered_lines = len(lines)

        try:
            tty.setraw(fd)
            _render()
            while True:
                key = _read_key_raw(fd)
                if key == "up":
                    selected = (selected - 1) % len(options)
                    _render()
                elif key == "down":
                    selected = (selected + 1) % len(options)
                    _render()
                elif key == "enter":
                    chosen = options[selected]
                    if rendered_lines > 0:
                        out.write("\033[%dA\r\033[J" % rendered_lines)
                        out.flush()
                    return chosen
                elif key in ("esc", "ctrl_c", "eof"):
                    if not allow_cancel and key == "esc":
                        continue
                    if rendered_lines > 0:
                        out.write("\033[%dA\r\033[J" % rendered_lines)
                        out.flush()
                    return None
                elif key.startswith("digit:"):
                    digit = int(key.split(":", 1)[1])
                    if 1 <= digit <= len(options):
                        selected = digit - 1
                        _render()
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    # Non-TTY / test fallback: clean numbered menu via prompt_fn.
    lines = _build_menu_lines(title, subtitle, options, selected, style, show_numbers=True)
    out.write("\n".join(lines) + "\n")
    out.flush()
    prompt_hint = "Choose [1-%d%s]: " % (
        len(options),
        (", Enter=%d, q=cancel" % (selected + 1)) if allow_cancel else (", Enter=%d" % (selected + 1)),
    )
    try:
        raw = prompt_fn(prompt_hint).strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not raw:
        return options[selected]
    if allow_cancel and raw.lower() in ("q", "quit", "cancel", "c"):
        return None
    if raw.isdigit():
        idx = int(raw) - 1
        if 0 <= idx < len(options):
            return options[idx]
    for opt in options:
        if opt.id == raw or opt.label.lower() == raw.lower():
            return opt
    return None


def read_secret_input(prompt_text: str, *, prompt_fn: Callable[[str], str] = input) -> str:
    """Read a secret without echoing on TTYs; falls back to prompt_fn in tests/pipes."""
    if prompt_fn is input and getattr(sys.stdin, "isatty", lambda: False)():
        try:
            return getpass.getpass(prompt_text).strip()
        except (EOFError, KeyboardInterrupt):
            return ""
    try:
        return prompt_fn(prompt_text).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


# ---------------------------------------------------------------------------
# Framed welcome & status cards
# ---------------------------------------------------------------------------


def detect_git_branch(repo: Optional[Path]) -> Optional[str]:
    if repo is None:
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    branch = completed.stdout.strip()
    return branch if completed.returncode == 0 and branch else None


def _box_width() -> int:
    try:
        cols = shutil.get_terminal_size((72, 24)).columns
    except OSError:
        cols = 72
    return max(52, min(74, cols - 2))


def render_box(title: str, rows: Sequence[str], style: Style) -> str:
    width = _box_width()
    inner = width - 4
    top_title = (" %s " % title) if title else ""
    bar_len = max(2, width - 2 - len(top_title) - 1)
    top = style.dim("╭─") + style.bold(top_title) + style.dim("─" * bar_len + "╮")
    bottom = style.dim("╰" + "─" * (width - 2) + "╯")
    body = []
    for row in rows:
        vis = _visible_len(row)
        clipped = row if vis <= inner else _truncate_plain(_ANSI_RE.sub("", row), inner)
        padded = _pad_visible(clipped, inner)
        body.append(style.dim("│ ") + padded + style.dim(" │"))
    return "\n".join([top, *body, bottom]) + "\n"


def render_welcome_card(
    *,
    version: str,
    model_label: str,
    repo: Path,
    branch: Optional[str],
    apply_mode: str,
    check_argv: Optional[Sequence[str]],
    autofix_enabled: bool,
    autofix_retries: int,
    sandbox_required: bool,
    style: Style,
) -> str:
    repo_label = "%s (%s)" % (repo.name, branch) if branch else repo.name
    mode_text = APPLY_MODE_LABELS.get(apply_mode, apply_mode)
    if check_argv:
        short_check = Path(check_argv[0]).name + (" " + " ".join(check_argv[1:]) if len(check_argv) > 1 else "")
        mode_text += " · checks: " + short_check
    else:
        mode_text += " · checks: off"
    if autofix_enabled:
        mode_text += " · autofix: %d" % autofix_retries
    if sandbox_required:
        mode_text += " · sandbox"

    rows = [
        style.dim("Model   ") + style.bold(model_label),
        style.dim("Repo    ") + repo_label,
        style.dim("Mode    ") + mode_text,
        "",
        style.dim("Type a task, @file to mention files, or /help for commands."),
        style.cyan("/model") + style.dim("  ") + style.cyan("/login") + style.dim("  ")
        + style.cyan("/mode") + style.dim("  ") + style.cyan("/status") + style.dim("  ")
        + style.cyan("/diff") + style.dim("  ") + style.cyan("/ui"),
    ]
    return "\n" + render_box("maxcode v%s" % version, rows, style) + "\n"


def render_status_card(
    *,
    version: str,
    model_label: str,
    repo: Optional[Path],
    branch: Optional[str],
    apply_mode: str,
    check_argv: Optional[Sequence[str]],
    autofix_enabled: bool,
    autofix_retries: int,
    sandbox_required: bool,
    turns: int,
    total_tokens: int,
    total_cost_usd: float,
    last_task_summary: Optional[str],
    style: Style,
) -> str:
    repo_label = (
        ("%s (%s)" % (repo.name, branch) if branch else repo.name)
        if repo is not None
        else "(none)"
    )
    check_label = " ".join(check_argv) if check_argv else "off"
    mode_label = APPLY_MODE_LABELS.get(apply_mode, apply_mode)
    if autofix_enabled:
        mode_label += " (autofix up to %d retries)" % autofix_retries
    cost_label = "%d turn(s)" % turns
    if total_tokens > 0:
        tok_str = "%.1fk" % (total_tokens / 1000.0) if total_tokens >= 1000 else str(total_tokens)
        cost_label += " · %s tokens · $%.4f" % (tok_str, total_cost_usd)

    rows = [
        style.dim("Model    ") + style.bold(model_label),
        style.dim("Repo     ") + repo_label,
        style.dim("Mode     ") + mode_label,
        style.dim("Checks   ") + check_label,
        style.dim("Sandbox  ") + ("on" if sandbox_required else "off"),
        style.dim("Session  ") + cost_label,
    ]
    if last_task_summary:
        rows.append(style.dim("Latest   ") + last_task_summary)
    return render_box("maxcode v%s status" % version, rows, style)


# ---------------------------------------------------------------------------
# Readline Tab completion for `/commands` and `@repo/files`
# ---------------------------------------------------------------------------


def _list_repo_files(repo: Path, *, limit: int = 500) -> list[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "--cached", "--others", "--exclude-standard"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            check=False,
        )
        if completed.returncode == 0:
            return [line.strip() for line in completed.stdout.splitlines() if line.strip()][:limit]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return []


def setup_readline_completion(commands: Sequence[str], repo: Optional[Path]) -> None:
    """Install tab completion for `/commands` and `@file` mentions when readline is available."""
    try:
        import readline
    except ImportError:
        return

    cmd_list = sorted(set(commands))
    cached_files: list[str] = []

    def _get_files() -> list[str]:
        nonlocal cached_files
        if not cached_files and repo is not None:
            cached_files = _list_repo_files(repo)
        return cached_files

    def _completer(text: str, state: int) -> Optional[str]:
        matches: list[str] = []
        if text.startswith("/"):
            matches = [c for c in cmd_list if c.startswith(text)]
        elif text.startswith("@"):
            needle = text[1:]
            matches = ["@" + f for f in _get_files() if f.startswith(needle) or needle in f][:40]
        if state < len(matches):
            return matches[state]
        return None

    try:
        delims = readline.get_completer_delims()
        for ch in ("/", "@", "-", ".", "_"):
            delims = delims.replace(ch, "")
        readline.set_completer_delims(delims)
        readline.set_completer(_completer)
        doc = getattr(readline, "__doc__", "") or ""
        if "libedit" in doc:
            readline.parse_and_bind("bind ^I rl_complete")
        else:
            readline.parse_and_bind("tab: complete")
    except Exception:
        pass
