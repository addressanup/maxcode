"""Claude Code adapter: discovery, pinned launch, verdict recording."""

import json
import io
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
             "timeout_seconds": 30, "output_limit": 65536,
             "contract": None}, **extra))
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
        stream_argv = build_argv("/x/claude", "fix it", model="sonnet", stream=True)
        self.assertEqual(stream_argv[stream_argv.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", stream_argv)
        self.assertEqual(stream_argv[stream_argv.index("--model") + 1], "sonnet")
        with patch.dict(os.environ, {"HOME": "/home/self",
                                    "OPENAI_API_KEY": "sk-hidden",
                                    "TERM": "xterm"}, clear=False):
            env = environment()
        self.assertEqual(env["HOME"], "/home/self")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("PYTHONPATH", env)

        # Detached supervisors start with child_environment() (no HOME/USER);
        # claude still needs both to reach its saved sign-in (incl. macOS Keychain).
        with patch.dict(os.environ, child_environment(), clear=True):
            stripped = environment("/opt/tools/claude")
        self.assertEqual(stripped["HOME"], str(Path.home()))
        self.assertTrue(stripped.get("USER"))
        self.assertEqual(stripped.get("LOGNAME"), stripped.get("USER"))
        self.assertEqual(stripped["PATH"].split(os.pathsep)[0], "/opt/tools")
        self.assertNotIn("PYTHONPATH", stripped)

    def test_detached_supervisor_passes_home_and_user_to_claude(self):
        binary = self.stub(
            "import json,os,sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "ok = bool(os.environ.get('HOME')) and bool(os.environ.get('USER')) and 'PYTHONPATH' not in os.environ\n"
            "print(json.dumps({'type':'result','is_error':not ok,"
            "'result':'ok' if ok else 'missing-env'}))\n")
        task_id = self.submit(binary)
        process = self.runtime.launch(task_id)
        self.assertIsNotNone(process)
        try:
            snapshot = self.wait_for(task_id)
        finally:
            process.wait(timeout=PROCESS_TIMEOUT)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["reason_code"], "external_agent_completed")

    def test_detached_supervisor_keeps_only_selected_account_paths(self):
        binary = self.stub(
            "import json,os,sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "ok = (os.getenv('HOME') == %r and os.getenv('CLAUDE_CONFIG_DIR') == %r\n"
            "      and bool(os.getenv('LOGNAME')) and 'REVIEW_UNRELATED_ENV' not in os.environ)\n"
            "print(json.dumps({'type':'result','is_error':not ok,'result':'account location checked'}))\n"
            % (str(self.root), str(self.root / "profile"))
        )
        task_id = self.submit(binary)
        with patch.dict(os.environ, {
            "HOME": str(self.root), "CLAUDE_CONFIG_DIR": str(self.root / "profile"),
            "REVIEW_UNRELATED_ENV": "isolated-test-marker",
        }):
            process = self.runtime.launch(task_id)
        try:
            snapshot = self.wait_for(task_id)
        finally:
            process.wait(timeout=PROCESS_TIMEOUT)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["reason_code"], "external_agent_completed")

    def test_stream_recovers_final_reply_and_stderr_after_cap(self):
        from harness_runtime import ux_cli

        binary = self.stub(
            "import json, os, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "print(json.dumps({'type':'system','subtype':'init'}), flush=True)\n"
            "os.write(1, b'x' * (2 * 1024 * 1024) + b'\\n')\n"
            "print('{native diagnostic on stderr}', file=sys.stderr, flush=True)\n"
            "sys.stdout.write(json.dumps({'type':'result','is_error':True,'result':'Final status',"
            "'total_cost_usd':float('inf'),'usage':{'input_tokens':'malformed','output_tokens':9}}))\n"
        )
        task_id = self.submit(binary, stream=True, output_limit=64)
        process = self.runtime.launch(task_id)
        out, report = io.StringIO(), {}
        try:
            snapshot, _, retained = ux_cli._stream_until_settled(
                self.runtime, task_id, style=ux_cli._Style(out), out=out,
                poll_seconds=0.025, turn_report=report,
            )
        finally:
            process.wait(timeout=PROCESS_TIMEOUT)
        self.assertEqual(snapshot["run_state"], "failed")
        self.assertEqual(retained, 64)
        self.assertEqual(report["usage"], {"tokens": 9})
        self.assertIn("Final status", out.getvalue())
        self.assertIn("native diagnostic on stderr", out.getvalue())
        self.assertNotIn("xxx", out.getvalue())
        self.assertEqual(self.store.external_result(task_id)["parse"], "ok")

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
                           "output_limit": 1, "contract": None})
        with self.assertRaises(InvalidSnapshot):
            claude_config({"fixture": "claude", "task": "x",
                           "binary": None, "timeout_seconds": 0,
                           "output_limit": 1, "contract": None})
        with self.assertRaises(InvalidSnapshot):
            self.submit(None, contract={"checks": []})
        with self.assertRaises(InvalidSnapshot):
            self.submit(None, contract={"checks": [
                {"id": "a", "argv": ["true"]},
                {"id": "a", "argv": ["true"]}]})
        config = claude_config({"fixture": "claude", "task": "x",
                                "binary": None, "timeout_seconds": 30,
                                "output_limit": 1,
                                "contract": {"checks": [
                                    {"id": "ok", "argv": ["/bin/true"]}]}})
        self.assertEqual(config["contract"]["checks"][0]["id"], "ok")

    def repository(self, name="claude-src"):
        from harness_runtime.git_workspace import Git, workspace_request
        repo = self.root / name
        repo.mkdir()
        git = Git()
        git.run(repo, "init", "-q")
        git.run(repo, "config", "user.name", "Fixture User")
        git.run(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "notes.txt").write_text("alpha beta\n")
        git.run(repo, "add", "--all")
        git.run(repo, "-c", "commit.gpgSign=false", "commit", "-qm", "initial")
        return repo, workspace_request(str(repo))

    def writer_stub(self, text="gamma delta\n"):
        # The child runs inside the prepared worktree as its cwd.
        return self.stub(
            "import json,os,sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "open('notes.txt','w').write(%r)\n"
            "print(json.dumps({'type':'result','is_error':False,"
            "'result':'wrote'}))\n" % text)

    def test_workspace_bound_claude_verifies_accepts_and_exports(self):
        from harness_runtime.verification import accept, export, verify
        binary = self.writer_stub()
        repo, request = self.repository()
        task_id = self.store.submit(
            claude_config({"fixture": "claude", "task": "edit",
                           "binary": binary, "timeout_seconds": 30,
                           "output_limit": 65536,
                           "contract": {"checks": [
                               {"id": "has-delta",
                                "argv": ["grep", "-q", "gamma",
                                         "notes.txt"]}]}}),
            idempotency_key="claude-ws",
            workspace_request=request)["snapshot"]["task_id"]
        supervise(self.runtime, task_id)
        snapshot = self.store.get(task_id)
        self.assertEqual(snapshot["run_state"], "finished")
        record = verify(self.runtime, task_id)
        self.assertEqual(record["verification_state"], "passed")
        snapshot = self.store.get(task_id)
        self.assertEqual(snapshot["task_state"], "ready_for_review")
        decision = accept(self.runtime, task_id, record["candidate_id"])
        self.assertEqual(decision["state"], "accepted")
        self.assertEqual(self.store.get(task_id)["task_state"], "completed")
        target = self.root / "export"
        export(self.runtime, task_id, target)
        self.assertTrue((target / "result.json").exists())
        self.assertTrue((target / "candidate.patch").exists())

    def test_verify_without_workspace_refuses(self):
        from harness_runtime.git_workspace import WorkspaceUnsupported
        from harness_runtime.verification import verify
        binary = self.writer_stub()
        task_id = self.submit(
            binary, contract={"checks": [{"id": "c", "argv": ["true"]}]})
        supervise(self.runtime, task_id)
        self.assertEqual(self.store.get(task_id)["run_state"], "finished")
        with self.assertRaises(WorkspaceUnsupported):
            verify(self.runtime, task_id)

    def sleeper_stub(self):
        return self.stub(
            "import json,sys,time\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "time.sleep(2)\n"
            "print(json.dumps({'type':'result','is_error':False,"
            "'result':'done'}))\n")

    def test_owner_loss_interrupts_then_resume_recovers(self):
        binary = self.sleeper_stub()
        task_id = self.submit(binary)
        process = self.runtime.launch(task_id)
        self.assertIsNotNone(process)
        try:
            self.wait_for(task_id, states=("running",))
            process.kill()
            process.wait(timeout=PROCESS_TIMEOUT)
            self.assertEqual(self.runtime.status(task_id)["run_state"],
                             "interrupted")
        finally:
            if process.poll() is None:
                process.kill()
        receipt = self.store.resume(task_id, idempotency_key="resume-1")
        self.assertEqual(receipt["snapshot"]["run_state"], "queued")
        supervise(self.runtime, task_id)
        snapshot = self.store.get(task_id)
        self.assertEqual(snapshot["run_state"], "finished")
        self.assertEqual(snapshot["reason_code"], "external_agent_completed")

    def test_finished_claude_run_refuses_resume(self):
        binary = self.stub(
            "import json,sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.291 (Claude Code)'); sys.exit(0)\n"
            "print(json.dumps({'type':'result','is_error':False,"
            "'result':'done'}))\n")
        task_id = self.submit(binary)
        supervise(self.runtime, task_id)
        self.assertEqual(self.store.get(task_id)["run_state"], "finished")
        from harness_state import Conflict
        with self.assertRaises(Conflict):
            self.store.resume(task_id, idempotency_key="resume-x")

    def test_cancelled_claude_run_reports_cancellation(self):
        binary = self.sleeper_stub()
        task_id = self.submit(binary)
        process = self.runtime.launch(task_id)
        self.assertIsNotNone(process)
        try:
            self.wait_for(task_id, states=("running",))
            self.store.cancel(task_id, idempotency_key="cancel-1")
            snapshot = self.wait_for(task_id)
        finally:
            if process.poll() is None:
                process.kill()
        self.assertEqual(snapshot["run_state"], "cancelled")
        self.assertEqual(snapshot["reason_code"],
                         "fixture_termination_confirmed")

    def test_record_external_result_fences_stale_owners(self):
        binary = self.stub("import sys\nprint('x')\n")
        task_id = self.submit(binary)
        from harness_state import Conflict
        with self.assertRaises(Conflict):
            self.store.record_external_result(
                task_id, "nobody", {"adapter": "claude-code"})
        supervise(self.runtime, task_id)
        # After settling, even the real owner token is stale — the run is
        # no longer active.
        with self.assertRaises(Conflict):
            self.store.record_external_result(
                task_id, "owner", {"adapter": "claude-code"},
                expected_generation=1)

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
