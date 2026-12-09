"""Parallel multi-task execution on the same Git repository.

Runs multiple coding tasks simultaneously in isolated Git worktrees using
Maxcode's real supervisor, verification, apply, and PR pipelines, renders a
live status dashboard, detects overlapping file edits before applying, and
lets the user apply safe changes or open separate verified PRs per task.
"""

from __future__ import annotations

import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from . import verification
from .control import Runtime
from .git_workspace import workspace_request

DONE_SLOT_STATES = frozenset({"passed", "ready", "checks_failed", "failed", "cancelled"})
PASSING_SLOT_STATES = frozenset({"passed", "ready"})


def load_prompts_from_file(path: Path) -> List[str]:
    """Read one prompt per non-empty, non-comment line from `path`."""
    from .ux_cli import UxError

    if not path.is_file():
        raise UxError("Prompt file not found: %s" % path)
    prompts: List[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        prompts.append(line)
    if not prompts:
        raise UxError("Prompt file %s contains no tasks." % path)
    return prompts


def detect_file_overlaps(slots: Sequence[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Return {path: [short_task_ids]} for files modified by 2+ passing tasks."""
    from .ux_cli import _short_id

    owners: Dict[str, List[str]] = {}
    for slot in slots:
        if slot["state"] not in PASSING_SLOT_STATES:
            continue
        short = _short_id(slot["task_id"])
        for rel in slot.get("changed_files") or ():
            owners.setdefault(rel, []).append(short)
    return {rel: ids for rel, ids in sorted(owners.items()) if len(ids) > 1}


def _slot_badge(slot: Dict[str, Any], style: Any) -> str:
    state = slot["state"]
    if state == "passed":
        return style.green("✓ verified")
    if state == "ready":
        return style.cyan("● ready")
    if state == "running":
        return style.yellow("⋯ running")
    if state == "verifying":
        return style.cyan("⋯ verifying")
    if state == "retrying":
        return style.yellow("↻ retrying")
    if state == "queued":
        return style.dim("○ queued")
    if state == "checks_failed":
        return style.red("✗ checks failed")
    if state == "cancelled":
        return style.dim("○ cancelled")
    return style.red("✗ failed")


def _slot_elapsed(slot: Dict[str, Any], now: float) -> str:
    started = slot.get("started_at")
    if started is None:
        return "  --  "
    end = slot.get("finished_at") or now
    return "%5.1fs" % max(0.0, end - started)


def _slot_detail(slot: Dict[str, Any]) -> str:
    state = slot["state"]
    files = slot.get("changed_files") or []
    if state in ("passed", "ready", "checks_failed"):
        count = len(files)
        label = "%d file%s" % (count, "" if count == 1 else "s")
        if slot["max_attempts"] > 1 and slot["attempt"] > 1:
            return "%s (try %d/%d)" % (label, slot["attempt"], slot["max_attempts"])
        return label
    if state in ("running", "retrying", "verifying"):
        if slot["max_attempts"] > 1:
            return "try %d/%d" % (max(1, slot["attempt"]), slot["max_attempts"])
        return "working"
    if state == "queued":
        return "waiting"
    return str(slot.get("reason") or state)[:20]


def _render_dashboard_lines(
    slots: Sequence[Dict[str, Any]],
    *,
    repo_name: str,
    concurrency: int,
    engine_label: str,
    style: Any,
    now: float,
) -> List[str]:
    from .ux_cli import _short_id

    done = sum(1 for s in slots if s["state"] in DONE_SLOT_STATES)
    header = (
        style.bold("maxcode parallel")
        + style.dim(
            " — %d/%d done | %s | repo: %s | max %d concurrent"
            % (done, len(slots), engine_label, repo_name, concurrency)
        )
    )
    lines = [header]
    for slot in slots:
        short = _short_id(slot["task_id"])
        badge = _slot_badge(slot, style)
        elapsed = _slot_elapsed(slot, now)
        detail = _slot_detail(slot)
        prompt = slot["prompt"].replace("\n", " ").strip()
        if len(prompt) > 46:
            prompt = prompt[:43] + "..."
        lines.append(
            "  %d. %s  %-16s  %s  %-16s  %s"
            % (slot["index"], style.bold(short), badge, elapsed, detail, prompt)
        )
    return lines


def run_parallel(
    runtime: Runtime,
    repo: Path,
    prompts: Sequence[str],
    engine_info: Dict[str, Any],
    *,
    check_argv: Optional[Sequence[str]] = None,
    concurrency: int = 3,
    sandbox_required: bool = False,
    until_pass: bool = False,
    max_retries: int = 3,
    fallback_engine: Optional[Dict[str, Any]] = None,
    enable_mcp: bool = True,
    timeout_seconds: int = 600,
    detach: bool = False,
    auto_yes: bool = False,
    no_apply: bool = False,
    open_prs: bool = False,
    pr_draft: bool = False,
    pr_dry_run: bool = False,
    pr_base: Optional[str] = None,
    style: Any,
    out: TextIO,
    prompt_fn: Callable[[str], str] = input,
    credential_root: Optional[Path] = None,
    poll_seconds: float = 0.25,
) -> Tuple[int, List[str]]:
    """Run multiple tasks concurrently in isolated Git worktrees on `repo`."""
    from .ux_cli import (
        TERMINAL_STATES,
        UxError,
        _build_submission_config,
        _format_diff_color,
        _format_failure_feedback,
        _require_retry_room,
        _short_id,
        _workspace_diff_info,
        apply_task,
        build_contract,
        pr_task,
    )

    clean_prompts = [p.strip() for p in prompts if p and p.strip()]
    if not clean_prompts:
        raise UxError('Provide at least one task prompt, e.g. maxcode parallel "task 1" "task 2".')
    if not 1 <= concurrency <= 8:
        raise UxError("--concurrency must be between 1 and 8.")

    contract = build_contract(check_argv)
    if until_pass and contract is None:
        raise UxError(
            '--until-pass needs a test check command (none auto-detected for this repo; pass --check "CMD").'
        )

    max_attempts = 1 + (max_retries if until_pass else 0)
    if until_pass and engine_info["engine"] in ("claude", "codex"):
        for prompt in clean_prompts:
            _require_retry_room(prompt)
    effective_concurrency = min(concurrency, len(clean_prompts))

    slots: List[Dict[str, Any]] = []
    for idx, prompt in enumerate(clean_prompts, 1):
        config = _build_submission_config(
            engine_info,
            prompt,
            contract,
            timeout_seconds=timeout_seconds,
            repo=repo,
            enable_mcp=enable_mcp,
            config_root=credential_root,
            task_description=prompt,
        )
        receipt = runtime.store.submit(
            config,
            idempotency_key="ux-par-%d-%s" % (idx, uuid.uuid4().hex[:10]),
            workspace_request=workspace_request(str(repo)),
            sandbox_required=sandbox_required,
        )
        task_id = str(receipt["snapshot"]["task_id"])
        slots.append(
            {
                "index": idx,
                "task_id": task_id,
                "prompt": prompt,
                "state": "queued",
                "attempt": 0,
                "max_attempts": max_attempts,
                "started_at": None,
                "finished_at": None,
                "proc": None,
                "changed_files": [],
                "reason": None,
                "candidate": None,
            }
        )

    task_ids = [s["task_id"] for s in slots]

    if detach:
        launched = 0
        for slot in slots[:effective_concurrency]:
            runtime.launch(slot["task_id"])
            slot["state"] = "running"
            launched += 1
            if launched < effective_concurrency:
                time.sleep(0.05)
        out.write(
            style.bold("maxcode parallel")
            + " — submitted %d task(s) (%d launched in background)\n"
            % (len(slots), launched)
        )
        for slot in slots:
            out.write(
                "  %d. %s  %-8s  %s\n"
                % (slot["index"], style.bold(_short_id(slot["task_id"])), slot["state"], slot["prompt"])
            )
        if launched < len(slots):
            out.write(
                style.dim(
                    "Note: %d queued task(s) will start once a queue service runs (`harness service start`).\n"
                    % (len(slots) - launched)
                )
            )
        out.write(style.dim("Use `maxcode tasks` or `maxcode attach <id>` to inspect.\n"))
        out.flush()
        return 0, task_ids

    tty_mode = bool(style.enabled)
    rendered_lines = 0
    last_states: Dict[str, Tuple[str, int]] = {}

    def _draw(force: bool = False) -> None:
        nonlocal rendered_lines
        now = time.monotonic()
        if tty_mode:
            lines = _render_dashboard_lines(
                slots,
                repo_name=repo.name,
                concurrency=effective_concurrency,
                engine_label=engine_info["label"],
                style=style,
                now=now,
            )
            if rendered_lines:
                out.write("\033[%dA\033[J" % rendered_lines)
            out.write("\n".join(lines) + "\n")
            out.flush()
            rendered_lines = len(lines)
            return
        if force and not last_states:
            out.write(
                "maxcode parallel — %d task(s) | %s | repo: %s | max %d concurrent\n"
                % (len(slots), engine_info["label"], repo.name, effective_concurrency)
            )
        for slot in slots:
            key = (slot["state"], slot["attempt"])
            if last_states.get(slot["task_id"]) != key:
                last_states[slot["task_id"]] = key
                out.write(
                    "  [%d/%d %s] %s (%s) — %s\n"
                    % (
                        slot["index"],
                        len(slots),
                        _short_id(slot["task_id"]),
                        slot["state"],
                        _slot_detail(slot),
                        slot["prompt"][:60],
                    )
                )
        out.flush()

    def _launch_available() -> None:
        active = sum(
            1 for s in slots if s["state"] in ("running", "retrying", "verifying")
        )
        launched_here = 0
        for slot in slots:
            if active >= effective_concurrency:
                break
            if slot["state"] != "queued":
                continue
            if launched_here > 0:
                time.sleep(0.05)
            slot["attempt"] = 1
            slot["started_at"] = time.monotonic()
            slot["state"] = "running"
            slot["proc"] = runtime.launch(slot["task_id"])
            active += 1
            launched_here += 1

    try:
        _launch_available()
        _draw(force=True)
        while any(s["state"] not in DONE_SLOT_STATES for s in slots):
            for slot in slots:
                if slot["state"] not in ("running", "retrying"):
                    continue
                snap = runtime.status(slot["task_id"])
                run_state = snap["run_state"]
                if run_state not in TERMINAL_STATES:
                    continue
                proc = slot.get("proc")
                if proc is not None:
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    slot["proc"] = None

                if run_state != "finished":
                    slot["state"] = "cancelled" if run_state == "cancelled" else "failed"
                    slot["reason"] = snap.get("reason_code") or run_state
                    slot["finished_at"] = time.monotonic()
                    continue

                info = _workspace_diff_info(runtime, slot["task_id"])
                slot["changed_files"] = sorted(
                    set(info["tracked_files"]) | set(info["untracked_files"])
                )

                if contract is not None:
                    slot["state"] = "verifying"
                    _draw()
                    candidate = verification.verify(runtime, slot["task_id"])
                    slot["candidate"] = candidate
                    if candidate["verification_state"] == "passed":
                        slot["state"] = "passed"
                        slot["finished_at"] = time.monotonic()
                    elif slot["attempt"] < slot["max_attempts"]:
                        feedback = _format_failure_feedback(
                            candidate, slot["attempt"], slot["max_attempts"]
                        )
                        runtime.store.retry_for_fix(
                            slot["task_id"],
                            feedback,
                            idempotency_key="ux-par-retry-%s-%d-%s"
                            % (slot["task_id"], slot["attempt"], uuid.uuid4().hex[:6]),
                        )
                        if (
                            slot["attempt"] == 1
                            and fallback_engine is not None
                            and engine_info["engine"] == "agent"
                            and fallback_engine.get("model")
                            and fallback_engine.get("model") != engine_info.get("model")
                        ):
                            runtime.store.swap_model(
                                slot["task_id"],
                                fallback_engine["model"],
                                credential=fallback_engine["credential"],
                                idempotency_key="ux-par-escalate-%s-%s"
                                % (slot["task_id"], uuid.uuid4().hex[:6]),
                            )
                        slot["attempt"] += 1
                        slot["state"] = "retrying"
                        slot["proc"] = runtime.launch(slot["task_id"])
                    else:
                        slot["state"] = "checks_failed"
                        slot["reason"] = "verification_failed"
                        slot["finished_at"] = time.monotonic()
                else:
                    slot["state"] = "ready"
                    slot["finished_at"] = time.monotonic()

            _launch_available()
            _draw()
            if any(s["state"] not in DONE_SLOT_STATES for s in slots):
                time.sleep(poll_seconds)
    except KeyboardInterrupt:
        out.write("\n")
        out.write(style.yellow("Detached — running tasks continue in the background:\n"))
        for slot in slots:
            out.write("  • %s (%s)\n" % (_short_id(slot["task_id"]), slot["state"]))
        out.write(style.dim("Use `maxcode tasks`, `maxcode attach <id>`, or `maxcode cancel <id>`.\n"))
        out.flush()
        return 0, task_ids

    # Summary + overlap detection
    out.write("\n" + style.bold("Summary:\n"))
    for slot in slots:
        short = _short_id(slot["task_id"])
        files = slot["changed_files"]
        file_note = ", ".join(files[:4]) + ("..." if len(files) > 4 else "") if files else "no file changes"
        out.write(
            "  %d. %s  %-16s  %s  (%s)\n"
            % (slot["index"], style.bold(short), _slot_badge(slot, style), slot["prompt"][:52], file_note)
        )

    overlaps = detect_file_overlaps(slots)
    if overlaps:
        out.write("\n" + style.yellow("⚠ Overlapping file edits detected:\n"))
        for rel, ids in overlaps.items():
            out.write("  • %s edited by %s\n" % (rel, ", ".join(ids)))
        out.write(
            style.dim("  Apply conflicting tasks one at a time, or open separate PRs with `maxcode pr <id>`.\n")
        )
    out.flush()

    passing_with_changes = [
        s for s in slots if s["state"] in PASSING_SLOT_STATES and s["changed_files"]
    ]
    safe_to_apply = [
        s for s in passing_with_changes if not any(f in overlaps for f in s["changed_files"])
    ]
    all_tasks_passed = all(s["state"] in PASSING_SLOT_STATES for s in slots)
    action_failed = False

    if no_apply or (auto_yes and pr_dry_run and not open_prs) or not passing_with_changes:
        if passing_with_changes:
            out.write(
                style.dim(
                    "\nChanges kept safely in isolated worktrees. "
                    "Use `maxcode diff <id>`, `maxcode apply <id>`, or `maxcode pr <id>`.\n"
                )
            )
        out.flush()
        return (0 if all_tasks_passed else 1), task_ids

    if contract is None and (auto_yes or open_prs):
        out.write(style.yellow(
            "\nNo checks ran. Changes stayed in their worktrees; configure a check "
            "or inspect them before applying or opening PRs.\n"
        ))
        out.flush()
        return 1, task_ids

    if open_prs:
        for slot in passing_with_changes:
            out.write("\n" + style.bold("Opening PR for %s...\n" % _short_id(slot["task_id"])))
            out.flush()
            try:
                rc = pr_task(
                    runtime,
                    slot["task_id"],
                    style=style,
                    out=out,
                    base=pr_base,
                    draft=pr_draft,
                    dry_run=pr_dry_run,
                    credential_root=credential_root,
                )
                if rc != 0:
                    action_failed = True
            except UxError as exc:
                out.write(style.red("  ✗ %s\n" % exc))
                action_failed = True
        out.flush()
        return (0 if all_tasks_passed and not action_failed else 1), task_ids

    if auto_yes:
        out.write("\n")
        for slot in safe_to_apply:
            try:
                rc = apply_task(
                    runtime,
                    slot["task_id"],
                    style=style,
                    out=out,
                    credential_root=credential_root,
                )
                if rc != 0:
                    action_failed = True
            except UxError as exc:
                out.write(style.red("  ✗ Could not apply %s: %s\n" % (_short_id(slot["task_id"]), exc)))
                action_failed = True
        skipped = [s for s in passing_with_changes if s not in safe_to_apply]
        if skipped:
            out.write(
                style.yellow(
                    "Skipped %d task(s) with overlapping files (%s) — review with `maxcode diff <id>` or open PRs.\n"
                    % (len(skipped), ", ".join(_short_id(s["task_id"]) for s in skipped))
                )
            )
        out.flush()
        return (0 if all_tasks_passed and not action_failed else 1), task_ids

    if getattr(sys.stdin, "isatty", lambda: False)() or prompt_fn is not input:
        applied_ids: set[str] = set()
        while True:
            remaining_safe = [s for s in safe_to_apply if s["task_id"] not in applied_ids]
            remaining_pass = [s for s in passing_with_changes if s["task_id"] not in applied_ids]
            if not remaining_pass:
                break
            menu = (
                "\nNext: [a]pply safe (%d), [p]r all (%d), [1-%d] diff/apply task, [q]uit: "
                % (len(remaining_safe), len(remaining_pass), len(slots))
            )
            try:
                choice = prompt_fn(menu).strip().lower()
            except (EOFError, KeyboardInterrupt):
                choice = "q"
            if choice in ("", "q", "quit"):
                out.write(style.dim("Remaining tasks kept safely in worktrees.\n"))
                out.flush()
                break
            if choice in ("a", "apply"):
                if not remaining_safe:
                    out.write(style.yellow("No non-overlapping tasks left to auto-apply; inspect by number or open PRs.\n"))
                    out.flush()
                    continue
                for slot in remaining_safe:
                    try:
                        apply_task(
                            runtime, slot["task_id"], style=style, out=out, credential_root=credential_root
                        )
                        applied_ids.add(slot["task_id"])
                    except UxError as exc:
                        out.write(style.red("  ✗ %s: %s\n" % (_short_id(slot["task_id"]), exc)))
                        action_failed = True
                out.flush()
                break
            if choice in ("p", "pr"):
                for slot in remaining_pass:
                    try:
                        pr_task(
                            runtime,
                            slot["task_id"],
                            style=style,
                            out=out,
                            base=pr_base,
                            draft=pr_draft,
                            dry_run=pr_dry_run,
                            credential_root=credential_root,
                        )
                        applied_ids.add(slot["task_id"])
                    except UxError as exc:
                        out.write(style.red("  ✗ %s: %s\n" % (_short_id(slot["task_id"]), exc)))
                        action_failed = True
                out.flush()
                break
            if choice.isdigit() and 1 <= int(choice) <= len(slots):
                slot = slots[int(choice) - 1]
                info = _workspace_diff_info(runtime, slot["task_id"])
                out.write("\n" + style.bold("Task %d (%s):\n" % (slot["index"], _short_id(slot["task_id"]))))
                if info["patch_text"]:
                    out.write(_format_diff_color(info["patch_text"], style))
                if info["untracked_files"]:
                    out.write(style.bold("New files:\n"))
                    for name in info["untracked_files"]:
                        out.write("  + %s\n" % name)
                out.flush()
                if slot["state"] in PASSING_SLOT_STATES and slot["changed_files"]:
                    try:
                        sub = prompt_fn("Apply [y], open PR [p], or back [Enter]? ").strip().lower()
                    except (EOFError, KeyboardInterrupt):
                        sub = ""
                    if sub in ("y", "yes"):
                        try:
                            apply_task(
                                runtime, slot["task_id"], style=style, out=out, credential_root=credential_root
                            )
                            applied_ids.add(slot["task_id"])
                        except UxError as exc:
                            out.write(style.red("  ✗ %s\n" % exc))
                            action_failed = True
                    elif sub in ("p", "pr"):
                        try:
                            pr_task(
                                runtime,
                                slot["task_id"],
                                style=style,
                                out=out,
                                base=pr_base,
                                draft=pr_draft,
                                dry_run=pr_dry_run,
                                credential_root=credential_root,
                            )
                            applied_ids.add(slot["task_id"])
                        except UxError as exc:
                            out.write(style.red("  ✗ %s\n" % exc))
                            action_failed = True
                    out.flush()
                continue
            out.write(style.yellow("Choose a, p, a task number (1-%d), or q.\n" % len(slots)))
            out.flush()
    else:
        out.write(
            style.dim(
                "\nRun `maxcode apply <id>` or `maxcode pr <id>` for any task (or pass --yes / --pr).\n"
            )
        )
        out.flush()

    return (0 if all_tasks_passed and not action_failed else 1), task_ids
