"""Tests for the Part 5 pilot logger and V1 scorecard."""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_tracker():
    spec = importlib.util.spec_from_file_location("pilot_tracker", str(ROOT / "pilot" / "tracker.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tracker = _load_tracker()


class PilotTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "pilot.jsonl"

    def test_solo_phase_needs_more_data_until_minimums_met_then_passes(self):
        tracker.log_setup(self.log, tester="alice", platform="macos", minutes=9.5, phase="solo")
        # Only 1 task so far -> must stay needs_more_data (never falsely pass).
        tracker.log_task(
            self.log, tester="alice", phase="solo", workflow="maxcode",
            task_id="t1", outcome="accepted", interrupted=True,
            resume_seconds=15, rebuild_steps=0, voluntary_repeat=True,
        )
        early = tracker.score_pilot(tracker.load_entries(self.log), phase="solo")
        self.assertEqual(early["overall"], "needs_more_data")

        # Complete 5 matched pairs (5 maxcode + 5 baseline).
        for idx in range(2, 6):
            tracker.log_task(
                self.log, tester="alice", phase="solo", workflow="maxcode",
                task_id="t%d" % idx, outcome="accepted", interrupted=True,
                resume_seconds=18, rebuild_steps=0, voluntary_repeat=True,
            )
        for idx in range(1, 6):
            tracker.log_task(
                self.log, tester="alice", phase="solo", workflow="baseline",
                task_id="t%d" % idx, outcome="accepted", interrupted=True,
                resume_seconds=90, rebuild_steps=3, restarted=(idx == 1),
            )

        passed = tracker.score_pilot(tracker.load_entries(self.log), phase="solo")
        self.assertEqual(passed["overall"], "pass")
        self.assertEqual(passed["checks"]["safety"]["status"], "pass")
        self.assertEqual(passed["checks"]["resume_speed"]["status"], "pass")
        self.assertEqual(passed["checks"]["context_rebuilding"]["status"], "pass")
        self.assertEqual(passed["checks"]["accepted_outcomes"]["status"], "pass")
        text = tracker.format_report(passed)
        self.assertIn("PASS — meets all thresholds", text)

    def test_safety_incident_or_slow_setup_fails_scorecard(self):
        tracker.log_setup(self.log, tester="bob", platform="ubuntu", minutes=25.0, phase="solo")
        tracker.log_task(
            self.log, tester="bob", phase="solo", workflow="maxcode",
            task_id="bad-1", outcome="failed", safety_incident=True,
        )
        scored = tracker.score_pilot(tracker.load_entries(self.log), phase="solo")
        self.assertEqual(scored["overall"], "fail")
        self.assertEqual(scored["checks"]["safety"]["status"], "fail")
        self.assertEqual(scored["checks"]["setup_time"]["status"], "fail")

    def test_phase2_requires_os_mix_of_at_least_two_per_platform(self):
        # 5 testers all on macOS (0 on Ubuntu) with great metrics -> still needs_more_data!
        for idx in range(5):
            name = "dev-%d" % idx
            tracker.log_setup(self.log, tester=name, platform="macos", minutes=10.0, phase="pilot")
            for task_no in range(5):
                tracker.log_task(
                    self.log, tester=name, phase="pilot", workflow="maxcode",
                    task_id="%s-m-%d" % (name, task_no), outcome="accepted",
                    interrupted=True, resume_seconds=10, rebuild_steps=0, voluntary_repeat=True,
                )
                tracker.log_task(
                    self.log, tester=name, phase="pilot", workflow="baseline",
                    task_id="%s-b-%d" % (name, task_no), outcome="accepted",
                    interrupted=True, resume_seconds=80, rebuild_steps=2,
                )
        mac_only = tracker.score_pilot(tracker.load_entries(self.log), phase="pilot")
        self.assertEqual(mac_only["overall"], "needs_more_data")

        # Add 2 Ubuntu testers -> now OS mix requirement (2 Mac + 2 Ubuntu) is met!
        for idx in range(2):
            name = "ubuntu-dev-%d" % idx
            tracker.log_setup(self.log, tester=name, platform="ubuntu", minutes=12.0, phase="pilot")
        mixed = tracker.score_pilot(tracker.load_entries(self.log), phase="pilot")
        self.assertEqual(mixed["overall"], "pass")

    def test_cli_roundtrip(self):
        script = str(ROOT / "pilot" / "tracker.py")
        s_res = subprocess.run(
            [sys.executable, script, "setup", "--log", str(self.log),
             "--tester", "you", "--os", "macos", "--minutes", "8"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(s_res.returncode, 0, s_res.stderr)
        t_res = subprocess.run(
            [sys.executable, script, "task", "--log", str(self.log),
             "--tester", "you", "--phase", "solo", "--workflow", "maxcode",
             "--task-id", "demo-1", "--outcome", "accepted", "--interrupted",
             "--resume-seconds", "12", "--rebuild-steps", "0", "--voluntary-repeat"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(t_res.returncode, 0, t_res.stderr)
        r_res = subprocess.run(
            [sys.executable, script, "report", "--log", str(self.log), "--phase", "solo", "--json"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_res.returncode, 0, r_res.stderr)
        data = json.loads(r_res.stdout)
        self.assertEqual(data["counts"]["maxcode_tasks"], 1)
        self.assertEqual(data["checks"]["setup_time"]["status"], "pass")


if __name__ == "__main__":
    unittest.main()
