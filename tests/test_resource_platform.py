"""Native feasibility evidence, not a runtime resource-enforcement backend."""

import errno
import json
import os
import resource
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "Native Linux/macOS resource probes")
class ResourcePlatformTests(unittest.TestCase):
    def setUp(self):
        self.limits = {
            key: resource.getrlimit(key) for key in
            (resource.RLIMIT_CORE, resource.RLIMIT_CPU, resource.RLIMIT_RSS,
             resource.RLIMIT_FSIZE, resource.RLIMIT_NPROC)
        }

    def tearDown(self):
        self.assertEqual({key: resource.getrlimit(key) for key in self.limits}, self.limits)

    def probe(self, mode, *, expected_returncode=0, count=1):
        with tempfile.TemporaryDirectory(prefix="maxcode-resource-probe-") as directory:
            process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).with_name("resource_limit_worker.py")), mode],
                cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True, close_fds=True,
                env={"PATH": os.defpath, "LANG": "C", "PYTHONDONTWRITEBYTECODE": "1"})
            try:
                output, error = process.communicate(timeout=40)
                self.assertEqual(process.returncode, expected_returncode, (output, error))
                self.assertEqual(error, b"")
                self.assertLessEqual(len(output), 4096)
                records = [json.loads(line) for line in output.splitlines()]
                self.assertEqual(len(records), count, records)
                self.assertFalse(list(Path(directory).glob("core*")))
                return records[0] if count == 1 else records
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)

    def test_soft_cpu_limit_delivers_its_default_termination_signal(self):
        report = self.probe("cpu-soft", expected_returncode=-signal.SIGXCPU)
        self.assertEqual(report, {"kind": "cpu-soft-ready", "effective": [1, 2]})

    def test_ignoring_soft_cpu_signal_exposes_the_native_hard_limit_behavior(self):
        ready = {"kind": "cpu-hard-ready", "effective": [1, 2]}
        if sys.platform == "linux":
            self.assertEqual(self.probe("cpu-hard", expected_returncode=-signal.SIGKILL), ready)
        else:
            # Measured Darwin behavior: passing three CPU seconds with a hard
            # value of two. This is not an assertion about infinite execution.
            records = self.probe("cpu-hard", count=2)
            self.assertEqual(records[0], ready)
            self.assertEqual(records[1]["kind"], "cpu-hard-completed")
            self.assertEqual(records[1]["effective"], [1, 2])
            self.assertGreaterEqual(records[1]["cpu_seconds"], 3)

    def test_inherited_cpu_limit_is_not_a_cumulative_descendant_budget(self):
        report = self.probe("cpu-tree")
        self.assertEqual(report["kind"], "cpu-tree")
        self.assertEqual(report["effective"], [2, 2])
        self.assertEqual(len(report["children"]), 3)
        for child in report["children"]:
            self.assertEqual(child["kind"], "cpu-child")
            self.assertEqual(child["effective"], report["effective"])
            self.assertGreaterEqual(child["cpu_seconds"], 0.8)
            self.assertLess(child["cpu_seconds"], 2)
        self.assertGreater(report["reaped_child_cpu_seconds"], 2)

    def test_rss_request_exposes_native_alias_or_unenforced_growth(self):
        report = self.probe("memory")
        mib = 1024 * 1024
        if sys.platform == "darwin":
            # On this Mac profile RSS is the AS alias. A value just above the
            # resident high-water mark is rejected, not installed as an RSS cap.
            limit = report["peak_before_bytes"] + 8 * mib
            self.assertEqual(report["kind"], "rss-rejected")
            self.assertEqual(report["requested"], [limit, limit])
            self.assertEqual(report["original"], report["after"])
            self.assertEqual(report["error_type"], "ValueError")
            self.assertTrue(report["rss_aliases_as"])
            return
        limit = report["resident_before_bytes"] + 8 * mib
        self.assertEqual(report["kind"], "rss")
        self.assertEqual(report["effective"], [limit, limit])
        self.assertEqual(report["allocation_bytes"], 32 * mib)
        self.assertEqual(report["checksum"], 17 * report["touched_pages"])
        self.assertGreater(report["resident_after_bytes"], limit)
        self.assertGreater(report["peak_after_bytes"], limit)

    def test_file_size_limit_is_enforced_per_file_not_aggregate_allocated_storage(self):
        report = self.probe("disk")
        limit = 32 * 1024
        self.assertEqual(report["kind"], "fsize")
        self.assertEqual(report["effective"], [limit, limit])
        self.assertEqual(report["sizes"], [limit, limit])
        self.assertGreater(sum(report["allocated_bytes"]), limit)
        self.assertEqual(report["overflow_errno"], errno.EFBIG)
        self.assertTrue(report["contents_preserved"])

    @unittest.skipIf(os.getuid() == 0 or os.geteuid() == 0, "Root is exempt from user process limits")
    def test_user_process_limit_counts_processes_outside_the_helper_tree(self):
        # The runner and helper already share the real UID. A new child would
        # fit a tree limit of two, but exceed a user-wide count of two. This
        # needs no fork bomb, separate account or host process-limit changes.
        report = self.probe("processes")
        self.assertEqual(report["kind"], "nproc")
        self.assertEqual(report["effective"], [2, 2])
        self.assertEqual(report["real_uid"], os.getuid())
        self.assertEqual(report["baseline"], {"kind": "noop", "real_uid": os.getuid()})
        self.assertIsNone(report["created"])
        self.assertEqual(report["denied_errno"], errno.EAGAIN)


if __name__ == "__main__":
    unittest.main()
