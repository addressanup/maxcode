"""Native Xcode diagnostic fixture: probe, pinned launch, check evidence."""

import base64
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_runtime import xcode, xcode_fixture
from harness_runtime.control import Runtime
from harness_runtime.supervisor import supervise
from harness_state import InvalidSnapshot

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_providers import invoke

PROCESS_TIMEOUT = 60


class XcodeFixtureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.directory.name)
        self.store = self.runtime.store
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def stub(self, body, name):
        path = self.root / name
        # The child's PATH is os.defpath; env-based shebangs miss python3 in
        # /usr/local/bin, so pin the interpreter that runs the suite.
        path.write_text("#!" + sys.executable + "\n" + body)
        path.chmod(0o755)
        return str(path)

    def toolchain(self):
        xcodebuild = self.stub(
            "print('Xcode 27.0')\nprint('Build version 27A266a')\n", "xcodebuild")
        xcode_select = self.stub(
            "print('/Applications/Xcode.app/Contents/Developer')\n", "xcode-select")
        swiftc = self.stub(
            "import sys\n"
            "if sys.argv[1] == '--version':\n"
            "    print('swift-driver version: 1.0 Apple Swift 6.2')\n"
            "else:\n"
            "    # Emulate swiftc -o OUT SRC: write a runnable stub binary.\n"
            "    out = sys.argv[sys.argv.index('-o') + 1]\n"
            "    open(out, 'w').write('#!%s\\nprint(\"xcode-check True\")\\n' % sys.executable)\n"
            "    import os as _os\n"
            "    _os.chmod(out, 0o755)\n", "swiftc")
        return {"available": True, "schema_version": 1, "platform": "Darwin",
                "xcodebuild": xcodebuild, "xcode_version": "Xcode 27.0",
                "swiftc": swiftc, "swift_version": "swift-driver version: 1.0",
                "reason_code": None, "xcode_select": xcode_select}

    def submit(self):
        return self.store.submit({"fixture": "xcode", "output_limit": 65536},
                                 idempotency_key="xcode-1")["snapshot"]["task_id"]

    def wait_for(self, task, states=("finished", "failed", "cancelled", "interrupted")):
        deadline = time.monotonic() + PROCESS_TIMEOUT
        snapshot = self.runtime.status(task)
        while time.monotonic() < deadline:
            snapshot = self.runtime.status(task)
            if snapshot["run_state"] in states:
                return snapshot
            time.sleep(0.025)
        self.fail("Timed out: %r" % snapshot)

    def test_submit_validates_and_labels_the_fixture(self):
        task_id = self.submit()
        snapshot = self.store.get(task_id)
        self.assertEqual(snapshot["execution_profile"], "trusted_xcode_fixture")
        self.assertEqual(snapshot["config"],
                         {"fixture": "xcode", "output_limit": 65536})
        self.assertEqual(snapshot["run_state"], "queued")
        with self.assertRaises(InvalidSnapshot):
            self.store.submit({"fixture": "xcode", "output_limit": 65536,
                               "extra": 1},
                              idempotency_key="xcode-2")

    def test_submit_refuses_sandbox(self):
        with self.assertRaises(InvalidSnapshot):
            self.store.submit({"fixture": "xcode", "output_limit": 65536},
                              idempotency_key="xcode-3", sandbox_required=True)

    def test_driver_reports_evidence_and_compiles(self):
        tools = self.toolchain()
        lines, ok = xcode_fixture.run_check(tools["xcodebuild"],
                                            tools["xcode_select"], tools["swiftc"])
        self.assertTrue(ok, lines)
        text = "\n".join(lines)
        self.assertIn("xcodebuild_version: Xcode 27.0", text)
        self.assertIn("xcode_select: /Applications/Xcode.app", text)
        self.assertIn("swiftc_version: swift-driver", text)
        self.assertIn("compile:", text)
        self.assertIn("run: xcode-check True", text)

    def test_driver_fails_on_a_broken_toolchain(self):
        bad = self.stub("import sys\nsys.exit(1)\n", "xcodebuild")
        lines, ok = xcode_fixture.run_check(bad, "/x/sel", "/x/swiftc")
        self.assertFalse(ok)
        self.assertIn("xcodebuild_version: exit 1", "\n".join(lines))

    def test_cli_rejects_foreign_flags_and_sandbox(self):
        argv = ["--state-dir", str(self.root / "cli-state"), "run",
                "--fixture", "xcode", "--idempotency-key", "x1"]
        if sys.platform == "darwin" and xcode.capability()["available"]:
            bad = invoke(argv + ["--steps", "3"])
            self.assertEqual(bad[0], 2)
            self.assertIn("steps", bad[1]["error"]["message"])
            sandboxed = invoke(argv + ["--sandbox"])
            self.assertEqual(sandboxed[0], 2)
        else:
            code, response = invoke(argv)
            self.assertEqual((code, response["error"]["code"]),
                             (8, "xcode_unavailable"))

    def test_capability_platform_gate(self):
        report = xcode.capability()
        if sys.platform != "darwin":
            self.assertFalse(report["available"])
            self.assertEqual(report["reason_code"], "xcode_platform_unsupported")
        else:
            # On this Mac a real Xcode install reports versions.
            self.assertTrue(report["available"], report)
            self.assertTrue(report["xcode_version"].startswith("Xcode "))
            self.assertTrue(report["swift_version"])

    def test_supervised_run_completes_with_stub_toolchain(self):
        tools = self.toolchain()
        task_id = self.submit()
        report = dict(tools)
        with patch("harness_runtime.broker.xcode_capability",
                   return_value=report):
            supervise(self.runtime, task_id)
        snapshot = self.wait_for(task_id)
        self.assertEqual(snapshot["run_state"], "finished", snapshot)
        output = base64.b64decode(self.store.output_after(
            task_id, {"stream": "fixture_output", "task_id": task_id,
                      "offset": 0})["data"])
        self.assertIn(b"xcodebuild_version: Xcode 27.0", output)
        self.assertIn(b"run: xcode-check True", output)

    def test_supervised_run_fails_without_toolchain(self):
        task_id = self.submit()
        report = {"available": False, "reason_code": "xcodebuild_unavailable"}
        with patch("harness_runtime.broker.xcode_capability",
                   return_value=report):
            supervise(self.runtime, task_id)
        snapshot = self.wait_for(task_id)
        self.assertEqual(snapshot["run_state"], "failed", snapshot)


if __name__ == "__main__":
    unittest.main()
