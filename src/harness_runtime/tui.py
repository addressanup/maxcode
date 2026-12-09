"""Sleek zero-dependency live Terminal UI (`maxcode ui`) for Maxcode.

Features a live multi-task list, streaming output, colorized Git diffs,
interactive `[a] Allow / [x] Deny` tool approval cards, token & cost meter,
and one-key task launch, verify, apply, PR, and cancel actions.

Built on Python's standard `curses` library with a headless `TuiController`
and plain-text snapshot renderer (`--once` / non-TTY fallback) so layout,
actions, approvals, and cost accounting stay deterministic and testable.
"""

from __future__ import annotations

import base64
import io
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

from harness_state import StateError

from . import VERSION, verification
from .control import Runtime
from .eval_runner import MODEL_PRICING
from .git_workspace import workspace_request

TABS = ("output", "diff", "approvals", "info")
TAB_LABELS = {
    "output": "1:Output",
    "diff": "2:Diff",
    "approvals": "3:Approvals",
    "info": "4:Info",
}
ACTIVE_STATES = frozenset({"queued", "starting", "running", "stopping"})

# Additional list-price estimates (USD / 1M tokens) for open cloud models.
_EXTRA_PRICING: Dict[str, Dict[str, Any]] = {
    "gemini-2.5-pro": {
        "input_per_m": 1.25,
        "cached_per_m": 0.31,
        "cache_write_per_m": 0.0,
        "output_per_m": 10.0,
        "input_includes_cached": True,
    },
    "gemini-2.5-flash": {
        "input_per_m": 0.15,
        "cached_per_m": 0.0375,
        "cache_write_per_m": 0.0,
        "output_per_m": 0.60,
        "input_includes_cached": True,
    },
}


def _estimate_turn_cost(model_id: str, usage: Dict[str, Any]) -> Tuple[int, int, int, float]:
    inp = int(usage.get("input_tokens") or 0)
    cached = int(usage.get("cached_input_tokens") or 0)
    cache_write = int(usage.get("cache_write_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    if model_id.startswith(("ollama/", "mlx/")):
        return inp, cached, out, 0.0
    pricing = MODEL_PRICING.get(model_id) or _EXTRA_PRICING.get(model_id)
    if pricing is None:
        return inp, cached, out, 0.0
    billable_in = max(0, inp - cached) if pricing.get("input_includes_cached") else inp
    cost = (
        billable_in * float(pricing["input_per_m"])
        + cached * float(pricing["cached_per_m"])
        + cache_write * float(pricing.get("cache_write_per_m", 0.0))
        + out * float(pricing["output_per_m"])
    ) / 1_000_000.0
    return inp, cached, out, cost


def task_usage_summary(runtime: Runtime, snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Compute token totals and estimated USD cost for an agent task's session."""
    session_info = snapshot.get("session")
    if not session_info or not session_info.get("session_id"):
        return {
            "turns": 0,
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "local_free": False,
        }
    session_id = session_info["session_id"]
    try:
        session = runtime.store.database.get(session_id)
    except Exception:
        return {
            "turns": 0,
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "local_free": False,
        }
    model_id = str(((session.get("metadata") or {}).get("model_profile_ref") or {}).get("id") or "")
    turns = 0
    total_in = 0
    total_cached = 0
    total_out = 0
    total_cost = 0.0
    for msg in (session.get("conversation") or {}).get("messages") or []:
        if msg.get("role") != "assistant":
            continue
        try:
            doc = json.loads(runtime.store.database.get_artifact(session_id, msg["content_ref"]))
        except Exception:
            continue
        inv = doc.get("invocation") or {}
        usage = inv.get("usage")
        if type(usage) is not dict:
            continue
        turns += 1
        turn_model = str(inv.get("model_profile") or model_id)
        inp, cached, out, cost = _estimate_turn_cost(turn_model, usage)
        total_in += inp
        total_cached += cached
        total_out += out
        total_cost += cost
    return {
        "turns": turns,
        "input_tokens": total_in,
        "cached_tokens": total_cached,
        "output_tokens": total_out,
        "cost_usd": total_cost,
        "local_free": model_id.startswith(("ollama/", "mlx/")),
    }


def pending_approvals(runtime: Runtime, snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return unconsumed `awaiting_approval` tool proposals for `snapshot`."""
    session_info = snapshot.get("session")
    if not session_info or not session_info.get("session_id"):
        return []
    session_id = session_info["session_id"]
    task_id = snapshot["task_id"]
    try:
        session = runtime.store.database.get(session_id)
        decided = runtime.store.approval_decisions(task_id)
    except Exception:
        return []
    cards: List[Dict[str, Any]] = []
    for op in (session.get("metadata") or {}).get("operations") or []:
        if op.get("state") != "awaiting_approval":
            continue
        approval_id = op.get("approval_ref")
        if not approval_id:
            continue
        decision = decided.get(approval_id)
        try:
            args_raw = runtime.store.database.get_artifact(session_id, op["arguments_ref"])
            arguments = json.loads(args_raw)
        except Exception:
            arguments = {}
        cards.append(
            {
                "task_id": task_id,
                "approval_id": approval_id,
                "operation_id": op["operation_id"],
                "tool_name": op["tool_name"],
                "arguments": arguments,
                "decision": decision["decision"] if decision else None,
            }
        )
    return cards


def _format_tokens(count: int) -> str:
    if count >= 1_000_000:
        return "%.1fM" % (count / 1_000_000.0)
    if count >= 1_000:
        return "%.1fk" % (count / 1_000.0)
    return str(count)


def _plain_status_icon(snapshot: Dict[str, Any]) -> Tuple[str, str]:
    run_state = snapshot.get("run_state") or "unknown"
    task_state = snapshot.get("task_state") or run_state
    if task_state == "completed":
        return "✓", "accepted"
    if run_state == "finished":
        ver = snapshot.get("verification_state")
        if ver == "passed":
            return "✓", "verified"
        if ver == "failed":
            return "✗", "checks failed"
        return "●", "ready"
    if run_state in ("running", "starting", "queued"):
        return "⋯", run_state
    if run_state == "cancelled":
        return "○", "cancelled"
    return "✗", run_state


def _clean_task_output(runtime: Runtime, snapshot: Dict[str, Any]) -> List[str]:
    from .ux_cli import TERMINAL_STATES, _OutputRenderer, _Style

    task_id = snapshot["task_id"]
    fixture = str((snapshot.get("config") or {}).get("fixture") or "agent")
    chunks: List[bytes] = []
    offset = 0
    truncated = False
    for _ in range(32):
        page = runtime.store.output_after(
            task_id, {"stream": "fixture_output", "task_id": task_id, "offset": offset}
        )
        truncated = bool(page.get("truncated"))
        data = base64.b64decode(page["data"])
        if not data:
            break
        chunks.append(data)
        offset = page["cursor"]["offset"]
    raw = b"".join(chunks)
    buf = io.StringIO()
    renderer = _OutputRenderer(fixture, _Style(buf), buf)
    renderer.feed(raw)
    renderer.finish(truncated=truncated)
    if fixture in ("claude", "codex") and snapshot["run_state"] in TERMINAL_STATES:
        renderer._render_result(runtime.store.external_result(task_id), recover=truncated)
    rendered = buf.getvalue().splitlines()
    return rendered if rendered else ["(no output yet)"]


class TuiController:
    """Headless state manager & action handler for the Maxcode Terminal UI."""

    def __init__(
        self,
        runtime: Runtime,
        *,
        repo: Optional[Path] = None,
        engine_info: Optional[Dict[str, Any]] = None,
        check_argv: Optional[Sequence[str]] = None,
        sandbox_required: bool = False,
        enable_mcp: bool = True,
        credential_root: Optional[Path] = None,
        pr_options: Optional[Dict[str, Any]] = None,
        limit: int = 30,
    ):
        self.runtime = runtime
        self.repo = repo
        self.engine_info = engine_info
        self.check_argv = list(check_argv) if check_argv else None
        self.sandbox_required = sandbox_required
        self.enable_mcp = enable_mcp
        self.credential_root = credential_root
        self.pr_options = dict(pr_options or {})
        self.limit = limit

        self.tasks: List[Dict[str, Any]] = []
        self.selected_index = 0
        self.active_tab = "output"
        self.scroll_offset = 0
        self.status_message = "Ready — press ? for keys, n for new task, q to quit."
        self.status_kind = "info"  # info | ok | warn | err
        self.show_help = False
        self.prompt_mode = False
        self.prompt_buffer = ""

        self._usage_cache: Dict[str, Dict[str, Any]] = {}
        self._approvals_by_task: Dict[str, List[Dict[str, Any]]] = {}
        self._launched_procs: List[Any] = []
        self.total_tokens = 0
        self.total_cost_usd = 0.0
        self.pending_approval_count = 0
        self.active_count = 0
        self.verified_count = 0

        self.refresh()

    def refresh(self) -> None:
        self._launched_procs = [p for p in self._launched_procs if p.poll() is None]
        prev_sel = self.selected_task()
        prev_id = prev_sel["task_id"] if prev_sel is not None else None
        raw_tasks = self.runtime.store.list_tasks(limit=self.limit)
        refreshed: List[Dict[str, Any]] = []
        for item in raw_tasks:
            tid = item["task_id"]
            if item.get("run_state") in ACTIVE_STATES or tid == prev_id:
                try:
                    item = self.runtime.status(tid)
                except Exception:
                    pass
            refreshed.append(item)
        self.tasks = refreshed
        if prev_id is not None:
            for idx, item in enumerate(self.tasks):
                if item["task_id"] == prev_id:
                    self.selected_index = idx
                    break
        if self.tasks:
            self.selected_index = max(0, min(self.selected_index, len(self.tasks) - 1))
        else:
            self.selected_index = 0

        self.active_count = sum(1 for t in self.tasks if t.get("run_state") in ACTIVE_STATES)
        self.verified_count = sum(
            1 for t in self.tasks
            if t.get("task_state") == "completed" or t.get("verification_state") == "passed"
        )

        self._usage_cache.clear()
        self._approvals_by_task.clear()
        total_tok = 0
        total_usd = 0.0
        pending_total = 0
        for item in self.tasks:
            tid = item["task_id"]
            usage = task_usage_summary(self.runtime, item)
            self._usage_cache[tid] = usage
            total_tok += usage["input_tokens"] + usage["output_tokens"]
            total_usd += usage["cost_usd"]
            cards = pending_approvals(self.runtime, item)
            if cards:
                self._approvals_by_task[tid] = cards
                pending_total += sum(1 for c in cards if c["decision"] is None)
        self.total_tokens = total_tok
        self.total_cost_usd = total_usd
        self.pending_approval_count = pending_total

    def selected_task(self) -> Optional[Dict[str, Any]]:
        if not self.tasks:
            return None
        return self.tasks[self.selected_index]

    def move_selection(self, delta: int) -> None:
        if not self.tasks:
            return
        self.selected_index = max(0, min(len(self.tasks) - 1, self.selected_index + delta))
        self.scroll_offset = 0

    def set_tab(self, tab: str) -> None:
        if tab in TABS:
            self.active_tab = tab
            self.scroll_offset = 0

    def cycle_tab(self) -> None:
        idx = (TABS.index(self.active_tab) + 1) % len(TABS)
        self.set_tab(TABS[idx])

    def scroll(self, delta: int) -> None:
        self.scroll_offset = max(0, self.scroll_offset + delta)

    def _set_status(self, message: str, kind: str = "info") -> None:
        self.status_message = message
        self.status_kind = kind

    def selected_approvals(self) -> List[Dict[str, Any]]:
        task = self.selected_task()
        if task is None:
            return []
        return self._approvals_by_task.get(task["task_id"], [])

    def decide_top_approval(self, decision: str) -> bool:
        """Grant or deny the first undecided approval card on the selected task (or any task)."""
        from .ux_cli import _short_id

        candidates = [c for c in self.selected_approvals() if c["decision"] is None]
        if not candidates:
            # Fall back to the first pending approval across all tasks so `[a]`/`[x]` is always responsive.
            for cards in self._approvals_by_task.values():
                undecided = [c for c in cards if c["decision"] is None]
                if undecided:
                    candidates = undecided
                    break
        if not candidates:
            self._set_status("No pending approvals right now.", "warn")
            return False
        card = candidates[0]
        try:
            self.runtime.store.decide_approval(
                card["task_id"],
                card["approval_id"],
                decision,
                reason=("Denied in Maxcode TUI" if decision == "denied" else None),
                idempotency_key="tui-%s-%s-%s" % (decision, card["approval_id"], uuid.uuid4().hex[:6]),
            )
            verb = "Allowed" if decision == "granted" else "Denied"
            self._set_status(
                "%s %s on task %s." % (verb, card["tool_name"], _short_id(card["task_id"])),
                "ok" if decision == "granted" else "warn",
            )
            self.refresh()
            return True
        except StateError as exc:
            self._set_status("Approval failed: %s" % exc, "err")
            return False

    def submit_new_task(self, prompt_text: str) -> Optional[str]:
        from .ux_cli import UxError, _build_submission_config, _short_id, build_contract, resolve_engine

        text = prompt_text.strip()
        if not text:
            self._set_status("Cancelled empty task prompt.", "info")
            return None
        if self.repo is None:
            self._set_status("Not inside a Git repo — pass --repo PATH to launch tasks.", "err")
            return None
        try:
            engine = self.engine_info or resolve_engine("auto", credential_root=self.credential_root)
            self.engine_info = engine
            contract = build_contract(self.check_argv)
            config = _build_submission_config(
                engine,
                text,
                contract,
                repo=self.repo,
                enable_mcp=self.enable_mcp,
                config_root=self.credential_root,
                task_description=text,
            )
            receipt = self.runtime.store.submit(
                config,
                idempotency_key="tui-run-" + uuid.uuid4().hex[:12],
                workspace_request=workspace_request(str(self.repo)),
                sandbox_required=self.sandbox_required,
            )
            task_id = str(receipt["snapshot"]["task_id"])
            proc = self.runtime.launch(task_id)
            if proc is not None:
                self._launched_procs.append(proc)
            self.refresh()
            for idx, item in enumerate(self.tasks):
                if item["task_id"] == task_id:
                    self.selected_index = idx
                    break
            self.active_tab = "output"
            self.scroll_offset = 0
            self._set_status("Launched task %s (%s)." % (_short_id(task_id), engine["label"]), "ok")
            return task_id
        except (UxError, StateError) as exc:
            self._set_status("Launch failed: %s" % exc, "err")
            return None

    def verify_selected(self) -> bool:
        from .ux_cli import _short_id

        task = self.selected_task()
        if task is None:
            self._set_status("No task selected.", "warn")
            return False
        if task.get("run_state") != "finished":
            self._set_status("Only finished tasks can be verified.", "warn")
            return False
        contract = (task.get("config") or {}).get("contract")
        if not contract or not contract.get("checks"):
            self._set_status("Task %s has no check contract configured." % _short_id(task["task_id"]), "warn")
            return False
        try:
            candidate = verification.verify(self.runtime, task["task_id"])
            state = candidate["verification_state"]
            self.refresh()
            self._set_status(
                "Verification for %s: %s." % (_short_id(task["task_id"]), state),
                "ok" if state == "passed" else "err",
            )
            return state == "passed"
        except StateError as exc:
            self._set_status("Verify error: %s" % exc, "err")
            return False

    def apply_selected(self) -> bool:
        from .ux_cli import UxError, _Style, _short_id, apply_task

        task = self.selected_task()
        if task is None:
            self._set_status("No task selected.", "warn")
            return False
        buf = io.StringIO()
        try:
            apply_task(
                self.runtime,
                task["task_id"],
                style=_Style(buf),
                out=buf,
                credential_root=self.credential_root,
            )
            self.refresh()
            first = buf.getvalue().strip().splitlines()[0] if buf.getvalue().strip() else "Applied."
            self._set_status(first, "ok")
            return True
        except (UxError, StateError) as exc:
            self._set_status("Apply failed (%s): %s" % (_short_id(task["task_id"]), exc), "err")
            return False

    def pr_selected(self, *, dry_run: bool = False) -> bool:
        from .ux_cli import UxError, _Style, _short_id, pr_task

        task = self.selected_task()
        if task is None:
            self._set_status("No task selected.", "warn")
            return False
        buf = io.StringIO()
        try:
            options = dict(self.pr_options)
            options["dry_run"] = dry_run or bool(options.get("dry_run"))
            pr_task(
                self.runtime,
                task["task_id"],
                style=_Style(buf),
                out=buf,
                credential_root=self.credential_root,
                **options,
            )
            self.refresh()
            first = buf.getvalue().strip().splitlines()[0] if buf.getvalue().strip() else "PR opened."
            self._set_status(first, "ok")
            return True
        except (UxError, StateError) as exc:
            self._set_status("PR failed (%s): %s" % (_short_id(task["task_id"]), exc), "err")
            return False

    def cancel_selected(self) -> bool:
        from .ux_cli import _short_id

        task = self.selected_task()
        if task is None:
            self._set_status("No task selected.", "warn")
            return False
        try:
            self.runtime.store.cancel(
                task["task_id"],
                idempotency_key="tui-cancel-" + uuid.uuid4().hex[:8],
            )
            self.refresh()
            self._set_status("Cancel requested for %s." % _short_id(task["task_id"]), "warn")
            return True
        except StateError as exc:
            self._set_status("Cancel failed: %s" % exc, "err")
            return False

    def detail_lines(self) -> List[Tuple[str, str]]:
        """Return `(style_tag, text)` lines for the right detail pane."""
        from .ux_cli import _short_id, _task_prompt_text, _workspace_diff_info

        task = self.selected_task()
        if task is None:
            return [
                ("bold", "No tasks yet."),
                ("dim", ""),
                ("normal", "Press [n] to launch a coding task in an isolated Git worktree,"),
                ("normal", 'or run `maxcode "fix the bug"` from your repository.'),
            ]
        tid = task["task_id"]
        if self.active_tab == "output":
            out_lines = _clean_task_output(self.runtime, task)
            result: List[Tuple[str, str]] = []
            for line in out_lines:
                tag = "normal"
                if line.lstrip().startswith("✗"):
                    tag = "red"
                elif line.lstrip().startswith(("✓", "✎")):
                    tag = "green"
                elif line.lstrip().startswith("$ "):
                    tag = "cyan"
                result.append((tag, line))
            return result

        if self.active_tab == "diff":
            try:
                info = _workspace_diff_info(self.runtime, tid)
            except Exception as exc:
                return [("dim", "No diff available yet (%s)." % exc)]
            lines: List[Tuple[str, str]] = []
            if info["patch_text"]:
                for line in info["patch_text"].splitlines():
                    if line.startswith(("+++", "---", "diff --git")):
                        lines.append(("bold", line))
                    elif line.startswith("+"):
                        lines.append(("green", line))
                    elif line.startswith("-"):
                        lines.append(("red", line))
                    elif line.startswith("@@"):
                        lines.append(("cyan", line))
                    else:
                        lines.append(("normal", line))
            if info["untracked_files"]:
                if lines:
                    lines.append(("normal", ""))
                lines.append(("bold", "New files (%d):" % len(info["untracked_files"])))
                for rel in info["untracked_files"]:
                    lines.append(("green", "  + %s" % rel))
            return lines or [("dim", "(no file changes recorded yet)")]

        if self.active_tab == "approvals":
            cards = self._approvals_by_task.get(tid, [])
            if not cards:
                all_pending = [
                    c for clist in self._approvals_by_task.values() for c in clist if c["decision"] is None
                ]
                if all_pending:
                    cards = all_pending
                else:
                    return [
                        ("green", "✓ No pending tool approvals."),
                        ("dim", ""),
                        ("dim", "When an agent requests a gated tool call, an approval card"),
                        ("dim", "appears here so you can press [a] Allow or [x] Deny."),
                    ]
            lines = []
            for card in cards:
                state = card["decision"] or "PENDING"
                badge_tag = "yellow" if state == "PENDING" else ("green" if state == "granted" else "red")
                lines.append(("bold", "╭─ Approval Card [%s] ─────────────────────────" % state.upper()))
                lines.append((badge_tag, "│ Tool:     %s" % card["tool_name"]))
                lines.append(("normal", "│ Task:     %s (%s)" % (_short_id(card["task_id"]), card["approval_id"])))
                args_pretty = json.dumps(card["arguments"], indent=2, sort_keys=True)
                for aline in args_pretty.splitlines()[:12]:
                    lines.append(("cyan", "│   %s" % aline))
                if state == "PENDING":
                    lines.append(("yellow", "│ Action:   [a] Allow   [x] Deny"))
                lines.append(("bold", "╰──────────────────────────────────────────────"))
                lines.append(("normal", ""))
            return lines

        # Tab 4: Info
        cfg = task.get("config") or {}
        usage = self._usage_cache.get(tid) or {}
        icon, label = _plain_status_icon(task)
        lines = [
            ("bold", "Task %s  [%s %s]" % (tid, icon, label)),
            ("normal", "Prompt:   %s" % _task_prompt_text(task)),
            ("normal", "Engine:   %s%s" % (
                cfg.get("fixture") or "unknown",
                (" (%s)" % cfg["model"]) if cfg.get("model") else "",
            )),
            ("normal", "Reason:   %s" % (task.get("reason_code") or "none")),
        ]
        ws = task.get("workspace") or {}
        if ws.get("plan"):
            lines.append(("normal", "Repo:     %s" % ws["plan"]["repository"]))
            lines.append(("dim", "Worktree: %s" % ws["plan"]["path"]))
        if usage.get("turns"):
            cost_str = "free (local)" if usage.get("local_free") else "$%.4f" % usage["cost_usd"]
            lines.append(("normal", ""))
            lines.append(("bold", "Usage & Cost:"))
            lines.append((
                "cyan",
                "  Turns: %d | In: %s (cached: %s) | Out: %s | Est. cost: %s"
                % (
                    usage["turns"],
                    _format_tokens(usage["input_tokens"]),
                    _format_tokens(usage["cached_tokens"]),
                    _format_tokens(usage["output_tokens"]),
                    cost_str,
                ),
            ))
        candidate = task.get("candidate")
        if candidate and candidate.get("checks"):
            lines.append(("normal", ""))
            lines.append(("bold", "Verification (%s):" % candidate.get("verification_state")))
            for chk in candidate["checks"]:
                ok = chk.get("outcome") == "passed"
                elapsed = (chk.get("elapsed_ms") or 0) / 1000.0
                lines.append((
                    "green" if ok else "red",
                    "  %s %s — %s (%.1fs)" % ("✓" if ok else "✗", chk.get("check_id"), chk.get("outcome"), elapsed),
                ))
        return lines

    def header_text(self) -> str:
        repo_part = self.repo.name if self.repo else "all repos"
        cost_part = "$%.3f" % self.total_cost_usd
        parts = [
            "maxcode %s" % VERSION,
            repo_part,
            "Active: %d" % self.active_count,
            "Verified: %d" % self.verified_count,
            "Approvals: %d" % self.pending_approval_count,
            "Tokens: %s (%s)" % (_format_tokens(self.total_tokens), cost_part),
        ]
        return " │ ".join(parts)

    def handle_key(self, key: Any) -> bool:
        """Process one keypress. Returns False when the user wants to quit."""
        if self.prompt_mode:
            if key in ("\x1b", 27):  # ESC
                self.prompt_mode = False
                self.prompt_buffer = ""
                self._set_status("Prompt cancelled.", "info")
                return True
            if key in ("\n", "\r", 10, 13):
                text = self.prompt_buffer
                self.prompt_mode = False
                self.prompt_buffer = ""
                self.submit_new_task(text)
                return True
            if key in ("\x7f", "\b", 8, 127, "KEY_BACKSPACE"):
                self.prompt_buffer = self.prompt_buffer[:-1]
                return True
            if isinstance(key, str) and len(key) == 1 and key.isprintable():
                self.prompt_buffer += key
            return True

        if key in ("q", "Q"):
            return False
        if key == "?":
            self.show_help = not self.show_help
            return True
        if self.show_help and key in ("\x1b", 27, " ", "\n"):
            self.show_help = False
            return True
        if key in ("j", "KEY_DOWN"):
            self.move_selection(1)
        elif key in ("k", "KEY_UP"):
            self.move_selection(-1)
        elif key == "\t":
            self.cycle_tab()
        elif key == "1":
            self.set_tab("output")
        elif key == "2":
            self.set_tab("diff")
        elif key == "3":
            self.set_tab("approvals")
        elif key == "4":
            self.set_tab("info")
        elif key in ("d", "KEY_NPAGE", "]"):
            self.scroll(8)
        elif key in ("u", "KEY_PPAGE", "["):
            self.scroll(-8)
        elif key == "r":
            self.refresh()
            self._set_status("Refreshed.", "info")
        elif key == "n":
            self.prompt_mode = True
            self.prompt_buffer = ""
            self._set_status("Type a new task prompt and press Enter (Esc to cancel).", "info")
        elif key == "a":
            self.decide_top_approval("granted")
        elif key == "x":
            self.decide_top_approval("denied")
        elif key == "v":
            self.verify_selected()
        elif key == "A":
            self.apply_selected()
        elif key == "p":
            self.pr_selected()
        elif key == "c":
            self.cancel_selected()
        return True


def render_plain_snapshot(
    controller: TuiController,
    *,
    width: int = 100,
    height: int = 24,
) -> str:
    """Render a crisp plain-text split-pane snapshot (used by `--once` and non-TTY)."""
    from .ux_cli import _short_id, _task_prompt_text

    width = max(60, width)
    left_w = max(28, min(38, width // 3))
    right_w = width - left_w - 3

    out: List[str] = []
    out.append(controller.header_text()[:width])
    if controller.pending_approval_count:
        out.append(
            ("⚠ %d pending approval(s) — press [a] Allow or [x] Deny (Tab 3:Approvals)"
             % controller.pending_approval_count)[:width]
        )
    out.append("─" * width)

    tabs = "  ".join(
        ("[%s]" % TAB_LABELS[t] if t == controller.active_tab else " %s " % TAB_LABELS[t])
        for t in TABS
    )
    out.append("%-*s │ %s" % (left_w, "TASKS (%d)" % len(controller.tasks), tabs[:right_w]))
    out.append("─" * left_w + "─┼─" + "─" * right_w)

    detail = controller.detail_lines()
    body_rows = max(6, height - 6)
    visible_detail = detail[controller.scroll_offset : controller.scroll_offset + body_rows]

    for row in range(body_rows):
        if row < len(controller.tasks):
            item = controller.tasks[row]
            marker = "▸" if row == controller.selected_index else " "
            icon, _ = _plain_status_icon(item)
            short = _short_id(item["task_id"])
            has_app = any(c["decision"] is None for c in controller._approvals_by_task.get(item["task_id"], []))
            app_flag = "!" if has_app else " "
            prompt = _task_prompt_text(item).replace("\n", " ").strip()
            prefix = "%s%s%s %s " % (marker, icon, app_flag, short)
            avail = max(4, left_w - len(prefix))
            left_cell = (prefix + prompt[:avail]).ljust(left_w)[:left_w]
        else:
            left_cell = " " * left_w

        if row < len(visible_detail):
            right_cell = visible_detail[row][1][:right_w]
        else:
            right_cell = ""
        out.append("%s │ %s" % (left_cell, right_cell))

    out.append("─" * width)
    out.append(controller.status_message[:width])
    out.append(
        "[↑/↓] Select  [Tab/1-4] Pane  [n] New  [a/x] Allow/Deny  [v] Verify  [A] Apply  [p] PR  [c] Cancel  [q] Quit"[:width]
    )
    return "\n".join(out) + "\n"


def _run_curses(controller: TuiController) -> int:
    import curses

    def _safe_add(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = win.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        max_len = w - x - (1 if y == h - 1 else 0)
        if max_len <= 0:
            return
        try:
            win.addnstr(y, x, text, max_len, attr)
        except curses.error:
            pass

    def _main(stdscr: Any) -> int:
        from .ux_cli import _short_id, _task_prompt_text

        curses.curs_set(0)
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_RED, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_CYAN, -1)
        curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_YELLOW)
        stdscr.timeout(350)

        tag_attrs = {
            "normal": 0,
            "dim": curses.A_DIM,
            "bold": curses.A_BOLD,
            "green": curses.color_pair(1),
            "red": curses.color_pair(2),
            "yellow": curses.color_pair(3),
            "cyan": curses.color_pair(4),
        }

        last_refresh = time.monotonic()
        while True:
            now = time.monotonic()
            if now - last_refresh >= 0.75:
                controller.refresh()
                last_refresh = now

            stdscr.erase()
            h, w = stdscr.getmaxyx()
            if h < 8 or w < 44:
                _safe_add(stdscr, 0, 0, "Terminal too small — resize or press q to quit.", curses.A_BOLD)
                stdscr.refresh()
            else:
                # Top header bar
                _safe_add(stdscr, 0, 0, (" " + controller.header_text()).ljust(w), curses.color_pair(5) | curses.A_BOLD)

                row_y = 1
                if controller.pending_approval_count:
                    banner = " ⚠ %d PENDING APPROVAL(S) — Press [a] Allow or [x] Deny (Tab 3:Approvals) " % (
                        controller.pending_approval_count
                    )
                    _safe_add(stdscr, row_y, 0, banner.ljust(w), curses.color_pair(6) | curses.A_BOLD)
                    row_y += 1

                left_w = max(24, min(38, w // 3))
                right_x = left_w + 3
                right_w = max(10, w - right_x)

                # Column titles & tabs
                _safe_add(stdscr, row_y, 0, " TASKS (%d)" % len(controller.tasks), curses.A_BOLD)
                _safe_add(stdscr, row_y, left_w + 1, "│", curses.A_DIM)
                tx = right_x
                for t in TABS:
                    lbl = " %s " % TAB_LABELS[t]
                    attr = (curses.A_REVERSE | curses.A_BOLD) if t == controller.active_tab else curses.A_DIM
                    _safe_add(stdscr, row_y, tx, lbl, attr)
                    tx += len(lbl) + 1
                row_y += 1

                _safe_add(stdscr, row_y, 0, "─" * (left_w + 1) + "┼" + "─" * max(0, w - left_w - 2), curses.A_DIM)
                row_y += 1

                footer_rows = 2
                body_rows = max(1, h - row_y - footer_rows)

                # Left pane: task list
                for idx in range(body_rows):
                    y = row_y + idx
                    _safe_add(stdscr, y, left_w + 1, "│", curses.A_DIM)
                    if idx >= len(controller.tasks):
                        continue
                    item = controller.tasks[idx]
                    icon, _ = _plain_status_icon(item)
                    short = _short_id(item["task_id"])
                    has_app = any(c["decision"] is None for c in controller._approvals_by_task.get(item["task_id"], []))
                    flag = "!" if has_app else " "
                    prompt = _task_prompt_text(item).replace("\n", " ").strip()
                    prefix = " %s%s %s " % (icon, flag, short)
                    line = (prefix + prompt)[:left_w].ljust(left_w)
                    is_sel = idx == controller.selected_index
                    if is_sel:
                        attr = curses.A_REVERSE | curses.A_BOLD
                    elif has_app:
                        attr = curses.color_pair(3) | curses.A_BOLD
                    elif icon == "✓":
                        attr = curses.color_pair(1)
                    elif icon == "✗":
                        attr = curses.color_pair(2)
                    elif icon == "⋯":
                        attr = curses.color_pair(3)
                    else:
                        attr = 0
                    _safe_add(stdscr, y, 0, line, attr)

                # Right pane: detail or help overlay
                if controller.show_help:
                    detail = [
                        ("bold", "Maxcode Terminal UI — Keybindings"),
                        ("normal", ""),
                        ("cyan", "  ↑ / ↓ or j / k   Select task"),
                        ("cyan", "  Tab or 1-4       Switch pane (Output, Diff, Approvals, Info)"),
                        ("cyan", "  u / d / PgUp/Dn  Scroll detail pane"),
                        ("cyan", "  n                Launch a new task in an isolated worktree"),
                        ("cyan", "  a / x            Allow / Deny pending tool approval card"),
                        ("cyan", "  v                Run verification checks on selected task"),
                        ("cyan", "  A (Shift+a)      Apply verified task changes to repo"),
                        ("cyan", "  p                Open verified GitHub PR for selected task"),
                        ("cyan", "  c                Cancel running task"),
                        ("cyan", "  r                Force refresh"),
                        ("cyan", "  q                Quit TUI (background tasks keep running)"),
                        ("normal", ""),
                        ("dim", "Press Esc, Space, or ? to close help."),
                    ]
                else:
                    detail = controller.detail_lines()

                max_scroll = max(0, len(detail) - body_rows)
                controller.scroll_offset = min(controller.scroll_offset, max_scroll)
                visible = detail[controller.scroll_offset : controller.scroll_offset + body_rows]
                for idx, (tag, text) in enumerate(visible):
                    _safe_add(stdscr, row_y + idx, right_x, text[:right_w], tag_attrs.get(tag, 0))

                # Footer: prompt input or status + key legend
                status_y = h - 2
                legend_y = h - 1
                if controller.prompt_mode:
                    curses.curs_set(1)
                    prompt_line = " New task> " + controller.prompt_buffer
                    _safe_add(stdscr, status_y, 0, prompt_line.ljust(w), curses.color_pair(5) | curses.A_BOLD)
                    _safe_add(stdscr, legend_y, 0, " Enter: launch in isolated worktree  │  Esc: cancel", curses.A_DIM)
                else:
                    curses.curs_set(0)
                    st_attr = {
                        "ok": curses.color_pair(1) | curses.A_BOLD,
                        "warn": curses.color_pair(3) | curses.A_BOLD,
                        "err": curses.color_pair(2) | curses.A_BOLD,
                    }.get(controller.status_kind, curses.A_DIM)
                    _safe_add(stdscr, status_y, 0, " " + controller.status_message, st_attr)
                    _safe_add(
                        stdscr,
                        legend_y,
                        0,
                        " [↑/↓]Task [Tab/1-4]Pane [n]New [a/x]Approve/Deny [v]Verify [A]Apply [p]PR [c]Cancel [?]Help [q]Quit",
                        curses.A_DIM,
                    )
                stdscr.refresh()

            try:
                ch = stdscr.get_wch()
            except curses.error:
                continue
            if ch == curses.KEY_RESIZE:
                continue
            key_name: Any = ch
            if isinstance(ch, int):
                special = {
                    curses.KEY_UP: "KEY_UP",
                    curses.KEY_DOWN: "KEY_DOWN",
                    curses.KEY_PPAGE: "KEY_PPAGE",
                    curses.KEY_NPAGE: "KEY_NPAGE",
                    curses.KEY_BACKSPACE: "KEY_BACKSPACE",
                }
                key_name = special.get(ch, ch)
            if not controller.handle_key(key_name):
                return 0

    return int(curses.wrapper(_main))


def launch_tui(
    runtime: Runtime,
    *,
    repo: Optional[Path] = None,
    engine_info: Optional[Dict[str, Any]] = None,
    check_argv: Optional[Sequence[str]] = None,
    sandbox_required: bool = False,
    enable_mcp: bool = True,
    credential_root: Optional[Path] = None,
    pr_options: Optional[Dict[str, Any]] = None,
    once: bool = False,
    out: Optional[TextIO] = None,
) -> int:
    """Launch the interactive `curses` TUI or render a clean plain snapshot when non-TTY / `--once`."""
    stream = out or sys.stdout
    controller = TuiController(
        runtime,
        repo=repo,
        engine_info=engine_info,
        check_argv=check_argv,
        sandbox_required=sandbox_required,
        enable_mcp=enable_mcp,
        credential_root=credential_root,
        pr_options=pr_options,
    )
    is_tty = bool(getattr(stream, "isatty", lambda: False)()) and bool(getattr(sys.stdin, "isatty", lambda: False)())
    if once or not is_tty:
        stream.write(render_plain_snapshot(controller))
        stream.flush()
        return 0
    try:
        return _run_curses(controller)
    except Exception:
        # Clean graceful fallback if terminal lacks curses capabilities.
        stream.write(render_plain_snapshot(controller))
        stream.flush()
        return 0
