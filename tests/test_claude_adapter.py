"""Claude Code adapter: discovery, pinned launch, verdict recording."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema
import harness_runtime
from harness_runtime.claude_adapter import (build_argv, discover,
                                            environment, parse_result)
from harness_runtime.control import Runtime, child_environment
from harness_runtime.store import claude_config
from harness_runtime.supervisor import supervise
from harness_state import InvalidSnapshot
import subprocess
import time

PROCESS_TIMEOUT = 60


class ClaudeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.directory.name)
        self.store = self.runtime.store
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def stub(self, body, name="claude"):
        path = self.root / name
        # The child's PATH is os.defpath; env-based shebangs miss python3 in
        # /usr/local/bin, so pin the interpreter that runs the suite.
        path.write_text("#!" + sys.executable + "\n" + body)
        path.chmod(0o755)
        return str(path)

    def submit(self, binary, task="do the thing", **extra):
        config = claude_config(dict(
            {"fixture": "claude", "task": task, "binary": binary,
             "timeout_seconds": 30, "output_limit": 65536}, **extra))
        return self.store.submit(config, idempotency_key="claude-1"
                                 )["snapshot"]["task_id"]

    def wait_for(self, task, states=("finished", "failed", "cancelled")):
        deadline = time.monotonic() + PROCESS_TIMEOUT
        while time.monotonic() < deadline:
            snapshot = self.runtime.status(task)
            if snapshot["run_state"] in states:
                return snapshot
            time.sleep(0.025)
        self.fail("Timed out: %r" % snapshot)

    def test_discover_finds_and_versions_the_binary(self):
        binary = self.stub(
            "import sys\nprint('2.1.291 (Claude Code)')\n")
        found = discover(binary)
        self.assertEqual((found["available"], found["version"],
                          found["compatible"], found["error_code"]),
                         (True, "2.1.291", True, None))
        self.assertEqual(found["path"], binary)

    def test_discover_reports_missing_and_unreadable(self):
        missing = discover(str(self.root / "not-there"))
        self.assertEqual((missing["available"], missing["error_code"]),
                         (False, "claude_version_probe_failed"))
        binary = self.stub("import sys\nprint('garbage')\nsys.exit(1)\n")
        unreadable = discover(binary)
        self.assertEqual(unreadable["available"], False)
        self.assertEqual(unreadable["error_code"], "claude_version_unreadable")

    def test_pinned_launch_and_environment(self):
        argv = build_argv("/x/claude", "fix it")
        self.assertEqual(argv[:3], ["/x/claude", "-p", "fix it"])
        for flag in ("--output-format", "json", "--permission-mode",
                     "bypassPermissions", "--permission-prompts", "none",
                     "--no-session-persistence"):
            self.assertIn(flag, argv)
        with patch.dict(os.environ, {"HOME": "/home/self",
                                    "OPENAI_API_KEY": "sk-hidden",
                                    "TERM": "xterm"}, clear=False):
            env = environment()
        self.assertEqual(env["HOME"], "/home/self")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("PYTHONPATH", env)

    def test_parse_result_normalizes_the_final_document(self):
        ok = parse_result(json.dumps({
            "type": "result", "is_error": False, "result": "done",
            "session_id": "s-1", "num_turns": 3, "duration_ms": 42,
            "total_cost_usd": 0.02}))
        self.assertEqual((ok["parse"], ok["is_error"], ok["result"],
                          ok["session_id"], ok["num_turns"]),
                         ("ok", False, "done", "s-1", 3))
        bad = parse_result("not json\nmore noise\n")
        self.assertEqual(bad["parse"], "unreadable")
        noise = parse_result('{"type":"other"}\n{"type":"result",'
                             '"is_error":true,"result":"boom"}')
        self.assertEqual((noise["parse"], noise["is_error"]),
                         ("ok", True))

    def test_claude_run_completes_and_records_the_verdict(self):
        binary = self.stub(
            "import json,sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "print(json.dumps({'type':'result','is_error':False,"
            "'result':'did it','session_id':'s-9','num_turns':2,"
            "'duration_ms':10,'total_cost_usd':0.01}))\n")
        task_id = self.submit(binary)
        self.assertEqual(self.store.get(task_id)["config"]["fixture"],
                         "claude")
        supervise(self.runtime, task_id)
        snapshot = self.wait_for(task_id)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["task_state"], "needs_verification")
        self.assertEqual(snapshot["execution_profile"], "external_agent")
        events = self.store.events_after(
            task_id, {"stream": "task_control", "task_id": task_id,
                      "sequence": 0})["events"]
        settled = [e for e in events if e["type"] == "external_agent.settled"]
        self.assertEqual(len(settled), 1)
        verdict = settled[0]["payload"]["adapter"]
        self.assertEqual((verdict["adapter"], verdict["version"],
                          verdict["launch_mode"], verdict["parse"],
                          verdict["is_error"], verdict["result"],
                          verdict["session_id"], verdict["exit_code"]),
                         ("claude-code", "2.1.291", "print", "ok",
                          False, "did it", "s-9", 0))
        spool = self.store.output_after(
            task_id, {"stream": "fixture_output", "task_id": task_id,
                      "offset": 0})
        import base64 as _base64
        self.assertIn(b"did it", _base64.b64decode(spool["data"]))

    def test_claude_is_error_fails_the_run(self):
        binary = self.stub(
            "import json,sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "print(json.dumps({'type':'result','is_error':True,"
            "'result':'refused'}))\n")
        task_id = self.submit(binary)
        supervise(self.runtime, task_id)
        snapshot = self.wait_for(task_id)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(snapshot["reason_code"], "external_agent_error")

    def test_claude_garbage_output_is_unreadable(self):
        binary = self.stub(
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "print('no structured result here')\n")
        task_id = self.submit(binary)
        supervise(self.runtime, task_id)
        snapshot = self.wait_for(task_id)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(snapshot["reason_code"],
                         "external_result_unreadable")

    def test_claude_missing_binary_fails_honestly(self):
        task_id = self.submit(str(self.root / "not-there"))
        supervise(self.runtime, task_id)
        snapshot = self.wait_for(task_id)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(snapshot["reason_code"],
                         "claude_version_probe_failed")

    def test_claude_config_validation(self):
        with self.assertRaises(InvalidSnapshot):
            claude_config({"fixture": "claude", "task": "",
                           "binary": None, "timeout_seconds": 30,
                           "output_limit": 1})
        with self.assertRaises(InvalidSnapshot):
            claude_config({"fixture": "claude", "task": "x",
                           "binary": None, "timeout_seconds": 0,
                           "output_limit": 1})

    def test_cli_runs_a_claude_task(self):
        binary = self.stub(
            "import json,sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "print(json.dumps({'type':'result','is_error':False,"
            "'result':'ok'}))\n")
        result = subprocess.run(
            [sys.executable, "-m", "harness_runtime", "--state-dir",
             self.directory.name, "run", "--fixture", "claude",
             "--task", "ship it", "--claude-binary", binary,
             "--timeout-seconds", "30", "--idempotency-key", "cli-claude"],
            cwd="/", env=dict(child_environment(),
                              PYTHONPATH=str(Path(harness_runtime.__file__)
                                             .resolve().parent.parent)),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=PROCESS_TIMEOUT, text=True)
        self.assertEqual(result.stderr, "", result.stderr)
        response = json.loads(result.stdout)
        schema = json.loads(Path(harness_runtime.__file__).with_name(
            "diagnostic-cli.v1.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(response)
        self.assertEqual(result.returncode, 0, result.stdout)
        task_id = response["result"]["receipt"]["snapshot"]["task_id"]
        self.wait_for(task_id)  # the CLI dispatched a real supervisor
        snapshot = self.store.get(task_id)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["execution_profile"], "external_agent")

    def test_cli_rejects_agent_flags_on_claude(self):
        result = subprocess.run(
            [sys.executable, "-m", "harness_runtime", "--state-dir",
             self.directory.name, "run", "--fixture", "claude",
             "--task", "x", "--model", "gpt-6.1-sol",
             "--idempotency-key", "cli-bad"],
            cwd="/", env=dict(child_environment(),
                              PYTHONPATH=str(Path(harness_runtime.__file__)
                                             .resolve().parent.parent)),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=PROCESS_TIMEOUT, text=True)
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("agent fixture",
                      json.loads(result.stdout)["error"]["message"])

    def test_doctor_reports_the_adapter_capability(self):
        result = subprocess.run(
            [sys.executable, "-m", "harness_runtime", "--state-dir",
             self.directory.name, "doctor"],
            cwd="/", env=dict(child_environment(),
                              PYTHONPATH=str(Path(harness_runtime.__file__)
                                             .resolve().parent.parent)),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=PROCESS_TIMEOUT, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        schema = json.loads(Path(harness_runtime.__file__).with_name(
            "diagnostic-cli.v1.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(response)
        adapter = response["result"]["external_adapters"]["claude-code"]
        self.assertEqual(adapter["adapter"], "claude-code")
        self.assertIn("discovery", adapter)
        self.assertTrue(adapter["enforced"])
        self.assertTrue(adapter["not_enforced"])


if __name__ == "__main__":
    unittest.main()
