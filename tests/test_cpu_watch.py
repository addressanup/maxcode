import os
import shutil
import tempfile
import unittest
from pathlib import Path

from harness_runtime.cpu_watch import enforce, main, mark, usage_usec, watch


class CpuWatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.group = self.root / "group"
        self.group.mkdir()
        self.stat("usage_usec 100\nuser_usec 60\nsystem_usec 40\n")
        (self.group / "cgroup.kill").write_text("")
        self.ready, self.verdict = self.root / "scope.ready", self.root / "scope.cpu"

    def stat(self, text):
        (self.group / "cpu.stat").write_text(text)

    def test_reads_usage_usec_only(self):
        self.assertEqual(usage_usec(str(self.group)), 100)
        self.stat("user_usec 60\n")
        with self.assertRaises(OSError):
            usage_usec(str(self.group))

    def test_marks_ready_kills_at_the_budget_and_exits_when_the_group_is_gone(self):
        seen = []

        def sleep(seconds):
            seen.append((seconds, (self.group / "cgroup.kill").read_text(), self.verdict.exists()))
            if len(seen) == 2:
                self.stat("usage_usec 500\n")
            if len(seen) == 3:
                shutil.rmtree(self.group)

        self.assertEqual(watch(str(self.group), 500, str(self.ready), str(self.verdict), sleep=sleep), 0)
        self.assertTrue(self.ready.exists())
        self.assertTrue(self.verdict.exists())
        self.assertEqual([entry[1:] for entry in seen], [("", False), ("", False), ("1", True)])
        self.assertEqual(seen[0][0], 0.05)

    def test_a_group_that_is_already_gone_is_not_watched(self):
        shutil.rmtree(self.group)
        self.assertEqual(watch(str(self.group), 1, str(self.ready), str(self.verdict)), 0)
        self.assertFalse(self.ready.exists())
        self.assertFalse(enforce(str(self.group), 1, str(self.verdict)))
        self.assertFalse(self.verdict.exists())

    def test_markers_are_private_and_created_once(self):
        mark(str(self.ready))
        os.chmod(self.ready, 0o600)
        self.ready.write_text("kept")
        mark(str(self.ready))
        self.assertEqual(self.ready.read_text(), "kept")
        mark(str(self.verdict))
        self.assertEqual(self.verdict.stat().st_mode & 0o077, 0)
        self.verdict.unlink()
        self.verdict.symlink_to(self.root / "elsewhere")
        with self.assertRaises(FileExistsError):
            # O_EXCL refuses an existing name, including a planted symlink.
            os.open(str(self.verdict), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        mark(str(self.verdict))
        self.assertFalse((self.root / "elsewhere").exists())

    def test_command_line_entry(self):
        shutil.rmtree(self.group)
        self.assertEqual(main(["--cgroup", str(self.group), "--limit-usec", "5", "--ready", str(self.ready),
                               "--verdict", str(self.verdict)]), 0)


if __name__ == "__main__":
    unittest.main()
