"""Explicit host-effect probes, separate from ordinary test qualification."""

import json
import os
import time
import unittest

from launchd_probe import OPT_IN, LaunchdProbe, lock_available, record, wait_for


@unittest.skipUnless(os.environ.get(OPT_IN) == "1", "Native launchd registration is opt-in")
class LaunchdPlatformTests(unittest.TestCase):
    def setUp(self):
        self.probe = LaunchdProbe()
        self.addCleanup(self.probe.close)

    def advancing(self, job, previous=None):
        path = job.directory / "heartbeat.json"
        before = previous if previous is not None else record(path)

        def next_heartbeat():
            current = record(path)
            return current if current and current["sequence"] > before["sequence"] else None

        after = wait_for(next_heartbeat)
        self.assertEqual(after["instance_id"], before["instance_id"])
        self.assertEqual(after["pid"], before["pid"])
        self.assertIs(lock_available(job.directory / "owner.lock"), False)
        return after

    def starts(self, job):
        return [json.loads(line) for line in (job.directory / "starts.jsonl").read_text().splitlines()]

    def test_launcher_return_and_dispatcher_replacement_preserve_owner(self):
        owner = self.probe.start("owner")
        # The launchctl client has exited; a fresh heartbeat proves continuity.
        original = self.advancing(owner)
        dispatcher = self.probe.start("dispatcher")
        self.probe.remove(dispatcher)
        self.assertIs(lock_available(dispatcher.directory / "owner.lock"), True)
        original = self.advancing(owner, original)
        replacement = self.probe.start("dispatcher")
        self.assertNotEqual(replacement.target, dispatcher.target)
        self.advancing(owner, original)
        self.assertEqual(len(self.starts(owner)), 1)

    def test_duplicate_registration_keeps_one_live_owner(self):
        owner = self.probe.start("owner")
        original = self.advancing(owner)
        self.assertNotEqual(self.probe.duplicate(owner), 0)
        self.advancing(owner, original)
        self.assertEqual(len(self.starts(owner)), 1)

    def test_failed_owner_does_not_restart_during_observation_window(self):
        owner = self.probe.start("owner")
        self.advancing(owner)
        (owner.directory / "fail").touch()
        wait_for(lambda: lock_available(owner.directory / "owner.lock") is True)
        last = record(owner.directory / "heartbeat.json")
        # Exceeds launchd's documented default ten-second throttle. This is a
        # finite observation, not proof of every future manager policy/event.
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self.assertEqual(len(self.starts(owner)), 1)
            self.assertEqual(record(owner.directory / "heartbeat.json"), last)
            self.assertIs(lock_available(owner.directory / "owner.lock"), True)
            time.sleep(0.1)


if __name__ == "__main__":
    unittest.main()
