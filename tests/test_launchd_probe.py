"""Local checks for the probe; mocked manager results are not native evidence."""

import fcntl
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from launchd_probe import (ENVIRONMENT, OPT_IN, QUERY_NOT_FOUND, LaunchdProbe,
                           ProbeError, lock_available, record, wait_for)


class LaunchdProbeGuardTests(unittest.TestCase):
    def test_default_and_invalid_opt_in_do_not_query_or_create_files(self):
        with (patch("launchd_probe.preflight") as query,
              patch("launchd_probe.tempfile.mkdtemp") as allocate):
            for value in (None, "", "true", "0"):
                with self.subTest(value=value), patch.dict(os.environ):
                    os.environ.pop(OPT_IN, None)
                    if value is not None:
                        os.environ[OPT_IN] = value
                    with self.assertRaises(ProbeError):
                        LaunchdProbe()
            query.assert_not_called()
            allocate.assert_not_called()

    def test_opted_in_unavailable_platform_or_manager_fails_instead_of_skipping(self):
        with (patch.dict(os.environ, {OPT_IN: "1"}),
              patch("launchd_probe.tempfile.mkdtemp") as allocate,
              patch("launchd_probe.preflight", return_value={
                  "manager": "launchd", "manager_reachable": False, "probe_reason_code": "not_reachable"}) as query):
            with patch("launchd_probe.sys.platform", "linux"), self.assertRaises(ProbeError):
                LaunchdProbe()
            query.assert_not_called()
            with patch("launchd_probe.sys.platform", "darwin"), self.assertRaisesRegex(ProbeError, "not_reachable"):
                LaunchdProbe()
            allocate.assert_not_called()

    def test_observations_do_not_create_missing_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing"
            self.assertIsNone(record(path))
            self.assertIsNone(lock_available(path))
            self.assertFalse(path.exists())
        with self.assertRaises(ProbeError):
            wait_for(lambda: False, seconds=0)


class LaunchdProbeDriverTests(unittest.TestCase):
    def setUp(self):
        self.registered = set()
        self.bootstrap_failure = None
        self.removal_failure = False
        self.query_failure = None
        self.observed_attempt = None
        # Keep every manager call mocked, including addCleanup after assertions.
        for patcher in (
                patch.dict(os.environ, {OPT_IN: "1", "PROVIDER_KEY": "secret-marker"}),
                patch("launchd_probe.sys.platform", "darwin"),
                patch("launchd_probe.preflight", return_value={"manager": "launchd", "manager_reachable": True}),
                patch("launchd_probe.subprocess.run", side_effect=self.manager)):
            started = patcher.start()
            self.addCleanup(patcher.stop)
        self.manager_call = started
        self.probe = LaunchdProbe()
        self.addCleanup(self.probe.close)

    def manager(self, command, **kwargs):
        self.assertEqual(command[0], "/bin/launchctl")
        self.assertEqual(kwargs, {
            "env": ENVIRONMENT, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL, "close_fds": True, "timeout": 5, "check": False})
        action = command[1]
        if action == "print":
            code = (self.query_failure if self.query_failure is not None else
                    0 if command[2] in self.registered else QUERY_NOT_FOUND)
        elif action == "bootstrap":
            self.assertEqual(command[2], self.probe.domain)
            path = Path(command[3])
            configuration = plistlib.loads(path.read_bytes())
            target = command[2] + "/" + configuration["Label"]
            self.observed_attempt = any(item.target == target for item in self.probe.jobs)
            if self.bootstrap_failure == "timeout_before_effect":
                raise subprocess.TimeoutExpired(command, 5)
            if target in self.registered:
                return SimpleNamespace(returncode=5)
            self.registered.add(target)
            if self.bootstrap_failure == "reject":
                return SimpleNamespace(returncode=5)
            if self.bootstrap_failure == "timeout_after_effect":
                raise subprocess.TimeoutExpired(command, 5)
            if self.bootstrap_failure == "error":
                raise OSError("secret-marker")
            (path.parent / "heartbeat.json").write_text(json.dumps({"instance_id": "mock", "pid": 1, "sequence": 1}))
            code = 0
        elif action == "bootout":
            self.assertIn(command[2], self.registered)
            if self.removal_failure:
                code = 5
            else:
                self.registered.remove(command[2])
                code = 0
        else:
            self.fail("Unexpected manager action: " + action)
        return SimpleNamespace(returncode=code)

    def test_jobs_use_private_files_fixed_foreground_worker_and_no_restart_or_environment_inheritance(self):
        owner = self.probe.start("owner")
        dispatcher = self.probe.start("dispatcher")
        self.assertNotEqual(owner.target, dispatcher.target)
        self.assertTrue(self.observed_attempt)
        self.assertEqual(self.probe.directory.stat().st_mode & 0o777, 0o700)
        for job in (owner, dispatcher):
            config = plistlib.loads(job.plist.read_bytes())
            self.assertTrue(job.target.startswith(self.probe.domain + "/org.maxcode.probe."))
            self.assertEqual(job.plist.stat().st_mode & 0o777, 0o600)
            self.assertEqual(config["ProgramArguments"], [
                "/usr/bin/env", "-i", "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "LANG=C", "LC_ALL=C",
                str(Path(sys.executable).resolve()), "-I", str(self.probe.worker), str(job.directory)])
            self.assertEqual(set(config), {
                "Label", "ProgramArguments", "WorkingDirectory", "RunAtLoad", "KeepAlive",
                "AbandonProcessGroup", "ExitTimeOut", "Umask", "StandardInPath", "StandardOutPath", "StandardErrorPath"})
            self.assertTrue(config["RunAtLoad"])
            self.assertFalse(config["KeepAlive"])
            self.assertFalse(config["AbandonProcessGroup"])
            self.assertEqual(config["ExitTimeOut"], 3)
            self.assertEqual(config["Umask"], 0o077)
            self.assertNotIn("secret-marker", str(config))
        self.assertEqual(self.probe.worker.read_bytes(), Path(__file__).with_name("launchd_probe_worker.py").read_bytes())
        self.probe.close()
        self.assertFalse(self.registered)
        self.assertFalse(self.probe.directory.exists())
        self.probe.close()  # Cleanup is idempotent after confirmed removal.

    def test_failed_and_unknown_registration_retains_exact_attempt_for_cleanup_without_retry(self):
        for failure in ("reject", "timeout_after_effect", "error"):
            with self.subTest(failure=failure):
                self.bootstrap_failure = failure
                before = self.manager_call.call_count
                with self.assertRaises(ProbeError) as caught:
                    self.probe.start("owner")
                self.assertNotIn("secret-marker", str(caught.exception))
                self.assertTrue(self.observed_attempt)
                self.assertEqual(self.manager_call.call_count - before, 2)  # Query, then one attempt.
                job = self.probe.jobs[-1]
                self.probe.remove(job)
                self.assertIn(job, self.probe.removed)
        self.assertFalse(self.registered)

    def test_duplicate_rejected_and_only_current_handles_can_be_removed(self):
        owner = self.probe.start("owner")
        self.assertEqual(self.probe.duplicate(owner), 5)
        self.assertEqual(len(self.probe.jobs), 1)
        before = self.manager_call.call_count
        with self.assertRaises(ProbeError):
            self.probe.remove(replace(owner))
        with self.assertRaises(FrozenInstanceError):
            owner.target = "gui/501/unrelated"
        self.assertEqual(self.manager_call.call_count, before)
        self.probe.remove(owner)
        with self.assertRaises(ProbeError):
            self.probe.remove(owner)

    def test_unconfirmed_new_label_never_registers_and_invalid_role_never_queries(self):
        self.query_failure = 5
        with self.assertRaises(ProbeError):
            self.probe.start("owner")
        self.assertEqual(self.probe.jobs, [])
        self.assertEqual(self.manager_call.call_count, 1)
        with self.assertRaises(ProbeError):
            self.probe.start("arbitrary-command")
        self.assertEqual(self.manager_call.call_count, 1)

    def test_cleanup_failure_retains_files_and_reports_every_attempted_target(self):
        jobs = [self.probe.start(role) for role in ("owner", "dispatcher")]
        self.removal_failure = True
        try:
            with self.assertRaises(ProbeError) as caught:
                self.probe.close()
            self.assertIn(str(self.probe.directory), str(caught.exception))
            for job in jobs:
                self.assertIn(job.target, str(caught.exception))
                self.assertTrue((job.directory / "stop").exists())
                self.assertTrue(job.plist.exists())
                self.assertNotIn(job, self.probe.removed)
            self.assertEqual(len(self.registered), 2)
        finally:
            self.removal_failure = False

    def test_unrecognized_absence_cannot_count_as_confirmed_removal(self):
        job = self.probe.start("owner")
        self.query_failure = 5
        try:
            with self.assertRaises(ProbeError):
                self.probe.remove(job)
            self.assertNotIn(job, self.probe.removed)
            self.assertIn(job.target, self.registered)
        finally:
            self.query_failure = None

    def test_unacknowledged_absent_job_keeps_files_until_delayed_registration_is_removed(self):
        self.bootstrap_failure = "timeout_before_effect"
        with self.assertRaises(ProbeError):
            self.probe.start("owner")
        job = self.probe.jobs[-1]
        with self.assertRaisesRegex(ProbeError, "Cleanup unconfirmed"):
            self.probe.close()
        self.assertTrue(job.plist.exists())
        self.assertNotIn(job, self.probe.removed)
        self.assertFalse(self.probe.closed)
        self.assertEqual(sum(call.args[0][1] == "bootstrap" for call in self.manager_call.call_args_list), 1)
        # Simulate the delayed server-side effect. Cleanup removes this exact
        # observed registration without ever submitting its launch again.
        self.registered.add(job.target)
        self.probe.close()
        self.assertFalse(self.registered)
        self.assertFalse(self.probe.directory.exists())

    def test_manager_removal_without_fixture_lock_release_retains_cleanup_uncertainty(self):
        job = self.probe.start("owner")
        (job.directory / "starts.jsonl").write_text('{"instance_id":"mock"}\n')
        with (job.directory / "owner.lock").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (patch("launchd_probe.wait_for", side_effect=lambda check: wait_for(check, seconds=0)),
                  self.assertRaises(ProbeError)):
                self.probe.remove(job)
            self.assertNotIn(job, self.probe.removed)
            self.assertNotIn(job.target, self.registered)
            self.assertTrue(job.directory.exists())
        self.probe.remove(job)
        self.assertIn(job, self.probe.removed)


class LaunchdProbeWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-launchd-worker-test-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.worker = self.directory / "worker.py"
        shutil.copyfile(Path(__file__).with_name("launchd_probe_worker.py"), self.worker)

    def launch(self):
        process = subprocess.Popen(
            [sys.executable, "-I", str(self.worker), str(self.directory)],
            env=ENVIRONMENT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True)

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

        self.addCleanup(cleanup)
        return process

    def test_worker_holds_actual_lock_and_releases_on_cooperative_stop(self):
        child = self.launch()
        first = wait_for(lambda: record(self.directory / "heartbeat.json"))
        self.assertEqual(first["pid"], child.pid)
        self.assertIs(lock_available(self.directory / "owner.lock"), False)
        self.assertIsNone(child.poll())
        (self.directory / "stop").touch()
        self.assertEqual(child.wait(timeout=5), 0)
        self.assertIs(lock_available(self.directory / "owner.lock"), True)
        self.assertEqual(record(self.directory / "exit.json")["instance_id"], first["instance_id"])

    def test_failure_exits_nonzero_releases_lock_and_has_one_start(self):
        child = self.launch()
        wait_for(lambda: record(self.directory / "heartbeat.json"))
        (self.directory / "fail").touch()
        self.assertEqual(child.wait(timeout=5), 23)
        self.assertIs(lock_available(self.directory / "owner.lock"), True)
        self.assertFalse((self.directory / "exit.json").exists())
        self.assertEqual(len((self.directory / "starts.jsonl").read_text().splitlines()), 1)

    def test_a_second_worker_cannot_claim_the_fixture_lock(self):
        first = self.launch()
        original = wait_for(lambda: record(self.directory / "heartbeat.json"))
        second = self.launch()
        self.assertNotEqual(second.wait(timeout=5), 0)
        self.assertIsNone(first.poll())
        self.assertIs(lock_available(self.directory / "owner.lock"), False)
        self.assertEqual(record(self.directory / "heartbeat.json")["instance_id"], original["instance_id"])
        self.assertEqual(len((self.directory / "starts.jsonl").read_text().splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
