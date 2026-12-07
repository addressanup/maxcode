#!/usr/bin/env python3
"""CLI runner for Maxcode's native macOS Swift/Xcode evaluation tasks.

Examples:
  # Inspect the frozen task manifest and digest (zero API calls):
  .venv/bin/python evals/macos-native/run.py --dry-run

  # Analyze a saved JSONL run file:
  .venv/bin/python evals/macos-native/run.py --analyze results.jsonl

  # Run baseline (S0) on all 20 Mac tasks with resumable JSONL output:
  .venv/bin/python evals/macos-native/run.py \\
    --model claude-haiku-5-5 --credential cred-... --setup S0 \\
    --output results.jsonl --resume --max-cost-usd 10.0
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from harness_runtime.eval_runner import (  # noqa: E402
    SETUPS,
    SETUP_DESCRIPTIONS,
    EvalError,
    analyze_results,
    dataset_manifest,
    format_summary,
    load_jsonl,
    run_suite,
    task_directories,
)


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run or analyze Maxcode's native macOS benchmark tasks."
    )
    parser.add_argument(
        "--tasks-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "tasks",
        help="Directory containing task folders (default: evals/macos-native/tasks).",
    )
    parser.add_argument(
        "--task",
        action="append",
        dest="tasks",
        help="Specific task ID to run (may be repeated; default: all tasks).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the frozen task list, dataset digest, and setups without calling any model.",
    )
    parser.add_argument(
        "--analyze",
        type=Path,
        help="Analyze an existing JSONL results file instead of running tasks.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print machine-readable JSON output.",
    )
    parser.add_argument(
        "--model",
        action="append",
        dest="models",
        help="Model profile ID (gpt-6.1-sol or claude-haiku-5-5). May be repeated.",
    )
    parser.add_argument(
        "--credential",
        action="append",
        dest="credentials",
        help="Credential profile ID matching each --model (cred-...). May be repeated.",
    )
    parser.add_argument(
        "--setup",
        action="append",
        dest="setups",
        choices=SETUPS,
        help="Evaluation setup (S0, S1, S2, S3). Defaults to S0.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Path to append JSONL run results.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip (task_id, model, setup) combinations already present in --output.",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=32,
        help="Maximum agent turns per task (default: 32).",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=None,
        help="Override per-task wall-clock budget in seconds.",
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=None,
        help="Stop launching new tasks once cumulative list-price spend reaches this USD cap.",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Optional provider base URL (useful for local mock servers).",
    )
    parser.add_argument(
        "--credential-root",
        type=Path,
        default=None,
        help="Optional credential configuration root directory.",
    )
    parser.add_argument(
        "--sandboxed-grader",
        action="store_true",
        help="Run the post-agent Swift/Xcode verifier inside Maxcode's OS sandbox.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        if args.analyze is not None:
            records = load_jsonl(args.analyze)
            report = analyze_results(records)
            if args.as_json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                print(format_summary(report))
            return 0

        manifest = dataset_manifest(args.tasks_dir, task_ids=args.tasks)
        setups = tuple(args.setups or ("S0",))

        if args.dry_run:
            payload = {
                "dry_run": True,
                "setups": {s: SETUP_DESCRIPTIONS[s] for s in setups},
                "models": args.models or ["gpt-6.1-sol", "claude-haiku-5-5"],
                "dataset": manifest,
            }
            if args.as_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print("Dry run — no model calls made")
                print("Tasks: %d (dataset digest: %s)" % (manifest["task_count"], manifest["dataset_sha256"][:16]))
                print("Setups: %s" % ", ".join(setups))
                for entry in manifest["tasks"]:
                    print("  - %s [%s, %s]: %s" % (
                        entry["id"], entry["category"], entry["toolchain"], entry["title"]))
            return 0

        if not args.models or not args.credentials or len(args.models) != len(args.credentials):
            raise EvalError("Provide matching --model and --credential flags (or pass --dry-run / --analyze).")

        by_id = {directory.name: directory for directory in task_directories(args.tasks_dir)}
        selected_dirs = [by_id[entry["id"]] for entry in manifest["tasks"]]
        pairs = list(zip(args.models, args.credentials))

        def _print_progress(record: dict) -> None:
            if not args.as_json:
                status = "PASS" if record["passed"] else "FAIL"
                print(
                    "[%s] %s | %s | %s | turns=%d tools=%d edited=%s cost=$%.4f (%s)"
                    % (
                        status,
                        record["task_id"],
                        record["model"],
                        record["setup"],
                        record["turns"],
                        record["tool_calls"],
                        "yes" if record["edited"] else "no",
                        record["cost_usd"],
                        record["stop_reason"],
                    ),
                    flush=True,
                )

        summary = run_suite(
            selected_dirs,
            pairs,
            setups,
            output_path=args.output,
            resume=args.resume,
            max_cost_usd=args.max_cost_usd,
            max_steps=args.max_steps,
            timeout_seconds=args.timeout_seconds,
            base_url=args.base_url,
            credential_root=args.credential_root,
            sandboxed_grader=args.sandboxed_grader,
            on_result=_print_progress,
        )
        analysis = analyze_results(summary["results"])
        if args.as_json:
            print(json.dumps({
                "executed": summary["executed"],
                "skipped": summary["skipped"],
                "total_records": summary["total_records"],
                "total_cost_usd": summary["total_cost_usd"],
                "stopped_reason": summary["stopped_reason"],
                "analysis": analysis,
            }, indent=2, sort_keys=True))
        else:
            print("")
            print(format_summary(analysis))
            if summary["stopped_reason"]:
                print("Stopped early: %s" % summary["stopped_reason"])
        return 0
    except EvalError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
