#!/usr/bin/env python3
"""Lightweight logger and V1 scorecard for Maxcode's solo and developer pilots.

Records setup times, real coding tasks (baseline vs Maxcode), interruptions,
and bugs into a plain JSONL file, then scores progress honestly against the
pre-registered thresholds in `pilot/protocol.md`.
"""

import argparse
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

PHASES = ("solo", "pilot")
WORKFLOWS = ("baseline", "maxcode")
OUTCOMES = ("accepted", "failed", "abandoned")
PLATFORMS = ("macos", "ubuntu")

# Pre-registered minimums and pass bars from pilot/protocol.md.
PHASE_MINIMUMS: dict[str, dict[str, int]] = {
    "solo": {"testers": 1, "maxcode_tasks": 5, "baseline_tasks": 5},
    "pilot": {"testers": 5, "maxcode_tasks": 25, "baseline_tasks": 25},
}


class PilotError(ValueError):
    """Raised on invalid pilot log entries or arguments."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def append_entry(log_path: Path, entry: dict[str, Any]) -> dict[str, Any]:
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
        handle.flush()
    return entry


def load_entries(log_path: Path) -> list[dict[str, Any]]:
    path = Path(log_path)
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            text = raw.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except ValueError as exc:
                raise PilotError("Bad JSON on line %d of %s: %s" % (line_no, path, exc)) from exc
            if type(obj) is not dict:
                raise PilotError("Expected JSON object on line %d of %s" % (line_no, path))
            entries.append(obj)
    return entries


def log_setup(
    log_path: Path,
    *,
    tester: str,
    platform: str,
    minutes: float,
    phase: str = "solo",
    issues: str = "",
) -> dict[str, Any]:
    if not tester.strip():
        raise PilotError("tester cannot be empty")
    if platform not in PLATFORMS:
        raise PilotError("platform must be one of %s" % ", ".join(PLATFORMS))
    if phase not in PHASES:
        raise PilotError("phase must be one of %s" % ", ".join(PHASES))
    if minutes < 0:
        raise PilotError("minutes must be >= 0")
    entry = {
        "kind": "setup",
        "timestamp": _now_iso(),
        "phase": phase,
        "tester": tester.strip(),
        "platform": platform,
        "minutes": round(float(minutes), 2),
        "issues": issues.strip(),
    }
    return append_entry(log_path, entry)


def log_task(
    log_path: Path,
    *,
    tester: str,
    phase: str,
    workflow: str,
    task_id: str,
    outcome: str,
    interrupted: bool = False,
    resume_seconds: Optional[float] = None,
    rebuild_steps: int = 0,
    restarted: bool = False,
    voluntary_repeat: bool = False,
    safety_incident: bool = False,
    notes: str = "",
) -> dict[str, Any]:
    if not tester.strip() or not task_id.strip():
        raise PilotError("tester and task_id cannot be empty")
    if phase not in PHASES:
        raise PilotError("phase must be one of %s" % ", ".join(PHASES))
    if workflow not in WORKFLOWS:
        raise PilotError("workflow must be one of %s" % ", ".join(WORKFLOWS))
    if outcome not in OUTCOMES:
        raise PilotError("outcome must be one of %s" % ", ".join(OUTCOMES))
    if resume_seconds is not None and resume_seconds < 0:
        raise PilotError("resume_seconds must be >= 0")
    if rebuild_steps < 0:
        raise PilotError("rebuild_steps must be >= 0")
    entry = {
        "kind": "task",
        "timestamp": _now_iso(),
        "phase": phase,
        "tester": tester.strip(),
        "workflow": workflow,
        "task_id": task_id.strip(),
        "outcome": outcome,
        "interrupted": bool(interrupted),
        "resume_seconds": round(float(resume_seconds), 2) if resume_seconds is not None else None,
        "rebuild_steps": int(rebuild_steps),
        "restarted": bool(restarted),
        "voluntary_repeat": bool(voluntary_repeat),
        "safety_incident": bool(safety_incident),
        "notes": notes.strip(),
    }
    return append_entry(log_path, entry)


def _median_or_none(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return round(float(statistics.median(values)), 2)


def score_pilot(entries: Sequence[dict[str, Any]], *, phase: str = "pilot") -> dict[str, Any]:
    """Score logged entries against the pre-registered thresholds for `phase`."""
    if phase not in PHASES:
        raise PilotError("phase must be one of %s" % ", ".join(PHASES))
    setups = [e for e in entries if e.get("kind") == "setup" and e.get("phase") == phase]
    tasks = [e for e in entries if e.get("kind") == "task" and e.get("phase") == phase]
    maxcode_tasks = [t for t in tasks if t.get("workflow") == "maxcode"]
    baseline_tasks = [t for t in tasks if t.get("workflow") == "baseline"]

    testers = sorted({str(t["tester"]) for t in tasks} | {str(s["tester"]) for s in setups})
    platforms = sorted({str(s["platform"]) for s in setups})
    mins = PHASE_MINIMUMS[phase]

    # Sample-size readiness check.
    enough_data = (
        len(testers) >= mins["testers"]
        and len(maxcode_tasks) >= mins["maxcode_tasks"]
        and len(baseline_tasks) >= mins["baseline_tasks"]
    )
    if phase == "pilot":
        os_counts = {
            plat: len({str(s["tester"]) for s in setups if s.get("platform") == plat})
            for plat in PLATFORMS
        }
        enough_os_mix = all(os_counts[plat] >= 2 for plat in PLATFORMS)
    else:
        os_counts = {
            plat: len({str(s["tester"]) for s in setups if s.get("platform") == plat})
            for plat in PLATFORMS
        }
        enough_os_mix = True

    safety_incidents = sum(1 for t in maxcode_tasks if t.get("safety_incident"))
    setup_median = _median_or_none([float(s["minutes"]) for s in setups])

    mc_resumes = [
        float(t["resume_seconds"])
        for t in maxcode_tasks
        if t.get("interrupted") and t.get("resume_seconds") is not None
    ]
    bl_resumes = [
        float(t["resume_seconds"])
        for t in baseline_tasks
        if t.get("interrupted") and t.get("resume_seconds") is not None
    ]
    mc_resume_med = _median_or_none(mc_resumes)
    bl_resume_med = _median_or_none(bl_resumes)

    mc_rebuild_med = _median_or_none(
        [float(t.get("rebuild_steps") or 0) for t in maxcode_tasks if t.get("interrupted")]
    )
    bl_rebuild_med = _median_or_none(
        [float(t.get("rebuild_steps") or 0) for t in baseline_tasks if t.get("interrupted")]
    )

    mc_interrupted = [t for t in maxcode_tasks if t.get("interrupted")]
    bl_interrupted = [t for t in baseline_tasks if t.get("interrupted")]
    mc_restart_rate = (
        round(sum(1 for t in mc_interrupted if t.get("restarted")) / float(len(mc_interrupted)), 4)
        if mc_interrupted
        else None
    )
    bl_restart_rate = (
        round(sum(1 for t in bl_interrupted if t.get("restarted")) / float(len(bl_interrupted)), 4)
        if bl_interrupted
        else None
    )

    mc_accept_rate = (
        round(
            sum(1 for t in maxcode_tasks if t.get("outcome") == "accepted")
            / float(len(maxcode_tasks)),
            4,
        )
        if maxcode_tasks
        else None
    )
    bl_accept_rate = (
        round(
            sum(1 for t in baseline_tasks if t.get("outcome") == "accepted")
            / float(len(baseline_tasks)),
            4,
        )
        if baseline_tasks
        else None
    )

    mc_testers = {str(t["tester"]) for t in maxcode_tasks}
    repeat_testers = {str(t["tester"]) for t in maxcode_tasks if t.get("voluntary_repeat")}
    repeat_rate = (
        round(len(repeat_testers) / float(len(mc_testers)), 4) if mc_testers else None
    )

    def _status(condition: Optional[bool]) -> str:
        if condition is None:
            return "needs_more_data"
        return "pass" if condition else "fail"

    checks: dict[str, dict[str, Any]] = {}

    checks["safety"] = {
        "status": "pass" if safety_incidents == 0 else "fail",
        "value": safety_incidents,
        "target": "0 incidents",
    }

    checks["setup_time"] = {
        "status": _status(None if setup_median is None else setup_median <= 15.0),
        "value_minutes": setup_median,
        "target": "<= 15 minutes",
    }

    if mc_resume_med is None:
        resume_ok: Optional[bool] = None
    elif bl_resume_med is not None and bl_resume_med > 0:
        resume_ok = (mc_resume_med <= 30.0) or (mc_resume_med <= 0.70 * bl_resume_med)
    else:
        resume_ok = mc_resume_med <= 30.0
    checks["resume_speed"] = {
        "status": _status(resume_ok),
        "maxcode_seconds": mc_resume_med,
        "baseline_seconds": bl_resume_med,
        "target": ">= 30% faster than baseline (or <= 30s)",
    }

    if mc_rebuild_med is None:
        rebuild_ok: Optional[bool] = None
    elif bl_rebuild_med is not None:
        rebuild_ok = (mc_rebuild_med <= 1.0) and (
            mc_rebuild_med < bl_rebuild_med or (mc_rebuild_med == 0.0 and bl_rebuild_med == 0.0)
        )
    else:
        rebuild_ok = mc_rebuild_med <= 1.0
    checks["context_rebuilding"] = {
        "status": _status(rebuild_ok),
        "maxcode_steps": mc_rebuild_med,
        "baseline_steps": bl_rebuild_med,
        "target": "<= 1 step and lower than baseline",
    }

    if mc_restart_rate is None:
        restart_ok: Optional[bool] = None
    elif bl_restart_rate is not None:
        restart_ok = (mc_restart_rate <= 0.10) and (mc_restart_rate <= bl_restart_rate)
    else:
        restart_ok = mc_restart_rate <= 0.10
    checks["lost_or_restarted"] = {
        "status": _status(restart_ok),
        "maxcode_rate": mc_restart_rate,
        "baseline_rate": bl_restart_rate,
        "target": "<= 10% and no worse than baseline",
    }

    if mc_accept_rate is None:
        accept_ok: Optional[bool] = None
    elif bl_accept_rate is not None:
        accept_ok = (mc_accept_rate >= 0.70) and (mc_accept_rate >= bl_accept_rate - 0.05)
    else:
        accept_ok = mc_accept_rate >= 0.70
    checks["accepted_outcomes"] = {
        "status": _status(accept_ok),
        "maxcode_rate": mc_accept_rate,
        "baseline_rate": bl_accept_rate,
        "target": ">= 70% and within 5 pts of baseline",
    }

    checks["voluntary_repeat_use"] = {
        "status": _status(None if repeat_rate is None else repeat_rate >= 0.60),
        "rate": repeat_rate,
        "target": ">= 60% of testers",
    }

    statuses = [c["status"] for c in checks.values()]
    if "fail" in statuses:
        overall = "fail"
    elif not enough_data or not enough_os_mix or "needs_more_data" in statuses:
        overall = "needs_more_data"
    else:
        overall = "pass"

    return {
        "phase": phase,
        "overall": overall,
        "counts": {
            "testers": len(testers),
            "required_testers": mins["testers"],
            "os_testers": os_counts,
            "platforms_seen": platforms,
            "maxcode_tasks": len(maxcode_tasks),
            "required_maxcode_tasks": mins["maxcode_tasks"],
            "baseline_tasks": len(baseline_tasks),
            "required_baseline_tasks": mins["baseline_tasks"],
            "setup_logs": len(setups),
        },
        "checks": checks,
    }


def format_report(scorecard: dict[str, Any]) -> str:
    counts = scorecard["counts"]
    banner = {
        "pass": "PASS — meets all thresholds",
        "fail": "FAIL — one or more thresholds missed",
        "needs_more_data": "IN PROGRESS — needs more logged data",
    }[scorecard["overall"]]
    lines = [
        "Pilot Scorecard (%s phase): %s" % (scorecard["phase"], banner),
        "Progress: %d/%d testers | %d/%d Maxcode tasks | %d/%d baseline tasks"
        % (
            counts["testers"],
            counts["required_testers"],
            counts["maxcode_tasks"],
            counts["required_maxcode_tasks"],
            counts["baseline_tasks"],
            counts["required_baseline_tasks"],
        ),
        "",
    ]
    labels = {
        "safety": "Data & secret safety",
        "setup_time": "Setup time",
        "resume_speed": "Resume speed",
        "context_rebuilding": "Re-explain steps",
        "lost_or_restarted": "Lost / restarted tasks",
        "accepted_outcomes": "Accepted outcomes",
        "voluntary_repeat_use": "Voluntary repeat use",
    }
    tag = {"pass": "PASS", "fail": "FAIL", "needs_more_data": "WAIT"}
    for key, label in labels.items():
        item = scorecard["checks"][key]
        lines.append("  [%s] %s — target: %s" % (tag[item["status"]], label, item["target"]))
    return "\n".join(lines)


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Maxcode pilot logger and scorecard.")
    sub = parser.add_subparsers(dest="command", required=True)

    setup_p = sub.add_parser("setup", help="Log a tester's one-time setup time and friction.")
    setup_p.add_argument("--log", type=Path, required=True, help="Path to pilot JSONL log file.")
    setup_p.add_argument("--tester", required=True, help="Tester name or handle.")
    setup_p.add_argument("--os", dest="platform", required=True, choices=PLATFORMS)
    setup_p.add_argument("--minutes", type=float, required=True, help="Minutes from install to first run.")
    setup_p.add_argument("--phase", default="solo", choices=PHASES)
    setup_p.add_argument("--issues", default="", help="Optional setup issues or friction notes.")

    task_p = sub.add_parser("task", help="Log one completed or abandoned coding task.")
    task_p.add_argument("--log", type=Path, required=True, help="Path to pilot JSONL log file.")
    task_p.add_argument("--tester", required=True)
    task_p.add_argument("--phase", default="solo", choices=PHASES)
    task_p.add_argument("--workflow", required=True, choices=WORKFLOWS)
    task_p.add_argument("--task-id", required=True)
    task_p.add_argument("--outcome", required=True, choices=OUTCOMES)
    task_p.add_argument("--interrupted", action="store_true")
    task_p.add_argument("--resume-seconds", type=float, default=None)
    task_p.add_argument("--rebuild-steps", type=int, default=0)
    task_p.add_argument("--restarted", action="store_true")
    task_p.add_argument("--voluntary-repeat", action="store_true")
    task_p.add_argument("--safety-incident", action="store_true")
    task_p.add_argument("--notes", default="")

    rep_p = sub.add_parser("report", help="Score the pilot log against V1 thresholds.")
    rep_p.add_argument("--log", type=Path, required=True, help="Path to pilot JSONL log file.")
    rep_p.add_argument("--phase", default="solo", choices=PHASES)
    rep_p.add_argument("--json", action="store_true", dest="as_json")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        if args.command == "setup":
            entry = log_setup(
                args.log,
                tester=args.tester,
                platform=args.platform,
                minutes=args.minutes,
                phase=args.phase,
                issues=args.issues,
            )
            print("Logged setup for %s (%s, %.1f min)" % (entry["tester"], entry["platform"], entry["minutes"]))
            return 0
        if args.command == "task":
            entry = log_task(
                args.log,
                tester=args.tester,
                phase=args.phase,
                workflow=args.workflow,
                task_id=args.task_id,
                outcome=args.outcome,
                interrupted=args.interrupted,
                resume_seconds=args.resume_seconds,
                rebuild_steps=args.rebuild_steps,
                restarted=args.restarted,
                voluntary_repeat=args.voluntary_repeat,
                safety_incident=args.safety_incident,
                notes=args.notes,
            )
            print("Logged %s task '%s' (%s)" % (entry["workflow"], entry["task_id"], entry["outcome"]))
            return 0
        entries = load_entries(args.log)
        scorecard = score_pilot(entries, phase=args.phase)
        if args.as_json:
            print(json.dumps(scorecard, indent=2, sort_keys=True))
        else:
            print(format_report(scorecard))
        return 0
    except PilotError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
