"""Real supervised stub processes exercise the Codex adapter boundary."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_state import Conflict, InvalidSnapshot
from harness_runtime.codex_adapter import build_argv, discover, environment, parse_result
from harness_runtime.control import Runtime
from harness_runtime.git_workspace import Git, workspace_request
from harness_runtime.store import codex_config
from harness_runtime.supervisor import supervise
from test_providers import invoke, valid_cli

SUCCESS = [
    {"type": "thread.started", "thread_id": "thread-1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Fixed it"}},
    {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}},
]


class CodexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-codex-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = Runtime(self.root / "state")
        self.store = self.runtime.store
        self.repo = self.root / "source"
        self.repo.mkdir()
        git = Git()
        git.run(self.repo, "init", "-q")
        (self.repo / "notes.txt").write_text("before\n")
        git.run(self.repo, "add", ".")
        git.run(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgSign=false", "commit", "-qm", "initial")

    def stub(self, *, events=SUCCESS, before="", version="0.174.0", exit_code=0):
        path = self.root / "codex"
        path.write_text("#!" + sys.executable + "\nimport json,sys,time\n"
                        "if '--version' in sys.argv:\n"
                        "    print('codex-cli %s'); sys.exit(0)\n" % version +
                        before + "\n" +
                        "for event in %r: print(json.dumps(event), flush=True)\n" % events +
                        "sys.exit(%d)\n" % exit_code)
        path.chmod(0o755)
        return str(path)

    def submit(self, binary, *, scope="direct_child", contract=None, timeout=30):
        config = codex_config({"fixture": "codex", "task": "fix notes", "binary": binary,
                               "timeout_seconds": timeout, "output_limit": 65536,
                               "contract": contract})
        return self.store.submit(config, idempotency_key="codex-1", process_scope=scope,
                                 workspace_request=workspace_request(str(self.repo)))["snapshot"]["task_id"]

    def wait_for(self, task, states):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            snapshot = self.runtime.status(task)
            if snapshot["run_state"] in states:
                return snapshot
            time.sleep(0.025)
        self.fail("Timed out waiting for Codex fixture: %s" % snapshot["run_state"])

    def verdict(self, task):
        events = self.store.events_after(task, {"stream": "task_control", "task_id": task,
                                               "sequence": 0}, limit=1000)["events"]
        return next(e["payload"]["adapter"] for e in events if e["type"] == "external_agent.settled")

    def test_version_discovery_and_missing_binary(self):
        found = discover(self.stub())
        self.assertTrue(found["compatible"])
        self.assertEqual(found["version"], "0.174.0")
        self.assertEqual(discover(str(self.root / "missing"))["error_code"],
                         "codex_version_probe_failed")

    def test_terminal_event_is_parsed_after_capture_limit(self):
        binary = self.stub(
            before="print('{separate diagnostic}', file=sys.stderr, flush=True)\n"
                   "print('x' * 131072, flush=True)"
        )
        task = self.submit(binary)
        process = self.runtime.launch(task)
        try:
            snapshot = self.wait_for(task, ("finished", "failed"))
        finally:
            process.wait(timeout=30)
        self.assertEqual(snapshot["reason_code"], "external_agent_completed")
        self.assertEqual(self.verdict(task)["parse"], "ok")
        self.assertTrue(self.verdict(task)["result"])

    def test_discovery_supplies_the_installation_directory_on_path(self):
        from harness_runtime import codex_adapter
        runner = codex_adapter.subprocess.run
        with patch.object(codex_adapter.subprocess, "run", wraps=runner) as probe:
            binary = self.stub()
            self.assertTrue(discover(binary)["available"])
        self.assertEqual(probe.call_args.kwargs["env"]["PATH"].split(os.pathsep)[0],
                         str(self.root))

    def test_pinned_flags_and_credential_scrubbed_environment(self):
        argv = build_argv("/codex", "--evil prompt")
        self.assertEqual(argv[-2:], ["--", "--evil prompt"])
        custom_argv = build_argv("/codex", "fix", model="o3")
        self.assertEqual(custom_argv[custom_argv.index("--model") + 1], "o3")
        for flag in ("exec", "--json", "--ephemeral", "--ignore-user-config",
                     "--ignore-rules", "workspace-write", 'approval_policy="never"',
                     "features.multi_agent=false"):
            self.assertIn(flag, argv)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        with patch.dict(os.environ, {"CODEX_HOME": "/configured/codex",
                                     "OPENAI_API_KEY": "private", "CODEX_API_KEY": "private",
                                     "ANTHROPIC_API_KEY": "private", "PYTHONPATH": "private"}):
            env = environment()
        self.assertEqual(env["CODEX_HOME"], "/configured/codex")
        for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "PYTHONPATH"):
            self.assertNotIn(name, env)

    def test_terminal_event_required_and_failures_do_not_pass(self):
        stream = "\n".join(json.dumps(e) for e in SUCCESS)
        result = parse_result("stderr diagnostic\n" + stream)
        self.assertEqual((result["parse"], result["is_error"], result["result"]),
                         ("ok", False, "Fixed it"))
        for output in ("garbage", "\n".join(json.dumps(e) for e in SUCCESS[:-1]),
                       stream + '\n{"type":', stream + '\n[]'):
            self.assertEqual(parse_result(output)["parse"], "unreadable")
        failed = "\n".join(json.dumps(e) for e in SUCCESS[:-1] + [{"type": "turn.failed"}])
        self.assertTrue(parse_result(failed)["is_error"])
        self.assertTrue(parse_result(failed + '\n{"type":"turn.completed"}')["is_error"])
        self.assertEqual(parse_result(stream + '\n{"type":"turn.started"}')["parse"], "unreadable")

    def test_supervised_task_records_versioned_verdict(self):
        task = self.submit(self.stub())
        supervise(self.runtime, task)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["execution_profile"], "external_agent")
        self.assertIsNone(snapshot["session"])
        self.assertEqual(self.verdict(task)["adapter"], "codex-cli")
        self.assertEqual(self.verdict(task)["launch_mode"], "exec")
        with self.assertRaises(Conflict):
            self.store.resume(task, idempotency_key="finished-resume")

    def test_failed_and_nonzero_turns_fail_the_run(self):
        for events, code in ((SUCCESS[:-1] + [{"type": "turn.failed"}], 0), (SUCCESS, 1)):
            with self.subTest(code=code):
                task = self.submit(self.stub(events=events, exit_code=code))
                supervise(self.runtime, task)
                self.assertEqual(self.store.get(task)["reason_code"], "external_agent_error")
                # Distinct task submission for the next subtest.
                self.store = Runtime(self.root / ("state-%d" % code)).store
                self.runtime = Runtime(self.store.database.path.parent)
                self.store = self.runtime.store

    def test_missing_or_untested_binary_never_launches_external_agent(self):
        task = self.submit(self.stub(version="0.175.0"))
        supervise(self.runtime, task)
        snapshot = self.store.get(task)
        self.assertEqual(snapshot["reason_code"], "codex_version_unsupported")
        self.assertFalse(any(p["purpose"] == "external_agent" for p in snapshot["process_resources"]))

    def test_workspace_and_nonempty_contract_are_validated(self):
        config = {"fixture": "codex", "task": "fix", "binary": None,
                  "timeout_seconds": 30, "output_limit": 65536, "contract": None}
        with self.assertRaises(InvalidSnapshot):
            self.store.submit(config, idempotency_key="missing-workspace")
        with self.assertRaises(InvalidSnapshot):
            codex_config(dict(config, contract={"checks": []}))
        self.assertEqual(self.store.list_tasks(), [])

    def test_workspace_edit_verifies_accepts_and_exports(self):
        from harness_runtime.verification import accept, export, verify
        binary = self.stub(before="open('notes.txt','w').write('after\\n')")
        contract = {"checks": [{"id": "content", "argv": [sys.executable, "-c",
                    "from pathlib import Path; assert Path('notes.txt').read_text() == 'after\\n'"]}]}
        task = self.submit(binary, contract=contract)
        supervise(self.runtime, task)
        self.assertEqual((self.repo / "notes.txt").read_text(), "before\n")
        candidate = verify(self.runtime, task)
        self.assertEqual(candidate["verification_state"], "passed")
        accept(self.runtime, task, candidate["candidate_id"])
        export(self.runtime, task, self.root / "export")
        self.assertEqual(self.store.get(task)["task_state"], "completed")
        self.assertIn("+after", (self.root / "export" / "candidate.patch").read_text())

    def test_cancellation_and_timeout_stop_owned_process(self):
        task = self.submit(self.stub(before="time.sleep(10)"))
        process = self.runtime.launch(task)
        self.assertIsNotNone(process)
        try:
            self.wait_for(task, {"running"})
            self.store.cancel(task, idempotency_key="cancel-codex")
            snapshot = self.wait_for(task, {"cancelled", "failed"})
            self.assertEqual(snapshot["run_state"], "cancelled")
        finally:
            process.wait(timeout=30)

    def test_timeout_fails_instead_of_completing(self):
        task = self.submit(self.stub(before="time.sleep(10)"), timeout=1)
        supervise(self.runtime, task)
        self.assertEqual(self.store.get(task)["run_state"], "failed")

    def test_owner_loss_preserves_uncertainty_and_resume_reexecutes(self):
        task = self.submit(self.stub(before="time.sleep(2)"))
        process = self.runtime.launch(task)
        try:
            self.wait_for(task, {"running"})
            process.kill()
            process.wait(timeout=30)
            self.assertEqual(self.runtime.status(task)["run_state"], "interrupted")
            prior_run = self.store.get(task)["run_id"]
            self.store.resume(task, idempotency_key="resume-codex")
            supervise(self.runtime, task)
            snapshot = self.store.get(task)
            self.assertEqual(snapshot["run_state"], "finished")
            self.assertNotEqual(snapshot["run_id"], prior_run)
            self.assertTrue(any(p["state"] == "unknown" for p in snapshot["process_resources"]))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)

    def test_cli_submission_and_doctor_are_schema_valid(self):
        binary = self.stub()
        code, response = invoke(["--state-dir", str(self.runtime.directory), "run",
                                 "--fixture", "codex", "--codex-binary", binary,
                                 "--repository", str(self.repo), "--task", "fix",
                                 "--idempotency-key", "cli", "--enqueue"])
        self.assertEqual(code, 0)
        valid_cli(response)

    def test_cli_pins_default_binary_before_detaching(self):
        binary = self.stub()
        with patch("harness_runtime.cli.external_binary", return_value=binary):
            code, response = invoke(["--state-dir", str(self.runtime.directory), "run",
                                     "--fixture", "codex", "--repository", str(self.repo),
                                     "--task", "fix", "--idempotency-key", "default-cli", "--enqueue"])
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["snapshot"]["config"]["binary"], binary)
        code, response = invoke(["--state-dir", str(self.runtime.directory), "doctor"])
        self.assertEqual(code, 0)
        self.assertIn("codex-cli", response["result"]["external_adapters"])
        valid_cli(response)

    @unittest.skipUnless(sys.platform == "linux", "Linux descendant scope")
    def test_codex_and_workspace_share_the_requested_descendant_scope(self):
        task = self.submit(self.stub(), scope="linux_subreaper")
        process = self.runtime.launch(task)
        process.wait(timeout=30)
        self.assertEqual(process.returncode, 0)
        snapshot = self.runtime.status(task)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["execution_scope"]["state"], "empty")

