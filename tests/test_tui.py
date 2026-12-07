"""Unit and integration tests for Maxcode's live Terminal UI (`maxcode ui`)."""

from __future__ import annotations

import io
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from harness_runtime import agent_gate, codex_adapter, session_inference, tui, ux_cli
from harness_runtime.control import Runtime
from harness_runtime.store import agent_config


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "-C", str(path), "init", "-b", "main"],
        ["git", "-C", str(path), "config", "user.name", "TUI Test"],
        ["git", "-C", str(path), "config", "user.email", "tui@maxcode.invalid"],
        ["git", "-C", str(path), "config", "commit.gpgSign", "false"],
    ):
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / "check.py").write_text("import app; assert app.VALUE == 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "--all"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "initial"], check=True, stdout=subprocess.DEVNULL)
    return path


def _make_fake_codex(directory: Path) -> Path:
    script = directory / "codex"
    script.write_text(
        "#!" + sys.executable + "\n"
        "import json, pathlib, sys\n"
        "if '--version' in sys.argv:\n"
        "    print('codex-cli " + codex_adapter.TESTED_VERSION + "')\n"
        "    raise SystemExit(0)\n"
        "(pathlib.Path.cwd() / 'app.py').write_text('VALUE = 2\\n', encoding='utf-8')\n"
        "for ev in (\n"
        "    {'type': 'thread.started', 'thread_id': 'thread-tui'},\n"
        "    {'type': 'turn.started'},\n"
        "    {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Updated VALUE to 2.'}},\n"
        "    {'type': 'turn.completed'},\n"
        "):\n"
        "    print(json.dumps(ev), flush=True)\n",
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRWXU)
    return script


class TuiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="maxcode-tui-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _init_repo(self.root / "repo")
        self.state = self.root / "state"
        self.cred = self.root / "creds"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.fake_codex = _make_fake_codex(self.bin_dir)

    def test_tui_empty_state_and_once_snapshot_via_cli(self):
        out, err = io.StringIO(), io.StringIO()
        code = ux_cli.main(
            ["--state-dir", str(self.state), "--repo", str(self.repo), "ui", "--once"],
            out=out,
            err=err,
            credential_root=self.cred,
        )
        self.assertEqual(code, 0, err.getvalue())
        rendered = out.getvalue()
        self.assertIn("TASKS (0)", rendered)
        self.assertIn("No tasks yet.", rendered)
        self.assertIn("Tokens: 0 ($0.000)", rendered)

    def test_tui_launch_diff_verify_pr_dry_run_and_apply(self):
        rt = Runtime(self.state)
        engine = {"engine": "codex", "binary": str(self.fake_codex), "label": "codex (0.173.0)"}
        ctrl = tui.TuiController(
            rt,
            repo=self.repo,
            engine_info=engine,
            check_argv=[sys.executable, "check.py"],
            credential_root=self.cred,
        )
        tid = ctrl.submit_new_task("Change VALUE to 2")
        self.assertIsNotNone(tid)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            ctrl.refresh()
            sel = ctrl.selected_task()
            if sel and sel["run_state"] == "finished":
                break
            time.sleep(0.15)
        sel = ctrl.selected_task()
        self.assertIsNotNone(sel)
        assert sel is not None
        self.assertEqual(sel["run_state"], "finished")

        # Output tab renders cleaned Codex message.
        ctrl.set_tab("output")
        out_text = "\n".join(line for _, line in ctrl.detail_lines())
        self.assertIn("Updated VALUE to 2.", out_text)

        # Diff tab shows colorized patch lines.
        ctrl.handle_key("2")
        self.assertEqual(ctrl.active_tab, "diff")
        diff_lines = ctrl.detail_lines()
        self.assertTrue(any(tag == "green" and "+VALUE = 2" in txt for tag, txt in diff_lines))

        # Verify via [v], PR dry-run, and Apply via [A].
        self.assertTrue(ctrl.verify_selected())
        self.assertEqual(ctrl.verified_count, 1)
        self.assertTrue(ctrl.pr_selected(dry_run=True))
        self.assertTrue(ctrl.apply_selected())
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")

        # Snapshot renders cleanly with verified task.
        snap_text = tui.render_plain_snapshot(ctrl)
        self.assertIn("TASKS (1)", snap_text)
        self.assertIn("Verified: 1", snap_text)

    def test_tui_approval_cards_allow_and_deny_decisions(self):
        rt = Runtime(self.state)
        store = rt.store
        db = store.database

        def _make_parked_agent_task(tag: str) -> tuple[str, str]:
            cfg = agent_config(
                {
                    "fixture": "agent",
                    "model": "gemini-2.5-pro",
                    "credential": "cred-test-0001",
                    "task": "Run gated command " + tag,
                    "instructions": [{"authority": "system", "text": "Be concise."}],
                    "tools": [
                        {
                            "name": "run_command",
                            "description": "Run cmd",
                            "parameters": {"type": "object", "properties": {"argv": {"type": "array"}}},
                        }
                    ],
                    "policy": {"requires_approval": ["run_command"]},
                    "contract": None,
                    "max_steps": 4,
                    "output_limit": 65536,
                    "guidance": [],
                    "context": [],
                }
            )
            tid = store.submit(cfg, idempotency_key="tui-app-" + tag)["snapshot"]["task_id"]
            owner = "owner-" + tag
            claimed = store.claim(tid, owner, os.getpid())
            run_id = claimed["run_id"]
            sid = "session-" + run_id[4:]
            session_inference.create(
                db,
                session_id=sid,
                task_id=tid,
                run_id=run_id,
                task_request=cfg["task"],
                instructions=[("system", "Be concise.")],
                model_id="gemini-2.5-pro",
                tools=cfg["tools"],
                policy=cfg["policy"],
                idempotency_key="sess-" + tag,
            )
            store.bind_agent_session(tid, owner, sid, expected_generation=claimed["owner_generation"])
            snap = db.get(sid)
            seq = snap["conversation"]["through_sequence"] + 1
            op_id = "op-0001"
            approval_id = "approval-" + op_id
            inv_id = "inv-" + tag
            content_art = session_inference._artifact(
                "artifact-msg-1",
                session_inference.ASSISTANT_MEDIA,
                {
                    "invocation": {
                        "invocation_id": inv_id,
                        "model_profile": "gemini-2.5-pro",
                        "usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 200},
                    },
                    "blocks": [{"type": "tool_call", "id": "c1", "name": "run_command", "input": {"argv": ["ls"]}}],
                },
            )
            args_art = session_inference._artifact("artifact-args-1", session_inference.JSON_MEDIA, {"argv": ["ls"]})
            doc = dict(snap)
            doc["state_version"] = snap["state_version"] + 1
            conv = dict(snap["conversation"])
            conv["through_sequence"] = seq
            conv["messages"] = list(conv["messages"]) + [
                {
                    "message_id": "message-%04d" % seq,
                    "event_sequence": seq,
                    "role": "assistant",
                    "trust": "model_output",
                    "source_ref": {"id": inv_id, "version": 1},
                    "content_ref": content_art.reference,
                    "operation_ids": [op_id],
                }
            ]
            doc["conversation"] = conv
            meta = dict(snap["metadata"])
            meta["invocation_refs"] = [{"id": inv_id, "version": 1}]
            meta["operations"] = [
                {
                    "operation_id": op_id,
                    "tool_name": "run_command",
                    "codec_version": 1,
                    "state": "proposed",
                    "arguments_ref": args_art.reference,
                    "result_ref": None,
                    "origin_model_epoch": 0,
                    "owner_ref": run_id,
                    "owner_generation": 1,
                    "approval_ref": None,
                    "dispatch_record_ref": None,
                    "resource_ids": [],
                }
            ]
            doc["metadata"] = meta
            db.commit(
                doc,
                expected_version=snap["state_version"],
                expected_epoch=0,
                idempotency_key="propose-" + tag,
                artifacts=[content_art, args_art],
            )
            gated = agent_gate.gate_and_dispatch(db, sid, run_id=run_id)
            self.assertEqual(gated["pending_approval"], [op_id])
            return tid, approval_id

        tid_allow, app_allow = _make_parked_agent_task("allow")
        tid_deny, app_deny = _make_parked_agent_task("deny")

        ctrl = tui.TuiController(rt, repo=self.repo, credential_root=self.cred)
        self.assertEqual(ctrl.pending_approval_count, 2)
        # Cost meter aggregates both gemini-2.5-pro turns (2 * (1000*1.25 + 200*10) / 1e6 = $0.0065).
        self.assertEqual(ctrl.total_tokens, 2400)
        self.assertAlmostEqual(ctrl.total_cost_usd, 0.0065, places=6)

        ctrl.set_tab("approvals")
        card_text = "\n".join(line for _, line in ctrl.detail_lines())
        self.assertIn("Approval Card [PENDING]", card_text)
        self.assertIn("run_command", card_text)
        self.assertIn("[a] Allow", card_text)

        # Grant the selected (newest = tid_deny) or select explicitly and test both [a] and [x].
        for idx, item in enumerate(ctrl.tasks):
            if item["task_id"] == tid_allow:
                ctrl.selected_index = idx
        ctrl.handle_key("a")
        self.assertEqual(store.approval_decisions(tid_allow)[app_allow]["decision"], "granted")
        self.assertEqual(ctrl.pending_approval_count, 1)

        for idx, item in enumerate(ctrl.tasks):
            if item["task_id"] == tid_deny:
                ctrl.selected_index = idx
        ctrl.handle_key("x")
        self.assertEqual(store.approval_decisions(tid_deny)[app_deny]["decision"], "denied")
        self.assertEqual(ctrl.pending_approval_count, 0)

        # Info tab displays token and cost breakdown.
        ctrl.handle_key("4")
        info_text = "\n".join(line for _, line in ctrl.detail_lines())
        self.assertIn("Usage & Cost:", info_text)
        self.assertIn("$0.0032", info_text)

    def test_tui_prompt_mode_help_and_quit_keys(self):
        rt = Runtime(self.state)
        ctrl = tui.TuiController(rt, repo=self.repo, credential_root=self.cred)
        self.assertTrue(ctrl.handle_key("?"))
        self.assertTrue(ctrl.show_help)
        self.assertTrue(ctrl.handle_key("\x1b"))
        self.assertFalse(ctrl.show_help)

        self.assertTrue(ctrl.handle_key("n"))
        self.assertTrue(ctrl.prompt_mode)
        for ch in "fix bugx":
            ctrl.handle_key(ch)
        ctrl.handle_key("KEY_BACKSPACE")
        self.assertEqual(ctrl.prompt_buffer, "fix bug")
        ctrl.handle_key("\x1b")
        self.assertFalse(ctrl.prompt_mode)
        self.assertEqual(ctrl.prompt_buffer, "")

        # Pressing q exits cleanly.
        self.assertFalse(ctrl.handle_key("q"))


if __name__ == "__main__":
    unittest.main()
